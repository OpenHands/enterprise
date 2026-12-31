"""Tests for SaasAppLifespanService."""

import asyncio
import contextlib
import logging
import os
import sys
import threading
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from tests import postgres_testdb


@pytest.fixture
def mock_analytics_service():
    svc = MagicMock()
    svc.shutdown = MagicMock()
    return svc


@pytest.fixture
def no_sandbox_spec_prepare():
    """Keep startup tests away from the Docker daemon."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with patch.object(
        SaasAppLifespanService, '_prepare_sandbox_specs', new_callable=AsyncMock
    ) as mock_prepare:
        yield mock_prepare


@pytest.fixture(autouse=True)
def no_role_rows():
    """Keep startup tests away from the database: the role check sees no rows."""
    with patch(
        'storage.role_store.RoleStore.list_roles',
        new=AsyncMock(return_value=[]),
    ) as mock_list_roles:
        yield mock_list_roles


def _role_row(name: str):
    from storage.role import Role

    return Role(name=name, rank=1)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_unknown_role_row_logs_error(no_role_rows):
    """Startup logs one ERROR per role row the code does not know."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    no_role_rows.return_value = [
        _role_row('owner'),
        _role_row('service_account'),
        _role_row('legacy_role'),
    ]

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch('server.app_lifespan.saas_app_lifespan_service.logger') as mock_logger,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_logger.error.assert_called_once_with(
        'role_name_unknown', extra={'role_name': 'legacy_role'}
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_role_check_failure_does_not_block_startup(no_role_rows):
    """A failed role check is logged; startup continues."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    no_role_rows.side_effect = RuntimeError('database down')

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch('server.app_lifespan.saas_app_lifespan_service.logger') as mock_logger,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_init.assert_called_once()
    assert mock_logger.exception.call_args.args == ('role_name_check_failed',)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_calls_init_analytics_service():
    """SaasAppLifespanService.__aenter__ initializes the analytics service."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with patch(
        'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
    ) as mock_init:
        svc = SaasAppLifespanService()
        await svc.__aenter__()
        mock_init.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_runs_org_condenser_reconciliation():
    """Startup must run the org condenser defaults rollout hook."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch.object(
            SaasAppLifespanService,
            '_reconcile_org_condenser_defaults',
            new_callable=AsyncMock,
        ) as mock_reconcile,
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()

    mock_reconcile.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', [None, 'false', '0'])
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_does_not_migrate_unless_enabled(monkeypatch, flag):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    if flag is None:
        monkeypatch.delenv('RUN_MIGRATIONS_ON_STARTUP', raising=False)
    else:
        monkeypatch.setenv('RUN_MIGRATIONS_ON_STARTUP', flag)

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch.object(
            SaasAppLifespanService, '_run_migrations', new_callable=AsyncMock
        ) as mock_migrate,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_migrate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['true', '1', 'TRUE'])
async def test_aenter_migrates_before_anything_else_when_enabled(monkeypatch, flag):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    monkeypatch.setenv('RUN_MIGRATIONS_ON_STARTUP', flag)
    order: list[str] = []

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service',
            side_effect=lambda **_: order.append('analytics'),
        ),
        patch.object(
            SaasAppLifespanService,
            '_run_migrations',
            new=AsyncMock(side_effect=lambda: order.append('migrate')),
        ),
        patch.object(
            SaasAppLifespanService,
            '_reconcile_org_condenser_defaults',
            new=AsyncMock(side_effect=lambda: order.append('reconcile')),
        ),
        patch.object(
            SaasAppLifespanService,
            '_prepare_sandbox_specs',
            new=AsyncMock(side_effect=lambda: order.append('sandbox_specs')),
        ),
    ):
        await SaasAppLifespanService().__aenter__()

    assert order == ['migrate', 'analytics', 'reconcile', 'sandbox_specs']


@pytest.mark.asyncio
async def test_prepare_sandbox_specs_prepares_the_configured_injector():
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    config = MagicMock()
    config.sandbox_spec.prepare = AsyncMock()
    with patch('openhands.app_server.config.get_global_config', return_value=config):
        await SaasAppLifespanService()._prepare_sandbox_specs()

    config.sandbox_spec.prepare.assert_awaited_once_with()


@pytest.fixture
def point_migrations_at(monkeypatch, postgres_server):
    """Point alembic at a database on the test server."""

    def _point(database: str) -> None:
        for key in list(os.environ):
            if key.startswith(('DB_', 'GCP_', 'PG')):
                monkeypatch.delenv(key)
        monkeypatch.setenv('DB_HOST', postgres_server.host)
        monkeypatch.setenv('DB_PORT', str(postgres_server.port))
        monkeypatch.setenv('DB_USER', postgres_server.user)
        monkeypatch.setenv('DB_PASS', postgres_server.password)
        monkeypatch.setenv('DB_NAME', database)
        # Migrations branch on these, so pin them as the test template does.
        monkeypatch.setenv('WEB_HOST', '')
        monkeypatch.delenv('STRIPE_API_KEY', raising=False)
        monkeypatch.delenv('CREATE_DATABASE_IF_MISSING', raising=False)

    return _point


@pytest.fixture
def empty_database(postgres_server):
    name = postgres_testdb.create_test_database(postgres_server, 'template0')
    try:
        yield name
    finally:
        postgres_testdb.drop_test_database(postgres_server, name)


@pytest.fixture
def missing_database(postgres_server):
    """A name with no database behind it. The capital and hyphen need quoting."""
    name = f'{postgres_testdb.TEST_DB_PREFIX}Missing-{uuid.uuid4().hex[:12]}'
    try:
        yield name
    finally:
        engine = create_engine(
            postgres_server.sync_url(postgres_testdb.ADMIN_DB),
            isolation_level='AUTOCOMMIT',
            poolclass=NullPool,
        )
        try:
            with engine.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            engine.dispose()


async def _upgrade_in_another_process() -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        '-m',
        'alembic',
        '-c',
        str(postgres_testdb.ALEMBIC_INI),
        'upgrade',
        'head',
        cwd=postgres_testdb.REPO_ROOT,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


def _assert_at_head_and_released(postgres_server, database: str) -> None:
    config = Config(str(postgres_testdb.ALEMBIC_INI))
    config.set_main_option('script_location', str(postgres_testdb.MIGRATIONS_DIR))
    heads = set(ScriptDirectory.from_config(config).get_heads())
    engine = create_engine(postgres_server.sync_url(database), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            applied = set(
                conn.execute(text('SELECT version_num FROM alembic_version')).scalars()
            )
            lock_free = conn.execute(
                text('SELECT pg_try_advisory_lock(3617572382373537863)')
            ).scalar()
    finally:
        engine.dispose()
    assert applied == heads
    assert lock_free


@pytest.mark.asyncio
async def test_run_migrations_brings_an_empty_database_to_head(
    point_migrations_at, empty_database, postgres_server
):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    point_migrations_at(empty_database)
    root_handlers = list(logging.getLogger().handlers)

    await SaasAppLifespanService()._run_migrations()

    # A connection left open would keep the advisory lock and block other replicas.
    _assert_at_head_and_released(postgres_server, empty_database)
    # alembic.ini's logging config must not replace the app's.
    assert logging.getLogger().handlers == root_handlers
    assert not logging.getLogger('openhands').disabled


@pytest.mark.asyncio
async def test_app_and_another_replica_can_migrate_at_once(
    point_migrations_at, empty_database, postgres_server
):
    """The advisory lock makes one wait for the other, then find head."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    point_migrations_at(empty_database)
    other_replica = await _upgrade_in_another_process()

    _, returncode = await asyncio.gather(
        SaasAppLifespanService()._run_migrations(), other_replica.wait()
    )

    assert returncode == 0
    _assert_at_head_and_released(postgres_server, empty_database)


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['true', '1'])
async def test_run_migrations_creates_a_missing_database(
    monkeypatch, point_migrations_at, missing_database, postgres_server, flag
):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    point_migrations_at(missing_database)
    monkeypatch.setenv('CREATE_DATABASE_IF_MISSING', flag)

    await SaasAppLifespanService()._run_migrations()
    # This run finds the database. It would hang if the first run still held
    # the create lock.
    await SaasAppLifespanService()._run_migrations()

    _assert_at_head_and_released(postgres_server, missing_database)


@pytest.mark.asyncio
async def test_app_and_another_replica_can_create_the_database_at_once(
    monkeypatch, point_migrations_at, missing_database, postgres_server
):
    """The create lock makes one wait for the other, then find the database."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    point_migrations_at(missing_database)
    monkeypatch.setenv('CREATE_DATABASE_IF_MISSING', 'true')
    other_replica = await _upgrade_in_another_process()

    _, returncode = await asyncio.gather(
        SaasAppLifespanService()._run_migrations(), other_replica.wait()
    )

    assert returncode == 0
    _assert_at_head_and_released(postgres_server, missing_database)


@pytest.mark.asyncio
async def test_run_migrations_raises_the_database_error(point_migrations_at):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    point_migrations_at('no_such_database')

    with pytest.raises(DBAPIError, match='no_such_database'):
        await SaasAppLifespanService()._run_migrations()


@pytest.mark.asyncio
async def test_reconciliation_is_skipped_unless_apply_to_existing(monkeypatch):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')
    monkeypatch.delenv(
        'OPENHANDS_ORG_DEFAULTS_CONDENSER_APPLY_TO_EXISTING', raising=False
    )

    with patch.object(
        SaasAppLifespanService,
        '_reconcile_org_condenser_defaults_once',
        new_callable=AsyncMock,
    ) as mock_once:
        await SaasAppLifespanService()._reconcile_org_condenser_defaults()

    mock_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconciliation_runs_when_apply_to_existing(monkeypatch):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService
    from storage.org_store import OrgCondenserReconciliationResult

    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')
    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_APPLY_TO_EXISTING', 'true')
    monkeypatch.delenv(
        'OPENHANDS_ORG_DEFAULTS_CONDENSER_OVERWRITE_EXISTING', raising=False
    )

    with patch.object(
        SaasAppLifespanService,
        '_reconcile_org_condenser_defaults_once',
        new_callable=AsyncMock,
        return_value=OrgCondenserReconciliationResult(1, 0, 0, 0),
    ) as mock_once:
        await SaasAppLifespanService()._reconcile_org_condenser_defaults()

    mock_once.assert_awaited_once_with(max_tokens=200000, overwrite_existing=False)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_passes_env_vars_to_init():
    """SaasAppLifespanService reads config from env vars."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch(
            'server.app_lifespan.saas_app_lifespan_service.DEPLOYMENT_MODE',
            'cloud',
        ),
        patch.dict(
            'os.environ',
            {
                'POSTHOG_CLIENT_KEY': 'test-key',
                'POSTHOG_HOST': 'https://test.posthog.com',
                'OPENHANDS_CONFIG_CLS': 'server.config.SaaSServerConfig',
            },
        ),
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()

        call_kwargs = mock_init.call_args
        assert call_kwargs.kwargs['api_key'] == 'test-key'
        assert call_kwargs.kwargs['host'] == 'https://test.posthog.com'
        assert call_kwargs.kwargs['deployment_kind'] == 'remote'


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_disables_analytics_when_self_hosted():
    """Self-hosted Enterprise ignores any configured PostHog key."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch(
            'server.app_lifespan.saas_app_lifespan_service.DEPLOYMENT_MODE',
            'self_hosted',
        ),
        patch.dict('os.environ', {'POSTHOG_CLIENT_KEY': 'configured-posthog-key'}),
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()

        assert mock_init.call_args.kwargs['api_key'] == ''
        assert mock_init.call_args.kwargs['deployment_kind'] == 'local'


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_enables_self_hosted_analytics_when_opted_in():
    """A self-hosted install sends analytics only once the operator opts in."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch(
            'server.app_lifespan.saas_app_lifespan_service.DEPLOYMENT_MODE',
            'self_hosted',
        ),
        patch.dict(
            'os.environ',
            {
                'POSTHOG_CLIENT_KEY': 'configured-posthog-key',
                'ENABLE_POSTHOG_ANALYTICS': 'true',
            },
        ),
    ):
        await SaasAppLifespanService().__aenter__()

    assert mock_init.call_args.kwargs['api_key'] == 'configured-posthog-key'
    assert mock_init.call_args.kwargs['deployment_kind'] == 'local'


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
@pytest.mark.parametrize(
    ('flag', 'expected'),
    [(None, False), ('true', True)],
    ids=['unset', 'configured'],
)
async def test_aenter_reports_whether_a_license_key_is_configured(
    monkeypatch, flag, expected
):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    if flag is None:
        monkeypatch.delenv('LICENSE_KEY_CONFIGURED', raising=False)
    else:
        monkeypatch.setenv('LICENSE_KEY_CONFIGURED', flag)

    with patch(
        'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
    ) as mock_init:
        await SaasAppLifespanService().__aenter__()

    assert mock_init.call_args.kwargs['license_key_configured'] is expected


@pytest.mark.asyncio
async def test_transient_failure_is_retried_once_then_succeeds(monkeypatch):
    from server.app_lifespan.saas_app_lifespan_service import (
        SaasAppLifespanService,
        TransientReconciliationError,
    )
    from storage.org_store import OrgCondenserReconciliationResult

    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')
    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_APPLY_TO_EXISTING', 'true')

    success = OrgCondenserReconciliationResult(1, 0, 0, 0)
    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.asyncio.sleep',
            new_callable=AsyncMock,
        ) as mock_sleep,
        patch.object(
            SaasAppLifespanService,
            '_reconcile_org_condenser_defaults_once',
            new_callable=AsyncMock,
            side_effect=[TransientReconciliationError(), success],
        ) as mock_once,
    ):
        await SaasAppLifespanService()._reconcile_org_condenser_defaults()

    assert mock_once.await_count == 2
    mock_sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_transient_failure_is_not_retried(monkeypatch):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')
    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_APPLY_TO_EXISTING', 'true')

    with patch.object(
        SaasAppLifespanService,
        '_reconcile_org_condenser_defaults_once',
        new_callable=AsyncMock,
        side_effect=RuntimeError('boom'),
    ) as mock_once:
        await SaasAppLifespanService()._reconcile_org_condenser_defaults()

    assert mock_once.await_count == 1


def test_operational_error_is_classified_transient():
    from sqlalchemy.exc import DBAPIError, OperationalError

    from server.app_lifespan.saas_app_lifespan_service import (
        _is_transient_reconciliation_error,
    )

    class _PgError(Exception):
        def __init__(self, sqlstate: str | None = None, pgcode: str | None = None):
            super().__init__('database error')
            if sqlstate is not None:
                self.sqlstate = sqlstate
            if pgcode is not None:
                self.pgcode = pgcode

    def db_error(orig: BaseException, *, connection_invalidated: bool = False):
        return DBAPIError(
            'SELECT 1', {}, orig, connection_invalidated=connection_invalidated
        )

    assert _is_transient_reconciliation_error(
        OperationalError('SELECT 1', {}, Exception('conn reset'))
    )
    assert _is_transient_reconciliation_error(
        db_error(Exception('conn reset'), connection_invalidated=True)
    )
    for sqlstate in ('40001', '40P01', '55P03', '57014', '08006'):
        assert _is_transient_reconciliation_error(db_error(_PgError(sqlstate)))
    assert _is_transient_reconciliation_error(db_error(_PgError(pgcode='40P01')))
    assert not _is_transient_reconciliation_error(db_error(Exception('syntax error')))


@pytest.mark.asyncio
async def test_reconciliation_takes_advisory_lock_with_timeout():
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    executed = []

    class _TransactionContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    class _Session:
        def begin(self):
            return _TransactionContext()

        async def execute(self, statement, params=None):
            executed.append((str(statement), params))

    session = _Session()

    class _SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            return False

    with (
        patch('storage.database.a_session_maker', lambda: _SessionContext()),
        patch(
            'storage.org_store.OrgStore.reconcile_applicable_org_condenser_max_tokens',
            new_callable=AsyncMock,
        ),
    ):
        await SaasAppLifespanService()._reconcile_org_condenser_defaults_once(
            max_tokens=200000,
            overwrite_existing=False,
        )

    assert any('lock_timeout' in sql for sql, _ in executed)
    assert any('pg_advisory_xact_lock' in sql for sql, _ in executed)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aexit_calls_shutdown_when_service_exists(mock_analytics_service):
    """SaasAppLifespanService.__aexit__ calls shutdown on the analytics service."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
            return_value=mock_analytics_service,
        ),
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()
        await svc.__aexit__(None, None, None)

        mock_analytics_service.shutdown.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aexit_does_not_raise_when_service_is_none():
    """SaasAppLifespanService.__aexit__ does not raise if analytics service is None."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
            return_value=None,
        ),
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()
        # Must not raise
        await svc.__aexit__(None, None, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aexit_does_not_raise_on_shutdown_error(mock_analytics_service):
    """SaasAppLifespanService.__aexit__ swallows errors from shutdown."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    mock_analytics_service.shutdown.side_effect = RuntimeError('connection closed')

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
            return_value=mock_analytics_service,
        ),
    ):
        svc = SaasAppLifespanService()
        await svc.__aenter__()
        # Must not raise even if shutdown errors
        await svc.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_aexit_gives_up_on_stuck_analytics_shutdown_and_finishes(monkeypatch):
    """A stuck analytics flush must not eat the grace period.

    The license stop and the database close still run, and the thread that
    runs the flush is a daemon, so it cannot keep the process alive.
    """
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.setattr(lifespan, '_ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS', 0.2)
    monkeypatch.delenv('SANDBOX_PAUSE_ON_SHUTDOWN', raising=False)
    release = threading.Event()
    seen = {}

    def stuck_shutdown():
        seen['daemon'] = threading.current_thread().daemon
        release.wait(5)

    analytics = MagicMock(shutdown=stuck_shutdown)
    license_service = MagicMock(stop=AsyncMock())
    db_session = MagicMock(close=AsyncMock())
    try:
        with (
            patch.object(lifespan, 'get_analytics_service', return_value=analytics),
            patch.object(lifespan, 'get_license_service', return_value=license_service),
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=MagicMock(db_session=db_session),
            ),
        ):
            started = time.monotonic()
            await lifespan.SaasAppLifespanService().__aexit__(None, None, None)
            elapsed = time.monotonic() - started
    finally:
        release.set()

    assert elapsed < 2
    assert seen['daemon'] is True
    license_service.stop.assert_awaited_once()
    db_session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_aexit_pauses_sandboxes_before_a_stuck_analytics_shutdown(monkeypatch):
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.setattr(lifespan, '_ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS', 0.2)
    monkeypatch.setenv('SANDBOX_PAUSE_ON_SHUTDOWN', 'true')
    release = threading.Event()
    order = []

    async def pause(self):
        order.append('pause')

    def stuck_shutdown():
        order.append('analytics')
        release.wait(5)

    try:
        with (
            patch.object(lifespan.SaasAppLifespanService, '_pause_sandboxes', pause),
            patch.object(
                lifespan,
                'get_analytics_service',
                return_value=MagicMock(shutdown=stuck_shutdown),
            ),
            patch.object(
                lifespan,
                'get_license_service',
                return_value=MagicMock(stop=AsyncMock()),
            ),
        ):
            await lifespan.SaasAppLifespanService().__aexit__(None, None, None)
    finally:
        release.set()

    assert order == ['pause', 'analytics']


async def _aexit_with_analytics(lifespan, analytics):
    with (
        patch.object(lifespan, 'get_analytics_service', return_value=analytics),
        patch.object(
            lifespan,
            'get_license_service',
            return_value=MagicMock(stop=AsyncMock()),
        ),
        patch(
            'openhands.app_server.config.get_global_config',
            return_value=MagicMock(db_session=MagicMock(close=AsyncMock())),
        ),
    ):
        await lifespan.SaasAppLifespanService().__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_aexit_waits_for_a_slow_analytics_flush_to_finish(monkeypatch):
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.delenv('SANDBOX_PAUSE_ON_SHUTDOWN', raising=False)
    flushed = threading.Event()

    def slow_shutdown():
        time.sleep(0.2)
        flushed.set()

    await _aexit_with_analytics(lifespan, MagicMock(shutdown=slow_shutdown))

    assert flushed.is_set()


@pytest.mark.asyncio
async def test_aexit_keeps_the_event_loop_running_while_it_waits_for_analytics(
    monkeypatch,
):
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.setattr(lifespan, '_ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS', 0.3)
    monkeypatch.delenv('SANDBOX_PAUSE_ON_SHUTDOWN', raising=False)
    release = threading.Event()
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(heartbeat())
    try:
        await _aexit_with_analytics(
            lifespan, MagicMock(shutdown=lambda: release.wait(5))
        )
    finally:
        task.cancel()
        release.set()

    assert ticks > 5


@pytest.mark.asyncio
async def test_aexit_logs_when_the_analytics_flush_runs_out_of_time(
    monkeypatch, caplog
):
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.setattr(lifespan, '_ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS', 0.2)
    monkeypatch.delenv('SANDBOX_PAUSE_ON_SHUTDOWN', raising=False)
    release = threading.Event()

    try:
        with caplog.at_level(logging.WARNING):
            await _aexit_with_analytics(
                lifespan, MagicMock(shutdown=lambda: release.wait(5))
            )
    finally:
        release.set()

    timeouts = [
        record
        for record in caplog.records
        if record.getMessage() == 'analytics_shutdown_timeout'
    ]
    assert [record.timeout_seconds for record in timeouts] == [0.2]


@pytest.mark.asyncio
async def test_aexit_logs_an_analytics_flush_that_fails(monkeypatch, caplog):
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    monkeypatch.delenv('SANDBOX_PAUSE_ON_SHUTDOWN', raising=False)
    failing = MagicMock(
        shutdown=MagicMock(side_effect=RuntimeError('connection closed'))
    )

    with caplog.at_level(logging.ERROR):
        await _aexit_with_analytics(lifespan, failing)

    assert any(
        record.getMessage() == 'Error shutting down analytics service'
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['true', 'false'])
async def test_aexit_pauses_sandboxes_only_when_enabled(monkeypatch, flag):
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    monkeypatch.setenv('SANDBOX_PAUSE_ON_SHUTDOWN', flag)
    with (
        patch.object(
            SaasAppLifespanService, '_pause_sandboxes', new_callable=AsyncMock
        ) as pause,
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_license_service',
            return_value=MagicMock(stop=AsyncMock()),
        ),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
            return_value=None,
        ),
    ):
        await SaasAppLifespanService().__aexit__(None, None, None)

    assert pause.await_count == (1 if flag == 'true' else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'runtime, paused', [('docker', {'docker', 'opensandbox'}), ('', {'docker'})]
)
async def test_pause_sandboxes_pauses_containers_on_this_host(
    monkeypatch, runtime, paused
):
    from openhands.app_server.sandbox.docker_sandbox_service import (
        DockerSandboxServiceInjector,
    )
    from openhands.app_server.sandbox.opensandbox_sandbox_service import (
        OpenSandboxSandboxServiceInjector,
    )
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    monkeypatch.setenv('OPENSANDBOX_RUNTIME', runtime)
    monkeypatch.setenv('OPENSANDBOX_DOMAIN', 'opensandbox-server:8080')
    monkeypatch.setenv('OPENSANDBOX_API_KEY', 'key')
    monkeypatch.setenv(
        'OPENSANDBOX_SANDBOX_URL_PATTERN', 'https://{sandbox_id}-{port}.example.com'
    )
    monkeypatch.setenv('OPENSANDBOX_TEMPLATE_PUBLISH', 'oci://registry/templates')
    config = MagicMock(
        sandbox_providers=[
            OpenSandboxSandboxServiceInjector(),
            DockerSandboxServiceInjector(),
        ]
    )
    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_global_config',
            return_value=config,
        ),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.pause_running_sandboxes',
            new_callable=AsyncMock,
        ) as pause,
    ):
        await SaasAppLifespanService()._pause_sandboxes()

    assert {call.args[0] for call in pause.await_args_list} == paused


@pytest.mark.asyncio
async def test_pause_sandboxes_leaves_other_backends_alone():
    from openhands.app_server.sandbox.remote_sandbox_service import (
        RemoteSandboxServiceInjector,
    )
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    config = MagicMock(
        sandbox_providers=[
            RemoteSandboxServiceInjector(api_url='http://runtime', api_key='key')
        ]
    )
    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_global_config',
            return_value=config,
        ),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.pause_running_sandboxes',
            new_callable=AsyncMock,
        ) as pause,
    ):
        await SaasAppLifespanService()._pause_sandboxes()

    pause.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_pause_does_not_stop_shutdown():
    from openhands.app_server.sandbox.docker_sandbox_service import (
        DockerSandboxServiceInjector,
    )
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    config = MagicMock(sandbox_providers=[DockerSandboxServiceInjector()])
    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_global_config',
            return_value=config,
        ),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.pause_running_sandboxes',
            new_callable=AsyncMock,
            side_effect=RuntimeError('database gone'),
        ),
    ):
        await SaasAppLifespanService()._pause_sandboxes()


def _shutdown_with(monkeypatch, flag, events):
    """Run __aexit__ with the pause, license and analytics steps recording a name."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    async def pause(self):
        events.append('pause')

    async def license_stop():
        events.append('license')

    analytics = MagicMock(shutdown=lambda: events.append('analytics'))
    monkeypatch.setenv('SANDBOX_PAUSE_ON_SHUTDOWN', flag)
    monkeypatch.setattr(SaasAppLifespanService, '_pause_sandboxes', pause)
    monkeypatch.setattr(
        'server.app_lifespan.saas_app_lifespan_service.get_license_service',
        lambda: MagicMock(stop=license_stop),
    )
    monkeypatch.setattr(
        'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
        lambda: analytics,
    )
    return SaasAppLifespanService().__aexit__(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'flag, pauses',
    [
        ('true', True),
        ('TRUE', True),
        ('1', True),
        ('false', False),
        ('0', False),
        ('', False),
    ],
)
async def test_aexit_reads_the_pause_flag_like_the_other_flags(
    monkeypatch, flag, pauses
):
    events: list[str] = []

    await _shutdown_with(monkeypatch, flag, events)

    assert ('pause' in events) is pauses


@pytest.mark.asyncio
async def test_aexit_pauses_sandboxes_before_the_steps_that_can_hang(monkeypatch):
    """The pause comes first, so a slow analytics flush cannot starve it."""
    events: list[str] = []

    await _shutdown_with(monkeypatch, 'true', events)

    assert events == ['pause', 'license', 'analytics']


@pytest.mark.asyncio
async def test_pause_sandboxes_gives_up_when_the_timeout_ends(monkeypatch):
    from openhands.app_server.sandbox.docker_sandbox_service import (
        DockerSandboxServiceInjector,
    )
    from server.app_lifespan import saas_app_lifespan_service as lifespan

    async def never_finishes():
        await asyncio.sleep(30)

    monkeypatch.setattr(lifespan, '_SHUTDOWN_PAUSE_TIMEOUT_SECONDS', 0.05)
    monkeypatch.setattr(lifespan, 'pause_running_sandboxes', never_finishes)
    monkeypatch.setattr(
        lifespan,
        'get_global_config',
        lambda: MagicMock(sandbox=DockerSandboxServiceInjector()),
    )

    await asyncio.wait_for(lifespan.SaasAppLifespanService()._pause_sandboxes(), 5)


def test_compose_gives_the_pause_time_to_finish_before_docker_kills_the_app():
    """The pause, the analytics flush, and the rest of shutdown fit in the grace period."""
    from pathlib import Path

    import yaml

    from openhands.app_server.sandbox.docker_sandbox_service import (
        STOP_TIMEOUT_SECONDS,
    )
    from server.app_lifespan.saas_app_lifespan_service import (
        _ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS,
        _SHUTDOWN_PAUSE_TIMEOUT_SECONDS,
        _env_flag,
    )

    compose = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / 'docker-compose.yml').read_text()
    )
    app = compose['services']['app']
    grace = app['stop_grace_period']
    assert grace.endswith('s')
    rest_of_shutdown = 5

    assert STOP_TIMEOUT_SECONDS <= _SHUTDOWN_PAUSE_TIMEOUT_SECONDS
    assert (
        _SHUTDOWN_PAUSE_TIMEOUT_SECONDS
        + _ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS
        + rest_of_shutdown
        <= int(grace[:-1])
    )
    with patch.dict(
        os.environ,
        {'SANDBOX_PAUSE_ON_SHUTDOWN': app['environment']['SANDBOX_PAUSE_ON_SHUTDOWN']},
    ):
        assert _env_flag('SANDBOX_PAUSE_ON_SHUTDOWN')


def test_compose_applies_the_analytics_switch_to_the_automation_server():
    """ENABLE_POSTHOG_ANALYTICS turns analytics off in the automation server too."""
    from pathlib import Path

    import yaml

    compose = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / 'docker-compose.yml').read_text()
    )
    app = compose['services']['app']['environment']
    automation = compose['services']['automation-server']['environment']

    automation_switch = automation.get('AUTOMATION_POSTHOG_ENABLED')

    assert automation_switch == app['ENABLE_POSTHOG_ANALYTICS']


def _compose_default(service: str, name: str) -> str:
    """The value docker-compose.yml gives a variable when the operator sets nothing."""
    import re
    from pathlib import Path

    import yaml

    compose = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / 'docker-compose.yml').read_text()
    )
    value = compose['services'][service]['environment'][name]

    return re.sub(r'\$\{\w+:?-([^}]*)\}', r'\1', value)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_compose_starts_the_app_with_analytics_off():
    """A stock Compose install gives the app no PostHog key to send events with."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    stock_env = {
        name: _compose_default('app', name)
        for name in ('ENABLE_POSTHOG_ANALYTICS', 'POSTHOG_CLIENT_KEY')
    }

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch(
            'server.app_lifespan.saas_app_lifespan_service.DEPLOYMENT_MODE',
            'self_hosted',
        ),
        patch.dict('os.environ', stock_env),
    ):
        await SaasAppLifespanService().__aenter__()

    assert mock_init.call_args.kwargs['api_key'] == ''


def test_compose_gives_the_automation_server_no_analytics_key():
    """A stock Compose install leaves the automation server without a PostHog key."""
    key = _compose_default('automation-server', 'AUTOMATION_POSTHOG_API_KEY')

    assert key == ''


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_reconciles_login_idps():
    """Startup creates the login rows the current settings call for."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.services.login_idp_reconcile.reconcile_login_idps',
            new_callable=AsyncMock,
        ) as mock_reconcile,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_reconcile.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_login_idp_reconcile_failure_does_not_block_startup(no_role_rows):
    """A failed login row reconciliation is logged; startup continues."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch(
            'server.app_lifespan.saas_app_lifespan_service.init_analytics_service'
        ) as mock_init,
        patch(
            'server.services.login_idp_reconcile.reconcile_login_idps',
            new_callable=AsyncMock,
            side_effect=RuntimeError('database down'),
        ),
        patch('server.app_lifespan.saas_app_lifespan_service.logger') as mock_logger,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_init.assert_called_once()
    no_role_rows.assert_awaited_once()
    assert mock_logger.exception.call_args.args == ('login_idp_reconcile_failed',)


def _replace_keycloak_read(monkeypatch, read, keycloak_url='http://keycloak'):
    """Make ``read`` the read of Keycloak's failed sign-ins, with no wait between reads."""
    from server.services import keycloak_sign_in_events

    monkeypatch.setattr(keycloak_sign_in_events, 'KEYCLOAK_SERVER_URL', keycloak_url)
    monkeypatch.setattr(keycloak_sign_in_events, 'KEYCLOAK_REALM_NAME', 'allhands')
    monkeypatch.setattr(keycloak_sign_in_events, 'SYNC_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(keycloak_sign_in_events, 'sync_keycloak_sign_in_failures', read)


@contextlib.asynccontextmanager
async def _running_server():
    """A server from its startup to a clean shutdown."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.get_analytics_service',
            return_value=None,
        ),
    ):
        async with SaasAppLifespanService():
            yield


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_a_server_with_keycloak_reads_failed_sign_ins_until_it_stops(
    monkeypatch,
):
    """The read of Keycloak's failed sign-ins starts with the server and ends with it."""
    # Arrange
    reads = []
    has_read = asyncio.Event()

    async def read():
        reads.append(None)
        has_read.set()

    _replace_keycloak_read(monkeypatch, read)

    # Act
    async with _running_server():
        await asyncio.wait_for(has_read.wait(), timeout=5)
    reads_at_shutdown = len(reads)
    await asyncio.sleep(0.01)

    # Assert
    assert 0 < reads_at_shutdown == len(reads)


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_a_server_without_keycloak_reads_no_failed_sign_ins(monkeypatch):
    """An install without Keycloak, such as Docker Compose, has nothing to read."""
    # Arrange
    reads = []

    async def read():
        reads.append(None)

    _replace_keycloak_read(monkeypatch, read, keycloak_url='')

    # Act
    async with _running_server():
        await asyncio.sleep(0.01)

    # Assert
    assert reads == []


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_a_failed_read_of_keycloak_is_followed_by_the_next_read(monkeypatch):
    """Keycloak being unreachable for one read does not end the reading."""
    # Arrange
    reads = []
    read_again = asyncio.Event()

    async def read():
        reads.append(None)
        if len(reads) == 1:
            raise ConnectionError('Keycloak is unreachable')
        read_again.set()

    _replace_keycloak_read(monkeypatch, read)

    # Act
    async with _running_server():
        await asyncio.wait_for(read_again.wait(), timeout=5)

    # Assert
    assert len(reads) > 1


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_seeds_the_deployment_resolver_label():
    """Startup seeds OH_RESOLVER_LABEL and never stores it over a saved label."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.OH_RESOLVER_LABEL',
            'oh-pinned',
        ),
        patch(
            'storage.instance_settings_store.InstanceSettingsStore.seed_resolver_label',
            new_callable=AsyncMock,
        ) as mock_seed,
        patch(
            'storage.instance_settings_store.InstanceSettingsStore.replace_resolver_label',
            new_callable=AsyncMock,
        ) as mock_replace,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_seed.assert_awaited_once_with('oh-pinned')
    mock_replace.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_aenter_seeds_no_resolver_label_when_the_deployment_sets_none():
    """Without OH_RESOLVER_LABEL, startup does not touch the resolver label."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch('server.app_lifespan.saas_app_lifespan_service.OH_RESOLVER_LABEL', ''),
        patch(
            'storage.instance_settings_store.InstanceSettingsStore.seed_resolver_label',
            new_callable=AsyncMock,
        ) as mock_seed,
    ):
        await SaasAppLifespanService().__aenter__()

    mock_seed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures('no_sandbox_spec_prepare')
async def test_resolver_label_seed_failure_does_not_block_startup(no_role_rows):
    """A failed seed of the deployment label is logged; startup continues."""
    from server.app_lifespan.saas_app_lifespan_service import SaasAppLifespanService

    with (
        patch('server.app_lifespan.saas_app_lifespan_service.init_analytics_service'),
        patch(
            'server.app_lifespan.saas_app_lifespan_service.OH_RESOLVER_LABEL',
            'oh-pinned',
        ),
        patch(
            'storage.instance_settings_store.InstanceSettingsStore.seed_resolver_label',
            new_callable=AsyncMock,
            side_effect=RuntimeError('database down'),
        ),
        patch('server.app_lifespan.saas_app_lifespan_service.logger') as mock_logger,
    ):
        await SaasAppLifespanService().__aenter__()

    no_role_rows.assert_awaited_once()
    assert mock_logger.exception.call_args.args == ('resolver_label_seed_failed',)

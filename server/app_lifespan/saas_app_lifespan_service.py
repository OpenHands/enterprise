"""SaaS-specific application lifespan service.

On startup, optionally migrates the database, initializes PostHog analytics,
logs role rows the code does not know, and prepares the sandbox specs (the
Docker backend pulls missing images), then starts the background license check
and the background read of the sign-ins that failed inside Keycloak.
On clean shutdown, stops both and flushes buffered events so none
are lost when the server exits gracefully.
"""

from __future__ import annotations

import asyncio
import os
import random
import threading
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError, OperationalError

from openhands.analytics import get_analytics_service, init_analytics_service
from openhands.app_server.app_lifespan.app_lifespan_service import AppLifespanService
from openhands.app_server.config import get_global_config
from openhands.app_server.sandbox.docker_sandbox_service import (
    DockerSandboxServiceInjector,
)
from openhands.app_server.sandbox.lifecycle.tasks import pause_running_sandboxes
from openhands.app_server.sandbox.sandbox_store import DOCKER_BACKEND
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.server.types import AppMode
from server.constants import DEPLOYMENT_MODE, IS_FEATURE_ENV, OH_RESOLVER_LABEL
from server.licensing import get_license_service
from storage.database import sqlstate
from storage.instance_settings_store import InstanceSettingsStore

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Must end inside stop_grace_period in docker-compose.yml, or Docker kills the app mid-pause.
_SHUTDOWN_PAUSE_TIMEOUT_SECONDS = 20
# A flush to an unreachable analytics host stalls shutdown, so stop waiting after this long.
_ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS = 5
_ORG_CONDENSER_RECONCILIATION_LOCK_ID = 865115708052677401
_TRANSIENT_SQLSTATES = {
    '40001',  # serialization_failure
    '40P01',  # deadlock_detected
    '55P03',  # lock_not_available / lock timeout
    '57014',  # query_canceled
}
_TRANSIENT_SQLSTATE_PREFIXES = ('08',)  # connection exception class


def _env_flag(name: str) -> bool:
    return os.environ.get(name, 'false').lower() in ('true', '1')


async def _shutdown_analytics(svc) -> None:
    """Flush analytics, giving up after a time limit.

    shutdown() waits for queued events, so an unreachable host stalls it. It runs
    in a daemon thread: the event loop joins its default executor on close, so a
    stuck asyncio.to_thread worker would keep the process alive.
    """

    def run() -> None:
        try:
            svc.shutdown()
        except Exception:
            logger.exception('Error shutting down analytics service', stack_info=True)

    worker = threading.Thread(target=run, name='analytics-shutdown', daemon=True)
    worker.start()
    await asyncio.to_thread(worker.join, _ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS)
    if worker.is_alive():
        logger.warning(
            'analytics_shutdown_timeout',
            extra={'timeout_seconds': _ANALYTICS_SHUTDOWN_TIMEOUT_SECONDS},
        )


class TransientReconciliationError(Exception):
    """Retryable org defaults reconciliation failure."""


def _is_transient_reconciliation_error(exc: BaseException) -> bool:
    if isinstance(exc, OperationalError):
        return True
    if not isinstance(exc, DBAPIError):
        return False
    if exc.connection_invalidated:
        return True
    state = sqlstate(exc)
    return bool(
        state
        and (
            state in _TRANSIENT_SQLSTATES
            or state.startswith(_TRANSIENT_SQLSTATE_PREFIXES)
        )
    )


class SaasAppLifespanService(AppLifespanService):
    """Lifespan service for the SaaS server.

    On enter: runs ``alembic upgrade head`` when RUN_MIGRATIONS_ON_STARTUP is
    set, then initialises the PostHog analytics singleton from environment vars,
    then creates missing login IDP rows, then seeds the resolver label from
    ``OH_RESOLVER_LABEL``, then checks the role rows, then prepares the
    sandbox specs. Uvicorn opens the port only after this.
    On exit: calls ``analytics_service.shutdown()`` to flush any buffered events.
    """

    async def __aenter__(self):
        if os.getenv('RUN_MIGRATIONS_ON_STARTUP', 'false').lower() in ('true', '1'):
            await self._run_migrations()

        # OHE must not initialize telemetry when only a legacy key is
        # configured; an operator turns it on with ENABLE_POSTHOG_ANALYTICS.
        analytics_enabled = DEPLOYMENT_MODE != 'self_hosted' or _env_flag(
            'ENABLE_POSTHOG_ANALYTICS'
        )
        api_key = os.environ.get('POSTHOG_CLIENT_KEY', '') if analytics_enabled else ''
        host = os.environ.get('POSTHOG_HOST', 'https://us.i.posthog.com')

        init_analytics_service(
            api_key=api_key,
            host=host,
            app_mode=AppMode.SAAS,
            is_feature_env=IS_FEATURE_ENV,
            deployment_kind=('local' if DEPLOYMENT_MODE == 'self_hosted' else 'remote'),
            license_key_configured=_env_flag('LICENSE_KEY_CONFIGURED'),
        )
        await self._reconcile_org_condenser_defaults()
        await self._reconcile_login_idps()
        await self._seed_resolver_label()
        await self._check_role_names()
        await self._prepare_sandbox_specs()
        get_license_service().start()
        from server.services.keycloak_sign_in_events import (
            start_keycloak_sign_in_event_sync,
        )

        start_keycloak_sign_in_event_sync()
        return self

    async def _reconcile_login_idps(self) -> None:
        """Create missing Azure DevOps / Enterprise SSO login rows.

        This never blocks startup: a failure is logged and the server starts
        with the rows it has.
        """
        from server.services.login_idp_reconcile import reconcile_login_idps

        try:
            await reconcile_login_idps()
        except Exception:
            logger.exception('login_idp_reconcile_failed', stack_info=True)

    async def _seed_resolver_label(self) -> None:
        """Save ``OH_RESOLVER_LABEL`` as the resolver label if none is saved.

        A saved label is left alone, whether an earlier boot seeded it or a
        Super Admin saved it: a restart, a rollout or a new replica never
        changes it. This never blocks startup: a failure is logged.
        """
        if not OH_RESOLVER_LABEL:
            return
        try:
            await InstanceSettingsStore.seed_resolver_label(OH_RESOLVER_LABEL)
        except Exception:
            logger.exception('resolver_label_seed_failed', stack_info=True)

    async def _check_role_names(self) -> None:
        """Log an ERROR for each ``role`` row that has no ``RoleName``.

        A role without a ``RoleName`` grants no permissions. This never blocks
        startup.
        """
        from server.auth.authorization import RoleName
        from storage.role_store import RoleStore

        try:
            roles = await RoleStore.list_roles()
        except Exception:
            logger.exception('role_name_check_failed', stack_info=True)
            return
        known = {role_name.value for role_name in RoleName}
        for role in roles:
            if role.name not in known:
                logger.error('role_name_unknown', extra={'role_name': role.name})

    async def _prepare_sandbox_specs(self) -> None:
        from openhands.app_server.config import get_global_config

        sandbox_spec = get_global_config().sandbox_spec
        assert sandbox_spec is not None
        await sandbox_spec.prepare()

    async def _pause_sandboxes(self) -> None:
        """Pause local sandboxes, so a stopped stack leaves none running.

        Docker only: on Kubernetes the app restarts while sandboxes stay in use.
        """
        if not any(
            isinstance(provider, DockerSandboxServiceInjector)
            for provider in get_global_config().sandbox_providers
        ):
            return
        try:
            async with asyncio.timeout(_SHUTDOWN_PAUSE_TIMEOUT_SECONDS):
                await pause_running_sandboxes(DOCKER_BACKEND)
        except Exception:
            logger.exception('sandbox_shutdown_pause_failed', stack_info=True)

    async def _run_migrations(self) -> None:
        # The advisory lock in migrations/env.py makes other workers and replicas
        # wait, then find the database already at head.
        config = Config(str(_REPO_ROOT / 'alembic.ini'))
        config.set_main_option('script_location', str(_REPO_ROOT / 'migrations'))
        # Keep the app's logging instead of loading the one in alembic.ini.
        config.attributes['configure_logger'] = False
        logger.info('database_migrations_starting')
        # env.py is synchronous, so keep it off the event loop.
        await asyncio.to_thread(command.upgrade, config, 'head')
        logger.info('database_migrations_succeeded')

    async def _reconcile_org_condenser_defaults(self) -> None:
        from server.org_defaults_config import get_org_defaults_condenser_config

        config = get_org_defaults_condenser_config()
        if config.max_tokens is None or not config.apply_to_existing:
            return

        max_tokens = config.max_tokens
        try:
            result = await self._reconcile_org_condenser_defaults_once(
                max_tokens=max_tokens,
                overwrite_existing=config.overwrite_existing,
            )
        except TransientReconciliationError:
            await asyncio.sleep(random.uniform(0.25, 1.5))
            try:
                result = await self._reconcile_org_condenser_defaults_once(
                    max_tokens=max_tokens,
                    overwrite_existing=config.overwrite_existing,
                )
            except Exception:
                logger.exception(
                    'org_condenser_defaults_reconciliation_failed',
                    extra={
                        'max_tokens': max_tokens,
                        'apply_to_existing': config.apply_to_existing,
                        'overwrite_existing': config.overwrite_existing,
                    },
                    stack_info=True,
                )
                return
        except Exception:
            logger.exception(
                'org_condenser_defaults_reconciliation_failed',
                extra={
                    'max_tokens': max_tokens,
                    'apply_to_existing': config.apply_to_existing,
                    'overwrite_existing': config.overwrite_existing,
                },
                stack_info=True,
            )
            return

        logger.info(
            'org_condenser_defaults_reconciliation_succeeded',
            extra={
                'max_tokens': max_tokens,
                'apply_to_existing': config.apply_to_existing,
                'overwrite_existing': config.overwrite_existing,
                'updated_count': result.updated_count,
                'skipped_agent_variant_count': result.skipped_agent_variant_count,
                'skipped_condenser_variant_count': result.skipped_condenser_variant_count,
                'malformed_repaired_count': result.malformed_repaired_count,
            },
        )

    async def _reconcile_org_condenser_defaults_once(
        self,
        *,
        max_tokens: int,
        overwrite_existing: bool,
    ):
        from sqlalchemy import text

        from storage.database import a_session_maker
        from storage.org_store import OrgStore

        try:
            async with a_session_maker() as session:
                async with session.begin():
                    await session.execute(text("SET LOCAL lock_timeout = '5s'"))
                    await session.execute(
                        text('SELECT pg_advisory_xact_lock(:lock_id)'),
                        {'lock_id': _ORG_CONDENSER_RECONCILIATION_LOCK_ID},
                    )
                    return await OrgStore.reconcile_applicable_org_condenser_max_tokens(
                        session,
                        max_tokens=max_tokens,
                        overwrite_existing=overwrite_existing,
                    )
        except Exception as exc:
            if _is_transient_reconciliation_error(exc):
                logger.warning(
                    'org_condenser_defaults_reconciliation_transient_failure',
                    extra={
                        'max_tokens': max_tokens,
                        'overwrite_existing': overwrite_existing,
                        'error': str(exc),
                    },
                )
                raise TransientReconciliationError from exc
            raise

    async def __aexit__(self, exc_type, exc_value, traceback):
        if _env_flag('SANDBOX_PAUSE_ON_SHUTDOWN'):
            await self._pause_sandboxes()

        await get_license_service().stop()
        from server.services.keycloak_sign_in_events import (
            stop_keycloak_sign_in_event_sync,
        )

        await stop_keycloak_sign_in_event_sync()

        try:
            svc = get_analytics_service()
            if svc is not None:
                await _shutdown_analytics(svc)
        except Exception:
            logger.exception('Error shutting down analytics service', stack_info=True)

        # Release long-lived database resources: the GCP Cloud SQL connector
        # (background cert-refresh tasks + aiohttp ClientSession) and the
        # SQLAlchemy async engine's pool. Without this, every worker respawn
        # leaves the connector's tasks running on the previous event loop.
        try:
            from openhands.app_server.config import get_global_config

            await get_global_config().db_session.close()
        except Exception:
            logger.exception('Error closing DB session injector', stack_info=True)

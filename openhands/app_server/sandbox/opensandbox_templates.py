"""Keeps a tested template built for every OpenSandbox sandbox spec.

A template is a golden snapshot of an agent server that has booted and waits for
its config. It holds the app's public key, so only this app can claim a sandbox
restored from it.

The fingerprint of a template is a hash of its whole build request. A spec needs
a new template when none has the fingerprint its build would have now: after an
edit, an upgrade that brings a new agent server image, or a new app secret. New
sandboxes use the spec's previous template until the new one has passed its test.
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import base62
import httpx
from opensandbox import Sandbox
from opensandbox.exceptions import SandboxException
from opensandbox.models.templates import (
    CreateTemplateRequest,
    TemplateFilter,
    TemplatePhase,
    TemplateReadiness,
)
from procrastinate import Blueprint
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.agent_server_init import (
    init_signing_keys,
    initialize_agent_server,
    wait_until_dormant,
)
from openhands.app_server.sandbox.opensandbox_api import (
    MANAGED_METADATA_KEY,
    OpenSandboxApi,
    is_busy,
    is_not_found,
)
from openhands.app_server.sandbox.opensandbox_sandbox_spec_service import (
    AGENT_SERVER_START_COMMAND,
    DEFAULT_AGENT_SERVER_PORT,
    OpenSandboxRuntime,
)
from openhands.app_server.sandbox.opensandbox_spec_store import (
    StoredOpenSandboxSpec,
    StoredOpenSandboxTemplate,
    TemplateState,
    ensure_default_spec,
    list_specs,
    list_templates,
)
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.docker_utils import sandbox_url_for_app_server

_logger = logging.getLogger(__name__)

# The VM's kernel assumes 1500 bytes, but many cluster networks carry less (GKE 1460,
# overlays about 1450). Connections to some servers then hang after the handshake.
TEMPLATE_START_COMMAND = (
    f'echo 1400 > /sys/class/net/eth0/mtu && {AGENT_SERVER_START_COMMAND}'
)
REBUILD_HINT = 'OpenHands builds a new one within a few minutes.'
BUILD_TIMEOUT = timedelta(minutes=45)
# A replaced template is kept this long, because a start may have just picked it
# and app servers of the previous release may still use it during a deploy.
KEEP_REPLACED = timedelta(hours=1)
TEST_SANDBOX_LIFETIME = timedelta(minutes=10)
TEST_ATTEMPTS = 2
# A sync ends before the next one is due, which carries on where it stopped.
SYNC_SECONDS = 50
POLL_SECONDS = 3

opensandbox_templates = Blueprint()


@dataclass
class OpenSandboxTemplates:
    """Builds templates on one OpenSandbox server."""

    api: OpenSandboxApi
    # Where OpenSandbox stores them: oci://registry/repository or s3://bucket/prefix.
    publish: str
    sandbox_url_pattern: str
    jwt_service: JwtService

    def request_for(self, spec: StoredOpenSandboxSpec) -> CreateTemplateRequest:
        return CreateTemplateRequest(
            image=spec.image or get_agent_server_image(),
            publish=self.publish,
            # overlaybd loads blocks on demand and uploads only changed ones on
            # a pause. It needs a registry.
            format='overlaybd' if self.publish.startswith('oci://') else 'native',
            resource_limits={
                'cpu': spec.cpu,
                'memory': spec.memory,
                'disk': spec.disk,
            },
            entrypoint=['/bin/sh', '-c', TEMPLATE_START_COMMAND],
            env={
                'OH_DEFERRED_INIT': '1',
                **init_signing_keys(self.jwt_service)[0].template_env(),
            },
            readiness=TemplateReadiness(
                probe=f'tcp://127.0.0.1:{DEFAULT_AGENT_SERVER_PORT}', warmup_seconds=120
            ),
            metadata={MANAGED_METADATA_KEY: 'true'},
        )

    def fingerprint(self, spec: StoredOpenSandboxSpec) -> str:
        request = self.request_for(spec).model_dump_json(exclude_none=True)
        return hashlib.sha256(request.encode()).hexdigest()

    def newest_build(
        self,
        spec: StoredOpenSandboxSpec,
        templates: Sequence[StoredOpenSandboxTemplate],
    ) -> StoredOpenSandboxTemplate | None:
        """The last build of the spec as it is now. ``templates`` is newest first."""
        fingerprint = self.fingerprint(spec)
        return next((t for t in templates if t.fingerprint == fingerprint), None)

    def template_in_use(
        self,
        spec: StoredOpenSandboxSpec,
        templates: Sequence[StoredOpenSandboxTemplate],
    ) -> StoredOpenSandboxTemplate | None:
        """What new sandboxes of the spec start from. ``templates`` is newest first."""
        ready = [t for t in templates if t.state == TemplateState.READY]
        fingerprint = self.fingerprint(spec)
        return next(
            (t for t in ready if t.fingerprint == fingerprint),
            ready[0] if ready else None,
        )

    def unused(
        self,
        spec: StoredOpenSandboxSpec | None,
        templates: Sequence[StoredOpenSandboxTemplate],
        cutoff: datetime,
    ) -> list[StoredOpenSandboxTemplate]:
        """The spec's templates to delete. ``spec`` is None once it is deleted.

        A replaced template stays until ``cutoff`` has passed for it and for its
        replacement.
        """
        if spec is None:
            return list(templates)
        in_use = self.template_in_use(spec, templates)
        if in_use is None or in_use.state_changed_at >= cutoff:
            return []
        keep = (in_use, self.newest_build(spec, templates))
        return [
            template
            for template in templates
            if template not in keep and template.state_changed_at < cutoff
        ]

    async def ensure_build(
        self, session: AsyncSession, spec_name: str, rebuild: bool = False
    ) -> StoredOpenSandboxTemplate | None:
        """The build of the spec as it is now, started if there is none.

        ``rebuild`` starts another one even so, unless one is still running.
        Returns None when the spec no longer exists.
        """
        # The row lock keeps two callers from starting the same build.
        spec = await session.get(
            StoredOpenSandboxSpec,
            spec_name,
            with_for_update=True,
            populate_existing=True,
        )
        if spec is None:
            return None
        build = self.newest_build(spec, await list_templates(session, spec_name))
        if build and (build.state == TemplateState.BUILDING or not rebuild):
            return build
        async with self.api.manager() as manager:
            template = await manager.create_template(self.request_for(spec))
        now = datetime.now(UTC)
        build = StoredOpenSandboxTemplate(
            id=template.template_id,
            spec_name=spec_name,
            fingerprint=self.fingerprint(spec),
            state=TemplateState.BUILDING.value,
            created_at=now,
            state_changed_at=now,
        )
        session.add(build)
        await session.flush()
        _logger.info(
            'opensandbox_templates.build_started',
            extra={'spec_name': spec_name, 'template_id': build.id},
        )
        return build

    async def check_build(
        self, template_id: str, httpx_client: httpx.AsyncClient
    ) -> tuple[TemplateState, str | None]:
        """How a build stands, and why it failed. A finished one is tested first."""
        async with self.api.manager() as manager:
            template = await manager.get_template(template_id)
        if template.status.phase == TemplatePhase.FAILED:
            # OpenSandbox's message is only the exit code of the build pod.
            return TemplateState.FAILED, (
                f'OpenSandbox could not build the template: '
                f'{template.status.message or "no reason given"}. Check that the '
                f'image exists and that OpenSandbox can pull it. The log of the pod '
                f'{template_id}-build-1 has the reason.'
            )
        if template.status.phase != TemplatePhase.SUCCEEDED:
            return TemplateState.BUILDING, None
        for attempt in range(1, TEST_ATTEMPTS + 1):
            try:
                await self._test(template_id, httpx_client)
                break
            except SandboxError as exc:
                if attempt == TEST_ATTEMPTS:
                    return TemplateState.FAILED, str(exc.detail)
            except SandboxException as exc:
                if is_busy(exc):
                    # No node has room for the test now.
                    return TemplateState.BUILDING, None
                if attempt == TEST_ATTEMPTS:
                    return TemplateState.FAILED, str(exc)
        return TemplateState.READY, None

    async def _test(self, template_id: str, httpx_client: httpx.AsyncClient) -> None:
        """Start a sandbox from the template and claim its agent server."""
        sandbox = await Sandbox.create_from_template(
            template_id,
            timeout=TEST_SANDBOX_LIFETIME,
            metadata={MANAGED_METADATA_KEY: 'true'},
            connection_config=self.api.connection_config(),
            skip_health_check=True,
        )
        try:
            url = sandbox_url_for_app_server(
                self.sandbox_url_pattern.format(
                    sandbox_id=sandbox.id, port=DEFAULT_AGENT_SERVER_PORT
                )
            )
            await wait_until_dormant(
                httpx_client, url, timeout_seconds=60, poll_interval=0.5
            )
            await initialize_agent_server(
                httpx_client,
                url,
                {
                    'session_api_keys': [_random_key()],
                    'secret_key': _random_key(),
                },
                self.jwt_service,
                template='The new template',
                rebuild_hint=REBUILD_HINT,
            )
        finally:
            with contextlib.suppress(SandboxException):
                await sandbox.kill()
            await sandbox.close()

    async def existing_ids(self) -> set[str]:
        """The templates OpenSandbox still has."""
        ids: set[str] = set()
        page = 1
        async with self.api.manager() as manager:
            while True:
                result = await manager.list_templates(
                    TemplateFilter(
                        metadata={MANAGED_METADATA_KEY: 'true'},
                        page=page,
                        page_size=200,
                    )
                )
                ids.update(template.template_id for template in result.template_infos)
                if not result.pagination.has_next_page:
                    return ids
                page += 1

    async def delete(self, template_id: str) -> None:
        """Delete a template. Sandboxes started from it keep working."""
        async with self.api.manager() as manager:
            try:
                await manager.delete_template(template_id)
            except SandboxException as exc:
                if not is_not_found(exc):
                    raise


def _random_key() -> str:
    return base62.encodebytes(os.urandom(32))


def get_opensandbox_templates() -> OpenSandboxTemplates | None:
    """The builder for the configured OpenSandbox server.

    None without one, and on the ``docker`` runtime, which has no templates.
    """
    from openhands.app_server.config import get_global_config
    from openhands.app_server.sandbox.opensandbox_sandbox_service import (
        OpenSandboxSandboxServiceInjector,
    )

    config = get_global_config()
    assert config.jwt is not None
    for provider in config.sandbox_providers:
        if (
            isinstance(provider, OpenSandboxSandboxServiceInjector)
            and provider.runtime == OpenSandboxRuntime.FAST_SANDBOX
        ):
            return OpenSandboxTemplates(
                api=provider.api,
                publish=provider.template_publish,
                sandbox_url_pattern=provider.sandbox_url_pattern,
                jwt_service=config.jwt.get_jwt_service(),
            )
    return None


@contextlib.asynccontextmanager
async def _db_session() -> AsyncIterator[AsyncSession]:
    """A session of its own, committed when the block ends."""
    from openhands.app_server.config import get_db_session

    async with get_db_session(InjectorState()) as session:
        yield session


@opensandbox_templates.periodic(cron='* * * * *')
@opensandbox_templates.task(
    name='sync',
    lock='opensandbox_templates:sync',
    queueing_lock='opensandbox_templates:sync',
)
async def sync(timestamp: int) -> None:
    """Start the builds that are due, finish the ones that are done, and clean up."""
    from openhands.app_server.config import get_httpx_client

    templates = get_opensandbox_templates()
    if templates is None:
        return
    deadline = time.monotonic() + SYNC_SECONDS
    await _forget_lost_templates(templates)
    await _start_builds(templates)
    async with get_httpx_client(InjectorState()) as httpx_client:
        while await _finish_builds(templates, httpx_client):
            if time.monotonic() > deadline:
                break
            await asyncio.sleep(POLL_SECONDS)
    await _delete_unused(templates)


async def _forget_lost_templates(templates: OpenSandboxTemplates) -> None:
    """Drop the templates OpenSandbox no longer has, so they are built again."""
    # Read the rows first: a build that starts meanwhile is then not in them.
    async with _db_session() as session:
        known = {template.id for template in await list_templates(session)}
    lost = known - await templates.existing_ids() if known else set()
    if not lost:
        return
    _logger.warning('opensandbox_templates.lost', extra={'template_ids': sorted(lost)})
    async with _db_session() as session:
        await session.execute(
            delete(StoredOpenSandboxTemplate).where(
                StoredOpenSandboxTemplate.id.in_(lost)
            )
        )


async def _start_builds(templates: OpenSandboxTemplates) -> None:
    async with _db_session() as session:
        await ensure_default_spec(session)
        names = [spec.name for spec in await list_specs(session)]
    for name in names:
        try:
            async with _db_session() as session:
                await templates.ensure_build(session, name)
        except SandboxException:
            # The next sync tries again. One bad spec must not stop the others.
            _logger.exception(
                'opensandbox_templates.build_not_started', extra={'spec_name': name}
            )


async def _finish_builds(
    templates: OpenSandboxTemplates, httpx_client: httpx.AsyncClient
) -> bool:
    """Record the builds that are done. Returns whether any is still running."""
    async with _db_session() as session:
        building = [
            (template.id, template.spec_name, template.created_at)
            for template in await list_templates(session)
            if template.state == TemplateState.BUILDING
        ]
    unfinished = False
    for template_id, spec_name, created_at in building:
        try:
            state, error = await templates.check_build(template_id, httpx_client)
        except SandboxException:
            _logger.exception(
                'opensandbox_templates.check_failed',
                extra={'spec_name': spec_name, 'template_id': template_id},
            )
            state, error = TemplateState.BUILDING, None
        if state == TemplateState.BUILDING:
            if datetime.now(UTC) - created_at < BUILD_TIMEOUT:
                unfinished = True
                continue
            state, error = TemplateState.FAILED, 'The build took too long.'
        async with _db_session() as session:
            template = await session.get(StoredOpenSandboxTemplate, template_id)
            if template is not None:
                template.state = state.value
                template.error = error
                template.state_changed_at = datetime.now(UTC)
        _logger.log(
            logging.INFO if state == TemplateState.READY else logging.ERROR,
            f'opensandbox_templates.build_{state.value}',
            extra={
                'spec_name': spec_name,
                'template_id': template_id,
                'error': error,
            },
        )
    return unfinished


async def _delete_unused(templates: OpenSandboxTemplates) -> None:
    """Delete replaced templates, and those of deleted specs."""
    cutoff = datetime.now(UTC) - KEEP_REPLACED
    async with _db_session() as session:
        specs = {spec.name: spec for spec in await list_specs(session)}
        by_spec: dict[str, list[StoredOpenSandboxTemplate]] = {}
        for row in await list_templates(session):
            by_spec.setdefault(row.spec_name, []).append(row)
        unused = [
            row.id
            for name, rows in by_spec.items()
            for row in templates.unused(specs.get(name), rows, cutoff)
        ]
    for template_id in unused:
        await templates.delete(template_id)
        async with _db_session() as session:
            await session.execute(
                delete(StoredOpenSandboxTemplate).where(
                    StoredOpenSandboxTemplate.id == template_id
                )
            )

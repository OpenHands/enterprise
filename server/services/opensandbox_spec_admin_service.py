"""Edits the OpenSandbox sandbox specs, for the admin API.

It has the methods of ``WarmRuntimeAdminService`` and answers in runtime-api's
shapes, so the routes in ``server.routes.warm_runtimes`` serve both providers.
A test of an OpenSandbox spec is the build of its template, which ends with
starting a sandbox from it.
"""

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any

from opensandbox.exceptions import SandboxApiException, SandboxException
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.sandbox.opensandbox_spec_store import (
    DEFAULT_CPU,
    DEFAULT_DISK,
    DEFAULT_MEMORY,
    DEFAULT_SPEC_NAME,
    StoredOpenSandboxSpec,
    StoredOpenSandboxTemplate,
    TemplateState,
    ensure_default_spec,
    list_specs,
    list_templates,
)
from openhands.app_server.sandbox.opensandbox_templates import (
    OpenSandboxTemplates,
    get_opensandbox_templates,
)
from server.services.warm_runtime_admin_service import WarmRuntimeAdminError

SessionMaker = Callable[..., AbstractAsyncContextManager[AsyncSession]]

_SUPPORTED_FIELDS = {'image', 'working_dir', 'environment', 'resources'}
_QUANTITY_PATTERNS = {
    'cpu': re.compile(r'[1-9]\d*'),
    'memory': re.compile(r'[1-9]\d*(Mi|Gi)'),
    'ephemeral_storage': re.compile(r'[1-9]\d*(Mi|Gi)'),
}
_RUNTIME_STATUS = {
    TemplateState.BUILDING: 'starting',
    TemplateState.READY: 'running',
    TemplateState.FAILED: 'failed',
}


def _refuse_unsupported(config: dict[str, Any]) -> None:
    """Refuse a setting OpenSandbox would ignore, rather than drop it."""
    unsupported = [
        field
        for field, value in config.items()
        if field not in _SUPPORTED_FIELDS and value not in (None, [], '', False)
    ]
    if (config.get('resources') or {}).get('requests'):
        unsupported.append('resources.requests')
    if unsupported:
        raise WarmRuntimeAdminError(
            422, f'OpenSandbox specs do not support: {", ".join(sorted(unsupported))}'
        )


def _size(config: dict[str, Any]) -> dict[str, str]:
    limits = (config.get('resources') or {}).get('limits') or {}
    for field, pattern in _QUANTITY_PATTERNS.items():
        value = limits.get(field)
        if value and not pattern.fullmatch(value):
            example = '2' if field == 'cpu' else '4Gi'
            raise WarmRuntimeAdminError(
                422, f'Invalid {field} {value!r}. Use a value like {example}.'
            )
    return {
        'cpu': limits.get('cpu') or DEFAULT_CPU,
        'memory': limits.get('memory') or DEFAULT_MEMORY,
        'disk': limits.get('ephemeral_storage') or DEFAULT_DISK,
    }


def _provider_error(exc: SandboxException) -> WarmRuntimeAdminError:
    if isinstance(exc, SandboxApiException) and exc.status_code in (400, 422):
        return WarmRuntimeAdminError(422, f'OpenSandbox refused the spec: {exc}')
    return WarmRuntimeAdminError(502, f'Could not build with OpenSandbox: {exc}')


class OpenSandboxSpecAdminService:
    def __init__(
        self,
        templates: OpenSandboxTemplates,
        session_maker: SessionMaker,
    ) -> None:
        self._templates = templates
        self._session_maker = session_maker

    def _build(
        self,
        spec: StoredOpenSandboxSpec,
        templates: list[StoredOpenSandboxTemplate],
    ) -> dict[str, Any] | None:
        """How the build of the spec as it is now stands. None before it starts."""
        build = self._templates.newest_build(spec, templates)
        if build is None:
            return None
        in_use = self._templates.template_in_use(spec, templates)
        changed_at: datetime = build.state_changed_at
        return {
            'id': build.id,
            'state': build.state,
            'error': build.error,
            'state_changed_at': changed_at,
            'sandboxes_use': None
            if in_use is None
            else 'this'
            if in_use.id == build.id
            else 'previous',
        }

    def _config(
        self,
        spec: StoredOpenSandboxSpec,
        templates: list[StoredOpenSandboxTemplate],
    ) -> dict[str, Any]:
        return {
            'name': spec.name,
            'image': spec.image,
            'working_dir': spec.working_dir,
            'environment': spec.environment,
            'resources': {
                'limits': {
                    'cpu': spec.cpu,
                    'memory': spec.memory,
                    'ephemeral_storage': spec.disk,
                }
            },
            'source': 'built_in' if spec.name == DEFAULT_SPEC_NAME else 'db',
            'build': self._build(spec, templates),
        }

    async def list_configs(self) -> list[dict[str, Any]]:
        async with self._session_maker() as session:
            await ensure_default_spec(session)
            await session.commit()
            templates = await list_templates(session)
            return [
                self._config(spec, [t for t in templates if t.spec_name == spec.name])
                for spec in await list_specs(session)
            ]

    async def save_config(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        """Save the spec and start its build. Nothing is saved if that fails."""
        _refuse_unsupported(config)
        values = {
            'image': config.get('image'),
            'working_dir': config['working_dir'],
            'environment': config.get('environment') or {},
            **_size(config),
        }
        async with self._session_maker() as session:
            spec = await session.get(StoredOpenSandboxSpec, name)
            if spec is None:
                spec = StoredOpenSandboxSpec(name=name)
                session.add(spec)
            for field, value in values.items():
                setattr(spec, field, value)
            await session.flush()
            try:
                await self._templates.ensure_build(session, name)
            except SandboxException as exc:
                raise _provider_error(exc) from exc
            await session.commit()
            return self._config(spec, await list_templates(session, name))

    async def list_egress_groups(self) -> list[str] | None:
        """None: OpenSandbox cannot limit a sandbox to an egress group."""
        return None

    async def delete_config(self, name: str) -> None:
        """Delete the spec. The worker deletes its templates."""
        if name == DEFAULT_SPEC_NAME:
            raise WarmRuntimeAdminError(409, 'The default spec cannot be deleted.')
        async with self._session_maker() as session:
            spec = await session.get(StoredOpenSandboxSpec, name)
            if spec is not None:
                await session.delete(spec)
                await session.commit()

    async def start_test(
        self, name: str, config: dict[str, Any], rebuild: bool = False
    ) -> str:
        """The id of the spec's build. ``rebuild`` starts another one."""
        async with self._session_maker() as session:
            try:
                build = await self._templates.ensure_build(session, name, rebuild)
            except SandboxException as exc:
                raise _provider_error(exc) from exc
            if build is None:
                raise WarmRuntimeAdminError(404, f'Sandbox spec "{name}" not found')
            await session.commit()
            return build.id

    async def get_test(self, test_id: str) -> dict[str, Any]:
        async with self._session_maker() as session:
            build = await session.get(StoredOpenSandboxTemplate, test_id)
        if build is None:
            raise WarmRuntimeAdminError(404, 'Test not found')
        return {
            'runtime_id': build.id,
            'warm_runtime_config_name': build.spec_name,
            'status': _RUNTIME_STATUS[TemplateState(build.state)],
            'status_detail': build.error,
        }

    async def stop_test(self, runtime_id: str) -> None:
        """A build runs to its end: new sandboxes need its template."""


def get_opensandbox_spec_admin(
    session_maker: SessionMaker,
) -> OpenSandboxSpecAdminService | None:
    """None when the deployment has no OpenSandbox that builds templates."""
    templates = get_opensandbox_templates()
    return OpenSandboxSpecAdminService(templates, session_maker) if templates else None

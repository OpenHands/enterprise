"""Client for runtime-api's warm runtime config endpoints.

Authenticates with the same ``X-API-Key`` used for sandbox creation, which
runtime-api accepts for managing warm runtime configs. The same key starts and
stops the sandbox that tests a config.
"""

import os
import uuid
from typing import Any

import httpx

from openhands.app_server.sandbox.sandbox_spec_models import (
    DEFAULT_FS_GROUP,
    DEFAULT_RUN_AS_GROUP,
    DEFAULT_RUN_AS_USER,
)

REQUEST_TIMEOUT_SECONDS = 15.0

# Session ids of the sandboxes started to test a config. No other sandbox has
# an id of this form, so a test id can never name a user's sandbox.
TEST_ID_PATTERN = r'^spec-test-[0-9a-f]{32}$'


class WarmRuntimeAdminError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _detail_text(response: httpx.Response) -> str:
    try:
        body = response.json()
        # runtime-api reports its own errors under ``error``.
        detail = body.get('detail') or body.get('error')
    except ValueError:
        detail = None
    if isinstance(detail, list):
        return '; '.join(
            f'{".".join(str(p) for p in item.get("loc", [])[1:])}: {item.get("msg")}'
            for item in detail
        )
    return str(detail) if detail else response.text[:200]


class WarmRuntimeAdminService:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = os.environ.get('SANDBOX_REMOTE_RUNTIME_API_URL', '').rstrip('/')
        api_key = os.environ.get('SANDBOX_API_KEY')
        if not url or not api_key:
            raise WarmRuntimeAdminError(
                503,
                'runtime-api is not configured '
                '(SANDBOX_REMOTE_RUNTIME_API_URL / SANDBOX_API_KEY).',
            )
        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                response = await client.request(
                    method, f'{url}{path}', headers={'X-API-Key': api_key}, **kwargs
                )
        except httpx.HTTPError as exc:
            raise WarmRuntimeAdminError(
                502, f'Could not reach runtime-api: {exc.__class__.__name__}'
            ) from exc
        if response.is_success:
            return response
        # runtime-api answers 400 for a value it rejects, such as a resource
        # quantity it cannot parse.
        if response.status_code in (400, 404, 422):
            raise WarmRuntimeAdminError(response.status_code, _detail_text(response))
        raise WarmRuntimeAdminError(
            502,
            f'runtime-api returned {response.status_code}: {_detail_text(response)}',
        )

    async def list_configs(self) -> list[dict[str, Any]]:
        response = await self._request('GET', '/api/warm-runtime-configs')
        return response.json()['configs']

    async def save_config(self, name: str, config: dict[str, Any]) -> dict[str, Any]:
        response = await self._request(
            'PUT', f'/api/admin/warm-runtime-configs/{name}', json=config
        )
        return response.json()

    async def list_egress_groups(self) -> list[str] | None:
        """The egress groups runtime-api may label sandboxes with (PRD-224).

        None when runtime-api has no egress group endpoint: that version would
        drop a spec's group, so callers must not save or start one.
        """
        try:
            response = await self._request('GET', '/api/egress-groups')
        except WarmRuntimeAdminError as exc:
            if exc.status_code == 404:
                return None
            raise
        return list(response.json().get('groups') or [])

    async def delete_config(self, name: str) -> None:
        await self._request('DELETE', f'/api/admin/warm-runtime-configs/{name}')

    async def start_test(
        self, name: str, config: dict[str, Any], rebuild: bool = False
    ) -> str:
        """Start a sandbox from the saved config and return the id to poll.

        ``rebuild`` is for OpenSandbox. Every test here starts a new sandbox.
        """
        test_id = f'spec-test-{uuid.uuid4().hex}'
        try:
            await self._request(
                'POST',
                '/start',
                json={
                    'image': config['image'],
                    'working_dir': config['working_dir'],
                    'environment': config['environment'],
                    'session_id': test_id,
                    'warm_runtime_config_name': name,
                    # What a conversation's sandbox is started with. The
                    # config's own values, when it has them, replace these.
                    'run_as_user': DEFAULT_RUN_AS_USER,
                    'run_as_group': DEFAULT_RUN_AS_GROUP,
                    'fs_group': DEFAULT_FS_GROUP,
                },
            )
        except WarmRuntimeAdminError as exc:
            # A fuse-mount config holds /start open until its pod is up. The
            # runtime exists by then, so it is polled like any other.
            if not isinstance(exc.__cause__, httpx.ReadTimeout):
                raise
        return test_id

    async def get_test(self, test_id: str) -> dict[str, Any]:
        response = await self._request('GET', f'/sessions/{test_id}')
        return response.json()

    async def stop_test(self, runtime_id: str) -> None:
        await self._request('POST', '/stop', json={'runtime_id': runtime_id})


warm_runtime_admin_service = WarmRuntimeAdminService()

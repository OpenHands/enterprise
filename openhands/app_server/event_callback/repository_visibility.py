import asyncio
import base64
import json
import logging
import os
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.config import get_sandbox_service
from openhands.app_server.event_callback import workspace_git_scan
from openhands.app_server.integrations.github.github_service import GitHubService
from openhands.app_server.integrations.provider import ProviderType
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import (
    USER_CONTEXT_ATTR,
    SandboxUserContext,
)
from server.auth.access_levels import FULL_ACCESS, has_scope
from server.constants import DEPLOYMENT_MODE
from server.services.secret_lookup_service import (
    is_active_org_member,
    user_auth_for_org,
)

_logger = logging.getLogger(__name__)
_SIGNING_KEY = 'WORKSPACE_GIT_VISIBILITY_SIGNING_KEY'
_slots = asyncio.Semaphore(8)
_MAX_PENDING = 256
_active: set[str] = set()
_WRITE = """
import os, secrets, sys
root = os.open('/var/openhands', os.O_DIRECTORY | os.O_NOFOLLOW)
name = '.repository-visibility-' + secrets.token_hex(12)
os.umask(0o022)
fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644, dir_fd=root)
try:
    with os.fdopen(fd, 'w') as out:
        out.write(sys.argv[1])
    os.replace(name, 'repository-visibility.json', src_dir_fd=root, dst_dir_fd=root)
except OSError:
    os.unlink(name, dir_fd=root)
    raise
"""


def enabled() -> bool:
    return DEPLOYMENT_MODE == 'cloud' and bool(os.getenv(_SIGNING_KEY))


def _sign(runtime_id: str, observations: list[dict[str, str]]) -> str:
    key = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(os.environ[_SIGNING_KEY], validate=True)
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    payload = {
        'schema_version': 1,
        'runtime_id': runtime_id,
        'observations': observations,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    return json.dumps(
        {
            'payload': payload,
            'public_key': base64.b64encode(public).decode(),
            'signature': base64.b64encode(key.sign(encoded)).decode(),
        },
        separators=(',', ':'),
    )


async def _observations(
    service: GitHubService, names: list[str]
) -> list[dict[str, str]]:
    params, fields, variables = [], [], {}
    for i, name in enumerate(names):
        variables[f'o{i}'], variables[f'n{i}'] = name.split('/')
        params.append(f'$o{i}:String!,$n{i}:String!')
        fields.append(
            f'r{i}:repository(owner:$o{i},name:$n{i}){{databaseId nameWithOwner visibility}}'
        )
    query = 'query(' + ','.join(params) + '){' + ' '.join(fields) + '}'
    response = await service.execute_graphql_query(query, variables, allow_partial=True)
    data = response.get('data') or {}
    failed = set()
    for error in response.get('errors') or []:
        if not isinstance(error, dict) or not error.get('path'):
            return []
        failed.add(error['path'][0])
    observed_at = datetime.now(UTC).isoformat()
    result = []
    for i, name in enumerate(names):
        repo = data.get(f'r{i}')
        if f'r{i}' in failed or not isinstance(repo, dict):
            continue
        visibility, repo_id = repo.get('visibility'), repo.get('databaseId')
        if (
            visibility not in ('PUBLIC', 'PRIVATE', 'INTERNAL')
            or type(repo_id) is not int
            or repo_id <= 0
            or not isinstance(repo.get('nameWithOwner'), str)
            or repo['nameWithOwner'].lower() != name
        ):
            continue
        result.append(
            {
                'host': 'github.com',
                'repository': name,
                'provider_repository_id': str(repo_id),
                'visibility': visibility.lower(),
                'observed_at': observed_at,
            }
        )
    return result


async def _run(client: httpx.AsyncClient, script: str, *args: str) -> str:
    command = shlex.join(['python3', '-I', '-S', '-c', script, *args])
    async with client.stream(
        'POST',
        'api/bash/execute_bash_command',
        json={'command': command, 'timeout': 4},
    ) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > 32768:
                raise ValueError('Oversized sandbox response')
            body.extend(chunk)
    output = json.loads(body)
    if output.get('exit_code') != 0:
        raise ValueError('Sandbox command failed')
    return output.get('stdout') or ''


async def _workspace(
    client: httpx.AsyncClient, runtime_id: str, github: GitHubService
) -> None:
    script = await asyncio.to_thread(Path(workspace_git_scan.__file__).read_text)
    names = json.loads(await _run(client, script))
    if (
        not isinstance(names, list)
        or len(names) > workspace_git_scan.MAX_REPOSITORIES
        or not all(
            isinstance(n, str)
            and workspace_git_scan.GITHUB_REPOSITORY.fullmatch(n)
            and n.split('/')[1] not in {'.', '..'}
            for n in names
        )
    ):
        raise ValueError('Invalid checkout list')
    repositories = sorted({n.lower() for n in names})
    if repositories:
        observations = await _observations(github, repositories)
        await _run(client, _WRITE, _sign(runtime_id, observations))


async def _record(info: AppConversationInfo, owner: str) -> None:
    state = InjectorState()
    setattr(
        state,
        USER_CONTEXT_ATTR,
        SandboxUserContext(user_id=owner, sandbox_id=info.sandbox_id),
    )
    async with get_sandbox_service(state) as sandbox:
        if not isinstance(sandbox, RemoteSandboxService):
            return
        stored = await sandbox.get_sandbox_record(info.sandbox_id)
        if (
            not stored
            or stored.id != info.sandbox_id
            or stored.created_by_user_id != owner
            or not stored.credential_org_id
            or (
                stored.sandbox_permission_level != FULL_ACCESS
                and not has_scope(stored.sandbox_permission_level, 'git:read')
            )
        ):
            return
        runtime = await sandbox._get_runtime(info.sandbox_id)
    runtime_id = runtime.get('runtime_id')
    if (
        runtime.get('session_id') != info.sandbox_id
        or runtime.get('status') != 'running'
        or runtime.get('use_fuse_mount')
        or runtime.get('degraded')
        or not isinstance(runtime_id, str)
        or not re.fullmatch('[a-z0-9]{8,40}', runtime_id)
        or not runtime.get('url')
        or not runtime.get('session_api_key')
    ):
        return
    if not await is_active_org_member(owner, stored.credential_org_id):
        return
    auth = await user_auth_for_org(owner, stored.credential_org_id)
    context = AuthUserContext(user_auth=auth)
    provider_id = (
        info.git_provider_id if info.git_provider == ProviderType.GITHUB else None
    )
    handler = await context.get_provider_handler(provider_id)
    if ProviderType.GITHUB not in handler.provider_tokens:
        return
    github = handler.get_service(ProviderType.GITHUB)
    if (
        not isinstance(github, GitHubService)
        or github.web_host != 'github.com'
        or github.GRAPHQL_URL != 'https://api.github.com/graphql'
        or not github.token
    ):
        return
    async with httpx.AsyncClient(
        base_url=runtime['url'],
        headers={'X-Session-API-Key': runtime['session_api_key']},
        timeout=5,
    ) as client:
        await _workspace(client, runtime_id, github)


async def record(info: AppConversationInfo) -> None:
    owner = info.created_by_user_id
    if (
        not enabled()
        or not owner
        or info.parent_conversation_id
        or info.sandbox_id in _active
        or len(_active) >= _MAX_PENDING
    ):
        return
    _active.add(info.sandbox_id)
    try:
        async with asyncio.timeout(12), _slots:
            await _record(info, owner)
    except Exception as exc:
        _logger.warning('workspace_git_visibility_failed type=%s', type(exc).__name__)
    finally:
        _active.discard(info.sandbox_id)

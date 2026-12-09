"""API routes for the Agent Canvas Apps approved for an organization (OHE-3773).

An instance Super Admin approves an app for an organization from a Git source.
The server fetches it once and stores the manifest and entrypoint of that exact
commit, so members only ever load the approved code. Every member can list the
organization's apps and switch each one on or off for themselves. Removing an
app also switches it off for every member. An app can store small
JSON values for each member and for the whole organization; every member reads
the organization's, only its admins write them. They outlive the app's removal,
so approving it again from the same source keeps them.

The paths and payloads mirror the agent-server's ``/api/canvas-extensions`` so
Agent Canvas uses one contract for both backends. An app that declares a
managed backend is refused: there is no agent-server here to run it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ValidationError

from openhands.agent_server.canvas_extensions.installed import (
    CanvasExtensionInstallationInterface,
)
from openhands.agent_server.canvas_extensions.manifest import (
    MANIFEST_FILENAME,
    CanvasExtensionManifest,
    resolve_entrypoint,
)
from openhands.agent_server.canvas_extensions_router import (
    InstallCanvasExtensionRequest,
    InstalledCanvasExtensionResponse,
    InstalledCanvasExtensionsListResponse,
    UninstallCanvasExtensionResponse,
    UpdateCanvasExtensionStateRequest,
    UpdateCanvasExtensionStateResponse,
)
from openhands.agent_server.utils import utc_now
from openhands.app_server.app_conversation.skill_loader import (
    _split_git_url_source,
)
from openhands.app_server.config import depends_user_context
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.user.skills_router import (
    _FULL_SHA_RE,
    _cleanup_clone_dir,
    _clone_marketplace_repo,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user_auth import (
    get_user_auth,
    get_user_id,
    reject_service_account,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.auth.org_context import REJECT_X_ORG_ID_PATH_MISMATCH
from server.services.feature_flag_service import feature_flag_service
from storage.org_canvas_app import StoredOrgCanvasApp
from storage.org_canvas_app_storage_store import (
    OrgCanvasAppStorageFullError,
    OrgCanvasAppStorageKeyNotFoundError,
    OrgCanvasAppStorageStore,
)
from storage.org_canvas_app_store import (
    OrgCanvasAppAlreadyExistsError,
    OrgCanvasAppNotFoundError,
    OrgCanvasAppStore,
)
from storage.org_store import OrgStore

# The largest entrypoint an app may ship. Agent Canvas imports the whole file
# into the page, and it is stored in the database.
MAX_BUNDLE_BYTES = 16 * 1024 * 1024

# The largest value an app may store under one key, JSON-encoded as UTF-8.
MAX_STORAGE_VALUE_BYTES = 1024 * 1024

# A storage key: segments of letters, digits, '.', '_' and '-' joined by '/'.
_STORAGE_KEY = re.compile(r'[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*')
MAX_STORAGE_KEY_LENGTH = 256
# Agent Canvas's local backend saves a segment as '<segment>.json', which must
# fit a 255-byte file name, so a key stored here also works there. For the same
# reason only the last segment may end in '.json': key 'a' is the file 'a.json'
# there, so key 'a.json/b' could not sit next to it.
MAX_STORAGE_KEY_SEGMENT_LENGTH = 250

user_context_dependency = depends_user_context()


async def validate_canvas_apps_enabled(
    request: Request, org_id: UUID, user_id: str | None = Depends(get_user_id)
) -> None:
    """Reject every route unless a Super Admin turned Agent Canvas Apps on.

    The ENABLE_CANVAS_APPS flag is evaluated for the path's organization and
    the caller (id and email), so its include and exclude rules can turn Apps
    on for some organizations (or users) only.
    """
    email = await (await get_user_auth(request)).get_user_email()
    if not await feature_flag_service.resolve(
        'ENABLE_CANVAS_APPS', user_id=user_id, org_id=str(org_id), email=email
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Agent Canvas Apps are not turned on for this organization.',
        )


org_canvas_apps_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org Canvas Apps'],
    dependencies=[
        REJECT_X_ORG_ID_PATH_MISMATCH,
        Depends(validate_canvas_apps_enabled),
    ],
)


@dataclass
class _FetchedApp:
    manifest: CanvasExtensionManifest
    bundle: bytes
    resolved_ref: str


def _carries_credentials(source: str) -> bool:
    """Whether an http(s) source embeds a username, which may be a token.

    Every member reads the stored source, so it must not hold one.
    """
    return source.startswith(('http://', 'https://')) and '@' in urlparse(source).netloc


# An App runs with the session of whoever opens it, so it is installed only
# from a listed <host>/<owner>/<repo>, at one of its branches (or tags): only
# the repository's maintainers can push those. A commit SHA is refused: the host
# serves any commit of the repository's network by SHA, a fork's pull request
# included. git clone --branch resolves branches and tags only.
DEFAULT_ALLOWED_APP_SOURCES = 'github.com/OpenHands/extensions'
_SOURCE_PREFIX_HOSTS = {
    'github:': 'github.com',
    'gitlab:': 'gitlab.com',
    'bitbucket:': 'bitbucket.org',
}


def _canonical_source(source: str) -> str | None:
    """``<host>/<owner>/<repo>`` in lower case, or None for a source with no host."""
    s = source.strip()
    prefix = next((p for p in _SOURCE_PREFIX_HOSTS if s.startswith(p)), None)
    split = (
        (_SOURCE_PREFIX_HOSTS[prefix], s[len(prefix) :])
        if prefix
        else _split_git_url_source(s)
    )
    if split is None:
        return None
    host, path = split
    path = path.strip('/').removesuffix('.git')
    return f'{host}/{path}'.lower() if path else None


def _allowed_app_sources() -> list[str]:
    """The repositories Apps may be installed from."""
    entries = os.getenv('CANVAS_APPS_ALLOWED_SOURCES', DEFAULT_ALLOWED_APP_SOURCES)
    return [e.strip().lower() for e in entries.split(',') if e.strip()]


def _entrypoint_paths(clone_dir: Path, repo_path: str | None) -> list[str]:
    """The entrypoint the manifest names, as a path in the repository.

    Empty when the manifest cannot be read: ``_read_package`` then reports why.
    """
    package_dir = clone_dir / repo_path if repo_path else clone_dir
    try:
        # Not load_from_dir: it requires the entrypoint, which is not fetched yet.
        manifest = CanvasExtensionManifest.model_validate_json(
            (package_dir / MANIFEST_FILENAME).read_text()
        )
    except (ValidationError, ValueError, OSError):
        return []
    entrypoint = PurePosixPath(manifest.entrypoint).as_posix()
    return ['/'.join(p for p in (repo_path, entrypoint) if p)]


async def _fetch_app_source(
    registration: MarketplaceRegistration, user_context: UserContext
) -> tuple[Path | None, str]:
    """Fetch the manifest and the entrypoint it names, and nothing else.

    The repository root comes back, with the commit in its git data: the path
    is resolved inside it and the commit is read from it.
    """
    manifest_path = '/'.join(
        p for p in (registration.repo_path, MANIFEST_FILENAME) if p
    )
    return await _clone_marketplace_repo(
        registration.model_copy(update={'repo_path': None}),
        user_context,
        select=lambda path: path == manifest_path,
        expand=lambda root: _entrypoint_paths(root, registration.repo_path),
        max_file_bytes=MAX_BUNDLE_BYTES,
    )


def _read_package(clone_dir: Path, repo_path: str | None) -> _FetchedApp:
    """Validate the app package inside a clone and read what gets stored.

    Nothing outside the clone is read: the package directory, the manifest and
    the entrypoint must each resolve inside it, whatever symlinks it carries.
    """
    root = clone_dir.resolve()
    package_dir = (root / repo_path).resolve() if repo_path else root
    if not package_dir.is_relative_to(root) or not package_dir.is_dir():
        raise FileNotFoundError(repo_path)
    if not (package_dir / MANIFEST_FILENAME).resolve().is_relative_to(package_dir):
        raise ValueError('manifest resolves outside the app package')
    manifest = CanvasExtensionInstallationInterface.load_from_dir(package_dir)
    if manifest.backend is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Apps with a managed backend are not supported on this deployment.',
        )
    entrypoint = resolve_entrypoint(manifest, package_dir)
    # The clone's git data holds the authenticated remote URL, and every member
    # can download the bundle.
    if '.git' in (part.lower() for part in entrypoint.relative_to(root).parts):
        logger.warning(
            'Refused canvas app %r: its entrypoint %r points into the git data',
            manifest.name,
            manifest.entrypoint,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "The app entrypoint must not point into the repository's "
                '.git directory.'
            ),
        )
    if entrypoint.stat().st_size > MAX_BUNDLE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                'The app entrypoint is larger than '
                f'{MAX_BUNDLE_BYTES // (1024 * 1024)} MB.'
            ),
        )
    resolved_ref = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', 'HEAD'],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.strip()
    return _FetchedApp(
        manifest=manifest,
        bundle=entrypoint.read_bytes(),
        resolved_ref=resolved_ref,
    )


def _to_response(
    app: StoredOrgCanvasApp, enabled: bool
) -> InstalledCanvasExtensionResponse:
    """The app in the agent-server's shape, with ``enabled`` as the caller has it."""
    try:
        manifest = CanvasExtensionManifest.model_validate(app.manifest)
    except ValidationError:
        # A manifest stored under an earlier SDK release may no longer validate;
        # keep the rest of the organization's list readable.
        manifest = None
    return InstalledCanvasExtensionResponse(
        name=app.name,
        version=manifest.version if manifest else '',
        description=(manifest.description if manifest else None) or '',
        enabled=enabled,
        source=app.source,
        requested_ref=app.requested_ref,
        resolved_ref=app.resolved_ref,
        repo_path=app.repo_path,
        installed_at=app.installed_at.isoformat(),
        # The app lives in the database, not on a filesystem path.
        install_path='',
        manifest=manifest,
    )


@org_canvas_apps_router.get(
    '/{org_id}/canvas-extensions/installed',
    response_model=InstalledCanvasExtensionsListResponse,
)
async def list_org_canvas_apps(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> InstalledCanvasExtensionsListResponse:
    """List the organization's approved apps. Available to all org members.

    ``enabled`` is the caller's own setting for each app.
    """
    apps = await OrgCanvasAppStore(org_id).list_for(UUID(user_id))
    return InstalledCanvasExtensionsListResponse(
        canvas_extensions=[_to_response(app, enabled) for app, enabled in apps]
    )


@org_canvas_apps_router.post(
    '/{org_id}/canvas-extensions/install',
    response_model=InstalledCanvasExtensionResponse,
)
async def install_org_canvas_app(
    org_id: UUID,
    body: InstallCanvasExtensionRequest,
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
    user_context: UserContext = user_context_dependency,
) -> InstalledCanvasExtensionResponse:
    """Approve an app for the organization. Super Admin only.

    The source is fetched with the caller's Git provider connection and the
    commit it resolves to is what members load. The app starts switched off
    for everyone. 409 when the organization already has an app of that name:
    remove it first to approve another revision.
    """
    if await OrgStore.get_org_by_id(org_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Organization with id "{org_id}" not found',
        )
    try:
        registration = MarketplaceRegistration(
            name='canvas-app',
            source=body.source,
            ref=body.ref,
            repo_path=body.repo_path,
        )
    except ValidationError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Invalid source. Use 'github:owner/repo' or a Git URL, with an "
                'optional ref and a path inside the repository.'
            ),
        ) from None
    if _carries_credentials(registration.source):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                'The source must not contain credentials. Connect the Git '
                'provider to read a private repository.'
            ),
        )
    allowed = _allowed_app_sources()
    if _canonical_source(registration.source) not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                'Apps can only be installed from '
                + (', '.join(allowed) or 'no repository on this deployment')
                + '.'
            ),
        )
    if registration.ref and _FULL_SHA_RE.fullmatch(registration.ref):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Install from a branch or tag, not a commit.',
        )

    clone_dir, clone_error = await _fetch_app_source(registration, user_context)
    if clone_dir is None:
        if clone_error.startswith('File too large'):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    'The app entrypoint is larger than '
                    f'{MAX_BUNDLE_BYTES // (1024 * 1024)} MB.'
                ),
            )
        # The clone error can quote the authenticated URL, so it is not returned.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                'Could not read canvas extension source. Check the source and '
                'ref, and that your connected Git provider can read the repository.'
            ),
        )
    try:
        fetched = await asyncio.to_thread(
            _read_package, clone_dir, registration.repo_path
        )
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f'No {MANIFEST_FILENAME} found at the resolved location. Source '
                "plus Path must point at the app's own directory, not the "
                'repository root.'
            ),
        ) from None
    except (ValidationError, ValueError, OSError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Invalid canvas extension. Ensure the manifest is well-formed.',
        ) from None
    finally:
        _cleanup_clone_dir(clone_dir)

    app = StoredOrgCanvasApp(
        org_id=org_id,
        name=fetched.manifest.name,
        source=registration.source,
        requested_ref=registration.ref,
        resolved_ref=fetched.resolved_ref,
        repo_path=registration.repo_path,
        manifest=fetched.manifest.model_dump(mode='json'),
        installed_at=utc_now(),
    )
    try:
        await OrgCanvasAppStore(org_id).create(app, fetched.bundle)
    except OrgCanvasAppAlreadyExistsError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Canvas extension '{app.name}' is already installed. Uninstall "
                'it first to install another revision.'
            ),
        ) from None
    logger.info(
        'org_canvas_apps:installed',
        extra={
            'caller_user_id': user_id,
            'org_id': str(org_id),
            'app_name': app.name,
            'resolved_ref': app.resolved_ref,
        },
    )
    return _to_response(app, enabled=False)


@org_canvas_apps_router.patch(
    '/{org_id}/canvas-extensions/installed/{name}',
    response_model=UpdateCanvasExtensionStateResponse,
    dependencies=[Depends(reject_service_account)],
)
async def set_org_canvas_app_enabled(
    org_id: UUID,
    name: str,
    body: UpdateCanvasExtensionStateRequest,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> UpdateCanvasExtensionStateResponse:
    """Switch an approved app on or off for the caller only. Any org member."""
    try:
        await OrgCanvasAppStore(org_id).set_enabled(UUID(user_id), name, body.enabled)
    except OrgCanvasAppNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Canvas extension '{name}' is not installed",
        ) from None
    return UpdateCanvasExtensionStateResponse(name=name, enabled=body.enabled)


@org_canvas_apps_router.delete(
    '/{org_id}/canvas-extensions/installed/{name}',
    response_model=UninstallCanvasExtensionResponse,
)
async def uninstall_org_canvas_app(
    org_id: UUID,
    name: str,
    user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> UninstallCanvasExtensionResponse:
    """Remove an app from the organization. Super Admin only.

    This also switches it off for every member who had it on.
    """
    if not await OrgCanvasAppStore(org_id).delete(name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Canvas extension '{name}' is not installed",
        )
    logger.info(
        'org_canvas_apps:uninstalled',
        extra={'caller_user_id': user_id, 'org_id': str(org_id), 'app_name': name},
    )
    return UninstallCanvasExtensionResponse(
        message=f"Canvas extension '{name}' uninstalled"
    )


def _none_match(if_none_match: str, etag: str) -> bool:
    """Whether an If-None-Match value names the entity tag ``"<etag>"``.

    As Starlette's StaticFiles: ``*`` names anything, and ``W/"x"`` names
    ``"x"`` too.
    """
    if if_none_match.strip() == '*':
        return True
    tags = [tag.strip().removeprefix('W/') for tag in if_none_match.split(',')]
    return f'"{etag}"' in tags


def _cache_headers(sha256: str) -> dict[str, str]:
    return {'ETag': f'"{sha256}"', 'Cache-Control': 'private, no-cache'}


@org_canvas_apps_router.get('/{org_id}/canvas-extensions/installed/{name}/bundle')
async def get_org_canvas_app_bundle(
    org_id: UUID,
    name: str,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
    if_none_match: str | None = Header(default=None),
) -> Response:
    """Serve an approved app's stored entrypoint. Available to all org members.

    The ETag is the entrypoint's SHA-256. Browsers revalidate on every load
    and get 304 Not Modified while the app is unchanged. The URL names no
    revision, so the response is never ``immutable``.
    """
    store = OrgCanvasAppStore(org_id)
    sha256 = await store.get_bundle_sha256(name)
    bundle = None
    if sha256 is not None:
        if if_none_match is not None and _none_match(if_none_match, sha256):
            return Response(
                status_code=status.HTTP_304_NOT_MODIFIED,
                headers=_cache_headers(sha256),
            )
        bundle = await store.get_bundle(name)
    if bundle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Canvas extension '{name}' bundle not found",
        )
    # The ETag comes from the same read as the content, so they always agree.
    sha256, content = bundle
    return Response(
        content=content,
        media_type='text/javascript',
        headers=_cache_headers(sha256),
    )


StorageScope = Literal['user', 'org']


class CanvasAppStorageKeysResponse(BaseModel):
    keys: list[str]


class CanvasAppStorageValue(BaseModel):
    value: Any


class CanvasAppStorageKeyResponse(BaseModel):
    key: str


def _storage(
    org_id: UUID, name: str, scope: StorageScope, user_id: str
) -> OrgCanvasAppStorageStore:
    """The caller's own keys of the app, or the organization's."""
    return OrgCanvasAppStorageStore(
        org_id, name, UUID(user_id) if scope == 'user' else None
    )


async def require_storage_write(
    request: Request,
    org_id: UUID,
    scope: StorageScope = 'user',
    user_id: str | None = Depends(get_user_id),
) -> str:
    """Any member writes their own keys; only an org admin writes the org's."""
    permission = (
        Permission.VIEW_ORG_SETTINGS
        if scope == 'user'
        else Permission.EDIT_ORG_SETTINGS
    )
    return await require_permission(permission)(request, org_id, user_id)


def _check_storage_key(key: str) -> None:
    segments = key.split('/')
    if (
        len(key) > MAX_STORAGE_KEY_LENGTH
        or not _STORAGE_KEY.fullmatch(key)
        or any(
            segment in ('.', '..') or len(segment) > MAX_STORAGE_KEY_SEGMENT_LENGTH
            for segment in segments
        )
        or any(segment.endswith('.json') for segment in segments[:-1])
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f'Invalid key. Use 1 to {MAX_STORAGE_KEY_LENGTH} letters, digits, '
                "'.', '_', '-' and '/', with no empty, '.' or '..' segment and "
                f'at most {MAX_STORAGE_KEY_SEGMENT_LENGTH} characters per segment. '
                "Only the last segment may end in '.json'."
            ),
        )


def _app_not_installed(name: str) -> HTTPException:
    # Not 404: Agent Canvas reads a storage 404 as an absent key.
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Canvas extension '{name}' is not installed in this organization",
    )


def _key_not_found(key: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"Key '{key}' not found"
    )


@org_canvas_apps_router.get(
    '/{org_id}/canvas-extensions/installed/{name}/storage',
    response_model=CanvasAppStorageKeysResponse,
)
async def list_org_canvas_app_storage(
    org_id: UUID,
    name: str,
    scope: StorageScope = 'user',
    prefix: str = '',
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> CanvasAppStorageKeysResponse:
    """List the app's keys that start with ``prefix``, sorted. Any org member.

    ``scope=user`` lists the caller's own keys, ``scope=org`` the keys every
    member shares.
    """
    try:
        keys = await _storage(org_id, name, scope, user_id).list_keys(prefix)
    except OrgCanvasAppNotFoundError:
        raise _app_not_installed(name) from None
    return CanvasAppStorageKeysResponse(keys=keys)


@org_canvas_apps_router.get(
    '/{org_id}/canvas-extensions/installed/{name}/storage/{key:path}',
    response_model=CanvasAppStorageValue,
)
async def get_org_canvas_app_storage_value(
    org_id: UUID,
    name: str,
    key: str,
    scope: StorageScope = 'user',
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> CanvasAppStorageValue:
    """Read the value the app stored under ``key``. Any org member.

    404 only when the key is absent; 409 when the organization has not
    approved the app.
    """
    _check_storage_key(key)
    try:
        value = await _storage(org_id, name, scope, user_id).get(key)
    except OrgCanvasAppNotFoundError:
        raise _app_not_installed(name) from None
    except OrgCanvasAppStorageKeyNotFoundError:
        raise _key_not_found(key) from None
    return CanvasAppStorageValue(value=value)


@org_canvas_apps_router.put(
    '/{org_id}/canvas-extensions/installed/{name}/storage/{key:path}',
    response_model=CanvasAppStorageKeyResponse,
    dependencies=[Depends(reject_service_account)],
)
async def put_org_canvas_app_storage_value(
    org_id: UUID,
    name: str,
    key: str,
    body: CanvasAppStorageValue,
    scope: StorageScope = 'user',
    user_id: str = Depends(require_storage_write),
) -> CanvasAppStorageKeyResponse:
    """Store a JSON value under ``key``. Any member for ``scope=user``, an org
    admin for ``scope=org``.

    422 when the value holds NaN, Infinity or a lone surrogate, which JSON
    cannot store; 413 when the JSON-encoded value is larger than 1 MiB, 409
    when the write would take the app past a key or byte limit.
    """
    _check_storage_key(key)
    try:
        encoded = json.dumps(
            body.value, ensure_ascii=False, separators=(',', ':'), allow_nan=False
        ).encode('utf-8')
    except ValueError:  # NaN or Infinity; UnicodeEncodeError for a lone surrogate
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='The value must not hold NaN, Infinity or a lone surrogate.',
        ) from None
    if len(encoded) > MAX_STORAGE_VALUE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail='The value is larger than 1 MiB.',
        )
    try:
        await _storage(org_id, name, scope, user_id).put(key, body.value, len(encoded))
    except OrgCanvasAppNotFoundError:
        raise _app_not_installed(name) from None
    except OrgCanvasAppStorageFullError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return CanvasAppStorageKeyResponse(key=key)


@org_canvas_apps_router.delete(
    '/{org_id}/canvas-extensions/installed/{name}/storage/{key:path}',
    response_model=CanvasAppStorageKeyResponse,
    dependencies=[Depends(reject_service_account)],
)
async def delete_org_canvas_app_storage_value(
    org_id: UUID,
    name: str,
    key: str,
    scope: StorageScope = 'user',
    user_id: str = Depends(require_storage_write),
) -> CanvasAppStorageKeyResponse:
    """Remove ``key`` from the app's storage. Any member for ``scope=user``, an
    org admin for ``scope=org``."""
    _check_storage_key(key)
    try:
        await _storage(org_id, name, scope, user_id).delete(key)
    except OrgCanvasAppNotFoundError:
        raise _app_not_installed(name) from None
    except OrgCanvasAppStorageKeyNotFoundError:
        raise _key_not_found(key) from None
    return CanvasAppStorageKeyResponse(key=key)

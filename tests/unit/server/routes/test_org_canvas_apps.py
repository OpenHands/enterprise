"""Route-level tests for the organization Agent Canvas Apps endpoints.

Verifies who may do what (a Super Admin approves and removes, every member
lists and switches apps on for themselves), what an approved app must look
like, that the stored code is the commit that was fetched, the instance switch
that gates every route, and the store error mapping. The stores themselves are
covered by ``tests/unit/storage/test_org_canvas_app_store.py``; the storage
routes here run against the real stores on the test database.
"""

import hashlib
import json
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, Request, status
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.org_canvas_apps import (
    MAX_BUNDLE_BYTES,
    MAX_ICON_BYTES,
    MAX_STORAGE_VALUE_BYTES,
    org_canvas_apps_router,
    user_context_dependency,
    validate_canvas_apps_enabled,
)
from server.services.feature_flag_service import FeatureFlagService
from storage.feature_flag import FeatureFlagRuleEffect
from storage.feature_flag_store import FeatureFlagStore
from storage.org_canvas_app import StoredOrgCanvasApp, StoredOrgCanvasAppStorage
from storage.org_canvas_app_store import (
    OrgCanvasAppAlreadyExistsError,
    OrgCanvasAppNotFoundError,
    OrgCanvasAppStore,
)
from storage.org_member import OrgMember
from storage.role import Role

TEST_USER_ID = str(uuid.uuid4())
TEST_EMAIL = 'member@acme.example'
FLAG = 'ENABLE_CANVAS_APPS'
BUNDLE = 'export function activate() {}\n'
BUNDLE_SHA256 = hashlib.sha256(BUNDLE.encode()).hexdigest()
ETAG = f'"{BUNDLE_SHA256}"'
ICON = '<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>\n'
ICON_SHA256 = hashlib.sha256(ICON.encode()).hexdigest()
ICON_ETAG = f'"{ICON_SHA256}"'
ICON_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
MANIFEST = {
    'schema_version': 1,
    'name': 'board',
    'display_name': 'Board',
    'version': '0.1.0',
    'description': 'A team board.',
    'entrypoint': 'extension.js',
    'contributes': {'pages': [{'id': 'board', 'title': 'Board', 'path': '/board'}]},
}
MANAGED_BACKEND = {
    'schema_version': 1,
    'artifacts': {
        'linux-amd64': {
            'url': 'https://downloads.example/board-server.tar.gz',
            'sha256': 'a' * 64,
        }
    },
    'argv': ['{artifact_dir}/bin/board-server', '--port', '{port}'],
}
INSTALL_BODY = {
    'source': 'github:acme/canvas-apps',
    'ref': 'main',
    'repo_path': 'board',
}


@pytest.fixture
def org_id():
    return uuid.uuid4()


def _build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(org_canvas_apps_router)
    app.dependency_overrides[get_user_id] = lambda: TEST_USER_ID
    app.dependency_overrides[user_context_dependency.dependency] = lambda: None
    return app


@pytest.fixture
def mock_app():
    """The router with the instance switch on."""
    app = _build_app()
    app.dependency_overrides[validate_canvas_apps_enabled] = lambda: None
    return app


def _role(name: str):
    role = MagicMock()
    role.name = name
    return role


def _patch_role(role_name: str | None):
    return patch(
        'server.auth.authorization.get_user_org_role',
        AsyncMock(return_value=_role(role_name) if role_name else None),
    )


def _patch_super_admin():
    return patch(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=_role('admin')),
    )


def _store(**methods) -> MagicMock:
    store = MagicMock()
    for name, value in methods.items():
        setattr(store, name, value)
    return store


def _patch_store(store: MagicMock):
    return patch('server.routes.org_canvas_apps.OrgCanvasAppStore', return_value=store)


def _patch_org(exists: bool = True):
    return patch(
        'server.routes.org_canvas_apps.OrgStore.get_org_by_id',
        AsyncMock(return_value=MagicMock() if exists else None),
    )


def _patch_clone(clone_dir: Path | None, error: str = ''):
    return patch(
        'server.routes.org_canvas_apps._clone_marketplace_repo',
        AsyncMock(return_value=(clone_dir, error)),
    )


def _stored(name: str = 'board') -> StoredOrgCanvasApp:
    return StoredOrgCanvasApp(
        org_id=uuid.uuid4(),
        name=name,
        source='github:acme/canvas-apps',
        requested_ref='main',
        resolved_ref='a' * 40,
        repo_path=name,
        manifest={**MANIFEST, 'name': name},
        installed_at=datetime(2026, 11, 27, tzinfo=UTC),
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@dataclass
class ClonedRepo:
    """A cloned repository holding the ``board`` app in its ``board`` folder."""

    path: Path

    @property
    def package(self) -> Path:
        return self.path / 'board'

    def commit(self) -> str:
        """Record the files as they are now; returns the commit SHA."""
        _git(self.path, 'add', '--all')
        _git(
            self.path,
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.com',
            'commit',
            '--quiet',
            '--message',
            'app',
        )
        return _git(self.path, 'rev-parse', 'HEAD')


def _new_clone(path: Path) -> ClonedRepo:
    repo = ClonedRepo(path)
    repo.package.mkdir(parents=True)
    (repo.package / 'canvas-extension.json').write_text(json.dumps(MANIFEST))
    (repo.package / 'extension.js').write_text(BUNDLE)
    _git(repo.path, 'init', '--quiet')
    return repo


@pytest.fixture
def clone(tmp_path) -> ClonedRepo:
    return _new_clone(tmp_path / 'clone')


def _install(mock_app, org_id, body: dict | None = None):
    return TestClient(mock_app).post(
        f'/api/organizations/{org_id}/canvas-extensions/install',
        json=body or INSTALL_BODY,
    )


class TestListOrgCanvasApps:
    def test_non_member_gets_403(self, mock_app, org_id):
        with _patch_role(None):
            response = TestClient(mock_app).get(
                f'/api/organizations/{org_id}/canvas-extensions/installed'
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_member_lists_the_orgs_apps_with_their_own_enabled_state(
        self, mock_app, org_id
    ):
        # Arrange
        store = _store(
            list_for=AsyncMock(
                return_value=[(_stored('board'), True), (_stored('notes'), False)]
            )
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = TestClient(mock_app).get(
                f'/api/organizations/{org_id}/canvas-extensions/installed'
            )

        # Assert
        assert response.status_code == status.HTTP_200_OK
        store.list_for.assert_awaited_once_with(uuid.UUID(TEST_USER_ID))
        board, notes = response.json()['canvas_extensions']
        assert board == {
            'name': 'board',
            'version': '0.1.0',
            'description': 'A team board.',
            'enabled': True,
            'source': 'github:acme/canvas-apps',
            'requested_ref': 'main',
            'resolved_ref': 'a' * 40,
            'repo_path': 'board',
            'installed_at': '2026-11-27T00:00:00+00:00',
            'install_path': '',
            'manifest': board['manifest'],
        }
        assert board['manifest']['contributes']['pages'][0]['path'] == '/board'
        assert notes['enabled'] is False


class TestInstallOrgCanvasApp:
    @pytest.mark.parametrize('role', ['member', 'admin', 'owner'])
    def test_org_roles_cannot_install(self, mock_app, org_id, role):
        with _patch_role(role):
            response = _install(mock_app, org_id)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_super_admin_installs_the_commit_that_was_fetched(
        self, mock_app, org_id, clone
    ):
        # Arrange
        commit = clone.commit()
        store = _store(create=AsyncMock(return_value=None))

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body['name'] == 'board'
        assert body['resolved_ref'] == commit
        # Approving an app switches it on for nobody.
        assert body['enabled'] is False
        stored, bundle = store.create.call_args.args
        assert stored.org_id == org_id
        assert bundle == BUNDLE.encode()
        assert stored.resolved_ref == commit
        assert not clone.path.exists()

    @pytest.mark.parametrize(
        ('size', 'expected'),
        [
            (MAX_BUNDLE_BYTES, status.HTTP_200_OK),
            (MAX_BUNDLE_BYTES + 1, status.HTTP_422_UNPROCESSABLE_ENTITY),
        ],
    )
    def test_entrypoint_size_limit_is_16_mb(
        self, mock_app, org_id, clone, size, expected
    ):
        # Arrange
        clone.commit()
        os.truncate(clone.package / 'extension.js', size)
        store = _store(create=AsyncMock(return_value=None))

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == expected
        if expected == status.HTTP_200_OK:
            assert len(store.create.call_args.args[1]) == MAX_BUNDLE_BYTES
        else:
            assert '16 MB' in response.json()['detail']
            store.create.assert_not_called()

    def _install_with_icon(self, mock_app, org_id, clone, icon: str | None):
        """Install the clone with ``icon`` in its manifest; returns what is stored."""
        manifest = MANIFEST if icon is None else {**MANIFEST, 'icon': icon}
        (clone.package / 'canvas-extension.json').write_text(json.dumps(manifest))
        clone.commit()
        store = _store(create=AsyncMock(return_value=None))
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)
        assert response.status_code == status.HTTP_200_OK
        return store.create.call_args

    def test_icon_the_manifest_declares_is_stored_with_the_app(
        self, mock_app, org_id, clone
    ):
        # Arrange
        (clone.package / 'assets').mkdir()
        (clone.package / 'assets' / 'board.svg').write_text(ICON)

        # Act
        stored = self._install_with_icon(mock_app, org_id, clone, 'assets/board.svg')

        # Assert
        assert stored.kwargs['icon'] == ICON.encode()

    def test_app_without_an_icon_stores_none(self, mock_app, org_id, clone):
        stored = self._install_with_icon(mock_app, org_id, clone, None)

        assert stored.kwargs['icon'] is None

    @pytest.mark.parametrize('size', [MAX_ICON_BYTES, MAX_ICON_BYTES + 1])
    def test_icon_over_1_mb_is_dropped_and_the_app_still_installs(
        self, mock_app, org_id, clone, size
    ):
        # Arrange
        (clone.package / 'icon.svg').write_text(ICON)
        os.truncate(clone.package / 'icon.svg', size)

        # Act
        icon = self._install_with_icon(mock_app, org_id, clone, 'icon.svg').kwargs[
            'icon'
        ]

        # Assert
        if size <= MAX_ICON_BYTES:
            assert icon is not None and len(icon) == size
        else:
            assert icon is None

    @pytest.mark.parametrize(
        'icon',
        [
            # Declared but not in the package.
            'missing.svg',
            # Inside the repository but outside the app's own folder.
            '../outside.svg',
            # A folder, not a file.
            'folder.svg',
            # A symlink out of the clone.
            'link.svg',
        ],
    )
    def test_unusable_icon_is_dropped_and_the_app_still_installs(
        self, mock_app, org_id, clone, tmp_path, icon
    ):
        """The agent-server installs such an app too and answers 404 for its icon."""
        # Arrange
        (clone.path / 'outside.svg').write_text(ICON)
        (clone.package / 'folder.svg').mkdir()
        (clone.package / 'folder.svg' / 'keep').write_text('')
        secret = tmp_path / 'server-secret.svg'
        secret.write_text('do-not-serve')
        (clone.package / 'link.svg').symlink_to(secret)

        # Act
        stored = self._install_with_icon(mock_app, org_id, clone, icon)

        # Assert
        assert stored.kwargs['icon'] is None
        # The manifest keeps the declaration, as on the agent-server.
        assert stored.args[0].manifest['icon'] == icon

    def test_icon_that_is_not_an_svg_is_dropped_from_the_manifest(
        self, mock_app, org_id, clone
    ):
        """The SDK manifest drops a non-SVG icon, as the agent-server does."""
        # Arrange
        (clone.package / 'icon.png').write_bytes(b'\x89PNG\r\n\x1a\n')

        # Act
        stored = self._install_with_icon(mock_app, org_id, clone, 'icon.png')

        # Assert
        assert 'icon' not in stored.args[0].manifest
        assert stored.kwargs['icon'] is None

    def test_app_with_a_managed_backend_is_refused(self, mock_app, org_id, clone):
        # Arrange
        (clone.package / 'canvas-extension.json').write_text(
            json.dumps({**MANIFEST, 'backend': MANAGED_BACKEND})
        )
        clone.commit()
        store = _store(create=AsyncMock())

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert 'managed backend' in response.json()['detail']
        store.create.assert_not_called()

    def test_path_without_an_app_is_refused(self, mock_app, org_id, clone):
        # Arrange
        clone.commit()
        store = _store(create=AsyncMock())

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id, {**INSTALL_BODY, 'repo_path': 'docs'})

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert 'canvas-extension.json' in response.json()['detail']
        store.create.assert_not_called()

    def test_entrypoint_outside_the_app_is_not_read(
        self, mock_app, org_id, clone, tmp_path
    ):
        # Arrange
        secret = tmp_path / 'server-secret.txt'
        secret.write_text('do-not-serve')
        (clone.package / 'extension.js').unlink()
        (clone.package / 'extension.js').symlink_to(secret)
        clone.commit()
        store = _store(create=AsyncMock())

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        store.create.assert_not_called()

    def test_entrypoint_in_the_git_data_is_not_read(self, mock_app, org_id, clone):
        # Arrange: the clone's git data holds the authenticated remote URL.
        (clone.path / 'canvas-extension.json').write_text(
            json.dumps({**MANIFEST, 'entrypoint': '.git/config'})
        )
        clone.commit()
        _git(clone.path, 'remote', 'add', 'origin', 'https://ghp_token@github.com/a/b')
        store = _store(create=AsyncMock())

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id, {**INSTALL_BODY, 'repo_path': None})

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert '.git directory' in response.json()['detail']
        store.create.assert_not_called()

    def test_source_with_embedded_credentials_is_refused(self, mock_app, org_id):
        # Arrange
        body = {**INSTALL_BODY, 'source': 'https://ghp_token@github.com/acme/apps'}

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_clone(None) as clone_repo,
        ):
            response = _install(mock_app, org_id, body)

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        clone_repo.assert_not_called()

    def test_unreadable_source_does_not_leak_the_git_error(self, mock_app, org_id):
        # Arrange
        git_error = (
            "Git clone failed: fatal: unable to access 'https://x:s3cret@git.example/'"
        )

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_clone(None, git_error),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 's3cret' not in response.text

    def test_name_the_org_already_has_returns_409(self, mock_app, org_id, clone):
        # Arrange
        clone.commit()
        store = _store(
            create=AsyncMock(side_effect=OrgCanvasAppAlreadyExistsError('board'))
        )

        # Act
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_store(store),
            _patch_clone(clone.path),
        ):
            response = _install(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_409_CONFLICT

    def test_unknown_org_returns_404(self, mock_app, org_id):
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(exists=False),
            _patch_clone(None) as clone_repo,
        ):
            response = _install(mock_app, org_id)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        clone_repo.assert_not_called()


class TestSetOrgCanvasAppEnabled:
    def _patch(self, mock_app, org_id, enabled: bool = True):
        return TestClient(mock_app).patch(
            f'/api/organizations/{org_id}/canvas-extensions/installed/board',
            json={'enabled': enabled},
        )

    def test_non_member_gets_403(self, mock_app, org_id):
        with _patch_role(None):
            response = self._patch(mock_app, org_id)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize('enabled', [True, False])
    def test_member_switches_an_app_for_themselves(self, mock_app, org_id, enabled):
        # Arrange
        store = _store(set_enabled=AsyncMock(return_value=None))

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._patch(mock_app, org_id, enabled)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {'name': 'board', 'enabled': enabled}
        store.set_enabled.assert_awaited_once_with(
            uuid.UUID(TEST_USER_ID), 'board', enabled
        )

    def test_app_the_org_does_not_have_returns_404(self, mock_app, org_id):
        # Arrange
        store = _store(
            set_enabled=AsyncMock(side_effect=OrgCanvasAppNotFoundError('board'))
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._patch(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestUninstallOrgCanvasApp:
    def _delete(self, mock_app, org_id):
        return TestClient(mock_app).delete(
            f'/api/organizations/{org_id}/canvas-extensions/installed/board'
        )

    @pytest.mark.parametrize('role', ['member', 'admin', 'owner'])
    def test_org_roles_cannot_uninstall(self, mock_app, org_id, role):
        with _patch_role(role):
            response = self._delete(mock_app, org_id)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_super_admin_uninstalls(self, mock_app, org_id):
        # Arrange
        store = _store(delete=AsyncMock(return_value=True))

        # Act
        with _patch_role(None), _patch_super_admin(), _patch_store(store):
            response = self._delete(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        store.delete.assert_awaited_once_with('board')

    def test_app_the_org_does_not_have_returns_404(self, mock_app, org_id):
        # Arrange
        store = _store(delete=AsyncMock(return_value=False))

        # Act
        with _patch_role(None), _patch_super_admin(), _patch_store(store):
            response = self._delete(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestOrgCanvasAppBundle:
    def _get(self, mock_app, org_id, if_none_match: str | None = None):
        headers = {} if if_none_match is None else {'If-None-Match': if_none_match}
        return TestClient(mock_app).get(
            f'/api/organizations/{org_id}/canvas-extensions/installed/board/bundle',
            headers=headers,
        )

    def _store(self) -> MagicMock:
        return _store(
            get_bundle_sha256=AsyncMock(return_value=BUNDLE_SHA256),
            get_bundle=AsyncMock(return_value=(BUNDLE_SHA256, BUNDLE.encode())),
        )

    def test_member_loads_the_stored_entrypoint_as_javascript(self, mock_app, org_id):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.text == BUNDLE
        assert response.headers['content-type'].startswith('text/javascript')
        assert response.headers['etag'] == ETAG
        assert response.headers['cache-control'] == 'private, no-cache'
        assert 'immutable' not in response.headers['cache-control']

    @pytest.mark.parametrize(
        'if_none_match',
        [
            ETAG,
            f'W/{ETAG}',
            f'"older", {ETAG}',
            f' "older" ,, W/{ETAG} , ',
            f'"a,b", {ETAG}',
            '\t' * 1000 + ETAG,
            '*',
        ],
    )
    def test_unchanged_entrypoint_is_not_sent_again(
        self, mock_app, org_id, if_none_match
    ):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_304_NOT_MODIFIED
        assert response.content == b''
        assert response.headers['etag'] == ETAG
        assert response.headers['cache-control'] == 'private, no-cache'
        store.get_bundle.assert_not_called()

    @pytest.mark.parametrize(
        'if_none_match',
        [
            '"older"',
            BUNDLE_SHA256,
            f'{ETAG} "older"',
            '"older", *',
            f'"{BUNDLE_SHA256[:-1]}"',
            f'W/ {ETAG}',
            f'"older {ETAG}',
            '\t' * 1000 + 'x',
        ],
    )
    def test_entrypoint_is_sent_when_the_tag_does_not_match(
        self, mock_app, org_id, if_none_match
    ):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.text == BUNDLE
        assert response.headers['etag'] == ETAG

    def test_long_whitespace_in_the_tag_list_is_answered_quickly(
        self, mock_app, org_id
    ):
        # Arrange: a pattern that backtracks takes minutes on this header.
        store = self._store()
        if_none_match = '\t' * 200_000 + 'x'

        # Act
        started = time.perf_counter()
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)
        elapsed = time.perf_counter() - started

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert elapsed < 5

    @pytest.mark.parametrize('if_none_match', [None, '*', ETAG])
    def test_app_the_org_does_not_have_returns_404(
        self, mock_app, org_id, if_none_match
    ):
        # Arrange
        store = _store(
            get_bundle_sha256=AsyncMock(return_value=None),
            get_bundle=AsyncMock(return_value=None),
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert 'etag' not in response.headers

    def test_app_removed_while_its_entrypoint_is_read_returns_404(
        self, mock_app, org_id
    ):
        # Arrange
        store = _store(
            get_bundle_sha256=AsyncMock(return_value=BUNDLE_SHA256),
            get_bundle=AsyncMock(return_value=None),
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND


# --- What an app stores ---

OTHER_USER_ID = str(uuid.uuid4())
STORAGE = '/api/organizations/{org_id}/canvas-extensions/installed/{name}/storage'


@pytest.fixture
async def storage_client(
    mock_app, org_id, session_maker, async_session_maker, create_org, create_user
):
    """A member's client, with ``board`` approved and storage on the test DB.

    The caller is ``TEST_USER_ID``; ``OTHER_USER_ID`` is another member.
    """
    create_org(id=org_id)
    with session_maker() as session:
        role = Role(name=f'member-{uuid.uuid4().hex[:8]}', rank=3)
        session.add(role)
        session.commit()
        role_id = role.id
    for user_id in (TEST_USER_ID, OTHER_USER_ID):
        create_user(id=uuid.UUID(user_id), current_org_id=org_id)
        with session_maker() as session:
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=uuid.UUID(user_id),
                    role_id=role_id,
                    llm_api_key='k',
                    status='active',
                )
            )
            session.commit()
    with (
        patch('storage.org_canvas_app_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_canvas_app_storage_store.a_session_maker',
            async_session_maker,
        ),
        _patch_role('member'),
    ):
        await _approve(org_id, 'board')
        async with AsyncClient(
            transport=ASGITransport(app=mock_app), base_url='http://test'
        ) as client:
            yield client


async def _approve(org_id: uuid.UUID, name: str) -> None:
    app = _stored(name)
    app.org_id = org_id
    await OrgCanvasAppStore(org_id).create(app, BUNDLE.encode())


def _as(mock_app, user_id: str) -> None:
    mock_app.dependency_overrides[get_user_id] = lambda: user_id


def _url(org_id, key: str | None = None, name: str = 'board') -> str:
    base = STORAGE.format(org_id=org_id, name=name)
    return base if key is None else f'{base}/{key}'


def _fill(
    session_maker, org_id, user_id: str | None, count: int, size: int = 1
) -> None:
    """Store ``count`` keys for ``board``, each counted as ``size`` bytes."""
    app = _stored('board')
    with session_maker() as session:
        session.execute(
            insert(StoredOrgCanvasAppStorage),
            [
                {
                    'org_id': org_id,
                    'name': 'board',
                    'user_id': None if user_id is None else uuid.UUID(user_id),
                    'key': f'fill/{index:04d}',
                    'value': index,
                    'size': size,
                    'source': app.source,
                    'repo_path': app.repo_path,
                }
                for index in range(count)
            ],
        )
        session.commit()


def _as_role(scope: str):
    """The role that may write ``scope``: any member its own, an admin the org's."""
    return _patch_role('admin' if scope == 'org' else 'member')


class TestOrgCanvasAppStorage:
    @pytest.mark.parametrize('scope', ['user', 'org'])
    async def test_a_value_is_stored_read_listed_and_deleted(
        self, storage_client, org_id, scope
    ):
        # Arrange
        value = {'columns': ['todo', 'done'], 'count': 2, 'archived': None}
        params = {'scope': scope}

        # Act
        with _as_role(scope):
            put = await storage_client.put(
                _url(org_id, 'boards/sprint'), params=params, json={'value': value}
            )
            got = await storage_client.get(_url(org_id, 'boards/sprint'), params=params)
            listed = await storage_client.get(_url(org_id), params=params)
            deleted = await storage_client.delete(
                _url(org_id, 'boards/sprint'), params=params
            )
            after = await storage_client.get(
                _url(org_id, 'boards/sprint'), params=params
            )

        # Assert
        assert (put.status_code, put.json()) == (200, {'key': 'boards/sprint'})
        assert (got.status_code, got.json()) == (200, {'value': value})
        assert (listed.status_code, listed.json()) == (200, {'keys': ['boards/sprint']})
        assert (deleted.status_code, deleted.json()) == (200, {'key': 'boards/sprint'})
        assert after.status_code == status.HTTP_404_NOT_FOUND

    async def test_scope_defaults_to_the_callers_own(self, storage_client, org_id):
        # Act
        await storage_client.put(_url(org_id, 'k'), json={'value': 'mine'})

        # Assert
        user = await storage_client.get(_url(org_id, 'k'), params={'scope': 'user'})
        org = await storage_client.get(_url(org_id, 'k'), params={'scope': 'org'})
        assert user.json() == {'value': 'mine'}
        assert org.status_code == status.HTTP_404_NOT_FOUND

    async def test_null_is_a_value_not_an_absent_key(self, storage_client, org_id):
        # Act
        put = await storage_client.put(_url(org_id, 'k'), json={'value': None})
        got = await storage_client.get(_url(org_id, 'k'))

        # Assert
        assert put.status_code == status.HTTP_200_OK
        assert (got.status_code, got.json()) == (200, {'value': None})

    async def test_a_body_without_a_value_is_refused(self, storage_client, org_id):
        response = await storage_client.put(_url(org_id, 'k'), json={'v': 1})

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    async def test_each_member_has_their_own_user_scope(
        self, storage_client, mock_app, org_id
    ):
        # Arrange
        await storage_client.put(_url(org_id, 'k'), json={'value': 'mine'})

        # Act
        _as(mock_app, OTHER_USER_ID)
        theirs = await storage_client.get(_url(org_id, 'k'))
        listed = await storage_client.get(_url(org_id))
        deleted = await storage_client.delete(_url(org_id, 'k'))
        await storage_client.put(_url(org_id, 'k'), json={'value': 'theirs'})
        _as(mock_app, TEST_USER_ID)
        mine = await storage_client.get(_url(org_id, 'k'))

        # Assert
        assert theirs.status_code == status.HTTP_404_NOT_FOUND
        assert listed.json() == {'keys': []}
        assert deleted.status_code == status.HTTP_404_NOT_FOUND
        assert mine.json() == {'value': 'mine'}

    async def test_every_member_reads_the_org_scope_an_admin_writes(
        self, storage_client, mock_app, org_id
    ):
        # Arrange
        org = {'scope': 'org'}
        with _as_role('org'):
            await storage_client.put(_url(org_id, 'k'), params=org, json={'value': 1})

        # Act
        _as(mock_app, OTHER_USER_ID)
        read = await storage_client.get(_url(org_id, 'k'), params=org)
        listed = await storage_client.get(_url(org_id), params=org)
        put = await storage_client.put(_url(org_id, 'k'), params=org, json={'value': 2})
        deleted = await storage_client.delete(_url(org_id, 'k'), params=org)
        _as(mock_app, TEST_USER_ID)
        with _as_role('org'):
            await storage_client.put(_url(org_id, 'k'), params=org, json={'value': 3})
        reread = await storage_client.get(_url(org_id, 'k'), params=org)

        # Assert
        assert read.json() == {'value': 1}
        assert listed.json() == {'keys': ['k']}
        assert put.status_code == status.HTTP_403_FORBIDDEN
        assert deleted.status_code == status.HTTP_403_FORBIDDEN
        assert reread.json() == {'value': 3}

    @pytest.mark.parametrize(
        ('method', 'key'),
        [('GET', None), ('GET', 'k'), ('PUT', 'k'), ('DELETE', 'k')],
    )
    async def test_an_app_the_org_has_not_approved_returns_409_not_404(
        self, storage_client, org_id, method, key
    ):
        """Agent Canvas reads 404 as an absent key, so this is not 404."""
        # Act
        response = await storage_client.request(
            method, _url(org_id, key, name='notes'), json={'value': 1}
        )

        # Assert
        assert response.status_code == status.HTTP_409_CONFLICT
        assert (
            response.json()['detail']
            == "Canvas extension 'notes' is not installed in this organization"
        )

    @pytest.mark.parametrize('method', ['GET', 'DELETE'])
    async def test_an_absent_key_returns_404(self, storage_client, org_id, method):
        response = await storage_client.request(method, _url(org_id, 'missing'))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Key 'missing' not found" in response.json()['detail']

    @pytest.mark.parametrize(
        'key',
        [
            '',
            '/a',
            'a/',
            'a//b',
            '%2E',
            '%2E%2E',
            'a/%2E/b',
            'a/%2E%2E',
            'x' * 128 + '/' + 'x' * 128,
            'x' * 251,
            'a/' + 'x' * 251,
            'a.json/b',
            'a/b.json/c',
            'a%20b',
            'caf%C3%A9',
            'a%3Fb',
            'a%5Cb',
            'a:b',
        ],
        ids=[
            'empty',
            'leading-slash',
            'trailing-slash',
            'empty-segment',
            'dot',
            'dot-dot',
            'dot-segment',
            'dot-dot-segment',
            'too-long',
            'segment-too-long',
            'last-segment-too-long',
            'json-segment',
            'inner-json-segment',
            'space',
            'non-ascii',
            'question-mark',
            'backslash',
            'colon',
        ],
    )
    @pytest.mark.parametrize('method', ['GET', 'PUT', 'DELETE'])
    async def test_an_invalid_key_returns_422(
        self, storage_client, org_id, session_maker, method, key
    ):
        # Act
        response = await storage_client.request(
            method, _url(org_id, key), json={'value': 1}
        )

        # Assert
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert 'Invalid key' in response.json()['detail']
        assert '250 characters' in response.json()['detail']

    @pytest.mark.parametrize(
        'key',
        [
            'a',
            'x' * 250,
            'x' * 250 + '/' + 'x' * 5,
            'A-z_0.9/b..c/.d/e.',
            '...',
            '_/-',
            'a.json',
            'a/b.json',
            'a.jsonx/b',
        ],
    )
    async def test_a_valid_key_is_accepted(self, storage_client, org_id, key):
        # Act
        put = await storage_client.put(_url(org_id, key), json={'value': key})
        got = await storage_client.get(_url(org_id, key))

        # Assert
        assert put.json() == {'key': key}
        assert got.json() == {'value': key}

    @pytest.mark.parametrize('method', ['GET', 'PUT', 'DELETE'])
    async def test_an_unknown_scope_returns_422(self, storage_client, org_id, method):
        response = await storage_client.request(
            method, _url(org_id, 'k'), params={'scope': 'team'}, json={'value': 1}
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    async def test_listing_with_an_unknown_scope_returns_422(
        self, storage_client, org_id
    ):
        response = await storage_client.get(_url(org_id), params={'scope': 'team'})

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    @pytest.mark.parametrize(
        ('value', 'expected'),
        [
            ('x' * (MAX_STORAGE_VALUE_BYTES - 2), status.HTTP_200_OK),
            (
                'x' * (MAX_STORAGE_VALUE_BYTES - 1),
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            ),
            # Two bytes each in UTF-8: the limit counts bytes, not characters.
            ('\u00e9' * ((MAX_STORAGE_VALUE_BYTES - 2) // 2), status.HTTP_200_OK),
            (
                '\u00e9' * ((MAX_STORAGE_VALUE_BYTES - 2) // 2) + 'x',
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            ),
        ],
        ids=['at-limit', 'one-byte-over', 'multibyte-at-limit', 'multibyte-over'],
    )
    async def test_the_json_encoded_value_may_be_at_most_1_mib(
        self, storage_client, org_id, value, expected
    ):
        # Act
        put = await storage_client.put(_url(org_id, 'big'), json={'value': value})
        got = await storage_client.get(_url(org_id, 'big'))

        # Assert
        assert put.status_code == expected
        if expected == status.HTTP_200_OK:
            assert got.json() == {'value': value}
        else:
            assert '1 MiB' in put.json()['detail']
            assert got.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        'body',
        [
            b'{"value": "a\\ud800b"}',
            b'{"value": {"\\udfff": 1}}',
            b'{"value": NaN}',
            b'{"value": Infinity}',
            b'{"value": [-Infinity]}',
        ],
        ids=[
            'lone-surrogate',
            'lone-surrogate-in-name',
            'nan',
            'infinity',
            '-infinity',
        ],
    )
    async def test_a_value_json_cannot_store_returns_422(
        self, storage_client, org_id, body
    ):
        """JSON.stringify sends a lone surrogate as an escape; NaN and Infinity
        are not JSON. Neither can be stored, so nothing is."""
        # Act
        put = await storage_client.put(
            _url(org_id, 'k'),
            content=body,
            headers={'Content-Type': 'application/json'},
        )
        got = await storage_client.get(_url(org_id, 'k'))
        listed = await storage_client.get(_url(org_id))

        # Assert
        assert put.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert got.status_code == status.HTTP_404_NOT_FOUND
        assert listed.json() == {'keys': []}

    @pytest.mark.parametrize('scope', ['user', 'org'])
    async def test_a_new_key_past_1000_returns_409_but_replacing_one_works(
        self, storage_client, org_id, session_maker, scope
    ):
        # Arrange
        _fill(session_maker, org_id, TEST_USER_ID if scope == 'user' else None, 1000)
        params = {'scope': scope}

        # Act
        with _as_role(scope):
            new = await storage_client.put(
                _url(org_id, 'new'), params=params, json={'value': 1}
            )
            replaced = await storage_client.put(
                _url(org_id, 'fill/0000'), params=params, json={'value': 'again'}
            )
        listed = await storage_client.get(_url(org_id), params=params)

        # Assert
        assert new.status_code == status.HTTP_409_CONFLICT
        assert '1000 keys' in new.json()['detail']
        assert replaced.status_code == status.HTTP_200_OK
        assert len(listed.json()['keys']) == 1000

    async def test_a_write_past_the_byte_limit_returns_409(
        self, storage_client, org_id, session_maker
    ):
        # Arrange: 25 MiB less 2 bytes, so a 3-byte value no longer fits.
        _fill(session_maker, org_id, TEST_USER_ID, 1, size=25 * 1024 * 1024 - 2)

        # Act
        new = await storage_client.put(_url(org_id, 'new'), json={'value': 'a'})
        fits = await storage_client.put(_url(org_id, 'new'), json={'value': 1})

        # Assert
        assert new.status_code == status.HTTP_409_CONFLICT
        assert '25 MiB' in new.json()['detail']
        assert fits.status_code == status.HTTP_200_OK

    async def test_keys_are_listed_by_prefix_and_sorted(self, storage_client, org_id):
        # Arrange
        for key in ['notes/b', 'boards/z', 'Boards/a', 'boards/a', 'boards.old']:
            await storage_client.put(_url(org_id, key), json={'value': 1})

        # Act
        everything = await storage_client.get(_url(org_id))
        boards = await storage_client.get(_url(org_id), params={'prefix': 'boards/'})
        none = await storage_client.get(_url(org_id), params={'prefix': 'x'})

        # Assert
        assert everything.json() == {
            'keys': ['Boards/a', 'boards.old', 'boards/a', 'boards/z', 'notes/b']
        }
        assert boards.json() == {'keys': ['boards/a', 'boards/z']}
        assert none.json() == {'keys': []}

    async def test_storage_survives_approving_the_app_again_from_its_source(
        self, storage_client, org_id
    ):
        # Arrange
        await storage_client.put(_url(org_id, 'k'), json={'value': 'mine'})
        with _as_role('org'):
            await storage_client.put(
                _url(org_id, 'k'), params={'scope': 'org'}, json={'value': 'shared'}
            )

        # Act
        await OrgCanvasAppStore(org_id).delete('board')
        while_removed = await storage_client.get(_url(org_id, 'k'))
        await _approve(org_id, 'board')
        mine = await storage_client.get(_url(org_id, 'k'))
        shared = await storage_client.get(_url(org_id, 'k'), params={'scope': 'org'})

        # Assert
        assert while_removed.status_code == status.HTTP_409_CONFLICT
        assert mine.json() == {'value': 'mine'}
        assert shared.json() == {'value': 'shared'}

    async def test_an_app_from_another_source_does_not_get_the_storage(
        self, storage_client, org_id
    ):
        # Arrange
        await storage_client.put(_url(org_id, 'k'), json={'value': 'mine'})
        await OrgCanvasAppStore(org_id).delete('board')
        other = _stored('board')
        other.org_id = org_id
        other.source = 'github:mallory/canvas-apps'

        # Act
        await OrgCanvasAppStore(org_id).create(other, BUNDLE.encode())
        mine = await storage_client.get(_url(org_id, 'k'))
        listed = await storage_client.get(_url(org_id))

        # Assert
        assert mine.status_code == status.HTTP_404_NOT_FOUND
        assert listed.json() == {'keys': []}

    @pytest.mark.parametrize(
        ('method', 'key'),
        [('GET', None), ('GET', 'k'), ('PUT', 'k'), ('DELETE', 'k')],
    )
    async def test_a_non_member_gets_403(self, storage_client, org_id, method, key):
        # Act
        with _patch_role(None):
            response = await storage_client.request(
                method, _url(org_id, key), json={'value': 1}
            )

        # Assert
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize('method', ['PUT', 'DELETE'])
    async def test_a_service_account_cannot_write(self, storage_client, org_id, method):
        # Arrange
        await storage_client.put(_url(org_id, 'k'), json={'value': 'before'})
        service_app = _build_app()
        service_app.dependency_overrides[validate_canvas_apps_enabled] = lambda: None

        @service_app.middleware('http')
        async def _service_account(request: Request, call_next):
            request.state.user_auth = SaasUserAuth(
                user_id=TEST_USER_ID,
                refresh_token='',  # type: ignore[arg-type]
                auth_type=AuthType.BEARER,
                account_type='service',
            )
            return await call_next(request)

        # Act
        async with AsyncClient(
            transport=ASGITransport(app=service_app), base_url='http://test'
        ) as client:
            response = await client.request(
                method, _url(org_id, 'k'), json={'value': 'after'}
            )

        # Assert
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()['detail'] == 'Service accounts cannot use this endpoint'
        got = await storage_client.get(_url(org_id, 'k'))
        assert got.json() == {'value': 'before'}


class TestOrgCanvasAppIcon:
    def _get(self, mock_app, org_id, if_none_match: str | None = None):
        headers = {} if if_none_match is None else {'If-None-Match': if_none_match}
        return TestClient(mock_app).get(
            f'/api/organizations/{org_id}/canvas-extensions/installed/board/icon',
            headers=headers,
        )

    def _store(self) -> MagicMock:
        return _store(
            get_icon_sha256=AsyncMock(return_value=ICON_SHA256),
            get_icon=AsyncMock(return_value=(ICON_SHA256, ICON.encode())),
        )

    @staticmethod
    def _assert_icon_headers(response) -> None:
        assert response.headers['etag'] == ICON_ETAG
        assert response.headers['cache-control'] == 'private, no-cache'
        assert response.headers['content-security-policy'] == ICON_CSP
        assert response.headers['x-content-type-options'] == 'nosniff'

    def test_member_loads_the_stored_icon_as_a_sandboxed_svg(self, mock_app, org_id):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.text == ICON
        assert response.headers['content-type'] == 'image/svg+xml'
        self._assert_icon_headers(response)

    @pytest.mark.parametrize('if_none_match', [ICON_ETAG, f'W/{ICON_ETAG}', '*'])
    def test_unchanged_icon_is_not_sent_again(self, mock_app, org_id, if_none_match):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_304_NOT_MODIFIED
        assert response.content == b''
        self._assert_icon_headers(response)
        store.get_icon.assert_not_called()

    @pytest.mark.parametrize('if_none_match', ['"older"', ETAG, ICON_SHA256])
    def test_icon_is_sent_when_the_tag_does_not_match(
        self, mock_app, org_id, if_none_match
    ):
        # Arrange
        store = self._store()

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.text == ICON
        self._assert_icon_headers(response)

    @pytest.mark.parametrize('if_none_match', [None, '*', ICON_ETAG])
    def test_app_without_an_icon_returns_404(self, mock_app, org_id, if_none_match):
        """Also an app the org does not have: the store has no icon for it."""
        # Arrange
        store = _store(
            get_icon_sha256=AsyncMock(return_value=None),
            get_icon=AsyncMock(return_value=None),
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id, if_none_match)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert 'etag' not in response.headers
        assert 'icon not found' in response.json()['detail']

    def test_app_removed_while_its_icon_is_read_returns_404(self, mock_app, org_id):
        # Arrange
        store = _store(
            get_icon_sha256=AsyncMock(return_value=ICON_SHA256),
            get_icon=AsyncMock(return_value=None),
        )

        # Act
        with _patch_role('member'), _patch_store(store):
            response = self._get(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_user_outside_the_org_cannot_load_the_icon(self, mock_app, org_id):
        # Arrange
        store = self._store()

        # Act
        with _patch_role(None), _patch_store(store):
            response = self._get(mock_app, org_id)

        # Assert
        assert response.status_code == status.HTTP_403_FORBIDDEN
        store.get_icon_sha256.assert_not_called()
        store.get_icon.assert_not_called()


class TestOrgCanvasAppIconEndToEnd:
    """Install through the route into the real store, then load the icon."""

    @pytest.fixture
    def client(self, mock_app, async_session_maker):
        with patch('storage.org_canvas_app_store.a_session_maker', async_session_maker):
            yield AsyncClient(
                transport=ASGITransport(app=mock_app), base_url='http://test'
            )

    @staticmethod
    def _commit_icon(clone: ClonedRepo, icon: str) -> None:
        (clone.package / 'canvas-extension.json').write_text(
            json.dumps({**MANIFEST, 'icon': 'icon.svg'})
        )
        (clone.package / 'icon.svg').write_text(icon)
        clone.commit()

    @staticmethod
    async def _install(client: AsyncClient, org_id, clone: ClonedRepo) -> None:
        with (
            _patch_role(None),
            _patch_super_admin(),
            _patch_org(),
            _patch_clone(clone.path),
        ):
            response = await client.post(
                f'/api/organizations/{org_id}/canvas-extensions/install',
                json=INSTALL_BODY,
            )
        assert response.status_code == status.HTTP_200_OK

    @staticmethod
    async def _icon(client: AsyncClient, org_id, if_none_match: str | None = None):
        headers = {} if if_none_match is None else {'If-None-Match': if_none_match}
        with _patch_role('member'):
            return await client.get(
                f'/api/organizations/{org_id}/canvas-extensions/installed/board/icon',
                headers=headers,
            )

    async def test_installed_icon_is_served_and_revalidates(
        self, client, create_org, clone
    ):
        # Arrange
        org_id = create_org().id
        self._commit_icon(clone, ICON)

        # Act
        async with client:
            await self._install(client, org_id, clone)
            first = await self._icon(client, org_id)
            again = await self._icon(client, org_id, first.headers['etag'])

        # Assert
        assert first.status_code == status.HTTP_200_OK
        assert first.text == ICON
        assert first.headers['etag'] == ICON_ETAG
        assert again.status_code == status.HTTP_304_NOT_MODIFIED

    async def test_another_org_does_not_get_the_icon(self, client, create_org, clone):
        # Arrange
        org_id, other_org_id = create_org().id, create_org().id
        self._commit_icon(clone, ICON)

        # Act
        async with client:
            await self._install(client, org_id, clone)
            response = await self._icon(client, other_org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_app_installed_without_an_icon_returns_404(
        self, client, create_org, clone
    ):
        # Arrange
        org_id = create_org().id
        clone.commit()

        # Act
        async with client:
            await self._install(client, org_id, clone)
            response = await self._icon(client, org_id)

        # Assert
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_reinstall_with_a_changed_icon_serves_the_new_one(
        self, client, create_org, clone, tmp_path
    ):
        # Arrange: each install removes its clone, so the new revision has its own.
        org_id = create_org().id
        new_icon = ICON.replace('r="4"', 'r="6"')
        self._commit_icon(clone, ICON)
        new_clone = _new_clone(tmp_path / 'new-clone')
        self._commit_icon(new_clone, new_icon)

        # Act
        async with client:
            await self._install(client, org_id, clone)
            await OrgCanvasAppStore(org_id).delete('board')
            await self._install(client, org_id, new_clone)
            response = await self._icon(client, org_id, ICON_ETAG)

        # Assert
        assert response.status_code == status.HTTP_200_OK
        assert response.text == new_icon
        assert response.headers['etag'] == (
            f'"{hashlib.sha256(new_icon.encode()).hexdigest()}"'
        )


# --- Instance switch ---

BASE = '/api/organizations/{org_id}/canvas-extensions'
GATED_ROUTES = [
    ('GET', '/installed', None),
    ('POST', '/install', INSTALL_BODY),
    ('PATCH', '/installed/{name}', {'enabled': True}),
    ('DELETE', '/installed/{name}', None),
    ('GET', '/installed/{name}/bundle', None),
    ('GET', '/installed/{name}/storage', None),
    ('GET', '/installed/{name}/storage/{key:path}', None),
    ('PUT', '/installed/{name}/storage/{key:path}', {'value': 1}),
    ('DELETE', '/installed/{name}/storage/{key:path}', None),
    ('GET', '/installed/{name}/icon', None),
]


@pytest.fixture
def flag_db(async_session_maker):
    """Resolve the switch through the real service against the test database."""
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    with patch('storage.feature_flag_store.a_session_maker', async_session_maker):
        yield
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()


def test_every_route_is_gated():
    """GATED_ROUTES names exactly the router's routes, so a new route fails
    here until it is added to the 403 test below."""
    listed = {(method, BASE + suffix) for method, suffix, _body in GATED_ROUTES}
    routed = {
        (method, route.path)
        for route in org_canvas_apps_router.routes
        for method in route.methods
    }
    assert listed == routed


def _gated_client(email: str | None = TEST_EMAIL) -> AsyncClient:
    """The router as deployed, for a cookie session whose user has ``email``."""
    app = _build_app()
    user_auth = MagicMock(
        get_user_email=AsyncMock(return_value=email),
        get_api_key_org_id=MagicMock(return_value=None),
        is_service_account=MagicMock(return_value=False),
    )

    @app.middleware('http')
    async def authenticate(request, call_next):
        request.state.user_auth = user_auth
        return await call_next(request)

    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.fixture
def gated_client():
    """The router as deployed: the instance switch decides."""
    return _gated_client()


@pytest.mark.parametrize(('method', 'suffix', 'body'), GATED_ROUTES)
async def test_routes_return_403_until_the_switch_is_turned_on(
    gated_client, flag_db, org_id, method, suffix, body
):
    # Arrange
    url = (
        (BASE + suffix)
        .replace('{key:path}', 'boards/sprint')
        .format(org_id=org_id, name='board')
    )

    # Act
    with _patch_role(None), _patch_super_admin():
        async with gated_client as client:
            response = await client.request(method, url, json=body)

    # Assert
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert 'not turned on' in response.json()['detail']


async def test_routes_answer_once_a_super_admin_turns_the_switch_on(
    gated_client, flag_db, org_id
):
    # Arrange
    await FeatureFlagStore.create_flag(key=FLAG, enabled=True)
    store = _store(list_for=AsyncMock(return_value=[]))

    # Act
    with _patch_role('member'), _patch_store(store):
        async with gated_client as client:
            response = await client.get(
                f'/api/organizations/{org_id}/canvas-extensions/installed'
            )

    # Assert
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {'canvas_extensions': []}


PILOT_ORG_ID = uuid.uuid4()
OTHER_ORG_ID = uuid.uuid4()
INCLUDE = FeatureFlagRuleEffect.INCLUDE
EXCLUDE = FeatureFlagRuleEffect.EXCLUDE


async def _list_as_member(gated_client, *org_ids: uuid.UUID) -> list[int]:
    """List each org's apps as a member of it; returns the status codes."""
    store = _store(list_for=AsyncMock(return_value=[]))
    with _patch_role('member'), _patch_store(store):
        async with gated_client as client:
            return [
                (
                    await client.get(
                        f'/api/organizations/{org_id}/canvas-extensions/installed'
                    )
                ).status_code
                for org_id in org_ids
            ]


@pytest.mark.parametrize(
    ('flag_enabled', 'rules', 'expected'),
    [
        (True, [], (200, 200)),
        (True, [{'effect': INCLUDE, 'org_id': str(PILOT_ORG_ID)}], (200, 403)),
        (True, [{'effect': EXCLUDE, 'org_id': str(PILOT_ORG_ID)}], (403, 200)),
        (False, [{'effect': INCLUDE, 'org_id': str(PILOT_ORG_ID)}], (403, 403)),
        (True, [{'effect': INCLUDE, 'user_id': TEST_USER_ID}], (200, 200)),
        (True, [{'effect': INCLUDE, 'user_id': str(uuid.uuid4())}], (403, 403)),
        (True, [{'effect': INCLUDE, 'email_pattern': '%@acme.example'}], (200, 200)),
        (True, [{'effect': INCLUDE, 'email_pattern': '%@other.example'}], (403, 403)),
        (True, [{'effect': EXCLUDE, 'email_pattern': '%@acme.example'}], (403, 403)),
        (
            True,
            [
                {'effect': INCLUDE, 'org_id': str(PILOT_ORG_ID)},
                {'effect': EXCLUDE, 'user_id': TEST_USER_ID},
            ],
            (403, 403),
        ),
    ],
    ids=[
        'no-rules-every-org',
        'include-pilot-org',
        'exclude-pilot-org',
        'switch-off-with-include',
        'include-caller',
        'include-another-user',
        'include-caller-email',
        'include-another-email',
        'exclude-caller-email',
        'exclude-caller-in-pilot-org',
    ],
)
async def test_flag_rules_decide_per_org_and_user(
    gated_client, flag_db, flag_enabled, rules, expected
):
    # Arrange
    await FeatureFlagStore.create_flag(key=FLAG, enabled=flag_enabled)
    for rule in rules:
        await FeatureFlagStore.create_rule(FLAG, **rule)

    # Act
    statuses = await _list_as_member(gated_client, PILOT_ORG_ID, OTHER_ORG_ID)

    # Assert
    assert tuple(statuses) == expected


@pytest.mark.parametrize(
    ('effect', 'expected'),
    [(INCLUDE, [403]), (EXCLUDE, [200])],
    ids=['include-grants-nobody', 'exclude-excludes-nobody'],
)
async def test_email_rules_do_not_match_a_caller_without_email(
    flag_db, effect, expected
):
    # Arrange
    await FeatureFlagStore.create_flag(key=FLAG, enabled=True)
    await FeatureFlagStore.create_rule(FLAG, effect, email_pattern='%')
    # Act
    statuses = await _list_as_member(_gated_client(email=None), PILOT_ORG_ID)

    # Assert
    assert statuses == expected


async def test_flag_error_fails_closed(gated_client, flag_db):
    # Arrange
    await FeatureFlagStore.create_flag(key=FLAG, enabled=True)
    await FeatureFlagStore.create_rule(FLAG, INCLUDE, org_id=str(PILOT_ORG_ID))
    get_flag = patch(
        'server.services.feature_flag_service.FeatureFlagStore.get_flag',
        AsyncMock(side_effect=RuntimeError('db down')),
    )

    # Act
    with get_flag:
        statuses = await _list_as_member(gated_client, PILOT_ORG_ID)

    # Assert
    assert statuses == [status.HTTP_403_FORBIDDEN]

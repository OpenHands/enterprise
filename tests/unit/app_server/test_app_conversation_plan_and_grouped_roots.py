"""Tests for consistent cwd and plan-artifact resolution across grouped/provider workspaces.

Covers OSS→OHE parity (Enterprise issue #849): the launch-resolved working
directory (pinned in the ``archiveworkspacepath`` tag) and the provider-aware
PLAN.md path are the authoritative roots for the Files tab, file reads, and the
Preview→Build plan contract — never reconstructed from the sandbox-spec base
plus a repo name.
"""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, status
from fastapi.responses import JSONResponse

from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepository,
    AdditionalRepositoryStatus,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversationInfo,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    AGENT_SERVER,
    ConversationPlanArtifact,
    _conversation_roots,
    _conversation_working_dir,
    _resolve_file_path,
    _select_root,
    conversation_roots,
    get_conversation_plan,
    list_conversation_files,
    read_conversation_file,
)
from openhands.app_server.app_conversation.app_conversation_service_base import (
    get_project_dir,
)
from openhands.app_server.app_conversation.plan_artifact import compute_plan_path
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from tests.unit.app_server.test_app_conversation_router import (
    _make_agent_server_context,
)


def _bash_response(stdout='', exit_code=0):
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(
        return_value={'exit_code': exit_code, 'stdout': stdout, 'stderr': ''}
    )
    return response


def _httpx_client(response=None):
    client = AsyncMock()
    client.post = AsyncMock(return_value=response or _bash_response(''))
    return client


@contextmanager
def _listing_client(client):
    with patch(
        'openhands.app_server.app_conversation.app_conversation_router.'
        'get_httpx_client',
    ) as get_client:
        get_client.return_value.__aenter__.return_value = client
        yield


class TestGroupedWorkspaceRootResolution:
    """Resolve cwd from the launch-pinned working dir, not the sandbox-spec base."""

    @pytest.mark.asyncio
    async def test_list_uses_pinned_grouped_working_dir(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = _httpx_client()
        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            _listing_client(client),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
            )
        assert client.post.await_args.kwargs['json']['cwd'] == (
            f'/workspace/project/{conv_id.hex}/enterprise'
        )

    @pytest.mark.asyncio
    async def test_list_without_repository_uses_pinned_working_dir(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository=None,
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = _httpx_client()
        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            _listing_client(client),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
            )
        assert client.post.await_args.kwargs['json']['cwd'] == (
            f'/workspace/project/{conv_id.hex}'
        )

    def test_select_root_prefers_pinned_working_dir(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        root = _select_root(ctx, None)
        assert root.path == f'/workspace/project/{conv_id.hex}/enterprise'
        assert root.folder == 'enterprise'
        assert root.primary is True

    def test_select_root_falls_back_to_spec_working_dir_without_tag(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
        )
        root = _select_root(ctx, None)
        assert root.path == '/workspace/project/enterprise'

    def test_conversation_working_dir_reads_archive_tag(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            archive_workspace_path='/workspace/project/abc123',
        )
        assert _conversation_working_dir(ctx) == '/workspace/project/abc123'

    def test_resolve_file_path_anchors_on_grouped_root(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        # A path already inside the grouped root is used verbatim (no
        # re-anchoring, no double-prefix).
        grouped_root = f'/workspace/project/{conv_id.hex}/enterprise'
        assert _resolve_file_path(f'{grouped_root}/README.md', ctx) == (
            f'{grouped_root}/README.md'
        )

    def test_resolve_file_path_remaps_stale_default_under_grouped_root(self):
        """A NO_GROUPING-style frontend path is re-anchored under the grouped
        cwd: the stale default ``/workspace/project/enterprise`` is rewritten to
        the runtime's grouped clone location, preserving the relative path."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',  # sandbox-spec base (NO_GROUPING convention)
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        assert (
            _resolve_file_path('/workspace/project/enterprise/README.md', ctx)
            == f'/workspace/project/{conv_id.hex}/enterprise/README.md'
        )

    def test_resolve_file_path_remaps_legacy_paths_in_a_home_workspace(self):
        """Once the sandbox spec's working dir is ``/home/openhands/project``
        the frontend can still send paths rooted at the old ``/workspace``
        convention (a conversation that predates the pinned tag); they are
        re-anchored under the real clone instead of 404-ing."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/home/openhands/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/home/openhands/project/{conv_id.hex}',
        )
        clone = f'/home/openhands/project/{conv_id.hex}/enterprise'
        assert (
            _resolve_file_path('/workspace/project/enterprise/README.md', ctx)
            == f'{clone}/README.md'
        )
        assert (
            _resolve_file_path('/home/openhands/project/enterprise/README.md', ctx)
            == f'{clone}/README.md'
        )
        assert (
            _resolve_file_path('/workspace/project/.agents_tmp/PLAN.md', ctx)
            == f'{clone}/.agents_tmp/PLAN.md'
        )

    def test_resolve_file_path_remaps_stale_default_with_project_base(self):
        """Same remap as above, but with the production sandbox-spec base
        (``/workspace/project``) rather than ``/workspace``. Without the
        ``{working_dir}/{repo_name}`` stale root, only the bare
        ``/workspace/project`` matched, so the repository folder ended up in
        the resolved path twice (``.../enterprise/enterprise/...``)."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',  # production sandbox-spec base
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        assert (
            _resolve_file_path('/workspace/project/enterprise/README.md', ctx)
            == f'/workspace/project/{conv_id.hex}/enterprise/README.md'
        )

    def test_roots_match_across_grouping_strategies(self):
        """NO_GROUPING and a grouped strategy serve the same folder name and
        primary flag; only the absolute path differs by the grouped cwd prefix,
        which is exactly the launch invariant the parity work enforces."""
        conv_id = uuid4()
        no_group = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path='/workspace/project',
        )
        grouped = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        ng = _conversation_roots(no_group)[0]
        g = _conversation_roots(grouped)[0]
        assert ng.folder == g.folder == 'enterprise'
        assert ng.primary and g.primary
        assert ng.path == '/workspace/project/enterprise'
        assert g.path == f'/workspace/project/{conv_id.hex}/enterprise'


class TestWorkspaceContainment:
    """Root fences are never loosened to accommodate path guesses."""

    @pytest.mark.asyncio
    async def test_parent_traversal_path_is_rejected_for_listing(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = _httpx_client()
        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            _listing_client(client),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=f'/workspace/project/{conv_id.hex}/enterprise/../other-repo',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
            )
        assert client.post.await_args.kwargs['json']['cwd'] == (
            f'/workspace/project/{conv_id.hex}/enterprise'
        )

    @pytest.mark.asyncio
    async def test_sibling_repository_is_not_listable_without_repository_param(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = _httpx_client()
        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            _listing_client(client),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=f'/workspace/project/{conv_id.hex}/other-repo',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
            )
        assert client.post.await_args.kwargs['json']['cwd'] == (
            f'/workspace/project/{conv_id.hex}/enterprise'
        )

    def test_unknown_repository_folder_is_404(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        with pytest.raises(HTTPException) as exc_info:
            _select_root(ctx, 'not-a-cloned-folder')
        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    def test_resolve_file_path_rejects_escape_outside_root(self):
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        for escape in (
            '/etc/passwd',
            f'/workspace/project/{conv_id.hex}/enterprise/../../../../etc/passwd',
            '../../../../etc/passwd',
        ):
            with pytest.raises(HTTPException) as exc_info:
                _resolve_file_path(escape, ctx)
            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    def test_resolve_file_path_dotdot_cannot_reach_sibling_conversation(self):
        conv_a = uuid4()
        conv_b = uuid4()
        ctx = _make_agent_server_context(
            conv_a,
            working_dir='/workspace/project',
            archive_workspace_path=f'/workspace/project/{conv_a.hex}',
        )
        root = f'/workspace/project/{conv_a.hex}'
        resolved = _resolve_file_path(f'{root}/../{conv_b.hex}/secret.txt', ctx)
        assert resolved == f'{root}/{conv_b.hex}/secret.txt'
        assert _resolve_file_path(f'{root}/src/../README.md', ctx) == (
            f'{root}/README.md'
        )

    def test_no_sibling_access_across_conversations(self):
        """Two co-located conversations resolve distinct roots; neither can name
        the other's folder and read it through ``repository``."""
        conv_a = uuid4()
        conv_b = uuid4()
        ctx_a = _make_agent_server_context(
            conv_a,
            working_dir='/workspace/project',
            selected_repository='OpenHands/a',
            archive_workspace_path=f'/workspace/project/{conv_a.hex}',
        )
        ctx_b = _make_agent_server_context(
            conv_b,
            working_dir='/workspace/project',
            selected_repository='OpenHands/b',
            archive_workspace_path=f'/workspace/project/{conv_b.hex}',
        )
        root_a = _select_root(ctx_a, None)
        root_b = _select_root(ctx_b, None)
        assert root_a.path != root_b.path
        # Conversation A cannot select B's folder.
        with pytest.raises(HTTPException) as exc_info:
            _select_root(ctx_a, root_b.folder)
        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND


class TestComputePlanPath:
    """The shared plan-path resolver is provider-aware and anchor-correct."""

    def test_default_provider_uses_agents_tmp(self):
        assert compute_plan_path('/workspace/project', None) == (
            '/workspace/project/.agents_tmp/PLAN.md'
        )

    def test_github_uses_agents_tmp(self):
        assert compute_plan_path('/workspace/project', ProviderType.GITHUB) == (
            '/workspace/project/.agents_tmp/PLAN.md'
        )

    def test_gitlab_uses_agents_tmp_config(self):
        assert compute_plan_path('/workspace/project', ProviderType.GITLAB) == (
            '/workspace/project/agents-tmp-config/PLAN.md'
        )

    def test_azure_devops_uses_agents_tmp_config(self):
        assert compute_plan_path('/workspace/project', ProviderType.AZURE_DEVOPS) == (
            '/workspace/project/agents-tmp-config/PLAN.md'
        )

    def test_anchored_on_grouped_working_dir(self):
        grouped = '/workspace/project/abc123/enterprise'
        assert compute_plan_path(grouped, None) == (
            '/workspace/project/abc123/enterprise/.agents_tmp/PLAN.md'
        )


@pytest.mark.parametrize('grouped', [False, True])
@pytest.mark.parametrize('selected_repository', [None, 'OpenHands/enterprise'])
def test_plan_root_matches_launch_project_dir(grouped, selected_repository):
    conversation_id = uuid4()
    sandbox_working_dir = '/workspace/project'
    launch_working_dir = (
        f'{sandbox_working_dir}/{conversation_id.hex}'
        if grouped
        else sandbox_working_dir
    )
    ctx = _make_agent_server_context(
        conversation_id,
        working_dir=sandbox_working_dir,
        selected_repository=selected_repository,
        archive_workspace_path=launch_working_dir,
    )

    assert _select_root(ctx, None).path == get_project_dir(
        launch_working_dir, selected_repository
    )


@pytest.mark.asyncio
class TestGetConversationPlan:
    """The typed ``/plan`` contract resolves and reads the plan artifact."""

    def _make_ctx(self, conv_id, git_provider=None, archive_workspace_path=None):
        return _make_agent_server_context(
            conv_id,
            working_dir='/workspace/project',
            selected_repository='OpenHands/enterprise',
            git_provider=git_provider,
            archive_workspace_path=archive_workspace_path,
        )

    async def _get_plan(self, ctx, client):
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            return await get_conversation_plan(
                conversation_id=ctx.conversation.id,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

    async def test_returns_resolved_path_and_content(self):
        conv_id = uuid4()
        ctx = self._make_ctx(
            conv_id,
            git_provider=ProviderType.GITHUB,
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = AsyncMock()
        client.get = AsyncMock(
            return_value=httpx.Response(200, content=b'# Plan\n- step 1')
        )

        result = await self._get_plan(ctx, client)

        assert isinstance(result, ConversationPlanArtifact)
        assert result.exists is True
        assert result.content == '# Plan\n- step 1'
        assert result.path == (
            f'/workspace/project/{conv_id.hex}/enterprise/.agents_tmp/PLAN.md'
        )
        call = client.get.await_args
        assert call.args[0] == 'http://agent.test/api/file/download'
        assert call.kwargs['params'] == {'path': result.path}
        assert call.kwargs['headers'] == {'X-Session-API-Key': 'sess-key'}

    async def test_missing_plan_reports_not_existing(self):
        conv_id = uuid4()
        ctx = self._make_ctx(
            conv_id,
            git_provider=ProviderType.GITLAB,
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = AsyncMock()
        client.get = AsyncMock(return_value=httpx.Response(404))

        result = await self._get_plan(ctx, client)

        assert result.exists is False
        assert result.content == ''
        assert result.path == (
            f'/workspace/project/{conv_id.hex}/enterprise/agents-tmp-config/PLAN.md'
        )

    async def test_paused_sandbox_is_409(self):
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_plan(
                    conversation_id=uuid4(),
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                )
        assert exc_info.value.status_code == status.HTTP_409_CONFLICT

    async def test_unreachable_conversation_is_404(self):
        not_found = JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND, content={'error': 'nope'}
        )
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=not_found),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_plan(
                    conversation_id=uuid4(),
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                )
        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        'get_mock',
        [
            AsyncMock(return_value=httpx.Response(500, text='boom')),
            AsyncMock(side_effect=httpx.ConnectError('down')),
            AsyncMock(return_value=httpx.Response(200, content=b'\xff\xfe')),
        ],
        ids=['runtime-5xx', 'unreachable', 'not-utf8'],
    )
    async def test_read_error_is_502_not_missing(self, get_mock):
        """A failed read is distinguishable from a plan that was never written."""
        conv_id = uuid4()
        ctx = self._make_ctx(
            conv_id,
            git_provider=ProviderType.AZURE_DEVOPS,
            archive_workspace_path=f'/workspace/project/{conv_id.hex}',
        )
        client = AsyncMock()
        client.get = get_mock

        with pytest.raises(HTTPException) as exc_info:
            await self._get_plan(ctx, client)
        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY


@pytest.mark.asyncio
class TestReadConversationFileDefaultPlan:
    """The default read uses the plan, and explicit paths can select a repo."""

    @pytest.mark.parametrize(
        ('repository', 'file_path', 'expected_path'),
        [
            (None, '', 'enterprise/agents-tmp-config/PLAN.md'),
            ('sdk', '', 'enterprise/agents-tmp-config/PLAN.md'),
            ('sdk', 'README.md', 'sdk/README.md'),
        ],
        ids=[
            'default-plan',
            'plan-ignores-repository',
            'explicit-file-uses-repository',
        ],
    )
    async def test_repository_only_applies_to_explicit_file_paths(
        self, tmp_path, repository, file_path, expected_path
    ):
        conv_id = uuid4()
        conv = MagicMock()
        conv.id = conv_id
        conv.sandbox_id = 'sandbox-1'
        conv.selected_repository = 'OpenHands/enterprise'
        conv.git_provider = ProviderType.AZURE_DEVOPS
        working_dir = f'/workspace/project/{conv_id.hex}'
        conv.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: working_dir}
        conv.additional_repositories = [
            AdditionalRepository(
                repository='OpenHands/sdk',
                git_provider=ProviderType.GITHUB,
                folder='sdk',
                path=f'{working_dir}/sdk',
                status=AdditionalRepositoryStatus.CLONED,
            )
        ]
        sandbox = MagicMock()
        sandbox.status = SandboxStatus.RUNNING
        sandbox.session_api_key = 'sess-key'
        exposed_url = MagicMock()
        exposed_url.name = AGENT_SERVER
        exposed_url.url = 'http://localhost:1234'
        sandbox.exposed_urls = [exposed_url]
        sandbox.sandbox_spec_id = 'spec-1'
        sandbox_spec = MagicMock()
        sandbox_spec.working_dir = '/workspace/project'

        app_service = MagicMock()
        app_service.get_app_conversation = AsyncMock(return_value=conv)
        sb_service = MagicMock()
        sb_service.get_sandbox = AsyncMock(return_value=sandbox)
        spec_service = MagicMock()
        spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=sandbox_spec
        )

        contents = '# requested file'
        downloaded_file = tmp_path / 'downloaded.md'
        downloaded_file.write_text(contents, encoding='utf-8')
        named_temp = MagicMock()
        named_temp.__enter__.return_value.name = str(downloaded_file)
        named_temp.__exit__.return_value = False

        workspace = AsyncMock()
        workspace.file_download = AsyncMock(return_value=MagicMock(success=True))

        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'AsyncRemoteWorkspace',
                return_value=workspace,
            ),
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'tempfile.NamedTemporaryFile',
                return_value=named_temp,
            ),
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'sandbox_url_for_app_server',
                side_effect=lambda u: u,
            ),
        ):
            result = await read_conversation_file(
                conversation_id=conv_id,
                file_path=file_path,
                repository=repository,
                app_conversation_service=app_service,
                sandbox_service=sb_service,
                sandbox_spec_service=spec_service,
            )

        assert result == contents
        workspace.file_download.assert_awaited_once_with(
            source_path=f'{working_dir}/{expected_path}',
            destination_path=str(downloaded_file),
        )


class TestConversationRootsDoc:
    """Sanity checks for the shared roots builder used by the router."""

    def test_primary_first_then_cloned_additionals(self):
        additionals = [
            AdditionalRepository(
                repository='OpenHands/sdk',
                git_provider=ProviderType.GITHUB,
                folder='sdk',
                path='/workspace/project/sdk',
                status=AdditionalRepositoryStatus.CLONED,
            ),
            AdditionalRepository(
                repository='OpenHands/broken',
                git_provider=ProviderType.GITHUB,
                folder='broken',
                path='/workspace/project/broken',
                status=AdditionalRepositoryStatus.FAILED,
            ),
        ]
        roots = conversation_roots(
            '/workspace/project',
            'OpenHands/enterprise',
            additionals,
        )
        assert [r.folder for r in roots] == ['enterprise', 'sdk']
        assert roots[0].primary is True
        assert roots[1].primary is False


class TestAppConversationInfoPlanPath:
    """``plan_path`` on the conversation metadata is the planner's PLAN.md path."""

    @staticmethod
    def _info(**kwargs):
        return AppConversationInfo(created_by_user_id='u1', sandbox_id='sb1', **kwargs)

    @pytest.mark.parametrize(
        ('provider', 'selected_repository', 'working_dir', 'expected'),
        [
            (
                ProviderType.GITHUB,
                'OpenHands/enterprise',
                '/workspace/project',
                '/workspace/project/enterprise/.agents_tmp/PLAN.md',
            ),
            (
                ProviderType.GITLAB,
                'group/sub/app',
                '/workspace/project/abc123',
                '/workspace/project/abc123/app/agents-tmp-config/PLAN.md',
            ),
            (
                ProviderType.AZURE_DEVOPS,
                'org/proj/repo',
                '/workspace/project/abc123',
                '/workspace/project/abc123/repo/agents-tmp-config/PLAN.md',
            ),
            (
                None,
                None,
                '/workspace/project/abc123',
                '/workspace/project/abc123/.agents_tmp/PLAN.md',
            ),
        ],
    )
    def test_plan_path_matches_planner_path(
        self, provider, selected_repository, working_dir, expected
    ):
        info = self._info(
            git_provider=provider,
            selected_repository=selected_repository,
            tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: working_dir},
        )
        assert info.plan_path == expected
        assert info.model_dump()['plan_path'] == expected

    def test_plan_path_is_none_without_pinned_working_dir(self):
        info = self._info(git_provider=ProviderType.GITLAB)
        assert info.plan_path is None
        assert info.model_dump()['plan_path'] is None

"""Unit tests for the methods in LiveStatusAppConversationService."""

import asyncio
import copy
import io
import json
import logging
import os
import sys
import types
import zipfile
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError

from openhands.agent_server.models import (
    SendMessageRequest,
    StartConversationRequest,
    TextContent,
)
from openhands.app_server.acp_providers import (
    SURFACED_ACP_PROVIDERS,
)
from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepository,
    AdditionalRepositoryRequest,
    AdditionalRepositoryStatus,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AgentType,
    AppConversationInfo,
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
    AppConversationUpdateRequest,
    ConversationTrigger,
    SandboxWorkspace,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    ConversationExportAlreadyRunning,
    ConversationExportLockUnavailable,
    ConversationExportTooLarge,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
    LiveStatusAppConversationServiceInjector,
    SandboxRuntime,
    _compose_system_message_suffix,
    _exception_detail,
    _mint_git_credential_access_tokens_for_user,
    _require_budget_runtime,
    _resolve_title_llm_profile,
    azure_devops_context,
    effective_disabled_skills,
    get_sandbox_web_url,
)
from openhands.app_server.errors import ACPProviderNotAvailableError, SandboxError
from openhands.app_server.event_callback.memory_change_callback_processor import (
    MemoryChangeCallbackProcessor,
)
from openhands.app_server.event_callback.set_title_callback_processor import (
    SetTitleCallbackProcessor,
)
from openhands.app_server.integrations.provider import (
    CustomSecret,
    ProviderToken,
    ProviderType,
)
from openhands.app_server.integrations.service_types import SuggestedTask, TaskType
from openhands.app_server.sandbox.docker_sandbox_service import DockerSandboxService
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    ExposedUrl,
    SandboxInfo,
    SandboxPage,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    RemoteSandboxSpecInfo,
    SandboxSpecInfo,
)
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.services.jwt_service import JwtAudience
from openhands.app_server.settings.llm_profiles import LLMProfiles
from openhands.app_server.settings.provider_connections import ProviderConnections
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    Settings,
    _load_persisted_agent_settings,
    grouped_workspace_dir,
)
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user.user_models import (
    NamedOAuthSecret,
    NamedOAuthSecrets,
    UserInfo,
)
from openhands.app_server.user_auth.user_auth import AuthType, GitProviderSelection
from openhands.app_server.utils.redis_lock import RedisLockUnavailable
from openhands.sdk import Agent, AgentContext, Event
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import LLM
from openhands.sdk.secret import LookupSecret, StaticSecret
from openhands.sdk.settings import (
    ACP_PROVIDERS,
    ACPAgentSettings,
    ConversationSettings,
    OpenHandsAgentSettings,
    validate_agent_settings,
)
from openhands.sdk.skills import Skill
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.tool import ClientToolSpec, Tool
from openhands.sdk.workspace.remote.async_remote_workspace import AsyncRemoteWorkspace


def _runtime_agent(request):
    from openhands.sdk.launch import LaunchRuntime, ResolvedLaunch, finalize

    source = request.agent
    if source is None:
        source = ResolvedLaunch(
            settings=validate_agent_settings(request.agent_settings)
        )
    return finalize(
        source,
        LaunchRuntime(browser_available=True, acp_skill_sourcing='openhands_managed'),
        additions=request.agent_launch_additions,
    ).agent


def _eval_proxy_connections():
    """Org provider connections with one linked-profile target."""
    from openhands.app_server.settings.provider_connections import (
        ProviderConnection,
        ProviderConnections,
    )

    return ProviderConnections(
        connections={
            'eval_proxy': ProviderConnection(
                id='eval_proxy',
                display_name='Eval proxy',
                api_key=SecretStr('sk-eval-proxy'),
                base_url='https://llm-proxy.eval.example.test',
            )
        }
    )


class _AsyncSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return None


def _async_iter(items):
    async def iter_items():
        for item in items:
            yield item

    return iter_items()


class _FakeExportLock:
    def __init__(self):
        self.name = 'fake-lock'
        self.released = False
        self.reacquired = False

    async def reacquire(self):
        self.reacquired = True

    async def release(self):
        self.released = True


def _build_test_user_agent_settings(user: SimpleNamespace) -> OpenHandsAgentSettings:
    llm_vals: dict = {}
    model = getattr(user, 'llm_model', '') or ''
    llm_vals['model'] = model

    llm_api_key = getattr(user, 'llm_api_key', None)
    if llm_api_key:
        llm_vals['api_key'] = llm_api_key

    llm_base_url = getattr(user, 'llm_base_url', None)
    if llm_base_url:
        llm_vals['base_url'] = llm_base_url

    agent_vals: dict = {'llm': llm_vals}

    mcp_config = getattr(user, '_mcp_config', None) or getattr(user, 'mcp_config', None)
    if mcp_config:
        agent_vals['mcp_config'] = mcp_config.model_dump(mode='python')

    return Settings(agent_settings=agent_vals).agent_settings


_SERVICE_LOGGER = (
    'openhands.app_server.app_conversation.live_status_app_conversation_service'
)

_CODEX_AUTH = json.dumps(
    {'auth_mode': 'chatgpt', 'tokens': {'refresh_token': 'r0', 'access_token': 'a0'}}
)


class _TestUserInfo(SimpleNamespace):
    @property
    def agent_settings(self) -> OpenHandsAgentSettings:
        override = getattr(self, '_agent_settings_override', None)
        if override is not None:
            return override
        return _build_test_user_agent_settings(self)

    @agent_settings.setter
    def agent_settings(self, value):
        object.__setattr__(self, '_agent_settings_override', value)

    @property
    def llm_profiles(self) -> LLMProfiles:
        # Real UserInfo always carries llm_profiles; default to empty unless a
        # test sets profiles.
        override = getattr(self, '_llm_profiles_override', None)
        if override is not None:
            return override
        return LLMProfiles(profiles={})

    @llm_profiles.setter
    def llm_profiles(self, value):
        object.__setattr__(self, '_llm_profiles_override', value)

    @property
    def registered_marketplaces(self) -> list:
        # Real UserInfo (via Settings) always carries registered_marketplaces,
        # defaulting to an empty list. Mirror that so marketplace composition at
        # conversation start doesn't raise AttributeError on the fake.
        override = getattr(self, '_registered_marketplaces_override', None)
        if override is not None:
            return override
        return []

    @registered_marketplaces.setter
    def registered_marketplaces(self, value):
        object.__setattr__(self, '_registered_marketplaces_override', value)

    @property
    def conversation_settings(self) -> ConversationSettings:
        kwargs: dict = {
            'confirmation_mode': getattr(self, 'confirmation_mode', False),
            'security_analyzer': getattr(self, 'security_analyzer', None),
        }
        max_iter = getattr(self, 'max_iterations', None)
        if max_iter is not None:
            kwargs['max_iterations'] = max_iter
        return ConversationSettings(**kwargs)

    def to_agent_settings(self) -> OpenHandsAgentSettings:
        return self.agent_settings


class TestEffectiveDisabledSkills:
    """effective_disabled_skills() unions the member-, profile- and request-level deny-lists.

    A skill disabled at any level stays off. The profile's deny-list rides the
    resolved agent_settings.agent_context.disabled_skills (stamped by the SDK
    resolver, #4017); the member's rides user.disabled_skills.
    """

    def _user(self, member, profile_disabled):
        user = _TestUserInfo(disabled_skills=member)
        user.agent_settings = OpenHandsAgentSettings(
            agent_context=AgentContext(disabled_skills=profile_disabled)
        )
        return user

    def test_unions_member_and_profile_dedup_order_preserving(self):
        assert effective_disabled_skills(self._user(['a', 'b'], ['b', 'c'])) == [
            'a',
            'b',
            'c',
        ]

    def test_profile_only(self):
        assert effective_disabled_skills(self._user([], ['x'])) == ['x']

    def test_member_only_on_non_profile_launch(self):
        # Non-profile launch: resolved context carries no profile deny-list.
        user = _TestUserInfo(disabled_skills=['m'])
        user.agent_settings = OpenHandsAgentSettings(agent_context=AgentContext())
        assert effective_disabled_skills(user) == ['m']

    def test_missing_name_carried_as_noop_never_raises(self):
        # A disabled name absent from any catalog is still returned; the deny is a
        # no-op at load time (nothing to remove), never an error.
        assert effective_disabled_skills(self._user([], ['nope'])) == ['nope']

    def test_empty_when_nothing_disabled(self):
        assert effective_disabled_skills(self._user([], [])) == []

    def test_unions_request_deny_list_with_member_and_profile(self):
        # A per-request deny-list (conversation REST API) is a third source: a
        # skill disabled at any level stays off, order-preserving de-dup.
        assert effective_disabled_skills(
            self._user(['a'], ['b']), request_disabled_skills=['c', 'b', 'c']
        ) == ['a', 'b', 'c']


# Env var used by openhands SDK LLM to skip context-window validation (e.g. for gpt-4 in tests)
_ALLOW_SHORT_CONTEXT_WINDOWS = 'ALLOW_SHORT_CONTEXT_WINDOWS'


@pytest.fixture(autouse=True)
def allow_short_context_windows():
    """Allow small context windows so unit tests can create LLM with gpt-4 etc."""
    old = os.environ.pop(_ALLOW_SHORT_CONTEXT_WINDOWS, None)
    os.environ[_ALLOW_SHORT_CONTEXT_WINDOWS] = 'true'
    try:
        yield
    finally:
        if old is not None:
            os.environ[_ALLOW_SHORT_CONTEXT_WINDOWS] = old
        else:
            os.environ.pop(_ALLOW_SHORT_CONTEXT_WINDOWS, None)


def test_title_profile_resolution_prefers_available_explicit_profile():
    profiles = LLMProfiles()
    profiles.save('Default', LLM(model='openai/gpt-4o'))
    profiles.save('Titles', LLM(model='anthropic/claude-haiku-3-5'))
    profiles.active = 'Default'
    user = _TestUserInfo(title_llm_profile='Titles')
    user.llm_profiles = profiles

    assert _resolve_title_llm_profile(user) == 'Titles'


def test_title_profile_resolution_falls_back_to_available_active_profile():
    profiles = LLMProfiles()
    profiles.save('Default', LLM(model='openai/gpt-4o'))
    profiles.active = 'Default'
    user = _TestUserInfo(title_llm_profile='Deleted')
    user.llm_profiles = profiles

    assert _resolve_title_llm_profile(user) == 'Default'


def test_title_profile_resolution_omits_unseedable_profiles():
    profiles = LLMProfiles()
    profiles.save('../unsafe', LLM(model='openai/gpt-4o'))
    profiles.active = '../unsafe'
    user = _TestUserInfo(title_llm_profile='../unsafe')
    user.llm_profiles = profiles

    assert _resolve_title_llm_profile(user) is None


class TestLiveStatusAppConversationService:
    """Test cases for the methods in LiveStatusAppConversationService."""

    def setup_method(self):
        """Set up test fixtures."""
        # Create mock dependencies
        self.mock_user_context = Mock(spec=UserContext)
        self.mock_user_auth = Mock()
        self.mock_user_context.user_auth = self.mock_user_auth
        self.mock_user_context.get_user_email = AsyncMock(return_value=None)
        self.mock_user_context.get_named_oauth_secrets = AsyncMock(return_value=None)
        self.mock_jwt_service = Mock()
        self.mock_sandbox_service = Mock()
        self.mock_sandbox_spec_service = Mock()
        self.mock_sandbox_spec_service.is_sandbox_spec_accessible = AsyncMock(
            return_value=True
        )
        # A deployment whose specs name no egress group (PRD-224).
        self.mock_sandbox_spec_service.has_egress_groups = AsyncMock(return_value=False)
        self.mock_app_conversation_info_service = Mock()
        self.mock_app_conversation_start_task_service = Mock()
        self.mock_event_callback_service = Mock()
        self.mock_event_service = Mock()
        self.mock_httpx_client = Mock()
        self.mock_pending_message_service = Mock()

        # Create service instance
        self.service = LiveStatusAppConversationService(
            init_git_in_empty_workspace=True,
            user_context=self.mock_user_context,
            app_conversation_info_service=self.mock_app_conversation_info_service,
            app_conversation_start_task_service=self.mock_app_conversation_start_task_service,
            event_callback_service=self.mock_event_callback_service,
            event_service=self.mock_event_service,
            sandbox_service=self.mock_sandbox_service,
            sandbox_spec_service=self.mock_sandbox_spec_service,
            jwt_service=self.mock_jwt_service,
            pending_message_service=self.mock_pending_message_service,
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=20,
            httpx_client=self.mock_httpx_client,
            web_url='https://test.example.com',
            openhands_provider_base_url='https://provider.example.com',
            access_token_hard_timeout=None,
            app_mode='test',
        )

        self.service._ensure_profile_runtime = AsyncMock(
            return_value=SandboxRuntime(browser_available=True, sdk_version='1.54.0')
        )

        # Mock user info
        self.mock_user = _TestUserInfo(
            id='test_user_123',
            llm_model='gpt-4',
            llm_base_url='https://api.openai.com/v1',
            llm_api_key='test_api_key',
            sandbox_grouping_strategy=SandboxGroupingStrategy.ADD_TO_ANY,
            confirmation_mode=False,
            security_analyzer='llm',
            search_api_key=None,
            mcp_config=None,
            disabled_skills=[],
            git_full_clone=False,
        )

        # Mock sandbox
        self.mock_sandbox = Mock(spec=SandboxInfo)
        self.mock_sandbox.id = uuid4()
        self.mock_sandbox.status = SandboxStatus.RUNNING

        # Stable conversation ID for tests that call _configure_llm_and_mcp directly
        self.conversation_id = uuid4()

        # Default mock for hooks loading - returns None (no hooks found)
        # Tests that specifically test hooks loading can override this mock
        self.service._load_hooks_from_workspace = AsyncMock(return_value=None)

    # -- Codex credential binding (OHE-3289) --------------------------------

    def _codex_user(self) -> _TestUserInfo:
        user = _TestUserInfo(
            id='test_user_123',
            llm_model='gpt-4',
            sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
        )
        user.agent_settings = ACPAgentSettings(
            acp_server='codex', acp_model='gpt-5.5/high'
        )
        return user

    def _use_owner_secrets(self, codex_auth: str | None) -> Mock:
        """Give the service an authenticated context whose personal secrets hold
        ``codex_auth`` (or no ``CODEX_AUTH_JSON`` at all). Returns the user auth."""
        custom = {}
        if codex_auth is not None:
            custom['CODEX_AUTH_JSON'] = CustomSecret(secret=SecretStr(codex_auth))
        store = Mock()
        store.load_personal = AsyncMock(return_value=Secrets(custom_secrets=custom))
        user_auth = Mock()
        user_auth.get_secrets_store = AsyncMock(return_value=store)
        self.service.user_context = AuthUserContext(user_auth=user_auth)
        return user_auth

    def _sandbox(self, status: SandboxStatus, session_api_key: str | None):
        return SandboxInfo(
            id='sb-1',
            created_by_user_id='test_user_123',
            sandbox_spec_id='spec',
            status=status,
            session_api_key=session_api_key,
            exposed_urls=[
                ExposedUrl(
                    name=AGENT_SERVER, url='http://agent-server:8000', port=60000
                )
            ],
        )

    def _use_real_jwt_service(self):
        from tests.jwt_support import make_jwt_service

        self.service.jwt_service = make_jwt_service()

    def _agent_claims(self, secrets):
        from openhands.app_server.sandbox.sandbox_jwt import verify_agent_token

        return verify_agent_token(
            self.service.jwt_service, secrets['OPENHANDS_API_KEY'].get_value()
        )

    def test_agent_token_secret_is_a_signed_token_for_the_sandbox(self):
        self._use_real_jwt_service()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)
        org_id = uuid4()
        sandbox = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        sandbox.credential_org_id = org_id
        sandbox.sandbox_permission_level = 'read_only'

        secrets = self.service._agent_token_secret(sandbox)

        assert set(secrets) == {'OPENHANDS_API_KEY'}
        claims = self._agent_claims(secrets)
        assert claims.sandbox_id == 'sb-1'
        assert claims.user_id == 'test_user_123'
        assert claims.org_id == str(org_id)
        assert claims.level == 'read_only'
        assert secrets['OPENHANDS_API_KEY'].scope == 'personal'

    def test_agent_token_secret_defaults_to_full_access(self):
        self._use_real_jwt_service()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)

        secrets = self.service._agent_token_secret(
            self._sandbox(SandboxStatus.RUNNING, 'session-key')
        )

        assert self._agent_claims(secrets).level == 'full_access'

    def test_agent_token_secret_is_bound_to_the_current_session_key(self):
        from openhands.app_server.sandbox.sandbox_jwt import session_fingerprint
        from openhands.app_server.sandbox.sandbox_store import hash_session_api_key

        self._use_real_jwt_service()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)

        before = self.service._agent_token_secret(
            self._sandbox(SandboxStatus.RUNNING, 'key-before-resume')
        )
        after = self.service._agent_token_secret(
            self._sandbox(SandboxStatus.RUNNING, 'key-after-resume')
        )

        assert self._agent_claims(before).session_fingerprint == session_fingerprint(
            hash_session_api_key('key-before-resume')
        )
        assert (
            self._agent_claims(before).session_fingerprint
            != self._agent_claims(after).session_fingerprint
        )

    def test_agent_token_secret_is_empty_for_a_sandbox_without_an_owner(self):
        self._use_real_jwt_service()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)
        sandbox = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        sandbox.created_by_user_id = None

        assert self.service._agent_token_secret(sandbox) == {}

    def test_agent_token_secret_is_empty_for_a_sandbox_without_a_session_key(self):
        self._use_real_jwt_service()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)

        assert (
            self.service._agent_token_secret(self._sandbox(SandboxStatus.PAUSED, None))
            == {}
        )

    def test_agent_token_secret_is_empty_where_the_backend_cannot_check_it(self):
        self._use_real_jwt_service()
        self.service.sandbox_service = Mock()

        assert (
            self.service._agent_token_secret(
                self._sandbox(SandboxStatus.RUNNING, 'session-key')
            )
            == {}
        )

    @pytest.mark.asyncio
    async def test_activate_codex_credential_binding_binds_the_saved_credential(
        self,
    ):
        """A Codex start points the agent server's binding at the saved
        CODEX_AUTH_JSON through the sandbox-scoped callback, before the create."""
        conversation_id = uuid4()
        self._use_owner_secrets(_CODEX_AUTH)
        self.mock_httpx_client.put = AsyncMock(return_value=Mock())
        self.mock_jwt_service.create_jws_token.return_value = 'binding-token'

        await self.service._activate_codex_credential_binding(
            AppConversationStartRequest(),
            self._codex_user(),
            self._sandbox(SandboxStatus.RUNNING, 'session-key'),
            'http://agent-server:8000',
            conversation_id,
        )

        self.mock_httpx_client.put.assert_awaited_once()
        call = self.mock_httpx_client.put.await_args
        assert call.args[0] == (
            'http://agent-server:8000/api/conversations/'
            f'{conversation_id}/credential-bindings/CODEX_AUTH_JSON'
        )
        assert call.kwargs['json'] == {
            'url': (
                'https://test.example.com/api/v1/sandboxes/sb-1'
                '/credential-bindings/CODEX_AUTH_JSON'
            ),
            'headers': {'X-Access-Token': 'binding-token'},
        }
        assert call.kwargs['headers'] == {'X-Session-API-Key': 'session-key'}
        assert 'session-key' not in json.dumps(call.kwargs['json'])
        minted = self.mock_jwt_service.create_jws_token.call_args
        assert minted.kwargs['audience'] == JwtAudience.CODEX_CREDENTIAL_BINDING
        assert minted.kwargs['payload']['sandbox_id'] == 'sb-1'

    @pytest.mark.asyncio
    async def test_activate_codex_credential_binding_skips_without_a_saved_credential(
        self,
    ):
        """With no personal CODEX_AUTH_JSON to write back to, the start keeps
        today's static credential and the agent server is left alone."""
        self._use_owner_secrets(None)
        self.mock_httpx_client.put = AsyncMock()

        await self.service._activate_codex_credential_binding(
            AppConversationStartRequest(),
            self._codex_user(),
            self._sandbox(SandboxStatus.RUNNING, 'session-key'),
            'http://agent-server:8000',
            uuid4(),
        )

        self.mock_httpx_client.put.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_activate_codex_credential_binding_skips_an_inline_credential(
        self,
    ):
        """A CODEX_AUTH_JSON passed on the start request is a one-off that has
        no saved secret behind it, so nothing is bound and nothing is loaded."""
        user_auth = self._use_owner_secrets(_CODEX_AUTH)
        self.mock_httpx_client.put = AsyncMock()
        request = AppConversationStartRequest(
            secrets={'CODEX_AUTH_JSON': SecretStr(_CODEX_AUTH)}
        )

        await self.service._activate_codex_credential_binding(
            request,
            self._codex_user(),
            self._sandbox(SandboxStatus.RUNNING, 'session-key'),
            'http://agent-server:8000',
            uuid4(),
        )

        self.mock_httpx_client.put.assert_not_awaited()
        user_auth.get_secrets_store.assert_not_called()

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_rebinds_codex_credentials_after_a_resume(
        self,
    ):
        """Resuming a paused sandbox re-sends the Codex bindings its agent server
        waits for, using the session key it has once it is running."""
        paused = self._sandbox(SandboxStatus.PAUSED, None)
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        self.mock_sandbox_service.get_sandbox = AsyncMock(return_value=paused)
        self.mock_sandbox_service.resume_sandbox = AsyncMock(return_value=True)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(sandbox_id='sb-1'),
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.reactivate_sandbox_codex_credential_bindings',
            new=AsyncMock(),
        ) as rebind:
            async for _ in self.service._wait_for_sandbox_start(task):
                pass

        self.mock_sandbox_service.resume_sandbox.assert_awaited_once_with('sb-1')
        rebind.assert_awaited_once_with(
            self.mock_httpx_client,
            sandbox=running,
            agent_server_url='http://agent-server:8000',
            web_url='https://test.example.com',
            jwt_service=self.mock_jwt_service,
        )

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_leaves_a_running_sandbox_alone(self):
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        self.mock_sandbox_service.get_sandbox = AsyncMock(return_value=running)
        self.mock_sandbox_service.resume_sandbox = AsyncMock()
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(sandbox_id='sb-1'),
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.reactivate_sandbox_codex_credential_bindings',
            new=AsyncMock(),
        ) as rebind:
            async for _ in self.service._wait_for_sandbox_start(task):
                pass

        self.mock_sandbox_service.resume_sandbox.assert_not_awaited()
        rebind.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_seed_sandbox_profiles_upserts_resolved_keys_and_prunes(self):
        """Pushes each profile to the sandbox with its key resolved (managed key
        injected, BYOR key kept), then deletes profiles that no longer exist on
        the app-server.
        """
        user = SimpleNamespace(
            id='member-user',
            llm_profiles=LLMProfiles(
                profiles={
                    'Managed': LLM(model='litellm_proxy/minimax-m2.7', usage_id='p'),
                    'BYOR': LLM(
                        model='anthropic/claude-sonnet-4-6',
                        api_key='byor-key',
                        usage_id='p',
                    ),
                    # Org names aren't character-restricted; this one must be
                    # skipped so it can't path-inject the request URL.
                    '../evil': LLM(model='openai/gpt-4o', usage_id='p'),
                }
            ),
            agent_settings=SimpleNamespace(
                llm=LLM(
                    model='openhands/gpt-5.5',
                    api_key=SecretStr('poisoned-owner-key'),
                )
            ),
        )
        self.mock_user_context.get_user_info = AsyncMock(return_value=user)
        refreshed_llm = LLM(
            model='openhands/gpt-5.5',
            api_key=SecretStr('managed-key'),
        )
        self.service._maybe_refresh_managed_llm_key = AsyncMock(
            return_value=refreshed_llm
        )

        ok = Mock(raise_for_status=Mock())
        listing = Mock(raise_for_status=Mock())
        listing.json = Mock(
            return_value={
                'profiles': [{'name': 'Managed'}, {'name': 'BYOR'}, {'name': 'Gone'}]
            }
        )
        self.mock_httpx_client.post = AsyncMock(return_value=ok)
        self.mock_httpx_client.get = AsyncMock(return_value=listing)
        self.mock_httpx_client.delete = AsyncMock(return_value=ok)

        await self.service._seed_sandbox_profiles('http://agent.test', 'sess-key')

        self.service._maybe_refresh_managed_llm_key.assert_awaited_once_with(
            user, user.agent_settings.llm
        )

        base = 'http://agent.test/api/profiles'
        pushed = {
            call.args[0]: call.kwargs['json']['llm']
            for call in self.mock_httpx_client.post.call_args_list
        }
        # Managed profile (no stored key) falls back to the effective key; BYOR
        # keeps its own.
        assert pushed[f'{base}/Managed']['api_key'] == 'managed-key'
        assert pushed[f'{base}/BYOR']['api_key'] == 'byor-key'
        # The unsafe-named profile is skipped entirely (never POSTed).
        assert self.mock_httpx_client.post.await_count == 2
        assert not any('evil' in url for url in pushed)
        # The profile deleted on the app-server is pruned from the sandbox.
        self.mock_httpx_client.delete.assert_awaited_once()
        assert self.mock_httpx_client.delete.await_args.args[0] == f'{base}/Gone'

    async def test_seed_sandbox_profiles_resolves_linked_profiles(self):
        """A linked profile is seeded with its connection's key and base_url and
        without the link: the agent server's profile store drops inline
        credentials from any profile that still has ``provider_connection_id``.
        A profile whose connection is missing is seeded with no key."""
        user = SimpleNamespace(
            id='member-user',
            llm_profiles=LLMProfiles(
                profiles={
                    'Eval': LLM(
                        model='litellm_proxy/anthropic/claude-haiku',
                        provider_connection_id='eval_proxy',
                        usage_id='p',
                    ),
                    'Dangling': LLM(
                        model='anthropic/claude-haiku',
                        provider_connection_id='gone',
                        usage_id='p',
                    ),
                }
            ),
            agent_settings=SimpleNamespace(
                llm=LLM(model='openhands/gpt-5.5', api_key=SecretStr('managed-key'))
            ),
        )
        self.mock_user_context.get_user_info = AsyncMock(return_value=user)
        self.mock_user_context.get_provider_connections = AsyncMock(
            return_value=_eval_proxy_connections()
        )
        self.service._maybe_refresh_managed_llm_key = AsyncMock(
            return_value=user.agent_settings.llm
        )
        ok = Mock(raise_for_status=Mock())
        listing = Mock(raise_for_status=Mock())
        listing.json = Mock(return_value={'profiles': []})
        self.mock_httpx_client.post = AsyncMock(return_value=ok)
        self.mock_httpx_client.get = AsyncMock(return_value=listing)

        await self.service._seed_sandbox_profiles('http://agent.test', 'sess-key')

        base = 'http://agent.test/api/profiles'
        pushed = {
            call.args[0]: call.kwargs['json']['llm']
            for call in self.mock_httpx_client.post.call_args_list
        }
        assert pushed[f'{base}/Eval']['api_key'] == 'sk-eval-proxy'
        assert pushed[f'{base}/Eval']['base_url'] == (
            'https://llm-proxy.eval.example.test'
        )
        assert 'provider_connection_id' not in pushed[f'{base}/Eval']
        assert 'api_key' not in pushed[f'{base}/Dangling']

    def _profile_owner(self, **profiles: LLM) -> SimpleNamespace:
        user = SimpleNamespace(
            id='test_user_123',
            llm_profiles=LLMProfiles(profiles=profiles),
            agent_settings=SimpleNamespace(
                llm=LLM(model='openhands/gpt-5.5', api_key=SecretStr('managed-key'))
            ),
        )
        self.mock_user_context.get_user_info = AsyncMock(return_value=user)
        self.service._maybe_refresh_managed_llm_key = AsyncMock(
            return_value=user.agent_settings.llm
        )
        return user

    @pytest.mark.asyncio
    async def test_restore_llm_profiles_after_resume_seeds_with_the_current_key(
        self, caplog: pytest.LogCaptureFixture
    ):
        """A resumed pod's profile store is empty and its session key rotated:
        every saved profile is seeded again, through the customer gateway
        binding, with the key the resumed sandbox now has."""
        self._profile_owner(
            **{
                'synthetic-implement': LLM(
                    model='litellm_proxy/minimax-m2.7', usage_id='p'
                ),
                'synthetic-review': LLM(
                    model='anthropic/claude-sonnet-4-6', api_key='byor', usage_id='p'
                ),
            }
        )
        resumed = self._sandbox(SandboxStatus.RUNNING, 'rotated-session-key')
        ok = Mock(raise_for_status=Mock())
        listing = Mock(raise_for_status=Mock())
        listing.json = Mock(return_value={'profiles': []})
        self.mock_httpx_client.post = AsyncMock(return_value=ok)
        self.mock_httpx_client.get = AsyncMock(return_value=listing)
        self.mock_httpx_client.delete = AsyncMock(return_value=ok)
        bound_to = []

        async def bind(llm, sandbox):
            bound_to.append(sandbox)
            return llm

        with (
            patch(
                'openhands.app_server.app_conversation.live_status_app_conversation_service.customer_gateway_hooks.bind_profile_llm',
                new=bind,
            ),
            caplog.at_level(logging.INFO, logger=_SERVICE_LOGGER),
        ):
            await self.service.restore_llm_profiles_after_resume(resumed)

        base = f'{self.service._get_agent_server_url(resumed)}/api/profiles'
        posted = {
            call.args[0]: call.kwargs['headers']
            for call in self.mock_httpx_client.post.call_args_list
        }
        assert set(posted) == {
            f'{base}/synthetic-implement',
            f'{base}/synthetic-review',
        }
        assert all(
            headers == {'X-Session-API-Key': 'rotated-session-key'}
            for headers in posted.values()
        )
        assert bound_to == [resumed, resumed]
        # The store was empty: nothing sandbox-only to prune.
        self.mock_httpx_client.delete.assert_not_awaited()
        assert 'llm_profiles:restored_after_resume' in caplog.text
        assert 'resume_restore_incomplete' not in caplog.text

    @pytest.mark.asyncio
    async def test_restore_llm_profiles_after_resume_reports_a_partial_seed(
        self, caplog: pytest.LogCaptureFixture
    ):
        """One profile the agent server refuses is reported by name; the rest
        are still seeded and nothing is raised to the resume task."""
        self._profile_owner(
            **{
                'synthetic-ok': LLM(model='openai/gpt-4o', api_key='k', usage_id='p'),
                'synthetic-bad': LLM(model='openai/gpt-4o', api_key='k', usage_id='p'),
            }
        )

        async def post(url, **kwargs):
            if url.endswith('/synthetic-bad'):
                raise httpx.ConnectError('refused')
            return Mock(raise_for_status=Mock())

        listing = Mock(raise_for_status=Mock())
        listing.json = Mock(return_value={'profiles': [{'name': 'synthetic-ok'}]})
        self.mock_httpx_client.post = AsyncMock(side_effect=post)
        self.mock_httpx_client.get = AsyncMock(return_value=listing)

        with caplog.at_level(logging.WARNING, logger=_SERVICE_LOGGER):
            await self.service.restore_llm_profiles_after_resume(
                self._sandbox(SandboxStatus.RUNNING, 'rotated-session-key')
            )

        assert self.mock_httpx_client.post.await_count == 2
        incomplete = [
            r for r in caplog.records if 'resume_restore_incomplete' in r.getMessage()
        ]
        assert len(incomplete) == 1
        assert incomplete[0].failed == ['synthetic-bad']
        assert incomplete[0].seeded == 1
        assert incomplete[0].sandbox_id == 'sb-1'

    @pytest.mark.asyncio
    async def test_restore_llm_profiles_after_resume_sends_nothing_without_profiles(
        self, caplog: pytest.LogCaptureFixture
    ):
        """When the owner's profiles cannot be read, nothing is sent to the
        sandbox (no direct key is pushed in their place) and the gap is
        reported."""
        self.mock_user_context.get_user_info = AsyncMock(
            side_effect=RuntimeError('settings down')
        )
        self.mock_httpx_client.post = AsyncMock()
        self.mock_httpx_client.delete = AsyncMock()

        with caplog.at_level(logging.WARNING, logger=_SERVICE_LOGGER):
            await self.service.restore_llm_profiles_after_resume(
                self._sandbox(SandboxStatus.RUNNING, 'rotated-session-key')
            )

        self.mock_httpx_client.post.assert_not_awaited()
        self.mock_httpx_client.delete.assert_not_awaited()
        assert 'llm_profiles:resume_restore_incomplete' in caplog.text

    def test_apply_suggested_task_sets_prompt_and_trigger(self):
        """Test suggested task prompts populate initial message and trigger."""
        suggested_task = SuggestedTask(
            git_provider=ProviderType.GITHUB,
            task_type=TaskType.UNRESOLVED_COMMENTS,
            repo='owner/repo',
            issue_number=42,
            title='Handle review comments',
        )
        request = AppConversationStartRequest(suggested_task=suggested_task)

        self.service._apply_suggested_task(request)

        assert request.initial_message is not None
        assert (
            request.initial_message.content[0].text
            == suggested_task.get_prompt_for_task()
        )
        assert request.trigger == ConversationTrigger.SUGGESTED_TASK
        assert request.selected_repository == suggested_task.repo
        assert request.git_provider == suggested_task.git_provider

    def test_apply_suggested_task_raises_if_initial_message_present(self):
        suggested_task = SuggestedTask(
            repo='foo/bar',
            git_provider=ProviderType.GITHUB,
            title='Some title',
            task_type=TaskType.OPEN_ISSUE,
            issue_number=123,
        )

        request = AppConversationStartRequest(
            suggested_task=suggested_task,
            initial_message=SendMessageRequest(
                role='user',
                content=[TextContent(text='User provided message')],
            ),
        )

        with pytest.raises(ValueError, match='initial_message cannot be provided'):
            self.service._apply_suggested_task(request)

    def test_apply_suggested_task_raises_if_prompt_empty(self):
        suggested_task = SuggestedTask(
            repo='foo/bar',
            git_provider=ProviderType.GITHUB,
            title='Some title',
            task_type=TaskType.OPEN_ISSUE,
            issue_number=123,
        )
        request = AppConversationStartRequest(suggested_task=suggested_task)

        with patch.object(SuggestedTask, 'get_prompt_for_task', return_value=''):
            with pytest.raises(ValueError, match='empty prompt'):
                self.service._apply_suggested_task(request)

    def test_apply_default_trigger_attributes_session_callers_to_gui(self):
        """A request without a trigger from a session (cookie) caller is GUI."""
        self.mock_user_auth.get_auth_type.return_value = AuthType.COOKIE
        request = AppConversationStartRequest()

        self.service._apply_default_trigger(request)

        assert request.trigger == ConversationTrigger.GUI

    def test_apply_default_trigger_attributes_bearer_callers_to_api_key(self):
        """A request without a trigger from an API-key (bearer) caller is openhands_api."""
        self.mock_user_auth.get_auth_type.return_value = AuthType.BEARER
        request = AppConversationStartRequest()

        self.service._apply_default_trigger(request)

        assert request.trigger == ConversationTrigger.REMOTE_API_KEY

    def test_apply_default_trigger_defaults_to_gui_without_user_auth(self):
        """Contexts with no auth object (e.g. OSS) fall back to GUI."""
        del self.mock_user_context.user_auth
        request = AppConversationStartRequest()

        self.service._apply_default_trigger(request)

        assert request.trigger == ConversationTrigger.GUI

    def test_apply_default_trigger_keeps_explicit_trigger(self):
        """A caller-supplied trigger is never overridden by the default."""
        self.mock_user_auth.get_auth_type.return_value = AuthType.BEARER
        request = AppConversationStartRequest(trigger=ConversationTrigger.SLACK)

        self.service._apply_default_trigger(request)

        assert request.trigger == ConversationTrigger.SLACK

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_no_provider_tokens(self):
        """Test _setup_secrets_for_git_providers with no provider tokens."""
        # Arrange
        # get_secrets returns StaticSecret objects (plain strings are not valid)
        base_secrets = {
            'existing': StaticSecret(value=SecretStr('secret'), description='')
        }
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert — custom secrets are passed through as-is (no LookupSecret wrapping)
        assert 'existing' in result
        assert isinstance(result['existing'], StaticSecret)
        assert result['existing'].description == ''
        self.mock_user_context.get_secrets.assert_called_once()
        self.mock_user_context.get_provider_tokens.assert_called_once()

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_with_web_url(self):
        """Test _setup_secrets_for_git_providers with web URL (creates access token)."""
        # Arrange
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Mock provider tokens
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
            ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert
        assert 'GITHUB_TOKEN' in result
        assert 'GITLAB_TOKEN' in result
        assert isinstance(result['GITHUB_TOKEN'], LookupSecret)
        assert isinstance(result['GITLAB_TOKEN'], LookupSecret)
        assert (
            result['GITHUB_TOKEN'].url
            == 'https://test.example.com/api/v1/webhooks/secrets'
        )
        assert result['GITHUB_TOKEN'].headers['X-Access-Token'] == 'test_access_token'
        # Verify descriptions are included
        assert result['GITHUB_TOKEN'].description == 'GITHUB authentication token'
        assert result['GITLAB_TOKEN'].description == 'GITLAB authentication token'

        # Should be called twice, once for each provider
        assert self.mock_jwt_service.create_jws_token.call_count == 2

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_scopes_the_lookup_to_the_git_provider_id(
        self,
    ):
        """Only the token of the chosen provider's type names its connected row."""
        self.mock_user_context.get_secrets.return_value = {}
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
                ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
            }
        )
        self.mock_user_context.select_git_provider = AsyncMock(
            return_value=GitProviderSelection(ProviderType.GITLAB, 12)
        )

        result = await self.service._setup_secrets_for_git_providers(self.mock_user, 12)

        payloads = {
            call.kwargs['payload']['provider_type']: call.kwargs['payload']
            for call in self.mock_jwt_service.create_jws_token.call_args_list
        }
        assert payloads == {
            'github': {'user_id': 'test_user_123', 'provider_type': 'github'},
            'gitlab': {
                'user_id': 'test_user_123',
                'provider_type': 'gitlab',
                'git_provider_id': 12,
            },
        }
        assert set(result) == {'GITHUB_TOKEN', 'GITLAB_TOKEN'}
        self.mock_user_context.get_provider_tokens.assert_awaited_once_with(
            git_provider_id=12
        )

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_without_an_id_adds_no_claim(self):
        self.mock_user_context.get_secrets.return_value = {}
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token'))
            }
        )

        await self.service._setup_secrets_for_git_providers(self.mock_user)

        payload = self.mock_jwt_service.create_jws_token.call_args.kwargs['payload']
        assert payload == {'user_id': 'test_user_123', 'provider_type': 'gitlab'}

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_with_saas_mode(self):
        """Test _setup_secrets_for_git_providers with SaaS mode uses LookupSecret with X-Access-Token."""
        # Arrange
        self.service.app_mode = 'saas'
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Mock provider tokens
        provider_tokens = {
            ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert
        assert 'GITLAB_TOKEN' in result
        lookup_secret = result['GITLAB_TOKEN']
        assert isinstance(lookup_secret, LookupSecret)
        assert 'X-Access-Token' in lookup_secret.headers
        assert lookup_secret.headers['X-Access-Token'] == 'test_access_token'
        # Verify no cookie is included (authentication is via X-Access-Token only)
        assert 'Cookie' not in lookup_secret.headers
        # Verify description is included
        assert lookup_secret.description == 'GITLAB authentication token'

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_without_web_url(self):
        """Test _setup_secrets_for_git_providers without web URL (uses static token)."""
        # Arrange
        self.service.web_url = None
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_user_context.get_latest_token.return_value = 'static_token_value'

        # Mock provider tokens
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert
        assert 'GITHUB_TOKEN' in result
        assert isinstance(result['GITHUB_TOKEN'], StaticSecret)
        assert result['GITHUB_TOKEN'].value.get_secret_value() == 'static_token_value'
        # Verify description is included
        assert result['GITHUB_TOKEN'].description == 'GITHUB authentication token'
        self.mock_user_context.get_latest_token.assert_called_once_with(
            ProviderType.GITHUB, None
        )

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_no_static_token(self):
        """Test _setup_secrets_for_git_providers when no static token is available."""
        # Arrange
        self.service.web_url = None
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_user_context.get_latest_token.return_value = None

        # Mock provider tokens
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert
        assert 'GITHUB_TOKEN' not in result
        assert result == base_secrets

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_descriptions_included(self):
        """Test _setup_secrets_for_git_providers includes descriptions for all provider types."""
        # Arrange
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Mock provider tokens for multiple providers
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
            ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
            ProviderType.BITBUCKET: ProviderToken(token=SecretStr('bitbucket_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert - verify all secrets have correct descriptions
        assert 'GITHUB_TOKEN' in result
        assert isinstance(result['GITHUB_TOKEN'], LookupSecret)
        assert result['GITHUB_TOKEN'].description == 'GITHUB authentication token'

        assert 'GITLAB_TOKEN' in result
        assert isinstance(result['GITLAB_TOKEN'], LookupSecret)
        assert result['GITLAB_TOKEN'].description == 'GITLAB authentication token'

        assert 'BITBUCKET_TOKEN' in result
        assert isinstance(result['BITBUCKET_TOKEN'], LookupSecret)
        assert result['BITBUCKET_TOKEN'].description == 'BITBUCKET authentication token'

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_static_secret_description(self):
        """Test _setup_secrets_for_git_providers includes description for StaticSecret."""
        # Arrange
        self.service.web_url = None
        base_secrets = {}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_user_context.get_latest_token.return_value = 'static_token_value'

        # Mock provider tokens for multiple providers
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
            ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert - verify StaticSecret objects have descriptions
        assert 'GITHUB_TOKEN' in result
        assert isinstance(result['GITHUB_TOKEN'], StaticSecret)
        assert result['GITHUB_TOKEN'].description == 'GITHUB authentication token'

        assert 'GITLAB_TOKEN' in result
        assert isinstance(result['GITLAB_TOKEN'], StaticSecret)
        assert result['GITLAB_TOKEN'].description == 'GITLAB authentication token'

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_preserves_custom_secret_descriptions(
        self,
    ):
        """Test _setup_secrets_for_git_providers preserves descriptions from custom secrets."""
        # Arrange
        # Mock custom secrets with descriptions
        custom_secret_with_desc = StaticSecret(
            value=SecretStr('custom_secret_value'),
            description='Custom API key for external service',
        )
        custom_secret_no_desc = StaticSecret(
            value=SecretStr('another_secret_value'),
            description=None,
        )
        base_secrets = {
            'CUSTOM_API_KEY': custom_secret_with_desc,
            'ANOTHER_SECRET': custom_secret_no_desc,
        }
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Mock provider tokens
        provider_tokens = {
            ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
        }
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value=provider_tokens
        )

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert — custom secrets are passed through as-is; descriptions preserved.
        assert 'CUSTOM_API_KEY' in result
        assert isinstance(result['CUSTOM_API_KEY'], StaticSecret)
        assert (
            result['CUSTOM_API_KEY'].value.get_secret_value() == 'custom_secret_value'
        )
        assert (
            result['CUSTOM_API_KEY'].description
            == 'Custom API key for external service'
        )

        assert 'ANOTHER_SECRET' in result
        assert isinstance(result['ANOTHER_SECRET'], StaticSecret)
        assert (
            result['ANOTHER_SECRET'].value.get_secret_value() == 'another_secret_value'
        )
        assert result['ANOTHER_SECRET'].description is None

        # Verify git provider token is also included
        assert 'GITHUB_TOKEN' in result
        assert result['GITHUB_TOKEN'].description == 'GITHUB authentication token'

    @pytest.mark.asyncio
    async def test_setup_secrets_for_git_providers_custom_secret_empty_description(
        self,
    ):
        """Test _setup_secrets_for_git_providers handles custom secrets with empty descriptions."""
        # Arrange
        custom_secret_empty_desc = StaticSecret(
            value=SecretStr('secret_value'),
            description='',  # Empty string description
        )
        base_secrets = {'MY_SECRET': custom_secret_empty_desc}
        self.mock_user_context.get_secrets.return_value = base_secrets
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        self.mock_jwt_service.create_jws_token.return_value = 'test_access_token'

        # Act
        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        # Assert — custom secrets are passed through as-is; empty description preserved
        assert 'MY_SECRET' in result
        assert isinstance(result['MY_SECRET'], StaticSecret)
        assert result['MY_SECRET'].description == ''

    def _use_named_oauth_secrets(self):
        """A v2 user linked to GitHub (named ``GH_PAT``) and holding a legacy
        GitLab token with no OAuth v2 link."""
        self.mock_user_context.get_secrets.return_value = {}
        self.mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.GITHUB: ProviderToken(token=SecretStr('github_token')),
                ProviderType.GITLAB: ProviderToken(token=SecretStr('gitlab_token')),
            }
        )
        self.mock_user_context.get_named_oauth_secrets = AsyncMock(
            return_value=NamedOAuthSecrets(
                secrets=[
                    NamedOAuthSecret(
                        secret_name='GH_PAT',
                        oauth_provider_id=7,
                        description='GitHub OAuth access token',
                    )
                ],
                linked_provider_types={ProviderType.GITHUB},
            )
        )
        self.mock_user_context.get_named_oauth_secret_value = AsyncMock(
            return_value='oauth_value'
        )
        self.mock_user_context.get_latest_token = AsyncMock(return_value='legacy_value')
        self.mock_jwt_service.create_jws_token.side_effect = (
            lambda payload, expires_in, audience: f'jwt-{sorted(payload.items())}'
        )

    @pytest.mark.asyncio
    async def test_setup_secrets_named_oauth_secrets_replace_linked_provider_tokens(
        self,
    ):
        self._use_named_oauth_secrets()

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert set(result) == {'GH_PAT', 'GITLAB_TOKEN'}
        named = result['GH_PAT']
        assert isinstance(named, LookupSecret)
        assert named.url == 'https://test.example.com/api/v1/webhooks/secrets'
        assert named.description == 'GitHub OAuth access token'
        self.mock_jwt_service.create_jws_token.assert_any_call(
            payload={'user_id': self.mock_user.id, 'oauth_provider_id': 7},
            expires_in=None,
            audience=JwtAudience.SECRET_LOOKUP,
        )
        assert isinstance(result['GITLAB_TOKEN'], LookupSecret)
        self.mock_jwt_service.create_jws_token.assert_any_call(
            payload={'user_id': self.mock_user.id, 'provider_type': 'gitlab'},
            expires_in=None,
            audience=JwtAudience.SECRET_LOOKUP,
        )

    @pytest.mark.asyncio
    async def test_setup_secrets_named_oauth_secrets_static_without_web_url(self):
        self._use_named_oauth_secrets()
        self.service.web_url = None

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert isinstance(result['GH_PAT'], StaticSecret)
        assert result['GH_PAT'].value.get_secret_value() == 'oauth_value'
        self.mock_user_context.get_named_oauth_secret_value.assert_awaited_once_with(7)
        assert result['GITLAB_TOKEN'].value.get_secret_value() == 'legacy_value'

    @pytest.mark.asyncio
    async def test_setup_secrets_named_oauth_secret_without_value_is_skipped(self):
        self._use_named_oauth_secrets()
        self.service.web_url = None
        self.mock_user_context.get_named_oauth_secret_value.return_value = None

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert set(result) == {'GITLAB_TOKEN'}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'web_url', ['http://localhost:3000', 'http://127.0.0.1:3000']
    )
    async def test_setup_secrets_remote_sandbox_with_localhost_web_url_is_static(
        self, web_url
    ):
        self._use_named_oauth_secrets()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)
        self.service.web_url = web_url

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert isinstance(result['GH_PAT'], StaticSecret)
        assert isinstance(result['GITLAB_TOKEN'], StaticSecret)

    @pytest.mark.asyncio
    async def test_setup_secrets_remote_sandbox_with_public_web_url_uses_lookup(
        self,
    ):
        self._use_named_oauth_secrets()
        self.service.sandbox_service = Mock(spec=RemoteSandboxService)

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert isinstance(result['GH_PAT'], LookupSecret)

    @pytest.mark.asyncio
    async def test_setup_secrets_localhost_web_url_uses_lookup_outside_remote_sandbox(
        self,
    ):
        self._use_named_oauth_secrets()
        self.service.web_url = 'http://localhost:3000'

        result = await self.service._setup_secrets_for_git_providers(self.mock_user)

        assert isinstance(result['GH_PAT'], LookupSecret)

    @staticmethod
    def _install_managed_key_refresh_modules(
        monkeypatch,
        *,
        get_key,
        rotate_key,
        verify_key,
        verify_existing_key=None,
        clear_stale_org_key=None,
    ):
        if verify_existing_key is None:
            verify_existing_key = AsyncMock(return_value=True)
        if clear_stale_org_key is None:
            clear_stale_org_key = AsyncMock(return_value=False)

        storage_mod = types.ModuleType('storage')
        lite_llm_mod = types.ModuleType('storage.lite_llm_manager')
        lite_llm_mod.LiteLlmManager = SimpleNamespace(
            verify_existing_key=verify_existing_key,
            verify_key=verify_key,
        )

        store = SimpleNamespace(
            get_current_managed_llm_key=get_key,
            rotate_managed_llm_key=rotate_key,
            clear_stale_org_level_llm_key_if_managed=clear_stale_org_key,
        )
        saas_settings_mod = types.ModuleType('storage.saas_settings_store')
        saas_settings_mod.ManagedLlmKeyStatus = SimpleNamespace(ROTATED='rotated')
        saas_settings_mod.SaasSettingsStore = SimpleNamespace(
            get_instance=AsyncMock(return_value=store)
        )

        def managed_llm_key_config_from_model(
            model, base_url, provider_connection_id=None
        ):
            if provider_connection_id:
                return None
            is_openhands = bool(model and model.startswith('openhands/'))
            is_managed_url = bool(base_url and 'all-hands.dev' in base_url.lower())
            if is_openhands and (base_url is None or is_managed_url):
                return SimpleNamespace(openhands_type=True)
            return None

        saas_settings_mod.managed_llm_key_config_from_model = (
            managed_llm_key_config_from_model
        )

        monkeypatch.setitem(sys.modules, 'storage', storage_mod)
        monkeypatch.setitem(sys.modules, 'storage.lite_llm_manager', lite_llm_mod)
        monkeypatch.setitem(
            sys.modules, 'storage.saas_settings_store', saas_settings_mod
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'llm_base_url',
        [
            'https://llm-proxy.app.all-hands.dev',
            'https://llm-proxy.staging.all-hands.dev',
            None,
        ],
    )
    async def test_maybe_refresh_managed_llm_key_refreshes_stale_key(
        self, monkeypatch, llm_base_url
    ):
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)

        get_key = AsyncMock(return_value='sk-old-managed-key')
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(status='rotated', new_key='sk-new-managed-key')
        )
        verify_existing_key = AsyncMock(return_value=True)
        verify_key = AsyncMock(return_value=False)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=verify_key,
            verify_existing_key=verify_existing_key,
        )

        llm = LLM(
            model='openhands/gpt-5.5',
            base_url=llm_base_url,
            api_key=SecretStr('sk-old-managed-key'),
        )

        refreshed = await self.service._maybe_refresh_managed_llm_key(
            self.mock_user, llm
        )

        assert refreshed.api_key.get_secret_value() == 'sk-new-managed-key'
        get_key.assert_awaited_once_with()
        verify_existing_key.assert_awaited_once_with(
            'sk-old-managed-key',
            'user-123',
            str(org_id),
            openhands_type=True,
        )
        verify_key.assert_awaited_once_with('sk-old-managed-key', 'user-123')
        rotate_key.assert_awaited_once_with(only_if_current='sk-old-managed-key')
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_concurrent_starts_use_the_same_rotated_managed_key(
        self, monkeypatch
    ):
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        second_started, rotated = asyncio.Event(), asyncio.Event()
        current_key = 'sk-old-managed'
        reads = 0

        async def get_key():
            nonlocal reads
            reads += 1
            if reads == 1:
                await second_started.wait()
            else:
                second_started.set()
                await rotated.wait()
            return current_key

        async def rotate_key(*, only_if_current):
            nonlocal current_key
            assert only_if_current == current_key == 'sk-old-managed'
            current_key = 'sk-new-managed'
            rotated.set()
            return SimpleNamespace(status='rotated', new_key=current_key)

        rotate = AsyncMock(side_effect=rotate_key)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=AsyncMock(side_effect=get_key),
            rotate_key=rotate,
            verify_key=AsyncMock(
                side_effect=lambda key, user_id: key == 'sk-new-managed'
            ),
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=SecretStr(current_key))
        results = await asyncio.wait_for(
            asyncio.gather(
                self.service._maybe_refresh_managed_llm_key(
                    self.mock_user, llm.model_copy()
                ),
                self.service._maybe_refresh_managed_llm_key(
                    self.mock_user, llm.model_copy()
                ),
            ),
            timeout=5,
        )

        assert [result.api_key.get_secret_value() for result in results] == [
            current_key,
            current_key,
        ]
        rotate.assert_awaited_once_with(only_if_current='sk-old-managed')

    @pytest.mark.asyncio
    async def test_current_custom_key_is_not_replaced(self, monkeypatch):
        self.service.app_mode = 'saas'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        rotate, verify = AsyncMock(), AsyncMock()
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=AsyncMock(return_value=None),
            rotate_key=rotate,
            verify_key=verify,
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=SecretStr('sk-custom'))
        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)
        assert result is llm
        verify.assert_not_awaited()
        rotate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_heals_stale_org_level_key(
        self, monkeypatch
    ):
        """Broken #421 state: active default is managed but ``org._llm_api_key``
        still holds a stale BYOR dummy shadowing the member key. The refresh
        path clears it and force-rotates instead of falling through to the
        verify path (which would skip on the resulting key mismatch)."""
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)

        get_key = AsyncMock(return_value='sk-old-managed-key')
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(
                status='rotated', new_key='sk-new-managed-key', openhands_type=True
            )
        )
        # The heal branch: clear reports a stale org-level key was present.
        clear_stale_org_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=AsyncMock(return_value=False),
            verify_existing_key=AsyncMock(return_value=True),
            clear_stale_org_key=clear_stale_org_key,
        )

        # The effective api_key is the stale org dummy, not the member key.
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('dummymodel'),
        )

        refreshed = await self.service._maybe_refresh_managed_llm_key(
            self.mock_user, llm
        )

        assert refreshed.api_key.get_secret_value() == 'sk-new-managed-key'
        clear_stale_org_key.assert_awaited_once_with()
        rotate_key.assert_awaited_once_with()
        # The verify path must be bypassed — no key comparison against the dummy.
        get_key.assert_not_awaited()
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_heals_via_re_resolve_when_rotation_skips(
        self, monkeypatch
    ):
        """Candidate-2 regression: ``clear_stale`` healed the DB (org shadow gone)
        but ``rotate_managed_llm_key`` returned no new key (MISSING_MEMBER /
        already-current / LiteLLM transient). The heal must still flip the
        in-flight LLM to the effective managed key re-resolved off the now-healed
        DB, instead of dropping through to the mismatch bail that returns the
        stale dummy and leaves the 401 for the next load."""
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)

        # The member's stored managed key is fresh and valid; rotation is a no-op.
        get_key = AsyncMock(return_value='sk-fresh-managed-key')
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(status='already_current', new_key=None)
        )
        clear_stale_org_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=AsyncMock(return_value=False),
            verify_existing_key=AsyncMock(return_value=True),
            clear_stale_org_key=clear_stale_org_key,
        )

        # Effective key is the stale org dummy shadowing the member's fresh key.
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('dummymodel'),
        )

        refreshed = await self.service._maybe_refresh_managed_llm_key(
            self.mock_user, llm
        )

        # Healed in-flight: the returned LLM carries the re-resolved managed key,
        # not the stale dummy — so the 401 is cleared on this same request.
        assert refreshed.api_key.get_secret_value() == 'sk-fresh-managed-key'
        clear_stale_org_key.assert_awaited_once_with()
        rotate_key.assert_awaited_once_with()
        get_key.assert_awaited_once_with()
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_rotates_wrong_user_key(
        self, monkeypatch
    ):
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'member-user'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)

        get_key = AsyncMock(return_value='sk-admin-managed-key')
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(status='rotated', new_key='sk-member-key')
        )
        verify_existing_key = AsyncMock(return_value=False)
        verify_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=verify_key,
            verify_existing_key=verify_existing_key,
        )

        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('sk-admin-managed-key'),
        )

        refreshed = await self.service._maybe_refresh_managed_llm_key(
            self.mock_user, llm
        )

        assert refreshed.api_key.get_secret_value() == 'sk-member-key'
        verify_existing_key.assert_awaited_once_with(
            'sk-admin-managed-key',
            'member-user',
            str(org_id),
            openhands_type=True,
        )
        verify_key.assert_not_awaited()
        rotate_key.assert_awaited_once_with(only_if_current='sk-admin-managed-key')
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_keeps_owned_valid_key(
        self, monkeypatch
    ):
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'member-user'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)

        get_key = AsyncMock(return_value='sk-member-managed-key')
        rotate_key = AsyncMock()
        verify_existing_key = AsyncMock(return_value=True)
        verify_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=verify_key,
            verify_existing_key=verify_existing_key,
        )

        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('sk-member-managed-key'),
        )

        refreshed = await self.service._maybe_refresh_managed_llm_key(
            self.mock_user, llm
        )

        assert refreshed is llm
        verify_existing_key.assert_awaited_once_with(
            'sk-member-managed-key',
            'member-user',
            str(org_id),
            openhands_type=True,
        )
        verify_key.assert_awaited_once_with('sk-member-managed-key', 'member-user')
        rotate_key.assert_not_awaited()
        self.mock_user_context.invalidate_user_info_cache.assert_not_called()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_skips_non_saas(self, monkeypatch):
        self.service.app_mode = 'test'
        get_key = AsyncMock()
        rotate_key = AsyncMock()
        verify_key = AsyncMock()
        self._install_managed_key_refresh_modules(
            monkeypatch, get_key=get_key, rotate_key=rotate_key, verify_key=verify_key
        )
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('sk-old-managed-key'),
        )

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result is llm
        get_key.assert_not_called()
        verify_key.assert_not_called()
        rotate_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_skips_gateway_enabled_org(
        self, monkeypatch
    ):
        """A customer-gateway org never gets a managed LiteLLM key created or
        reused, even for a launch LLM that otherwise counts as managed."""
        from openhands.app_server.utils import customer_gateway_hooks

        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)
        get_key = AsyncMock()
        rotate_key = AsyncMock()
        verify_key = AsyncMock()
        self._install_managed_key_refresh_modules(
            monkeypatch, get_key=get_key, rotate_key=rotate_key, verify_key=verify_key
        )
        monkeypatch.setattr(
            customer_gateway_hooks, 'deployment_switch_on', lambda: True
        )
        monkeypatch.setattr(
            customer_gateway_hooks,
            'gateway_enabled_for_org',
            AsyncMock(return_value=True),
        )
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=None,
        )

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result is llm
        get_key.assert_not_called()
        verify_key.assert_not_called()
        rotate_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_skips_non_managed_base_url(
        self, monkeypatch
    ):
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        get_key = AsyncMock()
        rotate_key = AsyncMock()
        verify_key = AsyncMock()
        self._install_managed_key_refresh_modules(
            monkeypatch, get_key=get_key, rotate_key=rotate_key, verify_key=verify_key
        )
        llm = LLM(
            model='openai/gpt-4',
            base_url='https://api.openai.com/v1',
            api_key=SecretStr('sk-byok-key'),
        )

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result is llm
        get_key.assert_not_called()
        verify_key.assert_not_called()
        rotate_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_skips_openhands_custom_base_url(
        self, monkeypatch
    ):
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        get_key = AsyncMock()
        rotate_key = AsyncMock()
        verify_key = AsyncMock()
        self._install_managed_key_refresh_modules(
            monkeypatch, get_key=get_key, rotate_key=rotate_key, verify_key=verify_key
        )
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://custom-llm-proxy.example.com',
            api_key=SecretStr('sk-byok-key'),
        )

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result is llm
        get_key.assert_not_called()
        verify_key.assert_not_called()
        rotate_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_reuses_concurrent_rotation(
        self, monkeypatch
    ):
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)
        get_key = AsyncMock(return_value='sk-different-managed-key')
        rotate_key = AsyncMock()
        verify_key = AsyncMock(return_value=True)
        verify_existing_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=rotate_key,
            verify_key=verify_key,
            verify_existing_key=verify_existing_key,
        )
        llm = LLM(
            model='openhands/gpt-5.5',
            base_url='https://llm-proxy.app.all-hands.dev',
            api_key=SecretStr('sk-deleted-managed-key'),
        )

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result.api_key.get_secret_value() == 'sk-different-managed-key'
        verify_existing_key.assert_awaited_once_with(
            'sk-different-managed-key',
            'user-123',
            str(org_id),
            openhands_type=True,
        )
        verify_key.assert_awaited_once_with('sk-different-managed-key', 'user-123')
        rotate_key.assert_not_called()
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'api_key', [None, SecretStr('**********')], ids=['no-key', 'masked-key']
    )
    async def test_maybe_refresh_managed_llm_key_mints_for_keyless_managed_launch(
        self, monkeypatch, api_key
    ):
        """OHE-3852: a managed launch LLM left keyless (its custom key was
        dropped) gets a managed key minted over the member's custom slot."""
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)
        get_key = AsyncMock(return_value=None)
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(
                status='rotated', new_key='sk-minted', openhands_type=True
            )
        )
        self._install_managed_key_refresh_modules(
            monkeypatch, get_key=get_key, rotate_key=rotate_key, verify_key=AsyncMock()
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=api_key)

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result.api_key.get_secret_value() == 'sk-minted'
        get_key.assert_awaited_once_with(llm=llm)
        rotate_key.assert_awaited_once_with(llm=llm, replace_custom_key=True)
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_reuses_member_key_for_keyless_launch(
        self, monkeypatch
    ):
        """A keyless managed launch adopts the member's valid managed key rather
        than minting one."""
        org_id = uuid4()
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=org_id)
        rotate_key = AsyncMock()
        verify_existing_key = AsyncMock(return_value=True)
        verify_key = AsyncMock(return_value=True)
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=AsyncMock(return_value='sk-member-managed'),
            rotate_key=rotate_key,
            verify_key=verify_key,
            verify_existing_key=verify_existing_key,
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=None)

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result.api_key.get_secret_value() == 'sk-member-managed'
        verify_existing_key.assert_awaited_once_with(
            'sk-member-managed', 'user-123', str(org_id), openhands_type=True
        )
        verify_key.assert_awaited_once_with('sk-member-managed', 'user-123')
        rotate_key.assert_not_awaited()
        self.mock_user_context.invalidate_user_info_cache.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_rotates_stale_member_key_for_keyless_launch(
        self, monkeypatch
    ):
        """A keyless managed launch whose member key no longer verifies rotates
        it, classified by the launch LLM and idempotent on the stale key."""
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        rotate_key = AsyncMock(
            return_value=SimpleNamespace(
                status='rotated', new_key='sk-fresh', openhands_type=True
            )
        )
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=AsyncMock(return_value='sk-stale'),
            rotate_key=rotate_key,
            verify_key=AsyncMock(return_value=False),
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=None)

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result.api_key.get_secret_value() == 'sk-fresh'
        rotate_key.assert_awaited_once_with(llm=llm, only_if_current='sk-stale')

    @pytest.mark.asyncio
    async def test_maybe_refresh_managed_llm_key_keeps_keyless_launch_keyless_without_managed_key(
        self, monkeypatch
    ):
        """When no managed key can be produced (e.g. an org-level BYOK key), the
        launch stays keyless instead of receiving a foreign key."""
        self.service.app_mode = 'saas'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=AsyncMock(return_value=None),
            rotate_key=AsyncMock(
                return_value=SimpleNamespace(status='byok', new_key=None)
            ),
            verify_key=AsyncMock(),
        )
        llm = LLM(model='openhands/gpt-5.5', api_key=None)

        result = await self.service._maybe_refresh_managed_llm_key(self.mock_user, llm)

        assert result.api_key is None
        self.mock_user_context.invalidate_user_info_cache.assert_not_called()

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_with_custom_model(self):
        """Test _configure_llm_and_mcp with custom LLM model."""
        # Arrange
        custom_model = 'gpt-3.5-turbo'
        self.mock_user_context.get_mcp_api_key.return_value = 'mcp_api_key'

        # Act
        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, custom_model, self.conversation_id
        )

        # Assert
        assert isinstance(llm, LLM)
        assert llm.model == custom_model
        assert llm.base_url == self.mock_user.llm_base_url
        assert llm.api_key.get_secret_value() == self.mock_user.llm_api_key
        assert llm.usage_id == 'agent'

        assert 'default' in mcp_config
        default_server = mcp_config['default']
        assert default_server.url == 'https://test.example.com/mcp/mcp'
        assert default_server.headers[
            'X-OpenHands-ServerConversation-ID'
        ].get_secret_value() == str(self.conversation_id)
        assert (
            default_server.headers['X-Session-API-Key'].get_secret_value()
            == 'mcp_api_key'
        )

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_uses_user_llm_settings(self):
        """User LLM fields should drive the configured LLM."""
        self.mock_user.llm_model = 'sdk-model'
        self.mock_user.llm_base_url = 'https://sdk-llm.example.com'
        self.mock_user.llm_api_key = 'test-key'
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert llm.model == 'sdk-model'
        assert llm.base_url == 'https://sdk-llm.example.com'
        assert llm.stream is True

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_sends_llm_without_connection_link(self):
        """The agent server has no copy of the org's connections, so the start
        LLM keeps the resolved key and base_url but drops the link."""
        from pydantic import SecretStr as _SecretStr

        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={
                'llm': LLM(
                    model='anthropic/claude-test',
                    base_url='https://llm-proxy.example.test',
                    api_key=_SecretStr('sk-proxy'),
                    provider_connection_id='proxy',
                )
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert llm.provider_connection_id is None
        assert llm.base_url == 'https://llm-proxy.example.test'
        assert llm.api_key.get_secret_value() == 'sk-proxy'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_keeps_connection_key_on_managed_proxy(
        self, monkeypatch
    ):
        """The managed key refresh must still see the link, so a linked LLM on
        the managed proxy keeps its connection key (detach comes after it)."""
        from pydantic import SecretStr as _SecretStr

        self.service.app_mode = 'saas'
        self.service.openhands_provider_base_url = 'https://llm-proxy.app.all-hands.dev'
        self.mock_user.id = 'user-123'
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        self.mock_user_context.get_mcp_api_key.return_value = None
        get_key = AsyncMock(return_value='sk-managed-key')
        self._install_managed_key_refresh_modules(
            monkeypatch,
            get_key=get_key,
            rotate_key=AsyncMock(),
            verify_key=AsyncMock(return_value=False),
        )
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={
                'llm': LLM(
                    model='openhands/claude-test',
                    base_url='https://llm-proxy.app.all-hands.dev',
                    api_key=_SecretStr('sk-proxy'),
                    provider_connection_id='proxy',
                )
            }
        )

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert llm.api_key.get_secret_value() == 'sk-proxy'
        get_key.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_configure_llm_preserves_reasoning_effort(self):
        """User-configured reasoning_effort must survive _configure_llm.

        Previously _configure_llm created a bare LLM() which reset every
        field to its Pydantic default (reasoning_effort='high').  Users who
        set reasoning_effort=None (to disable thinking parameters for models
        whose litellm version cannot handle them) had their override silently
        discarded.
        """
        from pydantic import SecretStr as _SecretStr

        user_llm = LLM(
            model='anthropic/claude-opus-4-7',
            api_key=_SecretStr('test-key'),
            reasoning_effort=None,
            extended_thinking_budget=None,
        )
        agent_settings = self.mock_user.agent_settings.model_copy(
            update={'llm': user_llm}
        )
        self.mock_user.agent_settings = agent_settings
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert llm.model == 'anthropic/claude-opus-4-7'
        assert llm.reasoning_effort is None, (
            '_configure_llm must preserve reasoning_effort=None '
            'instead of resetting it to the SDK default'
        )
        assert llm.extended_thinking_budget is None

    @pytest.mark.asyncio
    async def test_configure_llm_applies_a_launch_reasoning_effort_override(self):
        """The Home effort override replaces the profile effort for one launch."""
        user_llm = LLM(
            model='anthropic/claude-opus-4-7',
            api_key=SecretStr('test-key'),
            reasoning_effort='medium',
        )
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={'llm': user_llm}
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user,
            None,
            self.conversation_id,
            selected_reasoning_effort='xhigh',
        )

        assert llm.reasoning_effort == 'xhigh'
        # The saved profile is untouched, so a later launch keeps its effort.
        assert self.mock_user.agent_settings.llm.reasoning_effort == 'medium'

    @pytest.mark.asyncio
    async def test_configure_llm_keeps_the_profile_effort_without_an_override(self):
        """Omitting the override launches with the saved profile effort."""
        user_llm = LLM(
            model='anthropic/claude-opus-4-7',
            api_key=SecretStr('test-key'),
            reasoning_effort='medium',
        )
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={'llm': user_llm}
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert llm.reasoning_effort == 'medium'

    @pytest.mark.asyncio
    async def test_configure_llm_applies_an_explicit_none_override(self):
        """'none' disables thinking for the launch; omitting the key does not."""
        user_llm = LLM(
            model='anthropic/claude-opus-4-7',
            api_key=SecretStr('test-key'),
            reasoning_effort='high',
        )
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={'llm': user_llm}
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user,
            None,
            self.conversation_id,
            selected_reasoning_effort='none',
        )

        assert llm.reasoning_effort == 'none'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_openhands_model_uses_user_base_url(
        self,
    ):
        """openhands/* model uses user's base_url when set."""
        # Arrange
        self.mock_user.llm_model = 'openhands/special'
        self.mock_user.llm_base_url = 'https://user-llm.example.com'
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, self.mock_user.llm_model, self.conversation_id
        )

        # Assert — user base_url takes precedence for openhands/ models
        assert llm.base_url == 'https://user-llm.example.com'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_openhands_model_falls_back_to_provider_url(
        self,
    ):
        """openhands/* model falls back to provider base URL when user has no base_url."""
        # Arrange
        self.mock_user.llm_model = 'openhands/default'
        self.mock_user.llm_base_url = None
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, self.mock_user.llm_model, self.conversation_id
        )

        # Assert — falls back to service-level openhands_provider_base_url
        assert llm.base_url == 'https://provider.example.com'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_openhands_model_no_base_urls(self):
        """openhands/* model is kept public when no explicit base URL exists."""
        # Arrange
        self.mock_user.llm_model = 'openhands/default'
        self.mock_user.llm_base_url = None
        self.service.openhands_provider_base_url = None
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, self.mock_user.llm_model, self.conversation_id
        )

        # Assert
        assert llm.model == 'openhands/default'
        assert llm.base_url is None

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_litellm_proxy_model_keeps_empty_base_url(
        self,
    ):
        """litellm_proxy/* is not treated as an OpenHands provider model."""
        self.mock_user.llm_base_url = None
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, 'litellm_proxy/minimax-2.5', self.conversation_id
        )

        assert llm.base_url is None

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_litellm_proxy_model_preserves_user_base_url(
        self,
    ):
        """litellm_proxy/* model preserves an explicitly configured base_url."""
        # Arrange
        self.mock_user.llm_base_url = 'https://user-llm.example.com'
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, 'litellm_proxy/minimax-2.5', self.conversation_id
        )

        # Assert
        assert llm.base_url == 'https://user-llm.example.com'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_non_openhands_model_ignores_provider(self):
        """Non-openhands model ignores provider base URL and uses user base URL."""
        # Arrange
        self.mock_user.llm_model = 'gpt-4'
        self.mock_user.llm_base_url = 'https://user-llm.example.com'
        self.service.openhands_provider_base_url = 'https://provider.example.com'
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, _ = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        # Assert
        assert llm.base_url == 'https://user-llm.example.com'

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_with_user_default_model(self):
        """Test _configure_llm_and_mcp using user's default model."""
        # Arrange
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        # Assert
        assert llm.model == self.mock_user.llm_model
        assert 'default' in mcp_config

        default_headers = mcp_config['default'].headers
        assert default_headers[
            'X-OpenHands-ServerConversation-ID'
        ].get_secret_value() == str(self.conversation_id)
        assert 'X-Session-API-Key' not in default_headers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_without_web_url(self):
        """Test _configure_llm_and_mcp without web URL (no MCP config)."""
        # Arrange
        self.service.web_url = None

        # Act
        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        # Assert
        assert isinstance(llm, LLM)
        assert mcp_config == {}

    def test_compute_plan_path_default_uses_agents_tmp(self):
        """Test _compute_plan_path returns .agents_tmp/PLAN.md for default/GitHub."""
        # Arrange
        working_dir = '/workspace/project'

        # Act
        path_none = self.service._compute_plan_path(working_dir, None)
        path_github = self.service._compute_plan_path(working_dir, ProviderType.GITHUB)

        # Assert
        assert path_none == '/workspace/project/.agents_tmp/PLAN.md'
        assert path_github == '/workspace/project/.agents_tmp/PLAN.md'

    def test_compute_plan_path_gitlab_uses_agents_tmp_config(self):
        """Test _compute_plan_path returns agents-tmp-config/PLAN.md for GitLab."""
        # Arrange
        working_dir = '/workspace/project'

        # Act
        path = self.service._compute_plan_path(working_dir, ProviderType.GITLAB)

        # Assert
        assert path == '/workspace/project/agents-tmp-config/PLAN.md'

    def test_compute_plan_path_azure_uses_agents_tmp_config(self):
        """Test _compute_plan_path returns agents-tmp-config/PLAN.md for Azure."""
        # Arrange
        working_dir = '/workspace/project'

        # Act
        path = self.service._compute_plan_path(working_dir, ProviderType.AZURE_DEVOPS)

        # Assert
        assert path == '/workspace/project/agents-tmp-config/PLAN.md'

    def test_build_observability_context_includes_repository(self):
        conversation_id = uuid4()

        metadata, tags = self.service._build_observability_context(
            conversation_id,
            agent_kind='openhands',
            selected_repository='OpenHands/software-agent-sdk',
            selected_branch='main',
            git_provider=ProviderType.GITHUB,
        )

        assert metadata == {
            'app': 'openhands',
            'conversation_id': str(conversation_id),
            'agent_kind': 'openhands',
            'repo_name': 'OpenHands/software-agent-sdk',
            'selected_branch': 'main',
            'git_provider': 'github',
        }
        assert 'repo:OpenHands/software-agent-sdk' in tags
        assert 'branch:main' in tags
        assert 'git_provider:github' in tags

    def test_app_conversation_start_request_accepts_observability_fields(self):
        request = AppConversationStartRequest(
            observability_span_name='mySpanName',
            observability_tags=['wb-rubric', 'recall'],
            observability_metadata={
                'evaluation': 'wb',
                'attempt': 1,
                'replay': False,
            },
        )

        assert request.observability_span_name == 'mySpanName'
        assert request.observability_tags == ['wb-rubric', 'recall']
        assert request.observability_metadata == {
            'evaluation': 'wb',
            'attempt': 1,
            'replay': False,
        }

    @pytest.mark.parametrize(
        'kwargs',
        [
            {'observability_metadata': {'scores': [1, 1.5]}},
            {'observability_metadata': {'nested': {'a': 1}}},
            {'observability_metadata': {'': 'x'}},
            {'observability_tags': ['ok', '']},
            {'observability_tags': 'not-a-list'},
            {'observability_span_name': 'bad name!'},
            {'observability_span_name': 'x' * 129},
        ],
    )
    def test_app_conversation_start_request_rejects_invalid_observability_fields(
        self, kwargs
    ):
        with pytest.raises(ValidationError):
            AppConversationStartRequest(**kwargs)

    def test_app_conversation_start_request_rejects_empty_system_prompt(self):
        # An empty inline prompt would replace the built-in prompt with nothing.
        with pytest.raises(ValidationError):
            AppConversationStartRequest(system_prompt='')

    @pytest.mark.parametrize(
        'value',
        [
            0,
            0.0,
            -1,
            -0.01,
            float('nan'),
            float('inf'),
            float('-inf'),
            'not-a-number',
        ],
    )
    def test_app_conversation_start_request_rejects_invalid_max_budget_per_run(
        self, value
    ):
        # The router validates the body with this model, so these are 422s.
        with pytest.raises(ValidationError):
            AppConversationStartRequest(max_budget_per_run=value)

    @pytest.mark.parametrize(
        'body, expected',
        [
            ('{}', None),
            ('{"max_budget_per_run": null}', None),
            ('{"max_budget_per_run": 2.5}', 2.5),
            ('{"max_budget_per_run": 1}', 1.0),
        ],
    )
    def test_app_conversation_start_request_accepts_max_budget_per_run(
        self, body, expected
    ):
        request = AppConversationStartRequest.model_validate(json.loads(body))
        assert request.max_budget_per_run == expected

    @pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'none'])
    def test_app_conversation_start_request_accepts_a_reasoning_effort(self, effort):
        request = AppConversationStartRequest.model_validate(
            {'agent_launch_additions': {'selected_reasoning_effort': effort}}
        )
        assert request.agent_launch_additions is not None
        assert request.agent_launch_additions.selected_reasoning_effort == effort

    @pytest.mark.parametrize('effort', ['minimal', 'max', 'HIGH', '', 3, True])
    def test_app_conversation_start_request_rejects_an_unknown_reasoning_effort(
        self, effort
    ):
        # The router validates the body with this model, so these are 422s.
        with pytest.raises(ValidationError):
            AppConversationStartRequest.model_validate(
                {'agent_launch_additions': {'selected_reasoning_effort': effort}}
            )

    def test_app_conversation_start_request_ignores_other_launch_additions(self):
        """A Canvas sending only the router suffix still starts, as before."""
        request = AppConversationStartRequest.model_validate(
            {
                'agent_launch_additions': {
                    'system_message_suffix_append': 'route on first message',
                    'skills': [{'name': 'x'}],
                }
            }
        )
        assert request.agent_launch_additions is not None
        assert request.agent_launch_additions.selected_reasoning_effort is None

    @pytest.mark.parametrize(
        'budget, sdk_version',
        [(None, None), (None, '1.50.1'), (1.0, '1.59.0'), (1.0, '1.66.0')],
    )
    def test_require_budget_runtime_allows_supported_launches(
        self, budget, sdk_version
    ):
        _require_budget_runtime(budget, sdk_version)

    @pytest.mark.parametrize('sdk_version', [None, '1.58.2', 'not-a-version'])
    def test_require_budget_runtime_refuses_a_cap_the_sandbox_would_ignore(
        self, sdk_version
    ):
        with pytest.raises(SandboxError, match=r'openhands-sdk >=1\.59\.0'):
            _require_budget_runtime(1.0, sdk_version)

    def test_apply_server_overrides_adds_repo_metadata(self):
        llm = LLM(model='openhands/gpt-4', api_key='k', usage_id='agent')
        agent = Agent(llm=llm, tools=[])

        updated = self.service._apply_server_agent_overrides(
            agent,
            AgentType.DEFAULT,
            uuid4(),
            'user-1',
            repo_name='OpenHands/software-agent-sdk',
            git_provider=ProviderType.GITHUB,
            selected_branch='main',
        )

        metadata = updated.llm.litellm_extra_body['metadata']
        assert metadata['repo_name'] == 'OpenHands/software-agent-sdk'
        assert metadata['git_provider'] == 'github'
        assert metadata['selected_branch'] == 'main'
        assert 'repo:OpenHands/software-agent-sdk' in metadata['tags']
        assert 'branch:main' in metadata['tags']
        assert 'git_provider:github' in metadata['tags']

    @pytest.mark.asyncio
    async def test_build_request_with_skills(self):
        """Skills are loaded when a remote_workspace is provided."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        conversation_id = uuid4()

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=remote_workspace,
            selected_repository='test_repo',
        )

        assert isinstance(result, StartConversationRequest)
        assert result.conversation_id == conversation_id
        self.service._load_skills_and_update_agent.assert_called_once()

    @pytest.mark.asyncio
    async def test_build_request_uses_app_user_id_and_email_metadata(self):
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.mock_user_context.get_user_email = AsyncMock(
            return_value='alice@example.com'
        )

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
        )

        assert result.user_id == 'test_user_123'
        assert result.observability_metadata['user_email'] == 'alice@example.com'

    @pytest.mark.asyncio
    async def test_build_request_passes_title_llm_profile(self):
        profiles = LLMProfiles()
        profiles.save('Titles', LLM(model='anthropic/claude-haiku-3-5'))
        self.mock_user.llm_profiles = profiles
        self.mock_user.title_llm_profile = 'Titles'
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        request = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            selected_repository='test_repo',
        )

        assert request.title_llm_profile == 'Titles'

    @pytest.mark.asyncio
    async def test_build_request_carries_hook_project_dir_on_a_supporting_agent_server(
        self,
    ):
        """With hooks loaded, the built request names the folder they run from."""
        if 'hook_project_dir' not in ConversationSettings.model_fields:
            pytest.skip('pinned SDK has no hook_project_dir; runs once the pin moves')
        hooks = HookConfig.model_validate({'stop': [{'hooks': [{'command': 'true'}]}]})
        self.service._load_hooks_from_workspace = AsyncMock(return_value=hooks)
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)
        base = (
            'openhands.app_server.app_conversation.live_status_app_conversation_service'
        )

        with patch(
            f'{base}.agent_server_runs_hooks_from_project_dir', return_value=True
        ) as gate:
            request = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
                remote_workspace=Mock(spec=AsyncRemoteWorkspace),
                selected_repository='test_repo',
                sandbox_sdk_version='1.61.0',
            )

        gate.assert_called_once_with('1.61.0')
        assert request.hook_config == hooks
        assert request.hook_project_dir == '/test/dir/test_repo'
        assert request.model_dump()['hook_project_dir'] == '/test/dir/test_repo'

    @pytest.mark.asyncio
    async def test_build_request_skips_hooks_in_an_older_sandbox_with_additional_repositories(
        self,
    ):
        """A sandbox whose agent-server predates ``hook_project_dir`` would run the
        primary's hooks from the parent folder, so they stay skipped and the field
        is not sent, whatever the app server's own SDK supports."""
        self.service._load_hooks_from_workspace = AsyncMock()
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)
        extra = AdditionalRepository(
            repository='org/lib',
            folder='lib',
            path='/test/dir/lib',
            status=AdditionalRepositoryStatus.CLONED,
        )
        base = 'openhands.app_server.app_conversation.additional_repositories'

        with (
            patch(f'{base}._models_have_hook_project_dir', return_value=True),
            patch(f'{base}._installed_sdk_version', return_value='1.61.0'),
        ):
            request = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
                remote_workspace=Mock(spec=AsyncRemoteWorkspace),
                selected_repository='test_repo',
                additional_repositories=[extra],
                sandbox_sdk_version='1.60.0',
            )

        self.service._load_hooks_from_workspace.assert_not_awaited()
        assert request.hook_config is None
        assert request.model_dump().get('hook_project_dir') is None

    @pytest.mark.asyncio
    async def test_build_request_honours_a_profiles_tool_selection(self):
        """A resolved profile's tools reach the launch instead of the default set."""
        self.mock_user.agent_settings = OpenHandsAgentSettings(
            llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
            tools=[Tool(name='glob'), Tool(name='grep')],
        )
        self.mock_user.active_agent_profile_id = 'profile-1'
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(
            side_effect=lambda agent, **_: agent
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            selected_repository='test_repo',
        )

        assert [t.name for t in _runtime_agent(result).tools] == ['glob', 'grep']

    @pytest.mark.parametrize(
        'effort, expected', [('xhigh', 'xhigh'), (None, None)], ids=['set', 'unset']
    )
    @pytest.mark.asyncio
    async def test_build_request_forwards_the_selected_reasoning_effort(
        self, effort, expected
    ):
        """The launch-only effort reaches the LLM configuration step."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        configure = AsyncMock(return_value=(real_llm, {}))
        self.service._configure_llm_and_mcp = configure

        await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            selected_reasoning_effort=effort,
        )

        assert configure.await_args.kwargs['selected_reasoning_effort'] == expected

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions',
        return_value=[],
    )
    @pytest.mark.asyncio
    async def test_build_request_registers_sub_agents_for_a_selected_tool_set(
        self, mock_definitions
    ):
        """Selecting the delegation tool set registers the sub-agents."""
        self.mock_user.agent_settings = OpenHandsAgentSettings(
            llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
            tools=[Tool(name='terminal'), Tool(name='task_tool_set')],
        )
        self.mock_user.active_agent_profile_id = 'profile-1'
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(
            side_effect=lambda agent, **_: agent
        )

        await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            selected_repository='test_repo',
        )

        mock_definitions.assert_called_once()

    @pytest.mark.asyncio
    async def test_build_request_titles_with_the_conversation_model(self):
        """A conversation started on another model than the active profile's is
        titled with its own model, so the active profile is not passed."""
        profiles = LLMProfiles()
        profiles.save('Default', LLM(model='openai/gpt-4o'))
        profiles.active = 'Default'
        self.mock_user.llm_profiles = profiles
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})

        async def title_profile_for(model: str) -> str | None:
            llm = LLM(model=model, api_key=SecretStr('test-key'))
            self.service._configure_llm_and_mcp = AsyncMock(return_value=(llm, {}))
            request = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
            )
            return request.title_llm_profile

        assert await title_profile_for('openai/gpt-4o') == 'Default'
        assert await title_profile_for('anthropic/claude-haiku-3-5') is None

    @pytest.mark.asyncio
    async def test_build_request_passes_profile_and_member_disabled_skills(self):
        """Skill loading gets member ∪ launched-profile disabled_skills (#4017)."""
        # Member disables one skill; the launched profile (resolved agent_context)
        # disables another. Both must reach _load_skills_and_update_agent.
        self.mock_user.disabled_skills = ['member-skill']
        self.mock_user.agent_settings = OpenHandsAgentSettings(
            llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
            agent_context=AgentContext(disabled_skills=['profile-skill']),
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            selected_repository='test_repo',
        )

        kwargs = self.service._load_skills_and_update_agent.call_args.kwargs
        assert set(kwargs['disabled_skills']) == {'member-skill', 'profile-skill'}

    @pytest.mark.asyncio
    async def test_build_request_unions_request_disabled_skills_into_skill_loading(
        self,
    ):
        """A per-request deny-list joins member ∪ profile before skill loading."""
        self.mock_user.disabled_skills = ['member-skill']
        self.mock_user.agent_settings = OpenHandsAgentSettings(
            llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
            agent_context=AgentContext(disabled_skills=['profile-skill']),
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            selected_repository='test_repo',
            disabled_skills=['request-skill', 'member-skill'],
        )

        kwargs = self.service._load_skills_and_update_agent.call_args.kwargs
        assert kwargs['disabled_skills'] == [
            'member-skill',
            'profile-skill',
            'request-skill',
        ]

    @pytest.mark.asyncio
    async def test_build_request_applies_inline_system_prompt_to_agent(self):
        """The request's system_prompt replaces the built-in static prompt on the
        outgoing agent; the suffix still rides agent_context (dynamic block)."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('k')), {})
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix='Custom suffix',
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
            system_prompt='You are a helper.',
        )

        assert _runtime_agent(result).system_prompt == 'You are a helper.'
        assert _runtime_agent(result).static_system_message == 'You are a helper.'
        assert (
            'Custom suffix'
            in _runtime_agent(result).agent_context.system_message_suffix
        )

    @pytest.mark.asyncio
    async def test_build_request_without_remote_workspace(self):
        """Skills loading is skipped when no remote_workspace is provided."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        conversation_id = uuid4()

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        assert isinstance(result, StartConversationRequest)
        assert result.conversation_id == conversation_id

    @pytest.mark.asyncio
    async def test_build_request_adds_child_conversation_launcher(self):
        """With the launcher enabled, Cloud agents get start_child_conversation
        pointed back at this app server."""
        pytest.importorskip('openhands.tools.child_conversation')
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service.enable_child_conversation_launcher = True

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        conversation_id = uuid4()

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        launchers = [
            tool
            for tool in _runtime_agent(result).tools
            if tool.name == 'start_child_conversation'
        ]
        assert len(launchers) == 1
        assert launchers[0].params == {
            'launch_url': (
                'https://test.example.com/api/v1/webhooks/conversations/'
                f'{conversation_id}/children'
            )
        }

    @pytest.mark.asyncio
    async def test_build_request_skips_child_conversation_launcher_without_sdk_tool(
        self, monkeypatch
    ):
        """An openhands-sdk without the tool cannot host the launcher: the
        conversation still starts, without it, and the gap is logged."""
        monkeypatch.setitem(sys.modules, 'openhands.tools.child_conversation', None)
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service.enable_child_conversation_launcher = True

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service._logger'
        ) as mock_logger:
            result = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
                remote_workspace=None,
            )

        assert all(
            tool.name != 'start_child_conversation'
            for tool in _runtime_agent(result).tools
        )
        mock_logger.warning.assert_called_once()
        assert (
            'no start_child_conversation tool' in mock_logger.warning.call_args.args[0]
        )

    @pytest.mark.asyncio
    async def test_build_request_skips_child_conversation_launcher_by_default(self):
        """The launcher is opt-in: nothing is attached until the flag is set."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        assert all(
            tool.name != 'start_child_conversation'
            for tool in _runtime_agent(result).tools
        )

    @pytest.mark.asyncio
    async def test_build_request_skips_child_conversation_launcher_without_web_url(
        self,
    ):
        """Without a reachable app server URL the tool is not offered even when
        the launcher is enabled."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service.enable_child_conversation_launcher = True
        self.service.web_url = None

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        assert all(
            tool.name != 'start_child_conversation'
            for tool in _runtime_agent(result).tools
        )

    @pytest.mark.asyncio
    async def test_build_request_skills_loading_fails_gracefully(self):
        """Conversation still starts when skills loading raises."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(
            side_effect=Exception('Skills loading failed')
        )

        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        conversation_id = uuid4()

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service._logger'
        ) as mock_logger:
            result = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=conversation_id,
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
                remote_workspace=remote_workspace,
                selected_repository='test_repo',
            )

            assert isinstance(result, StartConversationRequest)
            mock_logger.warning.assert_called_once()

    @pytest.mark.parametrize('agent_type', [AgentType.DEFAULT, AgentType.PLAN])
    def test_apply_server_overrides_inline_system_prompt_replaces_template(
        self, agent_type
    ):
        """An inline system_prompt wins over the template/preset selection.

        For PLAN the planning filename must not ride along: the SDK rejects an
        inline prompt next to a non-default filename when the agent-server
        re-validates the serialized agent.
        """
        llm = LLM(model='gpt-4', api_key='k')
        agent = Agent(llm=llm, tools=[])

        updated = self.service._apply_server_agent_overrides(
            agent, agent_type, uuid4(), 'user-1', system_prompt='You are a helper.'
        )

        assert updated.system_prompt == 'You are a helper.'
        assert updated.system_prompt_filename == 'system_prompt.j2'
        revalidated = Agent.model_validate(updated.model_dump(mode='json'))
        assert revalidated.static_system_message == 'You are a helper.'

    def test_apply_server_overrides_plan_without_inline_prompt_keeps_template(self):
        llm = LLM(model='gpt-4', api_key='k')
        agent = Agent(llm=llm, tools=[])

        updated = self.service._apply_server_agent_overrides(
            agent, AgentType.PLAN, uuid4(), 'user-1'
        )

        assert updated.system_prompt is None
        assert updated.system_prompt_filename == 'system_prompt_planning.j2'

    def test_apply_server_overrides_sets_condenser_usage_id(self):
        """Condenser LLM must get usage_id='condenser' even when it inherits 'agent'."""
        from openhands.sdk.context.condenser import LLMSummarizingCondenser

        llm = LLM(model='openhands/gpt-4', api_key='k', usage_id='agent')
        condenser = LLMSummarizingCondenser(llm=llm)
        agent = Agent(llm=llm, tools=[], condenser=condenser)

        updated = self.service._apply_server_agent_overrides(
            agent, AgentType.DEFAULT, uuid4(), 'user-1'
        )

        assert updated.llm.usage_id == 'agent'
        assert updated.condenser.llm.usage_id == 'condenser'

    def test_apply_server_overrides_condenser_non_openhands_model(self):
        """Condenser usage_id is set even for non-openhands models (no metadata)."""
        from openhands.sdk.context.condenser import LLMSummarizingCondenser

        llm = LLM(model='gpt-4', api_key='k', usage_id='agent')
        condenser = LLMSummarizingCondenser(llm=llm)
        agent = Agent(llm=llm, tools=[], condenser=condenser)

        updated = self.service._apply_server_agent_overrides(
            agent, AgentType.DEFAULT, uuid4(), 'user-1'
        )

        # Non-openhands model: main LLM unchanged, but condenser still gets usage_id
        assert updated.condenser.llm.usage_id == 'condenser'

    @pytest.mark.parametrize('credentials_suppressed', [True, False])
    @pytest.mark.asyncio
    async def test_start_request_applies_gitlab_relay_credential_boundary(
        self, credentials_suppressed
    ):
        self.mock_user_context.gitlab_credentials_suppressed = credentials_suppressed
        self.mock_user_context.get_mcp_api_key.return_value = 'test-mcp-session'
        self.service._setup_secrets_for_git_providers = AsyncMock(
            return_value={
                'OPENHANDS_API_KEY': StaticSecret(value=SecretStr('test-user-key'))
            }
        )

        request = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=self.conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            api_secrets={
                'MCP_API_KEY': SecretStr('test-mcp-key'),
                'UNRELATED_SECRET': SecretStr('test-unrelated-value'),
            },
        )

        expected_secrets = {'UNRELATED_SECRET'}
        if not credentials_suppressed:
            expected_secrets.update({'OPENHANDS_API_KEY', 'MCP_API_KEY'})
        assert set(request.secrets) == expected_secrets
        assert ('default' in _runtime_agent(request).mcp_config) is (
            not credentials_suppressed
        )

    @pytest.mark.asyncio
    async def test_build_start_conversation_request_for_user_integration(self):
        """Test the main _build_start_conversation_request_for_user method integration."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        mock_secrets = {'GITHUB_TOKEN': StaticSecret(value=SecretStr('tok'))}
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_mcp_config = {'default': {'url': 'test'}}
        test_conversation_id = uuid4()

        self.service._setup_secrets_for_git_providers = AsyncMock(
            return_value=mock_secrets
        )
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(real_llm, mock_mcp_config)
        )

        client_tools = [
            ClientToolSpec(
                name='automation_form_update',
                description='Update the automation setup form.',
                parameters={'type': 'object', 'properties': {}},
            )
        ]

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=test_conversation_id,
            initial_message=None,
            system_message_suffix='Test suffix',
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            agent_type=AgentType.DEFAULT,
            llm_model='gpt-4',
            remote_workspace=None,
            selected_repository='test/repo',
            client_tools=client_tools,
        )

        assert isinstance(result, StartConversationRequest)
        assert result.conversation_id == test_conversation_id
        assert _runtime_agent(result).llm.model == 'gpt-4'
        # Secrets are injected via agent_context
        assert result.secrets == mock_secrets
        # System message suffix includes the original suffix and web host context
        assert (
            'Test suffix' in _runtime_agent(result).agent_context.system_message_suffix
        )
        assert '<HOST>' in _runtime_agent(result).agent_context.system_message_suffix
        assert (
            'https://test.example.com'
            in _runtime_agent(result).agent_context.system_message_suffix
        )
        # Workspace points to the repo subdirectory
        assert result.workspace.working_dir == '/test/dir/repo'
        assert result.client_tools == client_tools

        self.service._setup_secrets_for_git_providers.assert_called_once_with(
            self.mock_user, None
        )
        # The conversation's final secrets ride along so org MCP listings the
        # member has not connected to can be left out (OHE-3091).
        self.service._configure_llm_and_mcp.assert_called_once_with(
            self.mock_user,
            'gpt-4',
            test_conversation_id,
            secrets=ANY,
            selected_reasoning_effort=None,
        )

    @pytest.mark.asyncio
    async def test_build_request_populates_observability_metadata(self):
        """Repo / branch / provider land on the request's observability_metadata
        so the agent-server attaches them to the Laminar trace. With no
        remote_workspace the commit can't be resolved, so it is omitted."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('k')), {})
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            remote_workspace=None,
            selected_repository='test/repo',
            selected_branch='feature-x',
        )

        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'openhands',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
        }

    @pytest.mark.asyncio
    async def test_build_request_forwards_api_observability_fields(self):
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('k')), {})
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            remote_workspace=None,
            selected_repository='test/repo',
            selected_branch='feature-x',
            request_observability_span_name='mySpanName',
            request_observability_tags=['wb-rubric', 'repo:test/repo'],
            request_observability_metadata={
                'evaluation': 'wb',
                'attempt': 1,
                'repo_name': 'caller/repo',
            },
        )

        assert result.observability_span_name == 'mySpanName'
        assert result.observability_tags == [
            'app:openhands',
            'agent_kind:openhands',
            'repo:test/repo',
            'branch:feature-x',
            'git_provider:github',
            'wb-rubric',
        ]
        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'openhands',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
            'evaluation': 'wb',
            'attempt': 1,
        }

    @pytest.mark.asyncio
    async def test_build_request_observability_metadata_includes_commit(self):
        """The post-clone HEAD sha is resolved from the workspace and added."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('k'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        remote_workspace.execute_command = AsyncMock(
            return_value=SimpleNamespace(exit_code=0, stdout='abc123sha\n')
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            remote_workspace=remote_workspace,
            selected_repository='test/repo',
            selected_branch='feature-x',
        )

        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'openhands',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
            'commit': 'abc123sha',
        }
        remote_workspace.execute_command.assert_awaited_once_with(
            'git rev-parse --verify --quiet HEAD', '/test/dir/repo', timeout=10.0
        )

    @pytest.mark.asyncio
    async def test_build_request_commit_resolution_is_best_effort(self):
        """A failed HEAD lookup leaves commit out without breaking the build."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('k'))
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = real_llm
        mock_agent.condenser = None
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(return_value=mock_agent)

        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        remote_workspace.execute_command = AsyncMock(side_effect=RuntimeError('boom'))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=remote_workspace,
            selected_repository='test/repo',
        )

        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'openhands',
            'repo_name': 'test/repo',
            'repo': 'test/repo',
        }

    @pytest.mark.asyncio
    async def test_build_request_no_repo_keeps_context_observability_metadata(self):
        """A repo-less conversation keeps non-repo trace context metadata."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('k')), {})
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
            selected_repository=None,
        )

        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'openhands',
        }

    @pytest.mark.asyncio
    async def test_build_request_routes_acp_user_to_observability_metadata(self):
        """End-to-end through the *routing* entrypoint (not the ACP builder
        directly): an ACP user hits the ``isinstance(..., ACPAgentSettings)``
        branch in ``_build_start_conversation_request_for_user``, which must
        forward git_provider/selected_branch/remote_workspace into
        ``_build_acp_start_conversation_request`` for this to populate.
        """
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            acp_model='claude-sonnet-4-5',
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.mock_user_context.get_secrets = AsyncMock(return_value={})
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value=None)

        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        remote_workspace.execute_command = AsyncMock(
            return_value=SimpleNamespace(exit_code=0, stdout='def456sha\n')
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            remote_workspace=remote_workspace,
            selected_repository='test/repo',
            selected_branch='feature-x',
        )

        assert _runtime_agent(result).agent_kind == 'acp'
        assert result.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(result.conversation_id),
            'agent_kind': 'acp',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
            'commit': 'def456sha',
        }

    @pytest.mark.asyncio
    async def test_build_request_forwards_observability_to_acp_builder(self):
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            acp_model='claude-sonnet-4-5',
            agent_context=None,
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('k')), {})
        )
        self.service._resolve_registered_marketplaces = AsyncMock(return_value=None)
        sentinel = Mock(spec=StartConversationRequest)
        self.service._build_acp_start_conversation_request = AsyncMock(
            return_value=sentinel
        )

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            remote_workspace=None,
            selected_repository='test/repo',
            selected_branch='feature-x',
            request_observability_span_name='mySpanName',
            request_observability_tags=['wb-rubric'],
            request_observability_metadata={'evaluation': 'wb'},
        )

        assert result is sentinel
        self.service._build_acp_start_conversation_request.assert_called_once()
        kwargs = self.service._build_acp_start_conversation_request.call_args.kwargs
        assert kwargs['request_observability_metadata'] == {'evaluation': 'wb'}
        assert kwargs['request_observability_tags'] == ['wb-rubric']
        assert kwargs['request_observability_span_name'] == 'mySpanName'

    @pytest.mark.asyncio
    async def test_build_request_ignores_inline_system_prompt_for_acp_agent(self):
        """ACP agents own their prompt: system_prompt is dropped with a warning
        and never forwarded to the ACP builder."""
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            agent_context=None,
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._resolve_registered_marketplaces = AsyncMock(return_value=None)
        sentinel = Mock(spec=StartConversationRequest)
        self.service._build_acp_start_conversation_request = AsyncMock(
            return_value=sentinel
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service._logger'
        ) as mock_logger:
            result = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix=None,
                git_provider=None,
                working_dir='/test/dir',
                remote_workspace=None,
                system_prompt='You are a helper.',
            )

        assert result is sentinel
        acp_kwargs = self.service._build_acp_start_conversation_request.call_args.kwargs
        assert 'system_prompt' not in acp_kwargs
        warned = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert 'app_conversation_start:system_prompt_ignored_for_acp_agent' in warned

    @pytest.mark.asyncio
    async def test_build_request_unions_request_disabled_skills_for_acp_agent(self):
        """The ACP arm applies the same member ∪ profile ∪ request deny-list."""
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.disabled_skills = ['member-skill']
        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            agent_context=AgentContext(disabled_skills=['profile-skill']),
        )
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._resolve_registered_marketplaces = AsyncMock(return_value=None)
        acp_request = Mock(spec=StartConversationRequest)
        acp_request.agent = Mock(spec=Agent)
        self.service._build_acp_start_conversation_request = AsyncMock(
            return_value=acp_request
        )
        self.service._load_skills_and_update_agent = AsyncMock(
            return_value=Mock(spec=Agent)
        )

        await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=Mock(spec=AsyncRemoteWorkspace),
            disabled_skills=['request-skill'],
        )

        kwargs = self.service._load_skills_and_update_agent.call_args.kwargs
        assert kwargs['disabled_skills'] == [
            'member-skill',
            'profile-skill',
            'request-skill',
        ]

    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_client_tools_for_acp_agent_before_sandbox(
        self,
    ):
        """ACP agents own their tool protocol, so client tools fail fast."""
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            agent_context=None,
        )
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.service._wait_for_sandbox_start = Mock()
        request = AppConversationStartRequest(
            client_tools=[
                ClientToolSpec(
                    name='automation_form_update',
                    description='Update the automation setup form.',
                    parameters={'type': 'object', 'properties': {}},
                )
            ]
        )

        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(request):
                pass

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == (
            'client_tools are not supported for ACP agent launches'
        )
        self.service._wait_for_sandbox_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_max_budget_for_acp_agent_before_sandbox(
        self,
    ):
        """An ACP step is a whole prompt turn of the external CLI, so a cap is
        refused instead of promised."""
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            agent_context=None,
        )
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.service._wait_for_sandbox_start = Mock()
        request = AppConversationStartRequest(max_budget_per_run=5.0)

        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(request):
                pass

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == (
            'max_budget_per_run is not supported for ACP agent launches'
        )
        self.service._wait_for_sandbox_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_reasoning_effort_for_acp_agent_before_sandbox(
        self,
    ):
        """An ACP agent owns its model, so a launch-time effort is refused."""
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            agent_context=None,
        )
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.service._wait_for_sandbox_start = Mock()
        request = AppConversationStartRequest(
            agent_launch_additions={'selected_reasoning_effort': 'high'}
        )

        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(request):
                pass

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == (
            'agent_launch_additions.selected_reasoning_effort is not supported '
            'for ACP agent launches'
        )
        self.service._wait_for_sandbox_start.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_app_conversation_is_refused_when_the_license_does_not_allow_it(
        self,
    ):
        """An install without a valid license refuses the start, and saves no task."""
        from server.licensing.limits import ConversationLimitReachedError

        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        check = AsyncMock(side_effect=ConversationLimitReachedError(50))

        with (
            patch('server.licensing.limits.check_can_start_conversation', check),
            pytest.raises(HTTPException) as exc_info,
        ):
            async for _ in self.service.start_app_conversation(
                AppConversationStartRequest()
            ):
                pass

        assert exc_info.value.status_code == 402
        check.assert_awaited_once_with('test_user_123')
        self.mock_app_conversation_start_task_service.save_app_conversation_start_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_app_conversation_defaults_trigger_on_first_task(self):
        """The start task already carries the defaulted trigger."""
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.mock_user_auth.get_auth_type.return_value = AuthType.BEARER
        request = AppConversationStartRequest()

        start = self.service._start_app_conversation(request)
        task = await anext(start)
        await start.aclose()

        assert task.request.trigger == ConversationTrigger.REMOTE_API_KEY

    @pytest.mark.asyncio
    async def test_build_request_appends_shallow_clone_context(self):
        self.mock_user.git_full_clone = False
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix='Existing integration instructions.',
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            selected_repository='test/repo',
        )

        suffix = _runtime_agent(result).agent_context.system_message_suffix
        assert 'Existing integration instructions.' in suffix
        assert '<GIT_WORKSPACE_CONTEXT>' in suffix
        assert 'git fetch --unshallow' in suffix

    @pytest.mark.asyncio
    async def test_build_request_omits_shallow_clone_context_for_full_clone(self):
        self.mock_user.git_full_clone = True
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix='Existing integration instructions.',
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            selected_repository='test/repo',
        )

        suffix = _runtime_agent(result).agent_context.system_message_suffix
        assert 'Existing integration instructions.' in suffix
        assert '<GIT_WORKSPACE_CONTEXT>' not in suffix

    async def _build_request_with_agent_settings(
        self, agent_settings, *, from_profile=True, **kwargs
    ):
        self.mock_user.agent_settings = agent_settings
        self.mock_user.active_agent_profile_id = 'profile-1' if from_profile else None
        self.mock_user_context.get_user_info.return_value = self.mock_user
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))
        self.service._load_skills_and_update_agent = AsyncMock(
            side_effect=lambda agent, **_: agent
        )
        return await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
            **kwargs,
        )

    @pytest.mark.parametrize('tools', [[], [Tool(name='terminal')]])
    @pytest.mark.asyncio
    async def test_child_launcher_does_not_expand_explicit_profile_tools(self, tools):
        self.service.enable_child_conversation_launcher = True
        self.service.web_url = 'https://test.example.com'
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=tools,
            )
        )
        assert [tool.name for tool in _runtime_agent(result).tools] == [
            tool.name for tool in tools
        ]

    @pytest.mark.asyncio
    async def test_default_child_launcher_preserves_model_switching(self):
        self.service.enable_child_conversation_launcher = True
        self.service.web_url = 'https://test.example.com'
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(llm={'model': 'gpt-4', 'api_key': 'test-key'})
        )
        agent = _runtime_agent(result)
        assert 'start_child_conversation' in {tool.name for tool in agent.tools}
        assert 'SwitchLLMTool' in agent.include_default_tools

    @pytest.mark.parametrize('tools', [None, [], [Tool(name='terminal')]])
    @pytest.mark.asyncio
    async def test_native_launch_renders_sandbox_security_policy(self, tools):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm={'model': 'gpt-4', 'api_key': 'test-key'}, tools=tools
            )
        )
        wire = result.model_dump(mode='json', context={'expose_secrets': True})
        agent = _runtime_agent(StartConversationRequest.model_validate(wire))
        assert agent.system_prompt_kwargs['cli_mode'] is False
        assert 'Container-scoped edits and installs.' in agent.static_system_message
        assert 'Project-scoped edits or execution.' not in agent.static_system_message

    @pytest.mark.parametrize('acp', [False, True])
    @pytest.mark.asyncio
    async def test_scoped_profile_keeps_azure_devops_helper_token_masked(self, acp):
        from openhands.app_server.sandbox.sandbox_service import (
            AZURE_DEVOPS_SECRETS_ACCESS_TOKEN_VARIABLE,
        )
        from openhands.sdk.conversation.secret_registry import SecretRegistry
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.active_agent_profile_secret_refs = []
        self.mock_user_context.get_secrets = AsyncMock(return_value={})
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value={})
        settings = (
            ACPAgentSettings(acp_server='claude-code')
            if acp
            else OpenHandsAgentSettings(llm={'model': 'gpt-4', 'api_key': 'test-key'})
        )
        result = await self._build_request_with_agent_settings(
            settings,
            azure_devops_access_token='profile-scoped-token',
            api_secrets={'DENIED_API_SECRET': SecretStr('denied-api-value')},
        )
        assert set(result.secrets) == {AZURE_DEVOPS_SECRETS_ACCESS_TOKEN_VARIABLE}
        registry = SecretRegistry()
        for name, secret in result.secrets.items():
            registry.update_secrets({name: secret})
        assert 'profile-scoped-token' not in registry.mask_secrets_in_output(
            'credential: profile-scoped-token'
        )

    @pytest.mark.parametrize('acp', [False, True])
    @pytest.mark.asyncio
    async def test_scoped_profile_keeps_git_credential_helper_token_masked(self, acp):
        from openhands.app_server.sandbox.sandbox_service import (
            GIT_CREDENTIAL_ACCESS_TOKEN_VARIABLE_PREFIX,
        )
        from openhands.sdk.conversation.secret_registry import SecretRegistry
        from openhands.sdk.settings import ACPAgentSettings

        self.mock_user.active_agent_profile_secret_refs = []
        self.mock_user_context.get_secrets = AsyncMock(return_value={})
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value={})
        settings = (
            ACPAgentSettings(acp_server='claude-code')
            if acp
            else OpenHandsAgentSettings(llm={'model': 'gpt-4', 'api_key': 'test-key'})
        )
        result = await self._build_request_with_agent_settings(
            settings,
            git_credential_access_tokens={'github': 'profile-scoped-git-jwt'},
        )
        # The helper reads this JWT from a file the agent can also read, so it is
        # registered as a conversation secret even under a scoped profile.
        name = GIT_CREDENTIAL_ACCESS_TOKEN_VARIABLE_PREFIX + 'GITHUB'
        assert set(result.secrets) == {name}
        registry = SecretRegistry()
        registry.update_secrets({name: result.secrets[name]})
        assert 'profile-scoped-git-jwt' not in registry.mask_secrets_in_output(
            'credential: profile-scoped-git-jwt'
        )

    async def _launch_with_secret_proxy(self, monkeypatch, acp=False, **kwargs):
        """The built start request and the call that asked the secret proxy
        service for placeholders, on a deployment that runs the secret proxy."""
        from openhands.sdk.settings import ACPAgentSettings

        monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
        monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', 'test-control-token')
        self.mock_user_context.get_secrets = AsyncMock(return_value={})
        self.mock_user_context.get_provider_tokens = AsyncMock(return_value={})
        self.mock_user_context.get_effective_org_id = AsyncMock(return_value=uuid4())
        launch_secrets = AsyncMock(
            return_value={'PROXIED': StaticSecret(value=SecretStr('ohsp_placeholder'))}
        )
        settings = (
            ACPAgentSettings(acp_server='claude-code')
            if acp
            else OpenHandsAgentSettings(llm={'model': 'gpt-4', 'api_key': 'test-key'})
        )
        with patch('server.secret_proxy.service.launch_secrets', launch_secrets):
            result = await self._build_request_with_agent_settings(settings, **kwargs)
        return result, launch_secrets.await_args.kwargs

    @pytest.mark.parametrize('acp', [False, True])
    @pytest.mark.asyncio
    async def test_launch_delivers_a_placeholder_for_a_proxy_delivered_secret(
        self, acp, monkeypatch
    ):
        # Arrange
        self.mock_user.active_agent_profile_secret_refs = ['PROXIED']

        # Act
        result, asked = await self._launch_with_secret_proxy(monkeypatch, acp=acp)

        # Assert: the profile's secret scope goes with the request.
        assert result.secrets['PROXIED'].get_value() == 'ohsp_placeholder'
        assert asked['names'] == ['PROXIED']
        assert asked['org_only'] is False
        assert asked['sandbox_id'] == self.mock_sandbox.id

    @pytest.mark.asyncio
    async def test_org_scoped_launch_asks_for_shared_proxy_secrets_only(
        self, monkeypatch
    ):
        # Arrange
        self.mock_user.active_agent_profile_scope = 'org'

        # Act
        _, asked = await self._launch_with_secret_proxy(monkeypatch)

        # Assert
        assert asked['org_only'] is True

    @pytest.mark.asyncio
    async def test_launch_reports_names_that_outrank_a_proxy_delivered_secret(
        self, monkeypatch
    ):
        # Act: a secret passed with the request keeps its own value.
        _, asked = await self._launch_with_secret_proxy(
            monkeypatch, api_secrets={'EXPLICIT': SecretStr('explicit-value')}
        )

        # Assert
        assert asked['taken'] == {'EXPLICIT'}

    async def _launch_org_profile_secrets(self, secret_refs, org_id=None):
        """Custom secrets an org-scoped launch gets: two org-shared secrets on
        offer, next to a personal secret the launching member saved.

        ``org_id`` defaults to a random (multi-member) org; pass the member's
        own id to simulate a personal workspace org.
        """
        self.mock_user.active_agent_profile_scope = 'org'
        self.mock_user.active_agent_profile_secret_refs = secret_refs
        self.mock_user_context.get_secrets = AsyncMock(
            return_value={
                'PERSONAL_TOKEN': StaticSecret(value=SecretStr('mine')),
            }
        )
        self.mock_user_context.get_effective_org_id = AsyncMock(
            return_value=org_id if org_id is not None else uuid4()
        )
        store = Mock()
        store.load_shared_values = AsyncMock(
            return_value={
                'SHARED_DATADOG_KEY': CustomSecret(
                    secret=SecretStr('dd'), description='Datadog'
                ),
                'ORG_SONARQUBE_TOKEN': CustomSecret(
                    secret=SecretStr('sq'), description='SonarQube'
                ),
            }
        )
        with patch(
            'storage.org_secrets_store.OrgSecretsStore.get_instance',
            AsyncMock(return_value=store),
        ):
            return await self.service._launch_custom_secrets(self.mock_user)

    @pytest.mark.asyncio
    async def test_org_profile_without_a_secret_list_gets_every_shared_secret(self):
        # "No profile restriction" on an org profile: every org-shared secret,
        # none of the launching member's own (OHE-3935).
        secrets = await self._launch_org_profile_secrets(None)

        assert set(secrets) == {'SHARED_DATADOG_KEY', 'ORG_SONARQUBE_TOKEN'}
        assert secrets['SHARED_DATADOG_KEY'].get_value() == 'dd'
        # Org-shared secrets must be advertised as the organization's
        # identity, not the launching member's.
        assert secrets['SHARED_DATADOG_KEY'].scope == 'organization'
        assert secrets['ORG_SONARQUBE_TOKEN'].scope == 'organization'
        # Org-shared secrets must be advertised as the organization's
        # identity, not the launching member's.
        assert secrets['SHARED_DATADOG_KEY'].scope == 'organization'
        assert secrets['ORG_SONARQUBE_TOKEN'].scope == 'organization'

    @pytest.mark.asyncio
    async def test_org_profile_with_a_secret_list_gets_only_those_shared_secrets(
        self,
    ):
        secrets = await self._launch_org_profile_secrets(['ORG_SONARQUBE_TOKEN'])

        assert set(secrets) == {'ORG_SONARQUBE_TOKEN'}
        assert secrets['ORG_SONARQUBE_TOKEN'].scope == 'organization'
        assert secrets['ORG_SONARQUBE_TOKEN'].scope == 'organization'

    @pytest.mark.asyncio
    async def test_personal_workspace_org_profile_keeps_the_members_secrets(self):
        # OSS-15493: in a personal workspace org (org.id == member.id) the
        # member is the only member, so the org-scope exclusion has no one to
        # shield and must not strip the member's own personal secrets — even
        # with "No profile restriction" (no secret list).
        personal_org_id = UUID(int=0xA11CE)
        self.mock_user.id = str(personal_org_id)

        secrets = await self._launch_org_profile_secrets(None, org_id=personal_org_id)

        assert set(secrets) == {'PERSONAL_TOKEN'}
        assert secrets['PERSONAL_TOKEN'].get_value() == 'mine'

    @pytest.mark.asyncio
    async def test_personal_workspace_org_profile_keeps_secrets_with_a_list(self):
        # The personal-org exemption holds even when the profile names an
        # explicit secret list: the member still launches with their own
        # merged secrets rather than a list resolved against org-shared ones.
        personal_org_id = UUID(int=0xB0B)
        self.mock_user.id = str(personal_org_id)

        secrets = await self._launch_org_profile_secrets(
            ['SHARED_DATADOG_KEY'], org_id=personal_org_id
        )

        assert set(secrets) == {'PERSONAL_TOKEN'}

    @pytest.mark.asyncio
    async def test_build_request_without_a_profile_launches_the_default_set(self):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')), tools=None
            ),
            from_profile=False,
        )

        tool_names = [t.name for t in _runtime_agent(result).tools]
        assert 'terminal' in tool_names
        assert 'browser_tool_set' in tool_names
        assert 'SwitchLLMTool' in _runtime_agent(result).include_default_tools

    @pytest.mark.asyncio
    async def test_build_request_keeps_switch_llm_off_when_deselected(self):
        profiles = LLMProfiles()
        profiles.save('One', LLM(model='openai/gpt-4o'))
        profiles.save('Two', LLM(model='anthropic/claude-haiku-3-5'))
        self.mock_user.llm_profiles = profiles

        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=[Tool(name='terminal')],
            )
        )

        names = {t.name for t in _runtime_agent(result).tools} | set(
            _runtime_agent(result).include_default_tools
        )
        assert not names & {'switch_llm', 'SwitchLLMTool'}

    @pytest.mark.asyncio
    async def test_build_request_without_a_profile_honours_settings_tools(self):
        runner = AgentDefinition(
            name='bash-runner', description='runs bash', tools=['terminal']
        )
        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions',
            return_value=[runner],
        ):
            result = await self._build_request_with_agent_settings(
                OpenHandsAgentSettings(
                    llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                    tools=[Tool(name='terminal'), Tool(name='task_tool_set')],
                ),
                from_profile=False,
            )

        names = [t.name for t in _runtime_agent(result).tools] + list(
            _runtime_agent(result).include_default_tools
        )
        assert 'task_tool_set' in names
        assert 'file_editor' not in names
        assert not set(names) & {'switch_llm', 'SwitchLLMTool'}
        assert result.agent_definitions == [runner]

    @pytest.mark.parametrize('agent_type', [AgentType.DEFAULT, AgentType.PLAN])
    @pytest.mark.asyncio
    async def test_launch_honours_migrated_tool_switches(self, agent_type):
        agent_settings = validate_agent_settings(
            {
                'schema_version': 6,
                'agent_kind': 'openhands',
                'llm': {'model': 'gpt-4', 'api_key': 'test-key'},
                'tools': None,
                'enable_sub_agents': True,
                'enable_switch_llm_tool': False,
            }
        )

        result = await self._build_request_with_agent_settings(
            agent_settings, from_profile=False, agent_type=agent_type
        )

        names = [t.name for t in _runtime_agent(result).tools] + list(
            _runtime_agent(result).include_default_tools
        )
        assert not set(names) & {'switch_llm', 'SwitchLLMTool'}
        if agent_type == AgentType.DEFAULT:
            assert 'task_tool_set' in names

    @pytest.mark.asyncio
    async def test_plan_launch_keeps_a_profiles_switch_llm(self):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=[Tool(name='terminal'), Tool(name='switch_llm')],
            ),
            agent_type=AgentType.PLAN,
        )

        names = [t.name for t in _runtime_agent(result).tools] + list(
            _runtime_agent(result).include_default_tools
        )
        assert 'terminal' in names
        assert len([n for n in names if n in {'switch_llm', 'SwitchLLMTool'}]) == 1

    @pytest.mark.parametrize('from_profile', [False, True])
    @pytest.mark.asyncio
    async def test_plan_launch_with_default_tools_keeps_switch_llm(self, from_profile):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')), tools=None
            ),
            from_profile=from_profile,
            agent_type=AgentType.PLAN,
        )

        names = [t.name for t in _runtime_agent(result).tools] + list(
            _runtime_agent(result).include_default_tools
        )
        assert len([n for n in names if n in {'switch_llm', 'SwitchLLMTool'}]) == 1

    @pytest.mark.parametrize('agent_type', [AgentType.DEFAULT, AgentType.PLAN])
    @pytest.mark.asyncio
    async def test_build_request_resolves_a_selected_switch_llm_once(self, agent_type):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=[Tool(name='terminal'), Tool(name='switch_llm')],
            ),
            agent_type=agent_type,
        )

        spec_names = [t.name for t in _runtime_agent(result).tools]
        names = spec_names + list(_runtime_agent(result).include_default_tools)
        assert len([n for n in names if n in {'switch_llm', 'SwitchLLMTool'}]) == 1
        assert 'switch_llm' not in spec_names

    @pytest.mark.asyncio
    async def test_build_request_keeps_a_parameterised_builtin_over_its_default(self):
        finish = Tool(name='finish', params={'response_schema': {'type': 'object'}})

        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=[Tool(name='terminal'), finish],
            )
        )

        assert [t.name for t in _runtime_agent(result).tools] == [
            'terminal',
            'FinishTool',
        ]
        assert _runtime_agent(result).tools[1].params == finish.params
        assert 'FinishTool' not in _runtime_agent(result).include_default_tools

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions'
    )
    @pytest.mark.asyncio
    async def test_build_request_forwards_every_sub_agent_for_a_selected_tool_set(
        self, mock_definitions
    ):
        runner = AgentDefinition(
            name='bash-runner', description='runs bash', tools=['terminal']
        )
        researcher = AgentDefinition(
            name='web-researcher', description='browses', tools=['browser_tool_set']
        )
        mock_definitions.return_value = [runner, researcher]
        task_tool_set = Tool(name='task_tool_set')

        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
                tools=[Tool(name='terminal'), task_tool_set],
            )
        )

        assert result.agent_definitions == [runner, researcher]
        assert task_tool_set in _runtime_agent(result).tools

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.register_builtins_agents'
    )
    @pytest.mark.asyncio
    async def test_build_request_with_default_tools_forwards_no_sub_agents(
        self, mock_register_builtins, mock_get_agent_definitions
    ):
        from openhands.sdk.settings import OpenHandsAgentSettings

        agent_settings = OpenHandsAgentSettings(
            llm={'model': 'gpt-4', 'api_key': 'test-key'},
        )
        self.mock_user.agent_settings = agent_settings
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        mock_register_builtins.assert_called_once_with(enable_browser=True)
        mock_get_agent_definitions.assert_not_called()
        assert result.agent_definitions == []

    @pytest.mark.asyncio
    async def test_build_request_appends_azure_devops_context(self):
        """An Azure DevOps conversation tells the agent its provider, host and orgs."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.mock_user_context.get_provider_handler = AsyncMock(
            return_value=_azure_devops_provider_handler(['contoso', 'fabrikam'])
        )
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix='Existing integration instructions.',
            git_provider=ProviderType.AZURE_DEVOPS,
            working_dir='/test/dir',
            selected_repository='contoso/web/app',
            azure_devops_access_token='header.payload.signature',
        )

        suffix = _runtime_agent(result).agent_context.system_message_suffix
        assert 'Existing integration instructions.' in suffix
        assert '<AZURE_DEVOPS_CONTEXT>' in suffix
        assert 'Azure DevOps, hosted at dev.azure.com' in suffix
        assert 'organization `contoso`, project `web`, repository `app`' in suffix
        assert 'https://dev.azure.com/contoso/web/_git/app' in suffix
        assert 'organizations: `contoso`, `fabrikam`' in suffix
        assert 'use plain `git clone`' in suffix
        assert 'azure-devops skill' in suffix
        assert 'header.payload.signature' not in suffix
        assert 'provider-token-value' not in suffix

    @pytest.mark.asyncio
    async def test_build_request_azure_devops_context_without_git_credentials(self):
        """Without a minted credential the agent is not told plain git works."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.mock_user_context.get_provider_handler = AsyncMock(
            return_value=_azure_devops_provider_handler(['contoso'])
        )
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.AZURE_DEVOPS,
            working_dir='/test/dir',
            selected_repository='contoso/web/app',
        )

        suffix = _runtime_agent(result).agent_context.system_message_suffix
        assert '<AZURE_DEVOPS_CONTEXT>' in suffix
        assert 'https://dev.azure.com/contoso/web/_git/app' in suffix
        assert 'Git credentials are configured' not in suffix

    @pytest.mark.asyncio
    async def test_build_request_omits_azure_devops_context_for_other_providers(self):
        """GitHub and GitLab conversations get no Azure DevOps context."""
        self.mock_user_context.get_user_info.return_value = self.mock_user
        get_provider_handler = AsyncMock(
            return_value=_azure_devops_provider_handler(['contoso'])
        )
        self.mock_user_context.get_provider_handler = get_provider_handler
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        for git_provider in (ProviderType.GITHUB, ProviderType.GITLAB):
            result = await self.service._build_start_conversation_request_for_user(
                user=self.mock_user,
                sandbox=self.mock_sandbox,
                conversation_id=uuid4(),
                initial_message=None,
                system_message_suffix='Existing integration instructions.',
                git_provider=git_provider,
                working_dir='/test/dir',
                selected_repository='contoso/app',
                azure_devops_access_token='header.payload.signature',
            )

            suffix = _runtime_agent(result).agent_context.system_message_suffix
            assert 'Existing integration instructions.' in suffix
            assert '<AZURE_DEVOPS_CONTEXT>' not in suffix
            assert 'dev.azure.com' not in suffix
        get_provider_handler.assert_not_called()

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.register_builtins_agents'
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize('source', ['tools', 'legacy-switch'])
    async def test_build_request_enables_sub_agents_from_tools(
        self,
        mock_register_builtins,
        mock_get_agent_definitions,
        source,
    ):
        """Sub-agents are on when the saved tools include the task tool set."""
        from openhands.sdk.subagent.schema import AgentDefinition

        if source == 'tools':
            agent_settings = OpenHandsAgentSettings(
                llm={'model': 'gpt-4', 'api_key': 'test-key'},
                tools=[Tool(name='terminal'), Tool(name='task_tool_set')],
            )
        else:
            # Saved before SDK 1.51, when sub-agents were a separate switch.
            agent_settings = _load_persisted_agent_settings(
                {
                    'schema_version': 6,
                    'agent_kind': 'openhands',
                    'llm': {'model': 'gpt-4', 'api_key': 'test-key'},
                    'enable_sub_agents': True,
                }
            )

        agent_definition = AgentDefinition(
            name='general-purpose',
            description='General-purpose subagent',
            tools=['terminal'],
        )
        mock_get_agent_definitions.return_value = [agent_definition]

        self.mock_user.agent_settings = agent_settings
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        mock_register_builtins.assert_called_once_with(enable_browser=True)
        mock_get_agent_definitions.assert_called_once_with()
        assert result.agent.tools == agent_settings.create_agent().tools
        assert (
            result.agent.include_default_tools
            == agent_settings.create_agent().include_default_tools
        )
        assert result.agent_definitions == [agent_definition]

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_registered_agent_definitions'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.register_builtins_agents'
    )
    @pytest.mark.asyncio
    async def test_build_request_leaves_sub_agents_off_by_default(
        self, mock_register_builtins, mock_get_agent_definitions
    ):
        """Built-in sub-agents are registered but not forwarded by default."""
        agent_settings = OpenHandsAgentSettings(
            llm={'model': 'gpt-4', 'api_key': 'test-key'}
        )
        self.mock_user.agent_settings = agent_settings
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            remote_workspace=None,
        )

        mock_register_builtins.assert_called_once_with(enable_browser=True)
        mock_get_agent_definitions.assert_not_called()
        assert 'task_tool_set' not in {tool.name for tool in result.agent.tools}
        assert result.agent_definitions == []

    @pytest.mark.asyncio
    async def test_build_start_conversation_request_with_api_secrets(self):
        """Test _build_start_conversation_request_for_user with API-provided secrets."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        # Existing secrets from git providers
        existing_secrets = {
            'GITHUB_TOKEN': StaticSecret(value=SecretStr('github_tok')),
            'EXISTING_SECRET': StaticSecret(value=SecretStr('existing_value')),
        }
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_mcp_config = {'default': {'url': 'test'}}
        test_conversation_id = uuid4()

        self.service._setup_secrets_for_git_providers = AsyncMock(
            return_value=existing_secrets
        )
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(real_llm, mock_mcp_config)
        )

        # API-provided secrets - should be merged with existing secrets
        api_secrets = {
            'MY_API_KEY': SecretStr('my_api_key_value'),
            'ANOTHER_SECRET': SecretStr('another_value'),
        }

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=test_conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=ProviderType.GITHUB,
            working_dir='/test/dir',
            agent_type=AgentType.DEFAULT,
            llm_model='gpt-4',
            remote_workspace=None,
            selected_repository='test/repo',
            api_secrets=api_secrets,
        )

        assert isinstance(result, StartConversationRequest)
        # All secrets should be present (existing + API-provided)
        secrets = result.secrets
        assert 'GITHUB_TOKEN' in secrets
        assert 'EXISTING_SECRET' in secrets
        assert 'MY_API_KEY' in secrets
        assert 'ANOTHER_SECRET' in secrets

        # API-provided secrets should be StaticSecret instances
        assert isinstance(secrets['MY_API_KEY'], StaticSecret)
        assert secrets['MY_API_KEY'].value.get_secret_value() == 'my_api_key_value'
        assert secrets['ANOTHER_SECRET'].value.get_secret_value() == 'another_value'

    @pytest.mark.asyncio
    async def test_build_start_conversation_request_api_secrets_override_existing(self):
        """Test that API-provided secrets override existing secrets with the same name."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        # Existing secrets
        existing_secrets = {
            'SHARED_SECRET': StaticSecret(value=SecretStr('original_value')),
        }
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_mcp_config = None
        test_conversation_id = uuid4()

        self.service._setup_secrets_for_git_providers = AsyncMock(
            return_value=existing_secrets
        )
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(real_llm, mock_mcp_config)
        )

        # API-provided secret with same name should override
        api_secrets = {
            'SHARED_SECRET': SecretStr('overridden_value'),
        }

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=test_conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            agent_type=AgentType.DEFAULT,
            llm_model='gpt-4',
            remote_workspace=None,
            selected_repository=None,
            api_secrets=api_secrets,
        )

        # API-provided secret should override the existing one
        secrets = result.secrets
        assert secrets['SHARED_SECRET'].value.get_secret_value() == 'overridden_value'

    @pytest.mark.asyncio
    async def test_build_start_conversation_request_no_api_secrets(self):
        """Test _build_start_conversation_request_for_user without API-provided secrets."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        existing_secrets = {
            'GITHUB_TOKEN': StaticSecret(value=SecretStr('tok')),
        }
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        mock_mcp_config = None
        test_conversation_id = uuid4()

        self.service._setup_secrets_for_git_providers = AsyncMock(
            return_value=existing_secrets
        )
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(real_llm, mock_mcp_config)
        )

        # No API secrets provided (None)
        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=test_conversation_id,
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/test/dir',
            agent_type=AgentType.DEFAULT,
            llm_model='gpt-4',
            remote_workspace=None,
            selected_repository=None,
            api_secrets=None,
        )

        # Only existing secrets should be present
        secrets = result.secrets
        assert secrets == existing_secrets

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_found(self):
        """Test _find_running_sandbox_for_user when a running sandbox is found."""
        # Arrange
        user_id = 'test_user_123'
        self.mock_user_context.get_user_id.return_value = user_id
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.ADD_TO_ANY

        # Create mock sandboxes
        running_sandbox = Mock(spec=SandboxInfo)
        running_sandbox.credential_org_id = None
        running_sandbox.started_by = SandboxStartedBy.APP_CONVERSATION
        running_sandbox.id = 'sandbox_1'
        running_sandbox.sandbox_spec_id = 'spec'
        running_sandbox.status = SandboxStatus.RUNNING
        running_sandbox.created_by_user_id = user_id
        running_sandbox.agent_profile_id = None
        running_sandbox.sandbox_permission_level = None
        running_sandbox.created_at = datetime(2026, 10, 1)

        other_user_sandbox = Mock(spec=SandboxInfo)
        other_user_sandbox.id = 'sandbox_2'
        other_user_sandbox.status = SandboxStatus.RUNNING
        other_user_sandbox.created_by_user_id = 'other_user'

        paused_sandbox = Mock(spec=SandboxInfo)
        paused_sandbox.id = 'sandbox_3'
        paused_sandbox.status = SandboxStatus.PAUSED
        paused_sandbox.created_by_user_id = user_id

        # Mock sandbox service search
        mock_page = Mock(spec=SandboxPage)
        mock_page.items = [other_user_sandbox, running_sandbox, paused_sandbox]
        mock_page.next_page_id = None
        self.mock_sandbox_service.search_sandboxes = AsyncMock(return_value=mock_page)

        # Act
        result = await self.service._find_running_sandbox_for_user()

        # Assert
        assert result == running_sandbox
        self.mock_user_context.get_user_id.assert_called_once()
        self.mock_sandbox_service.search_sandboxes.assert_called_once_with(
            page_id=None, limit=100
        )

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_not_found(self):
        """Test _find_running_sandbox_for_user when no running sandbox is found."""
        # Arrange
        user_id = 'test_user_123'
        self.mock_user_context.get_user_id.return_value = user_id
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.ADD_TO_ANY

        # Create mock sandboxes (none running for this user)
        other_user_sandbox = Mock(spec=SandboxInfo)
        other_user_sandbox.id = 'sandbox_1'
        other_user_sandbox.status = SandboxStatus.RUNNING
        other_user_sandbox.created_by_user_id = 'other_user'

        paused_sandbox = Mock(spec=SandboxInfo)
        paused_sandbox.id = 'sandbox_2'
        paused_sandbox.status = SandboxStatus.PAUSED
        paused_sandbox.created_by_user_id = user_id

        # Mock sandbox service search
        mock_page = Mock(spec=SandboxPage)
        mock_page.items = [other_user_sandbox, paused_sandbox]
        mock_page.next_page_id = None
        self.mock_sandbox_service.search_sandboxes = AsyncMock(return_value=mock_page)

        # Act
        result = await self.service._find_running_sandbox_for_user()

        # Assert
        assert result is None
        self.mock_user_context.get_user_id.assert_called_once()
        self.mock_sandbox_service.search_sandboxes.assert_called_once_with(
            page_id=None, limit=100
        )

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_exception_handling(self):
        """Test _find_running_sandbox_for_user handles exceptions gracefully."""
        # Arrange
        self.mock_user_context.get_user_id.side_effect = Exception('User context error')

        # Act
        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service._logger'
        ) as mock_logger:
            result = await self.service._find_running_sandbox_for_user()

        # Assert
        assert result is None
        mock_logger.warning.assert_called_once()
        assert (
            'Error finding running sandbox for user'
            in mock_logger.warning.call_args[0][0]
        )

    @staticmethod
    def _running_sandbox(
        sandbox_id: str,
        sandbox_spec_id: str,
        created_at: datetime,
        started_by: SandboxStartedBy | None = None,
        sandbox_image: str | None = None,
        agent_profile_id: str | None = None,
        sandbox_permission_level: str | None = None,
    ) -> SandboxInfo:
        return SandboxInfo(
            id=sandbox_id,
            created_by_user_id='test_user_123',
            started_by=started_by,
            agent_profile_id=agent_profile_id,
            sandbox_permission_level=sandbox_permission_level,
            sandbox_spec_id=sandbox_spec_id,
            sandbox_image=sandbox_image,
            status=SandboxStatus.RUNNING,
            session_api_key=None,
            created_at=created_at,
        )

    def _search_returns(self, *sandboxes: SandboxInfo) -> None:
        """Have the sandbox service list exactly these sandboxes for the user."""
        self.mock_user_context.get_user_id.return_value = 'test_user_123'
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.ADD_TO_ANY
        page = Mock(spec=SandboxPage)
        page.items = list(sandboxes)
        page.next_page_id = None
        self.mock_sandbox_service.search_sandboxes = AsyncMock(return_value=page)

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_skips_sandbox_started_through_api(
        self,
    ):
        """A sandbox started through the sandbox API belongs to the client that
        started it (an automation run, the SDK) and may be deleted at any time,
        so a new conversation is never grouped into it."""
        image = 'ghcr.io/openhands/agent-server:1.57.0-python'
        api_sandbox = self._running_sandbox(
            'run', image, datetime(2026, 10, 1), SandboxStartedBy.SANDBOX_API
        )
        conversation_sandbox = self._running_sandbox(
            'chat', image, datetime(2026, 10, 2), SandboxStartedBy.APP_CONVERSATION
        )
        self._search_returns(api_sandbox, conversation_sandbox)

        result = await self.service._find_running_sandbox_for_user()

        assert result is conversation_sandbox

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_finds_none_among_api_sandboxes(
        self,
    ):
        """When the only running sandbox was started through the sandbox API,
        such as an automation run's own sandbox, the conversation gets a
        sandbox of its own."""
        api_sandbox = self._running_sandbox(
            'run',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 1),
            SandboxStartedBy.SANDBOX_API,
        )
        self._search_returns(api_sandbox)

        result = await self.service._find_running_sandbox_for_user()

        assert result is None

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_keeps_sandbox_of_unknown_origin(
        self,
    ):
        """A sandbox that predates ``started_by`` is grouped into as before."""
        legacy_sandbox = self._running_sandbox(
            'legacy',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 1),
        )
        self._search_returns(legacy_sandbox)

        result = await self.service._find_running_sandbox_for_user()

        assert result is legacy_sandbox

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_finds_none_for_a_no_grouping_profile(
        self,
    ):
        """A launch whose Agent Profile opts out of grouping gets a sandbox of
        its own, even where the deployment default groups conversations."""
        conversation_sandbox = self._running_sandbox(
            'chat',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 1),
            SandboxStartedBy.APP_CONVERSATION,
            agent_profile_id='profile-1',
        )
        self._search_returns(conversation_sandbox)
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.ADD_TO_ANY

        result = await self.service._find_running_sandbox_for_user(
            AgentProfileSandboxSpec(
                spec_id=None,
                grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
                profile_id='profile-1',
            )
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_joins_only_a_sandbox_started_with_the_same_profile(
        self,
    ):
        # Arrange: the newest sandbox was started with another profile.
        image = 'ghcr.io/openhands/agent-server:1.57.0-python'
        same_profile = self._running_sandbox(
            'same',
            image,
            datetime(2026, 10, 1),
            SandboxStartedBy.APP_CONVERSATION,
            agent_profile_id='profile-1',
        )
        other_profile = self._running_sandbox(
            'other',
            image,
            datetime(2026, 10, 2),
            SandboxStartedBy.APP_CONVERSATION,
            agent_profile_id='profile-2',
        )
        self._search_returns(same_profile, other_profile)

        # Act
        result = await self.service._find_running_sandbox_for_user(
            AgentProfileSandboxSpec(
                spec_id=None,
                grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
                profile_id='profile-1',
            )
        )

        # Assert
        assert result is same_profile

    @pytest.mark.asyncio
    async def test_find_running_sandbox_for_user_skips_a_sandbox_with_no_recorded_profile(
        self,
    ):
        # Arrange: a sandbox that predates the record, or was started without
        # a profile.
        unrecorded = self._running_sandbox(
            'unrecorded',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 1),
            SandboxStartedBy.APP_CONVERSATION,
        )
        self._search_returns(unrecorded)

        # Act
        result = await self.service._find_running_sandbox_for_user(
            AgentProfileSandboxSpec(
                spec_id=None,
                grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
                profile_id='profile-1',
            )
        )

        # Assert
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'sandbox_level, launch_level, joins',
        [
            pytest.param('read_only', 'read_only', True, id='same level'),
            pytest.param('read_only', None, False, id='launch wants full access'),
            pytest.param(None, 'read_only', False, id='sandbox has full access'),
            pytest.param(None, None, True, id='both full access by default'),
            pytest.param(None, 'full_access', True, id='full access spelled out'),
        ],
    )
    async def test_find_running_sandbox_for_user_joins_only_a_sandbox_of_the_same_level(
        self, sandbox_level, launch_level, joins
    ):
        sandbox = self._running_sandbox(
            'sbx',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 1),
            SandboxStartedBy.APP_CONVERSATION,
            agent_profile_id='profile-1',
            sandbox_permission_level=sandbox_level,
        )
        self._search_returns(sandbox)

        result = await self.service._find_running_sandbox_for_user(
            AgentProfileSandboxSpec(
                spec_id=None,
                grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
                profile_id='profile-1',
                permission_level=launch_level,
            )
        )

        assert (result is sandbox) is joins

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_records_a_new_sandbox_as_conversation_started(
        self,
    ):
        """A sandbox the service starts for a conversation is recorded as such,
        so later conversations may be grouped into it."""
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=None)
        self.mock_sandbox_service.start_sandbox = AsyncMock(return_value=running)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )

        async for _ in self.service._wait_for_sandbox_start(task):
            pass

        self.mock_sandbox_service.start_sandbox.assert_awaited_once_with(
            sandbox_spec_id=None,
            sandbox_id=None,
            started_by=SandboxStartedBy.APP_CONVERSATION,
            profile_sandbox=None,
        )

    async def test_wait_for_sandbox_start_gives_a_new_sandbox_the_profile_image(
        self,
    ):
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        # The profile's spec still resolves.
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            return_value=Mock(spec=SandboxSpecInfo)
        )
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=None)
        self.mock_sandbox_service.start_sandbox = AsyncMock(return_value=running)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )

        async for _ in self.service._wait_for_sandbox_start(
            task, profile_sandbox=AgentProfileSandboxSpec(spec_id='image:profile')
        ):
            pass

        assert self.mock_sandbox_service.start_sandbox.await_args.kwargs[
            'profile_sandbox'
        ] == AgentProfileSandboxSpec(spec_id='image:profile')

    async def test_wait_for_sandbox_start_keeps_a_reused_sandbox_image(self):
        """A running sandbox picked by grouping keeps its image: the profile's
        image applies to new sandboxes only."""
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        # The profile's spec still resolves.
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            return_value=Mock(spec=SandboxSpecInfo)
        )
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=running)
        self.mock_sandbox_service.start_sandbox = AsyncMock()
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )

        async for _ in self.service._wait_for_sandbox_start(
            task, profile_sandbox=AgentProfileSandboxSpec(spec_id='image:profile')
        ):
            pass

        self.mock_sandbox_service.start_sandbox.assert_not_called()
        assert task.sandbox_id == running.id

    @pytest.mark.parametrize('from_warm_pool', [True, False])
    async def test_wait_for_sandbox_start_reports_whether_a_new_sandbox_was_warm(
        self, from_warm_pool
    ):
        """The task says whether its new sandbox came from the warm pool as soon
        as it starts waiting for the sandbox."""
        # Arrange
        started = self._sandbox(SandboxStatus.STARTING, None).model_copy(
            update={'from_warm_pool': from_warm_pool}
        )
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=None)
        self.mock_sandbox_service.start_sandbox = AsyncMock(return_value=started)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=self._sandbox(SandboxStatus.RUNNING, 'session-key')
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )

        # Act
        reported = [
            (update.status, update.sandbox_from_warm_pool)
            async for update in self.service._wait_for_sandbox_start(task)
        ]

        # Assert
        assert reported == [
            (AppConversationStartTaskStatus.WAITING_FOR_SANDBOX, from_warm_pool)
        ]

    @pytest.mark.parametrize(
        ('strategy', 'joins_a_sandbox', 'reported'),
        [
            (SandboxGroupingStrategy.GROUP_BY_NEWEST, False, True),
            (SandboxGroupingStrategy.GROUP_BY_NEWEST, True, False),
            (SandboxGroupingStrategy.NO_GROUPING, False, None),
        ],
        ids=['no-sandbox-to-share', 'joined-a-sandbox', 'new-sandbox-profile'],
    )
    async def test_wait_for_sandbox_start_reports_whether_sharing_fell_back_to_a_new_sandbox(
        self, strategy, joins_a_sandbox, reported
    ):
        # Arrange
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        self.service._find_running_sandbox_for_user = AsyncMock(
            return_value=running if joins_a_sandbox else None
        )
        self.mock_sandbox_service.start_sandbox = AsyncMock(return_value=running)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )
        profile_sandbox = AgentProfileSandboxSpec(
            spec_id=None, grouping_strategy=strategy, profile_id='profile-1'
        )

        # Act
        updates = [
            update.sandbox_reuse_fallback
            async for update in self.service._wait_for_sandbox_start(
                task, profile_sandbox=profile_sandbox
            )
        ]

        # Assert: known from the first update, when the UI starts showing it.
        assert updates[0] is reported

    async def test_wait_for_sandbox_start_does_not_report_a_reused_sandbox_as_warm(
        self,
    ):
        """Only a sandbox the task started is reported: a reused one was not
        taken from the warm pool for this conversation."""
        # Arrange
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key').model_copy(
            update={'from_warm_pool': True}
        )
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=running)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(),
        )

        # Act
        async for _ in self.service._wait_for_sandbox_start(task):
            pass

        # Assert
        assert task.sandbox_from_warm_pool is None

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_starts_a_new_sandbox_on_the_requested_spec(
        self, monkeypatch
    ):
        monkeypatch.setenv('ENABLE_SANDBOX_SELECTOR', 'true')
        running = self._sandbox(SandboxStatus.RUNNING, 'session-key')
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            return_value=Mock(spec=SandboxSpecInfo)
        )
        self.service._find_running_sandbox_for_user = AsyncMock(return_value=running)
        self.mock_sandbox_service.start_sandbox = AsyncMock(return_value=running)
        self.mock_sandbox_service.wait_for_sandbox_running = AsyncMock(
            return_value=running
        )
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(sandbox_spec_id='large'),
        )

        async for _ in self.service._wait_for_sandbox_start(task):
            pass

        self.mock_sandbox_spec_service.get_sandbox_spec.assert_awaited_once_with(
            'large'
        )
        self.service._find_running_sandbox_for_user.assert_not_awaited()
        self.mock_sandbox_service.start_sandbox.assert_awaited_once_with(
            sandbox_spec_id='large',
            sandbox_id=None,
            started_by=SandboxStartedBy.APP_CONVERSATION,
            profile_sandbox=None,
        )

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_rejects_a_spec_the_user_cannot_use(
        self, monkeypatch
    ):
        monkeypatch.setenv('ENABLE_SANDBOX_SELECTOR', 'true')
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(return_value=None)
        self.mock_sandbox_service.start_sandbox = AsyncMock()
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(sandbox_spec_id='private'),
        )

        with pytest.raises(SandboxError, match="'private' is not available") as exc:
            async for _ in self.service._wait_for_sandbox_start(task):
                pass

        assert exc.value.status_code == 422
        assert exc.value.detail['code'] == 'sandbox_spec_unavailable'
        self.mock_sandbox_service.start_sandbox.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_wait_for_sandbox_start_rejects_a_spec_choice_when_the_selector_is_off(
        self, monkeypatch
    ):
        monkeypatch.delenv('ENABLE_SANDBOX_SELECTOR', raising=False)
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock()
        task = AppConversationStartTask(
            created_by_user_id='test_user_123',
            request=AppConversationStartRequest(sandbox_spec_id='large'),
        )

        with pytest.raises(SandboxError, match='not enabled'):
            async for _ in self.service._wait_for_sandbox_start(task):
                pass

        self.mock_sandbox_spec_service.get_sandbox_spec.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_never_reuses_a_sandbox_on_an_inaccessible_spec(
        self,
    ):
        revoked = self._running_sandbox('revoked', 'private', datetime(2026, 10, 2))
        allowed = self._running_sandbox('allowed', 'public', datetime(2026, 10, 1))
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            return_value=Mock(spec=SandboxSpecInfo)
        )
        self.mock_sandbox_spec_service.is_sandbox_spec_accessible = AsyncMock(
            side_effect=lambda spec_id: spec_id != 'private'
        )

        newest = await self.service._select_newest_usable_sandbox([revoked, allowed])
        only_revoked = await self.service._select_newest_usable_sandbox([revoked])

        assert newest is allowed
        assert only_revoked is None

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_prefers_advertised_image(self):
        """After an agent-server image bump, a new conversation goes to a
        sandbox on the current image even when a sandbox on the old image is
        newer."""
        old_image = 'ghcr.io/openhands/agent-server:1.50.1-python'
        current_image = 'ghcr.io/openhands/agent-server:1.57.0-python'
        old_sandbox = self._running_sandbox('old', old_image, datetime(2026, 10, 2))
        current_sandbox = self._running_sandbox(
            'current', current_image, datetime(2026, 10, 1)
        )
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            side_effect=lambda spec_id: (
                Mock(spec=SandboxSpecInfo) if spec_id == current_image else None
            )
        )

        result = await self.service._select_newest_usable_sandbox(
            [old_sandbox, current_sandbox]
        )

        assert result is current_sandbox

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_compares_images_for_config_name_specs(
        self,
    ):
        """A config name survives an image bump, so a sandbox on the old image
        resolves to the same spec; its own image must decide whether it is
        current."""
        old_image = 'ghcr.io/openhands/agent-server:1.50.1-python'
        current_image = 'ghcr.io/openhands/agent-server:1.57.0-python'
        old_sandbox = self._running_sandbox(
            'old', 'v1_current', datetime(2026, 10, 2), sandbox_image=old_image
        )
        current_sandbox = self._running_sandbox(
            'current', 'v1_current', datetime(2026, 10, 1), sandbox_image=current_image
        )
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            return_value=RemoteSandboxSpecInfo(
                id='v1_current',
                image=current_image,
                warm_runtime_config_name='v1_current',
                command=[],
                initial_env={},
                working_dir='/workspace',
            )
        )

        result = await self.service._select_newest_usable_sandbox(
            [old_sandbox, current_sandbox]
        )

        assert result is current_sandbox

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_keeps_old_image_when_none_current(
        self,
    ):
        """With no sandbox on the current image, the old ones stay eligible so
        the conversation is not forced into a new sandbox. It joins the newest."""
        old_image = 'ghcr.io/openhands/agent-server:1.50.1-python'
        first = self._running_sandbox('first', old_image, datetime(2026, 10, 1))
        second = self._running_sandbox('second', old_image, datetime(2026, 10, 2))
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(return_value=None)

        result = await self.service._select_newest_usable_sandbox([first, second])

        assert result is second

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_keeps_all_when_spec_lookup_fails(
        self,
    ):
        """A failing spec lookup must not stop the conversation from landing in
        an existing sandbox."""
        old_sandbox = self._running_sandbox(
            'old', 'ghcr.io/openhands/agent-server:1.50.1-python', datetime(2026, 10, 1)
        )
        current_sandbox = self._running_sandbox(
            'current',
            'ghcr.io/openhands/agent-server:1.57.0-python',
            datetime(2026, 10, 2),
        )
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            side_effect=RuntimeError('runtime-api unavailable')
        )

        result = await self.service._select_newest_usable_sandbox(
            [old_sandbox, current_sandbox]
        )

        assert result is current_sandbox

    @pytest.mark.asyncio
    async def test_select_newest_usable_sandbox_does_not_readmit_full_sandbox(self):
        """Preferring the current image never overrides the per-sandbox
        conversation cap."""
        old_image = 'ghcr.io/openhands/agent-server:1.50.1-python'
        current_image = 'ghcr.io/openhands/agent-server:1.57.0-python'
        old_sandbox = self._running_sandbox('old', old_image, datetime(2026, 10, 1))
        full_sandbox = self._running_sandbox(
            'full', current_image, datetime(2026, 10, 2)
        )
        self.mock_app_conversation_info_service.count_app_conversation_info = AsyncMock(
            side_effect=lambda sandbox_id__eq: (
                self.service.max_num_conversations_per_sandbox
                if sandbox_id__eq == 'full'
                else 0
            )
        )
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(
            side_effect=lambda spec_id: (
                Mock(spec=SandboxSpecInfo) if spec_id == current_image else None
            )
        )

        result = await self.service._select_newest_usable_sandbox(
            [old_sandbox, full_sandbox]
        )

        assert result is old_sandbox

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_prefers_profile_setting(self):
        """The launched Agent Profile's option wins over the deployment default."""
        self.service.sandbox_grouping_strategy = None
        profile_sandbox = AgentProfileSandboxSpec(
            spec_id=None,
            grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
            profile_id='profile-1',
        )

        result = await self.service._get_sandbox_grouping_strategy(profile_sandbox)

        assert result == SandboxGroupingStrategy.GROUP_BY_NEWEST

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_starts_new_for_a_profile_that_has_not_chosen(
        self,
    ):
        # Arrange: the deployment shares sandboxes by default.
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.GROUP_BY_NEWEST
        profile_sandbox = AgentProfileSandboxSpec(spec_id=None, profile_id='profile-1')

        # Act
        result = await self.service._get_sandbox_grouping_strategy(profile_sandbox)

        # Assert
        assert result == SandboxGroupingStrategy.NO_GROUPING

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_reads_a_retired_strategy_as_the_sharing_option(
        self,
    ):
        # Arrange: a deployment still configured with an earlier strategy.
        self.service.sandbox_grouping_strategy = (
            SandboxGroupingStrategy.FEWEST_CONVERSATIONS
        )

        # Act
        result = await self.service._get_sandbox_grouping_strategy()

        # Assert
        assert result == SandboxGroupingStrategy.GROUP_BY_NEWEST

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_falls_back_to_deployment_default(
        self,
    ):
        """No user/org setting: the deployment-configured default is used."""
        self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.GROUP_BY_NEWEST
        self.mock_user_context.get_user_info = AsyncMock(
            return_value=_TestUserInfo(sandbox_grouping_strategy=None)
        )

        result = await self.service._get_sandbox_grouping_strategy()

        assert result == SandboxGroupingStrategy.GROUP_BY_NEWEST

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_falls_back_to_no_grouping(self):
        """Neither a user/org setting nor a deployment default: NO_GROUPING."""
        self.service.sandbox_grouping_strategy = None
        self.mock_user_context.get_user_info = AsyncMock(
            return_value=_TestUserInfo(sandbox_grouping_strategy=None)
        )

        result = await self.service._get_sandbox_grouping_strategy()

        assert result == SandboxGroupingStrategy.NO_GROUPING

    @pytest.mark.asyncio
    async def test_get_sandbox_grouping_strategy_ignores_the_saved_user_setting(self):
        """A strategy saved in Application settings no longer places
        conversations: it moved to Agent Profiles."""
        self.service.sandbox_grouping_strategy = None
        self.mock_user_context.get_user_info = AsyncMock(
            return_value=_TestUserInfo(
                sandbox_grouping_strategy=SandboxGroupingStrategy.ADD_TO_ANY
            )
        )

        result = await self.service._get_sandbox_grouping_strategy(
            AgentProfileSandboxSpec(spec_id=None)
        )

        assert result == SandboxGroupingStrategy.NO_GROUPING

    async def test_export_conversation_success(self):
        """Test successful download of conversation trajectory."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.title = 'Test Conversation'
        mock_conversation_info.created_at = datetime(2024, 1, 1, 12, 0, 0)
        mock_conversation_info.updated_at = datetime(2024, 1, 1, 13, 0, 0)
        mock_conversation_info.selected_repository = 'test/repo'
        mock_conversation_info.git_provider = 'github'
        mock_conversation_info.selected_branch = 'main'
        mock_conversation_info.model_dump_json = Mock(
            return_value='{"id": "test", "title": "Test Conversation"}'
        )

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        mock_event1 = Mock(spec=Event)
        mock_event1.id = uuid4()
        mock_event1.model_dump = Mock(
            return_value={'id': str(mock_event1.id), 'type': 'action'}
        )

        mock_event2 = Mock(spec=Event)
        mock_event2.id = uuid4()
        mock_event2.model_dump = Mock(
            return_value={'id': str(mock_event2.id), 'type': 'observation'}
        )

        self.service.export_max_events = 10000
        self.mock_event_service.count_events = AsyncMock(return_value=2)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([mock_event1, mock_event2])
        )
        self.mock_event_service.search_events = AsyncMock()

        result = await self.service.export_conversation(conversation_id)

        assert result is not None
        assert isinstance(result, bytes)

        with zipfile.ZipFile(io.BytesIO(result), 'r') as zipf:
            file_list = zipf.namelist()

            assert 'meta.json' in file_list
            assert any(
                f.startswith('event_') and f.endswith('.json') for f in file_list
            )

            with zipf.open('meta.json') as meta_file:
                meta_content = meta_file.read().decode('utf-8')
                assert '"id": "test"' in meta_content
                assert '"title": "Test Conversation"' in meta_content

            event_files = [f for f in file_list if f.startswith('event_')]
            assert len(event_files) == 2

            with zipf.open(event_files[0]) as event_file:
                event_content = json.loads(event_file.read().decode('utf-8'))
                assert 'id' in event_content
                assert 'type' in event_content

        self.mock_app_conversation_info_service.get_app_conversation_info.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.count_events.assert_awaited_once_with(conversation_id)
        self.mock_event_service.iter_events_for_export.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.search_events.assert_not_called()
        mock_conversation_info.model_dump_json.assert_called_once_with(indent=2)

    async def test_export_conversation_writes_utf8_when_platform_default_cannot_encode(
        self,
    ):
        """Test trajectory export writes JSON as UTF-8 regardless of platform default."""
        conversation_id = uuid4()

        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.title = 'Café 🔐'
        mock_conversation_info.model_dump_json = Mock(
            return_value='{"id": "test", "title": "Café 🔐"}'
        )

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        mock_event = Mock(spec=Event)
        mock_event.id = uuid4()
        mock_event.model_dump = Mock(
            return_value={
                'id': str(mock_event.id),
                'type': 'observation',
                'message': 'résumé 🔐',
            }
        )

        self.mock_event_service.count_events = AsyncMock(return_value=1)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([mock_event])
        )

        result = await self.service.export_conversation(conversation_id)

        with zipfile.ZipFile(io.BytesIO(result), 'r') as zipf:
            with zipf.open('meta.json') as meta_file:
                meta_content = meta_file.read().decode('utf-8')
                assert '"title": "Café 🔐"' in meta_content

            event_files = [
                name for name in zipf.namelist() if name.startswith('event_')
            ]
            assert len(event_files) == 1
            with zipf.open(event_files[0]) as event_file:
                event_content = json.loads(event_file.read().decode('utf-8'))
                assert event_content['message'] == 'résumé 🔐'

    @pytest.mark.asyncio
    async def test_export_conversation_conversation_not_found(self):
        """Test download when conversation is not found."""
        conversation_id = uuid4()
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=None
        )
        self.mock_event_service.count_events = AsyncMock()
        self.mock_event_service.iter_events_for_export = Mock()

        with pytest.raises(
            ValueError, match=f'Conversation not found: {conversation_id}'
        ):
            await self.service.export_conversation(conversation_id)

        self.mock_app_conversation_info_service.get_app_conversation_info.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.count_events.assert_not_called()
        self.mock_event_service.iter_events_for_export.assert_not_called()

    @pytest.mark.asyncio
    async def test_export_conversation_empty_events(self):
        """Test download with conversation that has no events."""
        conversation_id = uuid4()

        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.title = 'Empty Conversation'
        mock_conversation_info.model_dump_json = Mock(
            return_value='{"id": "test", "title": "Empty Conversation"}'
        )

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        self.service.export_max_events = 10000
        self.mock_event_service.count_events = AsyncMock(return_value=0)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([])
        )

        result = await self.service.export_conversation(conversation_id)

        assert result is not None
        assert isinstance(result, bytes)

        with zipfile.ZipFile(io.BytesIO(result), 'r') as zipf:
            file_list = zipf.namelist()

            assert 'meta.json' in file_list
            assert len([f for f in file_list if f.startswith('event_')]) == 0

        self.mock_app_conversation_info_service.get_app_conversation_info.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.count_events.assert_awaited_once_with(conversation_id)
        self.mock_event_service.iter_events_for_export.assert_called_once_with(
            conversation_id
        )

    @pytest.mark.asyncio
    async def test_export_conversation_calls_iterator_with_conversation_id(
        self,
    ):
        """Test that export_conversation calls the export iterator with conversation_id."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        self.mock_event_service.count_events = AsyncMock(return_value=0)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([])
        )
        self.mock_event_service.search_events = AsyncMock()

        await self.service.export_conversation(conversation_id)

        self.mock_event_service.iter_events_for_export.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.search_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_export_conversation_large_iterator(self):
        """Test download with many events from one export iterator pass."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.title = 'Large Conversation'
        mock_conversation_info.model_dump_json = Mock(
            return_value='{"id": "test", "title": "Large Conversation"}'
        )

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        total_events = 12
        all_events = []

        for i in range(total_events):
            mock_event = Mock(spec=Event)
            mock_event.id = uuid4()
            mock_event.model_dump = Mock(
                return_value={
                    'id': str(mock_event.id),
                    'type': f'event_{i}',
                }
            )
            all_events.append(mock_event)

        self.mock_event_service.count_events = AsyncMock(return_value=total_events)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter(all_events)
        )
        self.mock_event_service.search_events = AsyncMock()

        result = await self.service.export_conversation(conversation_id)

        assert result is not None
        assert isinstance(result, bytes)

        with zipfile.ZipFile(io.BytesIO(result), 'r') as zipf:
            file_list = zipf.namelist()

            assert 'meta.json' in file_list
            event_files = [f for f in file_list if f.startswith('event_')]
            assert len(event_files) == total_events

        self.mock_event_service.iter_events_for_export.assert_called_once_with(
            conversation_id
        )
        self.mock_event_service.search_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_conversation_export_streams_with_lock(self):
        """Test streaming export acquires and releases the conversation export lock."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        mock_event = Mock(spec=Event)
        mock_event.id = uuid4()
        mock_event.model_dump = Mock(return_value={'id': str(mock_event.id)})

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )
        self.mock_event_service.count_events = AsyncMock(return_value=1)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([mock_event])
        )

        fake_lock = _FakeExportLock()
        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.try_acquire_redis_lock',
            new=AsyncMock(return_value=fake_lock),
        ) as mock_acquire_lock:
            stream = await self.service.open_conversation_export(conversation_id)
            result = b''.join([chunk async for chunk in stream])

        assert result
        assert fake_lock.released is True
        mock_acquire_lock.assert_awaited_once_with(
            f'app_conversation_export:{conversation_id.hex}',
            self.service.export_lock_ttl_seconds,
        )

    @pytest.mark.asyncio
    async def test_open_conversation_export_rejects_duplicate_export(self):
        """Test streaming export rejects duplicate export attempts."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.try_acquire_redis_lock',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(ConversationExportAlreadyRunning):
                await self.service.open_conversation_export(conversation_id)

        self.mock_event_service.count_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_conversation_export_fails_closed_when_lock_unavailable(self):
        """Test streaming export fails closed when Redis lock cannot be checked."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        self.service.export_lock_required = True
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.try_acquire_redis_lock',
            new=AsyncMock(side_effect=RedisLockUnavailable()),
        ):
            with pytest.raises(ConversationExportLockUnavailable):
                await self.service.open_conversation_export(conversation_id)

        self.mock_event_service.count_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_open_conversation_export_proceeds_when_lock_not_required(self):
        """Test non-SaaS export proceeds without Redis when locking is best effort."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        mock_event = Mock(spec=Event)
        mock_event.id = uuid4()
        mock_event.model_dump = Mock(return_value={'id': str(mock_event.id)})

        self.service.export_lock_required = False
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )
        self.service.export_max_events = 10000
        self.mock_event_service.count_events = AsyncMock(return_value=1)
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter([mock_event])
        )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.try_acquire_redis_lock',
            new=AsyncMock(side_effect=RedisLockUnavailable()),
        ):
            stream = await self.service.open_conversation_export(conversation_id)
            result = b''.join([chunk async for chunk in stream])

        assert result
        self.mock_event_service.count_events.assert_awaited_once_with(conversation_id)

    @pytest.mark.asyncio
    async def test_export_conversation_rejects_too_many_events(self):
        """Test export rejects conversations over the configured event limit."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        self.service.export_max_events = 1
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )
        self.mock_event_service.count_events = AsyncMock(return_value=2)
        self.mock_event_service.iter_events_for_export = Mock()

        with pytest.raises(ConversationExportTooLarge):
            await self.service.export_conversation(conversation_id)

        self.mock_event_service.iter_events_for_export.assert_not_called()

    @pytest.mark.asyncio
    async def test_export_conversation_skips_size_check_when_limit_disabled(self):
        """Test export streams every event without counting when the limit is 0."""
        conversation_id = uuid4()
        mock_conversation_info = Mock(spec=AppConversationInfo)
        mock_conversation_info.id = conversation_id
        mock_conversation_info.model_dump_json = Mock(return_value='{}')

        mock_events = []
        for _ in range(300):
            mock_event = Mock(spec=Event)
            mock_event.id = uuid4()
            mock_event.model_dump = Mock(return_value={'id': str(mock_event.id)})
            mock_events.append(mock_event)

        self.service.export_max_events = 0
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=mock_conversation_info
        )
        self.mock_event_service.count_events = AsyncMock(return_value=len(mock_events))
        self.mock_event_service.iter_events_for_export = Mock(
            return_value=_async_iter(mock_events)
        )

        result = await self.service.export_conversation(conversation_id)

        with zipfile.ZipFile(io.BytesIO(result), 'r') as zipf:
            event_files = [f for f in zipf.namelist() if f.startswith('event_')]
            assert len(event_files) == len(mock_events)
            exported_ids = [json.loads(zipf.read(f))['id'] for f in sorted(event_files)]
            assert exported_ids == [str(event.id) for event in mock_events]
        self.mock_event_service.count_events.assert_not_awaited()

    def test_injector_export_limit_disabled_by_default(self):
        """Test the injector does not cap exports unless explicitly configured."""
        injector = LiveStatusAppConversationServiceInjector()

        assert injector.export_max_events == 0

    def test_injector_rejects_negative_export_limit(self):
        """Test a negative export limit is rejected rather than treated as no cap."""
        with pytest.raises(ValidationError):
            LiveStatusAppConversationServiceInjector(export_max_events=-1)

    def test_injector_sandbox_grouping_strategy_defaults_to_none(self):
        """No deployment default is configured unless explicitly set."""
        injector = LiveStatusAppConversationServiceInjector()

        assert injector.sandbox_grouping_strategy is None

    def test_injector_sandbox_grouping_strategy_explicit_value(self):
        """The injector accepts an explicit deployment default."""
        injector = LiveStatusAppConversationServiceInjector(
            sandbox_grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST
        )

        assert injector.sandbox_grouping_strategy == (
            SandboxGroupingStrategy.GROUP_BY_NEWEST
        )

    def test_injector_sandbox_grouping_strategy_from_env(self, monkeypatch):
        """The deployment default is settable via the standard ``OH_*`` env-var
        mechanism (``from_env``), consistent with the other injector fields."""
        from openhands.agent_server.env_parser import from_env

        monkeypatch.setenv(
            'OH_APP_CONVERSATION_SANDBOX_GROUPING_STRATEGY', 'GROUP_BY_NEWEST'
        )

        injector = from_env(
            LiveStatusAppConversationServiceInjector, 'OH_APP_CONVERSATION'
        )

        assert injector.sandbox_grouping_strategy == (
            SandboxGroupingStrategy.GROUP_BY_NEWEST
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_uses_current_key_when_profile_seeding_refreshes_credentials(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        from openhands.app_server.settings.settings_router import LITE_LLM_API_URL

        current_key = 'initial-managed-key'
        rotated = False
        self.mock_user.llm_model = 'openhands/test-model'
        self.mock_user.llm_base_url = LITE_LLM_API_URL
        self.mock_user.agent_settings = self.mock_user.agent_settings
        self.mock_user.agent_settings.llm.api_key = SecretStr(current_key)
        self.mock_user.llm_profiles = LLMProfiles(
            profiles={'Default': self.mock_user.agent_settings.llm}, active='Default'
        )

        async def load_user(**kwargs):
            user = copy.deepcopy(self.mock_user)
            user.agent_settings.llm.api_key = SecretStr(current_key)
            return user

        async def refresh_key(user, llm):
            nonlocal current_key, rotated
            if llm.api_key.get_secret_value() == current_key and not rotated:
                current_key = 'refreshed-managed-key'
                rotated = True
                return llm.model_copy(update={'api_key': SecretStr(current_key)})
            return llm

        self.mock_user_context.get_user_info = AsyncMock(side_effect=load_user)
        self.service._maybe_refresh_managed_llm_key = AsyncMock(side_effect=refresh_key)
        start_request = (
            self.service._build_start_conversation_request_for_user.return_value
        )

        async def build_request(user, *args, **kwargs):
            llm = await self.service._maybe_refresh_managed_llm_key(
                user, user.agent_settings.llm
            )
            start_request.agent.llm = llm
            start_request.model_dump.return_value = {
                'agent': {'llm': {'api_key': llm.api_key.get_secret_value()}}
            }
            return start_request

        self.service._build_start_conversation_request_for_user = AsyncMock(
            side_effect=build_request
        )
        self.service._process_pending_messages = AsyncMock()
        listing = Mock(raise_for_status=Mock())
        listing.json.return_value = {'profiles': []}
        self.mock_httpx_client.get = AsyncMock(return_value=listing)

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(title='Key refresh regression')
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posts = {
            call.args[0]: call.kwargs['json']
            for call in self.mock_httpx_client.post.await_args_list
        }
        assert (
            posts['http://agent-server:8000/api/conversations']['agent']['llm'][
                'api_key'
            ]
            == current_key
        )
        assert (
            posts['http://agent-server:8000/api/profiles/Default']['llm']['api_key']
            == current_key
        )
        assert rotated

    def _use_agent_server_below_the_sdk_floor(self) -> None:
        """Run the real runtime check against an agent-server on SDK 1.50.1."""
        del self.service._ensure_profile_runtime  # the shared stub from setup

        def get(url, **_):
            response = Mock(raise_for_status=Mock())
            response.json.return_value = (
                {'sdk_version': '1.50.1', 'usable_tools': ['terminal']}
                if url.endswith('/server_info')
                else {'profiles': []}
            )
            return response

        self.mock_httpx_client.get = AsyncMock(side_effect=get)

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_in_sandbox_below_the_sdk_floor(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """An ordinary launch still starts in a sandbox whose agent-server predates
        the Agent Profile runtime, such as one created before an image bump."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self._use_agent_server_below_the_sdk_floor()
        self.service._process_pending_messages = AsyncMock()

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(conversation_id=conversation_id)
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posted = [call.args[0] for call in self.mock_httpx_client.post.await_args_list]
        assert 'http://agent-server:8000/api/conversations' in posted

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_persona_below_the_sdk_floor(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """That agent-server would drop the persona silently, so the start fails
        with the upgrade error instead of launching without it."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self._use_agent_server_below_the_sdk_floor()
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={'persona': 'Review only.'}
        )

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(conversation_id=conversation_id)
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.ERROR
        assert 'to launch an Agent Profile persona' in tasks[-1].detail
        self.mock_httpx_client.post.assert_not_awaited()

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'budget, sandbox_sdk_version',
        [(2.5, '1.59.0'), (None, '1.54.0')],
        ids=['capped', 'omitted-on-older-sandbox'],
    )
    async def test_start_app_conversation_forwards_max_budget_per_run(
        self,
        mock_conversation_info_class,
        mock_remote_workspace_class,
        budget,
        sandbox_sdk_version,
    ):
        """The cap reaches the agent-server's start request through the real
        request builder; without one the body keeps the SDK default (null) and
        an older sandbox still launches."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        real_build = (
            LiveStatusAppConversationService._build_start_conversation_request_for_user
        )

        async def build_with_real_builder(*args, **kwargs):
            # Skills and hooks need a live workspace; the budget does not.
            return await real_build(
                self.service, *args, **{**kwargs, 'remote_workspace': None}
            )

        build = AsyncMock(side_effect=build_with_real_builder)
        self.service._build_start_conversation_request_for_user = build
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('test-key')), {})
        )
        self.service._ensure_profile_runtime = AsyncMock(
            return_value=SandboxRuntime(
                browser_available=True, sdk_version=sandbox_sdk_version
            )
        )
        self.service._process_pending_messages = AsyncMock()
        request = AppConversationStartRequest(
            conversation_id=conversation_id,
            **({} if budget is None else {'max_budget_per_run': budget}),
        )

        tasks = [task async for task in self.service._start_app_conversation(request)]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        # The persisted start task carries the request, cap included.
        assert tasks[0].request.max_budget_per_run == budget
        assert build.await_args.kwargs['max_budget_per_run'] == budget
        posts = {
            call.args[0]: call.kwargs['json']
            for call in self.mock_httpx_client.post.await_args_list
        }
        body = posts['http://agent-server:8000/api/conversations']
        assert 'max_budget_per_run' in body
        assert body['max_budget_per_run'] == budget

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_forwards_the_selected_reasoning_effort(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """The Home effort override reaches the agent-server's start request
        through the real request builder, on top of the saved profile effort."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        real_build = (
            LiveStatusAppConversationService._build_start_conversation_request_for_user
        )

        async def build_with_real_builder(*args, **kwargs):
            # Skills and hooks need a live workspace; the effort does not.
            return await real_build(
                self.service, *args, **{**kwargs, 'remote_workspace': None}
            )

        self.service._build_start_conversation_request_for_user = AsyncMock(
            side_effect=build_with_real_builder
        )
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        # Keep the real LLM configuration; only MCP plumbing is stubbed out.
        self.service._add_system_mcp_servers = AsyncMock()
        self.service._merge_custom_mcp_config = Mock()
        self.service._process_pending_messages = AsyncMock()

        saved_llm = LLM(
            model='gpt-4',
            api_key=SecretStr('test-key'),
            reasoning_effort='low',
        )
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={'llm': saved_llm}
        )

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(
                    conversation_id=conversation_id,
                    agent_launch_additions={'selected_reasoning_effort': 'xhigh'},
                )
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posts = {
            call.args[0]: call.kwargs['json']
            for call in self.mock_httpx_client.post.await_args_list
        }
        body = posts['http://agent-server:8000/api/conversations']
        assert body['agent']['llm']['reasoning_effort'] == 'xhigh'
        # The saved profile is untouched, so the next launch keeps its effort.
        assert self.mock_user.agent_settings.llm.reasoning_effort == 'low'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_max_budget_below_its_sdk_floor(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """An agent-server older than openhands-sdk 1.59.0 would ignore the cap,
        so the start fails instead of running uncapped."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        # The shared runtime stub reports openhands-sdk 1.54.0.

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(
                    conversation_id=conversation_id, max_budget_per_run=1.0
                )
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.ERROR
        assert 'openhands-sdk >=1.59.0' in tasks[-1].detail
        self.service._build_start_conversation_request_for_user.assert_not_awaited()
        self.mock_httpx_client.post.assert_not_awaited()

    async def test_start_app_conversation_in_sandbox_whose_image_is_no_longer_advertised(
        self,
    ):
        """A sandbox created before an image bump has no spec once runtime-api
        advertises only the new image; the start must use the default spec."""
        old_image = 'ghcr.io/openhands/agent-server:1.50.1-python'
        current_image = 'ghcr.io/openhands/agent-server:1.55.1-python'
        conversation_id = uuid4()
        with (
            patch(
                'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
            ) as mock_remote_workspace_class,
            patch(
                'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
            ) as mock_conversation_info_class,
        ):
            self._arrange_start_app_conversation(
                conversation_id,
                mock_conversation_info_class,
                mock_remote_workspace_class,
            )
            self.mock_sandbox.sandbox_spec_id = old_image
            self.service.sandbox_grouping_strategy = SandboxGroupingStrategy.ADD_TO_ANY
            self.service._process_pending_messages = AsyncMock()
            profile_listing = Mock(raise_for_status=Mock())
            profile_listing.json.return_value = {'profiles': []}
            self.mock_httpx_client.get = AsyncMock(return_value=profile_listing)
            self.service.sandbox_spec_service = PresetSandboxSpecService(
                specs=[
                    SandboxSpecInfo(
                        id=current_image,
                        command=None,
                        working_dir='/workspace/project',
                    )
                ]
            )

            tasks = [
                task
                async for task in self.service._start_app_conversation(
                    AppConversationStartRequest(
                        title='Old sandbox', conversation_id=conversation_id
                    )
                )
            ]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        assert mock_remote_workspace_class.call_args.kwargs[
            'working_dir'
        ] == grouped_workspace_dir(
            '/workspace/project',
            SandboxGroupingStrategy.ADD_TO_ANY,
            conversation_id.hex,
        )

    def _arrange_source_conversation(
        self, tags: dict[str, str]
    ) -> tuple[AppConversationInfo, list[str | None]]:
        """Serve a conversation to start from, and record the sandbox each
        start asks for."""
        source = AppConversationInfo(
            created_by_user_id='test_user_123',
            sandbox_id='source-sandbox',
            selected_repository='owner/repo',
            selected_branch='main',
            git_provider=ProviderType.GITHUB,
            tags=tags,
        )
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=source
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        requested_sandbox_ids: list[str | None] = []

        async def wait_for_sandbox(task, profile_sandbox=None):
            requested_sandbox_ids.append(task.request.sandbox_id)
            task.sandbox_id = self.mock_sandbox.id
            yield task

        self.service._wait_for_sandbox_start = wait_for_sandbox
        return source, requested_sandbox_ids

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_in_the_same_workspace_uses_the_source_conversations_folder(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A 'same' start runs in the source's sandbox and folder with its
        repository, whatever folder the grouping strategy would pick."""
        # Arrange
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        source, requested_sandbox_ids = self._arrange_source_conversation(
            {ARCHIVE_WORKSPACE_PATH_TAG_KEY: '/workspace/project'}
        )

        # Act
        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(
                source_conversation_id=source.id,
                sandbox_workspace=SandboxWorkspace.SAME,
            )
        ):
            pass

        # Assert
        assert requested_sandbox_ids == ['source-sandbox']
        assert (
            mock_remote_workspace_class.call_args.kwargs['working_dir']
            == '/workspace/project'
        )
        saved_info = self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]
        assert saved_info.selected_repository == 'owner/repo'
        assert saved_info.selected_branch == 'main'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_in_a_new_workspace_gets_its_own_folder_without_grouping(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A 'new' start gets a folder of its own in the source's sandbox even
        when the grouping strategy shares the sandbox's base folder."""
        # Arrange
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self.mock_user.sandbox_grouping_strategy = SandboxGroupingStrategy.NO_GROUPING
        source, requested_sandbox_ids = self._arrange_source_conversation(
            {ARCHIVE_WORKSPACE_PATH_TAG_KEY: '/test/workspace'}
        )

        # Act
        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(
                conversation_id=conversation_id,
                source_conversation_id=source.id,
                sandbox_workspace=SandboxWorkspace.NEW,
            )
        ):
            pass

        # Assert
        assert requested_sandbox_ids == ['source-sandbox']
        assert (
            mock_remote_workspace_class.call_args.kwargs['working_dir']
            == f'/test/workspace/{conversation_id.hex}'
        )
        saved_info = self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]
        assert saved_info.selected_repository == 'owner/repo'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_in_the_same_workspace_fails_when_its_folder_is_not_recorded(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """Without a recorded folder the start fails instead of guessing one."""
        # Arrange
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        source, _ = self._arrange_source_conversation({})

        # Act
        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(
                    source_conversation_id=source.id,
                    sandbox_workspace=SandboxWorkspace.SAME,
                )
            )
        ]

        # Assert
        assert tasks[-1].status == AppConversationStartTaskStatus.ERROR
        assert 'workspace' in tasks[-1].detail
        self.mock_httpx_client.post.assert_not_awaited()

    async def test_new_start_rejects_an_excluded_spec_before_saving_a_task(
        self, monkeypatch
    ):
        monkeypatch.setenv('ENABLE_SANDBOX_SELECTOR', 'true')
        self.mock_sandbox_spec_service.get_sandbox_spec = AsyncMock(return_value=None)
        self.mock_sandbox_service.start_sandbox = AsyncMock()
        save_task = AsyncMock()
        self.service.app_conversation_start_task_service.save_app_conversation_start_task = save_task

        with pytest.raises(SandboxError) as exc:
            async for _ in self.service.start_app_conversation(
                AppConversationStartRequest(sandbox_spec_id='excluded')
            ):
                pytest.fail('The invalid start emitted a task')

        assert exc.value.status_code == 422
        assert exc.value.detail['code'] == 'sandbox_spec_unavailable'
        self.mock_sandbox_service.start_sandbox.assert_not_awaited()
        save_task.assert_not_awaited()

    async def test_start_from_an_unknown_source_conversation_is_rejected(self):
        """A source the caller cannot read stops the start before any sandbox."""
        # Arrange
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=None
        )

        # Act
        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(
                AppConversationStartRequest(
                    source_conversation_id=uuid4(),
                    sandbox_workspace=SandboxWorkspace.SAME,
                )
            ):
                pass

        # Assert
        assert exc_info.value.status_code == 400
        assert 'Source conversation not found' in exc_info.value.detail

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_reports_error_when_no_spec_is_available(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """With neither the sandbox's spec nor a default, the start task must
        fail with a message, not the empty detail a bare assert produced."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            side_effect=SandboxError('No sandbox specs available!')
        )

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(title='No spec')
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.ERROR
        assert tasks[-1].detail == 'No sandbox specs available!'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.is_custom_sandbox_spec',
        return_value=False,
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_reports_agent_server_error_body(
        self,
        mock_conversation_info_class,
        mock_remote_workspace_class,
        _mock_is_custom_sandbox_spec,
    ):
        """A create rejected by the agent server fails the start task with the
        response body's message, not just the HTTP status and URL."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        request = httpx.Request('POST', 'http://agent-server:8000/api/conversations')
        self.mock_httpx_client.post = AsyncMock(
            return_value=httpx.Response(
                500,
                request=request,
                json={
                    'detail': 'Internal Server Error',
                    'exception': 'Unsupported or missing $schema in plugin.json',
                    'error_id': 'abc123',
                },
            )
        )

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest(title='Broken plugin')
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.ERROR
        assert tasks[-1].detail == (
            'Unsupported or missing $schema in plugin.json (HTTP 500, error_id=abc123)'
        )

    @pytest.mark.parametrize('resume', [False, True], ids=['closed', 'resumed'])
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_asks_for_the_conversation_only_when_resumed(
        self, mock_conversation_info_class, mock_remote_workspace_class, resume
    ):
        """The start task is saved and yielded as STARTING_CONVERSATION, with
        its agent_server_url, before the agent server is asked to create the
        conversation; a caller that closes the start there asks nothing.

        Slack relies on this to take its thread's permission before a
        conversation can be created (integrations/slack/slack_view.py).
        """
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._process_pending_messages = AsyncMock()
        saved = []

        async def save(task):
            saved.append((task.status, task.agent_server_url))
            return task

        self.mock_app_conversation_start_task_service.save_app_conversation_start_task = AsyncMock(
            side_effect=save
        )

        def create_requests():
            return [
                call
                for call in self.mock_httpx_client.post.await_args_list
                if call.args and str(call.args[0]).endswith('/api/conversations')
            ]

        starts = self.service.start_app_conversation(
            AppConversationStartRequest(title='Gated create')
        )
        async for task in starts:
            if task.agent_server_url is not None:
                break
        else:  # pragma: no cover
            pytest.fail('the start never reached STARTING_CONVERSATION')

        assert task.status == AppConversationStartTaskStatus.STARTING_CONVERSATION
        assert saved[-1] == (
            AppConversationStartTaskStatus.STARTING_CONVERSATION,
            task.agent_server_url,
        )
        assert all(url is None for _, url in saved[:-1])
        assert create_requests() == []

        if resume:
            remaining = [task async for task in starts]
            assert len(create_requests()) == 1
            assert remaining[-1].status == AppConversationStartTaskStatus.READY
        else:
            await starts.aclose()
            assert create_requests() == []

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_reports_failed_repository_clone(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A selected repository that cannot be cloned fails the start task with
        a clear message instead of starting a conversation on an empty
        workspace."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        # Run the real repository setup so the failure comes from the actual
        # clone; the later setup steps are not under test.
        del self.service.run_setup_scripts
        self.service._configure_azure_devops_git_credentials = AsyncMock()
        self.service.maybe_run_setup_script = AsyncMock()
        self.service.maybe_setup_git_hooks = AsyncMock()
        self.service.maybe_inject_memory_context = AsyncMock()
        self.service.load_and_merge_all_skills = AsyncMock()
        token = 'ghp_cloneSecretValue123'
        self.mock_user.git_user_name = None
        self.mock_user.git_user_email = None
        self.mock_user_context.get_secrets = AsyncMock(return_value={})
        self.mock_user_context.get_authenticated_git_url = AsyncMock(
            return_value=f'https://x-access-token:{token}@github.com/owner/repo.git'
        )

        async def execute_command(command, cwd=None, timeout=None):
            if ' clone ' in command:
                return Mock(
                    exit_code=128,
                    stdout='',
                    stderr=f"fatal: unable to access 'https://x-access-token:{token}@github.com/'",
                )
            if command.startswith('test -d '):
                # The repository is not already cloned in this sandbox.
                return Mock(exit_code=1, stdout='', stderr='')
            return Mock(exit_code=0, stdout='', stderr='')

        workspace = mock_remote_workspace_class.return_value
        workspace.working_dir = '/test/workspace'
        workspace.execute_command = AsyncMock(side_effect=execute_command)

        statuses = []
        async for task in self.service._start_app_conversation(
            AppConversationStartRequest(
                selected_repository='owner/repo', git_provider=ProviderType.GITHUB
            )
        ):
            statuses.append(task.status)

        assert AppConversationStartTaskStatus.READY not in statuses
        assert statuses[-1] == AppConversationStartTaskStatus.ERROR
        assert task.detail == (
            "Could not clone the selected repository 'owner/repo'. Check that the "
            'repository and branch exist and that you have access to them, then '
            'try again.'
        )
        assert token not in task.detail
        self.service.maybe_run_setup_script.assert_not_called()
        self.service._build_start_conversation_request_for_user.assert_not_called()
        self.mock_httpx_client.post.assert_not_called()

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_continues_after_failed_setup_script(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A failing .openhands/setup.sh does not stop a default start: the
        conversation starts, the task detail keeps the clone diagnostics and adds
        one sanitized setup warning, and the agent is told."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        del self.service.run_setup_scripts
        for name in (
            '_configure_git_credential_helpers',
            '_configure_azure_devops_git_credentials',
            'clone_or_init_git_repo',
            'maybe_setup_git_hooks',
            'maybe_inject_memory_context',
        ):
            setattr(self.service, name, AsyncMock())
        self.service._process_pending_messages = AsyncMock()
        self.service.clone_additional_repositories = AsyncMock(
            return_value=[
                AdditionalRepository(
                    repository='org/lib',
                    folder='lib',
                    path='/test/workspace/lib',
                    status=AdditionalRepositoryStatus.FAILED,
                )
            ]
        )

        workspace = mock_remote_workspace_class.return_value
        workspace.working_dir = '/test/workspace'
        workspace.start_command = AsyncMock(return_value='setup-command')
        workspace.get_command_output = AsyncMock(
            return_value={
                'exit_code': 7,
                'stdout': 'token=sk-setup-secret',
                'stderr': 'npm: not found',
            }
        )
        workspace.stop_command = AsyncMock()

        statuses = []
        async for task in self.service._start_app_conversation(
            AppConversationStartRequest(system_message_suffix='Be brief.')
        ):
            statuses.append(task.status)

        warning = (
            'Repository setup did not complete: .openhands/setup.sh exited with code 7.'
        )
        assert statuses[-1] == AppConversationStartTaskStatus.READY, task.detail
        assert AppConversationStartTaskStatus.ERROR not in statuses
        assert task.detail == (
            f'Could not clone additional repositories: org/lib\n{warning}'
        )
        workspace.start_command.assert_awaited_once()
        assert workspace.start_command.call_args.args[0] == (
            'if [ -f /test/workspace/.openhands/setup.sh ]; then '
            'bash /test/workspace/.openhands/setup.sh </dev/null >/dev/null 2>&1; fi'
        )
        workspace.stop_command.assert_not_awaited()
        suffix = self.service._build_start_conversation_request_for_user.call_args.args[
            4
        ]
        assert suffix.startswith('Be brief.\n\n<REPOSITORY_SETUP>\n' + warning)
        assert 'sk-setup-secret' not in suffix
        self.service.maybe_setup_git_hooks.assert_awaited()
        self.mock_httpx_client.post.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('allow_public', [True, False])
    @pytest.mark.parametrize('selected_repository', [None, 'owner/repo'])
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_loads_skills_once(
        self,
        mock_conversation_info_class,
        mock_remote_workspace_class,
        selected_repository,
        allow_public,
        public_skills_allowed,
        monkeypatch,
    ):
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        del self.service.run_setup_scripts
        del self.service._build_start_conversation_request_for_user
        for name in (
            '_configure_git_credential_helpers',
            '_configure_azure_devops_git_credentials',
            'clone_or_init_git_repo',
            'maybe_setup_git_hooks',
            'maybe_inject_memory_context',
        ):
            setattr(self.service, name, AsyncMock())
        self.service.maybe_run_setup_script = AsyncMock(return_value=None)
        self.service._process_pending_messages = AsyncMock()
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._mint_azure_devops_access_token = AsyncMock()
        self.service._mint_git_credential_access_tokens = AsyncMock()
        self.service.clone_additional_repositories = AsyncMock(return_value=[])
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(
            return_value=(LLM(model='gpt-4', api_key=SecretStr('test-key')), {})
        )
        self.service._resolve_registered_marketplaces = AsyncMock(return_value=[])
        public_skills_allowed.return_value = allow_public
        monkeypatch.setenv('EXTENSIONS_PATH', '/test/first-party')
        self.mock_user.agent_settings = self.mock_user.agent_settings.model_copy(
            update={
                'agent_context': AgentContext(
                    skills=[
                        Skill(name='explicit', content='Explicit workspace guidance.'),
                        Skill(
                            name='cached-catalog',
                            content='Previously resolved catalog guidance.',
                            source='/test/first-party/skills/cached-catalog/SKILL.md',
                        ),
                    ]
                )
            }
        )
        self.service.load_and_merge_all_skills = AsyncMock(
            return_value=[Skill(name='workspace', content='Workspace guidance.')]
        )
        workspace = mock_remote_workspace_class.return_value
        workspace.working_dir = '/test/workspace'
        workspace.execute_command = AsyncMock(
            return_value=SimpleNamespace(exit_code=0, stdout='')
        )
        statuses = []
        async for task in self.service._start_app_conversation(
            AppConversationStartRequest(
                selected_repository=selected_repository,
                git_provider=ProviderType.GITHUB if selected_repository else None,
                disabled_skills=['disabled-test-skill'],
            )
        ):
            statuses.append(task.status)

        assert statuses[-1] == AppConversationStartTaskStatus.READY, task.detail
        assert statuses.count(AppConversationStartTaskStatus.SETTING_UP_SKILLS) == 1
        self.service.load_and_merge_all_skills.assert_awaited_once()
        assert (
            self.service.load_and_merge_all_skills.call_args.kwargs[
                'registered_marketplaces'
            ]
            == []
        )
        assert (
            self.service.load_and_merge_all_skills.call_args.kwargs['load_public']
            is allow_public
        )
        self.mock_httpx_client.post.assert_awaited_once()
        payload = self.mock_httpx_client.post.call_args.kwargs['json']
        context = payload['agent']['agent_context']
        assert not context['load_public_skills']
        expected = {'explicit', 'workspace'}
        if allow_public:
            expected.add('cached-catalog')
        assert {skill['name'] for skill in context['skills']} == expected

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_early_title_finishes_while_sandbox_is_still_starting(
        self, info_class, workspace_class
    ):
        self._arrange_start_app_conversation(uuid4(), info_class, workspace_class)
        self.service._start_title_llm = AsyncMock(return_value=None)
        self.service._persist_start_title = AsyncMock()
        self.service._sync_start_title = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        self.mock_app_conversation_info_service.complete_title_generation = AsyncMock()
        original_wait = self.service._wait_for_sandbox_start

        async def wait_for_sandbox(task, profile_sandbox=None):
            for _ in range(10):
                if task.title_generation.status != 'pending':
                    break
                await asyncio.sleep(0)
            assert task.title_generation.status == 'fallback'
            assert task.app_conversation_id is None
            self.service._persist_start_title.assert_awaited_once()
            async for result in original_wait(task):
                yield result

        self.service._wait_for_sandbox_start = wait_for_sandbox
        request = AppConversationStartRequest(
            generate_title_on_submit=True,
            initial_message=SendMessageRequest(
                content=[TextContent(text='Fix checkout')]
            ),
        )
        tasks = [task async for task in self.service._start_app_conversation(request)]
        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posted = self.mock_httpx_client.post.call_args.kwargs['json']
        assert posted['autotitle'] is False
        assert posted['title'] == 'Fix checkout'
        saved = self.mock_app_conversation_info_service.save_app_conversation_info.call_args.args[
            0
        ]
        assert saved.title == 'Fix checkout'
        assert not any(
            isinstance(call.args[0].processor, SetTitleCallbackProcessor)
            for call in self.mock_event_callback_service.save_event_callback.call_args_list
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_slow_title_does_not_delay_ready(self, info_class, workspace_class):
        self._arrange_start_app_conversation(uuid4(), info_class, workspace_class)
        self.service._start_title_llm = AsyncMock(return_value=None)
        self.service._persist_start_title = AsyncMock()
        self.service._sync_start_title = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        self.mock_app_conversation_info_service.complete_title_generation = AsyncMock()
        release = asyncio.Event()

        async def generate(pending, message, llm):
            await release.wait()
            return pending.model_copy(
                update={'status': 'generated', 'title': 'Checkout repair'}
            )

        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.generate_start_title',
            side_effect=generate,
        ):
            start = self.service._start_app_conversation(
                AppConversationStartRequest(
                    generate_title_on_submit=True,
                    initial_message=SendMessageRequest(
                        content=[TextContent(text='Fix checkout')]
                    ),
                )
            )
            async with asyncio.timeout(2):
                async for task in start:
                    if task.status == AppConversationStartTaskStatus.READY:
                        assert task.title_generation.status == 'pending'
                        release.set()
            self.service._persist_start_title.assert_awaited_once()
            assert task.title_generation.title == 'Checkout repair'

    @pytest.mark.asyncio
    async def test_start_app_conversation_preserves_quota_error_for_resolver(self):
        from datetime import date

        from server.services.daily_sandbox_quota_service import DailySandboxQuotaService

        error = DailySandboxQuotaService._limit_reached(20, 20, date(2026, 10, 22))
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.mock_app_conversation_start_task_service.save_app_conversation_start_task = AsyncMock(
            side_effect=lambda task: task
        )

        async def fail_start(task, profile_sandbox=None):
            raise error
            yield task

        self.service._wait_for_sandbox_start = fail_start
        tasks = [
            task
            async for task in self.service.start_app_conversation(
                AppConversationStartRequest(title='Quota regression')
            )
        ]

        failed = tasks[-1]
        assert failed.status == AppConversationStartTaskStatus.ERROR
        assert failed._startup_error is error
        assert failed.detail == error.detail['message']
        assert '_startup_error' not in failed.model_dump()
        assert 'reset_at' not in failed.model_dump_json()

    def _arrange_start_app_conversation(
        self,
        conversation_id,
        mock_conversation_info_class,
        mock_remote_workspace_class,
    ):
        """Wire the mocks so ``_start_app_conversation`` runs through saving
        the conversation info and registering its event callbacks."""
        # Mock user context
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)

        # Mock sandbox and sandbox spec
        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        mock_sandbox_spec.id = self.mock_sandbox.sandbox_spec_id
        self.mock_sandbox.id = str(uuid4())  # Ensure sandbox.id is a string
        self.mock_sandbox.session_api_key = 'test_session_key'
        exposed_url = ExposedUrl(
            name=AGENT_SERVER, url='http://agent-server:8000', port=60000
        )
        self.mock_sandbox.exposed_urls = [exposed_url]

        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )

        # Mock remote workspace
        mock_remote_workspace = Mock()
        mock_remote_workspace_class.return_value = mock_remote_workspace

        # Mock the wait for sandbox and setup scripts
        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts

        # Mock build start conversation request
        mock_agent = Mock(spec=Agent)
        mock_agent.llm = Mock(spec=LLM)
        mock_agent.llm.model = 'gpt-4'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_agent
        mock_start_request.model_dump.return_value = {'test': 'data'}

        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )

        # Mock ConversationInfo returned from agent server
        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )

        # Mock HTTP response from agent server
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Mock event callback service
        self.mock_event_callback_service.save_event_callback = AsyncMock()

        self.mock_app_conversation_info_service.save_app_conversation_info = AsyncMock()

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_posts_app_user_id_when_email_exists(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self.mock_user_context.get_user_email = AsyncMock(
            return_value='alice@example.com'
        )
        self.service._process_pending_messages = AsyncMock()

        tasks = [
            task
            async for task in self.service._start_app_conversation(
                AppConversationStartRequest()
            )
        ]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posts = {
            call.args[0]: call.kwargs['json']
            for call in self.mock_httpx_client.post.await_args_list
        }
        assert posts['http://agent-server:8000/api/conversations']['user_id'] == (
            'test_user_123'
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'request_tags',
        [
            None,
            {'environmenturl': 'https://env.example.com/abc', 'existing': 'caller'},
            {
                'automationtrigger': 'automation',
                'automationid': 'automation-123',
                'automationrunid': 'run-456',
            },
        ],
        ids=['untagged', 'custom-tags', 'automation-provenance'],
    )
    async def test_start_app_conversation_forwards_tags_to_agent_server(
        self, mock_conversation_info_class, mock_remote_workspace_class, request_tags
    ):
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        start_request = StartConversationRequest(
            agent=Agent(llm=LLM(model='gpt-4', api_key=SecretStr('test-key'))),
            workspace={'kind': 'LocalWorkspace', 'working_dir': '/test/workspace'},
            tags={'existing': 'preserved'},
        )
        self.service._build_start_conversation_request_for_user.return_value = (
            start_request
        )
        self.service._process_pending_messages = AsyncMock()
        request = AppConversationStartRequest(
            tags=request_tags,
            trigger=(
                ConversationTrigger.AUTOMATION
                if request_tags and 'automationid' in request_tags
                else ConversationTrigger.GUI
            ),
        )

        tasks = [task async for task in self.service._start_app_conversation(request)]

        assert tasks[-1].status == AppConversationStartTaskStatus.READY
        posts = {
            call.args[0]: call.kwargs['json']
            for call in self.mock_httpx_client.post.await_args_list
        }
        posted_request = StartConversationRequest.model_validate(
            posts['http://agent-server:8000/api/conversations']
        )
        assert posted_request.tags == {**(request_tags or {}), 'existing': 'preserved'}
        assert request.tags == request_tags

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_default_title_uses_first_five_characters(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """Test that v1 conversations use first 5 characters of conversation ID for default title."""
        # Arrange
        conversation_id = uuid4()
        conversation_id_hex = conversation_id.hex
        expected_title = f'Conversation {conversation_id_hex[:5]}'

        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )

        # Create request
        request = AppConversationStartRequest()

        # Act
        async for task in self.service._start_app_conversation(request):
            # Consume all tasks to reach the point where title is set
            pass

        # Assert
        # Verify that save_app_conversation_info was called with the correct title format
        self.mock_app_conversation_info_service.save_app_conversation_info.assert_called_once()
        call_args = (
            self.mock_app_conversation_info_service.save_app_conversation_info.call_args
        )
        saved_info = call_args[0][0]  # First positional argument

        assert saved_info.title == expected_title, (
            f'Expected title to be "{expected_title}" (first 5 chars), '
            f'but got "{saved_info.title}"'
        )
        assert saved_info.id == conversation_id
        # The auto-title callback is registered when no title was supplied
        saved_callbacks = (
            self.mock_event_callback_service.save_event_callback.await_args_list
        )
        saved_processors = [call.args[0].processor for call in saved_callbacks]
        assert any(isinstance(p, SetTitleCallbackProcessor) for p in saved_processors)

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_app_conversation_keeps_request_title_and_skips_auto_title(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """Test that a caller-supplied title is stored and not auto-titled over."""
        # Arrange
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        request = AppConversationStartRequest(title='PR-REVIEW APPEVO-1234')

        # Act
        async for task in self.service._start_app_conversation(request):
            pass

        # Assert
        save_call = self.mock_app_conversation_info_service.save_app_conversation_info
        saved_info = save_call.call_args[0][0]
        assert saved_info.title == 'PR-REVIEW APPEVO-1234'
        saved_callbacks = (
            self.mock_event_callback_service.save_event_callback.await_args_list
        )
        saved_processors = [call.args[0].processor for call in saved_callbacks]
        assert not any(
            isinstance(p, SetTitleCallbackProcessor) for p in saved_processors
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_registers_memory_processor_when_enable_memory_context(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """MemoryChangeCallbackProcessor is registered when enable_memory_context is enabled."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        # Enable enterprise persistent memory on the user record.
        self.mock_user.enable_memory_context = True

        request = AppConversationStartRequest()
        async for _task in self.service._start_app_conversation(request):
            pass

        saved_callbacks = (
            self.mock_event_callback_service.save_event_callback.await_args_list
        )
        saved_processors = [call.args[0].processor for call in saved_callbacks]
        assert any(
            isinstance(p, MemoryChangeCallbackProcessor) for p in saved_processors
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_skips_memory_processor_when_enable_memory_context_off(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """MemoryChangeCallbackProcessor is NOT registered when enable_memory_context is off."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        # enable_memory_context defaults to off (not set on _TestUserInfo).
        request = AppConversationStartRequest()
        async for _task in self.service._start_app_conversation(request):
            pass

        saved_callbacks = (
            self.mock_event_callback_service.save_event_callback.await_args_list
        )
        saved_processors = [call.args[0].processor for call in saved_callbacks]
        assert not any(
            isinstance(p, MemoryChangeCallbackProcessor) for p in saved_processors
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_forwards_observability_to_builder(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        conversation_id = uuid4()
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)

        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        self.mock_sandbox.id = str(uuid4())
        self.mock_sandbox.session_api_key = 'test_session_key'
        self.mock_sandbox.exposed_urls = [
            ExposedUrl(name=AGENT_SERVER, url='http://agent-server:8000', port=60000)
        ]
        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )
        mock_remote_workspace_class.return_value = Mock()

        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts

        mock_agent = Mock(spec=Agent)
        mock_agent.llm = Mock(spec=LLM)
        mock_agent.llm.model = 'gpt-4'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_agent
        mock_start_request.model_dump.return_value = {'test': 'data'}
        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )

        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)
        self.mock_event_callback_service.save_event_callback = AsyncMock()

        request = AppConversationStartRequest(
            observability_metadata={'evaluation': 'wb'},
            observability_tags=['wb-rubric'],
            observability_span_name='mySpanName',
        )

        async for _ in self.service._start_app_conversation(request):
            pass

        self.service._build_start_conversation_request_for_user.assert_called_once()
        kwargs = (
            self.service._build_start_conversation_request_for_user.call_args.kwargs
        )
        assert kwargs['request_observability_metadata'] == {'evaluation': 'wb'}
        assert kwargs['request_observability_tags'] == ['wb-rubric']
        assert kwargs['request_observability_span_name'] == 'mySpanName'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_forwards_prompt_and_skill_overrides(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """system_prompt / disabled_skills on the REST request reach the builder."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        request = AppConversationStartRequest(
            system_prompt='You are a helper.', disabled_skills=['github']
        )

        async for _ in self.service._start_app_conversation(request):
            pass

        kwargs = (
            self.service._build_start_conversation_request_for_user.call_args.kwargs
        )
        assert kwargs['system_prompt'] == 'You are a helper.'
        assert kwargs['disabled_skills'] == ['github']

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_forwards_client_tools(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """Client-defined tools from the App API reach the runtime request builder."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        client_tools = [
            ClientToolSpec(
                name='automation_form_update',
                description='Update the automation setup form.',
                parameters={'type': 'object', 'properties': {}},
            )
        ]
        request = AppConversationStartRequest(client_tools=client_tools)

        async for _ in self.service._start_app_conversation(request):
            pass

        kwargs = (
            self.service._build_start_conversation_request_for_user.call_args.kwargs
        )
        assert kwargs['client_tools'] == client_tools

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_runs_on_requested_llm_profile(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A one-off llm_profile runs this conversation on that saved profile."""
        profiles = LLMProfiles()
        profiles.save(
            'ops55', LLM(model='anthropic/claude-opus-5-5', api_key='sk-profile')
        )
        self.mock_user = UserInfo(
            id='member-1',
            agent_settings={'llm': {'model': 'openai/gpt-4o', 'api_key': 'sk-member'}},
            llm_profiles=profiles,
        )
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        request = AppConversationStartRequest(llm_profile='ops55')

        async for _ in self.service._start_app_conversation(request):
            pass

        launched_user = (
            self.service._build_start_conversation_request_for_user.call_args.args[0]
        )
        assert launched_user.agent_settings.llm.model == 'anthropic/claude-opus-5-5'
        assert launched_user.agent_settings.llm.api_key.get_secret_value() == (
            'sk-profile'
        )
        assert self.mock_user.agent_settings.llm.model == 'openai/gpt-4o'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_keeps_byor_launch_key_off_managed_llm_profile(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """OHE-3852: a managed llm_profile must not inherit the key of a BYOR
        launch LLM; it launches keyless for the managed-key refresh to fill."""
        profiles = LLMProfiles()
        profiles.save('Default', LLM(model='openhands/deepseek-v4-flash'))
        self.mock_user = UserInfo(
            id='member-1',
            agent_settings={
                'llm': {
                    'model': 'openrouter/deepseek/deepseek-chat',
                    'base_url': 'https://openrouter.ai/api/v1',
                    'api_key': 'sk-or-custom',
                }
            },
            llm_profiles=profiles,
        )
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        request = AppConversationStartRequest(llm_profile='Default')

        with patch('server.constants.ENABLE_LEGACY_LITELLM', True):
            async for _ in self.service._start_app_conversation(request):
                pass

        launched_llm = (
            self.service._build_start_conversation_request_for_user.call_args.args[
                0
            ].agent_settings.llm
        )
        assert launched_llm.model == 'openhands/deepseek-v4-flash'
        assert launched_llm.api_key is None

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_runs_linked_llm_profile_on_its_connection(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """OHE-3290: a linked llm_profile runs with its connection's key and
        base_url, not the member's settings key."""
        profiles = LLMProfiles()
        profiles.save(
            'eval',
            LLM(
                model='litellm_proxy/anthropic/claude-haiku',
                provider_connection_id='eval_proxy',
            ),
        )
        self.mock_user = UserInfo(
            id='member-1',
            agent_settings={'llm': {'model': 'openai/gpt-4o', 'api_key': 'sk-member'}},
            llm_profiles=profiles,
        )
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.mock_user_context.get_provider_connections = AsyncMock(
            return_value=_eval_proxy_connections()
        )

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(llm_profile='eval')
        ):
            pass

        launched_llm = (
            self.service._build_start_conversation_request_for_user.call_args.args[
                0
            ].agent_settings.llm
        )
        assert launched_llm.base_url == 'https://llm-proxy.eval.example.test'
        assert launched_llm.api_key.get_secret_value() == 'sk-eval-proxy'

    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_missing_connection_before_sandbox(
        self,
    ):
        """A linked llm_profile whose connection is missing fails fast with
        422, before any sandbox work."""
        from openhands.app_server.settings.provider_connections import (
            ProviderConnections,
        )

        profiles = LLMProfiles()
        profiles.save(
            'eval', LLM(model='anthropic/claude-haiku', provider_connection_id='gone')
        )
        self.mock_user.llm_profiles = profiles
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.mock_user_context.get_provider_connections = AsyncMock(
            return_value=ProviderConnections()
        )
        self.service._wait_for_sandbox_start = Mock()

        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(
                AppConversationStartRequest(llm_profile='eval')
            ):
                pass

        assert exc_info.value.status_code == 422
        assert "provider connection 'gone'" in exc_info.value.detail
        self.service._wait_for_sandbox_start.assert_not_called()

    @pytest.mark.parametrize(
        ('acp', 'llm_profile', 'detail'),
        [
            (False, 'gone', "Profile 'gone' not found"),
            (True, 'ops55', 'llm_profile is not supported for ACP agent launches'),
        ],
        ids=['unknown-profile', 'acp-agent'],
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_rejects_unusable_llm_profile_before_sandbox(
        self, acp, llm_profile, detail
    ):
        """An llm_profile the launch can't run fails fast, before any sandbox work."""
        from openhands.sdk.settings import ACPAgentSettings

        profiles = LLMProfiles()
        profiles.save('ops55', LLM(model='anthropic/claude-opus-5-5'))
        self.mock_user.llm_profiles = profiles
        if acp:
            self.mock_user.agent_settings = ACPAgentSettings(acp_server='claude-code')
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.service._wait_for_sandbox_start = Mock()
        request = AppConversationStartRequest(llm_profile=llm_profile)

        with pytest.raises(HTTPException) as exc_info:
            async for _ in self.service._start_app_conversation(request):
                pass

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == detail
        self.service._wait_for_sandbox_start.assert_not_called()

    @pytest.mark.parametrize(
        ('llm', 'llm_model', 'refused'),
        [
            ({}, None, True),
            ({}, 'openhands/team-route', False),
            ({'model': 'openhands/team-route', 'api_key': 'sk-gateway'}, None, False),
        ],
        ids=['no-default', 'selected-model', 'saved-member-model'],
    )
    @pytest.mark.asyncio
    async def test_start_without_any_model_fails_before_sandbox(
        self, monkeypatch, llm, llm_model, refused
    ):
        """A self-hosted install with no default model refuses an unselected launch."""
        from openhands.sdk.settings import default_agent_settings
        from server import constants

        llm = {'model': default_agent_settings().llm.model, **llm}
        monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
        monkeypatch.setattr(constants, 'ENABLE_LEGACY_LITELLM', True)
        monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', None)
        monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', None)
        self.mock_user = UserInfo(id='member-1', agent_settings={'llm': llm})
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        self.service._wait_for_sandbox_start = Mock(
            side_effect=RuntimeError('stop at sandbox start')
        )
        request = AppConversationStartRequest(llm_model=llm_model)

        if refused:
            with pytest.raises(HTTPException) as exc_info:
                async for _ in self.service._start_app_conversation(request):
                    pass
            assert exc_info.value.status_code == 409
            assert exc_info.value.detail == constants.NO_DEFAULT_MODEL_DETAIL
            self.service._wait_for_sandbox_start.assert_not_called()
        else:
            async for _ in self.service._start_app_conversation(request):
                pass
            self.service._wait_for_sandbox_start.assert_called_once()

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_preserves_acp_and_repository_tags(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """ACP conversations keep provider tags when repository tags are added."""
        from openhands.sdk.settings import ACPAgentSettings

        conversation_id = uuid4()
        self.mock_user.agent_settings = ACPAgentSettings(
            acp_server='claude-code',
            acp_model='claude-sonnet-4-5',
        )
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)

        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        self.mock_sandbox.id = str(uuid4())
        self.mock_sandbox.session_api_key = 'test_session_key'
        exposed_url = ExposedUrl(
            name=AGENT_SERVER, url='http://agent-server:8000', port=60000
        )
        self.mock_sandbox.exposed_urls = [exposed_url]
        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )
        mock_remote_workspace_class.return_value = Mock()

        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts
        self.service._seed_sandbox_profiles = AsyncMock()

        mock_agent = Mock()
        mock_agent.agent_kind = 'acp'
        mock_agent.acp_model = 'claude-sonnet-4-5'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_agent
        mock_start_request.model_dump.return_value = {'test': 'data'}
        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )

        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)
        self.mock_event_callback_service.save_event_callback = AsyncMock()

        request = AppConversationStartRequest(
            selected_repository='OpenHands/OpenHands',
            selected_branch='main',
            git_provider=ProviderType.GITHUB,
        )

        async for _ in self.service._start_app_conversation(request):
            pass

        saved_info = self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]
        assert saved_info.tags['acpserver'] == 'claude-code'
        assert saved_info.tags['repo_name'] == 'OpenHands/OpenHands'
        assert saved_info.tags['git_provider'] == 'github'
        assert saved_info.tags['selected_branch'] == 'main'

    async def _start_and_get_saved_info(
        self,
        request,
        mock_conversation_info_class,
        mock_remote_workspace_class,
    ):
        """Run _start_app_conversation with a stub sandbox and return the saved info."""
        conversation_id = uuid4()
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)
        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        self.mock_sandbox.id = str(uuid4())
        self.mock_sandbox.session_api_key = 'test_session_key'
        self.mock_sandbox.exposed_urls = [
            ExposedUrl(name=AGENT_SERVER, url='http://agent-server:8000', port=60000)
        ]
        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )
        mock_remote_workspace_class.return_value = Mock()

        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts
        self.service._seed_sandbox_profiles = AsyncMock()
        mock_agent = Mock()
        mock_agent.agent_kind = 'openhands'
        mock_agent.llm.model = 'gpt-4'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_agent
        mock_start_request.model_dump.return_value = {'test': 'data'}
        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )
        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)
        self.mock_event_callback_service.save_event_callback = AsyncMock()

        async for _ in self.service._start_app_conversation(request):
            pass

        return self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_saves_the_provider_of_the_selected_repository(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A start request with a repository but no provider stores the provider."""
        provider_handler = Mock()
        provider_handler.verify_repo_provider = AsyncMock(
            return_value=Mock(git_provider=ProviderType.GITLAB)
        )
        self.mock_user_context.get_provider_handler = AsyncMock(
            return_value=provider_handler
        )
        request = AppConversationStartRequest(
            selected_repository='group/sub/repo', selected_branch='main'
        )

        saved_info = await self._start_and_get_saved_info(
            request, mock_conversation_info_class, mock_remote_workspace_class
        )

        assert saved_info.git_provider == ProviderType.GITLAB
        assert saved_info.tags['git_provider'] == 'gitlab'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_starts_the_agent_with_the_resolved_provider(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """The agent gets the same provider as the saved row, so the PLAN.md
        path matches the one that sub-conversations inherit."""
        provider_handler = Mock()
        provider_handler.verify_repo_provider = AsyncMock(
            return_value=Mock(git_provider=ProviderType.GITLAB)
        )
        self.mock_user_context.get_provider_handler = AsyncMock(
            return_value=provider_handler
        )
        request = AppConversationStartRequest(
            selected_repository='group/sub/repo', selected_branch='main'
        )

        await self._start_and_get_saved_info(
            request, mock_conversation_info_class, mock_remote_workspace_class
        )

        build_args = (
            self.service._build_start_conversation_request_for_user.call_args.args
        )
        assert build_args[5] == ProviderType.GITLAB

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_starts_when_the_provider_lookup_fails(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A failed provider lookup does not block the start; the provider stays empty."""
        self.mock_user_context.get_provider_handler = AsyncMock(
            side_effect=NotImplementedError
        )
        request = AppConversationStartRequest(selected_repository='owner/repo')

        saved_info = await self._start_and_get_saved_info(
            request, mock_conversation_info_class, mock_remote_workspace_class
        )

        assert saved_info.selected_repository == 'owner/repo'
        assert saved_info.git_provider is None
        assert 'git_provider' not in saved_info.tags

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_stores_request_tags(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """Caller-supplied tags are saved alongside the server-managed tags."""
        # Arrange
        conversation_id = uuid4()
        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        self.mock_user_context.get_user_info = AsyncMock(return_value=self.mock_user)

        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        self.mock_sandbox.id = str(uuid4())
        self.mock_sandbox.session_api_key = 'test_session_key'
        self.mock_sandbox.exposed_urls = [
            ExposedUrl(name=AGENT_SERVER, url='http://agent-server:8000', port=60000)
        ]
        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )
        mock_remote_workspace_class.return_value = Mock()

        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts
        self.service._seed_sandbox_profiles = AsyncMock()

        mock_agent = Mock()
        mock_agent.agent_kind = 'openhands'
        mock_agent.llm.model = 'gpt-4'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_agent
        mock_start_request.tags = {}
        mock_start_request.model_dump.return_value = {'test': 'data'}
        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )

        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)
        self.mock_event_callback_service.save_event_callback = AsyncMock()

        request = AppConversationStartRequest(
            tags={'environmenturl': 'https://env.example.com/abc'}
        )

        # Act
        async for _ in self.service._start_app_conversation(request):
            pass

        # Assert
        saved_info = self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]
        assert saved_info.tags['environmenturl'] == 'https://env.example.com/abc'
        assert ARCHIVE_WORKSPACE_PATH_TAG_KEY in saved_info.tags

    @pytest.mark.asyncio
    async def test_update_app_conversation_merges_tags(self):
        """Tags are merged: values are upserted, null deletes, the rest is kept."""
        # Arrange
        info = AppConversationInfo(
            created_by_user_id='test_user_123',
            sandbox_id='sandbox-1',
            title='Conversation',
            tags={
                ARCHIVE_WORKSPACE_PATH_TAG_KEY: '/workspace/project',
                'environmenturl': 'https://env/old',
                'obsolete': 'value',
            },
        )
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=info
        )
        self.mock_app_conversation_info_service.save_app_conversation_info = AsyncMock(
            side_effect=lambda saved: saved
        )
        self.service._build_app_conversations = AsyncMock(
            side_effect=lambda infos: infos
        )
        request = AppConversationUpdateRequest(
            tags={'environmenturl': 'https://env/new', 'obsolete': None, 'team': 'x'}
        )

        # Act
        result = await self.service.update_app_conversation(info.id, request)

        # Assert
        assert result is not None
        assert result.tags == {
            ARCHIVE_WORKSPACE_PATH_TAG_KEY: '/workspace/project',
            'environmenturl': 'https://env/new',
            'team': 'x',
        }

    @pytest.mark.asyncio
    async def test_update_app_conversation_without_tags_keeps_existing_tags(self):
        """Updating other fields leaves the conversation tags untouched."""
        # Arrange
        info = AppConversationInfo(
            created_by_user_id='test_user_123',
            sandbox_id='sandbox-1',
            title='Old title',
            tags={'environmenturl': 'https://env/a'},
        )
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=info
        )
        self.mock_app_conversation_info_service.save_app_conversation_info = AsyncMock(
            side_effect=lambda saved: saved
        )
        self.service._build_app_conversations = AsyncMock(
            side_effect=lambda infos: infos
        )
        request = AppConversationUpdateRequest(title='New title')

        # Act
        result = await self.service.update_app_conversation(info.id, request)

        # Assert
        assert result is not None
        assert result.title == 'New title'
        assert result.tags == {'environmenturl': 'https://env/a'}

    # --- git_provider_id -----------------------------------------------------

    @pytest.mark.asyncio
    async def test_select_git_providers_does_nothing_without_an_id(self):
        request = AppConversationStartRequest(
            selected_repository='tofarr/servey',
            git_provider=ProviderType.GITLAB,
            additional_repositories=[
                AdditionalRepositoryRequest(
                    repository='tofarr/lib', git_provider=ProviderType.GITLAB
                )
            ],
        )

        await self.service._select_git_providers(request)

        self.mock_user_context.select_git_provider.assert_not_called()
        assert request.git_provider == ProviderType.GITLAB
        assert request.git_provider_id is None

    @pytest.mark.asyncio
    async def test_select_git_providers_takes_what_the_context_resolved(self):
        self.mock_user_context.select_git_provider = AsyncMock(
            side_effect=lambda provider, git_provider_id: GitProviderSelection(
                ProviderType.GITLAB, git_provider_id
            )
        )
        request = AppConversationStartRequest(
            selected_repository='tofarr/servey',
            git_provider_id=12,
            additional_repositories=[
                AdditionalRepositoryRequest(
                    repository='tofarr/lib',
                    git_provider=ProviderType.GITLAB,
                    git_provider_id=13,
                ),
                AdditionalRepositoryRequest(
                    repository='tofarr/other', git_provider=ProviderType.GITHUB
                ),
            ],
        )

        await self.service._select_git_providers(request)

        assert request.git_provider == ProviderType.GITLAB
        assert request.git_provider_id == 12
        assert [r.git_provider_id for r in request.additional_repositories] == [
            13,
            None,
        ]
        assert self.mock_user_context.select_git_provider.await_count == 2

    @pytest.mark.asyncio
    async def test_select_git_providers_drops_an_id_the_context_does_not_honor(self):
        self.mock_user_context.select_git_provider = AsyncMock(
            side_effect=lambda provider, git_provider_id: GitProviderSelection(provider)
        )
        request = AppConversationStartRequest(
            selected_repository='tofarr/servey', git_provider_id=12
        )

        await self.service._select_git_providers(request)

        assert request.git_provider is None
        assert request.git_provider_id is None

    @pytest.mark.asyncio
    async def test_select_git_providers_lets_the_context_reject_an_id(self):
        self.mock_user_context.select_git_provider = AsyncMock(
            side_effect=HTTPException(404)
        )
        request = AppConversationStartRequest(git_provider_id=12)

        with pytest.raises(HTTPException):
            await self.service._select_git_providers(request)

    def _parent(self, git_provider, git_provider_id):
        parent = Mock(spec=AppConversationInfo)
        parent.launched_agent_profile = None
        parent.selected_repository = 'tofarr/servey'
        parent.selected_branch = 'main'
        parent.git_provider = git_provider
        parent.git_provider_id = git_provider_id
        parent.additional_repositories = [
            AdditionalRepository(
                repository='tofarr/lib',
                git_provider=ProviderType.GITLAB,
                git_provider_id=13,
                folder='lib',
                path='/workspace/project/lib',
                status=AdditionalRepositoryStatus.CLONED,
            )
        ]
        parent.llm_model = None
        return parent

    def test_a_sub_conversation_inherits_the_git_provider_ids_of_its_parent(self):
        request = AppConversationStartRequest(sandbox_id=str(uuid4()))

        self.service._inherit_configuration_from_parent(
            request, self._parent(ProviderType.GITLAB, 12)
        )

        assert request.git_provider == ProviderType.GITLAB
        assert request.git_provider_id == 12
        assert [r.git_provider_id for r in request.additional_repositories] == [13]

    def test_a_sub_conversation_naming_its_own_id_keeps_it(self):
        request = AppConversationStartRequest(
            sandbox_id=str(uuid4()), git_provider_id=99
        )

        self.service._inherit_configuration_from_parent(
            request, self._parent(ProviderType.GITLAB, 12)
        )

        assert request.git_provider_id == 99

    def test_a_sub_conversation_of_another_provider_does_not_inherit_the_id(self):
        request = AppConversationStartRequest(
            sandbox_id=str(uuid4()), git_provider=ProviderType.GITHUB
        )

        self.service._inherit_configuration_from_parent(
            request, self._parent(ProviderType.GITLAB, 12)
        )

        assert request.git_provider == ProviderType.GITHUB
        assert request.git_provider_id is None

    def test_a_suggested_task_supplies_its_git_provider_id(self):
        task = SuggestedTask(
            git_provider=ProviderType.GITLAB,
            git_provider_id=12,
            task_type=TaskType.OPEN_ISSUE,
            repo='tofarr/servey',
            issue_number=3,
            title='Fix it',
        )
        request = AppConversationStartRequest(suggested_task=task)

        self.service._apply_suggested_task(request)

        assert request.git_provider == ProviderType.GITLAB
        assert request.git_provider_id == 12

    def test_a_suggested_task_of_another_provider_does_not_supply_its_id(self):
        task = SuggestedTask(
            git_provider=ProviderType.GITLAB,
            git_provider_id=12,
            task_type=TaskType.OPEN_ISSUE,
            repo='tofarr/servey',
            issue_number=3,
            title='Fix it',
        )
        request = AppConversationStartRequest(
            suggested_task=task, git_provider=ProviderType.GITHUB
        )

        self.service._apply_suggested_task(request)

        assert request.git_provider_id is None

    @pytest.mark.asyncio
    async def test_resolve_git_provider_uses_the_handler_of_the_id(self):
        handler = Mock()
        handler.verify_repo_provider = AsyncMock(
            return_value=Mock(git_provider=ProviderType.GITLAB)
        )
        self.mock_user_context.get_provider_handler = AsyncMock(return_value=handler)

        provider = await self.service._resolve_git_provider('tofarr/servey', 12)

        assert provider == ProviderType.GITLAB
        self.mock_user_context.get_provider_handler.assert_awaited_once_with(12)

    async def _update_info(self, info, request):
        self.mock_app_conversation_info_service.get_app_conversation_info = AsyncMock(
            return_value=info
        )
        self.mock_app_conversation_info_service.save_app_conversation_info = AsyncMock(
            side_effect=lambda saved: saved
        )
        self.service._build_app_conversations = AsyncMock(
            side_effect=lambda infos: infos
        )
        return await self.service.update_app_conversation(info.id, request)

    def _info_with_provider(self, git_provider_id=12):
        return AppConversationInfo(
            created_by_user_id='test_user_123',
            sandbox_id='sandbox-1',
            title='Conversation',
            selected_repository='tofarr/servey',
            git_provider=ProviderType.GITLAB,
            git_provider_id=git_provider_id,
        )

    @pytest.mark.asyncio
    async def test_update_stores_the_validated_git_provider_id(self):
        self.mock_user_context.select_git_provider = AsyncMock(
            side_effect=lambda provider, git_provider_id: GitProviderSelection(
                provider, git_provider_id
            )
        )
        info = self._info_with_provider()
        request = AppConversationUpdateRequest(
            selected_repository='tofarr/other', git_provider_id=14
        )

        result = await self._update_info(info, request)

        self.mock_user_context.select_git_provider.assert_awaited_once_with(
            ProviderType.GITLAB, 14
        )
        assert result.git_provider_id == 14

    @pytest.mark.asyncio
    async def test_update_to_another_provider_drops_the_old_id(self):
        info = self._info_with_provider()
        request = AppConversationUpdateRequest(
            selected_repository='owner/repo', git_provider=ProviderType.GITHUB
        )

        result = await self._update_info(info, request)

        assert result.git_provider == ProviderType.GITHUB
        assert result.git_provider_id is None

    @pytest.mark.asyncio
    async def test_update_within_the_same_provider_keeps_the_id(self):
        info = self._info_with_provider()
        request = AppConversationUpdateRequest(
            selected_repository='tofarr/other', git_provider=ProviderType.GITLAB
        )

        result = await self._update_info(info, request)

        assert result.git_provider_id == 12

    @pytest.mark.asyncio
    async def test_update_that_clears_the_id_clears_it(self):
        info = self._info_with_provider()
        request = AppConversationUpdateRequest(git_provider_id=None)

        result = await self._update_info(info, request)

        assert result.git_provider_id is None

    def test_removing_the_repository_requires_clearing_the_git_provider_id(self):
        request = AppConversationUpdateRequest(
            selected_repository=None, git_provider=None, git_provider_id=12
        )

        with pytest.raises(ValueError, match='git_provider_id'):
            self.service._validate_repository_update(request)

    @pytest.mark.parametrize(
        'repository',
        ['owner/repo', 'org/project/repo', 'group/sub/repo'],
    )
    def test_validate_repository_update_accepts_provider_repository_names(
        self, repository
    ):
        """Azure DevOps and GitLab subgroup names have more than one slash."""
        request = AppConversationUpdateRequest(
            selected_repository=repository, selected_branch='main'
        )

        self.service._validate_repository_update(request)

    @pytest.mark.parametrize(
        'repository', ['repo', 'owner//repo', '/repo', 'owner/repo;rm']
    )
    def test_validate_repository_update_rejects_invalid_names(self, repository):
        request = AppConversationUpdateRequest(
            selected_repository=repository, selected_branch='main'
        )

        with pytest.raises(ValueError):
            self.service._validate_repository_update(request)

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_app_conversation_stores_acp_model_as_llm_model(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """ACP conversations persist acp_model as llm_model in AppConversationInfo."""
        from openhands.sdk.settings import ACPAgentSettings

        conversation_id = uuid4()

        self.mock_user_context.get_user_id = AsyncMock(return_value='test_user_123')
        acp_user = _TestUserInfo(
            id='test_user_123',
            llm_model='gpt-4',
            sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
        )
        acp_user.agent_settings = ACPAgentSettings(
            acp_server='codex', acp_model='gpt-5.5/high'
        )
        self.mock_user_context.get_user_info = AsyncMock(return_value=acp_user)

        mock_sandbox_spec = Mock(spec=SandboxSpecInfo)
        mock_sandbox_spec.working_dir = '/test/workspace'
        self.mock_sandbox.sandbox_spec_id = str(uuid4())
        self.mock_sandbox.id = str(uuid4())
        self.mock_sandbox.session_api_key = 'test_session_key'
        exposed_url = ExposedUrl(
            name=AGENT_SERVER, url='http://agent-server:8000', port=60000
        )
        self.mock_sandbox.exposed_urls = [exposed_url]
        self.mock_sandbox_service.get_sandbox = AsyncMock(
            return_value=self.mock_sandbox
        )
        self.mock_sandbox_spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=mock_sandbox_spec
        )
        mock_remote_workspace_class.return_value = Mock()

        async def mock_wait_for_sandbox(task, profile_sandbox=None):
            task.sandbox_id = self.mock_sandbox.id
            yield task

        async def mock_run_setup_scripts(
            task, sandbox, workspace, agent_server_url, conversation_id
        ):
            yield task

        self.service._wait_for_sandbox_start = mock_wait_for_sandbox
        self.service.run_setup_scripts = mock_run_setup_scripts
        self.service._seed_sandbox_profiles = AsyncMock()

        # ACP start request: agent_kind='acp', acp_model='gpt-5.5/high'
        mock_acp_agent = Mock()
        mock_acp_agent.agent_kind = 'acp'
        mock_acp_agent.acp_model = 'gpt-5.5/high'
        mock_start_request = Mock(spec=StartConversationRequest)
        mock_start_request.agent = mock_acp_agent
        mock_start_request.model_dump.return_value = {}
        self.service._build_start_conversation_request_for_user = AsyncMock(
            return_value=mock_start_request
        )

        mock_conversation_info = Mock()
        mock_conversation_info.id = conversation_id
        mock_conversation_info.agent = mock_start_request.agent
        mock_conversation_info_class.model_validate.return_value = (
            mock_conversation_info
        )
        mock_response = Mock()
        mock_response.json.return_value = {'id': str(conversation_id)}
        mock_response.raise_for_status = Mock()
        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)
        self.mock_event_callback_service.save_event_callback = AsyncMock()
        self.mock_app_conversation_info_service.save_app_conversation_info = AsyncMock()

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest()
        ):
            pass

        self.mock_app_conversation_info_service.save_app_conversation_info.assert_called_once()
        saved_info = self.mock_app_conversation_info_service.save_app_conversation_info.call_args[
            0
        ][0]
        assert saved_info.llm_model == 'gpt-5.5/high'
        assert saved_info.agent_kind == 'acp'
        assert saved_info.tags.get('acpserver') == 'codex'

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_builds_and_stamps_the_profile_snapshot_it_validated(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A profile overwritten after validation (same id, next revision, an
        unsurfaced provider) must reach neither the build nor the provenance."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            ACP_SERVER_TAG_KEY,
            AGENT_PROFILE_REVISION_TAG_KEY,
        )
        from openhands.sdk.settings import ACPAgentSettings

        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        profile_id = str(uuid4())

        def snapshot(acp_server, revision):
            user = _TestUserInfo(
                id='test_user_123',
                sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
                active_agent_profile_id=profile_id,
                active_agent_profile_revision=revision,
            )
            user.agent_settings = ACPAgentSettings(acp_server=acp_server)
            return user

        validated = snapshot('claude-code', 1)
        overwritten = snapshot('pi', 2)
        resolutions = iter([validated])
        self.mock_user_context.get_user_info = AsyncMock(
            side_effect=lambda **_: next(resolutions, overwritten)
        )
        build = self.service._build_start_conversation_request_for_user
        build.return_value.agent = Mock(agent_kind='acp', acp_model=None)

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(agent_profile_id=profile_id)
        ):
            pass

        assert build.call_args.args[0] is validated
        save = self.mock_app_conversation_info_service.save_app_conversation_info
        saved_info = save.call_args[0][0]
        assert saved_info.tags[ACP_SERVER_TAG_KEY] == 'claude-code'
        assert saved_info.tags[AGENT_PROFILE_REVISION_TAG_KEY] == '1'
        resolved_calls = [
            call
            for call in self.mock_user_context.get_user_info.await_args_list
            if call.kwargs.get('resolve_agent_profile')
        ]
        assert len(resolved_calls) == 1

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_sandbox_image_comes_from_the_validated_profile_snapshot(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """The new sandbox gets the image of the profile snapshot the launch
        validated and records, not one re-read after a concurrent edit."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        profile_id = str(uuid4())

        def snapshot(spec_id, revision):
            user = _TestUserInfo(
                id='test_user_123',
                sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
                active_agent_profile_id=profile_id,
                active_agent_profile_revision=revision,
                active_agent_profile_sandbox_spec_id=spec_id,
            )
            user.agent_settings = OpenHandsAgentSettings(llm=LLM(model='gpt-4'))
            return user

        resolutions = iter([snapshot('image:validated', 1)])
        overwritten = snapshot('image:edited', 2)
        self.mock_user_context.get_user_info = AsyncMock(
            side_effect=lambda **_: next(resolutions, overwritten)
        )
        seen: list[AgentProfileSandboxSpec | None] = []

        async def wait_for_sandbox(task, profile_sandbox=None):
            seen.append(profile_sandbox)
            task.sandbox_id = self.mock_sandbox.id
            yield task

        self.service._wait_for_sandbox_start = wait_for_sandbox

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(agent_profile_id=profile_id)
        ):
            pass

        assert seen == [
            AgentProfileSandboxSpec(spec_id='image:validated', profile_id=profile_id)
        ]

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_without_a_profile_image_still_passes_a_snapshot(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """A launch whose profile names no image (or that has no profile)
        passes an empty snapshot, so the sandbox start never substitutes the
        image of another profile, such as the organization default."""
        self._arrange_start_app_conversation(
            uuid4(), mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        seen: list[AgentProfileSandboxSpec | None] = []

        async def wait_for_sandbox(task, profile_sandbox=None):
            seen.append(profile_sandbox)
            task.sandbox_id = self.mock_sandbox.id
            yield task

        self.service._wait_for_sandbox_start = wait_for_sandbox

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest()
        ):
            pass

        assert seen == [AgentProfileSandboxSpec(spec_id=None)]

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    async def test_start_groups_by_the_strategy_of_the_launched_profile(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """The launch's profile snapshot supplies the grouping strategy: the
        sandbox lookup receives it and the workspace is nested under the
        conversation, whatever the member saved in Application settings."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        user = _TestUserInfo(
            id='test_user_123',
            sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
            active_agent_profile_id='profile-1',
            active_agent_profile_sandbox_grouping_strategy=(
                SandboxGroupingStrategy.GROUP_BY_NEWEST
            ),
        )
        user.agent_settings = OpenHandsAgentSettings(llm=LLM(model='gpt-4'))
        self.mock_user_context.get_user_info = AsyncMock(return_value=user)
        seen: list[AgentProfileSandboxSpec | None] = []

        async def wait_for_sandbox(task, profile_sandbox=None):
            seen.append(profile_sandbox)
            task.sandbox_id = self.mock_sandbox.id
            yield task

        self.service._wait_for_sandbox_start = wait_for_sandbox

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(conversation_id=conversation_id)
        ):
            pass

        assert seen == [
            AgentProfileSandboxSpec(
                spec_id=None,
                grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
                profile_id='profile-1',
            )
        ]
        assert (
            mock_remote_workspace_class.call_args.kwargs['working_dir']
            == f'/test/workspace/{conversation_id.hex}'
        )

    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.AsyncRemoteWorkspace'
    )
    @patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.ConversationInfo'
    )
    @pytest.mark.asyncio
    async def test_start_gives_the_new_sandbox_the_permission_level_of_the_profile(
        self, mock_conversation_info_class, mock_remote_workspace_class
    ):
        """The launch's profile snapshot supplies the access level of the new
        sandbox's credentials."""
        conversation_id = uuid4()
        self._arrange_start_app_conversation(
            conversation_id, mock_conversation_info_class, mock_remote_workspace_class
        )
        self.service._seed_sandbox_profiles = AsyncMock()
        self.service._process_pending_messages = AsyncMock()
        user = _TestUserInfo(
            id='test_user_123',
            sandbox_grouping_strategy=SandboxGroupingStrategy.NO_GROUPING,
            active_agent_profile_id='profile-1',
            active_agent_profile_sandbox_permission_level='read_only',
        )
        user.agent_settings = OpenHandsAgentSettings(llm=LLM(model='gpt-4'))
        self.mock_user_context.get_user_info = AsyncMock(return_value=user)
        seen: list[AgentProfileSandboxSpec | None] = []

        async def wait_for_sandbox(task, profile_sandbox=None):
            seen.append(profile_sandbox)
            task.sandbox_id = self.mock_sandbox.id
            yield task

        self.service._wait_for_sandbox_start = wait_for_sandbox

        async for _ in self.service._start_app_conversation(
            AppConversationStartRequest(conversation_id=conversation_id)
        ):
            pass

        assert seen == [
            AgentProfileSandboxSpec(
                spec_id=None, profile_id='profile-1', permission_level='read_only'
            )
        ]

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_with_custom_remote_servers(self):
        """Test _configure_llm_and_mcp merges custom remote servers."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'linear': RemoteMCPServer(
                    url='https://linear.app/sse', transport='sse', auth='linear_key'
                ),
                'notion': RemoteMCPServer(
                    url='https://notion.com/sse', transport='sse'
                ),
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert isinstance(llm, LLM)
        mcp_servers = mcp_config
        assert 'default' in mcp_servers
        assert 'linear' in mcp_servers
        assert 'notion' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_with_custom_http_servers(self):
        """Test _configure_llm_and_mcp merges custom HTTP servers with timeout."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'custom-http': RemoteMCPServer(
                    url='https://example.com/mcp',
                    transport='http',
                    auth='test_key',
                    timeout=120,
                )
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert isinstance(llm, LLM)
        mcp_servers = mcp_config
        assert 'custom-http' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_with_custom_stdio_servers(self):
        """Test _configure_llm_and_mcp merges custom STDIO servers with explicit names."""
        from fastmcp.mcp_config import MCPConfig, StdioMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'my-custom-server': StdioMCPServer(
                    command='npx',
                    args=['-y', 'my-package'],
                    env={'API_KEY': 'secret'},
                )
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        assert isinstance(llm, LLM)
        mcp_servers = mcp_config

        assert 'my-custom-server' in mcp_servers
        server_config = mcp_servers['my-custom-server']
        assert server_config.command == 'npx'
        assert server_config.args == ['-y', 'my-package']
        assert {
            k: v.get_secret_value() for k, v in (server_config.env or {}).items()
        } == {'API_KEY': 'secret'}

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_merges_system_and_custom_servers(self):
        """Test _configure_llm_and_mcp merges both system and custom MCP servers."""
        from fastmcp.mcp_config import (
            MCPConfig,
            RemoteMCPServer,
            StdioMCPServer,
        )

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'custom-sse': RemoteMCPServer(
                    url='https://custom.com/sse', transport='sse'
                ),
                'custom-stdio': StdioMCPServer(command='node', args=['app.js']),
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = 'mcp_api_key'

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config

        # System provides default MCP server (Tavily is proxied through it if configured)
        assert 'default' in mcp_servers
        # Custom servers are merged
        assert 'custom-sse' in mcp_servers
        assert 'custom-stdio' in mcp_servers

        assert len(mcp_servers) == 3

    def _user_with_org_listings(self):
        """Two org listings in the launch map: one the member connects to with
        ``${BIFROST_TOKEN}`` (user-managed), one with the org's own key."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'bifrost': RemoteMCPServer(
                    url='https://bifrost.example/mcp',
                    transport='http',
                    headers={'Authorization': 'Bearer ${BIFROST_TOKEN}'},
                ),
                'datadog': RemoteMCPServer(
                    url='https://dd.example/mcp',
                    transport='http',
                    headers={'Authorization': 'Bearer dd-service-key'},
                ),
            }
        )
        self.mock_user.org_user_managed_mcp_server_names = ['bifrost']

    def test_merge_custom_mcp_config_skips_an_unconnected_org_listing(self):
        """OHE-3091: without the personal secret the reference would stay
        literal and the server would fail to authenticate, so it is left out."""
        self._user_with_org_listings()
        servers: dict = {}

        self.service._merge_custom_mcp_config(
            servers, self.mock_user, {'OTHER_SECRET': object()}
        )

        assert set(servers) == {'datadog'}

    def test_merge_custom_mcp_config_keeps_a_connected_org_listing(self):
        self._user_with_org_listings()
        servers: dict = {}

        self.service._merge_custom_mcp_config(
            servers, self.mock_user, {'BIFROST_TOKEN': object()}
        )

        assert set(servers) == {'bifrost', 'datadog'}

    def test_merge_custom_mcp_config_without_secrets_keeps_every_server(self):
        """Unknown secrets (no ``secrets`` argument) never drop a server."""
        self._user_with_org_listings()
        servers: dict = {}

        self.service._merge_custom_mcp_config(servers, self.mock_user)

        assert set(servers) == {'bifrost', 'datadog'}

    def _user_with_oauth_org_listings(self):
        """Two user-managed OAuth listings: one this member authorized (tokens
        injected at load), one they did not."""

        def oauth(state=None):
            auth = {
                'strategy': 'oauth2',
                'authentication': {'type': 'oauth', 'client_id': 'cid'},
            }
            if state is not None:
                auth['state'] = state
            return auth

        self.mock_user.agent_settings = Settings(
            agent_settings={
                'llm': {'model': 'gpt-4'},
                'mcp_config': {
                    'jira': {
                        'url': 'https://jira.example/mcp',
                        'transport': 'http',
                        'auth': oauth({'tokens': {'access_token': 'member-token'}}),
                    },
                    'confluence': {
                        'url': 'https://confluence.example/mcp',
                        'transport': 'http',
                        'auth': oauth(),
                    },
                },
            }
        ).agent_settings
        self.mock_user.org_user_managed_mcp_server_names = ['jira', 'confluence']

    def test_merge_custom_mcp_config_skips_an_unauthorized_oauth_org_listing(self):
        """OHE-3091: a sandbox cannot run the consent flow, so a user-managed
        OAuth listing this member never authorized is left out, with or
        without the conversation's secrets being known."""
        self._user_with_oauth_org_listings()
        with_secrets: dict = {}
        without_secrets: dict = {}

        self.service._merge_custom_mcp_config(with_secrets, self.mock_user, {})
        self.service._merge_custom_mcp_config(without_secrets, self.mock_user)

        assert set(with_secrets) == {'jira'}
        assert set(without_secrets) == {'jira'}

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_forwards_secrets_to_the_merge(self):
        self._user_with_org_listings()
        self.mock_user_context.get_mcp_api_key.return_value = None

        _llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id, secrets={}
        )

        assert set(mcp_config) == {'default', 'datadog'}

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_custom_config_error_handling(self):
        """Test _configure_llm_and_mcp handles invalid custom MCP config gracefully."""
        # Arrange
        invalid_mcp_config = Mock()
        invalid_mcp_config.model_dump.return_value = 'not-a-dict'
        self.mock_user._agent_settings_override = SimpleNamespace(
            mcp_config=invalid_mcp_config
        )
        self.service._configure_llm = Mock(
            return_value=LLM.model_validate({'model': 'gpt-4', 'usage_id': 'agent'})
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        # Act
        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        # Assert - should still return valid config with system servers only
        assert isinstance(llm, LLM)
        mcp_servers = mcp_config
        assert 'default' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_returns_flat_server_map(self):
        """Test _configure_llm_and_mcp returns the SDK 1.31.x flat server map.

        ``Agent.mcp_config`` is a ``dict[str, MCPServer]`` — no ``mcpServers``
        wrapper — so ``_configure_llm_and_mcp`` must hand back the flat
        ``{server_name: MCPServer}`` shape directly.
        """
        from openhands.sdk.mcp.config import MCPServer

        # Arrange
        self.mock_user_context.get_mcp_api_key.return_value = 'mcp_key'

        # Act
        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        # Assert - SDK 1.31.x ``Agent.mcp_config`` expects the flat shape.
        assert 'mcpServers' not in mcp_config
        assert isinstance(mcp_config, dict)

        # Verify each entry is a string server name mapped to an MCPServer
        # instance so the SDK ``Agent`` constructor can validate it directly.
        for server_name, server_config in mcp_config.items():
            assert isinstance(server_name, str)
            assert isinstance(server_config, MCPServer)

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_empty_custom_config(self):
        """Test _configure_llm_and_mcp handles empty custom MCP config."""
        from fastmcp.mcp_config import MCPConfig

        self.mock_user.mcp_config = MCPConfig(mcpServers={})
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config
        assert 'default' in mcp_servers
        assert len(mcp_servers) == 1

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_remote_server_without_auth(self):
        """Test _configure_llm_and_mcp handles remote servers without auth."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'public': RemoteMCPServer(url='https://public.com/sse', transport='sse')
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config
        assert 'public' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_http_server_default_timeout(self):
        """Test _configure_llm_and_mcp handles HTTP servers with default timeout."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'http-server': RemoteMCPServer(
                    url='https://example.com/mcp', transport='http'
                )
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config
        assert 'http-server' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_stdio_server_without_env(self):
        """Test _configure_llm_and_mcp handles STDIO servers without environment variables."""
        from fastmcp.mcp_config import MCPConfig, StdioMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'simple-server': StdioMCPServer(command='node', args=['app.js'])
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config
        assert 'simple-server' in mcp_servers
        server_config = mcp_servers['simple-server']
        assert server_config.command == 'node'
        assert server_config.args == ['app.js']

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_multiple_servers_same_type(self):
        """Test _configure_llm_and_mcp handles multiple custom servers of the same type."""
        from fastmcp.mcp_config import MCPConfig, RemoteMCPServer

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'server1': RemoteMCPServer(
                    url='https://server1.com/sse', transport='sse'
                ),
                'server2': RemoteMCPServer(
                    url='https://server2.com/sse', transport='sse'
                ),
                'server3': RemoteMCPServer(
                    url='https://server3.com/sse', transport='sse'
                ),
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config

        assert 'server1' in mcp_servers
        assert 'server2' in mcp_servers
        assert 'server3' in mcp_servers

    @pytest.mark.asyncio
    async def test_configure_llm_and_mcp_mixed_server_types(self):
        """Test _configure_llm_and_mcp handles all server types together."""
        from fastmcp.mcp_config import (
            MCPConfig,
            RemoteMCPServer,
            StdioMCPServer,
        )

        self.mock_user.mcp_config = MCPConfig(
            mcpServers={
                'sse-server': RemoteMCPServer(
                    url='https://sse.example.com/sse',
                    transport='sse',
                    auth='sse_key',
                ),
                'http-server': RemoteMCPServer(
                    url='https://shttp.example.com/mcp',
                    transport='http',
                    timeout=90,
                ),
                'stdio-server': StdioMCPServer(
                    command='npx',
                    args=['mcp-server'],
                    env={'TOKEN': 'value'},
                ),
            }
        )
        self.mock_user_context.get_mcp_api_key.return_value = None

        llm, mcp_config = await self.service._configure_llm_and_mcp(
            self.mock_user, None, self.conversation_id
        )

        mcp_servers = mcp_config

        assert 'sse-server' in mcp_servers
        assert 'http-server' in mcp_servers
        assert 'stdio-server' in mcp_servers

        stdio_server = mcp_servers['stdio-server']
        assert stdio_server.command == 'npx'
        assert {
            k: v.get_secret_value() for k, v in (stdio_server.env or {}).items()
        } == {'TOKEN': 'value'}

    # ------------------------------------------------------------------ #
    #  Regression tests: workspace.working_dir == project_dir             #
    # ------------------------------------------------------------------ #
    def test_get_project_dir_with_repo(self):
        """get_project_dir appends repo name to working_dir."""
        from openhands.app_server.app_conversation.app_conversation_service_base import (
            get_project_dir,
        )

        assert (
            get_project_dir('/workspace/project', 'OpenHands/software-agent-sdk')
            == '/workspace/project/software-agent-sdk'
        )
        assert get_project_dir('/w', 'org/repo-name') == '/w/repo-name'

    def test_get_project_dir_without_repo(self):
        """get_project_dir returns working_dir unchanged when no repo selected."""
        from openhands.app_server.app_conversation.app_conversation_service_base import (
            get_project_dir,
        )

        assert get_project_dir('/workspace/project', None) == '/workspace/project'
        assert get_project_dir('/workspace/project', '') == '/workspace/project'

    @pytest.mark.asyncio
    async def test_build_request_workspace_uses_project_dir(self):
        """workspace.working_dir in StartConversationRequest must equal project_dir.

        This is the root cause of the V1 hook-stop bug: if workspace.working_dir
        points to the sandbox mount root (/workspace/project) instead of the
        cloned repo (/workspace/project/<repo>), the agent's CWD is wrong and
        .openhands/hooks/on_stop.sh is not found.
        """
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace/project',
            selected_repository='OpenHands/software-agent-sdk',
        )

        assert (
            result.workspace.working_dir == '/workspace/project/software-agent-sdk'
        ), 'workspace.working_dir must point to the repo root, not the sandbox mount'

    @pytest.mark.asyncio
    async def test_build_request_no_repo_workspace_unchanged(self):
        """Without selected_repository, workspace.working_dir == sandbox working_dir."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace/project',
            selected_repository=None,
        )

        assert result.workspace.working_dir == '/workspace/project'

    @pytest.mark.asyncio
    async def test_search_app_conversations_with_sandbox_id_filter(self):
        """Test that search_app_conversations passes sandbox_id__eq to the info service.

        This verifies that the sandbox_id filter is correctly propagated through
        the service layer to the underlying info service.
        """
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationInfoPage,
        )

        # Create test data with different sandbox IDs
        sandbox_id_alpha = 'sandbox-alpha-123'
        sandbox_id_beta = 'sandbox-beta-456'

        conv_alpha = AppConversationInfo(
            id=uuid4(),
            created_by_user_id=None,
            sandbox_id=sandbox_id_alpha,
            title='Alpha Conversation',
        )
        conv_beta = AppConversationInfo(
            id=uuid4(),
            created_by_user_id=None,
            sandbox_id=sandbox_id_beta,
            title='Beta Conversation',
        )

        # Mock the info service to return filtered results based on sandbox_id__eq
        async def mock_search(sandbox_id__eq=None, **kwargs):
            if sandbox_id__eq == sandbox_id_alpha:
                return AppConversationInfoPage(items=[conv_alpha])
            elif sandbox_id__eq == sandbox_id_beta:
                return AppConversationInfoPage(items=[conv_beta])
            else:
                return AppConversationInfoPage(items=[conv_alpha, conv_beta])

        self.mock_app_conversation_info_service.search_app_conversation_info = (
            AsyncMock(side_effect=mock_search)
        )

        # Mock sandbox service to return running status for sandbox lookups
        self.mock_sandbox_service.batch_get_sandboxes = AsyncMock(return_value=[])

        # Test filtering by sandbox_id_alpha
        result = await self.service.search_app_conversations(
            sandbox_id__eq=sandbox_id_alpha
        )

        # Verify the info service was called with the correct sandbox_id__eq
        self.mock_app_conversation_info_service.search_app_conversation_info.assert_called()
        call_kwargs = self.mock_app_conversation_info_service.search_app_conversation_info.call_args[
            1
        ]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id_alpha

        # Verify only alpha conversation is returned
        assert len(result.items) == 1
        assert result.items[0].sandbox_id == sandbox_id_alpha

    @pytest.mark.asyncio
    async def test_count_app_conversations_with_sandbox_id_filter(self):
        """Test that count_app_conversations passes sandbox_id__eq to the info service.

        This verifies that the sandbox_id filter is correctly propagated through
        the service layer to the underlying info service for count operations.
        """
        sandbox_id = 'sandbox-count-test-789'

        # Mock the info service to return count based on sandbox_id__eq
        async def mock_count(sandbox_id__eq=None, **kwargs):
            if sandbox_id__eq == sandbox_id:
                return 3  # 3 conversations match this sandbox
            else:
                return 10  # 10 total conversations

        self.mock_app_conversation_info_service.count_app_conversation_info = AsyncMock(
            side_effect=mock_count
        )

        # Test counting with sandbox_id filter
        result = await self.service.count_app_conversations(sandbox_id__eq=sandbox_id)

        # Verify the info service was called with the correct sandbox_id__eq
        self.mock_app_conversation_info_service.count_app_conversation_info.assert_called_once()
        call_kwargs = self.mock_app_conversation_info_service.count_app_conversation_info.call_args[
            1
        ]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id

        # Verify filtered count is returned
        assert result == 3

    @pytest.mark.asyncio
    async def test_search_app_conversations_sandbox_id_filter_returns_empty(self):
        """Test that search with non-matching sandbox_id returns empty results."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationInfoPage,
        )

        # Mock the info service to return empty for non-matching sandbox
        self.mock_app_conversation_info_service.search_app_conversation_info = (
            AsyncMock(return_value=AppConversationInfoPage(items=[]))
        )
        self.mock_sandbox_service.batch_get_sandboxes = AsyncMock(return_value=[])

        # Test filtering by non-existent sandbox_id
        result = await self.service.search_app_conversations(
            sandbox_id__eq='non-existent-sandbox'
        )

        # Verify empty results
        assert len(result.items) == 0

    @pytest.mark.parametrize(
        'launch, requirement',
        [('persona', 'an Agent Profile persona'), ('acp', 'an ACP agent')],
    )
    @pytest.mark.asyncio
    async def test_old_runtime_rejects_launches_it_cannot_honor(
        self, launch, requirement
    ):
        """An agent-server below the floor drops a persona silently and rejects
        the ACP settings transport, so those launches fail with the upgrade error."""
        response = Mock()
        response.json.return_value = {'sdk_version': '1.50.1'}
        self.mock_httpx_client.get = AsyncMock(return_value=response)
        agent_settings = (
            ACPAgentSettings(acp_server='codex')
            if launch == 'acp'
            else self.mock_user.agent_settings.model_copy(
                update={'persona': 'Review only.'}
            )
        )

        with pytest.raises(SandboxError, match=f'to launch {requirement}'):
            await LiveStatusAppConversationService._ensure_profile_runtime(
                self.service, 'http://sandbox', 'session-key', agent_settings
            )

    @pytest.mark.parametrize('version', ['1.50.1', '1.53.0', 'unknown', None])
    @pytest.mark.asyncio
    async def test_old_runtime_lets_an_ordinary_launch_proceed(self, version):
        """Everything else a launch sends is honored by an old agent-server, so
        the start goes ahead instead of stranding the sandbox after an image bump."""
        response = Mock()
        response.json.return_value = {
            'sdk_version': version,
            'usable_tools': ['browser_tool_set'],
        }
        self.mock_httpx_client.get = AsyncMock(return_value=response)

        runtime = await LiveStatusAppConversationService._ensure_profile_runtime(
            self.service,
            'http://sandbox',
            'session-key',
            self.mock_user.agent_settings,
        )

        assert runtime.browser_available is True
        assert runtime.sdk_version == (version if isinstance(version, str) else None)

    @pytest.mark.parametrize('usable_tools', [[], ['terminal'], ['browser_tool_set']])
    @pytest.mark.asyncio
    async def test_current_runtime_accepts_the_settings_contract(self, usable_tools):
        response = Mock()
        response.json.return_value = {
            'sdk_version': '1.54.0',
            'usable_tools': usable_tools,
        }
        self.mock_httpx_client.get = AsyncMock(return_value=response)
        runtime = await LiveStatusAppConversationService._ensure_profile_runtime(
            self.service,
            'http://sandbox',
            'session-key',
            self.mock_user.agent_settings,
        )
        assert runtime.browser_available == ('browser_tool_set' in usable_tools)
        assert runtime.sdk_version == '1.54.0'
        self.mock_httpx_client.get.assert_awaited_once_with(
            'http://sandbox/server_info',
            headers={'X-Session-API-Key': 'session-key'},
            timeout=30,
        )

    @pytest.mark.parametrize('override', [False, True])
    def test_child_conversation_keeps_parent_profile_unless_overridden(self, override):
        from openhands.sdk.profiles import LaunchedAgentProfile

        parent_id, explicit_id = uuid4(), uuid4()
        parent = Mock(spec=AppConversationInfo)
        parent.launched_agent_profile = LaunchedAgentProfile(
            agent_profile_id=parent_id,
            revision=2,
        )
        parent.selected_repository = parent.selected_branch = parent.git_provider = None
        parent.git_provider_id = None
        parent.additional_repositories = []
        parent.llm_model = 'parent-model'
        request = AppConversationStartRequest(
            sandbox_id=str(uuid4()),
            agent_profile_id=str(explicit_id) if override else None,
        )
        self.service._inherit_configuration_from_parent(request, parent)
        assert request.agent_profile_id == str(explicit_id if override else parent_id)

        assert request.llm_model == (None if override else 'parent-model')

    @pytest.mark.asyncio
    async def test_profile_launch_preserves_context_on_native_agent_wire(self):
        settings = OpenHandsAgentSettings(
            llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
            tools=[],
            persona='Review only.',
            agent_context=AgentContext(system_message_suffix='PROFILE_SUFFIX'),
        )
        result = await self._build_request_with_agent_settings(settings)
        assert result.agent_settings is None
        agent = result.agent
        assert agent.persona == 'Review only.'
        assert agent.tools == []
        assert agent.agent_context.system_message_suffix.startswith('PROFILE_SUFFIX')
        assert agent.agent_context.secrets is None
        assert settings.tools == []

    @pytest.mark.parametrize('browser_available', [False, True])
    @pytest.mark.parametrize('tools', [None, [], [Tool(name='browser_tool_set')]])
    @pytest.mark.asyncio
    async def test_native_launch_respects_runtime_browser_capability(
        self, browser_available, tools
    ):
        result = await self._build_request_with_agent_settings(
            OpenHandsAgentSettings(
                llm={'model': 'gpt-4', 'api_key': 'test-key'}, tools=tools
            ),
            browser_available=browser_available,
        )
        names = {tool.name for tool in _runtime_agent(result).tools}
        assert ('browser_tool_set' in names) == (browser_available and tools != [])


class TestPluginHandling:
    """Test cases for plugin-related functionality in LiveStatusAppConversationService."""

    def setup_method(self):
        """Set up test fixtures."""
        # Create mock dependencies
        self.mock_user_context = Mock(spec=UserContext)
        self.mock_user_auth = Mock()
        self.mock_user_context.user_auth = self.mock_user_auth
        self.mock_user_context.get_user_email = AsyncMock(return_value=None)
        self.mock_jwt_service = Mock()
        self.mock_sandbox_service = Mock()
        self.mock_sandbox_spec_service = Mock()
        self.mock_sandbox_spec_service.is_sandbox_spec_accessible = AsyncMock(
            return_value=True
        )
        self.mock_app_conversation_info_service = Mock()
        self.mock_app_conversation_start_task_service = Mock()
        self.mock_event_callback_service = Mock()
        self.mock_event_service = Mock()
        self.mock_httpx_client = Mock()
        self.mock_pending_message_service = Mock()

        # Create service instance
        self.service = LiveStatusAppConversationService(
            init_git_in_empty_workspace=True,
            user_context=self.mock_user_context,
            app_conversation_info_service=self.mock_app_conversation_info_service,
            app_conversation_start_task_service=self.mock_app_conversation_start_task_service,
            event_callback_service=self.mock_event_callback_service,
            event_service=self.mock_event_service,
            sandbox_service=self.mock_sandbox_service,
            sandbox_spec_service=self.mock_sandbox_spec_service,
            jwt_service=self.mock_jwt_service,
            pending_message_service=self.mock_pending_message_service,
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=20,
            httpx_client=self.mock_httpx_client,
            web_url='https://test.example.com',
            openhands_provider_base_url='https://provider.example.com',
            access_token_hard_timeout=None,
            app_mode='test',
        )

        # Mock user info
        self.mock_user = _TestUserInfo(
            id='test_user_123',
            llm_model='gpt-4',
            llm_base_url='https://api.openai.com/v1',
            llm_api_key='test_api_key',
            confirmation_mode=False,
            search_api_key=None,
            mcp_config=None,
            security_analyzer=None,
        )

        # Mock sandbox
        self.mock_sandbox = Mock(spec=SandboxInfo)
        self.mock_sandbox.id = uuid4()
        self.mock_sandbox.status = SandboxStatus.RUNNING

    def test_construct_initial_message_with_plugin_params_no_plugins(self):
        """Test _construct_initial_message_with_plugin_params with no plugins returns original message."""
        from openhands.agent_server.models import SendMessageRequest, TextContent

        # Test with None initial message and None plugins
        result = self.service._construct_initial_message_with_plugin_params(None, None)
        assert result is None

        # Test with None initial message and empty plugins list
        result = self.service._construct_initial_message_with_plugin_params(None, [])
        assert result is None

        # Test with initial message but None plugins
        initial_msg = SendMessageRequest(content=[TextContent(text='Hello world')])
        result = self.service._construct_initial_message_with_plugin_params(
            initial_msg, None
        )
        assert result is initial_msg

    def test_construct_initial_message_with_plugin_params_no_params(self):
        """Test _construct_initial_message_with_plugin_params with plugins but no parameters."""
        from openhands.agent_server.models import SendMessageRequest, TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        # Plugin with no parameters
        plugins = [PluginSpec(source='github:owner/repo')]

        # Test with None initial message
        result = self.service._construct_initial_message_with_plugin_params(
            None, plugins
        )
        assert result is None

        # Test with initial message
        initial_msg = SendMessageRequest(content=[TextContent(text='Hello world')])
        result = self.service._construct_initial_message_with_plugin_params(
            initial_msg, plugins
        )
        assert result is initial_msg

    def test_construct_initial_message_with_plugin_params_creates_new_message(self):
        """Test _construct_initial_message_with_plugin_params creates message when no initial message."""
        from openhands.agent_server.models import TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugins = [
            PluginSpec(
                source='github:owner/repo',
                parameters={'api_key': 'test123', 'debug': True},
            )
        ]

        result = self.service._construct_initial_message_with_plugin_params(
            None, plugins
        )

        assert result is not None
        assert len(result.content) == 1
        assert isinstance(result.content[0], TextContent)
        assert 'Plugin Configuration Parameters:' in result.content[0].text
        assert '- api_key: test123' in result.content[0].text
        assert '- debug: True' in result.content[0].text
        assert result.run is True

    def test_construct_initial_message_with_plugin_params_appends_to_message(self):
        """Test _construct_initial_message_with_plugin_params appends to existing message."""
        from openhands.agent_server.models import SendMessageRequest, TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        initial_msg = SendMessageRequest(
            content=[TextContent(text='Please analyze this codebase')],
            run=False,
        )
        plugins = [
            PluginSpec(
                source='github:owner/repo',
                ref='v1.0.0',
                parameters={'target_dir': '/src', 'verbose': True},
            )
        ]

        result = self.service._construct_initial_message_with_plugin_params(
            initial_msg, plugins
        )

        assert result is not None
        assert len(result.content) == 1
        text = result.content[0].text
        assert text.startswith('Please analyze this codebase')
        assert 'Plugin Configuration Parameters:' in text
        assert '- target_dir: /src' in text
        assert '- verbose: True' in text
        assert result.run is False

    def test_construct_initial_message_with_plugin_params_preserves_role(self):
        """Test _construct_initial_message_with_plugin_params preserves message role."""
        from openhands.agent_server.models import SendMessageRequest, TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        initial_msg = SendMessageRequest(
            role='system',
            content=[TextContent(text='System message')],
        )
        plugins = [PluginSpec(source='github:owner/repo', parameters={'key': 'value'})]

        result = self.service._construct_initial_message_with_plugin_params(
            initial_msg, plugins
        )

        assert result is not None
        assert result.role == 'system'

    def test_construct_initial_message_with_plugin_params_empty_content(self):
        """Test _construct_initial_message_with_plugin_params handles empty content list."""
        from openhands.agent_server.models import SendMessageRequest, TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        initial_msg = SendMessageRequest(content=[])
        plugins = [PluginSpec(source='github:owner/repo', parameters={'key': 'value'})]

        result = self.service._construct_initial_message_with_plugin_params(
            initial_msg, plugins
        )

        assert result is not None
        assert len(result.content) == 1
        assert isinstance(result.content[0], TextContent)
        assert 'Plugin Configuration Parameters:' in result.content[0].text

    def test_construct_initial_message_with_multiple_plugins(self):
        """Test _construct_initial_message_with_plugin_params handles multiple plugins."""
        from openhands.agent_server.models import TextContent
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugins = [
            PluginSpec(
                source='github:owner/plugin1',
                parameters={'key1': 'value1'},
            ),
            PluginSpec(
                source='github:owner/plugin2',
                parameters={'key2': 'value2'},
            ),
        ]

        result = self.service._construct_initial_message_with_plugin_params(
            None, plugins
        )

        assert result is not None
        assert len(result.content) == 1
        assert isinstance(result.content[0], TextContent)
        text = result.content[0].text
        assert 'Plugin Configuration Parameters:' in text
        # Multiple plugins should show grouped by plugin name
        assert 'plugin1' in text
        assert 'plugin2' in text
        assert 'key1: value1' in text
        assert 'key2: value2' in text

    @pytest.mark.asyncio
    async def test_build_request_with_plugins(self):
        """Plugins are converted to PluginSource and included in the request."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        plugins = [
            PluginSpec(
                source='github:owner/my-plugin',
                ref='v1.0.0',
                parameters={'api_key': 'test123'},
            )
        ]

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace',
            plugins=plugins,
        )

        assert isinstance(result, StartConversationRequest)
        assert result.plugins is not None
        assert len(result.plugins) == 1
        assert result.plugins[0].source == 'github:owner/my-plugin'
        assert result.plugins[0].ref == 'v1.0.0'
        # Plugin params are folded into the initial message
        assert result.initial_message is not None
        assert (
            'Plugin Configuration Parameters:' in result.initial_message.content[0].text
        )
        assert '- api_key: test123' in result.initial_message.content[0].text

    @pytest.mark.asyncio
    async def test_resolve_registered_marketplaces_uses_shared_resolver(self):
        """Conversation start composes marketplaces through the shared resolver."""
        from openhands.app_server.settings.settings_models import (
            MarketplaceRegistration,
        )

        # Arrange
        marketplaces = [
            MarketplaceRegistration(
                name='team', source='github:owner/plugins', auto_load=True
            )
        ]

        # Act
        with patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.'
            'resolve_registered_marketplaces',
            AsyncMock(return_value=marketplaces),
        ) as mock_resolve:
            result = await self.service._resolve_registered_marketplaces(self.mock_user)

        # Assert
        mock_resolve.assert_awaited_once_with(self.mock_user_context, self.mock_user)
        assert result == marketplaces

    @pytest.mark.asyncio
    async def test_build_request_includes_registered_marketplaces_in_agent_context(
        self,
    ):
        """Registered marketplaces are available to runtime plugin loading."""
        from openhands.app_server.settings.settings_models import (
            MarketplaceRegistration,
        )

        self.mock_user_context.get_user_info.return_value = self.mock_user
        self.service._resolve_registered_marketplaces = AsyncMock(
            return_value=[
                MarketplaceRegistration(
                    name='team',
                    source='github:owner/plugins',
                    auto_load=True,
                )
            ]
        )
        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))
        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace',
        )

        assert _runtime_agent(result).agent_context is not None
        assert [
            marketplace.name
            for marketplace in _runtime_agent(
                result
            ).agent_context.registered_marketplaces
        ] == ['team']
        assert _runtime_agent(result).agent_context.registered_marketplaces[
            0
        ].source == ('github:owner/plugins')
        serialized = result.model_dump(mode='json', context={'expose_secrets': True})
        assert (
            serialized['agent']['agent_context']['registered_marketplaces'][0]['name']
            == 'team'
        )

    @pytest.mark.asyncio
    async def test_build_request_without_plugins(self):
        """Without plugins, result.plugins is None."""
        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace',
        )

        assert isinstance(result, StartConversationRequest)
        assert result.plugins is None

    @pytest.mark.asyncio
    async def test_build_request_plugin_with_repo_path(self):
        """repo_path is propagated through to PluginSource."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        plugins = [
            PluginSpec(
                source='github:owner/marketplace-repo',
                ref='main',
                repo_path='plugins/city-weather',
            )
        ]

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace',
            plugins=plugins,
        )

        assert result.plugins is not None
        assert len(result.plugins) == 1
        assert result.plugins[0].source == 'github:owner/marketplace-repo'
        assert result.plugins[0].ref == 'main'
        assert result.plugins[0].repo_path == 'plugins/city-weather'

    @pytest.mark.asyncio
    async def test_build_request_multiple_plugins(self):
        """Multiple plugins are all converted correctly."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        self.mock_user_context.get_user_info.return_value = self.mock_user

        real_llm = LLM(model='gpt-4', api_key=SecretStr('test-key'))

        self.service._setup_secrets_for_git_providers = AsyncMock(return_value={})
        self.service._configure_llm_and_mcp = AsyncMock(return_value=(real_llm, {}))

        plugins = [
            PluginSpec(source='github:owner/security-plugin', ref='v2.0.0'),
            PluginSpec(
                source='github:owner/monorepo',
                repo_path='plugins/logging',
            ),
            PluginSpec(source='/local/path/to/plugin'),
        ]

        result = await self.service._build_start_conversation_request_for_user(
            user=self.mock_user,
            sandbox=self.mock_sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            system_message_suffix=None,
            git_provider=None,
            working_dir='/workspace',
            plugins=plugins,
        )

        assert result.plugins is not None
        assert len(result.plugins) == 3
        assert result.plugins[0].source == 'github:owner/security-plugin'
        assert result.plugins[0].ref == 'v2.0.0'
        assert result.plugins[1].source == 'github:owner/monorepo'
        assert result.plugins[1].repo_path == 'plugins/logging'
        assert result.plugins[2].source == '/local/path/to/plugin'


class TestPluginSpecModel:
    """Test cases for the PluginSpec model."""

    def test_plugin_spec_with_all_fields(self):
        """Test PluginSpec with all fields provided."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(
            source='github:owner/repo',
            ref='v1.0.0',
            repo_path='plugins/my-plugin',
            parameters={'key1': 'value1', 'key2': 123, 'key3': True},
        )

        assert plugin.source == 'github:owner/repo'
        assert plugin.ref == 'v1.0.0'
        assert plugin.repo_path == 'plugins/my-plugin'
        assert plugin.parameters == {'key1': 'value1', 'key2': 123, 'key3': True}

    def test_plugin_spec_with_only_source(self):
        """Test PluginSpec with only source provided."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='https://github.com/owner/repo.git')

        assert plugin.source == 'https://github.com/owner/repo.git'
        assert plugin.ref is None
        assert plugin.repo_path is None
        assert plugin.parameters is None

    def test_plugin_spec_serialization(self):
        """Test PluginSpec serialization to JSON."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(
            source='github:owner/repo',
            ref='main',
            repo_path='plugins/my-plugin',
            parameters={'debug': True},
        )

        json_data = plugin.model_dump()
        assert json_data == {
            'source': 'github:owner/repo',
            'ref': 'main',
            'repo_path': 'plugins/my-plugin',
            'parameters': {'debug': True},
        }

    def test_plugin_spec_deserialization(self):
        """Test PluginSpec deserialization from dict."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        data = {
            'source': 'github:owner/repo',
            'ref': 'v2.0.0',
            'repo_path': 'plugins/weather',
            'parameters': {'timeout': 30},
        }

        plugin = PluginSpec.model_validate(data)

        assert plugin.source == 'github:owner/repo'
        assert plugin.ref == 'v2.0.0'
        assert plugin.repo_path == 'plugins/weather'
        assert plugin.parameters == {'timeout': 30}

    def test_plugin_spec_display_name_github_format(self):
        """Test display_name extracts repo name from github:owner/repo format."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='github:owner/my-plugin')
        assert plugin.display_name == 'my-plugin'

    def test_plugin_spec_display_name_git_url(self):
        """Test display_name extracts repo name from git URL."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='https://github.com/owner/repo.git')
        assert plugin.display_name == 'repo.git'

    def test_plugin_spec_display_name_local_path(self):
        """Test display_name extracts directory name from local path."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='/local/path/to/plugin')
        assert plugin.display_name == 'plugin'

    def test_plugin_spec_display_name_no_slash(self):
        """Test display_name returns source as-is when no slash present."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='local-plugin')
        assert plugin.display_name == 'local-plugin'

    def test_plugin_spec_format_params_as_text(self):
        """Test format_params_as_text formats parameters as text."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(
            source='github:owner/repo',
            parameters={'key1': 'value1', 'key2': 123},
        )

        result = plugin.format_params_as_text()
        assert result == '- key1: value1\n- key2: 123'

    def test_plugin_spec_format_params_as_text_with_indent(self):
        """Test format_params_as_text with custom indent."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(
            source='github:owner/repo',
            parameters={'debug': True},
        )

        result = plugin.format_params_as_text(indent='  ')
        assert result == '  - debug: True'

    def test_plugin_spec_format_params_as_text_no_params(self):
        """Test format_params_as_text returns None when no parameters."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        plugin = PluginSpec(source='github:owner/repo')
        assert plugin.format_params_as_text() is None

    def test_plugin_spec_inherits_repo_path_validation(self):
        """Test PluginSpec inherits validation from SDK's PluginSource."""
        import pytest

        from openhands.app_server.app_conversation.app_conversation_models import (
            PluginSpec,
        )

        # Should reject absolute paths
        with pytest.raises(ValueError, match='must be relative'):
            PluginSpec(source='github:owner/repo', repo_path='/absolute/path')

        # Should reject parent traversal
        with pytest.raises(ValueError, match="cannot contain '..'"):
            PluginSpec(source='github:owner/repo', repo_path='../parent/path')


class TestAppConversationStartRequestWithPlugins:
    """Test cases for AppConversationStartRequest with plugins field."""

    def test_start_request_with_plugins(self):
        """Test AppConversationStartRequest with plugins field."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
            PluginSpec,
        )

        plugins = [
            PluginSpec(
                source='github:owner/my-plugin',
                ref='v1.0.0',
                parameters={'api_key': 'test'},
            )
        ]

        request = AppConversationStartRequest(
            title='Test conversation',
            plugins=plugins,
        )

        assert request.plugins is not None
        assert len(request.plugins) == 1
        assert request.plugins[0].source == 'github:owner/my-plugin'
        assert request.plugins[0].ref == 'v1.0.0'
        assert request.plugins[0].parameters == {'api_key': 'test'}

    def test_start_request_without_plugins(self):
        """Test AppConversationStartRequest without plugins field (backwards compatible)."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
        )

        request = AppConversationStartRequest(
            title='Test conversation',
        )

        assert request.plugins is None

    def test_start_request_serialization_with_plugins(self):
        """Test AppConversationStartRequest serialization includes plugins."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
            PluginSpec,
        )

        plugins = [PluginSpec(source='github:owner/repo')]
        request = AppConversationStartRequest(plugins=plugins)

        json_data = request.model_dump()

        assert 'plugins' in json_data
        assert len(json_data['plugins']) == 1
        assert json_data['plugins'][0]['source'] == 'github:owner/repo'

    def test_start_request_deserialization_with_plugins(self):
        """Test AppConversationStartRequest deserialization from JSON with plugins."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
        )

        data = {
            'title': 'Test',
            'plugins': [
                {
                    'source': 'github:owner/plugin',
                    'ref': 'main',
                    'parameters': {'key': 'value'},
                },
            ],
        }

        request = AppConversationStartRequest.model_validate(data)

        assert request.plugins is not None
        assert len(request.plugins) == 1
        assert request.plugins[0].source == 'github:owner/plugin'
        assert request.plugins[0].ref == 'main'
        assert request.plugins[0].parameters == {'key': 'value'}

    def test_start_request_with_multiple_plugins(self):
        """Test AppConversationStartRequest with multiple plugins."""
        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationStartRequest,
            PluginSpec,
        )

        plugins = [
            PluginSpec(source='github:owner/plugin1', ref='v1.0.0'),
            PluginSpec(source='github:owner/plugin2', repo_path='plugins/sub'),
            PluginSpec(source='/local/path'),
        ]

        request = AppConversationStartRequest(
            title='Test conversation',
            plugins=plugins,
        )

        assert request.plugins is not None
        assert len(request.plugins) == 3
        assert request.plugins[0].source == 'github:owner/plugin1'
        assert request.plugins[1].repo_path == 'plugins/sub'
        assert request.plugins[2].source == '/local/path'


class TestLoadHooksFromWorkspace:
    """Test cases for _load_hooks_from_workspace method."""

    def setup_method(self):
        """Set up test fixtures."""
        # Create mock dependencies
        self.mock_user_context = Mock(spec=UserContext)
        self.mock_jwt_service = Mock()
        self.mock_sandbox_service = Mock()
        self.mock_sandbox_spec_service = Mock()
        self.mock_sandbox_spec_service.is_sandbox_spec_accessible = AsyncMock(
            return_value=True
        )
        self.mock_app_conversation_info_service = Mock()
        self.mock_app_conversation_start_task_service = Mock()
        self.mock_event_callback_service = Mock()
        self.mock_event_service = Mock()
        self.mock_httpx_client = AsyncMock()
        self.mock_pending_message_service = Mock()

        # Create service instance
        self.service = LiveStatusAppConversationService(
            init_git_in_empty_workspace=True,
            user_context=self.mock_user_context,
            app_conversation_info_service=self.mock_app_conversation_info_service,
            app_conversation_start_task_service=self.mock_app_conversation_start_task_service,
            event_callback_service=self.mock_event_callback_service,
            event_service=self.mock_event_service,
            sandbox_service=self.mock_sandbox_service,
            sandbox_spec_service=self.mock_sandbox_spec_service,
            jwt_service=self.mock_jwt_service,
            pending_message_service=self.mock_pending_message_service,
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=20,
            httpx_client=self.mock_httpx_client,
            web_url='https://test.example.com',
            openhands_provider_base_url='https://provider.example.com',
            access_token_hard_timeout=None,
            app_mode='test',
        )

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_success(self):
        """Test loading hooks from workspace when hooks.json exists."""
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {'X-Session-API-Key': 'test-key'}

        hooks_response = {
            'hook_config': {
                'stop': [
                    {
                        'matcher': '*',
                        'hooks': [{'type': 'command', 'command': 'echo "stop hook"'}],
                    }
                ]
            }
        }
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = hooks_response
        mock_response.raise_for_status = Mock()

        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Act
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace, '/workspace'
        )

        # Assert
        assert result is not None
        assert not result.is_empty()
        self.mock_httpx_client.post.assert_called_once_with(
            'http://agent-server:8000/api/hooks',
            json={'project_dir': '/workspace'},
            headers={
                'Content-Type': 'application/json',
                'X-Session-API-Key': 'test-key',
            },
            timeout=30.0,
        )

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_file_not_found(self):
        """Test loading hooks when hooks.json does not exist."""
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {}

        # Agent server returns hook_config: None when file not found
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {'hook_config': None}
        mock_response.raise_for_status = Mock()

        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Act
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace, '/workspace'
        )

        # Assert
        assert result is None

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_empty_hooks(self):
        """Test loading hooks when hooks.json is empty or has no hooks."""
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {}

        # Agent server returns empty hook_config
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {'hook_config': {}}
        mock_response.raise_for_status = Mock()

        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Act
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace, '/workspace'
        )

        # Assert
        assert result is None

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_http_error(self):
        """Test loading hooks when HTTP request fails."""
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {}

        self.mock_httpx_client.post = AsyncMock(
            side_effect=Exception('Connection error')
        )

        # Act
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace, '/workspace'
        )

        # Assert
        assert result is None

    def test_get_project_dir_for_hooks_with_selected_repository(self):
        """Test get_project_dir_for_hooks with a selected repository."""
        from openhands.app_server.app_conversation.hook_loader import (
            get_project_dir_for_hooks,
        )

        result = get_project_dir_for_hooks(
            '/workspace/project',
            'OpenHands/software-agent-sdk',
        )
        assert result == '/workspace/project/software-agent-sdk'

    def test_get_project_dir_for_hooks_without_selected_repository(self):
        """Test get_project_dir_for_hooks without a selected repository."""
        from openhands.app_server.app_conversation.hook_loader import (
            get_project_dir_for_hooks,
        )

        result = get_project_dir_for_hooks('/workspace/project', None)
        assert result == '/workspace/project'

    def test_get_project_dir_for_hooks_with_empty_string(self):
        """Test get_project_dir_for_hooks with empty string repository."""
        from openhands.app_server.app_conversation.hook_loader import (
            get_project_dir_for_hooks,
        )

        # Empty string should be treated as no repository
        result = get_project_dir_for_hooks('/workspace/project', '')
        assert result == '/workspace/project'

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_with_project_dir(self):
        """Test loading hooks with a pre-resolved project_dir.

        The caller is responsible for computing the project_dir (which
        already includes the repo name when a repo is selected).
        _load_hooks_from_workspace should use the project_dir as-is.
        """
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {'X-Session-API-Key': 'test-key'}

        hooks_response = {
            'hook_config': {
                'stop': [
                    {
                        'matcher': '*',
                        'hooks': [{'type': 'command', 'command': 'echo "stop hook"'}],
                    }
                ]
            }
        }
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = hooks_response
        mock_response.raise_for_status = Mock()

        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Act - project_dir already includes repo name
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace,
            '/workspace/project/software-agent-sdk',
        )

        # Assert
        assert result is not None
        assert not result.is_empty()
        # The project_dir should be passed as-is without doubling
        self.mock_httpx_client.post.assert_called_once_with(
            'http://agent-server:8000/api/hooks',
            json={'project_dir': '/workspace/project/software-agent-sdk'},
            headers={
                'Content-Type': 'application/json',
                'X-Session-API-Key': 'test-key',
            },
            timeout=30.0,
        )

    @pytest.mark.asyncio
    async def test_load_hooks_from_workspace_base_dir(self):
        """Test loading hooks with a base workspace directory (no repo selected)."""
        # Arrange
        mock_remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        mock_remote_workspace.host = 'http://agent-server:8000'
        mock_remote_workspace._headers = {'X-Session-API-Key': 'test-key'}

        hooks_response = {
            'hook_config': {
                'stop': [
                    {
                        'matcher': '*',
                        'hooks': [{'type': 'command', 'command': 'echo "stop hook"'}],
                    }
                ]
            }
        }
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = hooks_response
        mock_response.raise_for_status = Mock()

        self.mock_httpx_client.post = AsyncMock(return_value=mock_response)

        # Act - no repo selected, project_dir is base working_dir
        result = await self.service._load_hooks_from_workspace(
            mock_remote_workspace,
            '/workspace/project',
        )

        # Assert
        assert result is not None
        self.mock_httpx_client.post.assert_called_once_with(
            'http://agent-server:8000/api/hooks',
            json={'project_dir': '/workspace/project'},
            headers={
                'Content-Type': 'application/json',
                'X-Session-API-Key': 'test-key',
            },
            timeout=30.0,
        )


class TestAgentKindConversationUrl:
    """Regression tests for conversation_url / live-status route dispatch.

    Both LLM and ACP conversations are served by the unified
    ``/api/conversations`` endpoint (the SDK's ``AgentBase`` discriminated
    union accepts both ``Agent`` and ``ACPAgent`` payloads on that route).
    Getting this wrong would make ACP conversations look stuck on "Loading"
    because the frontend polls the wrong route and 404s.
    """

    @pytest.mark.parametrize('agent_kind', ['openhands', 'acp'])
    def test_build_conversation_url_uses_unified_path(self, agent_kind):
        from uuid import UUID

        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationInfo,
        )
        from openhands.app_server.sandbox.sandbox_models import (
            AGENT_SERVER,
            ExposedUrl,
            SandboxInfo,
            SandboxStatus,
        )

        # Instantiate a stripped service (no deps needed for _build_conversation).
        service = LiveStatusAppConversationService.__new__(
            LiveStatusAppConversationService
        )

        info = AppConversationInfo(
            id=UUID('11111111-1111-1111-1111-111111111111'),
            created_by_user_id=None,
            sandbox_id='sandbox-a',
            agent_kind=agent_kind,
        )
        sandbox = SandboxInfo(
            id='sandbox-a',
            created_by_user_id=None,
            sandbox_spec_id='spec',
            status=SandboxStatus.RUNNING,
            session_api_key='sk',
            exposed_urls=[
                ExposedUrl(name=AGENT_SERVER, url='http://localhost:8000', port=8000),
            ],
        )
        result = service._build_conversation(info, sandbox, None)
        assert result is not None
        assert result.conversation_url == (
            'http://localhost:8000/api/conversations/11111111111111111111111111111111'
        )


class TestBuildConversationAcpModels:
    """``AppConversation`` surfaces the models the live ACP session reported.

    The SDK registry stopped carrying curated per-provider model lists in
    1.59.0; the chat model picker reads these fields instead.
    """

    def _info(self):
        from uuid import UUID

        from openhands.app_server.app_conversation.app_conversation_models import (
            AppConversationInfo,
        )

        return AppConversationInfo(
            id=UUID('11111111-1111-1111-1111-111111111111'),
            created_by_user_id=None,
            sandbox_id='sandbox-a',
            agent_kind='acp',
        )

    def test_surfaces_the_models_the_session_reported(self):
        from openhands.sdk.agent.acp_models import ACPModelInfo
        from openhands.sdk.conversation import ConversationExecutionStatus

        service = LiveStatusAppConversationService.__new__(
            LiveStatusAppConversationService
        )
        conversation_info = SimpleNamespace(
            execution_status=ConversationExecutionStatus.IDLE,
            available_models=[
                ACPModelInfo(model_id='gpt-5.6-sol', name='GPT-5.6 Sol'),
                ACPModelInfo(model_id='gpt-6-astra', name=None),
            ],
            supports_runtime_model_switch=True,
        )

        result = service._build_conversation(self._info(), None, conversation_info)

        assert result is not None
        assert [m.model_id for m in result.acp_available_models] == [
            'gpt-5.6-sol',
            'gpt-6-astra',
        ]
        assert result.acp_supports_runtime_model_switch is True

    def test_reports_no_models_without_a_live_session(self):
        service = LiveStatusAppConversationService.__new__(
            LiveStatusAppConversationService
        )

        result = service._build_conversation(self._info(), None, None)

        assert result is not None
        assert result.acp_available_models == []
        assert result.acp_supports_runtime_model_switch is False


class TestBuildAcpStartConversationRequestSecrets:
    """Tests for secret injection in ``_build_acp_start_conversation_request``.

    Secrets from the Secrets panel and git provider tokens flow through
    ``request.secrets`` as the sole canonical channel.  ``llm.api_key`` is
    never read for ACP (the CLI subprocess handles its own LLM calls).
    """

    @pytest.fixture
    def service(self):
        mock_user_context = Mock(spec=UserContext)
        return LiveStatusAppConversationService(
            init_git_in_empty_workspace=True,
            user_context=mock_user_context,
            app_conversation_info_service=Mock(),
            app_conversation_start_task_service=Mock(),
            event_callback_service=Mock(),
            event_service=Mock(),
            sandbox_service=Mock(),
            sandbox_spec_service=Mock(),
            jwt_service=Mock(),
            pending_message_service=Mock(),
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=20,
            httpx_client=Mock(),
            web_url=None,
            openhands_provider_base_url=None,
            access_token_hard_timeout=None,
            app_mode='test',
        )

    def _make_acp_user(
        self, acp_server='claude-code', context_secrets=None, legacy_llm_api_key=None
    ):
        try:
            from openhands.sdk.settings import (
                ACPAgentSettings,  # type: ignore[attr-defined]
            )
        except ImportError:
            pytest.skip('ACPAgentSettings not available in this SDK build')

        user = _TestUserInfo(
            id='user1',
            llm_model='',
            llm_base_url=None,
            llm_api_key=None,
            sandbox_grouping_strategy=SandboxGroupingStrategy.ADD_TO_ANY,
            confirmation_mode=False,
            security_analyzer=None,
            search_api_key=None,
            mcp_config=None,
            disabled_skills=[],
        )
        agent_context = (
            AgentContext(secrets=context_secrets) if context_secrets else None
        )
        if legacy_llm_api_key:
            # A row stored before SDK 1.51 still carries the ACP ``llm`` and its
            # key; the persisted loader drops it.
            user.agent_settings = _load_persisted_agent_settings(
                {
                    'schema_version': 6,
                    'agent_kind': 'acp',
                    'acp_server': acp_server,
                    'llm': {
                        'model': 'claude-sonnet-4-5',
                        'api_key': legacy_llm_api_key,
                    },
                }
            )
            return user
        user.agent_settings = ACPAgentSettings(
            acp_server=acp_server,  # type: ignore[arg-type]
            agent_context=agent_context,
        )
        return user

    def _call_build(
        self,
        service,
        user,
        tmp_path,
        *,
        secrets=None,
        git_provider=None,
        selected_repository=None,
        selected_branch=None,
        remote_workspace=None,
        registered_marketplaces=None,
        request_observability_metadata=None,
        request_observability_tags=None,
        request_observability_span_name=None,
        user_email=None,
        azure_devops_access_token=None,
        provider_connections=None,
    ):
        """Wire user_context and call _build_acp_start_conversation_request."""
        service.user_context.get_user_info = AsyncMock(return_value=user)
        service.user_context.get_user_email = AsyncMock(return_value=user_email)
        service.user_context.get_secrets = AsyncMock(return_value=secrets or {})
        service.user_context.get_provider_tokens = AsyncMock(return_value=None)
        service.user_context.get_provider_connections = AsyncMock(
            return_value=provider_connections or ProviderConnections()
        )
        sandbox = Mock(spec=SandboxInfo)
        return service._build_acp_start_conversation_request(
            user=user,
            sandbox=sandbox,
            conversation_id=uuid4(),
            initial_message=None,
            working_dir=str(tmp_path),
            git_provider=git_provider,
            selected_repository=selected_repository,
            selected_branch=selected_branch,
            remote_workspace=remote_workspace,
            registered_marketplaces=registered_marketplaces,
            plugins=None,
            request_observability_metadata=request_observability_metadata,
            request_observability_tags=request_observability_tags,
            request_observability_span_name=request_observability_span_name,
            azure_devops_access_token=azure_devops_access_token,
        )

    @pytest.mark.asyncio
    async def test_acp_request_appends_azure_devops_context(self, service, tmp_path):
        """ACP agents get the same Azure DevOps context as the regular agent."""
        service.user_context.get_provider_handler = AsyncMock(
            return_value=_azure_devops_provider_handler(['contoso', 'fabrikam'])
        )
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            git_provider=ProviderType.AZURE_DEVOPS,
            selected_repository='contoso/web/app',
            azure_devops_access_token='header.payload.signature',
        )

        suffix = _runtime_agent(request).agent_context.system_message_suffix
        assert '<AZURE_DEVOPS_CONTEXT>' in suffix
        assert 'https://dev.azure.com/contoso/web/_git/app' in suffix
        assert 'organizations: `contoso`, `fabrikam`' in suffix
        assert 'use plain `git clone`' in suffix
        assert 'header.payload.signature' not in suffix

    @pytest.mark.asyncio
    async def test_secrets_passed_via_request_secrets(self, service, tmp_path):
        """Secrets are forwarded via request.secrets as SecretSource objects."""
        github_secret = StaticSecret(value=SecretStr('ghp_test123'))
        api_secret = StaticSecret(value=SecretStr('secret-value'))
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'GITHUB_TOKEN': github_secret, 'MY_API_KEY': api_secret},
        )

        assert request.secrets.get('GITHUB_TOKEN') is github_secret
        assert request.secrets.get('MY_API_KEY') is api_secret
        # Isolation is enabled regardless of whether secrets are present.
        assert _runtime_agent(request).acp_isolate_data_dir is True

    @pytest.mark.asyncio
    async def test_acp_request_passes_title_llm_profile(self, service, tmp_path):
        user = self._make_acp_user()
        profiles = LLMProfiles()
        profiles.save(
            'Titles',
            LLM(model='anthropic/claude-haiku-3-5', api_key=SecretStr('sk-titles')),
        )
        user.llm_profiles = profiles
        user.title_llm_profile = 'Titles'

        request = await self._call_build(service, user, tmp_path)

        assert request.title_llm_profile == 'Titles'

    @pytest.mark.asyncio
    async def test_acp_request_falls_back_to_active_title_profile(
        self, service, tmp_path
    ):
        """ACP agents have no OpenHands LLM to title with, so the active profile
        stays the fallback."""
        user = self._make_acp_user()
        profiles = LLMProfiles()
        profiles.save(
            'Default', LLM(model='openai/gpt-4o', api_key=SecretStr('sk-default'))
        )
        profiles.active = 'Default'
        user.llm_profiles = profiles

        request = await self._call_build(service, user, tmp_path)

        assert request.title_llm_profile == 'Default'

    @pytest.mark.asyncio
    @pytest.mark.parametrize('preferred', [True, False])
    async def test_acp_request_omits_keyless_title_profile(
        self, service, tmp_path, preferred
    ):
        """A profile with no key would 401 every title call in the sandbox (the
        user authenticates Claude Code with a token, not an API key), so it is
        not sent; the agent-server then titles from the first message."""
        user = self._make_acp_user()
        profiles = LLMProfiles()
        profiles.save('Keyless', LLM(model='anthropic/claude-sonnet-4-5'))
        user.llm_profiles = profiles
        if preferred:
            user.title_llm_profile = 'Keyless'
        else:
            profiles.active = 'Keyless'

        request = await self._call_build(service, user, tmp_path)

        assert request.title_llm_profile is None

    @pytest.mark.asyncio
    async def test_acp_request_passes_title_profile_keyed_by_connection(
        self, service, tmp_path
    ):
        user = self._make_acp_user()
        profiles = LLMProfiles()
        profiles.save(
            'Linked',
            LLM(
                model='anthropic/claude-haiku-3-5', provider_connection_id='eval_proxy'
            ),
        )
        user.llm_profiles = profiles
        user.title_llm_profile = 'Linked'

        request = await self._call_build(
            service,
            user,
            tmp_path,
            provider_connections=_eval_proxy_connections(),
        )

        assert request.title_llm_profile == 'Linked'

    @pytest.mark.asyncio
    async def test_acp_request_includes_registered_marketplaces(
        self, service, tmp_path
    ):
        """ACP agents retain registered marketplaces for runtime plugin loading."""
        from openhands.app_server.settings.settings_models import (
            MarketplaceRegistration,
        )

        user = self._make_acp_user()
        marketplaces = [
            MarketplaceRegistration(
                name='team',
                source='github:owner/plugins',
                auto_load=True,
            )
        ]

        request = await self._call_build(
            service,
            user,
            tmp_path,
            registered_marketplaces=marketplaces,
        )

        assert _runtime_agent(request).agent_context is not None
        assert [
            marketplace.name
            for marketplace in _runtime_agent(
                request
            ).agent_context.registered_marketplaces
        ] == ['team']
        assert _runtime_agent(request).agent_context.registered_marketplaces[
            0
        ].source == ('github:owner/plugins')

    @pytest.mark.asyncio
    async def test_acp_request_uses_app_user_id_and_email_metadata(
        self, service, tmp_path
    ):
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            user_email='alice@example.com',
        )

        assert request.user_id == 'user1'
        assert request.observability_metadata['user_email'] == 'alice@example.com'

    @pytest.mark.asyncio
    async def test_lookup_secret_forwarded_as_source(self, service, tmp_path):
        """LookupSecrets from user_context are forwarded as-is."""
        lookup = LookupSecret(url='https://example.com/token', headers={})
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'GITHUB_TOKEN': lookup},
        )

        assert request.secrets.get('GITHUB_TOKEN') is lookup

    @pytest.mark.asyncio
    async def test_explicit_context_secret_preserved(self, service, tmp_path):
        """Explicit agent_context.secrets entries survive when secrets also present."""
        user = self._make_acp_user(context_secrets={'MY_TOKEN': 'explicit-override'})
        other_secret = StaticSecret(value=SecretStr('other-value'))

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'OTHER': other_secret},
        )

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert agent_ctx_secrets.get('MY_TOKEN') == 'explicit-override'
        assert request.secrets.get('OTHER') is other_secret

    @pytest.mark.asyncio
    async def test_llm_api_key_not_forwarded_to_request_secrets(
        self, service, tmp_path
    ):
        """llm.api_key must not bleed into request.secrets for ACP.

        ACP does not use the SDK's LLM layer — the CLI subprocess handles its
        own model calls.  Credentials must be supplied via the Secrets panel
        (request.secrets channel), not via llm.api_key.
        """
        user = self._make_acp_user(
            acp_server='claude-code', legacy_llm_api_key='sk-ui-key'
        )

        request = await self._call_build(service, user, tmp_path)

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert 'ANTHROPIC_API_KEY' not in agent_ctx_secrets
        assert 'ANTHROPIC_API_KEY' not in request.secrets

    @pytest.mark.asyncio
    async def test_no_secrets_request_secrets_empty(self, service, tmp_path):
        """When there are no panel secrets, request.secrets is empty."""
        user = self._make_acp_user()

        request = await self._call_build(service, user, tmp_path)

        assert request.secrets == {}

    @pytest.mark.asyncio
    async def test_isolate_data_dir_enabled(self, service, tmp_path):
        """The cloud start path builds the ACP agent with data-dir isolation on
        so the CLI session subtree lives on /workspace and the SDK self-resumes
        across pause/resume (#1274)."""
        user = self._make_acp_user()

        request = await self._call_build(service, user, tmp_path)

        assert _runtime_agent(request).acp_isolate_data_dir is True

    @pytest.mark.asyncio
    async def test_context_secret_explicit_override(self, service, tmp_path):
        """Explicit agent_context.secrets is independent of request.secrets — both preserved."""
        user = self._make_acp_user(
            acp_server='claude-code',
            context_secrets={'ANTHROPIC_API_KEY': 'sk-explicit-override'},
        )

        request = await self._call_build(service, user, tmp_path)

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert agent_ctx_secrets.get('ANTHROPIC_API_KEY') == 'sk-explicit-override'
        # No panel secrets → request.secrets is empty (agent_context.secrets is a separate channel).
        assert 'ANTHROPIC_API_KEY' not in request.secrets

    @pytest.mark.asyncio
    async def test_secrets_forwarded_via_request_secrets(self, service, tmp_path):
        """Panel secrets flow through request.secrets; not pre-resolved into agent_context."""
        gh_secret = StaticSecret(value=SecretStr('ghp_test123'))
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'GH_TOKEN': gh_secret},
        )

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert 'GH_TOKEN' not in agent_ctx_secrets
        assert request.secrets.get('GH_TOKEN') is gh_secret

    @pytest.mark.asyncio
    async def test_panel_secret_is_sole_credentials_channel(self, service, tmp_path):
        """Panel secret is the only credentials channel; llm.api_key is ignored.

        When a panel secret and llm.api_key both target the same env var, only
        the panel secret appears in request.secrets — llm.api_key is not read.
        """
        user = self._make_acp_user(
            acp_server='claude-code', legacy_llm_api_key='sk-ui-key'
        )
        panel_secret = StaticSecret(value=SecretStr('sk-from-secrets-panel'))

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'ANTHROPIC_API_KEY': panel_secret},
        )

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert 'ANTHROPIC_API_KEY' not in agent_ctx_secrets
        assert request.secrets.get('ANTHROPIC_API_KEY') is panel_secret

    @pytest.mark.asyncio
    async def test_explicit_context_secret_and_panel_secret_coexist(
        self, service, tmp_path
    ):
        """agent_context.secrets and request.secrets are independent channels.

        An explicit agent_context.secrets entry is available to the subprocess,
        while the panel secret still flows through request.secrets unchanged.
        """
        panel_secret = StaticSecret(value=SecretStr('panel-token'))
        user = self._make_acp_user(context_secrets={'GH_TOKEN': 'explicit-token'})

        request = await self._call_build(
            service,
            user,
            tmp_path,
            secrets={'GH_TOKEN': panel_secret},
        )

        agent_ctx_secrets = (
            _runtime_agent(request).agent_context.secrets
            if _runtime_agent(request).agent_context
            else {}
        ) or {}
        assert agent_ctx_secrets.get('GH_TOKEN') == 'explicit-token'
        assert request.secrets.get('GH_TOKEN') is panel_secret

    @pytest.mark.asyncio
    async def test_observability_metadata_populated(self, service, tmp_path):
        """Repo / branch / provider land on the request's observability_metadata
        for ACP conversations too, matching the OpenHands-agent path."""
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            git_provider=ProviderType.GITHUB,
            selected_repository='test/repo',
            selected_branch='feature-x',
        )

        assert request.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(request.conversation_id),
            'agent_kind': 'acp',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
        }

    @pytest.mark.asyncio
    async def test_forwards_api_observability_fields(self, service, tmp_path):
        user = self._make_acp_user()

        request = await self._call_build(
            service,
            user,
            tmp_path,
            git_provider=ProviderType.GITHUB,
            selected_repository='test/repo',
            selected_branch='feature-x',
            request_observability_span_name='mySpanName',
            request_observability_tags=['wb-rubric', 'repo:test/repo'],
            request_observability_metadata={
                'evaluation': 'wb',
                'attempt': 1,
                'repo_name': 'caller/repo',
            },
        )

        assert request.observability_span_name == 'mySpanName'
        assert request.observability_tags == [
            'app:openhands',
            'agent_kind:acp',
            'repo:test/repo',
            'branch:feature-x',
            'git_provider:github',
            'wb-rubric',
        ]
        assert request.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(request.conversation_id),
            'agent_kind': 'acp',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
            'evaluation': 'wb',
            'attempt': 1,
        }

    @pytest.mark.asyncio
    async def test_observability_metadata_includes_commit(self, service, tmp_path):
        """The post-clone HEAD sha is resolved from the workspace and added,
        mirroring the OpenHands-agent path's commit resolution."""
        user = self._make_acp_user()
        remote_workspace = Mock(spec=AsyncRemoteWorkspace)
        remote_workspace.execute_command = AsyncMock(
            return_value=SimpleNamespace(exit_code=0, stdout='abc123sha\n')
        )

        request = await self._call_build(
            service,
            user,
            tmp_path,
            git_provider=ProviderType.GITHUB,
            selected_repository='test/repo',
            selected_branch='feature-x',
            remote_workspace=remote_workspace,
        )

        assert request.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(request.conversation_id),
            'agent_kind': 'acp',
            'repo_name': 'test/repo',
            'selected_branch': 'feature-x',
            'repo': 'test/repo',
            'branch': 'feature-x',
            'git_provider': 'github',
            'commit': 'abc123sha',
        }

    @pytest.mark.asyncio
    async def test_no_repo_keeps_context_observability_metadata(
        self, service, tmp_path
    ):
        """A repo-less ACP conversation keeps non-repo trace context metadata."""
        user = self._make_acp_user()

        request = await self._call_build(service, user, tmp_path)

        assert request.observability_metadata == {
            'app': 'openhands',
            'conversation_id': str(request.conversation_id),
            'agent_kind': 'acp',
        }


def test_exception_detail_strips_http_status_prefix():
    """SandboxError.__str__ carries a '500: ' prefix; task.detail should not."""
    assert (
        _exception_detail(SandboxError('The system is at capacity right now.'))
        == 'The system is at capacity right now.'
    )
    assert _exception_detail(ValueError('boom')) == 'boom'


class TestProfileSystemMessageSuffix:
    """An Agent Profile's custom prompt must survive to the launch.

    Cloud builds its own agent from the resolved settings; before this it
    constructed a fresh ``AgentContext`` from the request-derived suffix alone,
    so a profile's `system_message_suffix` never reached the agent.
    """

    def test_profile_prompt_leads_and_runtime_context_follows(self):
        assert (
            _compose_system_message_suffix('Read-only explorer.', 'Shallow clone.')
            == 'Read-only explorer.\n\nShallow clone.'
        )

    def test_profile_prompt_alone(self):
        assert (
            _compose_system_message_suffix('Read-only explorer.', None)
            == 'Read-only explorer.'
        )

    def test_runtime_context_alone_is_unchanged(self):
        # The non-profile path must behave exactly as before.
        assert (
            _compose_system_message_suffix(None, 'Shallow clone.') == 'Shallow clone.'
        )

    def test_neither_yields_none(self):
        assert _compose_system_message_suffix(None, None) is None

    def test_empty_strings_are_dropped_rather_than_joined(self):
        assert _compose_system_message_suffix('', 'Shallow clone.') == 'Shallow clone.'
        assert _compose_system_message_suffix('Read-only.', '') == 'Read-only.'


def test_exception_detail_without_agent_server_body_omits_url():
    """An agent server error with no readable body reports the status, not
    httpx's message with the sandbox URL."""
    request = httpx.Request('POST', 'http://agent-server:8000/api/conversations')
    response = httpx.Response(502, request=request, text='<html>Bad Gateway</html>')
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        response.raise_for_status()

    assert _exception_detail(exc_info.value) == 'Agent server error: HTTP 502'


class TestACPProviderAllowlistAtServiceStart:
    """The allowlist is enforced in the shared start path, not only in the HTTP
    endpoints. The integrations (GitHub, GitLab, Jira, Slack, ...) call
    ``start_app_conversation`` directly, so an endpoint-only check would let a
    saved unsupported provider through on every integration-triggered run.
    """

    @staticmethod
    def _service_with_saved_provider(acp_server: str):
        from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
            LiveStatusAppConversationService,
        )
        from openhands.sdk.settings import ACPAgentSettings

        service = object.__new__(LiveStatusAppConversationService)
        user_context = Mock()
        user_context.get_user_info = AsyncMock(
            return_value=SimpleNamespace(
                agent_settings=ACPAgentSettings(acp_server=acp_server)
            )
        )
        user_context.get_user_id = AsyncMock(return_value='u1')
        user_context.get_user_email = AsyncMock(return_value=None)
        object.__setattr__(service, 'user_context', user_context)
        return service

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'acp_server',
        sorted(set(ACP_PROVIDERS) - set(SURFACED_ACP_PROVIDERS)),
    )
    async def test_direct_service_start_rejects_unsurfaced_provider(self, acp_server):
        """Parametrized off the registry, so a harness added upstream is covered
        the moment it is registered."""
        service = self._service_with_saved_provider(acp_server)
        service._apply_suggested_task = Mock()
        service._wait_for_sandbox_start = Mock(
            side_effect=AssertionError('sandbox must not be provisioned')
        )

        with pytest.raises(ACPProviderNotAvailableError) as exc_info:
            async for _ in service._start_app_conversation(
                AppConversationStartRequest()
            ):
                pass

        assert exc_info.value.status_code == 400
        assert acp_server in exc_info.value.detail
        service._wait_for_sandbox_start.assert_not_called()


def test_register_azure_devops_access_token_secret_noop_without_token():
    secrets: dict = {}
    LiveStatusAppConversationService._register_azure_devops_access_token_secret(
        secrets, None
    )
    assert secrets == {}


def test_register_azure_devops_access_token_secret_masks_the_jwt():
    # The per-conversation JWT must be registered as a conversation secret (same
    # string) so SecretRegistry.mask_secrets_in_output hides it.
    from pydantic import SecretStr

    secrets: dict = {}
    LiveStatusAppConversationService._register_azure_devops_access_token_secret(
        secrets, 'signed.jwt.token'
    )
    assert 'OH_AZURE_DEVOPS_SECRETS_ACCESS_TOKEN' in secrets
    value = secrets['OH_AZURE_DEVOPS_SECRETS_ACCESS_TOKEN'].value
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    assert value == 'signed.jwt.token'


@pytest.mark.asyncio
async def test_mint_azure_devops_access_token_skips_without_web_url():
    service = _azure_devops_mint_service(
        web_url=None, latest_token='header.payload.signature'
    )
    task = _task_for_mint()

    await service._mint_azure_devops_access_token(task)

    assert task._azure_devops_access_token is None
    service.user_context.get_latest_token.assert_not_called()


@pytest.mark.asyncio
async def test_mint_azure_devops_access_token_skips_for_pat_user():
    service = _azure_devops_mint_service(
        web_url='https://app.example.com', latest_token='plain-pat-token'
    )
    task = _task_for_mint()

    await service._mint_azure_devops_access_token(task)

    assert task._azure_devops_access_token is None
    service.jwt_service.create_jws_token.assert_not_called()


@pytest.mark.asyncio
async def test_mint_azure_devops_access_token_for_entra_user():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _AZURE_DEVOPS_ACCESS_TOKEN_TIMEOUT,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    service = _azure_devops_mint_service(
        web_url='https://app.example.com', latest_token='header.payload.signature'
    )
    task = _task_for_mint()

    await service._mint_azure_devops_access_token(task)

    # A fresh JWT is minted per conversation and stashed on the task so the
    # setup flow writes it and the request builder registers it for masking.
    assert task._azure_devops_access_token == 'signed.jwt.token'
    kwargs = service.jwt_service.create_jws_token.call_args.kwargs
    assert kwargs['payload'] == {
        'user_id': 'user-1',
        'provider_type': ProviderType.AZURE_DEVOPS.value,
    }
    # Session-length, not the multi-day resume window nor the provider ceiling.
    assert kwargs['expires_in'] == _AZURE_DEVOPS_ACCESS_TOKEN_TIMEOUT
    assert kwargs['audience'] == JwtAudience.SECRET_LOOKUP


def _task_for_mint():
    return types.SimpleNamespace(
        _azure_devops_access_token=None,
        _git_credential_access_tokens={},
        request=AppConversationStartRequest(),
    )


def _git_credential_mint_service(*, web_url, providers, user_id='user-1'):
    from types import MethodType

    service = Mock()
    service.web_url = web_url
    service.jwt_service = Mock()
    service.jwt_service.create_jws_token = Mock(
        side_effect=lambda payload, expires_in, audience: (
            f'jwt.{payload["provider_type"]}'
        )
    )
    handler = Mock()
    handler.provider_tokens = {provider: object() for provider in providers}
    handler.auth_provider_ids = {}
    service.user_context = Mock()
    service.user_context.get_provider_handler = AsyncMock(return_value=handler)
    service.user_context.get_user_id = AsyncMock(return_value=user_id)
    service._mint_git_credential_access_tokens = MethodType(
        LiveStatusAppConversationService._mint_git_credential_access_tokens, service
    )
    return service


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_one_per_provider_except_azure_devops():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _GIT_CREDENTIAL_ACCESS_TOKEN_TIMEOUT,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    service = _git_credential_mint_service(
        web_url='https://app.example.com',
        providers=[ProviderType.GITHUB, ProviderType.GITLAB, ProviderType.AZURE_DEVOPS],
    )
    task = _task_for_mint()

    await service._mint_git_credential_access_tokens(task)

    # One JWT per provider the user has a token for, scoped to that provider;
    # Azure DevOps keeps its own helper and token.
    assert task._git_credential_access_tokens == {
        'github': 'jwt.github',
        'gitlab': 'jwt.gitlab',
    }
    calls = service.jwt_service.create_jws_token.call_args_list
    assert [c.kwargs['payload'] for c in calls] == [
        {'user_id': 'user-1', 'provider_type': 'github'},
        {'user_id': 'user-1', 'provider_type': 'gitlab'},
    ]
    assert all(
        c.kwargs['expires_in'] == _GIT_CREDENTIAL_ACCESS_TOKEN_TIMEOUT for c in calls
    )
    assert all(c.kwargs['audience'] == JwtAudience.SECRET_LOOKUP for c in calls)


def _scoped_mint_user_context(handlers_by_id: dict):
    """A user context whose provider handler depends on the git provider id."""
    context = Mock()
    context.get_user_id = AsyncMock(return_value='user-1')
    context.get_provider_handler = AsyncMock(
        side_effect=lambda git_provider_id=None: handlers_by_id[git_provider_id]
    )
    return context


def _handler(providers, auth_provider_ids=None):
    handler = Mock()
    handler.provider_tokens = {provider: object() for provider in providers}
    handler.auth_provider_ids = auth_provider_ids or {}
    return handler


def _recording_jwt_service():
    jwt_service = Mock()
    jwt_service.create_jws_token = Mock(
        side_effect=lambda payload, expires_in, audience: json.dumps(
            payload, sort_keys=True
        )
    )
    return jwt_service


@pytest.mark.asyncio
async def test_mint_scopes_the_credential_of_a_git_provider_id():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _mint_git_credential_access_tokens_for_user,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    context = _scoped_mint_user_context(
        {
            None: _handler([ProviderType.GITHUB, ProviderType.GITLAB]),
            12: _handler(
                [ProviderType.GITHUB, ProviderType.GITLAB],
                {ProviderType.GITLAB: 12},
            ),
        }
    )

    tokens = await _mint_git_credential_access_tokens_for_user(
        context, _recording_jwt_service(), 'https://app/secrets', [12]
    )

    payloads = {key: json.loads(jwt) for key, jwt in tokens.items()}
    assert payloads == {
        'github': {'user_id': 'user-1', 'provider_type': 'github'},
        'gitlab': {'user_id': 'user-1', 'provider_type': 'gitlab'},
        'gitlab-12': {
            'user_id': 'user-1',
            'provider_type': 'gitlab',
            'git_provider_id': 12,
        },
    }
    assert [c.args for c in context.get_provider_handler.await_args_list] == [
        (None,),
        (12,),
    ]


@pytest.mark.asyncio
async def test_mint_mints_one_credential_per_distinct_git_provider_id():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _mint_git_credential_access_tokens_for_user,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    gitlab = [ProviderType.GITLAB]
    context = _scoped_mint_user_context(
        {
            None: _handler(gitlab),
            12: _handler(gitlab, {ProviderType.GITLAB: 12}),
            13: _handler(gitlab, {ProviderType.GITLAB: 13}),
        }
    )

    tokens = await _mint_git_credential_access_tokens_for_user(
        context, _recording_jwt_service(), 'https://app/secrets', [12, 13, 12]
    )

    assert list(tokens) == ['gitlab', 'gitlab-12', 'gitlab-13']


@pytest.mark.asyncio
async def test_mint_ignores_an_id_the_user_context_does_not_honor():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _mint_git_credential_access_tokens_for_user,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    handler = _handler([ProviderType.GITLAB])
    context = _scoped_mint_user_context({None: handler, 12: handler})

    tokens = await _mint_git_credential_access_tokens_for_user(
        context, _recording_jwt_service(), 'https://app/secrets', [12]
    )

    assert list(tokens) == ['gitlab']
    assert 'git_provider_id' not in json.loads(tokens['gitlab'])


@pytest.mark.asyncio
async def test_mint_without_ids_asks_for_the_unscoped_handler_only():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _mint_git_credential_access_tokens_for_user,
    )
    from openhands.app_server.integrations.service_types import ProviderType

    context = _scoped_mint_user_context({None: _handler([ProviderType.GITLAB])})

    await _mint_git_credential_access_tokens_for_user(
        context, _recording_jwt_service(), 'https://app/secrets'
    )

    assert [c.args for c in context.get_provider_handler.await_args_list] == [(None,)]


@pytest.mark.asyncio
async def test_start_mints_for_the_ids_of_the_primary_and_additional_repositories():
    from openhands.app_server.integrations.service_types import ProviderType

    service = _git_credential_mint_service(
        web_url='https://app.example.com', providers=[ProviderType.GITLAB]
    )
    service.user_context.get_provider_handler = AsyncMock(
        side_effect=lambda git_provider_id=None: _handler(
            [ProviderType.GITLAB],
            {ProviderType.GITLAB: git_provider_id} if git_provider_id else {},
        )
    )
    task = _task_for_mint()
    task.request = AppConversationStartRequest(
        selected_repository='a/b',
        git_provider_id=12,
        additional_repositories=[
            AdditionalRepositoryRequest(
                repository='c/d', git_provider=ProviderType.GITLAB, git_provider_id=13
            )
        ],
    )

    await service._mint_git_credential_access_tokens(task)

    assert list(task._git_credential_access_tokens) == [
        'gitlab',
        'gitlab-12',
        'gitlab-13',
    ]


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_skips_without_web_url():
    from openhands.app_server.integrations.service_types import ProviderType

    service = _git_credential_mint_service(
        web_url=None, providers=[ProviderType.GITHUB]
    )
    task = _task_for_mint()

    await service._mint_git_credential_access_tokens(task)

    assert task._git_credential_access_tokens == {}
    service.jwt_service.create_jws_token.assert_not_called()


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_never_raises():
    service = _git_credential_mint_service(
        web_url='https://app.example.com', providers=[]
    )
    service.user_context.get_provider_handler = AsyncMock(
        side_effect=RuntimeError('no tokens')
    )
    task = _task_for_mint()

    await service._mint_git_credential_access_tokens(task)

    assert task._git_credential_access_tokens == {}


def test_register_git_credential_access_token_secrets_masks_each_jwt():
    from pydantic import SecretStr

    secrets: dict = {}
    LiveStatusAppConversationService._register_git_credential_access_token_secrets(
        secrets, {'gitlab': 'jwt.gitlab', 'bitbucket_data_center': 'jwt.dc', 'x': ''}
    )
    assert set(secrets) == {
        'OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITLAB',
        'OH_GIT_CREDENTIAL_ACCESS_TOKEN_BITBUCKET_DATA_CENTER',
    }
    value = secrets['OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITLAB'].value
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    assert value == 'jwt.gitlab'

    LiveStatusAppConversationService._register_git_credential_access_token_secrets(
        secrets, None
    )
    assert len(secrets) == 2


def _azure_devops_mint_service(*, web_url, latest_token, user_id='user-1'):
    from types import MethodType

    service = Mock()
    service.web_url = web_url
    service.jwt_service = Mock()
    service.jwt_service.create_jws_token = Mock(return_value='signed.jwt.token')
    service.user_context = Mock()
    service.user_context.get_latest_token = AsyncMock(return_value=latest_token)
    service.user_context.get_user_id = AsyncMock(return_value=user_id)
    service._mint_azure_devops_access_token = MethodType(
        LiveStatusAppConversationService._mint_azure_devops_access_token, service
    )
    return service


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_skips_when_sandbox_cannot_call_back():
    """Without a webhook secrets URL the sandbox can reach, no helper JWT is
    minted and the clones keep their authenticated URL."""
    from openhands.app_server.integrations.service_types import ProviderType

    service = _git_credential_mint_service(
        web_url='https://app.example.com', providers=[ProviderType.GITHUB]
    )
    service._secret_lookup_url = Mock(return_value=None)
    task = _task_for_mint()

    await service._mint_git_credential_access_tokens(task)

    assert task._git_credential_access_tokens == {}
    service.jwt_service.create_jws_token.assert_not_called()


def _catalog_conversation():
    """A conversation as the agent server's catalog lists it."""
    from openhands.agent_server.models import ConversationInfo
    from openhands.sdk import LLM, LocalWorkspace

    return ConversationInfo(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir='/workspace/project'),
        agent=Agent(llm=LLM(model='gpt-4o-mini', api_key=SecretStr('k')), tools=[]),
    )


def _resume_restore_service(*, providers, azure_token=None, conversations=(), posted):
    """A service with what ``restore_git_credentials_after_resume`` needs, in
    front of an agent server that lists ``conversations`` and records every
    secrets update in ``posted`` as (path, session key, body)."""
    from types import MethodType

    from openhands.agent_server.models import ConversationPage

    service = Mock()
    service.web_url = 'https://app.example.com'
    service._secret_lookup_url = Mock(
        return_value='https://app.example.com/api/v1/webhooks/secrets'
    )
    service.jwt_service = Mock()
    service.jwt_service.create_jws_token = Mock(
        side_effect=lambda payload, expires_in, audience: (
            f'jwt.{payload["provider_type"]}'
        )
    )
    handler = Mock()
    handler.provider_tokens = {provider: object() for provider in providers}
    handler.auth_provider_ids = {}
    service.user_context = Mock()
    service.user_context.get_provider_handler = AsyncMock(return_value=handler)
    service.user_context.get_user_id = AsyncMock(return_value='user-1')
    service.app_conversation_info_service = Mock()
    service.app_conversation_info_service.search_app_conversation_info = AsyncMock(
        return_value=SimpleNamespace(items=[])
    )
    service.user_context.get_latest_token = AsyncMock(return_value=azure_token)
    service._configure_git_credential_helpers = AsyncMock(return_value=set())
    service._configure_azure_devops_git_credentials = AsyncMock()
    service._get_agent_server_url = Mock(return_value='http://agent-server:8000')
    catalog = ConversationPage(items=list(conversations)).model_dump(mode='json')

    def agent_server(request: httpx.Request) -> httpx.Response:
        if request.method == 'GET' and request.url.path == '/api/conversations/search':
            return httpx.Response(200, json=catalog)
        if request.method == 'POST' and request.url.path.endswith('/secrets'):
            posted.append(
                (
                    request.url.path,
                    request.headers.get('X-Session-API-Key'),
                    json.loads(request.content),
                )
            )
            return httpx.Response(200, json={'success': True})
        return httpx.Response(404)

    service.httpx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(agent_server)
    )
    for name in (
        'restore_git_credentials_after_resume',
        '_mask_secrets_in_sandbox_conversations',
        '_sandbox_git_provider_ids',
        '_agent_token_secret',
    ):
        setattr(
            service,
            name,
            MethodType(getattr(LiveStatusAppConversationService, name), service),
        )
    service._register_git_credential_access_token_secrets = (
        LiveStatusAppConversationService._register_git_credential_access_token_secrets
    )
    service._register_azure_devops_access_token_secret = (
        LiveStatusAppConversationService._register_azure_devops_access_token_secret
    )
    return service


@pytest.mark.asyncio
async def test_restore_git_credentials_after_resume_reinstalls_the_helpers_with_fresh_jwts():
    """A resumed sandbox has a new home, so the helpers and their JWTs are gone
    (and the JWTs would have expired anyway): fresh ones are minted for every
    provider and installed the way conversation start does."""
    from openhands.app_server.integrations.service_types import ProviderType

    service = _resume_restore_service(
        providers=[
            ProviderType.GITHUB,
            ProviderType.BITBUCKET_DATA_CENTER,
            ProviderType.AZURE_DEVOPS,
        ],
        azure_token='header.payload.signature',
        posted=[],
    )
    sandbox = SimpleNamespace(id='sb-1', session_api_key='session-key')
    workspace = object()

    await service.restore_git_credentials_after_resume(sandbox, workspace)

    service._configure_git_credential_helpers.assert_awaited_once_with(
        workspace,
        {'github': 'jwt.github', 'bitbucket_data_center': 'jwt.bitbucket_data_center'},
    )
    service._configure_azure_devops_git_credentials.assert_awaited_once_with(
        workspace, 'jwt.azure_devops', None
    )


@pytest.mark.asyncio
async def test_restore_git_credentials_after_resume_uses_the_stored_git_provider_ids():
    """A resumed sandbox gets the token of the GitLab each conversation chose."""
    from openhands.app_server.integrations.service_types import ProviderType

    service = _resume_restore_service(
        providers=[ProviderType.GITLAB], azure_token=None, posted=[]
    )
    service.app_conversation_info_service.search_app_conversation_info = AsyncMock(
        return_value=SimpleNamespace(
            items=[
                SimpleNamespace(git_provider_id=13),
                SimpleNamespace(git_provider_id=None),
                SimpleNamespace(git_provider_id=12),
                SimpleNamespace(git_provider_id=13),
            ]
        )
    )
    service.jwt_service = _recording_jwt_service()
    service.user_context.get_provider_handler = AsyncMock(
        side_effect=lambda git_provider_id=None: _handler(
            [ProviderType.GITLAB],
            {ProviderType.GITLAB: git_provider_id} if git_provider_id else {},
        )
    )
    sandbox = SimpleNamespace(id='sb-1', session_api_key='session-key')
    workspace = object()

    await service.restore_git_credentials_after_resume(sandbox, workspace)

    search = service.app_conversation_info_service.search_app_conversation_info
    assert search.await_args.kwargs['sandbox_id__eq'] == 'sb-1'
    assert search.await_args.kwargs['include_sub_conversations'] is True
    tokens = service._configure_git_credential_helpers.await_args.args[1]
    assert list(tokens) == ['gitlab', 'gitlab-13', 'gitlab-12']
    assert json.loads(tokens['gitlab-12'])['git_provider_id'] == 12


@pytest.mark.asyncio
async def test_restore_git_credentials_after_resume_masks_the_jwts_in_every_conversation():
    """The helper reads its JWT from a file the agent can print, so every
    conversation on the sandbox masks the fresh one like the one minted at its
    start."""
    from openhands.app_server.integrations.service_types import ProviderType

    first, second = _catalog_conversation(), _catalog_conversation()
    posted: list = []
    service = _resume_restore_service(
        providers=[ProviderType.GITHUB], conversations=[first, second], posted=posted
    )
    sandbox = SimpleNamespace(id='sb-1', session_api_key='session-key')

    await service.restore_git_credentials_after_resume(sandbox, object())

    body = {'secrets': {'OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB': 'jwt.github'}}
    assert posted == [
        (f'/api/conversations/{first.id}/secrets', 'session-key', body),
        (f'/api/conversations/{second.id}/secrets', 'session-key', body),
    ]


@pytest.mark.asyncio
async def test_restore_git_credentials_after_resume_leaves_the_sandbox_alone_without_a_callback_url():
    """When the sandbox cannot call back to the secrets endpoint nothing can be
    minted, so no helper is installed and no conversation is touched."""
    from openhands.app_server.integrations.service_types import ProviderType

    posted: list = []
    service = _resume_restore_service(providers=[ProviderType.GITHUB], posted=posted)
    service._secret_lookup_url = Mock(return_value=None)
    sandbox = SimpleNamespace(id='sb-1', session_api_key='session-key')

    await service.restore_git_credentials_after_resume(sandbox, object())

    service._configure_git_credential_helpers.assert_not_awaited()
    service._configure_azure_devops_git_credentials.assert_not_awaited()
    assert posted == []


class _OwnerUserAuth:
    """The owner's auth as the post-resume task resolves it: provider tokens only."""

    def __init__(self, provider_tokens):
        self._provider_tokens = provider_tokens

    async def get_user_id(self):
        return 'user-1'

    async def get_provider_tokens(self):
        return self._provider_tokens


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_for_the_owner_context():
    """Resume mints from the owner's real user context: one JWT per provider
    the owner has a token for, none for Azure DevOps."""
    jwt_service = Mock()
    jwt_service.create_jws_token = Mock(
        side_effect=lambda payload, expires_in, audience: (
            f'jwt.{payload["user_id"]}.{payload["provider_type"]}'
        )
    )
    user_context = AuthUserContext(
        user_auth=_OwnerUserAuth(
            {
                ProviderType.GITHUB: ProviderToken(token=SecretStr('gh')),
                ProviderType.AZURE_DEVOPS: ProviderToken(token=SecretStr('az')),
            }
        )
    )

    tokens = await _mint_git_credential_access_tokens_for_user(
        user_context, jwt_service, 'https://app.example.com/api/v1/webhooks/secrets'
    )

    assert tokens == {'github': 'jwt.user-1.github'}


@pytest.mark.asyncio
async def test_mint_git_credential_access_tokens_logs_a_failure(
    caplog: pytest.LogCaptureFixture,
):
    """A context that cannot list provider tokens yields no JWTs; the failure
    must be visible instead of silently leaving the sandbox without a helper."""
    user_context = AuthUserContext(user_auth=_OwnerUserAuth(None))

    with caplog.at_level('WARNING'):
        tokens = await _mint_git_credential_access_tokens_for_user(
            user_context, Mock(), 'https://app.example.com/api/v1/webhooks/secrets'
        )

    assert tokens == {}
    assert 'Could not mint git credential access tokens' in caplog.text


def test_exception_detail_unwraps_dict_message():
    """A structured 429 detail surfaces its message, not the dict repr."""
    from fastapi import HTTPException

    exc = HTTPException(
        status_code=429,
        detail={
            'code': 'daily_sandbox_limit_reached',
            'message': 'Daily sandbox limit of 3 reached.',
        },
    )
    assert _exception_detail(exc) == 'Daily sandbox limit of 3 reached.'


@pytest.mark.parametrize(
    'sandbox_web_url,web_url,docker,expected',
    [
        (
            'http://host.docker.internal:3100',
            'http://localhost:3100',
            True,
            'http://host.docker.internal:3100',
        ),
        (None, 'https://openhands.example.com', True, 'https://openhands.example.com'),
        (None, None, True, 'http://host.docker.internal:3000'),
        (None, None, False, None),
    ],
)
def test_get_sandbox_web_url(sandbox_web_url, web_url, docker, expected):
    config = SimpleNamespace(sandbox_web_url=sandbox_web_url, web_url=web_url)
    if docker:
        sandbox_service = Mock(spec=DockerSandboxService, host_port=3000)
    else:
        sandbox_service = Mock()

    assert get_sandbox_web_url(config, sandbox_service) == expected


def test_title_profile_resolution_prefers_explicit_profile_over_conversation_model():
    profiles = LLMProfiles()
    profiles.save('Default', LLM(model='openai/gpt-4o'))
    profiles.save('Titles', LLM(model='anthropic/claude-haiku-3-5'))
    profiles.active = 'Default'
    user = _TestUserInfo(title_llm_profile='Titles')
    user.llm_profiles = profiles

    assert _resolve_title_llm_profile(user, 'openai/gpt-4o-mini') == 'Titles'


def test_title_profile_resolution_follows_a_conversation_on_another_model():
    profiles = LLMProfiles()
    profiles.save('Default', LLM(model='openai/gpt-4o'))
    profiles.active = 'Default'
    user = _TestUserInfo(title_llm_profile=None)
    user.llm_profiles = profiles

    assert _resolve_title_llm_profile(user, 'openai/gpt-4o') == 'Default'
    assert _resolve_title_llm_profile(user, 'anthropic/claude-haiku-3-5') is None


def _azure_devops_provider_handler(organizations: list[str]) -> SimpleNamespace:
    """A provider handler whose Azure DevOps token reaches ``organizations``."""
    return SimpleNamespace(
        provider_tokens={ProviderType.AZURE_DEVOPS: 'provider-token-value'},
        get_azure_devops_organizations=AsyncMock(return_value=organizations),
    )


class TestAzureDevOpsContext:
    """azure_devops_context() describes the provider, host and organizations."""

    def test_encodes_selected_repository_url(self):
        block = azure_devops_context(
            'contoso/My Project/My Repo', ['contoso'], git_credentials_configured=True
        )

        assert block.startswith('<AZURE_DEVOPS_CONTEXT>\n')
        assert block.endswith('\n</AZURE_DEVOPS_CONTEXT>')
        assert (
            'organization `contoso`, project `My Project`, repository `My Repo` '
            '(https://dev.azure.com/contoso/My%20Project/_git/My%20Repo)'
        ) in block

    def test_omits_repository_line_without_org_project_repo(self):
        block = azure_devops_context(None, ['contoso'], git_credentials_configured=True)

        assert 'Azure DevOps, hosted at dev.azure.com' in block
        assert 'Selected repository' not in block
        assert 'organizations: `contoso`' in block

    def test_plain_git_line_requires_organizations(self):
        block = azure_devops_context(
            'contoso/web/app', [], git_credentials_configured=True
        )

        assert "The user's Azure DevOps organizations" not in block
        assert 'Git credentials are configured' not in block
        assert 'https://dev.azure.com/ORG/PROJECT/_git/REPO' in block

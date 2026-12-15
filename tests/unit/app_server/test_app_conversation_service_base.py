"""Unit tests for git and security functionality in AppConversationServiceBase.

This module tests the git-related functionality, specifically the clone_or_init_git_repo method
and the recent bug fixes for git checkout operations.
"""

import asyncio
import inspect
import os
import shlex
import shutil
import signal
import stat
import subprocess
from pathlib import Path
from types import MappingProxyType, MethodType
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepositoryRequest,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    AgentType,
    AppConversationStartRequest,
    SandboxWorkspace,
)
from openhands.app_server.app_conversation.app_conversation_service_base import (
    AppConversationServiceBase,
    _azure_devops_credential_helper_script,
    _credential_helper_clone_url,
    _git_credential_helper_script,
    credential_helper_key,
    parse_credential_helper_key,
    request_git_provider_ids,
)
from openhands.app_server.integrations.provider import ProviderHandler, ProviderToken
from openhands.app_server.integrations.service_types import (
    ProviderType,
    Repository,
)
from openhands.app_server.sandbox.sandbox_models import SandboxInfo
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.user_context import UserContext
from openhands.sdk.skills import Skill
from openhands.sdk.workspace.models import FileOperationResult


class MockUserInfo:
    """Mock class for UserInfo to simulate user settings."""

    def __init__(
        self,
        git_user_name: str | None = None,
        git_user_email: str | None = None,
        git_full_clone: bool = False,
    ):
        self.git_user_name = git_user_name
        self.git_user_email = git_user_email
        self.git_full_clone = git_full_clone


class MockCommandResult:
    """Mock class for command execution result."""

    def __init__(
        self,
        exit_code: int = 0,
        stderr: str = '',
        stdout: str = '',
    ):
        self.exit_code = exit_code
        self.stderr = stderr
        self.stdout = stdout


async def _upload_ok(source, destination):
    """What ``file_upload`` answers when the upload lands."""
    return FileOperationResult(
        success=True, source_path='<bytes>', destination_path=str(destination)
    )


def _upload_failed(error: str):
    """A ``file_upload`` side effect whose uploads all fail with ``error``."""

    async def upload(source, destination):
        return FileOperationResult(
            success=False,
            source_path='<bytes>',
            destination_path=str(destination),
            error=error,
        )

    return upload


_SANDBOX_HOME = '/home/openhands'


def _answer_home(workspace, home: str = _SANDBOX_HOME) -> None:
    """Make ``workspace`` answer a setup chain's trailing ``printf %s "$HOME"``."""

    async def execute_command(command, cwd=None, timeout=None):
        if command.endswith('printf %s "$HOME"'):
            return MockCommandResult(stdout=home)
        return MockCommandResult()

    workspace.execute_command = AsyncMock(side_effect=execute_command)


def _scratch_home_workspace(tmp_path):
    """A workspace whose commands run in a real shell with ``HOME`` at
    ``tmp_path`` and whose uploads land on disk, so a setup flow can be
    checked for its effect rather than its wording. Returns it with the env."""
    env = os.environ.copy()
    env['HOME'] = str(tmp_path)

    async def execute_command(command, cwd=None, timeout=None):
        completed = subprocess.run(
            ['sh', '-c', command],
            cwd=cwd or '/',
            env=env,
            capture_output=True,
            text=True,
        )
        return MockCommandResult(
            exit_code=completed.returncode,
            stderr=completed.stderr,
            stdout=completed.stdout,
        )

    async def file_upload(source, destination):
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        Path(destination).write_bytes(source)
        return await _upload_ok(source, destination)

    workspace = MockWorkspace(working_dir=str(tmp_path))
    workspace.execute_command = AsyncMock(side_effect=execute_command)
    workspace.file_upload = AsyncMock(side_effect=file_upload)
    return workspace, env


class MockWorkspace:
    """Mock class for AsyncRemoteWorkspace."""

    def __init__(self, working_dir: str = '/workspace'):
        self.working_dir = working_dir
        self.execute_command = AsyncMock(return_value=MockCommandResult())
        self.file_upload = AsyncMock(side_effect=_upload_ok)


class MockAppConversationServiceBase:
    """Mock class to test git functionality without complex dependencies."""

    def __init__(self):
        self.logger = MagicMock()

    async def clone_or_init_git_repo(
        self,
        workspace_path: str,
        repo_url: str,
        branch: str = 'main',
        timeout: int = 300,
    ) -> bool:
        """Clone or initialize a git repository.

        This is a simplified version of the actual method for testing purposes.
        """
        try:
            # Try to clone the repository
            clone_result = subprocess.run(
                ['git', 'clone', '--branch', branch, repo_url, workspace_path],
                capture_output=True,
                text=True,
                timeout=timeout,
            )

            if clone_result.returncode == 0:
                self.logger.info(
                    f'Successfully cloned repository {repo_url} to {workspace_path}'
                )
                return True

            # If clone fails, try to checkout the branch
            checkout_result = subprocess.run(
                ['git', 'checkout', branch],
                cwd=workspace_path,
                capture_output=True,
                text=True,
                timeout=timeout,
            )

            if checkout_result.returncode == 0:
                self.logger.info(f'Successfully checked out branch {branch}')
                return True
            else:
                self.logger.error(
                    f'Failed to checkout branch {branch}: {checkout_result.stderr}'
                )
                return False

        except subprocess.TimeoutExpired:
            self.logger.error(f'Git operation timed out after {timeout} seconds')
            return False
        except Exception as e:
            self.logger.error(f'Git operation failed: {str(e)}')
            return False


@pytest.fixture
def service():
    """Create a mock service instance for testing."""
    return MockAppConversationServiceBase()


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_successful_clone(service):
    """Test successful git clone operation."""
    with patch('subprocess.run') as mock_run:
        # Mock successful clone
        mock_run.return_value = MagicMock(returncode=0, stderr='', stdout='Cloning...')

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='main',
            timeout=300,
        )

        assert result is True
        mock_run.assert_called_once_with(
            [
                'git',
                'clone',
                '--branch',
                'main',
                'https://github.com/test/repo.git',
                '/tmp/test_repo',
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        service.logger.info.assert_called_with(
            'Successfully cloned repository https://github.com/test/repo.git to /tmp/test_repo'
        )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_clone_fails_checkout_succeeds(service):
    """Test git clone fails but checkout succeeds."""
    with patch('subprocess.run') as mock_run:
        # Mock clone failure, then checkout success
        mock_run.side_effect = [
            MagicMock(returncode=1, stderr='Clone failed', stdout=''),  # Clone fails
            MagicMock(
                returncode=0, stderr='', stdout='Switched to branch'
            ),  # Checkout succeeds
        ]

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='feature-branch',
            timeout=300,
        )

        assert result is True
        assert mock_run.call_count == 2

        # Check clone call
        mock_run.assert_any_call(
            [
                'git',
                'clone',
                '--branch',
                'feature-branch',
                'https://github.com/test/repo.git',
                '/tmp/test_repo',
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )

        # Check checkout call
        mock_run.assert_any_call(
            ['git', 'checkout', 'feature-branch'],
            cwd='/tmp/test_repo',
            capture_output=True,
            text=True,
            timeout=300,
        )

        service.logger.info.assert_called_with(
            'Successfully checked out branch feature-branch'
        )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_both_operations_fail(service):
    """Test both git clone and checkout operations fail."""
    with patch('subprocess.run') as mock_run:
        # Mock both operations failing
        mock_run.side_effect = [
            MagicMock(returncode=1, stderr='Clone failed', stdout=''),  # Clone fails
            MagicMock(
                returncode=1, stderr='Checkout failed', stdout=''
            ),  # Checkout fails
        ]

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='nonexistent-branch',
            timeout=300,
        )

        assert result is False
        assert mock_run.call_count == 2
        service.logger.error.assert_called_with(
            'Failed to checkout branch nonexistent-branch: Checkout failed'
        )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_timeout(service):
    """Test git operation timeout."""
    with patch('subprocess.run') as mock_run:
        # Mock timeout exception
        mock_run.side_effect = subprocess.TimeoutExpired(
            cmd=['git', 'clone'], timeout=300
        )

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='main',
            timeout=300,
        )

        assert result is False
        service.logger.error.assert_called_with(
            'Git operation timed out after 300 seconds'
        )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_exception(service):
    """Test git operation with unexpected exception."""
    with patch('subprocess.run') as mock_run:
        # Mock unexpected exception
        mock_run.side_effect = Exception('Unexpected error')

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='main',
            timeout=300,
        )

        assert result is False
        service.logger.error.assert_called_with(
            'Git operation failed: Unexpected error'
        )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_custom_timeout(service):
    """Test git operation with custom timeout."""
    with patch('subprocess.run') as mock_run:
        # Mock successful clone with custom timeout
        mock_run.return_value = MagicMock(returncode=0, stderr='', stdout='Cloning...')

        result = await service.clone_or_init_git_repo(
            workspace_path='/tmp/test_repo',
            repo_url='https://github.com/test/repo.git',
            branch='main',
            timeout=600,  # Custom timeout
        )

        assert result is True
        mock_run.assert_called_once_with(
            [
                'git',
                'clone',
                '--branch',
                'main',
                'https://github.com/test/repo.git',
                '/tmp/test_repo',
            ],
            capture_output=True,
            text=True,
            timeout=600,  # Verify custom timeout is used
        )


@patch(
    'openhands.app_server.app_conversation.app_conversation_service_base.LLMSummarizingCondenser'
)
def test_create_condenser_default_agent_with_none_max_size(mock_condenser_class):
    """Test _create_condenser for DEFAULT agent with condenser_max_size = None uses default."""
    # Arrange
    mock_user_context = Mock(spec=UserContext)
    with patch.object(
        AppConversationServiceBase,
        '__abstractmethods__',
        set(),
    ):
        service = AppConversationServiceBase(
            init_git_in_empty_workspace=True,
            user_context=mock_user_context,
        )
        mock_llm = MagicMock()
        mock_llm_copy = MagicMock()
        mock_llm_copy.usage_id = 'condenser'
        mock_llm.model_copy.return_value = mock_llm_copy
        mock_condenser_instance = MagicMock()
        mock_condenser_class.return_value = mock_condenser_instance

        # Act
        service._create_condenser(mock_llm, AgentType.DEFAULT, None)

        # Assert
        mock_condenser_class.assert_called_once()
        call_kwargs = mock_condenser_class.call_args[1]
        # When condenser_max_size is None, max_size should not be passed (uses SDK default of 240)
        assert 'max_size' not in call_kwargs
        # keep_first is never passed (uses SDK default of 2)
        assert 'keep_first' not in call_kwargs
        assert call_kwargs['llm'].usage_id == 'condenser'
        mock_llm.model_copy.assert_called_once()


@patch(
    'openhands.app_server.app_conversation.app_conversation_service_base.LLMSummarizingCondenser'
)
def test_create_condenser_default_agent_with_custom_max_size(mock_condenser_class):
    """Test _create_condenser for DEFAULT agent with custom condenser_max_size."""
    # Arrange
    mock_user_context = Mock(spec=UserContext)
    with patch.object(
        AppConversationServiceBase,
        '__abstractmethods__',
        set(),
    ):
        service = AppConversationServiceBase(
            init_git_in_empty_workspace=True,
            user_context=mock_user_context,
        )
        mock_llm = MagicMock()
        mock_llm_copy = MagicMock()
        mock_llm_copy.usage_id = 'condenser'
        mock_llm.model_copy.return_value = mock_llm_copy
        mock_condenser_instance = MagicMock()
        mock_condenser_class.return_value = mock_condenser_instance

        # Act
        service._create_condenser(mock_llm, AgentType.DEFAULT, 150)

        # Assert
        mock_condenser_class.assert_called_once()
        call_kwargs = mock_condenser_class.call_args[1]
        assert call_kwargs['max_size'] == 150  # Custom value should be used
        # keep_first is never passed (uses SDK default of 2)
        assert 'keep_first' not in call_kwargs
        assert call_kwargs['llm'].usage_id == 'condenser'
        mock_llm.model_copy.assert_called_once()


@patch(
    'openhands.app_server.app_conversation.app_conversation_service_base.LLMSummarizingCondenser'
)
def test_create_condenser_plan_agent_with_none_max_size(mock_condenser_class):
    """Test _create_condenser for PLAN agent with condenser_max_size = None uses default."""
    # Arrange
    mock_user_context = Mock(spec=UserContext)
    with patch.object(
        AppConversationServiceBase,
        '__abstractmethods__',
        set(),
    ):
        service = AppConversationServiceBase(
            init_git_in_empty_workspace=True,
            user_context=mock_user_context,
        )
        mock_llm = MagicMock()
        mock_llm_copy = MagicMock()
        mock_llm_copy.usage_id = 'planning_condenser'
        mock_llm.model_copy.return_value = mock_llm_copy
        mock_condenser_instance = MagicMock()
        mock_condenser_class.return_value = mock_condenser_instance

        # Act
        service._create_condenser(mock_llm, AgentType.PLAN, None)

        # Assert
        mock_condenser_class.assert_called_once()
        call_kwargs = mock_condenser_class.call_args[1]
        # When condenser_max_size is None, max_size should not be passed (uses SDK default of 240)
        assert 'max_size' not in call_kwargs
        # keep_first is never passed (uses SDK default of 2)
        assert 'keep_first' not in call_kwargs
        assert call_kwargs['llm'].usage_id == 'planning_condenser'
        mock_llm.model_copy.assert_called_once()


@patch(
    'openhands.app_server.app_conversation.app_conversation_service_base.LLMSummarizingCondenser'
)
def test_create_condenser_plan_agent_with_custom_max_size(mock_condenser_class):
    """Test _create_condenser for PLAN agent with custom condenser_max_size."""
    # Arrange
    mock_user_context = Mock(spec=UserContext)
    with patch.object(
        AppConversationServiceBase,
        '__abstractmethods__',
        set(),
    ):
        service = AppConversationServiceBase(
            init_git_in_empty_workspace=True,
            user_context=mock_user_context,
        )
        mock_llm = MagicMock()
        mock_llm_copy = MagicMock()
        mock_llm_copy.usage_id = 'planning_condenser'
        mock_llm.model_copy.return_value = mock_llm_copy
        mock_condenser_instance = MagicMock()
        mock_condenser_class.return_value = mock_condenser_instance

        # Act
        service._create_condenser(mock_llm, AgentType.PLAN, 200)

        # Assert
        mock_condenser_class.assert_called_once()
        call_kwargs = mock_condenser_class.call_args[1]
        assert call_kwargs['max_size'] == 200  # Custom value should be used
        # keep_first is never passed (uses SDK default of 2)
        assert 'keep_first' not in call_kwargs
        assert call_kwargs['llm'].usage_id == 'planning_condenser'
        mock_llm.model_copy.assert_called_once()


# =============================================================================
# Tests for security analyzer helpers
# =============================================================================


@pytest.mark.parametrize('value', [None, '', 'none', 'NoNe'])
def test_create_security_analyzer_returns_none_for_empty_values(value):
    """_create_security_analyzer_from_string returns None for empty/none values."""
    # Arrange
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_create_security_analyzer_from_string',)
    )

    # Act
    result = service._create_security_analyzer_from_string(value)

    # Assert
    assert result is None


def test_create_security_analyzer_returns_llm_analyzer():
    """_create_security_analyzer_from_string returns LLMSecurityAnalyzer for llm string."""
    # Arrange
    security_analyzer_str = 'llm'
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_create_security_analyzer_from_string',)
    )

    # Act
    result = service._create_security_analyzer_from_string(security_analyzer_str)

    # Assert
    from openhands.sdk.security import LLMSecurityAnalyzer

    assert isinstance(result, LLMSecurityAnalyzer)


def test_create_security_analyzer_logs_warning_for_unknown_value():
    """_create_security_analyzer_from_string logs warning and returns None for unknown."""
    # Arrange
    unknown_value = 'custom'
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_create_security_analyzer_from_string',)
    )

    # Act
    with patch(
        'openhands.app_server.app_conversation.app_conversation_service_base._logger'
    ) as mock_logger:
        result = service._create_security_analyzer_from_string(unknown_value)

    # Assert
    assert result is None
    mock_logger.warning.assert_called_once()


def test_select_confirmation_policy_when_disabled_returns_never_confirm():
    """_select_confirmation_policy returns NeverConfirm when confirmation_mode is False."""
    # Arrange
    confirmation_mode = False
    security_analyzer = 'llm'
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_select_confirmation_policy',)
    )

    # Act
    policy = service._select_confirmation_policy(confirmation_mode, security_analyzer)

    # Assert
    from openhands.sdk.security import NeverConfirm

    assert isinstance(policy, NeverConfirm)


def test_select_confirmation_policy_llm_returns_confirm_risky():
    """_select_confirmation_policy uses ConfirmRisky when analyzer is llm."""
    # Arrange
    confirmation_mode = True
    security_analyzer = 'llm'
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_select_confirmation_policy',)
    )

    # Act
    policy = service._select_confirmation_policy(confirmation_mode, security_analyzer)

    # Assert
    from openhands.sdk.security import ConfirmRisky

    assert isinstance(policy, ConfirmRisky)


@pytest.mark.parametrize('security_analyzer', [None, '', 'none', 'custom'])
def test_select_confirmation_policy_non_llm_returns_always_confirm(
    security_analyzer,
):
    """_select_confirmation_policy falls back to AlwaysConfirm for non-llm values."""
    # Arrange
    confirmation_mode = True
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('_select_confirmation_policy',)
    )

    # Act
    policy = service._select_confirmation_policy(confirmation_mode, security_analyzer)

    # Assert
    from openhands.sdk.security import AlwaysConfirm

    assert isinstance(policy, AlwaysConfirm)


@pytest.mark.asyncio
async def test_set_security_analyzer_skips_when_no_session_key():
    """_set_security_analyzer_from_settings exits early without session_api_key."""
    # Arrange
    agent_server_url = 'https://agent.example.com'
    conversation_id = uuid4()
    httpx_client = AsyncMock()
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            '_create_security_analyzer_from_string',
            '_set_security_analyzer_from_settings',
        ),
    )

    with patch.object(service, '_create_security_analyzer_from_string') as mock_create:
        # Act
        await service._set_security_analyzer_from_settings(
            agent_server_url=agent_server_url,
            session_api_key=None,
            conversation_id=conversation_id,
            security_analyzer_str='llm',
            httpx_client=httpx_client,
        )

    # Assert
    mock_create.assert_not_called()
    httpx_client.post.assert_not_called()


@pytest.mark.asyncio
async def test_set_security_analyzer_skips_when_analyzer_none():
    """_set_security_analyzer_from_settings skips API call when analyzer resolves to None."""
    # Arrange
    agent_server_url = 'https://agent.example.com'
    session_api_key = 'session-key'
    conversation_id = uuid4()
    httpx_client = AsyncMock()
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            '_create_security_analyzer_from_string',
            '_set_security_analyzer_from_settings',
        ),
    )

    with patch.object(
        service, '_create_security_analyzer_from_string', return_value=None
    ) as mock_create:
        # Act
        await service._set_security_analyzer_from_settings(
            agent_server_url=agent_server_url,
            session_api_key=session_api_key,
            conversation_id=conversation_id,
            security_analyzer_str='none',
            httpx_client=httpx_client,
        )

    # Assert
    mock_create.assert_called_once_with('none')
    httpx_client.post.assert_not_called()


class DummyAnalyzer:
    """Simple analyzer stub for testing model_dump contract."""

    def __init__(self, payload: dict):
        self._payload = payload

    def model_dump(self) -> dict:
        return self._payload


@pytest.mark.asyncio
async def test_set_security_analyzer_successfully_calls_agent_server():
    """_set_security_analyzer_from_settings posts analyzer payload when available."""
    # Arrange
    agent_server_url = 'https://agent.example.com'
    session_api_key = 'session-key'
    conversation_id = uuid4()
    analyzer_payload = {'type': 'llm'}
    httpx_client = AsyncMock()
    http_response = MagicMock()
    http_response.raise_for_status = MagicMock()
    httpx_client.post.return_value = http_response
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            '_create_security_analyzer_from_string',
            '_set_security_analyzer_from_settings',
        ),
    )

    analyzer = DummyAnalyzer(analyzer_payload)

    with (
        patch.object(
            service,
            '_create_security_analyzer_from_string',
            return_value=analyzer,
        ) as mock_create,
        patch(
            'openhands.app_server.app_conversation.app_conversation_service_base._logger'
        ) as mock_logger,
    ):
        # Act
        await service._set_security_analyzer_from_settings(
            agent_server_url=agent_server_url,
            session_api_key=session_api_key,
            conversation_id=conversation_id,
            security_analyzer_str='llm',
            httpx_client=httpx_client,
        )

    # Assert
    mock_create.assert_called_once_with('llm')
    httpx_client.post.assert_awaited_once_with(
        f'{agent_server_url}/api/conversations/{conversation_id}/security_analyzer',
        json={'security_analyzer': analyzer_payload},
        headers={'X-Session-API-Key': session_api_key},
        timeout=30.0,
    )
    http_response.raise_for_status.assert_called_once()
    mock_logger.info.assert_called()


@pytest.mark.asyncio
async def test_set_security_analyzer_logs_warning_on_failure():
    """_set_security_analyzer_from_settings warns but does not raise on errors."""
    # Arrange
    agent_server_url = 'https://agent.example.com'
    session_api_key = 'session-key'
    conversation_id = uuid4()
    analyzer_payload = {'type': 'llm'}
    httpx_client = AsyncMock()
    httpx_client.post.side_effect = RuntimeError('network down')
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            '_create_security_analyzer_from_string',
            '_set_security_analyzer_from_settings',
        ),
    )

    analyzer = DummyAnalyzer(analyzer_payload)

    with (
        patch.object(
            service,
            '_create_security_analyzer_from_string',
            return_value=analyzer,
        ) as mock_create,
        patch(
            'openhands.app_server.app_conversation.app_conversation_service_base._logger'
        ) as mock_logger,
    ):
        # Act
        await service._set_security_analyzer_from_settings(
            agent_server_url=agent_server_url,
            session_api_key=session_api_key,
            conversation_id=conversation_id,
            security_analyzer_str='llm',
            httpx_client=httpx_client,
        )

    # Assert
    mock_create.assert_called_once_with('llm')
    httpx_client.post.assert_awaited_once()
    mock_logger.warning.assert_called()


# =============================================================================
# Tests for _configure_git_user_settings
# =============================================================================


def _create_service_with_mock_user_context(
    user_info: MockUserInfo, bind_methods: tuple[str, ...] | None = None
) -> tuple:
    """Create a mock service with selected real methods bound for testing.

    Uses MagicMock for the service but binds the real method for testing.

    Returns a tuple of (service, mock_user_context) for testing.
    """
    mock_user_context = MagicMock()
    mock_user_context.get_user_info = AsyncMock(return_value=user_info)
    # No GPG key configured by default; _configure_gpg_signing is a no-op.
    mock_user_context.get_secrets = AsyncMock(return_value={})

    # Create a simple mock service and set required attribute
    service = MagicMock()
    service.user_context = mock_user_context
    methods_to_bind = ['_configure_git_user_settings', '_configure_gpg_signing']
    if bind_methods:
        methods_to_bind.extend(bind_methods)
        if 'clone_or_init_git_repo' in bind_methods:
            methods_to_bind.append('_clone_repository')
        # Remove potential duplicates while keeping order
        methods_to_bind = list(dict.fromkeys(methods_to_bind))

    # Bind actual methods from the real class to test implementations directly
    for method_name in methods_to_bind:
        real_method = getattr(AppConversationServiceBase, method_name)
        setattr(service, method_name, MethodType(real_method, service))

    return service, mock_user_context


@pytest.fixture
def mock_workspace():
    """Create a mock workspace instance for testing."""
    return MockWorkspace(working_dir='/workspace/project')


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_uses_shallow_clone_by_default(mock_workspace):
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )

    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch=None,
        git_provider=ProviderType.GITHUB,
    )

    await service.clone_or_init_git_repo(task, mock_workspace)

    mock_workspace.execute_command.assert_any_call(
        'git clone --depth 1 https://github.com/owner/repo.git repo',
        mock_workspace.working_dir,
        120,
    )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_clones_with_the_chosen_git_provider(
    mock_workspace,
):
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://oauth2:b@gitlab.b.example.com/tofarr/servey.git'
    )
    task = Mock()
    task.request = Mock(
        selected_repository='tofarr/servey',
        selected_branch=None,
        git_provider=ProviderType.GITLAB,
        git_provider_id=12,
    )

    await service.clone_or_init_git_repo(task, mock_workspace)

    mock_user_context.get_authenticated_git_url.assert_awaited_once_with(
        'tofarr/servey', specified_provider=ProviderType.GITLAB, git_provider_id=12
    )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_shallow_clones_selected_branch(mock_workspace):
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )

    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch='feature-branch',
        git_provider=ProviderType.GITHUB,
    )

    await service.clone_or_init_git_repo(task, mock_workspace)

    mock_workspace.execute_command.assert_any_call(
        'git clone --depth 1 --branch feature-branch https://github.com/owner/repo.git repo',
        mock_workspace.working_dir,
        120,
    )


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_preserves_full_clone_when_enabled(
    mock_workspace,
):
    user_info = MockUserInfo(git_full_clone=True)
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )

    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch='feature-branch',
        git_provider=ProviderType.GITHUB,
    )

    await service.clone_or_init_git_repo(task, mock_workspace)

    mock_workspace.execute_command.assert_any_call(
        'git clone https://github.com/owner/repo.git repo',
        mock_workspace.working_dir,
        120,
    )
    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    assert not any('git clone --depth 1' in command for command in commands)


@pytest.mark.asyncio
async def test_clone_or_init_git_repo_quotes_selected_branch_before_checkout(
    mock_workspace,
):
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )

    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch='feature>tmp',
    )

    await service.clone_or_init_git_repo(task, mock_workspace)

    mock_workspace.execute_command.assert_any_call(
        "git checkout 'feature>tmp'",
        Path(mock_workspace.working_dir) / 'repo',
    )


def _workspace_with_failing_clone(
    stderr: str, repository_present: bool = False
) -> MockWorkspace:
    """A workspace whose ``git clone`` exits 128; other commands succeed.

    ``repository_present`` says whether the clone target already holds a
    checkout, as when a sub-conversation shares its parent's sandbox.
    """
    workspace = MockWorkspace(working_dir='/workspace/project')

    async def execute_command(command, cwd=None, timeout=None):
        if ' clone ' in command:
            return MockCommandResult(exit_code=128, stderr=stderr)
        if command.startswith('test -d '):
            return MockCommandResult(exit_code=0 if repository_present else 1)
        return MockCommandResult()

    workspace.execute_command = AsyncMock(side_effect=execute_command)
    return workspace


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('git_provider', 'repository', 'remote_url'),
    [
        (ProviderType.GITHUB, 'owner/repo', 'https://github.com/owner/repo.git'),
        (
            ProviderType.AZURE_DEVOPS,
            'org/project/repo',
            'https://dev.azure.com/org/project/_git/repo',
        ),
    ],
)
async def test_failed_selected_repository_clone_is_not_silent(
    git_provider, repository, remote_url
):
    """A failed clone stops setup instead of continuing on an empty workspace."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(return_value=remote_url)
    mock_user_context.get_latest_token = AsyncMock(return_value='entra.access.token')
    workspace = _workspace_with_failing_clone(
        'fatal: Remote branch missing not found in upstream origin'
    )
    task = Mock()
    task.request = Mock(
        selected_repository=repository,
        selected_branch='missing',
        git_provider=git_provider,
    )

    with pytest.raises(ValueError, match='clone') as exc_info:
        await service.clone_or_init_git_repo(task, workspace)

    assert f"{repository!r} at branch 'missing'" in str(exc_info.value)
    commands = [call.args[0] for call in workspace.execute_command.call_args_list]
    assert any(' clone ' in command for command in commands)
    assert not any(command.startswith('git checkout') for command in commands), (
        'checkout ran in a directory the failed clone never created'
    )


@pytest.mark.asyncio
async def test_clone_into_an_existing_checkout_keeps_using_it():
    """A sub-conversation sharing its parent's sandbox reuses the parent's clone."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )
    workspace = _workspace_with_failing_clone(
        "fatal: destination path 'repo' already exists and is not an empty directory.",
        repository_present=True,
    )
    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch=None,
        git_provider=ProviderType.GITHUB,
    )

    await service.clone_or_init_git_repo(task, workspace)

    checkouts = [
        call
        for call in workspace.execute_command.call_args_list
        if call.args[0].startswith('git checkout -b openhands-workspace-')
    ]
    assert len(checkouts) == 1
    assert checkouts[0].args[1] == Path('/workspace/project') / 'repo'


@pytest.mark.asyncio
async def test_same_workspace_start_leaves_an_existing_checkout_on_its_branch():
    """A conversation started in another's workspace must not move its branch."""
    # Arrange
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://github.com/owner/repo.git'
    )
    workspace = _workspace_with_failing_clone(
        "fatal: destination path 'repo' already exists and is not an empty directory.",
        repository_present=True,
    )
    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch='main',
        git_provider=ProviderType.GITHUB,
        sandbox_workspace=SandboxWorkspace.SAME,
    )

    # Act
    await service.clone_or_init_git_repo(task, workspace)

    # Assert
    commands = [call.args[0] for call in workspace.execute_command.call_args_list]
    assert not any(command.startswith('git checkout') for command in commands)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
async def test_existing_checkout_check_runs_in_a_real_shell(tmp_path):
    """Run the produced check for real, with a repository name that needs quoting."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://dev.azure.com/org/project/_git/My%20Repo'
    )
    mock_user_context.get_latest_token = AsyncMock(return_value=None)
    workspace = _workspace_with_failing_clone('fatal: Authentication failed')
    task = Mock()
    task.request = Mock(
        selected_repository='org/project/My Repo',
        selected_branch=None,
        git_provider=ProviderType.AZURE_DEVOPS,
    )

    with pytest.raises(ValueError):
        await service.clone_or_init_git_repo(task, workspace)

    check = next(
        call.args[0]
        for call in workspace.execute_command.call_args_list
        if call.args[0].startswith('test -d ')
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith('GIT_')
    }
    env.update(HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM='1')

    def check_exit_code() -> int:
        return subprocess.run(
            ['sh', '-c', check], cwd=tmp_path, env=env, capture_output=True
        ).returncode

    # Nothing cloned yet.
    assert check_exit_code() != 0
    # An empty repository, as a failed clone can leave behind, is not a checkout.
    repo = tmp_path / 'My Repo'
    subprocess.run(['git', 'init', '-q', str(repo)], env=env, check=True)
    assert check_exit_code() != 0
    # A repository with a commit is.
    subprocess.run(
        [
            'git',
            '-C',
            str(repo),
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.com',
            'commit',
            '--allow-empty',
            '-q',
            '-m',
            'initial',
        ],
        env=env,
        check=True,
    )
    assert check_exit_code() == 0


@pytest.mark.asyncio
async def test_failed_clone_error_does_not_include_credentials():
    """The error names the repository, never the token-bearing URL or git output."""
    token = 'ghp_cloneSecretValue123'
    remote_url = f'https://x-access-token:{token}@github.com/owner/repo.git'
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(return_value=remote_url)
    workspace = _workspace_with_failing_clone(
        f"fatal: unable to access '{remote_url}/': "
        'The requested URL returned error: 403'
    )
    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch=None,
        git_provider=ProviderType.GITHUB,
    )

    with (
        patch(
            'openhands.app_server.app_conversation.app_conversation_service_base._logger'
        ) as mock_logger,
        pytest.raises(ValueError) as exc_info,
    ):
        await service.clone_or_init_git_repo(task, workspace)

    message = str(exc_info.value)
    assert 'owner/repo' in message
    assert token not in message
    assert 'x-access-token' not in message
    assert 'unable to access' not in message
    # The server log keeps git's output for debugging, without the credential.
    logged = ' '.join(
        str(arg) for call in mock_logger.warning.call_args_list for arg in call.args
    )
    assert 'unable to access' in logged
    assert token not in logged


@pytest.mark.asyncio
async def test_failed_azure_devops_clone_error_does_not_include_bearer_token():
    """The Entra bearer token sent with the clone stays out of the error."""
    bearer_token = 'entra.access.token'
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value='https://dev.azure.com/org/project/_git/repo'
    )
    mock_user_context.get_latest_token = AsyncMock(return_value=bearer_token)
    workspace = _workspace_with_failing_clone('fatal: Authentication failed')
    task = Mock()
    task.request = Mock(
        selected_repository='org/project/repo',
        selected_branch=None,
        git_provider=ProviderType.AZURE_DEVOPS,
    )

    with pytest.raises(ValueError) as exc_info:
        await service.clone_or_init_git_repo(task, workspace)

    clone_command = next(
        call.args[0]
        for call in workspace.execute_command.call_args_list
        if ' clone ' in call.args[0]
    )
    assert bearer_token in clone_command
    assert bearer_token not in str(exc_info.value)


def _azure_devops_provider_handler(orgs: list[str]):
    """A provider handler mock whose Azure DevOps installations are ``orgs``."""
    handler = MagicMock()
    handler.provider_tokens = {ProviderType.AZURE_DEVOPS: object()}
    handler.get_azure_devops_organizations = AsyncMock(return_value=orgs)
    return handler


@pytest.mark.asyncio
async def test_configure_azure_devops_git_credentials_writes_token_file_and_helper(
    mock_workspace,
):
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=('_configure_azure_devops_git_credentials', '_upload_secret_file'),
    )
    service.web_url = 'https://app.example.com'
    # The user belongs to a second Azure DevOps org beyond the selected repo's.
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_azure_devops_provider_handler(['org', 'org2'])
    )
    _answer_home(mock_workspace)

    await service._configure_azure_devops_git_credentials(
        mock_workspace, 'header.payload.signature', 'org/project/repo'
    )

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    helper_command = next(c for c in commands if 'azure-devops-credential-helper' in c)
    # The helper authenticates via the webhooks secrets endpoint, reading the
    # per-conversation JWT from the token file — not the session key or a
    # startup env var.
    assert 'azure-devops-access-token' in helper_command
    assert '/api/v1/webhooks/secrets' in helper_command
    assert 'X-Access-Token' in helper_command
    assert 'OH_SESSION_API_KEYS_0' not in helper_command
    assert 'SESSION_API_KEY' not in helper_command
    assert '/api/v1/sandboxes/' not in helper_command
    # The JWT itself is uploaded, never part of a command (the bash API keeps
    # those on the sandbox volume), and the file is locked down right after.
    assert not any('header.payload.signature' in c for c in commands)
    mock_workspace.file_upload.assert_awaited_once_with(
        b'header.payload.signature',
        f'{_SANDBOX_HOME}/.openhands/azure-devops-access-token',
    )
    config_command = next(
        c for c in commands if 'credential.https://dev.azure.com/org.helper' in c
    )
    assert (
        f'chmod 600 {_SANDBOX_HOME}/.openhands/azure-devops-access-token'
        in config_command
    )
    # Installed globally for every org the user belongs to.
    assert 'git config --global' in config_command
    assert 'credential.https://dev.azure.com/org2.helper' in config_command
    assert 'git config --local' not in config_command


@pytest.mark.asyncio
async def test_configure_azure_devops_git_credentials_skips_config_when_upload_fails(
    mock_workspace,
):
    """Without the token file the helper has nothing to exchange, so git is
    left unconfigured rather than pointed at a helper that cannot answer."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=('_configure_azure_devops_git_credentials', '_upload_secret_file'),
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_azure_devops_provider_handler(['org'])
    )
    _answer_home(mock_workspace)
    mock_workspace.file_upload = AsyncMock(side_effect=_upload_failed('disk full'))

    await service._configure_azure_devops_git_credentials(
        mock_workspace, 'header.payload.signature', 'org/project/repo'
    )

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    assert not any('git config' in c for c in commands)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
async def test_configure_azure_devops_git_credentials_command_runs(tmp_path):
    """Run the setup for real in a scratch ``HOME`` and assert it takes effect.

    The substring assertions above mock the executor, so they cannot catch a
    command that assembles correctly but fails at runtime (e.g. a quoted
    ``$HOME`` that never expands and aborts the ``&&`` chain before any
    ``git config``). This runs the exact commands and checks the token file
    and per-org git config actually land.
    """
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=('_configure_azure_devops_git_credentials', '_upload_secret_file'),
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_azure_devops_provider_handler(['org', 'org2'])
    )
    workspace, env = _scratch_home_workspace(tmp_path)

    await service._configure_azure_devops_git_credentials(
        workspace, 'header.payload.signature', 'org/project/repo'
    )

    token_file = tmp_path / '.openhands' / 'azure-devops-access-token'
    assert token_file.read_text() == 'header.payload.signature'
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert (tmp_path / '.openhands' / 'azure-devops-credential-helper').exists()

    # The && chain reached the git config steps for every org.
    for org in ('org', 'org2'):
        helper = subprocess.run(
            [
                'git',
                'config',
                '--global',
                '--get-all',
                f'credential.https://dev.azure.com/{org}.helper',
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert helper.returncode == 0
        assert 'azure-devops-credential-helper' in helper.stdout


@pytest.mark.asyncio
async def test_configure_azure_devops_git_credentials_skips_without_token(
    mock_workspace,
):
    user_info = MockUserInfo()
    service, _ = _create_service_with_mock_user_context(
        user_info,
        bind_methods=('_configure_azure_devops_git_credentials',),
    )
    service.web_url = 'https://app.example.com'

    # No token minted for this conversation → leave the sandbox untouched.
    await service._configure_azure_devops_git_credentials(
        mock_workspace, None, 'org/project/repo'
    )

    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
async def test_azure_devops_git_credentials_logs_without_web_url(mock_workspace):
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(
        user_info,
        bind_methods=('_configure_azure_devops_git_credentials',),
    )
    service.web_url = None
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_azure_devops_provider_handler(['org'])
    )

    with patch(
        'openhands.app_server.app_conversation.app_conversation_service_base._logger.debug'
    ) as mock_debug:
        await service._configure_azure_devops_git_credentials(
            mock_workspace, 'header.payload.signature', 'org/project/repo'
        )

    mock_debug.assert_called_once_with(
        'Azure DevOps git credential helper has no configured web_url; '
        'it will rely on OH_WEBHOOKS_0_BASE_URL at runtime.'
    )


def _git_credential_provider_handler(hosts: dict):
    """A provider handler mock whose git hosts are ``hosts`` (provider → (protocol, host))."""
    handler = MagicMock()
    handler.provider_tokens = {provider: object() for provider in hosts}
    handler.get_git_host = Mock(side_effect=lambda provider: hosts[provider])
    return handler


_GIT_CREDENTIAL_BIND = (
    '_configure_git_credential_helpers',
    '_git_credential_username',
    '_upload_secret_file',
)


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_installs_one_helper_per_provider_host(
    mock_workspace,
):
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_git_credential_provider_handler(
            {
                ProviderType.GITLAB: ('https', 'gitlab.example.com'),
                ProviderType.GITHUB: ('https', 'github.com'),
            }
        )
    )
    _answer_home(mock_workspace)

    await service._configure_git_credential_helpers(
        mock_workspace,
        {'gitlab': 'jwt.gitlab', 'github': 'jwt.github', 'azure_devops': 'jwt.ado'},
    )

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    setup, config = commands
    # The helper and a private token directory go in first; the helper
    # exchanges each JWT at the webhooks secrets endpoint, reading it from the
    # file — not the session key or a startup env var.
    assert 'token_dir="$HOME/.openhands/git-credentials"' in setup
    assert 'chmod 700 "$token_dir"' in setup
    assert '/api/v1/webhooks/secrets' in setup
    assert 'X-Access-Token' in setup
    assert 'OH_SESSION_API_KEYS_0' not in setup
    assert 'SESSION_API_KEY' not in setup
    # One per-conversation JWT file per provider, uploaded rather than written
    # by a command (the bash API keeps those on the sandbox volume), then made
    # mode 600. Azure DevOps keeps its own helper and is not configured here.
    token_dir = f'{_SANDBOX_HOME}/.openhands/git-credentials'
    assert [c.args for c in mock_workspace.file_upload.await_args_list] == [
        (b'jwt.gitlab', f'{token_dir}/gitlab.token'),
        (b'jwt.github', f'{token_dir}/github.token'),
    ]
    assert not any(
        token in c
        for c in commands
        for token in ('jwt.gitlab', 'jwt.github', 'jwt.ado')
    )
    assert f'chmod 600 {token_dir}/gitlab.token' in config
    assert f'chmod 600 {token_dir}/github.token' in config
    assert 'dev.azure.com' not in config
    # Global, per provider host, with the username that provider pairs with a token.
    assert 'git config --global' in config
    assert 'git config --local' not in config
    assert 'credential.https://gitlab.example.com.username oauth2' in config
    assert 'credential.https://gitlab.example.com.helper' in config
    assert 'credential.https://github.com.username x-access-token' in config
    assert 'credential.https://github.com.helper' in config


def test_credential_helper_key_round_trips():
    assert credential_helper_key(ProviderType.GITLAB) == 'gitlab'
    assert credential_helper_key(ProviderType.GITLAB, 12) == 'gitlab-12'
    assert credential_helper_key(ProviderType.BITBUCKET_DATA_CENTER, 3) == (
        'bitbucket_data_center-3'
    )
    for provider in ProviderType:
        for git_provider_id in (None, 7):
            key = credential_helper_key(provider, git_provider_id)
            assert parse_credential_helper_key(key) == (provider, git_provider_id)


def test_credential_helper_key_of_an_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        parse_credential_helper_key('nonsense-3')


def test_request_git_provider_ids_lists_each_distinct_id_primary_first():
    request = AppConversationStartRequest(
        git_provider_id=12,
        additional_repositories=[
            AdditionalRepositoryRequest(
                repository='a/b', git_provider=ProviderType.GITLAB, git_provider_id=13
            ),
            AdditionalRepositoryRequest(
                repository='a/c', git_provider=ProviderType.GITLAB, git_provider_id=12
            ),
            AdditionalRepositoryRequest(
                repository='a/d', git_provider=ProviderType.GITHUB
            ),
        ],
    )

    assert request_git_provider_ids(request) == [12, 13]
    assert request_git_provider_ids(AppConversationStartRequest()) == []


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_gives_each_row_its_own_host_and_file(
    mock_workspace,
):
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    handlers = {
        None: _git_credential_provider_handler(
            {ProviderType.GITLAB: ('https', 'gitlab.example.com')}
        ),
        12: _git_credential_provider_handler(
            {ProviderType.GITLAB: ('https', 'gitlab.other.example.org')}
        ),
    }
    mock_user_context.get_provider_handler = AsyncMock(
        side_effect=lambda git_provider_id=None: handlers[git_provider_id]
    )
    _answer_home(mock_workspace)

    await service._configure_git_credential_helpers(
        mock_workspace, {'gitlab': 'jwt.default', 'gitlab-12': 'jwt.twelve'}
    )

    token_dir = f'{_SANDBOX_HOME}/.openhands/git-credentials'
    assert [c.args for c in mock_workspace.file_upload.await_args_list] == [
        (b'jwt.default', f'{token_dir}/gitlab.token'),
        (b'jwt.twelve', f'{token_dir}/gitlab-12.token'),
    ]
    config = mock_workspace.execute_command.call_args_list[-1].args[0]
    assert 'credential.https://gitlab.example.com.helper' in config
    assert 'credential.https://gitlab.other.example.org.helper' in config
    assert 'credential.https://gitlab.other.example.org.username oauth2' in config
    assert '"$helper\\" gitlab-12' in config
    assert [c.args for c in mock_user_context.get_provider_handler.await_args_list] == [
        (None,),
        (12,),
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
async def test_configure_git_credential_helpers_command_and_helper_run(tmp_path):
    """Run the setup and the installed helper for real.

    The setup runs in a scratch ``HOME``; the helper is exercised with a
    stand-in ``curl`` so the exchange response is controlled: a bare token
    becomes the password (git supplies the configured username), and a
    ``user:secret`` token carries its username.
    """
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_git_credential_provider_handler(
            {ProviderType.GITLAB: ('https', 'gitlab.example.com')}
        )
    )
    workspace, env = _scratch_home_workspace(tmp_path)

    prefixes = await service._configure_git_credential_helpers(
        workspace, {'gitlab': 'header.payload.signature'}
    )

    assert prefixes == {'https://gitlab.example.com'}
    token_file = tmp_path / '.openhands' / 'git-credentials' / 'gitlab.token'
    assert token_file.read_text() == 'header.payload.signature'
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
    helper = tmp_path / '.openhands' / 'git-credential-helper'
    assert os.access(helper, os.X_OK)
    for key, expected in (
        ('credential.https://gitlab.example.com.username', 'oauth2'),
        ('credential.https://gitlab.example.com.helper', f'!"{helper}" gitlab'),
    ):
        got = subprocess.run(
            ['git', 'config', '--global', '--get', key],
            env=env,
            capture_output=True,
            text=True,
        )
        assert got.returncode == 0
        assert got.stdout.strip() == expected

    # Stand-in curl: records the request and answers with FAKE_SECRET.
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    (fake_bin / 'curl').write_text(
        '#!/bin/sh\nprintf %s "$*" > "$HOME/curl-args"\nprintf %s "$FAKE_SECRET"\n'
    )
    (fake_bin / 'curl').chmod(0o700)
    env['PATH'] = f'{fake_bin}:{env["PATH"]}'
    env['OH_WEBHOOKS_0_BASE_URL'] = 'https://app.example.com/api/v1/webhooks'

    env['FAKE_SECRET'] = 'glpat-bare-token'
    got = subprocess.run(
        [str(helper), 'gitlab', 'get'],
        input='protocol=https\nhost=gitlab.example.com\n\n',
        env=env,
        capture_output=True,
        text=True,
    )
    assert got.returncode == 0, got.stderr
    assert got.stdout == 'password=glpat-bare-token\n'
    curl_args = (tmp_path / 'curl-args').read_text()
    assert 'X-Access-Token: header.payload.signature' in curl_args
    assert 'https://app.example.com/api/v1/webhooks/secrets' in curl_args

    env['FAKE_SECRET'] = 'alice@example.com:api-token'
    got = subprocess.run(
        [str(helper), 'gitlab', 'get'],
        input='protocol=https\nhost=gitlab.example.com\n\n',
        env=env,
        capture_output=True,
        text=True,
    )
    assert got.stdout == 'username=alice@example.com\npassword=api-token\n'

    # A Bitbucket token stored as x-token-auth:<token> is not a user: git keeps
    # the username configured for the host (the Data Center lookup may have
    # chosen the token owner's name for servers that reject x-token-auth).
    env['FAKE_SECRET'] = 'x-token-auth:access-token'
    got = subprocess.run(
        [str(helper), 'gitlab', 'get'],
        input='protocol=https\nhost=gitlab.example.com\n\n',
        env=env,
        capture_output=True,
        text=True,
    )
    assert got.stdout == 'password=access-token\n'


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_skips_without_tokens(mock_workspace):
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'

    for tokens in (None, {}, Mock(), {'azure_devops': 'jwt.ado'}):
        await service._configure_git_credential_helpers(mock_workspace, tokens)

    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_bitbucket_dc_username_from_service(
    mock_workspace,
):
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    handler = _git_credential_provider_handler(
        {ProviderType.BITBUCKET_DATA_CENTER: ('https', 'bitbucket.internal')}
    )
    dc_service = MagicMock()
    dc_service.get_git_credentials = AsyncMock(return_value=('alice', 'personal-token'))
    handler.get_service = Mock(return_value=dc_service)
    mock_user_context.get_provider_handler = AsyncMock(return_value=handler)
    _answer_home(mock_workspace)

    await service._configure_git_credential_helpers(
        mock_workspace, {'bitbucket_data_center': 'jwt.dc'}
    )

    command = mock_workspace.execute_command.call_args.args[0]
    assert 'credential.https://bitbucket.internal.username alice' in command
    assert 'personal-token' not in command  # only the exchange JWT is written


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_skips_insecure_host(mock_workspace):
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    handler = MagicMock()
    handler.get_git_host = Mock(side_effect=ValueError('insecure'))
    mock_user_context.get_provider_handler = AsyncMock(return_value=handler)

    await service._configure_git_credential_helpers(mock_workspace, {'forgejo': 'jwt'})

    mock_workspace.execute_command.assert_not_called()


def test_git_credential_helper_script_auth_source():
    """The helper reads the provider's JWT file, not the env or session key."""
    script = _git_credential_helper_script('https://app.example.com')

    assert 'git-credentials/$provider.token' in script
    assert '/api/v1/webhooks/secrets' in script
    assert 'X-Access-Token' in script
    assert 'OH_SESSION_API_KEYS_0' not in script
    assert 'SESSION_API_KEY' not in script
    assert 'X-Session-API-Key' not in script
    assert '/api/v1/sandboxes/' not in script


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_reports_the_configured_hosts(
    mock_workspace,
):
    """The ``<protocol>://<host>`` contexts whose helper is in place are
    returned, so the clones under them can leave the token out of their remote
    URL; Azure DevOps is not among them."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_git_credential_provider_handler(
            {
                ProviderType.GITLAB: ('https', 'gitlab.example.com'),
                ProviderType.GITHUB: ('https', 'github.com'),
            }
        )
    )
    _answer_home(mock_workspace)

    prefixes = await service._configure_git_credential_helpers(
        mock_workspace,
        {'gitlab': 'jwt.gitlab', 'github': 'jwt.github', 'azure_devops': 'jwt.ado'},
    )

    assert prefixes == {'https://gitlab.example.com', 'https://github.com'}


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_skips_a_provider_whose_upload_fails(
    mock_workspace,
):
    """A provider whose JWT did not land is neither configured nor reported:
    its clones keep the authenticated URL instead of a helper with no token."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_git_credential_provider_handler(
            {
                ProviderType.GITLAB: ('https', 'gitlab.example.com'),
                ProviderType.GITHUB: ('https', 'github.com'),
            }
        )
    )
    _answer_home(mock_workspace)

    async def upload(source, destination):
        if destination.endswith('/gitlab.token'):
            return await _upload_failed('disk full')(source, destination)
        return await _upload_ok(source, destination)

    mock_workspace.file_upload = AsyncMock(side_effect=upload)

    prefixes = await service._configure_git_credential_helpers(
        mock_workspace, {'gitlab': 'jwt.gitlab', 'github': 'jwt.github'}
    )

    assert prefixes == {'https://github.com'}
    config = mock_workspace.execute_command.call_args.args[0]
    assert 'credential.https://github.com.helper' in config
    assert 'gitlab.example.com' not in config


@pytest.mark.asyncio
async def test_configure_git_credential_helpers_reports_nothing_when_setup_fails():
    """A failed install must not break the start: no provider is reported, so
    the clones keep their authenticated URL."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=_GIT_CREDENTIAL_BIND
    )
    service.web_url = 'https://app.example.com'
    mock_user_context.get_provider_handler = AsyncMock(
        return_value=_git_credential_provider_handler(
            {ProviderType.GITHUB: ('https', 'github.com')}
        )
    )
    workspace = MockWorkspace(working_dir='/workspace/project')
    workspace.execute_command = AsyncMock(
        return_value=MockCommandResult(exit_code=1, stderr='read-only file system')
    )

    prefixes = await service._configure_git_credential_helpers(
        workspace, {'github': 'jwt.github'}
    )

    assert prefixes == set()


_GITHUB_TOKEN_URL = 'https://ghp_cloneSecret@github.com/owner/repo.git'


def _git_credential_clone_service():
    """A service cloning ``owner/repo`` from GitHub with a token-bearing URL."""
    service, mock_user_context = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'clone_or_init_git_repo',
            '_get_azure_devops_bearer_token_for_git',
            '_strip_origin_credentials',
        ),
    )
    service.init_git_in_empty_workspace = True
    mock_user_context.get_authenticated_git_url = AsyncMock(
        return_value=_GITHUB_TOKEN_URL
    )
    return service


def _github_clone_task(credential_prefixes: set[str]):
    """A start task whose setup flow installed a credential helper for each of
    the ``<protocol>://<host>`` contexts in ``credential_prefixes``."""
    task = Mock()
    task.request = Mock(
        selected_repository='owner/repo',
        selected_branch=None,
        git_provider=ProviderType.GITHUB,
    )
    task._git_credential_prefixes = credential_prefixes
    return task


def _commands(workspace) -> list[str]:
    return [call.args[0] for call in workspace.execute_command.call_args_list]


@pytest.mark.asyncio
async def test_clone_leaves_the_token_out_of_the_url_with_a_credential_helper(
    mock_workspace,
):
    """With the provider's credential helper installed, the clone URL carries
    no credentials, so the git token never reaches ``.git/config``."""
    service = _git_credential_clone_service()

    await service.clone_or_init_git_repo(
        _github_clone_task({'https://github.com'}), mock_workspace
    )

    commands = _commands(mock_workspace)
    assert 'git clone --depth 1 https://github.com/owner/repo.git repo' in commands
    assert not any('ghp_cloneSecret' in c for c in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize('credential_prefixes', [set(), {'https://gitlab.com'}])
async def test_clone_keeps_authenticated_url_without_a_credential_helper(
    mock_workspace, credential_prefixes
):
    """No helper for the URL's host (nothing minted, or the setup failed):
    the clone is unchanged."""
    service = _git_credential_clone_service()

    await service.clone_or_init_git_repo(
        _github_clone_task(credential_prefixes), mock_workspace
    )

    assert f'git clone --depth 1 {_GITHUB_TOKEN_URL} repo' in _commands(mock_workspace)


@pytest.mark.asyncio
async def test_shared_sandbox_clone_strips_credentials_from_existing_origin():
    """A repository an earlier conversation cloned with the token in ``origin``
    is rewritten to the clean URL once the helper supplies the credential."""
    service = _git_credential_clone_service()
    workspace = MockWorkspace(working_dir='/workspace/project')

    async def execute_command(command, cwd=None, timeout=None):
        if ' clone ' in command:
            return MockCommandResult(exit_code=128, stderr='already exists')
        if command == 'git remote get-url origin':
            return MockCommandResult(stdout=f'{_GITHUB_TOKEN_URL}\n')
        return MockCommandResult()

    workspace.execute_command = AsyncMock(side_effect=execute_command)

    await service.clone_or_init_git_repo(
        _github_clone_task({'https://github.com'}), workspace
    )

    assert 'git remote set-url origin https://github.com/owner/repo.git' in _commands(
        workspace
    )


@pytest.mark.asyncio
async def test_configure_git_user_settings_both_name_and_email(mock_workspace):
    """Test configuring both git user name and email."""
    user_info = MockUserInfo(
        git_user_name='Test User', git_user_email='test@example.com'
    )
    service, mock_user_context = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    # Verify get_user_info was called
    mock_user_context.get_user_info.assert_called_once()

    # Verify both git config commands were executed
    assert mock_workspace.execute_command.call_count == 2

    # Check git config user.name call
    mock_workspace.execute_command.assert_any_call(
        "git config --global user.name 'Test User'", '/workspace/project'
    )

    # Check git config user.email call
    mock_workspace.execute_command.assert_any_call(
        'git config --global user.email test@example.com', '/workspace/project'
    )


def _assert_git_identity(workspace: MockWorkspace, name: str, email: str) -> None:
    """Assert exactly the user.name and user.email commands were run."""
    assert workspace.execute_command.call_count == 2
    workspace.execute_command.assert_any_call(
        f'git config --global user.name {name}', '/workspace/project'
    )
    workspace.execute_command.assert_any_call(
        f'git config --global user.email {email}', '/workspace/project'
    )


@pytest.mark.asyncio
async def test_configure_git_user_settings_only_name(mock_workspace):
    """A saved name is kept; the missing email falls back to the default."""
    user_info = MockUserInfo(git_user_name='Test User', git_user_email=None)
    service, _ = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    _assert_git_identity(mock_workspace, "'Test User'", 'openhands@all-hands.dev')


@pytest.mark.asyncio
async def test_configure_git_user_settings_only_email(mock_workspace):
    """A saved email is kept; the missing name falls back to the default."""
    user_info = MockUserInfo(git_user_name=None, git_user_email='test@example.com')
    service, _ = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    _assert_git_identity(mock_workspace, 'openhands', 'test@example.com')


@pytest.mark.asyncio
async def test_configure_git_user_settings_neither_set(mock_workspace):
    """Without a saved identity, the default is set."""
    user_info = MockUserInfo(git_user_name=None, git_user_email=None)
    service, _ = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    _assert_git_identity(mock_workspace, 'openhands', 'openhands@all-hands.dev')


@pytest.mark.asyncio
async def test_configure_git_user_settings_empty_strings(mock_workspace):
    """Empty saved values are treated as missing."""
    user_info = MockUserInfo(git_user_name='', git_user_email='')
    service, _ = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    _assert_git_identity(mock_workspace, 'openhands', 'openhands@all-hands.dev')


@pytest.mark.asyncio
async def test_configure_git_user_settings_get_user_info_fails(mock_workspace):
    """Test handling of exception when get_user_info fails."""
    user_info = MockUserInfo()
    service, mock_user_context = _create_service_with_mock_user_context(user_info)
    mock_user_context.get_user_info = AsyncMock(
        side_effect=Exception('User info error')
    )

    # Should not raise exception, just log warning
    await service._configure_git_user_settings(mock_workspace)

    # Verify no git config commands were executed
    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('git') is None, reason='git not available')
async def test_configured_git_identity_lets_git_commit(mock_workspace, tmp_path):
    """Run the produced git config commands for real, then commit.

    Without them a fresh sandbox has no identity and the agent's first commit
    fails with "Please tell me who you are". ``user.useConfigOnly`` stands in
    for a sandbox whose identity cannot be guessed from its hostname.
    """
    service, _ = _create_service_with_mock_user_context(MockUserInfo())

    await service._configure_git_user_settings(mock_workspace)

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('GIT_', 'EMAIL'))
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / '.config'),
        GIT_CONFIG_NOSYSTEM='1',
        GIT_CONFIG_COUNT='1',
        GIT_CONFIG_KEY_0='user.useConfigOnly',
        GIT_CONFIG_VALUE_0='true',
    )
    for call in mock_workspace.execute_command.call_args_list:
        subprocess.run(['sh', '-c', call.args[0]], env=env, check=True)

    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], env=env, check=True)
    commit = subprocess.run(
        ['git', 'commit', '--allow-empty', '-q', '-m', 'test'],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert commit.returncode == 0, commit.stderr
    author = subprocess.run(
        ['git', 'log', '-1', '--format=%an <%ae>'],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert author.stdout.strip() == 'openhands <openhands@all-hands.dev>'


@pytest.mark.asyncio
async def test_configure_git_user_settings_name_command_fails(mock_workspace):
    """Test handling when git config user.name command fails."""
    user_info = MockUserInfo(
        git_user_name='Test User', git_user_email='test@example.com'
    )
    service, _ = _create_service_with_mock_user_context(user_info)

    # Make the first command fail (user.name), second succeed (user.email)
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=1, stderr='Permission denied'),
            MockCommandResult(exit_code=0),
        ]
    )

    # Should not raise exception
    await service._configure_git_user_settings(mock_workspace)

    # Verify both commands were still attempted
    assert mock_workspace.execute_command.call_count == 2


@pytest.mark.asyncio
async def test_configure_git_user_settings_email_command_fails(mock_workspace):
    """Test handling when git config user.email command fails."""
    user_info = MockUserInfo(
        git_user_name='Test User', git_user_email='test@example.com'
    )
    service, _ = _create_service_with_mock_user_context(user_info)

    # Make the first command succeed (user.name), second fail (user.email)
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),
            MockCommandResult(exit_code=1, stderr='Permission denied'),
        ]
    )

    # Should not raise exception
    await service._configure_git_user_settings(mock_workspace)

    # Verify both commands were still attempted
    assert mock_workspace.execute_command.call_count == 2


@pytest.mark.asyncio
async def test_configure_git_user_settings_special_characters_in_name(mock_workspace):
    """Test git user name with special characters."""
    user_info = MockUserInfo(
        git_user_name="Test O'Brien", git_user_email='test@example.com'
    )
    service, _ = _create_service_with_mock_user_context(user_info)

    await service._configure_git_user_settings(mock_workspace)

    # Verify the name is passed with special characters
    mock_workspace.execute_command.assert_any_call(
        "git config --global user.name 'Test O'\"'\"'Brien'", '/workspace/project'
    )


# =============================================================================
# Tests for _configure_gpg_signing
# =============================================================================

_SAMPLE_ARMORED_KEY = """-----BEGIN PGP PRIVATE KEY BLOCK-----

lQVYBGqNlNsBEADGnBXafqUoQI1HvWn5CZor/n7/KdHQRFfy1jJC3AMoRTJz
dummyBase64BodyOnlyForTestsDoNotImport
-----END PGP PRIVATE KEY BLOCK-----"""

_SAMPLE_COLONS_OUTPUT = (
    'sec:-:4096:1:A81B138AAC22BA50:1787663579:1819199579::::scESC::::::23::0:\n'
    'uid:-:1787663579::Test User <test@example.com>:::::::\n'
)


class MockSecretSource:
    """Mock SecretSource for testing secret resolution."""

    def __init__(self, value: str | None):
        self._value = value

    def get_value(self) -> str | None:
        return self._value


def _create_service_for_gpg_tests(
    secrets: dict[str, MockSecretSource] | None = None,
) -> tuple:
    """Create a mock service with _configure_gpg_signing and its helpers bound.

    Returns (service, mock_user_context) with get_secrets configured.
    """
    mock_user_context = MagicMock()
    mock_user_context.get_secrets = AsyncMock(return_value=secrets or {})

    service = MagicMock()
    service.user_context = mock_user_context

    methods_to_bind = [
        '_configure_gpg_signing',
        '_find_gpg_secret',
        '_decode_key_material',
        '_parse_gpg_key_info',
        '_run_git_config',
        '_upload_secret_file',
    ]
    for method_name in methods_to_bind:
        real_method = getattr(AppConversationServiceBase, method_name)
        # Static methods must not be bound (no self); instance methods need
        # binding so `self` resolves to the mock service.
        if isinstance(
            inspect.getattr_static(AppConversationServiceBase, method_name),
            staticmethod,
        ):
            setattr(service, method_name, real_method)
        else:
            setattr(service, method_name, MethodType(real_method, service))

    return service, mock_user_context


@pytest.mark.asyncio
async def test_configure_gpg_signing_no_secret_configured(mock_workspace):
    """When no GPG secret is registered, signing stays off (no commands run)."""
    service, _ = _create_service_for_gpg_tests(secrets={})

    await service._configure_gpg_signing(mock_workspace)

    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
async def test_configure_gpg_signing_empty_secret_value(mock_workspace):
    """An empty GPG secret logs a warning and runs no commands."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value='')}
    )

    await service._configure_gpg_signing(mock_workspace)

    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
async def test_configure_gpg_signing_invalid_material(mock_workspace):
    """Non-armored, non-base64 material is rejected before any commands run."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value='not-a-valid-key')}
    )

    await service._configure_gpg_signing(mock_workspace)

    mock_workspace.execute_command.assert_not_called()


@pytest.mark.asyncio
async def test_configure_gpg_signing_armored_key_enables_signing(mock_workspace):
    """A valid armored private key is imported and signing is enabled."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    # 1: write key file (ok)
    # 2: gpgconf kill agent (ok)
    # 3: gpg --import (ok)
    # 4: rm key file (ok)
    # 5: gpg --list-secret-keys (returns colons)
    # 6+: git config calls
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(exit_code=0),  # gpg --import
            MockCommandResult(exit_code=0),  # rm -f key file
            MockCommandResult(
                exit_code=0, stdout=_SAMPLE_COLONS_OUTPUT
            ),  # list secret keys
            MockCommandResult(exit_code=0),  # git config commit.gpgsign
            MockCommandResult(exit_code=0),  # git config user.signingkey
            MockCommandResult(exit_code=0),  # git config user.email
            MockCommandResult(exit_code=0),  # git config user.name
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    # The key goes in through the file upload, never a command (the bash API
    # keeps those on the sandbox volume), and is locked down before the import.
    source, key_path = mock_workspace.file_upload.await_args.args
    assert source == _SAMPLE_ARMORED_KEY.encode()
    assert key_path.startswith('/tmp/.oh-gpg-import-')
    assert not any('BEGIN PGP' in c for c in commands)
    assert f'chmod 600 {key_path} && gpg --batch --import {key_path}' in commands
    assert any('gpgconf --kill gpg-agent' in c for c in commands), (
        'gpg-agent must be reloaded before import'
    )
    assert any('gpg --batch --import' in c for c in commands), 'key must be imported'
    assert any('rm -f /tmp/.oh-gpg-import-' in c for c in commands), (
        'temp key file must be removed'
    )
    assert any(
        'gpg --list-secret-keys --keyid-format=long --with-colons' in c
        for c in commands
    ), 'must list secret keys to extract key id'
    assert any('git config --global commit.gpgsign true' in c for c in commands), (
        'signing must be enabled'
    )
    assert any(
        'git config --global user.signingkey A81B138AAC22BA50' in c for c in commands
    ), 'signing key must be pinned'
    assert any(
        'git config --global user.email test@example.com' in c for c in commands
    ), 'email must be pinned to key UID'
    assert any(
        'git config --global user.name' in c and 'Test User' in c for c in commands
    ), 'name must be pinned to key UID'


@pytest.mark.asyncio
async def test_configure_gpg_signing_base64_encoded_key(mock_workspace):
    """A base64-encoded private key is decoded and imported."""
    import base64 as b64

    encoded = b64.b64encode(_SAMPLE_ARMORED_KEY.encode()).decode()
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=encoded)}
    )
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(exit_code=0),  # gpg --import
            MockCommandResult(exit_code=0),  # rm key file
            MockCommandResult(exit_code=0, stdout=_SAMPLE_COLONS_OUTPUT),
            MockCommandResult(exit_code=0),  # commit.gpgsign
            MockCommandResult(exit_code=0),  # user.signingkey
            MockCommandResult(exit_code=0),  # user.email
            MockCommandResult(exit_code=0),  # user.name
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    # The decoded armored key is what gets uploaded.
    source, _key_path = mock_workspace.file_upload.await_args.args
    assert b'BEGIN PGP PRIVATE KEY BLOCK' in source


@pytest.mark.asyncio
async def test_configure_gpg_signing_import_fails(mock_workspace):
    """If gpg --import fails, signing is not enabled."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(
                exit_code=1, stderr='import failed'
            ),  # gpg --import fails
            MockCommandResult(exit_code=0),  # rm key file (still runs in finally)
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    # No git config commands should run after a failed import.
    assert not any('git config' in c for c in commands), (
        'no git config should run after import failure'
    )
    # Temp file still cleaned up.
    assert any('rm -f /tmp/.oh-gpg-import-' in c for c in commands)


@pytest.mark.asyncio
async def test_configure_gpg_signing_no_secret_key_imported(mock_workspace):
    """Import succeeds but no sec key (e.g. public key) -> signing disabled."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    # list-secret-keys returns empty (no sec line).
    empty_colons = ''
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(exit_code=0),  # gpg --import
            MockCommandResult(exit_code=0),  # rm key file
            MockCommandResult(exit_code=0, stdout=empty_colons),  # no sec keys
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    assert not any('git config' in c for c in commands), (
        'no git config should run when no secret key is imported'
    )


@pytest.mark.asyncio
async def test_configure_gpg_signing_case_insensitive_secret_name(mock_workspace):
    """The GPG secret name is matched case-insensitively."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'gpg_key': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(exit_code=0),  # gpg --import
            MockCommandResult(exit_code=0),  # rm key file
            MockCommandResult(exit_code=0, stdout=_SAMPLE_COLONS_OUTPUT),
            MockCommandResult(exit_code=0),  # commit.gpgsign
            MockCommandResult(exit_code=0),  # user.signingkey
            MockCommandResult(exit_code=0),  # user.email
            MockCommandResult(exit_code=0),  # user.name
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    assert mock_workspace.execute_command.call_count == 8


@pytest.mark.asyncio
async def test_configure_gpg_signing_accepts_gpg_private_key_name(mock_workspace):
    """GPG_PRIVATE_KEY is accepted as an alternative secret name."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_PRIVATE_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            MockCommandResult(exit_code=0),  # gpg --import
            MockCommandResult(exit_code=0),  # rm key file
            MockCommandResult(exit_code=0, stdout=_SAMPLE_COLONS_OUTPUT),
            MockCommandResult(exit_code=0),  # commit.gpgsign
            MockCommandResult(exit_code=0),  # user.signingkey
            MockCommandResult(exit_code=0),  # user.email
            MockCommandResult(exit_code=0),  # user.name
        ]
    )

    await service._configure_gpg_signing(mock_workspace)

    assert mock_workspace.execute_command.call_count == 8


@pytest.mark.asyncio
async def test_configure_gpg_signing_temp_file_cleaned_on_exception(mock_workspace):
    """The temp key file is removed even if an exception occurs mid-import."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    mock_workspace.execute_command = AsyncMock(
        side_effect=[
            MockCommandResult(exit_code=0),  # gpgconf --kill
            RuntimeError('boom'),  # gpg --import raises
            MockCommandResult(exit_code=0),  # rm key file (finally block)
        ]
    )

    # Should not raise; exception is caught by the outer try/except.
    await service._configure_gpg_signing(mock_workspace)

    commands = [call.args[0] for call in mock_workspace.execute_command.call_args_list]
    assert any('rm -f /tmp/.oh-gpg-import-' in c for c in commands), (
        'temp file must be cleaned up even on exception'
    )


@pytest.mark.asyncio
async def test_configure_gpg_signing_upload_failure_disables_signing(mock_workspace):
    """When the key cannot be uploaded nothing runs: no import, no git config."""
    service, _ = _create_service_for_gpg_tests(
        secrets={'GPG_KEY': MockSecretSource(value=_SAMPLE_ARMORED_KEY)}
    )
    mock_workspace.file_upload = AsyncMock(side_effect=_upload_failed('disk full'))

    await service._configure_gpg_signing(mock_workspace)

    mock_workspace.execute_command.assert_not_called()


def test_decode_key_material_armored():
    """Raw armored key material is returned as-is."""
    result = AppConversationServiceBase._decode_key_material(_SAMPLE_ARMORED_KEY)
    assert result == _SAMPLE_ARMORED_KEY


def test_decode_key_material_base64():
    """Base64-encoded armored key material is decoded."""
    import base64 as b64

    encoded = b64.b64encode(_SAMPLE_ARMORED_KEY.encode()).decode()
    result = AppConversationServiceBase._decode_key_material(encoded)
    assert result == _SAMPLE_ARMORED_KEY


def test_decode_key_material_invalid():
    """Non-key, non-base64 material returns None."""
    assert AppConversationServiceBase._decode_key_material('garbage') is None


def test_parse_gpg_key_info_extracts_id_and_email():
    """Key ID, email, and name are parsed from --with-colons output."""
    key_id, email, name = AppConversationServiceBase._parse_gpg_key_info(
        _SAMPLE_COLONS_OUTPUT
    )
    assert key_id == 'A81B138AAC22BA50'
    assert email == 'test@example.com'
    assert name == 'Test User'


def test_parse_gpg_key_info_empty_output():
    """Empty colons output yields all-None."""
    assert AppConversationServiceBase._parse_gpg_key_info('') == (None, None, None)


def test_parse_gpg_key_info_public_key_only():
    """pub lines (no sec) yield no key id."""
    pub_only = 'pub:-:4096:1:A81B138AAC22BA50:1787663579::::scESC::::::23::0:\n'
    key_id, email, name = AppConversationServiceBase._parse_gpg_key_info(pub_only)
    assert key_id is None
    assert email is None
    assert name is None


def test_find_gpg_secret_finds_gpg_key():
    """_find_gpg_secret locates GPG_KEY case-insensitively."""
    secrets = {
        'OTHER': MockSecretSource('x'),
        'gpg_key': MockSecretSource(_SAMPLE_ARMORED_KEY),
    }
    service, _ = _create_service_for_gpg_tests()
    result = service._find_gpg_secret(secrets)
    assert result is not None
    name, _ = result
    assert name == 'gpg_key'


def test_find_gpg_secret_returns_none_when_absent():
    """No matching secret name returns None."""
    secrets = {'GITHUB_TOKEN': MockSecretSource('x')}
    service, _ = _create_service_for_gpg_tests()
    assert service._find_gpg_secret(secrets) is None


# =============================================================================
# Tests for load_and_merge_all_skills (updated to use agent-server)
# =============================================================================


class TestMergeSkills:
    """Test _merge_skills method."""

    def test_merges_skills_with_no_duplicates(self):
        """Test merging skill lists with no duplicate names."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            skill1 = Mock(spec=Skill)
            skill1.name = 'skill1'
            skill2 = Mock(spec=Skill)
            skill2.name = 'skill2'
            skill3 = Mock(spec=Skill)
            skill3.name = 'skill3'

            skill_lists = [[skill1], [skill2], [skill3]]

            # Act
            result = service._merge_skills(skill_lists)

            # Assert
            assert len(result) == 3
            names = {s.name for s in result}
            assert names == {'skill1', 'skill2', 'skill3'}

    def test_merges_skills_with_duplicates_later_wins(self):
        """Test that later skill lists override earlier ones for duplicate names."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            skill1_v1 = Mock(spec=Skill)
            skill1_v1.name = 'skill1'
            skill1_v1.version = 'v1'

            skill1_v2 = Mock(spec=Skill)
            skill1_v2.name = 'skill1'
            skill1_v2.version = 'v2'

            skill2 = Mock(spec=Skill)
            skill2.name = 'skill2'

            skill_lists = [[skill1_v1], [skill1_v2, skill2]]

            # Act
            result = service._merge_skills(skill_lists)

            # Assert
            assert len(result) == 2
            skill1_result = next(s for s in result if s.name == 'skill1')
            assert skill1_result.version == 'v2'


@pytest.mark.usefixtures('public_skills_allowed')
class TestLoadAndMergeAllSkills:
    """Test load_and_merge_all_skills method (updated to use agent-server)."""

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_org_configs'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_sandbox_config'
    )
    async def test_loads_skills_successfully(
        self,
        mock_build_sandbox_config,
        mock_build_org_configs,
        mock_load_skills,
    ):
        """Test successfully loading skills from agent-server."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            mock_workspace = AsyncMock()
            mock_workspace.working_dir = '/workspace'

            from openhands.app_server.sandbox.sandbox_models import ExposedUrl

            sandbox = Mock(spec=SandboxInfo)
            exposed_url = ExposedUrl(
                name='AGENT_SERVER', url='http://localhost:8000', port=8000
            )
            sandbox.exposed_urls = [exposed_url]
            sandbox.session_api_key = 'test-api-key'

            skill1 = Mock(spec=Skill)
            skill1.name = 'skill1'
            skill2 = Mock(spec=Skill)
            skill2.name = 'skill2'

            mock_load_skills.return_value = [skill1, skill2]
            mock_build_org_configs.return_value = []
            mock_build_sandbox_config.return_value = {'exposed_urls': []}

            # Act
            result = await service.load_and_merge_all_skills(
                sandbox, 'owner/repo', '/workspace/repo', 'http://localhost:8000'
            )

            # Assert
            assert len(result) == 2
            assert result[0].name == 'skill1'
            assert result[1].name == 'skill2'
            mock_load_skills.assert_called_once()
            call_kwargs = mock_load_skills.call_args[1]
            assert call_kwargs['agent_server_url'] == 'http://localhost:8000'
            assert call_kwargs['session_api_key'] == 'test-api-key'
            assert call_kwargs['project_dir'] == '/workspace/repo'
            # Verify registered_marketplaces is passed (can be None or a list)
            assert 'registered_marketplaces' in call_kwargs

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    async def test_returns_empty_list_when_no_agent_server_url(self, mock_load_skills):
        """Test returns empty list when agent-server URL is not available."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            AsyncMock()
            from openhands.app_server.sandbox.sandbox_models import ExposedUrl

            sandbox = Mock(spec=SandboxInfo)
            exposed_url = ExposedUrl(
                name='VSCODE', url='http://localhost:8080', port=8080
            )
            sandbox.exposed_urls = [exposed_url]

            # Act - pass empty string to simulate no agent server URL
            # This should still call load_skills_from_agent_server but it will fail
            result = await service.load_and_merge_all_skills(
                sandbox, 'owner/repo', '/workspace/repo', ''
            )

            # Assert - should return empty list when agent_server_url is empty
            assert result == []

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_org_configs'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_sandbox_config'
    )
    async def test_uses_project_dir_when_no_repository(
        self,
        mock_build_sandbox_config,
        mock_build_org_configs,
        mock_load_skills,
    ):
        """Test uses project_dir directly when no repository is selected."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            AsyncMock()
            from openhands.app_server.sandbox.sandbox_models import ExposedUrl

            sandbox = Mock(spec=SandboxInfo)
            exposed_url = ExposedUrl(
                name='AGENT_SERVER', url='http://localhost:8000', port=8000
            )
            sandbox.exposed_urls = [exposed_url]
            sandbox.session_api_key = 'test-key'

            mock_load_skills.return_value = []
            mock_build_org_configs.return_value = []
            mock_build_sandbox_config.return_value = None

            # Act
            await service.load_and_merge_all_skills(
                sandbox, None, '/workspace', 'http://localhost:8000'
            )

            # Assert
            call_kwargs = mock_load_skills.call_args[1]
            assert call_kwargs['project_dir'] == '/workspace'

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_org_configs'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_sandbox_config'
    )
    async def test_handles_exception_gracefully(
        self,
        mock_build_sandbox_config,
        mock_build_org_configs,
        mock_load_skills,
    ):
        """Test handles exceptions during skill loading."""
        # Arrange
        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            AsyncMock()
            from openhands.app_server.sandbox.sandbox_models import ExposedUrl

            sandbox = Mock(spec=SandboxInfo)
            exposed_url = ExposedUrl(
                name='AGENT_SERVER', url='http://localhost:8000', port=8000
            )
            sandbox.exposed_urls = [exposed_url]
            sandbox.session_api_key = 'test-key'

            mock_load_skills.side_effect = Exception('Network error')

            # Act
            result = await service.load_and_merge_all_skills(
                sandbox, 'owner/repo', '/workspace/repo', 'http://localhost:8000'
            )

            # Assert
            assert result == []

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_org_configs'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_sandbox_config'
    )
    async def test_sends_authenticated_marketplace_sources_to_agent_server(
        self,
        mock_build_sandbox_config,
        mock_build_org_configs,
        mock_load_skills,
    ):
        """Auto-load marketplace sources reach the agent-server as token URLs."""
        # Arrange
        from openhands.app_server.settings.settings_models import (
            MarketplaceRegistration,
        )

        authenticated_url = 'https://x-access-token:tok@github.com/o/private.git'
        mock_user_context = Mock(spec=UserContext)
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={ProviderType.GITHUB: ProviderToken(token=SecretStr('tok'))}
        )
        mock_user_context.get_user_id = AsyncMock(return_value='user-1')
        with (
            patch.object(AppConversationServiceBase, '__abstractmethods__', set()),
            patch.object(
                ProviderHandler,
                'get_authenticated_git_url',
                return_value=authenticated_url,
            ),
        ):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )

            sandbox = Mock(spec=SandboxInfo)
            sandbox.exposed_urls = []
            sandbox.session_api_key = 'test-key'

            mock_load_skills.return_value = []
            mock_build_org_configs.return_value = []
            mock_build_sandbox_config.return_value = None

            marketplaces = [
                MarketplaceRegistration(
                    name='private', source='github:o/private', auto_load=True
                )
            ]

            # Act
            await service.load_and_merge_all_skills(
                sandbox,
                'owner/repo',
                '/workspace/repo',
                'http://localhost:8000',
                registered_marketplaces=marketplaces,
            )

            # Assert
            sent = mock_load_skills.call_args.kwargs['registered_marketplaces']
            assert [reg.source for reg in sent] == [authenticated_url]


@pytest.mark.usefixtures('public_skills_allowed')
class TestMarketplaceGitCredentials:
    """Entra-authenticated Azure marketplaces get a token-free credential helper."""

    @staticmethod
    def _service(token: str | None):
        mock_user_context = Mock(spec=UserContext)
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={ProviderType.AZURE_DEVOPS: ProviderToken()}
        )
        mock_user_context.get_latest_token = AsyncMock(return_value=token)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )
        sandbox = Mock(spec=SandboxInfo)
        sandbox.id = 'sandbox-123'
        sandbox.exposed_urls = []
        sandbox.session_api_key = 'session-key'
        marketplaces = [
            MarketplaceRegistration(
                name='azure',
                source='https://acme@dev.azure.com/acme/Web%20Apps/_git/skills',
                auto_load=True,
            )
        ]
        return service, sandbox, marketplaces

    @pytest.mark.asyncio
    async def test_installs_global_helper_for_entra_token(self):
        """The helper is configured per org and the token never enters the command."""
        token = 'header.payload.signature'
        service, sandbox, marketplaces = self._service(token)
        workspace = AsyncMock()
        workspace.execute_command.return_value = Mock(exit_code=0, stderr='')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_service_base.AsyncRemoteWorkspace',
            return_value=workspace,
        ):
            await service._configure_marketplace_git_credentials(
                sandbox, 'http://agent:8000', '/workspace', marketplaces
            )

        command = workspace.execute_command.call_args.args[0]
        assert token not in command
        # The helper reads the per-conversation token file and exchanges it at
        # the webhooks secrets endpoint, not the sandbox session key. The
        # marketplace path installs the helper but does not write the token file
        # (the per-conversation setup flow does), so the token never appears here.
        assert '/api/v1/webhooks/secrets' in command
        assert 'azure-devops-access-token' in command
        assert 'X-Access-Token' in command
        assert 'OH_SESSION_API_KEYS_0' not in command
        assert '/api/v1/sandboxes/' not in command
        assert (
            'git config --global credential.https://dev.azure.com/acme.username oauth2'
            in command
        )
        assert 'credential.https://dev.azure.com/acme.helper' in command
        assert (
            'git config --global credential.https://dev.azure.com.useHttpPath true'
            in command
        )
        workspace.reset_client.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skips_helper_for_pat(self):
        """PATs are embedded in the authenticated URL; no helper is installed."""
        service, sandbox, marketplaces = self._service('plain-pat')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_service_base.AsyncRemoteWorkspace'
        ) as workspace_cls:
            await service._configure_marketplace_git_credentials(
                sandbox, 'http://agent:8000', '/workspace', marketplaces
            )

        workspace_cls.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.load_skills_from_agent_server'
    )
    @patch(
        'openhands.app_server.app_conversation.app_conversation_service_base.build_org_configs'
    )
    async def test_load_and_merge_configures_credentials_before_loading(
        self, mock_build_org_configs, mock_load_skills
    ):
        """Skill loading installs the helper before the agent-server clones."""
        service, sandbox, marketplaces = self._service('header.payload.signature')
        mock_build_org_configs.return_value = []
        mock_load_skills.return_value = []
        order: list[str] = []
        service._configure_marketplace_git_credentials = AsyncMock(
            side_effect=lambda *a, **k: order.append('credentials')
        )
        mock_load_skills.side_effect = lambda **k: order.append('load') or []

        await service.load_and_merge_all_skills(
            sandbox,
            None,
            '/workspace',
            'http://agent:8000',
            registered_marketplaces=marketplaces,
        )

        assert order == ['credentials', 'load']


class TestLoadSkillsAndUpdateAgent:
    """_load_skills_and_update_agent threads marketplaces into skill loading."""

    @pytest.mark.asyncio
    async def test_forwards_registered_marketplaces(self, public_skills_allowed):
        """Registered marketplaces reach load_and_merge_all_skills at startup."""
        # Arrange
        from openhands.app_server.settings.settings_models import (
            MarketplaceRegistration,
        )

        mock_user_context = Mock(spec=UserContext)
        with patch.object(AppConversationServiceBase, '__abstractmethods__', set()):
            service = AppConversationServiceBase(
                init_git_in_empty_workspace=True, user_context=mock_user_context
            )
            service.load_and_merge_all_skills = AsyncMock(return_value=[])
            updated_agent = Mock(agent_context=None)
            service._create_agent_with_skills = Mock(return_value=updated_agent)

            remote_workspace = AsyncMock()
            remote_workspace.host = 'http://agent:8000'
            marketplaces = [
                MarketplaceRegistration(name='team', source='github:o/team')
            ]

            # Act
            result = await service._load_skills_and_update_agent(
                Mock(spec=SandboxInfo),
                Mock(),
                remote_workspace,
                'owner/repo',
                '/workspace/repo',
                registered_marketplaces=marketplaces,
            )

            # Assert
            assert result is updated_agent
            forwarded = service.load_and_merge_all_skills.call_args.kwargs[
                'registered_marketplaces'
            ]
            assert forwarded == marketplaces
            public_skills_allowed.assert_awaited_once()
            assert (
                service.load_and_merge_all_skills.call_args.kwargs['load_public']
                is True
            )


def test_warns_for_auto_load_marketplace_read_as_sandbox_path():
    """Auto-load sources the agent-server will not clone are logged."""
    from openhands.app_server.app_conversation.app_conversation_service_base import (
        _warn_unresolved_marketplace_sources,
    )
    from openhands.app_server.settings.settings_models import (
        MarketplaceRegistration,
    )

    registrations = [
        MarketplaceRegistration(name='bare', source='owner/repo', auto_load=True),
        MarketplaceRegistration(name='off', source='owner/other', auto_load=False),
        MarketplaceRegistration(name='gh', source='github:o/r', auto_load=True),
        MarketplaceRegistration(
            name='url', source='https://github.com/o/r.git', auto_load=True
        ),
        MarketplaceRegistration(
            name='scp', source='git@gitlab.example.com:o/r.git', auto_load=True
        ),
    ]

    with patch(
        'openhands.app_server.app_conversation.app_conversation_service_base._logger'
    ) as logger:
        _warn_unresolved_marketplace_sources(registrations)

    assert [c.args[1:] for c in logger.warning.call_args_list] == [
        ('bare', 'owner/repo')
    ]


# ---------------------------------------------------------------------------
# Workstream A: provider-correct clone URLs and a session-key-free credential
# helper (Azure DevOps git parity for Microsoft Entra sign-in).
# ---------------------------------------------------------------------------


def _provider_resolution_service(user_context) -> MagicMock:
    service = MagicMock()
    service.user_context = user_context
    service.init_git_in_empty_workspace = True
    for name in (
        'clone_or_init_git_repo',
        '_clone_repository',
        '_get_azure_devops_bearer_token_for_git',
        '_configure_git_user_settings',
        '_configure_gpg_signing',
    ):
        setattr(
            service,
            name,
            MethodType(getattr(AppConversationServiceBase, name), service),
        )
    return service


@pytest.mark.asyncio
async def test_clone_url_uses_the_requested_git_provider():
    """A same-named repository on another provider must not win URL resolution."""
    entra_token = 'header.payload.signature'
    handler = ProviderHandler(
        provider_tokens=MappingProxyType(
            {
                ProviderType.GITLAB: ProviderToken(
                    token=SecretStr('glpat-token'), host='gitlab.example.com'
                ),
                ProviderType.AZURE_DEVOPS: ProviderToken(
                    token=SecretStr(entra_token), host='dev.azure.com/contoso'
                ),
            }
        )
    )

    def service_for(provider):
        provider_service = Mock()
        provider_service.get_repository_details_from_repo_name = AsyncMock(
            return_value=Repository(
                id='1',
                full_name='contoso/web/app',
                git_provider=provider,
                is_public=False,
            )
        )
        return provider_service

    user_context = MagicMock()
    user_context.get_user_info = AsyncMock(
        return_value=MockUserInfo(git_full_clone=False)
    )
    user_context.get_secrets = AsyncMock(return_value={})
    user_context.get_provider_handler = AsyncMock(return_value=handler)
    user_context.get_latest_token = AsyncMock(return_value=entra_token)
    user_context.get_authenticated_git_url = MethodType(
        AuthUserContext.get_authenticated_git_url, user_context
    )

    workspace = MockWorkspace(working_dir='/workspace/project')
    task = Mock()
    task.request = Mock(
        selected_repository='contoso/web/app',
        selected_branch='main',
        git_provider=ProviderType.AZURE_DEVOPS,
    )

    with patch.object(ProviderHandler, 'get_service', side_effect=service_for):
        service = _provider_resolution_service(user_context)
        await service.clone_or_init_git_repo(task, workspace)

    clone = next(
        call.args[0]
        for call in workspace.execute_command.call_args_list
        if ' clone ' in call.args[0]
    )
    assert 'https://dev.azure.com/contoso/web/_git/app' in clone
    assert 'gitlab.example.com' not in clone


def test_azure_devops_credential_helper_script_auth_source():
    """The helper reads the JWT from the per-conversation file, not the env/key."""
    script = _azure_devops_credential_helper_script('https://app.example.com')

    # Reads the per-conversation token file and exchanges it at the webhooks
    # secrets endpoint.
    assert 'azure-devops-access-token' in script
    assert '/api/v1/webhooks/secrets' in script
    assert 'X-Access-Token' in script

    # Does not read the token from an environment variable, nor depend on the
    # session key or the old sandbox-settings path.
    assert 'OH_AZURE_DEVOPS_SECRETS_ACCESS_TOKEN' not in script
    assert 'OH_SESSION_API_KEYS_0' not in script
    assert 'SESSION_API_KEY' not in script
    assert 'X-Session-API-Key' not in script
    assert '/api/v1/sandboxes/' not in script


@pytest.mark.parametrize(
    ('url', 'prefixes', 'expected'),
    [
        (
            'https://ghp_tok@github.com/o/r.git',
            {'https://github.com'},
            'https://github.com/o/r.git',
        ),
        # GitHub Enterprise and Forgejo are covered once their helper is
        # installed, whatever shape get_authenticated_git_url gave the URL.
        (
            'https://tok@ghe.example.com/o/r.git',
            {'https://ghe.example.com'},
            'https://ghe.example.com/o/r.git',
        ),
        (
            'https://tok@codeberg.org/o/r.git',
            {'https://codeberg.org'},
            'https://codeberg.org/o/r.git',
        ),
        # A host under a subpath matches as a URL prefix; a port stays part of
        # the host; a Bitbucket user:token pair is dropped whole.
        (
            'https://tok@myserver/forgejo/o/r.git',
            {'https://myserver/forgejo'},
            'https://myserver/forgejo/o/r.git',
        ),
        (
            'https://oauth2:glpat@gitlab.example.com:8443/o/r.git',
            {'https://gitlab.example.com:8443'},
            'https://gitlab.example.com:8443/o/r.git',
        ),
        (
            'https://me%40ex.com:apitok@bitbucket.org/o/r.git',
            {'https://bitbucket.org'},
            'https://bitbucket.org/o/r.git',
        ),
        # Not covered: no credentials, no helper for the host (Azure DevOps has
        # its own), a different port, a different or merely similar subpath.
        ('https://github.com/o/r.git', {'https://github.com'}, None),
        ('https://org:pat@dev.azure.com/org/p/_git/r', {'https://github.com'}, None),
        ('https://ghp_tok@github.com/o/r.git', set(), None),
        (
            'https://oauth2:glpat@gitlab.example.com/o/r.git',
            {'https://gitlab.example.com:8443'},
            None,
        ),
        ('https://tok@myserver/other/o/r.git', {'https://myserver/forgejo'}, None),
        (
            'https://tok@myserver/forgejo-old/o/r.git',
            {'https://myserver/forgejo'},
            None,
        ),
    ],
)
def test_credential_helper_clone_url(url, prefixes, expected):
    """Which authenticated clone URLs a configured credential helper stands in
    for; the clean URL loses only its userinfo."""
    assert _credential_helper_clone_url(url, prefixes) == expected


# =============================================================================
# Tests for maybe_setup_git_hooks
# =============================================================================


class AgentServerLikeWorkspace:
    """Run commands for real and transfer files the way the agent-server does.

    Commands without a working directory run in ``server_dir``, and file
    transfers with a relative path fail, as the agent-server rejects them.
    """

    def __init__(self, server_dir: Path, env: dict[str, str]):
        self.server_dir = server_dir
        self.env = env
        self.execute_command = AsyncMock(side_effect=self._execute_command)
        self.file_download = AsyncMock(side_effect=self._file_download)
        self.file_upload = AsyncMock(side_effect=self._file_upload)

    async def _execute_command(self, command, cwd=None, timeout=None):
        result = subprocess.run(
            ['bash', '-c', command],
            cwd=cwd or self.server_dir,
            env=self.env,
            capture_output=True,
            text=True,
        )
        return MockCommandResult(result.returncode, result.stderr, result.stdout)

    async def _file_download(self, source_path, destination_path):
        source = Path(source_path)
        if not source.is_absolute() or not source.is_file():
            return FileOperationResult(
                success=False,
                source_path=str(source_path),
                destination_path=str(destination_path),
            )
        assert Path(destination_path).is_absolute(), destination_path
        shutil.copyfile(source, destination_path)
        return FileOperationResult(
            success=True,
            source_path=str(source_path),
            destination_path=str(destination_path),
        )

    async def _file_upload(self, source_path, destination_path):
        destination = Path(destination_path)
        if not destination.is_absolute():
            return FileOperationResult(
                success=False,
                source_path=str(source_path),
                destination_path=str(destination_path),
                error='Path must be absolute',
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, destination)
        return FileOperationResult(
            success=True,
            source_path=str(source_path),
            destination_path=str(destination_path),
        )


@pytest.fixture
def git_env(tmp_path):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith('GIT_')
    }
    env.update(
        HOME=str(tmp_path),
        GIT_CONFIG_NOSYSTEM='1',
        GIT_AUTHOR_NAME='Test',
        GIT_AUTHOR_EMAIL='test@example.com',
        GIT_COMMITTER_NAME='Test',
        GIT_COMMITTER_EMAIL='test@example.com',
    )
    return env


@pytest.fixture
def hook_workspace(tmp_path, git_env):
    server_dir = tmp_path / 'agent-server'
    server_dir.mkdir()
    return AgentServerLikeWorkspace(server_dir, git_env)


def _make_repo(path: Path, env: dict[str, str], with_pre_commit: bool = True) -> Path:
    subprocess.run(['git', 'init', '-q', str(path)], env=env, check=True)
    if with_pre_commit:
        (path / '.openhands').mkdir()
        (path / '.openhands' / 'pre-commit.sh').write_text(
            '#!/bin/bash\ntouch .git/pre-commit-ran\n'
        )
    return path


def _hook_service():
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(), bind_methods=('maybe_setup_git_hooks',)
    )
    return service


def _commit(repo: Path, env: dict[str, str]) -> None:
    subprocess.run(
        ['git', '-C', str(repo), 'commit', '--allow-empty', '-q', '-m', 'test'],
        env=env,
        check=True,
    )


@pytest.mark.asyncio
async def test_pre_commit_hook_is_installed_in_each_repository(
    tmp_path, git_env, hook_workspace
):
    repos = [
        _make_repo(tmp_path / 'workspace' / name, git_env)
        for name in ('primary', 'additional')
    ]
    service = _hook_service()

    for repo in repos:
        await service.maybe_setup_git_hooks(hook_workspace, str(repo))

    for repo in repos:
        hook = repo / '.git' / 'hooks' / 'pre-commit'
        assert 'This hook was installed by OpenHands' in hook.read_text()
        assert os.access(hook, os.X_OK)
        assert not (repo / '.git' / 'hooks' / 'pre-commit.local').exists()
        _commit(repo, git_env)
        assert (repo / '.git' / 'pre-commit-ran').exists()
    assert list(hook_workspace.server_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_pre_commit_hook_is_not_installed_without_a_repository_script(
    tmp_path, git_env, hook_workspace
):
    repo = _make_repo(tmp_path / 'repo', git_env, with_pre_commit=False)

    await _hook_service().maybe_setup_git_hooks(hook_workspace, str(repo))

    assert not (repo / '.git' / 'hooks' / 'pre-commit').exists()
    hook_workspace.file_upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_pre_commit_hook_is_preserved_as_local(
    tmp_path, git_env, hook_workspace
):
    repo = _make_repo(tmp_path / 'repo', git_env)
    existing = repo / '.git' / 'hooks' / 'pre-commit'
    existing.write_text('#!/bin/sh\necho custom hook\n')

    await _hook_service().maybe_setup_git_hooks(hook_workspace, str(repo))

    local = repo / '.git' / 'hooks' / 'pre-commit.local'
    assert local.read_text() == '#!/bin/sh\necho custom hook\n'
    assert os.access(local, os.X_OK)
    assert 'This hook was installed by OpenHands' in existing.read_text()


@pytest.mark.asyncio
async def test_setting_up_git_hooks_twice_keeps_the_openhands_hook(
    tmp_path, git_env, hook_workspace
):
    repo = _make_repo(tmp_path / 'repo', git_env)
    service = _hook_service()

    await service.maybe_setup_git_hooks(hook_workspace, str(repo))
    await service.maybe_setup_git_hooks(hook_workspace, str(repo))

    hook = repo / '.git' / 'hooks' / 'pre-commit'
    assert 'This hook was installed by OpenHands' in hook.read_text()
    assert not (repo / '.git' / 'hooks' / 'pre-commit.local').exists()
    assert list(hook_workspace.server_dir.iterdir()) == []


# =============================================================================
# Tests for maybe_run_setup_script
# =============================================================================


class ShWorkspace:
    """Run the started command with /bin/sh, as the agent-server does."""

    def __init__(self):
        self.exit_codes: dict[str, int] = {}
        self.start_command = AsyncMock(side_effect=self._start_command)
        self.get_command_output = AsyncMock(side_effect=self._get_command_output)
        self.stop_command = AsyncMock()

    async def _start_command(self, command, cwd=None, timeout=None):
        result = subprocess.run(
            ['/bin/sh', '-c', command], cwd=cwd, capture_output=True, text=True
        )
        command_id = f'command-{len(self.exit_codes)}'
        self.exit_codes[command_id] = result.returncode
        return command_id

    async def _get_command_output(self, command_id):
        return {'exit_code': self.exit_codes[command_id], 'stdout': 'output'}


class PipedShWorkspace:
    """Run the started command as SDK 1.68.0's agent server does: /bin/sh in a
    new session with piped output, reporting the exit code only once the
    process has exited and both pipes have closed."""

    def __init__(self):
        self.exit_codes: dict[str, int] = {}
        self.runs: list[asyncio.Task] = []
        self.start_command = AsyncMock(side_effect=self._start_command)
        self.get_command_output = AsyncMock(side_effect=self._get_command_output)
        self.stop_command = AsyncMock()

    async def _start_command(self, command, cwd=None, timeout=None):
        process = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        command_id = f'command-{len(self.runs)}'

        async def run():
            await asyncio.gather(
                process.stdout.read(), process.stderr.read(), process.wait()
            )
            self.exit_codes[command_id] = process.returncode

        self.runs.append(asyncio.create_task(run()))
        return command_id

    async def _get_command_output(self, command_id):
        return {'exit_code': self.exit_codes.get(command_id)}


def _command_workspace(get_command_output) -> Mock:
    """A workspace whose started command reports what ``get_command_output`` says."""
    workspace = Mock()
    workspace.start_command = AsyncMock(return_value='command-1')
    workspace.get_command_output = AsyncMock(side_effect=get_command_output)
    workspace.stop_command = AsyncMock()
    return workspace


async def _never_returns(*args, **kwargs):
    await asyncio.Event().wait()


@pytest.fixture
def fast_setup_script(monkeypatch):
    """Shrink the setup script's deadline, poll interval and stop bound."""
    module = 'openhands.app_server.app_conversation.app_conversation_service_base'
    monkeypatch.setattr(f'{module}.SETUP_SCRIPT_TIMEOUT_SECONDS', 0.5)
    monkeypatch.setattr(f'{module}._SETUP_SCRIPT_POLL_SECONDS', 0.05)
    monkeypatch.setattr(f'{module}._SETUP_SCRIPT_STOP_TIMEOUT_SECONDS', 0.1)


def _setup_script_service():
    service, _ = _create_service_with_mock_user_context(
        MockUserInfo(),
        bind_methods=(
            'maybe_run_setup_script',
            '_wait_for_setup_script_exit',
            '_stop_setup_script',
        ),
    )
    return service


def _write_setup_script(repo: Path, body: str) -> None:
    (repo / '.openhands').mkdir(parents=True)
    # Not executable: bash runs it all the same.
    (repo / '.openhands' / 'setup.sh').write_text(body)


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('bash') is None, reason='bash not available')
async def test_setup_script_with_bash_syntax_runs_from_sh(tmp_path):
    repo = tmp_path / "repo with 'quotes'"
    _write_setup_script(
        repo,
        'tools=(a b)\n'
        'if [[ ${#tools[@]} -eq 2 ]]; then echo "$BASH_VERSION" > setup-ran; fi\n',
    )
    workspace = ShWorkspace()

    warning = await _setup_script_service().maybe_run_setup_script(workspace, str(repo))

    assert warning is None
    assert (repo / 'setup-ran').read_text().strip()
    script = shlex.quote(f'{repo}/.openhands/setup.sh')
    assert workspace.start_command.call_args.args == (
        f'if [ -f {script} ]; then bash {script} </dev/null >/dev/null 2>&1; fi',
    )
    assert workspace.start_command.call_args.kwargs == {
        'cwd': str(repo),
        # The agent server's limit is later than the app server's deadline.
        'timeout': 630,
    }
    workspace.stop_command.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('bash') is None, reason='bash not available')
async def test_setup_script_that_leaves_a_background_process_finishes_at_once(
    tmp_path, fast_setup_script
):
    """A process the script leaves running does not hold the agent server's
    output pipes, so the exit code arrives at once and the process survives."""
    _write_setup_script(tmp_path, 'sleep 30 &\necho $! > background.pid\necho done\n')
    workspace = PipedShWorkspace()
    background_pid = None
    try:
        warning = await _setup_script_service().maybe_run_setup_script(
            workspace, str(tmp_path)
        )
        background_pid = int((tmp_path / 'background.pid').read_text())

        assert warning is None
        workspace.stop_command.assert_not_awaited()
        os.kill(background_pid, 0)  # Still running.
    finally:
        if background_pid is None and (tmp_path / 'background.pid').exists():
            background_pid = int((tmp_path / 'background.pid').read_text())
        if background_pid is not None:
            try:
                os.kill(background_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for run in workspace.runs:
            run.cancel()
        await asyncio.gather(*workspace.runs, return_exceptions=True)


@pytest.mark.asyncio
async def test_missing_setup_script_is_a_no_op(tmp_path):
    workspace = ShWorkspace()

    warning = await _setup_script_service().maybe_run_setup_script(
        workspace, str(tmp_path)
    )

    assert warning is None
    workspace.start_command.assert_awaited_once()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which('bash') is None, reason='bash not available')
async def test_failed_setup_script_reports_only_its_exit_code(tmp_path):
    _write_setup_script(
        tmp_path, 'echo "token=$SETUP_SECRET"; echo oops-stderr >&2; exit 7\n'
    )

    with patch.dict(os.environ, {'SETUP_SECRET': 'sk-setup-secret'}):
        warning = await _setup_script_service().maybe_run_setup_script(
            ShWorkspace(), str(tmp_path)
        )

    assert warning == '.openhands/setup.sh exited with code 7.'


@pytest.mark.asyncio
async def test_setup_script_without_an_exit_status_is_not_blamed_on_it():
    """The agent server reports -1 when it stops a command at its own limit or
    cannot run it; that is not the script's exit code."""
    workspace = _command_workspace(
        lambda command_id: {'exit_code': -1, 'stderr': 'token=sk-setup-secret'}
    )

    warning = await _setup_script_service().maybe_run_setup_script(
        workspace, '/workspace'
    )

    assert warning == 'No exit status was received from .openhands/setup.sh.'
    workspace.stop_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_setup_script_leaves_the_event_loop_free(fast_setup_script):
    """Another task keeps running while the script is pending, the output is
    polled at the poll interval, and the script is stopped at the deadline."""
    workspace = _command_workspace(lambda command_id: {'exit_code': None})
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    try:
        async with asyncio.timeout(5):
            warning = await _setup_script_service().maybe_run_setup_script(
                workspace, '/workspace'
            )
    finally:
        ticking.cancel()

    assert warning == '.openhands/setup.sh did not finish within 0.5 seconds.'
    assert ticks >= 10
    assert 2 <= workspace.get_command_output.await_count <= 15
    workspace.stop_command.assert_awaited_once_with('command-1')


@pytest.mark.asyncio
async def test_hung_agent_server_calls_are_bounded(fast_setup_script):
    """The deadline covers awaited endpoint calls, and the stop is bounded."""
    workspace = _command_workspace(_never_returns)
    workspace.stop_command = AsyncMock(side_effect=_never_returns)

    async with asyncio.timeout(5):
        warning = await _setup_script_service().maybe_run_setup_script(
            workspace, '/workspace'
        )

    assert warning == '.openhands/setup.sh did not finish within 0.5 seconds.'
    workspace.stop_command.assert_awaited_once_with('command-1')


@pytest.mark.asyncio
async def test_lost_setup_script_output_is_unavailable_and_stopped(
    fast_setup_script,
):
    def lost(command_id):
        raise httpx.ConnectError('connection refused')

    workspace = _command_workspace(lost)

    warning = await _setup_script_service().maybe_run_setup_script(
        workspace, '/workspace'
    )

    assert warning == 'No result was received from .openhands/setup.sh.'
    assert workspace.get_command_output.await_count == 3
    workspace.stop_command.assert_awaited_once_with('command-1')


@pytest.mark.asyncio
async def test_one_failed_output_read_is_tolerated(fast_setup_script):
    outputs = iter([httpx.ReadTimeout('read timed out'), {'exit_code': 0}])

    def output(command_id):
        value = next(outputs)
        if isinstance(value, Exception):
            raise value
        return value

    workspace = _command_workspace(output)

    warning = await _setup_script_service().maybe_run_setup_script(
        workspace, '/workspace'
    )

    assert warning is None
    workspace.stop_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_setup_script_start_is_not_retried(fast_setup_script):
    workspace = _command_workspace(lambda command_id: {'exit_code': 0})
    workspace.start_command = AsyncMock(
        side_effect=httpx.ConnectError('connection refused')
    )

    warning = await _setup_script_service().maybe_run_setup_script(
        workspace, '/workspace'
    )

    assert warning == 'No result was received from .openhands/setup.sh.'
    workspace.start_command.assert_awaited_once()
    workspace.get_command_output.assert_not_awaited()
    workspace.stop_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_setup_result_logs_only_the_error_type(fast_setup_script):
    workspace = _command_workspace(lambda command_id: {'exit_code': 0})
    workspace.start_command = AsyncMock(
        side_effect=httpx.ConnectError('refused by https://sandbox/?token=secret')
    )

    with patch(
        'openhands.app_server.app_conversation.app_conversation_service_base._logger'
    ) as logger:
        await _setup_script_service().maybe_run_setup_script(workspace, '/workspace')

    logger.info.assert_called_once_with(
        'No result from the repository setup script',
        extra={'error_type': 'ConnectError'},
    )
    assert 'secret' not in str(logger.mock_calls)


@pytest.mark.asyncio
async def test_setup_script_deadline_logs_no_error_type(fast_setup_script):
    workspace = _command_workspace(lambda command_id: {'exit_code': None})

    with patch(
        'openhands.app_server.app_conversation.app_conversation_service_base._logger'
    ) as logger:
        warning = await _setup_script_service().maybe_run_setup_script(
            workspace, '/workspace'
        )

    assert warning == '.openhands/setup.sh did not finish within 0.5 seconds.'
    logger.info.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_setup_script_is_stopped_and_cancellation_propagates(
    fast_setup_script,
):
    workspace = _command_workspace(lambda command_id: {'exit_code': None})
    setup = asyncio.create_task(
        _setup_script_service().maybe_run_setup_script(workspace, '/workspace')
    )
    while not workspace.get_command_output.await_count:
        await asyncio.sleep(0.01)

    setup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setup

    workspace.stop_command.assert_awaited_once_with('command-1')

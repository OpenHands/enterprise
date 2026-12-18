import time
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import HTTPException

from integrations import utils as integration_utils
from integrations.github.github_view import GithubFactory, GithubIssue
from integrations.models import Message, SourceType
from integrations.types import UserData
from integrations.utils import get_oh_labels, refresh_oh_labels
from storage.instance_settings_store import InstanceSettingsStore


def _issue_comment(body: str) -> Message:
    return Message(
        source=SourceType.GITHUB,
        message={
            'payload': {
                'action': 'created',
                'comment': {'body': body},
                'issue': {'number': 1},
            }
        },
    )


@pytest.fixture
def no_loaded_label(monkeypatch):
    """Start from the default label with nothing loaded, and restore it after."""
    monkeypatch.setattr(integration_utils, '_oh_label', 'openhands')
    monkeypatch.setattr(integration_utils, '_oh_label_loaded_at', None)


@pytest.mark.asyncio
async def test_a_saved_label_starts_the_resolver_in_place_of_the_default(
    no_loaded_label,
):
    # Arrange
    with patch.object(
        InstanceSettingsStore,
        'get_resolver_label',
        AsyncMock(return_value='oh-agent'),
    ):
        # Act
        await refresh_oh_labels()

    # Assert
    assert get_oh_labels() == ('oh-agent', '@oh-agent')
    assert GithubFactory.is_issue_comment(_issue_comment('@oh-agent please help'))
    assert not GithubFactory.is_issue_comment(_issue_comment('@openhands please help'))


@pytest.mark.asyncio
async def test_a_loaded_label_is_not_read_again_within_the_cache_time(
    no_loaded_label,
):
    # Arrange
    read_label = AsyncMock(return_value='oh-agent')
    with patch.object(InstanceSettingsStore, 'get_resolver_label', read_label):
        await refresh_oh_labels()

        # Act
        await refresh_oh_labels()

    # Assert
    read_label.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_label_loaded_before(monkeypatch):
    # Arrange: a label loaded long enough ago to be read again.
    monkeypatch.setattr(integration_utils, '_oh_label', 'oh-agent')
    monkeypatch.setattr(integration_utils, '_oh_label_loaded_at', time.monotonic() - 60)
    with patch.object(
        InstanceSettingsStore,
        'get_resolver_label',
        AsyncMock(side_effect=RuntimeError('database down')),
    ):
        # Act
        await refresh_oh_labels()

    # Assert
    assert get_oh_labels() == ('oh-agent', '@oh-agent')


@pytest.mark.asyncio
async def test_a_webhook_is_refused_until_a_label_has_loaded(no_loaded_label):
    # Arrange
    with patch.object(
        InstanceSettingsStore,
        'get_resolver_label',
        AsyncMock(side_effect=RuntimeError('database down')),
    ):
        # Act
        with pytest.raises(HTTPException) as refused:
            await refresh_oh_labels()

    # Assert
    assert refused.value.status_code == 503


class TestGithubCommentCaseInsensitivity(TestCase):
    def test_issue_comment_case_insensitivity(self):
        # Test with lowercase mention
        message_lower = Message(
            source=SourceType.GITHUB,
            message={
                'payload': {
                    'action': 'created',
                    'comment': {'body': 'hello @openhands please help'},
                    'issue': {'number': 1},
                }
            },
        )

        # Test with uppercase mention
        message_upper = Message(
            source=SourceType.GITHUB,
            message={
                'payload': {
                    'action': 'created',
                    'comment': {'body': 'hello @OPENHANDS please help'},
                    'issue': {'number': 1},
                }
            },
        )

        # Test with mixed case mention
        message_mixed = Message(
            source=SourceType.GITHUB,
            message={
                'payload': {
                    'action': 'created',
                    'comment': {'body': 'hello @OpenHands please help'},
                    'issue': {'number': 1},
                }
            },
        )

        # All should be detected as issue comments with mentions
        self.assertTrue(GithubFactory.is_issue_comment(message_lower))
        self.assertTrue(GithubFactory.is_issue_comment(message_upper))
        self.assertTrue(GithubFactory.is_issue_comment(message_mixed))


class TestGithubV1ConversationRouting(TestCase):
    """Test V1 conversation routing logic in GitHub integration."""

    def setUp(self):
        """Set up test fixtures."""
        # Create a proper UserData instance instead of MagicMock
        self.user_data = UserData(
            user_id=123, username='testuser', keycloak_user_id='test-keycloak-id'
        )

        # Create a mock raw_payload
        self.raw_payload = Message(
            source=SourceType.GITHUB,
            message={
                'payload': {
                    'action': 'opened',
                    'issue': {'number': 123},
                }
            },
        )

    def _create_github_issue(self):
        """Create a GithubIssue instance for testing."""
        return GithubIssue(
            user_info=self.user_data,
            full_repo_name='test/repo',
            issue_number=123,
            installation_id=456,
            conversation_id='test-conversation-id',
            should_extract=True,
            send_summary_instruction=False,
            is_public_repo=True,
            raw_payload=self.raw_payload,
            uuid='test-uuid',
            title='Test Issue',
            description='Test issue description',
            previous_comments=[],
        )

    @pytest.mark.asyncio
    @patch.object(GithubIssue, '_create_v1_conversation')
    async def test_create_new_conversation_routes_to_v1(self, mock_create_v1):
        """Test that conversation creation routes to V1."""
        mock_create_v1.return_value = None

        github_issue = self._create_github_issue()

        # Mock parameters
        jinja_env = MagicMock()
        git_provider_tokens = MagicMock()
        conversation_metadata = MagicMock()
        saas_user_auth = MagicMock()

        # Call the method
        await github_issue.create_new_conversation(
            jinja_env, git_provider_tokens, conversation_metadata, saas_user_auth
        )

        # Verify V1 was called
        mock_create_v1.assert_called_once_with(
            jinja_env, saas_user_auth, conversation_metadata
        )


class TestGithubOrgRouting(TestCase):
    """Test org routing for GitHub resolver conversations."""

    def setUp(self):
        self.user_data = UserData(
            user_id=123, username='testuser', keycloak_user_id='test-keycloak-id'
        )
        self.raw_payload = Message(
            source=SourceType.GITHUB,
            message={
                'payload': {
                    'action': 'opened',
                    'issue': {'number': 42},
                }
            },
        )
        self.resolved_org_id = UUID('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')

    def _create_github_issue(self):
        return GithubIssue(
            user_info=self.user_data,
            full_repo_name='ClaimedOrg/repo',
            issue_number=42,
            installation_id=456,
            conversation_id='',
            should_extract=True,
            send_summary_instruction=False,
            is_public_repo=True,
            raw_payload=self.raw_payload,
            uuid='test-uuid',
            title='',
            description='',
            previous_comments=[],
        )

    @pytest.mark.asyncio
    @patch('integrations.github.github_view.get_app_conversation_service')
    @patch('integrations.github.github_view.resolve_org_for_repo')
    async def test_v1_passes_resolver_org_id_to_resolver_user_context(
        self, mock_resolve_org, mock_get_service
    ):
        """V1 path passes resolved org_id to ResolverUserContext."""
        # Arrange
        mock_resolve_org.return_value = self.resolved_org_id

        github_issue = self._create_github_issue()

        # Initialize to set resolved_org_id
        await github_issue.initialize_new_conversation()

        # Assert
        assert github_issue.resolved_org_id == self.resolved_org_id

    @pytest.mark.asyncio
    @patch('integrations.github.github_view.get_app_conversation_service')
    @patch('integrations.github.github_view.resolve_org_for_repo')
    async def test_no_claim_passes_none_resolver_org_id(
        self, mock_resolve_org, mock_get_service
    ):
        """When no claim exists, resolver_org_id is None (falls back to personal workspace)."""
        # Arrange
        mock_resolve_org.return_value = None

        github_issue = self._create_github_issue()

        # Act
        await github_issue.initialize_new_conversation()

        # Assert
        assert github_issue.resolved_org_id is None

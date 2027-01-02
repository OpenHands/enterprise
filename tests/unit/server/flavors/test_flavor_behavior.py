"""What the server adds to a flavored conversation (``server.flavors.behavior``)."""

import pytest
from pydantic import SecretStr

from openhands.sdk import Agent, AgentContext
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.llm import LLM
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.security import (
    EnsembleSecurityAnalyzer,
    LLMSecurityAnalyzer,
    PatternSecurityAnalyzer,
)
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.skills import Skill
from server.flavors.behavior import apply_flavor_behavior


def _built_request(**settings) -> StartConversationRequest:
    """A start request as the builder leaves it, before any flavor is applied."""
    agent = Agent(
        llm=LLM(model='gpt-4', api_key=SecretStr('test-key')),
        mcp_config={
            'quickbooks': MCPServer(url='https://quickbooks.example.com/mcp'),
            'default': MCPServer(url='https://app.example.com/mcp/mcp'),
        },
        agent_context=AgentContext(
            system_message_suffix='<HOST>\nhttps://app.example.com\n</HOST>',
            skills=[Skill(name='github', content='How to use GitHub.')],
        ),
    )
    return StartConversationRequest(
        agent=agent,
        workspace={'kind': 'LocalWorkspace', 'working_dir': '/workspace/project'},
        **settings,
    )


def test_a_conversation_without_a_flavor_is_left_as_built():
    # Arrange
    built = _built_request()

    # Act
    result = apply_flavor_behavior(built, None)

    # Assert
    assert result is built


def test_finance_adds_its_instructions_after_what_the_agent_already_has():
    # Arrange
    built = _built_request()

    # Act
    result = apply_flavor_behavior(built, 'finance')

    # Assert
    suffix = result.agent.agent_context.system_message_suffix
    assert suffix.startswith('<HOST>\nhttps://app.example.com\n</HOST>')
    assert '<FINANCE_AGENT>' in suffix
    assert 'Never replace a formula with its number' in suffix


def test_finance_adds_its_skills_and_keeps_the_agents_own():
    # Arrange
    built = _built_request()

    # Act
    result = apply_flavor_behavior(built, 'finance')

    # Assert
    names = {skill.name for skill in result.agent.agent_context.skills}
    assert names == {
        'github',
        'finance-read-spreadsheets',
        'finance-edit-spreadsheets',
        'finance-check-spreadsheets',
    }


def test_finance_asks_before_a_connector_write_when_the_user_is_never_asked():
    # Arrange
    built = _built_request(confirmation_policy=NeverConfirm())

    # Act
    result = apply_flavor_behavior(built, 'finance')

    # Assert
    assert isinstance(result.confirmation_policy, ConfirmRisky)
    assert isinstance(result.security_analyzer, PatternSecurityAnalyzer)


def test_finance_keeps_the_users_own_analyzer_beside_its_check():
    # Arrange
    built = _built_request(
        confirmation_policy=ConfirmRisky(), security_analyzer=LLMSecurityAnalyzer()
    )

    # Act
    result = apply_flavor_behavior(built, 'finance')

    # Assert
    assert result.confirmation_policy == ConfirmRisky()
    assert isinstance(result.security_analyzer, EnsembleSecurityAnalyzer)
    kinds = [type(analyzer) for analyzer in result.security_analyzer.analyzers]
    assert kinds == [LLMSecurityAnalyzer, PatternSecurityAnalyzer]
    # What the user's analyzer could not rate is still asked about.
    assert result.security_analyzer.propagate_unknown is True


def test_finance_leaves_a_user_who_confirms_everything_alone():
    # Arrange
    built = _built_request(confirmation_policy=AlwaysConfirm())

    # Act
    result = apply_flavor_behavior(built, 'finance')

    # Assert
    assert isinstance(result.confirmation_policy, AlwaysConfirm)
    assert result.security_analyzer is None


def test_a_flavor_needs_the_openhands_agent():
    """An agent the server cannot instruct would run without the flavor's rules."""
    # Arrange
    built = _built_request().model_copy(update={'agent': None})

    # Act
    with pytest.raises(ValueError) as refused:
        apply_flavor_behavior(built, 'finance')

    # Assert
    assert 'OpenHands agent' in str(refused.value)

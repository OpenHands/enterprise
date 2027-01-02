"""The agent of a Cyber conversation (``server.cyber.agent_setup``)."""

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from openhands.sdk import Agent, Tool
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.llm import LLM
from openhands.sdk.mcp.config import MCPServer
from server.flavors.behavior import apply_flavor_behavior


def _built_request(model: str = 'litellm_proxy/glm-5.2') -> StartConversationRequest:
    agent = Agent(
        llm=LLM(model=model, api_key=SecretStr('test-key')),
        tools=[
            Tool(name='terminal'),
            Tool(name='browser_tool_set'),
            Tool(name='switch_llm'),
        ],
        mcp_config={
            'default': MCPServer(url='https://app.example.com/mcp/mcp'),
            'datadog': MCPServer(url='https://mcp.example.com/v1/mcp'),
        },
    )
    return StartConversationRequest(
        agent=agent,
        workspace={'kind': 'LocalWorkspace', 'working_dir': '/workspace/project'},
    )


def _finding() -> SimpleNamespace:
    return SimpleNamespace(
        title='Environment file is publicly readable',
        severity='critical',
        location='https://app.example.com/.env',
        summary='Anyone can download a settings file.',
        impact='The file holds passwords.',
        remediation='Block access to files that start with a dot.',
    )


TEST = SimpleNamespace(kind='test', agent='cyber-test', finding=None)
FIX = SimpleNamespace(kind='fix', agent='cyber-fixer', finding=_finding())


def test_a_security_test_gets_the_test_agent_and_only_the_apps_own_tools():
    # Act
    result = apply_flavor_behavior(_built_request(), 'cyber', cyber_launch=TEST)

    # Assert
    assert '<CYBER_TEST_AGENT>' in result.agent.agent_context.system_message_suffix
    assert set(result.agent.mcp_config) == {'default'}
    assert [tool.name for tool in result.agent.tools] == [
        'terminal',
        'file_editor',
        'task_tracker',
    ]
    assert {skill.name for skill in result.agent.agent_context.skills} == {
        'cyber-run-checks',
        'cyber-write-findings',
    }


def test_a_fix_gets_the_fixer_agent_and_its_finding_as_data():
    # Act
    result = apply_flavor_behavior(_built_request(), 'cyber', cyber_launch=FIX)

    # Assert
    suffix = result.agent.agent_context.system_message_suffix
    assert '<CYBER_FIX_AGENT>' in suffix
    assert '<FINDING_TO_FIX>' in suffix
    assert 'Environment file is publicly readable' in suffix
    # A fix keeps the user's connectors: its sandbox is an ordinary one.
    assert set(result.agent.mcp_config) == {'default', 'datadog'}
    # It keeps its tools too, except the one that would change its model.
    assert [tool.name for tool in result.agent.tools] == [
        'terminal',
        'browser_tool_set',
    ]


def test_cyber_refuses_a_model_that_is_not_on_its_list():
    # Act
    with pytest.raises(ValueError):
        apply_flavor_behavior(
            _built_request('litellm_proxy/some-other-model'), 'cyber', cyber_launch=TEST
        )


def test_a_cyber_conversation_that_was_not_approved_gets_no_agent():
    # Act
    with pytest.raises(ValueError):
        apply_flavor_behavior(_built_request(), 'cyber')

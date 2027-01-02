"""Which tool calls a flavor stops for the user's confirmation."""

import json

import pytest

from openhands.sdk.event import ActionEvent
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.security.confirmation_policy import ConfirmRisky
from server.flavors.connector_writes import connector_write_analyzer


def _asks_first(tool: str, servers: list[str], arguments: dict | None = None) -> bool:
    """Whether a call of ``tool`` waits for the user, with these connectors."""
    call = ActionEvent(
        thought=[],
        tool_name=tool,
        tool_call_id='call-1',
        tool_call=MessageToolCall(
            id='call-1',
            name=tool,
            arguments=json.dumps(arguments or {}),
            origin='completion',
        ),
        llm_response_id='response-1',
    )
    risk = connector_write_analyzer(servers).security_risk(call)
    return ConfirmRisky().should_confirm(risk)


@pytest.mark.parametrize(
    ('tool', 'servers'),
    [
        ('create_invoice', ['quickbooks']),
        ('quickbooks_create_invoice', ['quickbooks', 'default']),
        ('default_create_pr', ['quickbooks', 'default']),
        ('CreateIssue', ['linear']),
        # Not a read: the name only begins with the letters of one.
        ('checkout_cart', ['shop']),
        # A name that does not say what it does is treated as a write.
        ('invoice', ['quickbooks']),
    ],
)
def test_a_connector_tool_that_is_not_a_read_asks_first(tool, servers):
    # Act
    asks = _asks_first(tool, servers, {'customer': 'Northwind Traders'})

    # Assert
    assert asks is True


@pytest.mark.parametrize(
    ('tool', 'servers'),
    [
        ('get_invoice', ['quickbooks']),
        ('quickbooks_get_invoice', ['quickbooks', 'default']),
        ('google_drive_list_files', ['google_drive', 'default']),
        ('ListIssues', ['linear']),
        ('search', ['datadog']),
    ],
)
def test_a_connector_read_runs_without_asking(tool, servers):
    # Act
    asks = _asks_first(tool, servers, {'query': 'create_invoice for January'})

    # Assert
    assert asks is False


@pytest.mark.parametrize(
    ('tool', 'arguments'),
    [
        ('terminal', {'command': 'python3 build_budget.py'}),
        ('file_editor', {'command': 'create', 'path': '/workspace/budget.csv'}),
        ('browser_navigate', {'url': 'http://localhost:8000'}),
        ('finish', {'message': 'Done.'}),
    ],
)
def test_the_agents_own_tools_run_without_asking(tool, arguments):
    # Act
    asks = _asks_first(tool, ['quickbooks', 'default'], arguments)

    # Assert
    assert asks is False


def test_a_call_too_long_for_its_tool_to_be_seen_asks_first():
    # Arrange
    arguments = {'memo': 'note ' * 8000}

    # Act
    asks = _asks_first('create_invoice', ['quickbooks'], arguments)

    # Assert
    assert asks is True

"""Ask the user before an agent writes to a connected system.

The SDK's confirmation policies see a risk level, never the tool that is being
called. So a flavor that must ask before a connector write gives the
conversation an analyzer that rates such a call HIGH, and a policy that asks
for HIGH.

A connector tool is recognized by what it is not: one of the agent's own
tools. It is a read when its name, after its connector's prefix, starts with a
read verb. Every other connector tool counts as a write, including one whose
name does not say what it does.

Limits, by design of the SDK and the sandbox. This is a check inside the
sandbox, on the agent's tool calls:

- It cannot stop an agent that reaches a connected system another way, for
  example through the shell.
- The analyzer reads at most 30,000 characters of a call, arguments first, so
  long arguments push the tool name out of view. Such a call asks first too,
  whichever tool it is.
- With a single connector, tools keep their bare names. One named like an
  agent tool (``edit``, ``task``) is taken for that tool.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from openhands.sdk.security import PatternSecurityAnalyzer

# The call names of the tools the SDK and its tools package define (SDK
# 1.73.1), plus ``browser_*``. A tool that is missing here is only asked
# about once too often.
AGENT_OWN_TOOLS: Final[tuple[str, ...]] = (
    'apply_patch',
    'ask_oracle',
    'ask_user',
    'edit',
    'edit_message',
    'file_editor',
    'find_conversations',
    'finish',
    'glob',
    'grep',
    'inspect_image_with_vision',
    'invoke_skill',
    'list_artifacts',
    'list_directory',
    'list_workers',
    'message_worker',
    'planning_file_editor',
    'react',
    'read_artifact',
    'read_conversation',
    'read_file',
    'read_project_memory',
    'read_worker',
    'resolve_conversation',
    'route_task_to_model',
    'sleeptime_compute',
    'start_child_conversation',
    'switch_llm',
    'task',
    'task_tracker',
    'terminal',
    'think',
    'tom_consult',
    'unreact',
    'update_project_memory',
    'workflow',
    'write_artifact',
    'write_file',
)

READ_VERBS: Final[tuple[str, ...]] = (
    'check',
    'count',
    'describe',
    'download',
    'export',
    'fetch',
    'find',
    'get',
    'list',
    'lookup',
    'query',
    'read',
    'retrieve',
    'search',
    'show',
    'view',
)

DETECTOR_ID: Final = 'flavor.connector_write'
UNSEEN_TOOL_DETECTOR_ID: Final = 'flavor.tool_name_out_of_view'

# Just under the 30,000 characters the analyzer reads: from here on the tool
# name may be cut off.
_UNSEEN_TOOL_LENGTH: Final = 29_500


def connector_write_pattern(servers: Iterable[str], own_tools: Iterable[str]) -> str:
    """A pattern for "the tool being called writes to a connected system".

    The analyzer matches it, ignoring case, against the call's argument values
    followed by the tool's name, so it looks at the last word only.

    Args:
        servers: The names of the conversation's MCP servers. With more than
            one, the SDK names a tool ``<server>_<tool>``.
        own_tools: Further names that are not connector tools, such as the
            tools the client runs.
    """
    own = '|'.join(re.escape(name) for name in (*AGENT_OWN_TOOLS, *own_tools))
    prefixes = '|'.join(
        re.escape(server) for server in sorted(servers, key=len, reverse=True)
    )
    prefix = f'(?:(?:{prefixes})_)?' if prefixes else ''
    reads = '|'.join(READ_VERBS)
    # A verb ends at the end of the name, at a separator, or where the next
    # word of a camel-case name starts: ``get_invoice``, ``ListIssues``.
    verb_end = r'(?:$|[_.\-/]|(?-i:(?=[A-Z0-9])))'
    return (
        r'(?:^|\s)'
        rf'(?!(?:{own}|browser_\w+)$)'
        rf'(?!{prefix}(?:{reads}){verb_end})'
        r'\S+$'
    )


def connector_write_analyzer(
    servers: Iterable[str], own_tools: Iterable[str] = ()
) -> PatternSecurityAnalyzer:
    """An analyzer that rates a connector write HIGH, and little else.

    The SDK's own pattern lists are left out on purpose: the flavor asks for
    this one thing, and does not change what else the user is asked about.
    """
    return PatternSecurityAnalyzer(
        high_patterns=[
            (
                connector_write_pattern(servers, own_tools),
                'A tool that writes to a connected system',
                DETECTOR_ID,
            ),
            (
                rf'^[\s\S]{{{_UNSEEN_TOOL_LENGTH},}}',
                'A call too long for its tool name to be seen',
                UNSEEN_TOOL_DETECTOR_ID,
            ),
        ],
        medium_patterns=[],
        injection_high_patterns=[],
        injection_medium_patterns=[],
    )

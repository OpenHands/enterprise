"""MCP tools that let an agent run subagents in their own sandboxes.

Each tool calls this app server's REST API over loopback with the caller's MCP
key, so the usual auth and conversation start flow apply. Subagents start with
``pause_when_idle``: they pause after each turn, and their last message is
queued to the caller, which wakes the caller if it is paused.
"""

import asyncio
import os
from typing import Annotated, Any

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from openhands.app_server.mcp.mcp_router import mcp_server

INTERNAL_API_URL = os.getenv('OH_INTERNAL_API_URL', 'http://127.0.0.1:3000')
SUBAGENT_BRIEF_SUFFIX = (
    '\n\n---\nYou are a subagent started by another agent. Work on the task '
    'above. When you are done, or need input, end your turn with a final '
    'message that holds your result or your question. That message is sent to '
    'the agent that started you. You may be woken later with follow-up messages.'
)


def _caller() -> tuple[str, dict[str, str]]:
    """The calling conversation's id and the headers to call the REST API with."""
    headers = get_http_request().headers
    conversation_id = headers.get('X-OpenHands-ServerConversation-ID')
    api_key = headers.get('X-Session-API-Key')
    if not conversation_id or not api_key:
        raise ToolError('This tool only works inside an OpenHands conversation')
    return conversation_id, {'X-Session-API-Key': api_key}


async def _call(method: str, path: str, headers: dict[str, str], **kw: Any) -> Any:
    async with httpx.AsyncClient(base_url=INTERNAL_API_URL, timeout=60) as client:
        response = await client.request(method, path, headers=headers, **kw)
    if response.status_code >= 400:
        raise ToolError(
            f'{method} {path} failed: {response.status_code} {response.text}'
        )
    return response.json()


@mcp_server.tool()
async def start_subagent(
    task: Annotated[
        str,
        Field(
            description=(
                'A self-contained brief: the goal, relevant files, constraints and '
                'the expected result. The subagent cannot see this conversation.'
            )
        ),
    ],
    title: Annotated[str, Field(description='A short title for the subagent')],
) -> str:
    """Start a subagent in its own sandbox. It works in parallel with you.

    The subagent reports back with a new message in this conversation each time
    it ends a turn. After starting the subagents you need, end your turn: you are
    paused while you wait and woken when a report arrives. Do not poll or sleep.
    """
    caller, headers = _caller()
    start_task = await _call(
        'POST',
        '/api/v1/app-conversations',
        headers,
        json={
            'initial_message': {
                'role': 'user',
                'content': [{'type': 'text', 'text': task + SUBAGENT_BRIEF_SUFFIX}],
                'run': True,
            },
            'title': title,
            'pause_when_idle': True,
            'subagent_of': caller,
        },
    )
    task_id = start_task['id']
    # Wait briefly for the conversation id. When the cluster is full the start
    # waits for a free slot; the report will carry the id then.
    for _ in range(30):
        tasks = await _call(
            'GET',
            '/api/v1/app-conversations/start-tasks',
            headers,
            params=[('ids', task_id)],
        )
        current = (tasks or [None])[0] or {}
        if current.get('status') == 'ERROR':
            raise ToolError(f'Subagent failed to start: {current.get("detail")}')
        if current.get('app_conversation_id'):
            return (
                f'Started subagent "{title}" as conversation '
                f'{current["app_conversation_id"]}. End your turn to wait for its '
                'report.'
            )
        await asyncio.sleep(1)
    return (
        f'Subagent "{title}" is still starting (start task {task_id}), most likely '
        'waiting for a free slot. Its report will name its conversation. End your '
        'turn to wait.'
    )


@mcp_server.tool()
async def send_message(
    conversation_id: Annotated[
        str, Field(description='The conversation id of the agent to message')
    ],
    message: Annotated[str, Field(description='The message to send')],
) -> str:
    """Send a message to another agent, such as one of your subagents.

    A paused agent is woken to read it. A subagent's reply comes back as a new
    message in this conversation, so end your turn to wait for it.
    """
    caller, headers = _caller()
    result = await _call(
        'POST',
        f'/api/v1/app-conversations/{conversation_id}/queue-message',
        headers,
        json={
            'content': [
                {
                    'type': 'text',
                    'text': f'Message from conversation {caller}:\n\n{message}',
                }
            ]
        },
    )
    return (
        f'Queued at position {result["position"]}. End your turn to wait for a reply.'
    )


@mcp_server.tool()
async def list_subagents() -> str:
    """List the subagents this conversation started and what each is doing."""
    caller, headers = _caller()
    page = await _call(
        'GET',
        '/api/v1/app-conversations/search',
        headers,
        params=[('tags__contains', f'subagentof={caller}'), ('limit', '100')],
    )
    items = page.get('items') or []
    if not items:
        return 'No subagents have started yet.'
    lines = [
        f'{item["id"]} | {item.get("title")} | sandbox {item.get("sandbox_status")} '
        f'| agent {item.get("execution_status")}'
        for item in items
    ]
    return '\n'.join(lines)

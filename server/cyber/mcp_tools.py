"""The tools a security test's agent reports with, on the app's own MCP server.

They exist for the conversation of a security test only: every other
conversation does not see them in its tool list and is refused if it calls
one. The caller is the signed-in user the sandbox's key belongs to, and the
test must be theirs. The conversation id is a header the sandbox sends; it
only selects among that user's own tests.

What an agent passes here came from a site that was tested. It is stored as
text, with values that look like secrets masked, and is never acted on.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool
from mcp import types as mt
from pydantic import Field

from openhands.app_server.mcp.mcp_router import mcp_server
from openhands.app_server.user_auth import get_user_id
from server.cyber.findings import (
    MAX_FINDINGS_PER_RUN,
    InvalidFinding,
    clean_finding,
)
from server.cyber.records import record_cyber_event
from server.services.audit_service import CYBER_RUN_ENDED, TARGET_CYBER_RUN
from storage.cyber import ACTIVE_RUN_STATUSES, RUN_FINISHED, CyberRun
from storage.cyber_store import CyberStore

CYBER_TOOL_PREFIX = 'cyber_'
_CONVERSATION_HEADER = 'X-OpenHands-ServerConversation-ID'

store = CyberStore()


async def _callers_run() -> CyberRun | None:
    """The security test this call comes from, when it is the caller's own."""
    request = get_http_request()
    user_id = await get_user_id(request)
    try:
        conversation_id = UUID(request.headers.get(_CONVERSATION_HEADER, ''))
    except ValueError:
        return None
    if not user_id:
        return None
    run = await store.get_run_by_conversation(conversation_id)
    if run is None or str(run.user_id) != user_id:
        return None
    return run


async def _active_run() -> CyberRun:
    run = await _callers_run()
    if run is None:
        raise ToolError('This tool is for a security test only.')
    if run.status not in ACTIVE_RUN_STATUSES:
        raise ToolError('This security test has ended.')
    return run


class CyberToolsForSecurityTestsOnly(Middleware):
    """Hide Cyber's tools from every conversation that is not a security test."""

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        try:
            is_test = await _callers_run() is not None
        except Exception:
            is_test = False
        if is_test:
            return tools
        return [tool for tool in tools if not tool.name.startswith(CYBER_TOOL_PREFIX)]


mcp_server.add_middleware(CyberToolsForSecurityTestsOnly())


@mcp_server.tool()
async def cyber_report_finding(
    title: Annotated[
        str, Field(description='What is wrong, in plain words. Not a check name.')
    ],
    severity: Annotated[
        Literal['critical', 'high', 'medium', 'low', 'info'],
        Field(description='How serious the problem is.'),
    ],
    confidence: Annotated[
        Literal['confirmed', 'likely', 'needs_review'],
        Field(description='confirmed: you saw it yourself. likely: strong signs.'),
    ],
    location: Annotated[
        str, Field(description='The URL, the host and port, or "All pages".')
    ],
    summary: Annotated[
        str, Field(description='One or two sentences: what anyone can see or do.')
    ],
    evidence: Annotated[
        str,
        Field(description='The request and a few lines of the answer. No secrets.'),
    ] = '',
    impact: Annotated[str, Field(description='Why it matters.')] = '',
    remediation: Annotated[str, Field(description='How to fix it, as steps.')] = '',
    confidence_note: Annotated[
        str, Field(description='How sure you are and why, in one sentence.')
    ] = '',
) -> str:
    """Record one finding of this security test. The person sees it right away."""
    run = await _active_run()
    try:
        fields = clean_finding(
            title=title,
            severity=severity,
            confidence=confidence,
            location=location,
            summary=summary,
            evidence=evidence,
            impact=impact,
            remediation=remediation,
            confidence_note=confidence_note,
        )
    except InvalidFinding as error:
        raise ToolError(str(error)) from error
    count = len(await store.list_findings(run.org_id, run.id))
    if count >= MAX_FINDINGS_PER_RUN:
        raise ToolError(
            'This test already has as many findings as it can hold. Combine '
            'similar problems into one finding.'
        )
    await store.add_finding(run, **fields)
    return f'Recorded finding {count + 1}.'


@mcp_server.tool()
async def cyber_set_progress(
    step: Annotated[
        Literal['discover', 'check', 'report'],
        Field(description='The step of the test you are on.'),
    ],
    finished: Annotated[
        bool,
        Field(
            description='True once the summary is written. This ends the test: '
            'the site can no longer be reached.'
        ),
    ] = False,
) -> str:
    """Say which step of the security test you are on, or that it is finished."""
    run = await _active_run()
    await store.set_run_phase(run.id, step)
    if not finished:
        return f'Step: {step}.'
    if await store.end_run(run.id, RUN_FINISHED, at=datetime.now(timezone.utc)):
        await record_cyber_event(
            org_id=run.org_id,
            user_id=run.user_id,
            action=CYBER_RUN_ENDED,
            target_type=TARGET_CYBER_RUN,
            target_id=str(run.id),
            target_name=run.hostname,
        )
    return 'The security test is finished.'

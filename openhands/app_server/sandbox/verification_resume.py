"""Re-apply the org's verification floor to a resumed sandbox's conversations.

A running conversation keeps the confirmation policy it was started with: on
resume the agent server reloads it from the conversation's persisted state and
ignores the policy in any start request. So a conversation started before the
org turned on *Require confirmation*, or before it tightened the floor, would
keep a weaker policy. After a sandbox resumes, this raises every conversation
it hosts that is below the floor, through the agent server's own policy
endpoints. Conversations already at or above the floor are left alone.

This is the next *supported* point at which an in-flight conversation picks up
the policy. It is not a runtime lock: the pinned agent server (1.66.0) accepts
the same endpoints from any holder of the sandbox session key, so a
conversation can be weakened again until it next resumes. A durable floor needs
an agent-server change (a persisted, server-enforced minimum policy).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from openhands.app_server.app_conversation.codex_credential_binding import (
    iter_sandbox_conversations,
)
from openhands.app_server.settings.verification_requirement import (
    OrgVerificationRequirement,
    policy_strength,
)

_logger = logging.getLogger(__name__)

_POLICY_TIMEOUT_SECONDS = 15.0


def requirement_policy_payloads(
    requirement: OrgVerificationRequirement,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The agent-server bodies that set the floor's analyzer and policy.

    Mirrors ``ConversationSettings._build_confirmation_policy`` and
    ``_build_security_analyzer`` in the SDK.
    """
    from openhands.sdk.security.confirmation_policy import (
        AlwaysConfirm,
        ConfirmRisky,
    )
    from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer

    analyzer: dict[str, Any] | None = None
    policy: dict[str, Any] = AlwaysConfirm().model_dump(mode='json')
    if (requirement.security_analyzer or '').lower() == 'llm':
        analyzer = LLMSecurityAnalyzer().model_dump(mode='json')
        policy = ConfirmRisky().model_dump(mode='json')
    return {'security_analyzer': analyzer}, {'policy': policy}


async def reapply_verification_requirement(
    httpx_client: httpx.AsyncClient,
    *,
    agent_server_url: str,
    session_api_key: str,
    requirement: OrgVerificationRequirement | None,
    sandbox_id: str | None = None,
) -> int:
    """Raise the sandbox's conversations below ``requirement`` to it.

    Returns how many conversations were updated. Best effort: a failure on one
    conversation is logged and the rest are still tried. Never raises.
    """
    if requirement is None:
        return 0
    base_url = agent_server_url.rstrip('/')
    headers = {'X-Session-API-Key': session_api_key}
    analyzer_body, policy_body = requirement_policy_payloads(requirement)
    updated = 0
    try:
        async for info in iter_sandbox_conversations(
            httpx_client,
            agent_server_url=base_url,
            session_api_key=session_api_key,
        ):
            current = policy_strength(
                getattr(info, 'confirmation_policy', None),
                getattr(info, 'security_analyzer', None),
            )
            if current is not None and current >= requirement.strength:
                continue
            try:
                # Analyzer first, so a ConfirmRisky policy never runs without
                # the analyzer that rates actions for it.
                for path, body in (
                    ('security_analyzer', analyzer_body),
                    ('confirmation_policy', policy_body),
                ):
                    response = await httpx_client.post(
                        f'{base_url}/api/conversations/{info.id}/{path}',
                        json=body,
                        headers=headers,
                        timeout=_POLICY_TIMEOUT_SECONDS,
                    )
                    response.raise_for_status()
                updated += 1
            except Exception:
                _logger.warning(
                    'verification_requirement:reapply_failed',
                    extra={'sandbox_id': sandbox_id, 'conversation_id': str(info.id)},
                    exc_info=True,
                )
    except Exception:
        _logger.warning(
            'verification_requirement:reapply_failed',
            extra={'sandbox_id': sandbox_id},
            exc_info=True,
        )
    return updated

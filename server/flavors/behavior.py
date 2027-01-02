"""What the server adds to a flavored conversation before it starts.

A flavor's agent is a folder under ``server/flavors/agents``: ``AGENT.md``
holds the instructions every conversation of the flavor gets, and each
``skills/<name>/SKILL.md`` is a skill the agent can load. The server adds them
to the start request after the request is built, so a client cannot leave
them out or replace them.

Everything in those folders is public. It must hold no secret, and no safety
rule may depend on the agent following it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from openhands.sdk import AgentContext
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.security import EnsembleSecurityAnalyzer
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.skills import Skill
from server.flavors.connector_writes import connector_write_analyzer
from server.flavors.registry import FLAVORS

AGENTS_DIR = Path(__file__).parent / 'agents'


@dataclass(frozen=True)
class FlavorAgent:
    instructions: str
    skills: tuple[Skill, ...]


@cache
def load_flavor_agent(name: str) -> FlavorAgent:
    """Read an agent's folder. A broken folder fails here, not in a sandbox."""
    folder = AGENTS_DIR / name
    return FlavorAgent(
        instructions=(folder / 'AGENT.md').read_text(encoding='utf-8').strip(),
        skills=tuple(
            Skill.load(path) for path in sorted(folder.glob('skills/*/SKILL.md'))
        ),
    )


def apply_flavor_behavior(
    request: StartConversationRequest,
    flavor_id: str | None,
    *,
    cyber_launch: Any = None,
) -> StartConversationRequest:
    """Return the start request with the flavor's agent setup added.

    A Cyber conversation's agent depends on what it is (a security test or a
    fix), which ``cyber_launch`` says; see ``server.cyber.agent_setup``.

    Raises:
        ValueError: The request carries no OpenHands agent to instruct, or a
            Cyber conversation was not approved by ``server.cyber.launch``.
    """
    flavor = FLAVORS.get(flavor_id) if flavor_id else None
    if flavor is None:
        return request
    if flavor.id == 'cyber':
        # Imported here: Cyber's modules are only needed for its conversations.
        from server.cyber.agent_setup import apply_cyber_agent

        if cyber_launch is None:
            raise ValueError('A Cyber conversation needs an approved launch.')
        if request.agent is None:
            raise ValueError('A conversation in this flavor needs the OpenHands agent.')
        return apply_cyber_agent(request, cyber_launch)
    if flavor.agent is None:
        return request
    if request.agent is None:
        raise ValueError('A conversation in this flavor needs the OpenHands agent.')

    request = with_flavor_agent(request, load_flavor_agent(flavor.agent))
    if flavor.confirm_connector_writes:
        request = _with_connector_write_confirmation(request)
    return request


def with_flavor_agent(
    request: StartConversationRequest,
    flavor_agent: FlavorAgent,
    extra_context: str | None = None,
) -> StartConversationRequest:
    """Add an agent folder's instructions and skills to the start request.

    ``extra_context`` is text for this one conversation, placed after the
    instructions.
    """
    context = request.agent.agent_context or AgentContext()
    added = {skill.name for skill in flavor_agent.skills}
    context = context.model_copy(
        update={
            'system_message_suffix': '\n\n'.join(
                part
                for part in (
                    context.system_message_suffix,
                    flavor_agent.instructions,
                    extra_context,
                )
                if part
            ),
            # A skill of the same name gives way to the flavor's.
            'skills': [
                *(skill for skill in context.skills if skill.name not in added),
                *flavor_agent.skills,
            ],
        }
    )
    return request.model_copy(
        update={'agent': request.agent.model_copy(update={'agent_context': context})}
    )


def _with_connector_write_confirmation(
    request: StartConversationRequest,
) -> StartConversationRequest:
    """Make the conversation ask before a connector write, and never ask less.

    See ``server.flavors.connector_writes`` for what this can and cannot stop.
    """
    policy = request.confirmation_policy
    if isinstance(policy, AlwaysConfirm):
        return request

    analyzer = connector_write_analyzer(
        request.agent.mcp_config, [tool.name for tool in request.client_tools]
    )
    if isinstance(policy, NeverConfirm):
        # Nothing was asked about before, so only the flavor's check counts.
        return request.model_copy(
            update={
                'confirmation_policy': ConfirmRisky(confirm_unknown=False),
                'security_analyzer': analyzer,
            }
        )
    if request.security_analyzer is None:
        return request.model_copy(update={'security_analyzer': analyzer})
    return request.model_copy(
        update={
            'security_analyzer': EnsembleSecurityAnalyzer(
                analyzers=[request.security_analyzer, analyzer],
                # What the user's analyzer could not rate stays unrated, and is
                # asked about exactly when it was before.
                propagate_unknown=getattr(policy, 'confirm_unknown', True),
            )
        }
    )

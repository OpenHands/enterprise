"""The agent-server's marketplace load failure event, as the frontend reads it.

The frontend recognises a marketplace that failed to auto-load by the event
the pinned SDK emits (``ConversationErrorEvent``, code
``MarketplaceLoadError``, a detail starting ``Marketplace '<name>'``). This
test runs the SDK's real auto-load path against an unreachable synthetic
source and checks the event it produces against the fixture the frontend
tests parse, so an SDK change to that shape or its credential redaction
fails here.
"""

import json
from pathlib import Path

from pydantic import SecretStr

from openhands.sdk import LLM, Agent, AgentContext, Conversation
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.marketplace.registry import MarketplaceRegistration

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / 'frontend'
    / '__tests__'
    / 'fixtures'
    / 'marketplace-load-error-event.json'
)

# Synthetic only. ``.invalid`` never resolves, so the fetch fails offline.
_TOKEN = 'synthetic-token-not-real'
_SOURCE = f'https://x-token-auth:{_TOKEN}@git.invalid/acme/skills.git'


def _emitted_events(tmp_path: Path) -> list[ConversationErrorEvent]:
    context = AgentContext(
        registered_marketplaces=[
            MarketplaceRegistration(name='acme', source=_SOURCE, auto_load=True)
        ]
    )
    agent = Agent(
        llm=LLM(model='gpt-4o-mini', api_key=SecretStr('synthetic'), usage_id='t'),
        tools=[],
        agent_context=context,
    )
    events: list = []
    conversation = Conversation(
        agent=agent,
        workspace=str(tmp_path),
        callbacks=[events.append],
        visualizer=None,
    )
    conversation._ensure_plugins_loaded()
    return [e for e in events if isinstance(e, ConversationErrorEvent)]


def test_sdk_marketplace_load_error_matches_the_frontend_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv('GIT_TERMINAL_PROMPT', '0')

    errors = _emitted_events(tmp_path)

    assert len(errors) == 1
    emitted = json.loads(errors[0].model_dump_json())
    fixture = json.loads(_FIXTURE.read_text())
    # The id and timestamp vary per run; every other field is the contract.
    assert set(emitted) == set(fixture)
    for key in ('id', 'timestamp'):
        assert isinstance(emitted.pop(key), str)
        fixture.pop(key)
    assert emitted == fixture


def test_sdk_marketplace_load_error_redacts_the_source_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv('GIT_TERMINAL_PROMPT', '0')

    (error,) = _emitted_events(tmp_path)

    dumped = error.model_dump_json()
    assert _TOKEN not in dumped
    assert 'x-token-auth' not in dumped
    assert "Marketplace 'acme' (https://****@git.invalid/" in error.detail

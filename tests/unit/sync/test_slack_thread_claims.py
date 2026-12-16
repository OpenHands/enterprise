"""Read-only diagnostics for stalled Slack thread claims, against PostgreSQL.

Every identifier is synthetic.
"""

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from storage.slack_conversation import SlackConversation
from storage.slack_conversation_store import SlackConversationStore
from sync import slack_thread_claims

CHANNEL = 'C0SYNTH01'
PARENT = '1700000000.000100'
CONVERSATION = 'conv-synthetic'


@pytest.fixture
def store(async_session_maker: async_sessionmaker) -> Iterator[SlackConversationStore]:
    with patch('storage.slack_conversation_store.a_session_maker', async_session_maker):
        yield SlackConversationStore()


async def _stalled_claim(store: SlackConversationStore, session_maker) -> int:
    """A thread claim allowed to create, whose holder has gone quiet."""
    lookup = await store.claim_thread(
        channel_id=CHANNEL,
        parent_id=PARENT,
        conversation_id=CONVERSATION,
        keycloak_user_id='kc-owner',
        org_id=None,
    )
    assert lookup.conversation is not None
    row_id = lookup.conversation.id
    assert await store.begin_create(row_id, CONVERSATION)
    async with session_maker() as session:
        await session.execute(
            text(
                'UPDATE slack_conversation SET heartbeat_at = now() - '
                "interval '1 hour' WHERE id = :row_id"
            ),
            {'row_id': row_id},
        )
        await session.commit()
    return row_id


async def _row_ids(session_maker) -> list[int]:
    async with session_maker() as session:
        result = await session.execute(select(SlackConversation.id))
        return list(result.scalars().all())


async def test_list_prints_stalled_claims_and_changes_nothing(
    store, async_session_maker, capsys
):
    row_id = await _stalled_claim(store, async_session_maker)

    assert await slack_thread_claims.main(['list']) == 0

    out = capsys.readouterr().out
    assert f'row={row_id}' in out
    assert 'phase=create-allowed' in out
    assert '1 stalled claim(s)' in out
    assert await _row_ids(async_session_maker) == [row_id]


@pytest.mark.parametrize(
    'argv',
    [
        ['release', '1', CONVERSATION, '--confirm-no-conversation'],
        ['release', '1', CONVERSATION],
    ],
)
async def test_there_is_no_release_command(store, async_session_maker, argv):
    """A quiet holder past its create checkpoint is not fenced, so no
    command removes its row."""
    row_id = await _stalled_claim(store, async_session_maker)

    with pytest.raises(SystemExit):
        await slack_thread_claims.main(argv)

    assert await _row_ids(async_session_maker) == [row_id]
    assert not hasattr(SlackConversationStore, 'release_unconfirmed_claim')

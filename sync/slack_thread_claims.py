"""Read-only diagnostics for Slack threads whose conversation start stalled.

A Slack thread is claimed by a pending row while its conversation starts.
Routing recovers a stalled start by itself when that is safe: a start never
allowed to ask the agent server for its conversation is released (which fences
its holder), one whose conversation and Slack callback are both saved is
mapped, and one whose start task ended in ERROR before any Slack callback was
saved is released. A start that was allowed to ask and then went quiet,
without a terminal start task, is left linked: the thread answers
SLACK_ERR_014 and its requester is pointed to OpenHands or a new thread.

Such a row is never removed here. The holder's silence does not show that its
worker, or a create request it already sent, can no longer run, and nothing in
this codebase can verify that. Removing the row could let a resumed holder and
a new mention both create a conversation for the thread.

Run on an app pod, with the same database configuration as the server:

    python -m sync.slack_thread_claims list
"""

import argparse  # noqa: I001
import asyncio
import sys
from collections.abc import Sequence

# This must be before the import of storage to set up logging and prevent
# alembic from running its mouth.
from openhands.app_server.utils.logger import openhands_logger  # noqa: F401

from storage.slack_conversation_store import SlackConversationStore


def _phase(row) -> str:
    if row.create_started_at is None:
        return 'before-create'
    return 'create-allowed'


async def list_claims(store: SlackConversationStore) -> int:
    rows = await store.list_stalled_claims()
    for row in rows:
        print(
            f'row={row.id} channel={row.channel_id} thread={row.parent_id} '
            f'conversation={row.conversation_id} owner={row.keycloak_user_id} '
            f'phase={_phase(row)} start_task={row.start_task_id} '
            f'heartbeat_at={row.heartbeat_at} '
            f'create_started_at={row.create_started_at}'
        )
    print(f'{len(rows)} stalled claim(s)')
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m sync.slack_thread_claims')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='List stalled Slack thread claims.')
    return parser


async def main(argv: Sequence[str] | None = None) -> int:
    _parser().parse_args(argv)
    return await list_claims(SlackConversationStore())


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))

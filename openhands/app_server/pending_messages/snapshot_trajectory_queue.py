"""Inventory legacy pending messages before trajectory enrollment."""

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import JSON, String, and_, cast, func, or_, select, text
from sqlalchemy.orm import Session

from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    StoredAppConversationStartTask,
)
from openhands.app_server.event_callback.trajectory_router import (
    ingress_message_evidence,
)
from openhands.app_server.pending_messages.pending_message_service import (
    StoredPendingMessage,
    _content_type_adapter,
)


def snapshot(session: Session, conversation_ids: set[UUID]) -> list[dict[str, Any]]:
    pending = StoredPendingMessage
    task = StoredAppConversationStartTask
    candidates = sorted(conversation.hex for conversation in conversation_ids)
    alias = func.replace(func.lower(pending.conversation_id), '-', '')
    is_task = and_(
        func.lower(pending.conversation_id).like('task-%'),
        alias.op('~')(r'^task[0-9a-f]{32}$'),
    )
    task_alias = func.concat('task', func.replace(cast(task.id, String), '-', ''))
    requested = cast(task.request, JSON)['conversation_id'].as_string()
    requested_id = func.replace(func.lower(requested), '-', '')
    rows = session.execute(
        select(
            pending.id,
            pending.conversation_id,
            pending.role,
            pending.content,
            task.id.label('task_id'),
            task.app_conversation_id.label('started_conversation'),
            requested.label('requested_conversation'),
        )
        .outerjoin(task, and_(is_task, alias == task_alias))
        .where(
            or_(
                alias.in_(candidates),
                task.app_conversation_id.in_(conversation_ids),
                requested_id.in_(candidates),
                and_(is_task, task.id.is_(None)),
            )
        )
        .order_by(pending.id)
    )

    receipts = []
    references: set[UUID] = set()
    for row in rows:
        if row.conversation_id.lower().startswith('task-'):
            if row.task_id is None:
                raise ValueError(f'Cannot resolve pending queue alias for row {row.id}')
            targets = {row.started_conversation} - {None}
            if row.requested_conversation is not None:
                targets.add(UUID(row.requested_conversation))
            if len(targets) != 1:
                raise ValueError(
                    f'Conflicting conversation identities for pending row {row.id}'
                )
            conversation = targets.pop()
        else:
            conversation = UUID(row.conversation_id)
        reference = UUID(row.id)
        if reference in references:
            raise ValueError(f'Duplicate pending queue identity {reference}')
        references.add(reference)
        try:
            content = _content_type_adapter.validate_python(row.content)
        except ValidationError:
            raise ValueError(f'Cannot decode pending queue row {reference}') from None
        message = {
            'role': row.role,
            'content': [item.model_dump(mode='json') for item in content],
            'run': True,
        }
        receipts.append(
            {
                **ingress_message_evidence(message, 'queued'),
                'conversation_id': str(conversation),
                'ingress_ref': reference.hex,
                'phase': 'requested',
            }
        )
    return receipts


def main(argv: list[str] | None = None) -> int:
    from storage.database import session_maker

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--conversation-id', type=UUID, action='append', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with session_maker() as session:
            session.execute(
                text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            )
            session.execute(text("SET LOCAL statement_timeout = '30s'"))
            receipts = snapshot(session, set(args.conversation_id))
        with NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=args.output.parent
        ) as output:
            json.dump(receipts, output, sort_keys=True, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
            os.link(output.name, args.output)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

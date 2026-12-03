import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from openhands.agent_server.models import TextContent
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    StoredAppConversationStartTask,
)
from openhands.app_server.event_callback.trajectory_router import input_checksum
from openhands.app_server.pending_messages.pending_message_service import (
    StoredPendingMessage,
)
from openhands.app_server.pending_messages.snapshot_trajectory_queue import (
    main,
    snapshot,
)


def _pending(alias):
    return StoredPendingMessage(
        id=str(uuid4()),
        conversation_id=alias,
        role='user',
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        content=[{'type': 'text', 'text': 'synthetic input'}],
    )


def test_first_enrollment_snapshot_inventories_both_queue_aliases(
    session_maker, monkeypatch, tmp_path
):
    pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    monkeypatch.delenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', raising=False)
    monkeypatch.setattr('storage.database.session_maker', session_maker)
    conversation, pending_task, finished_task, unrelated = (uuid4() for _ in range(4))
    direct = _pending(str(conversation))
    direct_hex = _pending(conversation.hex.upper())
    ordinary_task = uuid4()
    before_ready = _pending(f'task-{pending_task.hex}')
    historical = _pending(f'task-{finished_task}')
    selected = {
        row.id.replace('-', '')
        for row in (direct, direct_hex, before_ready, historical)
    }
    with session_maker() as session:
        session.add_all(
            [
                StoredAppConversationStartTask(
                    id=pending_task,
                    created_by_user_id='owner',
                    created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    request=AppConversationStartRequest(conversation_id=conversation),
                ),
                StoredAppConversationStartTask(
                    id=finished_task,
                    created_by_user_id='owner',
                    created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    request=AppConversationStartRequest(),
                    app_conversation_id=conversation,
                    deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
                ),
                StoredAppConversationStartTask(
                    id=ordinary_task,
                    created_by_user_id='owner',
                    created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    request=AppConversationStartRequest(),
                ),
                direct,
                direct_hex,
                before_ready,
                historical,
                _pending(str(unrelated)),
                _pending(f'task-{ordinary_task.hex}'),
                _pending('not-a-conversation-uuid'),
                _pending('task-not-a-uuid'),
            ]
        )
        session.commit()

    report = tmp_path / 'queue.json'
    rerun = tmp_path / 'queue-again.json'
    arguments = ['--conversation-id', str(conversation), '--output']
    assert main([*arguments, str(report)]) == 0
    assert main([*arguments, str(rerun)]) == 0
    assert report.read_bytes() == rerun.read_bytes()
    assert main([*arguments, str(report)]) == 2
    rows = json.loads(report.read_bytes())
    assert {row['ingress_ref'] for row in rows} == selected
    assert {row['conversation_id'] for row in rows} == {str(conversation)}
    assert {row['phase'] for row in rows} == {'requested'}
    assert {row['channel'] for row in rows} == {'queued'}
    assert all(row['run_requested'] and 'event_id' not in row for row in rows)
    assert {row['input_sha256'] for row in rows} == {
        input_checksum(
            {
                'role': 'user',
                'content': [
                    TextContent(text='synthetic input').model_dump(mode='json')
                ],
            }
        )
    }
    assert b'synthetic input' not in report.read_bytes()
    assert report.stat().st_mode & 0o777 == 0o600
    with session_maker() as session:
        assert (
            session.scalar(select(func.count()).select_from(StoredPendingMessage)) == 8
        )


@pytest.mark.parametrize('orphan', [False, True])
def test_snapshot_holds_queue_rows_with_unresolved_lineage(session_maker, orphan):
    pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    conversation, task_id = uuid4(), uuid4()
    with session_maker() as session:
        if not orphan:
            session.add(
                StoredAppConversationStartTask(
                    id=task_id,
                    created_by_user_id='owner',
                    created_at=datetime(2026, 12, 1, tzinfo=UTC),
                    request=AppConversationStartRequest(conversation_id=conversation),
                    app_conversation_id=uuid4(),
                )
            )
        session.add(_pending(f'task-{task_id.hex}'))
        session.commit()
        error = (
            'Cannot resolve pending queue alias'
            if orphan
            else 'Conflicting conversation identities'
        )
        with pytest.raises(ValueError, match=error):
            snapshot(session, {conversation})

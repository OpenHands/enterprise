"""OrgConversationService.stop_conversation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select, update

from server.services.org_conversation_service import OrgConversationService
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas


async def _status(async_session_maker, conversation_id: str) -> str | None:
    async with async_session_maker() as session:
        return await session.scalar(
            select(StoredConversationMetadata.execution_status).where(
                StoredConversationMetadata.conversation_id == conversation_id
            )
        )


async def test_stopped_conversation_stays_deleting_when_its_sandbox_reports_paused(
    create_org, create_user, async_session_maker
):
    org = create_org()
    user = create_user(current_org_id=org.id)
    async with async_session_maker() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id='c1',
                conversation_version='V1',
                sandbox_id='sbx',
                execution_status='running',
            )
        )
        session.add(
            StoredConversationMetadataSaas(
                conversation_id='c1', user_id=user.id, org_id=org.id
            )
        )
        await session.commit()

    async def delete_sandbox(sandbox_id):
        # The unloading sandbox's state update, stored by the events webhook.
        async with async_session_maker() as other:
            await other.execute(
                update(StoredConversationMetadata)
                .where(StoredConversationMetadata.conversation_id == 'c1')
                .values(execution_status='paused')
            )
            await other.commit()
        return True

    sandbox_service = SimpleNamespace(
        get_sandbox=AsyncMock(return_value=SimpleNamespace(id='sbx')),
        delete_sandbox=AsyncMock(side_effect=delete_sandbox),
    )
    async with async_session_maker() as session:
        service = OrgConversationService(db_session=session)
        service.set_sandbox_service(sandbox_service)
        result = await service.stop_conversation(org.id, 'c1', str(user.id))

    assert result is not None and result['success']
    sandbox_service.delete_sandbox.assert_awaited_once_with('sbx')
    assert await _status(async_session_maker, 'c1') == 'deleting'

"""REST API router for pending messages."""

import logging
import os
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import TypeAdapter, ValidationError

from openhands.agent_server.models import ImageContent, TextContent
from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
)
from openhands.app_server.app_conversation.app_conversation_start_task_service import (
    AppConversationStartTaskService,
)
from openhands.app_server.config import (
    depends_app_conversation_info_service,
    depends_app_conversation_start_task_service,
    depends_pending_message_service,
    depends_user_context,
)
from openhands.app_server.event_callback.trajectory_router import (
    TrajectoryIngress,
    enrolled,
    ingress_message_evidence,
)
from openhands.app_server.pending_messages.pending_message_models import (
    PendingMessageResponse,
)
from openhands.app_server.pending_messages.pending_message_service import (
    PendingMessageService,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.dependencies import get_dependencies

logger = logging.getLogger(__name__)

# Type adapter for validating content from request
_content_type_adapter: TypeAdapter[list[TextContent | ImageContent]] = TypeAdapter(
    list[TextContent | ImageContent]
)

# Create router with authentication dependencies
router = APIRouter(
    prefix='/conversations/{conversation_id}/pending-messages',
    tags=['Pending Messages'],
    dependencies=get_dependencies(),
)

# Create dependency at module level
pending_message_service_dependency = depends_pending_message_service()
start_task_service_dependency = depends_app_conversation_start_task_service()
conversation_info_service_dependency = depends_app_conversation_info_service()
user_context_dependency = depends_user_context()


async def _enrolled_queue_target(
    queue_id: str,
    tasks: AppConversationStartTaskService,
    conversations: AppConversationInfoService,
    user_context: UserContext,
) -> tuple[UUID, str] | None:
    if not os.environ.get('OPENHANDS_TRAJECTORY_CLOUD_IDS'):
        return None
    identifier = queue_id.removeprefix('task-')
    try:
        target = UUID(identifier)
    except ValueError:
        return None
    if queue_id.startswith('task-'):
        task = await tasks.get_app_conversation_start_task(target)
        if task is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, 'Conversation queue was not found'
            )
        requested_target = task.app_conversation_id or task.request.conversation_id
        if requested_target is None or not enrolled(requested_target):
            return None
        target = requested_target
        owner = task.created_by_user_id
    else:
        if not enrolled(target):
            return None
        conversation = await conversations.get_app_conversation_info(target)
        if conversation is not None:
            owner = conversation.created_by_user_id
        else:
            tasks_for_target = await tasks.search_app_conversation_start_tasks(
                requested_conversation_id__eq=target, limit=1
            )
            owner = (
                tasks_for_target.items[0].created_by_user_id
                if tasks_for_target.items
                else None
            )
    if not owner or owner != await user_context.get_user_id():
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, 'Conversation queue was not found'
        )
    return target, owner


@router.post(
    '', response_model=PendingMessageResponse, status_code=status.HTTP_201_CREATED
)
async def queue_pending_message(
    conversation_id: str,
    request: Request,
    pending_service: PendingMessageService = pending_message_service_dependency,
    tasks: AppConversationStartTaskService = start_task_service_dependency,
    conversations: AppConversationInfoService = conversation_info_service_dependency,
    user_context: UserContext = user_context_dependency,
) -> PendingMessageResponse:
    """Queue a message for delivery when conversation becomes ready.

    This endpoint allows users to submit messages even when the conversation's
    WebSocket connection is not yet established. Messages are stored server-side
    and delivered automatically when the conversation transitions to READY status.

    Args:
        conversation_id: The conversation ID (can be task ID before conversation is ready)
        request: The FastAPI request containing message content

    Returns:
        PendingMessageResponse with the message ID and queue position

    Raises:
        HTTPException 400: If the request body is invalid
        HTTPException 429: If too many pending messages are queued (limit: 10)
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid request body',
        )

    raw_content = body.get('content')
    role = body.get('role', 'user')

    if not raw_content or not isinstance(raw_content, list):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='content must be a non-empty list',
        )

    # Validate and parse content into typed objects
    try:
        content = _content_type_adapter.validate_python(raw_content)
    except ValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Invalid content format: {e}',
        ) from e

    enrolled_target = await _enrolled_queue_target(
        conversation_id, tasks, conversations, user_context
    )
    ingress = None
    if enrolled_target is not None:
        target, owner = enrolled_target
        supplied = request.headers.get('Idempotency-Key')
        try:
            reference = UUID(supplied) if supplied is not None else uuid4()
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid Idempotency-Key'
            ) from exc
        conversation_id = str(target)
        ingress = TrajectoryIngress(target, owner, reference)
        evidence = ingress_message_evidence(
            {
                'role': role,
                'content': [item.model_dump(mode='json') for item in content],
                'run': True,
            },
            'queued',
        )
        if await ingress.read('requested') is not None:
            await ingress.write('requested', evidence)
            if await ingress.read('completed') is not None:
                return PendingMessageResponse(
                    id=str(reference), queued=False, position=0
                )
            pending = await pending_service.get_pending_messages(conversation_id)
            for position, row in enumerate(pending, start=1):
                if row.id == str(reference):
                    return PendingMessageResponse(
                        id=row.id, queued=True, position=position
                    )

    pending_count = await pending_service.count_pending_messages(conversation_id)
    if pending_count >= 10:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many pending messages. Maximum 10 messages per conversation.',
        )

    if ingress is not None:
        await ingress.write('requested', evidence)
        response = await pending_service.add_message(
            conversation_id=conversation_id,
            content=content,
            role=role,
            message_id=ingress.reference,
        )
    else:
        response = await pending_service.add_message(
            conversation_id=conversation_id, content=content, role=role
        )

    logger.info(
        f'Queued pending message {response.id} for conversation {conversation_id} '
        f'(position: {response.position})'
    )

    return response

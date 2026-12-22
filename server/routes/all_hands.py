"""All Hands Mode: org members follow up on a service account's conversation.

Every route answers 404 unless the conversation was started by an automation
run of a service account, in an org the caller is a member of. The org comes
from the conversation, not from the request, so a link opens whichever org the
caller has selected.

A member reads the conversation itself through the sharing endpoints. These
routes add what sharing does not: who else is viewing it, sending a follow-up,
and the audit log.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, StringConstraints

from openhands.app_server.user_auth import get_user_id, reject_service_account
from server.auth.authorization import (
    Permission,
    get_api_key_org_id_from_request,
    get_user_org_role,
    has_permission,
)
from server.services.all_hands_service import (
    MAX_QUEUED_MESSAGES,
    AllHandsConversation,
    AllHandsQueueFull,
    AllHandsUnavailable,
    dispatch,
    enqueue_message,
    get_access,
    get_sandbox,
    is_archived,
    list_audit_events,
    list_messages,
    load_conversation,
    record_opened,
    touch_presence,
    user_emails,
)
from storage.all_hands import MESSAGE_QUEUED, AllHandsMessage
from storage.role import Role

MAX_MESSAGE_CHARS = 50_000

all_hands_router = APIRouter(
    prefix='/api/all-hands/conversations', tags=['All Hands Mode']
)

BlockedReason = Literal['disabled', 'run_active', 'archived']

_BLOCKED = {
    'disabled': (
        status.HTTP_403_FORBIDDEN,
        'All Hands Mode is off for this conversation',
    ),
    'run_active': (
        status.HTTP_409_CONFLICT,
        'The automation run is still in progress',
    ),
    'archived': (
        status.HTTP_410_GONE,
        'The conversation is archived. Its sandbox is no longer available.',
    ),
}


class AllHandsViewer(BaseModel):
    user_id: UUID
    email: str | None = None


class AllHandsMessageResponse(BaseModel):
    """A follow-up a member sent.

    ``content`` is its text while it is queued. Once it started, the
    conversation holds it as the event ``event_id``.
    """

    id: UUID
    user_id: UUID
    email: str | None = None
    status: Literal['queued', 'started', 'failed']
    content: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    event_id: str | None = None


class AllHandsStateResponse(BaseModel):
    enabled: bool = Field(
        description='All Hands Mode is on for the instance, the org and the automation'
    )
    can_send: bool
    blocked_reason: BlockedReason | None = Field(
        default=None, description='Why the caller cannot send, when it cannot'
    )
    can_view_audit: bool
    viewers: list[AllHandsViewer]
    messages: list[AllHandsMessageResponse]


class AllHandsSendRequest(BaseModel):
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=MAX_MESSAGE_CHARS
        ),
    ]


class AllHandsAuditEvent(BaseModel):
    id: int
    type: Literal['opened', 'message_sent', 'message_started']
    user_id: UUID
    email: str | None = None
    message_id: UUID | None = None
    event_id: str | None = None
    created_at: datetime


class AllHandsAuditPage(BaseModel):
    items: list[AllHandsAuditEvent]
    next_page_id: str | None = None


async def _member_conversation(
    conversation_id: UUID, request: Request, user_id: str | None
) -> tuple[AllHandsConversation, Role, UUID]:
    """The conversation, the caller's role in its org and the caller, or 404."""
    if not user_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, 'User not authenticated')
    conversation = await load_conversation(conversation_id)
    role = (
        await get_user_org_role(user_id, conversation.org_id) if conversation else None
    )
    # A key bound to one org cannot act on a conversation of another.
    api_key_org_id = await get_api_key_org_id_from_request(request)
    if (
        conversation is None
        or role is None
        or not has_permission(role, Permission.VIEW_AUTOMATIONS)
        or (api_key_org_id is not None and api_key_org_id != conversation.org_id)
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Conversation not found')
    return conversation, role, UUID(user_id)


async def _blocked_reason(conversation: AllHandsConversation) -> BlockedReason | None:
    """Why a member cannot send to the conversation now, or None when it can.

    Raises ``AllHandsUnavailable`` when the mode could not be checked.
    """
    access = await get_access(conversation)
    if not access.enabled:
        return 'disabled'
    if access.run_active:
        return 'run_active'
    if is_archived(await get_sandbox(conversation)):
        return 'archived'
    return None


def _message_response(
    message: AllHandsMessage, emails: dict[UUID, str | None]
) -> AllHandsMessageResponse:
    return AllHandsMessageResponse(
        id=message.id,
        user_id=message.user_id,
        email=emails.get(message.user_id),
        status=message.status,  # type: ignore[arg-type]
        content=message.content,
        created_at=message.created_at,
        started_at=message.started_at,
        event_id=message.event_id,
    )


@all_hands_router.post(
    '/{conversation_id}/heartbeat', dependencies=[Depends(reject_service_account)]
)
async def heartbeat(
    conversation_id: UUID,
    request: Request,
    user_id: str | None = Depends(get_user_id),
) -> AllHandsStateResponse:
    """Say the caller has the conversation open, and get its All Hands state.

    A viewer calls it every few seconds while the conversation is open. The
    first call of a visit is recorded in the audit log as ``opened``, whether
    or not All Hands Mode is on.
    """
    conversation, role, caller_id = await _member_conversation(
        conversation_id, request, user_id
    )

    viewer_ids, arrived = await touch_presence(conversation_id, str(caller_id))
    if arrived:
        await record_opened(conversation, caller_id)

    messages = await list_messages(conversation_id)
    if any(message.status == MESSAGE_QUEUED for message in messages):
        # A queued follow-up still runs after the mode is turned off.
        await dispatch(conversation)
        messages = await list_messages(conversation_id)

    try:
        blocked_reason = await _blocked_reason(conversation)
    except AllHandsUnavailable:
        # Fail closed until the next heartbeat can check again.
        blocked_reason = 'disabled'
    viewers = [UUID(viewer_id) for viewer_id in viewer_ids]
    emails = await user_emails([*viewers, *(m.user_id for m in messages)])
    return AllHandsStateResponse(
        enabled=blocked_reason != 'disabled',
        can_send=blocked_reason is None,
        blocked_reason=blocked_reason,
        can_view_audit=has_permission(role, Permission.VIEW_ORG_CONVERSATIONS),
        viewers=[
            AllHandsViewer(user_id=viewer, email=emails.get(viewer))
            for viewer in viewers
        ],
        messages=[_message_response(message, emails) for message in messages],
    )


@all_hands_router.post(
    '/{conversation_id}/messages',
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
    responses={
        403: {'description': 'All Hands Mode is off for this conversation'},
        409: {'description': 'The automation run is still in progress'},
        410: {'description': 'The conversation is archived'},
        429: {'description': 'Too many follow-ups are already waiting'},
        503: {'description': 'All Hands Mode could not be checked'},
    },
)
async def send_message(
    conversation_id: UUID,
    body: AllHandsSendRequest,
    request: Request,
    user_id: str | None = Depends(get_user_id),
) -> AllHandsMessageResponse:
    """Send a follow-up message to the conversation.

    The message is queued and runs when the agent is free, after the messages
    queued before it. It runs with the conversation's agent profile and the
    service account's secrets, never the caller's. The answer says it is
    queued; the heartbeat reports when it started.
    """
    conversation, _, caller_id = await _member_conversation(
        conversation_id, request, user_id
    )
    try:
        blocked_reason = await _blocked_reason(conversation)
    except AllHandsUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'Could not check All Hands Mode for this conversation. Retry.',
        ) from exc
    if blocked_reason is not None:
        status_code, detail = _BLOCKED[blocked_reason]
        raise HTTPException(status_code, detail)

    try:
        message = await enqueue_message(conversation, caller_id, body.text)
    except AllHandsQueueFull as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f'{MAX_QUEUED_MESSAGES} follow-ups are already waiting on this '
            'conversation. Send this one again once one of them has started.',
        ) from exc
    await dispatch(conversation, wait=True)
    return _message_response(message, await user_emails([caller_id]))


@all_hands_router.get(
    '/{conversation_id}/audit', dependencies=[Depends(reject_service_account)]
)
async def get_audit_log(
    conversation_id: UUID,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    page_id: str | None = None,
    user_id: str | None = Depends(get_user_id),
) -> AllHandsAuditPage:
    """Who opened the conversation and who sent what to it, oldest first.

    **Access Control**: the caller needs VIEW_ORG_CONVERSATIONS (Admin or Owner
    role) in the conversation's org.
    """
    conversation, role, _ = await _member_conversation(
        conversation_id, request, user_id
    )
    if not has_permission(role, Permission.VIEW_ORG_CONVERSATIONS):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, 'Only admins and owners can read the audit log'
        )
    try:
        offset = max(int(page_id), 0) if page_id else 0
    except ValueError:
        offset = 0
    events = await list_audit_events(conversation.conversation_id, limit, offset)
    has_more = len(events) > limit
    return AllHandsAuditPage(
        items=[
            AllHandsAuditEvent(
                id=event.id,
                type=event.event_type,  # type: ignore[arg-type]
                user_id=event.user_id,
                email=event.user_email,
                message_id=event.message_id,
                event_id=event.event_id,
                created_at=event.created_at,
            )
            for event in events[:limit]
        ],
        next_page_id=str(offset + limit) if has_more else None,
    )

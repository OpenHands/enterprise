import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Select,
    SQLColumnExpression,
    and_,
    cast,
    distinct,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    ConversationTrigger,
)
from openhands.app_server.sandbox import workspace_archive
from openhands.app_server.sandbox.sandbox_store import REMOTE_BACKEND, StoredSandbox
from server import constants
from server.auth.terms_of_service import PRIVACY_POLICY, TERMS_OF_SERVICE
from server.workspace_capture.contract import destination
from storage.legal_document_acceptance import LegalDocumentAcceptance
from storage.org_member import OrgMember
from storage.role import Role
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import User

_logger = logging.getLogger(__name__)
_GRANTS_ENV = 'WORKSPACE_DELETE_CAPTURE_GRANTS'
_MAX_GRANT_WINDOW = timedelta(days=7)
_CONSENT_VERSION = '2026-12-10'
_WORKSPACE_ROOT = '/workspace/project'
_AUTOMATION_TAGS = (
    'automationid',
    'automationrunid',
    'automationtrigger',
    'automationname',
    'automation_id',
    'automation_run_id',
    'automation_trigger',
    'factoryid',
    'factoryrunid',
    'automationsetup',
    'automationdraftid',
    'automationeditid',
)
_NESTED_PATH = rf'\A{_WORKSPACE_ROOT}/[0-9a-f]{{32}}\Z'
_CONVERSATION_ID = re.compile(r'[0-9a-f]{32}')
_SANDBOX_ID = re.compile(r'[a-zA-Z0-9_-]{1,63}')
_EXPIRY = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])'
)


@dataclass(frozen=True)
class Grant:
    owner_id: UUID
    sandbox_id: str
    expires_at: datetime
    pause: bool = False


def enabled() -> bool:
    if (
        constants.DEPLOYMENT_MODE != 'cloud'
        or constants.HOST != 'staging.all-hands.dev'
    ):
        return False
    try:
        destination()
    except ValueError:
        return False
    return True


def _read_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for key, value in pairs:
        # Preserve duplicate keys for selection while invalidating their grants.
        values[key] = None if key in values else value
    return values


@lru_cache(maxsize=1)
def _parse_grants(raw: str) -> tuple[frozenset[UUID], dict[UUID, Grant]]:
    selected_ids: frozenset[UUID] = frozenset()
    try:
        values = json.loads(raw, object_pairs_hook=_read_object)
        if not isinstance(values, dict):
            raise ValueError
        selected_ids = frozenset(
            UUID(key)
            for key in values
            if _CONVERSATION_ID.fullmatch(key) and key != '0' * 32
        )
        if len(selected_ids) != len(values):
            raise ValueError
        grants: dict[UUID, Grant] = {}
        for conversation_id in selected_ids:
            value = values[conversation_id.hex]
            if not isinstance(value, dict) or set(value) - {'pause'} != {
                'owner_id',
                'sandbox_id',
                'expires_at',
            }:
                raise ValueError
            pause = value.get('pause', False)
            if not isinstance(pause, bool):
                raise ValueError
            owner, sandbox, expiry = (
                value['owner_id'],
                value['sandbox_id'],
                value['expires_at'],
            )
            if (
                not isinstance(owner, str)
                or not isinstance(sandbox, str)
                or not _SANDBOX_ID.fullmatch(sandbox)
                or not isinstance(expiry, str)
                or not _EXPIRY.fullmatch(expiry)
            ):
                raise ValueError
            owner_id = UUID(owner)
            if owner not in (str(owner_id), owner_id.hex) or not owner_id.int:
                raise ValueError
            grants[conversation_id] = Grant(
                owner_id, sandbox, datetime.fromisoformat(expiry).astimezone(UTC), pause
            )
        return selected_ids, grants
    except (ValueError, OverflowError, RecursionError):
        _logger.warning('Invalid workspace delete capture grants configuration')
        return selected_ids, {}


def _configured_grants() -> tuple[frozenset[UUID], dict[UUID, Grant]]:
    if not enabled():
        return frozenset(), {}
    return _parse_grants(os.getenv(_GRANTS_ENV, '{}'))


def selected(conversation_id: UUID | None) -> bool:
    selected_ids, _ = _configured_grants()
    return conversation_id is not None and conversation_id in selected_ids


def selected_sandbox(sandbox_id: str) -> bool:
    _, grants = _configured_grants()
    return any(grant.sandbox_id == sandbox_id for grant in grants.values())


def pause_grants() -> dict[UUID, Grant]:
    _, grants = _configured_grants()
    return {
        cid: grant for cid, grant in grants.items() if grant.pause and grant_for(cid)
    }


def grant_for(conversation_id: UUID) -> Grant | None:
    _, grants = _configured_grants()
    grant = grants.get(conversation_id)
    if (
        grant
        and timedelta(0) < grant.expires_at - datetime.now(UTC) <= _MAX_GRANT_WINDOW
    ):
        return grant
    return None


def _owned_conversation(
    conversation_id: UUID, grant: Grant, *, deleted: bool
) -> Select[tuple[str]]:
    conversation = StoredConversationMetadata
    owner = StoredConversationMetadataSaas
    now = datetime.now(UTC)
    deletion = (
        and_(
            conversation.deleted_at >= conversation.created_at,
            conversation.deleted_at <= now,
        )
        if deleted
        else conversation.deleted_at.is_(None)
    )
    return (
        select(conversation.conversation_id)
        .join(owner, owner.conversation_id == conversation.conversation_id)
        .join(User, User.id == owner.user_id)
        .join(
            OrgMember,
            and_(OrgMember.user_id == owner.user_id, OrgMember.org_id == owner.org_id),
        )
        .join(Role, Role.id == OrgMember.role_id)
        .where(
            conversation.conversation_id == str(conversation_id),
            conversation.conversation_version == 'V1',
            conversation.trigger == ConversationTrigger.GUI.value,
            ~cast(conversation.tags, JSONB).has_any(array(_AUTOMATION_TAGS)),
            conversation.sandbox_id == grant.sandbox_id,
            conversation.parent_conversation_id.is_(None),
            conversation.created_at <= now,
            func.isfinite(conversation.created_at),
            deletion,
            owner.user_id == grant.owner_id,
            owner.org_id == grant.owner_id,
            OrgMember.status == 'active',
            Role.name == constants.ROLE_OWNER,
            User.deletion_pending.is_(False),
        )
    )


def _has_consent(
    owner_id: UUID,
    before: SQLColumnExpression[datetime | None],
) -> ColumnElement[bool]:
    acceptance = LegalDocumentAcceptance
    return (
        select(acceptance.user_id)
        .where(
            acceptance.user_id == owner_id,
            acceptance.version == _CONSENT_VERSION,
            acceptance.document.in_((TERMS_OF_SERVICE, PRIVACY_POLICY)),
            acceptance.accepted_at <= func.timezone('UTC', before),
            func.isfinite(acceptance.accepted_at),
        )
        .group_by(acceptance.user_id)
        .having(func.count(distinct(acceptance.document)) == 2)
        .exists()
    )


async def eligible(
    session: AsyncSession,
    conversation_id: UUID,
    sandbox_id: str,
    grant: Grant,
    *,
    deleted: bool = False,
    paused_at: datetime | None = None,
) -> str | None:
    current = grant_for(conversation_id)
    if current is None or current != grant or sandbox_id != grant.sandbox_id:
        return None

    conversation = StoredConversationMetadata
    child = aliased(conversation)
    sibling = aliased(conversation)
    path = conversation.tags[ARCHIVE_WORKSPACE_PATH_TAG_KEY].as_string()
    sibling_path = sibling.tags[ARCHIVE_WORKSPACE_PATH_TAG_KEY].as_string()
    has_child = (
        select(child.conversation_id)
        .where(
            child.parent_conversation_id.in_(
                (str(conversation_id), conversation_id.hex)
            )
        )
        .exists()
    )
    sibling_conflicts = [
        path == _WORKSPACE_ROOT,
        sibling.conversation_version != 'V1',
        sibling_path.is_(None),
        sibling_path == path,
        ~sibling_path.regexp_match(_NESTED_PATH),
    ]
    if workspace_archive.archive_enabled():
        _, grants = _configured_grants()
        sibling_conflicts.append(
            sibling.conversation_id.not_in(
                str(sibling_id)
                for sibling_id, sibling_grant in grants.items()
                if sibling_grant.sandbox_id == sandbox_id
                and sibling_grant.owner_id == grant.owner_id
            )
        )
    has_conflict = (
        select(sibling.conversation_id)
        .where(
            sibling.sandbox_id == sandbox_id,
            sibling.conversation_id != str(conversation_id),
            or_(*sibling_conflicts),
        )
        .exists()
    )
    return await session.scalar(
        _owned_conversation(conversation_id, grant, deleted=deleted)
        .with_only_columns(path)
        .join_from(
            conversation, StoredSandbox, StoredSandbox.id == conversation.sandbox_id
        )
        .where(
            StoredSandbox.backend == REMOTE_BACKEND,
            StoredSandbox.created_by_user_id == str(grant.owner_id),
            StoredSandbox.credential_org_id == grant.owner_id,
            StoredSandbox.created_at <= conversation.created_at,
            conversation.created_at <= (paused_at or datetime.now(UTC)),
            func.isfinite(StoredSandbox.created_at),
            _has_consent(grant.owner_id, StoredSandbox.created_at),
            path.in_((_WORKSPACE_ROOT, f'{_WORKSPACE_ROOT}/{conversation_id.hex}')),
            ~has_child,
            ~has_conflict,
        )
    )


async def retained(
    session: AsyncSession,
    conversation_id: UUID,
    grant: Grant,
    *,
    sandbox_created_at: datetime,
    deleted: bool = True,
) -> bool:
    current = grant_for(conversation_id)
    if current is None or current != grant:
        return False
    cutoff = literal(sandbox_created_at, DateTime(timezone=True))
    return bool(
        await session.scalar(
            _owned_conversation(conversation_id, grant, deleted=deleted).where(
                StoredConversationMetadata.created_at >= cutoff,
                _has_consent(grant.owner_id, cutoff),
            )
        )
    )

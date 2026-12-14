"""The audit log recorder: who changed what, when and from where.

A route calls ``record_audit_event`` after the change it describes has been
committed. Each event is written twice: as one JSON line on stdout tagged
``log_type=audit`` for log shippers, and as an ``audit_event`` row for the
Audit log page.

A request that signs a user in has no session to read the actor from. The
routes that handle one record through ``record_member_joined``,
``record_invitation_accepted`` and ``record_default_org_change``, and record
the sign-in itself through ``record_auth_event`` and ``record_sign_in_refused``.
A sign-out is recorded through ``record_sign_out``.

Secret values never reach this module. ``changes`` carries the old and new
value only for the fields listed in ``_VALUE_FIELDS``; any other field is
recorded by name.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import Request

from openhands.app_server.user_auth import get_user_auth
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import get_user_org_role
from server.auth.saas_user_auth import SaasUserAuth
from server.constants import ROLE_MEMBER
from server.logger import setup_json_logger
from storage.audit_event_store import AuditEventStore
from storage.database import a_session_maker
from storage.org_store import OrgStore
from storage.role_store import RoleStore
from storage.user import User

if TYPE_CHECKING:
    from storage.org import Org
    from storage.org_invitation import OrgInvitation

CATEGORY_SECRET = 'secret'
TARGET_ORG_SECRET = 'org_secret'
CATEGORY_PROXY = 'proxy'
TARGET_PROXY_ALLOWLIST_ENTRY = 'proxy_allowlist_entry'
CATEGORY_MEMBER = 'member'
TARGET_ORG_MEMBER = 'org_member'
TARGET_ORG_INVITATION = 'org_invitation'
CATEGORY_ORGANIZATION = 'organization'
TARGET_ORG = 'org'
TARGET_ORG_GIT_CLAIM = 'org_git_claim'
CATEGORY_AUTH = 'auth'
TARGET_USER = 'user'

ORG_SECRET_CREATED = 'org.secret.created'
ORG_SECRET_UPDATED = 'org.secret.updated'
ORG_SECRET_VALUE_REPLACED = 'org.secret.value_replaced'
ORG_SECRET_DELETED = 'org.secret.deleted'

PROXY_ALLOWLIST_CREATED = 'instance.proxy_allowlist.created'
PROXY_ALLOWLIST_UPDATED = 'instance.proxy_allowlist.updated'
PROXY_ALLOWLIST_DELETED = 'instance.proxy_allowlist.deleted'

ORG_MEMBER_ROLE_CHANGED = 'org.member.role_changed'
ORG_MEMBER_REMOVED = 'org.member.removed'
ORG_MEMBER_INVITED = 'org.member.invited'
ORG_MEMBER_JOINED = 'org.member.joined'
ORG_INVITATION_REVOKED = 'org.invitation.revoked'
ORG_INVITATION_ACCEPTED = 'org.invitation.accepted'
USER_PROVISIONED = 'user.provisioned'

ORG_CREATED = 'org.created'
ORG_UPDATED = 'org.updated'
ORG_DELETED = 'org.deleted'
ORG_GIT_CLAIM_ADDED = 'org.git_claim.added'
ORG_GIT_CLAIM_REMOVED = 'org.git_claim.removed'

AUTH_LOGIN_SUCCEEDED = 'auth.login.succeeded'
AUTH_LOGIN_FAILED = 'auth.login.failed'
AUTH_LOGOUT = 'auth.logout'
AUTH_PASSWORD_SET = 'auth.password.set'

# Fields whose old and new values may be stored, per target type. A change to
# any other field is recorded by name only.
_VALUE_FIELDS: dict[str, frozenset[str]] = {
    TARGET_ORG_SECRET: frozenset({'name', 'value_version'}),
    TARGET_PROXY_ALLOWLIST_ENTRY: frozenset(
        {'purpose', 'scheme', 'host_pattern', 'port', 'path_prefix', 'enabled'}
    ),
    TARGET_ORG_MEMBER: frozenset({'role'}),
    TARGET_ORG_INVITATION: frozenset({'role'}),
    TARGET_ORG: frozenset({'name', 'contact_name', 'contact_email', 'owner'}),
}

_AUTH_METHODS = {AuthType.COOKIE: 'session', AuthType.BEARER: 'api_key'}

# The stdout stream has its own logger, fixed at INFO: a higher LOG_LEVEL for
# application logs must not silence the audit trail.
audit_logger = logging.getLogger('audit')
setup_json_logger(audit_logger, level='INFO')
audit_logger.propagate = False


def _sanitize_changes(
    target_type: str, changes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    value_fields = _VALUE_FIELDS.get(target_type, frozenset())
    return [
        {'field': change['field'], 'old': change.get('old'), 'new': change.get('new')}
        if change['field'] in value_fields
        else {'field': change['field']}
        for change in changes
    ]


async def record_audit_event(
    request: Request,
    *,
    user_id: str | None,
    org_id: UUID | None,
    action: str,
    category: str,
    target_type: str,
    target_id: str | None,
    target_name: str | None,
    changes: list[dict[str, Any]] | None = None,
    event_id: UUID | None = None,
    outcome: str = 'success',
    signing_in: User | None = None,
    org_name: str | None = None,
    actor_role: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record one change made by ``user_id`` in ``org_id``.

    ``org_id`` is ``None`` for an instance-wide change by a super admin who is
    acting in no organization.

    Never raises: a failed audit write must not fail the change it describes.
    Pass ``event_id`` when the same change can be reported twice (a retried
    request); the second report is then dropped.

    Pass ``signing_in`` when the request signs ``user_id`` in: it has no
    session yet, so the actor is taken from that user. Pass ``org_name`` and
    ``actor_role`` when ``org_id`` was just deleted: neither can be read any
    more.

    ``user_id`` is ``None`` when nobody is signed in: the event then has no
    actor. ``outcome`` is ``failure`` for an attempt that did not go through.
    ``metadata`` is stored with the event as given.
    """
    try:
        actor_type = 'user'
        actor_email: str | None = None
        auth_method = None
        metadata = dict(metadata or {})
        if user_id is None:
            actor_type = 'anonymous'
        elif signing_in:
            actor_email = signing_in.email
        else:
            user_auth = await get_user_auth(request)
            saas_auth = user_auth if isinstance(user_auth, SaasUserAuth) else None
            auth_type = user_auth.get_auth_type()
            actor_email = await user_auth.get_user_email()
            if saas_auth and saas_auth.is_service_account():
                actor_type = 'service_account'
            if auth_type:
                auth_method = _AUTH_METHODS.get(auth_type)
            if saas_auth and auth_type == AuthType.BEARER:
                metadata['api_key_id'] = saas_auth.api_key_id
                metadata['api_key_name'] = saas_auth.api_key_name
        role = await get_user_org_role(user_id, org_id) if user_id and org_id else None
        org = await OrgStore.get_org_by_id(org_id) if org_id else None
        event: dict[str, Any] = {
            'event_id': event_id or uuid4(),
            'occurred_at': datetime.now(UTC),
            'action': action,
            'category': category,
            'outcome': outcome,
            'org_id': org_id,
            'org_name': org.name if org else org_name,
            'actor_type': actor_type,
            'actor_user_id': UUID(user_id) if user_id else None,
            'actor_email': actor_email,
            'actor_role': role.name if role else actor_role,
            'auth_method': auth_method,
            'target_type': target_type,
            'target_id': target_id,
            'target_name': target_name,
            'changes': _sanitize_changes(target_type, changes or []),
            'metadata': metadata,
            'ip': request.client.host if request.client else None,
            'user_agent': request.headers.get('User-Agent'),
            'source': 'app',
        }
        # Stdout first: it is the record if the insert fails.
        audit_logger.info('audit_event', extra={'log_type': 'audit', **event})
        await AuditEventStore.insert(event)
    except Exception:
        logger.exception(
            'audit_event_write_failed',
            extra={'org_id': str(org_id) if org_id else None, 'user_id': user_id},
        )


async def record_member_joined(
    request: Request, user: User, org_id: UUID, role: str
) -> None:
    """Record that ``user`` became a member of ``org_id`` by signing in.

    No Admin made this request: the membership comes from a sign-up link, the
    default organization or an identity provider group.
    """
    await record_audit_event(
        request,
        user_id=str(user.id),
        org_id=org_id,
        action=ORG_MEMBER_JOINED,
        category=CATEGORY_MEMBER,
        target_type=TARGET_ORG_MEMBER,
        target_id=str(user.id),
        target_name=user.email or str(user.id),
        changes=[{'field': 'role', 'old': None, 'new': role}],
        signing_in=user,
    )


async def record_invitation_accepted(
    request: Request,
    user_id: str,
    invitation: OrgInvitation,
    signing_in: User | None = None,
) -> None:
    """Record that ``user_id`` accepted ``invitation`` and joined its org.

    Pass ``signing_in`` when the invitation is accepted while the user signs
    in. Never raises, like ``record_audit_event``.
    """
    try:
        role = await RoleStore.get_role_by_id(invitation.role_id)
    except Exception:
        logger.exception(
            'audit_event_write_failed',
            extra={'org_id': str(invitation.org_id), 'user_id': user_id},
        )
        return
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=invitation.org_id,
        action=ORG_INVITATION_ACCEPTED,
        category=CATEGORY_MEMBER,
        target_type=TARGET_ORG_INVITATION,
        target_id=str(invitation.id),
        target_name=invitation.email,
        changes=[{'field': 'role', 'old': None, 'new': role.name if role else None}],
        signing_in=signing_in,
    )


async def record_default_org_change(
    request: Request, user: User, org: Org, created: bool
) -> None:
    """Record what signing in changed for ``user`` in the default organization.

    ``created`` tells whether the user created the organization, as its owner,
    or was added to it as a member.
    """
    if not created:
        await record_member_joined(request, user, org.id, ROLE_MEMBER)
        return
    await record_audit_event(
        request,
        user_id=str(user.id),
        org_id=org.id,
        action=ORG_CREATED,
        category=CATEGORY_ORGANIZATION,
        target_type=TARGET_ORG,
        target_id=str(org.id),
        target_name=org.name,
        changes=[{'field': 'owner', 'old': None, 'new': user.email}],
        signing_in=user,
    )


async def record_auth_event(
    request: Request,
    action: str,
    user: User,
    *,
    signing_in: bool = False,
    provider: str | None = None,
) -> None:
    """Record ``action`` on ``user``'s own account: a sign-in, a sign-out or a
    new password.

    The user is both the actor and the target, and the event goes to the
    organization the user has selected. Pass ``signing_in`` when the request
    has no session for the user yet, and ``provider``, the identity provider's
    name, for a sign-in.
    """
    await record_audit_event(
        request,
        user_id=str(user.id),
        org_id=user.current_org_id,
        action=action,
        category=CATEGORY_AUTH,
        target_type=TARGET_USER,
        target_id=str(user.id),
        target_name=user.email or str(user.id),
        signing_in=user if signing_in else None,
        metadata={'identity_provider': provider} if provider else None,
    )


async def _find_user(user_id: str) -> User | None:
    """The row of ``user_id``, or ``None`` when there is none or it cannot be read.

    Reads only, where ``UserStore.get_user_by_id`` would migrate a user who has
    no row yet. Never raises, like ``record_audit_event``.
    """
    try:
        async with a_session_maker() as session:
            return await session.get(User, UUID(user_id))
    except Exception:
        logger.exception(
            'audit_event_write_failed', extra={'org_id': None, 'user_id': user_id}
        )
        return None


async def record_sign_out(request: Request, user_id: str) -> None:
    """Record that ``user_id`` ended their browser session."""
    user = await _find_user(user_id)
    if user:
        await record_auth_event(request, AUTH_LOGOUT, user)


async def record_sign_in_refused(
    request: Request,
    provider: str,
    reason: str,
    *,
    user: User | None = None,
    user_id: str | None = None,
    email: str | None = None,
) -> None:
    """Record a sign-in through ``provider`` that was refused for ``reason``.

    Nobody is signed in, so the event has no actor. Its target is the attempted
    account: ``user``, or the account of ``user_id``, when there is one, else
    the ``email`` that was tried. The event goes to the organization that
    account has selected, or to none.
    """
    if user is None and user_id:
        user = await _find_user(user_id)
    await record_audit_event(
        request,
        user_id=None,
        org_id=user.current_org_id if user else None,
        action=AUTH_LOGIN_FAILED,
        category=CATEGORY_AUTH,
        target_type=TARGET_USER,
        target_id=str(user.id) if user else None,
        target_name=(user.email if user else None) or email,
        outcome='failure',
        metadata={'identity_provider': provider, 'reason': reason},
    )

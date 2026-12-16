"""The audit log recorder: who changed what, when and from where.

A route calls ``record_audit_event`` after the change it describes has been
committed, and lists ``audit_attempt`` in its dependencies to record an attempt
that was refused or failed. Each event is written twice: as one JSON line on
stdout tagged ``log_type=audit`` for log shippers, and as an ``audit_event``
row for the Audit log page.

Secret values never reach this module. ``changes`` carries the old and new
value only for the fields listed in ``_VALUE_FIELDS``; any other field is
recorded by name. An attempt is recorded from the route path alone, never from
the request body.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import Depends, Request

from openhands.app_server.user_auth import get_user_auth, get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.access_levels import FULL_ACCESS
from server.auth.authorization import get_user_org_role
from server.auth.saas_user_auth import SaasUserAuth
from server.logger import request_id_var, setup_json_logger
from storage.audit_event_store import AuditEventStore
from storage.org_store import OrgStore

CATEGORY_SECRET = 'secret'
TARGET_ORG_SECRET = 'org_secret'
CATEGORY_PROXY = 'proxy'
TARGET_PROXY_ALLOWLIST_ENTRY = 'proxy_allowlist_entry'
CATEGORY_INSTANCE = 'instance'
TARGET_INSTANCE_SETTING = 'instance_setting'
CATEGORY_API_KEY = 'api_key'
TARGET_API_KEY = 'api_key'
TARGET_LLM_KEY = 'llm_key'
CATEGORY_SERVICE_ACCOUNT = 'service_account'
TARGET_SERVICE_ACCOUNT = 'service_account'

ORG_SECRET_CREATED = 'org.secret.created'
ORG_SECRET_UPDATED = 'org.secret.updated'
ORG_SECRET_VALUE_REPLACED = 'org.secret.value_replaced'
ORG_SECRET_DELETED = 'org.secret.deleted'

PROXY_ALLOWLIST_CREATED = 'instance.proxy_allowlist.created'
PROXY_ALLOWLIST_UPDATED = 'instance.proxy_allowlist.updated'
PROXY_ALLOWLIST_DELETED = 'instance.proxy_allowlist.deleted'

AUDIT_LOG_RETENTION_UPDATED = 'instance.audit_log_retention.updated'

API_KEY_CREATED = 'api_key.created'
API_KEY_DELETED = 'api_key.deleted'
LLM_KEY_ROTATED = 'llm_key.rotated'

SERVICE_ACCOUNT_CREATED = 'service_account.created'
SERVICE_ACCOUNT_RENAMED = 'service_account.renamed'
SERVICE_ACCOUNT_DISABLED = 'service_account.disabled'
SERVICE_ACCOUNT_ENABLED = 'service_account.enabled'
SERVICE_ACCOUNT_DELETED = 'service_account.deleted'
SERVICE_ACCOUNT_SECRET_SET = 'service_account.secret.set'
SERVICE_ACCOUNT_SECRET_DELETED = 'service_account.secret.deleted'
SERVICE_ACCOUNT_GIT_CONNECTION_SET = 'service_account.git_connection.set'
SERVICE_ACCOUNT_GIT_CONNECTION_DELETED = 'service_account.git_connection.deleted'

# Fields whose old and new values may be stored, per target type. A change to
# any other field is recorded by name only.
_VALUE_FIELDS: dict[str, frozenset[str]] = {
    TARGET_ORG_SECRET: frozenset({'name', 'value_version', 'delivery', 'proxy_hosts'}),
    TARGET_PROXY_ALLOWLIST_ENTRY: frozenset(
        {'purpose', 'scheme', 'host_pattern', 'port', 'path_prefix', 'enabled'}
    ),
    TARGET_INSTANCE_SETTING: frozenset({'audit_log_retention_days'}),
    TARGET_API_KEY: frozenset({'token_role', 'expires_at'}),
    TARGET_SERVICE_ACCOUNT: frozenset(
        {'name', 'provider', 'host', 'github_app_id', 'github_installation_id'}
    ),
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
    user_id: str,
    org_id: UUID | None,
    action: str,
    category: str,
    target_type: str,
    target_id: str | None,
    target_name: str | None,
    changes: list[dict[str, Any]] | None = None,
    event_id: UUID | None = None,
    outcome: str = 'success',
) -> None:
    """Record one change made by ``user_id`` in ``org_id``.

    ``org_id`` is ``None`` for an instance-wide change by a super admin who is
    acting in no organization. ``outcome`` is ``denied`` or ``failure`` for an
    attempt that changed nothing (see ``audit_attempt``).

    Never raises: a failed audit write must not fail the change it describes.
    Pass ``event_id`` when the same change can be reported twice (a retried
    request); the second report is then dropped.
    """
    try:
        user_auth = await get_user_auth(request)
        saas_auth = user_auth if isinstance(user_auth, SaasUserAuth) else None
        auth_type = user_auth.get_auth_type()
        role = await get_user_org_role(user_id, org_id) if org_id else None
        org = await OrgStore.get_org_by_id(org_id) if org_id else None
        metadata: dict[str, Any] = {}
        if saas_auth and auth_type == AuthType.BEARER:
            metadata = {
                'api_key_id': saas_auth.api_key_id,
                'api_key_name': saas_auth.api_key_name,
            }
        event: dict[str, Any] = {
            'event_id': event_id or uuid4(),
            'occurred_at': datetime.now(UTC),
            'action': action,
            'category': category,
            'outcome': outcome,
            'org_id': org_id,
            'org_name': org.name if org else None,
            'actor_type': (
                'service_account'
                if saas_auth and saas_auth.is_service_account()
                else 'user'
            ),
            'actor_user_id': UUID(user_id),
            'actor_email': await user_auth.get_user_email(),
            'actor_role': role.name if role else None,
            'auth_method': _AUTH_METHODS.get(auth_type) if auth_type else None,
            'target_type': target_type,
            'target_id': target_id,
            'target_name': target_name,
            'changes': _sanitize_changes(target_type, changes or []),
            'metadata': metadata,
            'ip': request.client.host if request.client else None,
            'user_agent': request.headers.get('User-Agent'),
            'request_id': request_id_var.get(),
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


def audit_attempt(
    action: str, category: str, target_type: str, target_param: str | None = None
) -> Callable[..., AsyncIterator[None]]:
    """Route dependency: record an attempt at ``action`` that did not go through.

    The outcome is ``denied`` when the request is refused with 403 and
    ``failure`` for any other error. List it in the route's ``dependencies``:
    those are resolved before the permission check, so a refusal by that check
    is seen here. The route needs ``{org_id}`` in its path.

    The target is named by the path parameter ``target_param`` only. Nothing is
    read from the request body, so a secret value cannot reach the event. A
    caller who is not signed in is not an actor: that attempt is not recorded.
    """

    async def dependency(
        request: Request,
        org_id: UUID,
        user_id: str | None = Depends(get_user_id),
    ) -> AsyncIterator[None]:
        try:
            yield
        except Exception as exc:
            if user_id:
                target = request.path_params.get(target_param) if target_param else None
                await record_audit_event(
                    request,
                    user_id=user_id,
                    org_id=org_id,
                    action=action,
                    category=category,
                    target_type=target_type,
                    target_id=target,
                    target_name=target,
                    outcome='denied'
                    if getattr(exc, 'status_code', None) == 403
                    else 'failure',
                )
            raise

    return dependency


async def record_api_key_created(
    request: Request,
    *,
    user_id: str,
    org_id: UUID | None,
    key_id: int,
    name: str | None,
    token_role: str | None,
    expires_at: datetime | None,
) -> None:
    """Record that ``user_id`` created an API key, in the log of ``org_id``.

    The key is identified by its id and name; its value is never passed here.
    """
    changes: list[dict[str, Any]] = [
        {'field': 'token_role', 'old': None, 'new': token_role or FULL_ACCESS}
    ]
    if expires_at:
        changes.append(
            {'field': 'expires_at', 'old': None, 'new': expires_at.isoformat()}
        )
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=API_KEY_CREATED,
        category=CATEGORY_API_KEY,
        target_type=TARGET_API_KEY,
        target_id=str(key_id),
        target_name=name or str(key_id),
        changes=changes,
    )

"""The audit log recorder: who changed what, when and from where.

A route calls ``record_audit_event`` after the change it describes has been
committed, and lists ``audit_attempt`` in its dependencies to record an attempt
that was refused or failed. Each event is written twice: as one JSON line on
stdout tagged ``log_type=audit`` for log shippers, and as an ``audit_event``
row for the Audit log page.

A request that signs a user in has no session to read the actor from. The
routes that handle one record through ``record_member_joined``,
``record_invitation_accepted`` and ``record_default_org_change``, and record
the sign-in itself through ``record_auth_event`` and ``record_sign_in_refused``.
A sign-out is recorded through ``record_sign_out``.

The integration routes record through ``record_workspace_saved``,
``record_workspace_unlinked`` and ``record_webhook_event``.

Another service reports a change it made through
``POST /api/service/audit-events``, which records it with
``record_service_audit_event``. The ``source`` of that event names the service.

A sign-in that Keycloak itself refuses never reaches a route. It is read from
Keycloak's saved events (``server/services/keycloak_sign_in_events.py``) and
recorded through ``record_keycloak_sign_in_failure``. The ``source`` of that
event is ``keycloak``.

No secret value is written to an event. ``changes`` carries the old and new
value only for the fields listed in ``_VALUE_FIELDS``; any other field is
recorded by name. An attempt is recorded from the route path alone, never from
the request body.

An event names an organization secret by the name it had then.
``org_secret_history`` and ``org_secret_summaries`` follow a secret through its
renames when its events are read back.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import Depends, Request

from openhands.app_server.user_auth import get_user_auth, get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.access_levels import FULL_ACCESS
from server.auth.authorization import get_user_org_role, is_instance_super_admin
from server.constants import ROLE_MEMBER
from server.logger import request_id_var, setup_json_logger
from storage.audit_event_store import AuditEventStore, TargetHistory
from storage.database import a_session_maker
from storage.org_store import OrgStore
from storage.role_store import RoleStore
from storage.user import ACCOUNT_TYPE_SERVICE, User

if TYPE_CHECKING:
    from storage.audit_event import AuditEvent
    from storage.jira_dc_workspace import JiraDcWorkspace
    from storage.jira_workspace import JiraWorkspace
    from storage.org import Org
    from storage.org_invitation import OrgInvitation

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
CATEGORY_MEMBER = 'member'
TARGET_ORG_MEMBER = 'org_member'
TARGET_ORG_INVITATION = 'org_invitation'
CATEGORY_ORGANIZATION = 'organization'
TARGET_ORG = 'org'
TARGET_ORG_GIT_CLAIM = 'org_git_claim'
TARGET_LLM_GATEWAY = 'llm_gateway'
TARGET_LLM_GATEWAY_MEMBER_KEY = 'llm_gateway_member_key'
CATEGORY_BUDGET = 'budget'
TARGET_ORG_BUDGET = 'org_budget'
TARGET_ORG_BUDGET_OVERRIDE = 'org_budget_override'
CATEGORY_AUTH = 'auth'
TARGET_USER = 'user'
CATEGORY_USER = 'user'
TARGET_SIGNUP_LINK = 'signup_link'
CATEGORY_AUTH_PROVIDER = 'auth_provider'
TARGET_AUTH_PROVIDER = 'auth_provider'
TARGET_AUTH_PROVIDER_USER_LINK = 'auth_provider_user_link'
TARGET_LICENSE = 'license'
CATEGORY_FEATURE_FLAG = 'feature_flag'
TARGET_FEATURE_FLAG = 'feature_flag'
CATEGORY_SANDBOX_SPEC = 'sandbox_spec'
TARGET_SANDBOX_SPEC = 'sandbox_spec'
CATEGORY_MODEL = 'model'
TARGET_MODEL = 'model'
CATEGORY_INTEGRATION = 'integration'
TARGET_JIRA_WORKSPACE = 'jira_workspace'
TARGET_JIRA_DC_WORKSPACE = 'jira_dc_workspace'
TARGET_INTEGRATION_WEBHOOK = 'integration_webhook'
CATEGORY_AUDIT_LOG = 'audit_log'
TARGET_AUDIT_LOG = 'audit_log'
CATEGORY_CYBER = 'cyber'
TARGET_CYBER_DOMAIN = 'cyber_domain'
TARGET_CYBER_RUN = 'cyber_run'
TARGET_CYBER_FINDING = 'cyber_finding'

ORG_SECRET_CREATED = 'org.secret.created'
ORG_SECRET_UPDATED = 'org.secret.updated'
ORG_SECRET_VALUE_REPLACED = 'org.secret.value_replaced'
ORG_SECRET_DELETED = 'org.secret.deleted'

PROXY_ALLOWLIST_CREATED = 'instance.proxy_allowlist.created'
PROXY_ALLOWLIST_UPDATED = 'instance.proxy_allowlist.updated'
PROXY_ALLOWLIST_DELETED = 'instance.proxy_allowlist.deleted'

CYBER_DOMAIN_ADDED = 'cyber.domain.added'
CYBER_DOMAIN_CHECKED = 'cyber.domain.checked'
CYBER_DOMAIN_REMOVED = 'cyber.domain.removed'
CYBER_AUTHORIZATION_CONFIRMED = 'cyber.authorization.confirmed'
CYBER_RUN_STARTED = 'cyber.run.started'
CYBER_RUN_REFUSED = 'cyber.run.refused'
CYBER_RUN_STOPPED = 'cyber.run.stopped'
CYBER_RUN_ENDED = 'cyber.run.ended'
CYBER_FINDINGS_VIEWED = 'cyber.findings.viewed'
CYBER_FINDINGS_EXPORTED = 'cyber.findings.exported'
CYBER_FINDING_STATUS_CHANGED = 'cyber.finding.status_changed'
CYBER_FIX_STARTED = 'cyber.fix.started'

AUDIT_LOG_RETENTION_UPDATED = 'instance.audit_log_retention.updated'
AUDIT_LOG_EXPORTED = 'audit_log.exported'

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
ORG_LLM_GATEWAY_UPDATED = 'org.llm_gateway.updated'
ORG_LLM_GATEWAY_MEMBER_KEY_SET = 'org.llm_gateway.member_key.set'

ORG_BUDGET_UPDATED = 'org.budget.updated'
ORG_BUDGET_OVERRIDE_SET = 'org.budget.override.set'
ORG_BUDGET_OVERRIDE_REMOVED = 'org.budget.override.removed'

AUTH_LOGIN_SUCCEEDED = 'auth.login.succeeded'
AUTH_LOGIN_FAILED = 'auth.login.failed'
AUTH_LOGOUT = 'auth.logout'
AUTH_PASSWORD_SET = 'auth.password.set'

USER_CREATED = 'user.created'
USER_UPDATED = 'user.updated'
USER_ENABLED = 'user.enabled'
USER_DISABLED = 'user.disabled'
USER_DELETED = 'user.deleted'
USER_SIGNUP_LINK_CREATED = 'user.signup_link.created'

SUPER_ADMIN_GRANTED = 'instance.super_admin.granted'
SUPER_ADMIN_REVOKED = 'instance.super_admin.revoked'

ORG_STATUS_CHANGED = 'org.status_changed'
ORG_MEMBER_ADDED = 'org.member.added'
ORG_MEMBER_STATUS_CHANGED = 'org.member.status_changed'

AUTH_PROVIDER_CREATED = 'instance.auth_provider.created'
AUTH_PROVIDER_UPDATED = 'instance.auth_provider.updated'
AUTH_PROVIDER_DELETED = 'instance.auth_provider.deleted'
AUTH_PROVIDER_USER_LINK_UPDATED = 'instance.auth_provider.user_link.updated'

LICENSE_SAVED = 'instance.license.saved'
INSTANCE_SETTINGS_UPDATED = 'instance.settings.updated'

FEATURE_FLAG_CREATED = 'instance.feature_flag.created'
FEATURE_FLAG_UPDATED = 'instance.feature_flag.updated'
FEATURE_FLAG_DELETED = 'instance.feature_flag.deleted'
FEATURE_FLAG_RULE_ADDED = 'instance.feature_flag.rule.added'
FEATURE_FLAG_RULE_REMOVED = 'instance.feature_flag.rule.removed'

SANDBOX_SPEC_CREATED = 'instance.sandbox_spec.created'
SANDBOX_SPEC_UPDATED = 'instance.sandbox_spec.updated'
SANDBOX_SPEC_DELETED = 'instance.sandbox_spec.deleted'
SANDBOX_SPEC_ACCESS_UPDATED = 'instance.sandbox_spec.access.updated'

MODEL_CREATED = 'instance.model.created'
MODEL_UPDATED = 'instance.model.updated'
MODEL_DELETED = 'instance.model.deleted'

INTEGRATION_WORKSPACE_LINKED = 'integration.workspace.linked'
INTEGRATION_WORKSPACE_UPDATED = 'integration.workspace.updated'
INTEGRATION_WORKSPACE_UNLINKED = 'integration.workspace.unlinked'
INTEGRATION_WEBHOOK_INSTALLED = 'integration.webhook.installed'
INTEGRATION_WEBHOOK_UPDATED = 'integration.webhook.updated'
INTEGRATION_WEBHOOK_REMOVED = 'integration.webhook.removed'

# Fields whose old and new values may be stored, per target type. A change to
# any other field is recorded by name only.
_VALUE_FIELDS: dict[str, frozenset[str]] = {
    TARGET_ORG_SECRET: frozenset({'name', 'value_version', 'delivery', 'proxy_hosts'}),
    TARGET_PROXY_ALLOWLIST_ENTRY: frozenset(
        {'purpose', 'scheme', 'host_pattern', 'port', 'path_prefix', 'enabled'}
    ),
    TARGET_INSTANCE_SETTING: frozenset(
        {
            'audit_log_retention_days',
            'company_name',
            'max_run_duration',
            'default_run_duration',
            'concurrent_sandboxes',
            'daily_sandbox_quota',
            'allow_public_skills',
            'resolver_label',
        }
    ),
    TARGET_API_KEY: frozenset({'token_role', 'expires_at'}),
    TARGET_SERVICE_ACCOUNT: frozenset(
        {'name', 'provider', 'host', 'github_app_id', 'github_installation_id'}
    ),
    TARGET_ORG_MEMBER: frozenset({'role', 'status'}),
    TARGET_ORG_INVITATION: frozenset({'role'}),
    # The gateway config has no secret fields; member keys are never in an event.
    TARGET_LLM_GATEWAY: frozenset(
        {
            'base_url',
            'enabled',
            'models',
            'protocol',
            'credential_header',
            'capabilities',
            'default_alias',
        }
    ),
    TARGET_LLM_GATEWAY_MEMBER_KEY: frozenset(
        {'credential_version', 'allowed_models', 'enabled'}
    ),
    TARGET_ORG: frozenset(
        {
            'name',
            'contact_name',
            'contact_email',
            'owner',
            'status',
            'agent_settings.llm.model',
            'conversation_settings.confirmation_mode',
            'conversation_settings.security_analyzer',
            'require_verification_confirmation',
            'default_sandbox_spec_name',
            'allowed_sandbox_spec_names',
            'enable_proactive_conversation_starters',
            'enable_conversation_usage_detail',
            'enable_shared_conversation_discovery',
            'max_budget_per_task',
            'conversation_expiration',
            'daily_sandbox_limit',
        }
    ),
    TARGET_ORG_BUDGET: frozenset(
        {
            'enabled',
            'monthly_limit',
            'reset_day',
            'default_user_monthly_limit',
            'slack_channel',
            'slack_team_id',
        }
    ),
    TARGET_ORG_BUDGET_OVERRIDE: frozenset({'monthly_limit', 'is_disabled'}),
    TARGET_SIGNUP_LINK: frozenset({'role', 'expires_at'}),
    # A provider's secrets, certificates, icon and mappings are not listed.
    TARGET_AUTH_PROVIDER: frozenset(
        {
            'title',
            'kind',
            'is_idp',
            'color',
            'enabled',
            'allow_registration',
            'allow_match_by_email',
            'details.provider_type',
            'details.client_id',
            'details.authorization_url',
            'details.token_url',
            'details.userinfo_url',
            'details.scopes',
            'details.permitted_drift_seconds',
            'details.legacy_keycloak_git_provider_id',
            'details.named_secret',
            'details.permitted_email_patterns',
            'details.metadata_url',
            'details.idp_entity_id',
            'details.sso_url',
            'details.sso_binding',
            'details.slo_url',
            'details.name_id_format',
        }
    ),
    TARGET_AUTH_PROVIDER_USER_LINK: frozenset({'user_id'}),
    TARGET_LICENSE: frozenset({'kind'}),
    TARGET_FEATURE_FLAG: frozenset(
        {
            'description',
            'enabled',
            'effect',
            'user_id',
            'org_id',
            'email_pattern',
            'percentage',
            'priority',
        }
    ),
    TARGET_USER: frozenset({'daily_sandbox_limit'}),
    # A spec's environment, command and args may hold a token: not listed.
    TARGET_SANDBOX_SPEC: frozenset(
        {
            'image',
            'working_dir',
            'resources.requests.cpu',
            'resources.requests.memory',
            'resources.requests.ephemeral_storage',
            'resources.limits.cpu',
            'resources.limits.memory',
            'resources.limits.ephemeral_storage',
            'idle_seconds',
            'persistent_storage_size',
            'count',
            'run_as_user',
            'run_as_group',
            'fs_group',
            'fuse_s3_mount',
            'image_pull_secrets',
            'egress_group',
            'is_private',
            'org_ids',
        }
    ),
    TARGET_MODEL: frozenset({'is_enabled', 'is_verified', 'is_free', 'is_default'}),
    TARGET_JIRA_WORKSPACE: frozenset({'status', 'svc_acc_email'}),
    TARGET_JIRA_DC_WORKSPACE: frozenset({'status', 'svc_acc_email', 'webhook'}),
}

_AUTH_METHODS = {AuthType.COOKIE: 'session', AuthType.BEARER: 'api_key'}

# ``actor_role`` of a Super Admin who has no role in the event's organization.
ACTOR_ROLE_SUPER_ADMIN = 'superadmin'

# ``source`` of an event read from Keycloak's saved events.
SOURCE_KEYCLOAK = 'keycloak'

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
        # A change that only names its field, as when the value from before
        # the change could not be read, stays that way.
        if change['field'] in value_fields and change.keys() & {'old', 'new'}
        else {'field': change['field']}
        for change in changes
    ]


def field_changes(
    target_type: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """The fields that differ between two versions of a target, for its event.

    ``old`` is ``None`` for a target that was created, ``new`` for one that was
    deleted. A field listed in ``_VALUE_FIELDS`` carries its old and new value.
    Any other field is listed by name only: its values are compared here and
    dropped, so a credential can be passed as it is stored.
    """
    old, new = old or {}, new or {}
    value_fields = _VALUE_FIELDS.get(target_type, frozenset())
    return [
        {'field': field, 'old': old.get(field), 'new': new.get(field)}
        if field in value_fields
        else {'field': field}
        for field in sorted(old.keys() | new.keys())
        if old.get(field) != new.get(field)
    ]


async def audit_snapshot[T](read: Awaitable[T]) -> T | None:
    """Read a value an audit event needs, such as one from before the change.

    Runs only for the audit log, so it must not fail the request.
    """
    try:
        return await read
    except Exception:
        logger.exception('audit_snapshot_failed')
        return None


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
    acting in no organization. ``outcome`` is ``denied`` or ``failure`` for an
    attempt that changed nothing (see ``audit_attempt``).

    Never raises: a failed audit write must not fail the change it describes.
    Pass ``event_id`` when the same change can be reported twice (a retried
    request); the second report is then dropped.

    Pass ``signing_in`` when the request signs ``user_id`` in: it has no
    session yet, so the actor is taken from that user. Pass ``org_name`` and
    ``actor_role`` when ``org_id`` was just deleted: neither can be read any
    more.

    ``user_id`` is ``None`` when nobody is signed in: the event then has no
    actor. ``metadata`` is stored with the event as given.

    The actor's role is the one they have in ``org_id``. A Super Admin with no
    role there, or acting in no organization, is recorded as ``superadmin``.
    """
    # Importing saas_user_auth loads the app config, which imports this module.
    from server.auth.saas_user_auth import SaasUserAuth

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
        if role:
            actor_role = role.name
        elif user_id and not actor_role and await is_instance_super_admin(user_id):
            actor_role = ACTOR_ROLE_SUPER_ADMIN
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
            'actor_role': actor_role,
            'auth_method': auth_method,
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


async def record_service_audit_event(
    *,
    source: str,
    event_id: UUID,
    occurred_at: datetime,
    org_id: UUID,
    action: str,
    category: str,
    actor_user_id: UUID | None,
    actor_type: str | None,
    target_type: str,
    target_id: str,
    target_name: str | None,
    changes: list[dict[str, Any]],
) -> None:
    """Record a change in ``org_id`` that the service ``source`` made and reported.

    The actor is ``actor_user_id``: the email address, the role in ``org_id``
    and whether it is a service account are read here. A change that no user
    made has ``actor_type`` instead, and no actor. The event has no IP address
    and no browser: the request comes from the service, not from the actor.

    Unlike ``record_audit_event`` this raises when the event cannot be
    written, so the service keeps the event and sends it again. An
    ``event_id`` that is already recorded is ignored.
    """
    actor_email: str | None = None
    actor_role: str | None = None
    if actor_user_id:
        actor_type = 'user'
        async with a_session_maker() as session:
            user = await session.get(User, actor_user_id)
        # A user who was deleted since the change has no row to read.
        if user:
            if user.account_type == ACCOUNT_TYPE_SERVICE:
                actor_type = 'service_account'
            actor_email = user.email
            role = await get_user_org_role(str(actor_user_id), org_id)
            if role:
                actor_role = role.name
            elif await is_instance_super_admin(str(actor_user_id)):
                actor_role = ACTOR_ROLE_SUPER_ADMIN
    org = await OrgStore.get_org_by_id(org_id)
    event: dict[str, Any] = {
        'event_id': event_id,
        'occurred_at': occurred_at,
        'action': action,
        'category': category,
        'outcome': 'success',
        'org_id': org_id,
        'org_name': org.name if org else None,
        'actor_type': actor_type,
        'actor_user_id': actor_user_id,
        'actor_email': actor_email,
        'actor_role': actor_role,
        'auth_method': None,
        'target_type': target_type,
        'target_id': target_id,
        'target_name': target_name,
        'changes': _sanitize_changes(target_type, changes),
        'metadata': {},
        'ip': None,
        'user_agent': None,
        'request_id': request_id_var.get(),
        'source': source,
    }
    audit_logger.info('audit_event', extra={'log_type': 'audit', **event})
    await AuditEventStore.insert(event)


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


async def _record_workspace_event(
    request: Request,
    user_id: str,
    action: str,
    target_type: str,
    workspace: JiraWorkspace | JiraDcWorkspace,
    changes: list[dict[str, Any]],
    signing_in: User | None = None,
) -> None:
    """Record ``action`` on a Jira workspace, in the log of the workspace's org."""
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=workspace.org_id,
        action=action,
        category=CATEGORY_INTEGRATION,
        target_type=target_type,
        target_id=str(workspace.id),
        target_name=workspace.name,
        changes=changes,
        signing_in=signing_in,
    )


async def record_workspace_saved(
    request: Request,
    *,
    user_id: str,
    target_type: str,
    old: JiraWorkspace | JiraDcWorkspace | None,
    new: JiraWorkspace | JiraDcWorkspace,
    replaced: Sequence[str] = (),
    webhook_installed: bool = False,
    no_session: bool = False,
) -> None:
    """Record that ``user_id`` linked the Jira workspace ``new``, or changed it
    from ``old``.

    ``old`` is ``None`` for a workspace that was just created. ``replaced``
    names the credentials of an existing workspace that a new value was saved
    for; the values are not passed. ``webhook_installed`` tells that the save
    also registered the webhook in Jira. A save that changed none of these
    records nothing.

    Pass ``no_session`` from an OAuth callback: the browser can arrive there
    without its session cookie, so the actor is read from the user's row.
    Never raises, like ``record_audit_event``.
    """
    changes: list[dict[str, Any]] = [
        {'field': field, 'old': getattr(old, field, None), 'new': getattr(new, field)}
        for field in ('status', 'svc_acc_email')
        if getattr(old, field, None) != getattr(new, field)
    ]
    if old:
        changes += [{'field': name} for name in replaced]
    if webhook_installed:
        changes.append({'field': 'webhook', 'old': None, 'new': 'installed'})
    if old and not changes:
        return
    await _record_workspace_event(
        request,
        user_id,
        INTEGRATION_WORKSPACE_UPDATED if old else INTEGRATION_WORKSPACE_LINKED,
        target_type,
        new,
        changes,
        await _find_user(user_id) if no_session else None,
    )


async def record_workspace_unlinked(
    request: Request,
    *,
    user_id: str,
    target_type: str,
    workspace: JiraWorkspace | JiraDcWorkspace,
    webhook_removed: bool = False,
) -> None:
    """Record that ``user_id`` unlinked a Jira workspace for everyone.

    ``webhook_removed`` tells that the webhook was also deleted in Jira.
    """
    await _record_workspace_event(
        request,
        user_id,
        INTEGRATION_WORKSPACE_UNLINKED,
        target_type,
        workspace,
        [{'field': 'webhook', 'old': None, 'new': 'removed'}]
        if webhook_removed
        else [],
    )


async def record_webhook_event(
    request: Request,
    *,
    user_id: str,
    action: str,
    provider: str,
    resource: str,
    changes: list[dict[str, Any]] | None = None,
) -> None:
    """Record ``action`` on the webhook of ``resource`` at the Git provider
    ``provider``.

    A webhook belongs to no organization, so the event goes to the one the
    user is acting in. Never raises, like ``record_audit_event``.
    """
    from server.auth.saas_user_auth import SaasUserAuth

    org_id = None
    try:
        user_auth = await get_user_auth(request)
        if isinstance(user_auth, SaasUserAuth):
            org_id = await user_auth.get_effective_org_id()
    except Exception:
        logger.exception(
            'audit_event_org_unresolved', extra={'org_id': None, 'user_id': user_id}
        )
    target = f'{provider}/{resource}'
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=action,
        category=CATEGORY_INTEGRATION,
        target_type=TARGET_INTEGRATION_WEBHOOK,
        target_id=target,
        target_name=target,
        changes=changes,
    )


@dataclass
class _OrgSecret:
    """What the log holds of one organization secret that exists now."""

    # None when the log does not have the creation: the secret is older than
    # audit logging.
    created: AuditEvent | None
    # Each name the secret has had with the ID of the event that gave it the
    # name, oldest first. The ID is None when the log does not have that event.
    names: list[tuple[str, int | None]]


async def _replay_org_secrets(
    org_id: UUID,
) -> tuple[dict[str, _OrgSecret], dict[str, int]]:
    """Follow each secret of ``org_id`` through its creation, renames and
    deletion.

    An event names a secret by the name it had then, and another secret can
    take a name that is free again. Returns the secrets that exist now, by
    their current name. Also returns, for each name a secret gave up, the event
    ID the name is free from: an event under it from there on belongs to a
    later secret.
    """
    secrets: dict[str, _OrgSecret] = {}
    free_from: dict[str, int] = {}
    for event in await AuditEventStore.list_target_events(
        org_id,
        TARGET_ORG_SECRET,
        (ORG_SECRET_CREATED, ORG_SECRET_UPDATED, ORG_SECRET_DELETED),
    ):
        name = event.target_id
        if name is None:
            continue
        if event.action == ORG_SECRET_CREATED:
            secrets[name] = _OrgSecret(event, [(name, event.id)])
        elif event.action == ORG_SECRET_DELETED:
            secrets.pop(name, None)
            free_from[name] = event.id + 1
        else:
            old_name = next(
                (
                    change.get('old')
                    for change in event.changes
                    if change['field'] == 'name'
                ),
                None,
            )
            if old_name:
                # The rename is recorded under the new name.
                secret = secrets.pop(old_name, None) or _OrgSecret(
                    None, [(old_name, free_from.get(old_name))]
                )
                secret.names.append((name, event.id))
                secrets[name] = secret
                free_from[old_name] = event.id
    return secrets, free_from


async def org_secret_history(org_id: UUID, name: str) -> TargetHistory:
    """Where the log has the events of the organization secret that is named
    ``name`` now: under every name it has had, and only while it had that name.

    A secret that is older than audit logging has every event under its name.
    """
    secrets, free_from = await _replay_org_secrets(org_id)
    secret = secrets.get(name)
    names = secret.names if secret else [(name, free_from.get(name))]
    ends = [*(start for _, start in names[1:]), None]
    return TargetHistory(
        TARGET_ORG_SECRET,
        tuple(
            (held, start, end) for (held, start), end in zip(names, ends, strict=True)
        ),
    )


async def org_secret_summaries(
    org_id: UUID,
) -> list[tuple[str, AuditEvent | None, AuditEvent]]:
    """Each secret the log shows to exist in ``org_id``: its name, the event
    that created it and its newest change.

    The creation is ``None`` for a secret that is older than audit logging. A
    secret with no event at all is not listed.
    """
    secrets, free_from = await _replay_org_secrets(org_id)
    summaries: list[tuple[str, AuditEvent | None, AuditEvent]] = []
    for event in await AuditEventStore.latest_per_target(org_id, TARGET_ORG_SECRET):
        name = event.target_id
        # An older event belongs to a secret that was deleted or renamed.
        if name is None or event.id < free_from.get(name, 0):
            continue
        secret = secrets.get(name)
        summaries.append((name, secret.created if secret else None, event))
    return summaries


async def record_keycloak_sign_in_failure(
    *,
    event_id: UUID,
    occurred_at: datetime,
    provider: str,
    reason: str | None,
    user_id: str | None,
    username: str | None,
    ip: str | None,
) -> None:
    """Record a sign-in that Keycloak refused, read from its saved events.

    The event is shaped like the one ``record_sign_in_refused`` writes: it has
    no actor, and its target is the attempted account. That is the account of
    ``user_id`` when Keycloak names one, else the ``username`` that was typed.
    ``event_id``, ``occurred_at`` and ``ip`` are Keycloak's own.

    A Keycloak event is read more than once, so the row is written first and
    the stdout line only when the row is new. Unlike ``record_audit_event``
    this raises when the event cannot be written: it is still in Keycloak, so
    the next read records it.
    """
    user = await _find_user(user_id) if user_id else None
    org_id = user.current_org_id if user else None
    org = await OrgStore.get_org_by_id(org_id) if org_id else None
    event: dict[str, Any] = {
        'event_id': event_id,
        'occurred_at': occurred_at,
        'action': AUTH_LOGIN_FAILED,
        'category': CATEGORY_AUTH,
        'outcome': 'failure',
        'org_id': org_id,
        'org_name': org.name if org else None,
        'actor_type': 'anonymous',
        'actor_user_id': None,
        'actor_email': None,
        'actor_role': None,
        'auth_method': None,
        'target_type': TARGET_USER,
        'target_id': str(user.id) if user else None,
        'target_name': (user.email if user else None) or username,
        'changes': [],
        'metadata': {'identity_provider': provider, 'reason': reason},
        'ip': ip,
        'user_agent': None,
        'request_id': None,
        'source': SOURCE_KEYCLOAK,
    }
    if await AuditEventStore.insert(event):
        audit_logger.info('audit_event', extra={'log_type': 'audit', **event})

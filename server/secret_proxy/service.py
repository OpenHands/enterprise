"""Placeholders for proxy-delivered secrets and the config the secret proxy applies.

A grant ties one placeholder to one custom secret for one conversation in one
sandbox. The sandbox only ever holds the placeholder. The proxy gets the value
from ``sync_config`` and swaps it in on HTTPS requests to the secret's approved
hosts, in request headers only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets as token_source
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.integrations.provider import (
    CustomSecretScope,
    SecretDelivery,
    secret_scope_fields,
)
from openhands.app_server.user.auth_user_context import is_broker_withheld_secret_name
from openhands.sdk.secret import StaticSecret
from server.gitlab_relay.policy import gitlab_suppressed_for_sandbox
from server.secret_proxy.config import get_settings
from server.secret_proxy.eligibility import (
    eligible_org_ids,
    instance_switch_on,
    org_eligible,
    transport_configured,
)
from storage.database import a_session_maker
from storage.encrypt_utils import get_jwt_service
from storage.org_secrets_store import OrgSecretsStore
from storage.saas_secrets_store import SaasSecretsStore
from storage.stored_custom_secrets import StoredCustomSecrets
from storage.stored_secret_proxy_grant import StoredSecretProxyGrant

logger = logging.getLogger(__name__)

PLACEHOLDER_PREFIX = 'ohsp_'
_SYNC_REQUEST_TIMEOUT_SECONDS = 5
# The proxy injects credentials; it does not restrict where a sandbox may go.
_ALLOW_ALL_RULES: list[dict[str, Any]] = [{'host': '*'}]


__all__ = [
    'SecretProxyEgressError',
    'SecretProxyRevocation',
    'enabled',
    'instance_switch_on',
    'launch_secrets',
    'org_eligible',
    'revoke_ineligible_grants',
    'sync_config',
]


def enabled() -> bool:
    """Whether the operator transport is configured. Not per-org eligibility:
    use ``org_eligible`` before saving or granting a proxy-delivered secret."""
    return transport_configured()


class SecretProxyEgressError(Exception):
    """The sandbox could not be shown to run in the required egress group."""


async def verify_sandbox_egress(sandbox_service: Any, sandbox_id: str) -> None:
    """Fail closed unless the sandbox runs in SECRET_PROXY_REQUIRED_EGRESS_GROUP.

    No-op when no group is required (standalone Docker). Otherwise the group
    is read through ``SandboxService.get_verified_egress_group`` (runtime-api's
    own record of the runtime, never the request). No sandbox service, a
    provider that does not override that method (it cannot create grouped
    sandboxes), a lookup error, no group, or another group all raise
    ``SecretProxyEgressError``.
    """
    settings = get_settings()
    required = settings.required_egress_group if settings else None
    if not required:
        return
    # Imported here: the sandbox package imports callers of the hooks module.
    from openhands.app_server.sandbox.sandbox_service import SandboxService

    verify = (
        getattr(type(sandbox_service), 'get_verified_egress_group', None)
        if sandbox_service is not None
        else None
    )
    reason: str | None = None
    group: str | None = None
    if verify is None or verify is getattr(
        SandboxService, 'get_verified_egress_group', None
    ):
        reason = 'unsupported_provider'
    else:
        try:
            group = await sandbox_service.get_verified_egress_group(sandbox_id)
        except Exception as exc:
            reason = f'verification_error:{type(exc).__name__}'
        else:
            if not group:
                reason = 'no_group'
            elif group != required:
                reason = 'group_mismatch'
    if reason is None:
        return
    logger.warning(
        'secret_proxy:egress_refused',
        extra={
            'sandbox_id': sandbox_id,
            'required_egress_group': required,
            'egress_group': group,
            'reason': reason,
        },
    )
    raise SecretProxyEgressError(
        f'Sandbox {sandbox_id!r} is not verified to run in egress group '
        f'{required!r} ({reason}); proxy-delivered secrets are withheld'
    )


@dataclass(frozen=True)
class SecretProxyRevocation:
    """What revoking the grants of organizations no longer eligible did.

    The proxy keeps applying the config it last pulled until it pulls again.
    ``revoke_window_open`` is True when grants were revoked here but the proxy
    was not confirmed to have pulled since: until its next periodic poll it
    can still swap a revoked placeholder for the value. It is False when
    nothing was revoked or the management API acknowledged the sync request.
    """

    revoked_grants: int
    proxy_sync_requested: bool
    revoke_window_open: bool


def _describe(description: str, hosts: list[str]) -> str:
    note = (
        'Delivered through the secret proxy: the environment variable holds a '
        'placeholder that works only in HTTPS request headers sent to '
        f'{", ".join(hosts)}.'
    )
    return f'{description} {note}'.strip()


async def _grant_placeholder(
    session: AsyncSession,
    *,
    sandbox_id: str,
    conversation_id: UUID,
    org_id: UUID,
    owner_user_id: str | None,
    secret_name: str,
) -> str:
    """The conversation's placeholder for one secret, minted on first use."""
    owner_filter = (
        StoredSecretProxyGrant.owner_user_id.is_(None)
        if owner_user_id is None
        else StoredSecretProxyGrant.owner_user_id == owner_user_id
    )
    existing = await session.execute(
        select(StoredSecretProxyGrant.placeholder)
        .where(
            StoredSecretProxyGrant.sandbox_id == sandbox_id,
            StoredSecretProxyGrant.conversation_id == conversation_id,
            StoredSecretProxyGrant.org_id == org_id,
            StoredSecretProxyGrant.secret_name == secret_name,
            owner_filter,
        )
        .order_by(StoredSecretProxyGrant.id)
        .limit(1)
    )
    placeholder = existing.scalar_one_or_none()
    if placeholder is None:
        placeholder = PLACEHOLDER_PREFIX + token_source.token_urlsafe(32)
        session.add(
            StoredSecretProxyGrant(
                placeholder=placeholder,
                sandbox_id=sandbox_id,
                conversation_id=conversation_id,
                org_id=org_id,
                owner_user_id=owner_user_id,
                secret_name=secret_name,
            )
        )
    return placeholder


async def launch_secrets(
    *,
    user_id: str,
    org_id: UUID | None,
    org_only: bool,
    personal_only: bool = False,
    names: Collection[str] | None,
    taken: Collection[str],
    sandbox_id: str,
    conversation_id: UUID,
    sandbox_service: Any = None,
) -> dict[str, StaticSecret]:
    """Placeholders for the proxy-delivered secrets a conversation may use.

    With SECRET_PROXY_REQUIRED_EGRESS_GROUP set, ``sandbox_service`` must
    verify the sandbox's group before any placeholder is minted (see
    ``verify_sandbox_egress``); otherwise this raises
    ``SecretProxyEgressError`` and mints nothing.

    ``org_only`` limits the secrets to the org's shared ones (an org-scoped
    Agent Profile). ``personal_only`` is the opposite: it leaves the shared
    ones out, for a personal profile limited to the member's own (OHE-3842).
    The two are never both true. ``names`` is the launched profile's
    allow-list, ``None`` for no restriction. A name in ``taken`` is already
    supplied by something that outranks a custom secret, so it gets no
    placeholder.
    """
    # Read uncached: a grant must not outlive a disable by the flag cache TTL.
    if org_id is None or not await org_eligible(org_id, fresh=True):
        return {}
    if org_only:
        org_store = await OrgSecretsStore.get_instance(org_id)
        rows = await org_store.load_shared_proxy_rows()
    else:
        store = await SaasSecretsStore.get_instance(user_id, effective_org_id=org_id)
        rows = await store.load_proxy_rows()
        if personal_only:
            rows = {name: row for name, row in rows.items() if not row.is_org_shared}
    rows = {
        name: row
        for name, row in rows.items()
        if name not in taken and (names is None or name in names) and row.proxy_hosts
    }
    withheld_names = [name for name in rows if is_broker_withheld_secret_name(name)]
    if withheld_names and await gitlab_suppressed_for_sandbox(sandbox_id):
        for name in withheld_names:
            del rows[name]
    if not rows:
        return {}
    await verify_sandbox_egress(sandbox_service, sandbox_id)

    jwt_service = get_jwt_service()
    placeholders: dict[str, StaticSecret] = {}
    async with a_session_maker() as session:
        for name, row in rows.items():
            placeholder = await _grant_placeholder(
                session,
                sandbox_id=sandbox_id,
                conversation_id=conversation_id,
                org_id=org_id,
                owner_user_id=None if row.is_org_shared else row.keycloak_user_id,
                secret_name=row.secret_name,
            )
            description = (
                jwt_service.decrypt_value(row.description) if row.description else ''
            )
            placeholders[name] = StaticSecret(
                value=SecretStr(placeholder),
                description=_describe(description, list(row.proxy_hosts or [])),
                **secret_scope_fields(
                    CustomSecretScope.ORGANIZATION
                    if row.is_org_shared
                    else CustomSecretScope.PERSONAL
                ),
            )
        await session.commit()

    # Audit trail of every proxy delivery; never a value or a placeholder.
    logger.info(
        'secret_proxy:granted',
        extra={
            'user_id': user_id,
            'org_id': str(org_id),
            'sandbox_id': sandbox_id,
            'conversation_id': str(conversation_id),
            'secret_names': sorted(placeholders),
        },
    )
    await _request_sync()
    return placeholders


async def _request_sync() -> bool:
    """Ask the proxy to pull config now instead of at its next poll.

    Best effort: a proxy that cannot be reached still picks the change up when
    it next polls. True only when the management API acknowledged the request.
    """
    settings = get_settings()
    if settings is None or not settings.management_url:
        return False
    headers = (
        {'Authorization': f'Bearer {settings.management_key}'}
        if settings.management_key
        else {}
    )
    try:
        async with httpx.AsyncClient(timeout=_SYNC_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f'{settings.management_url}/v1/sync', headers=headers
            )
            response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning(
            'secret_proxy:sync_request_failed', extra={'error': type(exc).__name__}
        )
        return False
    return True


async def _delete_ineligible_grants(session: AsyncSession, eligible: set[UUID]) -> int:
    """Delete every grant of an organization outside ``eligible``.

    Deleted rather than hidden, so re-enabling an organization does not bring
    a revoked placeholder back: a running sandbox keeps a placeholder that no
    longer resolves, and only a new launch or attach mints a new one.
    """
    statement = delete(StoredSecretProxyGrant)
    if eligible:
        statement = statement.where(StoredSecretProxyGrant.org_id.not_in(eligible))
    result = await session.execute(statement)
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def revoke_ineligible_grants() -> SecretProxyRevocation:
    """Revoke the grants of every organization that is no longer eligible.

    Called after a Super Admin changes the ``ENABLE_SECRET_PROXY`` switch or
    its allowlist. ``sync_config`` applies the same rule on every poll, so a
    change made any other way is still revoked at the proxy's next poll.
    Raises if eligibility cannot be read: nothing is revoked on a failed read.
    """
    eligible = await eligible_org_ids()
    async with a_session_maker() as session:
        revoked = await _delete_ineligible_grants(session, eligible)
        await session.commit()
    synced = await _request_sync() if revoked else False
    revocation = SecretProxyRevocation(
        revoked_grants=revoked,
        proxy_sync_requested=synced,
        revoke_window_open=bool(revoked) and not synced,
    )
    # Counts only: never a value or a placeholder.
    logger.info(
        'secret_proxy:revoked',
        extra={
            'revoked_grants': revocation.revoked_grants,
            'proxy_sync_requested': revocation.proxy_sync_requested,
            'revoke_window_open': revocation.revoke_window_open,
        },
    )
    return revocation


async def sync_config() -> dict[str, Any]:
    """The config the proxy applies: one secret entry per live grant.

    A grant is live while its sandbox exists, its organization is eligible
    (see ``eligibility``) and its secret is still proxy-delivered with
    approved hosts. A grant of an organization that is no longer eligible is
    deleted here, so it cannot come back when the organization is re-enabled.
    If eligibility cannot be read the config carries no secrets and nothing is
    deleted. Every entry carries host rules: an entry without rules would have
    the proxy send the value to any host.
    """
    grant = StoredSecretProxyGrant
    secret = StoredCustomSecrets
    try:
        eligible: set[UUID] | None = await eligible_org_ids()
    except Exception:
        logger.exception('secret_proxy:sync_eligibility_lookup_failed')
        eligible = None
    rows: list[Any] = []
    async with a_session_maker() as session:
        if eligible is not None:
            await _delete_ineligible_grants(session, eligible)
            await session.commit()
        if not eligible:
            return _config_from_rows(rows)
        result = await session.execute(
            select(
                grant.placeholder,
                secret.secret_value,
                secret.proxy_hosts,
                grant.sandbox_id,
                grant.secret_name,
            )
            .join(
                secret,
                and_(
                    secret.org_id == grant.org_id,
                    secret.secret_name == grant.secret_name,
                    secret.delivery == SecretDelivery.PROXY.value,
                    or_(
                        and_(
                            grant.owner_user_id.is_(None),
                            secret.is_org_shared.is_(True),
                        ),
                        and_(
                            grant.owner_user_id == secret.keycloak_user_id,
                            secret.is_org_shared.is_(False),
                        ),
                    ),
                ),
            )
            .where(grant.org_id.in_(eligible))
            .order_by(grant.id, secret.id)
        )
        rows = list(result.all())
    return _config_from_rows(await _drop_withheld_credential_rows(rows))


async def _drop_withheld_credential_rows(
    rows: Sequence[Any],
) -> list[tuple[Any, Any, Any]]:
    """Filter restricted credential grants out of proxy config.

    The policy is consulted once per sandbox, and only for sandboxes holding a
    withheld credential grant. Existing rows are left in place.
    """
    suppressed: dict[str, bool] = {}
    kept: list[tuple[Any, Any, Any]] = []
    for placeholder, encrypted_value, hosts, sandbox_id, secret_name in rows:
        if is_broker_withheld_secret_name(secret_name):
            if sandbox_id not in suppressed:
                suppressed[sandbox_id] = await gitlab_suppressed_for_sandbox(sandbox_id)
            if suppressed[sandbox_id]:
                continue
        kept.append((placeholder, encrypted_value, hosts))
    return kept


def _config_from_rows(rows: list[Any]) -> dict[str, Any]:
    jwt_service = get_jwt_service()
    entries: dict[str, dict[str, Any]] = {}
    for placeholder, encrypted_value, hosts in rows:
        if placeholder in entries or not hosts:
            continue
        entries[placeholder] = {
            'source': {
                'type': 'control_plane',
                'value': jwt_service.decrypt_value(encrypted_value),
            },
            'replace': {'proxy_value': placeholder},
            'rules': [{'host': host, 'require_tls': True} for host in hosts],
        }
    config: dict[str, Any] = {
        'rules': _ALLOW_ALL_RULES,
        'secrets': list(entries.values()),
    }
    digest = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    return {'config_hash': f'sha256:{digest}', **config}

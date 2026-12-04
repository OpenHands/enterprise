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
from collections.abc import Collection
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.integrations.provider import (
    CustomSecretScope,
    SecretDelivery,
    secret_scope_fields,
)
from openhands.sdk.secret import StaticSecret
from server.secret_proxy.config import get_settings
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


def enabled() -> bool:
    return get_settings() is not None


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
    names: Collection[str] | None,
    taken: Collection[str],
    sandbox_id: str,
    conversation_id: UUID,
) -> dict[str, StaticSecret]:
    """Placeholders for the proxy-delivered secrets a conversation may use.

    ``org_only`` limits the secrets to the org's shared ones (an org-scoped
    Agent Profile). ``names`` is the launched profile's allow-list, ``None``
    for no restriction. A name in ``taken`` is already supplied by something
    that outranks a custom secret, so it gets no placeholder.
    """
    if get_settings() is None or org_id is None:
        return {}
    if org_only:
        org_store = await OrgSecretsStore.get_instance(org_id)
        rows = await org_store.load_shared_proxy_rows()
    else:
        store = await SaasSecretsStore.get_instance(user_id, effective_org_id=org_id)
        rows = await store.load_proxy_rows()
    rows = {
        name: row
        for name, row in rows.items()
        if name not in taken and (names is None or name in names) and row.proxy_hosts
    }
    if not rows:
        return {}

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


async def _request_sync() -> None:
    """Ask the proxy to pull config now instead of at its next poll.

    Best effort: a proxy that cannot be reached still picks the change up when
    it next polls.
    """
    settings = get_settings()
    if settings is None or not settings.management_url:
        return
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


async def sync_config() -> dict[str, Any]:
    """The config the proxy applies: one secret entry per live grant.

    A grant is live while its sandbox exists and its secret is still
    proxy-delivered with approved hosts. Every entry carries host rules: an
    entry without rules would have the proxy send the value to any host.
    """
    grant = StoredSecretProxyGrant
    secret = StoredCustomSecrets
    async with a_session_maker() as session:
        result = await session.execute(
            select(grant.placeholder, secret.secret_value, secret.proxy_hosts)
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
            .order_by(grant.id, secret.id)
        )
        rows = result.all()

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

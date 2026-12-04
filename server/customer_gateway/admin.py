"""Gateway configuration and member credentials: the service behind the admin API and the
operator CLI. Every write is checked against the gateway first: a probe for a
configuration that is switched on, a harmless call with the key for a credential."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

import httpx

from server.customer_gateway.config import env_flag
from server.llm_gateway.contract import CredentialCheck, GatewayConfigError, ProbeResult
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from server.llm_gateway.registry import build_gateway
from storage.customer_gateway_store import (
    CustomerGatewayStore,
    OrgGateway,
    StoredMemberKey,
)

CHECK_CONCURRENCY = 8


class GatewayNotConfigured(Exception):
    pass


class GatewayCheckFailed(Exception):
    def __init__(self, result: ProbeResult):
        super().__init__(result.detail)
        self.result = result


@dataclass(frozen=True)
class GatewayConfiguration:
    org_id: UUID
    kind: str
    gateway_id: str
    enabled: bool
    enabled_since: datetime | None
    config: dict[str, Any]
    capabilities: frozenset[str] = frozenset()
    config_error: str | None = None


@dataclass(frozen=True)
class MemberKeyCheck:
    user_id: UUID
    fingerprint: str
    enabled: bool
    result: CredentialCheck


def _allow_http() -> bool:
    return env_flag('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY')


def _driver(record: OrgGateway) -> OpenAICompatibleGatewayClient:
    """Raises ``GatewayConfigError`` for an unknown kind or an invalid config."""
    # The only driver so far; its probe and check take a test transport.
    gateway = cast(
        OpenAICompatibleGatewayClient, build_gateway(record, allow_http=_allow_http())
    )
    gateway.config  # noqa: B018 - validate now, before any network call
    return gateway


def _configuration(record: OrgGateway) -> GatewayConfiguration:
    try:
        capabilities = frozenset(_driver(record).config.capabilities)
        error = None
    except GatewayConfigError as exc:
        capabilities, error = frozenset(), str(exc)
    return GatewayConfiguration(
        org_id=record.org_id,
        kind=record.kind,
        gateway_id=record.gateway_id,
        enabled=record.enabled,
        enabled_since=record.enabled_since,
        config=record.config,
        capabilities=capabilities,
        config_error=error,
    )


async def _gateway_for_credentials(org_id: UUID) -> OpenAICompatibleGatewayClient:
    """The org's own row whether or not it is on, else the deployment default row."""
    record = await CustomerGatewayStore.get_org_gateway(
        org_id
    ) or await CustomerGatewayStore.get_enabled_org_gateway(org_id)
    if record is None:
        raise GatewayNotConfigured(f'no gateway configuration for org {org_id}')
    return _driver(record)


async def get_configuration(org_id: UUID) -> GatewayConfiguration | None:
    record = await CustomerGatewayStore.get_org_gateway(org_id)
    return None if record is None else _configuration(record)


async def probe_configuration(
    org_id: UUID,
    *,
    kind: str,
    gateway_id: str,
    config: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProbeResult:
    """Probes a proposed configuration without saving it."""
    driver = _driver(OrgGateway(org_id, gateway_id, config, kind=kind))
    return await driver.probe(transport=transport)


async def set_configuration(
    org_id: UUID,
    *,
    kind: str,
    gateway_id: str,
    config: dict[str, Any],
    enabled: bool,
    actor: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GatewayConfiguration:
    """A configuration being switched on must pass the probe. Switching one off only
    needs a valid config, so an unreachable gateway can always be turned off."""
    driver = _driver(OrgGateway(org_id, gateway_id, config, kind=kind))
    if enabled:
        result = await driver.probe(transport=transport)
        if not result.ok:
            raise GatewayCheckFailed(result)
    await CustomerGatewayStore.set_org_gateway(
        org_id, gateway_id, config, enabled, actor, kind=kind
    )
    configuration = await get_configuration(org_id)
    assert configuration is not None
    return configuration


async def list_credentials(org_id: UUID) -> list[dict[str, Any]]:
    return await CustomerGatewayStore.masked_status(org_id)


async def _current_models(org_id: UUID, user_id: UUID) -> list[str] | None:
    for row in await CustomerGatewayStore.masked_status(org_id):
        if row['user_id'] == user_id:
            return list(row['allowed_models'])
    return None


async def set_credential(
    org_id: UUID,
    user_id: UUID,
    key: str,
    models: list[str] | None,
    actor: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Set or rotate one member's key. ``models`` None keeps a rotated key's grants.
    Returns the credential version."""
    key = key.strip()
    if not key:
        raise GatewayConfigError('key is empty')
    gateway = await _gateway_for_credentials(org_id)
    if models is None:
        models = await _current_models(org_id, user_id)
        if models is None:
            raise GatewayConfigError('models are required for a new credential')
    if not models or any(not m for m in models):
        raise GatewayConfigError('models must be a non-empty list of catalog aliases')
    unknown = sorted(set(models) - set(gateway.config.models))
    if unknown:
        raise GatewayConfigError(
            f'models not in the catalog: {unknown}; '
            f'known aliases: {sorted(gateway.config.models)}'
        )
    result = await gateway.check_credential(key, models, transport=transport)
    if not result.ok:
        raise GatewayCheckFailed(result)
    return await CustomerGatewayStore.set_member_credential(
        org_id, user_id, key, models, actor
    )


async def set_credential_enabled(
    org_id: UUID, user_id: UUID, enabled: bool, actor: str
) -> int:
    """Disabling revokes the member's outstanding inference tokens. Returns the
    policy version."""
    return await CustomerGatewayStore.set_member_enabled(
        org_id, user_id, enabled, actor
    )


async def remove_credential(org_id: UUID, user_id: UUID, actor: str) -> None:
    await CustomerGatewayStore.delete_member_credential(org_id, user_id, actor)


async def check_credentials(
    org_id: UUID, *, transport: httpx.AsyncBaseTransport | None = None
) -> list[MemberKeyCheck]:
    """Checks every stored key against the gateway, including disabled ones, so keys
    saved before checks existed are found before members hit them."""
    gateway = await _gateway_for_credentials(org_id)
    limit = asyncio.Semaphore(CHECK_CONCURRENCY)

    async def check(member: StoredMemberKey) -> MemberKeyCheck:
        async with limit:
            result = await gateway.check_credential(
                member.upstream_key, member.allowed_models, transport=transport
            )
        return MemberKeyCheck(
            member.user_id, member.fingerprint, member.enabled, result
        )

    members = await CustomerGatewayStore.member_keys(org_id)
    return list(await asyncio.gather(*(check(m) for m in members)))

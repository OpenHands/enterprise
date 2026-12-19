"""LLM gateway administration, shared by the admin API and the operator CLI.

Every write takes the actor who made it. The store records it as ``updated_by`` and
in the audit log.
"""

from typing import Any
from uuid import UUID

from server.customer_gateway.config import env_flag
from server.llm_gateway.contract import GatewayConfigError
from server.llm_gateway.openai_compatible import OpenAICompatibleConfig, parse_config
from storage.customer_gateway_store import CustomerGatewayStore


class GatewayAdminError(ValueError):
    """A change the service refuses. The message is safe to show the admin."""


def _parse(raw: Any) -> OpenAICompatibleConfig:
    try:
        return parse_config(
            raw, allow_http=env_flag('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY')
        )
    except GatewayConfigError as exc:
        raise GatewayAdminError(f'invalid gateway configuration: {exc}') from exc


async def set_org_gateway(
    org_id: UUID,
    gateway_id: str,
    config: dict[str, Any],
    *,
    enabled: bool,
    actor: str,
) -> None:
    _parse(config)
    await CustomerGatewayStore.set_org_gateway(
        org_id, gateway_id, config, enabled, actor
    )


async def set_member_key(
    org_id: UUID, user_id: UUID, key: str, models: list[str], *, actor: str
) -> int:
    """Set or rotate one member's key, granting catalogue aliases. Returns its version."""
    aliases = [m.strip() for m in models]
    if not aliases or any(not m for m in aliases):
        raise GatewayAdminError(
            f'models {models!r} has an empty entry; '
            'give a list of non-empty catalog aliases'
        )
    if not key.strip():
        raise GatewayAdminError('the key is empty')
    # The catalogue check and the credential write are separate transactions, so a
    # concurrent catalogue edit can leave a granted alias that no longer exists. That
    # is harmless: the relay checks the alias against the catalogue on every call.
    stored = await CustomerGatewayStore.get_org_gateway(org_id)
    if stored is None:
        raise GatewayAdminError(f'no gateway config found for org {org_id}')
    catalog = _parse(stored.config).models
    unknown = [m for m in aliases if m not in catalog]
    if unknown:
        raise GatewayAdminError(
            f'models has aliases not in the org catalog: {unknown}; '
            f'known aliases: {sorted(catalog)}'
        )
    return await CustomerGatewayStore.set_member_credential(
        org_id, user_id, key, aliases, actor
    )


async def set_member_enabled(
    org_id: UUID, user_id: UUID, enabled: bool, *, actor: str
) -> int:
    """Disabling revokes the member's outstanding inference tokens. Returns the policy version."""
    return await CustomerGatewayStore.set_member_enabled(
        org_id, user_id, enabled, actor
    )


async def member_status(org_id: UUID) -> list[dict[str, Any]]:
    """Masked status per member. Never includes a key."""
    return await CustomerGatewayStore.masked_status(org_id)

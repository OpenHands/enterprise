"""Per-org gateway registry: the driver named by an org's ``gateway_config`` row."""

from __future__ import annotations

from uuid import UUID

from server.customer_gateway.config import env_flag
from server.llm_gateway.contract import GatewayClient, GatewayConfigError
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from storage.customer_gateway_store import CustomerGatewayStore, OrgGateway

DRIVERS: dict[str, type[OpenAICompatibleGatewayClient]] = {
    OpenAICompatibleGatewayClient.kind: OpenAICompatibleGatewayClient,
}


def build_gateway(stored: OrgGateway) -> GatewayClient:
    driver = DRIVERS.get(stored.kind)
    if driver is None:
        raise GatewayConfigError(f'unknown gateway kind {stored.kind!r}')
    return driver(
        org_id=stored.org_id,
        gateway_id=stored.gateway_id,
        enabled_since=stored.enabled_since,
        raw_config=stored.profile,
        allow_http=env_flag('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY'),
    )


async def get_gateway(org_id: UUID) -> GatewayClient | None:
    """The org's enabled gateway, or None, which keeps today's code path for the org.

    The deployment default row and the legacy LiteLLM driver join this lookup in
    later steps; nothing writes a default row yet.
    """
    stored = await CustomerGatewayStore.get_enabled_org_gateway(org_id)
    return None if stored is None else build_gateway(stored)

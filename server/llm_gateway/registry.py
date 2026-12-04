"""``get_gateway(org_id)``: the driver for an org's ``gateway_config`` row (D9)."""

from __future__ import annotations

from uuid import UUID

from server.customer_gateway.config import get_settings
from server.llm_gateway.contract import GatewayClient, GatewayConfigError
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from storage.customer_gateway_store import CustomerGatewayStore, OrgGateway


def build_gateway(record: OrgGateway, *, allow_http: bool) -> GatewayClient:
    if record.kind != OpenAICompatibleGatewayClient.kind:
        raise GatewayConfigError(f'unknown gateway kind {record.kind!r}')
    return OpenAICompatibleGatewayClient(
        org_id=record.org_id,
        gateway_id=record.gateway_id,
        enabled_since=record.enabled_since,
        raw_config=record.config,
        allow_http=allow_http,
    )


async def get_gateway(org_id: UUID | None) -> GatewayClient | None:
    """The org's enabled gateway, or None for today's managed path.

    Every driver so far is relay-delivered, so with the relay switched off this returns
    before any database access.
    """
    settings = get_settings()
    if settings is None or org_id is None:
        return None
    record = await CustomerGatewayStore.get_enabled_org_gateway(org_id)
    if record is None:
        return None
    return build_gateway(record, allow_http=settings.allow_http)

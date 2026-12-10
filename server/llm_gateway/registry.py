"""Per-org gateway registry: the driver named by an org's ``gateway_config`` row."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from server.llm_gateway.contract import GatewayClient, GatewayConfigError
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from storage.customer_gateway_store import CustomerGatewayStore, OrgGateway


class GatewayDriver(Protocol):
    """Builds one org's ``GatewayClient`` from its stored row; a driver class qualifies."""

    def __call__(
        self,
        *,
        org_id: UUID,
        gateway_id: str,
        enabled_since: datetime | None,
        raw_config: dict[str, Any],
        allow_http: bool,
    ) -> GatewayClient: ...


DRIVERS: dict[str, GatewayDriver] = {
    OpenAICompatibleGatewayClient.kind: OpenAICompatibleGatewayClient,
}


def build_gateway(stored: OrgGateway, *, allow_http: bool) -> GatewayClient:
    driver = DRIVERS.get(stored.kind)
    if driver is None:
        raise GatewayConfigError(f'unknown gateway kind {stored.kind!r}')
    return driver(
        org_id=stored.org_id,
        gateway_id=stored.gateway_id,
        enabled_since=stored.enabled_since,
        raw_config=stored.config,
        allow_http=allow_http,
    )


async def get_gateway(org_id: UUID, *, allow_http: bool) -> GatewayClient | None:
    """The org's enabled gateway, or None, which keeps today's code path for the org.

    The deployment default row and the legacy LiteLLM driver join this lookup in
    later steps; nothing writes a default row yet.
    """
    stored = await CustomerGatewayStore.get_enabled_org_gateway(org_id)
    return None if stored is None else build_gateway(stored, allow_http=allow_http)

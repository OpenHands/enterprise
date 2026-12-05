"""Contract every LLM gateway driver implements (architecture ADR "LLM gateway interface").

Core: ``GatewayClient`` (``probe``, ``check_credential`` and ``resolve_call_target``).
Optional capabilities are separate Protocols a driver opts into by implementing them;
callers check with ``isinstance``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from storage.customer_gateway_store import CustomerGatewayDenied, MemberResolution

Delivery = Literal['relay', 'direct']


class GatewayConfigError(ValueError):
    """A stored or proposed gateway configuration is invalid for its driver."""


class MemberCredentialMissing(CustomerGatewayDenied):
    """The driver needs a per-member credential and there is none. Never falls back (D7)."""

    def __init__(self) -> None:
        super().__init__('no_credential')


class GatewayConfig(BaseModel):
    """Base of every driver's configuration; ``kind`` names the driver."""

    model_config = ConfigDict(frozen=True)

    kind: str


class GatewayModel(BaseModel):
    """One model a credential may use, as reported by ``SupportsCatalogue``."""

    model_config = ConfigDict(frozen=True)

    id: str  # the name OHE and members use
    upstream_name: str  # what the relay sends to the gateway
    canonical_name: str | None = None  # becomes LLM.model_canonical_name
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    capability_overrides: dict[str, bool | str] = {}


class ProbeResult(BaseModel):
    ok: bool
    detail: str | None = None


class CredentialCheck(ProbeResult):
    """``ok`` is False when the gateway refuses the key or the key cannot use every
    granted model; ``unavailable_models`` names the granted aliases it cannot use."""

    unavailable_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedCallTarget:
    """Everything the relay needs to send one request upstream."""

    url: str
    upstream_model: str
    credential: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    capabilities: frozenset[str]


@dataclass(frozen=True)
class CallContext:
    """Per-request, read-only context the relay hands to the driver."""

    request_id: str
    credential: MemberResolution | None = field(default=None, repr=False)

    def member_credential(self) -> MemberResolution:
        if self.credential is None:
            raise MemberCredentialMissing()
        return self.credential


@runtime_checkable
class GatewayClient(Protocol):
    """One org's gateway, bound to its ``gateway_config`` row.

    ``delivery`` is "relay" when the sandbox gets an inference token and the relay calls
    ``resolve_call_target`` per request (D1), or "direct" when the credential is built
    into the sandbox's LLM at launch.
    """

    kind: str
    delivery: Delivery
    org_id: UUID
    gateway_id: str  # carried by inference tokens; the relay compares it
    enabled_since: datetime | None  # sandboxes created before it are refused (D9)

    @property
    def config(self) -> GatewayConfig: ...

    @classmethod
    def config_schema(cls) -> type[GatewayConfig]: ...

    async def probe(self) -> ProbeResult:
        """Reachability check for the admin "save and verify" flow. Never raises."""
        ...

    async def check_credential(
        self, key: str, models: Iterable[str]
    ) -> CredentialCheck:
        """Checks a member key with a harmless call before it is saved. ``models`` are
        the catalog aliases the member is granted. Never raises."""
        ...

    async def resolve_call_target(
        self, *, member_id: UUID, org_id: UUID, model: str, ctx: CallContext
    ) -> ResolvedCallTarget:
        """Credential, upstream URL and model, and headers for one call.

        Raises ``CustomerGatewayDenied`` for a model the member may not use, and
        ``MemberCredentialMissing`` when a per-member credential is needed and absent.
        """
        ...


@runtime_checkable
class SupportsCatalogue(Protocol):
    """Lists the models a credential may use, with metadata (D12, D13)."""

    async def list_catalogue(self, ctx: CallContext) -> list[GatewayModel]: ...

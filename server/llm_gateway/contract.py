"""Contract every LLM gateway driver implements (architecture ADR "LLM gateway interface").

Core: ``GatewayClient`` (``probe`` and ``resolve_call_target``). Optional capabilities are
separate Protocols a driver opts into by implementing them; callers check with
``isinstance``. A toggleable capability also exposes an ``*_enabled`` property, so
"the driver cannot" (not an instance) differs from "the customer turned it off".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict

Delivery = Literal['relay', 'direct']


class CustomerGatewayDenied(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class GatewayConfigError(ValueError):
    """A stored or proposed gateway configuration is invalid for its driver."""


class MemberCredentialMissing(CustomerGatewayDenied):
    """The driver needs a per-member credential and there is none. Never falls back (D7)."""

    def __init__(self) -> None:
        super().__init__('no_credential')


class MemberNotRegistered(CustomerGatewayDenied):
    """The driver supports dynamic registration, but it is turned off and the member
    has no gateway-side state."""

    def __init__(self) -> None:
        super().__init__('not_registered')


@dataclass(frozen=True)
class MemberResolution:
    """One member's credential, as the member credential store resolves it."""

    upstream_key: str = field(repr=False)
    fingerprint: str
    credential_version: int
    policy_version: int
    allowed_models: frozenset[str]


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
    """``verified`` is False when the gateway answered without needing any key, so
    an ``ok`` check proved nothing about this one."""

    verified: bool


@dataclass(frozen=True)
class ResolvedCallTarget:
    """Everything the relay needs to send one request upstream.

    ``headers`` is the complete set of credential headers to send. ``credential`` is
    never sent on its own: the relay uses it only to redact the key from upstream
    error bodies.
    """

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

    async def resolve_call_target(
        self, *, member_id: UUID, org_id: UUID, model: str, ctx: CallContext
    ) -> ResolvedCallTarget:
        """Credential, upstream URL and model, and headers for one call.

        Raises ``CustomerGatewayDenied`` for a model the member may not use or an
        ``org_id`` other than the driver's own, and ``MemberCredentialMissing`` when a
        per-member credential is needed and absent.
        """
        ...


@runtime_checkable
class SupportsDynamicRegistration(Protocol):
    """Creates per-member state on the gateway, lazily inside ``resolve_call_target``,
    and removes it on offboarding. Toggleable per install.

    When supported but turned off, ``resolve_call_target`` raises
    ``MemberNotRegistered`` for a member with no gateway-side state.
    """

    @property
    def dynamic_registration_enabled(self) -> bool: ...

    async def deregister_member(self, *, member_id: UUID, org_id: UUID) -> None: ...


@runtime_checkable
class SupportsCatalogue(Protocol):
    """Lists the models a credential may use, with metadata (D12, D13)."""

    async def list_catalogue(self, ctx: CallContext) -> list[GatewayModel]: ...


@runtime_checkable
class SupportsCredentialCheck(Protocol):
    """Checks a member credential with harmless calls before the admin API saves
    it (D11). Never raises; ``ok`` is False when the gateway refuses the key."""

    async def check_credential(self, key: str) -> CredentialCheck: ...


class SpendScope(BaseModel):
    """An org, or one member within it when ``member_id`` is set."""

    model_config = ConfigDict(frozen=True)

    org_id: UUID
    member_id: UUID | None = None


class SpendReport(BaseModel):
    """Spend as the gateway reports it, in USD. Fields are settled with the first
    driver that implements spend reading."""

    model_config = ConfigDict(frozen=True)

    scope: SpendScope
    spend_usd: Decimal


@runtime_checkable
class SupportsSpendReading(Protocol):
    """Per-org and per-member spend, read straight through. Not toggleable."""

    async def read_spend(self, scope: SpendScope) -> SpendReport: ...


BudgetAction = Literal['set_cap', 'clear_cap', 'block', 'unblock']


class BudgetRequest(BaseModel):
    """One budget change for an org or a member. ``clear_cap`` exempts the scope from a
    cap. Fields are settled with the first driver that implements budgets."""

    model_config = ConfigDict(frozen=True)

    scope: SpendScope
    action: BudgetAction
    cap_usd: Decimal | None = None


class BudgetState(BaseModel):
    model_config = ConfigDict(frozen=True)

    scope: SpendScope
    cap_usd: Decimal | None
    blocked: bool


@runtime_checkable
class SupportsBudgets(Protocol):
    """Org and member budgets enforced by the gateway. Not toggleable: a driver without
    it gets no budget UI."""

    async def apply_budget(self, request: BudgetRequest) -> None: ...

    async def read_budget(self, scope: SpendScope) -> BudgetState: ...


@runtime_checkable
class SupportsGovernanceAssertion(Protocol):
    """Re-asserts what the gateway needs for attribution integrity, such as Bifrost's
    ``enforce_auth_on_inference``. Not toggleable; only the interval is configurable."""

    async def assert_governance(self) -> bool: ...

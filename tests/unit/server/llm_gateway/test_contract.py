import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from server.llm_gateway.contract import (
    BudgetRequest,
    BudgetState,
    CallContext,
    CredentialCheck,
    CustomerGatewayDenied,
    GatewayClient,
    GatewayConfig,
    MemberCredentialMissing,
    MemberNotRegistered,
    MemberResolution,
    ProbeResult,
    ResolvedCallTarget,
    SpendReport,
    SpendScope,
    SupportsBudgets,
    SupportsCatalogue,
    SupportsCredentialCheck,
    SupportsDynamicRegistration,
    SupportsGovernanceAssertion,
    SupportsSpendReading,
)

CAPABILITIES = (
    SupportsDynamicRegistration,
    SupportsCatalogue,
    SupportsCredentialCheck,
    SupportsSpendReading,
    SupportsBudgets,
    SupportsGovernanceAssertion,
)
SECRET = 'sk-member-secret'


class CoreOnlyGateway:
    kind = 'core_only'
    delivery = 'relay'

    def __init__(self) -> None:
        self.org_id = uuid4()
        self.gateway_id = 'gw'
        self.enabled_since: datetime | None = datetime.now(UTC)

    @property
    def config(self) -> GatewayConfig:
        return GatewayConfig(kind=self.kind)

    @classmethod
    def config_schema(cls) -> type[GatewayConfig]:
        return GatewayConfig

    async def probe(self) -> ProbeResult:
        return ProbeResult(ok=True)

    async def resolve_call_target(
        self, *, member_id: UUID, org_id: UUID, model: str, ctx: CallContext
    ) -> ResolvedCallTarget:
        return ResolvedCallTarget(
            url='https://gw.example/v1/chat/completions',
            upstream_model=model,
            credential=ctx.member_credential().upstream_key,
            headers={},
            capabilities=frozenset(),
        )


class FullGateway(CoreOnlyGateway):
    def __init__(self, *, registration_enabled: bool) -> None:
        super().__init__()
        self._registration_enabled = registration_enabled

    @property
    def dynamic_registration_enabled(self) -> bool:
        return self._registration_enabled

    async def deregister_member(self, *, member_id: UUID, org_id: UUID) -> None:
        return None

    async def list_catalogue(self, ctx: CallContext) -> list:
        return []

    async def check_credential(self, key: str) -> CredentialCheck:
        return CredentialCheck(ok=key == SECRET, verified=True)

    async def read_spend(self, scope: SpendScope) -> SpendReport:
        return SpendReport(scope=scope, spend_usd=Decimal('0'))

    async def apply_budget(self, request: BudgetRequest) -> None:
        return None

    async def read_budget(self, scope: SpendScope) -> BudgetState:
        return BudgetState(scope=scope, cap_usd=None, blocked=False)

    async def assert_governance(self) -> bool:
        return True


def _resolution() -> MemberResolution:
    return MemberResolution(SECRET, 'fp', 1, 1, frozenset())


def test_contract_and_driver_do_not_load_the_storage_layer():
    code = (
        'import sys, server.llm_gateway.openai_compatible; '
        'sys.exit(any(m.startswith("storage") for m in sys.modules))'
    )
    root = Path(__file__).parents[4]
    assert subprocess.run([sys.executable, '-c', code], cwd=root).returncode == 0


def test_member_credential_returns_the_resolution():
    res = _resolution()
    assert CallContext(request_id='r', credential=res).member_credential() is res


def test_missing_member_credential_is_a_denial_not_a_fallback():
    with pytest.raises(MemberCredentialMissing) as exc:
        CallContext(request_id='r').member_credential()
    assert isinstance(exc.value, CustomerGatewayDenied)
    assert exc.value.reason == 'no_credential'


def test_member_not_registered_is_a_denial():
    exc = MemberNotRegistered()
    assert isinstance(exc, CustomerGatewayDenied)
    assert exc.reason == 'not_registered'


def test_credentials_are_kept_out_of_repr():
    target = ResolvedCallTarget(
        url='https://gw.example/v1/chat/completions',
        upstream_model='m',
        credential=SECRET,
        headers={'authorization': f'Bearer {SECRET}'},
        capabilities=frozenset(),
    )
    ctx = CallContext(request_id='r', credential=_resolution())
    assert SECRET not in repr(target)
    assert SECRET not in repr(ctx)


async def test_core_only_driver_is_a_gateway_with_no_capabilities():
    gateway = CoreOnlyGateway()
    assert isinstance(gateway, GatewayClient)
    assert not any(isinstance(gateway, cap) for cap in CAPABILITIES)
    target = await gateway.resolve_call_target(
        member_id=uuid4(),
        org_id=gateway.org_id,
        model='m',
        ctx=CallContext(request_id='r', credential=_resolution()),
    )
    assert target.credential == SECRET


def test_a_driver_declares_capabilities_by_implementing_them():
    gateway = FullGateway(registration_enabled=True)
    assert isinstance(gateway, GatewayClient)
    assert all(isinstance(gateway, cap) for cap in CAPABILITIES)


def test_supported_but_turned_off_differs_from_unsupported():
    off = FullGateway(registration_enabled=False)
    assert isinstance(off, SupportsDynamicRegistration)
    assert off.dynamic_registration_enabled is False
    assert not isinstance(CoreOnlyGateway(), SupportsDynamicRegistration)


def test_budget_request_carries_scope_and_change():
    org_id, member_id = uuid4(), uuid4()
    request = BudgetRequest(
        scope=SpendScope(org_id=org_id, member_id=member_id),
        action='set_cap',
        cap_usd=Decimal('25.00'),
    )
    assert request.scope.member_id == member_id
    assert request.cap_usd == Decimal('25.00')

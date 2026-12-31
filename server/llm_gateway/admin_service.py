"""LLM gateway administration, shared by the admin API and the operator CLI.

Every write takes the actor who made it. The store records it as ``updated_by`` and
in the audit log. Every refusal, the store's included, is a ``GatewayAdminError``.
The admin API checks every configuration and key against the gateway before saving
it; the CLI does not call the gateway.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid4

from server.customer_gateway.config import env_flag
from server.llm_gateway.contract import (
    CustomerGatewayDenied,
    GatewayClient,
    GatewayConfigError,
    ProbeResult,
    SupportsCredentialCheck,
)
from server.llm_gateway.openai_compatible import OpenAICompatibleConfig, parse_config
from server.llm_gateway.registry import build_gateway
from storage.customer_gateway_store import (
    CustomerGatewayStore,
    GatewaySaved,
    MemberKeysAtRisk,
    OrgGateway,
)


class GatewayAdminError(ValueError):
    """A change the service refuses. The message is safe to show the admin."""


class GatewayCheckFailed(GatewayAdminError):
    """The gateway did not accept a configuration or key, so nothing was saved."""

    def __init__(self, result: ProbeResult):
        super().__init__(f'the gateway check failed: {result.detail}')
        self.result = result


class GatewayKeysWouldBeRemoved(GatewayAdminError):
    """The save moves the gateway to another origin, which removes members' keys."""

    def __init__(self, count: int):
        super().__init__(
            f'this changes the gateway host, which removes the {count} member keys '
            'saved for the current host: they would otherwise be sent to the new one. '
            'Send it again with remove_member_keys set to true, then set the keys again'
        )
        self.count = count


def _allow_http() -> bool:
    return env_flag('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY')


# The store's refusals on the admin writes, as messages for the admin.
_DENIALS = {
    'not_a_member': 'user {user_id} is not a member of org {org_id}',
    'service_account': 'user {user_id} is a service account; only people get keys',
    'user_inactive': 'user {user_id} is disabled or pending deletion',
    'membership_inactive': 'user {user_id} is not an active member of org {org_id}',
    'gateway_changed': (
        'the gateway host of org {org_id} changed while the key was being saved; '
        'set the key again'
    ),
    'no_credential': 'user {user_id} has no key in org {org_id}; set one first',
}


@contextmanager
def _store_refusals(org_id: UUID, user_id: UUID) -> Iterator[None]:
    try:
        yield
    except CustomerGatewayDenied as exc:
        if exc.reason not in _DENIALS:
            raise
        message = _DENIALS[exc.reason].format(user_id=user_id, org_id=org_id)
        raise GatewayAdminError(message) from exc


def _parse(raw: Any, *, strict: bool = False) -> OpenAICompatibleConfig:
    """``strict`` for a config an admin submits; stored ones are read leniently."""
    try:
        return parse_config(raw, allow_http=_allow_http(), strict=strict)
    except GatewayConfigError as exc:
        raise GatewayAdminError(f'invalid gateway configuration: {exc}') from exc


def _gateway(stored: OrgGateway) -> GatewayClient:
    try:
        return build_gateway(stored, allow_http=_allow_http())
    except GatewayConfigError as exc:
        raise GatewayAdminError(f'invalid gateway configuration: {exc}') from exc


def _unsaved(org_id: UUID, gateway_id: str, config: dict[str, Any]) -> GatewayClient:
    _parse(config, strict=True)
    return _gateway(OrgGateway(org_id, gateway_id, config, kind='openai_compatible'))


async def org_gateway(org_id: UUID) -> dict[str, Any] | None:
    """The org's gateway for admin reads, with secret fields redacted.

    A stored config that no longer validates (for example after a deployment setting
    changed) comes back as ``config: None`` with the reason, so the admin can fix it.

    The config has no secret fields today, so nothing is masked yet. ``PUT`` replaces
    the whole config, so whoever adds a ``SecretStr`` field must make ``set_org_gateway``
    keep the stored value when the submitted one is the mask. Otherwise a read, edit
    and save writes ``**********`` as the secret.
    """
    status = await CustomerGatewayStore.org_gateway_status(org_id)
    if status is None:
        return None
    try:
        # Dumping through the driver's schema masks every SecretStr field.
        status['config'] = _parse(status['config']).model_dump(mode='json')
        status['config_error'] = None
    except GatewayAdminError as exc:
        status['config'], status['config_error'] = None, str(exc)
    return status


async def probe_config(org_id: UUID, config: dict[str, Any]) -> ProbeResult:
    """Check a proposed configuration against the gateway without saving it."""
    return await _unsaved(org_id, 'unsaved', config).probe()


async def set_org_gateway(
    org_id: UUID,
    config: dict[str, Any],
    *,
    enabled: bool,
    actor: str,
    check_with_gateway: bool,
    remove_member_keys: bool,
) -> GatewaySaved:
    """Save the org's gateway configuration. Returns its ``gateway_id`` and how many
    members' keys were removed.

    With ``check_with_gateway`` and ``enabled``, the gateway is probed first and nothing
    is saved if the probe fails. A disabled save is not probed, so an admin can switch
    off a gateway that is down. A new gateway gets a generated id; an existing one
    keeps its id.

    A change of scheme, host or port removes every member's key, because the relay
    would send them to the new host. It needs ``remove_member_keys``; otherwise
    ``GatewayKeysWouldBeRemoved`` is raised and nothing is saved.
    """
    gateway_id = f'gw-{uuid4().hex[:12]}'
    if check_with_gateway and enabled:
        result = await _unsaved(org_id, gateway_id, config).probe()
        if not result.ok:
            raise GatewayCheckFailed(result)
    else:
        _parse(config, strict=True)
    try:
        return await CustomerGatewayStore.set_org_gateway(
            org_id,
            gateway_id,
            config,
            enabled,
            actor,
            remove_member_keys=remove_member_keys,
        )
    except MemberKeysAtRisk as exc:
        raise GatewayKeysWouldBeRemoved(exc.count) from exc


async def set_member_key(
    org_id: UUID,
    user_id: UUID,
    key: str,
    models: list[str],
    *,
    actor: str,
    check_with_gateway: bool,
) -> int:
    """Set or rotate one member's key, granting catalogue aliases. Returns its version.

    With ``check_with_gateway``, the key is saved only if the gateway accepts it. Its
    ``last_validated_at`` is set only if the check could tell the key mattered: a
    gateway whose ``/models`` needs no key accepts any key.
    """
    aliases = [m.strip() for m in models]
    if not aliases:
        raise GatewayAdminError('models is empty; give at least one catalog alias')
    if any(not m for m in aliases):
        raise GatewayAdminError(
            f'models {models!r} has an empty entry; '
            'give a list of non-empty catalog aliases'
        )
    # A key pasted with a trailing newline would otherwise be sent to the gateway as is.
    key = key.strip()
    if not key:
        raise GatewayAdminError('the key is empty')
    # httpx cannot put such a key in a header, which would read as "unreachable".
    if not (key.isascii() and key.isprintable()):
        raise GatewayAdminError(
            'the key has characters that cannot be sent in an HTTP header, such as '
            'a line break, a non-ASCII letter or an invisible character; paste it again'
        )
    # Before the gateway call, so a key for someone who may not hold one never leaves.
    with _store_refusals(org_id, user_id):
        await CustomerGatewayStore.require_key_holder(org_id, user_id)
    # The catalogue check and the credential write are separate transactions, so a
    # concurrent catalogue edit can leave a granted alias that no longer exists. That
    # is harmless: the relay checks the alias against the catalogue on every call.
    stored = await CustomerGatewayStore.get_org_gateway(org_id)
    if stored is None:
        raise GatewayAdminError(f'no gateway config found for org {org_id}')
    config = _parse(stored.config)
    catalog = config.models
    unknown = [m for m in aliases if m not in catalog]
    if unknown:
        raise GatewayAdminError(
            f'models has aliases not in the org catalog: {unknown}; '
            f'known aliases: {sorted(catalog)}'
        )
    validated = False
    if check_with_gateway:
        gateway = _gateway(stored)
        if not isinstance(gateway, SupportsCredentialCheck):
            raise GatewayAdminError(
                f'gateway kind {stored.kind!r} cannot check member keys'
            )
        result = await gateway.check_credential(key)
        if not result.ok:
            raise GatewayCheckFailed(result)
        validated = result.verified
    with _store_refusals(org_id, user_id):
        return await CustomerGatewayStore.set_member_credential(
            org_id,
            user_id,
            key,
            aliases,
            actor,
            validated=validated,
            gateway_base_url=config.base_url,
        )


async def set_member_enabled(
    org_id: UUID, user_id: UUID, enabled: bool, *, actor: str
) -> int:
    """Disabling revokes the member's outstanding inference tokens. Returns the policy version."""
    with _store_refusals(org_id, user_id):
        return await CustomerGatewayStore.set_member_enabled(
            org_id, user_id, enabled, actor
        )


async def member_status(org_id: UUID) -> list[dict[str, Any]]:
    """Masked status per member. Never includes a key."""
    return await CustomerGatewayStore.masked_status(org_id)


async def member_key_status(org_id: UUID, user_id: UUID) -> dict[str, Any] | None:
    """One member's masked status, or None if they hold no key. Never includes a key."""
    rows = await CustomerGatewayStore.masked_status(org_id, user_id)
    return rows[0] if rows else None

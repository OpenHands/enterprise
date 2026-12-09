"""Thin core-side hooks into the SaaS-only secret proxy (proxy secret delivery).

``server.secret_proxy`` is not importable in OSS builds; then proxy delivery is
off: ``enabled()`` is False, no organization is ``available`` and a launch gets
no placeholders. In SaaS builds it is a Super Admin beta: an organization may
use it only when the operator configured the proxy transport, a Super Admin
turned the ``ENABLE_SECRET_PROXY`` Instance switch on and the organization is
on that flag's explicit allowlist (``server.secret_proxy.eligibility``)."""

import logging
from collections.abc import Collection
from typing import Any, NoReturn
from uuid import UUID

from openhands.sdk.secret import StaticSecret

_logger = logging.getLogger(__name__)

_UNSET: Any = object()
_service_module: Any = _UNSET


def _svc() -> Any:
    """Imported lazily: the service imports stores that import callers of this module."""
    global _service_module
    if _service_module is _UNSET:
        try:
            from server.secret_proxy import service as loaded
        except ImportError:  # OSS build
            loaded = None  # type: ignore[assignment]
        _service_module = loaded
    return _service_module


def enabled() -> bool:
    """Whether the operator configured the secret proxy transport.

    A cheap pre-check only: it says nothing about an organization. Every write
    and grant path checks ``available`` (or ``launch_secrets`` does)."""
    svc = _svc()
    return svc is not None and svc.enabled()


async def instance_switch_on() -> bool:
    """The Super Admin Instance boolean (``ENABLE_SECRET_PROXY``) on its own."""
    svc = _svc()
    return svc is not None and await svc.instance_switch_on()


async def available(org_id: UUID | None) -> bool:
    """Whether ``org_id`` may save, change or be granted proxy delivery now."""
    svc = _svc()
    return svc is not None and org_id is not None and await svc.org_eligible(org_id)


async def require_available(org_id: UUID | None) -> None:
    """Reject a write that sets up proxy delivery for an ineligible org."""
    if not await available(org_id):
        from fastapi import HTTPException, status

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail='Proxy delivery is not available for this organization',
        )


def refuse_downgrade() -> NoReturn:
    """Proxy delivery is never turned into direct delivery in place.

    Doing so would hand a value that was kept out of sandboxes to every new
    sandbox without anyone re-entering it. Delete the secret and create a
    direct one instead. Applies whether or not the beta is available.
    """
    from fastapi import HTTPException, status

    raise HTTPException(
        status.HTTP_409_CONFLICT,
        detail='A proxy-delivered secret cannot be changed to direct delivery; '
        'delete it and create a new secret instead',
    )


def refuse_new_hosts() -> NoReturn:
    """A proxy secret gets a new approved host only together with its value.

    A new host receives the value, so a write that adds one must supply the
    value it will receive. Otherwise anyone who may edit the secret could read
    a value they never entered by pointing it at a host they control: another
    admin of a shared secret, or code in a sandbox calling the API with the
    user's ``OPENHANDS_API_KEY``. Removing a host needs no value. Applies
    whether or not the beta is available.
    """
    from fastapi import HTTPException, status

    raise HTTPException(
        status.HTTP_409_CONFLICT,
        detail='An approved host can only be added together with the secret '
        'value; enter the value to add a host',
    )


async def secrets_store_org_id(secrets_store: object) -> UUID | None:
    """The organization a personal secrets store reads and writes, if it has one."""
    resolve = getattr(secrets_store, 'resolve_org_id', None)
    if resolve is None:
        return None
    return await resolve()


async def launch_secrets(
    *,
    user_id: str | None,
    org_id: UUID | None,
    org_only: bool,
    names: Collection[str] | None,
    taken: Collection[str],
    sandbox_id: str,
    conversation_id: UUID,
    personal_only: bool = False,
    sandbox_service: Any = None,
    fail_on_egress: bool = False,
) -> dict[str, StaticSecret]:
    """Placeholders for the proxy-delivered secrets a conversation may use.

    When the deployment requires an egress group, ``sandbox_service`` verifies
    the sandbox first. If it cannot, nothing is minted: a launch goes on
    without placeholders, and an explicit attach (``fail_on_egress``) answers
    409. ``personal_only`` excludes the org's shared proxy-delivered secrets,
    for a personal profile in ``PERSONAL_ONLY`` secrets mode (OHE-3842).
    """
    svc = _svc()
    if svc is None or user_id is None:
        return {}
    try:
        return await svc.launch_secrets(
            user_id=user_id,
            org_id=org_id,
            org_only=org_only,
            personal_only=personal_only,
            names=names,
            taken=taken,
            sandbox_id=sandbox_id,
            conversation_id=conversation_id,
            sandbox_service=sandbox_service,
        )
    except svc.SecretProxyEgressError as exc:
        if fail_on_egress:
            from fastapi import HTTPException, status

            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        _logger.warning(
            'Proxy-delivered secrets withheld from sandbox %s: egress group '
            'not verified',
            sandbox_id,
        )
        return {}

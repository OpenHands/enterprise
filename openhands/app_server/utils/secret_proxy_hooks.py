"""Thin core-side hooks into the SaaS-only secret proxy (proxy secret delivery).

``server.secret_proxy`` is not importable in OSS builds; then proxy delivery is
off: ``enabled()`` is False and a launch gets no placeholders. In SaaS builds
the same holds unless the deployment switch is on."""

from collections.abc import Collection
from typing import Any
from uuid import UUID

from openhands.sdk.secret import StaticSecret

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
    """Whether a secret may be saved with proxy delivery on this deployment."""
    svc = _svc()
    return svc is not None and svc.enabled()


def require_enabled() -> None:
    """Reject saving a secret with proxy delivery where no secret proxy runs."""
    if not enabled():
        from fastapi import HTTPException, status

        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail='Proxy delivery is not enabled on this deployment',
        )


async def launch_secrets(
    *,
    user_id: str | None,
    org_id: UUID | None,
    org_only: bool,
    names: Collection[str] | None,
    taken: Collection[str],
    sandbox_id: str,
    conversation_id: UUID,
) -> dict[str, StaticSecret]:
    """Placeholders for the proxy-delivered secrets a conversation may use."""
    svc = _svc()
    if svc is None or user_id is None:
        return {}
    return await svc.launch_secrets(
        user_id=user_id,
        org_id=org_id,
        org_only=org_only,
        names=names,
        taken=taken,
        sandbox_id=sandbox_id,
        conversation_id=conversation_id,
    )

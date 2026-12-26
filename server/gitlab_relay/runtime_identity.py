"""The sandbox pod identity the relay binds a lease to.

Enterprise does not decide which pod is calling: the Runtime API does, from
the pod UID it pinned at admission. This module defines the exact input the
Runtime API must provide and refuses everything else. A Runtime API that does
not declare the capability below (every release before pod identity shipped)
answers every lookup "unavailable", and the brokered path stays closed.

Required Runtime API contract (version ``openhands.pod-identity/v1``):

``GET {runtime_api}/capabilities`` (``X-API-Key``) answers
``{"capabilities": ["openhands.pod-identity/v1", ...]}``. Enterprise launches
no brokered sandbox unless the capability is listed.

``GET {runtime_api}/sessions/{sandbox_id}/pod-identity`` (``X-API-Key``)
answers::

    {
      "capability": "openhands.pod-identity/v1",
      "session_id": "<sandbox_id>",
      "observed_at": "<RFC 3339 time the Runtime API read the pod>",
      "pods": [
        {
          "uid": "<metadata.uid>",
          "ip": "<status.podIP>",
          "phase": "Running",
          "ready": true,
          "admission_pinned": true
        }
      ]
    }

``pods`` lists every pod the Runtime API associates with the session, in any
phase, read from the Kubernetes API at request time (not from a cache older
than ``POD_IDENTITY_MAX_AGE_SECONDS``). ``admission_pinned`` is true only for
a pod whose UID the Runtime API recorded through its admission path for that
session. A 404 means the session has no pod. Anything else (another
capability, a different session id, no or several eligible pods, an eligible
pod without IP, a stale or missing ``observed_at``) denies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from server.gitlab_relay.config import (
    POD_IDENTITY_CAPABILITY,
    POD_IDENTITY_MAX_AGE_SECONDS,
)

_logger = logging.getLogger(__name__)


class PodIdentityUnavailable(Exception):
    """No verified pod identity: the caller must deny."""


@dataclass(frozen=True)
class PodIdentity:
    """The one eligible running pod of a sandbox, as the Runtime API read it."""

    sandbox_id: str
    pod_uid: str
    pod_ip: str


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def parse_pod_identity(
    sandbox_id: str, payload: Any, now: datetime | None = None
) -> PodIdentity:
    """Validate a ``pod-identity`` answer for ``sandbox_id``.

    Raises ``PodIdentityUnavailable`` unless the answer names exactly one
    eligible pod (running, ready, admission-pinned, with a UID and an IP) and
    is fresh.
    """
    if not isinstance(payload, dict):
        raise PodIdentityUnavailable('malformed answer')
    if payload.get('capability') != POD_IDENTITY_CAPABILITY:
        raise PodIdentityUnavailable('capability not declared')
    if payload.get('session_id') != sandbox_id:
        raise PodIdentityUnavailable('answer names another session')
    observed_at = _parse_time(payload.get('observed_at'))
    now = now or datetime.now(UTC)
    if observed_at is None:
        raise PodIdentityUnavailable('no observation time')
    age = now - observed_at
    if age > timedelta(seconds=POD_IDENTITY_MAX_AGE_SECONDS) or age < timedelta(
        seconds=-POD_IDENTITY_MAX_AGE_SECONDS
    ):
        raise PodIdentityUnavailable('stale observation')
    pods = payload.get('pods')
    if not isinstance(pods, list):
        raise PodIdentityUnavailable('malformed pod list')
    eligible = [
        pod
        for pod in pods
        if isinstance(pod, dict)
        and pod.get('phase') == 'Running'
        and pod.get('ready') is True
        and pod.get('admission_pinned') is True
    ]
    if len(eligible) != 1:
        # None is a stopped or starting sandbox; several are ambiguous.
        raise PodIdentityUnavailable(f'{len(eligible)} eligible pods')
    pod = eligible[0]
    uid, ip = pod.get('uid'), pod.get('ip')
    if not isinstance(uid, str) or not uid or not isinstance(ip, str) or not ip:
        raise PodIdentityUnavailable('eligible pod has no uid or ip')
    return PodIdentity(sandbox_id=sandbox_id, pod_uid=uid, pod_ip=ip)


def capabilities_declare_pod_identity(payload: Any) -> bool:
    """Whether a ``/capabilities`` answer lists the pod-identity capability."""
    if not isinstance(payload, dict):
        return False
    capabilities = payload.get('capabilities')
    return isinstance(capabilities, list) and POD_IDENTITY_CAPABILITY in capabilities


async def _with_remote_sandbox_service(callback, sandbox_id: str | None = None):
    """Run ``callback(service)`` on the Runtime API sandbox service.

    That is the provider that has ``sandbox_id``, or without one the provider
    new sandboxes start on. Raises ``PodIdentityUnavailable`` for any other
    sandbox backend: only the Runtime API can declare the capability.
    """
    # Imported lazily: the app server config graph imports this package's
    # callers.
    from openhands.app_server.config import get_sandbox_service
    from openhands.app_server.sandbox.remote_sandbox_service import (
        RemoteSandboxService,
    )
    from openhands.app_server.sandbox.routing_sandbox_service import (
        active_provider,
        provider_of,
    )
    from openhands.app_server.services.injector import InjectorState
    from openhands.app_server.user.specifiy_user_context import (
        ADMIN,
        USER_CONTEXT_ATTR,
    )

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_sandbox_service(state) as sandbox_service:
        provider = (
            await provider_of(sandbox_service, sandbox_id)
            if sandbox_id is not None
            else active_provider(sandbox_service)
        )
        if not isinstance(provider, RemoteSandboxService):
            raise PodIdentityUnavailable('sandbox backend has no pod identity')
        return await callback(provider)


async def runtime_declares_pod_identity() -> bool:
    """Whether the Runtime API declares the pod-identity capability.

    False on any failure: launches then refuse brokered mode.
    """
    try:
        payload = await _with_remote_sandbox_service(
            lambda service: service.get_runtime_capabilities()
        )
    except Exception:
        _logger.warning('gitlab_relay:capability_lookup_failed', exc_info=True)
        return False
    return capabilities_declare_pod_identity(payload)


async def lookup_pod_identity(sandbox_id: str) -> PodIdentity:
    """The sandbox's one eligible pod, read live from the Runtime API.

    Raises ``PodIdentityUnavailable`` on any failure, never returns a guess.
    """
    try:
        payload = await _with_remote_sandbox_service(
            lambda service: service.get_pod_identity(sandbox_id), sandbox_id
        )
    except PodIdentityUnavailable:
        raise
    except Exception as exc:
        raise PodIdentityUnavailable('pod identity lookup failed') from exc
    if payload is None:
        raise PodIdentityUnavailable('sandbox has no pod')
    return parse_pod_identity(sandbox_id, payload)

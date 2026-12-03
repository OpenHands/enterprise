"""Managed tool confirmation at agent-server launch (opt-in, K8s agent only).

In managed mode the agent server accepts an explicit tool-confirmation
decision only with an App Server attestation (see the Enterprise
``server/auth/confirmation_attestation.py``). It learns this from two launch
settings, and from nothing else:

* ``OH_MANAGED_CONFIRMATION=1``
* ``OH_CONFIRMATION_ATTESTATION_JWKS``: the App Server's **public** JWKS.

Only the trusted launch path sets them. ``RESERVED_AGENT_SERVER_ENV_VARS`` are
removed from every other source (``OH_AGENT_SERVER_ENV``, a sandbox spec's
``initial_env``, a caller's ``extra_env``), so a caller cannot turn managed
mode on with its own key or turn it off for a managed run.

The App Server here only carries what a registered provider hands it. The
Enterprise server registers one when it is configured (see ``saas_server.py``).
Without a provider, or when the provider fails, nothing is managed and the
launch is exactly what it was before.

Supported topology: ``K8sAgentSandboxService`` only. Its ``POST /api/init``
``env`` is applied with ``os.environ.update`` in the agent-server process
before its conversation services start. The agent server's frozen ``Config``
is built at boot and does not see it. So managed mode depends on the agent
server reading these two variables from its process environment when
conversations start or decisions arrive. Enterprise does not take that on
trust: a decision is forwarded only when the runtime itself reports
``managed_confirmation: true``.

Which sandboxes are managed. A managed agent server accepts only
``ExplicitConfirm`` conversations (SDK v15), so management follows the
conversation, not the deployment:

* A new sandbox is launched managed only when the caller selects a key with
  ``managed_launch_selected(key_id)``. The conversation start path selects
  one only for a conversation whose effective settings confirm every action
  without the LLM analyzer (``managed_key_id_for_conversation``), and only
  when a launch (a usable signer) is available. Once selected, the launch
  must still have that key when the sandbox is claimed, or the start fails;
  it never falls back to unmanaged. Every other caller (the sandbox API,
  older code) gets an unmanaged runtime, as before the rollout.
* Reuse never crosses the boundary, in either direction: a sandbox's
  managed state is its stored ``managed_confirmation_key_id``
  (``sandbox_managed_key_id``).
* Resume keeps a sandbox's original state (``managed_launch_for_resume``):
  an unmanaged sandbox resumes unmanaged; a managed one resumes only with
  the same key, and otherwise fails closed.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

_logger = logging.getLogger(__name__)

MANAGED_CONFIRMATION_ENV = 'OH_MANAGED_CONFIRMATION'
ATTESTATION_JWKS_ENV = 'OH_CONFIRMATION_ATTESTATION_JWKS'
MANAGED_CONFIRMATION_ENV_VARS = frozenset(
    {MANAGED_CONFIRMATION_ENV, ATTESTATION_JWKS_ENV}
)
# Names only the trusted launch path may set on an agent server. The App
# Server's private signer settings never reach one at all.
APP_SERVER_ONLY_ENV_VARS = frozenset(
    {'CONFIRMATION_ATTESTATION_PRIVATE_KEY', 'CONFIRMATION_ATTESTATION_KEY_ID'}
)
RESERVED_AGENT_SERVER_ENV_VARS = (
    APP_SERVER_ONLY_ENV_VARS | MANAGED_CONFIRMATION_ENV_VARS
)

# JWK members that carry private or symmetric key material.
_PRIVATE_JWK_MEMBERS = frozenset({'d', 'p', 'q', 'dp', 'dq', 'qi', 'oth', 'k'})
_KEY_ID_PATTERN = re.compile(r'^[A-Za-z0-9._:-]{1,128}$')


class ManagedConfirmationError(ValueError):
    """The launch configuration is unusable; managed mode stays off."""


@dataclass(frozen=True)
class ManagedConfirmationLaunch:
    """What a managed agent server is launched with: public material only."""

    key_id: str
    jwks: dict[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.key_id, str) or not _KEY_ID_PATTERN.match(self.key_id):
            raise ManagedConfirmationError('Invalid attestation key id')
        keys = self.jwks.get('keys') if isinstance(self.jwks, dict) else None
        if not isinstance(keys, list) or not keys:
            raise ManagedConfirmationError('The JWKS has no keys')
        for key in keys:
            if not isinstance(key, dict) or _PRIVATE_JWK_MEMBERS & key.keys():
                raise ManagedConfirmationError('The JWKS must hold public keys only')
            if key.get('kty') != 'EC' or key.get('crv') != 'P-256':
                raise ManagedConfirmationError('The JWKS must hold P-256 keys')
        if self.key_id not in {key.get('kid') for key in keys}:
            raise ManagedConfirmationError('The JWKS does not hold the signing key')

    def env(self) -> dict[str, str]:
        return {
            MANAGED_CONFIRMATION_ENV: '1',
            ATTESTATION_JWKS_ENV: json.dumps(self.jwks, separators=(',', ':')),
        }


ManagedConfirmationProvider = Callable[[], ManagedConfirmationLaunch | None]
_provider: ManagedConfirmationProvider | None = None


def set_managed_confirmation_provider(
    provider: ManagedConfirmationProvider | None,
) -> None:
    """Register (or, with ``None``, remove) the launch provider."""
    global _provider
    _provider = provider


def get_managed_confirmation_launch() -> ManagedConfirmationLaunch | None:
    """The launch settings for a new managed agent server, or ``None``.

    ``None`` when no provider is registered, when the provider declines, when
    it fails, or when this SDK cannot create explicit-confirmation
    conversations: a managed runtime that only ever gets non-explicit
    conversations would gain nothing.
    """
    if _provider is None or explicit_confirm_policy() is None:
        return None
    try:
        # Typed as ``object``: the provider is registered at runtime, and a
        # wrong result is checked here rather than trusted.
        launch: object = _provider()
    except Exception:
        _logger.exception('managed_confirmation_provider_failed')
        return None
    if launch is None or isinstance(launch, ManagedConfirmationLaunch):
        return launch
    _logger.error('managed_confirmation_provider_invalid')
    return None


def strip_reserved_env(env: dict[str, str]) -> dict[str, str]:
    """Remove every reserved name, in place, and return ``env``."""
    for name in RESERVED_AGENT_SERVER_ENV_VARS:
        env.pop(name, None)
    return env


def explicit_confirm_policy() -> Any | None:
    """``ExplicitConfirm()`` from the SDK, or ``None`` when this SDK has none.

    Imported lazily: the pinned SDK may predate it, and then managed launch
    stays off instead of failing at import time.
    """
    try:
        from openhands.sdk.security.confirmation_policy import (  # type: ignore[attr-defined]
            ExplicitConfirm,
        )
    except ImportError:
        return None
    return ExplicitConfirm()


def managed_confirmation_policy(
    *,
    confirmation_mode: bool,
    security_analyzer: str | None,
    sandbox_key_id: str | None,
) -> Any | None:
    """The policy for a new conversation on a sandbox, or ``None`` for the
    settings default.

    ``ExplicitConfirm`` only when every one of these holds:

    * the user's settings ask to confirm every action (confirmation mode on,
      no LLM risk analyzer: ``ConfirmRisky`` stays as it is);
    * the sandbox was launched managed (``sandbox_key_id``, recorded at
      ``/api/init``);
    * managed launch is still configured, with the same key.

    A sandbox launched before the opt-in, or under a rotated key, gets the
    unchanged legacy policy.
    """
    if sandbox_key_id is None or not wants_managed_confirmation(
        confirmation_mode=confirmation_mode, security_analyzer=security_analyzer
    ):
        return None
    launch = get_managed_confirmation_launch()
    if launch is None or launch.key_id != sandbox_key_id:
        return None
    return explicit_confirm_policy()


def wants_managed_confirmation(
    *, confirmation_mode: bool, security_analyzer: str | None
) -> bool:
    """Whether settings ask to confirm every action without the LLM analyzer.

    Exactly the settings ``managed_confirmation_policy`` turns into
    ``ExplicitConfirm``; ``ConfirmRisky`` (the ``llm`` analyzer) and
    confirmation off are never managed.
    """
    return bool(confirmation_mode) and (security_analyzer or '').lower() != 'llm'


def managed_key_id_for_conversation(
    *, confirmation_mode: bool, security_analyzer: str | None
) -> str | None:
    """The key id a new conversation's sandbox must be managed with.

    ``None`` means the conversation needs an unmanaged runtime: its settings
    do not ask for explicit confirmation, or no managed launch is available
    (rollout off, no usable signer, an SDK without ``ExplicitConfirm``).
    """
    if not wants_managed_confirmation(
        confirmation_mode=confirmation_mode, security_analyzer=security_analyzer
    ):
        return None
    launch = get_managed_confirmation_launch()
    return launch.key_id if launch is not None else None


def sandbox_managed_key_id(sandbox: Any) -> str | None:
    """The key id a sandbox was launched managed with, ``None`` if unmanaged."""
    key_id = getattr(sandbox, 'managed_confirmation_key_id', None)
    return key_id if isinstance(key_id, str) else None


_selected_managed_key_id: ContextVar[str | None] = ContextVar(
    'managed_confirmation_selected_key_id', default=None
)


@contextmanager
def managed_launch_selected(key_id: str | None) -> Iterator[None]:
    """Launch the sandbox started inside this block managed under ``key_id``.

    ``None`` (and the default everywhere else) means an unmanaged sandbox.
    """
    token = _selected_managed_key_id.set(key_id)
    try:
        yield
    finally:
        _selected_managed_key_id.reset(token)


def selected_managed_key_id() -> str | None:
    return _selected_managed_key_id.get()


def managed_launch_for_new_sandbox() -> ManagedConfirmationLaunch | None:
    """The launch for a sandbox starting now.

    ``None`` when no key was selected (an unmanaged start, unchanged). When
    one was, the current launch must still have that key: raises
    ``ManagedConfirmationError`` if managed launch is no longer available or
    the key changed during the request, so a selected managed start never
    becomes unmanaged (or managed under another key).
    """
    key_id = selected_managed_key_id()
    if key_id is None:
        return None
    launch = get_managed_confirmation_launch()
    if launch is None:
        raise ManagedConfirmationError(
            'Managed confirmation is no longer available for this conversation'
        )
    if launch.key_id != key_id:
        raise ManagedConfirmationError(
            'The attestation key changed while the conversation was starting'
        )
    return launch


def managed_launch_for_resume(
    sandbox_key_id: str | None,
) -> ManagedConfirmationLaunch | None:
    """The launch for resuming a sandbox, keeping its original managed state.

    ``None`` for a sandbox that was launched unmanaged. For a managed one, the
    current launch with the same key; raises ``ManagedConfirmationError``
    when managed launch is no longer configured or the key changed, so a
    managed sandbox never comes back unmanaged (or under another key).
    """
    if sandbox_key_id is None:
        return None
    launch = get_managed_confirmation_launch()
    if launch is None:
        raise ManagedConfirmationError(
            'Managed confirmation is not configured; a managed sandbox cannot resume'
        )
    if launch.key_id != sandbox_key_id:
        raise ManagedConfirmationError(
            'The attestation key changed; a managed sandbox cannot resume under it'
        )
    return launch

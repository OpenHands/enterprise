"""Organization verification requirement: a floor on conversation confirmation.

An organization admin can turn on *Require confirmation* (Organization
Defaults > Verification). While it is on, the org's own ``confirmation_mode``
and ``security_analyzer`` become a floor: a member's settings may be stricter
than the org's, never weaker.

Strength is ranked on the policy the SDK itself builds at launch
(``ConversationSettings.create_request`` uses ``_build_confirmation_policy`` and
``_build_security_analyzer``); :func:`build_confirmation_policy` and
:func:`build_security_analyzer` call that same mapping, so launch, strength and
the resume re-apply cannot drift apart:

====================================  =================  ========
settings                              policy             strength
====================================  =================  ========
``confirmation_mode`` off             ``NeverConfirm``   0
on, ``security_analyzer == 'llm'``    ``ConfirmRisky``   1
on, any other analyzer (``none``)     ``AlwaysConfirm``  2
====================================  =================  ========

Everything here is pure: the settings store applies :func:`clamp_conversation_settings`
right after the org/member merge, the settings write path uses
:func:`guard_member_conversation_write`, and conversation start checks the
built request with :func:`assert_request_meets_requirement`.

Coverage boundary: these helpers protect the app server's settings, its
conversation-start request and its resume hook. The agent server pinned by this
repository (1.66.0) still accepts ``POST /api/conversations/{id}/confirmation_policy``
and ``/security_analyzer`` from any holder of the sandbox session key, and has no
persisted policy floor of its own, so a running conversation can be weakened
from inside its session. Closing that needs an agent-server change.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import ConfirmationPolicyBase
from openhands.sdk.settings import ConversationSettings

#: The conversation-settings keys the requirement governs.
LOCKED_CONVERSATION_KEYS: tuple[str, ...] = ('confirmation_mode', 'security_analyzer')

NEVER_CONFIRM = 0
CONFIRM_RISKY = 1
ALWAYS_CONFIRM = 2


class OrgVerificationRequirement(BaseModel):
    """The floor an org's *Require confirmation* sets, as surfaced to clients.

    Carries the org's own values (confirmation is always on while the
    requirement is). Launch and display only: never persisted from a
    ``Settings`` instance.
    """

    confirmation_mode: bool = True
    security_analyzer: str | None = None

    @property
    def strength(self) -> int:
        return confirmation_strength(self.confirmation_mode, self.security_analyzer)


class VerificationRequirementError(ValueError):
    """A write or launch would fall below the organization's floor.

    Routes return the static public messages below, never ``str(exc)``.
    """

    code = 'org_verification_required'


#: Public copy for a member whose settings save is below the org's floor.
MEMBER_VERIFICATION_REQUIRED_MESSAGE = (
    'Your organization requires confirmation; these verification '
    'settings cannot be weaker than the organization default.'
)

#: Public copy for an org admin update that the requirement refuses.
ADMIN_VERIFICATION_REQUIRED_MESSAGE = (
    'Require confirmation needs the organization default confirmation mode to be on.'
)


def _sdk_conversation_settings(
    confirmation_mode: Any, security_analyzer: Any
) -> ConversationSettings:
    """Normalized settings for the SDK's private launch builders.

    Raw values can come from persisted JSON, so they are normalized first: only
    a literal ``True`` turns confirmation on, and a non-string analyzer counts
    as none (the builders call ``.lower()`` on it). ``model_construct``: the
    builders match the analyzer string case-insensitively, but the field's
    validator only accepts lower case.
    """
    return ConversationSettings.model_construct(
        confirmation_mode=confirmation_mode is True,
        security_analyzer=(
            security_analyzer if isinstance(security_analyzer, str) else None
        ),
    )


def build_confirmation_policy(
    confirmation_mode: Any, security_analyzer: Any
) -> ConfirmationPolicyBase:
    """The confirmation policy a conversation launched with these settings gets.

    Delegates to the SDK's own launch mapping: off is ``NeverConfirm``; on with
    the ``llm`` analyzer (any case) is ``ConfirmRisky``; on otherwise, with no
    analyzer included, is ``AlwaysConfirm``.
    """
    return _sdk_conversation_settings(
        confirmation_mode, security_analyzer
    )._build_confirmation_policy()


def build_security_analyzer(security_analyzer: Any) -> SecurityAnalyzerBase | None:
    """The security analyzer a conversation launched with this setting gets."""
    return _sdk_conversation_settings(
        False, security_analyzer
    )._build_security_analyzer()


def confirmation_strength(confirmation_mode: Any, security_analyzer: Any) -> int:
    """Rank a (confirmation_mode, security_analyzer) pair; higher is stricter.

    Ranks exactly what launch would build from these settings.
    """
    strength = policy_strength(
        build_confirmation_policy(confirmation_mode, security_analyzer),
        build_security_analyzer(security_analyzer),
    )
    if strength is None:  # The SDK built a policy type this module cannot rank.
        raise TypeError('Unrecognized confirmation policy from settings')
    return strength


def _strength_of(settings: dict[str, Any]) -> int:
    return confirmation_strength(
        settings.get('confirmation_mode'), settings.get('security_analyzer')
    )


def requirement_from_org_settings(
    required: bool | None, org_conversation_settings: dict[str, Any]
) -> OrgVerificationRequirement | None:
    """The requirement an org imposes, or ``None`` when it imposes none.

    ``required`` is the org's *Require confirmation* switch. An org whose own
    confirmation is off imposes no floor even with the switch on. An admin
    update cannot create that combination (see
    ``OrgStore._check_verification_transition``), but a preexisting or directly
    written row can; it is treated as imposing nothing rather than locking
    members to ``NeverConfirm``.
    """
    if required is not True:
        return None
    if org_conversation_settings.get('confirmation_mode') is not True:
        return None
    return OrgVerificationRequirement(
        confirmation_mode=True,
        security_analyzer=org_conversation_settings.get('security_analyzer'),
    )


def clamp_conversation_settings(
    merged: dict[str, Any], requirement: OrgVerificationRequirement | None
) -> dict[str, Any]:
    """Raise merged conversation settings to the requirement's floor.

    Returns a new dict. A member's pair stricter than or as strict as the floor
    is kept whole; a weaker one is replaced, both keys together, by the org's.
    """
    if requirement is None or _strength_of(merged) >= requirement.strength:
        return dict(merged)
    return {
        **merged,
        'confirmation_mode': requirement.confirmation_mode,
        'security_analyzer': requirement.security_analyzer,
    }


def guard_member_conversation_write(
    *,
    incoming: dict[str, Any],
    stored_member_diff: dict[str, Any],
    org_conversation_settings: dict[str, Any],
    requirement: OrgVerificationRequirement | None,
) -> dict[str, Any]:
    """The conversation-settings diff to persist for a member's settings save.

    ``incoming`` is the full conversation dump of the ``Settings`` being stored,
    which came from a (clamped) ``load()`` plus the client's update.

    With no requirement the incoming dump is returned unchanged (today's
    behavior). With one:

    - an incoming pair weaker than the floor raises
      :class:`VerificationRequirementError`;
    - an incoming pair equal to the clamped view of what is stored (the client
      echoed what it was shown) keeps the member's stored override, so it
      applies again once the requirement is turned off;
    - any other pair (a stricter choice) is persisted as the member's override.
    """
    if requirement is None:
        return dict(incoming)
    if _strength_of(incoming) < requirement.strength:
        raise VerificationRequirementError(MEMBER_VERIFICATION_REQUIRED_MESSAGE)
    stored_view = clamp_conversation_settings(
        {**org_conversation_settings, **stored_member_diff}, requirement
    )
    incoming_pair = {key: incoming.get(key) for key in LOCKED_CONVERSATION_KEYS}
    shown_pair = {key: stored_view.get(key) for key in LOCKED_CONVERSATION_KEYS}
    if incoming_pair != shown_pair:
        return dict(incoming)
    result = {
        key: value
        for key, value in incoming.items()
        if key not in LOCKED_CONVERSATION_KEYS
    }
    for key in LOCKED_CONVERSATION_KEYS:
        if key in stored_member_diff:
            result[key] = stored_member_diff[key]
    return result


def policy_strength(confirmation_policy: Any, security_analyzer: Any) -> int | None:
    """Rank an SDK confirmation policy object, or ``None`` when it is unknown.

    ``ConfirmRisky`` counts as risky-only confirmation when an analyzer is set
    and ``confirm_unknown`` is on (the defaults the settings build). Without an
    analyzer the SDK rates every action ``UNKNOWN``, so it confirms everything
    when ``confirm_unknown`` is on. With ``confirm_unknown`` off, unrated actions
    run unconfirmed, which is ranked as never confirming (fail closed).
    """
    name = type(confirmation_policy).__name__
    if name == 'NeverConfirm':
        return NEVER_CONFIRM
    if name == 'AlwaysConfirm':
        return ALWAYS_CONFIRM
    if name == 'ConfirmRisky':
        if getattr(confirmation_policy, 'confirm_unknown', True) is not True:
            return NEVER_CONFIRM
        return CONFIRM_RISKY if security_analyzer is not None else ALWAYS_CONFIRM
    return None


def assert_request_meets_requirement(
    request: Any, requirement: OrgVerificationRequirement | None
) -> None:
    """Launch invariant: refuse a start request below the org's floor.

    The request is built from settings the store already clamped, so this only
    fails if a code path sets ``confirmation_policy`` or ``security_analyzer``
    some other way. It fails closed on a policy type it does not know.
    """
    if requirement is None:
        return
    strength = policy_strength(
        getattr(request, 'confirmation_policy', None),
        getattr(request, 'security_analyzer', None),
    )
    if strength is None or strength < requirement.strength:
        raise VerificationRequirementError(
            'Conversation start refused: its confirmation policy is weaker than '
            'the one your organization requires.'
        )

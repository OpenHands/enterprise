"""Pure tests for the organization verification requirement (Require confirmation)."""

from types import SimpleNamespace

import pytest

from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.verification_requirement import (
    ALWAYS_CONFIRM,
    CONFIRM_RISKY,
    NEVER_CONFIRM,
    OrgVerificationRequirement,
    VerificationRequirementError,
    assert_request_meets_requirement,
    clamp_conversation_settings,
    confirmation_strength,
    guard_member_conversation_write,
    policy_strength,
    requirement_from_org_settings,
)
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer
from openhands.sdk.settings import ConversationSettings

ORG_RISKY = {'confirmation_mode': True, 'security_analyzer': 'llm', 'max_iterations': 7}
ORG_ALWAYS = {'confirmation_mode': True, 'security_analyzer': 'none'}
RISKY = OrgVerificationRequirement(security_analyzer='llm')
ALWAYS = OrgVerificationRequirement(security_analyzer='none')


@pytest.mark.parametrize(
    'mode,analyzer,expected',
    [
        (False, 'llm', NEVER_CONFIRM),
        (False, None, NEVER_CONFIRM),
        (None, 'none', NEVER_CONFIRM),
        (True, 'llm', CONFIRM_RISKY),
        (True, 'LLM', CONFIRM_RISKY),
        (True, 'none', ALWAYS_CONFIRM),
        (True, None, ALWAYS_CONFIRM),
    ],
)
def test_confirmation_strength_matches_sdk_policy(mode, analyzer, expected):
    assert confirmation_strength(mode, analyzer) == expected
    if mode is not None and analyzer in ('llm', 'none', None):
        built = ConversationSettings(
            confirmation_mode=mode, security_analyzer=analyzer
        )._build_confirmation_policy()
        assert policy_strength(built, analyzer if analyzer == 'llm' else None) == (
            expected
        )


# --- requirement_from_org_settings: disabled/default --------------------------


def test_requirement_is_none_when_switch_is_off_by_default():
    assert requirement_from_org_settings(False, ORG_RISKY) is None
    assert requirement_from_org_settings(None, ORG_RISKY) is None


def test_requirement_is_none_when_org_confirmation_is_off():
    assert requirement_from_org_settings(True, {'confirmation_mode': False}) is None


def test_requirement_carries_org_values():
    assert requirement_from_org_settings(True, ORG_RISKY) == RISKY


# --- clamp ---------------------------------------------------------------------


def test_clamp_without_requirement_keeps_member_override():
    merged = {'confirmation_mode': False, 'security_analyzer': 'llm'}
    assert clamp_conversation_settings(merged, None) == merged


def test_clamp_raises_weaker_member_pair_to_org_floor():
    merged = {**ORG_RISKY, 'confirmation_mode': False}
    clamped = clamp_conversation_settings(merged, RISKY)
    assert clamped['confirmation_mode'] is True
    assert clamped['security_analyzer'] == 'llm'
    assert clamped['max_iterations'] == 7
    assert merged['confirmation_mode'] is False  # input not mutated


def test_clamp_replaces_both_keys_together():
    merged = {'confirmation_mode': True, 'security_analyzer': 'llm'}
    assert clamp_conversation_settings(merged, ALWAYS) == {
        'confirmation_mode': True,
        'security_analyzer': 'none',
    }


def test_clamp_keeps_stricter_member_choice():
    merged = {'confirmation_mode': True, 'security_analyzer': 'none'}
    assert clamp_conversation_settings(merged, RISKY) == merged


# --- write guard -----------------------------------------------------------------


def test_guard_without_requirement_returns_incoming_unchanged():
    incoming = {'confirmation_mode': False, 'security_analyzer': 'llm'}
    assert (
        guard_member_conversation_write(
            incoming=incoming,
            stored_member_diff={},
            org_conversation_settings=ORG_RISKY,
            requirement=None,
        )
        == incoming
    )


def test_guard_refuses_weaker_write():
    with pytest.raises(VerificationRequirementError):
        guard_member_conversation_write(
            incoming={**ORG_RISKY, 'confirmation_mode': False},
            stored_member_diff={},
            org_conversation_settings=ORG_RISKY,
            requirement=RISKY,
        )
    with pytest.raises(VerificationRequirementError):
        guard_member_conversation_write(
            incoming={**ORG_ALWAYS, 'security_analyzer': 'llm'},
            stored_member_diff={},
            org_conversation_settings=ORG_ALWAYS,
            requirement=ALWAYS,
        )


def test_guard_echo_preserves_stored_member_override():
    stored = {'confirmation_mode': False, 'max_iterations': 3}
    shown = clamp_conversation_settings({**ORG_RISKY, **stored}, RISKY)
    result = guard_member_conversation_write(
        incoming={**shown, 'max_iterations': 4},
        stored_member_diff=stored,
        org_conversation_settings=ORG_RISKY,
        requirement=RISKY,
    )
    assert result['confirmation_mode'] is False
    assert 'security_analyzer' not in result
    assert result['max_iterations'] == 4


def test_guard_persists_stricter_member_choice():
    result = guard_member_conversation_write(
        incoming={**ORG_RISKY, 'security_analyzer': 'none'},
        stored_member_diff={'confirmation_mode': False},
        org_conversation_settings=ORG_RISKY,
        requirement=RISKY,
    )
    assert result['confirmation_mode'] is True
    assert result['security_analyzer'] == 'none'


# --- policy objects and launch invariant -----------------------------------------


def test_policy_strength_of_sdk_policies():
    analyzer = LLMSecurityAnalyzer()
    assert policy_strength(NeverConfirm(), analyzer) == NEVER_CONFIRM
    assert policy_strength(AlwaysConfirm(), None) == ALWAYS_CONFIRM
    assert policy_strength(ConfirmRisky(), analyzer) == CONFIRM_RISKY
    # No analyzer: every action is UNKNOWN, which ConfirmRisky confirms.
    assert policy_strength(ConfirmRisky(), None) == ALWAYS_CONFIRM
    assert policy_strength(ConfirmRisky(confirm_unknown=False), None) == (NEVER_CONFIRM)
    assert policy_strength(object(), None) is None


def test_launch_invariant_is_a_noop_without_requirement():
    request = SimpleNamespace(
        confirmation_policy=NeverConfirm(), security_analyzer=None
    )
    assert_request_meets_requirement(request, None)


def test_launch_invariant_accepts_request_built_from_clamped_settings():
    settings = ConversationSettings.model_validate(
        clamp_conversation_settings(
            {'confirmation_mode': False, 'security_analyzer': 'llm'}, RISKY
        )
    )
    request = SimpleNamespace(
        confirmation_policy=settings._build_confirmation_policy(),
        security_analyzer=settings._build_security_analyzer(),
    )
    assert_request_meets_requirement(request, RISKY)


@pytest.mark.parametrize(
    'policy,analyzer,requirement',
    [
        (NeverConfirm(), None, RISKY),
        (ConfirmRisky(), LLMSecurityAnalyzer(), ALWAYS),
        (object(), None, RISKY),
    ],
)
def test_launch_invariant_refuses_weaker_or_unknown_policy(
    policy, analyzer, requirement
):
    request = SimpleNamespace(confirmation_policy=policy, security_analyzer=analyzer)
    with pytest.raises(VerificationRequirementError):
        assert_request_meets_requirement(request, requirement)


# --- Settings field: display/launch only -----------------------------------------


def test_settings_update_ignores_client_supplied_requirement():
    settings = Settings()
    settings.update({'org_verification_requirement': {'security_analyzer': 'none'}})
    assert settings.org_verification_requirement is None

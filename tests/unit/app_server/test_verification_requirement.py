"""Pure tests for the organization verification requirement (Require confirmation)."""

from types import SimpleNamespace

import pytest

from openhands.app_server.app_conversation.app_conversation_service_base import (
    AppConversationServiceBase,
)
from openhands.app_server.sandbox.verification_resume import (
    requirement_policy_payloads,
)
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.verification_requirement import (
    ALWAYS_CONFIRM,
    CONFIRM_RISKY,
    NEVER_CONFIRM,
    OrgVerificationRequirement,
    VerificationRequirementError,
    assert_request_meets_requirement,
    build_confirmation_policy,
    build_security_analyzer,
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


# --- one settings -> policy mapping: launch, strength, resume ------------------

_MODES = [None, False, True]
_ANALYZERS = [None, 'none', 'llm', 'LLM', 'Llm', 'unknown']


def _launch_policy_and_analyzer(mode, analyzer):
    """What the shipped launch builds: both the regular and the ACP start path
    hand the user's ConversationSettings to ``create_request``, which fills the
    request from ``_start_request_kwargs``."""
    settings = ConversationSettings.model_construct(
        confirmation_mode=mode, security_analyzer=analyzer
    )
    kwargs = settings._start_request_kwargs(agent=object())
    return kwargs['confirmation_policy'], kwargs['security_analyzer']


@pytest.mark.parametrize('analyzer', _ANALYZERS)
@pytest.mark.parametrize('mode', _MODES)
def test_shared_mapping_matches_launch_and_select(mode, analyzer):
    policy, launch_analyzer = _launch_policy_and_analyzer(mode, analyzer)

    assert build_confirmation_policy(mode, analyzer) == policy
    assert build_security_analyzer(analyzer) == launch_analyzer
    assert (
        AppConversationServiceBase._select_confirmation_policy(
            None,  # type: ignore[arg-type]
            mode,
            analyzer,
        )
        == policy
    )
    assert confirmation_strength(mode, analyzer) == policy_strength(
        policy, launch_analyzer
    )


@pytest.mark.parametrize(
    'mode,analyzer,expected_policy,expected_strength',
    [
        (None, 'llm', NeverConfirm(), NEVER_CONFIRM),
        (False, 'llm', NeverConfirm(), NEVER_CONFIRM),
        (True, 'LLM', ConfirmRisky(), CONFIRM_RISKY),
        (True, None, AlwaysConfirm(), ALWAYS_CONFIRM),
        (True, 'none', AlwaysConfirm(), ALWAYS_CONFIRM),
    ],
)
def test_shared_mapping_semantics(mode, analyzer, expected_policy, expected_strength):
    assert build_confirmation_policy(mode, analyzer) == expected_policy
    assert confirmation_strength(mode, analyzer) == expected_strength


@pytest.mark.parametrize('mode', [1, 'true', 'yes', [True], object()])
@pytest.mark.parametrize('analyzer', ['llm', None])
def test_shared_mapping_treats_truthy_non_bool_mode_as_off(mode, analyzer):
    """Only a literal True enables confirmation, as before."""
    assert build_confirmation_policy(mode, analyzer) == NeverConfirm()
    assert confirmation_strength(mode, analyzer) == NEVER_CONFIRM
    assert (
        AppConversationServiceBase._select_confirmation_policy(
            None,  # type: ignore[arg-type]
            mode,
            analyzer,
        )
        == NeverConfirm()
    )


@pytest.mark.parametrize('analyzer', [1, True, ['llm'], {'kind': 'llm'}, object()])
def test_shared_mapping_treats_non_string_analyzer_as_none(analyzer):
    """Malformed persisted analyzers never reach ``.lower()``: no analyzer, so an
    enabled mode always confirms."""
    assert build_security_analyzer(analyzer) is None
    assert build_confirmation_policy(True, analyzer) == AlwaysConfirm()
    assert confirmation_strength(True, analyzer) == ALWAYS_CONFIRM
    assert confirmation_strength(False, analyzer) == NEVER_CONFIRM


@pytest.mark.parametrize('analyzer', [None, 'none', 'llm', 'LLM'])
def test_resume_payloads_are_the_launch_request_json(analyzer):
    """The resume re-apply sends exactly what launching with the floor would."""
    policy, launch_analyzer = _launch_policy_and_analyzer(True, analyzer)
    analyzer_body, policy_body = requirement_policy_payloads(
        OrgVerificationRequirement(security_analyzer=analyzer)
    )

    assert policy_body == {'policy': policy.model_dump(mode='json')}
    assert analyzer_body == {
        'security_analyzer': (
            None if launch_analyzer is None else launch_analyzer.model_dump(mode='json')
        )
    }
    # SDK-compatible: the bodies parse back into the SDK's own types.
    assert type(policy).model_validate(policy_body['policy']) == policy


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

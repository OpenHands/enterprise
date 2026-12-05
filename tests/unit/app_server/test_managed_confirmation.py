"""Managed tool-confirmation launch settings (app server side)."""

import json
from unittest.mock import patch

import pytest

from openhands.app_server.sandbox import managed_confirmation as mc
from openhands.app_server.sandbox.managed_confirmation import (
    ATTESTATION_JWKS_ENV,
    MANAGED_CONFIRMATION_ENV,
    RESERVED_AGENT_SERVER_ENV_VARS,
    ManagedConfirmationError,
    ManagedConfirmationLaunch,
    get_managed_confirmation_launch,
    managed_confirmation_policy,
    managed_key_id_for_conversation,
    managed_launch_for_new_sandbox,
    managed_launch_for_resume,
    managed_launch_selected,
    sandbox_managed_key_id,
    selected_managed_key_id,
    set_managed_confirmation_provider,
    strip_reserved_env,
    wants_managed_confirmation,
)

KID = 'kid-1'


def jwk(**extra) -> dict:
    return {'kty': 'EC', 'crv': 'P-256', 'x': 'x', 'y': 'y', 'kid': KID, **extra}


def launch(key_id: str = KID) -> ManagedConfirmationLaunch:
    return ManagedConfirmationLaunch(key_id=key_id, jwks={'keys': [jwk(kid=key_id)]})


EXPLICIT = object()  # Stands in for the SDK's ExplicitConfirm()


@pytest.fixture(autouse=True)
def no_provider():
    set_managed_confirmation_provider(None)
    yield
    set_managed_confirmation_provider(None)


@pytest.fixture
def sdk_has_explicit_confirm():
    with patch.object(mc, 'explicit_confirm_policy', return_value=EXPLICIT):
        yield


# --- Launch settings ---


def test_env_is_the_flag_and_the_public_jwks_only():
    env = launch().env()
    assert set(env) == {MANAGED_CONFIRMATION_ENV, ATTESTATION_JWKS_ENV}
    assert env[MANAGED_CONFIRMATION_ENV] == '1'
    assert json.loads(env[ATTESTATION_JWKS_ENV]) == {'keys': [jwk()]}


@pytest.mark.parametrize('member', ['d', 'p', 'q', 'dp', 'dq', 'qi', 'k'])
def test_private_key_material_is_refused(member):
    with pytest.raises(ManagedConfirmationError):
        ManagedConfirmationLaunch(key_id=KID, jwks={'keys': [jwk(**{member: 'x'})]})


@pytest.mark.parametrize(
    'jwks',
    [
        {},
        {'keys': []},
        {'keys': [jwk(kid='other')]},
        {'keys': [jwk(crv='P-384')]},
        {'keys': [jwk(kty='RSA')]},
        {'keys': ['not-a-key']},
        'not-a-dict',
    ],
)
def test_unusable_jwks_is_refused(jwks):
    with pytest.raises(ManagedConfirmationError):
        ManagedConfirmationLaunch(key_id=KID, jwks=jwks)


def test_bad_key_id_is_refused():
    with pytest.raises(ManagedConfirmationError):
        ManagedConfirmationLaunch(key_id='bad kid', jwks={'keys': [jwk(kid='bad kid')]})


def test_strip_reserved_env_removes_every_reserved_name():
    env = {name: 'x' for name in RESERVED_AGENT_SERVER_ENV_VARS} | {'KEEP': '1'}
    assert strip_reserved_env(env) == {'KEEP': '1'}
    assert RESERVED_AGENT_SERVER_ENV_VARS == {
        'OH_MANAGED_CONFIRMATION',
        'OH_CONFIRMATION_ATTESTATION_JWKS',
        'CONFIRMATION_ATTESTATION_PRIVATE_KEY',
        'CONFIRMATION_ATTESTATION_KEY_ID',
    }


# --- Provider (fail closed) ---


def test_no_provider_means_unmanaged(sdk_has_explicit_confirm):
    assert get_managed_confirmation_launch() is None


def test_registered_provider_is_used(sdk_has_explicit_confirm):
    expected = launch()
    set_managed_confirmation_provider(lambda: expected)
    assert get_managed_confirmation_launch() is expected


def test_failing_provider_means_unmanaged(sdk_has_explicit_confirm):
    def broken():
        raise RuntimeError('signer unavailable')

    set_managed_confirmation_provider(broken)
    assert get_managed_confirmation_launch() is None


def test_wrong_provider_result_means_unmanaged(sdk_has_explicit_confirm):
    set_managed_confirmation_provider(lambda: {'OH_MANAGED_CONFIRMATION': '1'})
    assert get_managed_confirmation_launch() is None


def test_sdk_without_explicit_confirm_means_unmanaged():
    set_managed_confirmation_provider(launch)
    with patch.object(mc, 'explicit_confirm_policy', return_value=None):
        assert get_managed_confirmation_launch() is None


def test_explicit_confirm_import_is_optional():
    """With an SDK that predates ExplicitConfirm, nothing raises."""
    result = mc.explicit_confirm_policy()
    assert result is None or type(result).__name__ == 'ExplicitConfirm'


# --- Conversation policy ---


@pytest.mark.parametrize(
    ('confirmation_mode', 'analyzer', 'sandbox_kid', 'provider_kid', 'expected'),
    [
        (True, None, KID, KID, EXPLICIT),
        (True, 'none', KID, KID, EXPLICIT),
        # Settings keep their own policy:
        (False, None, KID, KID, None),  # confirmation off: NeverConfirm
        (True, 'llm', KID, KID, None),  # risk analyzer: ConfirmRisky
        # The sandbox was not launched managed (pre-existing or opted out):
        (True, None, None, KID, None),
        # Launched under a key that is no longer the configured one:
        (True, None, 'old-kid', KID, None),
        # Managed launch no longer configured:
        (True, None, KID, None, None),
    ],
)
def test_explicit_confirm_only_on_a_managed_sandbox_with_the_current_key(
    sdk_has_explicit_confirm,
    confirmation_mode,
    analyzer,
    sandbox_kid,
    provider_kid,
    expected,
):
    if provider_kid is not None:
        set_managed_confirmation_provider(lambda: launch(provider_kid))

    policy = managed_confirmation_policy(
        confirmation_mode=confirmation_mode,
        security_analyzer=analyzer,
        sandbox_key_id=sandbox_kid,
    )

    assert policy is expected


# --- Which sandboxes are managed (SDK v15: managed accepts ExplicitConfirm only) ---


@pytest.mark.parametrize(
    ('confirmation_mode', 'analyzer', 'expected'),
    [
        (True, None, True),
        (True, 'none', True),
        (True, 'LLM', False),  # ConfirmRisky
        (True, 'llm', False),
        (False, None, False),  # NeverConfirm
        (False, 'llm', False),
    ],
)
def test_only_confirm_all_without_the_llm_analyzer_wants_management(
    confirmation_mode, analyzer, expected
):
    assert (
        wants_managed_confirmation(
            confirmation_mode=confirmation_mode, security_analyzer=analyzer
        )
        is expected
    )


@pytest.mark.parametrize(
    ('confirmation_mode', 'analyzer', 'provider_kid', 'expected'),
    [
        (True, None, KID, KID),
        (True, 'llm', KID, None),  # ConfirmRisky needs an unmanaged runtime
        (False, None, KID, None),  # regular conversation
        (True, None, None, None),  # rollout off / no usable signer
    ],
)
def test_conversation_key_id_needs_the_policy_and_a_launch(
    sdk_has_explicit_confirm, confirmation_mode, analyzer, provider_kid, expected
):
    if provider_kid is not None:
        set_managed_confirmation_provider(lambda: launch(provider_kid))

    assert (
        managed_key_id_for_conversation(
            confirmation_mode=confirmation_mode, security_analyzer=analyzer
        )
        == expected
    )


def test_conversation_key_id_is_none_when_the_sdk_lacks_explicit_confirm():
    set_managed_confirmation_provider(launch)
    with patch.object(mc, 'explicit_confirm_policy', return_value=None):
        assert (
            managed_key_id_for_conversation(
                confirmation_mode=True, security_analyzer=None
            )
            is None
        )


def test_new_sandboxes_are_unmanaged_unless_a_key_is_selected(
    sdk_has_explicit_confirm,
):
    expected = launch()
    set_managed_confirmation_provider(lambda: expected)

    assert selected_managed_key_id() is None
    assert managed_launch_for_new_sandbox() is None
    with managed_launch_selected(KID):
        assert managed_launch_for_new_sandbox() is expected
        with managed_launch_selected(None):
            assert managed_launch_for_new_sandbox() is None
        assert managed_launch_for_new_sandbox() is expected
    assert managed_launch_for_new_sandbox() is None


def test_unmanaged_start_ignores_launch_configuration(sdk_has_explicit_confirm):
    """No key selected: unchanged, whatever the launch configuration."""
    assert managed_launch_for_new_sandbox() is None
    set_managed_confirmation_provider(lambda: launch('other-kid'))
    with managed_launch_selected(None):
        assert managed_launch_for_new_sandbox() is None


@pytest.mark.parametrize(
    'provider_kid', [None, 'rotated-kid'], ids=['launch-gone', 'key-changed']
)
def test_selected_key_must_still_be_available(sdk_has_explicit_confirm, provider_kid):
    """A selected managed start never falls back to unmanaged."""
    if provider_kid is not None:
        set_managed_confirmation_provider(lambda: launch(provider_kid))
    with managed_launch_selected(KID):
        with pytest.raises(ManagedConfirmationError):
            managed_launch_for_new_sandbox()


def test_selected_key_fails_closed_when_the_sdk_lacks_explicit_confirm():
    set_managed_confirmation_provider(launch)
    with patch.object(mc, 'explicit_confirm_policy', return_value=None):
        with managed_launch_selected(KID):
            with pytest.raises(ManagedConfirmationError):
                managed_launch_for_new_sandbox()


def test_selection_is_reset_when_the_block_raises():
    with pytest.raises(RuntimeError):
        with managed_launch_selected(KID):
            raise RuntimeError('start failed')
    assert selected_managed_key_id() is None


class _Sandbox:
    def __init__(self, key_id):
        self.managed_confirmation_key_id = key_id


@pytest.mark.parametrize(
    ('sandbox', 'expected'),
    [
        (_Sandbox(KID), KID),
        (_Sandbox(None), None),
        (object(), None),  # a sandbox service without the field
        (_Sandbox(123), None),  # never a non-string key
    ],
)
def test_sandbox_managed_key_id(sandbox, expected):
    assert sandbox_managed_key_id(sandbox) == expected


def test_resume_of_an_unmanaged_sandbox_stays_unmanaged(sdk_has_explicit_confirm):
    set_managed_confirmation_provider(launch)
    assert managed_launch_for_resume(None) is None


def test_resume_of_a_managed_sandbox_uses_the_same_key(sdk_has_explicit_confirm):
    expected = launch()
    set_managed_confirmation_provider(lambda: expected)
    assert managed_launch_for_resume(KID) is expected


@pytest.mark.parametrize('provider_kid', [None, 'rotated-kid'])
def test_resume_of_a_managed_sandbox_fails_closed(
    sdk_has_explicit_confirm, provider_kid
):
    if provider_kid is not None:
        set_managed_confirmation_provider(lambda: launch(provider_kid))
    with pytest.raises(ManagedConfirmationError):
        managed_launch_for_resume(KID)


def test_resume_of_a_managed_sandbox_fails_closed_when_the_sdk_lacks_it():
    set_managed_confirmation_provider(launch)
    with patch.object(mc, 'explicit_confirm_policy', return_value=None):
        with pytest.raises(ManagedConfirmationError):
            managed_launch_for_resume(KID)

"""Organization "Require confirmation" through the SaaS settings and org stores (PostgreSQL).

Covers the normal entry points (a member's settings load and save, the org
defaults update) with the switch at its default (off) and turned on.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from openhands.app_server.settings.settings_editor import SettingsEdit
from openhands.app_server.settings.verification_requirement import (
    OrgVerificationRequirement,
    VerificationRequirementError,
)
from server.routes.org_models import OrgDefaultsSettingsResponse, OrgUpdate
from storage.org import Org
from storage.org_member import OrgMember
from storage.org_store import OrgStore
from storage.saas_settings_store import SaasSettingsStore
from tests.unit.test_saas_settings_store import (  # noqa: F401
    org_with_multiple_members_fixture,
)

ORG_CONFIRMATION = {'confirmation_mode': True, 'security_analyzer': 'llm'}


@pytest.fixture
def org_fx(org_with_multiple_members_fixture, async_session_maker):  # noqa: F811
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        yield org_with_multiple_members_fixture


async def _configure(
    async_session_maker,
    fx,
    *,
    required: bool | None = None,
    org_conversation: dict | None = None,
    member_diff: dict | None = None,
):
    async with async_session_maker() as session:
        if required is not None or org_conversation is not None:
            org = await session.get(Org, fx['org_id'])
            assert org is not None
            if required is not None:
                org.require_verification_confirmation = required
            if org_conversation is not None:
                org.conversation_settings = org_conversation
        if member_diff is not None:
            await session.execute(
                update(OrgMember)
                .where(
                    OrgMember.org_id == fx['org_id'],
                    OrgMember.user_id == fx['member1_user_id'],
                )
                .values(conversation_settings_diff=member_diff)
            )
        await session.commit()


async def _member_diff(async_session_maker, fx) -> dict:
    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == fx['org_id'],
                    OrgMember.user_id == fx['member1_user_id'],
                )
            )
        ).scalar_one()
        return dict(member.conversation_settings_diff)


async def test_switch_defaults_to_off(org_fx, async_session_maker):
    async with async_session_maker() as session:
        org = (
            await session.execute(select(Org).where(Org.id == org_fx['org_id']))
        ).scalar_one()
    assert org.require_verification_confirmation is False
    assert OrgDefaultsSettingsResponse.from_org(
        org
    ).require_verification_confirmation is (False)


async def test_off_member_override_still_applies(org_fx, async_session_maker):
    await _configure(
        async_session_maker,
        org_fx,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'confirmation_mode': False},
    )
    loaded = await SaasSettingsStore(str(org_fx['member1_user_id'])).load()
    assert loaded is not None
    assert loaded.conversation_settings.confirmation_mode is False
    assert loaded.org_verification_requirement is None


async def test_off_member_may_save_weaker_settings(org_fx, async_session_maker):
    await _configure(async_session_maker, org_fx, org_conversation=ORG_CONFIRMATION)
    store = SaasSettingsStore(str(org_fx['member1_user_id']))
    loaded = await store.load()
    assert loaded is not None
    loaded.update({'conversation_settings_diff': {'confirmation_mode': False}})
    await store.store(loaded)
    assert (await _member_diff(async_session_maker, org_fx))[
        'confirmation_mode'
    ] is False


async def test_on_load_clamps_weaker_member_override(org_fx, async_session_maker):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'confirmation_mode': False, 'max_iterations': 20},
    )
    loaded = await SaasSettingsStore(str(org_fx['member1_user_id'])).load()
    assert loaded is not None
    assert loaded.conversation_settings.confirmation_mode is True
    assert loaded.conversation_settings.security_analyzer == 'llm'
    assert loaded.conversation_settings.max_iterations == 20
    assert loaded.org_verification_requirement == OrgVerificationRequirement(
        security_analyzer='llm'
    )


async def test_on_load_keeps_stricter_member_choice(org_fx, async_session_maker):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'confirmation_mode': True, 'security_analyzer': 'none'},
    )
    loaded = await SaasSettingsStore(str(org_fx['member1_user_id'])).load()
    assert loaded is not None
    assert loaded.conversation_settings.security_analyzer == 'none'


async def test_on_refuses_weaker_save_and_writes_nothing(org_fx, async_session_maker):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'max_iterations': 20},
    )
    store = SaasSettingsStore(str(org_fx['member1_user_id']))
    loaded = await store.load()
    assert loaded is not None
    loaded.update({'conversation_settings_diff': {'confirmation_mode': False}})
    with pytest.raises(VerificationRequirementError):
        await store.store(loaded)
    assert await _member_diff(async_session_maker, org_fx) == {'max_iterations': 20}


async def test_on_refuses_weaker_explicit_edit(org_fx, async_session_maker):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'max_iterations': 20},
    )
    store = SaasSettingsStore(str(org_fx['member1_user_id']))
    loaded = await store.load()
    assert loaded is not None
    loaded._member_edits = [
        SettingsEdit(
            path=['conversation_settings', 'confirmation_mode'], op='set', value=False
        )
    ]
    with pytest.raises(VerificationRequirementError):
        await store.store(loaded)
    assert await _member_diff(async_session_maker, org_fx) == {'max_iterations': 20}


async def test_on_unrelated_save_preserves_override_for_when_off(
    org_fx, async_session_maker
):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation=ORG_CONFIRMATION,
        member_diff={'confirmation_mode': False},
    )
    store = SaasSettingsStore(str(org_fx['member1_user_id']))
    loaded = await store.load()
    assert loaded is not None
    loaded.update({'conversation_settings_diff': {'max_iterations': 42}})
    await store.store(loaded)

    diff = await _member_diff(async_session_maker, org_fx)
    assert diff['confirmation_mode'] is False
    assert diff['max_iterations'] == 42

    await _configure(async_session_maker, org_fx, required=False)
    reloaded = await store.load()
    assert reloaded is not None
    assert reloaded.conversation_settings.confirmation_mode is False
    assert reloaded.org_verification_requirement is None


async def test_on_with_org_confirmation_off_imposes_nothing(
    org_fx, async_session_maker
):
    await _configure(
        async_session_maker,
        org_fx,
        required=True,
        org_conversation={'confirmation_mode': False},
        member_diff={'confirmation_mode': False},
    )
    loaded = await SaasSettingsStore(str(org_fx['member1_user_id'])).load()
    assert loaded is not None
    assert loaded.conversation_settings.confirmation_mode is False
    assert loaded.org_verification_requirement is None


# --- org defaults update ---------------------------------------------------------


async def test_org_update_refuses_switch_without_org_confirmation(
    org_fx, async_session_maker
):
    with pytest.raises(VerificationRequirementError):
        await OrgStore.update_org(
            org_fx['org_id'],
            OrgUpdate(require_verification_confirmation=True),
            user_id=str(org_fx['admin_user_id']),
        )
    async with async_session_maker() as session:
        org = (
            await session.execute(select(Org).where(Org.id == org_fx['org_id']))
        ).scalar_one()
    assert org.require_verification_confirmation is False


async def test_org_update_turns_on_switch_with_confirmation_in_one_patch(
    org_fx, async_session_maker
):
    updated = await OrgStore.update_org(
        org_fx['org_id'],
        OrgUpdate(
            require_verification_confirmation=True,
            conversation_settings_diff=ORG_CONFIRMATION,
        ),
        user_id=str(org_fx['admin_user_id']),
    )
    assert updated is not None
    assert updated.require_verification_confirmation is True
    assert OrgDefaultsSettingsResponse.from_org(
        updated
    ).require_verification_confirmation
    # The switch is org-only: it never lands in a member's diff.
    assert 'require_verification_confirmation' not in await _member_diff(
        async_session_maker, org_fx
    )


async def test_org_update_refuses_turning_confirmation_off_while_required(
    org_fx, async_session_maker
):
    await _configure(
        async_session_maker, org_fx, required=True, org_conversation=ORG_CONFIRMATION
    )
    with pytest.raises(VerificationRequirementError):
        await OrgStore.update_org(
            org_fx['org_id'],
            OrgUpdate(conversation_settings_diff={'confirmation_mode': False}),
            user_id=str(org_fx['admin_user_id']),
        )


def test_org_update_switch_is_restricted_and_not_fanned_out():
    update_data = OrgUpdate(require_verification_confirmation=True)
    assert 'require_verification_confirmation' in update_data.restricted_fields()
    assert not update_data.touches_llm_defaults()
    assert update_data.model_update_dict() == {
        'require_verification_confirmation': True
    }


# --- preexisting inconsistent rows (switch on, org confirmation off) -------------


async def _inconsistent_org(async_session_maker, fx):
    await _configure(
        async_session_maker,
        fx,
        required=True,
        org_conversation={'confirmation_mode': False},
    )


async def _org(async_session_maker, fx) -> Org:
    async with async_session_maker() as session:
        return (
            await session.execute(select(Org).where(Org.id == fx['org_id']))
        ).scalar_one()


async def test_inconsistent_row_survives_internal_version_upgrade(
    org_fx, async_session_maker
):
    from server.constants import ORG_SETTINGS_VERSION

    await _inconsistent_org(async_session_maker, org_fx)
    updated = await OrgStore._update_org_kwargs(
        org_fx['org_id'], {'org_version': ORG_SETTINGS_VERSION}
    )
    assert updated is not None
    assert updated.org_version == ORG_SETTINGS_VERSION
    assert updated.require_verification_confirmation is True


async def test_inconsistent_row_accepts_admin_update_touching_neither_key(
    org_fx, async_session_maker
):
    await _inconsistent_org(async_session_maker, org_fx)
    updated = await OrgStore.update_org(
        org_fx['org_id'],
        OrgUpdate(conversation_settings_diff={'max_iterations': 33}),
        user_id=str(org_fx['admin_user_id']),
    )
    assert updated is not None
    assert updated.conversation_settings['max_iterations'] == 33


async def test_inconsistent_row_refuses_reasserting_switch(org_fx, async_session_maker):
    await _inconsistent_org(async_session_maker, org_fx)
    with pytest.raises(VerificationRequirementError):
        await OrgStore.update_org(
            org_fx['org_id'],
            OrgUpdate(require_verification_confirmation=True),
            user_id=str(org_fx['admin_user_id']),
        )


async def test_inconsistent_row_can_turn_switch_off(org_fx, async_session_maker):
    await _inconsistent_org(async_session_maker, org_fx)
    updated = await OrgStore.update_org(
        org_fx['org_id'],
        OrgUpdate(require_verification_confirmation=False),
        user_id=str(org_fx['admin_user_id']),
    )
    assert updated is not None
    assert updated.require_verification_confirmation is False
    assert (
        await _org(async_session_maker, org_fx)
    ).require_verification_confirmation is (False)

"""Personal LLM profiles are scoped to one member of one org.

A personal Agent Profile may launch with the acting member's own LLM profiles
(``org_member.llm_profiles``) on top of the org's. Nothing user-wide takes part:
``user.llm_profiles`` holds the org snapshot every settings save writes, so a
profile from another org, or one the org has since deleted or rotated, must
never resolve.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from openhands.app_server.settings.agent_profiles import AgentProfiles
from openhands.app_server.user_auth import get_user_id
from openhands.sdk.profiles import (
    OpenHandsAgentProfile,
    save_profile_preserving_identity,
)
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import User

ORG_A = uuid.UUID('7794c7b6-f959-4b81-92e9-b09c206f5081')
ORG_B = uuid.UUID('7794c7b6-f959-4b81-92e9-b09c206f5082')
USER_ID = uuid.UUID('7794c7b6-f959-4b81-92e9-b09c206f5083')


def _llm_profiles(name: str, key: str, model: str = 'openai/gpt-5.2') -> dict:
    return {'profiles': {name: {'model': model, 'api_key': key}}, 'active': name}


def _agent_profiles(llm_profile_ref: str) -> tuple[dict, str]:
    profiles = AgentProfiles()
    profile = save_profile_preserving_identity(
        profiles, OpenHandsAgentProfile(name='mine', llm_profile_ref=llm_profile_ref)
    )
    return (
        profiles.model_dump(mode='json', context={'expose_secrets': True}),
        str(profile.id),
    )


@pytest.fixture
def two_orgs(session_maker):
    """One user who belongs to org A (profile ``TeamA``) and org B (``TeamB``)."""
    with session_maker() as session:
        session.add(Role(id=10, name='member', rank=3))
        session.add(
            Org(
                id=ORG_A,
                name='org-a',
                org_version=1,
                llm_profiles=_llm_profiles('TeamA', 'org-a-secret'),
            )
        )
        session.add(
            Org(
                id=ORG_B,
                name='org-b',
                org_version=1,
                llm_profiles=_llm_profiles('TeamB', 'org-b-secret'),
            )
        )
        session.add(User(id=USER_ID, current_org_id=ORG_B))
        for org_id in (ORG_A, ORG_B):
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=USER_ID,
                    role_id=10,
                    llm_api_key='member-key',
                    status='active',
                )
            )
        session.commit()


async def _set_member(async_session_maker, org_id, **values) -> None:
    async with async_session_maker() as session:
        member = await session.get(OrgMember, (org_id, USER_ID))
        for key, value in values.items():
            setattr(member, key, value)
        await session.commit()


async def _activate_personal_profile(async_session_maker, org_id, ref: str) -> str:
    agent_profiles, profile_id = _agent_profiles(ref)
    await _set_member(
        async_session_maker,
        org_id,
        agent_profiles=agent_profiles,
        active_agent_profile_id=profile_id,
    )
    return profile_id


async def _launch(async_session_maker):
    from storage.saas_settings_store import SaasSettingsStore

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.feature_flag_store.a_session_maker', async_session_maker),
        patch('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', False),
        patch('server.constants.ENABLE_LEGACY_LITELLM', False),
    ):
        return await SaasSettingsStore(str(USER_ID)).load(resolve_agent_profile=True)


class TestPersonalProfileLaunchScope:
    @pytest.mark.asyncio
    async def test_another_orgs_profile_copied_onto_the_user_row_does_not_launch(
        self, async_session_maker, two_orgs
    ):
        # A settings save in org A copies org A's profiles, keys included, onto
        # the user-wide ``user.llm_profiles`` column.
        async with async_session_maker() as session:
            user = await session.get(User, USER_ID)
            user.llm_profiles = _llm_profiles('TeamA', 'org-a-secret')
            await session.commit()
        await _activate_personal_profile(async_session_maker, ORG_B, 'TeamA')

        with pytest.raises(HTTPException) as exc:
            await _launch(async_session_maker)

        assert exc.value.status_code == 422
        assert 'TeamA' in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_personal_profile_launches_with_the_members_own_llm_profile(
        self, async_session_maker, two_orgs
    ):
        await _set_member(
            async_session_maker,
            ORG_B,
            llm_profiles=_llm_profiles('Mine', 'my-own-key', 'anthropic/claude-x'),
        )
        profile_id = await _activate_personal_profile(
            async_session_maker, ORG_B, 'Mine'
        )

        loaded = await _launch(async_session_maker)

        assert loaded.active_agent_profile_id == profile_id
        assert loaded.agent_settings.llm.model == 'anthropic/claude-x'
        assert loaded.agent_settings.llm.api_key.get_secret_value() == 'my-own-key'

    @pytest.mark.asyncio
    async def test_personal_llm_profile_does_not_follow_the_member_to_another_org(
        self, async_session_maker, two_orgs
    ):
        await _set_member(
            async_session_maker,
            ORG_A,
            llm_profiles=_llm_profiles('Mine', 'my-own-key'),
        )
        await _activate_personal_profile(async_session_maker, ORG_B, 'Mine')

        with pytest.raises(HTTPException) as exc:
            await _launch(async_session_maker)

        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_org_profile_wins_over_a_same_named_personal_profile(
        self, async_session_maker, two_orgs
    ):
        await _set_member(
            async_session_maker,
            ORG_B,
            llm_profiles=_llm_profiles('TeamB', 'shadowing-key'),
        )
        await _activate_personal_profile(async_session_maker, ORG_B, 'TeamB')

        loaded = await _launch(async_session_maker)

        assert loaded.agent_settings.llm.api_key.get_secret_value() == 'org-b-secret'

    @pytest.mark.asyncio
    async def test_org_scoped_agent_profile_ignores_personal_llm_profiles(
        self, async_session_maker, two_orgs
    ):
        agent_profiles, profile_id = _agent_profiles('Mine')
        async with async_session_maker() as session:
            org = await session.get(Org, ORG_B)
            org.agent_profiles = agent_profiles
            await session.commit()
        await _set_member(
            async_session_maker,
            ORG_B,
            llm_profiles=_llm_profiles('Mine', 'my-own-key'),
            active_agent_profile_id=profile_id,
        )

        with pytest.raises(HTTPException) as exc:
            await _launch(async_session_maker)

        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_org_profile_rotation_and_deletion_take_effect_at_launch(
        self, async_session_maker, two_orgs
    ):
        await _activate_personal_profile(async_session_maker, ORG_B, 'TeamB')
        async with async_session_maker() as session:
            org = await session.get(Org, ORG_B)
            org.llm_profiles = _llm_profiles('TeamB', 'rotated-key')
            await session.commit()

        loaded = await _launch(async_session_maker)
        assert loaded.agent_settings.llm.api_key.get_secret_value() == 'rotated-key'

        async with async_session_maker() as session:
            org = await session.get(Org, ORG_B)
            org.llm_profiles = _llm_profiles('Other', 'other-key')
            await session.commit()

        with pytest.raises(HTTPException) as exc:
            await _launch(async_session_maker)
        assert exc.value.status_code == 422


@contextmanager
def _client(async_session_maker, org_id):
    """The real router as a plain member of ``org_id``, against the test database."""
    from server.auth.org_context import resolve_effective_org_id
    from server.routes.agent_profile_options import router

    async def _get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            return await session.get(Org, org_id)

    role = MagicMock()
    role.name = 'member'
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: str(USER_ID)
    app.dependency_overrides[resolve_effective_org_id] = lambda: org_id
    with (
        patch(
            'server.routes.agent_profile_options.a_session_maker', async_session_maker
        ),
        patch('server.routes.org_profiles.a_session_maker', async_session_maker),
        patch('storage.saas_secrets_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_secrets_store.a_session_maker', async_session_maker),
        patch('storage.org_mcp_servers_store.a_session_maker', async_session_maker),
        patch(
            'server.routes.agent_profile_options.OrgService.get_org_by_id',
            side_effect=_get_org,
        ),
        patch(
            'server.auth.org_context.resolve_target_org_id_for_permission_check',
            AsyncMock(return_value=org_id),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.is_org_suspended', AsyncMock(return_value=False)
        ),
        patch(
            'server.auth.authorization.get_user_org_role', AsyncMock(return_value=role)
        ),
    ):
        yield TestClient(app)


async def _member(async_session_maker, org_id) -> OrgMember:
    async with async_session_maker() as session:
        return await session.get(OrgMember, (org_id, USER_ID))


PATH = '/api/v1/agent-profile/llm-profiles'
MINE = {'llm': {'model': 'openai/gpt-5.2', 'api_key': 'my-own-key'}}


class TestPersonalLlmProfileRoutes:
    @pytest.mark.asyncio
    async def test_member_saves_reads_renames_and_deletes_a_personal_profile(
        self, async_session_maker, two_orgs
    ):
        with _client(async_session_maker, ORG_B) as client:
            assert client.post(f'{PATH}/Mine', json=MINE).status_code == 201

            detail = client.get(f'{PATH}/Mine').json()
            assert detail['config']['model'] == 'openai/gpt-5.2'
            assert detail['config']['api_key'] is None
            assert detail['api_key_set'] is True

            await _activate_personal_profile(async_session_maker, ORG_B, 'Mine')
            assert client.delete(f'{PATH}/Mine').status_code == 409

            renamed = client.post(f'{PATH}/Mine/rename', json={'new_name': 'Ours'})
            assert renamed.status_code == 200
            member = await _member(async_session_maker, ORG_B)
            assert list(member.llm_profiles['profiles']) == ['Ours']
            assert [
                p['llm_profile_ref'] for p in member.agent_profiles['profiles'].values()
            ] == ['Ours']

            await _set_member(async_session_maker, ORG_B, agent_profiles=None)
            assert client.delete(f'{PATH}/Ours').status_code == 200
            assert client.get(f'{PATH}/Ours').status_code == 404

    @pytest.mark.asyncio
    async def test_saved_profile_lives_encrypted_on_this_membership_only(
        self, async_session_maker, two_orgs
    ):
        with _client(async_session_maker, ORG_B) as client:
            assert client.post(f'{PATH}/Mine', json=MINE).status_code == 201

        member = await _member(async_session_maker, ORG_B)
        assert member.llm_profiles['profiles']['Mine']['api_key'] == 'my-own-key'
        async with async_session_maker() as session:
            raw = (
                await session.execute(
                    text('SELECT llm_profiles FROM org_member WHERE org_id = :org'),
                    {'org': ORG_B},
                )
            ).scalar_one()
            user = await session.get(User, USER_ID)
            org_b = await session.get(Org, ORG_B)
        assert 'my-own-key' not in raw
        assert user.llm_profiles is None
        assert list(org_b.llm_profiles['profiles']) == ['TeamB']
        assert (await _member(async_session_maker, ORG_A)).llm_profiles is None
        with _client(async_session_maker, ORG_A) as client:
            assert client.get(f'{PATH}/Mine').status_code == 404

    @pytest.mark.asyncio
    async def test_update_without_a_key_keeps_the_stored_key(
        self, async_session_maker, two_orgs
    ):
        with _client(async_session_maker, ORG_B) as client:
            client.post(f'{PATH}/Mine', json=MINE)
            response = client.post(
                f'{PATH}/Mine', json={'llm': {'model': 'openai/gpt-5.4'}}
            )

        assert response.status_code == 201
        stored = (await _member(async_session_maker, ORG_B)).llm_profiles
        assert stored['profiles']['Mine'] == {
            **stored['profiles']['Mine'],
            'model': 'openai/gpt-5.4',
            'api_key': 'my-own-key',
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('body', 'expected'),
        [
            ({}, 422),
            ({'llm': {'model': 'openai/gpt-5.2', 'provider_connection_id': 'c'}}, 422),
            ({'llm': {'model': 'openai/gpt-5.2', 'unknown_field': 'x'}}, 422),
        ],
        ids=['no-config-to-copy', 'org-provider-connection', 'unknown-field'],
    )
    async def test_rejects_configs_that_could_borrow_org_credentials(
        self, async_session_maker, two_orgs, body, expected
    ):
        with _client(async_session_maker, ORG_B) as client:
            assert client.post(f'{PATH}/Mine', json=body).status_code == expected
        assert (await _member(async_session_maker, ORG_B)).llm_profiles is None

    @pytest.mark.asyncio
    async def test_names_the_org_uses_are_refused(self, async_session_maker, two_orgs):
        with _client(async_session_maker, ORG_B) as client:
            assert client.post(f'{PATH}/TeamB', json=MINE).status_code == 409
            client.post(f'{PATH}/Mine', json=MINE)
            rename = client.post(f'{PATH}/Mine/rename', json={'new_name': 'TeamB'})
            assert rename.status_code == 409
            # Another org's profile names are free to use here.
            assert client.post(f'{PATH}/TeamA', json=MINE).status_code == 201


class TestAgentProfileOptionsLlmProfiles:
    @pytest.mark.asyncio
    async def test_lists_this_memberships_profiles_and_never_the_user_row(
        self, async_session_maker, two_orgs
    ):
        async with async_session_maker() as session:
            user = await session.get(User, USER_ID)
            user.llm_profiles = _llm_profiles('TeamA', 'org-a-secret')
            await session.commit()
        await _set_member(
            async_session_maker,
            ORG_B,
            llm_profiles={
                'profiles': {
                    'Mine': {'model': 'openai/gpt-5.2', 'api_key': 'k'},
                    'TeamB': {'model': 'openai/gpt-5.2', 'api_key': 'k'},
                },
            },
        )
        await _set_member(
            async_session_maker, ORG_A, llm_profiles=_llm_profiles('Elsewhere', 'k')
        )

        with _client(async_session_maker, ORG_B) as client:
            response = client.get('/api/v1/agent-profile/options')

        assert response.status_code == 200
        options = response.json()['llm_profiles']
        assert [(o['name'], o['scope'], o['writable']) for o in options] == [
            ('Mine', 'personal', True),
            ('TeamB', 'organization', False),
        ]
        assert response.json()['capabilities']['can_manage_org_llm_profiles'] is False


class TestMaterializeMatchesLaunch:
    @pytest.mark.asyncio
    async def test_dry_run_resolves_personal_profiles_from_this_membership_only(
        self, async_session_maker, two_orgs
    ):
        from server.routes.agent_profiles import materialize_agent_profile

        async def _get_org(org_id, user_id):  # noqa: ARG001
            async with async_session_maker() as session:
                return await session.get(Org, org_id)

        await _activate_personal_profile(async_session_maker, ORG_B, 'TeamA')
        async with async_session_maker() as session:
            user = await session.get(User, USER_ID)
            user.llm_profiles = _llm_profiles('TeamA', 'org-a-secret')
            await session.commit()

        with (
            patch('server.routes.agent_profiles.a_session_maker', async_session_maker),
            patch(
                'server.routes.agent_profiles.OrgService.get_org_by_id',
                side_effect=_get_org,
            ),
        ):
            leaked = await materialize_agent_profile(
                name='mine',
                scope='personal',
                effective_org_id=ORG_B,
                user_id=str(USER_ID),
            )
            await _set_member(
                async_session_maker,
                ORG_B,
                llm_profiles=_llm_profiles('TeamA', 'my-own-key'),
            )
            own = await materialize_agent_profile(
                name='mine',
                scope='personal',
                effective_org_id=ORG_B,
                user_id=str(USER_ID),
            )

        assert leaked.valid is False
        assert any('TeamA' in error for error in leaked.errors)
        assert own.valid is True
        assert own.llm_profile_resolved is True

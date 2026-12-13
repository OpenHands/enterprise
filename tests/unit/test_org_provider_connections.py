"""Unit and integration tests for organization provider-connections router."""

import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from openhands.app_server.settings.provider_connections import (
    ProviderConnection,
    ProviderConnectionLimitExceededError,
    ProviderConnections,
)
from storage.org import Org
from storage.role import Role
from storage.user import User

# Mock the database module before importing the router — matches the
# test_org_profiles.py pattern so module-level imports don't touch a real engine.
with patch('storage.database.a_session_maker'):
    from server.routes.org_profiles import (
        SaveProfileRequest,
        save_profile,
    )
    from server.routes.org_provider_connections import (
        ProviderConnectionCreateRequest,
        ProviderConnectionListResponse,
        ProviderConnectionResponse,
        ProviderConnectionUpdateRequest,
        _load_connections,
        create_provider_connection,
        delete_provider_connection,
        list_provider_connections,
        update_provider_connection,
    )

from openhands.app_server.settings.llm_profiles import StrictLLM

# ── Model-level tests (no DB) ────────────────────────────────────────────────


class TestProviderConnectionsModel:
    def test_create_and_summaries_hide_secret(self):
        pc = ProviderConnections()
        pc.create(
            ProviderConnection(id='a1', display_name='Shared', api_key='sk-secret')
        )
        summaries = pc.summaries()
        assert len(summaries) == 1
        s = summaries[0]
        assert s['id'] == 'a1'
        assert s['api_key_set'] is True
        # summaries never carry the raw key
        assert 'api_key' not in s

    def test_persisted_dump_exposes_key_only_with_flag(self):
        pc = ProviderConnections()
        pc.create(ProviderConnection(id='a1', display_name='S', api_key='sk-1'))
        persisted = pc.model_dump(mode='json', context={'expose_secrets': True})
        assert persisted['connections']['a1']['api_key'] == 'sk-1'
        safe = pc.model_dump(mode='json')
        assert safe['connections']['a1']['api_key'] is None

    def test_round_trip_through_validate(self):
        pc = ProviderConnections()
        pc.create(
            ProviderConnection(
                id='a1', display_name='S', api_key='sk-1', base_url='https://x'
            )
        )
        blob = pc.model_dump(mode='json', context={'expose_secrets': True})
        restored = ProviderConnections.model_validate(blob)
        conn = restored.get('a1')
        assert conn is not None
        assert conn.api_key_value() == 'sk-1'
        assert conn.base_url == 'https://x'

    def test_create_rejects_duplicate_id(self):
        pc = ProviderConnections()
        pc.create(ProviderConnection(id='a1', display_name='S', api_key='k'))
        with pytest.raises(ValueError):
            pc.create(ProviderConnection(id='a1', display_name='S2', api_key='k2'))

    def test_create_rejects_invalid_id(self):
        pc = ProviderConnections()
        with pytest.raises(ValueError):
            pc.create(ProviderConnection(id='has/slash', display_name='S', api_key='k'))

    def test_create_enforces_limit(self, monkeypatch):
        # The limit is read from the env at call time, not frozen at import.
        monkeypatch.setenv('MAX_PROVIDER_CONNECTIONS_PER_ORG', '2')
        pc = ProviderConnections()
        for i in range(2):
            pc.create(ProviderConnection(id=f'c{i}', display_name='S', api_key='k'))
        with pytest.raises(ProviderConnectionLimitExceededError) as exc:
            pc.create(ProviderConnection(id='overflow', display_name='S', api_key='k'))
        assert exc.value.limit == 2

    def test_create_enforces_default_limit_without_env(self, monkeypatch):
        monkeypatch.delenv('MAX_PROVIDER_CONNECTIONS_PER_ORG', raising=False)
        pc = ProviderConnections()
        for i in range(64):
            pc.create(ProviderConnection(id=f'c{i}', display_name='S', api_key='k'))
        with pytest.raises(ProviderConnectionLimitExceededError) as exc:
            pc.create(ProviderConnection(id='overflow', display_name='S', api_key='k'))
        assert exc.value.limit == 64

    def test_invalid_limit_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv('MAX_PROVIDER_CONNECTIONS_PER_ORG', 'not-an-int')
        pc = ProviderConnections()
        for i in range(64):
            pc.create(ProviderConnection(id=f'c{i}', display_name='S', api_key='k'))
        with pytest.raises(ProviderConnectionLimitExceededError):
            pc.create(ProviderConnection(id='overflow', display_name='S', api_key='k'))

    def test_delete(self):
        pc = ProviderConnections()
        pc.create(ProviderConnection(id='a1', display_name='S', api_key='k'))
        assert pc.delete('a1') is True
        assert pc.delete('a1') is False

    def test_skip_invalid_connection_on_load(self):
        # One good, one structurally invalid (missing display_name) entry.
        blob = {
            'connections': {
                'good': {'id': 'good', 'display_name': 'S', 'api_key': 'k'},
                'bad': {'id': 'bad'},
            }
        }
        pc = ProviderConnections.model_validate(blob)
        assert pc.has('good')
        assert not pc.has('bad')


class TestApplyToPayload:
    """``ProviderConnections.apply_to_payload`` is the shared connection rule."""

    def test_linked_payload_stays_json_serializable(self):
        import json

        conns = ProviderConnections(
            connections={
                'c1': ProviderConnection(
                    id='c1', display_name='Shared', api_key='sk-shared'
                )
            }
        )
        out = conns.apply_to_payload({'model': 'm', 'provider_connection_id': 'c1'})
        assert json.loads(json.dumps(out))['api_key'] == 'sk-shared'

    def test_missing_connection_warning_names_the_org(self):
        with patch('openhands.app_server.settings.provider_connections.logger') as log:
            ProviderConnections().apply_to_payload(
                {'model': 'm', 'provider_connection_id': 'proxy'}, org_id='org-1'
            )
        assert 'org-1' in log.warning.call_args.args


class TestUpdateRequestValidation:
    def test_rejects_null_api_key(self):
        with pytest.raises(ValueError):
            ProviderConnectionUpdateRequest(api_key=None)

    def test_rejects_null_display_name(self):
        with pytest.raises(ValueError):
            ProviderConnectionUpdateRequest(display_name=None)

    def test_allows_null_base_url(self):
        req = ProviderConnectionUpdateRequest(base_url=None)
        assert 'base_url' in req.model_fields_set

    def test_rejects_unknown_field(self):
        with pytest.raises(ValueError):
            ProviderConnectionCreateRequest(
                display_name='S', api_key='k', custom_header='x'
            )


# ── Integration tests against a real Org row ─────────────────────────────────

ORG_ID = uuid.UUID('6694c7b6-f959-4b81-92e9-b09c206f5081')
ADMIN_USER_ID = uuid.UUID('6694c7b6-f959-4b81-92e9-b09c206f5082')


@pytest.fixture
def seeded_org(session_maker):
    with session_maker() as session:
        session.add(Role(id=10, name='member', rank=3))
        session.add(
            Org(
                id=ORG_ID,
                name='pc-test-org',
                org_version=1,
                enable_proactive_conversation_starters=True,
            )
        )
        session.add(
            User(
                id=ADMIN_USER_ID,
                current_org_id=ORG_ID,
                user_consents_to_analytics=True,
            )
        )
        session.commit()
    return {'org_id': ORG_ID, 'admin_user_id': ADMIN_USER_ID}


@pytest.fixture
def patch_route_db(async_session_maker, seeded_org):
    """Point both routers' db session + OrgService.get_org_by_id at the test database.

    fixture, so direct handler calls hit the real schema.
    """
    org_id = seeded_org['org_id']

    async def _fake_get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            result = await session.execute(select(Org).where(Org.id == org_id))
            return result.scalars().first()

    with (
        patch(
            'server.routes.org_provider_connections.a_session_maker',
            async_session_maker,
        ),
        patch(
            'server.routes.org_provider_connections.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
        patch(
            'server.routes.org_profiles.a_session_maker',
            async_session_maker,
        ),
        patch(
            'server.routes.org_profiles.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
    ):
        yield org_id


async def _read_org(async_session_maker, org_id):
    async with async_session_maker() as session:
        result = await session.execute(select(Org).where(Org.id == org_id))
        return result.scalars().first()


class TestProviderConnectionLifecycle:
    @pytest.mark.asyncio
    async def test_create_then_list_hides_secret_and_persists_encrypted(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(
                display_name='Shared OpenAI', api_key='sk-secret', base_url=None
            ),
            user_id=str(ADMIN_USER_ID),
        )
        assert isinstance(created, ProviderConnectionResponse)
        assert created.api_key_set is True

        listing = await list_provider_connections(
            org_id=org_id, user_id=str(ADMIN_USER_ID)
        )
        assert isinstance(listing, ProviderConnectionListResponse)
        assert len(listing.connections) == 1
        assert listing.connections[0].display_name == 'Shared OpenAI'
        # Response never exposes the raw key
        assert not hasattr(listing.connections[0], 'api_key')

        # The stored blob decrypts back to the real key (column-level cipher).
        org = await _read_org(async_session_maker, org_id)
        conns = _load_connections(org)
        assert conns.get(created.id).api_key_value() == 'sk-secret'

    @pytest.mark.asyncio
    async def test_update_rotates_key_and_clears_base_url(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(
                display_name='S', api_key='sk-old', base_url='https://old'
            ),
            user_id=str(ADMIN_USER_ID),
        )
        await update_provider_connection(
            org_id=org_id,
            connection_id=created.id,
            request=ProviderConnectionUpdateRequest(api_key='sk-new', base_url=None),
            user_id=str(ADMIN_USER_ID),
        )
        org = await _read_org(async_session_maker, org_id)
        conn = _load_connections(org).get(created.id)
        assert conn.api_key_value() == 'sk-new'
        assert conn.base_url is None

    @pytest.mark.asyncio
    async def test_update_missing_returns_404(self, patch_route_db):
        org_id = patch_route_db
        with pytest.raises(HTTPException) as exc:
            await update_provider_connection(
                org_id=org_id,
                connection_id='deadbeef',
                request=ProviderConnectionUpdateRequest(display_name='X'),
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_then_repeat_returns_404(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        await delete_provider_connection(
            org_id=org_id, connection_id=created.id, user_id=str(ADMIN_USER_ID)
        )
        with pytest.raises(HTTPException) as exc:
            await delete_provider_connection(
                org_id=org_id,
                connection_id=created.id,
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 404


class TestDeleteReferentialIntegrity:
    @pytest.mark.asyncio
    async def test_delete_blocked_while_profile_links_it(self, patch_route_db):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        # Save a profile that links to the connection.
        await save_profile(
            org_id=org_id,
            name='linked',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    provider_connection_id=created.id,
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )
        with pytest.raises(HTTPException) as exc:
            await delete_provider_connection(
                org_id=org_id,
                connection_id=created.id,
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409
        assert 'linked' in exc.value.detail


async def _set_org_agent_settings(async_session_maker, org_id, agent_settings):
    """Write ``org.agent_settings`` as a stored row holds it (any serialization)."""
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
        org.agent_settings = agent_settings
        await session.commit()


class TestDeleteBlockedByOrgDefault:
    """The org's default LLM (``org.agent_settings``) is a reference too.

    Deleting a connection only the default links to used to succeed; the next
    ``save_profile`` with no ``llm`` then snapshotted the default and 422'd on
    the missing connection id.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'agent_kind',
        [None, 'llm', 'openhands'],
        ids=['no-discriminator', 'legacy-llm-discriminator', 'canonical'],
    )
    async def test_delete_blocked_while_org_default_links_it(
        self, async_session_maker, patch_route_db, agent_kind
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        # Older rows carry no schema_version and may lack the discriminator or
        # use the legacy 'llm' one; all must be read as linking the default.
        agent_settings = {
            'llm': {
                'model': 'anthropic/claude-3-5-sonnet',
                'provider_connection_id': created.id,
            }
        }
        if agent_kind is not None:
            agent_settings['agent_kind'] = agent_kind
        await _set_org_agent_settings(async_session_maker, org_id, agent_settings)

        with pytest.raises(HTTPException) as exc:
            await delete_provider_connection(
                org_id=org_id,
                connection_id=created.id,
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409
        assert "organization's default LLM" in exc.value.detail
        assert created.id in exc.value.detail
        assert 'Unlink' in exc.value.detail

        # Nothing was cleared: the connection keeps its key and the default
        # keeps its link.
        org = await _read_org(async_session_maker, org_id)
        conn = _load_connections(org).get(created.id)
        assert conn is not None
        assert conn.api_key_value() == 'k'
        assert org.agent_settings['llm']['provider_connection_id'] == created.id

        # The follow-up that used to 422: snapshot the org default as a profile.
        await save_profile(
            org_id=org_id,
            name='snapshot',
            request=SaveProfileRequest(),
            user_id=str(ADMIN_USER_ID),
        )
        org = await _read_org(async_session_maker, org_id)
        saved = org.llm_profiles['profiles']['snapshot']
        assert saved['provider_connection_id'] == created.id

    @pytest.mark.asyncio
    async def test_delete_succeeds_after_org_default_unlinked(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'provider_connection_id': created.id,
                }
            },
        )
        with pytest.raises(HTTPException) as exc:
            await delete_provider_connection(
                org_id=org_id,
                connection_id=created.id,
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409

        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'anthropic/claude-3-5-sonnet'}},
        )
        deleted = await delete_provider_connection(
            org_id=org_id, connection_id=created.id, user_id=str(ADMIN_USER_ID)
        )
        assert deleted.id == created.id
        org = await _read_org(async_session_maker, org_id)
        assert not _load_connections(org).has(created.id)

    @pytest.mark.asyncio
    async def test_unrelated_org_default_does_not_block(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'provider_connection_id': 'some-other-connection',
                }
            },
        )
        await delete_provider_connection(
            org_id=org_id, connection_id=created.id, user_id=str(ADMIN_USER_ID)
        )
        org = await _read_org(async_session_maker, org_id)
        assert not _load_connections(org).has(created.id)

    @pytest.mark.asyncio
    async def test_acp_org_default_with_stale_llm_does_not_block(
        self, async_session_maker, patch_route_db
    ):
        """An ACP agent has no LLM; a stale ``llm`` key left in the stored JSON
        is not a reference."""
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {
                'agent_kind': 'acp',
                'acp_server': 'claude-code',
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'provider_connection_id': created.id,
                },
            },
        )
        await delete_provider_connection(
            org_id=org_id, connection_id=created.id, user_id=str(ADMIN_USER_ID)
        )
        org = await _read_org(async_session_maker, org_id)
        assert not _load_connections(org).has(created.id)

    @pytest.mark.asyncio
    async def test_conflict_names_profiles_and_org_default(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(display_name='S', api_key='k'),
            user_id=str(ADMIN_USER_ID),
        )
        await save_profile(
            org_id=org_id,
            name='linked',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    provider_connection_id=created.id,
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'provider_connection_id': created.id,
                }
            },
        )
        with pytest.raises(HTTPException) as exc:
            await delete_provider_connection(
                org_id=org_id,
                connection_id=created.id,
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409
        assert exc.value.detail == (
            f"Provider connection '{created.id}' is still referenced by "
            'profile(s): linked. '
            f"Provider connection '{created.id}' is still used by the "
            "organization's default LLM. Unlink it from the organization "
            'default LLM settings, or switch the default to another provider '
            'connection or model, then delete the connection again.'
        )


class TestResolutionAtActivation:
    @pytest.mark.asyncio
    async def test_activate_linked_profile_resolves_key(
        self, async_session_maker, patch_route_db
    ):
        from server.routes.org_profiles import activate_profile

        org_id = patch_route_db
        created = await create_provider_connection(
            org_id=org_id,
            request=ProviderConnectionCreateRequest(
                display_name='S', api_key='sk-shared', base_url='https://prov'
            ),
            user_id=str(ADMIN_USER_ID),
        )
        # Seed a member row for the activation write.
        from storage.org_member import OrgMember

        async with async_session_maker() as session:
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=ADMIN_USER_ID,
                    role_id=10,
                    llm_api_key='initial-key',
                    agent_settings_diff={},
                    conversation_settings_diff={},
                    status='active',
                )
            )
            await session.commit()

        await save_profile(
            org_id=org_id,
            name='linked',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    provider_connection_id=created.id,
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )
        resp = await activate_profile(
            org_id=org_id, name='linked', user_id=str(ADMIN_USER_ID)
        )
        # Resolved base_url from the connection shows up in the (secret-free)
        # activation response.
        assert resp.llm['base_url'] == 'https://prov'

    @pytest.mark.asyncio
    async def test_activate_dangling_reference_returns_422(
        self, patch_route_db, async_session_maker
    ):
        from server.routes.org_profiles import activate_profile

        org_id = patch_route_db
        # The save route rejects an unknown id, so plant the dangling link on
        # the row, as a connection row that fails validation would leave it.
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            org.llm_profiles = {
                'profiles': {
                    'dangling': {
                        'model': 'anthropic/claude-3-5-sonnet',
                        'provider_connection_id': 'does-not-exist',
                    }
                }
            }
            await session.commit()
        with pytest.raises(HTTPException) as exc:
            await activate_profile(
                org_id=org_id, name='dangling', user_id=str(ADMIN_USER_ID)
            )
        assert exc.value.status_code == 422


class TestSaveRejectsUnknownConnection:
    """A profile cannot link to a connection that does not exist: the save is
    the place to catch a typo, not the next run."""

    @pytest.mark.asyncio
    async def test_save_with_unknown_connection_returns_422(self, patch_route_db):
        org_id = patch_route_db
        with pytest.raises(HTTPException) as exc:
            await save_profile(
                org_id=org_id,
                name='typo',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='anthropic/claude-3-5-sonnet',
                        provider_connection_id='corp-prox',
                    )
                ),
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail == (
            "Profile references provider connection 'corp-prox', "
            'which does not exist. Update the profile or recreate the connection.'
        )

    @pytest.mark.asyncio
    async def test_snapshot_with_unknown_default_connection_returns_422(
        self, patch_route_db, async_session_maker
    ):
        await _set_org_agent_settings(
            async_session_maker,
            patch_route_db,
            {
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'provider_connection_id': 'gone',
                }
            },
        )
        with pytest.raises(HTTPException) as exc:
            await save_profile(
                org_id=patch_route_db,
                name='snapshot',
                request=SaveProfileRequest(),
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 422
        assert exc.value.detail == (
            "The organization's default LLM references provider connection "
            "'gone', which does not exist. Choose an existing provider connection "
            'or remove the link.'
        )

    @pytest.mark.asyncio
    async def test_editing_a_profile_keeps_its_orphaned_link(
        self, patch_route_db, async_session_maker
    ):
        """A profile whose connection went missing can still be edited (e.g. a
        model change); the UI shows the orphaned link so it can be cleared."""
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            org.llm_profiles = {
                'profiles': {
                    'orphan': {
                        'model': 'anthropic/claude-3-5-sonnet',
                        'provider_connection_id': 'gone',
                    }
                }
            }
            await session.commit()

        await save_profile(
            org_id=org_id,
            name='orphan',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-7-sonnet', provider_connection_id='gone'
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        saved = org.llm_profiles['profiles']['orphan']
        assert saved['model'] == 'anthropic/claude-3-7-sonnet'


class TestApiKeyWhitespace:
    """``min_length=1`` alone lets a whitespace-only key through, which
    ``api_key_value()`` then reports as unset."""

    def test_create_rejects_blank_api_key(self):
        with pytest.raises(ValueError):
            ProviderConnectionCreateRequest(display_name='S', api_key='   ')

    def test_create_strips_surrounding_whitespace(self):
        req = ProviderConnectionCreateRequest(display_name='S', api_key='  sk-key  ')
        assert req.api_key.get_secret_value() == 'sk-key'

    def test_update_rejects_blank_api_key(self):
        with pytest.raises(ValueError):
            ProviderConnectionUpdateRequest(api_key='   ')

    def test_update_strips_surrounding_whitespace(self):
        req = ProviderConnectionUpdateRequest(api_key=' sk-new ')
        assert req.api_key is not None
        assert req.api_key.get_secret_value() == 'sk-new'


class TestApplyProviderConnection:
    """``apply_provider_connection`` overlays the linked connection's
    credentials onto an LLM payload at settings-load time."""

    @staticmethod
    def _org(connections):
        from types import SimpleNamespace

        return SimpleNamespace(id=uuid.uuid4(), provider_connections=connections)

    def test_overlays_key_and_base_url(self):
        from storage.agent_profile_resolution import apply_provider_connection

        org = self._org(
            {
                'connections': {
                    'c1': {
                        'id': 'c1',
                        'display_name': 'Shared',
                        'api_key': 'sk-shared',
                        'base_url': 'https://shared.example.com',
                    }
                }
            }
        )
        out = apply_provider_connection(
            org,
            {
                'model': 'openai/gpt-4o',
                'api_key': 'stale',
                'base_url': 'https://old.example.com',
                'provider_connection_id': 'c1',
            },
        )
        assert out['api_key'] == 'sk-shared'
        assert out['base_url'] == 'https://shared.example.com'
        assert out['model'] == 'openai/gpt-4o'

    def test_unlinked_payload_is_returned_unchanged(self):
        from storage.agent_profile_resolution import apply_provider_connection

        payload = {'model': 'openai/gpt-4o', 'api_key': 'own-key'}
        assert apply_provider_connection(self._org(None), payload) is payload

    def test_dangling_link_drops_the_composed_key(self):
        """The composed key must not go to the provider's default host, which
        the linked LLM never chose; the rest of the payload is kept."""
        from storage.agent_profile_resolution import apply_provider_connection

        payload = {
            'model': 'openai/gpt-4o',
            'api_key': 'own-key',
            'provider_connection_id': 'missing',
        }
        out = apply_provider_connection(self._org({'connections': {}}), payload)
        assert out.get('api_key') is None
        assert out['model'] == 'openai/gpt-4o'
        assert out['provider_connection_id'] == 'missing'


class TestResolveOrgProfileLlm:
    """``resolve_org_profile_llm`` turns a saved org profile into the LLM a run
    launches with; agent-profile launch and the ``/me`` overlay share it."""

    @staticmethod
    def _org(connections):
        from types import SimpleNamespace

        return SimpleNamespace(id=uuid.uuid4(), provider_connections=connections)

    @staticmethod
    def _connections(raw):
        from openhands.app_server.settings.provider_connections import (
            ProviderConnections,
        )

        return ProviderConnections.model_validate(raw or {})

    @staticmethod
    def _proxy_org():
        return TestResolveOrgProfileLlm._org(
            {
                'connections': {
                    'proxy': {
                        'id': 'proxy',
                        'display_name': 'Proxy',
                        'api_key': 'sk-connection',
                        'base_url': 'https://llm-proxy.example.test',
                    }
                }
            }
        )

    def test_linked_profile_takes_the_connection_key_and_base_url(self):
        from pydantic import SecretStr

        from openhands.sdk.llm import LLM
        from storage.agent_profile_resolution import resolve_org_profile_llm

        # A provider model with no base_url: without the connection it would
        # go to the provider's default endpoint with the fallback key.
        llm = resolve_org_profile_llm(
            self._connections(self._proxy_org().provider_connections),
            LLM(model='anthropic/claude-test', provider_connection_id='proxy'),
            fallback_api_key=SecretStr('sk-settings'),
        )

        assert llm.base_url == 'https://llm-proxy.example.test'
        assert llm.api_key is not None
        assert llm.api_key.get_secret_value() == 'sk-connection'

    def test_unlinked_keyless_profile_takes_the_fallback_key(self):
        from pydantic import SecretStr

        from openhands.sdk.llm import LLM
        from storage.agent_profile_resolution import resolve_org_profile_llm

        llm = resolve_org_profile_llm(
            self._connections(None),
            LLM(model='anthropic/claude-test'),
            fallback_api_key=SecretStr('sk-settings'),
        )

        assert llm.api_key is not None
        assert llm.api_key.get_secret_value() == 'sk-settings'

    def test_dangling_link_gets_no_key_when_not_strict(self):
        from pydantic import SecretStr

        from openhands.sdk.llm import LLM
        from storage.agent_profile_resolution import resolve_org_profile_llm

        # The fallback key must not go to the provider's default host, which
        # the profile never chose.
        llm = resolve_org_profile_llm(
            self._connections({'connections': {}}),
            LLM(model='anthropic/claude-test', provider_connection_id='gone'),
            fallback_api_key=SecretStr('sk-settings'),
        )

        assert llm.api_key is None

    def test_dangling_link_raises_when_strict(self):
        from pydantic import SecretStr

        from openhands.sdk.launch import AgentLaunchError
        from openhands.sdk.llm import LLM
        from storage.agent_profile_resolution import resolve_org_profile_llm

        with pytest.raises(AgentLaunchError):
            resolve_org_profile_llm(
                self._connections({'connections': {}}),
                LLM(model='anthropic/claude-test', provider_connection_id='gone'),
                fallback_api_key=SecretStr('sk-settings'),
                strict=True,
            )


class TestOrgLlmProfileLoaderUsesTheSharedRule:
    """Agent-profile launch resolves org profiles with ``resolve_org_profile_llm``
    and keeps a missing connection an error."""

    def test_launch_applies_the_connection_and_rejects_a_dangling_link(self):
        from pydantic import SecretStr

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.sdk.launch import AgentLaunchError
        from openhands.sdk.llm import LLM
        from storage.agent_profile_resolution import OrgLLMProfileLoader

        profiles = LLMProfiles(
            profiles={
                'linked': LLM(
                    model='anthropic/claude-test', provider_connection_id='proxy'
                ),
                'dangling': LLM(
                    model='anthropic/claude-test', provider_connection_id='gone'
                ),
            }
        )
        loader = OrgLLMProfileLoader(
            profiles,
            org=TestResolveOrgProfileLlm._proxy_org(),
            fallback_api_key=SecretStr('sk-settings'),
        )

        linked = loader.load('linked')
        assert linked.base_url == 'https://llm-proxy.example.test'
        assert linked.api_key is not None
        assert linked.api_key.get_secret_value() == 'sk-connection'
        with pytest.raises(AgentLaunchError):
            loader.load('dangling')


class TestOrgUpdateSkipsBaseUrlInferenceForLinkedLlm:
    def test_linked_diff_keeps_base_url_null(self):
        from server.routes.org_models import OrgUpdate

        update = OrgUpdate(
            agent_settings_diff={
                'llm': {
                    'model': 'anthropic/claude-3-5-sonnet',
                    'base_url': None,
                    'provider_connection_id': 'c1',
                }
            }
        )
        assert (
            update.resolve_llm_defaults({}).agent_settings_diff['llm']['base_url']
            is None
        )

    def test_unlinked_diff_still_infers_provider_default(self):
        from server.routes.org_models import OrgUpdate

        update = OrgUpdate(
            agent_settings_diff={
                'llm': {'model': 'anthropic/claude-3-5-sonnet', 'base_url': None}
            }
        )
        assert update.resolve_llm_defaults({}).agent_settings_diff['llm']['base_url']

from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.provider import (
    CustomSecret,
    CustomSecretScope,
    SecretDelivery,
)
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from storage.saas_secrets_store import SaasSecretsStore, _resolve_unique_name
from storage.stored_custom_secrets import StoredCustomSecrets


def _make_jwt_service() -> JwtService:
    key = EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)
    return JwtService(keys=[key])


@pytest.fixture
def jwt_svc():
    return _make_jwt_service()


@pytest.fixture
def mock_user(create_org):
    """Mock user whose org exists, so ``custom_secrets.org_id`` resolves."""
    user = MagicMock()
    user.current_org_id = create_org(id=UUID('a1111111-1111-1111-1111-111111111111')).id
    return user


@pytest.fixture
def secrets_store(async_session_maker, jwt_svc):
    # Inject the test session maker into the store module
    import storage.saas_secrets_store as store_module

    store_module.a_session_maker = async_session_maker

    store = SaasSecretsStore('user-id', jwt_svc)
    # Also add it as an attribute for tests that need direct access
    store.a_session_maker = async_session_maker
    return store


class TestSaasSecretsStore:
    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_store_and_load(self, mock_get_user, secrets_store, mock_user):
        # Setup mock
        mock_get_user.return_value = mock_user

        # Create a Secrets object with some test data
        user_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'api_token': CustomSecret.from_value(
                        {'secret': 'secret_api_token', 'description': ''}
                    ),
                    'db_password': CustomSecret.from_value(
                        {'secret': 'my_password', 'description': ''}
                    ),
                }
            )
        )

        # Store the secrets
        await secrets_store.store(user_secrets)

        # Load the secrets back
        loaded_secrets = await secrets_store.load()

        # Verify the loaded secrets match the original
        assert loaded_secrets is not None
        assert (
            loaded_secrets.custom_secrets['api_token'].secret.get_secret_value()
            == 'secret_api_token'
        )
        assert (
            loaded_secrets.custom_secrets['db_password'].secret.get_secret_value()
            == 'my_password'
        )

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_encryption_decryption(self, mock_get_user, secrets_store, mock_user):
        # Setup mock
        mock_get_user.return_value = mock_user
        # Create a Secrets object with sensitive data
        user_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'api_token': CustomSecret.from_value(
                        {'secret': 'sensitive_token', 'description': ''}
                    ),
                    'secret_key': CustomSecret.from_value(
                        {'secret': 'sensitive_secret', 'description': ''}
                    ),
                    'normal_data': CustomSecret.from_value(
                        {'secret': 'not_sensitive', 'description': ''}
                    ),
                }
            )
        )

        assert (
            user_secrets.custom_secrets['api_token'].secret.get_secret_value()
            == 'sensitive_token'
        )
        # Store the secrets
        await secrets_store.store(user_secrets)

        # Verify the data is encrypted in the database
        from sqlalchemy import select

        async with secrets_store.a_session_maker() as session:
            result = await session.execute(
                select(StoredCustomSecrets)
                .filter(StoredCustomSecrets.keycloak_user_id == 'user-id')
                .filter(StoredCustomSecrets.org_id == mock_user.current_org_id)
            )
            stored = result.scalars().first()

            # The sensitive data should be encrypted
            assert stored.secret_value != 'sensitive_token'
            assert stored.secret_value != 'sensitive_secret'
            assert stored.secret_value != 'not_sensitive'

        # Load the secrets and verify decryption works
        loaded_secrets = await secrets_store.load()
        assert (
            loaded_secrets.custom_secrets['api_token'].secret.get_secret_value()
            == 'sensitive_token'
        )
        assert (
            loaded_secrets.custom_secrets['secret_key'].secret.get_secret_value()
            == 'sensitive_secret'
        )
        assert (
            loaded_secrets.custom_secrets['normal_data'].secret.get_secret_value()
            == 'not_sensitive'
        )

    @pytest.mark.asyncio
    async def test_encrypt_decrypt_kwargs(self, secrets_store):
        # Test encryption and decryption directly
        test_data: dict[str, Any] = {
            'api_token': 'test_token',
            'client_secret': 'test_secret',
            'normal_data': 'not_sensitive',
            'nested': {
                'nested_token': 'nested_secret_value',
                'nested_normal': 'nested_normal_value',
            },
        }

        # Encrypt the data
        secrets_store._encrypt_kwargs(test_data)

        # Sensitive data is encrypted
        assert test_data['api_token'] != 'test_token'
        assert test_data['client_secret'] != 'test_secret'
        assert test_data['normal_data'] != 'not_sensitive'
        assert test_data['nested']['nested_token'] != 'nested_secret_value'
        assert test_data['nested']['nested_normal'] != 'nested_normal_value'

        # Decrypt the data
        secrets_store._decrypt_kwargs(test_data)

        # Verify sensitive data is properly decrypted
        assert test_data['api_token'] == 'test_token'
        assert test_data['client_secret'] == 'test_secret'
        assert test_data['normal_data'] == 'not_sensitive'
        assert test_data['nested']['nested_token'] == 'nested_secret_value'
        assert test_data['nested']['nested_normal'] == 'nested_normal_value'

    @pytest.mark.asyncio
    async def test_empty_user_id(self, secrets_store):
        # Test that load returns None when user_id is empty
        secrets_store.user_id = ''
        assert await secrets_store.load() is None

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_update_existing_secrets(
        self, mock_get_user, secrets_store, mock_user
    ):
        # Setup mock
        mock_get_user.return_value = mock_user
        # Create and store initial secrets
        initial_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'api_token': CustomSecret.from_value(
                        {'secret': 'initial_token', 'description': ''}
                    ),
                    'other_value': CustomSecret.from_value(
                        {'secret': 'initial_value', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(initial_secrets)

        # Create and store updated secrets
        updated_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'api_token': CustomSecret.from_value(
                        {'secret': 'updated_token', 'description': ''}
                    ),
                    'new_value': CustomSecret.from_value(
                        {'secret': 'new_value', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(updated_secrets)

        # Load the secrets and verify they were updated
        loaded_secrets = await secrets_store.load()
        assert (
            loaded_secrets.custom_secrets['api_token'].secret.get_secret_value()
            == 'updated_token'
        )
        assert 'new_value' in loaded_secrets.custom_secrets
        assert (
            loaded_secrets.custom_secrets['new_value'].secret.get_secret_value()
            == 'new_value'
        )

        # The other_value should not still be present
        assert 'other_value' not in loaded_secrets.custom_secrets

    @pytest.mark.asyncio
    async def test_get_instance(self, jwt_svc):
        # Test the get_instance class method
        with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
            store = await SaasSecretsStore.get_instance('test-user-id')
        assert isinstance(store, SaasSecretsStore)
        assert store.user_id == 'test-user-id'
        assert store._jwt_svc is jwt_svc

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_secrets_isolation_between_organizations(
        self, mock_get_user, secrets_store, mock_user, create_org
    ):
        """Test that secrets from one organization are not deleted when storing
        secrets in another organization. This reproduces a bug where switching
        organizations and creating a secret would delete all secrets from the
        user's personal workspace."""
        # org1 already exists via the ``mock_user`` fixture.
        org1_id = UUID('a1111111-1111-1111-1111-111111111111')
        org2_id = create_org(id=UUID('b2222222-2222-2222-2222-222222222222')).id

        # Store secrets in org1 (personal workspace)
        mock_user.current_org_id = org1_id
        mock_get_user.return_value = mock_user
        org1_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'personal_secret': CustomSecret.from_value(
                        {
                            'secret': 'personal_secret_value',
                            'description': 'My personal secret',
                        }
                    ),
                }
            )
        )
        await secrets_store.store(org1_secrets)

        # Verify org1 secrets are stored
        loaded_org1 = await secrets_store.load()
        assert loaded_org1 is not None
        assert 'personal_secret' in loaded_org1.custom_secrets
        assert (
            loaded_org1.custom_secrets['personal_secret'].secret.get_secret_value()
            == 'personal_secret_value'
        )

        # Switch to org2 and store secrets there
        mock_user.current_org_id = org2_id
        mock_get_user.return_value = mock_user
        org2_secrets = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'org2_secret': CustomSecret.from_value(
                        {'secret': 'org2_secret_value', 'description': 'Org2 secret'}
                    ),
                }
            )
        )
        await secrets_store.store(org2_secrets)

        # Verify org2 secrets are stored
        loaded_org2 = await secrets_store.load()
        assert loaded_org2 is not None
        assert 'org2_secret' in loaded_org2.custom_secrets
        assert (
            loaded_org2.custom_secrets['org2_secret'].secret.get_secret_value()
            == 'org2_secret_value'
        )

        # Switch back to org1 and verify secrets are still there
        mock_user.current_org_id = org1_id
        mock_get_user.return_value = mock_user
        loaded_org1_again = await secrets_store.load()
        assert loaded_org1_again is not None
        assert 'personal_secret' in loaded_org1_again.custom_secrets
        assert (
            loaded_org1_again.custom_secrets[
                'personal_secret'
            ].secret.get_secret_value()
            == 'personal_secret_value'
        )
        # Verify org2 secrets are NOT visible in org1
        assert 'org2_secret' not in loaded_org1_again.custom_secrets


class TestResolveUniqueName:
    """Tests for the suffix-based collision resolution helper."""

    def test_no_collision(self):
        assert _resolve_unique_name('MY_TOKEN', set()) == 'MY_TOKEN'

    def test_first_collision_gets_2(self):
        assert _resolve_unique_name('MY_TOKEN', {'MY_TOKEN'}) == 'MY_TOKEN_2'

    def test_multiple_collisions_increment(self):
        taken = {'MY_TOKEN', 'MY_TOKEN_2'}
        assert _resolve_unique_name('MY_TOKEN', taken) == 'MY_TOKEN_3'

    def test_fourth_collision(self):
        taken = {'MY_TOKEN', 'MY_TOKEN_2', 'MY_TOKEN_3'}
        assert _resolve_unique_name('MY_TOKEN', taken) == 'MY_TOKEN_4'

    def test_unchanged_when_unique(self):
        assert _resolve_unique_name('MY_TOKEN', {'OTHER'}) == 'MY_TOKEN'

    def test_empty_taken_set(self):
        assert _resolve_unique_name('MY_TOKEN', set()) == 'MY_TOKEN'


class TestSaasSecretsStoreOrgSharedMerge:
    """Tests for merging personal + org-shared secrets in load()."""

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_merges_personal_and_shared(
        self, mock_get_user, secrets_store, mock_user
    ):
        """Personal and org-shared secrets are both returned by load()."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Store a personal secret
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'PERSONAL_TOKEN': CustomSecret.from_value(
                        {'secret': 'personal_val', 'description': 'mine'}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        # Insert an org-shared secret directly
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='SHARED_TOKEN',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description=secrets_store._jwt_svc.encrypt_value('org-wide'),
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        # Load should return both
        loaded = await secrets_store.load()
        assert loaded is not None
        assert 'PERSONAL_TOKEN' in loaded.custom_secrets
        assert 'SHARED_TOKEN' in loaded.custom_secrets
        assert (
            loaded.custom_secrets['PERSONAL_TOKEN'].secret.get_secret_value()
            == 'personal_val'
        )
        assert (
            loaded.custom_secrets['SHARED_TOKEN'].secret.get_secret_value()
            == 'shared_val'
        )

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_collision_personal_wins_bare_name(
        self, mock_get_user, secrets_store, mock_user
    ):
        """When personal and org-shared have the same name, personal keeps
        the bare name and the org-shared one gets ``_2`` appended."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Store a personal secret named MY_TOKEN
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'MY_TOKEN': CustomSecret.from_value(
                        {'secret': 'personal_val', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        # Insert an org-shared secret with the same name
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='MY_TOKEN',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description=secrets_store._jwt_svc.encrypt_value('org-wide'),
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        loaded = await secrets_store.load()
        assert loaded is not None
        # Personal keeps bare name
        assert 'MY_TOKEN' in loaded.custom_secrets
        assert (
            loaded.custom_secrets['MY_TOKEN'].secret.get_secret_value()
            == 'personal_val'
        )
        # Org-shared gets _2
        assert 'MY_TOKEN_2' in loaded.custom_secrets
        assert (
            loaded.custom_secrets['MY_TOKEN_2'].secret.get_secret_value()
            == 'shared_val'
        )

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_assigns_scope(self, mock_get_user, secrets_store, mock_user):
        """load() tags personal secrets PERSONAL and org-shared ORGANIZATION,
        including an org-shared secret suffixed after a name collision."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # A personal secret that also collides with an org-shared one, plus a
        # distinct personal secret.
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'SHARED_TOKEN': CustomSecret.from_value(
                        {'secret': 'personal_val', 'description': 'mine'}
                    ),
                    'PERSONAL_ONLY': CustomSecret.from_value(
                        {'secret': 'only_mine', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        async with secrets_store.a_session_maker() as session:
            session.add(
                StoredCustomSecrets(
                    keycloak_user_id='admin-user-id',
                    org_id=org_id,
                    secret_name='SHARED_TOKEN',
                    secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                    description=secrets_store._jwt_svc.encrypt_value('org-wide'),
                    is_org_shared=True,
                )
            )
            session.add(
                StoredCustomSecrets(
                    keycloak_user_id='admin-user-id',
                    org_id=org_id,
                    secret_name='ORG_ONLY',
                    secret_value=secrets_store._jwt_svc.encrypt_value('org_val'),
                    description=secrets_store._jwt_svc.encrypt_value('bot'),
                    is_org_shared=True,
                )
            )
            await session.commit()

        loaded = await secrets_store.load()
        assert loaded is not None
        # Personal secrets keep the default personal scope.
        assert (
            loaded.custom_secrets['PERSONAL_ONLY'].scope == CustomSecretScope.PERSONAL
        )
        assert loaded.custom_secrets['SHARED_TOKEN'].scope == CustomSecretScope.PERSONAL
        # Org-shared secrets — including the one suffixed after the collision —
        # are tagged ORGANIZATION.
        assert loaded.custom_secrets['ORG_ONLY'].scope == CustomSecretScope.ORGANIZATION
        assert (
            loaded.custom_secrets['SHARED_TOKEN_2'].scope
            == CustomSecretScope.ORGANIZATION
        )
        # The suffixed org value is preserved (scope is set without re-decrypting).
        assert (
            loaded.custom_secrets['SHARED_TOKEN_2'].secret.get_secret_value()
            == 'shared_val'
        )

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_store_does_not_delete_org_shared(
        self, mock_get_user, secrets_store, mock_user
    ):
        """Storing personal secrets must not clobber org-shared secrets."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Insert an org-shared secret
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='ORG_SECRET',
                secret_value=secrets_store._jwt_svc.encrypt_value('org_val'),
                description='org-wide',
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        # Store a personal secret (triggers delete + re-insert of personal)
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'PERSONAL': CustomSecret.from_value(
                        {'secret': 'personal_val', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        # The org-shared secret must still exist
        from sqlalchemy import select

        async with secrets_store.a_session_maker() as session:
            result = await session.execute(
                select(StoredCustomSecrets).filter(
                    StoredCustomSecrets.secret_name == 'ORG_SECRET',
                    StoredCustomSecrets.is_org_shared.is_(True),
                )
            )
            shared_rows = result.scalars().all()
            assert len(shared_rows) == 1
            assert shared_rows[0].secret_name == 'ORG_SECRET'

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_without_org_shared_secrets(
        self, mock_get_user, secrets_store, mock_user
    ):
        """load() works normally when no org-shared secrets exist."""
        mock_get_user.return_value = mock_user

        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'MY_SECRET': CustomSecret.from_value(
                        {'secret': 'val', 'description': ''}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        loaded = await secrets_store.load()
        assert loaded is not None
        assert 'MY_SECRET' in loaded.custom_secrets
        assert loaded.custom_secrets['MY_SECRET'].secret.get_secret_value() == 'val'

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_list_personal_excludes_shared(
        self, mock_get_user, secrets_store, mock_user
    ):
        """list_personal() returns only personal secrets, not org-shared."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Store a personal secret
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'PERSONAL': CustomSecret.from_value(
                        {'secret': 'val', 'description': 'mine'}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        # Insert an org-shared secret
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='SHARED',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description='org-wide',
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        personal_list = await secrets_store.list_personal()
        names = [name for name, _ in personal_list]
        assert 'PERSONAL' in names
        assert 'SHARED' not in names

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_personal_excludes_shared(
        self, mock_get_user, secrets_store, mock_user
    ):
        """load_personal() returns only personal secrets, not org-shared."""
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Store a personal secret
        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'PERSONAL': CustomSecret.from_value(
                        {'secret': 'val', 'description': 'mine'}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        # Insert an org-shared secret (description must be encrypted, as
        # store() would write it, because load()/_decrypt_kwargs decrypts it).
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='SHARED',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description=secrets_store._jwt_svc.encrypt_value('org-wide'),
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        loaded = await secrets_store.load_personal()
        assert loaded is not None
        assert 'PERSONAL' in loaded.custom_secrets
        assert loaded.custom_secrets['PERSONAL'].secret.get_secret_value() == 'val'
        assert 'SHARED' not in loaded.custom_secrets
        # load() (merged) still surfaces SHARED — load_personal must not.
        merged = await secrets_store.load()
        assert merged is not None
        assert 'SHARED' in merged.custom_secrets

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_store_after_load_personal_does_not_duplicate_shared(
        self, mock_get_user, secrets_store, mock_user
    ):
        """Reproduces the duplicate-shared-secret bug.

        Before the fix, the write path did load() (merged personal + shared),
        then store() re-inserted every secret in that dict as a personal row
        — so a shared secret named SHARED gained a personal duplicate SHARED_2
        every time the user wrote any secret. With load_personal(), the dict
        handed to store() contains only personal secrets, so no duplicate is
        created.
        """
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        # Insert an org-shared secret (description must be encrypted, as
        # store() would write it, because load()/_decrypt_kwargs decrypts it).
        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='SHARED',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description=secrets_store._jwt_svc.encrypt_value('org-wide'),
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        # Simulate the create_custom_secret write path: load_personal -> add
        # a personal secret -> store. This used to create SHARED_2.
        existing = await secrets_store.load_personal()
        custom_secrets = dict(existing.custom_secrets) if existing else {}
        custom_secrets['MY_SECRET'] = CustomSecret.from_value(
            {'secret': 'my_val', 'description': ''}
        )
        await secrets_store.store(
            Secrets(custom_secrets=MappingProxyType(custom_secrets))
        )

        from sqlalchemy import select

        async with secrets_store.a_session_maker() as session:
            result = await session.execute(
                select(StoredCustomSecrets).filter(
                    StoredCustomSecrets.org_id == org_id,
                )
            )
            rows = result.scalars().all()

        names_shared = {r.secret_name for r in rows if r.is_org_shared}
        names_personal = {r.secret_name for r in rows if not r.is_org_shared}
        # The shared secret is untouched — still exactly one SHARED row.
        assert names_shared == {'SHARED'}
        # No personal duplicate of the shared secret was created.
        assert 'SHARED_2' not in names_personal
        assert 'SHARED' not in names_personal
        # The user's new secret was stored.
        assert 'MY_SECRET' in names_personal

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_personal_returns_decrypted_values(
        self, mock_get_user, secrets_store, mock_user
    ):
        """load_personal() must return decrypted secret values, like load()."""
        mock_get_user.return_value = mock_user

        personal = Secrets(
            custom_secrets=MappingProxyType(
                {
                    'MY_SECRET': CustomSecret.from_value(
                        {'secret': 'plaintext_val', 'description': 'desc'}
                    ),
                }
            )
        )
        await secrets_store.store(personal)

        loaded = await secrets_store.load_personal()
        assert loaded is not None
        assert (
            loaded.custom_secrets['MY_SECRET'].secret.get_secret_value()
            == 'plaintext_val'
        )
        assert loaded.custom_secrets['MY_SECRET'].description == 'desc'

    @pytest.mark.asyncio
    async def test_load_personal_empty_user_id(self, secrets_store):
        """load_personal() returns None when user_id is empty, like load()."""
        secrets_store.user_id = ''
        assert await secrets_store.load_personal() is None

    @pytest.mark.asyncio
    @patch(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        new_callable=AsyncMock,
    )
    async def test_load_includes_shared_secret_without_description(
        self, mock_get_user, secrets_store, mock_user
    ):
        """An org-shared secret created without a description is still loaded.

        OrgSecretsStore.create_shared stores a NULL description when the
        form field is left blank. load() must surface that secret to the
        runtime like any other, with an empty description.
        """
        mock_get_user.return_value = mock_user
        org_id = mock_user.current_org_id

        async with secrets_store.a_session_maker() as session:
            shared = StoredCustomSecrets(
                keycloak_user_id='admin-user-id',
                org_id=org_id,
                secret_name='SHARED_NO_DESC',
                secret_value=secrets_store._jwt_svc.encrypt_value('shared_val'),
                description=None,
                is_org_shared=True,
            )
            session.add(shared)
            await session.commit()

        loaded = await secrets_store.load()

        assert loaded is not None
        assert 'SHARED_NO_DESC' in loaded.custom_secrets
        assert (
            loaded.custom_secrets['SHARED_NO_DESC'].secret.get_secret_value()
            == 'shared_val'
        )
        assert loaded.custom_secrets['SHARED_NO_DESC'].description == ''


class TestSaasSecretsStorePersonalRowWrites:
    """``upsert_personal`` and ``delete_personal`` touch one personal row."""

    @pytest.fixture(autouse=True)
    def _no_user_lookup(self):
        """The store has its org set, so the user row is not needed."""
        with patch(
            'storage.saas_secrets_store.UserStore.get_user_by_id',
            AsyncMock(return_value=None),
        ):
            yield

    @pytest.fixture
    def org_id(self, mock_user):
        return mock_user.current_org_id

    @pytest.fixture
    def sa_store(self, secrets_store, jwt_svc, org_id):
        """A store for one user with its org set, as for a service account."""
        store = SaasSecretsStore('sa-id', jwt_svc, effective_org_id=org_id)
        store.a_session_maker = secrets_store.a_session_maker
        return store

    async def _insert(self, store, user_id, org_id, name, value, shared=False):
        async with store.a_session_maker() as session:
            session.add(
                StoredCustomSecrets(
                    keycloak_user_id=user_id,
                    org_id=org_id,
                    secret_name=name,
                    secret_value=store._jwt_svc.encrypt_value(value),
                    description=store._jwt_svc.encrypt_value(f'{name} desc'),
                    is_org_shared=shared,
                )
            )
            await session.commit()

    async def _rows(self, store):
        from sqlalchemy import select

        async with store.a_session_maker() as session:
            rows = (await session.execute(select(StoredCustomSecrets))).scalars().all()
            return {
                (r.keycloak_user_id, r.secret_name, r.is_org_shared): r.id for r in rows
            }

    @pytest.mark.asyncio
    async def test_upsert_personal_keeps_other_rows(self, sa_store, org_id):
        """GIVEN personal, org-shared and another user's rows WHEN one is upserted THEN every other row keeps its id."""
        await self._insert(sa_store, 'sa-id', org_id, 'A', 'a')
        await self._insert(sa_store, 'sa-id', org_id, 'SHARED', 's', shared=True)
        await self._insert(sa_store, 'other', org_id, 'A', 'x')
        before = await self._rows(sa_store)

        await sa_store.upsert_personal('B', 'b', 'bee')

        after = await self._rows(sa_store)
        assert before.items() <= after.items()
        assert ('sa-id', 'B', False) in after
        loaded = await sa_store.load_personal()
        assert loaded.custom_secrets['B'].secret.get_secret_value() == 'b'
        assert loaded.custom_secrets['B'].description == 'bee'

    @pytest.mark.asyncio
    async def test_upsert_personal_updates_in_place(self, sa_store, org_id):
        """GIVEN a personal secret WHEN it is upserted again THEN the same row holds the new value, and a missing description keeps the old one."""
        await self._insert(sa_store, 'sa-id', org_id, 'A', 'old')
        before = await self._rows(sa_store)

        await sa_store.upsert_personal('A', 'new', None)

        assert await self._rows(sa_store) == before
        loaded = await sa_store.load_personal()
        assert loaded.custom_secrets['A'].secret.get_secret_value() == 'new'
        assert loaded.custom_secrets['A'].description == 'A desc'

    @pytest.mark.asyncio
    async def test_upsert_personal_does_not_overwrite_shared_secret_of_same_name(
        self, sa_store, org_id
    ):
        """GIVEN an org-shared secret named X WHEN the user upserts a personal X THEN a new personal row is added and the shared row is unchanged."""
        await self._insert(sa_store, 'admin', org_id, 'X', 'shared', shared=True)

        await sa_store.upsert_personal('X', 'mine', None)

        rows = await self._rows(sa_store)
        assert ('admin', 'X', True) in rows
        assert ('sa-id', 'X', False) in rows

    @pytest.mark.asyncio
    async def test_delete_personal_removes_only_that_row(self, sa_store, org_id):
        """GIVEN personal rows, a shared row and another user's row WHEN one personal secret is deleted THEN only that row goes."""
        await self._insert(sa_store, 'sa-id', org_id, 'A', 'a')
        await self._insert(sa_store, 'sa-id', org_id, 'B', 'b')
        await self._insert(sa_store, 'admin', org_id, 'A', 'shared', shared=True)
        await self._insert(sa_store, 'other', org_id, 'A', 'x')

        assert await sa_store.delete_personal('A') is True
        assert await sa_store.delete_personal('A') is False

        assert set(await self._rows(sa_store)) == {
            ('sa-id', 'B', False),
            ('admin', 'A', True),
            ('other', 'A', False),
        }

    @pytest.mark.asyncio
    async def test_org_bound_key_loads_personal_and_shared(self, sa_store, org_id):
        """GIVEN a service account with a personal secret and an org with a shared one WHEN the SA loads with its org id THEN both load, and a clashing shared name gets a suffix."""
        await self._insert(sa_store, 'sa-id', org_id, 'MINE', 'm')
        await self._insert(sa_store, 'sa-id', org_id, 'CLASH', 'personal')
        await self._insert(sa_store, 'admin', org_id, 'SHARED', 's', shared=True)
        await self._insert(sa_store, 'admin', org_id, 'CLASH', 'shared', shared=True)

        # ``load`` is what the sandbox secret endpoints call for an API key
        # bound to the org: the org comes from the store, not the user row.
        loaded = await sa_store.load()

        values = {
            name: secret.secret.get_secret_value()
            for name, secret in loaded.custom_secrets.items()
        }
        assert values == {
            'MINE': 'm',
            'SHARED': 's',
            'CLASH': 'personal',
            'CLASH_2': 'shared',
        }


class TestSaasSecretsStoreProxyDelivery:
    """A proxy-delivered secret keeps its row and its name, but its value stays
    out of the secrets a sandbox is given."""

    @pytest.fixture(autouse=True)
    def _no_user_lookup(self):
        """The store has its org set, so the user row is not needed."""
        with patch(
            'storage.saas_secrets_store.UserStore.get_user_by_id',
            AsyncMock(return_value=MagicMock()),
        ):
            yield

    @pytest.fixture
    def store(self, secrets_store, jwt_svc, mock_user):
        store = SaasSecretsStore(
            'user-id', jwt_svc, effective_org_id=mock_user.current_org_id
        )
        store.a_session_maker = secrets_store.a_session_maker
        return store

    @staticmethod
    def _proxied(value: str = 'proxied-value') -> CustomSecret:
        return CustomSecret(
            secret=SecretStr(value),
            delivery=SecretDelivery.PROXY,
            proxy_hosts=('api.example.com',),
        )

    @pytest.mark.asyncio
    async def test_load_leaves_out_a_proxy_delivered_secret(self, store):
        # Arrange
        await store.store(
            Secrets(
                custom_secrets={
                    'DIRECT': CustomSecret(secret=SecretStr('direct-value')),
                    'PROXIED': self._proxied(),
                }
            )
        )

        # Act
        loaded = await store.load()
        proxy_rows = await store.load_proxy_rows()

        # Assert
        assert set(loaded.custom_secrets) == {'DIRECT'}
        assert set(proxy_rows) == {'PROXIED'}
        assert proxy_rows['PROXIED'].proxy_hosts == ['api.example.com']

    @pytest.mark.asyncio
    async def test_saving_another_secret_keeps_proxy_delivery(self, store):
        # Arrange
        await store.store(Secrets(custom_secrets={'PROXIED': self._proxied()}))

        # Act: the secrets API rewrites every personal row on each save.
        personal = await store.load_personal()
        await store.store(
            Secrets(
                custom_secrets={
                    **personal.custom_secrets,
                    'NEW': CustomSecret(secret=SecretStr('new-value')),
                }
            )
        )

        # Assert
        saved = (await store.load_personal()).custom_secrets['PROXIED']
        assert saved.delivery == SecretDelivery.PROXY
        assert saved.proxy_hosts == ('api.example.com',)
        assert saved.secret.get_secret_value() == 'proxied-value'

    @pytest.mark.asyncio
    async def test_proxy_delivered_secret_keeps_its_name_over_a_shared_one(
        self, store, mock_user
    ):
        # Arrange: a personal and an org-shared secret with the same name.
        await store.store(Secrets(custom_secrets={'TOKEN': self._proxied()}))
        async with store.a_session_maker() as session:
            session.add(
                StoredCustomSecrets(
                    keycloak_user_id='admin-id',
                    org_id=mock_user.current_org_id,
                    secret_name='TOKEN',
                    secret_value=store._jwt_svc.encrypt_value('shared-value'),
                    is_org_shared=True,
                )
            )
            await session.commit()

        # Act
        loaded = await store.load()

        # Assert: the shared secret does not take over the proxied one's name.
        assert set(loaded.custom_secrets) == {'TOKEN_2'}
        assert set(await store.load_proxy_rows()) == {'TOKEN'}

"""SECRET_PROXY_REQUIRED_EGRESS_GROUP: on Kubernetes, a placeholder is minted
only for a sandbox the sandbox service verifies to run in the required egress
group (``SandboxService.get_verified_egress_group``). Unset, standalone Docker
behaves as before. The stores, the service and the feature flag service run
for real against the test database; the sandbox service is a stand-in.
"""

from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.errors import SandboxError
from openhands.app_server.integrations.provider import CustomSecret, SecretDelivery
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.utils import secret_proxy_hooks
from server.secret_proxy import service as proxy_service
from server.secret_proxy.config import SecretProxyConfigError, get_settings
from storage.saas_secrets_store import SaasSecretsStore
from storage.stored_secret_proxy_grant import StoredSecretProxyGrant

# The same values as in conftest.py.
USER_ID = 'user-id'
SANDBOX_ID = 'sandbox-1'
REQUIRED = 'secret-proxy'


class _VerifyingSandboxService:
    """Stands in for RemoteSandboxService: reports the runtime's group."""

    def __init__(self, group: str | None = None, error: Exception | None = None):
        self.group = group
        self.error = error
        self.calls: list[str] = []

    async def get_verified_egress_group(self, sandbox_id: str) -> str | None:
        self.calls.append(sandbox_id)
        if self.error is not None:
            raise self.error
        return self.group


class _DockerSandboxService:
    """A provider without egress-group verification (standalone Docker)."""


@pytest.fixture
async def proxy_secret(secret_proxy, sandbox, jwt_service, org_id) -> None:
    """An eligible org holding one proxy-delivered personal secret."""
    await SaasSecretsStore(USER_ID, jwt_service, effective_org_id=org_id).store(
        Secrets(
            custom_secrets={
                'PERSONAL_TOKEN': CustomSecret(
                    secret=SecretStr('real-token-value'),
                    delivery=SecretDelivery.PROXY,
                    proxy_hosts=('api.example.com',),
                )
            }
        )
    )


@pytest.fixture
def required_group(monkeypatch):
    monkeypatch.setenv('SECRET_PROXY_REQUIRED_EGRESS_GROUP', REQUIRED)


async def _launch(org_id: UUID, sandbox_service):
    return await proxy_service.launch_secrets(
        user_id=USER_ID,
        org_id=org_id,
        org_only=False,
        names=None,
        taken=(),
        sandbox_id=SANDBOX_ID,
        conversation_id=uuid4(),
        sandbox_service=sandbox_service,
    )


async def _grants(async_session_maker) -> list:
    async with async_session_maker() as session:
        return (await session.execute(select(StoredSecretProxyGrant))).all()


@pytest.mark.asyncio
async def test_unset_group_keeps_standalone_docker_behavior(proxy_secret, org_id):
    # Act
    secrets = await _launch(org_id, _DockerSandboxService())

    # Assert
    assert secrets['PERSONAL_TOKEN'].get_value().startswith('ohsp_')


@pytest.mark.asyncio
async def test_verified_group_gets_a_placeholder(proxy_secret, required_group, org_id):
    # Arrange
    sandbox_service = _VerifyingSandboxService(group=REQUIRED)

    # Act
    secrets = await _launch(org_id, sandbox_service)

    # Assert
    assert secrets['PERSONAL_TOKEN'].get_value().startswith('ohsp_')
    assert sandbox_service.calls == [SANDBOX_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'sandbox_service',
    [
        _VerifyingSandboxService(group=None),
        _VerifyingSandboxService(group='other-group'),
        _VerifyingSandboxService(error=SandboxError('runtime API unavailable')),
        _DockerSandboxService(),
        None,
    ],
    ids=['absent', 'mismatch', 'verification-error', 'unsupported-provider', 'none'],
)
async def test_unverified_sandbox_fails_closed(
    proxy_secret, required_group, org_id, async_session_maker, sandbox_service
):
    # Act / Assert
    with pytest.raises(proxy_service.SecretProxyEgressError):
        await _launch(org_id, sandbox_service)
    assert await _grants(async_session_maker) == []


@pytest.mark.asyncio
async def test_launch_path_withholds_and_attach_path_refuses(
    proxy_secret, required_group, org_id, async_session_maker
):
    # Arrange
    kwargs = {
        'user_id': USER_ID,
        'org_id': org_id,
        'org_only': False,
        'names': None,
        'taken': (),
        'sandbox_id': SANDBOX_ID,
        'conversation_id': uuid4(),
        'sandbox_service': _VerifyingSandboxService(group='other-group'),
    }

    # Act
    launched = await secret_proxy_hooks.launch_secrets(**kwargs)
    with pytest.raises(HTTPException) as refused:
        await secret_proxy_hooks.launch_secrets(**kwargs, fail_on_egress=True)

    # Assert
    assert launched == {}
    assert refused.value.status_code == 409
    assert await _grants(async_session_maker) == []


@pytest.mark.asyncio
async def test_org_eligibility_is_checked_before_the_egress_group(
    secret_proxy_transport, sandbox, required_group, create_org
):
    # Arrange: an org outside the beta allowlist.
    sandbox_service = _VerifyingSandboxService(group=REQUIRED)

    # Act
    secrets = await _launch(create_org().id, sandbox_service)

    # Assert
    assert secrets == {}
    assert sandbox_service.calls == []


def test_invalid_required_group_is_a_startup_error(monkeypatch):
    # Arrange
    monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
    monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', 'test-control-token')
    monkeypatch.setenv('SECRET_PROXY_REQUIRED_EGRESS_GROUP', 'Not A Label')

    # Act / Assert
    with pytest.raises(SecretProxyConfigError):
        get_settings()

"""Unit tests for an organization's stored tracing backend."""

from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from storage.org_observability import (
    LaminarObservabilityBackend,
    OtlpObservabilityBackend,
)
from storage.org_observability_store import (
    OrgObservabilityOrgMissingError,
    get_org_observability,
    update_org_observability,
)

ORG_ID = UUID('c6666666-6666-6666-6666-666666666666')
LAMINAR = LaminarObservabilityBackend(
    project_api_key=SecretStr('lmnr-org-secret'), base_url=None
)
OTLP = OtlpObservabilityBackend(
    endpoint='https://otel.example/v1/traces',
    headers={'Authorization': SecretStr('Bearer otlp-org-secret')},
)


@pytest.fixture
def org(async_session_maker, create_org):
    create_org(id=ORG_ID)
    with patch('storage.org_observability_store.a_session_maker', async_session_maker):
        yield ORG_ID


async def test_an_org_starts_on_the_deployment_backend(org):
    assert await get_org_observability(org) is None


@pytest.mark.parametrize('config', [LAMINAR, OTLP], ids=['laminar', 'otlp'])
async def test_round_trip_keeps_credentials(org, config):
    previous, current = await update_org_observability(org, lambda _: config)

    assert previous is None
    assert current == config
    assert await get_org_observability(org) == config


@pytest.mark.parametrize(
    ('config', 'secret'),
    [(LAMINAR, 'lmnr-org-secret'), (OTLP, 'otlp-org-secret')],
    ids=['laminar', 'otlp'],
)
async def test_credentials_are_encrypted_at_rest(org, session_maker, config, secret):
    await update_org_observability(org, lambda _: config)

    with session_maker() as session:
        raw = session.execute(
            text('SELECT observability_config FROM org WHERE id = :id'),
            {'id': org},
        ).scalar_one()
    assert secret not in raw
    assert config.kind not in raw


async def test_resolve_receives_the_stored_backend(org):
    await update_org_observability(org, lambda _: LAMINAR)
    seen = []

    previous, current = await update_org_observability(
        org, lambda stored: seen.append(stored) or OTLP
    )

    assert seen == [LAMINAR]
    assert previous == LAMINAR
    assert current == OTLP


async def test_resolving_to_none_clears_the_backend(org):
    await update_org_observability(org, lambda _: OTLP)

    previous, current = await update_org_observability(org, lambda _: None)

    assert (previous, current) == (OTLP, None)
    assert await get_org_observability(org) is None


async def test_a_failing_resolve_leaves_the_stored_backend(org):
    await update_org_observability(org, lambda _: LAMINAR)

    def refuse(_):
        raise ValueError('refused')

    with pytest.raises(ValueError, match='refused'):
        await update_org_observability(org, refuse)

    assert await get_org_observability(org) == LAMINAR


async def test_missing_org(org):
    with pytest.raises(OrgObservabilityOrgMissingError):
        await update_org_observability(uuid4(), lambda _: LAMINAR)


def test_secrets_are_hidden_outside_the_persistence_dump():
    dumped = OTLP.model_dump(mode='json')

    assert dumped['headers'] == {'Authorization': None}
    assert LAMINAR.model_dump(mode='json')['project_api_key'] is None

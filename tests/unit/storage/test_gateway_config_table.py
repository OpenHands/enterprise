"""Real-DB tests for the gateway_config table: what later steps rely on it to enforce."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from storage.encrypt_utils import decrypt_value
from storage.gateway_config import StoredGatewayConfig

CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat'},
}


def _row(org_id, gateway_id='gw') -> StoredGatewayConfig:
    return StoredGatewayConfig(
        org_id=org_id,
        kind='openai_compatible',
        gateway_id=gateway_id,
        config=CONFIG,
        updated_by='op',
    )


def _add(session_maker, row: StoredGatewayConfig) -> None:
    with session_maker() as session:
        session.add(row)
        session.commit()


def test_config_is_encrypted_at_rest(session_maker, create_org, engine):
    org = create_org().id
    _add(session_maker, _row(org))

    with engine.connect() as c:
        stored = c.execute(
            text('SELECT config FROM gateway_config WHERE org_id = :o'), {'o': org}
        ).scalar_one()
    assert 'gw.customer.example' not in stored
    assert json.loads(decrypt_value(stored)) == CONFIG

    with session_maker() as session:
        row = session.query(StoredGatewayConfig).filter_by(org_id=org).one()
        assert row.config == CONFIG
        assert row.enabled is False


def test_one_row_per_org(session_maker, create_org):
    org = create_org().id
    _add(session_maker, _row(org))
    with pytest.raises(IntegrityError):
        _add(session_maker, _row(org, gateway_id='second'))


def test_at_most_one_deployment_default_row(session_maker):
    _add(session_maker, _row(None))
    with pytest.raises(IntegrityError):
        _add(session_maker, _row(None, gateway_id='second'))


def test_rows_are_removed_with_their_org(session_maker, create_org, engine):
    org = create_org().id
    _add(session_maker, _row(org))
    with engine.begin() as c:
        c.execute(text('DELETE FROM org WHERE id = :o'), {'o': org})
        remaining = c.execute(text('SELECT count(*) FROM gateway_config')).scalar_one()
    assert remaining == 0

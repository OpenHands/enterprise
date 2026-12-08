import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from secrets import token_urlsafe
from threading import Event

import jwt_data_rotation
import pytest
from jwt_data_rotation import Field, load_inventory, scan
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey


def make_key(key_id, **options):
    return EncryptionKey(id=key_id, key=SecretStr(token_urlsafe(48)), **options)


def test_reencrypt_and_verify_offline_token_preserves_json_envelope(engine):
    old = make_key('old')
    new = make_key('new')
    historical = make_key('recovery')
    old_service = JwtService([old])
    recovered_service = JwtService([historical])
    rotated = JwtService(
        [
            new,
            old.model_copy(update={'active': False}),
            historical.model_copy(update={'active': False, 'verify_signatures': False}),
        ]
    )
    field = Field('offline_token', json_key='tokens', json_text=True)
    inventory = {'offline_tokens': [field]}
    samples = {
        'first': old_service.encrypt_value('one'),
        'second': recovered_service.encrypt_value('two'),
        'third': rotated.encrypt_value('three'),
    }

    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO offline_tokens (user_id, offline_token) VALUES (:id, :data)'
            ),
            [
                {'id': name, 'data': json.dumps({'tokens': value, 'keep': name})}
                for name, value in samples.items()
            ],
        )

    before = scan(engine, rotated, inventory, mode='scan', batch_size=1)
    assert before['offline_tokens.offline_token.tokens'] == {
        'jwe:old': 1,
        'jwe:recovery': 1,
        'jwe:new': 1,
    }
    verification_before_backfill = scan(
        engine, rotated, inventory, mode='verify', batch_size=1
    )
    assert verification_before_backfill['offline_tokens.offline_token.tokens'] == {
        'jwe:new': 1,
        'unreadable': 2,
    }
    changed = scan(engine, rotated, inventory, mode='backfill', batch_size=1)
    assert changed['offline_tokens.offline_token.tokens']['rewritten'] == 2
    verified = scan(engine, JwtService([new]), inventory, mode='verify', batch_size=1)
    assert verified['offline_tokens.offline_token.tokens'] == {'jwe:new': 3}

    with engine.connect() as connection:
        rows = dict(
            connection.execute(
                text('SELECT user_id, offline_token FROM offline_tokens')
            ).all()
        )

    primary = JwtService([new])
    for name, expected in {'first': 'one', 'second': 'two', 'third': 'three'}.items():
        envelope = json.loads(rows[name])
        assert envelope['keep'] == name
        assert primary.decrypt_value(envelope['tokens']) == expected
    assert json.loads(rows['third'])['tokens'] == samples['third']


def test_backfill_stops_on_unreadable_ciphertext_and_rolls_back_batch(engine):
    old = make_key('old')
    new = make_key('new')
    old_ciphertext = JwtService([old]).encrypt_value('one')
    rotated = JwtService([new, old.model_copy(update={'active': False})])
    inventory = {'offline_tokens': [Field('offline_token')]}
    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO offline_tokens (user_id, offline_token) VALUES (:id, :data)'
            ),
            [
                {'id': 'first', 'data': old_ciphertext},
                {'id': 'second', 'data': 'damaged'},
            ],
        )

    assert scan(engine, rotated, inventory, mode='scan', batch_size=2) == {
        'offline_tokens.offline_token': {'jwe:old': 1, 'unreadable': 1}
    }
    with pytest.raises(ValueError, match='offline_tokens.offline_token'):
        scan(engine, rotated, inventory, mode='backfill', batch_size=2)

    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT offline_token FROM offline_tokens WHERE user_id = 'first'")
        ).scalar_one()
    assert stored == old_ciphertext


def test_candidate_inventory_matches_migrated_schema(engine):
    inventory = load_inventory(Path(__file__).with_name('inventory.candidate.json'))
    counts = scan(
        engine, JwtService([make_key('test')]), inventory, mode='scan', batch_size=100
    )
    assert set(counts) == {
        f'{table}.{spec.name}' for table, fields in inventory.items() for spec in fields
    }


def test_backfill_locks_the_row_before_decrypting(engine, monkeypatch):
    old = make_key('old')
    new = make_key('new')
    rotated = JwtService([new, old.model_copy(update={'active': False})])
    inventory = {'offline_tokens': [Field('offline_token')]}
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO offline_tokens (user_id, offline_token) VALUES ('first', :data)"
            ),
            {'data': JwtService([old]).encrypt_value('one')},
        )

    decoding = Event()
    proceed = Event()
    original_decode = jwt_data_rotation.decode

    def pause_before_decode(*args):
        decoding.set()
        if not proceed.wait(timeout=5):
            raise TimeoutError('Backfill test did not release the paused decode')
        return original_decode(*args)

    monkeypatch.setattr(jwt_data_rotation, 'decode', pause_before_decode)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            scan, engine, rotated, inventory, mode='backfill', batch_size=1
        )
        try:
            assert decoding.wait(timeout=5)
            with (
                pytest.raises(DBAPIError) as locked,
                engine.begin() as connection,
            ):
                connection.execute(text("SET LOCAL lock_timeout = '100ms'"))
                connection.execute(
                    text(
                        "UPDATE offline_tokens SET offline_token = :data WHERE user_id = 'first'"
                    ),
                    {'data': rotated.encrypt_value('concurrent update')},
                )
            assert locked.value.orig.args[0]['C'] == '55P03'
        finally:
            proceed.set()
        assert (
            future.result(timeout=5)['offline_tokens.offline_token']['rewritten'] == 1
        )


def test_repair_with_old_primary_only_rewrites_the_recovery_key(engine):
    old = make_key('old')
    preload = make_key('preloaded')
    recovery = make_key('recovery')
    service = JwtService(
        [
            old,
            preload.model_copy(update={'active': False}),
            recovery.model_copy(update={'active': False, 'verify_signatures': False}),
        ]
    )
    inventory = {'offline_tokens': [Field('offline_token')]}
    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO offline_tokens (user_id, offline_token) VALUES (:id, :data)'
            ),
            [
                {'id': key.id, 'data': JwtService([key]).encrypt_value('saved')}
                for key in (preload, recovery)
            ],
        )

    repaired = scan(
        engine,
        service,
        inventory,
        mode='backfill',
        batch_size=1,
        source_key_id=recovery.id,
    )
    assert repaired['offline_tokens.offline_token']['rewritten'] == 1
    assert scan(engine, service, inventory, mode='scan', batch_size=1) == {
        'offline_tokens.offline_token': {'jwe:old': 1, 'jwe:preloaded': 1}
    }

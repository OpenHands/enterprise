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


def seed_offline_tokens(engine, *names):
    old = make_key('old')
    new = make_key('new')
    source = JwtService([old])
    ciphertext = {name: source.encrypt_value(name) for name in names}
    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO offline_tokens (user_id, offline_token) VALUES (:id, :data)'
            ),
            [{'id': name, 'data': value} for name, value in ciphertext.items()],
        )
    return JwtService([new, old.model_copy(update={'active': False})]), ciphertext


def read_offline_tokens(engine):
    with engine.connect() as connection:
        return dict(
            connection.execute(
                text('SELECT user_id, offline_token FROM offline_tokens')
            ).all()
        )


def test_canary_scans_backfills_and_verifies_only_selected_rows(engine):
    service, original = seed_offline_tokens(engine, 'canary', 'other')
    inventory = {
        'offline_tokens': [Field('offline_token')],
        'user_settings': [Field('llm_api_key')],
    }
    field = 'offline_tokens.offline_token'
    scope = {'offline_tokens': [{'user_id': 'canary'}]}
    options = {'batch_size': 1, 'scope': scope}

    assert scan(engine, service, inventory, mode='scan', **options) == {
        field: {'jwe:old': 1}
    }
    assert read_offline_tokens(engine) == original

    progress = []

    def confirm_committed(batch):
        assert read_offline_tokens(engine)['canary'] != original['canary']
        progress.append(batch)

    changed = scan(
        engine,
        service,
        inventory,
        mode='backfill',
        on_commit=confirm_committed,
        **options,
    )
    assert changed[field]['rewritten'] == 1
    assert progress == [{'table': 'offline_tokens', 'rows': 1, 'rewritten': 1}]
    assert read_offline_tokens(engine)['other'] == original['other']
    assert scan(engine, service, inventory, mode='verify', **options) == {
        field: {'jwe:new': 1}
    }


@pytest.mark.parametrize(
    'scope',
    [
        {},
        {'offline_tokens': []},
        {'unknown_table': [{'user_id': 'canary'}]},
        {'offline_tokens': [{'not_the_key': 'canary'}]},
        {'offline_tokens': [{'user_id': 'canary'}, {'user_id': 'missing'}]},
    ],
)
def test_invalid_canary_scope_fails_before_any_write(engine, scope):
    service, original = seed_offline_tokens(engine, 'canary', 'other')
    with pytest.raises(ValueError, match='[Ss]cope'):
        scan(
            engine,
            service,
            {'offline_tokens': [Field('offline_token')]},
            mode='backfill',
            batch_size=1,
            scope=scope,
        )
    assert read_offline_tokens(engine) == original


@pytest.mark.parametrize(
    ('lock_timeout_ms', 'statement_timeout_ms', 'sqlstate'),
    [(50, 2_000, '55P03'), (2_000, 50, '57014')],
)
def test_backfill_times_out_when_a_row_is_locked(
    engine, lock_timeout_ms, statement_timeout_ms, sqlstate
):
    service, original = seed_offline_tokens(engine, 'canary')
    progress = []
    with engine.begin() as blocker:
        blocker.execute(text('SELECT user_id FROM offline_tokens FOR UPDATE'))
        with pytest.raises(DBAPIError) as blocked:
            scan(
                engine,
                service,
                {'offline_tokens': [Field('offline_token')]},
                mode='backfill',
                batch_size=1,
                lock_timeout_ms=lock_timeout_ms,
                statement_timeout_ms=statement_timeout_ms,
                on_commit=progress.append,
            )
        assert blocked.value.orig.args[0]['C'] == sqlstate
    assert progress == []
    assert read_offline_tokens(engine) == original


@pytest.mark.parametrize('scope_contents', [None, 'null'])
def test_cli_never_backfills_unscoped_without_explicit_full_run(
    engine, tmp_path, monkeypatch, scope_contents
):
    from openhands.app_server.utils.encryption_key import get_default_encryption_keys

    monkeypatch.setenv('JWT_SECRET', token_urlsafe(48))
    monkeypatch.setenv('JWT_SECRET_FALLBACKS', token_urlsafe(48))
    monkeypatch.delenv('JWT_SECRET_RECOVERY_KEYS', raising=False)
    primary, fallback = get_default_encryption_keys(tmp_path)
    original = JwtService([fallback.model_copy(update={'active': True})]).encrypt_value(
        'saved'
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO offline_tokens (user_id, offline_token) VALUES ('canary', :data)"
            ),
            {'data': original},
        )
    monkeypatch.setattr('storage.database.get_engine', lambda: engine)
    inventory = tmp_path / 'inventory.json'
    inventory.write_text(json.dumps({'offline_tokens': ['offline_token']}))
    args = [
        'jwt_data_rotation.py',
        '--mode',
        'backfill',
        '--inventory',
        str(inventory),
        '--expect-primary',
        primary.id,
        '--expect-database',
        engine.url.database,
    ]
    if scope_contents is not None:
        scope_file = tmp_path / 'scope.json'
        scope_file.write_text(scope_contents)
        args.extend(['--scope-file', str(scope_file)])
    monkeypatch.setattr('sys.argv', args)

    assert jwt_data_rotation.main() == 2
    assert read_offline_tokens(engine) == {'canary': original}


def test_canary_accepts_a_composite_uuid_primary_key(
    engine, session_maker, create_org, create_user
):
    from storage.org_member import OrgMember
    from storage.role import Role

    org = create_org()
    target = create_user(current_org_id=org.id)
    other = create_user(current_org_id=org.id)
    old = make_key('old')
    new = make_key('new')
    ciphertext = JwtService([old]).encrypt_value('saved')
    with session_maker() as session:
        role = Role(name='rotation-test-role', rank=2000)
        session.add(role)
        session.flush()
        for user in (target, other):
            session.add(
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=role.id,
                    _llm_api_key=ciphertext,
                )
            )
        session.commit()

    service = JwtService([new, old.model_copy(update={'active': False})])
    inventory = {'org_member': [Field('_llm_api_key')]}
    scope = {'org_member': [{'user_id': str(target.id), 'org_id': str(org.id)}]}
    assert scan(
        engine, service, inventory, mode='backfill', batch_size=1, scope=scope
    ) == {'org_member._llm_api_key': {'jwe:old': 1, 'rewritten': 1}}
    with engine.connect() as connection:
        stored = dict(
            connection.execute(
                text('SELECT user_id, _llm_api_key FROM org_member')
            ).all()
        )
    assert JwtService([new]).decrypt_value(stored[target.id]) == 'saved'
    assert stored[other.id] == ciphertext

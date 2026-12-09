"""Scan and backfill stored data during JWT rotation. Report counts only."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from joserfc import jwe
from sqlalchemy import Connection, Engine, MetaData, Table, func, select, text, tuple_

from openhands.app_server.services.jwt_service import _JWE_REGISTRY, JwtService
from openhands.app_server.utils.encryption_key import get_default_encryption_keys


@dataclass(frozen=True)
class Field:
    column: str
    json_key: str | None = None
    json_text: bool = False
    plaintext: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return f'{self.column}.{self.json_key}' if self.json_key else self.column


@dataclass(frozen=True)
class Decoded:
    format: str
    key_id: str
    value: Any = field(repr=False)


def decode(
    raw: str, jwt: JwtService, fernet: dict[str, Fernet], spec: Field
) -> Decoded | None:
    if raw.count('.') == 4:
        kid = jwe.extract_compact(raw.encode(), _JWE_REGISTRY).protected.get('kid')
        if not isinstance(kid, str):
            raise ValueError('JWE has no key ID')
        return Decoded('jwe', kid, jwt.decrypt_jwe_token(raw))

    candidates = [('fernet', raw.encode())]
    try:
        candidates.append(('wrapped-fernet', b64decode(raw, validate=True)))
    except (Base64Error, ValueError):
        pass
    looks_encrypted = False
    for name, value in candidates:
        try:
            is_fernet = b64decode(value, altchars=b'-_', validate=True).startswith(
                b'\x80'
            )
        except Base64Error:
            continue
        if not is_fernet:
            continue
        looks_encrypted = True
        for key_id, key in fernet.items():
            try:
                return Decoded(name, key_id, key.decrypt(value))
            except InvalidToken:
                continue

    if not looks_encrypted and any(re.fullmatch(rule, raw) for rule in spec.plaintext):
        return None
    raise ValueError('Unrecognized or unreadable stored value')


def scoped_keys(table: Table, rows: list[dict[str, str | int]]) -> set[tuple]:
    columns = tuple(table.primary_key.columns)
    names = {column.name for column in columns}
    if not isinstance(rows, list) or not rows:
        raise ValueError('Scope requires at least one row per table')
    keys = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != names:
            raise ValueError('Scope rows must contain exactly the primary key columns')
        values = []
        for column in columns:
            value = row[column.name]
            value_type = column.type.python_type
            if value_type is UUID and isinstance(value, str):
                try:
                    value = UUID(value)
                except ValueError:
                    raise ValueError('Scope contains an invalid UUID') from None
            if type(value) is not value_type:
                raise ValueError('Scope value type does not match the primary key')
            values.append(value)
        keys.add(tuple(values))
    if len(keys) != len(rows):
        raise ValueError('Scope contains duplicate rows')
    return keys


def set_timeouts(
    connection: Connection, lock_timeout_ms: int, statement_timeout_ms: int
) -> None:
    connection.execute(
        text(
            "SELECT set_config('lock_timeout', :lock, true), "
            "set_config('statement_timeout', :statement, true)"
        ),
        {'lock': f'{lock_timeout_ms}ms', 'statement': f'{statement_timeout_ms}ms'},
    )


def scan(
    engine: Engine,
    jwt: JwtService,
    inventory: dict[str, list[Field]],
    *,
    mode: str,
    batch_size: int,
    source_key_id: str | None = None,
    expected_database: str | None = None,
    scope: dict[str, list[dict[str, str | int]]] | None = None,
    lock_timeout_ms: int = 2_000,
    statement_timeout_ms: int = 30_000,
    on_commit: Callable[[dict[str, str | int]], None] | None = None,
) -> dict[str, Counter[str]]:
    if mode not in {'scan', 'verify', 'backfill'} or batch_size < 1:
        raise ValueError('Invalid scan mode or batch size')
    if min(lock_timeout_ms, statement_timeout_ms) < 1:
        raise ValueError('Timeouts must be positive')
    if scope is not None:
        if not scope or set(scope) - inventory.keys():
            raise ValueError('Scope must name tables in the inventory')
        inventory = {name: inventory[name] for name in scope}
    primary_id = jwt.default_key_id
    if source_key_id is not None and (
        mode != 'backfill'
        or source_key_id not in jwt.key_ids
        or source_key_id == primary_id
    ):
        raise ValueError('Invalid source key for selected operation')

    if mode == 'verify':
        jwt = JwtService([jwt.get_key(primary_id)])
    fernet = {
        key_id: Fernet(
            b64encode(
                sha256(jwt.get_key(key_id).key.get_secret_value().encode()).digest()
            )
        )
        for key_id in jwt.key_ids
    }
    counts: dict[str, Counter[str]] = {
        f'{table}.{spec.name}': Counter()
        for table, specs in inventory.items()
        for spec in specs
    }
    metadata = MetaData(schema='public')
    with engine.connect() as connection:
        with connection.begin():
            connection.execute(text('SET TRANSACTION READ ONLY'))
            set_timeouts(connection, lock_timeout_ms, statement_timeout_ms)
            if expected_database is not None:
                database = connection.execute(
                    text('SELECT current_database()')
                ).scalar_one()
                if database != expected_database:
                    raise ValueError('Database differs from the expected database')
            tables = {
                name: Table(name, metadata, autoload_with=connection)
                for name in inventory
            }
            for name, specs in inventory.items():
                if not tables[name].primary_key or any(
                    spec.column not in tables[name].c for spec in specs
                ):
                    raise ValueError(f'Inventory does not match schema for {name}')
            selection = {}
            if scope is not None:
                for name, rows in scope.items():
                    table = tables[name]
                    keys = scoped_keys(table, rows)
                    predicate = tuple_(*table.primary_key.columns).in_(keys)
                    found = connection.scalar(
                        select(func.count()).select_from(table).where(predicate)
                    )
                    if found != len(keys):
                        raise ValueError(
                            'Scope contains rows missing from the database'
                        )
                    selection[name] = predicate, len(keys)

        for name, specs in inventory.items():
            table = tables[name]
            pk = tuple(table.primary_key.columns)
            columns = list(
                dict.fromkeys([*pk, *(table.c[spec.column] for spec in specs)])
            )
            page = select(*columns).order_by(*pk).limit(batch_size)
            if name in selection:
                page = page.where(selection[name][0])
            cursor = None
            scanned = 0
            while True:
                batch_rewritten = 0
                with connection.begin():
                    if mode != 'backfill':
                        connection.execute(text('SET TRANSACTION READ ONLY'))
                    set_timeouts(connection, lock_timeout_ms, statement_timeout_ms)
                    query = (
                        page
                        if cursor is None
                        else page.where(tuple_(*pk) > tuple_(*cursor))
                    )
                    if mode == 'backfill':
                        query = query.with_for_update()
                    records = connection.execute(query).mappings().all()
                    if not records:
                        break
                    for record in records:
                        updates = {}
                        for spec in specs:
                            tally = counts[f'{name}.{spec.name}']
                            value = updates.get(spec.column, record[spec.column])
                            try:
                                envelope = (
                                    json.loads(value)
                                    if spec.json_text and value is not None
                                    else value
                                )
                                raw = (
                                    envelope.get(spec.json_key)
                                    if spec.json_key and envelope is not None
                                    else envelope
                                )
                                if raw is None:
                                    tally['absent'] += 1
                                    continue
                                result = decode(raw, jwt, fernet, spec)
                                if result is None:
                                    tally['known_plaintext'] += 1
                                    continue
                                tally[f'{result.format}:{result.key_id}'] += 1
                                if (
                                    mode != 'backfill'
                                    or result.key_id == primary_id
                                    or source_key_id not in (None, result.key_id)
                                ):
                                    continue
                                if result.format == 'jwe':
                                    replacement = jwt.create_jwe_token(result.value)
                                else:
                                    replaced = fernet[primary_id].encrypt(result.value)
                                    replacement = (
                                        b64encode(replaced).decode()
                                        if result.format == 'wrapped-fernet'
                                        else replaced.decode()
                                    )
                                if spec.json_key:
                                    replacement = {
                                        **envelope,
                                        spec.json_key: replacement,
                                    }
                                    if spec.json_text:
                                        replacement = json.dumps(replacement)
                                updates[spec.column] = replacement
                                tally['rewritten'] += 1
                                batch_rewritten += 1
                            except Exception:
                                tally['unreadable'] += 1
                                if mode == 'backfill':
                                    raise ValueError(
                                        f'Cannot backfill {name}.{spec.name}'
                                    ) from None
                        if updates:
                            predicate = [column == record[column.name] for column in pk]
                            connection.execute(
                                table.update().where(*predicate).values(**updates)
                            )
                    cursor = tuple(records[-1][column.name] for column in pk)
                scanned += len(records)
                if mode == 'backfill' and on_commit is not None:
                    on_commit(
                        {
                            'table': name,
                            'rows': len(records),
                            'rewritten': batch_rewritten,
                        }
                    )
            if name in selection and scanned != selection[name][1]:
                raise ValueError('Scope changed while the operation was running')
    return counts


def load_inventory(path: Path) -> dict[str, list[Field]]:
    inventory = {
        table: [
            Field(value) if isinstance(value, str) else Field(**value)
            for value in fields
        ]
        for table, fields in json.loads(path.read_bytes()).items()
    }
    if not inventory or any(not fields for fields in inventory.values()):
        raise ValueError('Empty inventory')
    return inventory


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inventory', type=Path, required=True)
    parser.add_argument('--expect-primary', required=True)
    parser.add_argument('--expect-database', required=True)
    parser.add_argument(
        '--mode', choices=('scan', 'verify', 'backfill'), default='scan'
    )
    parser.add_argument('--source-key-id')
    parser.add_argument('--batch-size', type=int, default=100)
    scope_options = parser.add_mutually_exclusive_group()
    scope_options.add_argument('--scope-file', type=Path)
    scope_options.add_argument('--all-rows', action='store_true')
    parser.add_argument('--lock-timeout-ms', type=int, default=2_000)
    parser.add_argument('--statement-timeout-ms', type=int, default=30_000)
    args = parser.parse_args()
    run_id = str(uuid4())

    def log_event(**event: str | int) -> None:
        print(json.dumps({'run_id': run_id, **event}), file=sys.stderr, flush=True)

    if args.mode == 'backfill' and args.scope_file is None and not args.all_rows:
        log_event(
            event='failed',
            error='Backfill requires --scope-file or --all-rows',
            exit_code=2,
        )
        return 2

    try:
        scope = None
        if args.scope_file is not None:
            scope = json.loads(args.scope_file.read_bytes())
            if not isinstance(scope, dict):
                raise ValueError('Scope file must be a JSON object')
        if not os.getenv('JWT_SECRET'):
            raise ValueError('JWT_SECRET is required')
        jwt = JwtService(get_default_encryption_keys(Path('/app')))
        if jwt.default_key_id != args.expect_primary:
            print('Primary key ID differs from the expected ID.', file=sys.stderr)
            return 2

        from storage.database import get_engine

        engine = get_engine()
        engine.echo = False
        engine.hide_parameters = True
        log_event(event='started', mode=args.mode)
        counts = scan(
            engine,
            jwt,
            load_inventory(args.inventory),
            mode=args.mode,
            batch_size=args.batch_size,
            source_key_id=args.source_key_id,
            expected_database=args.expect_database,
            scope=scope,
            lock_timeout_ms=args.lock_timeout_ms,
            statement_timeout_ms=args.statement_timeout_ms,
            on_commit=lambda batch: log_event(event='batch_committed', **batch),
        )
    except Exception as exc:
        log_event(event='failed', error=type(exc).__name__, exit_code=2)
        return 2
    print(json.dumps(counts, indent=2, sort_keys=True))
    exit_code = int(any(count.get('unreadable') for count in counts.values()))
    log_event(event='finished', exit_code=exit_code)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())

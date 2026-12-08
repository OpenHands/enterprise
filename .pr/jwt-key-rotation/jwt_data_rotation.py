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
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from joserfc import jwe
from sqlalchemy import Engine, MetaData, Table, select, text, tuple_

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


def scan(
    engine: Engine,
    jwt: JwtService,
    inventory: dict[str, list[Field]],
    *,
    mode: str,
    batch_size: int,
    source_key_id: str | None = None,
    expected_database: str | None = None,
) -> dict[str, Counter[str]]:
    if mode not in {'scan', 'verify', 'backfill'} or batch_size < 1:
        raise ValueError('Invalid scan mode or batch size')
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

        for name, specs in inventory.items():
            table = tables[name]
            pk = tuple(table.primary_key.columns)
            columns = list(
                dict.fromkeys([*pk, *(table.c[spec.column] for spec in specs)])
            )
            page = select(*columns).order_by(*pk).limit(batch_size)
            cursor = None
            while True:
                with connection.begin():
                    if mode != 'backfill':
                        connection.execute(text('SET TRANSACTION READ ONLY'))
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
    args = parser.parse_args()
    try:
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
        counts = scan(
            engine,
            jwt,
            load_inventory(args.inventory),
            mode=args.mode,
            batch_size=args.batch_size,
            source_key_id=args.source_key_id,
            expected_database=args.expect_database,
        )
    except Exception as exc:
        print(f'Rotation operation failed ({type(exc).__name__}).', file=sys.stderr)
        return 2
    print(json.dumps(counts, indent=2, sort_keys=True))
    return int(any(count.get('unreadable') for count in counts.values()))


if __name__ == '__main__':
    sys.exit(main())

"""Operator CLI for the customer gateway (run inside the app image with its DB/encryption config).

It calls the same service as the admin API (/api/organizations/{org_id}/llm-gateway), so
writes are checked against the gateway in the same way. Keys are read from stdin, never argv.

  python -m server.customer_gateway.cli set-org --org ORG --gateway-id ID --profile-file F [--disable]
  python -m server.customer_gateway.cli set-key --org ORG --user USER --models a,b  < key
  python -m server.customer_gateway.cli disable|enable|remove --org ORG --user USER
  python -m server.customer_gateway.cli status|validate --org ORG

The configuration JSON may name an optional "default_alias" (one of its "models" keys)
for member launches that select no model; members still need a key granting that alias.
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
from uuid import UUID

import httpx

from server.customer_gateway import admin
from server.llm_gateway.contract import GatewayConfigError
from storage.customer_gateway_store import CustomerGatewayDenied

API_NOTICE = (
    'Note: the admin API at /api/organizations/{org}/llm-gateway does the same for '
    'org admins (member keys) and instance admins (gateway configuration).'
)


def _actor() -> str:
    return 'operator-cli:' + os.environ.get(
        'CUSTOMER_GATEWAY_OPERATOR', getpass.getuser()
    )


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog='customer_gateway')
    sub = ap.add_subparsers(dest='cmd', required=True)
    o = sub.add_parser('set-org')
    o.add_argument('--org', type=UUID, required=True)
    o.add_argument('--gateway-id', required=True)
    o.add_argument('--profile-file', required=True)
    o.add_argument('--disable', action='store_true')
    k = sub.add_parser('set-key')
    k.add_argument('--org', type=UUID, required=True)
    k.add_argument('--user', type=UUID, required=True)
    k.add_argument('--models', required=True)
    for name in ('disable', 'enable', 'remove'):
        d = sub.add_parser(name)
        d.add_argument('--org', type=UUID, required=True)
        d.add_argument('--user', type=UUID, required=True)
    for name in ('status', 'validate'):
        st = sub.add_parser(name)
        st.add_argument('--org', type=UUID, required=True)
    return ap


async def _run(a: argparse.Namespace, transport: httpx.AsyncBaseTransport | None):
    if a.cmd == 'set-org':
        with open(a.profile_file) as f:
            raw = json.load(f)
        configuration = await admin.set_configuration(
            a.org,
            kind='openai_compatible',
            gateway_id=a.gateway_id,
            config=raw,
            enabled=not a.disable,
            actor=_actor(),
            transport=transport,
        )
        return {'org': str(a.org), 'enabled': configuration.enabled}
    if a.cmd == 'set-key':
        models = [m.strip() for m in a.models.split(',')]
        if any(not m for m in models):
            raise SystemExit(
                f'--models {a.models!r} has an empty entry; '
                'use a comma-separated list of non-empty catalog aliases'
            )
        key = sys.stdin.readline().strip()
        version = await admin.set_credential(
            a.org, a.user, key, models, _actor(), transport=transport
        )
        return {'user': str(a.user), 'credential_version': version}
    if a.cmd in ('disable', 'enable'):
        version = await admin.set_credential_enabled(
            a.org, a.user, a.cmd == 'enable', _actor()
        )
        return {'user': str(a.user), 'policy_version': version}
    if a.cmd == 'remove':
        await admin.remove_credential(a.org, a.user, _actor())
        return {'user': str(a.user), 'removed': True}
    if a.cmd == 'validate':
        return [
            {
                'user': str(c.user_id),
                'fingerprint': c.fingerprint,
                'enabled': c.enabled,
                **c.result.model_dump(),
            }
            for c in await admin.check_credentials(a.org, transport=transport)
        ]
    return await admin.list_credentials(a.org)


async def main(
    argv: list[str], *, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    a = _parser().parse_args(argv)
    print(API_NOTICE.format(org=a.org), file=sys.stderr)
    try:
        out = await _run(a, transport)
    except admin.GatewayCheckFailed as exc:
        raise SystemExit(f'gateway check failed: {exc.result.detail}') from None
    except admin.GatewayNotConfigured as exc:
        raise SystemExit(str(exc)) from None
    except GatewayConfigError as exc:
        raise SystemExit(str(exc)) from None
    except CustomerGatewayDenied as exc:
        raise SystemExit(f'refused: {exc.reason}') from None
    print(json.dumps(out, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main(sys.argv[1:])))

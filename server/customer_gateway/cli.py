"""Operator CLI for the LLM gateway (run inside the app image with its DB/encryption config).

The admin API at /api/organizations/{org_id}/llm-gateway (on with
CUSTOMER_GATEWAY_ENABLED, described in
https://docs.openhands.dev/enterprise/integrations/customer-llm-gateway) is the supported path. This CLI calls the same service
(server.llm_gateway.admin_service) and is kept for operators. Keys are read from
stdin, never argv.

  python -m server.customer_gateway.cli set-org --org ORG --profile-file F [--disable] [--remove-member-keys]
  python -m server.customer_gateway.cli set-key --org ORG --user USER --models a,b  < key
  python -m server.customer_gateway.cli disable|enable|remove --org ORG --user USER
  python -m server.customer_gateway.cli status --org ORG

--profile-file holds the gateway configuration JSON (the flag keeps its documented
name). It may name an optional "default_alias" (one of its "models" keys) for
member launches that select no model; members still need a key granting that alias.
A new gateway gets a generated gateway_id; an existing one keeps its id, because
changing it ends running conversations. --gateway-id is still accepted for one
release and ignored, so documented commands keep working. Changing the gateway's
scheme, host or port removes every member's key and needs --remove-member-keys.
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
from uuid import UUID

from server.llm_gateway import admin_service
from server.llm_gateway.admin_service import GatewayAdminError

NOTICE = (
    'Notice: with CUSTOMER_GATEWAY_ENABLED on, the LLM gateway admin API, '
    '/api/organizations/{org_id}/llm-gateway, is the supported way to manage the '
    'gateway. This CLI calls the same service.'
)
GATEWAY_ID_IGNORED = (
    'Notice: --gateway-id is ignored and will be removed. A new gateway gets a '
    'generated id; an existing one keeps its id.'
)


def _actor() -> str:
    return 'operator-cli:' + os.environ.get(
        'CUSTOMER_GATEWAY_OPERATOR', getpass.getuser()
    )


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog='customer_gateway', epilog=NOTICE)
    sub = ap.add_subparsers(dest='cmd', required=True)
    o = sub.add_parser('set-org')
    o.add_argument('--org', type=UUID, required=True)
    o.add_argument('--profile-file', required=True)
    o.add_argument('--disable', action='store_true')
    o.add_argument('--remove-member-keys', action='store_true')
    # Deprecated: ignored, kept so commands in the published docs still run.
    o.add_argument('--gateway-id', help=argparse.SUPPRESS)
    k = sub.add_parser('set-key')
    k.add_argument('--org', type=UUID, required=True)
    k.add_argument('--user', type=UUID, required=True)
    k.add_argument('--models', required=True)
    for name in ('disable', 'enable', 'remove'):
        d = sub.add_parser(name)
        d.add_argument('--org', type=UUID, required=True)
        d.add_argument('--user', type=UUID, required=True)
    st = sub.add_parser('status')
    st.add_argument('--org', type=UUID, required=True)
    a = ap.parse_args(argv)
    print(NOTICE, file=sys.stderr)
    try:
        if a.cmd == 'set-org':
            if a.gateway_id is not None:
                print(GATEWAY_ID_IGNORED, file=sys.stderr)
            with open(a.profile_file) as f:
                raw = json.load(f)
            saved = await admin_service.set_org_gateway(
                a.org,
                raw,
                enabled=not a.disable,
                actor=_actor(),
                check_with_gateway=False,
                remove_member_keys=a.remove_member_keys,
            )
            print(
                json.dumps(
                    {
                        'org': str(a.org),
                        'gateway_id': saved.gateway_id,
                        'enabled': not a.disable,
                        'member_keys_removed': saved.member_keys_removed,
                    }
                )
            )
        elif a.cmd == 'set-key':
            key = sys.stdin.readline().strip()
            v = await admin_service.set_member_key(
                a.org,
                a.user,
                key,
                a.models.split(','),
                actor=_actor(),
                check_with_gateway=False,
            )
            print(json.dumps({'user': str(a.user), 'credential_version': v}))
        elif a.cmd in ('disable', 'enable'):
            v = await admin_service.set_member_enabled(
                a.org, a.user, a.cmd == 'enable', actor=_actor()
            )
            print(json.dumps({'user': str(a.user), 'policy_version': v}))
        elif a.cmd == 'remove':
            await admin_service.remove_member_key(a.org, a.user, actor=_actor())
            print(json.dumps({'user': str(a.user), 'removed': True}))
        else:
            status = await admin_service.member_status(a.org)
            print(json.dumps(status, default=str))
    except GatewayAdminError as exc:
        raise SystemExit(str(exc)) from None
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main(sys.argv[1:])))

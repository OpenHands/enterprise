"""The demo's stand-in for the app: what a person does before a security test.

    python /demo/seed.py start   adds the local test domain, confirms
                                 authorization, has the real run guard approve
                                 a test and starts it. Prints the run's id and
                                 the gateway address with the test's credential.
    python /demo/seed.py stop <run id>   stops the test, as Stop test does.

It runs inside the gateway's container, where the app's code and the database
are. Everything it stores is made up.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
from datetime import datetime, timezone
from uuid import UUID, uuid4

from server.constants import ORG_SETTINGS_VERSION
from server.cyber.launch import _proxy_url, gateway_token_digest
from server.cyber.safety.authorization import AUTHORIZATION_TEXT_VERSION
from server.cyber.safety.run_guard import approve_run
from server.cyber.safety.verification import DnsTxtResolver, new_token
from server.cyber.settings import cyber_settings
from storage.cyber import RUN_STOPPED
from storage.cyber_store import CyberStore
from storage.database import a_session_maker
from storage.org import Org

HOSTNAME = 'shop.test'


async def start() -> None:
    store = CyberStore()
    org_id, user_id = uuid4(), uuid4()
    async with a_session_maker() as session:
        session.add(
            Org(
                id=org_id,
                name=f'demo-{org_id.hex[:8]}',
                org_version=ORG_SETTINGS_VERSION,
            )
        )
        await session.commit()

    domain = await store.add_domain(org_id, user_id, HOSTNAME, new_token())
    await store.add_authorization(domain, user_id, AUTHORIZATION_TEXT_VERSION)
    # The same decision the app makes before a test. It raises when the
    # domain is not verified (here: when shop.test is not a local address).
    approval = await approve_run(
        store, DnsTxtResolver(), org_id=org_id, user_id=user_id, domain_id=domain.id
    )

    token = secrets.token_urlsafe(32)
    run = await store.create_run(
        domain=approval.domain,
        user_id=user_id,
        conversation_id=uuid4(),
        authorization_id=approval.authorization.id,
        gateway_token_digest=gateway_token_digest(token),
    )
    await store.mark_run_running(run.id, 'demo-sandbox', datetime.now(timezone.utc))
    print(
        json.dumps(
            {
                'run_id': str(run.id),
                'local_test': run.local_test,
                'proxy_url': _proxy_url(cyber_settings().gateway_proxy_url, run, token),
            }
        )
    )


async def stop(run_id: UUID) -> None:
    ended = await CyberStore().end_run(
        run_id, RUN_STOPPED, at=datetime.now(timezone.utc), stop_reason='user'
    )
    print(json.dumps({'stopped': ended}))


if __name__ == '__main__':
    if sys.argv[1:2] == ['start']:
        asyncio.run(start())
    elif sys.argv[1:2] == ['stop'] and len(sys.argv) == 3:
        asyncio.run(stop(UUID(sys.argv[2])))
    else:
        sys.exit(__doc__)

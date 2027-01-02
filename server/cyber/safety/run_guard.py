"""The one decision: may this person start a security test of this hostname, now?

Everything is checked here, on the server, immediately before a test starts:

- the hostname was added by the person's organization;
- control of it is proven by a DNS lookup made now, not by a stored status;
- the person confirmed, in the current wording, that they may test it.

Any check that cannot be completed refuses. The scope gateway enforces the
same hostname on every request of the test (``server.cyber.gateway``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from server.constants import WEB_HOST
from server.cyber.safety.authorization import AUTHORIZATION_TEXT_VERSION
from server.cyber.safety.local_override import (
    LocalOverrideRefused,
    local_test_hostnames,
    resolves_only_to_local_addresses,
)
from server.cyber.safety.verification import CheckOutcome, TxtResolver, check_record
from storage.cyber import CyberAuthorization, CyberDomain
from storage.cyber_store import CyberNotFoundError, CyberStore

# Why a test was refused, for the client to explain and for the record.
REASON_UNKNOWN_DOMAIN = 'unknown_domain'
REASON_NOT_VERIFIED = 'not_verified'
REASON_VERIFICATION_UNAVAILABLE = 'verification_unavailable'
REASON_NOT_AUTHORIZED = 'not_authorized'


class RunRefused(Exception):
    def __init__(self, reason: str, hostname: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.hostname = hostname


@dataclass(frozen=True)
class RunApproval:
    domain: CyberDomain
    authorization: CyberAuthorization


async def verify_domain_now(
    store: CyberStore, domain: CyberDomain, resolver: TxtResolver
) -> tuple[CyberDomain, CheckOutcome]:
    """Look the domain's proof up now and store the result."""
    try:
        local_names = local_test_hostnames(os.environ, web_host=WEB_HOST)
    except LocalOverrideRefused:
        local_names = frozenset()
    is_local_test = domain.hostname in local_names
    if is_local_test:
        only_local = await resolves_only_to_local_addresses(domain.hostname)
        outcome = CheckOutcome.FOUND if only_local else CheckOutcome.NOT_FOUND
    else:
        outcome = await check_record(domain.hostname, domain.token, resolver)
    updated = await store.record_check(
        domain.org_id,
        domain.id,
        outcome,
        at=datetime.now(timezone.utc),
        local_test=is_local_test,
    )
    return updated, outcome


async def approve_run(
    store: CyberStore,
    resolver: TxtResolver,
    *,
    org_id: UUID,
    user_id: UUID,
    domain_id: UUID,
) -> RunApproval:
    """Approve a security test, or raise ``RunRefused``."""
    try:
        domain = await store.get_domain(org_id, domain_id)
    except CyberNotFoundError as error:
        raise RunRefused(REASON_UNKNOWN_DOMAIN) from error

    domain, outcome = await verify_domain_now(store, domain, resolver)
    if outcome is CheckOutcome.ERROR:
        raise RunRefused(REASON_VERIFICATION_UNAVAILABLE, domain.hostname)
    if outcome is not CheckOutcome.FOUND:
        raise RunRefused(REASON_NOT_VERIFIED, domain.hostname)

    authorization = await store.latest_authorization(
        org_id, user_id, domain.hostname, AUTHORIZATION_TEXT_VERSION
    )
    if authorization is None:
        raise RunRefused(REASON_NOT_AUTHORIZED, domain.hostname)
    return RunApproval(domain=domain, authorization=authorization)

"""The scope gateway as a mitmproxy addon: every rule of ``policy``, applied.

mitmproxy handles the connections, TLS and HTTP. This addon looks at each
tunnel and each request and refuses whatever the rules do not allow. It also
chooses the address the site is reached at, so a name cannot be pointed
somewhere else between the check and the connection.

Nothing of a request or an answer is logged: only that something was
refused, for which test, and why.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from mitmproxy import http

from server.cyber.gateway.policy import (
    GATEWAY_HOST,
    MAX_RESPONSE_BYTES,
    MAX_RUN_BYTES,
    RateLimit,
    Refusal,
    Scope,
    decide_addresses,
    decide_request,
    decide_tunnel,
    parse_credential,
)
from server.cyber.gateway.tls_facts import read_tls_facts
from server.cyber.launch import gateway_token_digest
from server.cyber.records import record_cyber_event
from server.cyber.safety.run_guard import verify_domain_now
from server.cyber.safety.verification import CheckOutcome, DnsTxtResolver, TxtResolver
from server.services.audit_service import CYBER_RUN_ENDED, TARGET_CYBER_RUN
from storage.cyber import ACTIVE_RUN_STATUSES, RUN_STOPPED, CyberRun
from storage.cyber_store import CyberStore

logger = logging.getLogger(__name__)

REFUSAL_HEADER = 'X-Scope-Gateway-Refusal'

# How stale the gateway's view of "this test is still running" may be.
_STATUS_SECONDS = 1.0
# How long a sandbox's pod is trusted to be the same pod.
_POD_SECONDS = 15.0
# How often a running test's domain is verified again.
_REVERIFY_SECONDS = 600.0
# A security test does not run longer than this.
MAX_RUN_SECONDS = 2 * 60 * 60
_FLUSH_SECONDS = 10.0
_TLS_FACTS_SECONDS = 30.0

Resolve = Callable[[str], Awaitable[list[str]]]
PodIp = Callable[[str], Awaitable[str]]


async def _system_resolve(hostname: str) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return sorted({str(sockaddr[0]) for *_, sockaddr in found})


async def _runtime_pod_ip(sandbox_id: str) -> str:
    """The address of the sandbox's one running pod, from the Runtime API."""
    from server.gitlab_relay.runtime_identity import lookup_pod_identity

    return (await lookup_pod_identity(sandbox_id)).pod_ip


@dataclass
class _Test:
    """What the gateway remembers about one security test."""

    scope: Scope
    run: CyberRun
    token_digest: str
    rate: RateLimit = field(default_factory=RateLimit)
    status_at: float = 0.0
    pod_at: float = 0.0
    pod_ip: str | None = None
    verified_at: float = 0.0
    tls_facts_at: float = 0.0
    ended: bool = False
    allowed: int = 0
    refused: int = 0
    # How much the test has read from the site so far.
    read_bytes: int = 0
    flows: set[http.HTTPFlow] = field(default_factory=set)


class ScopeGateway:
    def __init__(
        self,
        store: CyberStore | None = None,
        *,
        resolve: Resolve = _system_resolve,
        pod_ip: PodIp = _runtime_pod_ip,
        txt_resolver: TxtResolver | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store or CyberStore()
        self._resolve = resolve
        self._pod_ip = pod_ip
        self._txt_resolver = txt_resolver or DnsTxtResolver()
        self._clock = clock
        self._tests: dict[UUID, _Test] = {}
        # The test each client connection was recognized as.
        self._clients: dict[str, _Test] = {}
        self._watcher: asyncio.Task | None = None

    # --- mitmproxy hooks ---

    def running(self) -> None:
        self._watcher = asyncio.get_running_loop().create_task(self._watch())

    def done(self) -> None:
        if self._watcher:
            self._watcher.cancel()

    def client_disconnected(self, client: Any) -> None:
        self._clients.pop(client.id, None)

    async def http_connect(self, flow: http.HTTPFlow) -> None:
        """An HTTPS tunnel is asked for."""
        test, refusal = await self._recognize(flow)
        if test and not refusal:
            refusal = decide_tunnel(test.scope, flow.request.host, flow.request.port)
        if refusal:
            self._refuse(flow, refusal, test)

    async def requestheaders(self, flow: http.HTTPFlow) -> None:
        """A request arrived, in a tunnel or as a plain proxy request."""
        test = self._clients.get(flow.client_conn.id)
        refusal: Refusal | None = None
        if test is None or flow.request.headers.get('Proxy-Authorization'):
            test, refusal = await self._recognize(flow)
        flow.request.headers.pop('Proxy-Authorization', None)
        if test and not refusal:
            refusal = await self._still_running(test)
        if test and not refusal and test.read_bytes >= MAX_RUN_BYTES:
            refusal = Refusal.DATA
        if test and not refusal and not test.rate.allow(self._clock()):
            refusal = Refusal.RATE
        if refusal or test is None:
            self._refuse(flow, refusal or Refusal.CREDENTIAL, test)
            return

        request = flow.request
        if request.host == GATEWAY_HOST:
            await self._answer(flow, test)
            return
        refusal = decide_request(
            test.scope,
            scheme=request.scheme,
            host=request.host,
            port=request.port,
            method=request.method,
            host_header=request.host_header,
            is_upgrade='upgrade' in request.headers.get('Connection', '').lower()
            or 'Upgrade' in request.headers,
        )
        if refusal:
            self._refuse(flow, refusal, test)
            return
        test.allowed += 1
        test.flows.add(flow)

    async def server_connect(self, data: Any) -> None:
        """mitmproxy is about to connect to the site: check and pin the address."""
        test = self._clients.get(data.client.id)
        host, port = data.server.address[0], data.server.address[1]
        if (
            test is None
            or test.ended
            or host.lower().rstrip('.') != test.scope.hostname
        ):
            data.server.error = Refusal.HOST.value
            return
        try:
            addresses = await self._resolve(host)
        except OSError:
            addresses = []
        if decide_addresses(test.scope, addresses):
            data.server.error = Refusal.ADDRESS.value
            return
        if getattr(data.server, 'sni', None) in (None, True):
            data.server.sni = host
        data.server.address = (addresses[0], port)

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        """Pass the site's answer through, up to the size a page can have."""
        test = self._clients.get(flow.client_conn.id)
        if test is None or flow not in test.flows or flow.response is None:
            return
        passed = 0

        def capped(chunk: bytes) -> bytes:
            nonlocal passed
            room = max(0, MAX_RESPONSE_BYTES - passed)
            passed += len(chunk)
            test.read_bytes += min(len(chunk), room)
            return chunk[:room]

        flow.response.stream = capped

    def response(self, flow: http.HTTPFlow) -> None:
        self._forget(flow)

    def error(self, flow: http.HTTPFlow) -> None:
        self._forget(flow)

    # --- recognizing a test ---

    async def _recognize(
        self, flow: http.HTTPFlow
    ) -> tuple[_Test | None, Refusal | None]:
        """Which test a connection belongs to. Anything unclear refuses."""
        credential = parse_credential(flow.request.headers.get('Proxy-Authorization'))
        if credential is None:
            return None, Refusal.CREDENTIAL
        run_id, token = credential
        digest = gateway_token_digest(token)
        try:
            test = self._tests.get(run_id)
            if test is None or test.token_digest != digest:
                run = await self._store.get_run_by_gateway_token(digest)
                if run is None or run.id != run_id:
                    return None, Refusal.CREDENTIAL
                test = _Test(Scope(run.id, run.hostname, run.local_test), run, digest)
                self._tests[run_id] = test
            refusal = await self._still_running(test) or await self._same_pod(
                test, flow
            )
        except Exception as error:
            logger.warning(
                'cyber_gateway:lookup_failed', extra={'error': type(error).__name__}
            )
            return None, Refusal.CREDENTIAL
        if refusal:
            return test, refusal
        self._clients[flow.client_conn.id] = test
        return test, None

    async def _still_running(self, test: _Test) -> Refusal | None:
        now = self._clock()
        if not test.ended and now - test.status_at > _STATUS_SECONDS:
            test.ended = bool(await self._store.ended_run_ids([test.scope.run_id]))
            test.status_at = now
        return Refusal.ENDED if test.ended else None

    async def _same_pod(self, test: _Test, flow: http.HTTPFlow) -> Refusal | None:
        """The connection must come from the pod of the test's own sandbox.

        A local test has no pod to ask about; its target can only be on this
        machine's own networks.
        """
        if test.scope.local_test:
            return None
        peer = flow.client_conn.peername[0] if flow.client_conn.peername else None
        now = self._clock()
        if test.pod_ip is None or now - test.pod_at > _POD_SECONDS:
            if not test.run.sandbox_id:
                # The row read at first sight may predate the sandbox.
                test.run = await self._store.get_run(test.run.org_id, test.run.id)
            if not test.run.sandbox_id:
                return Refusal.SANDBOX
            test.pod_ip = await self._pod_ip(test.run.sandbox_id)
            test.pod_at = now
        return None if peer and peer == test.pod_ip else Refusal.SANDBOX

    # --- answering ---

    def _refuse(
        self, flow: http.HTTPFlow, refusal: Refusal, test: _Test | None
    ) -> None:
        if test:
            test.refused += 1
        logger.info(
            'cyber_gateway:refused',
            extra={
                'run_id': str(test.scope.run_id) if test else None,
                'reason': refusal.value,
            },
        )
        rate_limited = refusal is Refusal.RATE
        flow.response = http.Response.make(
            429 if rate_limited else 403,
            f'{refusal.value}\n',
            {
                'Content-Type': 'text/plain',
                REFUSAL_HEADER: refusal.value,
                **({'Retry-After': '1'} if rate_limited else {}),
            },
        )

    async def _answer(self, flow: http.HTTPFlow, test: _Test) -> None:
        """The gateway's own answers about the test."""
        path = flow.request.path.split('?', 1)[0]
        if flow.request.method != 'GET' or path not in ('/scope', '/tls'):
            self._refuse(flow, Refusal.HOST, test)
            return
        body: dict[str, Any]
        if path == '/scope':
            body = {
                'hostname': test.scope.hostname,
                'methods': ['GET', 'HEAD', 'OPTIONS'],
                'requests_per_second': test.rate.rate,
            }
        else:
            now = self._clock()
            if now - test.tls_facts_at < _TLS_FACTS_SECONDS and test.tls_facts_at:
                self._refuse(flow, Refusal.RATE, test)
                return
            test.tls_facts_at = now
            try:
                addresses = await self._resolve(test.scope.hostname)
            except OSError:
                addresses = []
            if decide_addresses(test.scope, addresses):
                self._refuse(flow, Refusal.ADDRESS, test)
                return
            body = await read_tls_facts(addresses[0], test.scope.hostname)
        flow.response = http.Response.make(
            200, json.dumps(body), {'Content-Type': 'application/json'}
        )

    def _forget(self, flow: http.HTTPFlow) -> None:
        test = self._clients.get(flow.client_conn.id)
        if test:
            test.flows.discard(flow)

    # --- watching running tests ---

    async def _watch(self) -> None:
        """Cut off tests that ended, and keep the record of the others."""
        flushed = self._clock()
        while True:
            await asyncio.sleep(_STATUS_SECONDS)
            try:
                await self._cut_off_ended_tests()
                if self._clock() - flushed >= _FLUSH_SECONDS:
                    flushed = self._clock()
                    await self._flush_and_reverify()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning(
                    'cyber_gateway:watch_failed', extra={'error': type(error).__name__}
                )

    async def _cut_off_ended_tests(self) -> None:
        running = [test for test in self._tests.values() if not test.ended]
        ended = await self._store.ended_run_ids([test.scope.run_id for test in running])
        now = self._clock()
        for test in running:
            test.status_at = now
            if test.scope.run_id in ended:
                self._cut_off(test)

    def _cut_off(self, test: _Test) -> None:
        """Close everything a test still has open. New requests are refused."""
        test.ended = True
        for flow in list(test.flows):
            if flow.killable:
                flow.kill()
        test.flows.clear()

    async def _flush_and_reverify(self) -> None:
        now = self._clock()
        for run_id, test in list(self._tests.items()):
            if test.allowed or test.refused:
                await self._store.add_run_requests(run_id, test.allowed, test.refused)
                test.allowed = test.refused = 0
            if test.ended:
                if not test.flows:
                    del self._tests[run_id]
                continue
            reason = await self._reason_to_stop(test, now)
            if reason and await self._store.end_run(
                run_id, RUN_STOPPED, at=datetime.now(timezone.utc), stop_reason=reason
            ):
                self._cut_off(test)
                await record_cyber_event(
                    org_id=test.run.org_id,
                    user_id=None,
                    action=CYBER_RUN_ENDED,
                    target_type=TARGET_CYBER_RUN,
                    target_id=str(run_id),
                    target_name=test.scope.hostname,
                )

    async def _reason_to_stop(self, test: _Test, now: float) -> str | None:
        """A running test stops when it is too old or its domain's proof is gone."""
        started = test.run.started_at or test.run.created_at
        if (datetime.now(timezone.utc) - started).total_seconds() > MAX_RUN_SECONDS:
            return 'time_limit'
        if test.verified_at == 0.0:
            test.verified_at = now
        if test.run.domain_id is None or now - test.verified_at < _REVERIFY_SECONDS:
            return None
        test.verified_at = now
        domain = await self._store.get_domain(test.run.org_id, test.run.domain_id)
        _, outcome = await verify_domain_now(self._store, domain, self._txt_resolver)
        return 'verification_lapsed' if outcome is CheckOutcome.NOT_FOUND else None


__all__ = ['ACTIVE_RUN_STATUSES', 'MAX_RUN_SECONDS', 'REFUSAL_HEADER', 'ScopeGateway']

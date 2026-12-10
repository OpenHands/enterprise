"""Fixed-destination inference relay (Starlette routes, HTTPX upstream).

Only POST /v1/chat/completions and GET /v1/models. Upstream URL, model and
credential headers come from the org's gateway driver (``resolve_call_target``)
and the member mapping; no client header is forwarded. No redirects, no
retries, streaming passthrough.
Relay-side denials that confirm a sandbox/member is actually inactive are 4xx
(never 5xx) so the SDK does not retry them. The one exception is a transient
failure to confirm the sandbox's live status (e.g. a runtime-API error): that
is reported as a retryable 503, not folded into the non-retryable 403, since
it says nothing about whether the sandbox is actually inactive.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable
from uuid import UUID

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from server.customer_gateway.service import (
    CustomerGatewaySandboxLookupUnavailable,
    catalog,
)
from server.customer_gateway.tokens import (
    InferencePrincipal,
    InvalidInferenceToken,
    MissingInferenceToken,
)
from server.llm_gateway.contract import (
    CallContext,
    GatewayClient,
    ResolvedCallTarget,
    SupportsCatalogue,
)
from storage.customer_gateway_store import CustomerGatewayDenied as Denied
from storage.customer_gateway_store import MemberResolution

logger = logging.getLogger('customer_gateway.relay')
CLOSE_TIMEOUT_S = 5
ERROR_BODY_LIMIT = 64 * 1024

ALLOWED_BODY_KEYS = frozenset(
    {
        'model',
        'messages',
        'stream',
        'stream_options',
        'temperature',
        'top_p',
        'max_tokens',
        'max_completion_tokens',
        'stop',
        'tools',
        'tool_choice',
        'prompt_cache_key',
        'parallel_tool_calls',
        'response_format',
        'seed',
        'presence_penalty',
        'frequency_penalty',
        'reasoning_effort',
        'logprobs',
        'top_logprobs',
        'n',
    }
)
PASSBACK_HEADERS = ('content-type', 'content-encoding', 'retry-after')


Authorization = tuple[InferencePrincipal, GatewayClient, MemberResolution]
Authorizer = Callable[[Request], Awaitable[Authorization]]


@dataclass
class RelayConfig:
    max_body_bytes: int = 4 * 1024 * 1024
    connect_timeout: float = 10.0
    read_timeout: float = 600.0
    max_inflight: int = 64  # per-process cap on concurrent upstream requests
    max_inflight_per_user: int = (
        8  # per-process, per member: one member cannot hold all
    )


# Absolute deadline for a request to wait for capacity (woken by release()'s
# event, not polled) before being denied with 429. Not a queue: at most
# `max_inflight` requests wait at once (see `_waiting`), with no upstream
# call while waiting.
CAPACITY_WAIT_S = 2.0

# Bound on reauthorizing once a slot is acquired after a wait (see
# `chat_completions`): independent of CAPACITY_WAIT_S, so a request can't
# hold its newly-acquired slot through another long runtime-API call.
CAPACITY_REAUTH_TIMEOUT_S = 0.25

MISSING_TOKEN_MESSAGE = (
    'Customer gateway: no OpenHands inference token. LLMs must come from the '
    'conversation start request; standalone SDK use (e.g. CloudWorkspace.get_llm) '
    'is unsupported for this organization.'
)

AUTHORIZATION_TIMEOUT_MESSAGE = (
    'OpenHands timed out while authorizing the LLM gateway request. The '
    'request was not sent to your LLM provider.'
)

SANDBOX_STATUS_UNKNOWN_MESSAGE = (
    'OpenHands could not confirm the sandbox status while authorizing the '
    'LLM gateway request. The request was not sent to your LLM provider.'
)


def _deny(
    status: int,
    code: str,
    headers: dict[str, str] | None = None,
    message: str | None = None,
) -> JSONResponse:
    error: dict[str, str] = {'type': 'relay_denied', 'code': code}
    if message is not None:
        error['message'] = message
    return JSONResponse({'error': error}, status_code=status, headers=headers)


def _sandbox_status_unknown() -> JSONResponse:
    return _deny(
        503,
        'sandbox_status_unknown',
        {'retry-after': '1'},
        SANDBOX_STATUS_UNKNOWN_MESSAGE,
    )


class InferenceRelay:
    def __init__(
        self,
        config: RelayConfig,
        authorize: Authorizer,
        client: httpx.AsyncClient | None = None,
    ):
        self.config = config
        self._authorize = authorize
        self.client = client or httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(config.read_timeout, connect=config.connect_timeout),
            transport=httpx.AsyncHTTPTransport(retries=0),
            trust_env=False,
        )
        self._inflight = 0
        self._user_inflight: dict[str, int] = {}
        self._waiting = 0
        # Wakes waiters in chat_completions when a slot may be free; replaced
        # (not reused) on each release(), since anyio.Event is one-shot.
        self._capacity_event = anyio.Event()

    def _acquire(self, user_id: str) -> Callable[[], None] | None:
        held = self._user_inflight.get(user_id, 0)
        if (
            self._inflight >= self.config.max_inflight
            or held >= self.config.max_inflight_per_user
        ):
            return None
        self._inflight += 1
        self._user_inflight[user_id] = held + 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            self._inflight -= 1
            left = self._user_inflight[user_id] - 1
            if left:
                self._user_inflight[user_id] = left
            else:
                del self._user_inflight[user_id]
            event, self._capacity_event = self._capacity_event, anyio.Event()
            event.set()

        return release

    async def _validate_and_build_upstream(
        self,
        rid: str,
        principal: InferencePrincipal,
        gateway: GatewayClient,
        res: MemberResolution,
        alias: str,
        body: dict[str, Any],
    ) -> Response | tuple[httpx.Request, ResolvedCallTarget]:
        """Re-run on fresh (gateway, res) after a capacity wait, so a stale
        catalog/policy/key resolved before the wait never reaches upstream."""
        try:
            target = await gateway.resolve_call_target(
                member_id=UUID(principal.user_id),
                org_id=UUID(principal.org_id),
                model=alias,
                ctx=CallContext(request_id=rid, credential=res),
            )
        except Denied as d:
            return _deny(403, d.reason)
        if body.get('stream') and 'stream' not in target.capabilities:
            return _deny(400, 'capability_stream_unsupported')
        if (
            'tools' in body or 'tool_choice' in body
        ) and 'tools' not in target.capabilities:
            return _deny(400, 'capability_tools_unsupported')
        upstream_body = {**body, 'model': target.upstream_model}
        return self.client.build_request(
            'POST',
            target.url,
            content=json.dumps(upstream_body).encode(),
            headers={
                **target.headers,
                'Content-Type': 'application/json',
                'Accept': 'text/event-stream'
                if body.get('stream')
                else 'application/json',
                'Accept-Encoding': 'identity',
                'X-OpenHands-Request-Id': rid,
            },
        ), target

    async def _authorize_or_deny(
        self, request: Request, rid: str, *, timeout: float | None = None
    ) -> Authorization | Response:
        """Shared by the initial authorization and the post-wait reauthorization:
        the same typed-error -> response mapping either way. With ``timeout`` set,
        bounds the lookup so a request waiting for capacity cannot hold a slot
        through another long runtime-API call."""
        try:
            with anyio.move_on_after(timeout):
                return await self._authorize(request)
        except MissingInferenceToken:
            # Typed, not a check on the exact message raised in
            # service.authorize_inference: a standalone SDK client gets this
            # explicit error instead of the generic invalid_token below.
            return JSONResponse(
                {
                    'error': {
                        'type': 'relay_denied',
                        'code': 'missing_inference_token',
                        'message': MISSING_TOKEN_MESSAGE,
                    }
                },
                status_code=401,
            )
        except InvalidInferenceToken:
            logger.info('relay_deny', extra={'rid': rid, 'reason': 'invalid_token'})
            return _deny(401, 'invalid_token')
        except Denied as d:
            logger.info('relay_deny', extra={'rid': rid, 'reason': d.reason})
            return _deny(403, d.reason)
        except CustomerGatewaySandboxLookupUnavailable:
            # Retryable: the sandbox's live status is unknown right now (e.g. a
            # transient runtime-API error), not confirmed inactive.
            logger.info(
                'relay_deny', extra={'rid': rid, 'reason': 'sandbox_status_unknown'}
            )
            return _sandbox_status_unknown()

        # The with-block above exited without returning: the relay's own
        # deadline expired (move_on_after cancels silently, it doesn't raise).
        logger.info(
            'relay_deny',
            extra={'rid': rid, 'reason': 'llm_gateway_authorization_timeout'},
        )
        return _deny(
            503,
            'llm_gateway_authorization_timeout',
            {'retry-after': '1'},
            AUTHORIZATION_TIMEOUT_MESSAGE,
        )

    def routes(self) -> list[Route]:
        return [
            Route('/v1/chat/completions', self.chat_completions, methods=['POST']),
            Route('/v1/models', self.models, methods=['GET']),
        ]

    async def models(self, request: Request) -> Response:
        try:
            _, gateway, res = await self._authorize(request)
        except MissingInferenceToken:
            return JSONResponse(
                {
                    'error': {
                        'type': 'relay_denied',
                        'code': 'missing_inference_token',
                        'message': MISSING_TOKEN_MESSAGE,
                    }
                },
                status_code=401,
            )
        except InvalidInferenceToken:
            return _deny(401, 'invalid_token')
        except Denied as d:
            return _deny(403, d.reason)
        except CustomerGatewaySandboxLookupUnavailable:
            # Retryable: the sandbox's live status is unknown right now (e.g. a
            # transient runtime-API error), not confirmed inactive.
            return _sandbox_status_unknown()
        if isinstance(gateway, SupportsCatalogue):
            ctx = CallContext(request_id=uuid.uuid4().hex, credential=res)
            try:
                ids = sorted(m.id for m in await gateway.list_catalogue(ctx))
            except Denied as d:
                return _deny(403, d.reason)
        else:
            ids = sorted(m for m in catalog(gateway).models if m in res.allowed_models)
        return JSONResponse(
            {'object': 'list', 'data': [{'id': m, 'object': 'model'} for m in ids]}
        )

    async def chat_completions(self, request: Request) -> Response:
        rid = uuid.uuid4().hex
        auth_result = await self._authorize_or_deny(request, rid)
        if isinstance(auth_result, Response):
            return auth_result
        principal, gateway, res = auth_result

        if request.query_params:
            return _deny(400, 'query_not_supported')
        cl = request.headers.get('content-length')
        if cl is not None and not cl.isdigit():
            return _deny(400, 'invalid_content_length')
        if cl and int(cl) > self.config.max_body_bytes:
            return _deny(413, 'body_too_large')
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > self.config.max_body_bytes:
                return _deny(413, 'body_too_large')
        try:
            body = json.loads(raw)
        except ValueError:
            return _deny(400, 'invalid_json')
        if not isinstance(body, dict):
            return _deny(400, 'invalid_json')
        extra = sorted(set(body) - ALLOWED_BODY_KEYS)
        if extra:
            return JSONResponse(
                {
                    'error': {
                        'type': 'relay_denied',
                        'code': 'forbidden_body_fields',
                        'fields': extra,
                    }
                },
                status_code=400,
            )
        alias = body.get('model')
        if not isinstance(alias, str):
            return _deny(400, 'invalid_model')

        release = self._acquire(principal.user_id)
        if release is None:
            # Wait for capacity to recover, woken by release() and bounded by
            # one absolute deadline (CAPACITY_WAIT_S), not polled. Not a
            # queue: at most config.max_inflight requests wait at a time (an
            # in-process counter). Each wake rechecks both caps via _acquire,
            # so a waiter still blocked on its own per-user cap goes back to
            # waiting rather than spinning.
            if self._waiting >= self.config.max_inflight:
                return JSONResponse(
                    {'error': {'type': 'relay_denied', 'code': 'relay_capacity'}},
                    status_code=429,
                    headers={'retry-after': '1'},
                )
            self._waiting += 1
            try:
                with anyio.move_on_after(CAPACITY_WAIT_S):
                    while release is None:
                        event = self._capacity_event
                        await event.wait()
                        release = self._acquire(principal.user_id)
            finally:
                self._waiting -= 1
            if release is None:
                return JSONResponse(
                    {'error': {'type': 'relay_denied', 'code': 'relay_capacity'}},
                    status_code=429,
                    headers={'retry-after': '1'},
                )
            # Reauthorize now that a slot is actually held: the pre-wait
            # result may be stale (revoked key, changed policy, stopped
            # sandbox), and any failure here must release that slot.
            try:
                auth_result = await self._authorize_or_deny(
                    request, rid, timeout=CAPACITY_REAUTH_TIMEOUT_S
                )
            except BaseException:
                release()
                raise
            if isinstance(auth_result, Response):
                release()
                return auth_result
            principal, gateway, res = auth_result

        # Built once, from the final (possibly reauthorized) snapshot of
        # gateway/res -- never from a snapshot taken before the wait. Any
        # exception here (e.g. a configured header that httpx rejects) must
        # still release the slot just acquired above.
        try:
            result = await self._validate_and_build_upstream(
                rid, principal, gateway, res, alias, body
            )
        except BaseException:
            release()
            raise
        if isinstance(result, Response):
            release()
            return result
        upstream, target = result

        audit = {
            'rid': rid,
            'user': principal.user_id,
            'org': principal.org_id,
            'sid': principal.session_id,
            'jti': principal.jti,
            'model': alias,
            'key_fp': res.fingerprint,
            'key_ver': res.credential_version,
        }
        try:
            resp = await self.client.send(upstream, stream=True)
        except BaseException as exc:
            release()
            if not isinstance(exc, httpx.HTTPError):
                raise
            logger.warning(
                'relay_upstream_error', extra={**audit, 'error': type(exc).__name__}
            )
            return _deny(
                504 if isinstance(exc, httpx.TimeoutException) else 502,
                'upstream_unreachable',
            )
        logger.info('relay_forward', extra={**audit, 'status': resp.status_code})
        if resp.is_redirect:
            await _close(resp)
            release()
            return _deny(424, 'upstream_redirect_refused')
        if resp.status_code == 401:
            # Relay 401 is reserved for inference-token problems: the SDK refreshes on 401,
            # and a rejected customer key must not trigger a pointless token refresh.
            await _close(resp)
            release()
            return _deny(424, 'customer_gateway_key_rejected')
        if not resp.is_success:
            try:
                return await _guarded_error(
                    resp, (target.credential, *target.headers.values()), rid
                )
            finally:
                release()
        headers = {h: resp.headers[h] for h in PASSBACK_HEADERS if h in resp.headers}
        headers['x-openhands-request-id'] = rid
        return OwnedStreamingResponse(
            resp, status_code=resp.status_code, headers=headers, on_close=release
        )


async def _close(resp: httpx.Response) -> None:
    with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_TIMEOUT_S):
        await resp.aclose()


class OwnedStreamingResponse(StreamingResponse):
    """Owns the upstream response: closed even if the body iterator never starts or is cancelled."""

    def __init__(self, upstream: httpx.Response, on_close=None, **kwargs):
        self.upstream = upstream
        self.on_close = on_close
        super().__init__(upstream.aiter_raw(), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _close(self.upstream)
            if self.on_close:
                self.on_close()


async def _guarded_error(
    resp: httpx.Response, secrets: Iterable[str], rid: str
) -> Response:
    """Preserve bounded errors while removing exact credential material (the key and every
    credential header value); successful output is trusted."""
    body = bytearray()
    oversized = False
    try:
        async for chunk in resp.aiter_bytes(chunk_size=4096):
            if len(body) + len(chunk) > ERROR_BODY_LIMIT:
                oversized = True
                break
            body.extend(chunk)
    finally:
        await _close(resp)
    headers = {
        h: resp.headers[h] for h in ('content-type', 'retry-after') if h in resp.headers
    }
    headers['x-openhands-request-id'] = rid
    if oversized:
        headers.pop('content-type', None)
        return JSONResponse(
            {
                'error': {
                    'type': 'upstream_error',
                    'message': 'Customer gateway error exceeded the relay size limit',
                }
            },
            status_code=resp.status_code,
            headers=headers,
        )
    # Normalize valid JSON before exact matching so JSON-escaped ASCII keys cannot bypass redaction.
    try:
        normalized = json.dumps(json.loads(body)).encode()
    except (ValueError, RecursionError):
        normalized = bytes(body)
    # Longest first, so a header value ("Bearer <key>") is redacted whole.
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        normalized = normalized.replace(secret.encode(), b'[redacted]')
    return Response(
        normalized,
        status_code=resp.status_code,
        headers=headers,
    )

"""Generic driver for any customer-run OpenAI-compatible gateway with per-member keys (D3).

Only the OpenAI chat-completions protocol is implemented. A gateway product (LiteLLM,
Bifrost) is described by configuration values, not code. The configuration accepts
exactly what the former gateway profile parser accepted, so rows copied from
``customer_gateway_org_config`` load unchanged.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from datetime import datetime
from functools import cached_property
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import anyio
import httpx
from pydantic import ValidationError, ValidationInfo, field_validator, model_validator

from server.llm_gateway.contract import (
    CallContext,
    CredentialCheck,
    CustomerGatewayDenied,
    Delivery,
    GatewayConfig,
    GatewayConfigError,
    ProbeResult,
    ResolvedCallTarget,
)

logger = logging.getLogger('llm_gateway.openai_compatible')

Capability = Literal['stream', 'tools']
CAPABILITIES: frozenset[Capability] = frozenset({'stream', 'tools'})
_FORBIDDEN_HEADERS = frozenset(
    {'host', 'content-length', 'content-type', 'transfer-encoding', 'cookie'}
)
PROBE_TIMEOUT_S = 10.0


def _unusable(status: int) -> str | None:
    """Why an answer to ``GET /models`` shows that ``base_url`` cannot serve the relay,
    or None. Applies with or without a key."""
    if status == 404:
        # The host answered but has no /models there: usually a missing or extra /v1.
        return (
            'base_url answered HTTP 404 for /models; check its path (for example /v1)'
        )
    if 300 <= status < 400:
        return (
            f'base_url answered HTTP {status} for /models, a redirect; the relay '
            'does not follow redirects, so use the final URL'
        )
    if status >= 500:
        return f'the gateway answered HTTP {status} for /models; it is up but failing'
    return None


class OpenAICompatibleConfig(GatewayConfig):
    """Validate with ``parse_config``: ``allow_http`` comes from the deployment, not the config."""

    kind: Literal['openai_compatible'] = 'openai_compatible'
    base_url: str
    models: dict[str, str]  # catalog alias -> upstream model name
    protocol: Literal['openai_chat_completions'] = 'openai_chat_completions'
    credential_header: str = 'authorization'  # 'authorization' => "Bearer <key>"
    capabilities: frozenset[Capability] = CAPABILITIES
    # Catalog alias for a member launch with no model selected at all.
    default_alias: str | None = None

    @field_validator('base_url')
    @classmethod
    def _plain_origin(cls, value: str, info: ValidationInfo) -> str:
        allow_http = bool((info.context or {}).get('allow_http'))
        url = urlsplit(value)
        if url.scheme != 'https' and not (allow_http and url.scheme == 'http'):
            raise ValueError('base_url must be https')
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError('base_url must be a plain origin+path')
        try:
            url.port
        except ValueError:
            raise ValueError('base_url has an invalid port') from None
        return url.geturl()

    @field_validator('credential_header')
    @classmethod
    def _safe_header(cls, value: str) -> str:
        header = value.lower()
        if (
            header in _FORBIDDEN_HEADERS
            or not header.isascii()
            or not header.replace('-', '').isalnum()
        ):
            raise ValueError('invalid credential_header')
        return header

    @field_validator('models')
    @classmethod
    def _non_empty_map(cls, value: dict[str, str]) -> dict[str, str]:
        if not value or not all(k and v for k, v in value.items()):
            raise ValueError('models must be a non-empty alias->model map')
        return value

    @model_validator(mode='after')
    def _default_alias_in_catalog(self) -> OpenAICompatibleConfig:
        if self.default_alias is not None and self.default_alias not in self.models:
            raise ValueError(
                f'default_alias {self.default_alias!r} is not in the catalog; '
                f'known aliases: {sorted(self.models)}'
            )
        return self


def parse_config(
    raw: Any, *, allow_http: bool = False, strict: bool = False
) -> OpenAICompatibleConfig:
    """Validate an admin-supplied configuration. allow_http is for isolated test networks only.

    ``strict`` refuses keys the schema does not know, for writes: a typo would
    otherwise be dropped silently, and a pasted secret stored as it is. Reads stay
    lenient so rows saved before this check still load.
    """
    if not isinstance(raw, dict):
        raise GatewayConfigError('gateway configuration must be a JSON object')
    unknown = sorted(set(raw) - set(OpenAICompatibleConfig.model_fields))
    if strict and unknown:
        raise GatewayConfigError(
            f'unknown fields: {unknown}; '
            f'known fields: {sorted(OpenAICompatibleConfig.model_fields)}'
        )
    try:
        return OpenAICompatibleConfig.model_validate(
            raw, context={'allow_http': allow_http}
        )
    except ValidationError as exc:
        problems = '; '.join(
            f'{".".join(str(p) for p in e["loc"]) or "config"}: {e["msg"]}'
            for e in exc.errors()
        )
        raise GatewayConfigError(problems) from None


async def _is_internal_target(url: str) -> bool:
    """Whether the host resolves to an address a server-side probe must never reach:
    loopback, link-local (cloud metadata), unspecified, multicast or reserved, including
    IPv4-mapped forms. Private ranges stay allowed on purpose, because self-hosted
    gateways usually sit on the customer's internal network."""
    parts = urlsplit(url)
    for *_, sockaddr in await anyio.getaddrinfo(
        parts.hostname or '', parts.port, type=socket.SOCK_STREAM
    ):
        address = ipaddress.ip_address(sockaddr[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_unspecified
            or address.is_multicast
            or address.is_reserved
        ):
            return True
    return False


class OpenAICompatibleGatewayClient:
    """``allow_http`` marks an isolated test network: it allows plain http, and lets the
    probe reach loopback and link-local addresses."""

    kind = 'openai_compatible'
    delivery: Delivery = 'relay'

    def __init__(
        self,
        *,
        org_id: UUID,
        gateway_id: str,
        enabled_since: datetime | None,
        raw_config: dict[str, Any],
        allow_http: bool,
    ):
        self.org_id = org_id
        self.gateway_id = gateway_id
        self.enabled_since = enabled_since
        self._raw_config = raw_config
        self._allow_http = allow_http

    @cached_property
    def config(self) -> OpenAICompatibleConfig:
        """Validated on first use, so checks of whether the gateway is on do not fail
        on a bad stored config; binding and relaying do."""
        return parse_config(self._raw_config, allow_http=self._allow_http)

    @classmethod
    def config_schema(cls) -> type[OpenAICompatibleConfig]:
        return OpenAICompatibleConfig

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip('/') + path

    def _credential_headers(self, key: str) -> dict[str, str]:
        if self.config.credential_header == 'authorization':
            return {'Authorization': f'Bearer {key}'}
        return {self.config.credential_header: key}

    async def _models_status(self, headers: dict[str, str]) -> int | ProbeResult:
        """Status of ``GET /models``, or the ProbeResult explaining why there is none.

        The URL may come from an org admin, so this refuses internal targets, reads no
        body, has one overall deadline, and reports every connection failure as the
        same ``unreachable``, logging the cause instead.
        """
        try:
            url = self._url('/models')
        except GatewayConfigError as exc:
            return ProbeResult(ok=False, detail=f'invalid config: {exc}')
        try:
            with anyio.fail_after(PROBE_TIMEOUT_S):
                # The check and httpx resolve DNS separately, so DNS rebinding can
                # still slip past it.
                if not self._allow_http and await _is_internal_target(url):
                    return ProbeResult(
                        ok=False, detail='base_url resolves to an internal address'
                    )
                async with httpx.AsyncClient(
                    follow_redirects=False, timeout=None, trust_env=False
                ) as client:
                    async with client.stream('GET', url, headers=headers) as resp:
                        return resp.status_code
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            OSError,
            UnicodeError,
            TimeoutError,
        ) as exc:
            logger.info(
                'llm_gateway_probe_unreachable',
                extra={'org': str(self.org_id), 'error': type(exc).__name__},
            )
            return ProbeResult(ok=False, detail='unreachable')

    async def probe(self) -> ProbeResult:
        """``GET /models`` without a key. A 2xx or 4xx answer proves the gateway is
        reachable (a 401 is normal: there is no deployment-wide credential, and member
        keys are checked when they are set). A 404, a redirect or a 5xx shows that
        ``base_url`` cannot serve the relay."""
        status = await self._models_status({})
        if isinstance(status, ProbeResult):
            return status
        if reason := _unusable(status):
            return ProbeResult(ok=False, detail=reason)
        return ProbeResult(ok=True, detail=f'HTTP {status}')

    async def check_credential(self, key: str) -> CredentialCheck:
        """``GET /models`` with the member's key: a 2xx accepts it, 401 or 403 refuses it.
        Any other answer cannot vouch for the key, so it is refused too.

        After a 2xx the call is repeated without a key. The key is ``verified`` only if
        that call is refused with 401 or 403, which shows the gateway checks keys. Any
        other answer (another 2xx because ``/models`` is open, a 429, a 5xx, a timeout)
        leaves the 2xx unexplained: the check is ``ok`` but not ``verified``, so the key
        is saved without ``last_validated_at``.
        """
        try:
            headers = self._credential_headers(key)
        except GatewayConfigError as exc:
            return CredentialCheck(
                ok=False, detail=f'invalid config: {exc}', verified=False
            )
        status = await self._models_status(headers)
        if isinstance(status, ProbeResult):
            return CredentialCheck(ok=False, detail=status.detail, verified=False)
        if reason := _unusable(status):
            return CredentialCheck(ok=False, detail=reason, verified=False)
        if status in (401, 403):
            return CredentialCheck(
                ok=False,
                detail=f'the gateway refused the key (HTTP {status})',
                verified=False,
            )
        if not 200 <= status < 300:
            return CredentialCheck(
                ok=False,
                detail=f'the gateway could not check the key (HTTP {status})',
                verified=False,
            )
        keyless = await self._models_status({})
        if keyless in (401, 403):
            return CredentialCheck(ok=True, detail=f'HTTP {status}', verified=True)
        if isinstance(keyless, int) and 200 <= keyless < 300:
            why = '/models also answers without a key'
        elif isinstance(keyless, int):
            why = f'/models answered HTTP {keyless} without a key'
        else:
            why = f'/models without a key was {keyless.detail}'
        return CredentialCheck(
            ok=True,
            detail=f'HTTP {status}, but {why}, so the key could not be checked',
            verified=False,
        )

    async def resolve_call_target(
        self, *, member_id: UUID, org_id: UUID, model: str, ctx: CallContext
    ) -> ResolvedCallTarget:
        if org_id != self.org_id:
            raise CustomerGatewayDenied('org_mismatch')
        if model not in self.config.models:
            raise CustomerGatewayDenied('model_not_in_catalog')
        credential = ctx.member_credential()
        if model not in credential.allowed_models:
            raise CustomerGatewayDenied('model_not_permitted')
        return ResolvedCallTarget(
            url=self._url('/chat/completions'),
            upstream_model=self.config.models[model],
            credential=credential.upstream_key,
            headers=self._credential_headers(credential.upstream_key),
            capabilities=frozenset(self.config.capabilities),
        )

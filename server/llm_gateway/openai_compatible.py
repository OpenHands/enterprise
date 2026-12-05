"""Generic driver for any customer-run OpenAI-compatible gateway with per-member keys (D3).

Only the OpenAI chat-completions protocol is implemented. A gateway product (LiteLLM,
Bifrost) is described by configuration values, not code.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from functools import cached_property
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import ValidationError, ValidationInfo, field_validator, model_validator

from server.llm_gateway.contract import (
    CallContext,
    CredentialCheck,
    Delivery,
    GatewayConfig,
    GatewayConfigError,
    GatewayModel,
    ProbeResult,
    ResolvedCallTarget,
)
from storage.customer_gateway_store import CustomerGatewayDenied

Capability = Literal['stream', 'tools']
CAPABILITIES: frozenset[Capability] = frozenset({'stream', 'tools'})
_FORBIDDEN_HEADERS = frozenset(
    {'host', 'content-length', 'content-type', 'transfer-encoding', 'cookie'}
)
PROBE_TIMEOUT_S = 10.0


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
        return url.geturl()

    @field_validator('credential_header')
    @classmethod
    def _safe_header(cls, value: str) -> str:
        header = value.lower()
        if header in _FORBIDDEN_HEADERS or not header.replace('-', '').isalnum():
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


def parse_config(raw: Any, *, allow_http: bool = False) -> OpenAICompatibleConfig:
    """Validate an admin-supplied configuration. allow_http is for isolated test networks only."""
    if not isinstance(raw, dict):
        raise GatewayConfigError('gateway configuration must be a JSON object')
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


class OpenAICompatibleGatewayClient:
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

    @staticmethod
    def _http(transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            follow_redirects=False,
            timeout=PROBE_TIMEOUT_S,
            trust_env=False,
            transport=transport,
        )

    async def probe(
        self, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> ProbeResult:
        """Any HTTP answer from ``GET /models`` proves the gateway is reachable. There is
        no deployment-wide credential: member keys are checked when they are set."""
        try:
            async with self._http(transport) as client:
                resp = await client.get(self._url('/models'))
        except httpx.HTTPError as exc:
            return ProbeResult(ok=False, detail=f'unreachable: {type(exc).__name__}')
        return ProbeResult(ok=True, detail=f'HTTP {resp.status_code}')

    async def check_credential(
        self,
        key: str,
        models: Iterable[str],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> CredentialCheck:
        """``GET /models`` with the key. LiteLLM and Bifrost list only the models a key
        may use (ADR step 0e), so a granted model missing from the list is one the
        member could not call. A list that cannot be read is not held against the key."""
        try:
            async with self._http(transport) as client:
                resp = await client.get(
                    self._url('/models'), headers=self._credential_headers(key)
                )
        except httpx.HTTPError as exc:
            return CredentialCheck(
                ok=False, detail=f'unreachable: {type(exc).__name__}'
            )
        if resp.status_code in (401, 403):
            return CredentialCheck(
                ok=False, detail=f'key refused by the gateway: HTTP {resp.status_code}'
            )
        if not resp.is_success:
            return CredentialCheck(
                ok=False, detail=f'gateway answered HTTP {resp.status_code}'
            )
        try:
            listed = {entry['id'] for entry in resp.json()['data']}
        except (ValueError, KeyError, TypeError):
            return CredentialCheck(
                ok=True, detail='key accepted; the model list was not readable'
            )
        unavailable = tuple(
            alias
            for alias in sorted(set(models))
            if self.config.models.get(alias) not in listed
        )
        if unavailable:
            return CredentialCheck(
                ok=False,
                detail='key cannot use: ' + ', '.join(unavailable),
                unavailable_models=unavailable,
            )
        return CredentialCheck(ok=True, detail=f'HTTP {resp.status_code}')

    async def resolve_call_target(
        self, *, member_id: UUID, org_id: UUID, model: str, ctx: CallContext
    ) -> ResolvedCallTarget:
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

    async def list_catalogue(self, ctx: CallContext) -> list[GatewayModel]:
        """The configured catalog narrowed to the member's grants. Step 3 reads it from
        the gateway with the member's key instead."""
        allowed = ctx.member_credential().allowed_models
        return [
            GatewayModel(id=alias, upstream_name=upstream)
            for alias, upstream in sorted(self.config.models.items())
            if alias in allowed
        ]

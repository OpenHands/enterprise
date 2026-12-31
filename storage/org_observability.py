"""An organization's own tracing backend: Laminar or any OTLP endpoint.

Stored on ``org.observability_config`` (EncryptedJSON; the column is the
at-rest encryption boundary, so credentials ride in cleartext inside the
blob). NULL means the org uses the deployment's tracing configuration.

A configured backend *replaces* the deployment one for the org's sandboxes:
nothing is also exported to the deployment backend. See
``openhands.app_server.sandbox.org_observability_env``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializationInfo,
    TypeAdapter,
    field_serializer,
)

from storage.org import Org


def _expose(value: SecretStr, info: SerializationInfo) -> str | None:
    """The raw secret for the persistence dump only; ``None`` anywhere else."""
    if info.context and info.context.get('expose_secrets'):
        return value.get_secret_value()
    return None


class LaminarObservabilityBackend(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['laminar'] = 'laminar'
    project_api_key: SecretStr
    # Self-hosted or regional Laminar; may carry a ``:port``. None is Laminar Cloud.
    base_url: str | None = None
    force_http: bool = False

    @field_serializer('project_api_key', when_used='always')
    def _serialize_key(self, v: SecretStr, info: SerializationInfo) -> str | None:
        return _expose(v, info)


class OtlpObservabilityBackend(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['otlp'] = 'otlp'
    endpoint: str
    protocol: Literal['grpc', 'http/protobuf'] = 'http/protobuf'
    # Authentication for the collector lives here (API keys, Basic auth, ...).
    headers: dict[str, SecretStr] = Field(default_factory=dict)

    @field_serializer('headers', when_used='always')
    def _serialize_headers(
        self, v: dict[str, SecretStr], info: SerializationInfo
    ) -> dict[str, str | None]:
        return {name: _expose(value, info) for name, value in v.items()}


OrgObservabilityConfig = Annotated[
    LaminarObservabilityBackend | OtlpObservabilityBackend,
    Field(discriminator='kind'),
]
_CONFIG_ADAPTER: TypeAdapter[OrgObservabilityConfig] = TypeAdapter(
    OrgObservabilityConfig
)


def parse_org_observability(
    raw: dict[str, Any] | None,
) -> OrgObservabilityConfig | None:
    if raw is None:
        return None
    return _CONFIG_ADAPTER.validate_python(raw)


def load_org_observability(org: Org) -> OrgObservabilityConfig | None:
    return parse_org_observability(org.observability_config)


def dump_org_observability(
    config: OrgObservabilityConfig | None,
) -> dict[str, Any] | None:
    if config is None:
        return None
    return config.model_dump(mode='json', context={'expose_secrets': True})

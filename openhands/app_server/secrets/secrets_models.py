"""Models for the secrets API.

This module contains:
- Secrets: Model for storing provider tokens and custom secrets
- CustomSecretWithoutValue: Custom secret model without value (for listing)
- CustomSecretCreate: Custom secret model with value (for creating)
- CustomSecretUpdate: Custom secret update with an optional new value
- CustomSecretPage: Paginated response for custom secrets search
"""

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json import pydantic_encoder

from openhands.app_server.integrations.provider import (
    CUSTOM_SECRETS_TYPE,
    PROVIDER_TOKEN_TYPE,
    CustomSecret,
    ProviderToken,
)

# Re-exported from ``integrations.provider`` so existing callers keep importing
# ``CustomSecretScope`` from here; it was moved there to let ``CustomSecret``
# carry a scope without a circular import. The redundant alias marks it as an
# intentional re-export for linters.
from openhands.app_server.integrations.provider import (
    CustomSecretScope as CustomSecretScope,
)
from openhands.app_server.integrations.provider import (
    SecretDelivery as SecretDelivery,
)
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.utils.env_var_validation import validate_env_var_name

MAX_PROXY_HOSTS = 20
_HOST_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_PROXY_HOST = re.compile(rf'{_HOST_LABEL}(?:\.{_HOST_LABEL})*')
# A wildcard covers subdomains of a named domain: ``*.example.com``, never
# ``*`` or ``*.com``.
_PROXY_WILDCARD_HOST = re.compile(rf'\*\.{_HOST_LABEL}(?:\.{_HOST_LABEL})+')


def normalize_proxy_hosts(delivery: SecretDelivery, hosts: list[str]) -> list[str]:
    """The approved hosts to store for a secret with ``delivery``.

    A proxy secret needs at least one host, because the secret proxy sends the
    value only to hosts listed here. A host is a name (``api.example.com``) or
    a wildcard over a domain's subdomains (``*.example.com``). A direct secret
    has no approved hosts.
    """
    if delivery != SecretDelivery.PROXY:
        return []
    normalized = list(dict.fromkeys(host.strip().lower() for host in hosts))
    if not normalized:
        raise ValueError('A proxy secret needs at least one approved host')
    if len(normalized) > MAX_PROXY_HOSTS:
        raise ValueError(
            f'A proxy secret can have at most {MAX_PROXY_HOSTS} approved hosts'
        )
    for host in normalized:
        pattern = _PROXY_WILDCARD_HOST if host.startswith('*') else _PROXY_HOST
        if len(host) > 253 or not pattern.fullmatch(host):
            raise ValueError(
                f'Invalid approved host {host!r}: use a host name such as '
                'api.example.com or a wildcard such as *.example.com'
            )
    return normalized


class Secrets(BaseModel):
    """Model for storing provider tokens and custom secrets."""

    provider_tokens: PROVIDER_TOKEN_TYPE = Field(
        default_factory=lambda: MappingProxyType({})
    )

    custom_secrets: CUSTOM_SECRETS_TYPE = Field(
        default_factory=lambda: MappingProxyType({})
    )

    model_config = ConfigDict(
        frozen=True,
        validate_assignment=True,
        arbitrary_types_allowed=True,
    )

    @field_validator('provider_tokens', 'custom_secrets')
    @classmethod
    def immutable_validator(cls, value: Mapping) -> MappingProxyType:
        return MappingProxyType(value)

    @field_serializer('provider_tokens')
    def provider_tokens_serializer(
        self, provider_tokens: PROVIDER_TOKEN_TYPE, info: SerializationInfo
    ) -> dict[str, dict[str, str | Any]]:
        tokens = {}
        expose_secrets = info.context and info.context.get('expose_secrets', False)

        for token_type, provider_token in provider_tokens.items():
            if not provider_token or not provider_token.token:
                continue

            token_type_str = (
                token_type.value
                if isinstance(token_type, ProviderType)
                else str(token_type)
            )

            token = None
            if provider_token.token:
                token = (
                    provider_token.token.get_secret_value()
                    if expose_secrets
                    else pydantic_encoder(provider_token.token)
                )

            tokens[token_type_str] = {
                'token': token,
                'host': provider_token.host,
                'user_id': provider_token.user_id,
            }

        return tokens

    @field_serializer('custom_secrets')
    def custom_secrets_serializer(
        self, custom_secrets: CUSTOM_SECRETS_TYPE, info: SerializationInfo
    ):
        secrets = {}
        expose_secrets = info.context and info.context.get('expose_secrets', False)

        if custom_secrets:
            for secret_name, secret_value in custom_secrets.items():
                secrets[secret_name] = {
                    'secret': secret_value.secret.get_secret_value()
                    if expose_secrets
                    else pydantic_encoder(secret_value.secret),
                    'description': secret_value.description,
                }

        return secrets

    @model_validator(mode='before')
    @classmethod
    def convert_dict_to_mappingproxy(
        cls, data: dict[str, dict[str, Any] | MappingProxyType] | PROVIDER_TOKEN_TYPE
    ) -> dict[str, MappingProxyType | None]:
        """Custom deserializer to convert dictionary into MappingProxyType"""
        if not isinstance(data, dict):
            raise ValueError('Secrets must be initialized with a dictionary')

        new_data: dict[str, MappingProxyType | None] = {}

        if 'provider_tokens' in data:
            tokens = data['provider_tokens']
            if isinstance(
                tokens, dict
            ):  # Ensure conversion happens only for dict inputs
                converted_tokens = {}
                for key, value in tokens.items():
                    try:
                        provider_type = (
                            ProviderType(key) if isinstance(key, str) else key
                        )
                        converted_tokens[provider_type] = ProviderToken.from_value(
                            value
                        )
                    except ValueError:
                        # Skip invalid provider types or tokens
                        continue

                # Convert to MappingProxyType
                new_data['provider_tokens'] = MappingProxyType(converted_tokens)
            elif isinstance(tokens, MappingProxyType):
                new_data['provider_tokens'] = tokens

        if 'custom_secrets' in data:
            secrets = data['custom_secrets']
            if isinstance(secrets, dict):
                converted_secrets = {}
                for key, value in secrets.items():
                    try:
                        converted_secrets[key] = CustomSecret.from_value(value)
                    except ValueError:
                        continue

                new_data['custom_secrets'] = MappingProxyType(converted_secrets)
            elif isinstance(secrets, MappingProxyType):
                new_data['custom_secrets'] = secrets

        return new_data

    def get_env_vars(self) -> dict[str, str]:
        secret_store = self.model_dump(context={'expose_secrets': True})
        custom_secrets = secret_store.get('custom_secrets', {})
        secrets = {}
        for secret_name, value in custom_secrets.items():
            secrets[secret_name] = value['secret']

        return secrets

    def get_custom_secrets_descriptions(self) -> dict[str, str]:
        secrets = {}
        for secret_name, secret in self.custom_secrets.items():
            secrets[secret_name] = secret.description

        return secrets


class CustomSecretWithoutValue(BaseModel):
    """Custom secret model without value (for listing secrets)."""

    name: str
    description: str | None = None
    scope: CustomSecretScope = CustomSecretScope.PERSONAL
    # True for secrets the server provides itself (e.g. the system-generated
    # OPENHANDS_API_KEY). These are not stored custom secrets and cannot be
    # edited or deleted through the personal secrets endpoints.
    system_managed: bool = False
    # How the secret reaches a sandbox and, for ``proxy``, the hosts the secret
    # proxy may send the value to. A write that omits ``delivery`` keeps the
    # stored delivery and hosts.
    delivery: SecretDelivery = SecretDelivery.DIRECT
    proxy_hosts: list[str] = Field(default_factory=list)

    @field_validator('name')
    @classmethod
    def validate_secret_name(cls, v: str) -> str:
        validate_env_var_name(v, field_name='secret name')
        return v

    @model_validator(mode='after')
    def validate_proxy_hosts(self) -> Self:
        self.proxy_hosts = normalize_proxy_hosts(self.delivery, self.proxy_hosts)
        return self

    @model_serializer(mode='wrap')
    def serialize_delivery(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        """Leave ``delivery`` and ``proxy_hosts`` out for a direct secret.

        Readers take their absence as direct, so a direct secret keeps the
        four-field shape existing clients know.
        """
        data = handler(self)
        if self.delivery == SecretDelivery.DIRECT:
            data.pop('delivery', None)
            data.pop('proxy_hosts', None)
        return data


class SecretProxyAvailability(BaseModel):
    """Whether the caller's current organization may use proxy delivery."""

    available: bool = False


class CustomSecretCreate(CustomSecretWithoutValue):
    """Custom secret model with value (for creating secrets)."""

    value: SecretStr


class CustomSecretUpdate(CustomSecretWithoutValue):
    """Custom secret update; an omitted value keeps the stored one."""

    value: SecretStr | None = None


class CustomSecretPage(BaseModel):
    """Paginated response for custom secrets search."""

    items: list[CustomSecretWithoutValue]
    next_page_id: str | None = None


class OAuthTokenSecretWithoutValue(BaseModel):
    """A read-only token secret injected into sandboxes (name only, never a value)."""

    name: str
    description: str
    provider: ProviderType | None = None


class OAuthTokenSecretList(BaseModel):
    items: list[OAuthTokenSecretWithoutValue]

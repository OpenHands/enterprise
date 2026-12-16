"""Conditional atomic replacement of organization-shared secret values.

The existing metadata PUT remains metadata-only. Version tokens are random UUIDs,
not hashes of secret values. No endpoint here returns a secret value. A
replacement is also the only write that adds an approved host to a
proxy-delivered secret, so a new host gets the value that came with it.
"""

from typing import Any
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from openhands.app_server.secrets.secrets_models import (
    SecretDelivery,
    normalize_proxy_hosts,
)
from openhands.app_server.utils import secret_proxy_hooks
from server.auth.authorization import Permission, require_permission
from server.routes.org_secret_validation import OrgSecretValidationRoute
from server.services.audit_service import (
    CATEGORY_SECRET,
    ORG_SECRET_VALUE_REPLACED,
    TARGET_ORG_SECRET,
    audit_attempt,
    record_audit_event,
)
from storage.org_secrets_store import (
    OrgSecretConflictError,
    OrgSecretNotFoundError,
    OrgSecretsStore,
)
from storage.stored_custom_secrets import StoredCustomSecrets


def delivery_changes(
    stored: StoredCustomSecrets | None,
    delivery: SecretDelivery,
    proxy_hosts: list[str],
) -> list[dict[str, Any]]:
    """The delivery and approved-host changes of a write, for the audit log.

    ``stored`` is the secret as read before the write, ``None`` for a new
    secret. Approved hosts are compared and recorded in sorted order: their
    order has no meaning.
    """
    old: dict[str, Any] = {
        'delivery': stored.delivery if stored else None,
        'proxy_hosts': sorted(stored.proxy_hosts or []) if stored else [],
    }
    new: dict[str, Any] = {
        'delivery': delivery.value,
        'proxy_hosts': sorted(proxy_hosts),
    }
    return [
        {'field': field, 'old': old[field], 'new': new[field]}
        for field in new
        if old[field] != new[field]
    ]


class OrgSecretValueReplacement(BaseModel):
    """Write-only value plus an optimistic version and a unique attempt ID."""

    model_config = ConfigDict(extra='forbid')
    value: SecretStr
    expected_version: UUID
    request_id: UUID
    # Makes the secret proxy-delivered to exactly these hosts, in the same
    # write as the value. Omitted: the stored delivery and hosts are kept.
    proxy_hosts: list[str] | None = None

    @field_validator('proxy_hosts')
    @classmethod
    def validate_proxy_hosts(cls, hosts: list[str] | None) -> list[str] | None:
        if hosts is None:
            return None
        return normalize_proxy_hosts(SecretDelivery.PROXY, hosts)

    @field_validator('value')
    @classmethod
    def validate_utf8(cls, value: SecretStr) -> SecretStr:
        try:
            value.get_secret_value().encode('utf-8')
        except UnicodeEncodeError:
            raise ValueError('Secret value must be valid UTF-8 text') from None
        return value


class OrgSecretValueVersion(BaseModel):
    version: UUID


org_secret_values_router = APIRouter(route_class=OrgSecretValidationRoute)


@org_secret_values_router.get(
    '/{org_id}/secrets/{secret_name}/version', response_model=OrgSecretValueVersion
)
async def get_org_secret_value_version(
    org_id: UUID,
    secret_name: str,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> OrgSecretValueVersion:
    """Read the current revision, without reading or revealing its value."""
    store = await OrgSecretsStore.get_instance(org_id)
    try:
        return OrgSecretValueVersion(version=await store.get_value_version(secret_name))
    except OrgSecretNotFoundError:
        raise HTTPException(404, detail='Shared secret not found') from None
    except OrgSecretConflictError:
        raise HTTPException(
            409, detail='Shared secret name is ambiguous; reconcile before replacement'
        ) from None


@org_secret_values_router.put(
    '/{org_id}/secrets/{secret_name}/value',
    response_model=OrgSecretValueVersion,
    dependencies=[
        Depends(
            audit_attempt(
                ORG_SECRET_VALUE_REPLACED,
                CATEGORY_SECRET,
                TARGET_ORG_SECRET,
                'secret_name',
            )
        )
    ],
)
async def replace_org_secret_value(
    request: Request,
    org_id: UUID,
    secret_name: str,
    body: OrgSecretValueReplacement,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> OrgSecretValueVersion:
    """Replace the value if its version still matches, without deleting the row.

    Retry with identical fields after a lost response. The latest matching
    receipt returns the same revision; stale or inconsistent retries return
    409 with no write. After a later replacement, reconcile rather than retrying
    an old operation with the newly read version. Running conversations can
    retain earlier snapshots; this is not a live-refresh or revocation API.

    With ``proxy_hosts`` the secret is delivered through the secret proxy to
    those hosts from this write on, which needs the organization to be
    eligible for the beta. It is the only way to add an approved host: the
    delivery endpoint takes no value and can only remove one.
    """
    if body.proxy_hosts is not None:
        await secret_proxy_hooks.require_available(org_id)
    store = await OrgSecretsStore.get_instance(org_id)
    # Read before the write replaces the stored delivery and hosts.
    delivery_change = (
        delivery_changes(
            await store.get_shared(secret_name), SecretDelivery.PROXY, body.proxy_hosts
        )
        if body.proxy_hosts is not None
        else []
    )
    try:
        version = await store.replace_shared_value(
            secret_name,
            body.value.get_secret_value(),
            body.expected_version,
            body.request_id,
            proxy_hosts=body.proxy_hosts,
        )
    except OrgSecretNotFoundError:
        raise HTTPException(404, detail='Shared secret not found') from None
    except OrgSecretConflictError:
        raise HTTPException(
            409,
            detail='Secret changed or request conflicts; read the current version and reconcile',
        ) from None
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_SECRET_VALUE_REPLACED,
        category=CATEGORY_SECRET,
        target_type=TARGET_ORG_SECRET,
        target_id=secret_name,
        target_name=secret_name,
        changes=[
            {
                'field': 'value_version',
                'old': str(body.expected_version),
                'new': str(version),
            },
            *delivery_change,
        ],
        # A retried request returns the version it already wrote, so the
        # version names the replacement: one event for each.
        event_id=uuid5(org_id, f'{ORG_SECRET_VALUE_REPLACED}:{version}'),
    )
    return OrgSecretValueVersion(version=version)

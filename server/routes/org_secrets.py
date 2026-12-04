"""API routes for organization-shared custom secrets.

Org-shared secrets are usable by all members of the org in conversations
and automations, but only Admins/Owners (``MANAGE_ORG_SECRETS``) can
create, edit, or delete them. Values can be set on creation or replaced
atomically through the dedicated value endpoint. The metadata PUT never
changes values. There is no management read operation for raw values.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AfterValidator, BaseModel, ConfigDict, SecretStr

from openhands.app_server.secrets.secrets_models import (
    CustomSecretPage,
)
from openhands.app_server.utils.env_var_validation import is_valid_env_var_name
from openhands.app_server.utils.models import EditResponse
from server.auth.authorization import Permission, require_permission
from server.routes.org_secret_validation import OrgSecretValidationRoute
from server.routes.org_secret_values import org_secret_values_router
from server.services.audit_service import (
    CATEGORY_SECRET,
    ORG_SECRET_CREATED,
    ORG_SECRET_DELETED,
    ORG_SECRET_UPDATED,
    TARGET_ORG_SECRET,
    record_audit_event,
)
from storage.org_secrets_store import (
    OrgSecretAlreadyExistsError,
    OrgSecretConflictError,
    OrgSecretNotFoundError,
    OrgSecretsStore,
)


def _validate_secret_name(name: str) -> str:
    if not is_valid_env_var_name(name):
        raise ValueError(
            'Secret name must start with a letter or underscore and contain '
            'only ASCII letters, digits, and underscores'
        )
    return name


OrgSecretName = Annotated[str, AfterValidator(_validate_secret_name)]


org_secrets_router = APIRouter(
    prefix='/api/organizations',
    tags=['Org Secrets'],
    route_class=OrgSecretValidationRoute,
)
org_secrets_router.include_router(org_secret_values_router)


class OrgSecretCreate(BaseModel):
    """Request body for creating an org-shared secret."""

    name: OrgSecretName
    value: SecretStr
    description: str | None = None


class OrgSecretUpdate(BaseModel):
    """Request body for updating an org-shared secret (name/description only).

    Only metadata can change through this endpoint. To replace a value,
    use the dedicated conditional value-replacement endpoint.
    """

    model_config = ConfigDict(extra='forbid')

    name: OrgSecretName | None = None
    description: str | None = None


@org_secrets_router.get(
    '/{org_id}/secrets',
    response_model=CustomSecretPage,
)
async def list_org_secrets(
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.VIEW_ORG_SETTINGS)),
) -> CustomSecretPage:
    """List org-shared secrets (names + descriptions only).

    Available to all org members. Returns ``scope=organization`` for each
    item so the UI can badge them. Secret values are never included.
    """
    store = await OrgSecretsStore.get_instance(org_id)
    items = await store.list_shared()
    return CustomSecretPage(items=items, next_page_id=None)


@org_secrets_router.post(
    '/{org_id}/secrets',
    status_code=status.HTTP_201_CREATED,
    response_model=EditResponse,
)
async def create_org_secret(
    request: Request,
    org_id: UUID,
    body: OrgSecretCreate,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> EditResponse:
    """Create an org-shared secret.

    Admin/Owner only. The value is encrypted at rest and cannot be read
    back by anyone — including the creator.
    """
    store = await OrgSecretsStore.get_instance(org_id)
    try:
        await store.create_shared(
            name=body.name,
            value=body.value.get_secret_value(),
            description=body.description,
            created_by_user_id=user_id,
        )
    except OrgSecretAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_SECRET_CREATED,
        category=CATEGORY_SECRET,
        target_type=TARGET_ORG_SECRET,
        target_id=body.name,
        target_name=body.name,
    )
    return EditResponse(message='Org-shared secret created successfully')


@org_secrets_router.put(
    '/{org_id}/secrets/{secret_name}',
    response_model=EditResponse,
)
async def update_org_secret(
    request: Request,
    org_id: UUID,
    secret_name: str,
    body: OrgSecretUpdate,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> EditResponse:
    """Update an org-shared secret's name and/or description.

    The value is never modified. Admin/Owner only.
    """
    store = await OrgSecretsStore.get_instance(org_id)
    try:
        changed = await store.update_shared(
            current_name=secret_name,
            new_name=body.name,
            description=body.description,
        )
    except OrgSecretNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except OrgSecretAlreadyExistsError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except OrgSecretConflictError:
        raise HTTPException(409, detail='Shared secret name is ambiguous') from None
    # The settings form sends every field on each save; record real edits only.
    if changed:
        name = body.name or secret_name
        await record_audit_event(
            request,
            user_id=user_id,
            org_id=org_id,
            action=ORG_SECRET_UPDATED,
            category=CATEGORY_SECRET,
            target_type=TARGET_ORG_SECRET,
            target_id=name,
            target_name=name,
            changes=[
                {'field': 'name', 'old': secret_name, 'new': name}
                if field == 'name'
                else {'field': field}
                for field in changed
            ],
        )
    return EditResponse(message='Org-shared secret updated successfully')


@org_secrets_router.delete(
    '/{org_id}/secrets/{secret_name}',
    response_model=EditResponse,
)
async def delete_org_secret(
    request: Request,
    org_id: UUID,
    secret_name: str,
    user_id: str = Depends(require_permission(Permission.MANAGE_ORG_SECRETS)),
) -> EditResponse:
    """Delete an org-shared secret. Admin/Owner only."""
    store = await OrgSecretsStore.get_instance(org_id)
    try:
        await store.delete_shared(secret_name)
    except OrgSecretNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    await record_audit_event(
        request,
        user_id=user_id,
        org_id=org_id,
        action=ORG_SECRET_DELETED,
        category=CATEGORY_SECRET,
        target_type=TARGET_ORG_SECRET,
        target_id=secret_name,
        target_name=secret_name,
    )
    return EditResponse(message='Org-shared secret deleted successfully')

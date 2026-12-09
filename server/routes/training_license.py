from dataclasses import asdict
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field

from openhands.app_server.user_auth import get_user_id, reject_service_account
from server.auth.authorization import Permission, require_permission
from server.auth.terms_of_service import to_naive_utc
from server.services.training_license_service import (
    TRAINING_LICENSE_CREDITS_USD,
    CreditSyncError,
    TrainingLicenseService,
    is_training_license_enabled,
    is_training_license_offered,
)

training_license_router = APIRouter(
    prefix='/api/training-license', tags=['Training license']
)
training_license_admin_router = APIRouter(
    prefix='/api/admin/training-license', tags=['Admin']
)


class TrainingLicenseResponse(BaseModel):
    enabled: bool
    opted_in: bool = False
    credits_granted: bool = False
    credit_amount: float = TRAINING_LICENSE_CREDITS_USD


class TrainingLicenseUpdate(BaseModel):
    opted_in: bool


@training_license_router.get('')
async def get_training_license(
    user_id: str = Depends(get_user_id),
) -> TrainingLicenseResponse:
    if not is_training_license_enabled():
        return TrainingLicenseResponse(enabled=False)
    current = await TrainingLicenseService.get_status(user_id)
    return TrainingLicenseResponse(
        enabled=is_training_license_offered() or current.opted_in, **asdict(current)
    )


@training_license_router.post('', dependencies=[Depends(reject_service_account)])
async def update_training_license(
    body: TrainingLicenseUpdate,
    user_id: str = Depends(get_user_id),
) -> TrainingLicenseResponse:
    if not is_training_license_enabled():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if body.opted_in:
        if not is_training_license_offered():
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        if not await TrainingLicenseService.has_accepted_current_terms(user_id):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail='Accept the current Terms of Service first',
            )
    try:
        current = await TrainingLicenseService.record_choice(
            user_id, body.opted_in, source='settings'
        )
    except CreditSyncError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='The choice was saved but the credits could not be updated yet',
        )
    return TrainingLicenseResponse(enabled=True, **asdict(current))


class OptInImportEntry(BaseModel):
    email: EmailStr
    opted_in_at: datetime | None = None


class OptInImportRequest(BaseModel):
    source: str = Field(default='freetokens', pattern=r'^[a-z0-9_-]{1,32}$')
    entries: list[OptInImportEntry] = Field(min_length=1, max_length=500)


class OptInImportResult(BaseModel):
    email: str
    status: str
    credits_granted: bool


class OptInImportResponse(BaseModel):
    results: list[OptInImportResult]


@training_license_admin_router.post('/opt-ins')
async def import_training_license_opt_ins(
    body: OptInImportRequest,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> OptInImportResponse:
    if not is_training_license_offered():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    results = []
    for entry in body.entries:
        opted_in_at = to_naive_utc(entry.opted_in_at) if entry.opted_in_at else None
        import_status, credits_granted = await TrainingLicenseService.import_opt_in(
            entry.email, body.source, opted_in_at
        )
        results.append(
            OptInImportResult(
                email=entry.email,
                status=import_status,
                credits_granted=credits_granted,
            )
        )
    return OptInImportResponse(results=results)

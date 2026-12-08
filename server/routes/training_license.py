from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from openhands.app_server.user_auth import get_user_id
from server.services.training_license_service import (
    TRAINING_LICENSE_CREDITS_USD,
    TrainingLicenseService,
    is_training_license_enabled,
)

training_license_router = APIRouter(
    prefix='/api/training-license', tags=['Training license']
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
        enabled=True,
        opted_in=current.opted_in,
        credits_granted=current.credits_granted,
    )


@training_license_router.post('')
async def update_training_license(
    body: TrainingLicenseUpdate,
    user_id: str = Depends(get_user_id),
) -> TrainingLicenseResponse:
    if not is_training_license_enabled():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    current = await TrainingLicenseService.record_choice(
        user_id, body.opted_in, source='settings'
    )
    return TrainingLicenseResponse(
        enabled=True,
        opted_in=current.opted_in,
        credits_granted=current.credits_granted,
    )

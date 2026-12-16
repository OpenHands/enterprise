"""The license status for the license banner, the usage of each limit, and the
license a Super Admin saves."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, Field

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, require_permission
from server.licensing import LicenseStatus, get_license_service, usage_report
from server.licensing.config import LicenseConfig, load_license_config
from server.licensing.limits import count_orgs, count_users, org_limit, user_limit
from server.licensing.service import LicenseState
from server.licensing.verification import (
    InvalidLicensePayload,
    LicenseVerificationError,
    ValidLicensePayload,
    read_offline_license,
)
from storage.database import a_session_maker
from storage.instance_settings_store import InstanceSettingsStore

license_router = APIRouter(
    prefix='/api/license', tags=['License'], dependencies=get_dependencies()
)

LICENSE_KEY_PREFIX = 'ohe_lic_'
# The prefix and the first 8 random characters, which is what Customer Center
# shows of a key.
KEY_HINT_LENGTH = 16
MAX_OFFLINE_LICENSE_CHARS = 64 * 1024


class LicenseFeaturesResponse(BaseModel):
    sso: bool
    worklogs: bool


class LicenseStatusResponse(BaseModel):
    state: LicenseState
    # Why the license is not valid, when state is invalid.
    reason: str | None = None
    # Whether the install uses an offline license file.
    offline: bool = False
    # trial, paid or development.
    type: str | None = None
    # When the license expires. None when it never expires or the date isn't
    # known.
    license_ends_at: datetime | None = None
    expires_at: datetime | None = None
    last_checked_at: datetime | None = None
    customer_center_url: str
    # What the install may use now. Every feature is on while enforcement is
    # off, and off without a valid license.
    features: LicenseFeaturesResponse


@license_router.get('/status', response_model=LicenseStatusResponse)
async def get_license_status() -> LicenseStatusResponse:
    service = get_license_service()
    # A Super Admin may have saved a license on another replica.
    if await service.reload():
        await service.check_now()
    current = service.status()
    if not service.config.enforcement_enabled:
        # While enforcement is off, the app shows no license status.
        current = LicenseStatus(state='disabled')
    response = LicenseStatusResponse(
        state=current.state,
        reason=current.reason,
        offline=service.config.offline and current.state != 'disabled',
        last_checked_at=current.last_checked_at,
        customer_center_url=service.config.license_server_url,
        features=LicenseFeaturesResponse(
            sso=service.has_feature('sso'),
            worklogs=service.has_feature('worklogs'),
        ),
    )
    payload = current.payload
    if isinstance(payload, ValidLicensePayload):
        response.type = payload.type
        response.license_ends_at = payload.license_ends_at
        response.expires_at = payload.expires_at
    elif isinstance(payload, InvalidLicensePayload):
        response.expires_at = payload.expires_at
    return response


class LimitUsage(BaseModel):
    used: int
    # None means unlimited.
    limit: int | None


class LicenseUsageResponse(BaseModel):
    users: LimitUsage
    # Team organizations. Personal workspaces don't count.
    orgs: LimitUsage
    customer_center_url: str


@license_router.get('/usage', response_model=LicenseUsageResponse)
async def get_license_usage(
    user_id: str | None = Depends(get_user_id),
) -> LicenseUsageResponse:
    """How much of each licensed limit the install uses."""
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated'
        )
    async with a_session_maker() as session:
        users = await count_users(session)
        orgs = await count_orgs(session)
    return LicenseUsageResponse(
        users=LimitUsage(used=users, limit=user_limit()),
        orgs=LimitUsage(used=orgs, limit=org_limit()),
        customer_center_url=get_license_service().config.license_server_url,
    )


class LicenseLimitsResponse(BaseModel):
    # None means unlimited.
    users: int | None = None
    orgs: int | None = None
    conversations: int | None = None
    sandboxes: int | None = None


class ConfiguredLicenseResponse(BaseModel):
    """The license this install uses, without its secret parts."""

    # Where the license is set: in the install's environment, or saved by a
    # Super Admin. None without a license.
    source: Literal['environment', 'saved'] | None = None
    kind: Literal['key', 'offline'] | None = None
    # The start of the license key, as Customer Center shows it.
    key_hint: str | None = None
    # When this process last checked the license with Customer Center, and
    # whether the check got a trusted answer. Both are None for an offline
    # license, which never calls Customer Center, and before the first check.
    last_checked_at: datetime | None = None
    last_check_succeeded: bool | None = None
    # Only a refresh sets this: whether its check was written to the database.
    # False means other replicas and later page loads will not show it.
    last_check_recorded: bool | None = None
    # What the license grants. These are None unless the license is valid.
    type: str | None = None
    license_ends_at: datetime | None = None
    features: LicenseFeaturesResponse | None = None
    limits: LicenseLimitsResponse | None = None
    # Why Customer Center, or the offline license file, says the license is not
    # valid. None for a valid license and when there is no trusted answer.
    invalid_reason: str | None = None


class LicenseUpdate(BaseModel):
    """A license key, or the contents of an offline license file."""

    license_key: str | None = Field(default=None, max_length=255)
    offline_license: str | None = Field(
        default=None, max_length=MAX_OFFLINE_LICENSE_CHARS
    )


async def _license_details(*, fresh: bool = False) -> ConfiguredLicenseResponse:
    """The last check, and what the license grants.

    The last check is the one any replica recorded, so every replica reports
    the same one. With ``fresh``, it is the check this replica just ran, read
    from memory, and ``last_check_recorded`` says whether it was saved. What
    the license grants is this replica's own answer.
    """
    service = get_license_service()
    current = service.status()
    details = ConfiguredLicenseResponse()
    if not service.config.offline:
        if fresh:
            details.last_checked_at = current.last_checked_at
            details.last_check_succeeded = current.last_error is None
            details.last_check_recorded = service.last_check_recorded
        else:
            record = await InstanceSettingsStore.get_license_check()
            details.last_checked_at = record.checked_at
            details.last_check_succeeded = record.succeeded
    if current.state == 'invalid':
        details.invalid_reason = current.reason
    payload = current.valid_payload
    if payload is not None:
        details.type = payload.type
        details.license_ends_at = payload.license_ends_at
        details.features = LicenseFeaturesResponse(**payload.features.model_dump())
        details.limits = LicenseLimitsResponse(**payload.limits.model_dump())
    return details


async def _configured_license(*, fresh: bool = False) -> ConfiguredLicenseResponse:
    config = await load_license_config()
    if not config.configured:
        return ConfiguredLicenseResponse()
    source: Literal['environment', 'saved'] = (
        'environment' if LicenseConfig.from_env().configured else 'saved'
    )
    response = await _license_details(fresh=fresh)
    response.source = source
    if config.offline or config.license_key is None:
        response.kind = 'offline'
    else:
        response.kind = 'key'
        response.key_hint = config.license_key[:KEY_HINT_LENGTH]
    return response


async def _send_usage_report() -> None:
    try:
        await usage_report.run()
    except Exception:
        logger.warning('usage_report_after_license_check_failed', exc_info=True)


def _report_usage_soon(background_tasks: BackgroundTasks) -> None:
    """Send a usage report after a license check that found the license valid.

    The first report creates this install's record in Customer Center. Sending
    it now, instead of at the worker's next run, gets that record and the first
    telemetry in at once. A failed report only logs, and the worker's next run
    is the retry. An offline license never reports, and Customer Center refuses a
    report for a key it does not know.
    """
    service = get_license_service()
    current = service.status()
    if (
        not service.config.offline
        and current.state == 'valid'
        and current.last_error is None
    ):
        background_tasks.add_task(_send_usage_report)


@license_router.get('', response_model=ConfiguredLicenseResponse)
async def get_license(
    _: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> ConfiguredLicenseResponse:
    """The license this install uses. Requires ``MANAGE_SUPER_ADMINS``."""
    service = get_license_service()
    # A Super Admin may have saved a license on another replica.
    if await service.reload():
        await service.check_now()
    return await _configured_license()


@license_router.post('/refresh', response_model=ConfiguredLicenseResponse)
async def refresh_license(
    background_tasks: BackgroundTasks,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> ConfiguredLicenseResponse:
    """Check the license with Customer Center now, without waiting for the next
    scheduled check. Requires ``MANAGE_SUPER_ADMINS``.

    A check that fails is not an HTTP error. The answer has
    ``last_check_succeeded`` false, and the install keeps its last trusted
    answer. The answer shows the check that just ran, never an older stored
    one. ``last_check_recorded`` is false when the check could not be written
    to the database. This refreshes the replica that gets the request. The
    other replicas keep their own answers until their next check.
    """
    service = get_license_service()
    await service.reload()
    if not service.config.configured:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='This install has no license to refresh.',
        )
    await service.check_now()
    _report_usage_soon(background_tasks)
    logger.info('admin:license:refresh', extra={'caller_user_id': caller_user_id})
    return await _configured_license(fresh=True)


@license_router.put('', response_model=ConfiguredLicenseResponse)
async def save_license(
    body: LicenseUpdate,
    background_tasks: BackgroundTasks,
    caller_user_id: str = Depends(require_permission(Permission.MANAGE_SUPER_ADMINS)),
) -> ConfiguredLicenseResponse:
    """Save a license in place of the one saved before. Requires ``MANAGE_SUPER_ADMINS``.

    A license in the environment wins over a saved one, so an install that
    has one refuses the save.
    """
    if LicenseConfig.from_env().configured:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This install's license is set in its environment. Change it there.",
        )
    license_key = (body.license_key or '').strip() or None
    offline_license = (body.offline_license or '').strip() or None
    if (license_key is None) == (offline_license is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail='Enter a license key or choose an offline license file.',
        )
    if license_key is not None and not license_key.startswith(LICENSE_KEY_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'A license key starts with {LICENSE_KEY_PREFIX}.',
        )
    if offline_license is not None:
        try:
            read_offline_license(json.loads(offline_license))
        except (ValueError, LicenseVerificationError) as e:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail='This is not a valid offline license file.',
            ) from e

    await InstanceSettingsStore.save_license(
        license_key=license_key, offline_license=offline_license
    )
    service = get_license_service()
    if await service.reload():
        await service.check_now()
        _report_usage_soon(background_tasks)
    logger.info(
        'admin:license:update',
        extra={
            'caller_user_id': caller_user_id,
            'kind': 'key' if license_key is not None else 'offline',
        },
    )
    return await _configured_license(fresh=True)

"""Persist sparse installation policy overrides in the singleton settings row."""

from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.instance_settings import InstanceSettings

PositiveSetting = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
DailySandboxQuota = Annotated[int, Field(strict=True, ge=-1, le=2147483647)]
# Keep the service response within Automation's supported token lifetime.
AutomationRunDuration = Annotated[int, Field(strict=True, ge=1, le=86_400)]


class AutomationPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')

    max_run_duration: AutomationRunDuration | None = None
    default_run_duration: AutomationRunDuration | None = None

    @model_validator(mode='after')
    def validate_timeout_order(self) -> Self:
        if (
            self.default_run_duration is not None
            and self.max_run_duration is not None
            and self.default_run_duration > self.max_run_duration
        ):
            raise ValueError('Default run time cannot exceed maximum run time.')
        return self


class InstanceOperationalSettings(AutomationPolicy):
    concurrent_sandboxes: PositiveSetting | None = None
    daily_sandbox_quota: DailySandboxQuota | None = None
    allow_public_skills: Annotated[bool, Field(strict=True)] | None = None


def _supported_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    return {
        key: value
        for key, value in (settings or {}).items()
        if key in InstanceOperationalSettings.model_fields
    }


async def _read(session: AsyncSession) -> dict[str, Any]:
    # Callers can still discard a pending sandbox if the runtime refuses it.
    with session.no_autoflush:
        settings = await session.scalar(
            select(InstanceSettings.operational_settings).where(
                InstanceSettings.id == 1
            )
        )
    return _supported_settings(settings)


async def read_operational_settings(
    session: AsyncSession | None = None,
) -> dict[str, Any]:
    if session is not None:
        return await _read(session)
    async with a_session_maker() as owned_session:
        return await _read(owned_session)


async def update_operational_settings(
    update: InstanceOperationalSettings,
) -> InstanceOperationalSettings:
    changes = update.model_dump(exclude_unset=True)
    async with a_session_maker() as session, session.begin():
        await session.execute(
            insert(InstanceSettings).values(id=1).on_conflict_do_nothing()
        )
        row = (
            await session.scalars(
                select(InstanceSettings)
                .where(InstanceSettings.id == 1)
                .with_for_update()
            )
        ).one()
        settings = {**_supported_settings(row.operational_settings), **changes}
        validated = InstanceOperationalSettings.model_validate(settings)
        row.operational_settings = validated.model_dump(exclude_none=True)
        return validated

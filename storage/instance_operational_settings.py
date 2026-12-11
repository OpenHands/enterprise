"""Persist sparse installation policy overrides in the singleton settings row."""

from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from storage.database import a_session_maker
from storage.instance_settings import InstanceSettings

PositiveSetting = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
NonnegativeSetting = Annotated[int, Field(strict=True, ge=0, le=2147483647)]


class AutomationPolicy(BaseModel):
    model_config = ConfigDict(extra='forbid')

    max_run_duration: PositiveSetting | None = None
    default_run_duration: PositiveSetting | None = None
    failure_disable_threshold: NonnegativeSetting | None = None
    consecutive_failure_disable_threshold: NonnegativeSetting | None = None
    consecutive_failure_disable_window_hours: (
        Annotated[float, Field(strict=True, gt=0, le=87600)] | None
    ) = None
    sandbox_cleanup_delay_seconds: NonnegativeSetting | None = None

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
    daily_sandbox_quota: NonnegativeSetting | None = None
    allow_public_skills: Annotated[bool, Field(strict=True)] | None = None


async def _read(session: AsyncSession) -> dict[str, Any]:
    settings = await session.scalar(
        select(InstanceSettings.operational_settings).where(InstanceSettings.id == 1)
    )
    return settings or {}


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
        settings = {**(row.operational_settings or {}), **changes}
        validated = InstanceOperationalSettings.model_validate(settings)
        row.operational_settings = validated.model_dump(exclude_none=True)
        return validated

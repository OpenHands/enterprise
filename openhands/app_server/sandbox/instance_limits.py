"""Effective instance-level concurrency ceiling for sandbox starts and resumes."""

from sqlalchemy.ext.asyncio import AsyncSession

from storage.instance_operational_settings import read_operational_settings


async def instance_sandbox_limit(
    deployment_limit: int, session: AsyncSession | None = None
) -> int:
    settings = await read_operational_settings(session)
    return settings.get('concurrent_sandboxes', deployment_limit)

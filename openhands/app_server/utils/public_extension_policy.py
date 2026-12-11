"""Deployment default and installation override for first-party public skills."""

import os

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.utils.logger import openhands_logger as logger

PUBLIC_SKILLS_ENABLED_ENV = 'OH_PUBLIC_SKILLS_ENABLED'
_BOOL_ADAPTER: TypeAdapter[bool] = TypeAdapter(bool)


def public_skills_enabled() -> bool:
    """Unset, empty or unrecognised values keep public skills enabled."""
    raw = os.environ.get(PUBLIC_SKILLS_ENABLED_ENV, '').strip()
    if not raw:
        return True
    try:
        return _BOOL_ADAPTER.validate_python(raw)
    except ValidationError:
        logger.warning(
            'Ignoring unrecognised %s=%r; keeping it enabled',
            PUBLIC_SKILLS_ENABLED_ENV,
            raw,
        )
        return True


async def public_skill_override(session: AsyncSession | None = None) -> bool | None:
    from storage.instance_operational_settings import read_operational_settings

    try:
        return (await read_operational_settings(session)).get('allow_public_skills')
    except (SQLAlchemyError, OSError, RuntimeError):
        logger.exception('Could not read the public skills policy')
        return False


async def instance_public_skills_enabled() -> bool:
    override = await public_skill_override()
    return public_skills_enabled() if override is None else override


async def apply_public_skill_policy(
    environment: dict[str, str], session: AsyncSession | None = None
) -> None:
    """Apply a saved policy after explicit launch env and before sandbox start."""
    override = await public_skill_override(session)
    if override is None:
        return
    value = 'true' if override else 'false'
    environment[PUBLIC_SKILLS_ENABLED_ENV] = value
    environment['OH_PUBLIC_CATALOG_ENABLED'] = value

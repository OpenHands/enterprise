"""Deployment default and installation override for first-party public skills."""

import os
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.skills.skill import PUBLIC_SKILLS_PATH_ENV
from openhands.sdk.utils.path import get_user_persistence_dir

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

    return (await read_operational_settings(session)).get('allow_public_skills')


async def instance_public_skills_enabled() -> bool:
    override = await public_skill_override()
    return public_skills_enabled() if override is None else override


def is_public_catalog_skill_source(source: str | None) -> bool:
    """Recognize persisted skills that the SDK loaded from its public checkout."""
    if not source or not Path(source).is_absolute():
        return False
    path = Path(source)
    checkout = get_user_persistence_dir() / 'cache' / 'skills' / 'public-skills'
    configured_checkout = os.environ.get(PUBLIC_SKILLS_PATH_ENV)
    return path.is_relative_to(checkout) or bool(
        configured_checkout
        and path.is_relative_to(Path(configured_checkout).absolute())
    )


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

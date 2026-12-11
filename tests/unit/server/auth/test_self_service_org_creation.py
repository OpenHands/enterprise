"""The effective self-service organization creation switch.

``is_self_service_org_creation_enabled`` is what ``POST /api/organizations``
enforces and the web-client config shows: the Super Admin's saved
OPEN_ORG_CREATION_ENABLED database flag, true or false, and the
OPEN_ORG_CREATION_ENABLED env var until it is saved. A database error is off.
The flag store is stubbed; the feature flag service runs for real.
"""

import os
from unittest.mock import AsyncMock, patch

import pytest

from server.services.feature_flag_service import (
    OPEN_ORG_CREATION_FLAG,
    FeatureFlagService,
    is_self_service_org_creation_enabled,
)
from storage.feature_flag import FeatureFlag

_ENV = 'OPEN_ORG_CREATION_ENABLED'


@pytest.fixture(autouse=True)
def _clear_flag_caches():
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    yield
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()


async def _effective(env_value: str | None, row_enabled: bool | None) -> bool:
    row = (
        None
        if row_enabled is None
        else FeatureFlag(key=OPEN_ORG_CREATION_FLAG, enabled=row_enabled)
    )
    env = {} if env_value is None else {_ENV: env_value}
    with (
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            return_value=row,
        ),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.list_rules',
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.dict(os.environ, env),
    ):
        if env_value is None:
            os.environ.pop(_ENV, None)
        return await is_self_service_org_creation_enabled()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('env_value', 'expected'),
    [
        (None, False),
        ('false', False),
        ('0', False),
        ('yes', False),
        ('true', True),
        ('TRUE', True),
        ('1', True),
    ],
)
async def test_env_fallback_when_switch_never_saved(env_value, expected):
    assert await _effective(env_value, None) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('row_enabled', 'env_value'),
    [(True, None), (True, 'false'), (False, 'true'), (False, '1'), (False, None)],
)
async def test_saved_switch_wins_over_env(row_enabled, env_value):
    assert await _effective(env_value, row_enabled) is row_enabled


@pytest.mark.asyncio
@pytest.mark.parametrize('env_value', [None, 'false', 'true', '1'])
async def test_database_error_is_off_whatever_the_env(env_value):
    """Fail closed: a Super Admin may have saved false over an env of true,
    and a failed read cannot tell, so it must not fall back to the env."""
    env = {} if env_value is None else {_ENV: env_value}
    with (
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            side_effect=RuntimeError('database unavailable'),
        ),
        patch.dict(os.environ, env),
    ):
        if env_value is None:
            os.environ.pop(_ENV, None)
        assert await is_self_service_org_creation_enabled() is False


@pytest.mark.asyncio
async def test_saved_false_then_database_error_stays_off():
    """Saved false over env true, then the next uncached read fails: off."""
    get_flag = AsyncMock(
        side_effect=[
            FeatureFlag(key=OPEN_ORG_CREATION_FLAG, enabled=False),
            RuntimeError('database unavailable'),
        ]
    )
    with (
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            get_flag,
        ),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.list_rules',
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.dict(os.environ, {_ENV: 'true'}),
    ):
        assert await is_self_service_org_creation_enabled() is False
        FeatureFlagService._cache.clear()
        assert await is_self_service_org_creation_enabled() is False
    assert get_flag.await_count == 2

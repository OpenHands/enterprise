"""Unit tests for FeatureFlagService evaluation logic."""

import os
from unittest.mock import AsyncMock, patch

import pytest

from server.services.feature_flag_service import FeatureFlagService
from storage.feature_flag import FeatureFlag, FeatureFlagRule, FeatureFlagRuleEffect


def _make_flag(key: str, enabled: bool = True) -> FeatureFlag:
    return FeatureFlag(key=key, enabled=enabled, description=None)


def _make_rule(
    effect: FeatureFlagRuleEffect,
    *,
    user_id: str | None = None,
    org_id: str | None = None,
    email_pattern: str | None = None,
    percentage: float | None = None,
    priority: int = 0,
    rule_id: int = 1,
    flag_id: int = 1,
) -> FeatureFlagRule:
    return FeatureFlagRule(
        id=rule_id,
        flag_id=flag_id,
        effect=effect.value,
        user_id=user_id,
        org_id=org_id,
        email_pattern=email_pattern,
        percentage=percentage,
        priority=priority,
    )


@pytest.fixture
def service() -> FeatureFlagService:
    svc = FeatureFlagService(cache_ttl_seconds=0)
    return svc


@pytest.fixture(autouse=True)
def _isolate_env_flag_defaults(monkeypatch):
    """Run each test against a clean env-flag registry, environment, and caches.

    The service consults a process-global ``_ENV_FLAG_DEFAULTS`` map and live
    ``os.environ`` for the env-var fallback. Without isolation, the seeded
    ``ENABLE_BILLING`` entry leaks into every ``get_global_flags`` assertion
    (it is absent from the mocked DB sets, so the fallback adds it) and one
    test mutating the registry via ``register_env_default`` would poison the
    rest of the suite. Snapshot the registry and the relevant env vars, run
    the test, then restore.

    The service also uses class-level ``_cache`` and ``_global_cache`` dicts
    that persist across instances and tests within a process. Without
    ``--forked`` (which gave each test its own process), the global snapshot
    cached by one test leaks into the next via the 60-second TTL. Clear both
    caches before and after each test.
    """
    import server.services.feature_flag_service as ff_svc

    saved = dict(ff_svc._ENV_FLAG_DEFAULTS)
    saved_env = {k: os.environ.get(k) for k in list(saved) + ['ALLOW_BY_DEFAULT']}
    # Start from a clean registry so DB-only tests are unaffected; feature
    # tests re-register what they need.
    ff_svc._ENV_FLAG_DEFAULTS.clear()
    for k in saved_env:
        os.environ.pop(k, None)
    # Clear class-level caches so snapshots from prior tests don't leak in.
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    yield
    ff_svc._ENV_FLAG_DEFAULTS.clear()
    ff_svc._ENV_FLAG_DEFAULTS.update(saved)
    for k, v in saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    # Clear caches again so mutations from this test don't leak forward.
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()


def _patch_store(flag=None, rules=None):
    """Patch FeatureFlagStore.get_flag and list_rules with AsyncMocks."""
    return (
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            return_value=flag,
        ),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.list_rules',
            new_callable=AsyncMock,
            return_value=rules or [],
        ),
    )


class TestEvaluation:
    @pytest.mark.asyncio
    async def test_missing_flag_is_false(self, service):
        p1, p2 = _patch_store(flag=None, rules=[])
        with p1, p2:
            result = await service.is_enabled('missing')
            assert result is False

    @pytest.mark.asyncio
    async def test_globally_disabled_is_false(self, service):
        p1, p2 = _patch_store(flag=_make_flag('f', enabled=False), rules=[])
        with p1, p2:
            assert await service.is_enabled('f') is False

    @pytest.mark.asyncio
    async def test_enabled_no_rules_is_true(self, service):
        p1, p2 = _patch_store(flag=_make_flag('f', enabled=True), rules=[])
        with p1, p2:
            assert await service.is_enabled('f') is True

    @pytest.mark.asyncio
    async def test_exclude_rule_overrides_include(self, service):
        rules = [
            _make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1', rule_id=1),
            _make_rule(
                FeatureFlagRuleEffect.EXCLUDE, user_id='u1', rule_id=2, priority=10
            ),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', user_id='u1') is False

    @pytest.mark.asyncio
    async def test_exclude_by_email_pattern(self, service):
        rules = [
            _make_rule(FeatureFlagRuleEffect.EXCLUDE, email_pattern='%@blocked.com')
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', email='a@blocked.com') is False
            assert await service.is_enabled('f', email='a@ok.com') is True

    @pytest.mark.asyncio
    async def test_include_by_user_id(self, service):
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1')]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', user_id='u1') is True
            # No matching include rule -> falls through to "has rules, none matched"
            assert await service.is_enabled('f', user_id='u2') is False

    @pytest.mark.asyncio
    async def test_include_by_org_id(self, service):
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, org_id='org1')]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', org_id='org1') is True
            assert await service.is_enabled('f', org_id='org2') is False

    @pytest.mark.asyncio
    async def test_include_percentage_user_in_bucket(self, service):
        # percentage=100 means every user is in bucket
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, percentage=100.0)]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', user_id='u1') is True

    @pytest.mark.asyncio
    async def test_include_percentage_zero_excludes_all(self, service):
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, percentage=0.0)]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f', user_id='u1') is False

    @pytest.mark.asyncio
    async def test_include_percentage_deterministic(self, service):
        # Same user+flag must give same result across calls
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, percentage=50.0)]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            r1 = await service.is_enabled('f', user_id='user-abc')
            r2 = await service.is_enabled('f', user_id='user-abc')
            assert r1 == r2

    @pytest.mark.asyncio
    async def test_include_percentage_no_user_skips_bucket(self, service):
        # Without a user_id, percentage rules still include (bucket skipped)
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, percentage=0.0)]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f') is True

    @pytest.mark.asyncio
    async def test_exclude_rule_does_not_match_anonymous_user(self, service):
        # A per-user exclude rule must not exclude an anonymous caller; the
        # flag falls back to its global enabled state.
        rules = [
            _make_rule(
                FeatureFlagRuleEffect.EXCLUDE, user_id='u1', rule_id=1, priority=10
            ),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            # No user_id -> the per-user exclude does not apply -> global on.
            assert await service.is_enabled('f') is True
            # The targeted user is still excluded.
            assert await service.is_enabled('f', user_id='u1') is False

    @pytest.mark.asyncio
    async def test_exclude_org_rule_does_not_match_anonymous(self, service):
        rules = [
            _make_rule(
                FeatureFlagRuleEffect.EXCLUDE, org_id='org1', rule_id=1, priority=10
            ),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            # Anonymous caller: org exclude does not apply -> global on.
            assert await service.is_enabled('f') is True
            # The targeted org is excluded.
            assert await service.is_enabled('f', org_id='org1') is False

    @pytest.mark.asyncio
    async def test_exclude_email_rule_does_not_match_anonymous(self, service):
        rules = [
            _make_rule(
                FeatureFlagRuleEffect.EXCLUDE,
                email_pattern='%@blocked.com',
                rule_id=1,
                priority=10,
            ),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            # No email -> the email-pattern exclude does not apply.
            assert await service.is_enabled('f') is True
            assert await service.is_enabled('f', email='a@blocked.com') is False

    @pytest.mark.asyncio
    async def test_include_rule_does_not_grant_anonymous(self, service):
        # A per-user include rule must not grant an anonymous caller; the flag
        # has include rules but none matched an anonymous context, so it's off.
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1')]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f') is False
            assert await service.is_enabled('f', user_id='u1') is True

    @pytest.mark.asyncio
    async def test_blanket_exclude_still_matches_anonymous(self, service):
        # A fully-blank exclude rule has no targeting dimensions, so it DOES
        # match an anonymous context (and excludes it).
        rules = [
            _make_rule(FeatureFlagRuleEffect.EXCLUDE, rule_id=1, priority=10),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            assert await service.is_enabled('f') is False

    @pytest.mark.asyncio
    async def test_blanket_include_and_exclude(self, service):
        # Blanket exclude then specific include should still exclude the included
        # user because exclude is checked first and matches everything.
        rules = [
            _make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1', rule_id=1),
            _make_rule(FeatureFlagRuleEffect.EXCLUDE, rule_id=2, priority=10),
        ]
        p1, p2 = _patch_store(flag=_make_flag('f'), rules=rules)
        with p1, p2:
            # Blanket exclude matches u1 -> False
            assert await service.is_enabled('f', user_id='u1') is False

    @pytest.mark.asyncio
    async def test_invalidate_clears_cache(self, service):
        flag = _make_flag('f', enabled=True)
        p1, p2 = _patch_store(flag=flag, rules=[])
        with p1 as mock_get, p2:
            assert await service.is_enabled('f') is True
            service.invalidate('f')
            # After invalidation, next call re-fetches; flag still True
            assert await service.is_enabled('f') is True
            assert mock_get.call_count >= 2


class TestGetGlobalFlags:
    """``get_global_flags`` returns only rule-less flags for anonymous paths."""

    @pytest.mark.asyncio
    async def test_returns_only_rule_less_flags(self, service):
        # Two global flags (one on, one off) and one targeted flag (has a rule).
        flags = [
            _make_flag('global_on', enabled=True),
            _make_flag('global_off', enabled=False),
            _make_flag('targeted', enabled=True),
        ]
        rules_by_key = {
            'global_on': [],
            'global_off': [],
            'targeted': [_make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1')],
        }

        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key[key],
            ),
        ):
            result = await service.get_global_flags()
        assert result == {'global_on': True, 'global_off': False}

    @pytest.mark.asyncio
    async def test_excludes_targeted_flags(self, service):
        # A flag with an exclude-only rule is still targeted (has rules) and
        # must NOT appear in the global set.
        flags = [_make_flag('excluded_user', enabled=True)]
        rules_by_key = {
            'excluded_user': [_make_rule(FeatureFlagRuleEffect.EXCLUDE, user_id='u1')],
        }
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key[key],
            ),
        ):
            result = await service.get_global_flags()
        assert result == {}

    @pytest.mark.asyncio
    async def test_empty_when_no_flags(self, service):
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                return_value=[],
            ),
        ):
            result = await service.get_global_flags()
        assert result == {}

    @pytest.mark.asyncio
    async def test_invalidate_drops_global_cache(self, service):
        flags = [_make_flag('global_on', enabled=True)]
        rules_by_key = {'global_on': []}
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ) as mock_list_flags,
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key[key],
            ),
        ):
            assert await service.get_global_flags() == {'global_on': True}
            # Within TTL, the cached snapshot is reused.
            assert await service.get_global_flags() == {'global_on': True}
            assert mock_list_flags.call_count == 1
            service.invalidate('global_on')
            assert await service.get_global_flags() == {'global_on': True}
            assert mock_list_flags.call_count >= 2

    @pytest.mark.asyncio
    async def test_global_cache_ttl_defaults_to_60s_and_is_independent(self):
        """The global snapshot TTL defaults to 60s and is independent of the
        per-flag ``is_enabled`` cache TTL (which defaults to 5s)."""
        from server.services.feature_flag_service import (
            _DEFAULT_CACHE_TTL_SECONDS,
            _DEFAULT_GLOBAL_CACHE_TTL_SECONDS,
            FeatureFlagService,
        )

        assert _DEFAULT_CACHE_TTL_SECONDS == 5
        assert _DEFAULT_GLOBAL_CACHE_TTL_SECONDS == 60
        svc = FeatureFlagService()
        assert svc._cache_ttl == 5
        assert svc._global_cache_ttl == 60
        # The two TTLs can be configured independently.
        svc2 = FeatureFlagService(cache_ttl_seconds=1, global_cache_ttl_seconds=30)
        assert svc2._cache_ttl == 1
        assert svc2._global_cache_ttl == 30

    @pytest.mark.asyncio
    async def test_global_cache_respects_its_own_ttl(self):
        """A 0s global TTL means the snapshot is rebuilt on every call."""
        svc = FeatureFlagService(cache_ttl_seconds=5, global_cache_ttl_seconds=0)
        flags = [_make_flag('global_on', enabled=True)]
        rules_by_key = {'global_on': []}
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ) as mock_list_flags,
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key[key],
            ),
        ):
            assert await svc.get_global_flags() == {'global_on': True}
            assert await svc.get_global_flags() == {'global_on': True}
            # global_cache_ttl_seconds=0 -> no reuse -> rebuilt both times.
            assert mock_list_flags.call_count == 2


class TestEnvFallback:
    """Env-var fallback for flags that have no database row.

    A registered flag with no DB row resolves from its env var (allow-all when
    ``true``, deny-all otherwise, defaulting to the registered default when the
    env var is unset). Unknown flags with no DB row stay off. Once a DB row
    exists the database is authoritative and the env fallback is ignored.
    """

    @pytest.fixture(autouse=True)
    def _seed_enable_billing(self, _isolate_env_flag_defaults):
        # The module autouse fixture clears the registry for DB-only tests;
        # re-seed the built-in ENABLE_BILLING entry for these feature tests.
        FeatureFlagService.register_env_default(
            'ENABLE_BILLING', 'ENABLE_BILLING', False
        )

    @pytest.mark.asyncio
    async def test_missing_registered_flag_uses_env_true(self, service):
        # No DB row for ENABLE_BILLING; env says true -> allow all.
        p1, p2 = _patch_store(flag=None, rules=[])
        with (
            p1,
            p2,
            patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False),
        ):
            assert await service.is_enabled('ENABLE_BILLING') is True

    @pytest.mark.asyncio
    async def test_missing_registered_flag_uses_env_false(self, service):
        # No DB row; env says false -> deny all.
        p1, p2 = _patch_store(flag=None, rules=[])
        with (
            p1,
            p2,
            patch.dict('os.environ', {'ENABLE_BILLING': 'false'}, clear=False),
        ):
            assert await service.is_enabled('ENABLE_BILLING') is False

    @pytest.mark.asyncio
    async def test_missing_registered_flag_uses_env_one(self, service):
        # No DB row; env says '1' -> allow all. Older Helm charts default
        # boolean toggles to '1' rather than 'true', so both forms must be
        # accepted.
        p1, p2 = _patch_store(flag=None, rules=[])
        with (
            p1,
            p2,
            patch.dict('os.environ', {'ENABLE_BILLING': '1'}, clear=False),
        ):
            assert await service.is_enabled('ENABLE_BILLING') is True

    def test_resolve_env_default_reads_env_without_db(self):
        # The sync helper resolves the same env fallback as is_enabled,
        # without touching the (async) store.
        with patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False):
            assert FeatureFlagService.resolve_env_default('ENABLE_BILLING') is True
        with patch.dict('os.environ', {'ENABLE_BILLING': '1'}, clear=False):
            assert FeatureFlagService.resolve_env_default('ENABLE_BILLING') is True
        with patch.dict('os.environ', {'ENABLE_BILLING': 'false'}, clear=False):
            assert FeatureFlagService.resolve_env_default('ENABLE_BILLING') is False

    def test_resolve_env_default_uses_registered_default_when_unset(self):
        os.environ.pop('ENABLE_BILLING', None)
        assert FeatureFlagService.resolve_env_default('ENABLE_BILLING') is False

    def test_resolve_env_default_unregistered_key_is_false(self):
        assert FeatureFlagService.resolve_env_default('UNKNOWN_FLAG') is False

    @pytest.mark.asyncio
    async def test_missing_registered_flag_uses_default_when_unset(self, service):
        # No DB row; env unset -> registered default (False for ENABLE_BILLING).
        p1, p2 = _patch_store(flag=None, rules=[])
        with (
            p1,
            p2,
            patch.dict('os.environ', {}, clear=False),
        ):
            os.environ.pop('ENABLE_BILLING', None)
            assert await service.is_enabled('ENABLE_BILLING') is False

    @pytest.mark.asyncio
    async def test_missing_unregistered_flag_is_false(self, service):
        # Unknown flag with no DB row -> False (no env fallback).
        p1, p2 = _patch_store(flag=None, rules=[])
        with p1, p2:
            assert await service.is_enabled('UNKNOWN_FLAG') is False

    @pytest.mark.asyncio
    async def test_db_row_overrides_env_fallback(self, service):
        # A DB row exists and is disabled -> DB wins, env is ignored even when
        # the env var says true.
        p1, p2 = _patch_store(
            flag=_make_flag('ENABLE_BILLING', enabled=False), rules=[]
        )
        with (
            p1,
            p2,
            patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False),
        ):
            assert await service.is_enabled('ENABLE_BILLING') is False

    @pytest.mark.asyncio
    async def test_registered_default_true_when_unset(self, service):
        # A flag registered with default_bool=True returns True when the env var
        # is unset (allow all by default).
        FeatureFlagService.register_env_default(
            'ALLOW_BY_DEFAULT', 'ALLOW_BY_DEFAULT', True
        )
        try:
            p1, p2 = _patch_store(flag=None, rules=[])
            with (
                p1,
                p2,
                patch.dict('os.environ', {}, clear=False),
            ):
                os.environ.pop('ALLOW_BY_DEFAULT', None)
                assert await service.is_enabled('ALLOW_BY_DEFAULT') is True
        finally:
            # Clean up the global registration so it doesn't leak into other tests.
            from server.services.feature_flag_service import _ENV_FLAG_DEFAULTS

            _ENV_FLAG_DEFAULTS.pop('ALLOW_BY_DEFAULT', None)

    @pytest.mark.asyncio
    async def test_env_overrides_registered_default_true(self, service):
        # default_bool=True but env says false -> deny all.
        FeatureFlagService.register_env_default(
            'ALLOW_BY_DEFAULT', 'ALLOW_BY_DEFAULT', True
        )
        try:
            p1, p2 = _patch_store(flag=None, rules=[])
            with (
                p1,
                p2,
                patch.dict('os.environ', {'ALLOW_BY_DEFAULT': 'false'}, clear=False),
            ):
                assert await service.is_enabled('ALLOW_BY_DEFAULT') is False
        finally:
            from server.services.feature_flag_service import _ENV_FLAG_DEFAULTS

            _ENV_FLAG_DEFAULTS.pop('ALLOW_BY_DEFAULT', None)


class TestResolve:
    """Fault-tolerant single-flag resolution via ``resolve``.

    ``resolve`` is the standard single-flag access point: on success it
    passes through ``is_enabled``; on evaluation errors it falls back to the
    registered default (env var / default value) instead of raising.
    """

    @pytest.fixture(autouse=True)
    def _seed_enable_billing(self, _isolate_env_flag_defaults):
        FeatureFlagService.register_env_default(
            'ENABLE_BILLING', 'ENABLE_BILLING', False
        )

    @pytest.mark.asyncio
    async def test_passes_through_is_enabled(self, service):
        p1, p2 = _patch_store(flag=_make_flag('ENABLE_BILLING', enabled=True), rules=[])
        with p1, p2:
            assert await service.resolve('ENABLE_BILLING') is True

    @pytest.mark.asyncio
    async def test_falls_back_to_env_default_on_error(self, service):
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.get_flag',
                new_callable=AsyncMock,
                side_effect=RuntimeError('db down'),
            ),
            patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False),
        ):
            assert await service.resolve('ENABLE_BILLING') is True

    @pytest.mark.asyncio
    async def test_falls_back_to_false_for_unregistered_key_on_error(self, service):
        with patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            side_effect=RuntimeError('db down'),
        ):
            assert await service.resolve('UNREGISTERED') is False

    @pytest.mark.asyncio
    async def test_caller_default_applies_when_flag_has_no_row(self, service):
        # Arrange
        p1, p2 = _patch_store(flag=None, rules=[])

        # Act
        with p1, p2:
            result = await service.resolve('UNREGISTERED', default=True)

        # Assert
        assert result is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize('row_enabled', [True, False])
    async def test_db_row_wins_over_caller_default(self, service, row_enabled):
        # Arrange
        p1, p2 = _patch_store(
            flag=_make_flag('UNREGISTERED', enabled=row_enabled), rules=[]
        )

        # Act
        with p1, p2:
            result = await service.resolve('UNREGISTERED', default=not row_enabled)

        # Assert
        assert result is row_enabled

    @pytest.mark.asyncio
    async def test_falls_back_to_caller_default_on_error(self, service):
        # Arrange
        get_flag = patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            side_effect=RuntimeError('db down'),
        )

        # Act
        with get_flag:
            result = await service.resolve('UNREGISTERED', default=True)

        # Assert
        assert result is True


class TestIsSwitchedOn:
    """``is_switched_on`` reads only the flag's global switch.

    Its rules are ignored, so a flag that targets some organizations is on
    here although an anonymous ``is_enabled`` call answers False. A missing
    row and an evaluation error fall back like ``resolve``.
    """

    @pytest.fixture(autouse=True)
    def _seed_enable_billing(self, _isolate_env_flag_defaults):
        FeatureFlagService.register_env_default(
            'ENABLE_BILLING', 'ENABLE_BILLING', False
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('key', 'env', 'expected'),
        [
            ('UNREGISTERED', {}, False),
            ('ENABLE_BILLING', {}, False),
            ('ENABLE_BILLING', {'ENABLE_BILLING': 'true'}, True),
            ('ENABLE_BILLING', {'ENABLE_BILLING': '1'}, True),
        ],
    )
    async def test_no_row_falls_back_to_the_registered_default(
        self, service, key, env, expected
    ):
        # Arrange
        p1, p2 = _patch_store(flag=None, rules=[])

        # Act
        with p1, p2, patch.dict('os.environ', env):
            result = await service.is_switched_on(key)

        # Assert
        assert result is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'rules',
        [
            [],
            [_make_rule(FeatureFlagRuleEffect.INCLUDE, org_id='org1')],
        ],
        ids=['no-rules', 'include-rule'],
    )
    async def test_disabled_row_is_off_whatever_the_env(self, service, rules):
        # Arrange
        p1, p2 = _patch_store(
            flag=_make_flag('ENABLE_BILLING', enabled=False), rules=rules
        )

        # Act
        with p1, p2, patch.dict('os.environ', {'ENABLE_BILLING': 'true'}):
            result = await service.is_switched_on('ENABLE_BILLING')

        # Assert
        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'rules',
        [
            [],
            [_make_rule(FeatureFlagRuleEffect.INCLUDE, org_id='org1')],
            [
                _make_rule(FeatureFlagRuleEffect.INCLUDE, org_id='org1', rule_id=1),
                _make_rule(FeatureFlagRuleEffect.INCLUDE, user_id='u1', rule_id=2),
            ],
            [_make_rule(FeatureFlagRuleEffect.EXCLUDE, org_id='org1')],
        ],
        ids=['no-rules', 'org-include', 'org-and-user-include', 'org-exclude'],
    )
    async def test_enabled_row_is_on_whatever_its_rules(self, service, rules):
        # Arrange
        p1, p2 = _patch_store(flag=_make_flag('f', enabled=True), rules=rules)

        # Act
        with p1, p2:
            result = await service.is_switched_on('f')

        # Assert
        assert result is True

    @pytest.mark.asyncio
    async def test_targeted_flag_is_on_although_off_for_anonymous_callers(
        self, service
    ):
        # Arrange
        rules = [_make_rule(FeatureFlagRuleEffect.INCLUDE, org_id='org1')]
        p1, p2 = _patch_store(flag=_make_flag('f', enabled=True), rules=rules)

        # Act
        with p1, p2:
            anonymous = await service.resolve('f')
            switched_on = await service.is_switched_on('f')

        # Assert
        assert anonymous is False
        assert switched_on is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('key', 'env', 'expected'),
        [
            ('UNREGISTERED', {}, False),
            ('ENABLE_BILLING', {}, False),
            ('ENABLE_BILLING', {'ENABLE_BILLING': 'true'}, True),
        ],
    )
    async def test_load_error_falls_back_to_the_registered_default(
        self, service, key, env, expected
    ):
        # Arrange
        get_flag = patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            side_effect=RuntimeError('db down'),
        )

        # Act
        with get_flag, patch.dict('os.environ', env):
            result = await service.is_switched_on(key)

        # Assert
        assert result is expected


class TestGetGlobalFlagsEnvFallback:
    """Env-fallback flags with no DB row appear in the global set."""

    @pytest.fixture(autouse=True)
    def _seed_enable_billing(self, _isolate_env_flag_defaults):
        # Re-seed the built-in ENABLE_BILLING entry after the module autouse
        # fixture clears the registry.
        FeatureFlagService.register_env_default(
            'ENABLE_BILLING', 'ENABLE_BILLING', False
        )

    @pytest.mark.asyncio
    async def test_env_fallback_flag_absent_from_db_is_included(self, service):
        # ENABLE_BILLING has no DB row; env=true -> appears as global True.
        flags: list = []
        rules_by_key: dict = {}
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key.get(key, []),
            ),
            patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False),
        ):
            result = await service.get_global_flags()
        assert result.get('ENABLE_BILLING') is True

    @pytest.mark.asyncio
    async def test_env_fallback_flag_in_db_is_not_duplicated(self, service):
        # ENABLE_BILLING has a DB row (enabled=False) -> DB wins; the env
        # fallback is NOT layered on top.
        flags = [_make_flag('ENABLE_BILLING', enabled=False)]
        rules_by_key = {'ENABLE_BILLING': []}
        with (
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_flags',
                new_callable=AsyncMock,
                return_value=flags,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                side_effect=lambda key: rules_by_key[key],
            ),
            patch.dict('os.environ', {'ENABLE_BILLING': 'true'}, clear=False),
        ):
            result = await service.get_global_flags()
        # DB row disabled -> False, not overridden by env=true.
        assert result.get('ENABLE_BILLING') is False

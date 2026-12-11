"""Feature flag evaluation service.

Determines whether a flag is enabled for a given context, applying the
precedence: global switch -> exclude rules -> include rules -> percentage
rollout -> default. This mirrors the "whitelist beats blacklist" precedence of
``default_user_authorizer`` generalized to include/exclude + targeting.

Default flags (standard env-var migration pattern): ``_ENV_FLAG_DEFAULTS`` is
a registry of built-in defaults, each mapping a flag key to an (environment
variable, default value) pair. It is the starting point for both read paths:

* Listing (``get_global_flags``): the defaults are copied in first, then
  database rows are overlaid on top, so a flag resolves to its DB value once
  a row exists and to its env-var/default value before that.
* Single lookup (``is_enabled``): a flag with no database row falls back to
  its default entry (env var truthiness, or the registered default when the
  env var is unset); unregistered keys stay off.

To migrate an env-var toggle to a DB-managed flag, register it via
``register_env_default`` (or add it to ``_ENV_FLAG_DEFAULTS``). Callers:
``resolve`` is the fault-tolerant async entry point; ``resolve_env_default``
is the synchronous half for callers that cannot await ``is_enabled`` (module
import time, sync helpers).
"""

import hashlib
import logging
import os
from dataclasses import dataclass

from storage.feature_flag import FeatureFlag, FeatureFlagRule, FeatureFlagRuleEffect
from storage.feature_flag_store import FeatureFlagStore

logger = logging.getLogger(__name__)

# Cache TTL (seconds) for the per-flag read-path. A short in-memory cache keeps
# hot ``is_enabled`` checks off the database without making flag updates take
# minutes to propagate.
_DEFAULT_CACHE_TTL_SECONDS = 5

# Cache TTL (seconds) for the global-flags snapshot used by unauthenticated
# paths (e.g. the web-client config endpoint). Longer than the per-flag TTL
# because the global set is only the rule-less flags -- it changes rarely, the
# endpoint is called on every page load, and admin mutations call
# ``invalidate`` to drop the snapshot immediately. This caps the DB load at
# roughly one refresh per minute per worker process.
_DEFAULT_GLOBAL_CACHE_TTL_SECONDS = 60


@dataclass
class _EnvFlagDefault:
    """Default for a flag with no database row yet.

    Each registered flag (flag key -> this entry) resolves from the
    environment variable ``env_var`` (defaulting to ``default_bool`` when the
    env var is unset) until a ``FeatureFlag`` row exists; from then on the
    database is authoritative and the entry is ignored.
    """

    env_var: str
    default_bool: bool


# Default feature flags. Each entry maps flag_key -> (env_var_name,
# default_value); the env var is consulted only until a DB row exists for the
# key. To add a new built-in default, add it here or call
# ``FeatureFlagService.register_env_default`` at import time. Unregistered
# keys default to False when missing from the database.
_ENV_FLAG_DEFAULTS: dict[str, _EnvFlagDefault] = {
    'ENABLE_BILLING': _EnvFlagDefault('ENABLE_BILLING', False),
    'ENABLE_SERVICE_ACCOUNTS': _EnvFlagDefault('ENABLE_SERVICE_ACCOUNTS', False),
    'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS': _EnvFlagDefault(
        'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS', False
    ),
    'ENABLE_EXTERNAL_MCP': _EnvFlagDefault('ENABLE_EXTERNAL_MCP', False),
    # Super Admin Instance > People & Access > "Allow self-service organization
    # creation". The env var keeps working until a Super Admin saves the switch.
    'OPEN_ORG_CREATION_ENABLED': _EnvFlagDefault('OPEN_ORG_CREATION_ENABLED', False),
    # Read through ``is_self_service_org_creation_enabled``, which fails closed.
}


@dataclass
class _CacheEntry:
    flag: FeatureFlag | None
    rules: list[FeatureFlagRule]
    fetched_at: float


@dataclass
class _GlobalCacheEntry:
    """Cached snapshot of the global (rule-less) flags -> enabled map."""

    value: dict[str, bool]
    fetched_at: float


class FeatureFlagService:
    """Evaluates feature flags for a request context.

    The cache is process-local and time-based. The first miss for a flag key
    loads the flag + its matching rules from the DB; subsequent evaluations
    within the TTL reuse that snapshot. ``invalidate`` clears the cache (used
    by the admin REST endpoints after a mutation).
    """

    _cache: dict[str, _CacheEntry] = {}
    _global_cache: dict[str, _GlobalCacheEntry] = {}

    @classmethod
    def register_env_default(cls, key: str, env_var: str, default_bool: bool) -> None:
        """Register an env-var fallback for a flag key with no DB row.

        Lets callers (e.g. enterprise config bootstrap) declare additional
        env-backed flags beyond the built-in ``_ENV_FLAG_DEFAULTS``. Replaces
        any existing registration for ``key``. This is global state by design
        -- it is meant to be set once at process startup, before any request
        is served.
        """
        _ENV_FLAG_DEFAULTS[key] = _EnvFlagDefault(env_var, default_bool)

    @classmethod
    def resolve_env_default(cls, key: str) -> bool:
        """Resolve a flag's env-var fallback without touching the database.

        This is the synchronous half of the env-fallback pattern: callers that
        cannot await ``is_enabled`` (module import time, sync helpers) read the
        same env var with the same truthiness rules. Returns ``False`` for
        unregistered keys so the absence of a DB row never implicitly grants
        anything.
        """
        return _env_fallback(key)

    def __init__(
        self,
        cache_ttl_seconds: int = _DEFAULT_CACHE_TTL_SECONDS,
        global_cache_ttl_seconds: int = _DEFAULT_GLOBAL_CACHE_TTL_SECONDS,
    ) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._global_cache_ttl = global_cache_ttl_seconds

    def invalidate(self, key: str | None = None) -> None:
        """Drop a single flag (or all flags) from the cache."""
        if key is None:
            self._cache.clear()
            self._global_cache.clear()
        else:
            self._cache.pop(key, None)
            # A per-flag change may move it in/out of the global set, so drop
            # the global snapshot too; it is cheap to rebuild.
            self._global_cache.pop('snapshot', None)

    async def is_enabled(
        self,
        key: str,
        user_id: str | None = None,
        org_id: str | None = None,
        email: str | None = None,
        default: bool | None = None,
    ) -> bool:
        """Evaluate whether ``key`` is on for the given context.

        Precedence:
        1. Flag missing -> ``default`` when the caller gives one, else the
           env-var fallback if registered, else False. (Once a DB row exists
           the database is authoritative.)
        2. Flag globally disabled -> False.
        3. Any matching EXCLUDE rule -> False.
        4. Any matching INCLUDE rule -> True.
        5. A matching INCLUDE rule with a percentage bucket -> deterministic
           hash check; True if in bucket.
        6. Otherwise the flag's global ``enabled`` state (True if on with no
           rules at all; False if rules exist but none matched).
        """
        flag, all_rules = await self._load(key)
        if flag is None:
            # No DB row: the caller's default when given, else the env-var
            # default (allow-all / deny-all) for registered keys; unknown keys
            # stay off.
            return _env_fallback(key) if default is None else default
        if not flag.enabled:
            return False

        matching = [
            r for r in all_rules if _rule_matches_context(r, user_id, org_id, email)
        ]
        for rule in matching:
            if rule.effect == FeatureFlagRuleEffect.EXCLUDE.value:
                return False

        has_include = any(
            r.effect == FeatureFlagRuleEffect.INCLUDE.value for r in all_rules
        )
        for rule in matching:
            if rule.effect == FeatureFlagRuleEffect.INCLUDE.value:
                if rule.percentage is not None and user_id is not None:
                    if _in_percentage_bucket(key, user_id, rule.percentage):
                        return True
                    # In bucket-fail: this rule does not grant; continue.
                    continue
                # No user_id, or no percentage on this rule: the bucket check
                # is skipped and the include applies directly. This branch is
                # only reachable for rules whose targeting dimensions are all
                # NULL (a targeted rule cannot match an anonymous context).
                return True

        # No include rule granted the flag. If there are no include rules at
        # all, only excludes were in play and none matched, so the flag falls
        # back to its global enabled state. If include rules exist but none
        # matched, the flag is gated off for this context.
        if not has_include:
            return True
        return False

    async def resolve(
        self,
        key: str,
        user_id: str | None = None,
        org_id: str | None = None,
        email: str | None = None,
        default: bool | None = None,
    ) -> bool:
        """Fault-tolerant ``is_enabled``: falls back to the default flag entry.

        This is the standard single-flag access point for callers that must
        keep working when the database is unavailable: an evaluation error
        resolves to the registered default (env var / default value) instead
        of raising. Prefer ``is_enabled`` when a DB error should propagate
        (e.g. admin paths).

        ``default`` replaces the registered default, both when the flag has
        no database row and on an evaluation error. It is for a flag whose
        env value the caller already holds and one env var name cannot give.
        """
        try:
            return await self.is_enabled(
                key, user_id=user_id, org_id=org_id, email=email, default=default
            )
        except Exception:
            logger.exception(
                'Failed to evaluate feature flag %r; falling back to default', key
            )
            return _env_fallback(key) if default is None else default

    async def is_switched_on(self, key: str) -> bool:
        """Whether ``key`` has a database row whose global switch is on.

        Targeting rules are not evaluated: this is the Super Admin Instance
        boolean on its own. A flag gated by an organization allowlist (see
        ``is_org_allowlisted``) uses it for the Instance page toggle, which
        ``is_enabled`` without a context cannot answer once include rules
        exist. No row is off; there is no env-var fallback.
        """
        flag, _ = await self._load(key)
        return flag is not None and bool(flag.enabled)

    async def is_org_allowlisted(
        self, key: str, org_id: str, *, fresh: bool = False
    ) -> bool:
        """Whether ``org_id`` is on ``key``'s explicit organization allowlist.

        Stricter than ``is_enabled``: the flag's switch must be on AND an
        INCLUDE rule must name this org and nothing else (no user, email or
        percentage). A switch with no such rule admits no org, so turning the
        Instance boolean on never opens a beta to every organization. An
        EXCLUDE rule that matches the org wins. ``fresh`` skips the
        process-local cache, for paths that must not act on a value up to
        ``cache_ttl`` seconds old (granting a credential).
        """
        if fresh:
            flag = await FeatureFlagStore.get_flag(key)
            rules = await FeatureFlagStore.list_rules(key) if flag else []
        else:
            flag, rules = await self._load(key)
        return _org_allowlisted(flag, rules, org_id)

    async def allowlisted_org_ids(self, key: str) -> set[str]:
        """Every org ``is_org_allowlisted`` admits for ``key``, read uncached.

        Lower-cased org ids, as the rules store them or not. Raises on a
        database error, so a caller that revokes on this answer never revokes
        on a failed read.
        """
        flag = await FeatureFlagStore.get_flag(key)
        if flag is None or not flag.enabled:
            return set()
        rules = await FeatureFlagStore.list_rules(key)
        candidates = {
            rule.org_id.lower()
            for rule in rules
            if rule.effect == FeatureFlagRuleEffect.INCLUDE.value
            and _is_org_only_rule(rule)
            and rule.org_id
        }
        return {org for org in candidates if _org_allowlisted(flag, rules, org)}

    async def _load(self, key: str) -> tuple[FeatureFlag | None, list[FeatureFlagRule]]:
        import time

        now = time.monotonic()
        entry = self._cache.get(key)
        if entry is not None and (now - entry.fetched_at) < self._cache_ttl:
            return entry.flag, list(entry.rules)

        flag = await FeatureFlagStore.get_flag(key)
        if flag is None:
            self._cache[key] = _CacheEntry(None, [], now)
            return None, []

        all_rules = await FeatureFlagStore.list_rules(key)
        self._cache[key] = _CacheEntry(flag, all_rules, now)
        return flag, list(all_rules)

    async def get_global_flags(self) -> dict[str, bool]:
        """Return the subset of flags that are safe for an anonymous context.

        Only flags with **no rules at all** are returned: their value is the
        flag's global ``enabled`` switch, independent of any user/org/email
        targeting. Flags that carry rules (include or exclude) are inherently
        context-dependent and must NOT be exposed to unauthenticated callers
        such as the web-client config endpoint -- per-user excludes would
        otherwise leak "who is excluded" and per-user includes would leak
        targeting state.

        The result starts from the registered default flags
        (``_ENV_FLAG_DEFAULTS``), resolved from their env var / default value,
        and database rows for rule-less flags are overlaid on top -- so every
        registered default flag is always present, and first-class DB flags
        replace or remove the corresponding default entry.

        The result is cached for a longer TTL than ``is_enabled`` (default 60s)
        because the global set changes rarely and the web-client config
        endpoint is hit on every page load; admin mutations call
        ``invalidate`` to drop the snapshot immediately. Callers that need the
        per-user value for a targeted flag must use ``is_enabled`` with an
        explicit context.
        """
        import time

        now = time.monotonic()
        cached = self._global_cache.get('snapshot')
        if cached is not None and (now - cached.fetched_at) < self._global_cache_ttl:
            return dict(cached.value)

        flags = await FeatureFlagStore.list_flags()
        # Start from the default flag entries (env-var / default values);
        # database rows are then overlaid on top. Flag keys without defaults
        # only appear if a DB row exists.
        result: dict[str, bool] = {
            key: _env_fallback(key) for key in _ENV_FLAG_DEFAULTS
        }
        for flag in flags:
            rules = await FeatureFlagStore.list_rules(flag.key)
            if rules:
                # Targeted flags are never global; they must not overlay (nor
                # leave behind) a default entry for the same key.
                result.pop(flag.key, None)
                continue
            result[flag.key] = bool(flag.enabled)
        self._global_cache['snapshot'] = _GlobalCacheEntry(result, now)
        return dict(result)


def _env_fallback(key: str) -> bool:
    """Resolve a flag with no DB row from its registered env-var fallback.

    When the env var is set, its truthiness wins (``true``/``1`` -> allow-all,
    any other value -> deny-all). When the env var is unset, the registered
    ``default_bool`` is used. Unknown/unregistered keys return ``False`` so the
    absence of a DB row never implicitly grants anything.
    """
    entry = _ENV_FLAG_DEFAULTS.get(key)
    if entry is None:
        return False
    val = os.getenv(entry.env_var)
    if val is None:
        return entry.default_bool
    return val.lower() in ('true', '1')


def _is_org_only_rule(rule: FeatureFlagRule) -> bool:
    """A rule that targets one organization and no other dimension."""
    return (
        rule.org_id is not None
        and rule.user_id is None
        and rule.email_pattern is None
        and rule.percentage is None
    )


def _org_allowlisted(
    flag: FeatureFlag | None, rules: list[FeatureFlagRule], org_id: str
) -> bool:
    """Explicit-allowlist evaluation; see ``FeatureFlagService.is_org_allowlisted``."""
    if flag is None or not flag.enabled or not org_id:
        return False
    org = org_id.lower()
    for rule in rules:
        if rule.effect != FeatureFlagRuleEffect.EXCLUDE.value:
            continue
        # An org-only or fully blank exclude applies to this org; one that
        # also names a user or email cannot match an org-level question.
        if rule.user_id is not None or rule.email_pattern is not None:
            continue
        if rule.org_id is None or rule.org_id.lower() == org:
            return False
    return any(
        rule.effect == FeatureFlagRuleEffect.INCLUDE.value
        and _is_org_only_rule(rule)
        and (rule.org_id or '').lower() == org
        for rule in rules
    )


def _rule_matches_context(
    rule: FeatureFlagRule,
    user_id: str | None,
    org_id: str | None,
    email: str | None,
) -> bool:
    """Pure-Python mirror of the store's SQL match conditions.

    Used to re-filter cached rule lists without a DB round-trip.

    A populated rule dimension requires a populated context value to match:
    an anonymous context (no user/org/email) can only match fully-blank
    rules. This prevents a per-user exclude rule from silently excluding
    anonymous callers (and a per-user include from silently granting them),
    so only genuinely global flags reach unauthenticated paths such as the
    web-client config endpoint.
    """
    if rule.user_id is not None and user_id is None:
        return False
    if rule.org_id is not None and org_id is None:
        return False
    if rule.email_pattern is not None and email is None:
        return False
    if rule.user_id is not None and rule.user_id != user_id:
        return False
    if rule.org_id is not None and rule.org_id != org_id:
        return False
    if rule.email_pattern is not None and email is not None:
        if not _sql_like_match(rule.email_pattern, email):
            return False
    return True


def _sql_like_match(pattern: str, value: str) -> bool:
    """Case-insensitive SQL LIKE match: ``%`` = any sequence, ``_`` = one char."""
    import re

    # Escape regex specials, then translate SQL wildcards.
    parts = []
    for ch in pattern.lower():
        if ch == '%':
            parts.append('.*')
        elif ch == '_':
            parts.append('.')
        else:
            parts.append(re.escape(ch))
    regex = re.compile(''.join(parts), re.IGNORECASE)
    return regex.fullmatch(value.lower()) is not None


def _in_percentage_bucket(flag_key: str, user_id: str, percentage: float) -> bool:
    """Deterministic 0-100 bucket.

    Same (flag_key, user_id) always maps to the same bucket, so a user does
    not flicker in/out of a rollout across calls.
    """
    digest = hashlib.sha256(f'{flag_key}:{user_id}'.encode()).digest()
    bucket = int.from_bytes(digest[:4], 'big') % 100
    return bucket < percentage


# Module-level singleton for convenience.
feature_flag_service = FeatureFlagService()

# Super Admin Instance > People & Access > "Allow self-service organization
# creation". Registered in ``_ENV_FLAG_DEFAULTS`` with the env var of the same
# name as its default.
OPEN_ORG_CREATION_FLAG = 'OPEN_ORG_CREATION_ENABLED'


async def is_self_service_org_creation_enabled() -> bool:
    """Whether a caller without ``CREATE_ORGANIZATION`` may create an org.

    The single answer for ``POST /api/organizations`` and the web-client
    config. A saved switch wins, true or false; with no row the
    OPEN_ORG_CREATION_ENABLED env var applies (off when unset). It fails
    closed: unlike ``resolve``, a database error is off, never the env value,
    so an outage cannot re-open creation that a Super Admin turned off.
    """
    try:
        return await feature_flag_service.is_enabled(OPEN_ORG_CREATION_FLAG)
    except Exception:
        logger.exception(
            'Failed to evaluate %r; self-service organization creation is off',
            OPEN_ORG_CREATION_FLAG,
        )
        return False

"""Reads and writes of private sandbox spec access. See storage.sandbox_spec_access."""

from dataclasses import dataclass
from typing import Iterable
from uuid import UUID

from sqlalchemy import JSON, String, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from storage.org import Org
from storage.sandbox_spec_access import (
    StoredSandboxSpecAccess,
    StoredSandboxSpecOrgGrant,
)

# Serialize administrative policy changes across API replicas.
_SPEC_POLICY_LOCK_NAMESPACE = 0x53425350


async def lock_spec_policy_changes(session: AsyncSession) -> None:
    await session.execute(
        select(func.pg_advisory_xact_lock(_SPEC_POLICY_LOCK_NAMESPACE, 0))
    )


@dataclass(frozen=True)
class SandboxSpecAccessRule:
    sandbox_name: str
    is_private: bool
    org_ids: tuple[UUID, ...]


async def filter_accessible(
    session: AsyncSession, spec_names: Iterable[str], org_id: UUID | None
) -> set[str]:
    """Return the given spec names that ``org_id`` may use.

    A spec is accessible if it is public, or private and granted to the org.
    """
    names = set(spec_names)
    if not names:
        return set()
    private = set(
        (
            await session.execute(
                select(StoredSandboxSpecAccess.sandbox_name).where(
                    StoredSandboxSpecAccess.sandbox_name.in_(names),
                    StoredSandboxSpecAccess.is_private.is_(True),
                )
            )
        ).scalars()
    )
    if not private or org_id is None:
        return names - private
    granted = set(
        (
            await session.execute(
                select(StoredSandboxSpecOrgGrant.sandbox_name).where(
                    StoredSandboxSpecOrgGrant.sandbox_name.in_(private),
                    StoredSandboxSpecOrgGrant.org_id == org_id,
                )
            )
        ).scalars()
    )
    return (names - private) | granted


async def get_org_default_spec_name(session: AsyncSession, org_id: UUID) -> str | None:
    return (await get_org_spec_policy(session, org_id)).default


@dataclass(frozen=True)
class OrgSandboxSpecPolicy:
    """What an Org Admin saved for the org's new sandboxes (OHE-4441).

    ``allowed`` narrows the specs the org is granted; None means no allowlist
    was saved and every granted spec is allowed. ``default`` is the spec a
    launch that names none starts on.
    """

    allowed: frozenset[str] | None
    default: str | None


class SandboxSpecPolicyError(ValueError):
    """A policy that names a spec the org may not use, or is inconsistent."""


async def get_org_spec_policy(
    session: AsyncSession, org_id: UUID
) -> OrgSandboxSpecPolicy:
    row = (
        await session.execute(
            select(Org.allowed_sandbox_spec_names, Org.default_sandbox_spec_name).where(
                Org.id == org_id
            )
        )
    ).one_or_none()
    if row is None:
        return OrgSandboxSpecPolicy(allowed=None, default=None)
    allowed, default = row
    return OrgSandboxSpecPolicy(
        allowed=None if allowed is None else frozenset(allowed), default=default
    )


async def filter_allowed(
    session: AsyncSession,
    spec_names: Iterable[str],
    org_id: UUID | None,
    *,
    policy_keys: dict[str, str] | None = None,
) -> set[str]:
    """Return the given spec names ``org_id``'s new sandboxes may use.

    The specs it is granted (``filter_accessible``), narrowed by the allowlist
    its admins saved, if any. This is the one rule every launch path applies.
    """
    accessible = await filter_accessible(session, spec_names, org_id)
    if org_id is None or not accessible:
        return accessible
    policy = await get_org_spec_policy(session, org_id)
    if policy.allowed is None:
        return accessible
    if policy_keys is None:
        return accessible & policy.allowed
    return {
        name
        for name in accessible
        if name in policy.allowed or policy_keys.get(name) in policy.allowed
    }


async def save_org_spec_policy(
    session: AsyncSession,
    org_id: UUID,
    allowed: Iterable[str] | None,
    default: str | None,
    offered: Iterable[str],
    *,
    policy_keys: dict[str, str] | None = None,
) -> OrgSandboxSpecPolicy:
    """Validate and save an org's allowlist and default together.

    ``offered`` is the specs the deployment offers. Every name saved must be
    one of them and granted to the org. A saved allowlist is never empty and
    must hold the default, so a launch never has to guess. ``allowed=None``
    removes the allowlist; the default may then be any granted spec, or None.

    The advisory lock serializes saves with grant changes, and the org row
    is locked while its policy changes. The caller commits.
    """
    await lock_spec_policy_changes(session)
    org = (
        await session.execute(select(Org).where(Org.id == org_id).with_for_update())
    ).scalar_one_or_none()
    if org is None:
        raise SandboxSpecPolicyError('Organization not found')
    names = None if allowed is None else sorted(set(allowed))
    if names is not None and not names:
        raise SandboxSpecPolicyError('Allow at least one sandbox spec.')
    requested = set(names or ()) | ({default} if default else set())
    eligible = await filter_accessible(session, requested & set(offered), org_id)
    unavailable = sorted(requested - eligible)
    if unavailable:
        raise SandboxSpecPolicyError(
            'Sandbox specs not available to this organization: '
            + ', '.join(unavailable)
        )
    if names is not None:
        if not default:
            raise SandboxSpecPolicyError(
                'Choose a default sandbox spec from the allowed ones.'
            )
        if default not in names:
            raise SandboxSpecPolicyError(
                f'The default sandbox spec "{default}" must be allowed.'
            )
    if policy_keys:
        if names is not None:
            names = sorted({policy_keys.get(name, name) for name in names})
        if default is not None:
            default = policy_keys.get(default, default)
    org.allowed_sandbox_spec_names = names
    org.default_sandbox_spec_name = default or None
    await session.flush()
    return OrgSandboxSpecPolicy(
        allowed=None if names is None else frozenset(names),
        default=default or None,
    )


async def get_org_names(
    session: AsyncSession, org_ids: Iterable[UUID]
) -> dict[UUID, str]:
    ids = set(org_ids)
    if not ids:
        return {}
    rows = await session.execute(select(Org.id, Org.name).where(Org.id.in_(ids)))
    return {org_id: name for org_id, name in rows.all()}


async def list_rules(session: AsyncSession) -> list[SandboxSpecAccessRule]:
    grants: dict[str, list[UUID]] = {}
    for name, org_id in (
        await session.execute(
            select(
                StoredSandboxSpecOrgGrant.sandbox_name, StoredSandboxSpecOrgGrant.org_id
            ).order_by(StoredSandboxSpecOrgGrant.org_id)
        )
    ).all():
        grants.setdefault(name, []).append(org_id)
    access_rows = (
        (
            await session.execute(
                select(StoredSandboxSpecAccess).order_by(
                    StoredSandboxSpecAccess.sandbox_name
                )
            )
        )
        .scalars()
        .all()
    )
    return [
        SandboxSpecAccessRule(
            sandbox_name=row.sandbox_name,
            is_private=row.is_private,
            org_ids=tuple(grants.get(row.sandbox_name, [])),
        )
        for row in access_rows
    ]


async def _prune_org_policies(
    session: AsyncSession, sandbox_name: str, keep_for: set[UUID]
) -> None:
    # PostgreSQL's JSONB operators find and remove string array entries.
    # An array pruned to [] stays restrictive. NULL still means unrestricted.
    names = cast(Org.allowed_sandbox_spec_names, JSONB)
    name = cast(sandbox_name, String)
    contains_name = names.bool_op('?')(name)
    is_default = Org.default_sandbox_spec_name == sandbox_name
    await session.execute(
        update(Org)
        .where(Org.id.not_in(keep_for), or_(contains_name, is_default))
        .values(
            allowed_sandbox_spec_names=case(
                (contains_name, cast(names.op('-')(name), JSON)),
                else_=Org.allowed_sandbox_spec_names,
            ),
            default_sandbox_spec_name=case(
                (is_default, None), else_=Org.default_sandbox_spec_name
            ),
        )
        .execution_options(synchronize_session='fetch')
    )


async def reset_org_spec_policy(session: AsyncSession, org_id: UUID) -> bool:
    """Restore defaults and access to all currently granted specs."""
    await lock_spec_policy_changes(session)
    result = await session.execute(
        update(Org)
        .where(Org.id == org_id)
        .values(allowed_sandbox_spec_names=None, default_sandbox_spec_name=None)
        .returning(Org.id)
    )
    return result.scalar_one_or_none() is not None


async def set_rule(
    session: AsyncSession, sandbox_name: str, is_private: bool, org_ids: Iterable[UUID]
) -> None:
    """Replace the access rule of a spec. A public spec keeps no grants.

    An org that loses access also loses any saved choice for that spec.
    """
    await lock_spec_policy_changes(session)
    org_ids = set(org_ids)
    if is_private:
        await _prune_org_policies(session, sandbox_name, keep_for=org_ids)
    await session.execute(
        delete(StoredSandboxSpecOrgGrant).where(
            StoredSandboxSpecOrgGrant.sandbox_name == sandbox_name
        )
    )
    if not is_private:
        await session.execute(
            delete(StoredSandboxSpecAccess).where(
                StoredSandboxSpecAccess.sandbox_name == sandbox_name
            )
        )
        return
    existing = await session.get(StoredSandboxSpecAccess, sandbox_name)
    if existing is None:
        session.add(StoredSandboxSpecAccess(sandbox_name=sandbox_name, is_private=True))
        await session.flush()
    session.add_all(
        StoredSandboxSpecOrgGrant(sandbox_name=sandbox_name, org_id=org_id)
        for org_id in org_ids
    )


async def delete_rule(session: AsyncSession, sandbox_name: str) -> None:
    """Forget a spec, e.g. when its warm runtime config is deleted.

    Grants go with it through ON DELETE CASCADE.
    """
    await lock_spec_policy_changes(session)
    await _prune_org_policies(session, sandbox_name, keep_for=set())
    await session.execute(
        delete(StoredSandboxSpecAccess).where(
            StoredSandboxSpecAccess.sandbox_name == sandbox_name
        )
    )

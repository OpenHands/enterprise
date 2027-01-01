"""Store for the opt-in customer gateway. The only reads are masked metadata and
the relay's per-request resolution; no API or CLI path returns a customer key."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from server.llm_gateway.contract import CustomerGatewayDenied, MemberResolution
from storage.customer_gateway import (
    CustomerGatewayMemberCredential,
    CustomerGatewayOrgConfig,
)
from storage.database import a_session_maker
from storage.encrypt_utils import decrypt_value, encrypt_value
from storage.gateway_config import StoredGatewayConfig
from storage.org_member import OrgMember
from storage.user import ACCOUNT_TYPE_HUMAN, User

audit_logger = logging.getLogger('customer_gateway.audit')


@dataclass(frozen=True)
class OrgGateway:
    org_id: UUID
    gateway_id: str
    config: dict[str, Any]
    enabled_since: datetime | None = None
    kind: str = field(kw_only=True)


@dataclass(frozen=True)
class GatewaySaved:
    gateway_id: str
    # Members' keys deleted because the gateway moved to another origin.
    member_keys_removed: int = 0


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _audit(event: str, actor: str, **fields: Any) -> None:
    audit_logger.info(
        'customer_gateway_audit',
        extra={
            'event': event,
            'actor': actor,
            **{k: str(v) for k, v in fields.items()},
        },
    )


class MemberKeysAtRisk(Exception):
    """A new gateway host would receive keys saved for the old one."""

    def __init__(self, count: int):
        super().__init__(f'{count} member keys are saved for the old gateway host')
        self.count = count


def gateway_origin(base_url: str) -> tuple[str, str, int | None]:
    """Scheme, host and port: where the relay sends members' keys. A path change
    keeps the keys on the same server; an origin change does not."""
    url = urlsplit(base_url)
    port = url.port or {'https': 443, 'http': 80}.get(url.scheme)
    return url.scheme, url.hostname or '', port


def _require_active_user(is_disabled: bool, deletion_pending: bool) -> None:
    # Same user conditions as server.auth.saas_user_auth._require_active_user, checked on
    # every mint and every relay request, so a disable takes effect before token expiry.
    if is_disabled or deletion_pending:
        raise CustomerGatewayDenied('user_inactive')


async def _org_row(org_id: UUID) -> StoredGatewayConfig | None:
    table = StoredGatewayConfig
    async with a_session_maker() as session:
        return (
            await session.execute(select(table).where(table.org_id == org_id))
        ).scalar_one_or_none()


def _org_gateway(org_id: UUID, row: StoredGatewayConfig) -> OrgGateway:
    return OrgGateway(
        org_id, row.gateway_id, dict(row.config), row.enabled_since, kind=row.kind
    )


class CustomerGatewayStore:
    @staticmethod
    async def get_org_gateway(org_id: UUID) -> OrgGateway | None:
        """The org's stored config regardless of ``enabled``, for operator tooling
        (e.g. validating ``set-key --models`` against the catalog) that must work
        whether or not the gateway is currently on."""
        row = await _org_row(org_id)
        return None if row is None else _org_gateway(org_id, row)

    @staticmethod
    async def org_gateway_status(org_id: UUID) -> dict[str, Any] | None:
        """The org's stored gateway with its switch and audit fields, for admin reads.
        ``config`` is unredacted; callers redact it before it leaves the server."""
        row = await _org_row(org_id)
        if row is None:
            return None
        return {
            'gateway_id': row.gateway_id,
            'kind': row.kind,
            'config': dict(row.config),
            'enabled': row.enabled,
            'enabled_since': row.enabled_since,
            'updated_by': row.updated_by,
            'updated_at': row.updated_at,
        }

    @staticmethod
    async def get_enabled_org_gateway(org_id: UUID) -> OrgGateway | None:
        row = await _org_row(org_id)
        return None if row is None or not row.enabled else _org_gateway(org_id, row)

    @staticmethod
    async def set_org_gateway(
        org_id: UUID,
        new_gateway_id: str,
        config: dict[str, Any],
        enabled: bool,
        actor: str,
        *,
        remove_member_keys: bool = False,
    ) -> GatewaySaved:
        """Insert or update the org's gateway. Returns its ``gateway_id`` and how many
        members' keys were removed.

        ``new_gateway_id`` names a new row only. An existing row keeps its id, because
        inference tokens carry it and changing it ends every running conversation.

        Members' keys are tied to the gateway origin (``gateway_origin``) they were
        saved for: the relay would send them to a new one. So an origin change clears
        them in the same transaction, which needs ``remove_member_keys``; without it,
        ``MemberKeysAtRisk`` is raised and nothing changes.

        Clearing keeps each member's row, so ``enabled`` survives the move and the next
        key saved for them does not re-enable a disabled member. It also bumps
        ``policy_version``, so inference tokens issued before the move, and any revoked
        before it, stay dead once a new key is saved.
        """
        values = dict(
            org_id=org_id,
            kind='openai_compatible',
            config=config,
            enabled=enabled,
            updated_by=actor,
        )
        table = StoredGatewayConfig
        stmt = insert(table).values(
            **values,
            gateway_id=new_gateway_id,
            enabled_since=func.now() if enabled else None,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=['org_id'],
            set_={
                **{k: v for k, v in values.items() if k != 'org_id'},
                'updated_at': func.now(),
                'enabled_since': case(
                    (~stmt.excluded.enabled, None),
                    (~table.enabled, func.now()),
                    else_=table.enabled_since,
                ),
            },
        ).returning(table.gateway_id, table.enabled_since)
        # Code from before migration 242 reads only the legacy table, so it must stay
        # identical until dropped; otherwise a rollback re-enables a disabled gateway.
        legacy = CustomerGatewayOrgConfig
        legacy_values = dict(profile=config, enabled=enabled, updated_by=actor)
        cred = CustomerGatewayMemberCredential
        removed = 0
        async with a_session_maker() as session:
            # Locked, so a key saved concurrently for the old origin waits for this
            # change and is then refused (set_member_credential's gateway_base_url).
            old = (
                await session.execute(
                    select(table.config).where(table.org_id == org_id).with_for_update()
                )
            ).scalar_one_or_none()
            if old is not None and gateway_origin(old['base_url']) != gateway_origin(
                config['base_url']
            ):
                keyed = (cred.org_id == org_id) & cred.ciphertext.is_not(None)
                held = (
                    await session.execute(select(func.count()).where(keyed))
                ).scalar_one()
                if held and not remove_member_keys:
                    raise MemberKeysAtRisk(held)
                await session.execute(
                    update(cred)
                    .where(keyed)
                    .values(
                        ciphertext=None,
                        fingerprint=None,
                        last_validated_at=None,
                        policy_version=cred.policy_version + 1,
                        updated_by=actor,
                        updated_at=func.now(),
                    )
                )
                removed = held
            gateway_id, enabled_since = (await session.execute(upsert)).one()
            legacy_values['gateway_id'] = gateway_id
            legacy_stmt = insert(legacy).values(
                org_id=org_id, enabled_since=enabled_since, **legacy_values
            )
            await session.execute(
                legacy_stmt.on_conflict_do_update(
                    index_elements=['org_id'],
                    set_={
                        **legacy_values,
                        'enabled_since': enabled_since,
                        'updated_at': func.now(),
                    },
                )
            )
            await session.commit()
        _audit(
            'org_gateway_set',
            actor,
            org_id=org_id,
            gateway_id=gateway_id,
            enabled=enabled,
            member_keys_removed=removed,
        )
        return GatewaySaved(gateway_id, removed)

    @staticmethod
    async def require_key_holder(org_id: UUID, user_id: UUID) -> None:
        """Raise ``CustomerGatewayDenied`` unless the user is an active human member
        of the org, the only principals that may hold a gateway key."""
        async with a_session_maker() as session:
            user = (
                await session.execute(
                    select(
                        User.account_type,
                        User.is_disabled,
                        User.deletion_pending,
                        OrgMember.user_id.label('member_id'),
                        OrgMember.status.label('member_status'),
                    )
                    .outerjoin(
                        OrgMember,
                        (OrgMember.user_id == User.id) & (OrgMember.org_id == org_id),
                    )
                    .where(User.id == user_id)
                )
            ).first()
        # Explicit, operator-readable denial; the composite FK to org_member still
        # enforces membership at insert time.
        if user is None or user.member_id is None:
            raise CustomerGatewayDenied('not_a_member')
        # The relay's rule (_load): an invited or removed member cannot use a key.
        if user.member_status not in ('active', None):
            raise CustomerGatewayDenied('membership_inactive')
        if user.account_type != ACCOUNT_TYPE_HUMAN:
            raise CustomerGatewayDenied('service_account')
        _require_active_user(user.is_disabled, user.deletion_pending)

    @staticmethod
    async def set_member_credential(
        org_id: UUID,
        user_id: UUID,
        key: str,
        allowed_models: list[str],
        actor: str,
        *,
        validated: bool = False,
        gateway_base_url: str | None = None,
    ) -> int:
        """Insert or atomically rotate one member's key; identity stays (org_id, user_id).

        ``validated`` says the gateway accepted this key just now. A key saved without
        that check clears ``last_validated_at``, since the earlier check was of another key.

        ``gateway_base_url`` is the gateway the key was entered (and checked) for. The
        write is refused with ``gateway_changed`` if the org's gateway has moved to
        another origin since, so the key never goes to a host it was not meant for.
        """
        if not key.strip():
            raise ValueError('empty key')
        await CustomerGatewayStore.require_key_holder(org_id, user_id)
        fp = fingerprint(key)
        table = CustomerGatewayMemberCredential
        stmt = insert(table).values(
            org_id=org_id,
            user_id=user_id,
            ciphertext=encrypt_value(key),
            fingerprint=fp,
            allowed_models=sorted(set(allowed_models)),
            updated_by=actor,
            last_validated_at=func.now() if validated else None,
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=['org_id', 'user_id'],
            set_={
                'ciphertext': stmt.excluded.ciphertext,
                'fingerprint': stmt.excluded.fingerprint,
                'allowed_models': stmt.excluded.allowed_models,
                'credential_version': table.credential_version + 1,
                'updated_by': actor,
                'updated_at': func.now(),
                'last_validated_at': stmt.excluded.last_validated_at,
            },
        ).returning(table.credential_version)
        async with a_session_maker() as session:
            if gateway_base_url is not None:
                # Shares the lock set_org_gateway takes, so an origin change and this
                # write run one after the other.
                current = (
                    await session.execute(
                        select(StoredGatewayConfig.config)
                        .where(StoredGatewayConfig.org_id == org_id)
                        .with_for_update(read=True)
                    )
                ).scalar_one_or_none()
                if current is None or gateway_origin(
                    current['base_url']
                ) != gateway_origin(gateway_base_url):
                    raise CustomerGatewayDenied('gateway_changed')
            version = (await session.execute(upsert)).scalar_one()
            await session.commit()
        _audit(
            'member_credential_set',
            actor,
            org_id=org_id,
            user_id=user_id,
            fingerprint=fp,
            credential_version=version,
            validated=validated,
        )
        return version

    @staticmethod
    async def set_member_enabled(
        org_id: UUID, user_id: UUID, enabled: bool, actor: str
    ) -> int:
        """Disabling bumps policy_version so every outstanding inference token dies.

        Enabling leaves it alone: the disable already revoked the old tokens, and
        enabling a key that is already on must not end its member's conversations."""
        table = CustomerGatewayMemberCredential
        stmt = (
            update(table)
            .where(table.org_id == org_id, table.user_id == user_id)
            .values(
                enabled=enabled,
                policy_version=table.policy_version + (0 if enabled else 1),
                updated_by=actor,
                updated_at=func.now(),
            )
            .returning(table.policy_version)
        )
        async with a_session_maker() as session:
            version = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
        if version is None:
            raise CustomerGatewayDenied('no_credential')
        _audit(
            'member_enabled_set',
            actor,
            org_id=org_id,
            user_id=user_id,
            enabled=enabled,
            policy_version=version,
        )
        return version

    @staticmethod
    async def delete_member_credential(org_id: UUID, user_id: UUID, actor: str) -> None:
        """Remove one member's key. The relay finds no credential on the member's next
        request, so outstanding inference tokens stop working at once."""
        table = CustomerGatewayMemberCredential
        stmt = (
            delete(table)
            .where(table.org_id == org_id, table.user_id == user_id)
            .returning(table.fingerprint, table.user_id)
        )
        async with a_session_maker() as session:
            removed = (await session.execute(stmt)).first()
            await session.commit()
        if removed is None:
            raise CustomerGatewayDenied('no_credential')
        _audit(
            'member_credential_removed',
            actor,
            org_id=org_id,
            user_id=user_id,
            fingerprint=removed.fingerprint,
        )

    @staticmethod
    async def member_ids_by_email(
        org_id: UUID, emails: list[str]
    ) -> dict[str, list[UUID]]:
        """The org's members for each normalized email. ``User.email`` is not unique,
        so an email can name more than one member; callers refuse those."""
        wanted = {e.lower().strip() for e in emails if e.strip()}
        if not wanted:
            return {}
        query = (
            select(func.lower(User.email), User.id)
            .join(
                OrgMember,
                (OrgMember.user_id == User.id) & (OrgMember.org_id == org_id),
            )
            .where(func.lower(User.email).in_(wanted))
            .order_by(User.id)
        )
        found: dict[str, list[UUID]] = {}
        async with a_session_maker() as session:
            for email, user_id in await session.execute(query):
                found.setdefault(email, []).append(user_id)
        return found

    @staticmethod
    async def masked_status(
        org_id: UUID, user_id: UUID | None = None
    ) -> list[dict[str, Any]]:
        """Masked status per member, or only ``user_id``'s when given.

        A member whose key a gateway host move cleared is listed with ``fingerprint``
        None, so the admin can see who needs a new key.
        """
        table = CustomerGatewayMemberCredential
        query = (
            select(
                table.user_id,
                User.email,
                table.fingerprint,
                table.credential_version,
                table.policy_version,
                table.allowed_models,
                table.enabled,
                table.last_validated_at,
            )
            .outerjoin(User, User.id == table.user_id)
            .where(table.org_id == org_id)
            .order_by(User.email, table.user_id)
        )
        if user_id is not None:
            query = query.where(table.user_id == user_id)
        async with a_session_maker() as session:
            rows = await session.execute(query)
            return [dict(r._mapping) for r in rows]

    @staticmethod
    async def current_policy_version(org_id: UUID, user_id: UUID) -> int:
        """For token minting: requires an active member with an enabled credential."""
        res = await CustomerGatewayStore._load(org_id, user_id)
        return res.policy_version

    @staticmethod
    async def current_allowed_models(org_id: UUID, user_id: UUID) -> frozenset[str]:
        """The member's granted aliases under the same checks as token minting."""
        res = await CustomerGatewayStore._load(org_id, user_id)
        return res.allowed_models

    @staticmethod
    async def resolve(
        org_id: UUID, user_id: UUID, policy_version: int
    ) -> MemberResolution:
        res = await CustomerGatewayStore._load(org_id, user_id)
        if res.policy_version != policy_version:
            raise CustomerGatewayDenied('token_revoked')
        return res

    @staticmethod
    async def _load(org_id: UUID, user_id: UUID) -> MemberResolution:
        table = CustomerGatewayMemberCredential
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        table,
                        OrgMember.status,
                        User.account_type,
                        User.is_disabled,
                        User.deletion_pending,
                    )
                    .join(
                        OrgMember,
                        (OrgMember.org_id == table.org_id)
                        & (OrgMember.user_id == table.user_id),
                    )
                    .join(User, User.id == table.user_id)
                    .where(table.org_id == org_id, table.user_id == user_id)
                )
            ).first()
        if row is None:
            raise CustomerGatewayDenied('no_credential')
        cred, member_status, account_type, is_disabled, deletion_pending = row
        ciphertext, fp = cred.ciphertext, cred.fingerprint
        # A row whose key a gateway host move cleared gives no access either.
        if ciphertext is None or fp is None:
            raise CustomerGatewayDenied('no_credential')
        # Principal from the user row, never from a caller-supplied launch trigger.
        if account_type != ACCOUNT_TYPE_HUMAN:
            raise CustomerGatewayDenied('service_account')
        _require_active_user(is_disabled, deletion_pending)
        # Native states: active, inactive, invited, disabled. NULL is legacy active:
        # OrgMemberStore.add_user_to_org defaults status to None for real members.
        if member_status not in ('active', None):
            raise CustomerGatewayDenied('membership_inactive')
        if not cred.enabled:
            raise CustomerGatewayDenied('credential_disabled')
        return MemberResolution(
            upstream_key=decrypt_value(ciphertext),
            fingerprint=fp,
            credential_version=cred.credential_version,
            policy_version=cred.policy_version,
            allowed_models=frozenset(cred.allowed_models),
        )

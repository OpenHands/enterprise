"""Store for the one-row ``instance_settings`` table."""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from storage.database import a_session_maker
from storage.encrypt_utils import decrypt_value, encrypt_value
from storage.instance_settings import InstanceSettings

# How many days audit events are kept until a Super Admin saves another value.
DEFAULT_AUDIT_LOG_RETENTION_DAYS = 365

# The resolver label until ``OH_RESOLVER_LABEL`` seeds another or a Super Admin
# saves one.
DEFAULT_RESOLVER_LABEL = 'openhands'


class SavedLicense(NamedTuple):
    """The license a Super Admin saved. At most one of the two is set."""

    license_key: str | None = None
    # An offline license file's contents.
    offline_license: str | None = None


class LicenseCheckRecord(NamedTuple):
    """The last license check with Customer Center, by any replica."""

    checked_at: datetime | None = None
    succeeded: bool | None = None


class InstanceSettingsStore:
    @staticmethod
    async def get_or_create_instance_id() -> UUID:
        """This install's instance ID, created the first time it is asked for.

        Every replica shares the database, so they all get the same ID, and it
        never changes once set. When replicas race to create it, the first
        write wins and the others read it back. The row is created if it does
        not exist yet; the first-user insert in ``UserStore`` fills in its own
        columns on an existing row, so creating it here first is safe.
        """
        async with a_session_maker() as session:
            instance_id = await session.scalar(
                select(InstanceSettings.instance_id).where(InstanceSettings.id == 1)
            )
            if instance_id is not None:
                return instance_id

            stmt = insert(InstanceSettings).values(id=1, instance_id=uuid4())
            # The WHERE makes this a no-op when another replica got there
            # first, so RETURNING gives no row and the winner's ID is read below.
            created = await session.scalar(
                stmt.on_conflict_do_update(
                    index_elements=[InstanceSettings.id],
                    set_={'instance_id': stmt.excluded.instance_id},
                    where=InstanceSettings.instance_id.is_(None),
                ).returning(InstanceSettings.instance_id)
            )
            if created is None:
                created = await session.scalar(
                    select(InstanceSettings.instance_id).where(InstanceSettings.id == 1)
                )
            await session.commit()
        if created is None:
            raise RuntimeError('instance_settings has no instance_id after upsert')
        return created

    @staticmethod
    async def get_license() -> SavedLicense:
        """The license a Super Admin saved, or an empty one."""
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        InstanceSettings.license_key, InstanceSettings.offline_license
                    ).where(InstanceSettings.id == 1)
                )
            ).one_or_none()
        if row is None:
            return SavedLicense()
        return SavedLicense(
            license_key=decrypt_value(row.license_key) if row.license_key else None,
            offline_license=decrypt_value(row.offline_license)
            if row.offline_license
            else None,
        )

    @staticmethod
    async def save_license(
        *, license_key: str | None = None, offline_license: str | None = None
    ) -> None:
        """Save a license in place of the one saved before.

        Pass a license key or an offline license file's contents. The row is
        created if it does not exist yet.
        """
        values = {
            'license_key': encrypt_value(license_key) if license_key else None,
            'offline_license': encrypt_value(offline_license)
            if offline_license
            else None,
            # The last check was for the license saved before.
            'license_last_checked_at': None,
            'license_last_check_succeeded': None,
        }
        async with a_session_maker() as session:
            await session.execute(
                insert(InstanceSettings)
                .values(id=1, **values)
                .on_conflict_do_update(
                    index_elements=[InstanceSettings.id], set_=values
                )
            )
            await session.commit()

    @staticmethod
    async def get_license_check() -> LicenseCheckRecord:
        """The last license check by any replica, or an empty record."""
        async with a_session_maker() as session:
            row = (
                await session.execute(
                    select(
                        InstanceSettings.license_last_checked_at,
                        InstanceSettings.license_last_check_succeeded,
                    ).where(InstanceSettings.id == 1)
                )
            ).one_or_none()
        if row is None:
            return LicenseCheckRecord()
        return LicenseCheckRecord(
            row.license_last_checked_at, row.license_last_check_succeeded
        )

    @staticmethod
    async def record_license_check(checked_at: datetime, succeeded: bool) -> None:
        """Record a license check, so every replica reports the same last check.

        The row is created if it does not exist yet.
        """
        values = {
            'license_last_checked_at': checked_at,
            'license_last_check_succeeded': succeeded,
        }
        async with a_session_maker() as session:
            await session.execute(
                insert(InstanceSettings)
                .values(id=1, **values)
                .on_conflict_do_update(
                    index_elements=[InstanceSettings.id], set_=values
                )
            )
            await session.commit()

    @staticmethod
    async def get_audit_log_retention_days() -> int:
        """How many days audit events are kept: the saved value, or the default."""
        async with a_session_maker() as session:
            days = await session.scalar(
                select(InstanceSettings.audit_log_retention_days).where(
                    InstanceSettings.id == 1
                )
            )
        return days if days is not None else DEFAULT_AUDIT_LOG_RETENTION_DAYS

    @staticmethod
    async def replace_audit_log_retention_days(days: int) -> int:
        """Save how many days audit events are kept and return the value replaced.

        The row is created if it does not exist yet, then locked while it is
        read and written. Concurrent saves therefore run one after another,
        and each returns what the save before it stored.
        """
        async with a_session_maker() as session:
            await session.execute(
                insert(InstanceSettings)
                .values(id=1)
                .on_conflict_do_nothing(index_elements=[InstanceSettings.id])
            )
            replaced = await session.scalar(
                select(InstanceSettings.audit_log_retention_days)
                .where(InstanceSettings.id == 1)
                .with_for_update()
            )
            await session.execute(
                update(InstanceSettings)
                .where(InstanceSettings.id == 1)
                .values(audit_log_retention_days=days)
            )
            await session.commit()
        return replaced if replaced is not None else DEFAULT_AUDIT_LOG_RETENTION_DAYS

    @staticmethod
    async def get_resolver_label() -> str:
        """The issue label that starts the resolver: the saved one, or the default."""
        async with a_session_maker() as session:
            label = await session.scalar(
                select(InstanceSettings.resolver_label).where(InstanceSettings.id == 1)
            )
        return label or DEFAULT_RESOLVER_LABEL

    @staticmethod
    async def seed_resolver_label(label: str) -> None:
        """Save the resolver label only if none is saved yet.

        One statement creates the row or fills the empty column. Replicas that
        start together therefore cannot store over a label saved in between.
        """
        stmt = insert(InstanceSettings).values(id=1, resolver_label=label)
        async with a_session_maker() as session:
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[InstanceSettings.id],
                    set_={'resolver_label': stmt.excluded.resolver_label},
                    where=InstanceSettings.resolver_label.is_(None),
                )
            )
            await session.commit()

    @staticmethod
    async def replace_resolver_label(label: str) -> str:
        """Save the resolver label and return the one replaced.

        The row is created if it does not exist yet, then locked while it is
        read and written, as in ``replace_audit_log_retention_days``.
        """
        async with a_session_maker() as session:
            await session.execute(
                insert(InstanceSettings)
                .values(id=1)
                .on_conflict_do_nothing(index_elements=[InstanceSettings.id])
            )
            replaced = await session.scalar(
                select(InstanceSettings.resolver_label)
                .where(InstanceSettings.id == 1)
                .with_for_update()
            )
            await session.execute(
                update(InstanceSettings)
                .where(InstanceSettings.id == 1)
                .values(resolver_label=label)
            )
            await session.commit()
        return replaced or DEFAULT_RESOLVER_LABEL

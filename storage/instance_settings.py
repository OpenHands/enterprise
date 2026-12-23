"""SQLAlchemy model for instance-wide settings set by a Super Admin."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from storage.base import Base


class InstanceSettings(Base):
    """Instance-wide state: company name and logo, first-install state, instance ID.

    This table holds at most one row (enforced by a database constraint).
    """

    __tablename__ = 'instance_settings'
    __table_args__ = (CheckConstraint('id = 1', name='single_instance_settings_row'),)

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    company_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A ``data:image/...;base64,...`` URL, already resized by the client.
    logo: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The first Super Admin, who runs the first-install wizard and owns the
    # setup guide. Set when the first user is created with ``ENABLE_SUPER_ADMIN``
    # on; NULL on instances that already had users. No foreign key: it is
    # written in the same transaction, before the user row exists.
    setup_user_id: Mapped[UUID | None] = mapped_column(nullable=True)
    wizard_completed: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default='false'
    )
    # The organization the setup guide belongs to.
    guide_org_id: Mapped[UUID | None] = mapped_column(
        ForeignKey('org.id', ondelete='SET NULL'), nullable=True
    )
    guide_dismissed: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default='false'
    )
    # When a Super Admin last minted a sign-up link for an address with no
    # account. A link is a signed token with no row of its own, so this is
    # what the setup guide's "Invite users" step reads.
    signup_link_minted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Identifies this install in the usage reports it sends Customer Center.
    # Set the first time a report needs it and never changed afterward. See
    # ``storage.instance_settings_store``.
    instance_id: Mapped[UUID | None] = mapped_column(nullable=True)
    # The license a Super Admin saved: a license key, or an offline license
    # file's contents. Both are encrypted, and at most one is set. A license
    # in the environment is used instead. See ``storage.instance_settings_store``.
    license_key: Mapped[str | None] = mapped_column(String, nullable=True)
    offline_license: Mapped[str | None] = mapped_column(String, nullable=True)
    # The last license check with Customer Center by any replica, and whether it
    # got a trusted answer. This only reports to the Super Admin page. Nothing
    # enforces from it: each replica enforces from its own in-memory answer.
    license_last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    license_last_check_succeeded: Mapped[bool | None] = mapped_column(nullable=True)
    # Limits a Super Admin set on the org-created sandbox specs of OHE-4265.
    # Unused since OHE-4441 took those specs from Org Admins; kept, not
    # dropped, so a rollback to the earlier release finds them.
    org_sandbox_spec_limits: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )
    # Sparse overrides. Missing keys inherit the owning service's configuration.
    operational_settings: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    # How many days audit events are kept before the retention job deletes
    # them, as a Super Admin saved it. NULL is the default. See
    # ``storage.instance_settings_store``.
    audit_log_retention_days: Mapped[int | None] = mapped_column(nullable=True)
    # The issue label, and with ``@`` the mention, that starts the resolver.
    # A Super Admin saves it. ``OH_RESOLVER_LABEL`` sets it at boot only while
    # none is saved. NULL is the default. See
    # ``storage.instance_settings_store``.
    resolver_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

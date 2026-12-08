"""A placeholder a sandbox holds in place of a proxy-delivered secret (migration 234)."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Identity, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from storage.base import Base


class StoredSecretProxyGrant(Base):
    """Lets the secret proxy swap ``placeholder`` for one custom secret's value.

    The secret is named, not referenced by row id: saving any personal secret
    rewrites all of the user's personal rows. ``owner_user_id`` is the owner of
    a personal secret and NULL for an org-shared one. Deleting the sandbox
    deletes its grants.
    """

    __tablename__ = 'secret_proxy_grants'

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    placeholder: Mapped[str] = mapped_column(
        String, nullable=False, unique=True, index=True
    )
    sandbox_id: Mapped[str] = mapped_column(
        ForeignKey(StoredSandbox.id, ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    conversation_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    org_id: Mapped[UUID] = mapped_column(
        ForeignKey('org.id', ondelete='CASCADE'), nullable=False
    )
    owner_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    secret_name: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

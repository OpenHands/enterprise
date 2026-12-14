from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, ForeignKey, Identity, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from storage.base import Base

if TYPE_CHECKING:
    from storage.org import Org


class StoredCustomSecrets(Base):
    __tablename__ = 'custom_secrets'

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    keycloak_user_id: Mapped[str | None] = mapped_column(
        String, nullable=True, index=True
    )
    org_id: Mapped[UUID | None] = mapped_column(ForeignKey('org.id'), nullable=True)
    secret_name: Mapped[str] = mapped_column(String, nullable=False)
    secret_value: Mapped[str] = mapped_column(String, nullable=False)
    # Opaque value revision, unrelated to the value's contents. The DB default
    # also covers inserts from older writers during upgrade.
    value_version: Mapped[UUID] = mapped_column(
        Uuid, nullable=False, default=uuid4, server_default=text('gen_random_uuid()')
    )
    last_replacement_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    last_replacement_expected_version: Mapped[UUID | None] = mapped_column(
        Uuid, nullable=True
    )
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    # When True the secret is shared with all members of ``org_id``.
    # Personal secrets (False) are visible only to ``keycloak_user_id``.
    is_org_shared: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default='false'
    )
    # ``proxy``: the value never enters a sandbox. The sandbox gets a
    # placeholder that the secret proxy swaps for the value on requests to
    # ``proxy_hosts``. ``direct`` (default): the value is delivered as today.
    delivery: Mapped[str] = mapped_column(
        String, nullable=False, default='direct', server_default='direct'
    )
    proxy_hosts: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)

    # Relationships
    org: Mapped['Org | None'] = relationship('Org', back_populates='user_secrets')

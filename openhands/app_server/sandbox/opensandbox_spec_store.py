"""The sandbox specs for OpenSandbox, and the templates built from them.

OpenSandbox cannot edit a template: every build is a new one with a new id. So
the app keeps the specs here, and ``opensandbox_templates`` keeps a template
built for each.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import JSON, CheckConstraint, String, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.utils.sql_utils import Base, UtcDateTime

# Exists on every install, and starts the sandboxes nobody chose a spec for.
DEFAULT_SPEC_NAME = 'default'
DEFAULT_WORKING_DIR = '/workspace/project'
DEFAULT_CPU = '2'
DEFAULT_MEMORY = '4Gi'
# The builder's scratch space is sized from the disk. 10Gi is too small to pack
# the agent server image as overlaybd, and an overlaybd disk is sparse.
DEFAULT_DISK = '16Gi'


class TemplateState(StrEnum):
    BUILDING = 'building'
    READY = 'ready'
    FAILED = 'failed'


class StoredOpenSandboxSpec(Base):
    __tablename__ = 'opensandbox_spec'

    name: Mapped[str] = mapped_column(String, primary_key=True)
    # NULL follows the agent server image of the running release.
    image: Mapped[str | None] = mapped_column(String, nullable=True)
    working_dir: Mapped[str] = mapped_column(
        String, nullable=False, default=DEFAULT_WORKING_DIR
    )
    # Sent when a sandbox starts. The template does not hold it.
    environment: Mapped[dict[str, str]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    cpu: Mapped[str] = mapped_column(String, nullable=False, default=DEFAULT_CPU)
    memory: Mapped[str] = mapped_column(String, nullable=False, default=DEFAULT_MEMORY)
    disk: Mapped[str] = mapped_column(String, nullable=False, default=DEFAULT_DISK)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now(), onupdate=func.now()
    )


class StoredOpenSandboxTemplate(Base):
    """One template build. It outlives its spec until the template is deleted."""

    __tablename__ = 'opensandbox_template'
    __table_args__ = (
        CheckConstraint(
            "state IN ('building', 'ready', 'failed')",
            name='ck_opensandbox_template_state',
        ),
    )

    # OpenSandbox's id.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    spec_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    # Hash of everything the template was built from.
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(
        String, nullable=False, default=TemplateState.BUILDING.value
    )
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, server_default=func.now())
    state_changed_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now()
    )


async def ensure_default_spec(session: AsyncSession) -> None:
    await session.execute(
        insert(StoredOpenSandboxSpec)
        .values(name=DEFAULT_SPEC_NAME)
        .on_conflict_do_nothing()
    )


async def list_specs(session: AsyncSession) -> list[StoredOpenSandboxSpec]:
    """Every spec, the default first and then by name."""
    result = await session.scalars(
        select(StoredOpenSandboxSpec).order_by(
            StoredOpenSandboxSpec.name != DEFAULT_SPEC_NAME, StoredOpenSandboxSpec.name
        )
    )
    return list(result)


async def list_templates(
    session: AsyncSession, spec_name: str | None = None
) -> list[StoredOpenSandboxTemplate]:
    """The templates of one spec or of all, newest first."""
    query = select(StoredOpenSandboxTemplate).order_by(
        StoredOpenSandboxTemplate.created_at.desc(), StoredOpenSandboxTemplate.id
    )
    if spec_name is not None:
        query = query.where(StoredOpenSandboxTemplate.spec_name == spec_name)
    return list(await session.scalars(query))

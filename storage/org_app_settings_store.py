"""Store class for managing organization app settings."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.routes.org_models import OrgAppSettingsUpdate
from storage.lite_llm_manager import is_litellm_enabled
from storage.org import Org
from storage.org_store import OrgStore
from storage.user import User


@dataclass
class OrgAppSettingsStore:
    """Store for organization app settings with injected db_session."""

    db_session: AsyncSession

    async def get_current_org_by_user_id(self, user_id: str) -> Org | None:
        org_id = await self.db_session.scalar(
            select(User.current_org_id).where(User.id == UUID(user_id))
        )
        return await self.get_org_by_id(org_id) if org_id else None

    async def get_org_by_id(self, org_id: UUID) -> Org | None:
        org = await self.db_session.get(Org, org_id)
        if org is None:
            return None
        gateway = await is_litellm_enabled()
        if OrgStore._needs_settings_upgrade(org, gateway):
            await self.db_session.refresh(org, with_for_update=True)
            if OrgStore._needs_settings_upgrade(org, gateway):
                OrgStore._upgrade_settings(org, gateway)
                await self.db_session.flush()
                await self.db_session.refresh(org)
        return org

    async def update_org_app_settings(
        self,
        org_id: UUID,
        update_data: OrgAppSettingsUpdate,
        *,
        user_id: str | None = None,
    ) -> Org | None:
        """Apply a revision-checked edit in the request's database transaction."""
        result = await OrgStore._write_settings(
            self.db_session, org_id, {}, update_data, user_id=user_id
        )
        if result is None:
            return None
        org, _ = result

        # flush instead of commit - DbSessionInjector auto-commits at request end
        await self.db_session.flush()
        await self.db_session.refresh(org)
        return org

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from storage.database import a_session_maker
from storage.service_account_git_connection import ServiceAccountGitConnection


@dataclass
class ServiceAccountGitConnectionStore:
    async def get(
        self, org_id: UUID, service_account_id: UUID
    ) -> ServiceAccountGitConnection | None:
        async with a_session_maker() as session:
            result = await session.execute(
                select(ServiceAccountGitConnection).where(
                    ServiceAccountGitConnection.org_id == org_id,
                    ServiceAccountGitConnection.service_account_id
                    == service_account_id,
                )
            )
            return result.scalars().one_or_none()

    async def upsert(
        self,
        org_id: UUID,
        service_account_id: UUID,
        *,
        provider: str,
        host: str | None,
        credentials: dict[str, Any],
    ) -> ServiceAccountGitConnection:
        async with a_session_maker() as session:
            result = await session.execute(
                select(ServiceAccountGitConnection)
                .where(
                    ServiceAccountGitConnection.org_id == org_id,
                    ServiceAccountGitConnection.service_account_id
                    == service_account_id,
                )
                .with_for_update()
            )
            connection = result.scalars().one_or_none()
            if connection is None:
                connection = ServiceAccountGitConnection(
                    org_id=org_id,
                    service_account_id=service_account_id,
                    provider=provider,
                    host=host,
                    credentials=credentials,
                )
                session.add(connection)
            else:
                connection.provider = provider
                connection.host = host
                connection.credentials = credentials
            await session.commit()
            await session.refresh(connection)
            return connection

    async def delete(self, org_id: UUID, service_account_id: UUID) -> bool:
        async with a_session_maker() as session:
            result = await session.execute(
                select(ServiceAccountGitConnection)
                .where(
                    ServiceAccountGitConnection.org_id == org_id,
                    ServiceAccountGitConnection.service_account_id
                    == service_account_id,
                )
                .with_for_update()
            )
            connection = result.scalars().one_or_none()
            if connection is None:
                return False
            await session.delete(connection)
            await session.commit()
            return True

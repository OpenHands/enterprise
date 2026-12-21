from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from server.routes.org_models import OrgBudgetSettingsUpdate
from server.services.org_budget_service import OrgBudgetService
from storage.lite_llm_manager import LiteLlmManager
from storage.org import Org
from storage.org_budget_settings import OrgBudgetSettings
from storage.org_member import OrgMember
from storage.org_user_budget_override import OrgUserBudgetOverride
from storage.role import Role
from storage.user import User

FIXED_REQUEST_COST = 1.0


async def send_budget_request(
    direct_url: str, provider_url: str, key: str
) -> httpx.Response:
    async with httpx.AsyncClient() as client:
        provider = f'{provider_url}/test/requests'
        before = (await client.get(provider, timeout=5)).json()['calls']
        for attempt in range(3):
            response = await client.post(
                f'{direct_url}/v1/chat/completions',
                headers={'Authorization': f'Bearer {key}'},
                json={
                    'model': 'budget-test-model',
                    'messages': [{'role': 'user', 'content': 'charge one unit'}],
                },
                timeout=30,
            )
            if (
                response.status_code != 500
                or 'OpenAIException - Connection error.' not in response.text
            ):
                return response
            # Only retry when LiteLLM never reached the provider; a delivered
            # completion could already have incurred spend.
            after = (await client.get(provider, timeout=5)).json()['calls']
            if after != before or attempt == 2:
                return response
            await asyncio.sleep(0.2)
    raise AssertionError('budget request did not complete')


@dataclass
class BudgetTestAdapter:
    session: AsyncSession
    service: OrgBudgetService
    org_id: UUID
    user_ids: tuple[UUID, UUID]
    keys: dict[UUID, str]
    direct_url: str
    provider_url: str
    proxy_url: str

    async def update_settings(self, **changes: Any) -> dict[str, Any]:
        result = await self.service.update_budget_settings(
            self.org_id, OrgBudgetSettingsUpdate(**changes)
        )
        await self.session.commit()
        return result

    async def configure_budget(
        self, organization_limit: float, default_user_limit: float
    ) -> dict[str, Any]:
        return await self.update_settings(
            enabled=True,
            monthly_limit=organization_limit,
            default_user_monthly_limit=default_user_limit,
        )

    async def disable_budget(self) -> dict[str, Any]:
        return await self.update_settings(enabled=False)

    async def set_organization_limit(self, limit: float) -> dict[str, Any]:
        return await self.update_settings(monthly_limit=limit)

    async def set_default_user_limit(self, limit: float) -> dict[str, Any]:
        return await self.update_settings(default_user_monthly_limit=limit)

    async def set_override(
        self, user_id: UUID, limit: float | None, disabled: bool = False
    ) -> None:
        await self.service.upsert_user_override(
            self.org_id,
            user_id,
            monthly_limit=limit,
            is_disabled=disabled,
        )
        await self.session.commit()

    async def delete_override(self, user_id: UUID) -> None:
        await self.service.delete_user_override(self.org_id, user_id)
        await self.session.commit()

    async def run_maintenance(self) -> dict[str, Any]:
        result = await self.service.run_budget_maintenance(self.org_id)
        await self.session.commit()
        return result

    async def budget_state(self) -> dict[str, Any]:
        result = await self.service.get_budget_state(self.org_id)
        await self.session.commit()
        return result

    async def financial_data(self) -> dict[str, Any]:
        return await LiteLlmManager.get_team_members_financial_data(str(self.org_id))

    async def wait_for_spend(
        self,
        expected_team_spend: float,
        *,
        expected_member_spend: dict[UUID, float] | None = None,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + 20
        while True:
            financial_data = await self.financial_data()
            members_match = all(
                financial_data['members'].get(str(user_id), {}).get('spend') == spend
                for user_id, spend in (expected_member_spend or {}).items()
            )
            if financial_data['team_spend'] == expected_team_spend and members_match:
                return financial_data
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(
                    f'expected team spend {expected_team_spend}, got '
                    f'{financial_data["team_spend"]}; expected member spend '
                    f'{expected_member_spend}, got {financial_data["members"]}'
                )
            await asyncio.sleep(0.1)

    async def fail_next_management_call(
        self, path: str, status_code: int = 500, count: int = 1
    ) -> None:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f'{self.proxy_url}/test/fail-next',
                json={
                    'path': path,
                    'status_code': status_code,
                    'remaining': count,
                },
                timeout=5,
            )
        response.raise_for_status()

    async def reset_faults(self) -> None:
        async with httpx.AsyncClient() as client:
            response = await client.post(f'{self.proxy_url}/test/reset', timeout=5)
        response.raise_for_status()

    async def send_request(self, user_id: UUID) -> httpx.Response:
        return await send_budget_request(
            self.direct_url, self.provider_url, self.keys[user_id]
        )

    async def send_concurrent_requests(
        self, user_ids: list[UUID]
    ) -> list[httpx.Response]:
        return await asyncio.gather(
            *(self.send_request(user_id) for user_id in user_ids)
        )

    async def provider_calls(self) -> int:
        async with httpx.AsyncClient() as client:
            response = await client.get(f'{self.provider_url}/test/requests', timeout=5)
        response.raise_for_status()
        return int(response.json()['calls'])


@dataclass
class _ProvisionedBudgetScenario:
    adapter: BudgetTestAdapter
    team_created: bool = False


class BudgetAdapterFactory:
    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        *,
        direct_url: str,
        provider_url: str,
        proxy_url: str,
    ):
        self.session_maker = session_maker
        self.direct_url = direct_url
        self.provider_url = provider_url
        self.proxy_url = proxy_url
        self._scenarios: list[_ProvisionedBudgetScenario] = []

    async def create(self) -> BudgetTestAdapter:
        session = self.session_maker()
        org = Org(name=f'Budget property test {time.time_ns()}')
        role = Role(name=f'budget-member-{time.time_ns()}', rank=1)
        session.add_all([org, role])
        await session.flush()

        users = (
            User(id=uuid4(), current_org_id=org.id),
            User(id=uuid4(), current_org_id=org.id),
        )
        session.add_all(users)
        await session.flush()
        session.add_all(
            [
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=role.id,
                    _llm_api_key='unused-by-budget-tests',
                    status='active',
                )
                for user in users
            ]
        )
        await session.commit()

        adapter = BudgetTestAdapter(
            session=session,
            service=OrgBudgetService(db_session=session),
            org_id=org.id,
            user_ids=(users[0].id, users[1].id),
            keys={},
            direct_url=self.direct_url,
            provider_url=self.provider_url,
            proxy_url=self.proxy_url,
        )
        scenario = _ProvisionedBudgetScenario(adapter=adapter)
        self._scenarios.append(scenario)

        try:
            await LiteLlmManager.create_team(
                team_alias=org.name,
                team_id=str(org.id),
                max_budget=100.0,
            )
            scenario.team_created = True
            for user in users:
                created = await LiteLlmManager.create_user(
                    email=f'{user.id}@example.com',
                    keycloak_user_id=str(user.id),
                )
                if not created:
                    raise RuntimeError(f'failed to provision LiteLLM user {user.id}')
                await LiteLlmManager.add_user_to_team(
                    keycloak_user_id=str(user.id),
                    team_id=str(org.id),
                    max_budget=100.0,
                )
                adapter.keys[user.id] = await LiteLlmManager.generate_key(
                    keycloak_user_id=str(user.id),
                    team_id=str(org.id),
                    key_alias=f'budget-test-{user.id}',
                    metadata={'budget_property_test': True},
                )
        except Exception:
            await self._cleanup(scenario)
            self._scenarios.remove(scenario)
            raise

        return adapter

    async def close(self) -> None:
        for scenario in reversed(self._scenarios):
            await self._cleanup(scenario)
        self._scenarios.clear()

    async def _cleanup(self, scenario: _ProvisionedBudgetScenario) -> None:
        adapter = scenario.adapter
        for key in adapter.keys.values():
            with suppress(Exception):
                await LiteLlmManager.delete_key(key)
        for user_id in adapter.user_ids:
            with suppress(Exception):
                await LiteLlmManager.delete_user(str(user_id))
        if scenario.team_created:
            with suppress(Exception):
                await LiteLlmManager.delete_team(str(adapter.org_id))
        await adapter.session.close()


@dataclass
class UpgradeBudgetTestAdapter(BudgetTestAdapter):
    """Adapter for the OHE-3257 legacy-upgrade regression scenario.

    Provisions 11 members in a legacy-upgrade state: empty migration-149
    baselines, migration 156 marking all members known, one correctly
    attributed LiteLLM key with the admin key broadcast to the other 10 rows,
    a stale team cap below current spend, an org limit of $1,000, and a $300
    user override.
    """

    override_user_id: UUID | None = None

    async def get_settings(self) -> OrgBudgetSettings:
        result = await self.session.execute(
            select(OrgBudgetSettings).where(OrgBudgetSettings.org_id == self.org_id)
        )
        return result.scalar_one()

    async def get_member(self, user_id: UUID) -> OrgMember:
        result = await self.session.execute(
            select(OrgMember).where(
                OrgMember.org_id == self.org_id,
                OrgMember.user_id == user_id,
            )
        )
        return result.scalar_one()

    async def get_all_members(self) -> list[OrgMember]:
        result = await self.session.execute(
            select(OrgMember)
            .where(OrgMember.org_id == self.org_id)
            .order_by(OrgMember.user_id)
        )
        return list(result.scalars().all())

    async def get_override(self, user_id: UUID) -> OrgUserBudgetOverride | None:
        result = await self.session.execute(
            select(OrgUserBudgetOverride).where(
                OrgUserBudgetOverride.org_id == self.org_id,
                OrgUserBudgetOverride.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    @property
    def all_user_ids(self) -> tuple[UUID, ...]:
        return self.user_ids  # type: ignore[return-value]


@dataclass
class _UpgradeScenario:
    adapter: UpgradeBudgetTestAdapter
    team_created: bool = False


class UpgradeBudgetAdapterFactory:
    """Factory that seeds the exact OHE-3257 legacy-upgrade fixture.

    The fixture mirrors the production incident: 11 members with empty
    migration-149 baselines, migration 156 marking all members known, only
    one correctly attributed LiteLLM key, the admin key copied to the other
    10 rows, a stale team cap, org limit $1,000, and a $300 user override.
    """

    MEMBER_COUNT = 11
    STALE_TEAM_CAP = 2.05264885
    ORG_LIMIT = 1000.0
    USER_OVERRIDE = 300.0

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        *,
        direct_url: str,
        provider_url: str,
        proxy_url: str,
    ):
        self.session_maker = session_maker
        self.direct_url = direct_url
        self.provider_url = provider_url
        self.proxy_url = proxy_url
        self._scenarios: list[_UpgradeScenario] = []

    async def create(self) -> UpgradeBudgetTestAdapter:
        session = self.session_maker()
        org = Org(
            name=f'Upgrade regression {time.time_ns()}',
            agent_settings={'llm': {'model': 'openhands/budget-test-model'}},
        )
        role = Role(name=f'upgrade-member-{time.time_ns()}', rank=1)
        session.add_all([org, role])
        await session.flush()

        user_ids = tuple(uuid4() for _ in range(self.MEMBER_COUNT))
        users = tuple(User(id=uid, current_org_id=org.id) for uid in user_ids)
        session.add_all(users)
        await session.flush()
        session.add_all(
            [
                OrgMember(
                    org_id=org.id,
                    user_id=uid,
                    role_id=role.id,
                    _llm_api_key='placeholder',
                    status='active',
                    managed_llm_key_ownership_version=0,
                )
                for uid in user_ids
            ]
        )
        await session.commit()

        adapter = UpgradeBudgetTestAdapter(
            session=session,
            service=OrgBudgetService(db_session=session),
            org_id=org.id,
            user_ids=user_ids,  # type: ignore[arg-type]
            keys={},
            direct_url=self.direct_url,
            provider_url=self.provider_url,
            proxy_url=self.proxy_url,
            override_user_id=user_ids[0],
        )
        scenario = _UpgradeScenario(adapter=adapter)
        self._scenarios.append(scenario)

        try:
            # Create the team with the stale cap from the incident.
            await LiteLlmManager.create_team(
                team_alias=org.name,
                team_id=str(org.id),
                max_budget=self.STALE_TEAM_CAP,
            )
            scenario.team_created = True

            # Provision all 11 members as real LiteLLM users in the team.
            for uid in user_ids:
                created = await LiteLlmManager.create_user(
                    email=f'{uid}@example.com',
                    keycloak_user_id=str(uid),
                )
                if not created:
                    raise RuntimeError(f'failed to provision LiteLLM user {uid}')
                await LiteLlmManager.add_user_to_team(
                    keycloak_user_id=str(uid),
                    team_id=str(org.id),
                    max_budget=self.STALE_TEAM_CAP,
                )

            # Only member 0 receives their own correctly-attributed key.
            admin_key = await LiteLlmManager.generate_key(
                keycloak_user_id=str(user_ids[0]),
                team_id=str(org.id),
                key_alias=f'budget-upgrade-{user_ids[0]}',
                metadata={'type': 'openhands'},
            )
            adapter.keys[user_ids[0]] = admin_key

            # The admin key is broadcast to the other 10 rows (the bug).
            for uid in user_ids[1:]:
                adapter.keys[uid] = admin_key

            # Overwrite every OrgMember row with the broadcast key.
            for uid in user_ids:
                member = await adapter.get_member(uid)
                member.llm_api_key = admin_key
            await session.commit()

            # Seed the legacy-upgrade budget settings: enabled, org limit
            # $1,000, empty migration-149 baselines, migration 156 marking
            # all members known, and the stale cap as the cycle-start spend.
            settings = OrgBudgetSettings(
                org_id=org.id,
                enabled=True,
                monthly_limit=self.ORG_LIMIT,
                reset_day=1,
                default_user_monthly_limit=self.USER_OVERRIDE,
                cycle_start_at=datetime.now(UTC).replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ),
                cycle_start_spend=0.0,
                user_cycle_start_spend={},  # empty migration-149 baselines
                litellm_known_member_ids=sorted(str(uid) for uid in user_ids),
            )
            session.add(settings)
            await session.commit()

            # Preserve the unreconciled upgrade fixture until the test runs repair.
            session.add(
                OrgUserBudgetOverride(
                    org_id=org.id,
                    user_id=user_ids[0],
                    monthly_limit=self.USER_OVERRIDE,
                    is_disabled=False,
                )
            )
            await session.commit()
        except Exception:
            await self._cleanup(scenario)
            self._scenarios.remove(scenario)
            raise

        return adapter

    async def close(self) -> None:
        for scenario in reversed(self._scenarios):
            await self._cleanup(scenario)
        self._scenarios.clear()

    async def _cleanup(self, scenario: _UpgradeScenario) -> None:
        adapter = scenario.adapter
        # Only delete the unique admin key once; the other rows share it.
        unique_keys = set(adapter.keys.values())
        for key in unique_keys:
            with suppress(Exception):
                await LiteLlmManager.delete_key(key)
        for user_id in adapter.all_user_ids:
            with suppress(Exception):
                await LiteLlmManager.delete_user(str(user_id))
        if scenario.team_created:
            with suppress(Exception):
                await LiteLlmManager.delete_team(str(adapter.org_id))
        await adapter.session.close()

from __future__ import annotations

import math
from dataclasses import dataclass
from uuid import UUID

import httpx
from fastapi import HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.utils.logger import openhands_logger as logger
from server.constants import LITE_LLM_API_KEY, LITE_LLM_API_URL
from storage.lite_llm_manager import LiteLlmManager, is_litellm_enabled
from storage.user import ACCOUNT_TYPE_SERVICE, User
from storage.user_credit_bump import UserCreditBump
from storage.user_credit_bump_store import UserCreditBumpStore


class UserCreditCapability(BaseModel):
    supported: bool
    reason: str | None = None


class UserCreditSummary(BaseModel):
    user_id: str
    email: str | None = None
    team_id: str
    current_budget: float | None = None
    current_spend: float
    successful_bump_count: int
    last_bumped_at: str | None = None


class UserCreditBumpResult(BaseModel):
    user_id: str
    email: str | None = None
    team_id: str
    budget_increment: float
    previous_budget: float | None = None
    new_budget: float
    member_count: int
    successful_bump_count: int
    created_at: str


@dataclass(frozen=True)
class _ResolvedTeam:
    team_id: str
    team: dict
    source: str


def _finite_positive_float(value: float, field_name: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f'{field_name} must be a positive number',
        )
    return value


def _team_info(team: dict) -> dict:
    team_info = team.get('team_info')
    if not isinstance(team_info, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='LiteLLM team response is missing team_info',
        )
    return team_info


def _budget_baseline(team_info: dict) -> tuple[float | None, float, float]:
    spend = float(team_info.get('spend') or 0.0)
    max_budget = team_info.get('max_budget')
    if max_budget is None or max_budget == '':
        return None, spend, spend
    current_budget = float(max_budget)
    return current_budget, spend, current_budget


def _member_ids(team: dict) -> list[str]:
    ids: set[str] = set()
    for membership in team.get('team_memberships') or []:
        data = LiteLlmManager._member_dict(membership)
        user_id = data.get('user_id')
        if isinstance(user_id, str) and user_id:
            ids.add(user_id)
    return sorted(ids)


class UserCreditBumpService:
    def __init__(self, db_session: AsyncSession):
        self.db_session = db_session
        self.store = UserCreditBumpStore(db_session)

    async def _get_user(self, user_id: UUID) -> User:
        result = await self.db_session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
            )
        if user.account_type == ACCOUNT_TYPE_SERVICE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Cannot bump credits for a service account',
            )
        return user

    @staticmethod
    async def get_capability() -> UserCreditCapability:
        if not await is_litellm_enabled():
            return UserCreditCapability(
                supported=False,
                reason='LiteLLM is disabled for this deployment',
            )
        if not LITE_LLM_API_URL:
            return UserCreditCapability(
                supported=False,
                reason='LiteLLM API URL is not configured',
            )
        if not LITE_LLM_API_KEY:
            return UserCreditCapability(
                supported=False,
                reason='LiteLLM API key is not configured',
            )
        return UserCreditCapability(supported=True)

    async def _require_litellm(self) -> None:
        capability = await self.get_capability()
        if not capability.supported:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=capability.reason
                or 'LiteLLM is not available for this deployment',
            )

    async def _resolve_team(self, user: User) -> _ResolvedTeam:
        await self._require_litellm()
        team_id = str(user.id)
        try:
            team = await LiteLlmManager.get_team(team_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail='LiteLLM personal workspace team not found for user',
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='LiteLLM team lookup failed',
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='LiteLLM team lookup failed',
            ) from exc
        if not team:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail='LiteLLM personal workspace team not found for user',
            )
        return _ResolvedTeam(
            team_id=team_id, team=team, source='openhands_personal_workspace'
        )

    async def get_summary(self, user_id: UUID) -> UserCreditSummary:
        user = await self._get_user(user_id)
        resolved = await self._resolve_team(user)
        info = _team_info(resolved.team)
        current_budget, current_spend, _ = _budget_baseline(info)
        count = await self.store.count_successful_for_user(user_id)
        latest = await self.store.latest_successful_for_user(user_id)
        return UserCreditSummary(
            user_id=str(user.id),
            email=user.email,
            team_id=resolved.team_id,
            current_budget=current_budget,
            current_spend=current_spend,
            successful_bump_count=count,
            last_bumped_at=latest.completed_at.isoformat()
            if latest and latest.completed_at
            else None,
        )

    async def bump_user_credits(
        self,
        *,
        user_id: UUID,
        requested_by_user_id: str,
        budget_increment: float,
        reason: str | None,
    ) -> UserCreditBumpResult:
        budget_increment = _finite_positive_float(budget_increment, 'budget_increment')
        await self.db_session.execute(
            text('SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))'),
            {'lock_key': f'user-credit-bump:{user_id}'},
        )

        user = await self._get_user(user_id)
        resolved = await self._resolve_team(user)
        info = _team_info(resolved.team)
        previous_budget, _spend, baseline = _budget_baseline(info)
        new_budget = baseline + budget_increment
        members = _member_ids(resolved.team)
        bump = await self.store.create_pending(
            target_user_id=user_id,
            target_user_email=user.email,
            team_id=resolved.team_id,
            requested_by_user_id=requested_by_user_id,
            budget_increment=budget_increment,
            previous_budget=previous_budget,
            new_budget=new_budget,
            reason=reason,
            resolution_source=resolved.source,
        )

        failed_members: list[str] = []
        try:
            await LiteLlmManager.update_team(resolved.team_id, None, new_budget)
            for member_id in members:
                try:
                    await LiteLlmManager.update_user_in_team(
                        member_id, resolved.team_id, new_budget
                    )
                except Exception:
                    failed_members.append(member_id)
                    logger.warning(
                        'user_credit_bump:member_update_failed',
                        exc_info=True,
                        extra={'target_user_id': str(user_id), 'member_id': member_id},
                    )
        except Exception as exc:
            await self.store.mark_completed(
                bump,
                status=UserCreditBump.STATUS_FAILED,
                member_count=len(members),
                error_message=str(exc),
            )
            await self.db_session.commit()
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='LiteLLM budget update failed',
            ) from exc

        if failed_members:
            await self.store.mark_completed(
                bump,
                status=UserCreditBump.STATUS_PARTIAL_FAILED,
                member_count=len(members) - len(failed_members),
                error_message='Failed to update member budgets: '
                + ', '.join(failed_members),
            )
            await self.db_session.commit()
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='Team budget updated, but one or more member budgets failed to update',
            )

        completed = await self.store.mark_completed(
            bump,
            status=UserCreditBump.STATUS_SUCCEEDED,
            member_count=len(members),
            error_message=None,
        )
        count = await self.store.count_successful_for_user(user_id)
        await self.db_session.commit()
        logger.info(
            'user_credit_bump:succeeded',
            extra={
                'caller_user_id': requested_by_user_id,
                'target_user_id': str(user_id),
                'team_id': resolved.team_id,
                'budget_increment': budget_increment,
                'previous_budget': previous_budget,
                'new_budget': new_budget,
            },
        )
        return UserCreditBumpResult(
            user_id=str(user.id),
            email=user.email,
            team_id=resolved.team_id,
            budget_increment=budget_increment,
            previous_budget=previous_budget,
            new_budget=new_budget,
            member_count=len(members),
            successful_bump_count=count,
            created_at=completed.created_at.isoformat(),
        )

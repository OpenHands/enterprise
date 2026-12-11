import asyncio

from sqlalchemy import exists, or_

# `run_maintenance_tasks` is a top-level module beside this file at the repository
# root (/app in the Docker image); `maintenance-tasks-cronjob.yaml` runs it as
# `python -m run_maintenance_tasks`.
import run_maintenance_tasks
from server.logger import logger
from server.maintenance_task_processor.org_budget_maintenance_processor import (
    OrgBudgetMaintenanceProcessor,
)
from server.services.promotional_credits_service import PromotionalCreditsService
from storage.database import session_maker
from storage.maintenance_task import MaintenanceTask, MaintenanceTaskStatus
from storage.org_budget_settings import OrgBudgetSettings
from storage.org_user_budget_override import OrgUserBudgetOverride
from storage.user import User

BATCH_SIZE = 25


def _chunked(values: list[str], size: int) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


def _eligible_budget_org_ids(session) -> list[str]:
    return [
        str(row.org_id)
        for row in session.query(OrgBudgetSettings.org_id)
        .outerjoin(User, User.id == OrgBudgetSettings.org_id)
        .filter(
            User.id.is_(None),
            or_(
                OrgBudgetSettings.enabled.is_(True),
                OrgBudgetSettings.default_user_monthly_limit.is_not(None),
                OrgBudgetSettings.litellm_last_sync_status.in_(
                    ['pending', 'success', 'error']
                ),
                exists().where(
                    OrgUserBudgetOverride.org_id == OrgBudgetSettings.org_id
                ),
            ),
        )
    ]


def enqueue_budget_tasks(batch_size: int = BATCH_SIZE) -> int:
    with session_maker() as session:
        processor_type = (
            f'{OrgBudgetMaintenanceProcessor.__module__}.'
            f'{OrgBudgetMaintenanceProcessor.__name__}'
        )
        existing = (
            session.query(MaintenanceTask)
            .filter(
                MaintenanceTask.status.in_(
                    [MaintenanceTaskStatus.PENDING, MaintenanceTaskStatus.WORKING]
                )
            )
            .filter(MaintenanceTask.processor_type == processor_type)
            .count()
        )
        if existing:
            logger.info(
                'Budget maintenance tasks already queued',
                extra={'count': existing},
            )
            return 0

        org_ids = _eligible_budget_org_ids(session)
        if not org_ids:
            return 0

        for batch in _chunked(org_ids, batch_size):
            processor = OrgBudgetMaintenanceProcessor(org_ids=batch)
            task = MaintenanceTask(status=MaintenanceTaskStatus.PENDING, delay=0)
            task.set_processor(processor)
            session.add(task)

        session.commit()
        return len(org_ids)


async def run() -> None:
    # Guard against LiteLLM's interactive device login on this headless entrypoint
    # (OpenHands/enterprise#565); run_maintenance_tasks.main() installs it too, but
    # this keeps the protection local to the entrypoint and is idempotent.
    from server.utils.litellm_interactive_login_guard import (
        install_litellm_interactive_login_guard,
    )

    install_litellm_interactive_login_guard()

    total = enqueue_budget_tasks()
    if total:
        logger.info('Enqueued org budget maintenance tasks', extra={'orgs': total})
    else:
        logger.info('No org budget settings found; skipping maintenance enqueue')

    try:
        synced = await PromotionalCreditsService.sync_unsettled_users()
        if synced:
            logger.info('Synced promotional credit grants', extra={'users': synced})
    except Exception:
        logger.exception('promotional_credits:sync_unsettled_users_failed')

    await run_maintenance_tasks.main()


def main() -> None:
    asyncio.run(run())


if __name__ == '__main__':
    main()

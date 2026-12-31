"""The worker jobs that pause and delete sandboxes.

Every job is safe to run twice: procrastinate can run a job again when it
wrongly thinks the worker that took it has died.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta

from procrastinate import Blueprint, JobContext
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.app_conversation.app_conversation_info_service import (
    AppConversationInfoService,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversationInfo,
)
from openhands.app_server.sandbox import workspace_archive
from openhands.app_server.sandbox.lifecycle.rules import (
    Action,
    Decision,
    Reason,
    decide,
    max_session_due,
)
from openhands.app_server.sandbox.lifecycle.settings import SandboxLifecycleSettings
from openhands.app_server.sandbox.lifecycle.sweep import find_due_sandbox_ids
from openhands.app_server.sandbox.managed_sandbox_service import (
    ManagedSandboxService,
    ManagedSandboxServiceInjector,
)
from openhands.app_server.sandbox.routing_sandbox_service import provider_of
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.sandbox.sandbox_store import (
    LifecycleState,
    StoredSandbox,
    lock_stored_sandbox_if_free,
    mark_paused,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR

_logger = logging.getLogger(__name__)

# The most checks one sweep queues. The longest-inactive sandboxes go first,
# and the next sweep, a minute later, picks up the rest.
SWEEP_BATCH_SIZE = 1000
# The whole check job runs inside asyncio.timeout(CHECK_TIMEOUT_SECONDS). The
# archive step must give up before that deadline cancels it, or a slow capture
# wedges the pause/delete forever (CancelledError escapes ``except Exception``
# and the transaction rolls back, so pause_sandbox/delete_sandbox never run).
CHECK_TIMEOUT_SECONDS = 120
# Budget for ONE conversation's capture inside the archive step. The real
# capture can take much longer (``_archive_timeout`` defaults to 660s for the
# agent-server git build on large repos), but that is for the *delete
# finalizer's* detached capture. The idle-reap path runs inside the check
# timeout, so bound each capture well under it; a timeout is treated as a
# best-effort failure (proceed) unless archiving is REQUIRED and the sandbox is
# being deleted (defer for retry).
ARCHIVE_CAPTURE_TIMEOUT_SECONDS = 60
# Overall budget for the archive step across every conversation on a sandbox. A
# grouped sandbox can reference many conversations, so a per-capture bound
# alone does not keep the step under the check timeout. This budget sits between
# the per-capture timeout and CHECK_TIMEOUT_SECONDS so the step gives up (and
# proceeds/defers per REQUIRED) before the outer timeout cancels it.
ARCHIVE_STEP_BUDGET_SECONDS = 90

lifecycle = Blueprint()


def _managed_backends() -> list[ManagedSandboxServiceInjector]:
    """The configured backends whose sandboxes the app manages."""
    from openhands.app_server.config import get_global_config

    return [
        injector
        for injector in get_global_config().sandbox_providers
        if isinstance(injector, ManagedSandboxServiceInjector)
    ]


@contextlib.asynccontextmanager
async def _services() -> AsyncIterator[
    tuple[AsyncSession, SandboxService, AppConversationInfoService]
]:
    """The services the jobs use, acting for every user.

    They share one database session, committed when the block ends. The
    conversation info service is built on that same session so the archive
    step's reads and the row lock see one consistent transaction.
    """
    from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
        SQLAppConversationInfoService,
    )
    from openhands.app_server.config import get_sandbox_service, get_user_context
    from openhands.app_server.services.db_session import get_db_session

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with (
        get_db_session(state) as db_session,
        get_sandbox_service(state) as sandbox_service,
        get_user_context(state, None) as user_context,
    ):
        conversation_info_service = SQLAppConversationInfoService(
            db_session=db_session, user_context=user_context
        )
        yield db_session, sandbox_service, conversation_info_service


async def pause_running_sandboxes(backend: str) -> None:
    """Pause every sandbox of one backend recorded as running, at once.

    Each pause has its own transaction, so one failure does not undo the others.
    """
    async with _services() as (db_session, _, _):
        result = await db_session.execute(
            select(StoredSandbox.id).where(
                StoredSandbox.backend == backend,
                StoredSandbox.lifecycle_state == LifecycleState.RUNNING,
            )
        )
        sandbox_ids = list(result.scalars())

    async def pause(sandbox_id: str) -> None:
        try:
            async with _services() as (_, sandbox_service, _):
                paused = await sandbox_service.pause_sandbox(sandbox_id)
        except Exception:
            _logger.exception(
                'sandbox_lifecycle.pause_failed', extra={'sandbox_id': sandbox_id}
            )
            return
        if not paused:
            _logger.warning(
                'sandbox_lifecycle.pause_failed', extra={'sandbox_id': sandbox_id}
            )

    await asyncio.gather(*(pause(sandbox_id) for sandbox_id in sandbox_ids))


@lifecycle.periodic(cron='* * * * *')
@lifecycle.task(
    name='sweep', queueing_lock='sandbox_lifecycle:sweep', pass_context=True
)
async def sweep(context: JobContext, timestamp: int) -> None:
    """Queue a check for every sandbox that may be due for a pause or delete."""
    for backend in _managed_backends():
        async with _services() as (db_session, _, _):
            sandbox_ids = await find_due_sandbox_ids(
                db_session,
                backend.backend,
                backend.lifecycle,
                now=datetime.now(UTC),
                limit=SWEEP_BATCH_SIZE,
            )
        await queue_checks(sandbox_ids)


async def queue_checks(sandbox_ids: Iterable[str]) -> None:
    """Queue a check for each sandbox that has none waiting.

    One at a time, because a batch fails as a whole on one conflict.
    """
    for sandbox_id in sandbox_ids:
        try:
            await check.configure(queueing_lock=f'sandbox:{sandbox_id}').defer_async(
                sandbox_id=sandbox_id
            )
        except AlreadyEnqueued:
            # An earlier sweep queued one, and it has not run yet.
            pass


@lifecycle.task(name='check')
async def check(sandbox_id: str) -> None:
    """Pause or delete one sandbox, if a lifecycle rule says so."""
    async with (
        asyncio.timeout(CHECK_TIMEOUT_SECONDS),
        _services() as (db_session, sandbox_service, conversation_info_service),
    ):
        provider = await provider_of(sandbox_service, sandbox_id)
        if not isinstance(provider, ManagedSandboxService):
            return
        await check_sandbox(
            sandbox_id,
            backend=provider.backend,
            settings=provider.lifecycle,
            db_session=db_session,
            sandbox_service=provider,
            conversation_info_service=conversation_info_service,
            now=datetime.now(UTC),
        )


async def _conversations_for_sandbox(
    conversation_info_service: AppConversationInfoService, sandbox_id: str
) -> list[AppConversationInfo]:
    conversations: list[AppConversationInfo] = []
    page_id = None
    while True:
        page = await conversation_info_service.search_app_conversation_info(
            sandbox_id__eq=sandbox_id,
            page_id=page_id,
            limit=100,
            include_sub_conversations=True,
        )
        conversations.extend(page.items)
        page_id = page.next_page_id
        if not page_id:
            return conversations


async def _captured_when_paused(
    sandbox_id: str, conversation_id: str, window: tuple[datetime, datetime]
) -> bool:
    """Whether the newest capture of every format started inside ``window``."""
    try:
        captured_at = await asyncio.to_thread(
            workspace_archive.latest_complete_capture_at, sandbox_id, conversation_id
        )
    except Exception:
        _logger.exception(
            'sandbox_lifecycle.archive_listing_failed',
            extra={'sandbox_id': sandbox_id, 'conversation_id': conversation_id},
        )
        return False
    earliest, latest = window
    return captured_at is not None and earliest <= captured_at <= latest


def _pause_capture_window(row: StoredSandbox) -> tuple[datetime, datetime] | None:
    """When a capture must have started to hold the workspace as it was paused."""
    if row.lifecycle_state != LifecycleState.PAUSED:
        return None
    # The pausing check ran for at most CHECK_TIMEOUT_SECONDS, and a capture
    # from before the sandbox last ran misses what it did since.
    earliest = max(
        row.state_changed_at - timedelta(seconds=CHECK_TIMEOUT_SECONDS),
        row.last_active_at,
    )
    return earliest, row.state_changed_at


async def _archive_conversations_for_sandbox(
    sandbox_service: ManagedSandboxService,
    conversation_info_service: AppConversationInfoService,
    sandbox_id: str,
    *,
    pause_window: tuple[datetime, datetime] | None = None,
) -> bool:
    """Archive every conversation workspace tied to the sandbox before it is torn down.

    The idle/expiry reap path pauses or deletes a sandbox without going through
    conversation delete, so on Docker Compose / self-hosted installs the
    workspace would be captured by nobody. This closes that gap by running the
    same conversation-scoped capture the delete finalizer does, for every
    conversation still referencing the sandbox, using the workspace path pinned
    at creation (read from the conversation's tags).

    Returns whether the sandbox is safe to delete. A REQUIRED archive that
    could not confirm a capture returns False so the caller leaves the sandbox
    (and its runtime) for the next sweep to retry — the durability backstop.
    Missing conversations, disabled archiving, or best-effort failures return
    True. With ``pause_window``, conversations whose newest full capture started
    inside it are skipped, so a delete does not restart a stopped container to
    capture the same files again. Each capture (and the step as a whole) is
    bounded by a time budget so a slow capture never wedges the pause/delete
    inside the check job's timeout. Never raises.
    """
    if not workspace_archive.archive_enabled():
        return True
    try:
        conversations = await _conversations_for_sandbox(
            conversation_info_service, sandbox_id
        )
    except Exception:
        _logger.exception(
            'sandbox_lifecycle.archive_lookup_failed',
            extra={'sandbox_id': sandbox_id},
        )
        # Could not read who to capture: keep the sandbox for a retry rather
        # than risk tearing it down with uncaptured work.
        return not workspace_archive.archive_required()
    if not conversations:
        # No conversation references it (or all were already deleted): nothing
        # to capture, proceed.
        return True
    safe_to_reap = True
    try:
        async with asyncio.timeout(ARCHIVE_STEP_BUDGET_SECONDS):
            for info in conversations:
                if pause_window is not None and await _captured_when_paused(
                    sandbox_id, info.id.hex, pause_window
                ):
                    _logger.info(
                        'sandbox_lifecycle.archive_already_captured',
                        extra={
                            'sandbox_id': sandbox_id,
                            'conversation_id': str(info.id),
                        },
                    )
                    continue
                workspace_path = info.tags.get(ARCHIVE_WORKSPACE_PATH_TAG_KEY)
                archived = await _capture_with_timeout(
                    sandbox_service,
                    sandbox_id,
                    conversation_id=info.id.hex,
                    workspace_path=workspace_path,
                )
                if not archived:
                    safe_to_reap = False
                    _logger.warning(
                        'sandbox_lifecycle.archive_required_failed',
                        extra={
                            'sandbox_id': sandbox_id,
                            'conversation_id': str(info.id),
                        },
                    )
    except TimeoutError:
        # The whole archive step ran out of budget (many conversations, or a
        # few slow ones). A grouped sandbox can reference many
        # conversations; without this bound the outer check timeout would
        # cancel the capture mid-flight and wedge the reap. Treat the budget
        # running out as a capture failure for the conversations not yet
        # captured: best-effort proceeds, a REQUIRED delete waits for the next
        # sweep.
        _logger.warning(
            'sandbox_lifecycle.archive_step_timed_out',
            extra={
                'sandbox_id': sandbox_id,
                'budget_seconds': ARCHIVE_STEP_BUDGET_SECONDS,
            },
        )
        safe_to_reap = safe_to_reap and not workspace_archive.archive_required()
    return safe_to_reap


async def _capture_with_timeout(
    sandbox_service: ManagedSandboxService,
    sandbox_id: str,
    *,
    conversation_id: str,
    workspace_path: str | None,
) -> bool:
    """Run one conversation's capture inside the per-capture time budget.

    The capture can legitimately take much longer than the check job's 120s
    timeout (``workspace_archive._archive_timeout`` defaults to 660s for the
    agent-server git build on large repos, and the Docker delete path resumes a
    stopped container and waits up to 60s for it to become healthy). Left
    unbounded, the archive-step budget (or the outer check timeout) cancels the
    capture mid-flight: ``CancelledError`` escapes ``except Exception``, the
    transaction rolls back, and pause/delete never run — so a slow capture
    wedges the reap forever, regardless of ``RUNTIME_FILE_ARCHIVE_REQUIRED``.

    Bound each capture well under the archive-step budget. A timeout is a
    capture failure: in best-effort mode the reap proceeds (the workspace stays
    in the container, and the runtime-api idle capture covers Helm-remote); in
    REQUIRED mode a delete is left for the next sweep to retry. Never raises.
    """
    try:
        async with asyncio.timeout(ARCHIVE_CAPTURE_TIMEOUT_SECONDS):
            return await sandbox_service.archive_conversation_workspace(
                sandbox_id,
                conversation_id=conversation_id,
                workspace_path=workspace_path,
            )
    except TimeoutError:
        _logger.warning(
            'sandbox_lifecycle.archive_capture_timed_out',
            extra={
                'sandbox_id': sandbox_id,
                'conversation_id': conversation_id,
                'timeout_seconds': ARCHIVE_CAPTURE_TIMEOUT_SECONDS,
            },
        )
        return not workspace_archive.archive_required()
    except asyncio.CancelledError:
        # The outer check timeout (or shutdown) cancels an in-flight capture by
        # raising CancelledError — a BaseException ``except Exception`` misses.
        # Re-raise so the archive-step budget or check job sees the cancellation
        # and can turn it into a bounded timeout, instead of swallowing it and
        # proceeding as if the capture had completed.
        raise
    except Exception:
        _logger.exception(
            'sandbox_lifecycle.archive_conversation_failed',
            extra={'sandbox_id': sandbox_id, 'conversation_id': conversation_id},
        )
        return not workspace_archive.archive_required()


async def check_sandbox(
    sandbox_id: str,
    *,
    backend: str,
    settings: SandboxLifecycleSettings,
    db_session: AsyncSession,
    sandbox_service: ManagedSandboxService,
    conversation_info_service: AppConversationInfoService,
    now: datetime,
) -> Decision | None:
    """Apply the rules to one sandbox. The caller commits.

    Returns None when the sandbox was left alone because its row is gone, or
    because a pause, resume or delete holds the row right now.
    """
    row = await lock_stored_sandbox_if_free(db_session, backend, sandbox_id)
    if row is None:
        return None

    sandbox = await sandbox_service.get_sandbox(sandbox_id)
    live_status = sandbox.status if sandbox else SandboxStatus.MISSING

    idle_time = None
    if (
        sandbox is not None
        and live_status == SandboxStatus.RUNNING
        and not max_session_due(row, settings, now)
    ):
        idle_time = await sandbox_service.get_idle_time(sandbox)

    decision = decide(row, live_status, idle_time, settings, now)
    log_extra = {
        'sandbox_id': sandbox_id,
        'backend': backend,
        'sandbox_spec_id': row.sandbox_spec_id,
        'reason': decision.reason,
        'idle_time': idle_time,
        'last_active_at': (decision.last_active_at or row.last_active_at).isoformat(),
        'state_changed_at': row.state_changed_at.isoformat(),
    }
    if decision.action == Action.PAUSE:
        # Capture while the runtime is up. Pausing keeps the workspace, so even a
        # REQUIRED capture failure does not hold the pause; the delete retries it.
        await _archive_conversations_for_sandbox(
            sandbox_service, conversation_info_service, sandbox_id
        )
        if (
            decision.reason == Reason.MAX_SESSION
            and workspace_archive.archive_enabled()
        ):
            # The agent may still be working, so the capture above is not final.
            row.last_active_at = datetime.now(UTC)
        # pause_sandbox updates this same row, through the session's identity
        # map, and leaves it running when the provider skips the pause.
        if not await sandbox_service.pause_sandbox(sandbox_id):
            _logger.warning('sandbox_lifecycle.pause_failed', extra=log_extra)
        elif row.lifecycle_state == LifecycleState.PAUSED:
            _logger.info('sandbox_lifecycle.paused', extra=log_extra)
        else:
            _logger.info('sandbox_lifecycle.pause_skipped', extra=log_extra)
    elif decision.action == Action.DELETE:
        # The last step before teardown: capture every conversation's workspace
        # so the delete does not lose work. A REQUIRED failure keeps the sandbox
        # + runtime for the next sweep to retry, instead of tearing it down.
        if not await _archive_conversations_for_sandbox(
            sandbox_service,
            conversation_info_service,
            sandbox_id,
            pause_window=_pause_capture_window(row),
        ):
            _logger.info(
                'sandbox_lifecycle.delete_deferred_for_archive',
                extra=log_extra,
            )
            return decision
        await sandbox_service.delete_sandbox(sandbox_id)
        _logger.info('sandbox_lifecycle.deleted', extra=log_extra)
    elif decision.action == Action.RECORD_PAUSE:
        mark_paused(row)
        _logger.info('sandbox_lifecycle.found_paused', extra=log_extra)
    elif decision.action == Action.RECORD_ACTIVITY:
        assert decision.last_active_at is not None
        row.last_active_at = decision.last_active_at
    return decision

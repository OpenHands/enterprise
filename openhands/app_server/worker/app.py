"""The worker's procrastinate app, and its settings."""

from procrastinate import App, PsycopgConnector
from pydantic import BaseModel, Field

from openhands.app_server.sandbox.lifecycle.tasks import lifecycle
from openhands.app_server.sandbox.opensandbox_templates import opensandbox_templates
from openhands.app_server.worker.housekeeping import housekeeping
from openhands.app_server.worker.scheduled_jobs import ScheduledJobsConfig


class WorkerConfig(BaseModel):
    """Worker settings, from ``OH_WORKER_*`` environment variables."""

    concurrency: int = Field(
        default=10, description='How many jobs the worker runs at once.'
    )
    scheduled_jobs: ScheduledJobsConfig = Field(
        default_factory=ScheduledJobsConfig,
        description='The CronJob jobs this worker schedules, from '
        '``OH_WORKER_SCHEDULED_JOBS_<JOB>``.',
    )


# procrastinate binds each task to the one app its blueprint is added to, so
# there is one app per process. It is given its database connection when it
# runs, with ``app.replace_connector``; until then its connector is never
# opened.
#
# Every task has an explicit name, so that moving its code does not strand jobs
# already in the queue.
app = App(connector=PsycopgConnector())
app.add_tasks_from(housekeeping, namespace='worker')
app.add_tasks_from(lifecycle, namespace='sandbox_lifecycle')
app.add_tasks_from(opensandbox_templates, namespace='opensandbox_templates')

# Only the queues this app's tasks use, so the worker never takes a job it has
# no task for and fails it with TaskNotFound.
QUEUES = ['default']

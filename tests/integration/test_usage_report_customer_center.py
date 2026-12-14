"""Check the Compose worker's usage report in the Customer Center staff UI."""

import os
import subprocess
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
from playwright.sync_api import Page, expect
from pydantic import BaseModel

_WORKER_JOB = """
import asyncio
import json
import os
import time

from openhands.app_server.version import __version__
from openhands.app_server.worker.scheduled_jobs import usage_report
from storage.instance_settings_store import InstanceSettingsStore

async def main():
    if not os.environ.get('LICENSE_SERVER_URL'):
        raise SystemExit('Set LICENSE_SERVER_URL in Compose to a test Customer Center.')
    await usage_report(int(time.time()))
    instance_id = await InstanceSettingsStore.get_or_create_instance_id()
    print('usage-report-e2e ' + json.dumps({
        'instance_id': str(instance_id),
        'version': __version__,
    }))

asyncio.run(main())
"""
_RESULT_PREFIX = 'usage-report-e2e '


class WorkerRelease(BaseModel):
    instance_id: str
    version: str


def run_compose_usage_report() -> WorkerRelease:
    result = subprocess.run(
        [
            'docker',
            'compose',
            'exec',
            '-T',
            '-e',
            'LOG_LEVEL=INFO',
            'worker',
            'python',
            '-',
        ],
        cwd=Path(__file__).resolve().parents[2],
        input=_WORKER_JOB,
        capture_output=True,
        check=True,
        text=True,
        timeout=90,
    )
    if 'usage_report_sent' not in result.stdout + result.stderr:
        pytest.fail(
            'The Compose worker did not get a successful response for its report.'
        )
    for line in result.stdout.splitlines():
        if line.startswith(_RESULT_PREFIX):
            return WorkerRelease.model_validate_json(line.removeprefix(_RESULT_PREFIX))
    pytest.fail(
        'The Compose worker did not return its instance ID and release version.'
    )


_COMPOSE_PROJECT_NAME = os.getenv('COMPOSE_PROJECT_NAME', '')
_ACCOUNT_URL = os.getenv('CUSTOMER_CENTER_E2E_ACCOUNT_URL', '')
_STAFF_EMAIL = os.getenv('CUSTOMER_CENTER_E2E_STAFF_EMAIL', '')
_STAFF_PASSWORD = os.getenv('CUSTOMER_CENTER_E2E_STAFF_PASSWORD', '')


@pytest.mark.skipif(
    not (_ACCOUNT_URL and _STAFF_EMAIL and _STAFF_PASSWORD),
    reason=(
        'Configure CUSTOMER_CENTER_E2E_ACCOUNT_URL, CUSTOMER_CENTER_E2E_STAFF_EMAIL, '
        'and CUSTOMER_CENTER_E2E_STAFF_PASSWORD for the local Compose test.'
    ),
)
def test_staff_see_the_compose_workers_release(page: Page):
    page.goto(urljoin(_ACCOUNT_URL, '/signin'))
    page.get_by_label('Work email').fill(_STAFF_EMAIL)
    page.get_by_label('Password', exact=True).fill(_STAFF_PASSWORD)
    page.get_by_role('button', name='Sign in', exact=True).click()
    expect(page.get_by_role('link', name='Accounts', exact=True)).to_be_visible()

    release = run_compose_usage_report()
    page.goto(_ACCOUNT_URL)

    install = page.get_by_role('region', name=release.instance_id, exact=True)
    version = install.get_by_text('Current version', exact=True).locator('..')
    expect(version.get_by_text(release.version, exact=True)).to_be_visible()


@pytest.mark.skipif(
    not (
        _COMPOSE_PROJECT_NAME
        and _STAFF_EMAIL
        and _STAFF_PASSWORD
        and urlsplit(_ACCOUNT_URL).hostname in ('localhost', '127.0.0.1', '::1')
    ),
    reason='Set an isolated Compose project and local Customer Center staff settings.',
)
def test_staff_see_the_compose_worker_go_from_healthy_to_degraded(page: Page):
    page.goto(urljoin(_ACCOUNT_URL, '/signin'))
    page.get_by_label('Work email').fill(_STAFF_EMAIL)
    page.get_by_label('Password', exact=True).fill(_STAFF_PASSWORD)
    page.get_by_role('button', name='Sign in', exact=True).click()
    expect(page.get_by_role('link', name='Accounts', exact=True)).to_be_visible()

    release = run_compose_usage_report()
    page.goto(_ACCOUNT_URL)
    install = page.get_by_role('region', name=release.instance_id, exact=True)
    health = install.get_by_text('Health', exact=True).locator('..')
    expect(health).to_contain_text('Healthy')

    compose = ['docker', 'compose', '--project-name', _COMPOSE_PROJECT_NAME]
    cwd = Path(__file__).resolve().parents[2]
    try:
        subprocess.run([*compose, 'stop', 'redis'], cwd=cwd, check=True, timeout=40)
        degraded = run_compose_usage_report()
        assert degraded.instance_id == release.instance_id
        page.reload()
        expect(health).to_contain_text('Degraded')
        expect(install.get_by_text('Reporting', exact=True)).to_be_visible()
    finally:
        subprocess.run(
            [*compose, 'up', '-d', '--wait', '--wait-timeout', '30', 'redis'],
            cwd=cwd,
            check=True,
            timeout=45,
        )

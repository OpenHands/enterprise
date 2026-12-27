"""Regression tests for the budget maintenance CronJob entrypoint."""

import ast
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

import run_budget_maintenance
from run_budget_maintenance import BUDGET_PROCESSOR_TYPE


def _budget_maintenance_tree() -> ast.Module:
    source = pathlib.Path(__file__).parent.parent.parent / 'run_budget_maintenance.py'
    return ast.parse(source.read_text())


def test_run_budget_maintenance_sets_immediate_task_delay() -> None:
    tree = _budget_maintenance_tree()
    maintenance_task_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'MaintenanceTask'
    ]

    assert maintenance_task_calls, 'run_budget_maintenance.py should enqueue tasks'
    assert any(
        keyword.arg == 'delay'
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value == 0
        for call in maintenance_task_calls
        for keyword in call.keywords
    ), (
        'Budget maintenance tasks must set delay=0 for deployed DB schemas without '
        'a delay default'
    )


async def test_run_drains_only_budget_tasks() -> None:
    drain = AsyncMock(return_value=0)
    drain_everything = AsyncMock()
    sweep = AsyncMock()

    with (
        patch.object(
            run_budget_maintenance, 'flag_exhausted_personal_workspaces', sweep
        ),
        patch.object(run_budget_maintenance, 'enqueue_budget_tasks', return_value=1),
        patch.object(run_budget_maintenance.run_maintenance_tasks, 'run_tasks', drain),
        patch.object(
            run_budget_maintenance.run_maintenance_tasks, 'main', drain_everything
        ),
    ):
        await run_budget_maintenance.run()

    drain.assert_awaited_once_with(BUDGET_PROCESSOR_TYPE)
    drain_everything.assert_not_awaited()
    sweep.assert_awaited_once_with()


async def test_run_exits_nonzero_when_a_budget_task_fails() -> None:
    drain = AsyncMock(return_value=2)

    with (
        patch.object(run_budget_maintenance, 'enqueue_budget_tasks', return_value=1),
        patch.object(run_budget_maintenance.run_maintenance_tasks, 'run_tasks', drain),
        pytest.raises(SystemExit) as exit_info,
    ):
        await run_budget_maintenance.run()

    assert exit_info.value.code == 1

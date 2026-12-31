"""Tests for the E2B sandbox spec service's defaults."""

from unittest.mock import MagicMock

import pytest

from openhands.app_server.sandbox.e2b_sandbox_spec_service import (
    DEFAULT_AGENT_SERVER_PORT,
    DEFAULT_TEMPLATE_NAME,
    DEFAULT_VSCODE_PORT,
    DEFAULT_WORKING_DIR,
    E2BSandboxSpecInfo,
    E2BSandboxSpecServiceInjector,
    get_default_sandbox_specs,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)


@pytest.fixture
def spec() -> E2BSandboxSpecInfo:
    return E2BSandboxSpecInfo(
        id=DEFAULT_TEMPLATE_NAME,
        command=None,
        working_dir=DEFAULT_WORKING_DIR,
    )


class TestDefaults:
    def test_default_spec(self, monkeypatch):
        monkeypatch.delenv('E2B_TEMPLATE', raising=False)

        specs = get_default_sandbox_specs()

        assert len(specs) == 1
        assert specs[0].id == DEFAULT_TEMPLATE_NAME
        assert specs[0].working_dir == DEFAULT_WORKING_DIR
        assert specs[0].command is None
        assert specs[0].agent_server_port == DEFAULT_AGENT_SERVER_PORT
        assert specs[0].vscode_port == DEFAULT_VSCODE_PORT

    def test_default_spec_from_env(self, monkeypatch):
        monkeypatch.setenv('E2B_TEMPLATE', 'my-template')

        specs = get_default_sandbox_specs()

        assert specs[0].id == 'my-template'

    def test_initial_env_is_empty(self, monkeypatch):
        """Nothing is baked into the spec: it is published verbatim."""
        monkeypatch.setenv('LLM_API_KEY', 'sk-do-not-publish-this')

        assert get_default_sandbox_specs()[0].initial_env == {}


class TestInjector:
    @pytest.mark.asyncio
    async def test_yields_preset_service_with_specs(self, spec):
        injector = E2BSandboxSpecServiceInjector(specs=[spec])

        async with injector.context(MagicMock()) as service:
            assert isinstance(service, PresetSandboxSpecService)
            assert await service.get_sandbox_spec(DEFAULT_TEMPLATE_NAME) == spec
            assert await service.get_default_sandbox_spec() == spec

    @pytest.mark.asyncio
    async def test_yields_default_specs(self, monkeypatch):
        monkeypatch.delenv('E2B_TEMPLATE', raising=False)

        async with E2BSandboxSpecServiceInjector().context(MagicMock()) as service:
            page = await service.search_sandbox_specs()

        assert [item.id for item in page.items] == [DEFAULT_TEMPLATE_NAME]

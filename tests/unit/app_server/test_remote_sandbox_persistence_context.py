from types import MethodType
from unittest.mock import MagicMock

from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
    remote_sandbox_persistence_context,
)
from openhands.app_server.sandbox.docker_sandbox_service import DockerSandboxService
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService


def _service(sandbox_service_cls):
    service = MagicMock()
    service.sandbox_service = MagicMock(spec=sandbox_service_cls)
    service._maybe_append_remote_sandbox_context = MethodType(
        LiveStatusAppConversationService._maybe_append_remote_sandbox_context, service
    )
    return service


def test_context_names_tmp_and_working_dir():
    context = remote_sandbox_persistence_context('/workspace/project')

    assert context.startswith('<SANDBOX_PERSISTENCE>')
    assert '`/tmp`' in context
    assert '`/workspace/project`' in context


def test_runtime_api_sandbox_gets_persistence_context():
    suffix = _service(RemoteSandboxService)._maybe_append_remote_sandbox_context(
        'existing', '/workspace/project/abc'
    )

    assert suffix.startswith('existing\n\n<SANDBOX_PERSISTENCE>')
    assert '`/workspace/project/abc`' in suffix


def test_runtime_api_sandbox_context_is_added_once():
    service = _service(RemoteSandboxService)
    once = service._maybe_append_remote_sandbox_context(None, '/workspace/project')

    assert (
        service._maybe_append_remote_sandbox_context(once, '/workspace/project') == once
    )


def test_other_sandbox_backends_are_unchanged():
    service = _service(DockerSandboxService)

    assert service._maybe_append_remote_sandbox_context('x', '/w') == 'x'
    assert service._maybe_append_remote_sandbox_context(None, '/w') is None

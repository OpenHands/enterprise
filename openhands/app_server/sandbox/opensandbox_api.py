"""The connection to OpenSandbox's lifecycle server."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from opensandbox import SandboxManager
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxException

# Tags the sandboxes and templates the app creates. Fast Sandbox stores metadata
# as Kubernetes labels, so keys must be DNS labels.
MANAGED_METADATA_KEY = 'oh-managed'


@dataclass(frozen=True)
class OpenSandboxApi:
    domain: str
    protocol: str
    key: str = field(repr=False)

    def connection_config(self) -> ConnectionConfig:
        return ConnectionConfig(
            domain=self.domain, protocol=self.protocol, api_key=self.key
        )

    @asynccontextmanager
    async def manager(self) -> AsyncIterator[SandboxManager]:
        manager = await SandboxManager.create(self.connection_config())
        try:
            yield manager
        finally:
            await manager.close()


def is_not_found(exc: SandboxException) -> bool:
    return isinstance(exc, SandboxApiException) and exc.status_code == 404


def is_busy(exc: SandboxException) -> bool:
    """OpenSandbox answers 429 or 503 when no node can take the sandbox yet."""
    return isinstance(exc, SandboxApiException) and exc.status_code in (429, 503)

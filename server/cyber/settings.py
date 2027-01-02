"""How this server is set up for Cyber. Read from the environment on each use.

Nothing here has a working default: a security test needs a sandbox profile
whose only way out is the scope gateway, and a server that is not told which
profile that is refuses to start one.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# The open-weight models a Cyber conversation may use; the first is the one
# the server sets. The user's own model setting is not used in Cyber.
CYBER_MODELS: tuple[str, ...] = ('openhands/glm-5.2', 'openhands/deepseek-v4-flash')


@dataclass(frozen=True)
class CyberSettings:
    # The sandbox spec a security test runs in: the image with the testing
    # tools, in the egress group that can reach only the scope gateway.
    sandbox_spec_id: str | None
    # That egress group. The sandbox is checked against it after it starts.
    egress_group: str | None
    # The scope gateway as a security test's sandbox reaches it,
    # such as ``http://openhands-cyber-gateway:8080``.
    gateway_proxy_url: str | None
    # The gateway's CA certificate (public, PEM text), for the sandbox to
    # trust it.
    gateway_ca_pem: str | None

    @property
    def can_run_tests(self) -> bool:
        return bool(self.sandbox_spec_id and self.gateway_proxy_url)


def cyber_settings() -> CyberSettings:
    def read(name: str) -> str | None:
        return os.environ.get(name, '').strip() or None

    return CyberSettings(
        sandbox_spec_id=read('CYBER_SANDBOX_SPEC_ID'),
        egress_group=read('CYBER_EGRESS_GROUP'),
        gateway_proxy_url=read('CYBER_GATEWAY_PROXY_URL'),
        gateway_ca_pem=read('CYBER_GATEWAY_CA_PEM'),
    )

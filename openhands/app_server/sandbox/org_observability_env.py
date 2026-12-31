"""Point a sandbox's tracing at its organization's own backend.

The agent server sets up tracing once per process from its environment, and
lmnr exports to exactly one backend: ``LMNR_PROJECT_API_KEY`` when set, else
the ``OTEL_*`` endpoint. So an org backend has to *replace* the deployment's,
not be added beside it: a deployment Laminar key left in place would win over
an org OTLP endpoint and send the org's traces to the deployment.
"""

from urllib.parse import quote
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from storage.org_observability import (
    LaminarObservabilityBackend,
    OrgObservabilityConfig,
)
from storage.org_observability_store import get_org_observability

# Every variable that decides where traces go. Mirrors the destination entries
# of software-agent-sdk ``docker_runtime/registry.py::_OBSERVABILITY_ENV_VARS``.
# ``LMNR_INSTRUMENTS`` is left out: it picks instruments, not a destination,
# and the SDK reads an empty value as "enable none".
EXPORTER_ENV_VARS: tuple[str, ...] = (
    'LMNR_PROJECT_API_KEY',
    'LMNR_BASE_URL',
    'LMNR_HTTP_PORT',
    'LMNR_GRPC_PORT',
    'LMNR_FORCE_HTTP',
    'LMNR_SPAN_CONTEXT',
    'OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT',
    'OTEL_ENDPOINT',
    'OTEL_EXPORTER',
    'OTEL_HEADERS',
    'OTEL_PROTOCOL',
    'OTEL_EXPORTER_OTLP_ENDPOINT',
    'OTEL_EXPORTER_OTLP_HEADERS',
    'OTEL_EXPORTER_OTLP_PROTOCOL',
    'OTEL_EXPORTER_OTLP_TRACES_ENDPOINT',
    'OTEL_EXPORTER_OTLP_TRACES_HEADERS',
    'OTEL_EXPORTER_OTLP_TRACES_PROTOCOL',
)


def observability_env(config: OrgObservabilityConfig) -> dict[str, str]:
    """The env that sends a sandbox's traces to ``config`` and nowhere else.

    Deployment variables are overridden with ``''`` rather than left out: a
    k8s or E2B agent server applies its init env with ``os.environ.update``,
    which cannot unset a variable its pod already has. The SDK and lmnr both
    treat an empty value as unset.
    """
    env = dict.fromkeys(EXPORTER_ENV_VARS, '')
    if isinstance(config, LaminarObservabilityBackend):
        env['LMNR_PROJECT_API_KEY'] = config.project_api_key.get_secret_value()
        if config.base_url:
            env['LMNR_BASE_URL'] = config.base_url
        if config.force_http:
            env['LMNR_FORCE_HTTP'] = 'true'
        return env
    env['OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'] = config.endpoint
    env['OTEL_EXPORTER_OTLP_TRACES_PROTOCOL'] = config.protocol
    if config.headers:
        # The OTel spec format lmnr parses: ``k=v`` pairs, URL-encoded values.
        env['OTEL_EXPORTER_OTLP_TRACES_HEADERS'] = ','.join(
            f'{name}={quote(value.get_secret_value(), safe="")}'
            for name, value in config.headers.items()
        )
    return env


async def apply_org_observability(
    environment: dict[str, str],
    credential_org_id: UUID | None,
    session: AsyncSession | None = None,
) -> None:
    """Apply the org's backend after every other launch env, before start.

    An org without one keeps the deployment's tracing configuration.
    """
    if credential_org_id is None:
        return
    config = await get_org_observability(credential_org_id, session)
    if config is not None:
        environment.update(observability_env(config))

"""An org's tracing backend replaces the deployment's in its sandbox env.

The lmnr tests feed the produced env to lmnr's own exporter setup, so they
check where traces would really go, not just which variables are set.
"""

from uuid import uuid4

import pytest
from lmnr.opentelemetry_lib.tracing.exporter import _configure_exporter
from pydantic import SecretStr

from openhands.app_server.sandbox.org_observability_env import (
    EXPORTER_ENV_VARS,
    apply_org_observability,
    observability_env,
)
from openhands.sdk.observability.laminar import _is_otel_backend_laminar
from storage.org_observability import (
    LaminarObservabilityBackend,
    OtlpObservabilityBackend,
    dump_org_observability,
)

DEPLOYMENT_ENV = {
    'LMNR_PROJECT_API_KEY': 'deployment-key',
    'LMNR_BASE_URL': 'https://laminar.deployment.example',
    'OTEL_EXPORTER_OTLP_ENDPOINT': 'https://otel.deployment.example',
    'OTEL_EXPORTER_OTLP_HEADERS': 'x-deployment=1',
    'LMNR_INSTRUMENTS': 'openai',
    'LLM_MODEL': 'gpt',
}
LAMINAR = LaminarObservabilityBackend(
    project_api_key=SecretStr('org-key'),
    base_url='https://laminar.org.example',
)
OTLP = OtlpObservabilityBackend(
    endpoint='https://otel.org.example/v1/traces',
    protocol='http/protobuf',
    headers={
        'Authorization': SecretStr('Basic dXNlcjpw,YXNz='),
        'x-tenant': SecretStr('acme corp'),
    },
)


def _exporter_settings(monkeypatch, tmp_path, env: dict[str, str]) -> dict:
    """What lmnr would export to, given a sandbox env of ``env``."""
    # lmnr falls back to a .env file for an empty variable; there is none here.
    monkeypatch.chdir(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return _configure_exporter(
        base_url=None, port=None, api_key=None, timeout_seconds=30, force_http=False
    )


class TestObservabilityEnv:
    def test_laminar_overrides_every_destination_variable(self):
        env = observability_env(LAMINAR)

        assert set(env) == set(EXPORTER_ENV_VARS)
        assert env['LMNR_PROJECT_API_KEY'] == 'org-key'
        assert env['LMNR_BASE_URL'] == 'https://laminar.org.example'
        assert env['LMNR_FORCE_HTTP'] == ''
        assert env['OTEL_EXPORTER_OTLP_ENDPOINT'] == ''

    def test_laminar_force_http(self):
        config = LAMINAR.model_copy(update={'force_http': True})

        assert observability_env(config)['LMNR_FORCE_HTTP'] == 'true'

    def test_otlp_sets_the_traces_variables_and_blanks_laminar(self):
        env = observability_env(OTLP)

        assert env['LMNR_PROJECT_API_KEY'] == ''
        assert env['OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'] == OTLP.endpoint
        assert env['OTEL_EXPORTER_OTLP_TRACES_PROTOCOL'] == 'http/protobuf'
        assert env['OTEL_EXPORTER_OTLP_TRACES_HEADERS'] == (
            'Authorization=Basic%20dXNlcjpw%2CYXNz%3D,x-tenant=acme%20corp'
        )

    def test_otlp_without_headers_blanks_the_header_variable(self):
        config = OTLP.model_copy(update={'headers': {}})

        assert observability_env(config)['OTEL_EXPORTER_OTLP_TRACES_HEADERS'] == ''

    def test_instrument_selection_is_left_to_the_deployment(self):
        assert 'LMNR_INSTRUMENTS' not in observability_env(OTLP)


class TestLmnrExportsOnlyToTheOrgBackend:
    def test_org_otlp_wins_over_a_deployment_laminar_key(self, monkeypatch, tmp_path):
        settings = _exporter_settings(
            monkeypatch, tmp_path, {**DEPLOYMENT_ENV, **observability_env(OTLP)}
        )

        assert settings['endpoint'] == OTLP.endpoint
        assert settings['headers'] == {
            'Authorization': 'Basic dXNlcjpw,YXNz=',
            'x-tenant': 'acme corp',
        }
        assert settings['force_http'] is True
        assert not _is_otel_backend_laminar()

    def test_org_otlp_over_grpc(self, monkeypatch, tmp_path):
        config = OTLP.model_copy(update={'protocol': 'grpc'})

        settings = _exporter_settings(
            monkeypatch, tmp_path, {**DEPLOYMENT_ENV, **observability_env(config)}
        )

        assert settings['force_http'] is False

    def test_org_laminar_replaces_the_deployment_key_and_url(
        self, monkeypatch, tmp_path
    ):
        settings = _exporter_settings(
            monkeypatch, tmp_path, {**DEPLOYMENT_ENV, **observability_env(LAMINAR)}
        )

        assert settings['endpoint'] == 'https://laminar.org.example:8443'
        assert settings['headers'] == {'authorization': 'Bearer org-key'}

    def test_org_laminar_cloud_ignores_the_deployment_url(self, monkeypatch, tmp_path):
        config = LAMINAR.model_copy(update={'base_url': None})

        settings = _exporter_settings(
            monkeypatch, tmp_path, {**DEPLOYMENT_ENV, **observability_env(config)}
        )

        assert settings['endpoint'] == 'https://api.lmnr.ai:8443'


class TestApplyOrgObservability:
    @pytest.fixture
    async def session(self, async_session_maker):
        async with async_session_maker() as session:
            yield session

    async def test_no_org_keeps_the_deployment_env(self, session):
        env = dict(DEPLOYMENT_ENV)

        await apply_org_observability(env, None, session)

        assert env == DEPLOYMENT_ENV

    async def test_org_without_a_backend_keeps_the_deployment_env(
        self, session, create_org
    ):
        org = create_org()
        env = dict(DEPLOYMENT_ENV)

        await apply_org_observability(env, org.id, session)

        assert env == DEPLOYMENT_ENV

    async def test_org_backend_replaces_the_deployment_one(self, session, create_org):
        org = create_org(observability_config=dump_org_observability(OTLP))
        env = dict(DEPLOYMENT_ENV)

        await apply_org_observability(env, org.id, session)

        assert env == {**DEPLOYMENT_ENV, **observability_env(OTLP)}
        assert env['LMNR_PROJECT_API_KEY'] == ''
        assert env['LLM_MODEL'] == 'gpt'

    async def test_unknown_org_keeps_the_deployment_env(self, session):
        env = dict(DEPLOYMENT_ENV)

        await apply_org_observability(env, uuid4(), session)

        assert env == DEPLOYMENT_ENV

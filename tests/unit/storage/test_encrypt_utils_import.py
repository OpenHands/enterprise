import os
import subprocess
import sys


def test_encrypt_value_works_as_the_first_server_import():
    """Migrations encrypt seeded secrets before any server module is loaded."""
    result = subprocess.run(
        [
            sys.executable,
            '-c',
            'from storage.encrypt_utils import encrypt_value; encrypt_value("x")',
        ],
        env={
            **os.environ,
            'OH_LLM_MODEL_KIND': (
                'server.verified_models.verified_model_router'
                '.SaaSLLMModelServiceInjector'
            ),
            'OPENHANDS_CONFIG_CLS': 'server.config.SaaSServerConfig',
            'POSTHOG_CLIENT_KEY': 'test',
            'JWT_SECRET': 'test',
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-2000:]

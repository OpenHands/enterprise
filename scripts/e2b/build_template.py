#!/usr/bin/env python
"""Build the E2B template the E2B sandbox backend starts sandboxes from.

The template layers the deferred-init agent server on top of the officially
published agent-server image, so a sandbox created from it boots straight into
a listening, dormant uvicorn - `AsyncSandbox.create()` resumes a memory
snapshot of an already-started server rather than installing anything.

    export E2B_API_KEY=...
    export E2B_DOMAIN=...          # e.g. e2b.app, or your self hosted domain
    export E2B_API_URL=...         # self hosted clusters only
    uv run scripts/e2b/build_template.py --init-env init.env

`init.env` holds the app server's public key, which lets only that app server
claim a sandbox. Get it by running this where the app server runs:

    python -m openhands.app_server.sandbox.agent_server_init > init.env

Template builds on a self hosted cluster are worth treating as retryable: an
`internal error occurred` failure part way through generally succeeds on an
identical re-run.
"""

import argparse
import asyncio
import shlex
import sys
from importlib.metadata import version
from pathlib import Path

from e2b import AsyncTemplate, wait_for_port
from e2b.template.main import TemplateFinal

DEFAULT_TEMPLATE_NAME = 'openhands-agent-server'
DEFAULT_IMAGE_REPOSITORY = 'ghcr.io/openhands/agent-server'
AGENT_SERVER_PORT = 8000


def default_image() -> str:
    """The published agent-server image matching the installed SDK."""
    return f'{DEFAULT_IMAGE_REPOSITORY}:{version("openhands-agent-server")}-python'


def read_init_env(path: Path) -> dict[str, str]:
    """The settings in the app server's output, one NAME=value per line."""
    lines = filter(None, path.read_text().splitlines())
    return dict(line.split('=', 1) for line in lines)


def build_template(image: str, init_env: dict[str, str]) -> TemplateFinal:
    env = {'OH_DEFERRED_INIT': '1', **init_env}
    start_cmd = (
        ' '.join(f'{name}={shlex.quote(value)}' for name, value in env.items()) + ' '
        # The agent server binds loopback unless a session API key is
        # configured at boot, and under deferred init there is none, so the
        # bind host has to be spelled out or nothing outside the sandbox can
        # reach it. The dormant gate is what protects it until /api/init lands.
        f'/usr/local/bin/openhands-agent-server --host 0.0.0.0 --port {AGENT_SERVER_PORT}'
    )
    return (
        AsyncTemplate()
        .from_image(image)
        # The image runs as `openhands` and E2B's base layer sets its own non
        # root default, so apt needs an explicit switch to root.
        .set_user('root')
        # `wait_for_port` shells out to `ss`, which the published image does
        # not ship.
        .run_cmd('apt-get update -qq && apt-get install -y -qq iproute2')
        .set_envs(env)
        .set_start_cmd(start_cmd, wait_for_port(AGENT_SERVER_PORT))
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', default=DEFAULT_TEMPLATE_NAME)
    parser.add_argument(
        '--image',
        default=None,
        help='Base image. Defaults to the published agent-server image for the '
        'installed openhands-agent-server version.',
    )
    parser.add_argument(
        '--init-env',
        type=Path,
        required=True,
        help="File with the app server's public key settings. See above.",
    )
    parser.add_argument('--cpu-count', type=int, default=2)
    # 2048 is the size this template has been exercised at end to end. Raising
    # it is only useful if the cluster's nodes can still fit the sandbox: E2B
    # rejects a create it cannot place, and that failure is permanent, not
    # transient.
    parser.add_argument('--memory-mb', type=int, default=2048)
    args = parser.parse_args()

    image = args.image or default_image()
    init_env = read_init_env(args.init_env)

    print(f'Building template {args.name!r} from {image}')
    info = await AsyncTemplate.build(
        build_template(image, init_env),
        name=args.name,
        cpu_count=args.cpu_count,
        memory_mb=args.memory_mb,
        on_build_logs=lambda entry: print(f'  {entry.message}'),
    )
    print(f'\nBuilt {info.name} (template_id={info.template_id})')
    print('\nConfigure the app server with:')
    print('  RUNTIME=e2b')
    print(f'  E2B_TEMPLATE={args.name}')
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))

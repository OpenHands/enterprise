#!/usr/bin/env python
"""Build the OpenSandbox template that OpenHands sandboxes restore from.

The template is a golden snapshot of the published agent-server image with the
agent server already running in deferred-init mode. Each sandbox restores that
snapshot, and the app server sends its config on ``POST /api/init``.

Usage:
    export OPENSANDBOX_DOMAIN=...      # lifecycle server, e.g. localhost:18080
    export OPENSANDBOX_API_KEY=...
    uv run scripts/opensandbox/build_template.py --init-env init.env \
        --publish oci://registry/repository

`init.env` holds the app server's public key, which lets only that app server
claim a sandbox. Get it by running this where the app server runs:

    python -m openhands.app_server.sandbox.agent_server_init > init.env

Give the app server the OPENSANDBOX_TEMPLATE_ID this script prints.
"""

import argparse
import asyncio
import os
import sys
import time
from importlib.metadata import version
from pathlib import Path

from dotenv import dotenv_values
from opensandbox import SandboxManager
from opensandbox.config import ConnectionConfig
from opensandbox.models.templates import (
    CreateTemplateRequest,
    TemplatePhase,
    TemplateReadiness,
)

DEFAULT_IMAGE_REPOSITORY = 'ghcr.io/openhands/agent-server'
AGENT_SERVER_PORT = 8000


def default_image() -> str:
    """The published agent-server image matching the installed SDK."""
    return f'{DEFAULT_IMAGE_REPOSITORY}:{version("openhands-agent-server")}-python'


def template_request(
    args: argparse.Namespace, init_env: dict[str, str]
) -> CreateTemplateRequest:
    # The agent server binds loopback unless a session API key is set at boot.
    # Under deferred init there is none, so the host is spelled out; the
    # dormant gate protects it until /api/init lands.
    start = (
        f'exec /usr/local/bin/openhands-agent-server --host 0.0.0.0 '
        f'--port {AGENT_SERVER_PORT}'
    )
    return CreateTemplateRequest(
        image=args.image,
        publish=args.publish,
        format=args.format,
        resource_limits={'cpu': args.cpu, 'memory': args.memory, 'disk': args.disk},
        entrypoint=['/bin/sh', '-c', start],
        env={'OH_DEFERRED_INIT': '1', **init_env},
        readiness=TemplateReadiness(
            probe=f'tcp://127.0.0.1:{AGENT_SERVER_PORT}', warmup_seconds=120
        ),
        metadata={'purpose': 'openhands-agent-server'},
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--image',
        help='Base image. Defaults to the published agent-server image for the '
        'installed openhands-agent-server version.',
    )
    parser.add_argument(
        '--init-env',
        type=Path,
        required=True,
        help="File with the app server's public key settings. See above.",
    )
    parser.add_argument(
        '--publish',
        required=True,
        help='oci://registry/repository for overlaybd, s3://bucket/prefix for native',
    )
    parser.add_argument(
        '--format',
        choices=['overlaybd', 'native'],
        default='overlaybd',
        help='overlaybd loads blocks on demand and uploads only changed blocks '
        'on pause; native uploads whole files.',
    )
    parser.add_argument('--cpu', default='2')
    parser.add_argument('--memory', default='4Gi')
    # The builder's scratch space is sized from the disk. 10Gi is too small to
    # pack the agent-server image as overlaybd, and an overlaybd disk is sparse.
    parser.add_argument('--disk', default='16Gi')
    parser.add_argument('--timeout', type=int, default=1800)
    args = parser.parse_args()
    args.image = args.image or default_image()

    init_env = dotenv_values(args.init_env, interpolate=False)
    config = ConnectionConfig(
        domain=os.environ['OPENSANDBOX_DOMAIN'],
        protocol=os.getenv('OPENSANDBOX_PROTOCOL', 'http'),
        api_key=os.environ['OPENSANDBOX_API_KEY'],
    )
    async with await SandboxManager.create(config) as manager:
        template = await manager.create_template(template_request(args, init_env))
        print(f'Building template {template.template_id} from {args.image}', flush=True)
        deadline = time.monotonic() + args.timeout
        while True:
            template = await manager.get_template(template.template_id)
            if template.status.phase == TemplatePhase.SUCCEEDED:
                break
            if template.status.phase == TemplatePhase.FAILED:
                print(f'Build failed: {template.status.message}', file=sys.stderr)
                return 1
            if time.monotonic() > deadline:
                print('Timed out waiting for the build', file=sys.stderr)
                return 1
            await asyncio.sleep(5)

    print(f'OPENSANDBOX_TEMPLATE_ID={template.template_id}')
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))

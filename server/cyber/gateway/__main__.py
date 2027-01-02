"""Run the scope gateway: ``python -m server.cyber.gateway``.

Its own process, in its own image (the ``cyber-gateway`` dependency group).
It needs the app's database and, for the check of a sandbox's pod, the
Runtime API, like the app itself.

Settings (environment):

- ``CYBER_GATEWAY_LISTEN_HOST`` (default ``0.0.0.0``), ``CYBER_GATEWAY_LISTEN_PORT``
  (default ``8080``): where sandboxes of the Cyber egress group reach it.
- ``CYBER_GATEWAY_CONFDIR``: the folder with the gateway's CA
  (``mitmproxy-ca.pem``, key and certificate). It may be read-only, such as a
  mounted Secret. Where it holds no CA yet (local development), one is
  created there. The CA's public certificate is what a security test's
  sandbox is given to trust (``CYBER_GATEWAY_CA_PEM`` on the app).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from mitmproxy import options
from mitmproxy.tools.dump import DumpMaster

from server.constants import WEB_HOST
from server.cyber.gateway.addon import ScopeGateway
from server.cyber.safety.local_override import local_test_hostnames

logger = logging.getLogger(__name__)


def confdir(environ: Mapping[str, str]) -> str:
    """The folder mitmproxy keeps its CA in.

    mitmproxy also writes beside its CA, so a CA that is already there is
    used from a private copy: the folder itself may be read-only.
    """
    folder = Path(environ.get('CYBER_GATEWAY_CONFDIR', '~/.mitmproxy')).expanduser()
    ca = folder / 'mitmproxy-ca.pem'
    if not ca.exists():
        return str(folder)
    private = Path(tempfile.mkdtemp(prefix='cyber-gateway-'))
    shutil.copy(ca, private / ca.name)
    return str(private)


def quiet_mitmproxy() -> None:
    """Keep mitmproxy's own reports out of the log, below a warning.

    It reports every connection with its addresses. The gateway's record is
    the addon's: what was refused, for which test, and why. Each of its
    loggers is set, because the app's logging setup gives every logger that
    exists a level of its own.
    """
    for name in ['mitmproxy', *logging.root.manager.loggerDict]:
        if name == 'mitmproxy' or name.startswith('mitmproxy.'):
            logging.getLogger(name).setLevel(logging.WARNING)


async def run() -> None:
    # Refuses to start where the local-development override is not allowed.
    local_test_hostnames(os.environ, web_host=WEB_HOST)
    master = DumpMaster(
        options.Options(
            listen_host=os.environ.get('CYBER_GATEWAY_LISTEN_HOST', '0.0.0.0'),
            listen_port=int(os.environ.get('CYBER_GATEWAY_LISTEN_PORT', '8080')),
            mode=['regular'],
            confdir=confdir(os.environ),
            # The site's own certificate problems are findings, not a reason
            # to stop looking. ``/tls`` reports them.
            ssl_insecure=True,
            # Only HTTP/1 and HTTP/2 over TCP: what the gateway can read.
            http3=False,
            rawtcp=False,
            websocket=False,
        ),
        # Nothing of a request or an answer is printed.
        with_termlog=False,
        with_dumper=False,
    )
    master.addons.add(ScopeGateway())
    quiet_mitmproxy()
    logger.info('cyber_gateway:started')
    await master.run()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())

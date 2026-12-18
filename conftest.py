"""Owns the lifetime of the Postgres container the database tests share.

These hooks live at the repo root so the pytest-xdist controller always loads
them. The controller starts the container, hands its address to each worker
through ``workerinput``, and removes it when the run ends. Because the
controller is the process that created it, Ryuk also removes the container if
the run is killed before these hooks get to run.

It also fills the tree-sitter parser cache before workers start, and gives
every test process one encryption key (see below).
"""

from __future__ import annotations

import os
import time
import warnings

import freezegun
import pytest
from tree_sitter_language_pack import Error as TreeSitterError
from tree_sitter_language_pack import Pack

from tests import postgres_testdb

# One fixed key for every test process: xdist workers that each create their
# own ``~/.openhands/.keys`` key would fail when pytest encrypts and a
# subprocess (e.g. ``alembic`` in ``run_alembic``) decrypts. Set before any
# test module is imported, because ``storage.encrypt_utils`` caches the key
# at import time.
os.environ['JWT_SECRET'] = 'test-jwt-secret'

# freeze_time() getattr()s every attribute of every loaded module, which fires
# kubernetes.client's lazy imports. Those pydantic models then get built
# against FakeDatetime and fail on pydantic 2.14+, leaving the clock patched
# for the rest of the worker's tests.
freezegun.configure(extend_ignore_list=['kubernetes'])


def _prewarm_tree_sitter_cache(attempts: int = 5) -> None:
    """Fetch the tree-sitter parser bundle, retrying a flaky download.

    tree-sitter-language-pack downloads its manifest from GitHub releases on
    first use. The release CDN sometimes answers with an HTML/XML error page
    (e.g. "618 jwt:expired"), which fails to parse as JSON ("expected value at
    line 2 column 1") and is then served from the cache on every later call,
    so each retry has to clear the cache first.
    """
    pack = Pack.new()
    for attempt in range(1, attempts + 1):
        try:
            pack.parser('python')
            return
        except TreeSitterError as e:
            pack.clean_cache()
            if attempt == attempts:
                warnings.warn(
                    f'Could not fetch tree-sitter parsers after {attempts} attempts: {e}',
                    stacklevel=2,
                )
                return
            time.sleep(2**attempt)


def pytest_configure(config: pytest.Config) -> None:
    # An xdist worker is handed the address of the controller's container.
    if hasattr(config, 'workerinput') or config.option.collectonly:
        return
    _prewarm_tree_sitter_cache()
    config.stash[postgres_testdb.TEST_SERVER] = postgres_testdb.start_server()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """Hand each xdist worker the address of this run's postgres.

    ``optionalhook`` because pytest-xdist declares this hook, and without it
    registered pytest rejects the whole conftest.
    """
    test_server = node.config.stash.get(postgres_testdb.TEST_SERVER, None)
    if test_server is not None:
        node.workerinput['pg_host'] = test_server.server.host
        node.workerinput['pg_port'] = test_server.server.port


def pytest_unconfigure(config: pytest.Config) -> None:
    test_server = config.stash.get(postgres_testdb.TEST_SERVER, None)
    if test_server is not None:
        test_server.stop()

"""Read a few files from a remote git repository without downloading the repository.

Every git process runs under ``RLIMIT_FSIZE``, so a download larger than its
budget is stopped by the kernel even when the server ignores ``--filter``. The
clone fetches commits and directory listings only; file contents are fetched
afterwards, for just the files the caller picked.
"""

from __future__ import annotations

import asyncio
import os
import resource
import signal
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_LAZY_FETCH_OFF = {'GIT_NO_LAZY_FETCH': '1'}
_SYMLINK_MODE = '120000'
_MEGABYTE = 1024 * 1024


class GitError(Exception):
    """A git command failed; the message is git's stderr."""


class GitTimeoutError(GitError):
    pass


class GitRefError(GitError):
    """The requested commit could not be fetched."""


class FileTooLargeError(GitError):
    pass


@dataclass(frozen=True)
class TreeFile:
    path: str
    sha: str


def _limit_file_size(max_bytes: int):
    # Runs between fork and exec; keep it to a single syscall.
    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))

    return apply


async def run_git(
    args: list[str],
    *,
    timeout: float,
    max_file_bytes: int,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
) -> bytes:
    """Run git, killing it (and its helpers) on timeout.

    ``max_file_bytes`` caps the size of any single file git writes, which for a
    clone or fetch is the pack it receives.
    """
    proc = await asyncio.create_subprocess_exec(
        'git',
        *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env) if env is not None else None,
        start_new_session=True,
        preexec_fn=_limit_file_size(max_file_bytes),
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except BaseException as e:
        # git forks helpers (remote-https, index-pack); kill the whole group.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        if isinstance(e, TimeoutError):
            raise GitTimeoutError('git timed out') from None
        raise
    if proc.returncode != 0:
        raise GitError(err.decode(errors='replace'))
    return out


async def clone_tree(
    url: str,
    dest: Path,
    *,
    ref: str | None,
    pinned_sha: str | None,
    env: Mapping[str, str] | None,
    timeout: float,
    max_bytes: int,
) -> None:
    """Fetch one commit and its directory listings, with no file contents."""

    async def git(*args: str) -> bytes:
        return await run_git(
            list(args), timeout=timeout, max_file_bytes=max_bytes, env=env
        )

    if pinned_sha:
        await git('init', '--quiet', str(dest))
        await git('-C', str(dest), 'remote', 'add', 'origin', url)
        try:
            await git(
                '-C',
                str(dest),
                'fetch',
                '--quiet',
                '--depth',
                '1',
                '--no-tags',
                '--filter=blob:none',
                'origin',
                pinned_sha,
            )
        except GitTimeoutError:
            raise
        except GitError as e:
            raise GitRefError(str(e)) from None
        await git('-C', str(dest), 'update-ref', '--no-deref', 'HEAD', pinned_sha)
        return
    args = ['clone', '--quiet', '--depth', '1', '--filter=blob:none', '--no-checkout']
    if ref:
        args += ['--branch', ref]
    await git(*args, '--', url, str(dest))


async def list_files(repo: Path, rev: str = 'HEAD') -> list[TreeFile]:
    """Regular files in ``rev``, read from the local tree objects only."""
    out = await run_git(
        ['-C', str(repo), 'ls-tree', '-r', '-z', rev],
        timeout=60,
        max_file_bytes=0,
        env={**os.environ, **_LAZY_FETCH_OFF},
    )
    files = []
    for record in out.split(b'\0'):
        if not record:
            continue
        meta, _, path = record.partition(b'\t')
        mode, kind, sha = meta.decode().split(' ')
        if kind == 'blob' and mode != _SYMLINK_MODE:
            files.append(TreeFile(path=path.decode(), sha=sha))
    return files


async def write_files(
    repo: Path,
    files: list[TreeFile],
    *,
    env: Mapping[str, str] | None,
    timeout: float,
    max_file_bytes: int,
    max_total_bytes: int,
) -> None:
    """Fetch the contents of ``files`` and write them into ``repo``.

    Sizes are checked before anything is written, so ``repo`` grows by at most
    ``max_total_bytes``.
    """
    if not files:
        return
    shas = sorted({f.sha for f in files})
    await run_git(
        [
            '-C',
            str(repo),
            '-c',
            'fetch.negotiationAlgorithm=noop',
            'fetch',
            '--quiet',
            '--no-tags',
            '--no-write-fetch-head',
            '--recurse-submodules=no',
            '--filter=blob:none',
            '--stdin',
            'origin',
        ],
        timeout=timeout,
        max_file_bytes=max_total_bytes + _MEGABYTE,
        env=env,
        stdin=''.join(f'{sha}\n' for sha in shas).encode(),
    )

    local = {**os.environ, **_LAZY_FETCH_OFF}
    sizes = await run_git(
        ['-C', str(repo), 'cat-file', '--batch-check'],
        timeout=60,
        max_file_bytes=0,
        env=local,
        stdin=''.join(f'{sha}\n' for sha in shas).encode(),
    )
    size_of = {}
    for line in sizes.decode().splitlines():
        sha, kind, *rest = line.split(' ')
        if kind != 'blob':
            raise GitError(f'object {sha} was not fetched')
        size_of[sha] = int(rest[0])

    for f in files:
        if size_of[f.sha] > max_file_bytes:
            raise FileTooLargeError(
                f'File too large: {f.path} ({size_of[f.sha]} bytes, '
                f'limit {max_file_bytes})'
            )
    if sum(size_of[sha] for sha in shas) > max_total_bytes:
        raise FileTooLargeError(f'Selected files exceed {max_total_bytes} bytes')

    blobs = await run_git(
        ['-C', str(repo), 'cat-file', '--batch'],
        timeout=timeout,
        max_file_bytes=0,
        env=local,
        stdin=''.join(f'{sha}\n' for sha in shas).encode(),
    )
    content = {}
    offset = 0
    for sha in shas:
        header_end = blobs.index(b'\n', offset)
        size = int(blobs[offset:header_end].split(b' ')[2])
        content[sha] = blobs[header_end + 1 : header_end + 1 + size]
        offset = header_end + 1 + size + 1

    await asyncio.to_thread(_write_all, repo, files, content)


def _write_all(repo: Path, files: list[TreeFile], content: dict[str, bytes]) -> None:
    root = repo.resolve()
    for f in files:
        target = (root / f.path).resolve()
        if not target.is_relative_to(root):
            raise GitError(f'Unsafe path in repository: {f.path}')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content[f.sha])

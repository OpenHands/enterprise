"""bounded_git against real repositories served over file://."""

import asyncio
import os
import stat
import subprocess
from pathlib import Path

import pytest

from openhands.app_server.utils.bounded_git import (
    FileTooLargeError,
    GitError,
    GitTimeoutError,
    clone_tree,
    list_files,
    run_git,
    write_files,
)

MB = 1024 * 1024


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def make_repo(
    path: Path, files: dict[str, int | bytes], filtering: bool = True
) -> Path:
    """A repository holding ``files``; an int value is that many random bytes."""
    subprocess.run(['git', 'init', '--quiet', str(path)], check=True)
    git(path, 'config', 'uploadpack.allowFilter', str(filtering).lower())
    git(path, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
    for name, content in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(os.urandom(content) if isinstance(content, int) else content)
    git(path, 'add', '--all')
    git(path, 'commit', '--quiet', '-m', 'init')
    return path


def disk_bytes(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())


def url(repo: Path) -> str:
    return f'file://{repo}'


async def clone(repo: Path, dest: Path, **kwargs):
    await clone_tree(
        url(repo),
        dest,
        ref=kwargs.pop('ref', None),
        pinned_sha=kwargs.pop('pinned_sha', None),
        env=None,
        timeout=30,
        max_bytes=kwargs.pop('max_bytes', 64 * MB),
    )


@pytest.mark.asyncio
async def test_clone_downloads_directory_listings_but_no_file_contents(tmp_path):
    repo = make_repo(
        tmp_path / 'src', {'SKILL.md': b'---\nname: a\n---\n', 'big.bin': 8 * MB}
    )

    await clone(repo, tmp_path / 'dst')

    assert disk_bytes(tmp_path / 'dst') < MB
    assert {f.path for f in await list_files(tmp_path / 'dst')} == {
        'SKILL.md',
        'big.bin',
    }


@pytest.mark.asyncio
async def test_only_the_named_files_are_fetched(tmp_path):
    repo = make_repo(
        tmp_path / 'src',
        {'.plugin/marketplace.json': b'{}', 'big.bin': 8 * MB, 'app/bundle.js': 4 * MB},
    )
    dst = tmp_path / 'dst'
    await clone(repo, dst)
    wanted = [f for f in await list_files(dst) if f.path == '.plugin/marketplace.json']

    await write_files(
        dst, wanted, env=None, timeout=30, max_file_bytes=MB, max_total_bytes=16 * MB
    )

    assert (dst / '.plugin/marketplace.json').read_bytes() == b'{}'
    assert not (dst / 'big.bin').exists()
    assert disk_bytes(dst) < MB


@pytest.mark.asyncio
async def test_file_over_the_per_file_limit_is_refused_before_it_is_written(tmp_path):
    repo = make_repo(tmp_path / 'src', {'bundle.js': 3 * MB})
    dst = tmp_path / 'dst'
    await clone(repo, dst)

    with pytest.raises(FileTooLargeError, match='bundle.js'):
        await write_files(
            dst,
            await list_files(dst),
            env=None,
            timeout=30,
            max_file_bytes=MB,
            max_total_bytes=16 * MB,
        )

    assert not (dst / 'bundle.js').exists()


@pytest.mark.asyncio
async def test_file_larger_than_the_download_budget_is_cut_off_by_the_kernel(tmp_path):
    repo = make_repo(tmp_path / 'src', {'bundle.js': 6 * MB})
    dst = tmp_path / 'dst'
    await clone(repo, dst)

    with pytest.raises(GitError):
        await write_files(
            dst,
            await list_files(dst),
            env=None,
            timeout=30,
            max_file_bytes=MB,
            max_total_bytes=MB,
        )

    assert disk_bytes(dst) < 2 * MB + 1024 * 64


@pytest.mark.asyncio
async def test_server_that_ignores_the_filter_is_still_stopped_at_the_limit(tmp_path):
    repo = make_repo(tmp_path / 'src', {'big.bin': 6 * MB}, filtering=False)

    with pytest.raises(GitError):
        await clone(repo, tmp_path / 'dst', max_bytes=MB)

    assert not (tmp_path / 'dst').exists() or disk_bytes(tmp_path / 'dst') < 2 * MB


@pytest.mark.asyncio
async def test_commit_sha_is_fetched_alone_not_with_history(tmp_path):
    repo = make_repo(tmp_path / 'src', {'old.md': b'old'})
    old = git(repo, 'rev-parse', 'HEAD')
    (repo / 'new.md').write_bytes(b'new')
    git(repo, 'add', '--all')
    git(repo, 'commit', '--quiet', '-m', 'second')

    await clone(repo, tmp_path / 'dst', pinned_sha=old)

    assert [f.path for f in await list_files(tmp_path / 'dst')] == ['old.md']
    assert git(tmp_path / 'dst', 'rev-parse', 'HEAD') == old


@pytest.mark.asyncio
async def test_symlinks_are_not_listed(tmp_path):
    repo = make_repo(tmp_path / 'src', {'real/SKILL.md': b'x'})
    (repo / 'link').symlink_to('/etc/passwd')
    git(repo, 'add', '--all')
    git(repo, 'commit', '--quiet', '-m', 'link')
    await clone(repo, tmp_path / 'dst')

    assert [f.path for f in await list_files(tmp_path / 'dst')] == ['real/SKILL.md']


def is_running(pid: int) -> bool:
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != 'Z'


@pytest.mark.asyncio
async def test_timeout_kills_git_and_its_helpers(tmp_path, monkeypatch):
    helper_pid = tmp_path / 'helper_pid'
    fake_git = tmp_path / 'bin' / 'git'
    fake_git.parent.mkdir()
    fake_git.write_text(f'#!/bin/bash\nsleep 60 &\necho $! > {helper_pid}\nwait\n')
    fake_git.chmod(fake_git.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('PATH', f'{fake_git.parent}:{os.environ["PATH"]}')

    with pytest.raises(GitTimeoutError):
        await run_git(['clone'], timeout=1, max_file_bytes=MB)

    pid = int(helper_pid.read_text())
    for _ in range(20):
        if not is_running(pid):
            break
        await asyncio.sleep(0.1)
    assert not is_running(pid)

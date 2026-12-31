"""Find GitHub remotes without running Git or printing configuration values."""

import configparser
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

_SKIP = {
    '.cache',
    '.git',
    '.mypy_cache',
    '.nox',
    '.pytest_cache',
    '.ruff_cache',
    '.tox',
    '.venv',
    '__pycache__',
    'node_modules',
    'site-packages',
    'venv',
    'vendor',
}
GITHUB_REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}')
MAX_REPOSITORIES = 16


def _repository(url: str) -> str | None:
    if url.startswith('git@github.com:'):
        path = url.removeprefix('git@github.com:')
    else:
        remote = urlsplit(url)
        if (
            remote.scheme not in {'http', 'https', 'ssh', 'git'}
            or remote.hostname != 'github.com'
            or remote.port is not None
        ):
            return None
        path = remote.path
    path = path.strip('/').removesuffix('.git')
    if GITHUB_REPOSITORY.fullmatch(path) and path.split('/')[1] not in {'.', '..'}:
        return path.lower()
    return None


def _read(path: Path, root: Path, limit: int = 4096) -> str:
    path = path.resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data.decode()


def _config(repo: Path, root: Path) -> str:
    git = repo / '.git'
    if not git.is_dir():
        line = _read(git, root).strip()
        if not line.startswith('gitdir:'):
            raise ValueError
        git = repo / line.removeprefix('gitdir:').strip()
    try:
        common = _read(git / 'commondir', root).strip()
    except FileNotFoundError:
        pass
    else:
        git = git / common
    return _read(git / 'config', root, 256 * 1024)


def repositories(root: Path) -> list[str]:
    names: set[str] = set()
    for count, (path, dirs, files) in enumerate(os.walk(root)):
        if count >= 25_000:
            break
        checkout = '.git' in dirs or '.git' in files
        dirs[:] = sorted(d for d in dirs if d not in _SKIP)
        if not checkout:
            continue
        try:
            config = configparser.RawConfigParser(strict=False)
            config.read_string(_config(Path(path), root))
            for section in config.sections():
                if section.lower().startswith('remote "'):
                    name = _repository(config.get(section, 'url', fallback=''))
                    if name:
                        names.add(name)
                        if len(names) >= MAX_REPOSITORIES:
                            return sorted(names)
        except (OSError, RuntimeError, ValueError, configparser.Error):
            continue
    return sorted(names)


if __name__ == '__main__':
    print(json.dumps(repositories(Path('/workspace'))))

import gzip
import hashlib
import os
import re
import stat
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO, BinaryIO, cast
from uuid import UUID

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_O_PATH = getattr(os, 'O_PATH', 0)
_MAX_DEPTH = 64
_MAX_PATH_BYTES = 4096
_READ_BYTES = 1024 * 1024
_GIT_PRIVATE_ENTRIES = {
    'config',
    'config.worktree',
    'credentials',
    'fetch_head',
    'logs',
}
_REQUIRED_STATE = {
    'meta.json': stat.S_IFREG,
    'base_state.json': stat.S_IFREG,
    'events': stat.S_IFDIR,
}


@contextmanager
def _descriptor(
    path: str | Path, flags: int, parent: int | None = None
) -> Iterator[int]:
    fd = os.open(path, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _entry_stat(parent: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def _exists(parent: int, name: str) -> bool:
    try:
        _entry_stat(parent, name)
    except FileNotFoundError:
        return False
    return True


def _identity(metadata: os.stat_result) -> tuple[int, int]:
    return metadata.st_dev, metadata.st_ino


def _signature(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        *_identity(metadata),
        metadata.st_mode,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _require_unchanged(expected: os.stat_result, current: os.stat_result) -> None:
    if _signature(expected) != _signature(current):
        raise RuntimeError('Capture source changed during packing')


@contextmanager
def _file_content(
    parent: int, name: str, expected: os.stat_result
) -> Iterator[BinaryIO]:
    with ExitStack() as stack:
        if _O_PATH:
            # Check the inode before opening it for I/O if its type was swapped.
            entry = stack.enter_context(
                _descriptor(name, _O_PATH | os.O_NOFOLLOW, parent)
            )
            _require_unchanged(expected, os.fstat(entry))
            stream = stack.enter_context(open(f'/proc/self/fd/{entry}', 'rb'))
        else:
            fd = stack.enter_context(_descriptor(name, _FILE_FLAGS, parent))
            stream = stack.enter_context(os.fdopen(fd, 'rb', closefd=False))
        _require_unchanged(expected, os.fstat(stream.fileno()))
        yield stream
        _require_unchanged(expected, os.fstat(stream.fileno()))


class _FingerprintReader:
    def __init__(self, stream: BinaryIO, update: Callable[[bytes], None]) -> None:
        self.stream = stream
        self.update = update

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(size)
        self.update(data)
        return data


def _add_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    content: _FingerprintReader | None = None,
) -> None:
    archive.addfile(member, content)
    # TarFile retains written headers even in stream mode.
    archive.getmembers().clear()


class _ArchivePass:
    def __init__(
        self,
        device: int,
        max_bytes: int,
        max_files: int,
        archive: tarfile.TarFile | None = None,
    ) -> None:
        self.device = device
        self.max_bytes = max_bytes
        self.remaining_entries = max_files
        self.archive = archive
        self.fingerprint = hashlib.sha256()
        self.file_count = 0
        self.uncompressed_bytes = 0

    def run(self, source: int, conversation: str, workspace_path: str) -> None:
        modern = _exists(source, '.openhands-layout') or not (
            _exists(source, 'project') and _exists(source, 'conversations')
        )
        state = ('conversations', conversation)
        project = tuple(workspace_path.removeprefix('/workspace/').split('/'))

        self._add_directory('workspace')
        self._add_directory('workspace/state')
        self._add_directory('workspace/state/conversations')
        self._tree(
            source,
            ('state', *state) if modern else state,
            f'workspace/state/conversations/{conversation}',
            required=_REQUIRED_STATE,
        )
        self._add_directory('workspace/workspace')
        if len(project) > 1:
            self._add_directory('workspace/workspace/project')
        self._tree(
            source,
            ('workspace', *project) if modern else project,
            f'workspace{workspace_path}',
        )

    def _tree(
        self,
        source: int,
        components: tuple[str, ...],
        arcname: str,
        *,
        required: dict[str, int] | None = None,
    ) -> None:
        with ExitStack() as stack:
            for name in components:
                source = stack.enter_context(
                    _descriptor(name, _DIRECTORY_FLAGS, source)
                )
                metadata = os.fstat(source)
                self._check_device(metadata)
                self._record(name, _identity(metadata))
            self._directory(source, arcname, os.fstat(source), required=required)

    def _directory(
        self,
        fd: int,
        arcname: str,
        metadata: os.stat_result,
        *,
        depth: int = 0,
        inside_git: bool = False,
        required: dict[str, int] | None = None,
    ) -> None:
        if depth > _MAX_DEPTH:
            raise ValueError('Capture directory depth limit exceeded')
        self._record(arcname, _signature(metadata))
        self._add_directory(arcname, metadata.st_mode & 0o777)
        names = self._list_entries(fd)
        if required and any(name not in names for name in required):
            raise ValueError('Required SDK state is missing')

        for name in names:
            lower = name.casefold()
            if lower == '.git-credentials' or (
                inside_git and lower in _GIT_PRIVATE_ENTRIES
            ):
                continue
            child = _entry_stat(fd, name)
            self._check_device(child)
            kind = stat.S_IFMT(child.st_mode)
            regular = kind == stat.S_IFREG and child.st_nlink == 1 and lower != '.git'
            if required and name in required:
                if kind != required[name] or (kind == stat.S_IFREG and not regular):
                    raise ValueError('Required SDK state is unsafe')
            if kind == stat.S_IFDIR:
                with _descriptor(name, _DIRECTORY_FLAGS, fd) as child_fd:
                    _require_unchanged(child, os.fstat(child_fd))
                    self._directory(
                        child_fd,
                        f'{arcname}/{name}',
                        child,
                        depth=depth + 1,
                        inside_git=inside_git or lower == '.git',
                    )
            elif regular:
                self._file(fd, name, f'{arcname}/{name}', child)

        _require_unchanged(metadata, os.fstat(fd))

    def _list_entries(self, fd: int) -> list[str]:
        names: list[str] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                self.remaining_entries -= 1
                if self.remaining_entries < 0:
                    raise ValueError('Capture entry limit exceeded')
                names.append(entry.name)
        names.sort()
        return names

    def _file(
        self, parent: int, name: str, arcname: str, metadata: os.stat_result
    ) -> None:
        self.uncompressed_bytes += metadata.st_size
        if self.uncompressed_bytes > self.max_bytes:
            raise ValueError('Capture byte limit exceeded')
        self.file_count += 1
        self._record(arcname, _signature(metadata))
        with _file_content(parent, name, metadata) as stream:
            reader = _FingerprintReader(stream, self.fingerprint.update)
            if self.archive is not None:
                member = tarfile.TarInfo(arcname)
                member.size = metadata.st_size
                member.mode = metadata.st_mode & 0o777
                _add_member(self.archive, member, reader)
            else:
                remaining = metadata.st_size
                while remaining:
                    chunk = reader.read(min(remaining, _READ_BYTES))
                    if not chunk:
                        raise RuntimeError('Capture source changed during packing')
                    remaining -= len(chunk)

    def _add_directory(self, arcname: str, mode: int = 0o755) -> None:
        if self.archive is not None:
            member = tarfile.TarInfo(arcname)
            member.type = tarfile.DIRTYPE
            member.mode = mode
            _add_member(self.archive, member)

    def _check_device(self, metadata: os.stat_result) -> None:
        if metadata.st_dev != self.device:
            raise ValueError('Capture crosses a filesystem boundary')

    def _record(self, path: str, signature: tuple[int, ...]) -> None:
        name = os.fsencode(path)
        if b'\\' in name or len(name) > _MAX_PATH_BYTES:
            raise ValueError('Capture path is unsafe or too long')
        self.fingerprint.update(name + b'\0' + repr(signature).encode('ascii') + b'\0')


def pack_workspace(
    source: Path,
    output: Path,
    conversation_id: UUID,
    workspace_path: str,
    *,
    capture_key: str,
    max_bytes: int = 8 * 1024**3,
    max_files: int = 100_000,
) -> dict[str, int | str]:
    conversation = conversation_id.hex
    if workspace_path not in (
        '/workspace/project',
        f'/workspace/project/{conversation}',
    ):
        raise ValueError('Invalid capture workspace path')
    if not re.fullmatch(r'[0-9a-f]{64}', capture_key):
        raise ValueError('Invalid capture key')
    if max_bytes < 1 or max_files < 1:
        raise ValueError('Invalid capture limit')
    output = output.parent.resolve(strict=True) / output.name
    if output.parent.is_relative_to(source.resolve(strict=True)):
        raise ValueError('Capture output must be outside the source')

    with (
        _descriptor(source, _DIRECTORY_FLAGS) as root,
        tempfile.NamedTemporaryFile(dir=output.parent) as raw,
    ):
        root_identity = _identity(os.fstat(root))
        with (
            gzip.GzipFile(
                filename='', fileobj=raw, mode='wb', compresslevel=1, mtime=0
            ) as zipped,
            tarfile.open(
                fileobj=cast(IO[bytes], zipped),
                mode='w|',
                format=tarfile.PAX_FORMAT,
                encoding='utf-8',
                # Scope the digest to one capture so it can be erased independently.
                pax_headers={'OPENHANDS.capture': capture_key},
            ) as tar,
        ):
            written = _ArchivePass(root_identity[0], max_bytes, max_files, tar)
            written.run(root, conversation, workspace_path)

        raw.seek(0)
        digest = hashlib.file_digest(raw, 'sha256').hexdigest()
        size = os.fstat(raw.fileno()).st_size
        verified = _ArchivePass(root_identity[0], max_bytes, max_files)
        verified.run(root, conversation, workspace_path)
        if (
            written.fingerprint.digest() != verified.fingerprint.digest()
            or root_identity != _identity(os.stat(source, follow_symlinks=False))
        ):
            raise RuntimeError('Capture source changed during packing')
        os.link(raw.name, output)

    return {
        'archive_sha256': digest,
        'archive_bytes': size,
        'file_count': written.file_count,
        'uncompressed_bytes': written.uncompressed_bytes,
    }

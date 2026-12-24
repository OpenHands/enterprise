import gzip
import hashlib
import json
import math
import os
import re
import stat
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path
from typing import IO, BinaryIO, Never, cast
from uuid import UUID

from openhands.agent_server._secret_redaction import redacted_json_bytes, should_redact
from openhands.sdk.utils.files import is_temp_file

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_O_PATH = getattr(os, 'O_PATH', 0)
_MAX_DEPTH = 64
_MAX_PATH_BYTES = 4096
_READ_BYTES = 1024 * 1024
_MAX_STATE_JSON_BYTES = 8 * _READ_BYTES
_WORKSPACE_ROOT = '/workspace/project'
_CONVERSATION_NAME = re.compile(r'[0-9a-f]{32}')
_NESTED_WORKSPACE = re.compile(rf'{_WORKSPACE_ROOT}/[0-9a-f]{{32}}')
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


def _unique_json_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    values = {}
    for key, value in fields:
        if key in values:
            raise ValueError('Duplicate SDK state JSON field')
        values[key] = value
    return values


def _reject_json_constant(_: str) -> Never:
    raise ValueError('Nonfinite SDK state JSON number')


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _reject_json_constant(value)
    return number


def _load_state_json(data: bytes) -> object:
    return json.loads(
        data.decode('utf-8'),
        object_pairs_hook=_unique_json_fields,
        parse_constant=_reject_json_constant,
        parse_float=_finite_json_float,
    )


def _workspace_binding(meta: object, conversation: str) -> str | None:
    if not isinstance(meta, dict) or meta.get('id') != conversation:
        return None
    workspace = meta.get('workspace')
    if not isinstance(workspace, dict):
        return None
    working_dir = workspace.get('working_dir')
    return working_dir if isinstance(working_dir, str) else None


def _redact_json_record(data: bytes, path: Path) -> bytes:
    try:
        # The SDK helper also returns None for malformed input.
        scalar = isinstance(_load_state_json(data), str)
        if scalar:
            redacted = redacted_json_bytes(b'[' + data + b']', path)
            return data if redacted is None else redacted[1:-1]
        redacted = redacted_json_bytes(data, path)
        return data if redacted is None else redacted
    except (ValueError, RecursionError):
        raise ValueError('SDK state contains invalid JSON') from None


def _project_state_json(reader: _FingerprintReader, size: int, path: Path) -> bytes:
    if size > _MAX_STATE_JSON_BYTES:
        raise ValueError('Capture SDK state JSON byte limit exceeded')
    data = reader.read(size)
    if len(data) != size:
        raise RuntimeError('Capture source changed during packing')
    if path.suffix.lower() != '.jsonl':
        return _redact_json_record(data, path)
    json_path = path.with_suffix('.json')
    projected = BytesIO()
    for line in BytesIO(data):
        if line.strip():
            projected.write(_redact_json_record(line.removesuffix(b'\n'), json_path))
            if line.endswith(b'\n'):
                projected.write(b'\n')
        else:
            projected.write(line)
        if projected.tell() > _MAX_STATE_JSON_BYTES:
            raise ValueError('Capture SDK state JSON byte limit exceeded')
    return projected.getvalue()


def _add_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    content: _FingerprintReader | BytesIO | None = None,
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
        self.scope_fingerprint = hashlib.sha256()
        self.file_count = 0
        self.source_bytes = 0
        self.uncompressed_bytes = 0

    def run(self, source: int, conversation: str, workspace_path: str) -> None:
        self.conversation = conversation
        self.workspace_path = workspace_path
        modern = _exists(source, '.openhands-layout') or not (
            _exists(source, 'project') and _exists(source, 'conversations')
        )
        catalog = ('state', 'conversations') if modern else ('conversations',)
        project = ('workspace', 'project') if modern else ('project',)
        nested = workspace_path != _WORKSPACE_ROOT

        if self.archive is not None:
            self._check_scopes(source, catalog, project)
        self._add_directory('workspace')
        self._add_directory('workspace/state')
        self._add_directory('workspace/state/conversations')
        self._tree(
            source,
            (*catalog, conversation),
            f'workspace/state/conversations/{conversation}',
            sdk_state=True,
        )
        self._add_directory('workspace/workspace')
        if nested:
            self._add_directory('workspace/workspace/project')
        self._tree(
            source,
            (*project, conversation) if nested else project,
            f'workspace{workspace_path}',
        )
        if self.archive is None:
            self._check_scopes(source, catalog, project)

    def _check_scopes(
        self, source: int, catalog: tuple[str, ...], project: tuple[str, ...]
    ) -> None:
        with ExitStack() as stack:
            projects = source
            for name in catalog:
                source = stack.enter_context(
                    _descriptor(name, _DIRECTORY_FLAGS, source)
                )
                metadata = os.fstat(source)
                self._check_device(metadata)
                self.scope_fingerprint.update(repr(_identity(metadata)).encode('ascii'))
            metadata = os.fstat(source)
            names = self._list_entries(source)
            if self.workspace_path == _WORKSPACE_ROOT:
                if names != [self.conversation]:
                    raise ValueError('Root workspace has ambiguous SDK state')
            else:
                if self.conversation not in names:
                    raise ValueError('Required SDK state is missing')
                for part in project:
                    projects = stack.enter_context(
                        _descriptor(part, _DIRECTORY_FLAGS, projects)
                    )
                    self._check_device(os.fstat(projects))
                for name in names:
                    if name != self.conversation:
                        self._check_sibling_scope(source, name, projects)
            _require_unchanged(metadata, os.fstat(source))
            self.scope_fingerprint.update(repr(_signature(metadata)).encode('ascii'))

    def _check_sibling_scope(
        self, parent: int, conversation: str, projects: int
    ) -> None:
        if not _CONVERSATION_NAME.fullmatch(conversation):
            raise ValueError('Nested workspace has ambiguous SDK state')
        self._count_entry()
        try:
            with _descriptor(conversation, _DIRECTORY_FLAGS, parent) as directory:
                sibling = os.fstat(directory)
                self._check_device(sibling)
                metadata = _entry_stat(directory, 'meta.json')
                self._check_device(metadata)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ValueError('Sibling SDK workspace metadata is unsafe')
                if metadata.st_size > _MAX_STATE_JSON_BYTES:
                    raise ValueError('Capture SDK state JSON byte limit exceeded')
                self._count_source_bytes(metadata.st_size)
                with _file_content(directory, 'meta.json', metadata) as stream:
                    data = stream.read(metadata.st_size)
                    if len(data) != metadata.st_size:
                        raise RuntimeError('Capture source changed during packing')
                    try:
                        working_dir = _workspace_binding(
                            _load_state_json(data), conversation
                        )
                    except (ValueError, RecursionError):
                        raise ValueError(
                            'Sibling SDK state contains invalid JSON'
                        ) from None
                _require_unchanged(metadata, _entry_stat(directory, 'meta.json'))
            if _identity(sibling) != _identity(_entry_stat(parent, conversation)):
                raise RuntimeError('Capture source changed during packing')
        except FileNotFoundError:
            raise ValueError('Sibling SDK workspace metadata is missing') from None

        if (
            working_dir is None
            or not _NESTED_WORKSPACE.fullmatch(working_dir)
            or working_dir == self.workspace_path
        ):
            raise ValueError('Sibling SDK workspace is ambiguous or overlaps capture')
        try:
            directory_stat = _entry_stat(projects, working_dir.rsplit('/', 1)[1])
        except FileNotFoundError:
            pass
        else:
            self._check_device(directory_stat)
            if not stat.S_ISDIR(directory_stat.st_mode):
                raise ValueError('Sibling workspace must be a directory')
        binding = (conversation, _identity(sibling), _signature(metadata), working_dir)
        self.scope_fingerprint.update(repr(binding).encode('ascii'))

    def _tree(
        self,
        source: int,
        components: tuple[str, ...],
        arcname: str,
        *,
        sdk_state: bool = False,
    ) -> None:
        with ExitStack() as stack:
            for name in components:
                source = stack.enter_context(
                    _descriptor(name, _DIRECTORY_FLAGS, source)
                )
                metadata = os.fstat(source)
                self._check_device(metadata)
                self._record(name, _identity(metadata))
            self._directory(source, arcname, os.fstat(source), sdk_state=sdk_state)

    def _directory(
        self,
        fd: int,
        arcname: str,
        metadata: os.stat_result,
        *,
        depth: int = 0,
        inside_git: bool = False,
        sdk_state: bool,
    ) -> None:
        if depth > _MAX_DEPTH:
            raise ValueError('Capture directory depth limit exceeded')
        self._record(arcname, _signature(metadata))
        self._add_directory(arcname, metadata.st_mode & 0o777)
        names = self._list_entries(fd)
        required = _REQUIRED_STATE if sdk_state and depth == 0 else None
        if required and any(name not in names for name in required):
            raise ValueError('Required SDK state is missing')

        for name in names:
            lower = name.casefold()
            if lower == '.git-credentials' or (
                inside_git and lower in _GIT_PRIVATE_ENTRIES
            ):
                continue
            state_path = Path(name) if sdk_state else None
            if state_path is not None and (
                (depth == 0 and name == 'acp') or is_temp_file(state_path)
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
                        sdk_state=sdk_state,
                    )
            elif regular:
                redact = (
                    state_path if state_path and should_redact(state_path) else None
                )
                self._file(fd, name, f'{arcname}/{name}', child, redact)

        _require_unchanged(metadata, os.fstat(fd))

    def _list_entries(self, fd: int) -> list[str]:
        names: list[str] = []
        with os.scandir(fd) as entries:
            for entry in entries:
                self._count_entry()
                names.append(entry.name)
        names.sort()
        return names

    def _count_entry(self) -> None:
        self.remaining_entries -= 1
        if self.remaining_entries < 0:
            raise ValueError('Capture entry limit exceeded')

    def _count_source_bytes(self, size: int) -> None:
        self.source_bytes += size
        if self.source_bytes > self.max_bytes:
            raise ValueError('Capture byte limit exceeded')

    def _file(
        self,
        parent: int,
        name: str,
        arcname: str,
        metadata: os.stat_result,
        redact: Path | None,
    ) -> None:
        self._count_source_bytes(metadata.st_size)
        self.file_count += 1
        self._record(arcname, _signature(metadata))
        with _file_content(parent, name, metadata) as stream:
            reader = _FingerprintReader(stream, self.fingerprint.update)
            if self.archive is None:
                remaining = metadata.st_size
                while remaining:
                    chunk = reader.read(min(remaining, _READ_BYTES))
                    if not chunk:
                        raise RuntimeError('Capture source changed during packing')
                    remaining -= len(chunk)
                return

            content: _FingerprintReader | BytesIO = reader
            size = metadata.st_size
            if redact is not None:
                payload = _project_state_json(reader, size, redact)
                if (
                    arcname
                    == f'workspace/state/conversations/{self.conversation}/meta.json'
                ):
                    if (
                        _workspace_binding(json.loads(payload), self.conversation)
                        != self.workspace_path
                    ):
                        raise ValueError('SDK workspace does not match the capture')
                size = len(payload)
                if size > _MAX_STATE_JSON_BYTES:
                    raise ValueError('Capture SDK state JSON byte limit exceeded')
                content = BytesIO(payload)
            self.uncompressed_bytes += size
            if self.uncompressed_bytes > self.max_bytes:
                raise ValueError('Capture byte limit exceeded')
            member = tarfile.TarInfo(arcname)
            member.size = size
            member.mode = metadata.st_mode & 0o777
            _add_member(self.archive, member, content)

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
        _WORKSPACE_ROOT,
        f'{_WORKSPACE_ROOT}/{conversation}',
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
            or written.scope_fingerprint.digest() != verified.scope_fingerprint.digest()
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

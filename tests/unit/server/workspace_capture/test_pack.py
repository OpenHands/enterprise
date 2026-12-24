import hashlib
import json
import os
import tarfile
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import pytest

from server.workspace_capture import pack
from server.workspace_capture.pack import pack_workspace

CONVERSATION = UUID('3ebbc64a-6c2c-4c0a-a53b-e87d1c847790')
OTHER = UUID('038dd26e-9ecd-455b-9433-7837c3feaacc')
KEY = 'a' * 64
PROJECT = '/workspace/project'
NESTED_PROJECT = f'{PROJECT}/{CONVERSATION.hex}'
OTHER_PROJECT = f'{PROJECT}/{OTHER.hex}'
STATE = {
    'meta.json': json.dumps(
        {'id': CONVERSATION.hex, 'workspace': {'working_dir': PROJECT}}
    ).encode(),
    'base_state.json': b'{"state":"started"}',
    'events/event-00000-10000000.json': b'{"source":"user"}',
}


def _sibling_metadata(working_dir: str = OTHER_PROJECT) -> bytes:
    return json.dumps(
        {'id': OTHER.hex, 'workspace': {'working_dir': working_dir}}
    ).encode()


def _write(path: Path, data: bytes = b'project') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _volume(
    root: Path, *, legacy: bool = False, isolated: bool = False
) -> tuple[Path, Path]:
    if not legacy:
        _write(root / '.openhands-layout', b'2\n')
    project = root / ('project' if legacy else 'workspace/project')
    if isolated:
        project /= CONVERSATION.hex
    _write(project / 'README.md')
    state = (
        root / ('conversations' if legacy else 'state/conversations') / CONVERSATION.hex
    )
    for name, data in STATE.items():
        _write(state / name, data)
    if isolated:
        meta = json.loads(STATE['meta.json'])
        meta['workspace']['working_dir'] += f'/{CONVERSATION.hex}'
        _write(state / 'meta.json', json.dumps(meta).encode())
    return project, state


def _files(archive: tarfile.TarFile) -> dict[str, bytes]:
    files = {}
    for member in archive:
        if member.isfile():
            stream = archive.extractfile(member)
            assert stream is not None
            files[member.name] = stream.read()
        else:
            assert member.isdir()
    return files


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('isolated', [False, True])
def test_pack_has_canonical_reader_paths(tmp_path: Path, legacy: bool, isolated: bool):
    source = tmp_path / 'source'
    project, state = _volume(source, legacy=legacy, isolated=isolated)
    _write(source / 'root-credentials', b'unrelated')
    if legacy:
        _write(source / 'workspace' / 'user-owned', b'unrelated')
        _write(source / 'state' / 'user-owned', b'unrelated')
    if isolated:
        _write(state.parent / OTHER.hex / 'meta.json', _sibling_metadata())
        _write(state.parent / OTHER.hex / 'base_state.json', b'unrelated state')
        _write(project.parent / OTHER.hex / 'README.md', b'unrelated workspace')
        _write(project.parent / 'shared.txt', b'unrelated shared file')

    workspace_path = f'{PROJECT}/{CONVERSATION.hex}' if isolated else PROJECT
    output = tmp_path / 'archive.tar.gz'
    stats = pack_workspace(
        source, output, CONVERSATION, workspace_path, capture_key=KEY
    )

    with tarfile.open(output, 'r:gz') as archive:
        assert archive.pax_headers == {'OPENHANDS.capture': KEY}
        files = _files(archive)
        assert archive.getmember('workspace').isdir()
        assert archive.getmember(f'workspace{workspace_path}').isdir()
    assert files == {
        f'workspace{workspace_path}/README.md': b'project',
        **{
            f'workspace/state/conversations/{CONVERSATION.hex}/{name}': (
                state / name
            ).read_bytes()
            for name in STATE
        },
    }
    raw = output.read_bytes()
    assert stats == {
        'archive_sha256': hashlib.sha256(raw).hexdigest(),
        'archive_bytes': len(raw),
        'file_count': len(files),
        'uncompressed_bytes': sum(map(len, files.values())),
    }
    assert output.stat().st_mode & 0o777 == 0o600


def test_pack_retries_are_deterministic_per_capture(tmp_path: Path):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    _write(project / 'é' / ('a' * 110))
    first, retry, another = (tmp_path / name for name in ('first', 'retry', 'another'))
    stats = pack_workspace(source, first, CONVERSATION, PROJECT, capture_key=KEY)

    os.utime(project / 'README.md', (0, 0))
    assert (
        pack_workspace(source, retry, CONVERSATION, PROJECT, capture_key=KEY) == stats
    )
    assert first.read_bytes() == retry.read_bytes()
    assert (
        pack_workspace(source, another, CONVERSATION, PROJECT, capture_key='b' * 64)[
            'archive_sha256'
        ]
        != stats['archive_sha256']
    )
    with tarfile.open(another, 'r:gz') as archive:
        assert archive.pax_headers == {'OPENHANDS.capture': 'b' * 64}
        assert archive.getmember(f'workspace{PROJECT}/é/{"a" * 110}').isfile()


def test_pack_omits_links_special_files_and_git_credentials(tmp_path: Path):
    source = tmp_path / 'source'
    project, state = _volume(source)
    outside = tmp_path / 'outside'
    _write(outside / 'secret', b'private value')
    (project / 'link-dir').symlink_to(outside, target_is_directory=True)
    (state / 'link-file').symlink_to(outside / 'secret')
    os.link(outside / 'secret', project / 'hardlink')
    os.mkfifo(project / 'fifo')
    _write(project / '.git-credentials', b'private value')
    _write(project / '.git' / 'config', b'private value')
    _write(project / '.git' / 'FETCH_HEAD', b'private value')
    _write(project / '.git' / 'logs' / 'HEAD', b'private value')
    _write(project / '.git' / 'modules' / 'sub' / 'config.worktree', b'private value')
    _write(project / 'worktree' / '.git', b'gitdir: /outside')
    _write(project / '.git' / 'HEAD', b'ref: refs/heads/main')
    _write(project / '.git' / 'modules' / 'sub' / 'objects' / 'object', b'git object')

    output = tmp_path / 'archive'
    pack_workspace(source, output, CONVERSATION, PROJECT, capture_key=KEY)

    with tarfile.open(output, 'r:gz') as archive:
        files = _files(archive)
        assert set(files) == {
            f'workspace{PROJECT}/README.md',
            f'workspace{PROJECT}/.git/HEAD',
            f'workspace{PROJECT}/.git/modules/sub/objects/object',
            *(
                f'workspace/state/conversations/{CONVERSATION.hex}/{path}'
                for path in STATE
            ),
        }
        assert all('/logs' not in name for name in archive.getnames())


def test_pack_projects_sdk_state_only(tmp_path: Path):
    source = tmp_path / 'source'
    project, state = _volume(source)
    raw = b'{"agent":{"llm":{"api_key":"plaintext","aws_session_token":"token"}},"registry":["gAAAAAencrypted"]}'
    _write(state / 'base_state.json', raw)
    _write(
        state / 'events' / 'history.JSONL',
        b' {"message":"preserve formatting"} \n\n'
        + '{"message":"line\u2028separator","llm_api_key":"nested"}\n'.encode()
        + b'"gAAAAAencrypted"',
    )
    _write(state / 'acp' / 'codex' / 'auth.json', b'{"auth":"private"}')
    _write(state / '.base_state.json.save.tmp', b'{"api_key":"unfinished')
    _write(state / 'events' / 'owner_lease.tmp', b'{')
    _write(state / 'events' / 'acp' / 'stats.json', b'{"num_tokens":1}')
    _write(state / 'events' / 'report.txt', b'unchanged')
    _write(project / 'acp' / 'auth.json', raw)
    _write(project / 'draft.tmp', b'workspace content')

    output = tmp_path / 'archive'
    stats = pack_workspace(source, output, CONVERSATION, PROJECT, capture_key=KEY)

    with tarfile.open(output, 'r:gz') as archive:
        files = _files(archive)
        state_root = f'workspace/state/conversations/{CONVERSATION.hex}'
        assert f'{state_root}/acp' not in archive.getnames()
        assert all(not name.startswith(f'{state_root}/acp/') for name in files)
        assert all(
            not name.endswith('.tmp') for name in files if name.startswith(state_root)
        )
    assert json.loads(files[f'{state_root}/base_state.json']) == {
        'agent': {'llm': {'api_key': '**********', 'aws_session_token': '**********'}},
        'registry': ['**********'],
    }
    first, blank, second, scalar = files[f'{state_root}/events/history.JSONL'].split(
        b'\n'
    )
    assert first == b' {"message":"preserve formatting"} '
    assert blank == b''
    assert json.loads(second) == {
        'message': 'line\u2028separator',
        'llm_api_key': '**********',
    }
    assert json.loads(scalar) == '**********'
    assert files[f'{state_root}/events/acp/stats.json'] == b'{"num_tokens":1}'
    assert files[f'{state_root}/events/report.txt'] == b'unchanged'
    assert files[f'workspace{PROJECT}/acp/auth.json'] == raw
    assert files[f'workspace{PROJECT}/draft.tmp'] == b'workspace content'
    assert stats['file_count'] == len(files)
    assert stats['uncompressed_bytes'] == sum(map(len, files.values()))


@pytest.mark.parametrize(
    ('name', 'data'),
    [
        ('base_state.json', b'{"api_key":"partial'),
        ('base_state.json', b'{"message":"\xff"}'),
        ('base_state.json', b'{"api_key":"hidden","api_key":""}'),
        ('base_state.json', b'{"number":NaN}'),
        ('base_state.json', b'{"api_key":"hidden","number":1e999}'),
        ('base_state.json', b'[' * 1200 + b'0' + b']' * 1200),
        ('events/history.jsonl', b'{"api_key":"hidden"}\n{"api_key":"partial'),
    ],
)
def test_pack_rejects_malformed_sdk_json(tmp_path: Path, name: str, data: bytes):
    source = tmp_path / 'source'
    _, state = _volume(source)
    _write(state / name, data)

    with pytest.raises(ValueError, match='SDK state contains invalid JSON'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_bounds_sdk_json_input(tmp_path: Path):
    source = tmp_path / 'source'
    _, state = _volume(source)
    with (state / 'base_state.json').open('wb') as stream:
        stream.truncate(8 * 1024**2 + 1)

    with pytest.raises(ValueError, match='Capture SDK state JSON byte limit exceeded'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('name', ['base_state.json', 'events/history.jsonl'])
def test_pack_bounds_sdk_json_after_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    source = tmp_path / 'source'
    _, state = _volume(source)
    raw = b'{"api_key":"x","padding":"' + b' ' * 34 + b'"}'
    _write(state / name, raw)
    monkeypatch.setattr(pack, '_MAX_STATE_JSON_BYTES', 64)
    assert len(raw) < 64

    with pytest.raises(ValueError, match='Capture SDK state JSON byte limit exceeded'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_bounds_total_archived_bytes_after_redaction(tmp_path: Path):
    source = tmp_path / 'source'
    project, state = _volume(source)
    raw = b'{"api_key":"x"}'
    _write(state / 'base_state.json', raw)
    source_bytes = (
        len(raw)
        + (project / 'README.md').stat().st_size
        + sum(len(data) for name, data in STATE.items() if name != 'base_state.json')
    )
    with pytest.raises(ValueError, match='Capture byte limit exceeded'):
        pack_workspace(
            source,
            tmp_path / 'archive',
            CONVERSATION,
            PROJECT,
            capture_key=KEY,
            max_bytes=source_bytes,
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize(
    'path',
    [
        f'{PROJECT}/{OTHER.hex}',
        f'{PROJECT}/{CONVERSATION.hex}/..',
        f'{PROJECT}/{CONVERSATION.hex.upper()}',
        '/workspace//project',
        '/workspace/project/',
        '/workspace/project-sibling',
        'workspace/project',
    ],
)
def test_pack_requires_exact_scope(tmp_path: Path, path: str):
    with pytest.raises(ValueError, match='Invalid capture workspace path'):
        pack_workspace(
            tmp_path / 'source',
            tmp_path / 'archive',
            CONVERSATION,
            path,
            capture_key=KEY,
        )


@pytest.mark.parametrize('key', ['a' * 63, 'F' * 64, 'a' * 64 + '\n'])
def test_pack_rejects_malformed_capture_key(tmp_path: Path, key: str):
    with pytest.raises(ValueError, match='Invalid capture key'):
        pack_workspace(
            tmp_path / 'source',
            tmp_path / 'archive',
            CONVERSATION,
            PROJECT,
            capture_key=key,
        )


@pytest.mark.parametrize('name', ['meta.json', 'base_state.json', 'events'])
def test_pack_requires_sdk_state(tmp_path: Path, name: str):
    source = tmp_path / 'source'
    _, state = _volume(source)
    if name == 'events':
        next((state / name).iterdir()).unlink()
        (state / name).rmdir()
    else:
        (state / name).unlink()

    with pytest.raises(ValueError, match='Required SDK state is missing'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('replacement', ['symlink', 'hardlink'])
def test_pack_requires_safe_sdk_state(tmp_path: Path, replacement: str):
    source = tmp_path / 'source'
    _, state = _volume(source)
    meta = state / 'meta.json'
    outside = tmp_path / 'outside'
    meta.rename(outside)
    if replacement == 'symlink':
        meta.symlink_to(outside)
    else:
        os.link(outside, meta)

    with pytest.raises(ValueError, match='Required SDK state is unsafe'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert set(tmp_path.iterdir()) == {source, outside}


def test_pack_refuses_symlinked_workspace_without_falling_back(tmp_path: Path):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    _volume(source, legacy=True)
    outside = tmp_path / 'outside'
    project.rename(outside)
    project.symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert set(tmp_path.iterdir()) == {source, outside}


@pytest.mark.parametrize('entries', ['directories', 'symlinks'])
def test_pack_bounds_listed_entries(tmp_path: Path, entries: str):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    for index in range(10):
        child = project / str(index)
        if entries == 'directories':
            child.mkdir()
        else:
            child.symlink_to(project / 'README.md')

    with pytest.raises(ValueError, match='Capture entry limit exceeded'):
        pack_workspace(
            source,
            tmp_path / 'archive',
            CONVERSATION,
            PROJECT,
            capture_key=KEY,
            max_files=10,
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_bounds_data_and_directory_depth(tmp_path: Path):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    output = tmp_path / 'archive'
    with pytest.raises(ValueError, match='Capture byte limit exceeded'):
        pack_workspace(
            source, output, CONVERSATION, PROJECT, capture_key=KEY, max_bytes=1
        )

    (project / Path(*(['d'] * 66))).mkdir(parents=True)
    with pytest.raises(ValueError, match='Capture directory depth limit exceeded'):
        pack_workspace(source, output, CONVERSATION, PROJECT, capture_key=KEY)
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('mutate_on', ['README.md', 'z.txt'])
@pytest.mark.parametrize('coarse_timestamps', [False, True])
def test_pack_rejects_same_size_changes_during_or_after_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate_on: str,
    coarse_timestamps: bool,
):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    _write(project / 'z.txt')
    readme = project / 'README.md'
    before = readme.stat()
    addfile = tarfile.TarFile.addfile
    signature = pack._signature
    if coarse_timestamps:
        monkeypatch.setattr(
            pack, '_signature', lambda metadata: signature(metadata)[:-2]
        )

    def mutate(
        archive: tarfile.TarFile,
        member: tarfile.TarInfo,
        fileobj: BinaryIO | None = None,
    ) -> None:
        addfile(archive, member, fileobj)
        if member.name.endswith(f'/{mutate_on}'):
            readme.write_bytes(b'changed')
            os.utime(readme, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(tarfile.TarFile, 'addfile', mutate)
    with pytest.raises(RuntimeError, match='Capture source changed'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_checks_original_state_bytes_when_redacted_contents_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source = tmp_path / 'source'
    _, state = _volume(source)
    base = state / 'base_state.json'
    _write(base, b'{"api_key":"first"}')
    addfile = tarfile.TarFile.addfile
    signature = pack._signature
    monkeypatch.setattr(pack, '_signature', lambda metadata: signature(metadata)[:-2])

    def mutate(
        archive: tarfile.TarFile,
        member: tarfile.TarInfo,
        fileobj: BinaryIO | None = None,
    ) -> None:
        addfile(archive, member, fileobj)
        if member.name.endswith('/base_state.json'):
            _write(base, b'{"api_key":"other"}')

    monkeypatch.setattr(tarfile.TarFile, 'addfile', mutate)
    with pytest.raises(RuntimeError, match='Capture source changed'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize(
    'replacement', ['symlink', 'file', 'fifo', 'directory-symlink']
)
def test_pack_rejects_entry_replaced_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    entry = project / 'README.md'
    if replacement == 'directory-symlink':
        entry = project / 'subdir'
        _write(entry / 'original')
    outside = tmp_path / 'outside'
    outside.write_bytes(b'foreign')
    real_open = os.open

    def swap(path, flags, mode=0o777, *, dir_fd=None):
        if path == entry.name:
            entry.rename(project / 'old-entry')
            if replacement == 'symlink':
                entry.symlink_to(outside)
            elif replacement == 'directory-symlink':
                entry.symlink_to(outside.parent, target_is_directory=True)
            elif replacement == 'fifo':
                os.mkfifo(entry)
            else:
                outside.rename(entry)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, 'open', swap)
    with pytest.raises((OSError, RuntimeError)):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert set(tmp_path.iterdir()) <= {source, outside}


def test_pack_tolerates_changes_to_excluded_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source = tmp_path / 'source'
    project, state = _volume(source, isolated=True)
    sibling = state.parent / OTHER.hex
    sibling_project = 'b' * 32
    _write(sibling / 'meta.json', _sibling_metadata(f'{PROJECT}/{sibling_project}'))
    addfile = tarfile.TarFile.addfile

    def mutate(
        archive: tarfile.TarFile,
        member: tarfile.TarInfo,
        fileobj: BinaryIO | None = None,
    ) -> None:
        addfile(archive, member, fileobj)
        if member.name.endswith('/README.md'):
            _write(sibling / 'base_state.json', b'unrelated state')
            _write(
                project.parent / sibling_project / 'README.md', b'unrelated workspace'
            )

    monkeypatch.setattr(tarfile.TarFile, 'addfile', mutate)
    output = tmp_path / 'archive'
    pack_workspace(
        source, output, CONVERSATION, f'{PROJECT}/{CONVERSATION.hex}', capture_key=KEY
    )
    with tarfile.open(output, 'r:gz') as archive:
        assert all(
            OTHER.hex not in name and sibling_project not in name
            for name in archive.getnames()
        )


def test_pack_does_not_replace_an_existing_output(tmp_path: Path):
    source = tmp_path / 'source'
    _volume(source)
    output = tmp_path / 'archive'
    output.write_bytes(b'existing archive')

    with pytest.raises(FileExistsError):
        pack_workspace(source, output, CONVERSATION, PROJECT, capture_key=KEY)
    assert output.read_bytes() == b'existing archive'
    assert set(tmp_path.iterdir()) == {source, output}


def test_pack_does_not_write_to_source(tmp_path: Path):
    source = tmp_path / 'source'
    project, _ = _volume(source)
    with pytest.raises(ValueError, match='Capture output must be outside the source'):
        pack_workspace(
            source, project / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(project.iterdir()) == [project / 'README.md']


@pytest.mark.parametrize('legacy', [False, True])
def test_pack_rejects_sibling_alias_to_target(tmp_path: Path, legacy: bool):
    source = tmp_path / 'source'
    project, state = _volume(source, legacy=legacy, isolated=True)
    _write(state.parent / OTHER.hex / 'meta.json', _sibling_metadata())
    (project.parent / OTHER.hex).symlink_to(project, target_is_directory=True)
    output = tmp_path / 'out.tar.gz'
    with pytest.raises(ValueError, match='Sibling workspace must be a directory'):
        pack_workspace(source, output, CONVERSATION, NESTED_PROJECT, capture_key=KEY)
    assert not output.exists()


def test_pack_rejects_unregistered_sibling_for_root(tmp_path: Path):
    source = tmp_path / 'source'
    _, state = _volume(source)
    _write(state.parent / OTHER.hex / 'meta.json', b'{}')
    with pytest.raises(ValueError, match='ambiguous SDK state'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize(
    'working_dir',
    [
        PROJECT,
        NESTED_PROJECT,
        f'{NESTED_PROJECT}/subproject',
        f'{OTHER_PROJECT}/../{CONVERSATION.hex}',
        f'{OTHER_PROJECT}\n',
        '/outside',
    ],
)
def test_pack_rejects_unscoped_sibling_workspace(tmp_path: Path, working_dir: str):
    source = tmp_path / 'source'
    _, state = _volume(source, isolated=True)
    _write(state.parent / OTHER.hex / 'meta.json', _sibling_metadata(working_dir))

    with pytest.raises(
        ValueError, match='Sibling SDK workspace is ambiguous or overlaps'
    ):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, NESTED_PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize(
    'data',
    [
        b'{"workspace":',
        b'{}',
        STATE['meta.json'],
        b'{"id":"038dd26e9ecd455b94337837c3feaacc","workspace":{"working_dir":"/other","working_dir":"/workspace/project"}}',
    ],
)
def test_pack_rejects_ambiguous_sibling_metadata(tmp_path: Path, data: bytes):
    source = tmp_path / 'source'
    _, state = _volume(source, isolated=True)
    _write(state.parent / OTHER.hex / 'meta.json', data)

    with pytest.raises(ValueError, match='Sibling SDK'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, NESTED_PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('kind', ['missing', 'symlink', 'hardlink', 'fifo'])
def test_pack_requires_safe_sibling_metadata(tmp_path: Path, kind: str):
    source = tmp_path / 'source'
    _, state = _volume(source, isolated=True)
    sibling = state.parent / OTHER.hex / 'meta.json'
    sibling.parent.mkdir()
    if kind == 'symlink':
        sibling.symlink_to(state / 'meta.json')
    elif kind == 'hardlink':
        os.link(state / 'meta.json', sibling)
    elif kind == 'fifo':
        os.mkfifo(sibling)

    with pytest.raises(ValueError, match='Sibling SDK workspace metadata is'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, NESTED_PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('during_verification', [False, True])
def test_pack_rejects_changing_sibling_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_verification: bool
):
    source = tmp_path / 'source'
    _, state = _volume(source, isolated=True)
    sibling = state.parent / OTHER.hex / 'meta.json'
    _write(sibling, _sibling_metadata())
    signature = pack._signature
    copy = pack._ArchivePass._file
    monkeypatch.setattr(pack, '_signature', lambda metadata: signature(metadata)[:-2])

    def mutate(archive_pass, parent, name, arcname, metadata, redact):
        copy(archive_pass, parent, name, arcname, metadata, redact)
        if (
            name == 'README.md'
            and (archive_pass.archive is None) == during_verification
        ):
            _write(sibling, _sibling_metadata(f'{PROJECT}/{"a" * 32}'))

    monkeypatch.setattr(pack._ArchivePass, '_file', mutate)
    with pytest.raises(RuntimeError, match='Capture source changed'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, NESTED_PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_counts_sibling_metadata_against_limits(tmp_path: Path):
    source = tmp_path / 'source'
    project, state = _volume(source, isolated=True)
    sibling = state.parent / OTHER.hex / 'meta.json'
    _write(sibling, _sibling_metadata())
    output = tmp_path / 'archive'
    target_bytes = (project / 'README.md').stat().st_size + sum(
        (state / name).stat().st_size for name in STATE
    )
    with pytest.raises(ValueError, match='Capture byte limit exceeded'):
        pack_workspace(
            source,
            output,
            CONVERSATION,
            NESTED_PROJECT,
            capture_key=KEY,
            max_bytes=target_bytes + sibling.stat().st_size - 1,
        )
    with pytest.raises(ValueError, match='Capture entry limit exceeded'):
        pack_workspace(
            source, output, CONVERSATION, NESTED_PROJECT, capture_key=KEY, max_files=7
        )
    assert list(tmp_path.iterdir()) == [source]


def test_pack_bounds_sibling_json_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source = tmp_path / 'source'
    _, state = _volume(source, isolated=True)
    _write(state.parent / OTHER.hex / 'meta.json', _sibling_metadata() + b' ' * 256)
    monkeypatch.setattr(pack, '_MAX_STATE_JSON_BYTES', 256)

    with pytest.raises(ValueError, match='Capture SDK state JSON byte limit exceeded'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, NESTED_PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize('wrong_id', [False, True])
def test_pack_checks_persisted_workspace_binding(tmp_path: Path, wrong_id: bool):
    source = tmp_path / 'source'
    _, state = _volume(source)
    data = json.loads(STATE['meta.json'])
    if wrong_id:
        data['id'] = OTHER.hex
    else:
        data['workspace']['working_dir'] += f'/{OTHER.hex}'
    _write(state / 'meta.json', json.dumps(data).encode())
    with pytest.raises(ValueError, match='does not match'):
        pack_workspace(
            source, tmp_path / 'archive', CONVERSATION, PROJECT, capture_key=KEY
        )
    assert list(tmp_path.iterdir()) == [source]

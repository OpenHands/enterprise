import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from google.cloud.storage.client import Client as StorageClient

from server.workspace_capture.contract import destination
from server.workspace_capture.inbox import Inbox, is_fresh
from server.workspace_capture.objects import RawStore
from server.workspace_capture.pack import pack_workspace

_logger = logging.getLogger(__name__)
_SOURCE = Path('/source')
_ARCHIVE = Path('/scratch/workspace.tar.gz')
_SOURCE_KINDS = frozenset({'persistent_volume_claim', 'volume_snapshot'})
_SOURCE_UID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def collect(
    inbox: Inbox,
    store: RawStore,
    key: str,
    runtime_id: str,
    source_kind: str,
    source_uid: str,
) -> bool | None:
    if source_kind not in _SOURCE_KINDS or not _SOURCE_UID.fullmatch(source_uid):
        _logger.warning('Invalid workspace capture source')
        return False

    request = inbox.get(key)
    if request is None:
        return None
    capture, _ = request
    if (
        capture.key != key
        or capture.runtime_id != runtime_id
        or not is_fresh(capture, datetime.now(UTC))
    ):
        _logger.warning(
            'Workspace capture request is expired or does not match the Job'
        )
        return False

    if store.staged(capture):
        return True
    try:
        stats = pack_workspace(
            _SOURCE,
            _ARCHIVE,
            capture.conversation_id,
            capture.workspace_path,
            capture_key=capture.key,
        )
        captured_at = datetime.now(UTC)
        current = inbox.get(key)
        if current is None:
            return None
        if current != request or not is_fresh(capture, datetime.now(UTC)):
            _logger.warning(
                'Workspace capture request changed or expired during packing'
            )
            return False

        store.stage(
            capture,
            _ARCHIVE,
            stats,
            captured_at,
            source_kind=source_kind,
            source_uid=source_uid,
        )
    finally:
        _ARCHIVE.unlink(missing_ok=True)
    _logger.info('Workspace capture staged for %s', capture.key)
    return True


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    try:
        identity = tuple(
            os.environ[name]
            for name in (
                'CAPTURE_KEY',
                'CAPTURE_RUNTIME_ID',
                'CAPTURE_SOURCE_KIND',
                'CAPTURE_SOURCE_UID',
            )
        )
        bucket = StorageClient(project=destination().project).bucket(
            destination().bucket
        )
        result = collect(Inbox(bucket), RawStore(bucket), *identity)
        if result is None:
            _logger.info('Workspace capture request withdrawn for %s', identity[0])
            return 0
        return 0 if result else 1
    except Exception as exc:
        _logger.error('Workspace capture collector failed (%s)', type(exc).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

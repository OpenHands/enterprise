import json
import re
from datetime import datetime

from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud.storage.bucket import Bucket

from server.workspace_capture.contract import SOURCE_WINDOW, Capture, destination

_KEY = re.compile(r'[a-f0-9]{64}')
_TIMEOUT = (3, 10)
_MAX_REQUEST_BYTES = 2048
_PAGE_SIZE = 8


def is_fresh(capture: Capture, now: datetime) -> bool:
    return now - SOURCE_WINDOW < capture.requested_at <= now < capture.expires_at


def _name(key: str) -> str:
    if not _KEY.fullmatch(key):
        raise ValueError('Invalid workspace capture key')
    return f'{destination().prefix}/delete-requests/{key}.json'


def _encode(capture: Capture) -> bytes:
    return json.dumps(capture.to_dict(), sort_keys=True, separators=(',', ':')).encode()


class Inbox:
    def __init__(self, bucket: Bucket) -> None:
        if bucket.name != destination().bucket:
            raise ValueError('Capture requires the staging workspace archive bucket')
        self._bucket = bucket

    def submit(self, capture: Capture) -> None:
        blob = self._bucket.blob(_name(capture.key))
        try:
            blob.upload_from_string(
                _encode(capture),
                content_type='application/json',
                if_generation_match=0,
                timeout=_TIMEOUT,
                retry=None,
            )
        except PreconditionFailed:
            existing = self.get(capture.key)
            if existing is None or existing[0] != capture:
                raise ValueError('Conflicting workspace capture request') from None

    def get(self, key: str) -> tuple[Capture, int] | None:
        name = _name(key)
        info = self._bucket.get_blob(name, timeout=_TIMEOUT, retry=None)
        if info is None:
            return None
        generation = info.generation
        size = info.size
        if (
            generation is None
            or generation <= 0
            or size is None
            or not 0 < size <= _MAX_REQUEST_BYTES
        ):
            raise ValueError('Invalid workspace capture request metadata')

        try:
            # Match the live object even when the bucket keeps old generations.
            raw = self._bucket.blob(name).download_as_bytes(
                if_generation_match=generation,
                raw_download=True,
                timeout=_TIMEOUT,
                retry=None,
            )
        except NotFound:
            return None
        except PreconditionFailed:
            raise ValueError('Workspace capture request changed') from None

        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or not all(
                isinstance(value, str) for value in data.values()
            ):
                raise ValueError
            capture = Capture.from_dict(data)
            if capture.key != key or raw != _encode(capture):
                raise ValueError
        except (KeyError, ValueError, OverflowError, RecursionError):
            raise ValueError('Invalid workspace capture request') from None
        return capture, generation

    def remove(self, capture: Capture) -> None:
        existing = self.get(capture.key)
        if existing is None:
            return
        saved, generation = existing
        if saved != capture:
            raise ValueError('Conflicting workspace capture request')
        try:
            self._bucket.delete_blob(
                _name(capture.key),
                if_generation_match=generation,
                timeout=_TIMEOUT,
                retry=None,
            )
        except NotFound:
            pass
        except PreconditionFailed:
            raise ValueError('Workspace capture request changed') from None

    def list_page(self, page_token: str | None) -> tuple[list[str], str | None]:
        prefix = f'{destination().prefix}/delete-requests/'
        iterator = self._bucket.list_blobs(
            prefix=prefix,
            page_token=page_token,
            page_size=_PAGE_SIZE,
            max_results=_PAGE_SIZE,
            fields='nextPageToken,items(name)',
            timeout=_TIMEOUT,
            retry=None,
        )
        keys = []
        for blob in next(iterator.pages, ()):
            key = blob.name.removeprefix(prefix).removesuffix('.json')
            if _KEY.fullmatch(key) and blob.name == _name(key):
                keys.append(key)
        return keys, iterator.next_page_token

import hashlib
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

DESTINATION_ENV = 'WORKSPACE_DELETE_CAPTURE_DESTINATION'
SOURCE_WINDOW = timedelta(minutes=30)


@dataclass(frozen=True)
class Destination:
    project: str
    bucket: str
    prefix: str


def destination() -> Destination:
    project = os.getenv('GCP_PROJECT', '')
    uri = os.getenv(DESTINATION_ENV, '')
    match = re.fullmatch(
        r'gs://(staging-[a-z0-9-]{1,55})/([a-z0-9-]+(?:/[a-z0-9-]+)*)', uri
    )
    if (
        len(uri) > 512
        or not match
        or not re.fullmatch(r'staging-[a-z0-9-]{1,22}', project)
    ):
        raise ValueError('Missing or invalid staging workspace archive destination')
    return Destination(project, match[1], match[2])


@dataclass(frozen=True)
class Capture:
    key: str
    conversation_id: UUID
    sandbox_id: str
    runtime_id: str
    workspace_path: str
    requested_at: datetime
    expires_at: datetime
    paused_at: datetime | None = None

    @staticmethod
    def key_for(
        conversation_id: UUID,
        sandbox_id: str,
        runtime_id: str | None = None,
        paused_at: datetime | None = None,
    ) -> str:
        if paused_at is None:
            value = f'conversation-delete-v1:{sandbox_id}:{conversation_id.hex}'
        else:
            if not runtime_id or paused_at.utcoffset() is None:
                raise ValueError('Missing pause identity')
            stamp = paused_at.astimezone(UTC).isoformat()
            value = f'conversation-pause-v1:{sandbox_id}:{conversation_id.hex}:{runtime_id}:{stamp}'
        return hashlib.sha256(value.encode()).hexdigest()

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r'[a-z0-9]{8,40}', self.runtime_id)
            or not re.fullmatch(r'[a-zA-Z0-9_-]{1,63}', self.sandbox_id)
            or self.key
            != self.key_for(
                self.conversation_id, self.sandbox_id, self.runtime_id, self.paused_at
            )
            or self.workspace_path
            not in (
                '/workspace/project',
                f'/workspace/project/{self.conversation_id.hex}',
            )
            or self.requested_at.tzinfo is None
            or self.expires_at.tzinfo is None
            or self.expires_at <= self.requested_at
            or (self.paused_at is not None and self.paused_at > self.requested_at)
        ):
            raise ValueError('Invalid workspace capture')

    def to_dict(self) -> dict[str, str]:
        data = asdict(self)
        if self.paused_at is None:
            del data['paused_at']
        else:
            data['paused_at'] = self.paused_at.astimezone(UTC).isoformat()
        return {
            **data,
            'conversation_id': self.conversation_id.hex,
            'requested_at': self.requested_at.isoformat(),
            'expires_at': self.expires_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> 'Capture':
        return cls(
            key=data['key'],
            conversation_id=UUID(data['conversation_id']),
            sandbox_id=data['sandbox_id'],
            runtime_id=data['runtime_id'],
            workspace_path=data['workspace_path'],
            requested_at=datetime.fromisoformat(data['requested_at']),
            expires_at=datetime.fromisoformat(data['expires_at']),
            paused_at=datetime.fromisoformat(data['paused_at'])
            if 'paused_at' in data
            else None,
        )

"""A synthetic GitHub.com for brokered GitHub tests: the App token check, the
repository, the member's App installations, and Git Smart HTTP.

Everything is invented: ids, names, tokens and client credentials. Tests set
the attributes to change what GitHub answers, and read ``requests`` to see
what reached it.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

import httpx

CLIENT_ID = 'Iv23synthetic0client'
CLIENT_SECRET = 'synthetic-client-secret'
APP_ID = 424242
GITHUB_USER_ID = 9001
OWNER_ID = 7001
INSTALLATION_ID = 5150
REPOSITORY_ID = 880088
REPOSITORY = 'synthetic-org/private-repo'
USER_TOKEN = 'ghu_synthetic_user_token'


class _StreamedBody(httpx.AsyncByteStream):
    """A body that arrives as a stream, so the relay really streams it."""

    def __init__(self, body: bytes):
        middle = len(body) // 2
        self._chunks = (body[:middle], body[middle:]) if body else ()

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        pass


@dataclass
class FakeGitHub:
    token: str = USER_TOKEN
    token_app_client_id: str = CLIENT_ID
    token_user_id: int = GITHUB_USER_ID
    token_status: int = 200
    repository_id: int = REPOSITORY_ID
    full_name: str = REPOSITORY
    private: bool = True
    pull: bool = True
    push: bool = True
    repository_status: int = 200
    repository_redirect: bool = False
    installation_app_id: int = APP_ID
    installation_owner_id: int = OWNER_ID
    installation_contents: str | None = 'write'
    installation_suspended: bool = False
    api_status: int | None = None
    git_status: int = 200
    git_body: bytes = b'001e# service=git-upload-pack\n0000'
    requests: list[httpx.Request] = field(default_factory=list)
    bodies: list[bytes] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def api_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == 'api.github.com']

    def git_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == 'github.com']

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        if request.url.host == 'api.github.com':
            if self.api_status is not None:
                return httpx.Response(self.api_status)
            return self._api(request)
        if request.url.host == 'github.com':
            return httpx.Response(
                self.git_status,
                headers={
                    'content-type': 'application/x-git-upload-pack-advertisement',
                    'set-cookie': 'github_session=x',
                },
                stream=_StreamedBody(self.git_body),
            )
        return httpx.Response(599)

    def _bearer_ok(self, request: httpx.Request) -> bool:
        return request.headers.get('authorization') == f'Bearer {self.token}'

    def _api(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == 'POST' and path == f'/applications/{CLIENT_ID}/token':
            expected = base64.b64encode(f'{CLIENT_ID}:{CLIENT_SECRET}'.encode())
            if request.headers.get('authorization') != f'Basic {expected.decode()}':
                return httpx.Response(401)
            if json.loads(request.content).get('access_token') != self.token:
                return httpx.Response(404)
            if self.token_status != 200:
                return httpx.Response(self.token_status)
            return httpx.Response(
                200,
                json={
                    'id': 1,
                    'app': {'client_id': self.token_app_client_id, 'name': 'Synth'},
                    'user': {'id': self.token_user_id, 'login': 'synthetic-user'},
                },
            )
        if not self._bearer_ok(request):
            return httpx.Response(401)
        if request.method == 'GET' and path in (
            f'/repositories/{REPOSITORY_ID}',
            f'/repos/{REPOSITORY}',
        ):
            if self.repository_redirect:
                return httpx.Response(
                    301, headers={'location': 'https://api.github.com/x'}
                )
            if self.repository_status != 200:
                return httpx.Response(self.repository_status)
            return httpx.Response(
                200,
                json={
                    'id': self.repository_id,
                    'full_name': self.full_name,
                    'private': self.private,
                    'owner': {'id': OWNER_ID, 'login': 'synthetic-org'},
                    'permissions': {'pull': self.pull, 'push': self.push},
                },
            )
        if request.method == 'GET' and path == '/user/installations':
            permissions = {'metadata': 'read'}
            if self.installation_contents is not None:
                permissions['contents'] = self.installation_contents
            return httpx.Response(
                200,
                json={
                    'total_count': 2,
                    'installations': [
                        {
                            'id': 1,
                            'app_id': self.installation_app_id + 1,
                            'account': {'id': self.installation_owner_id},
                            'permissions': {'contents': 'write'},
                            'suspended_at': None,
                        },
                        {
                            'id': INSTALLATION_ID,
                            'app_id': self.installation_app_id,
                            'account': {'id': self.installation_owner_id},
                            'permissions': permissions,
                            'suspended_at': (
                                '2026-01-01T00:00:00Z'
                                if self.installation_suspended
                                else None
                            ),
                        },
                    ],
                },
            )
        return httpx.Response(404)

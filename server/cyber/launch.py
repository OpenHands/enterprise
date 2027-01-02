"""Starting a Cyber conversation.

A Cyber conversation is one of two things, and nothing else starts one:

- a **security test** of a verified domain (``cyber_domain_id``). It is
  approved by ``safety.run_guard`` before anything is allocated, and runs in
  a new sandbox of the Cyber profile, whose only way out is the scope gateway;
- an agent that **fixes one finding** (``cyber_fix_finding_id``) in a
  repository the user has connected. It runs in an ordinary sandbox, which
  has no credential for the scope gateway and so no route to the tested site.

In both, the server sets the agent, the model and the sandbox. What the client
sent for them is dropped.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from fastapi import HTTPException, status

from server.cyber.records import record_cyber_event
from server.cyber.safety.run_guard import RunRefused, approve_run
from server.cyber.safety.verification import DnsTxtResolver, TxtResolver
from server.cyber.settings import CYBER_MODELS, cyber_settings
from server.services.audit_service import (
    CYBER_FIX_STARTED,
    CYBER_RUN_REFUSED,
    CYBER_RUN_STARTED,
    TARGET_CYBER_DOMAIN,
    TARGET_CYBER_FINDING,
    TARGET_CYBER_RUN,
)
from storage.cyber import RUN_FAILED, CyberDomain, CyberFinding, CyberRun
from storage.cyber_store import CyberNotFoundError, CyberStore

logger = logging.getLogger(__name__)

CYBER_FLAVOR = 'cyber'
RUN_REFUSED_CODE = 'cyber_run_refused'

# Where a security test's sandbox finds its way out. In memory, not on the
# sandbox volume. The tools of the Cyber image read these files.
SCOPE_DIR = '/dev/shm/openhands-cyber'
PROXY_URL_FILE = f'{SCOPE_DIR}/proxy-url'
SCOPE_FILE = f'{SCOPE_DIR}/scope'
CA_FILE = f'{SCOPE_DIR}/ca.pem'

_REFUSAL_MESSAGES = {
    'not_verified': '{hostname} is not verified. Finish verifying it, then try again.',
    'verification_unavailable': (
        'The DNS lookup for {hostname} got no answer. Try again in a moment.'
    ),
    'not_authorized': 'Confirm that you may test {hostname}, then try again.',
    'unknown_domain': 'That domain was not found.',
}

store = CyberStore()


def get_txt_resolver() -> TxtResolver:
    return DnsTxtResolver()


def gateway_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class CyberLaunch:
    """A Cyber start that was approved, and what the server decided for it."""

    kind: Literal['test', 'fix']
    org_id: UUID
    user_id: UUID
    domain: CyberDomain | None = None
    authorization_id: UUID | None = None
    finding: CyberFinding | None = None
    run: CyberRun | None = field(default=None, init=False)

    @property
    def agent(self) -> str:
        """The folder under ``server/flavors/agents`` this conversation gets."""
        return 'cyber-test' if self.kind == 'test' else 'cyber-fixer'

    async def bind(
        self,
        *,
        conversation_id: UUID,
        sandbox: Any,
        sandbox_service: Any,
        workspace: Any,
        upload: Any,
        repository: str | None,
        branch: str | None,
    ) -> None:
        """Tie the approved start to its conversation and sandbox.

        For a security test this is where the sandbox gets its only way out.
        Any failure fails the start and ends the test.
        """
        if self.kind == 'fix':
            assert self.finding is not None and repository is not None
            await store.create_fix_run(
                self.finding,
                user_id=self.user_id,
                conversation_id=conversation_id,
                repository=repository,
                base_branch=branch,
            )
            await record_cyber_event(
                org_id=self.org_id,
                user_id=self.user_id,
                action=CYBER_FIX_STARTED,
                target_type=TARGET_CYBER_FINDING,
                target_id=str(self.finding.id),
                target_name=None,
            )
            return

        assert self.domain is not None and self.authorization_id is not None
        settings = cyber_settings()
        await _require_cyber_sandbox(sandbox, sandbox_service, self.domain)
        token = secrets.token_urlsafe(32)
        self.run = await store.create_run(
            domain=self.domain,
            user_id=self.user_id,
            conversation_id=conversation_id,
            authorization_id=self.authorization_id,
            gateway_token_digest=gateway_token_digest(token),
        )
        try:
            files = {
                PROXY_URL_FILE: _proxy_url(settings.gateway_proxy_url, self.run, token),
                SCOPE_FILE: self.domain.hostname,
            }
            if settings.gateway_ca_pem:
                files[CA_FILE] = settings.gateway_ca_pem
            made = await workspace.execute_command(
                f'mkdir -p {SCOPE_DIR} && chmod 700 {SCOPE_DIR}', '/'
            )
            if made.exit_code:
                raise RuntimeError('The sandbox could not be prepared.')
            for path, content in files.items():
                if not await upload(workspace, path, content):
                    raise RuntimeError('The sandbox could not be prepared.')
            await store.mark_run_running(
                self.run.id, str(sandbox.id), datetime.now(timezone.utc)
            )
        except Exception:
            await self.fail()
            raise
        await record_cyber_event(
            org_id=self.org_id,
            user_id=self.user_id,
            action=CYBER_RUN_STARTED,
            target_type=TARGET_CYBER_RUN,
            target_id=str(self.run.id),
            target_name=self.domain.hostname,
        )

    async def fail(self) -> None:
        """End a security test whose conversation did not start."""
        if self.run is not None:
            await store.end_run(
                self.run.id,
                RUN_FAILED,
                at=datetime.now(timezone.utc),
                stop_reason='error',
            )


def _proxy_url(gateway_proxy_url: str | None, run: CyberRun, token: str) -> str:
    """The gateway's address with this test's credential in it."""
    if not gateway_proxy_url:
        raise RuntimeError('The scope gateway is not configured.')
    parts = urlsplit(gateway_proxy_url)
    return urlunsplit(
        (parts.scheme, f'{run.id}:{token}@{parts.netloc}', parts.path, '', '')
    )


async def _require_cyber_sandbox(
    sandbox: Any, sandbox_service: Any, domain: CyberDomain
) -> None:
    """Refuse a sandbox that is not of the profile a security test needs.

    The profile's egress group is what leaves the sandbox no way out but the
    gateway. It is read back from the runtime, not assumed. A local test has
    no runtime to ask: its target is on this machine's own networks, and the
    gateway refuses every other address for it.
    """
    settings = cyber_settings()
    if getattr(sandbox, 'sandbox_spec_id', None) != settings.sandbox_spec_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'The sandbox for the security test is not of the Cyber profile.',
        )
    if domain.local_test:
        return
    read_group = getattr(sandbox_service, 'get_verified_egress_group', None)
    if not settings.egress_group or read_group is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'Security tests are not set up on this server.',
        )
    if await read_group(str(sandbox.id)) != settings.egress_group:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The security test's sandbox is not limited to the scope gateway.",
        )


async def plan_cyber_launch(request: Any, user_context: Any) -> CyberLaunch:
    """Approve a Cyber start before anything is allocated, or refuse it.

    Leaves ``request`` holding only what the server decided: the sandbox
    profile, the model, and no agent profile, plugin or custom prompt.
    """
    from server.flavors.service import require_flavor_available

    await require_flavor_available(CYBER_FLAVOR, user_context)
    domain_id = request.cyber_domain_id
    finding_id = request.cyber_fix_finding_id
    if (domain_id is None) == (finding_id is None):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            'A Cyber conversation is a security test of one domain, or a fix of '
            'one finding.',
        )
    user_id = UUID(await user_context.get_user_id())
    org_id = await user_context.get_effective_org_id()
    if org_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'No current organization.')

    # Decided by the server for every Cyber conversation.
    request.sandbox_id = None
    request.agent_profile_id = None
    request.llm_profile = None
    request.llm_model = CYBER_MODELS[0]
    request.system_prompt = None
    request.system_message_suffix = None
    request.plugins = None
    request.public = None

    if finding_id is not None:
        try:
            finding = await store.get_finding(org_id, finding_id)
        except CyberNotFoundError as error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
        if not request.selected_repository:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, 'Choose the repository to fix.'
            )
        request.sandbox_spec_id = None
        return CyberLaunch('fix', org_id, user_id, finding=finding)

    settings = cyber_settings()
    if not settings.can_run_tests:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'Security tests are not set up on this server.',
        )
    try:
        approval = await approve_run(
            store,
            get_txt_resolver(),
            org_id=org_id,
            user_id=user_id,
            domain_id=domain_id,
        )
    except RunRefused as refused:
        await record_cyber_event(
            org_id=org_id,
            user_id=user_id,
            action=CYBER_RUN_REFUSED,
            target_type=TARGET_CYBER_DOMAIN,
            target_id=str(domain_id),
            target_name=refused.hostname,
        )
        message = _REFUSAL_MESSAGES.get(
            refused.reason, 'The security test could not be started.'
        ).format(hostname=refused.hostname)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                'code': RUN_REFUSED_CODE,
                'reason': refused.reason,
                'hostname': refused.hostname,
                'message': f'The test did not start. {message}',
            },
        ) from refused
    # A security test has no repository, and always its own new sandbox.
    request.sandbox_spec_id = settings.sandbox_spec_id
    request.selected_repository = None
    request.selected_branch = None
    return CyberLaunch(
        'test',
        org_id,
        user_id,
        domain=approval.domain,
        authorization_id=approval.authorization.id,
    )

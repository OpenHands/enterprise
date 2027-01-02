"""Cyber: the domains an organization may test, and the right to test them.

Every route is for a member of the organization who was invited to Cyber, and
answers only with that organization's data. A domain counts as verified only
after a DNS lookup found its record; nothing a client sends can mark it.

Audit: adding, checking and removing a domain, confirming an authorization,
stopping a security test, reading or exporting its findings, and dismissing a
finding are each recorded with who did it. A record never holds a finding's
text.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict

from openhands.app_server.sandbox.sandbox_router import sandbox_service_dependency
from openhands.app_server.sandbox.sandbox_service import SandboxService
from openhands.app_server.user_auth import (
    get_user_auth,
    get_user_id,
    reject_service_account,
)
from server.auth.authorization import get_user_org_role
from server.auth.org_context import EFFECTIVE_ORG_ID
from server.constants import WEB_HOST
from server.cyber import mcp_tools  # noqa: F401  (registers the agent's tools)
from server.cyber.findings import report_markdown, sort_findings
from server.cyber.safety.authorization import AUTHORIZATION_TEXT_VERSION
from server.cyber.safety.hostnames import InvalidHostname, normalize_hostname
from server.cyber.safety.local_override import local_test_hostnames
from server.cyber.safety.run_guard import verify_domain_now
from server.cyber.safety.verification import (
    CheckOutcome,
    DnsTxtResolver,
    TxtResolver,
    new_token,
    record_name,
    record_value,
)
from server.flavors.service import enabled_flavors
from server.services.audit_service import (
    CATEGORY_CYBER,
    CYBER_AUTHORIZATION_CONFIRMED,
    CYBER_DOMAIN_ADDED,
    CYBER_DOMAIN_CHECKED,
    CYBER_DOMAIN_REMOVED,
    CYBER_FINDING_STATUS_CHANGED,
    CYBER_FINDINGS_EXPORTED,
    CYBER_FINDINGS_VIEWED,
    CYBER_RUN_STOPPED,
    TARGET_CYBER_DOMAIN,
    TARGET_CYBER_FINDING,
    TARGET_CYBER_RUN,
    record_audit_event,
)
from server.utils.rate_limit_utils import check_rate_limit_by_user_id
from storage.cyber import (
    DOMAIN_PENDING,
    DOMAIN_VERIFIED,
    FINDING_DISMISSED,
    FINDING_OPEN,
    RUN_STOPPED,
    CyberDomain,
    CyberFinding,
    CyberFixRun,
    CyberRun,
)
from storage.cyber_store import CyberDomainExistsError, CyberNotFoundError, CyberStore

# A server that has the local-development override set where it is not
# allowed does not start (see ``server.cyber.safety.local_override``).
local_test_hostnames(os.environ, web_host=WEB_HOST)

cyber_router = APIRouter(prefix='/api/v1/cyber', tags=['Cyber'])

store = CyberStore()

# A domain's record is looked up at most this often by one person.
_CHECK_INTERVAL_SECONDS = 5
# An organization's list stays small enough to read.
_MAX_DOMAINS = 50


def get_txt_resolver() -> TxtResolver:
    return DnsTxtResolver()


def _daily_event_id(user_id: UUID, run_id: UUID) -> UUID:
    """One id per person, security test and day: a repeated record is dropped."""
    day = datetime.now(timezone.utc).date().isoformat()
    return uuid5(run_id, f'findings-viewed:{user_id}:{day}')


@dataclass(frozen=True)
class CyberCaller:
    user_id: UUID
    org_id: UUID


async def cyber_caller(
    request: Request,
    user_id: str | None = Depends(get_user_id),
    org_id: UUID = EFFECTIVE_ORG_ID,
) -> CyberCaller:
    """A member of ``org_id`` who was invited to Cyber, and nobody else.

    A Super Admin who is not a member is refused too: another organization's
    domains and findings are not theirs to read.
    """
    if not user_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, 'Sign in to use Cyber.')
    if await get_user_org_role(user_id, org_id) is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, 'You are not a member of this organization.'
        )
    email = await (await get_user_auth(request)).get_user_email()
    flavors = await enabled_flavors(user_id=user_id, org_id=str(org_id), email=email)
    if all(flavor.id != 'cyber' for flavor in flavors):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, 'Cyber is not available for this account.'
        )
    return CyberCaller(user_id=UUID(user_id), org_id=org_id)


CYBER_CALLER = Depends(cyber_caller)


# --- Schemas ---

DomainStatus = Literal['pending', 'verified', 'needs_attention']


class DomainInfo(BaseModel):
    id: UUID
    hostname: str
    # 'needs_attention': verified before, but the record is gone or the
    # verification is older than it may be.
    status: DomainStatus
    record_name: str
    record_value: str
    added_by_you: bool
    created_at: datetime
    last_checked_at: datetime | None
    last_check_result: str | None
    expires_at: datetime | None
    # Whether the caller confirmed, in the current wording, that they may test it.
    authorized: bool


class DomainList(BaseModel):
    items: list[DomainInfo]
    authorization_text_version: str


class DomainCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    hostname: str


class AuthorizationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    text_version: str


def _status(domain: CyberDomain, now: datetime) -> DomainStatus:
    if domain.status == DOMAIN_PENDING:
        return 'pending'
    if (
        domain.status == DOMAIN_VERIFIED
        and domain.expires_at is not None
        and domain.expires_at > now
    ):
        return 'verified'
    return 'needs_attention'


def _info(domain: CyberDomain, caller: CyberCaller, authorized: bool) -> DomainInfo:
    return DomainInfo(
        id=domain.id,
        hostname=domain.hostname,
        status=_status(domain, datetime.now(timezone.utc)),
        record_name=record_name(domain.hostname),
        record_value=record_value(domain.token),
        added_by_you=domain.created_by_user_id == caller.user_id,
        created_at=domain.created_at,
        last_checked_at=domain.last_checked_at,
        last_check_result=domain.last_check_result,
        expires_at=domain.expires_at,
        authorized=authorized,
    )


async def _domain(caller: CyberCaller, domain_id: UUID) -> CyberDomain:
    try:
        return await store.get_domain(caller.org_id, domain_id)
    except CyberNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error


async def _is_authorized(caller: CyberCaller, domain: CyberDomain) -> bool:
    return (
        await store.latest_authorization(
            caller.org_id, caller.user_id, domain.hostname, AUTHORIZATION_TEXT_VERSION
        )
        is not None
    )


async def _audit(
    request: Request, caller: CyberCaller, action: str, domain: CyberDomain, **metadata
) -> None:
    await record_audit_event(
        request,
        user_id=str(caller.user_id),
        org_id=caller.org_id,
        action=action,
        category=CATEGORY_CYBER,
        target_type=TARGET_CYBER_DOMAIN,
        target_id=str(domain.id),
        target_name=domain.hostname,
        metadata=metadata or None,
    )


# --- Routes ---


@cyber_router.get('/domains')
async def list_domains(caller: CyberCaller = CYBER_CALLER) -> DomainList:
    domains = await store.list_domains(caller.org_id)
    authorized = await store.authorized_hostnames(
        caller.org_id, caller.user_id, AUTHORIZATION_TEXT_VERSION
    )
    return DomainList(
        items=[
            _info(domain, caller, domain.hostname in authorized) for domain in domains
        ],
        authorization_text_version=AUTHORIZATION_TEXT_VERSION,
    )


@cyber_router.post(
    '/domains',
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
)
async def add_domain(
    request: Request, body: DomainCreate, caller: CyberCaller = CYBER_CALLER
) -> DomainInfo:
    """Add one exact hostname. It is not verified until its record is found."""
    try:
        hostname = normalize_hostname(body.hostname)
    except InvalidHostname as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(error)) from error
    if len(await store.list_domains(caller.org_id)) >= _MAX_DOMAINS:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'This organization has as many domains as it can. Remove one first.',
        )
    try:
        domain = await store.add_domain(
            caller.org_id, caller.user_id, hostname, new_token()
        )
    except CyberDomainExistsError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    await _audit(request, caller, CYBER_DOMAIN_ADDED, domain)
    return _info(domain, caller, authorized=False)


@cyber_router.post(
    '/domains/{domain_id}/check', dependencies=[Depends(reject_service_account)]
)
async def check_domain(
    request: Request,
    domain_id: UUID,
    caller: CyberCaller = CYBER_CALLER,
    resolver: TxtResolver = Depends(get_txt_resolver),
) -> DomainInfo:
    """Look the domain's DNS record up now and store what was found."""
    domain = await _domain(caller, domain_id)
    await check_rate_limit_by_user_id(
        request=request,
        key_prefix=f'cyber_domain_check:{domain.id}',
        user_id=str(caller.user_id),
        user_rate_limit_seconds=_CHECK_INTERVAL_SECONDS,
    )
    domain, outcome = await verify_domain_now(store, domain, resolver)
    await _audit(request, caller, CYBER_DOMAIN_CHECKED, domain, result=outcome.value)
    if outcome is CheckOutcome.ERROR:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            'The DNS lookup got no answer. Try again in a moment.',
        )
    return _info(domain, caller, await _is_authorized(caller, domain))


@cyber_router.delete(
    '/domains/{domain_id}',
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(reject_service_account)],
)
async def remove_domain(
    request: Request, domain_id: UUID, caller: CyberCaller = CYBER_CALLER
) -> Response:
    try:
        domain = await store.delete_domain(caller.org_id, domain_id)
    except CyberNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    await _audit(request, caller, CYBER_DOMAIN_REMOVED, domain)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@cyber_router.post(
    '/domains/{domain_id}/authorizations',
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(reject_service_account)],
)
async def confirm_authorization(
    request: Request,
    domain_id: UUID,
    body: AuthorizationCreate,
    caller: CyberCaller = CYBER_CALLER,
) -> DomainInfo:
    """Record that the caller confirmed they may test this hostname.

    409 when the wording the client showed is not the current one: the person
    has to read and confirm the current wording.
    """
    domain = await _domain(caller, domain_id)
    if body.text_version != AUTHORIZATION_TEXT_VERSION:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            'The confirmation text has changed. Reload the page and confirm again.',
        )
    await store.add_authorization(domain, caller.user_id, body.text_version)
    await _audit(
        request,
        caller,
        CYBER_AUTHORIZATION_CONFIRMED,
        domain,
        text_version=body.text_version,
    )
    return _info(domain, caller, authorized=True)


# --- Security tests and their findings ---


class RunInfo(BaseModel):
    id: UUID
    conversation_id: UUID
    hostname: str
    status: Literal['starting', 'running', 'finished', 'stopped', 'failed']
    # Why a test was stopped: 'user', 'verification_lapsed', or 'error'.
    stop_reason: str | None
    # The step the agent says it is on: 'discover', 'check', or 'report'.
    phase: str | None
    started_at: datetime | None
    ended_at: datetime | None


class FixInfo(BaseModel):
    conversation_id: UUID | None
    repository: str
    # 'pull_request' once the fix's conversation has opened one.
    status: Literal['working', 'pull_request']
    pull_request_number: int | None


class FindingInfo(BaseModel):
    id: UUID
    run_id: UUID
    title: str
    severity: Literal['critical', 'high', 'medium', 'low', 'info']
    confidence: Literal['confirmed', 'likely', 'needs_review']
    location: str
    summary: str
    evidence: str
    impact: str
    remediation: str
    confidence_note: str
    status: Literal['open', 'dismissed']
    created_at: datetime
    fix: FixInfo | None


class FindingList(BaseModel):
    items: list[FindingInfo]
    open_count: int


class FindingUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    status: Literal['open', 'dismissed']


def _run_info(run: CyberRun) -> RunInfo:
    return RunInfo.model_validate(run, from_attributes=True)


async def _run(caller: CyberCaller, run_id: UUID) -> CyberRun:
    try:
        return await store.get_run(caller.org_id, run_id)
    except CyberNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error


async def _finding_list(
    caller: CyberCaller, findings: list[CyberFinding]
) -> FindingList:
    fix_runs = await store.latest_fix_runs(
        caller.org_id, [finding.id for finding in findings]
    )
    pull_requests = await store.pull_request_numbers(
        [fix.conversation_id for fix in fix_runs.values() if fix.conversation_id]
    )

    def fix_info(fix: CyberFixRun | None) -> FixInfo | None:
        if fix is None:
            return None
        number = pull_requests.get(fix.conversation_id) if fix.conversation_id else None
        return FixInfo(
            conversation_id=fix.conversation_id,
            repository=fix.repository,
            status='pull_request' if number else 'working',
            pull_request_number=number,
        )

    return FindingList(
        items=[
            FindingInfo(
                **{
                    name: getattr(finding, name)
                    for name in FindingInfo.model_fields
                    if name != 'fix'
                },
                fix=fix_info(fix_runs.get(finding.id)),
            )
            for finding in sort_findings(findings)
        ],
        open_count=sum(finding.status == FINDING_OPEN for finding in findings),
    )


async def _audit_run(
    request: Request, caller: CyberCaller, action: str, run: CyberRun
) -> None:
    await record_audit_event(
        request,
        user_id=str(caller.user_id),
        org_id=caller.org_id,
        action=action,
        category=CATEGORY_CYBER,
        target_type=TARGET_CYBER_RUN,
        target_id=str(run.id),
        target_name=run.hostname,
    )


@cyber_router.get('/runs/by-conversation/{conversation_id}')
async def get_run_for_conversation(
    conversation_id: UUID, caller: CyberCaller = CYBER_CALLER
) -> RunInfo:
    """The security test of a conversation. 404 for one that is not a test."""
    run = await store.get_run_for_conversation(caller.org_id, conversation_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'No such security test.')
    return _run_info(run)


@cyber_router.post(
    '/runs/{run_id}/stop', dependencies=[Depends(reject_service_account)]
)
async def stop_run(
    request: Request,
    run_id: UUID,
    caller: CyberCaller = CYBER_CALLER,
    sandbox_service: SandboxService = sandbox_service_dependency,
) -> RunInfo:
    """Stop a security test now.

    Marking the test as stopped is what ends its network activity: from that
    moment the scope gateway refuses its requests and closes its open
    connections. The sandbox is then paused as well, which ends whatever was
    still running in it.
    """
    run = await _run(caller, run_id)
    stopped = await store.end_run(
        run.id, RUN_STOPPED, at=datetime.now(timezone.utc), stop_reason='user'
    )
    if stopped:
        await _audit_run(request, caller, CYBER_RUN_STOPPED, run)
        if run.sandbox_id:
            try:
                await sandbox_service.pause_sandbox(run.sandbox_id)
            except Exception:
                # The gateway has already cut the test off.
                pass
    return _run_info(await _run(caller, run_id))


@cyber_router.get('/runs/{run_id}/findings')
async def list_run_findings(
    request: Request, run_id: UUID, caller: CyberCaller = CYBER_CALLER
) -> FindingList:
    """A security test's findings, most serious first."""
    run = await _run(caller, run_id)
    findings = await store.list_findings(caller.org_id, run.id)
    # The panel asks again while a test runs; one record a day per person and
    # test says who looked.
    await record_audit_event(
        request,
        user_id=str(caller.user_id),
        org_id=caller.org_id,
        action=CYBER_FINDINGS_VIEWED,
        category=CATEGORY_CYBER,
        target_type=TARGET_CYBER_RUN,
        target_id=str(run.id),
        target_name=run.hostname,
        event_id=_daily_event_id(caller.user_id, run.id),
    )
    return await _finding_list(caller, findings)


@cyber_router.get('/runs/{run_id}/report')
async def export_run_report(
    request: Request, run_id: UUID, caller: CyberCaller = CYBER_CALLER
) -> Response:
    """A security test's findings as a Markdown file."""
    run = await _run(caller, run_id)
    report = report_markdown(run, await store.list_findings(caller.org_id, run.id))
    await _audit_run(request, caller, CYBER_FINDINGS_EXPORTED, run)
    return Response(
        content=report,
        media_type='text/markdown; charset=utf-8',
        headers={
            'Content-Disposition': (
                f'attachment; filename="security-test-{run.hostname}.md"'
            ),
            'Cache-Control': 'no-store',
        },
    )


@cyber_router.get('/findings')
async def list_findings(caller: CyberCaller = CYBER_CALLER) -> FindingList:
    """Every finding of the organization's security tests, most serious first."""
    return await _finding_list(caller, await store.list_findings(caller.org_id))


@cyber_router.patch(
    '/findings/{finding_id}', dependencies=[Depends(reject_service_account)]
)
async def update_finding(
    request: Request,
    finding_id: UUID,
    body: FindingUpdate,
    caller: CyberCaller = CYBER_CALLER,
) -> FindingInfo:
    """Dismiss a finding, or open it again."""
    try:
        await store.get_finding(caller.org_id, finding_id)
        finding = await store.set_finding_status(
            caller.org_id,
            finding_id,
            FINDING_DISMISSED if body.status == 'dismissed' else FINDING_OPEN,
        )
    except CyberNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    await record_audit_event(
        request,
        user_id=str(caller.user_id),
        org_id=caller.org_id,
        action=CYBER_FINDING_STATUS_CHANGED,
        category=CATEGORY_CYBER,
        target_type=TARGET_CYBER_FINDING,
        target_id=str(finding.id),
        # A finding's title can describe a weakness: it is not in the record.
        target_name=None,
        metadata={'status': finding.status},
    )
    return (await _finding_list(caller, [finding])).items[0]

from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Annotated, Literal, cast
from urllib.parse import urlparse

import yaml
from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel

from openhands.app_server.app_conversation.skill_loader import (
    _match_url_source_to_provider,
    _split_git_url_source,
    authenticate_marketplace_sources,
    explicit_source_provider,
    get_azure_devops_bearer_token,
    is_agent_server_repository_source,
    provider_handler_with_token,
)
from openhands.app_server.app_conversation.skill_loader import (
    parse_marketplace_source as _parse_marketplace_source,
)
from openhands.app_server.config import depends_user_context
from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    ProviderHandler,
    ProviderType,
)
from openhands.app_server.integrations.service_types import Repository
from openhands.app_server.settings.marketplace_composition import (
    resolve_registered_marketplaces,
)
from openhands.app_server.settings.profile_skill_catalog import (
    ProfileSkillOption,
    marketplace_skill_registration_id,
)
from openhands.app_server.settings.settings_models import (
    MarketplaceRegistration,
    MarketplaceScope,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.bounded_git import (
    FileTooLargeError,
    GitError,
    GitRefError,
    GitTimeoutError,
    clone_tree,
    list_files,
    write_files,
)
from openhands.app_server.utils.dependencies import get_dependencies
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.app_server.utils.public_extension_policy import (
    instance_public_skills_enabled,
)
from openhands.sdk.marketplace import Marketplace
from openhands.sdk.plugin.format import detect_format
from openhands.sdk.plugin.format.claude_code import (
    PLUGIN_MANIFEST_DIRS,
    PLUGIN_MANIFEST_FILE,
)
from openhands.sdk.skills import (
    KeywordTrigger,
    Skill,
    TaskTrigger,
    load_public_skills,
)
from openhands.sdk.skills.utils import find_skill_md

router = APIRouter(prefix='/skills', tags=['Skills'], dependencies=get_dependencies())
user_context_dependency = depends_user_context()

USER_SKILLS_DIR = Path.home() / '.openhands' / 'microagents'

# Same rule as the SDK's cached clones: only a full SHA needs full history.
_FULL_SHA_RE = re.compile(r'^[0-9a-f]{40}$')

# A marketplace is read through its metadata files, never cloned in full. The
# directory listings of a 100k-file repository are about 3 MB; everything else
# a request may download is bounded by these limits.
_MAX_TREE_BYTES = 64 * 1024 * 1024
_MAX_FETCHED_BYTES = 16 * 1024 * 1024
_MAX_FETCHED_FILES = 2000
_PREVIEW_MAX_FILE_BYTES = 1024 * 1024
_GIT_TIMEOUT_SECONDS = 120
_MAX_MARKETPLACES_PER_REQUEST = 25
_CLONE_SLOTS = asyncio.Semaphore(4)

_SKILL_METADATA_NAMES = frozenset(
    {'skill.md', '.mcp.json', 'marketplace.json', 'plugin.json'}
)

# Preview error for a repository a conversation would load nothing from.
_NOTHING_TO_LOAD = 'no marketplace manifest or skill folders found'

# Preview errors for a URL the server refuses to clone: the user has no
# connected account on its host, or their account could not resolve it.
_NO_ACCOUNT_FOR_HOST = 'No connected account for this host'
_REPOSITORY_NOT_REACHABLE = 'Could not open this repository with your connected account'

# How conversations read a repository: through its marketplace manifest, as a
# plain folder of skills, or as a plugin without a marketplace manifest, in
# which case only its skills load.
MarketplaceLayout = Literal['marketplace', 'skills', 'plugin']


class SkillInfo(BaseModel):
    """Information about a single available skill."""

    name: str
    type: str  # 'knowledge', 'repo', or 'task'
    source: str  # 'global' or 'user'
    triggers: list[str] | None = None
    description: str | None = None


class SkillPage(BaseModel):
    """Paginated response for the skills search endpoint."""

    items: list[SkillInfo]
    next_page_id: str | None = None


class MarketplacePluginPreview(BaseModel):
    """A plugin advertised by a marketplace manifest.

    The UI operates at the plugin level, so a plugin's bundled skills are not
    expanded here; only the plugin itself is surfaced.
    """

    name: str
    description: str | None = None
    source: str  # the marketplace registration source (e.g. 'github:owner/repo')
    marketplace: str  # the marketplace registration name this plugin belongs to


class SkillNameConflict(BaseModel):
    """A marketplace skill whose name collides with a built-in skill.

    Skill enablement is keyed by name, so disabling the built-in skill also
    disables the same-named marketplace skill.
    """

    name: str
    marketplace: str  # the marketplace registration name
    source: str  # the marketplace registration source (e.g. 'github:owner/repo')
    conflicts_with: str  # source of the built-in skill ('global')


class MarketplaceSkillsPreviewResponse(BaseModel):
    """Response for marketplace skills preview endpoint."""

    skills: list[SkillInfo]
    plugins: list[MarketplacePluginPreview]
    marketplace_skills: dict[str, list[str]]  # marketplace_name -> skill names
    errors: list[str]
    # Warnings only. Kept out of ``errors`` because clients treat any error as a
    # failed validation and refuse to save the marketplace.
    conflicts: list[SkillNameConflict] = []
    marketplace_layouts: dict[str, MarketplaceLayout] = {}


class MarketplaceCheckResponse(BaseModel):
    """Whether a marketplace will load in conversations, checked before saving."""

    status: Literal['ok', 'error', 'unchecked']
    # Why it failed or could not be checked; the client words the message.
    reason: (
        Literal[
            'not_found',
            'ref_not_found',
            'path_not_found',
            'empty',
            'unsupported',
            'sandbox_folder',
            'unknown_host',
            'provider_not_connected',
            'failed',
        ]
        | None
    ) = None
    # With ``provider_not_connected``: the provider the source names, which the
    # user has no token for, so the client can say which one to connect.
    provider: ProviderType | None = None
    plugin_count: int = 0
    skill_count: int = 0
    # How a repository that passed will be read, so the client can explain it.
    layout: MarketplaceLayout | None = None
    # With ``ok``: the repository's visibility as the git provider reports it
    # for the checking user; ``private`` means not public (private or
    # internal). ``None`` when the provider could not confirm it, so a client
    # never calls a repository private on a guess. A private
    # marketplace loads only for members whose own Git access can read it.
    visibility: Literal['public', 'private'] | None = None


def _parse_skill_frontmatter(file_path: Path) -> dict | None:
    """Parse YAML frontmatter from a skill markdown file.

    Returns the frontmatter dict, or None if parsing fails.
    """
    try:
        text = file_path.read_text(encoding='utf-8')
    except Exception:
        return None

    if not text.startswith('---'):
        return None

    end = text.find('---', 3)
    if end == -1:
        return None

    try:
        return yaml.safe_load(text[3:end])
    except yaml.YAMLError as e:
        logger.warning(f'Invalid YAML frontmatter in {file_path}: {e}')
        return None


def _load_skills_from_dir(skills_dir: Path, source: str) -> list[SkillInfo]:
    """Load skill metadata from a directory of markdown files.

    Args:
        skills_dir: Path to the skills directory.
        source: Source label ('global' or 'user').

    Returns:
        List of SkillInfo objects parsed from the directory.
    """
    skills: list[SkillInfo] = []
    if not skills_dir.exists():
        return skills

    for md_file in skills_dir.rglob('*.md'):
        if md_file.name == 'README.md':
            continue

        try:
            fm = _parse_skill_frontmatter(md_file)
            if not isinstance(fm, dict):
                continue

            # Use name from frontmatter, falling back to filename stem
            name = fm.get('name') or md_file.stem

            # Determine type from frontmatter
            skill_type = fm.get('type', 'knowledge')
            triggers = fm.get('triggers') or None
            description = fm.get('description')

            skills.append(
                SkillInfo(
                    name=name,
                    type=skill_type,
                    source=source,
                    triggers=triggers,
                    description=str(description) if description else None,
                )
            )
        except Exception as e:
            logger.warning(f'Failed to parse skill file {md_file}: {e}')

    return skills


def _public_skill_info(skill: Skill) -> SkillInfo:
    trigger = skill.trigger
    triggers: list[str] | None = None
    if isinstance(trigger, KeywordTrigger):
        triggers = trigger.keywords
    elif isinstance(trigger, TaskTrigger):
        triggers = trigger.triggers
    return SkillInfo(
        name=skill.name,
        type='task' if isinstance(trigger, TaskTrigger) else 'knowledge',
        source='global',
        triggers=triggers or None,
        description=skill.description,
    )


async def _load_instance_public_skills() -> list[Skill]:
    """The public skills conversations load, from the OpenHands/extensions repo.

    Uses the same loader, ref (``EXTENSIONS_REF``) and cached clone as the
    agent-server. The SDK caches the result in-process, so repeated calls do
    not re-read the clone. Returns no skills, rather than failing, when the
    repository can't be reached and no clone is cached.
    """
    if not await instance_public_skills_enabled():
        return []
    try:
        skills = await asyncio.to_thread(load_public_skills)
    except Exception as e:
        logger.warning(f'Failed to load public skills: {e}')
        return []
    if not skills:
        logger.warning('No public skills loaded from the extensions repository')
    return skills


async def _load_global_skills() -> list[SkillInfo]:
    return [_public_skill_info(skill) for skill in await _load_instance_public_skills()]


def _manifest_entry_skill_names(
    marketplace_root: Path, source: object, is_plugin: bool
) -> set[str]:
    """Names of the skills a manifest entry ships from inside the marketplace repo.

    Mirrors the agent-server's discovery (a plugin's ``skills/`` directory, else
    a root ``SKILL.md``) but reads frontmatter only, so nothing from the repo is
    loaded. The manifest is untrusted: remote and absolute sources are skipped
    and every path must resolve inside the cloned marketplace.
    """
    if not isinstance(source, str) or '://' in source or source.startswith(('/', '~')):
        return set()

    names: set[str] = set()
    try:
        root = marketplace_root.resolve()
        entry_dir = (root / source).resolve()
        if not entry_dir.is_relative_to(root) or not entry_dir.is_dir():
            return names

        skills_dir = entry_dir / 'skills'
        if is_plugin and skills_dir.is_dir():
            candidates = sorted(skills_dir.iterdir())
        else:
            candidates = [entry_dir]

        for candidate in candidates:
            if candidate.is_dir():
                skill_md = next(
                    (
                        f
                        for f in sorted(candidate.iterdir())
                        if f.is_file() and f.name.lower() == 'skill.md'
                    ),
                    None,
                )
                fallback_name = candidate.name
            elif candidate.suffix.lower() == '.md' and candidate.name != 'README.md':
                skill_md, fallback_name = candidate, candidate.stem
            else:
                continue

            if skill_md is None or not skill_md.resolve().is_relative_to(root):
                continue

            fm = _parse_skill_frontmatter(skill_md)
            declared_name = fm.get('name') if isinstance(fm, dict) else None
            names.add(str(declared_name or fallback_name))
    except Exception as e:
        logger.warning(f'Failed to inspect marketplace entry {source!r}: {e}')

    return names


def _plain_repo_skill_files(repo_dir: Path) -> Iterable[Path]:
    root = repo_dir.resolve()
    search_dirs = [d for d in (root / 'skills', root / '.skills') if d.is_dir()]

    for search_dir in search_dirs or [root]:
        for candidate in sorted(search_dir.iterdir()):
            if not candidate.is_dir() or not candidate.resolve().is_relative_to(root):
                continue
            skill_md = next(
                (
                    f
                    for f in sorted(candidate.iterdir())
                    if f.is_file() and f.name.lower() == 'skill.md'
                ),
                None,
            )
            if skill_md is not None and skill_md.resolve().is_relative_to(root):
                yield skill_md


def _plain_repo_skills(repo_dir: Path, marketplace_name: str) -> list[SkillInfo]:
    """Skills a conversation loads from a repository without a manifest.

    Mirrors the agent-server's rule (``Marketplace.from_skills_dir`` in the SDK):
    the ``<name>/SKILL.md`` folders in ``skills/`` and ``.skills/``, or, when
    neither exists, those directly in ``repo_dir``, which is where a repository
    path pointing at the skills folder lands. Loose markdown files are not
    skills, and every path must resolve inside the clone.
    """
    skills: dict[str, SkillInfo] = {}
    for skill_md in _plain_repo_skill_files(repo_dir):
        try:
            # Conversations skip a skill the SDK can't load, such as one with
            # invalid frontmatter or an invalid .mcp.json, so the preview does too.
            loaded = Skill.load(skill_md, strict=False)
        except Exception as e:
            logger.warning(f'Skipping skill {skill_md}: {e}')
            continue

        fm = _parse_skill_frontmatter(skill_md)
        fm = fm if isinstance(fm, dict) else {}
        triggers = fm.get('triggers')
        skills.setdefault(
            loaded.name,
            SkillInfo(
                name=loaded.name,
                type=str(fm.get('type', 'knowledge')),
                source=f'marketplace:{marketplace_name}',
                triggers=[str(t) for t in triggers]
                if isinstance(triggers, list)
                else None,
                description=loaded.description,
            ),
        )
    return list(skills.values())


def _is_plugin(repo_dir: Path) -> bool:
    """Whether a repository without a marketplace manifest is a single plugin.

    Conversations load only such a plugin's skills, not its hooks, MCP servers
    or commands.
    """
    return any(
        (repo_dir / manifest_dir / PLUGIN_MANIFEST_FILE).is_file()
        for manifest_dir in PLUGIN_MANIFEST_DIRS
    )


@router.get(
    '/search',
    response_model=SkillPage,
)
async def search_skills(
    page_id: Annotated[
        str | None,
        Query(title='Optional next_page_id from the previously returned page'),
    ] = None,
    limit: Annotated[
        int,
        Query(
            title='The max number of results in the page',
            gt=0,
            le=100,
        ),
    ] = 100,
) -> SkillPage:
    """Search / list available global and user-level skills.

    Returns skill metadata so the frontend can render a toggle list.
    """
    skills = await _load_global_skills()

    # Load user-level skills
    try:
        skills.extend(_load_skills_from_dir(USER_SKILLS_DIR, 'user'))
    except Exception as e:
        logger.warning(f'Failed to load user skills: {e}')

    # Sort by source (global first), then by name
    skills.sort(key=lambda s: (s.source, s.name))

    # Apply cursor-based pagination
    start = 0
    if page_id is not None:
        for i, skill in enumerate(skills):
            if skill.name == page_id:
                start = i + 1
                break

    page = skills[start : start + limit]
    next_page_id = (
        page[-1].name if len(page) == limit and start + limit < len(skills) else None
    )

    return SkillPage(items=page, next_page_id=next_page_id)


def _is_preview_file(path: str) -> bool:
    """Whether the preview reads a file: manifests, SKILL.md files and what they load."""
    p = PurePosixPath(path)
    if p.name.lower() in _SKILL_METADATA_NAMES:
        return True
    return p.suffix.lower() == '.md' and p.parent.name in ('skills', '.skills')


def _bearer_auth_git_env(
    clone_url: str, bearer_token: str | None
) -> dict[str, str] | None:
    """Return a git environment sending ``bearer_token`` to the clone host.

    Uses GIT_CONFIG_* so the token stays out of argv, the URL and any
    persisted git config. ``None`` keeps the inherited environment.
    """
    if not bearer_token:
        return None
    parsed = urlparse(clone_url)
    origin = f'{parsed.scheme}://{parsed.hostname}'
    if parsed.port:
        origin += f':{parsed.port}'
    # Append after any GIT_CONFIG_* entries the server already inherits.
    n = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
    return {
        **os.environ,
        'GIT_CONFIG_COUNT': str(n + 1),
        f'GIT_CONFIG_KEY_{n}': f'http.{origin}/.extraheader',
        f'GIT_CONFIG_VALUE_{n}': f'Authorization: Bearer {bearer_token}',
    }


@dataclass(frozen=True)
class _CloneResolution:
    """The repository an authenticated marketplace clone actually fetched."""

    provider: ProviderType
    host: str
    full_name: str
    is_public: bool


async def _resolve_repository(
    handler: ProviderHandler, repo: str, provider: ProviderType | None
) -> Repository:
    """Resolve ``repo`` on ``provider``, or on the first provider that has it.

    Like ``ProviderHandler.verify_repo_provider``, but it never logs: provider
    exception text can echo request URLs, headers or response bodies.
    """
    if provider is not None:
        return await handler.get_service(
            provider
        ).get_repository_details_from_repo_name(repo)
    for candidate in handler.provider_tokens:
        try:
            return await handler.get_service(
                candidate
            ).get_repository_details_from_repo_name(repo)
        except Exception:  # noqa: BLE001 - try the next provider
            continue
    raise LookupError('no connected provider resolved the repository')


async def _authenticated_clone_target(
    handler: ProviderHandler, repo: str, provider: ProviderType | None
) -> tuple[str, Repository]:
    """The authenticated clone URL and the repository it points at.

    The URL is built for the resolved repository's own provider and canonical
    name, so the reported repository is the one git fetches.
    """
    repository = await _resolve_repository(handler, repo, provider)
    return await handler.get_authenticated_git_url_for_repository(
        repository
    ), repository


def _url_credentials_git_env(
    clone_url: str, env: Mapping[str, str] | None
) -> tuple[str, Mapping[str, str] | None]:
    """Move the credentials in ``clone_url`` out of the URL git is given.

    Git stores that URL as the clone's ``origin`` remote, so a token in it
    would sit in ``.git/config`` for every later reader of the clone. Git gets
    the URL without credentials instead, plus a GIT_CONFIG_*
    ``url.<clone_url>.insteadOf`` that rewrites it back on each request.
    """
    parsed = urlparse(clone_url)
    if '@' not in parsed.netloc:
        return clone_url, env
    remote_url = parsed._replace(netloc=parsed.netloc.rpartition('@')[2]).geturl()
    base = os.environ if env is None else env
    n = int(base.get('GIT_CONFIG_COUNT') or 0)
    return remote_url, {
        **base,
        'GIT_CONFIG_COUNT': str(n + 1),
        f'GIT_CONFIG_KEY_{n}': f'url.{clone_url}.insteadOf',
        f'GIT_CONFIG_VALUE_{n}': remote_url,
    }


async def _clone_marketplace_repo(
    marketplace: MarketplaceRegistration,
    user_context: UserContext,
    select: Callable[[str], bool] = _is_preview_file,
    expand: Callable[[Path], Iterable[str]] | None = None,
    max_file_bytes: int = _PREVIEW_MAX_FILE_BYTES,
    *,
    clone_resolutions: dict[str, _CloneResolution] | None = None,
) -> tuple[Path | None, str]:
    """Fetch a marketplace repository's metadata files into a temporary directory.

    The repository is not cloned: only the files ``select`` picks are
    downloaded, so the directory holds those files and no history.

    Args:
        marketplace: MarketplaceRegistration with source, ref, and repo_path
        user_context: UserContext for accessing provider tokens
        select: Whether a file, as a path relative to ``repo_path``, is fetched
        expand: Paths to fetch in a second round, from the files already fetched
        max_file_bytes: Largest file that may be fetched
        clone_resolutions: Optional metadata for successful authenticated fetches

    Returns:
        Tuple of (cloned_path or None, error_message or '')
    """
    provider, repo_path = _parse_marketplace_source(marketplace.source)

    # Validate repo path format
    if not repo_path or '/' not in repo_path:
        return None, f'Invalid repository path: {repo_path}'

    # Authenticate URL/scp sources against the provider whose host matches
    # (pinned), so private self-hosted repos (e.g. Bitbucket DC) clone with
    # credentials. Non-URL owner/repo sources fall through to the public path.
    authenticated_url = None
    bearer_token = None
    resolved_repository: Repository | None = None
    resolving_provider: ProviderType | None = None
    matched = None
    try:
        matched = await _match_url_source_to_provider(marketplace.source, user_context)
        if matched is not None:
            matched_provider, matched_repo = matched
            resolving_provider = matched_provider
            handler = await user_context.get_provider_handler()
            authenticated_url, resolved_repository = await _authenticated_clone_target(
                handler, matched_repo, matched_provider
            )
            # Entra tokens are not embedded in the URL; send them as a header.
            if matched_provider == ProviderType.AZURE_DEVOPS:
                bearer_token = await get_azure_devops_bearer_token(user_context)
        elif (
            named_provider := explicit_source_provider(marketplace.source)
        ) is not None:
            # github:owner/repo or a public provider URL: resolve only against
            # that provider; without its token, clone the public source.
            resolving_provider = named_provider
            named_handler = await provider_handler_with_token(
                user_context, named_provider
            )
            if named_handler is not None:
                (
                    authenticated_url,
                    resolved_repository,
                ) = await _authenticated_clone_target(
                    named_handler, repo_path, named_provider
                )
                if named_provider == ProviderType.AZURE_DEVOPS:
                    bearer_token = await get_azure_devops_bearer_token(user_context)
        elif '://' not in repo_path:
            # Bare owner/repo: resolve against every provider.
            provider_tokens = await user_context.get_provider_tokens()
            if provider_tokens:
                typed_provider_tokens = cast(PROVIDER_TOKEN_TYPE, provider_tokens)
                client = ProviderHandler(
                    provider_tokens=MappingProxyType(typed_provider_tokens),
                    external_auth_id=await user_context.get_user_id(),
                )
                (
                    authenticated_url,
                    resolved_repository,
                ) = await _authenticated_clone_target(client, repo_path, None)
    except Exception as e:
        # Only the provider and the exception class: provider client errors
        # can echo request URLs, headers or response bodies.
        authenticated_url = None
        resolved_repository = None
        bearer_token = None
        logger.warning(
            'Failed to get an authenticated marketplace URL '
            f'(provider={resolving_provider.value if resolving_provider else "any"}, '
            f'error={type(e).__name__}), will try unauthenticated clone'
        )

    if authenticated_url:
        clone_url = authenticated_url
    elif '://' in repo_path:
        # repo_path still carries a scheme, so the source is a full URL on a host
        # _parse_marketplace_source did not recognize AND no configured provider
        # matched it. Refuse rather than git-cloning an arbitrary (possibly
        # attacker-controlled) host (SSRF). Recognized public domains
        # (github.com/gitlab.com/bitbucket.org) reduce to owner/repo above and
        # fall through to the public clone below regardless of login provider.
        if matched is not None:
            return None, (
                f'{_REPOSITORY_NOT_REACHABLE}: {marketplace.source}. Use the '
                "repository's clone URL and check that your connected account "
                'can read it.'
            )
        return None, (
            f'{_NO_ACCOUNT_FOR_HOST}: {marketplace.source}. Connect that git '
            'provider under Settings > Integrations, then add the marketplace again.'
        )
    else:
        # Public bare owner/repo, recognized provider prefix, or a recognized
        # public-domain URL: clone from the public domain, no auth needed.
        provider_domain_map = {
            'github': 'github.com',
            'gitlab': 'gitlab.com',
            'bitbucket': 'bitbucket.org',
        }
        clone_url = (
            f'https://{provider_domain_map.get(provider, "github.com")}/{repo_path}.git'
        )

    # Run git without a shell (argv form); reject a leading '-' so a source or
    # ref can never be parsed as a git option (argument injection).
    if clone_url.startswith('-'):
        return None, f'Invalid clone URL: {clone_url}'
    ref = marketplace.ref
    if ref and ref.startswith('-'):
        return None, f'Invalid ref: {ref}'
    pinned_sha = ref if ref and _FULL_SHA_RE.fullmatch(ref) else None

    clone_dir = Path(
        tempfile.mkdtemp(prefix=f'openhands_marketplace_{marketplace.name}_')
    )
    try:
        async with _CLONE_SLOTS:
            await _fetch_marketplace_files(
                clone_url=clone_url,
                ref=ref,
                pinned_sha=pinned_sha,
                env=_bearer_auth_git_env(clone_url, bearer_token),
                dest=clone_dir,
                repo_path=marketplace.repo_path,
                select=select,
                expand=expand,
                max_file_bytes=max_file_bytes,
            )
    except GitTimeoutError:
        _cleanup_clone_dir(clone_dir)
        return None, 'Git clone timed out'
    except _RepoPathNotFoundError:
        _cleanup_clone_dir(clone_dir)
        return None, f'Repo path not found: {marketplace.repo_path}'
    except GitRefError as e:
        _cleanup_clone_dir(clone_dir)
        return None, f'Git checkout failed: {e}'
    except FileTooLargeError as e:
        _cleanup_clone_dir(clone_dir)
        return None, str(e)
    except GitError as e:
        _cleanup_clone_dir(clone_dir)
        return None, f'Git clone failed: {e}'
    except BaseException as e:
        _cleanup_clone_dir(clone_dir)
        if isinstance(e, Exception):
            return None, f'Clone failed: {str(e)}'
        raise

    if clone_resolutions is not None and resolved_repository is not None:
        host = (urlparse(clone_url).hostname or '').lower()
        if host:
            clone_resolutions[marketplace.name] = _CloneResolution(
                provider=resolved_repository.git_provider,
                host=host,
                full_name=resolved_repository.full_name,
                is_public=resolved_repository.is_public,
            )
    if marketplace.repo_path:
        return clone_dir / marketplace.repo_path, ''
    return clone_dir, ''


class _RepoPathNotFoundError(Exception):
    pass


async def _fetch_marketplace_files(
    *,
    clone_url: str,
    ref: str | None,
    pinned_sha: str | None,
    env: Mapping[str, str] | None,
    dest: Path,
    repo_path: str | None,
    select: Callable[[str], bool],
    expand: Callable[[Path], Iterable[str]] | None,
    max_file_bytes: int,
) -> None:
    """Fill ``dest`` with the files ``select`` picks from the repository.

    Only commit and directory data is downloaded up front; each picked file is
    fetched afterwards, within ``max_file_bytes`` per file and
    ``_MAX_FETCHED_BYTES`` in total. ``select`` and ``expand`` see paths
    relative to ``repo_path``.
    """
    clone_url, env = _url_credentials_git_env(clone_url, env)
    await clone_tree(
        clone_url,
        dest,
        ref=ref,
        pinned_sha=pinned_sha,
        env=env,
        timeout=_GIT_TIMEOUT_SECONDS,
        max_bytes=_MAX_TREE_BYTES,
    )
    prefix = f'{repo_path.strip("/")}/' if repo_path else ''
    in_scope = {
        f.path[len(prefix) :]: f
        for f in await list_files(dest)
        if f.path.startswith(prefix)
    }
    if prefix and not in_scope:
        raise _RepoPathNotFoundError
    (dest / prefix).mkdir(parents=True, exist_ok=True)

    async def write(relative_paths: Iterable[str]) -> None:
        picked = [in_scope[p] for p in relative_paths if p in in_scope]
        if len(picked) > _MAX_FETCHED_FILES:
            raise GitError(f'More than {_MAX_FETCHED_FILES} files to read')
        await write_files(
            dest,
            picked,
            env=env,
            timeout=_GIT_TIMEOUT_SECONDS,
            max_file_bytes=max_file_bytes,
            max_total_bytes=_MAX_FETCHED_BYTES,
        )

    await write([p for p in in_scope if select(p)])
    if expand is not None:
        await write(expand(dest / prefix))


def _cleanup_clone_dir(clone_dir: Path) -> None:
    """Clean up a cloned repository directory."""
    try:
        if clone_dir.exists():
            shutil.rmtree(clone_dir)
    except Exception as e:
        logger.debug(f'Failed to clean up clone directory {clone_dir}: {e}')


def _is_local_entry_source(source: object) -> bool:
    return (
        isinstance(source, str)
        and bool(source)
        and not source.startswith(('/', '~'))
        and ':' not in source
        and '..' not in PurePosixPath(source).parts
    )


def _profile_marketplace_skills(
    clone_path: Path,
) -> Iterable[tuple[str, Skill]]:
    """Yield skills with their plugin identity before names are merged."""
    root = clone_path.resolve()
    try:
        marketplace = Marketplace.load(root)
    except FileNotFoundError:
        for plain_skill_md in _plain_repo_skill_files(root):
            try:
                yield '', Skill.load(plain_skill_md, strict=False)
            except Exception:
                continue
        return

    # A manifest name must not select an additional entry with a different source.
    skill_names = Counter(entry.name for entry in marketplace.skills)
    for entry in marketplace.skills:
        if skill_names[entry.name] != 1 or not _is_local_entry_source(entry.source):
            continue
        skill_dir = (root / entry.source).resolve()
        if not skill_dir.is_relative_to(root):
            continue
        skill_md = find_skill_md(skill_dir)
        if skill_md is None or not skill_md.resolve().is_relative_to(root):
            continue
        try:
            standalone_skill = Skill.load(skill_md, strict=False)
        except Exception:
            continue
        # An explicit standalone selection must match both names in the SDK.
        if standalone_skill.name == entry.name:
            yield '', standalone_skill

    plugin_names = Counter(plugin.name for plugin in marketplace.plugins)
    for plugin in marketplace.plugins:
        if (
            not plugin.name
            or ':' in plugin.name
            or plugin_names[plugin.name] != 1
            or not _is_local_entry_source(plugin.source)
        ):
            continue
        source, _, _ = marketplace.resolve_plugin_source(plugin)
        plugin_dir = Path(source).resolve()
        if not plugin_dir.is_relative_to(root) or not plugin_dir.is_dir():
            continue
        try:
            plugin_format = detect_format(plugin_dir)
            plugin_format.load_manifest(plugin_dir)
            # Do not load plugin hooks, commands, agents, or MCP config.
            plugin_skills = plugin_format.load_skills(plugin_dir)
        except Exception:
            continue
        for plugin_skill in plugin_skills:
            yield plugin.name, plugin_skill


async def _profile_marketplace_skill_entries(
    marketplace: MarketplaceRegistration, user_context: UserContext
) -> list[tuple[ProfileSkillOption, Skill]]:
    scope = marketplace.scope
    if scope is None or not is_agent_server_repository_source(marketplace.source):
        # Sandbox-local marketplaces are not readable from this server.
        return []
    clone_path, error = await _clone_marketplace_repo(marketplace, user_context)
    if error or clone_path is None:
        return []
    try:
        registration_id = marketplace_skill_registration_id(marketplace)
        return [
            (
                ProfileSkillOption(
                    id=f'marketplace:{registration_id}:{plugin}:{skill.name}',
                    name=skill.name,
                    description=skill.description,
                    source=f'marketplace:{marketplace.name}',
                    scope=scope,
                ),
                skill,
            )
            for plugin, skill in _profile_marketplace_skills(clone_path)
            if skill.name and ':' not in skill.name
        ]
    except Exception as e:
        # A malformed marketplace must not suppress other catalog entries, and
        # the preview's diagnostics may contain provider/repository details.
        logger.warning(
            'Could not read profile marketplace metadata (%s)', type(e).__name__
        )
        return []
    finally:
        # The guarded fetch returns the selected subpath, not the temp root.
        root = clone_path
        for _ in Path(marketplace.repo_path or '').parts:
            root = root.parent
        _cleanup_clone_dir(root)


async def list_profile_skill_options(
    user_context: UserContext,
) -> list[ProfileSkillOption]:
    """Catalog of the caller's public skills and authorized registered marketplaces."""
    options = [
        ProfileSkillOption(
            id=f'public:{skill.name}',
            name=skill.name,
            description=skill.description,
            source='public',
            scope=MarketplaceScope.INSTANCE,
        )
        for skill in await _load_global_skills()
        if skill.name and ':' not in skill.name
    ]
    user = await user_context.get_user_info()
    marketplaces = await resolve_registered_marketplaces(user_context, user)
    for marketplace in marketplaces or []:
        options.extend(
            option
            for option, _ in await _profile_marketplace_skill_entries(
                marketplace, user_context
            )
        )
    unique_options = {option.id: option for option in options}
    return sorted(unique_options.values(), key=lambda item: (item.name, item.id))


async def resolve_profile_skills(
    refs: list[str],
    user_context: UserContext,
    marketplaces: list[MarketplaceRegistration],
    disabled_skills: list[str],
) -> list[Skill]:
    requested = set(refs)
    if not requested:
        return []
    resolved: dict[str, Skill] = {}
    if any(ref.startswith('public:') for ref in requested):
        for skill in await _load_instance_public_skills():
            ref = f'public:{skill.name}'
            if ref in requested:
                resolved.setdefault(ref, skill)
    registration_ids = {
        parts[1]
        for ref in requested
        if len(parts := ref.split(':')) == 4 and parts[0] == 'marketplace'
    }
    for marketplace in marketplaces:
        if marketplace_skill_registration_id(marketplace) not in registration_ids:
            continue
        for option, skill in await _profile_marketplace_skill_entries(
            marketplace, user_context
        ):
            if option.id in requested:
                resolved.setdefault(option.id, skill)

    seen = set(disabled_skills)
    seeded: list[Skill] = []
    for ref in refs:
        match = resolved.get(ref)
        if match is None or match.name in seen:
            continue
        seen.add(match.name)
        # These definitions cross into a different filesystem. Never send local
        # paths or enable MCP tools bundled with a skill as part of seeding.
        seeded.append(
            match.model_copy(
                update={'source': None, 'resources': None, 'mcp_tools': None}
            )
        )
    return seeded


@router.post(
    '/marketplace-skills',
    response_model=MarketplaceSkillsPreviewResponse,
)
async def get_marketplace_skills(
    marketplaces: Annotated[
        list[MarketplaceRegistration], Body(max_length=_MAX_MARKETPLACES_PER_REQUEST)
    ],
    user_context: UserContext = user_context_dependency,
) -> MarketplaceSkillsPreviewResponse:
    """Get skills from marketplace repositories.

    This endpoint fetches and returns skill metadata from marketplace repos
    without requiring an active sandbox session. Useful for previewing what
    skills a marketplace provides before or after adding it.

    Each call fetches the marketplace metadata fresh; any signed-in user can
    reach this endpoint, so it downloads only manifests and SKILL.md files,
    within fixed size limits, and never a whole repository.

    Args:
        marketplaces: List of marketplace registrations to fetch skills from.

    Returns:
        MarketplaceSkillsPreviewResponse with skill metadata and any errors.
    """
    return await _preview_marketplace_skills(marketplaces, user_context)


async def _preview_marketplace_skills(
    marketplaces: list[MarketplaceRegistration],
    user_context: UserContext,
    *,
    clone_resolutions: dict[str, _CloneResolution] | None = None,
) -> MarketplaceSkillsPreviewResponse:
    all_skills: list[SkillInfo] = []
    plugins: list[MarketplacePluginPreview] = []
    marketplace_skills: dict[str, list[str]] = {}
    errors: list[str] = []
    conflicts: list[SkillNameConflict] = []
    marketplace_layouts: dict[str, MarketplaceLayout] = {}

    # Built-in skill names, to flag marketplace skills that share one
    builtin_names = {skill.name for skill in await _load_global_skills()}

    # Track cloned directories for cleanup
    cloned_dirs: list[Path] = []

    try:
        for marketplace in marketplaces:
            # Clone the marketplace repo
            clone_path, error = await _clone_marketplace_repo(
                marketplace, user_context, clone_resolutions=clone_resolutions
            )

            if error:
                errors.append(f'{marketplace.name}: {error}')
                continue

            if clone_path is None:
                errors.append(f'{marketplace.name}: Failed to clone repository')
                continue

            cloned_dirs.append(clone_path)

            # Prefer the marketplace manifest so we operate at the *plugin* level.
            # ``Marketplace.load`` parses ``.plugin/marketplace.json`` (or
            # ``.claude-plugin/marketplace.json``) and exposes the plugins and any
            # standalone skills the marketplace advertises. A plugin's bundled
            # skills are intentionally not expanded — the UI shows plugins, not
            # their internals.
            skill_names: list[str] = []
            # Every skill name the marketplace ships, including skills bundled
            # in plugins, which are not surfaced as rows.
            shipped_names: set[str] = set()
            loaded_marketplace: Marketplace | None = None
            manifest_missing = False
            try:
                loaded_marketplace = Marketplace.load(clone_path)
            except FileNotFoundError:
                # No manifest: this is a plain skills repo, not a plugin
                # marketplace. Fall back to its skill folders below.
                manifest_missing = True
            except Exception as e:
                logger.warning(
                    f'Failed to parse marketplace manifest for {marketplace.name}: {e}'
                )
                errors.append(f'{marketplace.name}: invalid marketplace manifest')
                loaded_marketplace = None

            if loaded_marketplace is not None:
                marketplace_layouts[marketplace.name] = 'marketplace'
                for plugin_entry in loaded_marketplace.plugins:
                    plugins.append(
                        MarketplacePluginPreview(
                            name=plugin_entry.name,
                            description=plugin_entry.description,
                            source=marketplace.source,
                            marketplace=marketplace.name,
                        )
                    )
                    shipped_names |= _manifest_entry_skill_names(
                        clone_path, plugin_entry.source, is_plugin=True
                    )
                # Standalone skills declared in the manifest (not plugin-bundled).
                for skill_entry in loaded_marketplace.skills:
                    all_skills.append(
                        SkillInfo(
                            name=skill_entry.name,
                            type='knowledge',
                            source=f'marketplace:{marketplace.name}',
                            triggers=None,
                            description=skill_entry.description,
                        )
                    )
                    skill_names.append(skill_entry.name)
                    shipped_names |= _manifest_entry_skill_names(
                        clone_path, skill_entry.source, is_plugin=False
                    )
            elif manifest_missing:
                # No manifest: list the skill folders a conversation loads.
                # Bundled plugin skills under plugins/*/skills/ are deliberately
                # not flattened — a plugin marketplace should ship a manifest.
                marketplace_layouts[marketplace.name] = (
                    'plugin' if _is_plugin(clone_path) else 'skills'
                )
                try:
                    plain_skills = _plain_repo_skills(clone_path, marketplace.name)
                except Exception as e:
                    logger.warning(f'Failed to read skills from {clone_path}: {e}')
                    plain_skills = []
                all_skills.extend(plain_skills)
                skill_names.extend(skill.name for skill in plain_skills)
                if not plain_skills:
                    errors.append(
                        f'{marketplace.name}: {_NOTHING_TO_LOAD} (expected '
                        '.plugin/marketplace.json or skills/<name>/SKILL.md)'
                    )

            marketplace_skills[marketplace.name] = skill_names

            shipped_names.update(skill_names)
            conflicts.extend(
                SkillNameConflict(
                    name=name,
                    marketplace=marketplace.name,
                    source=marketplace.source,
                    conflicts_with='global',
                )
                for name in sorted(shipped_names & builtin_names)
            )

    except Exception as e:
        logger.exception(
            'Unexpected error in marketplace-skills endpoint', stack_info=True
        )
        errors.append(f'Internal error: {str(e)}')
        # Clean up before raising
        for clone_dir in cloned_dirs:
            _cleanup_clone_dir(clone_dir)
        # Raise HTTP 500 for critical errors
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        # Clean up cloned directories
        for clone_dir in cloned_dirs:
            _cleanup_clone_dir(clone_dir)

    result = MarketplaceSkillsPreviewResponse(
        skills=all_skills,
        plugins=plugins,
        marketplace_skills=marketplace_skills,
        errors=errors,
        conflicts=conflicts,
        marketplace_layouts=marketplace_layouts,
    )

    return result


def _check_failure(error: str) -> MarketplaceCheckResponse:
    """Classify a preview error (``'<name>: <message>'``) for the client."""
    if _NOTHING_TO_LOAD in error:
        return MarketplaceCheckResponse(status='error', reason='empty')
    # A branch or tag is cloned shallow, so git clone itself reports it missing.
    if 'Git checkout failed' in error or 'not found in upstream' in error:
        return MarketplaceCheckResponse(status='error', reason='ref_not_found')
    if 'Repo path not found' in error:
        return MarketplaceCheckResponse(status='error', reason='path_not_found')
    if 'timed out' in error:
        return MarketplaceCheckResponse(status='unchecked', reason='failed')
    if any(
        marker in error
        for marker in (
            'Git clone failed',
            'Invalid repository path',
            'Invalid clone URL',
            _REPOSITORY_NOT_REACHABLE,
            _NO_ACCOUNT_FOR_HOST,
        )
    ):
        return MarketplaceCheckResponse(status='error', reason='not_found')
    return MarketplaceCheckResponse(status='unchecked', reason='failed')


async def _unconnected_named_provider(
    source: str, user_context: UserContext
) -> ProviderType | None:
    """Return the provider ``source`` names when the user has no token for it.

    A private repository there cannot be cloned without one, and git reports
    it exactly like a missing repository, so the client can suggest connecting
    the provider. ``None`` when the source names no provider, the user has its
    token, or the tokens could not be read (then nothing is claimed).
    """
    provider = explicit_source_provider(source)
    if provider is None:
        return None
    try:
        provider_tokens = await user_context.get_provider_tokens()
    except Exception:
        return None
    if isinstance(provider_tokens, Mapping) and provider in provider_tokens:
        return None
    return provider


# Providers whose repository details carry the visibility the provider itself
# reports. Azure DevOps does not read project visibility. Forgejo's repository
# details do not establish that a non-private repo is readable outside its org.
_VISIBILITY_REPORTING_PROVIDERS = frozenset(
    {
        ProviderType.GITHUB,
        ProviderType.GITLAB,
        ProviderType.BITBUCKET,
        ProviderType.BITBUCKET_DATA_CENTER,
    }
)


def _clone_visibility(
    source: str, resolution: _CloneResolution | None
) -> Literal['public', 'private'] | None:
    """The visibility of the repository the check's clone fetched, if known.

    ``'private'`` means the provider reports the repository as not public
    (private, or GitHub/GitLab internal), so it loads only for members whose
    own Git access can read it. It is taken only from the repository the
    authenticated clone resolved and fetched, and for a URL source only when
    the clone went to the URL's own host. Anything else (a public or
    anonymous clone, a lookup that failed, a provider that does not report
    visibility, a clone on a different host) is ``None``: unknown, never
    "private".
    """
    if resolution is None:
        return None
    if resolution.provider not in _VISIBILITY_REPORTING_PROVIDERS:
        return None
    split = _split_git_url_source(source)
    if split is not None and split[0].lower() != resolution.host:
        return None
    return 'public' if resolution.is_public else 'private'


@router.post('/marketplace-check', response_model=MarketplaceCheckResponse)
async def check_marketplace(
    marketplace: MarketplaceRegistration,
    user_context: UserContext = user_context_dependency,
) -> MarketplaceCheckResponse:
    """Check that a marketplace will load in conversations, before it is saved.

    The source is resolved as conversation start resolves it, so the check
    agrees with what the agent-server receives. Repository sources are then
    fetched with the preview. Sources the server does not fetch (sandbox
    folders, hosts that are not a connected provider) are reported unchecked.
    """
    # The resolved source may embed credentials: never log or return it.
    resolved = await authenticate_marketplace_sources(
        [marketplace.model_copy(update={'auto_load': True})], user_context
    )
    resolved_source = resolved[0].source if resolved else marketplace.source
    if not is_agent_server_repository_source(resolved_source):
        if '://' in resolved_source:
            return MarketplaceCheckResponse(status='error', reason='unsupported')
        return MarketplaceCheckResponse(status='unchecked', reason='sandbox_folder')

    split = _split_git_url_source(marketplace.source)
    if (
        split is not None
        and explicit_source_provider(marketplace.source) is None
        and await _match_url_source_to_provider(marketplace.source, user_context)
        is None
    ):
        return MarketplaceCheckResponse(status='unchecked', reason='unknown_host')

    resolutions: dict[str, _CloneResolution] = {}
    try:
        preview = await _preview_marketplace_skills(
            [marketplace], user_context, clone_resolutions=resolutions
        )
    except HTTPException:
        return MarketplaceCheckResponse(status='unchecked', reason='failed')
    if preview.errors:
        error = preview.errors[0]
        failure = _check_failure(error)
        if failure.reason == 'not_found' and 'Git clone failed' in error:
            provider = await _unconnected_named_provider(
                marketplace.source, user_context
            )
            if provider is not None:
                return MarketplaceCheckResponse(
                    status='error', reason='provider_not_connected', provider=provider
                )
        return failure
    if not preview.plugins and not preview.skills:
        return MarketplaceCheckResponse(status='error', reason='empty')
    return MarketplaceCheckResponse(
        status='ok',
        plugin_count=len(preview.plugins),
        skill_count=len(preview.skills),
        layout=preview.marketplace_layouts.get(marketplace.name),
        visibility=_clone_visibility(
            marketplace.source, resolutions.get(marketplace.name)
        ),
    )

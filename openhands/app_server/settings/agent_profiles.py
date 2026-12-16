"""Cloud container for saved ``AgentProfile`` launch specs.

The Agent-Profile analogue of :class:`~openhands.app_server.settings.llm_profiles.LLMProfiles`,
one level up: an :class:`~openhands.sdk.profiles.AgentProfile` *references* an LLM
profile (``llm_profile_ref``) and a subset of the user's MCP servers
(``mcp_server_refs``) rather than embedding the resolved ``llm`` / ``mcp_config``.

Two responsibilities, kept deliberately thin:

* a pydantic envelope ``{profiles: {<id>: AgentProfile}, active: <id> | null}`` stored
  on the ``org.agent_profiles`` ``EncryptedJSON`` column (mirrors ``org.llm_profiles``);
* an :class:`~openhands.sdk.profiles.AgentProfileStoreProtocol` implementation, so the
  SDK FK / seed / id-stamping helpers (``find_referrers`` / ``cascade_rename`` /
  ``save_profile_preserving_identity`` / ``build_seed_profile``) drive a cloud DB store
  verbatim — never re-implemented here (the #3730 thin-boundary contract).

The collection is **id-keyed** (the active pointer and ``LaunchedAgentProfile`` key on
the stable UUID), but the Protocol's mutation surface (``load`` / ``rename`` / ``delete``
/ ``set_llm_profile_ref``) is **name-based** — names are the user-facing, FK-referenced
keys — so those methods look profiles up by ``name`` across the id-keyed dict. Names are
unique because every write goes through ``save_profile_preserving_identity``, which keys
identity on ``name``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Annotated, Any, Final, Self, TypeAlias
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializationInfo,
    field_serializer,
    model_validator,
)

from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.profiles import (
    ACPAgentProfile,
    OpenHandsAgentProfile,
    ProfileLimitExceeded,
    validate_agent_profile,
)
from openhands.sdk.profiles.agent_profile_store import canonical_profile_name

# Mirrors ``MAX_AGENT_PROFILES`` in the local agent-server router
# (openhands-agent-server/.../agent_profiles_router.py) so both backends share
# one cap and ``save_profile_preserving_identity`` enforces it identically.
MAX_AGENT_PROFILES: Final[int] = 50

_AgentProfile: TypeAlias = OpenHandsAgentProfile | ACPAgentProfile


class CloudOpenHandsAgentProfile(OpenHandsAgentProfile):
    skill_refs: list[Annotated[str, Field(min_length=1, max_length=512)]] | None = (
        Field(default=None, max_length=100, exclude_if=lambda refs: refs is None)
    )


CloudAgentProfile: TypeAlias = Annotated[
    CloudOpenHandsAgentProfile | ACPAgentProfile, Field(discriminator='agent_kind')
]


def validate_cloud_agent_profile(
    data: Any,
) -> CloudOpenHandsAgentProfile | ACPAgentProfile:
    if isinstance(data, CloudOpenHandsAgentProfile):
        return data
    refs = None
    if isinstance(data, Mapping):
        data = dict(data)
        refs = data.pop('skill_refs', None)
    profile = validate_agent_profile(data)
    if isinstance(profile, ACPAgentProfile):
        if refs is not None:
            raise ValueError('Selected skills require an OpenHands profile')
        return profile
    # Delegate SDK profile migration before validating the Cloud-owned extension.
    return CloudOpenHandsAgentProfile.model_validate(
        {**profile.model_dump(), 'skill_refs': refs}
    )


# Return-type aliases for the ``list`` / ``list_summaries`` Protocol methods:
# the ``list()`` method shadows the ``list`` builtin in the class body, so a
# bare ``list[...]`` return annotation resolves to the method under mypy.
# Bind the builtin here at module scope instead.
_ProfileNames: TypeAlias = list[str]
_ProfileSummaries: TypeAlias = list[dict[str, Any]]


class AgentProfiles(BaseModel):
    """Id-keyed collection of ``AgentProfile``\\ s + an org-default active pointer.

    Conforms to :class:`~openhands.sdk.profiles.AgentProfileStoreProtocol`: the
    SDK FK / identity / seed helpers operate over this model with no filesystem
    access. ``lock()`` is a re-entrant no-op because the router holds the
    ``org`` row transaction (``SELECT ... FOR UPDATE``) for the whole mutation,
    exactly as ``org_profiles._org_profiles_transaction`` does for LLM profiles.

    Invariants (enforced on validate + assignment):
    - ``active`` is either ``None`` or a key (id) of ``profiles``.
    - Individual profiles that fail to parse (schema drift) are hidden with a
      warning rather than failing the whole ``Settings`` load, and are written
      back verbatim so a reader on an older schema never deletes them.
    """

    model_config = ConfigDict(validate_assignment=True)

    # Keyed by ``str(profile.id)`` — the stable UUID the active pointer and
    # ``LaunchedAgentProfile.agent_profile_id`` reference.
    profiles: dict[str, _AgentProfile] = Field(default_factory=dict)
    active: str | None = None
    _unreadable_profiles: dict[str, Any] = PrivateAttr(default_factory=dict)

    # ── Validation ─────────────────────────────────────────────────

    @model_validator(mode='wrap')
    @classmethod
    def _keep_unreadable_profiles(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        unreadable: dict[str, Any] = {}
        if isinstance(data, dict) and isinstance(data.get('profiles'), dict):
            readable: dict[str, Any] = {}
            for key, raw in data['profiles'].items():
                try:
                    readable[key] = validate_cloud_agent_profile(raw)
                except Exception as exc:  # noqa: BLE001 - schema drift is non-fatal
                    logger.warning(
                        'Skipping invalid agent profile %r: %s', key, type(exc).__name__
                    )
                    unreadable[key] = raw
            data = {**data, 'profiles': readable}
        model = handler(data)
        if unreadable:
            model._unreadable_profiles = unreadable
            if isinstance(data, dict) and data.get('active') in unreadable:
                object.__setattr__(model, 'active', data['active'])
        return model

    @model_validator(mode='after')
    def _reconcile_active(self) -> AgentProfiles:
        if (
            self.active is not None
            and self.active not in self.profiles
            and self.active not in self._unreadable_profiles
        ):
            # Bypass validate_assignment to avoid re-entering this validator.
            object.__setattr__(self, 'active', None)
        return self

    # ── Internal name↔id helpers ───────────────────────────────────

    def _entry_for_name(self, name: str) -> tuple[str, _AgentProfile] | None:
        for pid, profile in self.profiles.items():
            if profile.name == name:
                return pid, profile
        return None

    def _name_taken_by_unreadable(self, name: str) -> bool:
        return any(
            isinstance(raw, dict) and raw.get('name') == name
            for raw in self._unreadable_profiles.values()
        )

    # ── AgentProfileStoreProtocol ──────────────────────────────────

    @contextmanager
    def lock(self, timeout: float = 30.0) -> Iterator[None]:
        """Re-entrant no-op — the router holds the ``org`` row transaction."""
        yield

    def list(self) -> _ProfileNames:
        """Profile "filenames" (``<name>.json``) — used only for emptiness checks."""
        return [f'{profile.name}.json' for profile in self.profiles.values()]

    def list_summaries(self) -> _ProfileSummaries:
        """Metadata projection ``{id, name, agent_kind, revision, llm_profile_ref,
        available_llm_profile_refs, mcp_server_refs}`` per profile — the shape the
        SDK FK scans and the list endpoint consume. The LLM refs are ``None`` for
        ACP profiles."""
        summaries: list[dict[str, Any]] = []
        for pid, profile in self.profiles.items():
            summaries.append(
                {
                    'id': pid,
                    'name': profile.name,
                    'agent_kind': profile.agent_kind,
                    'revision': profile.revision,
                    'llm_profile_ref': (
                        profile.llm_profile_ref
                        if isinstance(profile, OpenHandsAgentProfile)
                        else None
                    ),
                    'available_llm_profile_refs': (
                        profile.available_llm_profile_refs
                        if isinstance(profile, OpenHandsAgentProfile)
                        else None
                    ),
                    'mcp_server_refs': profile.mcp_server_refs,
                }
            )
        return summaries

    def save(
        self,
        profile: _AgentProfile,
        *,
        max_profiles: int | None = None,
    ) -> None:
        """Store ``profile`` under ``str(profile.id)``, overwriting any namesake.

        The id is set by the caller (``save_profile_preserving_identity``). No
        cipher is involved — the profile is secret-free at rest (#4017), and
        the ``org.agent_profiles`` ``EncryptedJSON`` column is the encryption
        boundary regardless (parity with ``org.llm_profiles``).
        """
        pid = str(profile.id)
        if pid not in self.profiles:
            if self._name_taken_by_unreadable(profile.name):
                raise FileExistsError(f'Agent profile {profile.name!r} already exists')
            if (
                max_profiles is not None
                and len(self.profiles) + len(self._unreadable_profiles) >= max_profiles
            ):
                raise ProfileLimitExceeded(f'Profile limit reached ({max_profiles}).')
        self.profiles[pid] = profile

    def load(self, name: str) -> _AgentProfile:
        entry = self._entry_for_name(name)
        if entry is None:
            raise FileNotFoundError(f'Agent profile {name!r} not found')
        return entry[1]

    def delete(self, name: str) -> None:
        """Remove the profile named ``name`` (idempotent). Clears the org-default
        ``active`` pointer if it referenced the deleted profile."""
        entry = self._entry_for_name(name)
        if entry is None:
            return
        pid = entry[0]
        del self.profiles[pid]
        if self.active == pid:
            object.__setattr__(self, 'active', None)

    def rename(self, old_name: str, new_name: str) -> None:
        entry = self._entry_for_name(old_name)
        if entry is None:
            raise FileNotFoundError(f'Agent profile {old_name!r} not found')
        if old_name == new_name:
            return
        if self._entry_for_name(new_name) is not None or self._name_taken_by_unreadable(
            new_name
        ):
            raise FileExistsError(f'Agent profile {new_name!r} already exists')
        pid, profile = entry
        # Preserve the id (and thus the slot + active pointer): rename is a
        # ``name`` edit only.
        self.profiles[pid] = profile.model_copy(update={'name': new_name})

    def set_llm_profile_ref(
        self, name: str, new_ref: str, old_ref: str | None = None
    ) -> None:
        """Repoint one OpenHands profile's LLM profile refs from ``old_ref`` to
        ``new_ref`` (the FK cascade write primitive): ``llm_profile_ref`` and each
        ``available_llm_profile_refs`` entry that names it, as the SDK file store
        does. Without ``old_ref`` the profile's ``llm_profile_ref`` is the one
        repointed. No-op for a missing or ACP-kind profile."""
        entry = self._entry_for_name(name)
        if entry is None:
            return
        pid, profile = entry
        if not isinstance(profile, OpenHandsAgentProfile):
            return
        old_key = canonical_profile_name(old_ref or profile.llm_profile_ref)
        update: dict[str, Any] = {}
        if canonical_profile_name(profile.llm_profile_ref) == old_key:
            update['llm_profile_ref'] = new_ref
        refs = profile.available_llm_profile_refs
        if isinstance(refs, list):
            # A validated list always holds ``llm_profile_ref``, so repointing
            # its entries keeps the default route in it.
            update['available_llm_profile_refs'] = list(
                dict.fromkeys(
                    new_ref if canonical_profile_name(ref) == old_key else ref
                    for ref in refs
                )
            )
        self.profiles[pid] = profile.model_copy(update=update)

    def name_for_id(self, profile_id: str | UUID) -> str | None:
        profile = self.profiles.get(str(profile_id))
        return profile.name if profile is not None else None

    # ── Serialization ──────────────────────────────────────────────

    @field_serializer('profiles')
    def _profiles_serializer(
        self,
        profiles: dict[str, _AgentProfile],
        info: SerializationInfo,
    ) -> dict[str, Any]:
        # Thread the serialization context through — a no-op for AgentProfile
        # today (secret-free since #4017), kept for parity with LLMProfiles'
        # write-back pattern.
        return {
            **self._unreadable_profiles,
            **{
                pid: profile.model_dump(mode='json', context=info.context)
                for pid, profile in profiles.items()
            },
        }

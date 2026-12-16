"""Shared wire metadata and registration identity for profile skill selection."""

import hashlib
import json
import os

from pydantic import BaseModel

from openhands.app_server.settings.settings_models import (
    MarketplaceRegistration,
    MarketplaceScope,
)


class ProfileSkillOption(BaseModel):
    id: str
    name: str
    description: str | None
    source: str
    scope: MarketplaceScope


def agent_profile_skill_allowlist_enabled() -> bool:
    return os.getenv('ENABLE_AGENT_PROFILE_SKILL_ALLOWLIST', 'false').lower() in (
        'true',
        '1',
    )


def marketplace_skill_registration_id(registration: MarketplaceRegistration) -> str:
    """Hash the validated, scoped registration before any auth URL rewriting.

    Keep Git source/ref case as given. Auto-load is not part of the identity:
    explicit selection can name a skill regardless of that setting.
    """
    identity = (
        registration.scope,
        registration.name,
        registration.source,
        registration.ref or None,
        (registration.repo_path or '').rstrip('/') or None,
    )
    return hashlib.sha256(
        json.dumps(identity, separators=(',', ':')).encode()
    ).hexdigest()

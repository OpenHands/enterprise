"""Default-off GitHub App broker settings."""

import os
from uuid import UUID


def is_github_broker_enabled() -> bool:
    return os.getenv('GITHUB_BROKER_ENABLED', '').strip().lower() in ('true', '1')


def github_broker_allowed_for_org(org_id: UUID | None) -> bool:
    allowed = {
        item.strip() for item in os.getenv('GITHUB_BROKER_ORG_IDS', '').split(',')
    }
    return org_id is not None and str(org_id) in allowed

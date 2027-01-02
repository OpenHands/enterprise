"""The flavors this server knows about. Adding a domain starts with an entry here."""

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True)
class Flavor:
    id: str
    # The invite-only feature flag that turns the flavor on for a user or an
    # organization (see ``FeatureFlagService.is_invited``).
    flag_key: str
    # False for 'code': the general app served at another path. Its
    # conversations are ordinary ones and carry no flavor.
    owns_conversations: bool = True
    # False while a flavor's conversations may not be started by an ordinary
    # start request.
    direct_start: bool = True


FLAVORS: Final[dict[str, Flavor]] = {
    flavor.id: flavor
    for flavor in (
        Flavor('code', 'ENABLE_FLAVOR_CODE', owns_conversations=False),
        # A security test may only start against a target whose ownership was
        # verified, through a flow that checks it first. Until that flow
        # exists, nothing can start a Cyber conversation.
        Flavor('cyber', 'ENABLE_FLAVOR_CYBER', direct_start=False),
        Flavor('finance', 'ENABLE_FLAVOR_FINANCE'),
    )
}

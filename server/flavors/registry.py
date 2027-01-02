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
    # The folder under ``server/flavors/agents`` whose instructions and skills
    # the server adds to every conversation of the flavor.
    agent: str | None = None
    # Ask the user before the agent writes to a connected system.
    confirm_connector_writes: bool = False
    # The server chooses the model of the flavor's conversations, and a
    # running conversation cannot be switched to another.
    sets_model: bool = False


FLAVORS: Final[dict[str, Flavor]] = {
    flavor.id: flavor
    for flavor in (
        Flavor('code', 'ENABLE_FLAVOR_CODE', owns_conversations=False),
        # A security test may only start against a target whose ownership was
        # verified. An ordinary start request cannot start a Cyber
        # conversation; ``server.cyber.launch`` decides each one, and names
        # its agent.
        Flavor('cyber', 'ENABLE_FLAVOR_CYBER', direct_start=False, sets_model=True),
        Flavor(
            'finance',
            'ENABLE_FLAVOR_FINANCE',
            agent='finance',
            confirm_connector_writes=True,
        ),
    )
}

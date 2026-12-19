"""Epic poem demo endpoint.

Returns the title used by the ``/epic-poem`` slash command. The Canvas UI
calls this before invoking the command so the agent receives a name for the
poem from the enterprise backend. This is a demo feature used to exercise
the ``verify-this`` preview-verification automation with a multi-PR,
multi-repo bundle; it carries no user data and requires no authentication.
"""

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix='/epic-poem', tags=['Epic poem'])


class EpicPoemName(BaseModel):
    name: str


@router.get('/name')
async def get_epic_poem_name() -> EpicPoemName:
    """Return the poem's title.

    A fixed value keeps the demo deterministic and screenshot-able.
    """
    return EpicPoemName(name='The OpenHands Epic')

"""Who is in a support room now, from LiveKit (#2624).

The agent tells the caller who joins, so a supporter without sign-in needs the
caller and the agent to use a join code.
"""

from __future__ import annotations

from fastapi import status
from livekit import api
from livekit.api.twirp_client import TwirpError

from .livekit_tokens import is_agent_identity


async def identities(lkapi: api.LiveKitAPI, room_name: str) -> list[str]:
    try:
        people = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))
    except TwirpError as exc:
        if exc.status == status.HTTP_404_NOT_FOUND:
            return []
        raise
    return [p.identity for p in people.participants]


async def set_right_to_speak(
    lkapi: api.LiveKitAPI, room_name: str, identity: str, allowed: bool
) -> None:
    await lkapi.room.update_participant(
        api.UpdateParticipantRequest(
            room=room_name,
            identity=identity,
            permission=api.ParticipantPermission(
                can_subscribe=True, can_publish=allowed, can_publish_data=allowed
            ),
        )
    )


def has_agent(people: list[str]) -> bool:
    return any(map(is_agent_identity, people))


async def caller_can_hear_the_agent(
    lkapi: api.LiveKitAPI, room_name: str, caller_identity: str | None
) -> bool:
    people = await identities(lkapi, room_name)
    return caller_identity in people and has_agent(people)

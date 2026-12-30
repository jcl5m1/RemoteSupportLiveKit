"""LiveKit access-token minting.

Grants per role are specified in docs/02-architecture.md. Two rules that must
not be relaxed:

  * No client ever receives ``room_admin``. Room metadata carries the AI toggle
    and the recording indicator; a client that could rewrite it could lie to the
    other participant.
  * No client receives ``can_update_own_metadata``. Roles are server-assigned.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta

from livekit import api

from ..config import get_settings
from ..models import ParticipantRole

settings = get_settings()

CALLER_PREFIX = "caller-"
SUPPORT_PREFIX = "support-"
UNVERIFIED_SUPPORT_PREFIX = "support-guest-"
AGENT_IDENTITY = "agent"
GUEST_PREFIX = "guest-"
OPEN_CALL_ROOM_PREFIX = "call_"
TRANSLATION_ROOM_PREFIX = "tr_"


def room_name_for(session_id: uuid.UUID) -> str:
    return f"rs_{session_id}"


def open_call_room_name(call_id: str) -> str:
    return f"{OPEN_CALL_ROOM_PREFIX}{call_id}"


def translation_room_name(call_id: str) -> str:
    return f"{TRANSLATION_ROOM_PREFIX}{call_id}"


def make_guest_identity(display_name: str | None = None) -> str:
    """``guest-<name-slug>-<hex>``; the slug makes recording filenames readable."""
    slug = re.sub(r"[^a-z0-9]+", "-", (display_name or "").lower()).strip("-")[:24]
    suffix = uuid.uuid4().hex[:8]
    return f"{GUEST_PREFIX}{slug}-{suffix}" if slug else f"{GUEST_PREFIX}{suffix}"


def make_caller_identity() -> str:
    return f"{CALLER_PREFIX}{uuid.uuid4().hex[:8]}"


def make_support_identity(user_id: str) -> str:
    return f"{SUPPORT_PREFIX}{user_id}"


def make_unverified_support_identity() -> str:
    """Supporter without sign-in. It keeps the ``support-`` prefix, so all role
    checks hold. A Firebase user id has no dash, so the two cannot be equal."""
    return f"{UNVERIFIED_SUPPORT_PREFIX}{uuid.uuid4().hex[:12]}"


def is_agent_identity(identity: str) -> bool:
    """The LiveKit SDK names a dispatched agent ``agent-<job id>``
    (``JobRequest.accept``), not the bare ``agent`` of the transcript rows."""
    return identity == AGENT_IDENTITY or identity.startswith(f"{AGENT_IDENTITY}-")


def role_from_identity(identity: str) -> ParticipantRole | None:
    if is_agent_identity(identity):
        return ParticipantRole.AGENT
    if identity.startswith(CALLER_PREFIX):
        return ParticipantRole.CALLER
    if identity.startswith(SUPPORT_PREFIX):
        return ParticipantRole.SUPPORT
    return None


def build_token(
    *,
    room_name: str,
    identity: str,
    role: ParticipantRole,
    display_name: str | None,
    session_id: uuid.UUID,
    ttl_seconds: int,
    verified: bool | None = None,
    can_publish: bool = True,
) -> str:
    """Build a scoped LiveKit room token.

    The signed metadata is the authoritative role claim. No client ever receives
    room_admin or can_update_own_metadata, so the name and the ``verified``
    attribute of a supporter are the ones the server set.

    ``can_publish=False``: the person can send no audio, video or data. The agent
    permits it after the caller heard who joined (agent/join_notice.py).
    """
    attributes = {"role": role.value, "display_name": display_name or ""}
    if verified is not None:
        attributes["verified"] = "true" if verified else "false"
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(display_name or "")
        .with_metadata(
            json.dumps({"role": role.value, "session_id": str(session_id)})
        )
        .with_attributes(attributes)
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=can_publish,
                can_subscribe=True,
                can_publish_data=can_publish,
                can_update_own_metadata=False,
                room_admin=False,
            )
        )
        .with_ttl(timedelta(seconds=ttl_seconds))
        .to_jwt()
    )


def build_guest_token(
    *,
    room_name: str,
    identity: str,
    display_name: str | None,
    ttl_seconds: int,
    microphone_only: bool = False,
) -> str:
    """Token for an open-call or translation-call guest. Same grant limits as
    session roles. ``microphone_only``: no camera and no screen share."""
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(display_name or "")
        .with_metadata(json.dumps({"role": "guest"}))
        .with_attributes({"role": "guest", "display_name": display_name or ""})
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_publish_sources=["microphone"] if microphone_only else None,
                can_subscribe=True,
                can_publish_data=True,
                can_update_own_metadata=False,
                room_admin=False,
            )
        )
        .with_ttl(timedelta(seconds=ttl_seconds))
        .to_jwt()
    )

"""Time-limited links to open-call photos.

Participants see a photo in an ``<img>``, which cannot send an Authorization
header. The link in the chat card therefore carries its own proof: an expiry
time and an HMAC over call id, photo name and expiry.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from ..config import get_settings


def _signature(call_id: str, name: str, expires: int) -> str:
    message = f"call-photo\n{call_id}\n{name}\n{expires}".encode()
    key = get_settings().caller_jwt_secret.encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def photo_path(call_id: str, name: str) -> str:
    """App path of a photo (``name`` is ``photos/<file>``), valid for a limited time."""
    expires = int(time.time()) + get_settings().call_photo_link_ttl_seconds
    return f"/v1/calls/{call_id}/{name}?exp={expires}&sig={_signature(call_id, name, expires)}"


def is_valid(call_id: str, name: str, expires: int | None, signature: str | None) -> bool:
    if expires is None or not signature or expires < time.time():
        return False
    return hmac.compare_digest(
        _signature(call_id, name, expires).encode(), signature.encode()
    )

"""Web push to the browsers of supporters (#2666), RFC 8030 and RFC 8292.

A push has **no content**. The service worker shows a fixed text, so the push
service (Google, Mozilla, Apple or Microsoft, by browser) learns nothing about the
caller or the call, and no encryption is necessary.

The address of a subscription comes from a client, and the server sends a request
to it. Only the known push services are possible. The address is also a secret:
never log it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ..config import get_settings

logger = logging.getLogger("remote-support-backend")
settings = get_settings()

_HOSTS = frozenset({"fcm.googleapis.com", "web.push.apple.com"})
_DOMAINS = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
# In all, not for each step: the caller waits for the result.
TIMEOUT_SECONDS = 5.0

# ``sent``: the push service took the alert. This does not say that the device showed
# it: no push service tells that. ``gone``: the subscription does not exist any more.
# ``unknown``: no answer in time.
Result = Literal["sent", "gone", "refused", "unknown"]


@lru_cache
def _private_key(encoded: str) -> ec.EllipticCurvePrivateKey | None:
    if not encoded:
        return None
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        if len(raw) != 32:
            raise ValueError("not 32 bytes")
        return ec.derive_private_key(int.from_bytes(raw), ec.SECP256R1())
    except ValueError:
        logger.error("WEB_PUSH_PRIVATE_KEY is not valid: web push is off")
        return None


def public_key() -> str | None:
    """For ``pushManager.subscribe``. None: web push is off."""
    key = _private_key(settings.web_push_private_key)
    if key is None:
        return None
    raw = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def endpoint_allowed(endpoint: str) -> bool:
    try:
        url = urlsplit(endpoint)
        port = url.port
        # What the server really uses. It refuses more than urlsplit does.
        same_host = httpx.URL(endpoint).host == url.hostname
    except (ValueError, httpx.InvalidURL):
        return False
    host = url.hostname or ""
    return (
        same_host
        and endpoint.isascii()
        and endpoint.isprintable()
        and url.scheme == "https"
        and port in (None, 443)
        and url.username is None
        and url.password is None
        and (host in _HOSTS or host.endswith(_DOMAINS))
    )


async def send(client: httpx.AsyncClient, endpoint: str) -> Result:
    """Send one alert. Never raises: one bad subscription must not stop the others."""
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            return await _send(client, endpoint)
    except (TimeoutError, httpx.TimeoutException):
        logger.warning("web push: no answer in time")
        return "unknown"
    except (httpx.ConnectError, httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
        logger.warning("web push failed: %s", type(exc).__name__)
        return "refused"
    except Exception as exc:  # noqa: BLE001 -- see above
        logger.warning("web push failed: %s", type(exc).__name__)
        return "unknown"


async def _send(client: httpx.AsyncClient, endpoint: str) -> Result:
    key = _private_key(settings.web_push_private_key)
    if key is None or not endpoint_allowed(endpoint):
        return "refused"
    url = urlsplit(endpoint)
    token = jwt.encode(
        {
            "aud": f"https://{url.netloc}",
            "exp": int(time.time()) + 3600,
            "sub": f"https://{settings.app_link_host}",
        },
        key,
        algorithm="ES256",
    )
    resp = await client.post(
        endpoint,
        headers={
            "Authorization": f"vapid t={token}, k={public_key()}",
            # A phone that is off for longer gets no old alert.
            "TTL": str(settings.support_answer_seconds),
            "Urgency": "high",  # also wakes a phone that sleeps
        },
    )
    if resp.is_success:
        return "sent"
    if resp.status_code in (404, 410):
        return "gone"
    logger.warning("web push refused: host=%s status=%d", url.hostname, resp.status_code)
    return "refused"


def http_client() -> httpx.AsyncClient:
    # No redirects: they could lead to another host.
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)

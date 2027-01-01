"""Typed-chat vision demo. Joins one named room as a participant, never as a worker."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import httpx
from livekit import api, rtc

from . import vision_core as core
from .vision_client import ModelClient
from .vision_pair import PairedCall, Tester

logger = logging.getLogger(core.AGENT_NAME)
CALL_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]\Z")
MODEL_TIMEOUT_S = 25.0
ROOM_SETTINGS = {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_ROOM"}
MANUAL_SETTINGS = {"LIVEKIT_TESTER_IDENTITY", "LIVEKIT_TESTER_SID"}
ALIAS_SETTING = "LIVEKIT_TESTER_ALIAS"
SETTING_NAMES = ROOM_SETTINGS | MANUAL_SETTINGS | {ALIAS_SETTING}


class AliasPairingRefused(ValueError):
    """No safe, exact match in the named room."""


def pairing_selector(settings: dict[str, str]) -> Tester | str:
    pairing_fields = settings.keys() - ROOM_SETTINGS
    if pairing_fields == MANUAL_SETTINGS:
        return Tester(settings["LIVEKIT_TESTER_IDENTITY"], settings["LIVEKIT_TESTER_SID"])
    if pairing_fields == {ALIAS_SETTING}:
        alias = settings[ALIAS_SETTING]
        if re.fullmatch(r"vision-[0-9a-f]{10}", alias):
            return alias
        raise AliasPairingRefused("use a fresh vision- alias with ten lowercase hex digits")
    raise ValueError("choose either the tester alias or the manual identity and SID")


def private_settings(path: Path) -> dict[str, str]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("settings file must be an owner-only regular file")
        raw = source.read(8193)
    if len(raw) > 8192:
        raise ValueError("settings file too large")
    settings = {}
    for line in raw.decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, value = line.partition("=")
        if not separator or name not in SETTING_NAMES or name in settings or not value.strip():
            raise ValueError("invalid or duplicate settings field")
        settings[name] = value.strip()
    if not ROOM_SETTINGS <= settings.keys():
        raise ValueError("all LiveKit room settings are required")
    pairing_selector(settings)
    return settings


def named_room(value: str) -> str:
    if not value.startswith("call_") or not CALL_ID.fullmatch(value.removeprefix("call_")):
        raise ValueError("use an explicit call_<code> room")
    return value


def select_alias_tester(alias: str, participants) -> Tester:
    if len(participants) != 1:
        raise AliasPairingRefused("the named room must contain exactly one participant")
    guest = participants[0]
    if (
        guest.kind != api.ParticipantInfo.Kind.STANDARD
        or guest.state != api.ParticipantInfo.State.ACTIVE
        or guest.name != alias
    ):
        raise AliasPairingRefused(
            "the only participant must be an active guest with the exact alias"
        )
    try:
        return Tester(guest.identity, guest.sid)
    except ValueError:
        raise AliasPairingRefused(
            "the matching participant is not an open-call guest session"
        ) from None


async def resolve_alias(settings: dict[str, str], ws_url: str, room: str, alias: str) -> Tester:
    async def refuse_redirect(*_):
        raise AliasPairingRefused("the named-room lookup may not redirect")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(refuse_redirect)
    async with (
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5),
            trace_configs=[trace],
            trust_env=False,
        ) as session,
        api.LiveKitAPI(
            ws_url,
            api_key=settings["LIVEKIT_API_KEY"],
            api_secret=settings["LIVEKIT_API_SECRET"],
            session=session,
            failover=False,
        ) as livekit,
    ):
        result = await livekit.room.list_participants(api.ListParticipantsRequest(room=room))
    return select_alias_tester(alias, result.participants)


async def keyed_join(
    settings: dict[str, str], *, allow_hosted: bool
) -> tuple[tuple[str, str], Tester]:
    ws_url = settings["LIVEKIT_URL"]
    parsed = urlsplit(ws_url)
    if parsed.hostname == "127.0.0.1":
        core.loopback_url(ws_url, {"ws", "wss"})
    elif (
        not allow_hosted
        or parsed.scheme != "wss"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("hosted signaling requires explicit opt-in and an uncredentialed wss URL")
    room = named_room(settings["LIVEKIT_ROOM"])
    selected = pairing_selector(settings)
    tester = (
        await resolve_alias(settings, ws_url, room, selected)
        if isinstance(selected, str)
        else selected
    )
    token = (
        api.AccessToken(settings["LIVEKIT_API_KEY"], settings["LIVEKIT_API_SECRET"])
        .with_identity(core.AGENT_NAME)
        .with_name(core.DISPLAY_NAME)
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room,
                can_publish=False,
                can_publish_data=True,
                can_subscribe=True,
            )
        )
        .to_jwt()
    )
    return (ws_url, token), tester


async def guest_join(http: httpx.AsyncClient, backend_url: str, code: str) -> tuple[str, str]:
    if not CALL_ID.fullmatch(code):
        raise ValueError("invalid open-call code")
    base = core.loopback_url(backend_url, {"http", "https"})
    response = await http.post(
        f"{base}/v1/calls/{code}/join", json={"display_name": core.DISPLAY_NAME}, timeout=10.0
    )
    response.raise_for_status()
    credentials = response.json()["livekit"]
    if credentials["room_name"] != named_room(f"call_{code}"):
        raise ValueError("backend returned a different room")
    return core.loopback_url(credentials["ws_url"], {"ws", "wss"}), credentials["token"]


async def run(args) -> None:
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as http:
        model = ModelClient(http, args.model_url, args.timeout)
        (await http.get(f"{model.url}/health", timeout=5.0)).raise_for_status()
        if args.settings_file is not None:
            settings = private_settings(args.settings_file)
            connect, tester = await keyed_join(settings, allow_hosted=args.allow_hosted)
        else:
            tester = Tester(args.tester_identity, args.tester_sid)
            connect = await guest_join(http, args.backend_url, args.call_id)
        room = rtc.Room()
        pair = PairedCall(room, tester, model.answer, inference_timeout_s=args.timeout)
        pair.attach()
        try:
            async with asyncio.timeout(15):
                await room.connect(*connect, options=rtc.RoomOptions(auto_subscribe=False))
            pair.refresh()
            logger.info("room_joined")
            await pair.wait()
        finally:
            pair.stop("room_exit")
            try:
                async with asyncio.timeout(5):
                    await room.disconnect()
            finally:
                await pair.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--call-id", help="local open-call code (guest token; no key)")
    target.add_argument("--settings-file", type=Path, help="owner-only KEY=VALUE file")
    parser.add_argument("--backend-url", help="local backend base URL for guest mode")
    parser.add_argument("--model-url", required=True, help="loopback model service URL")
    parser.add_argument(
        "--tester-identity", help="paired browser's guest identity in local guest mode"
    )
    parser.add_argument(
        "--tester-sid", help="paired browser's current participant SID in guest mode"
    )
    parser.add_argument("--allow-hosted", action="store_true", help="explicit hosted demo opt-in")
    parser.add_argument(
        "--timeout", type=float, default=MODEL_TIMEOUT_S, help="seconds after captures"
    )
    args = parser.parse_args()
    if not 0 < args.timeout <= 60:
        parser.error("timeout must be in (0, 60] seconds")
    if args.call_id and (
        not args.backend_url or not args.tester_identity or not args.tester_sid or args.allow_hosted
    ):
        parser.error("guest mode requires loopback backend and tester identity/SID; no hosted mode")
    if args.settings_file and (args.backend_url or args.tester_identity or args.tester_sid):
        parser.error("keyed room and tester settings come only from the settings file")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    logger.setLevel(logging.INFO)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0
    except AliasPairingRefused:
        logger.error("alias_pairing_refused: check the private alias and the single active guest")
        return 1
    except Exception as exc:  # noqa: BLE001 — exception text may contain credentials.
        logger.error("agent_stopped type=%s", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

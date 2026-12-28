#!/usr/bin/env python3
"""Host-side runner for the standalone vision participant (#2414, PR 1).

The vision container gets no LiveKit API key. This runner does the steps that
need the key, on the host, outside the container:

  find-tester  List the participants of an open-meeting room. Find the tester
               by a one-time alias display name. Print the tester identity.
  mint         Mint a short-lived subscribe-only token for one room.
               The token never goes to stdout or to a log.
  start        find-tester, then mint, then docker run the container.

The runner reads LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET from the
process environment first, then from backend/.env (the same file the backend
and infra/docker-compose.yml use). It never prints the key or the secret.

Use the backend venv: backend/.venv/bin/python scripts/vision-runner/run.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = REPO_ROOT / "backend" / ".env"

# Same rules as backend/app/routers/calls.py (_CALL_ID_RE, _normalize_call_id)
# and backend/app/services/livekit_tokens.py (open_call_room_name).
CALL_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$")
OPEN_CALL_ROOM_PREFIX = "call_"
GUEST_PREFIX = "guest-"
# The backend gives the exact identity "agent" the support-agent role.
BACKEND_AGENT_IDENTITY = "agent"

TOKEN_TTL_LIMIT_S = 15 * 60
DISPLAY_NAME = "Vision demo"
NETWORK = "rs-vision"
HEAVY_CLASS = "gpu-llm"
CONTAINER_MODEL_DIR = "/model"
# The only variables the container gets (agent/README.vision-ci.md on PR 1).
CONTAINER_ENV = (
    "LIVEKIT_URL",
    "LIVEKIT_TOKEN",
    "RS_ROOM",
    "RS_PARTICIPANT_IDENTITY",
    "RS_TESTER_IDENTITY",
    "RS_SESSION_ID",
    "MODEL_DIR",
)


class RunnerError(Exception):
    """A refusal with a message that contains no secret."""


@dataclass(frozen=True)
class ServerConfig:
    url: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


# ---------------------------------------------------------------- config


def parse_env_file(path: Path) -> dict[str, str]:
    """Read KEY=VALUE lines. Supports comments, "export" and simple quotes."""
    values: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def load_server_config(env_file: Path | None, environ=os.environ) -> ServerConfig:
    """Process environment wins over the file, as in pydantic-settings."""
    path = env_file or Path(environ.get("RS_BACKEND_ENV", DEFAULT_ENV_FILE))
    file_values = parse_env_file(path) if path.is_file() else {}
    names = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    got = {n: environ.get(n) or file_values.get(n, "") for n in names}
    missing = [n for n in names if not got[n]]
    if missing:
        raise RunnerError(f"missing {', '.join(missing)} (env or {path})")
    url = got["LIVEKIT_URL"]
    if not url.startswith("wss://"):
        raise RunnerError("LIVEKIT_URL must be a wss:// URL")
    return ServerConfig(url, got["LIVEKIT_API_KEY"], got["LIVEKIT_API_SECRET"])


def room_for(room: str | None, call: str | None) -> str:
    """Return an open-meeting room name from --room or --call."""
    if bool(room) == bool(call):
        raise RunnerError("give exactly one of --room or --call")
    if call is not None:
        code = call.strip().lower()
        if not CALL_ID_RE.match(code):
            raise RunnerError("call code must be 3-64 letters, digits or dashes")
        return OPEN_CALL_ROOM_PREFIX + code
    assert room is not None
    if not room.startswith(OPEN_CALL_ROOM_PREFIX) or not CALL_ID_RE.match(
        room.removeprefix(OPEN_CALL_ROOM_PREFIX)
    ):
        raise RunnerError("only open-meeting rooms (call_<code>) are supported")
    return room


# ---------------------------------------------------------------- tester lookup


def select_tester(participants, alias: str) -> str:
    """Return the identity of the only participant, if it is the alias guest.

    The launcher stops when a second participant is in the room. Thus we
    require exactly one participant here too.
    """
    from livekit import api

    if not alias or alias != alias.strip():
        raise RunnerError("alias must be a non-empty name without outer spaces")
    if len(participants) != 1:
        raise RunnerError(
            f"room must contain exactly one participant (now {len(participants)})"
        )
    p = participants[0]
    if p.name != alias:
        raise RunnerError("the participant display name is not the alias")
    if p.kind != api.ParticipantInfo.Kind.STANDARD:
        raise RunnerError("the participant is not a standard client")
    if p.state != api.ParticipantInfo.State.ACTIVE:
        raise RunnerError("the participant is not active yet")
    if not p.identity.startswith(GUEST_PREFIX):
        raise RunnerError("the participant is not an open-meeting guest")
    return p.identity


async def list_participants(cfg: ServerConfig, room: str):
    import aiohttp
    from livekit import api

    async with (
        aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10), trust_env=False
        ) as session,
        api.LiveKitAPI(
            cfg.url, cfg.api_key, cfg.api_secret, session=session
        ) as lk,
    ):
        try:
            result = await lk.room.list_participants(
                api.ListParticipantsRequest(room=room)
            )
        except Exception as exc:  # noqa: BLE001 - the room is not open yet
            if getattr(exc, "code", None) == "not_found":
                raise RunnerError("the room does not exist yet (nobody joined)") from None
            raise
    return list(result.participants)


def find_tester(cfg: ServerConfig, room: str, alias: str, wait_s: float = 0.0,
                poll_s: float = 3.0, lister=None, sleep=time.sleep) -> str:
    """Poll the room until the alias guest is the only participant."""
    lister = lister or (lambda: asyncio.run(list_participants(cfg, room)))
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return select_tester(lister(), alias)
        except RunnerError as exc:
            if time.monotonic() >= deadline:
                raise
            log(f"waiting for tester: {exc}")
        except Exception as exc:  # noqa: BLE001 - never print API details
            raise RunnerError(f"participant list failed: {type(exc).__name__}") from None
        sleep(poll_s)


# ---------------------------------------------------------------- token


def new_identity() -> str:
    return f"agent-vision-{secrets.token_hex(4)}"


def new_session_id() -> str:
    """Open meetings have no backend session. Use an opaque run id."""
    return f"run-{uuid.uuid4().hex}"


def mint_token(cfg: ServerConfig, room: str, identity: str,
               ttl_s: int = TOKEN_TTL_LIMIT_S) -> str:
    """Subscribe + data only. No publish, no kind claim, display name set."""
    from livekit import api

    if not 0 < ttl_s <= TOKEN_TTL_LIMIT_S:
        raise RunnerError(f"ttl must be 1-{TOKEN_TTL_LIMIT_S} s")
    if identity == BACKEND_AGENT_IDENTITY or not identity.startswith("agent-vision-"):
        raise RunnerError("identity must be agent-vision-<random>")
    grants = api.VideoGrants(
        room_join=True,
        room=room,
        can_publish=False,
        can_subscribe=True,
        can_publish_data=True,
    )
    return (
        api.AccessToken(cfg.api_key, cfg.api_secret)
        .with_identity(identity)
        .with_name(DISPLAY_NAME)
        .with_grants(grants)
        .with_ttl(timedelta(seconds=ttl_s))
        .to_jwt()
    )


def token_claims(token: str) -> dict:
    """Decode the JWT payload without a signature check (for reports only)."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def claims_summary(token: str) -> dict:
    """Claims that are safe to print. The signature is not included."""
    c = token_claims(token)
    video = c.get("video", {})
    return {
        "sub": c.get("sub"),
        "name": c.get("name"),
        "room": video.get("room"),
        "ttl_s": c["exp"] - c.get("nbf", c["exp"]),
        "kind": c.get("kind"),
        "grants": {k: v for k, v in video.items() if v is True},
    }


def container_env(cfg: ServerConfig, token: str, room: str, identity: str,
                  tester: str, session_id: str) -> dict[str, str]:
    env = {
        "LIVEKIT_URL": cfg.url,
        "LIVEKIT_TOKEN": token,
        "RS_ROOM": room,
        "RS_PARTICIPANT_IDENTITY": identity,
        "RS_TESTER_IDENTITY": tester,
        "RS_SESSION_ID": session_id,
        "MODEL_DIR": CONTAINER_MODEL_DIR,
    }
    assert tuple(env) == CONTAINER_ENV
    return env


def write_env_file(path: Path, env: dict[str, str]) -> None:
    """Write a docker --env-file with mode 0600. Refuse to overwrite."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        for k, v in env.items():
            f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- docker


def docker_command(image: str, model_dir: Path, mem_gib: int, run_id: str,
                   heavy_unit: str) -> list[str]:
    """docker run argv. Variables pass by name only: no value is in argv."""
    cmd = [
        "docker", "run", "--rm", "--init",
        "--name", f"rs-vision-{run_id}",
        "--network", NETWORK,
        "--gpus", "1",
        "--read-only", "--tmpfs", "/tmp",
        "--memory", f"{mem_gib}g", "--memory-swap", f"{mem_gib}g",
        "--pids-limit", "512",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--label", f"heavy.unit={heavy_unit}",
        "--label", "rs.vision-runner=1",
        "--mount", f"type=bind,src={model_dir},dst={CONTAINER_MODEL_DIR},readonly",
    ]
    for name in CONTAINER_ENV:
        cmd += ["--env", name]
    return cmd + [image]


def ensure_network(run=subprocess.run) -> None:
    """A user bridge network. No port is published on it."""
    probe = run(["docker", "network", "inspect", NETWORK],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode != 0:
        run(["docker", "network", "create", "--driver", "bridge", NETWORK],
            check=True, stdout=subprocess.DEVNULL)


def heavy_wrap(argv: list[str], mem_gib: int) -> list[str]:
    heavy = shutil.which("heavy") or str(Path.home() / "github/discord_agent/bin/heavy")
    return [heavy, "--class", HEAVY_CLASS, "--mem", f"{mem_gib}G", "--",
            sys.executable, str(Path(__file__).resolve()), *argv]


# ---------------------------------------------------------------- commands


def log(msg: str) -> None:
    print(f"vision-runner: {msg}", file=sys.stderr, flush=True)


def cmd_find_tester(args, cfg: ServerConfig) -> int:
    room = room_for(args.room, args.call)
    print(find_tester(cfg, room, args.alias, wait_s=args.wait))
    return 0


def cmd_mint(args, cfg: ServerConfig) -> int:
    room = room_for(args.room, args.call)
    identity = new_identity()
    token = mint_token(cfg, room, identity, args.ttl)
    log("token claims: " + json.dumps(claims_summary(token), sort_keys=True))
    if args.env_out:
        env = container_env(cfg, token, room, identity, args.tester,
                            args.session_id or new_session_id())
        write_env_file(Path(args.env_out), env)
        log(f"wrote container env file {args.env_out} (mode 0600); delete it after use")
    else:
        log("no --env-out: token discarded")
    return 0


def cmd_start(args, cfg: ServerConfig, run=subprocess.run) -> int:
    room = room_for(args.room, args.call)
    model_dir = Path(args.model_dir).resolve()
    if not model_dir.is_dir():
        raise RunnerError("--model-dir is not a directory")
    heavy_unit = os.environ.get("HEAVY_UNIT", "")
    if not heavy_unit and not args.dry_run:
        if args.no_heavy:
            raise RunnerError("HEAVY_UNIT is not set; run under heavy")
        log(f"re-running under heavy --class {HEAVY_CLASS} --mem {args.mem}G")
        argv = list(args.argv)
        if args.alias is None:
            # Keep the same alias for the inner run.
            args.alias = new_alias()
            argv = [*argv, "--alias", args.alias]
            tell_alias(args.alias, room)
        return run(heavy_wrap(argv, args.mem)).returncode

    if args.alias is None:
        args.alias = new_alias()
        tell_alias(args.alias, room)
    tester = find_tester(cfg, room, args.alias, wait_s=args.wait)
    log(f"tester found: {tester}")

    run_id = secrets.token_hex(4)
    identity = new_identity()
    session_id = new_session_id()
    cmd = docker_command(args.image, model_dir, args.mem, run_id,
                         heavy_unit or "dry-run")
    # Mint last, so the token has the most time left at container start.
    token = mint_token(cfg, room, identity, args.ttl)
    log("token claims: " + json.dumps(claims_summary(token), sort_keys=True))
    log(f"run {run_id} session {session_id}")
    log("docker: " + shlex.join(cmd))
    if args.dry_run:
        log("dry run: container not started, token discarded")
        return 0
    ensure_network(run)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST")}
    env.update(container_env(cfg, token, room, identity, tester, session_id))
    return run(cmd, env=env).returncode


def new_alias() -> str:
    return f"vision-{secrets.randbelow(9000) + 1000}"


def tell_alias(alias: str, room: str) -> None:
    log(f"tester: join meeting {room.removeprefix(OPEN_CALL_ROOM_PREFIX)} "
        f"with display name {alias!r}, from one client only")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--env-file", type=Path,
                   help=f"backend env file (default {DEFAULT_ENV_FILE})")
    sub = p.add_subparsers(dest="command", required=True)

    def room_args(sp):
        g = sp.add_mutually_exclusive_group(required=True)
        g.add_argument("--room", help="open-meeting room name, call_<code>")
        g.add_argument("--call", help="meeting code from /livekit/?call=<code>")

    sp = sub.add_parser("find-tester", help="print the identity of the alias guest")
    room_args(sp)
    sp.add_argument("--alias", required=True, help="tester display name")
    sp.add_argument("--wait", type=float, default=0, help="seconds to wait")

    sp = sub.add_parser("mint", help="mint a token; print only its claims")
    room_args(sp)
    sp.add_argument("--tester", required=True, help="tester identity")
    sp.add_argument("--ttl", type=int, default=TOKEN_TTL_LIMIT_S)
    sp.add_argument("--session-id", help="default: new opaque run id")
    sp.add_argument("--env-out", help="write a 0600 docker env file here")

    sp = sub.add_parser("start", help="find, mint, docker run")
    room_args(sp)
    sp.add_argument("--alias", help="default: generate one and print it")
    sp.add_argument("--image", required=True)
    sp.add_argument("--model-dir", required=True)
    sp.add_argument("--mem", type=int, default=80, help="GiB for heavy and docker")
    sp.add_argument("--ttl", type=int, default=TOKEN_TTL_LIMIT_S)
    sp.add_argument("--wait", type=float, default=180, help="seconds to wait for tester")
    sp.add_argument("--no-heavy", action="store_true",
                    help="refuse to start if HEAVY_UNIT is not set")
    sp.add_argument("--dry-run", action="store_true",
                    help="find and mint, print docker argv, do not run")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    args.argv = argv
    try:
        cfg = load_server_config(args.env_file)
        handler = {"find-tester": cmd_find_tester, "mint": cmd_mint,
                   "start": cmd_start}[args.command]
        return handler(args, cfg)
    except RunnerError as exc:
        log(f"refused: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())

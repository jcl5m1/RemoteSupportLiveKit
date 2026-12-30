#!/usr/bin/env python3
"""Simulated caller for live tests of eval examples (work item #2417).

The tool joins a call as the caller. It sends example pictures as the camera
video. It records the answers. See scripts/sim-call/README.md.

Modes:
  gemma  The phone-app caller flow (session, consent, LiveKit room) against the
         LOCAL stack (stack.sh). The backend dispatches our standard agent. The
         agent uses local STT/TTS and the LLM endpoint of the stack. The tool
         plays the voice clip as the microphone and records the agent voice
         (wav) and the agent text (backend transcript).
  prod   The same flow against the production backend. Production uses
         LiveKit Cloud Inference. Guarded: needs --allow-cloud-inference.
  chat   An open meeting as the paired "tester" (display name = alias). Camera
         only, no microphone. Typed chat on topic "chat". Records the chat
         replies that agent participants send to the tester. No chat log is
         sent to the backend.
  external  An open meeting on the LOCAL stack (no agent dispatch). Needs
         the GPU hold ('hold'). The tool writes run.env (room token for an
         external agent, #2430) and waits for that agent. --agent-io chat
         (default): the chat flow; the token cannot publish media. --agent-io
         voice: the voice clip; the token may publish the microphone. One
         example per run.

Commands:
  sim_call.py run --mode gemma --manifest FILE [--out DIR]
  sim_call.py run --mode chat --example DIR --alias vision-4711 --call demo-42
  sim_call.py run --mode external --example DIR [--run-env-dir DIR] [--no-gpu-hold]
  sim_call.py compare RUN_DIR [RUN_DIR ...] [--out DIR]
  sim_call.py make-fixtures --out DIR [--speech-url URL]
  sim_call.py share RUN_DIR --user USER      USER gets read access (ACL, #2421)
  sim_call.py unshare RUN_DIR --user USER
  sim_call.py check-local                    refuse if the stack is not local-only (#2628)
  sim_call.py delete RUN_DIR --yes           delete all data of one local run (#2628)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import local_run

log = logging.getLogger("sim-call")

MODES = ("gemma", "prod", "chat", "external")
LOCAL_BASE_URL = "http://127.0.0.1:8110"
PROD_BASE_URL = "https://remotesupport.lgitech.net/livekit"
PICTURE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
AUDIO_EXT = {".wav", ".mp3", ".ogg", ".opus", ".m4a", ".flac", ".webm"}
CHAT_TOPIC = "chat"
SR = 48000  # microphone and recording sample rate
FRAME_MS = 10
MAX_SIDE = 1280  # camera frames: longer side in pixels
DEFAULT_OUT = Path.home() / "rs-sim" / "results"


class SimError(Exception):
    pass


def stack_dir() -> Path:
    return Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim" / "stack"))


# ---------------------------------------------------------------- examples


@dataclass
class Example:
    id: str
    pictures: list[Path]
    audio: Path | None = None
    text: str | None = None  # reference text (agent modes); not sent
    chat: list[str] = field(default_factory=list)  # typed messages (chat mode)
    picture_seconds: list[float] = field(default_factory=list)


def _safe_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-.")
    if not cleaned:
        raise SimError(f"bad example id {value!r}")
    return cleaned[:80]


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def example_from_record(rec: dict, base: Path, index: int) -> Example:
    if not isinstance(rec, dict):
        raise SimError(f"manifest entry {index} is not an object")
    pictures = [base / p for p in _as_list(rec.get("pictures")) + _as_list(rec.get("picture"))]
    audio = rec.get("audio") or rec.get("voice")
    chat = [str(t) for t in _as_list(rec.get("chat"))]
    ex = Example(
        id=_safe_id(str(rec.get("id") or f"example-{index:03d}")),
        pictures=pictures,
        audio=base / audio if audio else None,
        text=rec.get("text"),
        chat=chat,
        picture_seconds=[float(s) for s in _as_list(rec.get("picture_seconds"))],
    )
    return ex


def load_manifest(path: Path) -> list[Example]:
    """JSON (a list, or {"examples": [...]}) or JSONL (one object per line).
    Paths are relative to the manifest folder."""
    raw = path.read_text(encoding="utf-8")
    base = path.parent
    stripped = raw.lstrip()
    if stripped.startswith("[") or (stripped.startswith("{") and path.suffix == ".json"):
        data = json.loads(raw)
        records = data["examples"] if isinstance(data, dict) else data
    else:
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    examples = [example_from_record(r, base, i) for i, r in enumerate(records)]
    ids = [e.id for e in examples]
    if len(set(ids)) != len(ids):
        raise SimError("example ids in the manifest are not unique")
    return examples


def load_example_dir(folder: Path) -> Example:
    """A folder with picture file(s), at most one voice clip and an optional
    example.json ({"id", "text", "chat", "picture_seconds"})."""
    meta: dict = {}
    if (folder / "example.json").is_file():
        meta = json.loads((folder / "example.json").read_text(encoding="utf-8"))
    files = sorted(p for p in folder.iterdir() if p.is_file())
    pictures = [p for p in files if p.suffix.lower() in PICTURE_EXT]
    clips = [p for p in files if p.suffix.lower() in AUDIO_EXT]
    if len(clips) > 1:
        raise SimError(f"{folder}: more than one voice clip")
    return Example(
        id=_safe_id(str(meta.get("id") or folder.name)),
        pictures=pictures,
        audio=clips[0] if clips else None,
        text=meta.get("text"),
        chat=[str(t) for t in _as_list(meta.get("chat"))],
        picture_seconds=[float(s) for s in _as_list(meta.get("picture_seconds"))],
    )


def validate(ex: Example, mode: str) -> None:
    if not ex.pictures:
        raise SimError(f"{ex.id}: no picture")
    for p in ex.pictures:
        if not p.is_file():
            raise SimError(f"{ex.id}: picture not found: {p}")
    if mode == "chat":
        if not ex.chat:
            raise SimError(f"{ex.id}: mode chat needs 'chat' messages")
    else:
        if ex.audio is None or not ex.audio.is_file():
            raise SimError(f"{ex.id}: mode {mode} needs a voice clip ('audio')")


def picture_schedule(ex: Example, total_s: float) -> list[tuple[float, int]]:
    """(start second, picture index) for agent modes. Without picture_seconds
    the pictures share ``total_s`` equally; the last picture stays on."""
    n = len(ex.pictures)
    if n == 1:
        return [(0.0, 0)]
    if ex.picture_seconds:
        durations = (ex.picture_seconds + [ex.picture_seconds[-1]] * n)[:n]
    else:
        durations = [max(total_s, 1.0) / n] * n
    out, t = [], 0.0
    for i, d in enumerate(durations):
        out.append((round(t, 3), i))
        t += d
    return out


def chat_steps(ex: Example) -> list[tuple[int, str]]:
    """(picture index, message) for chat mode: message i is asked while
    picture i is shown (the last picture stays for extra messages)."""
    last = len(ex.pictures) - 1
    return [(min(i, last), text) for i, text in enumerate(ex.chat)]


# ---------------------------------------------------------------- guards


def is_loopback_url(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


def check_mode_guard(mode: str, base_url: str, n_examples: int, *, allow_cloud: bool,
                     max_examples: int) -> str:
    """Raise SimError when the run is not allowed. Returns a notice to print."""
    if mode in ("gemma", "chat", "external"):
        if not is_loopback_url(base_url):
            raise SimError(
                f"mode {mode} runs only against the local stack (127.0.0.1); got {base_url}. "
                "The data must stay on this machine."
            )
        if mode == "external" and n_examples != 1:
            raise SimError(f"mode external runs exactly 1 example per run; got {n_examples}. "
                           "Use --only ID or one --example.")
        return f"mode {mode}: {n_examples} example(s) against the local stack {base_url}"
    if mode == "prod":
        notice = (
            f"mode prod: {n_examples} example(s) (pictures and voice clips) go to the production "
            f"service {base_url} and its standard agent. LiveKit Cloud Inference processes them "
            "and spends LiveKit Cloud quota. Production also stores the session, the transcript "
            "and the call recording."
        )
        if not allow_cloud:
            raise SimError(notice + "\nRefused: give --allow-cloud-inference (needs Johnny's OK).")
        if n_examples > max_examples:
            raise SimError(
                notice + f"\nRefused: more than --max-examples {max_examples}. Raise it explicitly."
            )
        return notice
    raise SimError(f"unknown mode {mode}")


# ---------------------------------------------------------------- external agent (#2430)
# The external agent (the Gemma job of the model team, another OS user) joins
# our local open-meeting room with a token that we mint. We give it the token
# in run.env: mode 600 plus an ACL read entry for that user only. The token
# rules follow scripts/vision-runner/run.py (mint_token): one room, ttl at most
# 15 min, no kind claim, no room admin, no metadata update. The difference: an
# answering agent must publish audio, so it may publish the microphone source.

EXTERNAL_TOKEN_TTL_LIMIT_S = 15 * 60  # TOKEN_TTL_LIMIT_S of scripts/vision-runner/run.py
EXTERNAL_IDENTITY_PREFIX = "agent-ext-"  # "agent..." identities count as agents (_is_agent)
EXTERNAL_DISPLAY_NAME = "External agent"
EXTERNAL_PUBLISH_SOURCES = ("microphone",)  # --agent-io voice only
AGENT_IO = ("chat", "voice")
EXTERNAL_MIN_SETTLE_S = 3.0
EXTERNAL_DEFAULT_AGENT_WAIT_S = 600.0
DEFAULT_RUN_ENV_DIR = Path.home() / "rs-sim" / "arnab-run"
DEFAULT_RUN_ENV_USER = "arnab"
RUN_ENV_NAME = "run.env"
RUN_ENV_KEYS = ("LIVEKIT_URL", "LIVEKIT_TOKEN", "RS_ROOM", "RS_PARTICIPANT_IDENTITY",
                "RS_TESTER_IDENTITY", "RS_SESSION_ID")
LOCAL_WS_RE = re.compile(r"^ws://127\.0\.0\.1:\d{1,5}$")
GPU_LEASE = "gpu-gx10-645d"
GPU_LEASE_WHY = "Remote Support external agent run"
GPU_LEASE_TTL_S = 3 * 3600
HOLD_UNIT = "rs-sim-gpu-hold"
HOLD_DIR = Path.home() / "rs-sim" / "gpu-hold"


def new_external_identity() -> str:
    return f"{EXTERNAL_IDENTITY_PREFIX}{secrets.token_hex(4)}"


def mint_external_token(api_key: str, api_secret: str, room: str, identity: str,
                        ttl_s: int = EXTERNAL_TOKEN_TTL_LIMIT_S, agent_io: str = "chat") -> str:
    """Join one room. No room admin, no metadata update, no kind claim.
    agent_io chat: subscribe and publish data only, no publish (exactly the
    grants of the vision runner). agent_io voice: also publish the microphone
    source (no camera or screen share)."""
    from datetime import timedelta

    from livekit import api

    if not 0 < ttl_s <= EXTERNAL_TOKEN_TTL_LIMIT_S:
        raise SimError(f"token ttl must be 1-{EXTERNAL_TOKEN_TTL_LIMIT_S} s")
    if not identity.startswith(EXTERNAL_IDENTITY_PREFIX):
        raise SimError(f"identity must be {EXTERNAL_IDENTITY_PREFIX}<random>")
    if not room.startswith("call_"):
        raise SimError("only open-meeting rooms (call_<code>)")
    if agent_io == "chat":
        grants = api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=False,
            can_subscribe=True,
            can_publish_data=True,
        )
    elif agent_io == "voice":
        grants = api.VideoGrants(
            room_join=True,
            room=room,
            can_subscribe=True,
            can_publish=True,
            can_publish_sources=list(EXTERNAL_PUBLISH_SOURCES),
            can_publish_data=True,
            can_update_own_metadata=False,
        )
    else:
        raise SimError(f"agent_io must be one of {', '.join(AGENT_IO)}")
    return (
        api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(EXTERNAL_DISPLAY_NAME)
        .with_grants(grants)
        .with_ttl(timedelta(seconds=ttl_s))
        .to_jwt()
    )


def token_claims(token: str) -> dict:
    """The JWT payload without a signature check (for checks and reports only)."""
    import base64

    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def claims_summary(token: str) -> dict:
    """Claims that are safe to print (the shape of the vision runner). No signature."""
    c = token_claims(token)
    video = c.get("video", {})
    return {
        "sub": c.get("sub"), "name": c.get("name"), "room": video.get("room"),
        "ttl_s": c["exp"] - c.get("nbf", c["exp"]), "kind": c.get("kind"),
        "grants": {k: v for k, v in video.items() if v is True},
        "publish_sources": video.get("canPublishSources"),
    }


def read_stack_secrets(stack: Path | None = None) -> tuple[str, str]:
    """LIVEKIT_API_KEY and LIVEKIT_API_SECRET of the local stack."""
    stack = stack or Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim" / "stack"))
    values = {}
    try:
        for line in (stack / "secrets.env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip()
    except OSError as exc:
        raise SimError(f"cannot read the stack secrets ({stack / 'secrets.env'}): "
                       f"{exc.strerror}") from None
    if not values.get("LIVEKIT_API_KEY") or not values.get("LIVEKIT_API_SECRET"):
        raise SimError(f"no LiveKit key in {stack / 'secrets.env'}")
    return values["LIVEKIT_API_KEY"], values["LIVEKIT_API_SECRET"]


def run_env_text(env: dict[str, str]) -> str:
    if tuple(env) != RUN_ENV_KEYS:
        raise SimError(f"run.env needs exactly the keys {', '.join(RUN_ENV_KEYS)}")
    if not LOCAL_WS_RE.match(env["LIVEKIT_URL"]):
        raise SimError("LIVEKIT_URL must be the local server ws://127.0.0.1:<port>")
    for k, v in env.items():
        if not v or any(c in v for c in "\n\r\0"):
            raise SimError(f"run.env: bad value for {k}")
    return "".join(f"{k}={v}\n" for k, v in env.items())


def acl_entries(path: Path) -> dict[str, str]:
    """getfacl entries of a file: {"user::": "rw-", "user:arnab": "r--", "mask::": ...}."""
    proc = subprocess.run(["getfacl", "-p", "--omit-header", "-E", str(path)],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SimError(f"getfacl {path}: {proc.stderr.strip()}")
    out = {}
    for line in proc.stdout.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            tag, perms = line.rsplit(":", 1)
            out[tag if not tag.endswith(":") else tag + ":"] = perms
    return out


def check_run_env_acl(path: Path, user: str) -> None:
    """Owner read+write, USER read (also through the mask), nobody else."""
    acl = acl_entries(path)
    named = {k for k in acl if re.match(r"(user|group):[^:]+$", k)}
    problems = []
    if acl.get("user::", "")[:2] != "rw":
        problems.append("owner cannot read and write")
    if named != {f"user:{user}"}:
        problems.append(f"named entries {sorted(named)} (want only user:{user})")
    if not acl.get(f"user:{user}", "").startswith("r") or not acl.get("mask::", "").startswith("r"):
        problems.append(f"{user} cannot read (entry or mask)")
    if "w" in acl.get(f"user:{user}", "") + acl.get("mask::", "") or "x" in acl.get("mask::", ""):
        problems.append(f"{user} gets more than read")
    if acl.get("group::") != "---" or acl.get("other::") != "---":
        problems.append("group or other has access")
    if problems:
        raise SimError(f"bad ACL on {path}: " + "; ".join(problems))


def write_run_env(folder: Path, env: dict[str, str], user: str) -> Path:
    """Write folder/run.env atomically: a temp file in the same folder, mode 600,
    an explicit ACL u:USER:r, an ACL check, then rename. The folder ACL stays as it is."""
    text = run_env_text(env)
    if folder.is_symlink() or not folder.is_dir():
        raise SimError(f"{folder} is not a folder (make it first; see README)")
    target = folder / RUN_ENV_NAME
    tmp = folder / f".{RUN_ENV_NAME}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        # A default ACL alone gives USER no read: the mask comes from the
        # group bits of mode 600. setfacl -m sets the entry and the mask.
        _setfacl("-m", f"u:{user}:r", str(tmp))
        check_run_env_acl(tmp, user)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return target


def remove_run_env(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    print(f"external: removed {path}", flush=True)
    return True


# GPU hold (#2430): separate from the caller run. `hold` starts a heavy
# placeholder job (class gpu, no time limit) in its own transient user unit, so
# it outlives the shell, then takes the worklog lease. Only `release` ends
# both. `run --mode external` refuses to write run.env without both.


def _cmd(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def _wl(wl_as: str | None, *args: str) -> subprocess.CompletedProcess:
    return _cmd(["wl", *args, *(["--as", wl_as] if wl_as else [])])


def _hold_state_path() -> Path:
    return HOLD_DIR / "hold.json"


def _slot_marker() -> Path:
    return HOLD_DIR / "slot"


def load_hold_state() -> dict | None:
    try:
        return json.loads(_hold_state_path().read_text())
    except (OSError, ValueError):
        return None


def _save_hold_state(state: dict) -> None:
    HOLD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = _hold_state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(_hold_state_path())


def _unit_active(unit: str) -> bool:
    return _cmd(["systemctl", "--user", "is-active", "--quiet", unit]).returncode == 0


def _utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def check_gpu_mem(mem: str) -> str:
    if not re.fullmatch(r"\d+(\.\d+)?[MG]", mem):
        raise SimError(f"--gpu-mem must be like 90G or 512M; got {mem!r}")
    return mem


def hold_argv(mem: str) -> list[str]:
    """systemd-run argv: heavy placeholder in unit HOLD_UNIT. The job writes
    $HEAVY_UNIT to the marker file when heavy gives it the slot."""
    log_file = HOLD_DIR / "heavy.log"
    return [
        "systemd-run", "--user", "--unit", HOLD_UNIT, "--collect", "--quiet",
        "--expand-environment=no",
        "-p", f"StandardOutput=append:{log_file}", "-p", f"StandardError=append:{log_file}",
        "-p", "UMask=0077", f"--setenv=PATH={os.environ.get('PATH', '')}",
        f"--setenv=HOME={Path.home()}",
        "heavy", "--class", "gpu", "--mem", check_gpu_mem(mem), "--",
        "sh", "-c", 'printf %s "$HEAVY_UNIT" > "$1.tmp" && mv "$1.tmp" "$1" && exec sleep infinity',
        "sh", str(_slot_marker()),
    ]


def slot_held() -> bool:
    """The hold unit runs and heavy gave the placeholder its slot (its scope runs)."""
    try:
        scope = _slot_marker().read_text().strip()
    except OSError:
        return False
    return bool(scope) and _unit_active(HOLD_UNIT) and _unit_active(f"{scope}.scope")


def lease_holder(wl_as: str | None) -> str | None:
    """The holder of the GPU lease (wl lease-check), or None when it is free or not ours."""
    r = _wl(wl_as, "lease-check", GPU_LEASE)
    m = re.match(rf"{re.escape(GPU_LEASE)}: (\S+) until ", r.stdout.strip())
    return m.group(1) if r.returncode == 0 and m else None


def hold_status() -> dict:
    state = load_hold_state() or {}
    slot = slot_held()
    holder = lease_holder(state.get("wl_as")) if state else None
    lease = bool(holder) and holder == state.get("holder")
    until = state.get("lease_until")
    lease = lease and until is not None and until > time.time()
    return {"slot": slot, "lease": lease, "ok": slot and lease, "mem": state.get("mem"),
            "holder": state.get("holder"), "lease_until": until}


def status_line(st: dict) -> str:
    if st["ok"]:
        return (f"slot and lease held (heavy class gpu --mem {st['mem']}, lease {GPU_LEASE} "
                f"by {st['holder']}); earliest expiry {_utc(st['lease_until'])} "
                "(lease end; the slot has no expiry)")
    parts = [f"slot {'held' if st['slot'] else 'NOT held'}",
             f"lease {'held' if st['lease'] else 'NOT held'}"]
    if st["lease"] and st["lease_until"]:
        parts.append(f"lease ends {_utc(st['lease_until'])}")
    return "hold not complete: " + ", ".join(parts)


def check_hold_active() -> dict:
    st = hold_status()
    if not st["ok"]:
        raise SimError(status_line(st) + ". Run 'sim_call.py hold' first "
                       "(or --no-gpu-hold for a local test).")
    return st


def _take_lease(wl_as: str | None, wait_s: float) -> float:
    deadline = time.monotonic() + wait_s
    while True:
        r = _wl(wl_as, "lease", GPU_LEASE, "--ttl", str(GPU_LEASE_TTL_S), "--why", GPU_LEASE_WHY,
                "--prio", "user-test")
        if r.returncode == 0:
            return time.time() + GPU_LEASE_TTL_S
        text = (r.stdout + r.stderr).strip()
        if time.monotonic() > deadline:
            raise SimError(f"no worklog lease {GPU_LEASE} in {wait_s:.0f} s: {text}")
        print(f"hold: wl lease {GPU_LEASE}: {text}; tries again in 15 s", flush=True)
        time.sleep(15)


def hold_start(mem: str, wl_as: str | None, wait_s: float, lease_wait_s: float) -> None:
    check_gpu_mem(mem)
    st = hold_status()
    if st["ok"]:
        print("hold: already active. " + status_line(st))
        return
    HOLD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _unit_active(HOLD_UNIT):
        with contextlib.suppress(OSError):
            _slot_marker().unlink()
        _cmd(["systemctl", "--user", "reset-failed", HOLD_UNIT])
        r = _cmd(hold_argv(mem))
        if r.returncode != 0:
            raise SimError(f"systemd-run: {r.stderr.strip()}")
        print(f"hold: waits for a heavy slot (class gpu, --mem {mem}) in unit {HOLD_UNIT}; "
              f"heavy may wait for memory or the GPU (at most {wait_s:.0f} s). "
              f"Log: {HOLD_DIR / 'heavy.log'}", flush=True)
    else:
        print(f"hold: unit {HOLD_UNIT} runs already; waits for its slot", flush=True)
    log_file = HOLD_DIR / "heavy.log"
    seen = log_file.stat().st_size if log_file.exists() else 0
    deadline = time.monotonic() + wait_s
    try:
        while not slot_held():
            if not _unit_active(HOLD_UNIT):
                raise SimError(f"unit {HOLD_UNIT} stopped before the slot was held (see {log_file})")
            if time.monotonic() > deadline:
                raise SimError(f"no heavy slot in {wait_s:.0f} s")
            with contextlib.suppress(OSError), log_file.open() as f:
                f.seek(seen)
                for line in f.read().splitlines():
                    print(f"heavy: {line}", flush=True)
                seen = f.tell()
            time.sleep(2)
        print("hold: heavy slot held", flush=True)
        state = {"unit": HOLD_UNIT, "heavy_unit": _slot_marker().read_text().strip(), "mem": mem,
                 "wl_as": wl_as, "started_at": time.time()}
        _save_hold_state(state)
        state["lease_until"] = _take_lease(wl_as, lease_wait_s)
        state["holder"] = lease_holder(wl_as)
        _save_hold_state(state)
    except BaseException:
        print("hold: failed; stops the placeholder", flush=True)
        _cmd(["systemctl", "--user", "stop", HOLD_UNIT])
        with contextlib.suppress(OSError):
            _hold_state_path().unlink()
        raise
    print(status_line(hold_status()))


def hold_renew() -> None:
    state = load_hold_state()
    if not state or not slot_held():
        raise SimError("no active hold to renew (run 'sim_call.py hold')")
    state["lease_until"] = _take_lease(state.get("wl_as"), 0)
    state["holder"] = lease_holder(state.get("wl_as"))
    _save_hold_state(state)
    print(f"hold: lease {GPU_LEASE} renewed until {_utc(state['lease_until'])}")


def hold_release() -> None:
    state = load_hold_state() or {}
    wl_as = state.get("wl_as")
    holder = lease_holder(wl_as)
    if holder and holder == state.get("holder"):
        r = _wl(wl_as, "unlease", GPU_LEASE)
        print(f"release: wl unlease {GPU_LEASE}: {(r.stdout + r.stderr).strip()}")
    else:
        print(f"release: lease {GPU_LEASE} is not ours (holder: {holder or 'none'}); not touched")
    if _unit_active(HOLD_UNIT):
        _cmd(["systemctl", "--user", "stop", HOLD_UNIT])  # heavy stops its scope
        print(f"release: stopped unit {HOLD_UNIT} (heavy slot free)")
    else:
        print(f"release: unit {HOLD_UNIT} was not running")
    for p in (_slot_marker(), _hold_state_path()):
        with contextlib.suppress(OSError):
            p.unlink()


# ---------------------------------------------------------------- media


def load_picture(path: Path, size: tuple[int, int] | None = None):
    """RGBA bytes and (w, h). ``size`` letterboxes into a fixed canvas."""
    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    if size is None:
        scale = min(1.0, MAX_SIDE / max(img.size))
        w = max(2, int(img.width * scale) // 2 * 2)
        h = max(2, int(img.height * scale) // 2 * 2)
        img = img.resize((w, h), Image.Resampling.LANCZOS)
    else:
        w, h = size
        fitted = ImageOps.contain(img, (w, h), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (w, h))
        canvas.paste(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
        img = canvas
    return img.convert("RGBA").tobytes(), (w, h)


def decode_audio(path: Path) -> bytes:
    """Mono 16-bit PCM at 48 kHz, through ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise SimError("ffmpeg is needed to read the voice clip")
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1",
         "-ar", str(SR), "-"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise SimError(f"cannot decode {path.name}: {proc.stderr.decode(errors='replace')[-300:]}")
    return proc.stdout


def rms_int16(data: bytes) -> float:
    import numpy as np

    a = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


def write_wav(path: Path, pcm: bytes, sr: int = SR) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decode_session_message(data: bytes) -> dict:
    """An ``lk.agent.session`` message (livekit-agents protobuf) as a dict."""
    try:
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.message import DecodeError
        from livekit.protocol.agent_pb import agent_session as agent_pb
    except ImportError:
        return {"undecoded_bytes": len(data), "decode_error": "ImportError"}
    msg = agent_pb.AgentSessionMessage()
    try:
        msg.ParseFromString(data)
    except DecodeError:
        return {"undecoded_bytes": len(data), "decode_error": "DecodeError"}
    return {"message": MessageToDict(msg)}


def summarize_session_events(events: list[dict], after: float) -> dict:
    """Agent answers and turn times after ``after`` (seconds since start)."""
    answers, user_text = [], []
    user_final_t = speaking_t = None
    for ev in events:
        e = ev.get("message", {}).get("event", {})
        t = ev["t"]
        if t < after:
            continue
        item = e.get("conversationItemAdded", {}).get("item", {}).get("message")
        if item:
            text = " ".join(c.get("text", "") for c in item.get("content", []) if "text" in c)
            if item.get("role") == "ASSISTANT" and text:
                answers.append({"t": t, "text": text})
            elif item.get("role") == "USER" and text:
                user_text.append(text)
        if e.get("userInputTranscribed", {}).get("isFinal") and user_final_t is None:
            user_final_t = t
        if e.get("agentStateChanged", {}).get("newState") == "AS_SPEAKING" and speaking_t is None:
            speaking_t = t
    return {"answers": answers, "user_text": " ".join(user_text).strip(),
            "user_final_t": user_final_t, "speaking_t": speaking_t}


# ---------------------------------------------------------------- http


def transcript_service_key(base_url: str) -> str | None:
    """Transcripts need a support sign-in or the service key (#2628). The local
    stack has its key in backend.env; for another backend, set SIM_SERVICE_KEY."""
    if key := os.environ.get("SIM_SERVICE_KEY"):
        return key
    env = stack_dir() / "backend.env"
    if base_url != LOCAL_BASE_URL or not env.is_file():
        return None
    return local_run.parse_env(env.read_text()).get("SERVICE_API_KEY")


class Backend:
    def __init__(self, base_url: str) -> None:
        import httpx

        self.base = base_url.rstrip("/")
        self.http = httpx.AsyncClient(timeout=20.0)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def call(self, method: str, path: str, *, token: str | None = None,
                   service_key: str | None = None, body: dict | None = None,
                   rate_wait_s: float = 75.0) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if service_key:
            headers["X-Service-Key"] = service_key
        deadline = time.monotonic() + rate_wait_s
        while True:
            r = await self.http.request(method, self.base + path, json=body, headers=headers)
            if r.status_code == 429 and time.monotonic() < deadline:
                # Backend rate limits are per minute (5 new sessions/min/IP).
                log.info("rate limited on %s; waiting", path)
                await asyncio.sleep(5)
                continue
            if r.status_code >= 400:
                raise SimError(f"{method} {path}: HTTP {r.status_code} {r.text[:300]}")
            return r.json() if r.content else {}


# ---------------------------------------------------------------- call client


class Recorder:
    """Agent audio into one timeline (silence while the agent is quiet)."""

    def __init__(self, t0: float) -> None:
        self.t0 = t0
        self.chunks: list[tuple[float, bytes]] = []
        self.first_voice_t: float | None = None
        self.last_voice_t: float | None = None
        self.voice_onsets: list[float] = []
        self._tasks: list[asyncio.Task] = []
        self._in_voice = False

    def watch(self, track) -> None:
        self._tasks.append(asyncio.create_task(self._read(track)))

    async def _read(self, track) -> None:
        from livekit import rtc

        stream = rtc.AudioStream(track, sample_rate=SR, num_channels=1)
        try:
            async for ev in stream:
                now = time.monotonic() - self.t0
                data = bytes(ev.frame.data)
                self.chunks.append((now, data))
                if rms_int16(data) > 300:  # about -40 dBFS
                    if self.first_voice_t is None:
                        self.first_voice_t = now
                    if not self._in_voice:
                        self.voice_onsets.append(now)
                    self._in_voice = True
                    self.last_voice_t = now
                elif self.last_voice_t is not None and now - self.last_voice_t > 0.5:
                    self._in_voice = False
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    def voice_after(self, t: float) -> float | None:
        return next((o for o in self.voice_onsets if o >= t), None)

    def pcm(self) -> bytes:
        """Frames placed at their arrival time, gaps filled with silence."""
        if not self.chunks:
            return b""
        out = bytearray()
        for t, data in self.chunks:
            want = int((t - len(data) / 2 / SR) * SR) * 2
            if want > len(out):
                out.extend(b"\0" * (want - len(out)))
            out.extend(data)
        return bytes(out)

    async def aclose(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


class Camera:
    """A still picture as a camera track, at a few frames per second."""

    def __init__(self, pictures: list[Path], fps: float) -> None:
        self.fps = fps
        first, self.size = load_picture(pictures[0])
        self.frames = [first] + [load_picture(p, self.size)[0] for p in pictures[1:]]
        self.index = 0
        self.switches: list[tuple[float, int]] = []
        self._task: asyncio.Task | None = None

    async def publish(self, room) -> None:
        from livekit import rtc

        w, h = self.size
        self.source = rtc.VideoSource(w, h)
        track = rtc.LocalVideoTrack.create_video_track("camera", self.source)
        # One layer at a high bitrate, so the receiver gets the full picture size.
        await room.local_participant.publish_track(
            track,
            rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA, simulcast=False,
                video_encoding=rtc.VideoEncoding(max_framerate=self.fps, max_bitrate=4_000_000),
            ),
        )
        self._task = asyncio.create_task(self._loop())

    def show(self, index: int, t: float) -> None:
        self.index = index
        self.switches.append((round(t, 3), index))

    async def _loop(self) -> None:
        from livekit import rtc

        w, h = self.size
        period = 1.0 / self.fps
        while True:
            self.source.capture_frame(
                rtc.VideoFrame(w, h, rtc.VideoBufferType.RGBA, self.frames[self.index])
            )
            await asyncio.sleep(period)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class Microphone:
    """Silence, or the voice clip, in real time (the agent VAD needs the
    silence after the clip to end the turn)."""

    def __init__(self) -> None:
        self._clip: bytes | None = None
        self._done: asyncio.Event | None = None
        self._task: asyncio.Task | None = None

    async def publish(self, room) -> None:
        from livekit import rtc

        self.source = rtc.AudioSource(SR, 1)
        track = rtc.LocalAudioTrack.create_audio_track("microphone", self.source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        self._task = asyncio.create_task(self._loop())

    async def play(self, pcm: bytes) -> None:
        self._done = asyncio.Event()
        self._clip = pcm
        await self._done.wait()

    async def _loop(self) -> None:
        from livekit import rtc

        n = SR * FRAME_MS // 1000
        silence = b"\0" * (n * 2)
        start = time.monotonic()
        sent = 0
        pos = 0
        while True:
            if self._clip is not None:
                chunk = self._clip[pos:pos + n * 2]
                pos += n * 2
                if len(chunk) < n * 2:
                    chunk = chunk + silence[len(chunk):]
                    self._clip, pos = None, 0
                    if self._done:
                        self._done.set()
            else:
                chunk = silence
            await self.source.capture_frame(rtc.AudioFrame(chunk, SR, 1, n))
            sent += 1
            delay = start + sent * FRAME_MS / 1000 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


def _is_agent(participant) -> bool:
    from livekit import rtc

    kind = getattr(participant, "kind", None)
    return kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT or participant.identity.startswith(
        "agent"
    )


@dataclass
class RunOptions:
    mode: str
    base_url: str
    out: Path
    fps: float = 5.0
    greeting_wait_s: float = 20.0
    silence_s: float = 4.0
    max_answer_s: float = 60.0
    transcript_grace_s: float = 4.0
    max_call_s: float | None = None
    then_audio: Path | None = None
    alias: str | None = None
    call: str | None = None
    agent_wait_s: float = 60.0
    reply_timeout_s: float = 75.0
    settle_s: float = 1.5
    hold_s: float = 6.0
    write: bool = True
    # mode external (#2430)
    run_env_dir: Path = DEFAULT_RUN_ENV_DIR
    run_env_user: str = DEFAULT_RUN_ENV_USER
    token_ttl_s: int = EXTERNAL_TOKEN_TTL_LIMIT_S
    gpu_hold: bool = True
    agent_io: str = "chat"


PROD_MAX_CALL_S = 60.0
THEN_MIN_S = 8.0  # time for an answer to the second clip


def max_call_s(mode: str, wanted: float | None) -> float | None:
    if mode != "prod":
        return wanted
    return min(wanted or PROD_MAX_CALL_S, PROD_MAX_CALL_S)


def _data_text(d: dict) -> str:
    """The text of a chat data message ({"text": ...}) or of a text stream."""
    if d["topic"] == CHAT_TOPIC:
        with contextlib.suppress(ValueError, AttributeError):
            text = json.loads(d["text"]).get("text")
            if isinstance(text, str):
                return text
    return d["text"]


async def join_open_call(backend: Backend, call: str, alias: str) -> dict:
    """Join an open meeting. The simulated caller publishes synthetic media, so
    it answers the recording question (#2619) itself; a real client asks."""
    info = await backend.call("GET", f"/v1/calls/{call}")
    body: dict = {"display_name": alias}
    if info.get("consent_text_version"):
        body["consent"] = {"accepted": True, "consent_text_version": info["consent_text_version"]}
    return await backend.call("POST", f"/v1/calls/{call}/join", body=body)


async def join_session(room, backend: Backend, result: dict, now, creds: dict) -> None:
    """Modes gemma and prod: session and consent as the phone app. The backend
    creates the room and dispatches the standard agent."""
    created = await backend.call("POST", "/v1/sessions", body={
        "device_id": f"sim-call-{uuid.uuid4().hex[:12]}", "display_name": "Simulated caller",
        "locale": "en-US"})
    session_id, token = created["session_id"], created["caller_session_token"]
    result["session_id"] = session_id
    creds.update(session_id=session_id, token=token)  # for the transcript and the end call
    consent = await backend.call(
        "POST", f"/v1/sessions/{session_id}/consent", token=token,
        body={"accepted": True, "consent_text_version": created["consent_text_version"]})
    lk = consent.get("livekit") or {}
    if not lk:
        raise SimError("consent gave no LiveKit credentials")
    result["recording_enabled"] = consent.get("recording_enabled")
    await room.connect(lk["ws_url"], lk["token"])
    result["t_connected"] = now()


async def end_session(backend: Backend, creds: dict) -> bool:
    """End the call for everyone (the backend deletes the room)."""
    for _ in range(4):
        try:
            await backend.call("POST", f"/v1/sessions/{creds['session_id']}/end",
                               token=creds["token"], rate_wait_s=0)
            return True
        except Exception as exc:  # noqa: BLE001 -- try again
            log.warning("end call: %s", exc)
            await asyncio.sleep(1)
    log.error("the call %s did NOT end; end it by hand", creds["session_id"])
    return False


async def join_external(room, backend: Backend, opt: RunOptions, result: dict, now) -> None:
    """Mode external: an open meeting as the tester. Open meetings have no agent
    dispatch, so no local support agent joins."""
    alias = opt.alias or f"sim-{secrets.token_hex(3)}"
    call = opt.call or f"sim-ext-{secrets.token_hex(4)}"
    joined = await join_open_call(backend, call, alias)
    lk = joined["livekit"]
    if not LOCAL_WS_RE.match(lk["ws_url"]):
        raise SimError(f"the backend gave {lk['ws_url']}; mode external needs ws://127.0.0.1:<port>")
    result.update(call=call, alias=alias, identity=lk["identity"], room=lk["room_name"],
                  livekit_url=lk["ws_url"])
    await room.connect(lk["ws_url"], lk["token"])
    result["t_connected"] = now()


async def external_handover(room, opt: RunOptions, result: dict, now) -> Path:
    """Write run.env for the external agent (the room exists and we are in it),
    then wait until that agent joins. Returns the run.env path (the caller
    deletes it in its finally block)."""
    if opt.gpu_hold:
        check_hold_active()  # again: the hold can end while we join
    identity = new_external_identity()
    session_id = f"run-{uuid.uuid4().hex}"  # open meetings have no backend session
    key, secret = read_stack_secrets()
    token = mint_external_token(key, secret, result["room"], identity, opt.token_ttl_s,
                                opt.agent_io)
    env = {"LIVEKIT_URL": result["livekit_url"], "LIVEKIT_TOKEN": token, "RS_ROOM": result["room"],
           "RS_PARTICIPANT_IDENTITY": identity, "RS_TESTER_IDENTITY": result["identity"],
           "RS_SESSION_ID": session_id}
    path = write_run_env(opt.run_env_dir, env, opt.run_env_user)
    claims = claims_summary(token)  # no signature: safe to print
    del token, env
    result.update(external_identity=identity, run_session_id=session_id, run_env=str(path),
                  t_run_env=now())
    print(f"external: wrote {path} (read: {opt.run_env_user}); waits for {identity} in "
          f"{result['room']} (at most {opt.agent_wait_s:.0f} s)", flush=True)
    print("external: token claims " + json.dumps(claims), flush=True)
    result["token_claims"] = claims
    try:
        deadline = time.monotonic() + opt.agent_wait_s
        while identity not in {p.identity for p in room.remote_participants.values()}:
            if time.monotonic() > deadline:
                raise SimError(f"the external agent {identity} did not join in "
                               f"{opt.agent_wait_s:.0f} s")
            await asyncio.sleep(0.5)
    except BaseException:
        remove_run_env(path)
        raise
    result["t_agent_seen"] = now()
    result["agent_joined"] = True
    print(f"external: {identity} joined", flush=True)
    return path


async def run_agent_example(ex: Example, opt: RunOptions) -> dict:
    """Modes gemma and prod: the phone-app caller flow with a voice clip.
    Mode external: an open meeting (no agent dispatch), run.env for the
    external agent, the same clip and recording."""
    from livekit import rtc

    result: dict[str, Any] = {"id": ex.id, "mode": opt.mode, "base_url": opt.base_url}
    clip = decode_audio(ex.audio)  # type: ignore[arg-type]
    clip_s = len(clip) / 2 / SR
    result["clip_seconds"] = round(clip_s, 3)
    backend = Backend(opt.base_url)
    room = rtc.Room()
    camera = Camera(ex.pictures, opt.fps)
    mic = Microphone()
    then_clip = decode_audio(opt.then_audio) if opt.then_audio else b""
    t0 = time.monotonic()
    result["t0_utc"] = dt.datetime.now(dt.UTC).isoformat()  # zero of all times here
    rec = Recorder(t0)
    texts: dict[str, dict] = {}
    creds: dict[str, str] = {}  # caller session id and token (never in the results)
    run_env: Path | None = None

    def now() -> float:
        return round(time.monotonic() - t0, 3)

    @room.on("track_subscribed")
    def _on_track(track, _pub, participant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and _is_agent(participant):
            result.setdefault("agent_identity", participant.identity)
            rec.watch(track)

    other_data: list[dict] = []

    @room.on("data_received")
    def _on_data(packet) -> None:
        who = packet.participant.identity if packet.participant else None
        other_data.append({"t": now(), "topic": packet.topic, "from": who,
                           "text": packet.data.decode("utf-8", "replace")[:2000]})

    def _on_text_stream(reader, identity) -> None:
        async def read() -> None:
            text = await reader.read_all()
            other_data.append({"t": now(), "topic": "lk.transcription", "from": identity,
                               "text": text})
        asyncio.create_task(read())

    room.register_text_stream_handler("lk.transcription", _on_text_stream)
    session_events: list[dict] = []
    usage: dict = {}

    def _on_session_bytes(reader, identity) -> None:
        # Agent session events of livekit-agents (state changes, metrics).
        async def read() -> None:
            data = b"".join([c async for c in reader])
            ev = {"t": now(), "from": identity, **decode_session_message(data)}
            if "sessionUsageUpdated" in ev.get("message", {}).get("event", {}):
                usage["last"] = ev  # sent every second; keep only the newest
            else:
                session_events.append(ev)
        asyncio.create_task(read())

    room.register_byte_stream_handler("lk.agent.session", _on_session_bytes)

    service_key = transcript_service_key(opt.base_url)

    async def poll_transcript(stop: asyncio.Event) -> None:
        if service_key is None:
            log.warning("no transcript: set SIM_SERVICE_KEY to read it from %s", opt.base_url)
            return
        while not stop.is_set():
            with contextlib.suppress(Exception):
                page = await backend.call(
                    "GET", f"/v1/sessions/{creds['session_id']}/transcript?limit=1000",
                    service_key=service_key)
                for u in page.get("utterances", []):
                    key = u.get("client_utterance_id") or f"{u.get('seq')}"
                    if key not in texts:
                        texts[key] = {"seen_t": now(), "role": u.get("role"),
                                      "source": u.get("source"), "text": u.get("text"),
                                      "start_ms": u.get("start_ms")}
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 1.0)

    async def answered(since: float) -> bool:
        end_by = now() + opt.max_answer_s
        while now() < end_by:
            last = rec.last_voice_t
            if last is not None and last > since and now() - last > opt.silence_s:
                return True
            await asyncio.sleep(0.2)
        return False

    stop = asyncio.Event()
    poller: asyncio.Task | None = None
    limit: asyncio.Timeout | None = None
    t_call = now()
    try:
        # The limit is for the whole call. The finally block ends the call.
        async with asyncio.timeout(opt.max_call_s) as limit:
            if opt.mode == "external":
                result["agent_io"] = "voice"
                await join_external(room, backend, opt, result, now)
                await camera.publish(room)
                camera.show(0, now())
                await mic.publish(room)
                run_env = await external_handover(room, opt, result, now)
                await asyncio.sleep(opt.settle_s)  # the agent subscribes to our tracks
            else:
                await join_session(room, backend, result, now, creds)
                await camera.publish(room)
                camera.show(0, now())
                await mic.publish(room)
                poller = asyncio.create_task(poll_transcript(stop))

            # The agent greets first in SOLO mode. Wait until the greeting ends, so
            # the clip does not interrupt it.
            deadline = time.monotonic() + opt.greeting_wait_s
            while time.monotonic() < deadline:
                if rec.last_voice_t is not None and now() - rec.last_voice_t > 1.5:
                    break
                await asyncio.sleep(0.2)
            result["t_greeting_end"] = rec.last_voice_t
            result["agent_joined"] = result.get("agent_joined") or "agent_identity" in result

            schedule = picture_schedule(ex, clip_s)
            clip_start = now()
            result["t_clip_start"] = clip_start

            async def switch_pictures() -> None:
                for start, idx in schedule[1:]:
                    await asyncio.sleep(max(0.0, clip_start + start - now()))
                    camera.show(idx, now())

            switcher = asyncio.create_task(switch_pictures())
            await mic.play(clip)
            clip_end = now()
            result["t_clip_end"] = clip_end

            # Listen until the agent answered and has been quiet for silence_s, or
            # max_answer_s passed.
            result["timed_out"] = not await answered(clip_end)
            if then_clip:
                # Skip it when the call has no time left for it and an answer.
                need = len(then_clip) / 2 / SR + THEN_MIN_S
                if opt.max_call_s is None or t_call + opt.max_call_s - now() > need:
                    result["t_then_start"] = now()
                    await mic.play(then_clip)
                    result["t_then_end"] = now()
                    result["then_answered"] = await answered(result["t_then_end"])
                else:
                    result["then_skipped"] = "no time left"
            await asyncio.sleep(opt.transcript_grace_s)  # transcript batches every 2 s
            switcher.cancel()
    except SimError as exc:
        result["error"] = str(exc)
    except TimeoutError as exc:
        if limit is not None and limit.expired():
            result["call_limit_reached"] = True
        else:
            result["error"] = f"TimeoutError: {exc}"
    except Exception as exc:
        log.exception("example %s failed", ex.id)
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        # Our caller leaving ends the run: the external agent gets no new token.
        result["run_env_removed"] = remove_run_env(run_env) if run_env else None
        stop.set()
        if creds:  # first: a call that stays open costs LiveKit minutes
            result["call_ended"] = await end_session(backend, creds)
            result["t_end"] = now()
        if poller:
            with contextlib.suppress(Exception):
                await poller
        await camera.aclose()
        await mic.aclose()
        await rec.aclose()
        with contextlib.suppress(Exception):
            await room.disconnect()
        await backend.aclose()

    clip_end = result.get("t_clip_end")
    utterances = sorted(texts.values(), key=lambda u: (u["start_ms"] or 0))
    after = clip_end if clip_end is not None else float("inf")
    summary = summarize_session_events(session_events, after)
    # Agent text: the agent session events (live, exact times) first, else the
    # backend transcript (batched every 2 s by the agent).
    agent_after = [u for u in utterances if u["role"] == "agent" and u["seen_t"] >= after]
    if opt.mode == "external" and not agent_after:
        # No backend transcript in an open meeting: use the text streams
        # (lk.transcription) and the chat data of the agent participants.
        ext = result.get("external_identity")
        agent_after = [{"seen_t": d["t"], "role": "agent", "text": _data_text(d)}
                       for d in other_data if d["t"] >= after and d["from"] == ext
                       and d["topic"] in ("lk.transcription", CHAT_TOPIC)]
    answer_audio_t = rec.voice_after(clip_end) if clip_end is not None else None

    def rel(t: float | None) -> float | None:
        return round(t - clip_end, 3) if t is not None and clip_end is not None else None

    result["timings"] = {
        "connect_s": result.get("t_connected"),
        "greeting_end_s": result.get("t_greeting_end"),
        "clip_start_s": result.get("t_clip_start"),
        "clip_end_s": clip_end,
        "first_agent_audio_s": rec.first_voice_t,
        "caller_turn_final_after_clip_end_s": rel(summary["user_final_t"]),
        "agent_speaking_after_clip_end_s": rel(summary["speaking_t"]),
        "answer_audio_after_clip_end_s": rel(answer_audio_t),
        "answer_text_after_clip_end_s": rel(
            summary["answers"][0]["t"] if summary["answers"]
            else agent_after[0]["seen_t"] if agent_after else None),
    }
    if summary["answers"]:
        result["answer_text"] = " ".join(a["text"] for a in summary["answers"]).strip()
        result["answer_text_source"] = "agent_session_events"
    else:
        result["answer_text"] = " ".join(u["text"] for u in agent_after if u["text"]).strip()
        result["answer_text_source"] = ("agent_text_streams" if opt.mode == "external"
                                        else "backend_transcript")
    result["caller_stt"] = summary["user_text"] or " ".join(
        u["text"] for u in utterances if u["role"] == "caller" and u["text"]).strip()
    if usage.get("last"):
        result["model_usage"] = usage["last"]["message"]["event"]["sessionUsageUpdated"]
    ok_text = bool(summary["answers"] or agent_after)
    result["picture_switches"] = camera.switches
    if opt.mode == "external":
        ok_text = True  # an external agent may send no text; its voice answer counts
    result["ok"] = bool("error" not in result and answer_audio_t is not None and ok_text)
    result["files"] = {}
    if opt.write:
        folder = opt.out / ex.id
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        pcm = rec.pcm()
        if pcm:
            write_wav(folder / "agent_audio.wav", pcm)
            result["files"]["agent_audio"] = "agent_audio.wav"
            result["agent_audio_seconds"] = round(len(pcm) / 2 / SR, 3)
        (folder / "agent_text.json").write_text(json.dumps(
            {"answers": summary["answers"], "utterances": utterances,
             "data_messages": other_data,
             "agent_session_events": session_events}, indent=2, ensure_ascii=False))
        result["files"]["agent_text"] = "agent_text.json"
    return result


async def run_chat_example(ex: Example, opt: RunOptions) -> dict:
    """Mode chat: open meeting as the paired tester, typed chat, camera only.
    Mode external with --agent-io chat: the same flow; the agent is the
    external agent of run.env."""
    from livekit import rtc

    external = opt.mode == "external"
    alias = opt.alias or f"sim-{secrets.token_hex(3)}"
    call = opt.call or f"sim-{secrets.token_hex(4)}"
    result: dict[str, Any] = {"id": ex.id, "mode": opt.mode, "base_url": opt.base_url,
                              "call": call, "alias": alias}
    if external:
        result["agent_io"] = opt.agent_io
    run_env: Path | None = None
    backend = Backend(opt.base_url)
    room = rtc.Room()
    camera = Camera(ex.pictures, opt.fps)
    t0 = time.monotonic()
    replies: list[dict] = []
    new_reply = asyncio.Event()

    def now() -> float:
        return round(time.monotonic() - t0, 3)

    @room.on("data_received")
    def _on_data(packet) -> None:
        p = packet.participant
        if packet.topic != CHAT_TOPIC or p is None or not _is_agent(p):
            return
        if external and p.identity != result.get("external_identity"):
            return
        try:
            text = json.loads(packet.data).get("text")
        except (ValueError, AttributeError):
            text = None
        if isinstance(text, str):
            replies.append({"t": now(), "from": p.identity, "name": p.name, "text": text})
            new_reply.set()

    steps_out: list[dict] = []
    try:
        # The open-meeting join of the phone app and web client. We do NOT
        # post /v1/calls/<call>/events, so no chat log goes to the backend.
        if external:
            await join_external(room, backend, opt, result, now)
            alias = result["alias"]
        else:
            joined = await join_open_call(backend, call, alias)
            lk = joined["livekit"]
            result["identity"] = lk["identity"]
            result["room"] = lk["room_name"]
            await room.connect(lk["ws_url"], lk["token"])
            result["t_connected"] = now()
        await camera.publish(room)
        camera.show(0, now())
        agents: list[str] = []
        if external:
            run_env = await external_handover(room, opt, result, now)
            agents = [result["external_identity"]]
        else:
            print(f"chat: joined {result['room']} as {result['identity']} (alias {alias}); "
                  "waiting for an agent participant", flush=True)
        deadline = time.monotonic() + opt.agent_wait_s
        while not agents and time.monotonic() < deadline:
            agents = [p.identity for p in room.remote_participants.values() if _is_agent(p)]
            if agents:
                break
            await asyncio.sleep(0.5)
        if not agents:
            raise SimError(f"no agent participant joined in {opt.agent_wait_s:.0f} s")
        result["agents"] = agents
        result["t_agent_seen"] = now()
        for idx, message in chat_steps(ex):
            if camera.index != idx:
                camera.show(idx, now())
            await asyncio.sleep(opt.settle_s)  # the receiver needs fresh frames
            before = len(replies)
            new_reply.clear()
            sent_t = now()
            await room.local_participant.publish_data(
                json.dumps({"text": message, "name": alias, "ts": int(time.time() * 1000)}),
                reliable=True, topic=CHAT_TOPIC, destination_identities=agents)
            # Hold the picture through the capture window and wait for a reply.
            reply_by = sent_t + opt.reply_timeout_s
            while now() < reply_by and len(replies) == before:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(new_reply.wait(), 0.5)
            remaining_hold = sent_t + opt.hold_s - now()
            if remaining_hold > 0:
                await asyncio.sleep(remaining_hold)
            got = replies[before:]
            steps_out.append({
                "picture": ex.pictures[idx].name, "message": message, "t_sent": sent_t,
                "replies": got,
                "reply_after_s": round(got[0]["t"] - sent_t, 3) if got else None,
            })
    except SimError as exc:
        result["error"] = str(exc)
    except Exception as exc:
        log.exception("example %s failed", ex.id)
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if external:
            # Our caller leaving ends the run: the external agent gets no new token.
            result["run_env_removed"] = remove_run_env(run_env) if run_env else None
        await camera.aclose()
        with contextlib.suppress(Exception):
            await room.disconnect()
        await backend.aclose()

    result["steps"] = steps_out
    result["answer_text"] = " | ".join(r["text"] for s in steps_out for r in s["replies"])
    first = next((s["reply_after_s"] for s in steps_out if s["reply_after_s"] is not None), None)
    result["timings"] = {"connect_s": result.get("t_connected"),
                         "agent_seen_s": result.get("t_agent_seen"),
                         "first_reply_after_send_s": first}
    result["picture_switches"] = camera.switches
    result["ok"] = bool("error" not in result and steps_out
                        and all(s["replies"] for s in steps_out))
    result["files"] = {}
    return result


def input_info(ex: Example) -> dict:
    return {
        "pictures": [{"name": p.name, "sha256": sha256_file(p)} for p in ex.pictures],
        "audio": {"name": ex.audio.name, "sha256": sha256_file(ex.audio)} if ex.audio else None,
        "reference_text": ex.text,
        "chat": ex.chat or None,
    }


def llm_info(mode: str) -> dict:
    if mode == "prod":
        return {"llm": "production agent (LiveKit Cloud Inference)"}
    if mode == "chat":
        return {"llm": "the agent participant in the room (not ours)"}
    if mode == "external":
        return {"llm": "external agent (run.env token; not ours)"}
    stack = Path(os.environ.get("SIM_STACK", Path.home() / "rs-sim" / "stack"))
    info: dict[str, Any] = {"stt": "local whisper-large-v3-turbo", "tts": "local kokoro"}
    with contextlib.suppress(OSError):
        for line in (stack / "llm-agent.env").read_text().splitlines():
            if line.startswith("LLM_MODEL="):
                info["llm"] = line.split("=", 1)[1]
            if line.startswith("AGENT_VISION="):
                info["vision"] = line.split("=", 1)[1]
            if line.startswith("SIM_LLM_IMAGE=") and line.split("=", 1)[1]:
                info["llm_image"] = line.split("=", 1)[1]
    return info


async def run_batch_signals(examples: list[Example], opt: RunOptions) -> list[dict]:
    """run_batch; SIGTERM cancels it like Ctrl-C, so the finally blocks run
    (mode external: run.env is deleted)."""
    import signal

    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError, RuntimeError):
        loop.add_signal_handler(signal.SIGTERM, task.cancel)  # type: ignore[union-attr]
    return await run_batch(examples, opt)


async def run_batch(examples: list[Example], opt: RunOptions) -> list[dict]:
    if opt.write:
        opt.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(opt.out, 0o700)
    results = []
    for i, ex in enumerate(examples, 1):
        print(f"[{i}/{len(examples)}] {ex.id} ({opt.mode})", flush=True)
        started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        if opt.mode == "chat" or (opt.mode == "external" and opt.agent_io == "chat"):
            res = await run_chat_example(ex, opt)
        else:
            res = await run_agent_example(ex, opt)
        res = {"started_at": started, **res, "inputs": input_info(ex), "models": llm_info(opt.mode)}
        results.append(res)
        status = "ok" if res["ok"] else f"FAILED {res.get('error', 'no answer')}"
        print(f"    {status}; answer: {res.get('answer_text', '')[:160]!r}", flush=True)
        if opt.write:
            folder = opt.out / ex.id
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            (folder / "result.json").write_text(json.dumps(res, indent=2, ensure_ascii=False))
    if opt.write:
        (opt.out / "run.json").write_text(json.dumps({
            "mode": opt.mode, "base_url": opt.base_url, "examples": len(results),
            "ok": sum(r["ok"] for r in results), "ids": [r["id"] for r in results],
        }, indent=2))
    return results


# ---------------------------------------------------------------- share (#2421)
# Give one other OS user read access to one run folder with POSIX ACLs:
# u:USER:rX on the run folder (recursive), u:USER:x (traverse only) on each
# parent folder up to the home folder. Nothing else changes.

SHARES_FILE = Path.home() / "rs-sim" / "shares.json"


def check_share_user(user: str) -> None:
    import pwd

    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        raise SimError(f"no OS user {user!r}") from None
    if pw.pw_uid == 0 or pw.pw_uid == os.getuid():
        raise SimError(f"will not share with {user!r}")


def _share_paths(run_dir: Path, user: str) -> tuple[Path, list[Path]]:
    """Check the request. Return the run folder and its parents up to the home folder."""
    check_share_user(user)
    home = Path.home().resolve()
    run = run_dir.resolve()
    if run_dir.is_symlink() or not run.is_dir():
        raise SimError(f"{run_dir} is not a folder")
    if home not in run.parents:
        raise SimError(f"{run} is not in the home folder {home}")
    if not ((run / "run.json").is_file() or (run / "compare.json").is_file()):
        raise SimError(f"{run} is not a result folder (no run.json or compare.json)")
    parents = []
    p = run.parent
    while True:
        parents.append(p)
        if p == home:
            break
        p = p.parent
    return run, parents


def _setfacl(*args: str) -> None:
    proc = subprocess.run(["setfacl", *args], check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SimError(f"setfacl {' '.join(args)}: {proc.stderr.strip()}")


def _has_user_acl(path: Path, user: str) -> bool:
    proc = subprocess.run(["getfacl", "-p", "--omit-header", str(path)],
                          capture_output=True, text=True, check=True)
    return any(line.startswith(f"user:{user}:") for line in proc.stdout.splitlines())


def _drop_empty_acl(path: Path) -> None:
    """Remove a left-over mask entry when no named entry is left (ls shows no "+" again)."""
    proc = subprocess.run(["getfacl", "-p", "--omit-header", str(path)],
                          capture_output=True, text=True, check=True)
    named = [line for line in proc.stdout.splitlines()
             if re.match(r"(user|group):[^:]+:", line) or line.startswith("default:")]
    if not named:
        _setfacl("-b", str(path))


def _load_shares() -> dict:
    try:
        return json.loads(SHARES_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _save_shares(shares: dict) -> None:
    SHARES_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = SHARES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(shares, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(SHARES_FILE)


def share_run(run_dir: Path, user: str) -> None:
    run, parents = _share_paths(run_dir, user)
    shares = _load_shares()
    entry = shares.setdefault(user, {"runs": [], "parents_added": []})
    for p in parents:
        # Keep an entry that was there before; unshare removes only our entries.
        if str(p) not in entry["parents_added"] and _has_user_acl(p, user):
            continue
        _setfacl("-m", f"u:{user}:x", str(p))
        if str(p) not in entry["parents_added"]:
            entry["parents_added"].append(str(p))
    # -P: do not follow symbolic links.
    _setfacl("-R", "-P", "-m", f"u:{user}:rX", str(run))
    if str(run) not in entry["runs"]:
        entry["runs"].append(str(run))
    _save_shares(shares)
    print(f"shared {run} with {user} (read only; parents: traverse only)")


def unshare_run(run_dir: Path, user: str) -> None:
    run, _ = _share_paths(run_dir, user)
    _setfacl("-R", "-P", "-x", f"u:{user}", str(run))
    for folder, _dirs, files in os.walk(run):
        for name in [".", *files]:
            path = Path(folder) / name
            if not path.is_symlink():
                _drop_empty_acl(path)
    shares = _load_shares()
    entry = shares.get(user, {"runs": [], "parents_added": []})
    entry["runs"] = [r for r in entry["runs"] if r != str(run)]
    # Remove the traverse entries that no other shared run needs.
    needed = set()
    for r in entry["runs"]:
        needed.update(str(p) for p in Path(r).parents)
    keep = []
    for p in entry["parents_added"]:
        if p in needed:
            keep.append(p)
        elif Path(p).is_dir():
            _setfacl("-x", f"u:{user}", p)
            _drop_empty_acl(Path(p))
    entry["parents_added"] = keep
    if entry["runs"] or keep:
        shares[user] = entry
    else:
        shares.pop(user, None)
    _save_shares(shares)
    print(f"removed the access of {user} to {run}")


def unshare_all(run: Path) -> list[str]:
    """Remove every share of this run. Returns the users."""
    users = [u for u, e in _load_shares().items() if str(run) in e["runs"]]
    for user in users:
        unshare_run(run, user)
    return users


# ---------------------------------------------------------------- compare


def load_run(folder: Path) -> dict[str, dict]:
    out = {}
    for f in sorted(folder.glob("*/result.json")):
        res = json.loads(f.read_text(encoding="utf-8"))
        out[res["id"]] = res
    return out


def compare_runs(folders: list[Path]) -> dict:
    runs = []
    for folder in folders:
        results = load_run(folder)
        mode = next(iter(results.values()))["mode"] if results else "?"
        runs.append({"folder": str(folder), "mode": mode, "label": f"{mode} ({folder.name})",
                     "results": results})
    ids = sorted({i for r in runs for i in r["results"]})
    rows = []
    for ex_id in ids:
        row: dict[str, Any] = {"id": ex_id, "runs": []}
        for r in runs:
            res = r["results"].get(ex_id)
            if res is None:
                row["runs"].append({"mode": r["mode"], "label": r["label"], "missing": True})
                continue
            t = res.get("timings", {})
            row["runs"].append({
                "mode": r["mode"], "label": r["label"], "ok": res.get("ok"), "error": res.get("error"),
                "answer_text": res.get("answer_text", ""),
                "caller_stt": res.get("caller_stt"),
                "audio_after_clip_s": t.get("answer_audio_after_clip_end_s"),
                "text_after_clip_s": t.get("answer_text_after_clip_end_s"),
                "first_reply_s": t.get("first_reply_after_send_s"),
            })
        rows.append(row)
    return {"runs": [{"folder": r["folder"], "mode": r["mode"], "label": r["label"]} for r in runs],
            "examples": rows}


def compare_markdown(cmp: dict) -> str:
    def cell(v: Any) -> str:
        return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")

    lines = ["# Simulated call comparison", ""]
    for r in cmp["runs"]:
        lines.append(f"- `{r['label']}`: {r['folder']}")
    lines += ["", "Times are seconds after the end of the voice clip (mode chat: after the message).",
              "Voice: start of the agent answer audio. Text: the agent answer text is complete.",
              "", "| example | run | ok | voice (s) | text (s) | answer |",
              "|---|---|---|---|---|---|"]
    for row in cmp["examples"]:
        for run in row["runs"]:
            if run.get("missing"):
                lines.append(f"| {row['id']} | {run['label']} | missing | | | |")
                continue
            voice = run["audio_after_clip_s"] if run["mode"] != "chat" else run["first_reply_s"]
            answer = run["answer_text"] or (f"ERROR: {run['error']}" if run["error"] else "")
            lines.append(
                f"| {row['id']} | {run['label']} | {'yes' if run['ok'] else 'no'} | {cell(voice)} "
                f"| {cell(run['text_after_clip_s'])} | {cell(answer[:400])} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- fixtures


def make_fixtures(out: Path, speech_url: str) -> None:
    """Synthetic examples only: a red triangle and a green square (PIL), and
    a voice clip from the local Kokoro TTS of the stack."""
    import httpx
    from PIL import Image, ImageDraw

    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    tri = Image.new("RGB", (640, 480), "white")
    ImageDraw.Draw(tri).polygon([(320, 60), (560, 420), (80, 420)], fill=(220, 20, 20))
    tri.save(out / "red_triangle.png")
    sq = Image.new("RGB", (640, 480), "white")
    ImageDraw.Draw(sq).rectangle([170, 90, 470, 390], fill=(20, 180, 40))
    sq.save(out / "green_square.png")

    question = "Hello. I am holding something up to the camera. What shape and colour is it?"
    agent = [
        {"id": "synthetic-red-triangle", "pictures": ["red_triangle.png"],
         "audio": "question.wav", "text": question},
        {"id": "synthetic-two-pictures", "pictures": ["red_triangle.png", "green_square.png"],
         "picture_seconds": [2.0], "audio": "question.wav", "text": question},
    ]
    try:
        r = httpx.post(f"{speech_url.rstrip('/')}/v1/audio/speech", timeout=120,
                       json={"model": "kokoro", "input": question, "voice": "am_michael",
                             "response_format": "pcm"})
        r.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"no voice clip (local speech server at {speech_url}: {exc}); "
              "start it with 'stack.sh up speech' for the agent manifest")
    else:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(r.content)
        (out / "question.wav").write_bytes(buf.getvalue())
        (out / "agent_manifest.jsonl").write_text("".join(json.dumps(e) + "\n" for e in agent))
    chat = [{"id": "synthetic-chat", "pictures": ["red_triangle.png", "green_square.png"],
             "chat": ["What shape and colour do you see?",
                      "And now? Did the shape or the colour change?"]}]
    (out / "chat_manifest.jsonl").write_text("".join(json.dumps(e) + "\n" for e in chat))
    for p in out.iterdir():
        os.chmod(p, 0o600)
    print(f"fixtures in {out}: " + ", ".join(sorted(p.name for p in out.glob("*_manifest.jsonl"))))


# ---------------------------------------------------------------- cli


def default_out() -> Path:
    return DEFAULT_OUT / dt.datetime.now().strftime("%y%m%d_%H%M%S")


def check_external_args(args, agent_wait: float, settle: float) -> None:
    """Mode external: refuse a bad run before any network or file change."""
    if settle < EXTERNAL_MIN_SETTLE_S:
        raise SimError(f"mode external: --settle must be at least {EXTERNAL_MIN_SETTLE_S} s")
    if not 0 < args.token_ttl <= EXTERNAL_TOKEN_TTL_LIMIT_S:
        raise SimError(f"--token-ttl must be 1-{EXTERNAL_TOKEN_TTL_LIMIT_S} s")
    if agent_wait > args.token_ttl:
        raise SimError("--agent-wait is longer than the token ttl")
    check_share_user(args.run_env_user)
    folder = args.run_env_dir
    if folder.is_symlink() or not folder.is_dir():
        raise SimError(f"{folder} is not a folder (make it first; see README)")
    if (folder / RUN_ENV_NAME).exists():
        raise SimError(f"{folder / RUN_ENV_NAME} exists: another run is active, or a run "
                       "did not end clean. Remove it if no run is active.")
    read_stack_secrets()
    if args.no_gpu_hold:
        print("external: --no-gpu-hold: no GPU hold check (local test)", flush=True)
    else:
        print("external: " + status_line(check_hold_active()), flush=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run examples")
    run.add_argument("--mode", choices=MODES, default="gemma")
    src = run.add_mutually_exclusive_group(required=True)
    src.add_argument("--manifest", type=Path, help="JSON or JSONL manifest")
    src.add_argument("--example", type=Path, action="append", help="example folder (repeatable)")
    run.add_argument("--out", type=Path, help="result folder (default ~/rs-sim/results/<time>)")
    run.add_argument("--base-url", help=f"backend (default {LOCAL_BASE_URL}; prod {PROD_BASE_URL})")
    run.add_argument("--only", action="append", help="run only this example id (repeatable)")
    run.add_argument("--fps", type=float, default=5.0)
    run.add_argument("--silence", type=float, default=4.0,
                     help="agent modes: stop this many seconds after the agent stops talking")
    run.add_argument("--max-answer", type=float, default=60.0,
                     help="agent modes: stop this many seconds after the clip at the latest")
    run.add_argument("--max-call", type=float,
                     help="agent modes: end the call after this many seconds in all cases "
                          f"(prod: default and maximum {PROD_MAX_CALL_S:.0f})")
    run.add_argument("--then-audio", type=Path,
                     help="agent modes: a second voice clip after the answer")
    run.add_argument("--greeting-wait", type=float, default=20.0,
                     help="agent modes: wait at most this long for the greeting to end")
    run.add_argument("--allow-cloud-inference", action="store_true",
                     help="mode prod only: allow sending the examples to production")
    run.add_argument("--max-examples", type=int, default=3, help="mode prod: limit (default 3)")
    run.add_argument("--alias", help="mode chat: display name (the tester alias)")
    run.add_argument("--call", help="mode chat: meeting code (default: a new random code)")
    run.add_argument("--agent-wait", type=float, default=None,
                     help="modes chat and external: wait this long for the agent participant "
                          f"(default 60; external {EXTERNAL_DEFAULT_AGENT_WAIT_S:.0f})")
    run.add_argument("--settle", type=float, default=None,
                     help="modes chat and external: seconds between the picture (or the agent "
                          f"join) and the next step (default 1.5; external {EXTERNAL_MIN_SETTLE_S}, "
                          "at least 3)")
    run.add_argument("--run-env-dir", type=Path, default=DEFAULT_RUN_ENV_DIR,
                     help=f"mode external: folder for run.env (default {DEFAULT_RUN_ENV_DIR})")
    run.add_argument("--run-env-user", default=DEFAULT_RUN_ENV_USER,
                     help=f"mode external: OS user that may read run.env (default "
                          f"{DEFAULT_RUN_ENV_USER})")
    run.add_argument("--token-ttl", type=int, default=EXTERNAL_TOKEN_TTL_LIMIT_S,
                     help=f"mode external: token ttl, at most {EXTERNAL_TOKEN_TTL_LIMIT_S} s")
    run.add_argument("--agent-io", choices=AGENT_IO, default="chat",
                     help="mode external: chat (typed chat; the agent token cannot publish "
                          "media) or voice (voice clip; the agent may publish its microphone)")
    run.add_argument("--no-gpu-hold", action="store_true",
                     help="mode external: do not require 'sim_call.py hold' (local tests only)")
    run.add_argument("--reply-timeout", type=float, default=75.0,
                     help="mode chat: wait this long for each reply")
    run.add_argument("--print-only", action="store_true",
                     help="write no files; print the JSON summary")
    run.add_argument("--share-with", metavar="USER",
                     help="after the run, give this OS user read access to the result folder")
    for name, text in (("share", "give an OS user read access to a result folder"),
                       ("unshare", "remove the access of an OS user")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("run_dir", type=Path)
        sp.add_argument("--user", required=True)
    cmp = sub.add_parser("compare", help="side-by-side summary of result folders")
    cmp.add_argument("runs", type=Path, nargs="+")
    cmp.add_argument("--out", type=Path, help="folder for compare.json and compare.md")
    cl = sub.add_parser("check-local", help="check that the local stack uses no other host")
    cl.add_argument("--no-agent", action="store_true", help="our agent takes no part (chat, external)")
    dl = sub.add_parser("delete", help="delete all data of one local run")
    dl.add_argument("run_dir", type=Path)
    dl.add_argument("--yes", action="store_true")
    hp = sub.add_parser("hold", help="mode external: hold the GPU (heavy slot + worklog lease)")
    hp.add_argument("action", nargs="?", choices=("start", "status", "renew"), default="start")
    hp.add_argument("--gpu-mem", default="90G", help="heavy --mem of the placeholder (default 90G)")
    hp.add_argument("--wait", type=float, default=3600.0,
                    help="wait at most this long for the heavy slot (default 3600)")
    hp.add_argument("--lease-wait", type=float, default=300.0,
                    help="try the worklog lease this long (default 300)")
    hp.add_argument("--as", dest="wl_as", default=os.environ.get("WL_AS"),
                    help="worklog identity for the lease (default $WL_AS, else the wl default)")
    sub.add_parser("release", help="end the GPU hold: stop the placeholder, unlease")
    fx = sub.add_parser("make-fixtures", help="synthetic test examples")
    fx.add_argument("--out", type=Path, required=True)
    fx.add_argument("--speech-url", default="http://127.0.0.1:8410")
    return ap


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("livekit").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "compare":
            cmp = compare_runs(args.runs)
            out = args.out or args.runs[0]
            out.mkdir(mode=0o700, parents=True, exist_ok=True)
            (out / "compare.json").write_text(json.dumps(cmp, indent=2, ensure_ascii=False))
            (out / "compare.md").write_text(compare_markdown(cmp))
            print(f"wrote {out / 'compare.json'} and {out / 'compare.md'}")
            return 0
        if args.cmd == "make-fixtures":
            make_fixtures(args.out, args.speech_url)
            return 0
        if args.cmd == "share":
            share_run(args.run_dir, args.user)
            return 0
        if args.cmd == "unshare":
            unshare_run(args.run_dir, args.user)
            return 0
        if args.cmd == "check-local":
            local_run.check_local_stack(stack_dir(), agent=not args.no_agent)
            print("local-only: yes")
            return 0
        if args.cmd == "delete":
            if not args.yes:
                raise SimError("delete removes the run for good: add --yes")
            for item in local_run.delete_run(args.run_dir, stack_dir(), unshare_all):
                print(f"deleted: {item}")
            return 0
        if args.cmd == "hold":
            if args.action == "status":
                st = hold_status()
                print(status_line(st))
                return 0 if st["ok"] else 1
            if args.action == "renew":
                hold_renew()
                return 0
            hold_start(args.gpu_mem, args.wl_as, args.wait, args.lease_wait)
            return 0
        if args.cmd == "release":
            hold_release()
            return 0
        if args.share_with and args.print_only:
            raise SimError("--share-with needs result files (not --print-only)")
        if args.share_with:
            check_share_user(args.share_with)  # refuse a bad user before the run
        examples = (load_manifest(args.manifest) if args.manifest
                    else [load_example_dir(d) for d in args.example])
        if args.only:
            examples = [e for e in examples if e.id in set(args.only)]
        for ex in examples:
            validate(ex, "chat" if args.mode == "external" and args.agent_io == "chat"
                     else args.mode)
        base_url = args.base_url or (PROD_BASE_URL if args.mode == "prod" else LOCAL_BASE_URL)
        notice = check_mode_guard(args.mode, base_url, len(examples),
                                  allow_cloud=args.allow_cloud_inference,
                                  max_examples=args.max_examples)
        external = args.mode == "external"
        agent_wait = args.agent_wait if args.agent_wait is not None else (
            EXTERNAL_DEFAULT_AGENT_WAIT_S if external else 60.0)
        settle = args.settle if args.settle is not None else (
            EXTERNAL_MIN_SETTLE_S if external else 1.5)
        if external:
            check_external_args(args, agent_wait, settle)
        if args.mode != "prod":
            local_run.check_local_stack(stack_dir(), agent=args.mode == "gemma")
        print(notice, flush=True)
        opt = RunOptions(
            mode=args.mode, base_url=base_url, out=args.out or default_out(), fps=args.fps,
            silence_s=args.silence, max_answer_s=args.max_answer,
            greeting_wait_s=args.greeting_wait, alias=args.alias, call=args.call,
            agent_wait_s=agent_wait, reply_timeout_s=args.reply_timeout, settle_s=settle,
            max_call_s=max_call_s(args.mode, args.max_call), then_audio=args.then_audio,
            write=not args.print_only, run_env_dir=args.run_env_dir,
            run_env_user=args.run_env_user, token_ttl_s=args.token_ttl,
            gpu_hold=not args.no_gpu_hold, agent_io=args.agent_io,
        )
        marks = local_run.log_marks(stack_dir()) if args.mode != "prod" else None
        try:
            results = asyncio.run(run_batch_signals(examples, opt))
        finally:
            if marks is not None and opt.write:
                local_run.move_logs(stack_dir(), marks, opt.out)
        if args.print_only:
            print(json.dumps(results, indent=2, ensure_ascii=False))
        else:
            print(f"results in {opt.out}")
            if args.share_with:
                share_run(opt.out, args.share_with)
        return 0 if all(r["ok"] for r in results) else 1
    except (SimError, local_run.LocalRunError) as exc:
        print(f"sim_call: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("sim_call: interrupted (Ctrl-C)", file=sys.stderr)
        return 130
    except asyncio.CancelledError:
        print("sim_call: stopped (SIGTERM)", file=sys.stderr)
        return 143


if __name__ == "__main__":
    code = main()
    # Skip the interpreter shutdown: the LiveKit FFI runtime can panic in it
    # ("panic in a function that cannot unwind", SIGABRT) after a run, which
    # changed the exit code to 134 (seen in the #2430 live test). All files
    # are closed at this point.
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)

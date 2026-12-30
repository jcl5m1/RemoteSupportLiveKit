"""Local-only guard, private logs and complete deletion of a run (#2628).

``check_local_stack`` runs before an example leaves the disk. It refuses the run
if a setting of the local stack points to LiveKit Cloud or to another host. It
reads the config files and, for running services, the environment of the process.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit

# A second stack with other unit names sets SIM_UNIT_PREFIX (scripts/gemma/gate.sh).
UNIT_PREFIX = os.environ.get("SIM_UNIT_PREFIX", "rs-sim")
PG_CONTAINER = f"{UNIT_PREFIX}-pg"
LLM_CONTAINER = "rs-sim-gemma"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
MODEL_KEYS = ("STT_MODEL", "SUPPORT_STT_MODEL", "LLM_MODEL", "TTS_MODEL")
AGENT_URLS = ("LIVEKIT_URL", "BACKEND_URL", "LOCAL_STT_URL", "LOCAL_TTS_URL", "LOCAL_LLM_URL")
BACKEND_URLS = ("LIVEKIT_URL", "LOCAL_STORAGE_URL")


class LocalRunError(Exception):
    pass


def parse_env(text: str) -> dict[str, str]:
    """KEY=VALUE lines of an env file (no shell evaluation)."""
    pairs = (line.split("=", 1) for line in text.splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {k.strip().removeprefix("export "): v.strip().strip("'\"") for k, v in pairs}


def _is_local(url: str) -> bool:
    try:
        return urlsplit(url).hostname in LOOPBACK
    except ValueError:
        return False


def _urls(env: dict[str, str], keys: tuple[str, ...], where: str) -> list[str]:
    return [f"{where}: {k} must be a 127.0.0.1 address"
            for k in keys if not _is_local(env.get(k, ""))]


def agent_problems(env: dict[str, str], where: str) -> list[str]:
    bad = _urls(env, AGENT_URLS, where)
    # A missing model name means the default, and the defaults are cloud models.
    bad += [f"{where}: {k} must be a local model (local:...)"
            for k in MODEL_KEYS if not env.get(k, "").startswith("local:")]
    if env.get("TURN_DETECTOR_VERSION") != "v1-mini":  # "auto" asks LiveKit Cloud first
        bad.append(f"{where}: TURN_DETECTOR_VERSION must be v1-mini")
    if env.get("USE_DUMMY_TTS", "").lower() not in ("false", "0"):
        bad.append(f"{where}: USE_DUMMY_TTS must be false")
    return bad


def backend_problems(env: dict[str, str], where: str) -> list[str]:
    bad = _urls(env, BACKEND_URLS, where)
    if not env.get("LOCAL_STORAGE_DIR"):
        bad.append(f"{where}: LOCAL_STORAGE_DIR is not set, so files go to cloud storage")
    if env.get("GCP_CREDENTIALS_B64"):
        bad.append(f"{where}: GCP_CREDENTIALS_B64 must be empty")
    db = env.get("DATABASE_URL", "")
    if not _is_local(db):
        bad.append(f"{where}: DATABASE_URL must be a 127.0.0.1 address")
    return bad


def livekit_problems(text: str, where: str) -> list[str]:
    bad = []
    for key in ("bind_addresses", "stun_servers"):
        found = re.search(rf"^\s*{key}:\s*\[(.*?)\]", text, re.MULTILINE)
        hosts = re.findall(r"[\"']([^\"']+)[\"']", found[1]) if found else []
        if not hosts or any(h.rsplit(":", 1)[0] != "127.0.0.1" and h != "127.0.0.1" for h in hosts):
            bad.append(f"{where}: {key} must be 127.0.0.1")
    bad += [f"{where}: a webhook goes to another host"
            for u in re.findall(r"https?://[^\"'\s\]]+", re.sub(r"(?m)^\s*#.*$", "", text))
            if not _is_local(u)]
    if not re.search(r"^\s*use_external_ip:\s*false", text, re.MULTILINE):
        bad.append(f"{where}: use_external_ip must be false")
    return bad


def _running_env(service: str) -> dict[str, str] | None:
    """The environment of a running unit: it can be older than the config file."""
    pid = subprocess.run(
        ["systemctl", "--user", "show", "-P", "MainPID", f"{UNIT_PREFIX}-{service}"],
        capture_output=True, text=True, check=False).stdout.strip()
    if not pid or pid == "0":
        return None
    raw = Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace")
    return dict(item.split("=", 1) for item in raw.split("\0") if "=" in item)


def _cwd_env_file(service: str) -> list[str]:
    """The services also read ``.env`` in their work folder for missing settings."""
    folder = Path(__file__).resolve().parents[2] / service
    return [f"{folder / '.env'} exists: remove it"] if (folder / ".env").exists() else []


def check_local_stack(stack: Path, *, agent: bool, running_env=_running_env) -> None:
    """Raise LocalRunError if anything of the stack is not on this machine.
    ``agent``: our own agent takes part (mode gemma)."""
    bad: list[str] = []
    try:
        bad += livekit_problems((stack / "livekit.yaml").read_text(), "livekit.yaml")
        bad += backend_problems(parse_env((stack / "backend.env").read_text()), "backend.env")
        if agent:
            env = parse_env((stack / "agent.env").read_text())
            env |= parse_env((stack / "llm-agent.env").read_text())
            bad += agent_problems(env, "agent.env + llm-agent.env")
    except OSError as exc:
        raise LocalRunError(f"cannot check the local stack: {exc}") from None
    checks = [("backend", backend_problems)] + ([("agent", agent_problems)] if agent else [])
    for service, problems in checks:
        bad += _cwd_env_file(service)
        env = running_env(service)
        if env is None:
            bad.append(f"{UNIT_PREFIX}-{service} does not run (stack.sh up)")
        else:
            bad += problems(env, f"running {service}")
    if bad:
        raise LocalRunError("this run is not local-only. Refused, and nothing was sent:\n  - "
                            + "\n  - ".join(bad))


# ---------------------------------------------------------------- logs of a run


def log_marks(stack: Path) -> dict[Path, int]:
    return {p: p.stat().st_size for p in sorted((stack / "logs").glob("*.log"))}


def move_logs(stack: Path, marks: dict[Path, int], out: Path) -> None:
    """Move what the services logged since ``marks`` into the run folder. The
    services append (O_APPEND), so a cut file keeps working."""
    folder = out / "logs"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in sorted((stack / "logs").glob("*.log")):
        start = marks.get(path, 0)
        with path.open("r+b") as src:
            src.seek(start)
            data = src.read()
            if not data:
                continue
            fd = os.open(folder / path.name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "wb") as dst:
                dst.write(data)
            src.truncate(start)


# ---------------------------------------------------------------- delete


def run_ids(run: Path) -> tuple[list[str], list[str]]:
    """(session ids, open-call ids) of the results. Strict formats: they go into
    SQL and into paths."""
    sessions, calls = set(), set()
    for f in run.glob("*/result.json"):
        res = json.loads(f.read_text(encoding="utf-8"))
        if sid := res.get("session_id"):
            sessions.add(str(uuid.UUID(sid)))
        room = str(res.get("room") or "")
        if re.fullmatch(r"call_[a-z0-9][a-z0-9-]{1,62}[a-z0-9]", room):
            calls.add(room.removeprefix("call_"))
    return sorted(sessions), sorted(calls)


def _psql(sql: str) -> str:
    proc = subprocess.run(
        ["docker", "exec", "-i", PG_CONTAINER, "psql", "-U", "rs", "-d", "remote_support",
         "-v", "ON_ERROR_STOP=1", "-qAt"], input=sql, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise LocalRunError(f"database: {proc.stderr.strip()[:300]} (stack.sh up postgres)")
    return proc.stdout.strip()


def _container_exists(name: str) -> bool:
    return subprocess.run(["docker", "inspect", name], capture_output=True,
                          check=False).returncode == 0


def delete_run(run: Path, stack: Path, unshare) -> list[str]:
    """Delete one local run: database rows, stored files, service logs, shares
    and the run folder (last, so that a failed delete can be repeated)."""
    if run.is_symlink() or not (run / "run.json").is_file():
        raise LocalRunError(f"{run} is not a run folder (no run.json)")
    run = run.resolve()
    if json.loads((run / "run.json").read_text()).get("mode") == "prod":
        raise LocalRunError("a production run also has data in production: use "
                            "scripts/delete-call-data.py, then delete the folder")
    if _container_exists(LLM_CONTAINER):
        raise LocalRunError("the LLM container still has its log: run 'stack.sh llm down' first")
    sessions, calls = run_ids(run)
    done = []
    if sessions or calls:
        s = ",".join(f"'{i}'" for i in sessions) or "NULL"
        c = ",".join(f"'{i}'" for i in calls) or "NULL"
        s_uuid = f"ARRAY[{s}]::uuid[]"
        _psql(f"BEGIN; DELETE FROM data_purges WHERE session_id = ANY({s_uuid});"
              f" DELETE FROM sessions WHERE id = ANY({s_uuid});"
              f" DELETE FROM call_events WHERE call_id = ANY(ARRAY[{c}]::text[]); COMMIT;")
        _psql("VACUUM FULL sessions; VACUUM FULL transcript_utterances; VACUUM FULL call_events;")
        done.append(f"database rows of {len(sessions)} session(s) and {len(calls)} call(s)")
        for bucket in (stack / "storage").glob("*"):
            for folder in [bucket / "sessions" / i for i in sessions] + [
                    bucket / "calls" / i for i in calls]:
                if folder.is_dir():
                    shutil.rmtree(folder)
        done.append("stored files")
    for path in (stack / "logs").glob("*.log"):
        os.truncate(path, 0)
    done.append("service logs")
    for user in unshare(run):
        done.append(f"access of {user}")
    shutil.rmtree(run)
    done.append(f"run folder {run}")
    return done

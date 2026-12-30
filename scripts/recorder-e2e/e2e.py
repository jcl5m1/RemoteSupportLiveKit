"""End-to-end test of our own recorder on a local LiveKit server (#2635).

No cloud, no quota, CPU only. It starts LiveKit, the backend (RECORDER_MODE=own,
local file storage) and the recorder, and joins synthetic people who show a
white flash and play a beep at every full second. See README.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import av
import numpy as np
from livekit import api, rtc

REPO = Path(__file__).resolve().parents[2]
WORK = Path(os.environ["E2E_WORK"])
LK_PORT, BE_PORT = 7897, 8123
KEY, SECRET, SERVICE = "APIrece2e", secrets.token_hex(32), secrets.token_hex(16)
URL, BACKEND = f"ws://127.0.0.1:{LK_PORT}", f"http://127.0.0.1:{BE_PORT}"
SPOOL, STORE = WORK / "spool", WORK / "store"
FPS, SR = 25, 48000
failed: list[str] = []


def check(name: str, ok: bool, info: object = "") -> None:
    print("PASS" if ok else "FAIL", name, info, flush=True)
    if not ok:
        failed.append(name)


def sql(query: str) -> list[list[str]]:
    out = subprocess.run(
        ["docker", "exec", "-i", os.environ["E2E_PG"], "psql", "-U", "rs", "-At", "-F", "|",
         "-v", "ON_ERROR_STOP=1", "-d", "recorder_e2e"],
        input=query, capture_output=True, text=True, check=True,
    ).stdout
    return [line.split("|") for line in out.splitlines() if "|" in line]


class Stack:
    def __init__(self) -> None:
        self.procs: dict[str, subprocess.Popen] = {}

    def start(self, name: str, cmd: list[str], env: dict[str, str], cwd: Path) -> None:
        log = (WORK / f"{name}.log").open("ab")
        self.procs[name] = subprocess.Popen(
            cmd, env={**os.environ, **env}, cwd=cwd, stdout=log, stderr=log,
            stdin=subprocess.DEVNULL,
        )

    def recorder(self) -> None:
        self.start(
            "recorder", [os.environ["E2E_RECORDER"]],
            {"BACKEND_URL": BACKEND, "SERVICE_API_KEY": SERVICE, "RECORDER_SPOOL_DIR": str(SPOOL),
             "RECORDER_MUXER": f"{os.environ['E2E_MUX_PYTHON']} {REPO}/recorder/mux.py",
             "GOMEMLIMIT": "150MiB"},
            WORK,
        )

    def stop(self, name: str, sig: int = signal.SIGTERM) -> None:
        proc = self.procs.pop(name, None)
        if proc and proc.poll() is None:
            proc.send_signal(sig)
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()

    def up(self) -> None:
        config = WORK / "livekit.json"
        config.touch(0o600)
        config.write_text(json.dumps({
            "port": LK_PORT, "bind_addresses": ["127.0.0.1"], "keys": {KEY: SECRET},
            "rtc": {"tcp_port": 0, "port_range_start": 50700, "port_range_end": 50900,
                    "use_external_ip": False, "node_ip": "172.17.0.1",
                    "interfaces": {"includes": ["docker0"]}, "ips": {"includes": ["172.17.0.1/32"]},
                    "stun_servers": ["127.0.0.1:3478"]},
            "webhook": {"api_key": KEY, "urls": [f"{BACKEND}/v1/webhooks/livekit"]},
        }))
        python = os.environ["E2E_BACKEND_PYTHON"]
        env = {
            "DATABASE_URL": os.environ["E2E_DB"], "LIVEKIT_URL": URL, "LIVEKIT_API_KEY": KEY,
            "LIVEKIT_API_SECRET": SECRET, "GCS_BUCKET": "e2e", "GCP_CREDENTIALS_B64": "",
            "CALLER_JWT_SECRET": SERVICE, "SERVICE_API_KEY": SERVICE, "FIREBASE_PROJECT_ID": "e2e",
            "ALLOW_DEGRADED_START": "true", "RECORDER_MODE": "own", "LOCAL_STORAGE_DIR": str(STORE),
            "LOCAL_STORAGE_URL": BACKEND, "PYTHONPATH": str(REPO / "backend"),
        }
        backend = REPO / "backend"
        subprocess.run([python, "-m", "alembic", "upgrade", "head"], cwd=backend, check=True,
                       env={**os.environ, **env}, stdout=subprocess.DEVNULL)
        self.start("livekit", [os.environ["E2E_LIVEKIT"], "--config", str(config)], {}, WORK)
        self.start("backend", [python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                               "--port", str(BE_PORT)], env, backend)
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{BACKEND}/healthz", timeout=2).read()
                return
            except OSError:
                time.sleep(0.5)
        raise SystemExit("the backend did not start")


def new_session() -> str:
    sid = str(uuid.uuid4())
    sql(
        "INSERT INTO sessions (id, room_name, state, caller_identity, support_identity, ai_enabled,"
        " agent_mode, metadata_version, recording_enabled) VALUES"
        f" ('{sid}', 'rs_{sid}', 'pending', 'caller-1', 'support-1', false, 'SOLO', 0, true);"
        "INSERT INTO consent_events (session_id, role, accepted, consent_text_version)"
        f" VALUES ('{sid}', 'caller', true, 'v2.0');"
    )
    return sid


async def person(sid: str, identity: str, seconds: float, *, codec, freq: int,
                 simulcast: bool = False, turn_after: float | None = None) -> None:
    """Publish camera and microphone; swap width and height after ``turn_after``."""
    token = (api.AccessToken(KEY, SECRET).with_identity(identity)
             .with_grants(api.VideoGrants(room_join=True, room=f"rs_{sid}")).to_jwt())
    room = rtc.Room()
    await room.connect(URL, token, rtc.RoomOptions(auto_subscribe=False))
    video, audio = rtc.VideoSource(1280, 720), rtc.AudioSource(SR, 1, queue_size_ms=100)
    await room.local_participant.publish_track(
        rtc.LocalVideoTrack.create_video_track("cam", video),
        rtc.TrackPublishOptions(
            source=rtc.TrackSource.SOURCE_CAMERA, simulcast=simulcast, video_codec=codec,
            video_encoding=rtc.VideoEncoding(max_framerate=FPS, max_bitrate=1_700_000)))
    await room.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("mic", audio),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
    begin = time.time()
    end = begin + seconds

    async def pictures() -> None:
        while (now := time.time()) < end:
            w, h = (720, 1280) if turn_after and now - begin > turn_after else (1280, 720)
            data = np.full(w * h * 3 // 2, 128, np.uint8)
            data[: w * h] = 235 if now % 1 < 0.12 else 60
            video.capture_frame(rtc.VideoFrame(w, h, rtc.VideoBufferType.I420, data.tobytes()))
            await asyncio.sleep(max(0.0, (int(now * FPS) + 1) / FPS - time.time()))

    async def sound() -> None:
        at, n = time.time(), SR // 100
        while at < end:
            t = at + np.arange(n) / SR
            wave = np.where(t % 1 < 0.12, np.sin(2 * np.pi * freq * t) * 12000, 0)
            await asyncio.sleep(max(0.0, at - time.time()))
            await audio.capture_frame(
                rtc.AudioFrame(wave.astype(np.int16).tobytes(), SR, 1, n))
            at += 0.01

    await asyncio.gather(pictures(), sound())
    await room.disconnect()


def rows(sid: str) -> list[dict]:
    found = sql(
        "SELECT role, state, egress_id, mime_type, duration_ms, extract(epoch FROM started_at),"
        f" gcs_uri FROM recordings WHERE session_id = '{sid}' ORDER BY started_at;")
    keys = ("role", "state", "egress_id", "mime", "ms", "start", "uri")
    return [dict(zip(keys, r, strict=True)) for r in found]


def failures(sid: str) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in sql(
        f"SELECT failure_type, coalesce(detail->>'code', '') FROM session_failures"
        f" WHERE session_id = '{sid}' ORDER BY id;")]


def look(row: dict) -> dict:
    """Decode a stored file: sizes, and flashes and beeps against the wall clock."""
    path = STORE / "e2e" / row["uri"].removeprefix("gs://e2e/")
    flashes, beeps, sizes, zero = [], [], set(), float(row["start"])
    with av.open(str(path)) as f:
        lit = False
        for frame in f.decode(video=0) if f.streams.video else ():
            sizes.add((frame.width, frame.height))
            bright = frame.to_ndarray(format="gray")[::16, ::16].mean() > 150
            if bright and not lit:
                flashes.append(zero + frame.time)
            lit = bright
    with av.open(str(path)) as f:
        last = -9.0
        for frame in f.decode(audio=0) if f.streams.audio else ():
            loud = np.where(np.abs(frame.to_ndarray()).max(axis=0) > 0.1)[0]
            if len(loud):
                at = zero + frame.time + loud[0] / frame.sample_rate
                if at - last > 0.5:
                    beeps.append(at)
                last = zero + frame.time + loud[-1] / frame.sample_rate
    late = [(x - round(x)) * 1000 for x in flashes[1:]]  # a file can start in a flash
    late_sound = [(x - round(x)) * 1000 for x in beeps[1:]]
    return {
        "file": str(path), "sizes": sorted(sizes), "flashes": len(flashes), "beeps": len(beeps),
        "video_ms": round(float(np.median(late)), 1) if late else None,
        "audio_ms": round(float(np.median(late_sound)), 1) if late_sound else None,
        "seconds": int(row["ms"]) / 1000,
    }


async def until(what, seconds: float) -> bool:
    for _ in range(int(seconds * 2)):
        if what():
            return True
        await asyncio.sleep(0.5)
    return False


def spool_empty() -> bool:
    return not [p for p in SPOOL.rglob("*") if p.is_file()]


async def main() -> None:
    h264, vp8 = rtc.VideoCodec.H264, rtc.VideoCodec.VP8
    for folder in (SPOOL, STORE):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
    stack = Stack()
    try:
        stack.up()
        stack.recorder()
        lk = api.LiveKitAPI(f"http://127.0.0.1:{LK_PORT}", KEY, SECRET)

        print("--- turned phone, supporter without consent, deleted session")
        turned, purged = new_session(), new_session()

        async def purge() -> None:
            await asyncio.sleep(12)
            sql(f"UPDATE sessions SET state = 'purged' WHERE id = '{purged}';")

        pid = stack.procs["recorder"].pid
        cpu0 = _cpu(pid)
        await asyncio.gather(
            person(turned, "caller-1", 24, codec=h264, freq=880, turn_after=12),
            person(turned, "support-1", 24, codec=vp8, freq=660),
            person(purged, "caller-1", 16, codec=vp8, freq=440),
            purge(),
        )
        print("INFO recorder cpu s", round(_cpu(pid) - cpu0, 2), "rss MB", _rss(pid))
        await until(spool_empty, 30)
        found = rows(turned)
        seen = [look(r) for r in found]
        for s in seen:
            print("INFO", s)
        check("two sizes, one size per file",
              all(len(s["sizes"]) == 1 for s in seen)
              and {(1280, 720), (720, 1280)} <= {s["sizes"][0] for s in seen if s["sizes"]})
        check("mp4", {r["mime"] for r in found} == {"video/mp4"})
        check("the picture is on the wall clock",
              all(-20 < s["video_ms"] < 120 for s in seen if s["video_ms"] is not None))
        check("all seconds are there", sum(s["flashes"] for s in seen) >= 22)
        check("no consent, no file", {r["role"] for r in found} == {"caller"})
        check("nothing stored of the deleted session",
              rows(purged) == [] and not list(STORE.glob(f"e2e/sessions/{purged}/**/*.*")))
        check("local copies are deleted", spool_empty())
        check("no failure logged", failures(turned) == [], failures(turned))

        print("--- recorder killed, person comes back, several video layers")
        killed = new_session()

        async def comes_back() -> None:
            await person(killed, "caller-1", 15, codec=vp8, freq=880, simulcast=True)
            await asyncio.sleep(3)
            await person(killed, "caller-1", 10, codec=vp8, freq=880, simulcast=True)

        async def kill() -> None:
            await asyncio.sleep(8)
            stack.stop("recorder", signal.SIGKILL)
            await asyncio.sleep(1)
            stack.recorder()

        async def visible() -> None:
            await asyncio.sleep(5)
            room = rtc.Room()
            token = (api.AccessToken(KEY, SECRET).with_identity("viewer").with_grants(
                api.VideoGrants(room_join=True, room=f"rs_{killed}")).to_jwt())
            await room.connect(URL, token, rtc.RoomOptions(auto_subscribe=False))
            await asyncio.sleep(1)
            names = [p.identity for p in room.remote_participants.values()]
            await room.disconnect()
            check("the recorder is hidden", names == ["caller-1"], names)

        await asyncio.gather(comes_back(), kill(), visible())
        await until(spool_empty, 30)
        seen = [look(r) for r in rows(killed)]
        for s in seen:
            print("INFO", s)
        spans = [(float(r["start"]), float(r["start"]) + int(r["ms"]) / 1000) for r in rows(killed)]
        gaps = [round(b[0] - a[1], 2) for a, b in zip(spans, spans[1:], strict=False)]
        check("files of three connections", len(spans) >= 3, f"gaps {gaps}")
        # The person is away for 3 s; the kill costs less than the fallback time.
        check("short gap after the kill", bool(gaps) and max(gaps) < 6)
        check("best layer", any((1280, 720) in s["sizes"] for s in seen))
        check("no fallback for a short kill", failures(killed) == [], failures(killed))

        await asyncio.sleep(20)  # longer than aloneLimit in recorder/room.go
        rooms = await lk.room.list_rooms(api.ListRoomsRequest())
        alone = []
        for r in rooms.rooms:
            people = await lk.room.list_participants(api.ListParticipantsRequest(room=r.name))
            alone += [p.identity for p in people.participants]
        check("the recorder left the empty rooms", alone == [], alone)

        print("--- recorder down: LiveKit egress is asked")
        stack.stop("recorder")
        down = new_session()
        await person(down, "caller-1", 14, codec=vp8, freq=880)
        await until(lambda: any(f[0] == "recording_refused" for f in failures(down)), 60)
        types = failures(down)
        # This LiveKit has no egress service, so the start is refused.
        check("fallback tried", ("recorder_failed", "no_confirmation") in types
              and any(t[0] == "recording_refused" for t in types), types)
        await lk.aclose()
    finally:
        for name in list(stack.procs):
            stack.stop(name)
        (WORK / "livekit.json").unlink(missing_ok=True)
    print("FAILED:" if failed else "ALL PASSED", ", ".join(failed))
    sys.exit(bool(failed))


def _cpu(pid: int) -> float:
    parts = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return sum(int(x) for x in parts[11:15]) / os.sysconf("SC_CLK_TCK")


def _rss(pid: int) -> int:
    return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * 4096 >> 20


asyncio.run(main())

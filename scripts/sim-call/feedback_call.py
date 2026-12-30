#!/usr/bin/env python3
"""Simulated caller for spoken feedback (#2617): several voice turns in one call.

Local stack only (see README.md). It needs no GPU: the dialog uses no LLM, and
``--stub-llm PORT`` serves fixed answers for the other turns. Each case is one
real call: Kokoro speaks the caller's words, and the agent hears them through
Whisper. The check reads what the agent said (transcript, and that its audio was
not silent) and the stored feedback rows.

  feedback_call.py --stub-llm 18499                   # only the LLM stand-in
  feedback_call.py --database remote_support [--case NAME ...] [--out DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import http.server
import json
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

import httpx
import local_run
from sim_call import (
    Backend,
    Microphone,
    Recorder,
    SimError,
    _is_agent,
    decode_audio,
    is_loopback_url,
    join_session,
    read_stack_secrets,
    stack_dir,
    write_wav,
)

from agent import feedback as fb

STUB_ANSWER = "This is the test answer."


def stub_llm(port: int) -> None:
    """An OpenAI-compatible server with one fixed streamed answer."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for delta, end in (({"role": "assistant", "content": STUB_ANSWER}, None), ({}, "stop")):
                chunk = {
                    "id": "stub",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "stub",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": end}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *args) -> None:
            pass

    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


@dataclass
class Case:
    turns: list[str]
    prompts: list[str]  # the fixed texts the agent must say, in order
    comment: list[str] = field(default_factory=list)  # words in the one stored row
    status: str = "complete"
    answers: int = 0  # turns that the AI must answer
    tail: float = 12.0  # the dialog can speak again by itself (silence, save)
    answers_every_turn: bool = True  # not with the AI off
    leave_after: float | None = None  # hang up so many seconds after the last turn
    before: Callable[[Call], Awaitable[None]] | None = None
    after: Callable[[Call], Awaitable[None]] | None = None


class Call:
    def __init__(self, name: str, case: Case, args: argparse.Namespace) -> None:
        self.name, self.case, self.args = name, case, args
        self.creds: dict[str, str] = {}
        self.result: dict = {"case": name}
        self.others: list = []
        self.early: list[str] = []

    def sql(self, query: str) -> str:
        out = subprocess.run(
            ["docker", "exec", self.args.pg_container, "psql", "-U", "rs", "-d",
             self.args.database, "-qAtc", query.replace(":sid", f"'{self.creds['session_id']}'")],
            capture_output=True, text=True, check=True,
        )
        return out.stdout.strip()

    async def clip(self, text: str) -> bytes:
        async with httpx.AsyncClient(timeout=120) as http:
            r = await http.post(
                f"{self.args.speech_url}/v1/audio/speech",
                json={"model": "kokoro", "input": text, "voice": "am_michael",
                      "response_format": "wav"},
            )
            r.raise_for_status()
        path = self.args.out / f".{uuid.uuid4().hex}.wav"
        path.write_bytes(r.content)
        try:
            return decode_audio(path)
        finally:
            path.unlink()

    async def quiet(self, since: float, *, start: float, silence: float = 1.5) -> bool:
        """Wait until the agent spoke after ``since`` and stopped. False: it was silent."""
        end = time.monotonic() + start
        while time.monotonic() < end:
            last = self.rec.last_voice_t
            if last is not None and last > since and self.now() - last > silence:
                return True
            await asyncio.sleep(0.1)
        return False

    def now(self) -> float:
        return time.monotonic() - self.t0

    async def run(self) -> dict:
        from livekit import rtc

        clips = [await self.clip(t) for t in self.case.turns]
        backend, room, mic = Backend(self.args.base_url), rtc.Room(), Microphone()
        self.room = room
        self.t0 = time.monotonic()
        self.rec = Recorder(self.t0)

        @room.on("track_subscribed")
        def _on_track(track, _pub, participant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO and _is_agent(participant):
                self.rec.watch(track)

        try:
            await join_session(room, backend, self.result, self.now, self.creds)
            await mic.publish(room)
            await self.quiet(0.0, start=25)
            if self.case.before:
                await self.case.before(self)
            for i, clip in enumerate(clips):
                await mic.play(clip)
                end = self.now()
                if self.case.leave_after is not None and i == len(clips) - 1:
                    await asyncio.sleep(self.case.leave_after)
                    break
                # A comment ends after 4 s of silence, so the next words of the
                # agent come later than after a normal turn.
                spoke = await self.quiet(end, start=self.args.answer_wait)
                # The next words must not come before the agent asked for them.
                if not spoke and i < len(clips) - 1 and self.case.answers_every_turn:
                    self.early.append(f"no voice {self.args.answer_wait:.0f} s after turn {i + 1}")
                    break
            else:
                await asyncio.sleep(self.case.tail)
            if self.case.after:
                await self.case.after(self)
        finally:
            with contextlib.suppress(Exception):
                await backend.call("POST", f"/v1/sessions/{self.creds['session_id']}/end",
                                   token=self.creds["token"])
            for other in self.others:
                await other.disconnect()
            await mic.aclose()
            await self.rec.aclose()
            await room.disconnect()
            await backend.aclose()
        await asyncio.sleep(6)  # the job flushes at its end
        return self.check()

    def check(self) -> dict:
        lines = json.loads(self.sql(
            "SELECT coalesce(json_agg(json_build_object('role', role, 'text', text) "
            "ORDER BY start_ms, id), '[]') FROM transcript_utterances WHERE session_id = :sid"))
        rows = json.loads(self.sql(
            "SELECT coalesce(json_agg(f), '[]') FROM session_feedback f WHERE session_id = :sid"))
        fixed = {v for k, v in vars(fb).items() if k.isupper() and isinstance(v, str) and " " in v}
        said = [x["text"] for x in lines if x["role"] == "agent"]
        prompts = [t for t in said if t in fixed]
        answers = len(said) - len(prompts)
        want = [*self.case.prompts]
        errors = list(self.early)
        if prompts != want:
            errors.append(f"prompts: {prompts}")
        # The greeting is one more answer.
        if self.case.answers + 1 != answers:
            errors.append(f"AI answers: {answers - 1}, expected {self.case.answers}")
        if len(rows) != bool(self.case.comment):
            errors.append(f"{len(rows)} feedback rows")
        for row in rows:
            missing = [w for w in self.case.comment if w not in row["comment"].lower()]
            if missing or row["status"] != self.case.status:
                errors.append(f"row {row['status']}: {row['comment']!r}, missing {missing}")
        voiced = len(self.rec.voice_onsets)
        if voiced < len(want):
            errors.append(f"agent audio only {voiced} times")
        self.result.update(ok=not errors, errors=errors, transcript=lines, feedback=rows,
                           voice_onsets=[round(t, 1) for t in self.rec.voice_onsets])
        write_wav(self.args.out / f"{self.name}.wav", self.rec.pcm())
        return self.result


# --- cases -------------------------------------------------------------------


async def ai_off(call: Call) -> None:
    """The support toggle, without the sign-in: the agent heartbeat applies it."""
    call.sql("UPDATE sessions SET ai_enabled = false, metadata_version = metadata_version + 1 "
             "WHERE id = :sid")
    await asyncio.sleep(call.args.heartbeat + 3)


async def supporter_joins(call: Call) -> None:
    from livekit import api, rtc

    key, secret = read_stack_secrets()
    token = (
        api.AccessToken(key, secret)
        .with_identity(f"support-{uuid.uuid4().hex[:8]}")
        .with_grants(api.VideoGrants(room_join=True, room=call.room.name))
        .to_jwt()
    )
    room = rtc.Room()
    await room.connect(call.args.livekit_url, token)
    call.others.append(room)
    await asyncio.sleep(3)


def _backend_unit(action: str) -> None:
    if action == "stop":
        subprocess.run(["systemctl", "--user", "kill", "-s", "STOP", "rs-sim-backend"], check=True)
    else:
        subprocess.run(["systemctl", "--user", "kill", "-s", "CONT", "rs-sim-backend"], check=True)


async def backend_hangs(call: Call) -> None:
    _backend_unit("stop")


async def backend_back(call: Call) -> None:
    _backend_unit("go")
    await asyncio.sleep(20)  # the background retry is every 15 s


CASES: dict[str, Case] = {
    "word-then-comment": Case(
        ["What is this button?", "Feedback.", "The answers are good, but they are too slow."],
        [fb.ASK, fb.SAVED], ["good", "too slow"], answers=1),
    "same-turn": Case(
        ["Feedback, the answer was too slow.", "No, that's all."],
        [fb.SAVED_MORE, fb.GO_ON], ["too slow"]),
    "same-turn-more": Case(
        ["Feedback, the answer was too slow.", "The voice is also too quiet."],
        [fb.SAVED_MORE, fb.SAVED], ["too slow", "too quiet"]),
    "uncertain-no": Case(
        ["How do I give feedback?", "No."], [fb.CONFIRM], answers=1),
    "uncertain-yes": Case(
        ["How do I give feedback?", "Yes, please.", "The answers are too slow."],
        [fb.CONFIRM, fb.ASK, fb.SAVED], ["too slow"]),
    "cancel": Case(["Feedback.", "Cancel."], [fb.ASK, fb.CANCELLED]),
    "silence": Case(["Feedback."], [fb.ASK, fb.ASK_AGAIN, fb.NOTHING_SAVED], tail=35),
    "normal-sentence": Case(["I got no feedback from the shop."], [], answers=1),
    "hang-up": Case(
        ["Feedback.", "The voice of the assistant is too quiet."],
        [fb.ASK], ["too quiet"], status="partial", leave_after=2.5),
    "hang-up-early": Case(  # before speech-to-text can be ready
        ["Feedback.", "The voice of the assistant is too quiet."],
        [fb.ASK], ["too quiet"], status="partial", leave_after=0.2),
    "ai-off": Case(
        ["What is this button?", "Feedback.", "The answers are too slow."],
        [fb.ASK, fb.SAVED], ["too slow"], before=ai_off, answers_every_turn=False),
    "supporter": Case(
        ["Feedback.", "The answers are too slow."],
        [fb.ASK_SHORT, fb.SAVED], ["too slow"], before=supporter_joins),
    "save-fails": Case(
        ["Feedback, the answer was too slow."],
        [fb.NOT_SAVED], ["too slow"], before=backend_hangs, after=backend_back),
}


async def main_async(args: argparse.Namespace) -> int:
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    failed = 0
    for name in args.case or CASES:
        try:
            result = await Call(name, CASES[name], args).run()
        except Exception as exc:  # noqa: BLE001 -- the next case can still run
            result = {"case": name, "ok": False, "errors": [f"{type(exc).__name__}: {exc}"]}
        finally:
            _backend_unit("go")
        (args.out / f"{name}.json").write_text(json.dumps(result, indent=2))
        failed += not result["ok"]
        print(f"{'ok  ' if result['ok'] else 'FAIL'} {name} {'; '.join(result['errors'])}",
              flush=True)
    return 1 if failed else 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stub-llm", type=int, metavar="PORT")
    p.add_argument("--case", action="append", choices=list(CASES))
    p.add_argument("--base-url", default="http://127.0.0.1:8110")
    p.add_argument("--livekit-url", default="ws://127.0.0.1:7890")
    p.add_argument("--speech-url", default="http://127.0.0.1:8410")
    p.add_argument("--pg-container", default="rs-sim-pg")
    p.add_argument("--database", default="remote_support")
    p.add_argument("--heartbeat", type=float, default=30.0, help="HEARTBEAT_SECONDS of the agent")
    p.add_argument("--answer-wait", type=float, default=20.0)
    p.add_argument("--out", type=Path, default=Path.home() / "rs-sim/results/feedback")
    args = p.parse_args()
    if args.stub_llm:
        stub_llm(args.stub_llm)
        return 0
    if not is_loopback_url(args.base_url):
        raise SimError("local stack only: the base URL must be on 127.0.0.1")
    local_run.check_local_stack(stack_dir(), agent=True)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

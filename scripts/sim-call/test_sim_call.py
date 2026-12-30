"""Unit tests for scripts/sim-call/sim_call.py (#2417). No network, no media."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sim_call as sc


def _touch(path: Path) -> Path:
    path.write_bytes(b"x")
    return path


def test_jsonl_manifest_paths_are_relative_to_manifest(tmp_path: Path) -> None:
    _touch(tmp_path / "a.png")
    _touch(tmp_path / "q.wav")
    m = tmp_path / "m.jsonl"
    m.write_text(json.dumps({"id": "ex 1", "picture": "a.png", "audio": "q.wav", "text": "t"}) + "\n")
    [ex] = sc.load_manifest(m)
    assert ex.id == "ex-1"
    assert ex.pictures == [tmp_path / "a.png"]
    assert ex.audio == tmp_path / "q.wav"
    sc.validate(ex, "gemma")


def test_json_manifest_with_examples_key(tmp_path: Path) -> None:
    m = tmp_path / "m.json"
    m.write_text(json.dumps({"examples": [{"pictures": ["a.png", "b.png"], "chat": ["hi"]}]}))
    [ex] = sc.load_manifest(m)
    assert ex.id == "example-000"
    assert [p.name for p in ex.pictures] == ["a.png", "b.png"]
    assert ex.chat == ["hi"]


def test_duplicate_ids_are_refused(tmp_path: Path) -> None:
    m = tmp_path / "m.jsonl"
    m.write_text('{"id": "a", "picture": "x.png"}\n{"id": "a", "picture": "y.png"}\n')
    with pytest.raises(sc.SimError):
        sc.load_manifest(m)


def test_example_folder(tmp_path: Path) -> None:
    _touch(tmp_path / "2.jpg")
    _touch(tmp_path / "1.png")
    _touch(tmp_path / "voice.ogg")
    (tmp_path / "example.json").write_text(json.dumps({"id": "kettle", "text": "ref"}))
    ex = sc.load_example_dir(tmp_path)
    assert ex.id == "kettle"
    assert [p.name for p in ex.pictures] == ["1.png", "2.jpg"]
    assert ex.audio.name == "voice.ogg"


def test_validate_needs_clip_in_agent_modes_and_chat_in_chat_mode(tmp_path: Path) -> None:
    ex = sc.Example(id="e", pictures=[_touch(tmp_path / "a.png")])
    for mode in ("gemma", "prod", "chat"):
        with pytest.raises(sc.SimError):
            sc.validate(ex, mode)
    ex.chat = ["what is this?"]
    sc.validate(ex, "chat")


def test_picture_schedule() -> None:
    one = sc.Example(id="e", pictures=[Path("a")])
    assert sc.picture_schedule(one, 5.0) == [(0.0, 0)]
    two = sc.Example(id="e", pictures=[Path("a"), Path("b")])
    assert sc.picture_schedule(two, 6.0) == [(0.0, 0), (3.0, 1)]
    two.picture_seconds = [1.5]
    assert sc.picture_schedule(two, 6.0) == [(0.0, 0), (1.5, 1)]


def test_chat_steps_pair_messages_with_pictures() -> None:
    ex = sc.Example(id="e", pictures=[Path("a"), Path("b")], chat=["q1", "q2", "q3"])
    assert sc.chat_steps(ex) == [(0, "q1"), (1, "q2"), (1, "q3")]


def test_local_modes_refuse_remote_backends() -> None:
    for mode in ("gemma", "chat"):
        sc.check_mode_guard(mode, "http://127.0.0.1:8110", 1, allow_cloud=False, max_examples=3)
        with pytest.raises(sc.SimError):
            sc.check_mode_guard(mode, sc.PROD_BASE_URL, 1, allow_cloud=True, max_examples=3)


def test_prod_needs_flag_and_respects_max_examples() -> None:
    with pytest.raises(sc.SimError, match="allow-cloud-inference"):
        sc.check_mode_guard("prod", sc.PROD_BASE_URL, 1, allow_cloud=False, max_examples=3)
    with pytest.raises(sc.SimError, match="max-examples"):
        sc.check_mode_guard("prod", sc.PROD_BASE_URL, 4, allow_cloud=True, max_examples=3)
    notice = sc.check_mode_guard("prod", sc.PROD_BASE_URL, 2, allow_cloud=True, max_examples=3)
    assert "2 example(s)" in notice and "Cloud Inference" in notice


def test_prod_guard_runs_before_any_network(tmp_path: Path, capsys, monkeypatch) -> None:
    _touch(tmp_path / "a.png")
    _touch(tmp_path / "q.wav")
    m = tmp_path / "m.jsonl"
    m.write_text(json.dumps({"id": "e", "picture": "a.png", "audio": "q.wav"}) + "\n")

    def _no_run(*_a, **_k):
        raise AssertionError("must not run")

    monkeypatch.setattr(sc, "run_batch", _no_run)
    assert sc.main(["run", "--mode", "prod", "--manifest", str(m)]) == 2
    assert "allow-cloud-inference" in capsys.readouterr().err


def test_summarize_session_events() -> None:
    def ev(t, event):
        return {"t": t, "message": {"event": event}}

    events = [
        ev(1.0, {"conversationItemAdded": {"item": {"message": {
            "role": "ASSISTANT", "content": [{"text": "Hello, how can I help?"}]}}}}),
        ev(9.0, {"userInputTranscribed": {"transcript": "what is it", "isFinal": True}}),
        ev(9.1, {"conversationItemAdded": {"item": {"message": {
            "role": "USER", "content": [{"text": "what is it"}]}}}}),
        ev(10.0, {"agentStateChanged": {"oldState": "AS_THINKING", "newState": "AS_SPEAKING"}}),
        ev(14.0, {"conversationItemAdded": {"item": {"message": {
            "role": "ASSISTANT", "content": [{"text": "A red triangle."}]}}}}),
    ]
    s = sc.summarize_session_events(events, after=5.0)
    assert s["answers"] == [{"t": 14.0, "text": "A red triangle."}]
    assert s["user_text"] == "what is it"
    assert s["user_final_t"] == 9.0
    assert s["speaking_t"] == 10.0


def test_decode_session_message_roundtrip() -> None:
    from livekit.protocol.agent_pb import agent_session as agent_pb

    msg = agent_pb.AgentSessionMessage()
    msg.event.user_input_transcribed.transcript = "hello"
    msg.event.user_input_transcribed.is_final = True
    out = sc.decode_session_message(msg.SerializeToString())
    assert out["message"]["event"]["userInputTranscribed"]["transcript"] == "hello"
    assert "decode_error" in sc.decode_session_message(b"\xff\xff\xff")


def test_compare_runs(tmp_path: Path) -> None:
    for mode, answer in (("gemma", "A red triangle."), ("prod", "It is a triangle.")):
        d = tmp_path / mode / "ex1"
        d.mkdir(parents=True)
        (d / "result.json").write_text(json.dumps({
            "id": "ex1", "mode": mode, "ok": True, "answer_text": answer,
            "timings": {"answer_audio_after_clip_end_s": 1.5, "answer_text_after_clip_end_s": 4.0},
        }))
    cmp = sc.compare_runs([tmp_path / "gemma", tmp_path / "prod"])
    assert [r["mode"] for r in cmp["examples"][0]["runs"]] == ["gemma", "prod"]
    md = sc.compare_markdown(cmp)
    assert "A red triangle." in md and "It is a triangle." in md


def test_recorder_places_frames_on_timeline() -> None:
    rec = sc.Recorder(t0=0.0)
    frame = b"\x01\x00" * 480  # 10 ms at 48 kHz
    rec.chunks = [(0.01, frame), (1.01, frame)]
    pcm = rec.pcm()
    assert len(pcm) == int(1.01 * sc.SR) * 2
    assert pcm[:960] == frame



def test_share_checks_the_user() -> None:
    with pytest.raises(sc.SimError, match="no OS user"):
        sc.check_share_user("no-such-user-2421")
    with pytest.raises(sc.SimError, match="will not share"):
        sc.check_share_user("root")


def test_share_paths_stop_at_home(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    run = home / "rs-sim" / "results" / "r1"
    run.mkdir(parents=True)
    monkeypatch.setattr(sc.Path, "home", lambda: home)
    monkeypatch.setattr(sc, "check_share_user", lambda user: None)
    with pytest.raises(sc.SimError, match="not a result folder"):
        sc._share_paths(run, "x")
    (run / "run.json").write_text("{}")
    with pytest.raises(sc.SimError, match="not in the home folder"):
        sc._share_paths(tmp_path, "x")
    with pytest.raises(sc.SimError, match="not in the home folder"):
        sc._share_paths(home, "x")
    link = home / "link"
    link.symlink_to(run)
    with pytest.raises(sc.SimError, match="not a folder"):
        sc._share_paths(link, "x")
    got, parents = sc._share_paths(run, "x")
    assert got == run.resolve()
    assert parents == [run.parent.resolve(), run.parent.parent.resolve(), home.resolve()]


# ---------------------------------------------------------------- mode external (#2430)

def _ext_env(**over) -> dict[str, str]:
    env = {"LIVEKIT_URL": "ws://127.0.0.1:7890", "LIVEKIT_TOKEN": "tok.en.sig",
           "RS_ROOM": "call_sim-ext-1", "RS_PARTICIPANT_IDENTITY": "agent-ext-0001",
           "RS_TESTER_IDENTITY": "guest-abc", "RS_SESSION_ID": "run-1"}
    env.update(over)
    return env


def test_run_env_text_has_the_keys_in_order() -> None:
    text = sc.run_env_text(_ext_env())
    assert [line.split("=", 1)[0] for line in text.splitlines()] == list(sc.RUN_ENV_KEYS)
    assert "LIVEKIT_TOKEN=tok.en.sig\n" in text


def test_run_env_text_refuses_bad_values() -> None:
    with pytest.raises(sc.SimError, match="local server"):
        sc.run_env_text(_ext_env(LIVEKIT_URL="wss://x.livekit.cloud"))
    with pytest.raises(sc.SimError, match="bad value"):
        sc.run_env_text(_ext_env(RS_ROOM="call_a\nEVIL=1"))
    env = _ext_env()
    env.pop("RS_SESSION_ID")
    with pytest.raises(sc.SimError, match="exactly the keys"):
        sc.run_env_text(env)


def test_external_voice_token_grants_and_ttl() -> None:
    tok = sc.mint_external_token("key", "secret" * 6, "call_sim-ext-1", "agent-ext-0001", 900,
                                 "voice")
    c = sc.token_claims(tok)
    video = c["video"]
    assert c["sub"] == "agent-ext-0001"
    assert c["exp"] - c["nbf"] == 900
    assert video["room"] == "call_sim-ext-1"
    assert video["roomJoin"] and video["canSubscribe"] and video["canPublish"]
    assert video["canPublishData"]
    assert video["canPublishSources"] == ["microphone"]
    assert not video.get("roomAdmin") and not video.get("roomCreate")
    assert not video.get("roomList") and not video.get("roomRecord")
    assert not video.get("canUpdateOwnMetadata")
    assert not c.get("kind")  # no agent kind claim
    s = sc.claims_summary(tok)
    assert s["ttl_s"] == 900 and "sig" not in json.dumps(s)


def test_external_chat_token_has_the_vision_runner_grants() -> None:
    tok = sc.mint_external_token("key", "secret" * 6, "call_sim-ext-1", "agent-ext-0001", 900)
    c = sc.token_claims(tok)  # default agent_io: chat
    video = c["video"]
    assert c["exp"] - c["nbf"] == 900 and video["room"] == "call_sim-ext-1"
    assert video["roomJoin"] and video["canSubscribe"] and video["canPublishData"]
    assert video.get("canPublish") is not True
    assert "canPublishSources" not in video or not video["canPublishSources"]
    assert not video.get("roomAdmin") and not video.get("canUpdateOwnMetadata")
    assert not c.get("kind")
    # The same grants as scripts/vision-runner/run.py mint_token.
    true_grants = {k for k, v in video.items() if v is True}
    assert true_grants == {"roomJoin", "canSubscribe", "canPublishData"}
    with pytest.raises(sc.SimError, match="agent_io"):
        sc.mint_external_token("k", "s" * 32, "call_x-1", "agent-ext-1", 60, "video")


def test_external_chat_grants_equal_the_vision_runner(monkeypatch) -> None:
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "vision-runner" / "run.py"
    spec = importlib.util.spec_from_file_location("vision_runner_run", path)
    vr = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, vr)  # dataclasses need the module
    spec.loader.exec_module(vr)
    cfg = vr.ServerConfig("wss://example.invalid", "key", "secret" * 6)
    theirs = sc.token_claims(vr.mint_token(cfg, "call_x-1", "agent-vision-0001", 900))["video"]
    ours = sc.token_claims(sc.mint_external_token("key", "secret" * 6, "call_x-1",
                                                  "agent-ext-0001", 900, "chat"))["video"]
    assert ours == theirs


def test_external_token_refusals() -> None:
    for ttl in (0, 901, 3600):
        with pytest.raises(sc.SimError, match="ttl"):
            sc.mint_external_token("k", "s" * 32, "call_x-1", "agent-ext-1", ttl)
    with pytest.raises(sc.SimError, match="identity"):
        sc.mint_external_token("k", "s" * 32, "call_x-1", "agent", 60)
    with pytest.raises(sc.SimError, match="open-meeting"):
        sc.mint_external_token("k", "s" * 32, "rs_abc", "agent-ext-1", 60)


def test_mode_external_runs_one_example_only() -> None:
    sc.check_mode_guard("external", "http://127.0.0.1:8110", 1, allow_cloud=False, max_examples=3)
    for n in (0, 2):
        with pytest.raises(sc.SimError, match="exactly 1 example"):
            sc.check_mode_guard("external", "http://127.0.0.1:8110", n, allow_cloud=False,
                                max_examples=3)
    with pytest.raises(sc.SimError, match="local stack"):
        sc.check_mode_guard("external", sc.PROD_BASE_URL, 1, allow_cloud=True, max_examples=3)


def _manifest(tmp_path: Path, n: int) -> Path:
    _touch(tmp_path / "a.png")
    _touch(tmp_path / "q.wav")
    m = tmp_path / "m.jsonl"
    m.write_text("".join(json.dumps({"id": f"e{i}", "picture": "a.png", "audio": "q.wav"}) + "\n"
                         for i in range(n)))
    return m


def _no_run(*_a, **_k):
    raise AssertionError("must not run")


def test_main_refuses_two_examples_and_short_settle(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(sc, "run_batch", _no_run)
    m = _manifest(tmp_path, 2)
    assert sc.main(["run", "--mode", "external", "--agent-io", "voice", "--manifest", str(m),
                    "--no-gpu-hold"]) == 2
    assert "exactly 1 example" in capsys.readouterr().err
    assert sc.main(["run", "--mode", "external", "--agent-io", "voice", "--manifest", str(m),
                    "--only", "e0", "--no-gpu-hold", "--settle", "2"]) == 2
    assert "at least 3" in capsys.readouterr().err
    assert sc.main(["run", "--mode", "external", "--agent-io", "voice", "--manifest", str(m),
                    "--only", "e0", "--no-gpu-hold", "--token-ttl", "1200"]) == 2
    assert "token-ttl" in capsys.readouterr().err


def test_main_external_needs_chat_or_clip_by_agent_io(tmp_path: Path, capsys,
                                                       monkeypatch) -> None:
    monkeypatch.setattr(sc, "run_batch", _no_run)
    m = _manifest(tmp_path, 1)  # a voice clip, no chat messages
    assert sc.main(["run", "--mode", "external", "--manifest", str(m), "--no-gpu-hold"]) == 2
    assert "needs 'chat' messages" in capsys.readouterr().err
    c = tmp_path / "c.jsonl"
    c.write_text(json.dumps({"id": "c", "picture": "a.png", "chat": ["hi"]}) + "\n")
    assert sc.main(["run", "--mode", "external", "--agent-io", "voice", "--manifest", str(c),
                    "--no-gpu-hold"]) == 2
    assert "needs a voice clip" in capsys.readouterr().err


def test_main_refuses_external_without_hold(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(sc, "run_batch", _no_run)
    monkeypatch.setattr(sc, "check_share_user", lambda user: None)
    monkeypatch.setattr(sc, "read_stack_secrets", lambda: ("k", "s"))
    monkeypatch.setattr(sc, "hold_status", lambda: {
        "slot": True, "lease": False, "ok": False, "mem": "90G", "holder": None,
        "lease_until": None})
    folder = tmp_path / "run"
    folder.mkdir()
    m = _manifest(tmp_path, 1)
    assert sc.main(["run", "--mode", "external", "--agent-io", "voice", "--manifest", str(m),
                    "--run-env-dir", str(folder)]) == 2
    err = capsys.readouterr().err
    assert "lease NOT held" in err and "sim_call.py hold" in err
    assert not (folder / "run.env").exists()


def _acl_folder(tmp_path: Path, user: str) -> Path:
    """A folder like ~/rs-sim/arnab-run: mode 700, u:USER:r-x, default u:USER:r--."""
    folder = tmp_path / "arnab-run"
    folder.mkdir(mode=0o700)
    subprocess.run(["setfacl", "-m", f"u:{user}:rx,d:u:{user}:r,d:g::-,d:o::-", str(folder)],
                   check=True)
    return folder


def _other_user() -> str | None:
    import pwd

    if not shutil.which("setfacl"):
        return None
    for name in (sc.DEFAULT_RUN_ENV_USER, "nobody"):
        try:
            if pwd.getpwnam(name).pw_uid not in (0, os.getuid()):
                return name
        except KeyError:
            continue
    return None


def test_write_run_env_mode_acl_and_atomic(tmp_path: Path) -> None:
    user = _other_user()
    if user is None:
        pytest.skip("needs setfacl and another OS user")
    folder = _acl_folder(tmp_path, user)
    before = sc.acl_entries(folder)
    path = sc.write_run_env(folder, _ext_env(), user)
    assert path == folder / "run.env"
    assert path.read_text() == sc.run_env_text(_ext_env())
    acl = sc.acl_entries(path)
    assert acl["user::"] == "rw-" and acl[f"user:{user}"] == "r--" and acl["mask::"] == "r--"
    assert acl["group::"] == "---" and acl["other::"] == "---"
    # The group bits of the mode show the ACL mask (r); owner rw; other nothing.
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & 0o700 == 0o600 and mode & 0o007 == 0 and mode & 0o030 == 0
    assert sc.acl_entries(folder) == before  # the folder ACL stays as it is
    assert [p.name for p in folder.iterdir()] == ["run.env"]  # no temp file left
    sc.check_run_env_acl(path, user)
    assert sc.remove_run_env(path) and not path.exists()
    assert not sc.remove_run_env(path)


def test_check_run_env_acl_refusals(monkeypatch) -> None:
    good = {"user::": "rw-", "user:arnab": "r--", "group::": "---", "mask::": "r--",
            "other::": "---"}
    for change in ({"group::": "r--"}, {"other::": "r--"}, {"mask::": "---"},
                   {"user:arnab": "rw-", "mask::": "rw-"}, {"user:eve": "r--"}):
        monkeypatch.setattr(sc, "acl_entries", lambda _p, c=change: {**good, **c})
        with pytest.raises(sc.SimError, match="bad ACL"):
            sc.check_run_env_acl(Path("x"), "arnab")
    monkeypatch.setattr(sc, "acl_entries", lambda _p: good)
    sc.check_run_env_acl(Path("x"), "arnab")


def test_write_run_env_removes_temp_file_on_acl_error(tmp_path: Path, monkeypatch) -> None:
    def bad(*_a):
        raise sc.SimError("setfacl failed")

    monkeypatch.setattr(sc, "_setfacl", bad)
    with pytest.raises(sc.SimError):
        sc.write_run_env(tmp_path, _ext_env(), "arnab")
    assert list(tmp_path.iterdir()) == []


# A fake LiveKit room: the external agent "joins" when run.env exists (it reads
# RS_PARTICIPANT_IDENTITY from the file, as the real agent would).

class _P:
    def __init__(self, identity: str) -> None:
        self.identity = identity
        self.kind = 0


class _FakeLocal:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def publish_data(self, payload, **kw) -> None:
        self.sent.append({"payload": json.loads(payload), **kw})


class _FakeRoom:
    agent_joins = True
    last: _FakeRoom | None = None

    def __init__(self, run_env: Path) -> None:
        self.run_env = run_env
        self.local_participant = _FakeLocal()
        _FakeRoom.last = self

    def on(self, _name):
        return lambda f: f

    def register_text_stream_handler(self, *_a) -> None:
        pass

    def register_byte_stream_handler(self, *_a) -> None:
        pass

    async def connect(self, *_a) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    @property
    def remote_participants(self) -> dict:
        if self.agent_joins and self.run_env.exists():
            env = dict(line.split("=", 1) for line in self.run_env.read_text().splitlines())
            ident = env["RS_PARTICIPANT_IDENTITY"]
            return {ident: _P(ident)}
        return {}


class _Fake:
    def __init__(self, *_a, **_k) -> None:
        self.switches: list = []
        self.index = 0

    async def publish(self, _room) -> None:
        pass

    def show(self, *_a) -> None:
        pass

    async def aclose(self) -> None:
        pass


def _external_setup(tmp_path: Path, monkeypatch, play):
    from livekit import rtc

    folder = tmp_path / "run"
    folder.mkdir()
    monkeypatch.setattr(rtc, "Room", lambda: _FakeRoom(folder / "run.env"))
    monkeypatch.setattr(sc, "decode_audio", lambda _p: b"\0\0" * 4800)
    monkeypatch.setattr(sc, "Camera", _Fake)
    mic = type("Mic", (_Fake,), {"play": play})
    monkeypatch.setattr(sc, "Microphone", mic)
    monkeypatch.setattr(sc, "Backend", lambda _u: type("B", (), {"aclose": _Fake.aclose})())
    monkeypatch.setattr(sc, "read_stack_secrets", lambda: ("key", "secret" * 6))
    monkeypatch.setattr(sc, "_setfacl", lambda *_a: None)
    monkeypatch.setattr(sc, "check_run_env_acl", lambda *_a: None)
    seen: dict = {}

    async def join(room, backend, opt, result, now) -> None:
        result.update(call="sim-ext-1", alias="a", identity="guest-abc", room="call_sim-ext-1",
                      livekit_url="ws://127.0.0.1:7890", t_connected=now())

    monkeypatch.setattr(sc, "join_external", join)
    opt = sc.RunOptions(mode="external", base_url=sc.LOCAL_BASE_URL, out=tmp_path / "out",
                        write=False, run_env_dir=folder, gpu_hold=False, settle_s=0.0,
                        agent_io="voice", hold_s=0.0, reply_timeout_s=0.5,
                        greeting_wait_s=0.0, max_answer_s=0.2, transcript_grace_s=0.0,
                        agent_wait_s=1.0)
    ex = sc.Example(id="e", pictures=[tmp_path / "a.png"], audio=tmp_path / "q.wav")
    return folder, opt, ex, seen


def test_external_run_writes_then_deletes_run_env(tmp_path: Path, monkeypatch) -> None:
    seen: dict = {}

    async def play(self, _pcm) -> None:
        f = tmp_path / "run" / "run.env"
        seen["during"] = f.read_text() if f.exists() else None

    folder, opt, ex, _ = _external_setup(tmp_path, monkeypatch, play)
    res = asyncio.run(sc.run_agent_example(ex, opt))
    assert "error" not in res, res.get("error")
    assert seen["during"] and "LIVEKIT_TOKEN=" in seen["during"]
    token = dict(line.split("=", 1) for line in seen["during"].splitlines())["LIVEKIT_TOKEN"]
    assert token not in json.dumps(res)  # the token is not in the results
    assert res["agent_joined"] and res["run_env_removed"] is True
    assert not (folder / "run.env").exists()


def test_external_run_deletes_run_env_on_ctrl_c(tmp_path: Path, monkeypatch) -> None:
    async def play(self, _pcm) -> None:
        raise asyncio.CancelledError  # what Ctrl-C does to the asyncio.run task

    folder, opt, ex, _ = _external_setup(tmp_path, monkeypatch, play)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sc.run_agent_example(ex, opt))
    assert not (folder / "run.env").exists()


def test_external_run_deletes_run_env_when_no_agent_joins(tmp_path: Path, monkeypatch) -> None:
    async def play(self, _pcm) -> None:
        raise AssertionError("must not play")

    folder, opt, ex, _ = _external_setup(tmp_path, monkeypatch, play)
    monkeypatch.setattr(_FakeRoom, "agent_joins", False)
    res = asyncio.run(sc.run_agent_example(ex, opt))
    assert "did not join" in res["error"]
    assert not res["ok"] and not (folder / "run.env").exists()


def test_external_chat_run_sends_chat_to_the_agent_and_deletes_run_env(
        tmp_path: Path, monkeypatch) -> None:
    async def play(self, _pcm) -> None:
        raise AssertionError("chat flow has no microphone")

    folder, opt, ex, _ = _external_setup(tmp_path, monkeypatch, play)
    opt.agent_io = "chat"
    ex.chat = ["What do you see?", "And now?"]
    ex.pictures = [tmp_path / "a.png", tmp_path / "b.png"]
    seen: dict = {}
    real = sc.mint_external_token

    def mint(*a):
        tok = real(*a)
        seen["video"] = sc.token_claims(tok)["video"]
        return tok

    monkeypatch.setattr(sc, "mint_external_token", mint)
    res = asyncio.run(sc.run_chat_example(ex, opt))
    assert "error" not in res, res.get("error")
    assert res["mode"] == "external" and res["agent_io"] == "chat"
    assert seen["video"].get("canPublish") is not True
    sent = _FakeRoom.last.local_participant.sent
    assert [m["payload"]["text"] for m in sent] == ex.chat
    assert all(m["destination_identities"] == [res["external_identity"]] for m in sent)
    assert all(m["topic"] == sc.CHAT_TOPIC for m in sent)
    assert not res["ok"]  # the fake agent does not reply
    assert res["run_env_removed"] is True and not (folder / "run.env").exists()


def test_external_handover_refuses_without_hold(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sc, "hold_status", lambda: {
        "slot": False, "lease": True, "ok": False, "mem": None, "holder": "x",
        "lease_until": 1e10})
    opt = sc.RunOptions(mode="external", base_url=sc.LOCAL_BASE_URL, out=tmp_path,
                        run_env_dir=tmp_path, gpu_hold=True)
    result = {"room": "call_x-1", "identity": "guest-1", "livekit_url": "ws://127.0.0.1:7890"}
    with pytest.raises(sc.SimError, match="slot NOT held"):
        asyncio.run(sc.external_handover(None, opt, result, lambda: 0.0))
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------- GPU hold (#2430)


def test_hold_argv_is_a_heavy_placeholder_without_time_limit() -> None:
    argv = sc.hold_argv("90G")
    assert argv[:5] == ["systemd-run", "--user", "--unit", sc.HOLD_UNIT, "--collect"]
    assert "--expand-environment=no" in argv
    i = argv.index("heavy")
    assert argv[i:i + 6] == ["heavy", "--class", "gpu", "--mem", "90G", "--"]
    assert "exec sleep infinity" in argv[i + 8]
    for bad in ("90", "90GB", "-1G", "90G; rm"):
        with pytest.raises(sc.SimError):
            sc.hold_argv(bad)


class _Cmds:
    """Fake subprocess for systemctl and wl."""

    def __init__(self, active: set[str], lease_holder: str | None) -> None:
        self.active = active
        self.lease_holder = lease_holder
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        out, rc = "", 0
        if argv[:3] == ["systemctl", "--user", "is-active"]:
            rc = 0 if argv[-1] in self.active else 3
        elif argv[:2] == ["wl", "lease-check"]:
            out = (f"{sc.GPU_LEASE}: {self.lease_holder} until 12-28 12:00 [user-test], "
                   "no yield request") if self.lease_holder else f"{sc.GPU_LEASE} is free"
        elif argv[:2] == ["wl", "lease"]:
            out = f"leased {sc.GPU_LEASE}"
        return subprocess.CompletedProcess(argv, rc, out, "")


def _hold_env(tmp_path: Path, monkeypatch, cmds: _Cmds, state: dict | None) -> None:
    monkeypatch.setattr(sc, "HOLD_DIR", tmp_path / "gpu-hold")
    monkeypatch.setattr(sc, "_cmd", cmds)
    (tmp_path / "gpu-hold").mkdir()
    (tmp_path / "gpu-hold" / "slot").write_text("heavy-gpu-123")
    if state is not None:
        (tmp_path / "gpu-hold" / "hold.json").write_text(json.dumps(state))


def test_hold_status_needs_slot_and_our_lease(tmp_path: Path, monkeypatch) -> None:
    import time

    state = {"mem": "90G", "holder": "me@host", "wl_as": None, "lease_until": time.time() + 600}
    cmds = _Cmds({sc.HOLD_UNIT, "heavy-gpu-123.scope"}, "me@host")
    _hold_env(tmp_path, monkeypatch, cmds, state)
    st = sc.hold_status()
    assert st["ok"]
    line = sc.status_line(st)
    assert line.startswith("slot and lease held") and "UTC" in line and "no expiry" in line
    cmds.lease_holder = "someone-else@host"
    assert not sc.hold_status()["ok"]
    cmds.lease_holder = "me@host"
    cmds.active = {sc.HOLD_UNIT}  # the heavy scope is gone (still waiting or stopped)
    st = sc.hold_status()
    assert not st["slot"] and st["lease"] and not st["ok"]
    with pytest.raises(sc.SimError, match="slot NOT held"):
        sc.check_hold_active()


def test_hold_renew_and_release(tmp_path: Path, monkeypatch, capsys) -> None:
    import time

    state = {"mem": "1G", "holder": "me@host", "wl_as": "me@host", "lease_until": time.time()}
    cmds = _Cmds({sc.HOLD_UNIT, "heavy-gpu-123.scope"}, "me@host")
    _hold_env(tmp_path, monkeypatch, cmds, state)
    sc.hold_renew()
    lease = next(c for c in cmds.calls if c[:2] == ["wl", "lease"])
    assert lease[lease.index("--ttl") + 1] == str(sc.GPU_LEASE_TTL_S)
    assert lease[lease.index("--prio") + 1] == "user-test" and lease[-2:] == ["--as", "me@host"]
    assert sc.load_hold_state()["lease_until"] > time.time() + 3 * 3600 - 60
    assert "renewed until" in capsys.readouterr().out
    sc.hold_release()
    assert ["wl", "unlease", sc.GPU_LEASE, "--as", "me@host"] in cmds.calls
    assert ["systemctl", "--user", "stop", sc.HOLD_UNIT] in cmds.calls
    assert sc.load_hold_state() is None and not (tmp_path / "gpu-hold" / "slot").exists()


def test_release_leaves_a_lease_of_another_holder(tmp_path: Path, monkeypatch) -> None:
    cmds = _Cmds({sc.HOLD_UNIT}, "other@host")
    _hold_env(tmp_path, monkeypatch, cmds, {"holder": "me@host", "wl_as": None})
    sc.hold_release()
    assert not any(c[:2] == ["wl", "unlease"] for c in cmds.calls)
    assert ["systemctl", "--user", "stop", sc.HOLD_UNIT] in cmds.calls


def test_a_production_call_has_a_limit_of_60_seconds():
    assert sc.max_call_s("prod", None) == 60
    assert sc.max_call_s("prod", 300) == 60
    assert sc.max_call_s("prod", 30) == 30
    assert sc.max_call_s("gemma", None) is None


def test_end_session_tries_again():
    class FakeBackend:
        def __init__(self, failures):
            self.failures, self.calls = failures, 0

        async def call(self, method, path, **kw):
            self.calls += 1
            if self.calls <= self.failures:
                raise sc.SimError("HTTP 502")

    creds = {"session_id": "s", "token": "t"}
    assert asyncio.run(sc.end_session(FakeBackend(1), creds)) is True

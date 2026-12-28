"""Unit tests for scripts/sim-call/sim_call.py (#2417). No network, no media."""

from __future__ import annotations

import json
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

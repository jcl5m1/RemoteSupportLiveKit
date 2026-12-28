"""Unit tests for the vision runner (#2414). No network, no docker, no GPU.

Run: backend/.venv/bin/python -m pytest -q scripts/vision-runner
"""

from __future__ import annotations

import importlib.util
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from livekit import api

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("vision_runner", HERE / "run.py")
run = importlib.util.module_from_spec(_spec)
sys.modules["vision_runner"] = run
_spec.loader.exec_module(run)

CFG = run.ServerConfig("wss://example.livekit.cloud", "devkey", "s" * 40)
ROOM = "call_abc123"


def guest(name="vision-1234", identity="guest-vision-1234-0a1b2c3d", **kw):
    return SimpleNamespace(
        name=name,
        identity=identity,
        kind=kw.get("kind", api.ParticipantInfo.Kind.STANDARD),
        state=kw.get("state", api.ParticipantInfo.State.ACTIVE),
    )


# ---------------------------------------------------------------- config


def test_env_file_parse_and_env_wins(tmp_path):
    f = tmp_path / ".env"
    f.write_text(
        "# comment\nLIVEKIT_URL=wss://a.livekit.cloud\n"
        "export LIVEKIT_API_KEY='k1'\nLIVEKIT_API_SECRET=\"s1\"  \nOTHER=x # note\n"
    )
    cfg = run.load_server_config(f, environ={})
    assert (cfg.url, cfg.api_key, cfg.api_secret) == ("wss://a.livekit.cloud", "k1", "s1")
    cfg = run.load_server_config(f, environ={"LIVEKIT_API_KEY": "k2"})
    assert cfg.api_key == "k2"
    assert "s1" not in repr(cfg) and "k2" not in repr(cfg)


def test_env_missing_and_bad_url(tmp_path):
    with pytest.raises(run.RunnerError, match="missing"):
        run.load_server_config(tmp_path / "none", environ={})
    with pytest.raises(run.RunnerError, match="wss"):
        run.load_server_config(
            tmp_path / "none",
            environ={"LIVEKIT_URL": "http://x", "LIVEKIT_API_KEY": "k",
                     "LIVEKIT_API_SECRET": "s"},
        )


def test_room_for_call_code_matches_backend():
    assert run.room_for(None, " ABC-123 ") == "call_abc-123"
    assert run.room_for("call_team-7", None) == "call_team-7"
    for bad in ("rs_1234", "call_A", "call_-x-", "x"):
        with pytest.raises(run.RunnerError):
            run.room_for(bad, None)
    with pytest.raises(run.RunnerError):
        run.room_for(None, "a")
    with pytest.raises(run.RunnerError):
        run.room_for("call_abc", "abc")


# ---------------------------------------------------------------- tester


def test_select_tester_ok():
    assert run.select_tester([guest()], "vision-1234") == "guest-vision-1234-0a1b2c3d"


@pytest.mark.parametrize(
    "people,msg",
    [
        ([], "exactly one"),
        ([guest(), guest(identity="guest-b")], "exactly one"),
        ([guest(name="other")], "alias"),
        ([guest(kind=api.ParticipantInfo.Kind.AGENT)], "standard"),
        ([guest(state=api.ParticipantInfo.State.JOINING)], "active"),
        ([guest(identity="caller-12345678")], "guest"),
    ],
)
def test_select_tester_refusals(people, msg):
    with pytest.raises(run.RunnerError, match=msg):
        run.select_tester(people, "vision-1234")


def test_find_tester_waits_then_finds():
    calls = iter([[], [guest()]])
    got = run.find_tester(CFG, ROOM, "vision-1234", wait_s=60,
                          lister=lambda: next(calls), sleep=lambda s: None)
    assert got.startswith("guest-")


def test_find_tester_hides_api_errors():
    def boom():
        raise RuntimeError("secret detail https://key@host")

    with pytest.raises(run.RunnerError) as exc:
        run.find_tester(CFG, ROOM, "a", lister=boom)
    assert "secret" not in str(exc.value) and "RuntimeError" in str(exc.value)


def test_missing_room_is_a_wait_reason(monkeypatch):
    class NotFound(Exception):
        code = "not_found"

    class FakeRoom:
        async def list_participants(self, req):
            raise NotFound()

    class FakeAPI:
        def __init__(self, *a, **kw):
            self.room = FakeRoom()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

    monkeypatch.setattr(api, "LiveKitAPI", FakeAPI)
    with pytest.raises(run.RunnerError, match="does not exist"):
        run.find_tester(CFG, ROOM, "a")


def test_list_participants_uses_server_api(monkeypatch):
    seen = {}

    class FakeRoom:
        async def list_participants(self, req):
            seen["room"] = req.room
            return SimpleNamespace(participants=[guest()])

    class FakeAPI:
        def __init__(self, url, key, secret, session=None):
            seen["url"] = url
            self.room = FakeRoom()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

    monkeypatch.setattr(api, "LiveKitAPI", FakeAPI)
    got = run.find_tester(CFG, ROOM, "vision-1234")
    assert got == "guest-vision-1234-0a1b2c3d"
    assert seen == {"url": CFG.url, "room": ROOM}


# ---------------------------------------------------------------- token


def test_token_claims_fit_launcher_rules():
    identity = run.new_identity()
    assert identity.startswith("agent-vision-") and identity != "agent"
    token = run.mint_token(CFG, ROOM, identity)
    c = run.token_claims(token)
    now = time.time()
    assert c["sub"] == identity
    assert c["name"] == run.DISPLAY_NAME
    assert "kind" not in c
    assert now < c["exp"] <= now + 15 * 60
    v = c["video"]
    assert v["room"] == ROOM
    assert v["roomJoin"] is True and v["canSubscribe"] is True
    assert v["canPublishData"] is True and v["canPublish"] is False
    for k in ("agent", "roomAdmin", "roomList", "roomCreate", "roomRecord",
              "ingressAdmin", "hidden", "recorder", "canUpdateOwnMetadata"):
        assert v.get(k, False) is False
    assert v.get("canPublishSources", []) == []
    # Same allowed claim set as agent/agent/vision_ci.py (CLAIMS) on PR 1.
    assert set(c) <= {"sub", "exp", "iss", "nbf", "iat", "jti", "aud", "video",
                      "name", "metadata", "attributes"}
    # The server can verify it with the same key.
    api.TokenVerifier(CFG.api_key, CFG.api_secret).verify(token)


def test_mint_refuses_bad_ttl_and_identity():
    with pytest.raises(run.RunnerError):
        run.mint_token(CFG, ROOM, run.new_identity(), ttl_s=901)
    with pytest.raises(run.RunnerError):
        run.mint_token(CFG, ROOM, "agent")


def test_mint_command_prints_no_token(tmp_path, capsys, monkeypatch):
    out = tmp_path / "vision.env"
    args = run.build_parser().parse_args(
        ["mint", "--call", "abc123", "--tester", "guest-x-1", "--env-out", str(out)])
    assert run.cmd_mint(args, CFG) == 0
    text = capsys.readouterr()
    env = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert tuple(env) == run.CONTAINER_ENV
    assert env["LIVEKIT_TOKEN"] not in text.out + text.err
    assert CFG.api_secret not in text.out + text.err
    assert env["RS_SESSION_ID"].startswith("run-")
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        run.cmd_mint(args, CFG)


# ---------------------------------------------------------------- docker


def test_docker_command_flags(tmp_path):
    cmd = run.docker_command("img:1", tmp_path, 80, "r1", "heavy-gpu-llm-1")
    joined = " ".join(cmd)
    assert cmd[:2] == ["docker", "run"] and cmd[-1] == "img:1"
    assert "--network rs-vision" in joined
    assert "--read-only" in cmd and "--memory 80g" in joined
    assert "--label heavy.unit=heavy-gpu-llm-1" in joined
    assert f"src={tmp_path},dst=/model,readonly" in joined
    assert "-p" not in cmd and "--publish" not in cmd and "host" not in cmd
    envs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--env"]
    assert tuple(envs) == run.CONTAINER_ENV
    assert all("=" not in e for e in envs)  # values never in argv


def _start(tmp_path, monkeypatch, extra=()):
    monkeypatch.setattr(run, "find_tester",
                        lambda cfg, room, alias, wait_s: "guest-vision-1234-0a1b2c3d")
    argv = ["start", "--call", "abc123", "--alias", "vision-1234",
            "--image", "img:1", "--model-dir", str(tmp_path), *extra]
    args = run.build_parser().parse_args(argv)
    args.argv = argv
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0)

    return run.cmd_start(args, CFG, run=fake_run), calls


def test_start_reexecs_under_heavy(tmp_path, monkeypatch):
    monkeypatch.delenv("HEAVY_UNIT", raising=False)
    rc, calls = _start(tmp_path, monkeypatch)
    assert rc == 0 and len(calls) == 1
    cmd = calls[0][0]
    assert cmd[1:5] == ["--class", "gpu-llm", "--mem", "80G"]
    assert "start" in cmd and "env" not in calls[0][1]


def test_start_under_heavy_runs_docker_with_env(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HEAVY_UNIT", "heavy-gpu-llm-42")
    rc, calls = _start(tmp_path, monkeypatch)
    assert rc == 0
    docker_cmd, kw = calls[-1]
    assert docker_cmd[:2] == ["docker", "run"]
    assert "heavy.unit=heavy-gpu-llm-42" in docker_cmd
    env = kw["env"]
    token = env["LIVEKIT_TOKEN"]
    assert env["RS_TESTER_IDENTITY"] == "guest-vision-1234-0a1b2c3d"
    assert env["RS_ROOM"] == "call_abc123" and env["MODEL_DIR"] == "/model"
    assert "LIVEKIT_API_SECRET" not in env and "LIVEKIT_API_KEY" not in env
    assert token not in " ".join(docker_cmd)
    text = capsys.readouterr()
    assert token not in text.out + text.err and CFG.api_secret not in text.err


def test_start_dry_run_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("HEAVY_UNIT", raising=False)
    rc, calls = _start(tmp_path, monkeypatch, ["--dry-run"])
    assert rc == 0 and calls == []

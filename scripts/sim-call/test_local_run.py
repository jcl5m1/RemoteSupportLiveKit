import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import local_run
import sim_call

LK = """port: 7890
bind_addresses: ["127.0.0.1"]
rtc:
  use_external_ip: false
  stun_servers: ["127.0.0.1:3478"]
webhook:
  urls: ["http://127.0.0.1:8110/v1/webhooks/livekit"]
"""
BACKEND = {
    "LIVEKIT_URL": "ws://127.0.0.1:7890", "LOCAL_STORAGE_URL": "http://127.0.0.1:8110",
    "LOCAL_STORAGE_DIR": "/x", "GCP_CREDENTIALS_B64": "",
    "DATABASE_URL": "postgresql+asyncpg://rs:p@127.0.0.1:5442/remote_support",
}
AGENT = {
    "LIVEKIT_URL": "ws://127.0.0.1:7890", "BACKEND_URL": "http://127.0.0.1:8110",
    "LOCAL_STT_URL": "http://127.0.0.1:8410", "LOCAL_TTS_URL": "http://127.0.0.1:8410",
    "STT_MODEL": "local:whisper:en", "SUPPORT_STT_MODEL": "local:whisper:en",
    "TTS_MODEL": "local:kokoro:x", "USE_DUMMY_TTS": "false", "TURN_DETECTOR_VERSION": "v1-mini",
}
LLM = {"LLM_MODEL": "local:m", "LOCAL_LLM_URL": "http://127.0.0.1:8411/v1"}


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    monkeypatch.setattr(local_run, "_cwd_env_file", lambda service: [])


def _write(stack: Path, lk=LK, **over):
    (stack / "logs").mkdir(exist_ok=True)
    (stack / "livekit.yaml").write_text(lk)
    for name, env in (("backend", BACKEND), ("agent", AGENT), ("llm-agent", LLM)):
        env = {k: over.get(f"{name}:{k}", v) for k, v in env.items()}
        (stack / f"{name}.env").write_text(
            "".join(f"{k}={v}\n" for k, v in env.items() if v is not None))
    return {"backend": BACKEND, "agent": AGENT | LLM}


def test_local_stack_is_accepted(tmp_path):
    env = _write(tmp_path)
    local_run.check_local_stack(tmp_path, agent=True, running_env=env.get)


@pytest.mark.parametrize("key,value", [
    ("agent:LIVEKIT_URL", "wss://x.livekit.cloud"),
    ("agent:STT_MODEL", "deepgram/nova-3:en"),
    ("agent:SUPPORT_STT_MODEL", None),  # missing: the default is a cloud model
    ("agent:TTS_MODEL", "deepgram/aura-2:athena"),
    ("agent:LOCAL_STT_URL", "http://100.87.240.10:8400"),
    ("agent:TURN_DETECTOR_VERSION", "auto"),
    ("agent:TURN_DETECTOR_VERSION", None),
    ("llm-agent:LLM_MODEL", "moonshotai/kimi-k2.6"),
    ("llm-agent:LOCAL_LLM_URL", "http://127.0.0.1.example.com/v1"),
    ("backend:LIVEKIT_URL", "wss://x.livekit.cloud"),
    ("backend:LOCAL_STORAGE_DIR", None),
    ("backend:GCP_CREDENTIALS_B64", "abc"),
    ("backend:DATABASE_URL", "postgresql://rs:p@db.example.com/x"),
])
def test_a_setting_that_is_not_local_stops_the_run(tmp_path, key, value):
    env = _write(tmp_path, **{key: value})
    with pytest.raises(local_run.LocalRunError, match=key.split(":")[1]):
        local_run.check_local_stack(tmp_path, agent=True, running_env=env.get)


@pytest.mark.parametrize("old,new", [
    ("http://127.0.0.1:8110/v1", "https://remote.example.com/v1"),
    ('stun_servers: ["127.0.0.1:3478"]', 'stun_servers: ["stun.l.google.com:19302"]'),
    ('  stun_servers: ["127.0.0.1:3478"]\n', ""),
    ('bind_addresses: ["127.0.0.1"]', 'bind_addresses: ["0.0.0.0"]'),
])
def test_livekit_config_must_be_local(tmp_path, old, new):
    env = _write(tmp_path, lk=LK.replace(old, new))
    with pytest.raises(local_run.LocalRunError, match="livekit.yaml"):
        local_run.check_local_stack(tmp_path, agent=False, running_env=env.get)


def test_the_running_process_is_checked_too(tmp_path):
    env = _write(tmp_path)
    env["agent"] = env["agent"] | {"LIVEKIT_URL": "wss://x.livekit.cloud"}
    with pytest.raises(local_run.LocalRunError, match="running agent: LIVEKIT_URL"):
        local_run.check_local_stack(tmp_path, agent=True, running_env=env.get)
    local_run.check_local_stack(tmp_path, agent=False, running_env=env.get)  # external mode
    with pytest.raises(local_run.LocalRunError, match="does not run"):
        local_run.check_local_stack(tmp_path, agent=False, running_env={}.get)


def test_logs_of_the_run_move_to_the_run_folder(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    log = logs / "agent.log"
    log.write_text("before\n")
    with log.open("a") as service:
        marks = local_run.log_marks(tmp_path)
        service.write("private words\n")
        service.flush()
        local_run.move_logs(tmp_path, marks, tmp_path / "out")
        service.write("after\n")
    assert log.read_text() == "before\nafter\n"
    moved = tmp_path / "out/logs/agent.log"
    assert moved.read_text() == "private words\n"
    assert oct(moved.stat().st_mode)[-3:] == "600"


SID = "11111111-2222-4333-8444-555555555555"


def _run_folder(tmp_path, **res):
    run = tmp_path / "run"
    (run / "ex").mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"mode": res.pop("mode", "gemma")}))
    (run / "ex/result.json").write_text(json.dumps(res))
    return run


def test_delete_removes_every_part(tmp_path, monkeypatch):
    _write(tmp_path)
    (tmp_path / "logs/agent.log").write_text("private")
    for p in (f"sessions/{SID}", "calls/demo-42", "calls/other"):
        (tmp_path / "storage/b" / p).mkdir(parents=True)
    run = _run_folder(tmp_path, session_id=SID, room="call_demo-42")
    sql = []
    monkeypatch.setattr(local_run, "_psql", lambda q: sql.append(q) or "")
    monkeypatch.setattr(local_run, "_container_exists", lambda n: False)
    local_run.delete_run(run, tmp_path, lambda r: ["arnab"])
    assert not run.exists() and (tmp_path / "logs/agent.log").read_text() == ""
    assert [p.name for p in (tmp_path / "storage/b").glob("*/*")] == ["other"]
    assert SID in sql[0] and "demo-42" in sql[0]


@pytest.mark.parametrize("res", [{"session_id": "x'; DROP TABLE sessions; --"}, {"mode": "prod"}])
def test_delete_refuses_bad_ids_and_production_runs(tmp_path, monkeypatch, res):
    monkeypatch.setattr(local_run, "_container_exists", lambda n: False)
    monkeypatch.setattr(local_run, "_psql", lambda q: pytest.fail("no SQL expected"))
    run = _run_folder(tmp_path, **res)
    with pytest.raises((local_run.LocalRunError, ValueError)):
        local_run.delete_run(run, tmp_path, lambda r: [])
    assert run.exists()


def test_delete_needs_yes(tmp_path, capsys):
    assert sim_call.main(["delete", str(_run_folder(tmp_path))]) == 2
    assert "--yes" in capsys.readouterr().err


def test_ids_come_from_results_only(tmp_path):
    run = _run_folder(tmp_path, session_id=SID, room="call_../../x")
    assert local_run.run_ids(run) == ([SID], [])


def test_shell_script_is_valid():
    script = Path(__file__).with_name("stack.sh")
    assert subprocess.run(["bash", "-n", os.fspath(script)], check=False).returncode == 0

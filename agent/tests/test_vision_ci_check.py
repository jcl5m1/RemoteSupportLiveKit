"""Offline checkout of the listener-free check contract; no GPU or credentials."""

import asyncio
import os
import socket
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from agent import vision_ci as ci
from agent import vision_ci_model as child_model
from agent import vision_core as core
from agent import vision_model


def no_room_env(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("LIVEKIT_", "RS_")):
            monkeypatch.delenv(key)


def forbid_room_or_listener(monkeypatch):
    room = Mock(side_effect=AssertionError("must not construct a Room"))
    join = AsyncMock(side_effect=AssertionError("must not join"))
    monkeypatch.setattr(ci.rtc, "Room", room)
    monkeypatch.setattr(ci, "join", join)
    monkeypatch.setattr(ci, "start_model", AsyncMock(side_effect=AssertionError("room worker")))
    monkeypatch.setattr(socket.socket, "bind", Mock(side_effect=AssertionError("listener")))


@pytest.mark.parametrize("key", [*(k for k in ci.REQUIRED if k != "MODEL_DIR"), "LIVEKIT_API_KEY"])
@pytest.mark.parametrize("value", ["", "synthetic-room-secret"])
def test_check_refuses_presence_of_room_inputs(tmp_path, monkeypatch, caplog, capsys, key, value):
    no_room_env(monkeypatch)
    monkeypatch.setenv("MODEL_DIR", str(tmp_path))
    monkeypatch.setenv(key, value)
    run = AsyncMock()
    monkeypatch.setattr(ci, "check_interruptible", run)
    assert ci.check_main() == 1
    assert caplog.messages == ["model_check_failed reason=room_inputs_present"]
    assert not capsys.readouterr().out
    run.assert_not_awaited()


@pytest.mark.parametrize("model_dir", [None, "", "relative/model"])
def test_check_requires_absolute_model_dir(monkeypatch, caplog, model_dir):
    no_room_env(monkeypatch)
    monkeypatch.delenv("MODEL_DIR", raising=False)
    if model_dir is not None:
        monkeypatch.setenv("MODEL_DIR", model_dir)
    run = AsyncMock()
    monkeypatch.setattr(ci, "check_interruptible", run)
    assert ci.check_main() == 1
    assert caplog.messages == ["model_check_failed reason=invalid_model_dir"]
    run.assert_not_awaited()


@pytest.mark.parametrize("result", [None, "child_failed", "timeout", "warmup_unconfirmed"])
def test_cli_check_result_is_fixed_and_room_mode_is_not_called(
    tmp_path, monkeypatch, caplog, capsys, result
):
    no_room_env(monkeypatch)
    forbid_room_or_listener(monkeypatch)
    monkeypatch.setenv("MODEL_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["vision_ci", "--check"])
    check = AsyncMock(return_value=result)
    room = AsyncMock(side_effect=AssertionError("room mode"))
    monkeypatch.setattr(ci, "check_interruptible", check)
    monkeypatch.setattr(ci, "run_interruptible", room)
    prior = os.umask(0o077)
    try:
        code = ci.main()
    finally:
        os.umask(prior)
    if result is None:
        assert code == 0
        assert capsys.readouterr().out == "VISION_MODEL_CHECK status=ok\n"
        assert not caplog.messages
    else:
        assert code == 1
        assert not capsys.readouterr().out
        assert caplog.messages == [f"model_check_failed reason={result}"]
    check.assert_awaited_once_with(tmp_path)
    room.assert_not_awaited()


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("ok", None),
        ("early_exit", "warmup_unconfirmed"),
        ("failed_after_ack", "child_failed"),
        ("malformed_ack", "warmup_unconfirmed"),
        ("timeout", "timeout"),
    ],
)
async def test_check_subprocess_uses_no_listener_and_reaps(
    tmp_path, monkeypatch, caplog, capsys, scenario, expected
):
    forbid_room_or_listener(monkeypatch)
    (tmp_path / "scenario").write_text(scenario)
    monkeypatch.setenv("SECRET_FIXTURE", "not-in-child")
    if scenario == "timeout":
        monkeypatch.setattr(ci, "MODEL_WARMUP_LIMIT_S", 0.3)
    caplog.set_level("INFO", logger=core.AGENT_NAME)
    spawn = asyncio.create_subprocess_exec
    children = []

    async def inspect(*args, **kwargs):
        assert "--listen-fd" not in args
        assert "--check-fd" in args
        assert kwargs["env"] == ci.model_env()
        fd = int(args[args.index("--check-fd") + 1])
        assert kwargs["pass_fds"] == (fd,)
        assert kwargs["stderr"] != fd
        assert kwargs["stdout"] == kwargs["stdin"] == asyncio.subprocess.DEVNULL
        process = await spawn(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inspect)
    async with asyncio.timeout(8):
        assert await ci.run_check(tmp_path, model_module="tests.vision_ci_double") == expected
    assert len(children) == 1 and children[0].returncode is not None
    assert not capsys.readouterr().out
    if scenario in {"ok", "failed_after_ack", "malformed_ack"}:
        assert caplog.messages == [
            "model_runtime torch=unavailable cuda=unavailable capability=unavailable"
        ]
    else:
        assert not caplog.messages


async def test_cancelling_check_reaps_its_worker(tmp_path, monkeypatch):
    forbid_room_or_listener(monkeypatch)
    (tmp_path / "scenario").write_text("timeout")
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    children = []

    async def inspect(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        children.append(process)
        started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", inspect)
    task = asyncio.create_task(ci.run_check(tmp_path, model_module="tests.vision_ci_double"))
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 7)
    assert len(children) == 1 and children[0].returncode is not None


@pytest.mark.parametrize("scenario", ["ok", "writable", "warmup_failure"])
def test_check_child_uses_real_six_frame_warmup_before_ack(tmp_path, monkeypatch, capsys, scenario):
    (tmp_path / "config.json").touch()
    flag = 0 if scenario == "writable" else os.ST_RDONLY
    monkeypatch.setattr(child_model.os, "statvfs", lambda _: NS(f_flag=flag))
    monkeypatch.setitem(sys.modules, "torch", NS(cuda=NS(get_device_name=lambda _: "NVIDIA H100")))
    monkeypatch.setattr(child_model, "check_cuda", lambda _: True)
    forbidden = Mock(side_effect=AssertionError("must not serve"))
    monkeypatch.setattr(child_model, "serve", forbidden)
    model = vision_model.Gemma.__new__(vision_model.Gemma)
    load = Mock(return_value=model)
    monkeypatch.setattr(vision_model, "Gemma", load)
    rfd, wfd = os.pipe()
    with os.fdopen(rfd, "rb", buffering=0) as read, os.fdopen(wfd, "wb", buffering=0) as write:
        os.set_blocking(rfd, False)

        def answer(data, deadline):
            assert read.read(1) is None  # Warmup still in progress: no confirmation.
            assert not os.get_inheritable(wfd)
            assert len(data["frames"]) == 6
            assert all(
                vision_model.load_image(frame).size == (640, 480) for frame in data["frames"]
            )
            if scenario == "warmup_failure":
                raise RuntimeError("synthetic private text /private/model")
            return core.Answer("synthetic answer must not appear in logs", 0.0, 0.0)

        model.answer = Mock(side_effect=answer)
        code = child_model.start(tmp_path, None, check_fd=wfd)
        write.close()
        if scenario == "ok":
            assert code == 0 and read.read() == child_model.CHECK_ACK
        else:
            assert code == 1 and read.read() == b""
    forbidden.assert_not_called()
    logs = capsys.readouterr()
    assert not logs.out
    if scenario == "writable":
        load.assert_not_called()
        assert logs.err == "VISION_MODEL_FAILURE reason=model_not_read_only exception=none\n"
    else:
        load.assert_called_once_with(
            tmp_path, system_prompt=child_model.PUBLIC_INSTRUCTION, local_safetensors_only=True
        )
        model.answer.assert_called_once()
        assert logs.err == (
            "VISION_MODEL_FAILURE reason=warmup exception=RuntimeError\n"
            if scenario == "warmup_failure"
            else ""
        )

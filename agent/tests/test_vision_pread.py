"""Offline GB10 reader tests; synthetic safetensors files and no GPU."""

import contextlib
import json
import os
import struct
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from agent import vision_ci_model as child
from agent import vision_model
from agent import vision_pread as pread


def write_shard(path, tensors):
    header = {"__metadata__": {"format": "pt"}}
    payload = bytearray()
    for key, (shape, raw) in tensors.items():
        header[key] = {
            "dtype": "BF16",
            "shape": shape,
            "data_offsets": [len(payload), len(payload) + len(raw)],
        }
        payload.extend(raw)
    raw = json.dumps(header).encode()
    raw += b" " * (-len(raw) % 8)
    path.write_bytes(struct.pack("<Q", len(raw)) + raw + payload)


@pytest.fixture
def checkpoint(tmp_path):
    a = tmp_path / "model-00001-of-00002.safetensors"
    b = tmp_path / "model-00002-of-00002.safetensors"
    # Include negative values and a NaN bit pattern: check bytes, not float equality.
    raw_a = struct.pack("<4H", 0x3F80, 0xBF80, 0x0000, 0x7FC1)
    raw_b = struct.pack("<2H", 0x4000, 0x4040)
    write_shard(a, {"alpha": ([2, 2], raw_a), "empty": ([0, 2], b"")})
    write_shard(b, {"beta": ([2], raw_b)})
    idx = tmp_path / "model.safetensors.index.json"
    idx.write_text(json.dumps({"weight_map": {"alpha": a.name, "empty": a.name, "beta": b.name}}))
    return NS(a=a, b=b, raw_a=raw_a, raw_b=raw_b, index=idx)


class FakeTensor:
    def __init__(self, raw, shape=None):
        self.raw = bytes(raw)
        self.shape = shape

    def reshape(self, shape):
        return FakeTensor(self.raw, shape)


@pytest.fixture
def cpu_reader(monkeypatch):
    fake_torch = NS(
        frombuffer=lambda buf, *, dtype: FakeTensor(buf),
        empty=lambda shape, *, dtype, device: FakeTensor(b"", shape),
        bfloat16="bf16",
    )
    original = Mock(side_effect=AssertionError("stock reader must not run"))
    loader = NS(safe_open=original, _is_on_hf_mount=lambda _: False)
    monkeypatch.setattr(pread, "_interface", lambda: loader)
    return NS(torch=fake_torch, original=original, loader=loader)


def test_indexed_shards_preserve_exact_bytes_and_restore(checkpoint, tmp_path, cpu_reader):
    f = cpu_reader
    with pread.gb10_weight_reader(tmp_path, f.torch):
        with f.loader.safe_open(checkpoint.a, framework="pt", device="cpu") as reader:
            assert reader.keys() == ["alpha", "empty"]
            assert reader.metadata() == {"format": "pt"}
            alpha = reader.get_slice("alpha")
            assert alpha.get_dtype() == "BF16" and alpha.get_shape() == [2, 2]
            assert alpha[...].raw == checkpoint.raw_a
            assert alpha[...].shape == (2, 2)
            assert reader.get_tensor("empty").shape == (0, 2)
        with f.loader.safe_open(checkpoint.b, framework="pt", device="cpu") as reader:
            assert reader.get_tensor("beta").raw == checkpoint.raw_b
    assert f.loader.safe_open is f.original
    f.original.assert_not_called()


@pytest.mark.parametrize(
    "damage", ["missing_shard", "missing_tensor", "truncated", "bad_offset", "unsharded_override"]
)
def test_defective_index_or_shard_fails_before_model_load(checkpoint, tmp_path, cpu_reader, damage):
    if damage == "missing_shard":
        checkpoint.b.unlink()
    elif damage == "missing_tensor":
        write_shard(checkpoint.b, {"unexpected": ([2], checkpoint.raw_b)})
    elif damage == "bad_offset":
        write_shard(checkpoint.b, {"beta": ([3], checkpoint.raw_b)})
    elif damage == "unsharded_override":
        (tmp_path / "model.safetensors").write_bytes(checkpoint.a.read_bytes())
    else:
        with checkpoint.b.open("r+b") as file:
            file.truncate(checkpoint.b.stat().st_size - 1)
    f = cpu_reader
    with (
        pytest.raises(pread.PreadError, match="^pread_checkpoint$"),
        pread.gb10_weight_reader(tmp_path, f.torch),
    ):
        pytest.fail("should not construct a model")
    assert f.loader.safe_open is f.original


def test_short_read_after_open_is_not_silenced(checkpoint, tmp_path, cpu_reader, monkeypatch):
    f = cpu_reader
    real_preadv = os.preadv

    def preadv(fd, views, offset):
        # Deliver one genuine byte, then simulate EOF without changing the file's size.
        if views[0].nbytes == len(checkpoint.raw_b):
            return real_preadv(fd, [views[0][:1]], offset)
        return 0

    monkeypatch.setattr(pread.os, "preadv", preadv)
    with (
        pytest.raises(pread.PreadError, match="^pread_checkpoint$"),
        pread.gb10_weight_reader(tmp_path, f.torch),
    ):
        reader = f.loader.safe_open(checkpoint.b)
        with pytest.raises(pread.PreadError):
            reader.get_tensor("beta")
        # Even if a loader catches a bad read, model construction may not continue.
    assert f.loader.safe_open is f.original


def test_requested_but_unmaterialized_tensor_fails_coverage(checkpoint, tmp_path, cpu_reader):
    f = cpu_reader
    with (
        pytest.raises(pread.PreadError, match="^pread_coverage$"),
        pread.gb10_weight_reader(tmp_path, f.torch),
    ):
        with f.loader.safe_open(checkpoint.a) as reader:
            reader.get_tensor("alpha")
            reader.get_tensor("empty")
        with f.loader.safe_open(checkpoint.b) as reader:
            assert reader.get_slice("beta").get_shape() == [2]
    assert f.loader.safe_open is f.original


def test_reader_refuses_an_unexpected_device(checkpoint, tmp_path, cpu_reader):
    f = cpu_reader
    with (
        pytest.raises(pread.PreadError, match="^pread_interface$"),
        pread.gb10_weight_reader(tmp_path, f.torch),
    ):
        f.loader.safe_open(checkpoint.a, device="cuda:0")
    assert f.loader.safe_open is f.original


@pytest.mark.parametrize("dependency", ["transformers", "safetensors"])
def test_unpinned_interface_is_refused_without_opening_checkpoint(
    tmp_path, monkeypatch, dependency
):
    pinned = {"transformers": "5.6.0", "safetensors": "0.8.0"}
    pinned[dependency] = "0.0.0"
    monkeypatch.setattr(pread, "version", pinned.__getitem__)
    with (
        pytest.raises(pread.PreadError, match="^pread_interface$"),
        pread.gb10_weight_reader(tmp_path, NS()),
    ):
        pytest.fail("incompatible interface reached model code")


def test_alternate_hf_mount_would_bypass_streaming_and_is_refused(
    checkpoint, tmp_path, cpu_reader, monkeypatch
):
    f = cpu_reader
    monkeypatch.setattr(f.loader, "_is_on_hf_mount", lambda _: True)
    with (
        pytest.raises(pread.PreadError, match="^pread_interface$"),
        pread.gb10_weight_reader(tmp_path, f.torch),
    ):
        pytest.fail("alternate load path reached model code")
    assert f.loader.safe_open is f.original


@pytest.mark.parametrize(
    "device", ["NVIDIA GB10", "gb10 Grace Blackwell", "NVIDIA GB100", "RTX 5090"]
)
@pytest.mark.parametrize("mode", ["room", "check"])
def test_child_selects_reader_only_on_gb10_and_only_during_construction(
    tmp_path, monkeypatch, capsys, device, mode
):
    selected = device in {"NVIDIA GB10", "gb10 Grace Blackwell"}
    active = False
    events = []
    (tmp_path / "config.json").touch()
    monkeypatch.setattr(child.os, "statvfs", lambda _: NS(f_flag=os.ST_RDONLY))
    runtime = NS(cuda=NS(get_device_name=lambda _: device))
    monkeypatch.setitem(sys.modules, "torch", runtime)
    monkeypatch.setattr(child, "check_cuda", lambda _: True)
    listener = object()
    monkeypatch.setattr(child, "socket", NS(socket=lambda **_: contextlib.nullcontext(listener)))

    @contextlib.contextmanager
    def gb10(path, torch):
        nonlocal active
        assert selected and path == tmp_path and torch is runtime
        active = True
        events.append("patch")
        try:
            yield
        finally:
            active = False
            events.append("restore")

    def warmup():
        assert not active
        events.append("warmup")

    def load(*_, **__):
        assert active is selected
        events.append("load")
        return NS(warmup=warmup)

    def serve(socket, _):
        assert not active and socket is listener
        events.append("serve")

    monkeypatch.setattr(child, "gb10_weight_reader", gb10)
    monkeypatch.setattr(vision_model, "Gemma", load)
    monkeypatch.setattr(child, "serve", serve)
    if mode == "check":
        with (tmp_path / "ack").open("wb") as fd:
            assert child.start(tmp_path, None, check_fd=fd.fileno()) == 0
        assert (tmp_path / "ack").read_bytes() == child.CHECK_ACK
    else:
        assert child.start(tmp_path, 123) == 0
    assert events == (
        (["patch", "load", "restore"] if selected else ["load"])
        + ["warmup"]
        + (["serve"] if mode == "room" else [])
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("reason", list(pread.PreadFailure))
def test_child_failed_reader_never_warms_or_confirms(tmp_path, monkeypatch, capsys, reason):
    (tmp_path / "config.json").touch()
    monkeypatch.setattr(child.os, "statvfs", lambda _: NS(f_flag=os.ST_RDONLY))
    monkeypatch.setitem(sys.modules, "torch", NS(cuda=NS(get_device_name=lambda _: "NVIDIA GB10")))
    monkeypatch.setattr(child, "check_cuda", lambda _: True)
    gemma = Mock()
    monkeypatch.setattr(vision_model, "Gemma", gemma)

    @contextlib.contextmanager
    def refuse(*_):
        yield
        raise pread.PreadError(reason)

    monkeypatch.setattr(child, "gb10_weight_reader", refuse)
    with (tmp_path / "ack").open("wb") as fd:
        assert child.start(tmp_path, None, check_fd=fd.fileno()) == 1
    assert (tmp_path / "ack").read_bytes() == b""
    gemma.assert_called_once()
    gemma.return_value.warmup.assert_not_called()
    logs = capsys.readouterr()
    assert logs.err == f"VISION_MODEL_FAILURE reason={reason} exception=none\n"
    assert child.FAILURE_LINE.fullmatch(logs.err.rstrip().encode("ascii"))
    assert not logs.out


def test_pinned_transformers_cpu_consumer_preserves_bytes(checkpoint, tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    modeling_utils = pytest.importorskip("transformers.modeling_utils")
    from importlib.metadata import version

    if (version("transformers"), version("safetensors")) != ("5.6.0", "0.8.0"):
        pytest.skip("requires the vision container lock")
    assert not torch.cuda.is_initialized()
    original = modeling_utils.safe_open
    with pread.gb10_weight_reader(tmp_path, torch):
        for path, key, raw in [
            (checkpoint.a, "alpha", checkpoint.raw_a),
            (checkpoint.b, "beta", checkpoint.raw_b),
        ]:
            tensors = modeling_utils.load_state_dict(str(path), map_location="cpu")
            assert bytes(tensors[key].view(torch.uint8).flatten().tolist()) == raw
    assert modeling_utils.safe_open is original
    assert not torch.cuda.is_initialized()
    monkeypatch.setattr(modeling_utils, "safe_open", Mock())
    with (
        pytest.raises(pread.PreadError, match="^pread_interface$"),
        pread.gb10_weight_reader(tmp_path, torch),
    ):
        pytest.fail("unrecognized binding reached model code")


def test_pinned_from_pretrained_path_loads_sharded_cpu_weights(tmp_path):
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    from importlib.metadata import version

    if (version("transformers"), version("safetensors")) != ("5.6.0", "0.8.0"):
        pytest.skip("requires the vision container lock")
    config = transformers.BertConfig(
        vocab_size=64,
        hidden_size=8,
        num_hidden_layers=1,
        num_attention_heads=2,
        intermediate_size=16,
        max_position_embeddings=16,
    )
    saved = transformers.BertModel(config).to(dtype=torch.bfloat16)
    saved.save_pretrained(tmp_path, max_shard_size="1KB")
    assert len(list(tmp_path.glob("*.safetensors"))) > 1
    with pread.gb10_weight_reader(tmp_path, torch):
        loaded = transformers.BertModel.from_pretrained(
            tmp_path,
            local_files_only=True,
            use_safetensors=True,
            dtype=torch.bfloat16,
            device_map={"": "cpu"},
        )
    expected, actual = saved.state_dict(), loaded.state_dict()
    assert actual.keys() == expected.keys()
    assert all(torch.equal(actual[key], tensor) for key, tensor in expected.items())
    assert not torch.cuda.is_initialized()

"""Scoped CPU reader for the participant's sharded BF16 checkpoint on NVIDIA GB10."""

from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import version
from pathlib import Path
from threading import Lock

MAX_METADATA_BYTES = 4 * 1024 * 1024


class PreadFailure(StrEnum):
    INTERFACE = "pread_interface"
    CHECKPOINT = "pread_checkpoint"
    COVERAGE = "pread_coverage"


class PreadError(RuntimeError):
    def __init__(self, reason: PreadFailure):
        super().__init__(reason.value)
        self.reason = reason


def uses_pread(device_name: str) -> bool:
    # CUDA exposes the NVIDIA marketing name here, not a PCI ID. GB10 is a
    # unified-memory SoC; a different name (including GB100) keeps stock loading.
    return re.search(r"\bGB10\b", device_name, re.ASCII | re.IGNORECASE) is not None


def _interface():
    try:
        if sys.byteorder != "little" or not callable(getattr(os, "preadv", None)):
            raise PreadError(PreadFailure.INTERFACE)
        if (version("transformers"), version("safetensors")) != ("5.6.0", "0.8.0"):
            raise PreadError(PreadFailure.INTERFACE)
        import safetensors
        from transformers import modeling_utils

        consumer = modeling_utils.PreTrainedModel._load_pretrained_model
        if (
            modeling_utils.safe_open is not safetensors.safe_open
            or not {"safe_open", "get_slice", "_is_on_hf_mount"} <= set(consumer.__code__.co_names)
            or not callable(modeling_utils._is_on_hf_mount)
        ):
            raise PreadError(PreadFailure.INTERFACE)
    except (ImportError, AttributeError) as exc:
        raise PreadError(PreadFailure.INTERFACE) from exc
    return modeling_utils


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise PreadError(PreadFailure.CHECKPOINT)
    return result


def _json_object(raw: bytes) -> dict:
    obj = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(obj, dict):
        raise PreadError(PreadFailure.CHECKPOINT)
    return obj


def _file_id(fd: int) -> tuple[int, int, int, int]:
    stat = os.fstat(fd)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class Tensor:
    shape: tuple[int, ...]
    offset: int
    size: int


@dataclass(frozen=True)
class Shard:
    identity: tuple[int, int, int, int]
    tensors: dict[str, Tensor]
    metadata: dict[str, str] | None


def _shard(path: Path, keys: set[str]) -> Shard:
    with path.open("rb") as file:
        identity = _file_id(file.fileno())
        size = struct.unpack("<Q", file.read(8))[0]
        if not 0 < size <= min(MAX_METADATA_BYTES, identity[2] - 8):
            raise PreadError(PreadFailure.CHECKPOINT)
        header = _json_object(file.read(size))
    metadata = header.pop("__metadata__", None)
    if metadata is not None and (
        not isinstance(metadata, dict) or not all(isinstance(v, str) for v in metadata.values())
    ):
        raise PreadError(PreadFailure.CHECKPOINT)
    if header.keys() != keys:
        raise PreadError(PreadFailure.CHECKPOINT)
    tensors = {}
    spans = []
    for key, spec in header.items():
        shape, offsets = spec["shape"], spec["data_offsets"]
        if (
            spec["dtype"] != "BF16"
            or not isinstance(shape, list)
            or len(shape) > 32
            or not all(type(n) is int and n >= 0 for n in shape)
            or not isinstance(offsets, list)
            or len(offsets) != 2
            or not all(type(n) is int and n >= 0 for n in offsets)
        ):
            raise PreadError(PreadFailure.CHECKPOINT)
        begin, end = offsets
        if end - begin != 2 * math.prod(shape):
            raise PreadError(PreadFailure.CHECKPOINT)
        spans.append((begin, end))
        tensors[key] = Tensor(tuple(shape), 8 + size + begin, end - begin)
    cursor = 0
    for begin, end in sorted(spans):
        if begin != cursor:
            raise PreadError(PreadFailure.CHECKPOINT)
        cursor = end
    if 8 + size + cursor != identity[2]:
        raise PreadError(PreadFailure.CHECKPOINT)
    return Shard(identity, tensors, metadata)


def _checkpoint(model_dir: Path) -> tuple[dict[Path, Shard], set[str]]:
    try:
        # The pinned loader prefers the unsharded basename if it exists.
        # Require the indexed path this reader has verified.
        if (model_dir / "model.safetensors").is_file():
            raise PreadError(PreadFailure.CHECKPOINT)
        with (model_dir / "model.safetensors.index.json").open("rb") as file:
            raw = file.read(MAX_METADATA_BYTES + 1)
        if len(raw) > MAX_METADATA_BYTES:
            raise PreadError(PreadFailure.CHECKPOINT)
        weights = _json_object(raw)["weight_map"]
        if not isinstance(weights, dict) or not weights:
            raise PreadError(PreadFailure.CHECKPOINT)
        groups: dict[str, set[str]] = {}
        for key, name in weights.items():
            if (
                not key
                or not isinstance(name, str)
                or not re.fullmatch(r"[\w.-]+\.safetensors", name)
            ):
                raise PreadError(PreadFailure.CHECKPOINT)
            groups.setdefault(name, set()).add(key)
        shards = {
            (model_dir / name).resolve(strict=True): _shard(model_dir / name, keys)
            for name, keys in groups.items()
        }
        if len(shards) != len(groups):
            raise PreadError(PreadFailure.CHECKPOINT)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, struct.error) as exc:
        raise PreadError(PreadFailure.CHECKPOINT) from exc
    return shards, set(weights)


def _materialize(torch, path: Path, shard: Shard, tensor: Tensor):
    with path.open("rb", buffering=0) as file:
        if _file_id(file.fileno()) != shard.identity:
            raise PreadError(PreadFailure.CHECKPOINT)
        if not tensor.size:
            return torch.empty(tensor.shape, dtype=torch.bfloat16, device="cpu")
        buf = bytearray(tensor.size)
        view = memoryview(buf)
        pos = 0
        while pos < len(buf):
            n = os.preadv(file.fileno(), (view[pos:],), tensor.offset + pos)
            if n <= 0:
                raise PreadError(PreadFailure.CHECKPOINT)
            pos += n
    return torch.frombuffer(buf, dtype=torch.bfloat16).reshape(tensor.shape)


@contextmanager
def gb10_weight_reader(model_dir: Path, torch):
    """Replace only Transformers' CPU shard binding, and only before model readiness."""
    loader = _interface()
    shards, expected = _checkpoint(model_dir)
    if any(loader._is_on_hf_mount(str(path)) for path in shards):
        # The pinned loader takes a different (whole-shard) path on this mount.
        raise PreadError(PreadFailure.INTERFACE)
    seen: set[str] = set()
    lock = Lock()
    first_failure: PreadFailure | None = None

    def fail(reason: PreadFailure):
        nonlocal first_failure
        with lock:
            if first_failure is None:
                first_failure = reason
        raise PreadError(reason) from None

    class Slice:
        def __init__(self, path, shard, key, tensor):
            self.path, self.shard, self.key, self.tensor = path, shard, key, tensor

        def get_dtype(self):
            return "BF16"

        def get_shape(self):
            return list(self.tensor.shape)

        def __getitem__(self, index):
            try:
                data = _materialize(torch, self.path, self.shard, self.tensor)
            except (OSError, PreadError):
                fail(PreadFailure.CHECKPOINT)
            with lock:
                seen.add(self.key)
            return data if index is Ellipsis else data[index]

    class Reader:
        def __init__(self, filename, framework="pt", device="cpu"):
            if (
                framework != "pt"
                or device not in ("cpu", None)
                or not isinstance(filename, (str, os.PathLike))
            ):
                fail(PreadFailure.INTERFACE)
            try:
                self.path = Path(filename).resolve(strict=True)
                self.shard = shards[self.path]
            except (OSError, ValueError, KeyError):
                fail(PreadFailure.CHECKPOINT)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def keys(self):
            return list(self.shard.tensors)

        def metadata(self):
            return self.shard.metadata

        def get_slice(self, key):
            try:
                tensor = self.shard.tensors[key]
            except KeyError:
                fail(PreadFailure.CHECKPOINT)
            return Slice(self.path, self.shard, key, tensor)

        def get_tensor(self, key):
            return self.get_slice(key)[...]

    original = loader.safe_open
    loader.safe_open = Reader
    try:
        try:
            yield
        except Exception:
            if first_failure is not None:
                raise PreadError(first_failure) from None
            raise
        if first_failure is not None:
            raise PreadError(first_failure) from None
        if seen != expected:
            raise PreadError(PreadFailure.COVERAGE)
    finally:
        loader.safe_open = original

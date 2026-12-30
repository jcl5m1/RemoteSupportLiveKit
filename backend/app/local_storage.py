"""Filesystem stand-in for ``google.cloud.storage.Client`` (local test env).

With ``LOCAL_STORAGE_DIR`` set, objects are files under that directory and
"signed URLs" point at this backend's ``/local-storage/...`` route with an HMAC
signature and expiry, so uploads, listings, transcript exports, photos and
downloads all work without GCS. It implements only the subset of the GCS
client the backend uses. Not for production: nothing is replicated or
lifecycle-managed.
"""

from __future__ import annotations

import hashlib
import hmac
import mimetypes
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

router = APIRouter(tags=["local-storage"], include_in_schema=False)


def _content_type(name: str) -> str:
    if name.endswith((".jsonl", ".ndjson")):
        return "application/x-ndjson"
    if name.endswith(".vtt"):
        return "text/vtt"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class LocalWriter:
    """Like ``BlobWriter``: the object is there only after ``close``."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._part = path.with_name(path.name + ".part")
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self._part.open("wb")

    def write(self, data: bytes) -> int:
        return self._file.write(data)

    def close(self) -> None:
        self._file.close()
        self._part.replace(self._path)

    def terminate(self) -> None:
        self._file.close()
        self._part.unlink(missing_ok=True)


class LocalBlob:
    def __init__(self, bucket: LocalBucket, name: str) -> None:
        self.bucket = bucket
        self.name = name

    @property
    def _path(self) -> Path:
        return self.bucket.path_for(self.name)

    @property
    def size(self) -> int | None:
        return self._path.stat().st_size if self._path.is_file() else None

    @property
    def updated(self) -> datetime | None:
        p = self._path
        return datetime.fromtimestamp(p.stat().st_mtime, tz=UTC) if p.is_file() else None

    time_created = updated

    @property
    def content_type(self) -> str:
        return _content_type(self.name)

    def exists(self) -> bool:
        return self._path.is_file()

    def reload(self) -> None:
        return None

    def upload_from_string(self, data: str | bytes, content_type: str | None = None) -> None:
        p = self._path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data.encode() if isinstance(data, str) else data)

    def open(self, mode: str = "wb", **_kwargs: object) -> LocalWriter:
        return LocalWriter(self._path)

    def download_as_bytes(self) -> bytes:
        return self._path.read_bytes()

    def delete(self) -> None:
        self._path.unlink(missing_ok=True)

    def generate_signed_url(
        self,
        version: str = "v4",
        expiration: timedelta | int = 900,
        method: str = "GET",
        response_disposition: str | None = None,
        **_kwargs: object,
    ) -> str:
        ttl = expiration.total_seconds() if isinstance(expiration, timedelta) else expiration
        return self.bucket.client.signed_url(
            self.bucket.name, self.name, int(time.time() + ttl), response_disposition or ""
        )


class LocalBucket:
    def __init__(self, client: LocalStorageClient, name: str) -> None:
        self.client = client
        self.name = name
        self.root = (client.root / name).resolve()

    def path_for(self, name: str) -> Path:
        p = (self.root / name).resolve()
        if not p.is_relative_to(self.root):
            raise ValueError(f"object name escapes the bucket: {name!r}")
        return p

    def blob(self, name: str) -> LocalBlob:
        return LocalBlob(self, name)

    def exists(self) -> bool:
        return True

    def list_blobs(self, prefix: str = "", max_results: int | None = None) -> Iterator[LocalBlob]:
        if not self.root.is_dir():
            return
        n = 0
        for p in sorted(self.root.rglob("*")):
            name = p.relative_to(self.root).as_posix()
            if p.is_file() and name.startswith(prefix):
                yield LocalBlob(self, name)
                n += 1
                if max_results is not None and n >= max_results:
                    return


class LocalStorageClient:
    def __init__(self, root: str | Path, public_url: str, secret: str) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.public_url = public_url.rstrip("/")
        self._key = hashlib.sha256(b"local-storage:" + secret.encode()).digest()

    def bucket(self, name: str) -> LocalBucket:
        return LocalBucket(self, name)

    def _sig(self, bucket: str, name: str, expires: int, disposition: str) -> str:
        msg = f"{bucket}/{name}\n{expires}\n{disposition}".encode()
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def signed_url(self, bucket: str, name: str, expires: int, disposition: str = "") -> str:
        query = {"exp": expires, "sig": self._sig(bucket, name, expires, disposition)}
        if disposition:
            query["rd"] = disposition
        return f"{self.public_url}/local-storage/{quote(bucket)}/{quote(name)}?{urlencode(query)}"

    def verify(self, bucket: str, name: str, expires: int, sig: str, disposition: str) -> bool:
        good = self._sig(bucket, name, expires, disposition)
        return expires >= time.time() and hmac.compare_digest(good, sig)


@router.get("/local-storage/{bucket}/{name:path}")
async def get_object(
    bucket: str, name: str, request: Request, exp: int = 0, sig: str = "", rd: str = ""
) -> FileResponse:
    client = request.app.state.gcs_client
    if not isinstance(client, LocalStorageClient) or not client.verify(bucket, name, exp, sig, rd):
        raise HTTPException(status_code=404)
    try:
        path = client.bucket(bucket).path_for(name)
    except ValueError:
        raise HTTPException(status_code=404) from None
    if not path.is_file():
        raise HTTPException(status_code=404)
    headers = {"Content-Disposition": rd} if rd else None
    return FileResponse(path, media_type=_content_type(name), headers=headers)

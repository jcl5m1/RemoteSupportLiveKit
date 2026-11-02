"""Local disk stand-in for GCS (test environment only)."""

from __future__ import annotations

import time
from urllib.parse import urlparse

import pytest

from app.local_storage import LocalStorageClient
from app.services import media_check


@pytest.fixture
def store(tmp_path):
    return LocalStorageClient(tmp_path, "http://test", "service-key")


def _path(url: str) -> str:
    p = urlparse(url)
    return f"{p.path}?{p.query}"


def test_blobs_roundtrip(store) -> None:
    bucket = store.bucket("b")
    bucket.blob("calls/x/events.jsonl").upload_from_string('{"a": 1}\n')
    bucket.blob("calls/x/photos/p.jpg").upload_from_string(b"\xff\xd8")
    bucket.blob("other/y.txt").upload_from_string("y")
    names = [b.name for b in bucket.list_blobs(prefix="calls/x/")]
    assert names == ["calls/x/events.jsonl", "calls/x/photos/p.jpg"]
    assert bucket.blob("calls/x/photos/p.jpg").size == 2
    assert bucket.blob("missing").exists() is False
    assert len(list(bucket.list_blobs(max_results=1))) == 1
    with pytest.raises(ValueError):
        bucket.blob("../../etc/passwd").upload_from_string("no")


async def test_signed_urls_are_served_and_checked(app, client, store) -> None:
    app.state.gcs_client = store
    blob = store.bucket("b").blob("sessions/s/transcript/transcript.txt")
    blob.upload_from_string("hello")
    url = blob.generate_signed_url(version="v4", expiration=60, method="GET")
    assert url.startswith("http://test/local-storage/b/sessions/s/transcript/transcript.txt?")

    r = await client.get(_path(url))
    assert r.status_code == 200 and r.text == "hello"
    assert r.headers["content-type"].startswith("text/plain")

    assert (await client.get(_path(url).replace("sig=", "sig=0"))).status_code == 404
    other = store.signed_url("b", "sessions/s/other.txt", int(time.time()) + 60)
    assert (await client.get(_path(other))).status_code == 404  # signed but missing
    expired = store.signed_url("b", blob.name, int(time.time()) - 1)
    assert (await client.get(_path(expired))).status_code == 404


async def test_route_is_off_without_local_storage(client, store) -> None:
    url = store.bucket("b").blob("x.txt").generate_signed_url(expiration=60)
    assert (await client.get(_path(url))).status_code == 404


async def test_private_urls_only_allowed_by_prefix(monkeypatch) -> None:
    assets = "http://127.0.0.1:8000/support-web/test-assets/"
    with pytest.raises(media_check.MediaCheckError):
        await media_check._assert_public_host(assets + "x.wav")
    monkeypatch.setattr(media_check.get_settings(), "media_check_private_url_allowlist", assets)
    await media_check._assert_public_host(assets + "x.wav")
    with pytest.raises(media_check.MediaCheckError):  # anything else stays blocked
        await media_check._assert_public_host("http://127.0.0.1:8000/healthz")

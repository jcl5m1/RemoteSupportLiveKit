"""The API docs pages are closed by default, and the access log has no query (#2643)."""

from __future__ import annotations

import logging

import httpx
import pytest

from app import main
from app.config import get_settings

DOC_PATHS = ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", DOC_PATHS)
async def test_api_docs_are_closed_by_default(client, path):
    assert (await client.get(path)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("path", DOC_PATHS)
async def test_api_docs_open_with_the_setting(monkeypatch, path):
    monkeypatch.setattr(get_settings(), "api_docs_enabled", True)
    transport = httpx.ASGITransport(app=main.create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get(path)).status_code == 200


def test_schema_export_works_while_the_docs_are_closed(app):
    assert "/v1/sessions" in app.openapi()["paths"]


def test_access_log_drops_the_query():
    main._configure_logging("INFO")
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/support-web/?token=secret&call=code", "1.1", 200),
        None,
    )
    assert logging.getLogger("uvicorn.access").filter(record)
    assert record.getMessage() == '1.2.3.4:5 - "GET /support-web/ HTTP/1.1" 200'

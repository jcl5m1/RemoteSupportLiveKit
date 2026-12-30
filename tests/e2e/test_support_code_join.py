"""A supporter joins one call with its code and a name, without sign-in (#2624).

The agent must be in the call, so these tests are marked ``quota``: run them
against a local stack (scripts/testenv/, scripts/sim-call/), not production.
Against one backend, at most 5 calls per minute can start.
"""

from __future__ import annotations

import os
import uuid

import pytest
import requests

from playwright.sync_api import Browser, Page, expect

BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
pytestmark = pytest.mark.quota


def _caller(browser: Browser, name: str = "Sam") -> tuple[dict, Page]:
    """A caller in the call, and the agent with them."""
    created = requests.post(
        f"{BACKEND_URL}/v1/sessions",
        json={"device_id": uuid.uuid4().hex, "display_name": name},
        timeout=30,
    )
    created.raise_for_status()
    call = created.json()
    answer = requests.post(
        f"{BACKEND_URL}/v1/sessions/{call['session_id']}/consent",
        json={"accepted": True, "consent_text_version": call["consent_text_version"]},
        headers={"Authorization": f"Bearer {call['caller_session_token']}"},
        timeout=30,
    )
    answer.raise_for_status()
    lk = answer.json()["livekit"]
    page = browser.new_context().new_page()
    page.goto(
        f"{BACKEND_URL}/support-web/?token={lk['token']}&ws_url={lk['ws_url']}&identity=caller"
    )
    page.wait_for_function(
        """() => window.testState.connected && [...window.testState.room.remoteParticipants
            .values()].some(p => p.identity.startsWith('agent'))""",
        timeout=60_000,
    )
    return call, page


def _end(call: dict) -> None:
    requests.post(
        f"{BACKEND_URL}/v1/sessions/{call['session_id']}/end",
        headers={"Authorization": f"Bearer {call['caller_session_token']}"},
        timeout=30,
    )


def _support_page(browser: Browser, code: str) -> Page:
    page = browser.new_context().new_page()
    page.goto(f"{BACKEND_URL}/?join={code}&synthetic=1")
    return page


def _join(page: Page, name: str) -> None:
    page.get_by_label("Your name").fill(name)
    page.get_by_role("button", name="Join call", exact=True).click()


HEARS_SUPPORTER = """() => [...window.testState.room.remoteParticipants.values()]
    .some(p => p.identity.startsWith('support-') && p.trackPublications.size > 0)"""


def _hears_supporter(page: Page) -> bool:
    return page.evaluate(HEARS_SUPPORTER)


def _connected(page: Page) -> None:
    page.wait_for_function("window.testState.connected === true", timeout=30_000)


def test_code_and_name_then_reconnect(browser: Browser) -> None:
    call, caller = _caller(browser)
    link = requests.get(f"{BACKEND_URL}/j/{call['join_code']}", allow_redirects=False, timeout=30)
    assert link.headers["location"].endswith(f"/?join={call['join_code']}")

    page = _support_page(browser, call["join_code"])
    expect(page.get_by_label("Join code from the caller")).to_have_value(call["join_code"])
    _join(page, "  ")
    expect(page.get_by_role("alert")).to_have_text("Enter your name to join the call.")
    expect(page.get_by_label("Your name")).to_be_focused()

    name = "<img src=x onerror=window.pwned=1>"
    _join(page, name)
    page.get_by_role("button", name="Agree and join").click()
    _connected(page)
    # The people list shows the name as text on both sides, and the mark.
    for p in (page, caller):
        p.wait_for_function("window.testState.participants.length >= 3 || (() => {"
                            "window.testActions.togglePeople(); return false; })()", polling=1000)
        row = p.locator("#peopleList li", has_text=name)
        expect(row).to_contain_text("Support, not verified")
        assert p.evaluate("window.pwned") is None
        assert p.locator("#peopleList img").count() == 0

    # Silent until the notice is over; then the caller gets sound and picture.
    assert not _hears_supporter(caller)
    page.wait_for_function("(window.testState.notices || []).includes('You can speak now.')",
                           timeout=60_000)
    caller.wait_for_function(HEARS_SUPPORTER, timeout=20_000)

    # The same device comes back; another device does not.
    page.reload()
    page.get_by_role("button", name="Reconnect to your last call").click()
    _connected(page)
    other = _support_page(browser, call["join_code"])
    expect(other.get_by_role("button", name="Reconnect to your last call")).to_be_hidden()
    _join(other, "Eve")
    expect(other.get_by_role("alert")).to_contain_text("already used")

    _end(call)
    page.wait_for_selector("#endCard:not([hidden])", timeout=30_000)
    page.reload()
    page.get_by_role("button", name="Reconnect to your last call").click()
    expect(page.get_by_role("alert")).to_contain_text("has ended")
    expect(page.get_by_role("button", name="Reconnect to your last call")).to_be_hidden()


def test_wrong_code_and_refused_consent(browser: Browser) -> None:
    call, _caller_page = _caller(browser)
    page = _support_page(browser, "")
    _join(page, "Dana")
    expect(page.get_by_role("alert")).to_contain_text("Enter the join code")
    page.get_by_label("Join code from the caller").fill("zzz zzz")
    _join(page, "Dana")
    expect(page.get_by_role("alert")).to_contain_text("not correct")

    code = call["join_code"].lower()
    page.get_by_label("Join code from the caller").fill(f"{code[:3]} {code[3:]}")
    _join(page, "Dana")
    page.get_by_role("button", name="Do not agree").click()
    expect(page.get_by_role("alert")).to_contain_text("did not agree")
    _join(page, "Dana")
    page.get_by_role("button", name="Agree and join").click()
    _connected(page)
    _end(call)


def test_open_call_needs_a_name(browser: Browser) -> None:
    page = browser.new_context().new_page()
    page.goto(f"{BACKEND_URL}/?call=e2e-{uuid.uuid4().hex[:8]}&synthetic=1")
    page.click("#joinCallBtn")
    expect(page.get_by_role("alert")).to_have_text("Enter your name to join the call.")
    expect(page.locator("#nameInput")).to_be_focused()
    page.fill("#nameInput", "Bo")
    page.click("#joinCallBtn")
    page.click("#consentYes")
    _connected(page)
    # The device remembers the name.
    page.goto(f"{BACKEND_URL}/?call=e2e-{uuid.uuid4().hex[:8]}&synthetic=1")
    expect(page.locator("#nameInput")).to_have_value("Bo")

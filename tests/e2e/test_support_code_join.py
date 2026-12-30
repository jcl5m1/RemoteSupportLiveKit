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


def _support_page(browser: Browser, code: str, *, synthetic: bool = True) -> Page:
    page = browser.new_context(permissions=["camera", "microphone"]).new_page()
    page.goto(f"{BACKEND_URL}/?join={code}" + ("&synthetic=1" if synthetic else ""))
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


SENDS = """() => [...window.testState.room.remoteParticipants.values()]
    .filter(p => p.identity.startsWith('support-'))
    .some(p => [...p.trackPublications.values()].filter(
        t => t.isSubscribed && t.track && !t.isMuted).length === %d)"""


def _spoken(page: Page, count: int) -> None:
    """The supporter's page said "You can speak now" so many times."""
    page.wait_for_function(
        "n => (window.testState.notices || []).filter(t => t.startsWith('You can speak')).length === n",
        arg=count,
        timeout=90_000,
    )


@pytest.mark.parametrize("media", ["synthetic", "camera"])
def test_supporter_is_heard_again_after_each_repeated_notice(
    browser: Browser, media: str
) -> None:
    """The permission to speak goes away and comes back; the tracks must too."""
    if media == "camera" and not BACKEND_URL.startswith(("https:", "http://127.0.0.1")):
        pytest.skip("a browser gives no camera to a page without HTTPS")
    call, caller = _caller(browser)
    page = _support_page(browser, call["join_code"], synthetic=media == "synthetic")
    _join(page, "Dana")
    page.get_by_role("button", name="Agree and join").click()
    _spoken(page, 1)
    caller.wait_for_function(SENDS % 2, timeout=20_000)

    caller.reload()  # the caller comes back
    page.wait_for_function("(window.testState.notices || []).length === 3", timeout=30_000)
    assert "cannot hear you yet" in page.evaluate("window.testState.notices[2]")
    expect(page.locator("#muteAllBtn")).to_be_disabled()
    _spoken(page, 2)
    caller.wait_for_function(SENDS % 2, timeout=20_000)

    # A new connection of the supporter, muted: it stays muted.
    page.locator("#muteAllBtn").click()
    caller.wait_for_function(SENDS % 0, timeout=20_000)
    page.evaluate("window.testState.room.simulateScenario('full-reconnect')")
    _spoken(page, 3)
    page.wait_for_timeout(2000)
    assert caller.evaluate(SENDS % 0)
    page.locator("#muteAllBtn").click()
    caller.wait_for_function(SENDS % 2, timeout=20_000)
    _end(call)


def test_mute_at_the_moment_of_the_permission(browser: Browser) -> None:
    """A click while the devices start must not end in sound while muted."""
    synthetic = not BACKEND_URL.startswith(("https:", "http://127.0.0.1"))
    call, caller = _caller(browser)
    page = _support_page(browser, call["join_code"], synthetic=synthetic)
    page.evaluate("""() => { const b = document.getElementById('muteAllBtn'); let done = false;
        window.clicker = setInterval(() => {
            if (!done && window.testState.connected && !b.disabled
                && (window.testState.notices || []).length) { done = true; b.click(); } }, 1); }""")
    _join(page, "Dana")
    page.get_by_role("button", name="Agree and join").click()
    page.wait_for_function("window.testState.media && window.testState.media.muted", timeout=90_000)
    page.wait_for_timeout(3000)
    assert caller.evaluate(SENDS % 0)
    page.locator("#muteAllBtn").click()
    caller.wait_for_function(SENDS % 2, timeout=20_000)
    _end(call)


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

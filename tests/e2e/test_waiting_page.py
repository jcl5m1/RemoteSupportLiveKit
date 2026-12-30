"""The page of waiting callers (#2666), with a fake sign-in and a fake API.

It needs only the static files of the backend: no call and no quota.
"""

from __future__ import annotations

import json
import os
import re

import pytest

from playwright.sync_api import Browser, Page, expect

BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
AUTH = """
const user = { email: 'dana@lgitech.net' }; const auth = { currentUser: null }; let changed;
export const getAuth = () => auth; export class GoogleAuthProvider {}
export const getIdToken = async (u) => {
  if (!u) throw new TypeError("Cannot read properties of null (reading 'getIdToken')");
  return 'token-of-dana';
};
export const signInWithPopup = async () => { auth.currentUser = user; changed(user); };
export const signOut = async () => { auth.currentUser = null; changed(null); };
export const onAuthStateChanged = (a, f) => { changed = f; f(a.currentUser); };
"""


class _Api:
    def __init__(self) -> None:
        self.on_duty = False
        self.waiting: list[dict] = []
        self.duty_requests: list[dict] = []
        self.tokens: set[str | None] = set()
        self.rings: str | None = None  # what the page said last
        self.status = 200

    def attach(self, page: Page) -> None:
        def script(body: str):
            return lambda route: route.fulfill(
                body=body, content_type="text/javascript",
                headers={"Access-Control-Allow-Origin": "*"},
            )

        page.route("**/firebase-app.js", script("export const initializeApp = () => ({});"))
        page.route("**/firebase-auth.js", script(AUTH))
        page.route("**/v1/sessions/public-config", lambda r: r.fulfill(json={
            "firebase_api_key": "k", "firebase_auth_domain": "d", "firebase_project_id": "p",
        }))
        page.route(re.compile(r"/v1/support/"), self._answer)

    def _answer(self, route) -> None:
        self.tokens.add(route.request.headers.get("authorization"))
        if self.status != 200:
            route.fulfill(status=self.status, json={})
        elif route.request.url.endswith("/duty"):
            body = json.loads(route.request.post_data)
            self.duty_requests.append(body)
            if body["on_duty"] is not None:
                self.on_duty = body["on_duty"]
            route.fulfill(json={"on_duty": self.on_duty})
        else:
            self.rings = route.request.url.partition("rings=")[2]
            route.fulfill(json={
                "on_duty": self.on_duty, "push_public_key": None, "waiting": self.waiting,
            })


def _caller(name: str = "Sam", alerts: int = 1) -> dict:
    return {
        "session_id": "11111111-2222-3333-4444-555555555555", "caller_name": name,
        "requested_at": "2026-12-30T12:00:00Z", "alerted_at": None, "alerts": alerts,
    }


@pytest.fixture
def opened(browser: Browser):
    page = browser.new_context().new_page()
    api = _Api()
    api.attach(page)
    page.goto(f"{BACKEND_URL}/support-web/waiting/")
    yield page, api
    page.context.close()


def _sign_in(page: Page) -> None:
    page.get_by_role("button", name="Sign in with Google").click()


def test_nothing_without_sign_in(opened) -> None:
    page, api = opened
    expect(page.get_by_role("alert")).to_contain_text("Sign in with your lgitech.net account")
    expect(page.get_by_role("switch")).to_be_hidden()
    assert api.tokens == set()


def test_duty_is_off_and_then_the_page_rings(opened) -> None:
    page, api = opened
    api.waiting = [_caller()]
    _sign_in(page)
    duty = page.get_by_role("switch", name="On duty")
    expect(page.locator("#count")).to_have_text("1 caller waits for a person.")
    expect(duty).to_have_attribute("aria-checked", "false")
    assert page.evaluate("window.testState.rings") == 0
    assert api.tokens == {"Bearer token-of-dana"}

    duty.click()
    expect(duty).to_have_attribute("aria-checked", "true")
    expect(page.locator("#push")).to_contain_text("Keep this page open")
    assert api.duty_requests == [{"on_duty": True, "push_endpoint": None}]
    api.waiting = [_caller(alerts=2)]  # a new alert
    page.wait_for_function("window.testState.rings > 0", timeout=15_000)

    api.waiting = []
    expect(page.locator("#count")).to_have_text("Nobody waits.", timeout=15_000)
    duty.click()
    expect(duty).to_have_attribute("aria-checked", "false")


# As in a normal browser: no sound before a click. (conftest.py permits it.)
SILENT = """(() => { const Real = window.AudioContext; let clicked = false;
document.addEventListener('pointerdown', () => { clicked = true; }, true);
window.tones = 0;
window.AudioContext = class extends Real {
  constructor() { super(); this.ok = false; }
  get state() { return this.ok ? super.state : 'suspended'; }
  async resume() { if (!clicked) return; this.ok = true; await super.resume(); this.onstatechange?.(); }
  createOscillator() { window.tones += 1; return super.createOscillator(); }
}; })()"""


def test_after_a_reload_the_page_says_that_it_is_silent(browser: Browser) -> None:
    """The sign-in stays after a reload, and nobody clicks."""
    page = browser.new_context().new_page()
    api = _Api()
    api.attach(page)
    signed_in = AUTH.replace("currentUser: null }", "currentUser: { email: 'dana@lgitech.net' } }", 1)
    page.route("**/firebase-auth.js", lambda r: r.fulfill(
        body=signed_in, content_type="text/javascript",
        headers={"Access-Control-Allow-Origin": "*"},
    ))
    page.add_init_script(SILENT)
    api.on_duty = True
    api.waiting = [_caller()]
    page.goto(f"{BACKEND_URL}/support-web/waiting/")
    sound = page.get_by_role("button", name="Sound is off")
    expect(sound).to_be_visible()
    page.wait_for_timeout(6_000)
    assert api.rings == "false"
    assert page.evaluate("[window.testState.rings, window.tones]") == [0, 0]
    sound.click()
    expect(sound).to_be_hidden()
    page.wait_for_function("window.tones > 0 && window.testState.rings > 0", timeout=15_000)
    assert api.rings == "true"
    page.context.close()


def test_sign_out_ends_the_duty(opened) -> None:
    page, api = opened
    _sign_in(page)
    page.get_by_role("switch", name="On duty").click()
    expect(page.get_by_role("switch")).to_have_attribute("aria-checked", "true")
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("button", name="Sign in with Google")).to_be_visible()
    expect(page.locator("#view")).to_be_hidden()
    assert api.duty_requests[-1] == {"on_duty": False, "push_endpoint": None}


@pytest.mark.parametrize("change", ["On duty", "Sign out"])
def test_an_old_answer_does_not_switch_the_duty_on(opened, change) -> None:
    """The list was asked before the change, and its answer comes after it."""
    page, api = opened
    held = []

    def hold(route) -> None:
        if held:
            route.fallback()
        else:
            held.append(route)

    _sign_in(page)
    duty = page.get_by_role("switch", name="On duty")
    duty.click()
    expect(duty).to_have_attribute("aria-checked", "true")
    page.wait_for_timeout(500)
    page.route(re.compile(r"/v1/support/waiting"), hold)
    for _ in range(80):
        page.wait_for_timeout(100)
        if held:
            break
    page.evaluate(
        "id => document.getElementById(id).click()", "duty" if change == "On duty" else "signOut"
    )
    page.wait_for_timeout(300)
    held[0].fulfill(json={"on_duty": True, "push_public_key": None, "waiting": []})
    page.wait_for_timeout(1_000)
    assert api.on_duty is False
    assert [r["on_duty"] for r in api.duty_requests] == [True, False]


@pytest.mark.parametrize("status", [200, 500])
def test_after_the_sign_out_the_page_is_quiet(opened, status) -> None:
    """The list was asked before the sign-out. Its answer comes after it, and shows no
    name and no technical error. The page also does not ask again."""
    page, api = opened
    held = []
    _sign_in(page)
    expect(page.locator("#count")).to_have_text("Nobody waits.")
    page.route(re.compile(r"/v1/support/waiting"), lambda route: held.append(route))
    for _ in range(80):
        page.wait_for_timeout(100)
        if held:
            break
    page.get_by_role("button", name="Sign out").click()
    message = page.get_by_role("alert")
    expect(message).to_contain_text("Sign in with your lgitech.net account")
    held[0].fulfill(status=status, json={
        "on_duty": True, "push_public_key": None, "waiting": [_caller()],
    })
    page.wait_for_timeout(7_000)
    expect(message).to_have_text("Sign in with your lgitech.net account to see the callers.")
    expect(page.locator("#callers li")).to_have_count(0)
    assert len(held) == 1
    assert api.on_duty is False


def test_sign_out_also_after_an_error(opened) -> None:
    page, api = opened
    _sign_in(page)
    expect(page.locator("#count")).to_have_text("Nobody waits.")
    api.status = 403
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("button", name="Sign in with Google")).to_be_visible()
    expect(page.locator("#view")).to_be_hidden()
    expect(page.get_by_role("alert")).to_contain_text("did not confirm the end of your duty")


def test_the_name_is_text_and_join_uses_the_normal_page(opened) -> None:
    page, api = opened
    name = "<img src=x onerror=window.pwned=1>"
    api.waiting = [_caller(name)]
    _sign_in(page)
    expect(page.locator("#callers li")).to_contain_text(name)
    assert page.locator("#callers img").count() == 0
    assert page.evaluate("window.pwned") is None
    link = page.get_by_role("link", name="Join the call of")
    assert link.get_attribute("href").endswith("/?session=" + _caller()["session_id"])


def test_an_account_that_is_not_permitted(opened) -> None:
    page, api = opened
    api.status = 403
    _sign_in(page)
    expect(page.get_by_role("alert")).to_contain_text("This account cannot see callers")
    expect(page.locator("#callers li")).to_have_count(0)

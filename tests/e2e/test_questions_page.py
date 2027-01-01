"""The page with the questions of callers (#2907), with a fake sign-in and a fake API.

It needs only the static files of the backend: no call and no quota.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import pytest

from playwright.sync_api import Browser, Page, expect
from test_waiting_page import AUTH, BACKEND_URL

EVIL = "<img src=x onerror=\"window.hacked=1\"> <script>window.hacked=1</script>"
WORDS = "Yes, I accept sole responsibility for my actions."


def _row(**kw) -> dict:
    return {
        "id": 1, "session_id": "11111111-2222-3333-4444-555555555555",
        "asked_at": "2027-01-01T12:00:00Z", "question": "Q", "answer": "A", "follow_up": [],
        "emergency": False, "risk": None, "responsibility": None, "no_answer": False,
        "supporter_spoke": False, "has_call_page": False, **kw,
    }


ROWS = [
    _row(question=EVIL, answer=EVIL, emergency=True, has_call_page=True),
    _row(
        risk="accepted",
        follow_up=[{"role": "caller", "text": WORDS}, {"role": "agent", "text": EVIL}],
        responsibility={
            "accepted": True, "text_version": "risk-v1", "question": "Q", "words": WORDS + EVIL,
            "occurred_at": "2027-01-01T12:00:05Z", "received_at": "2027-01-01T12:00:05Z",
        },
    ),
    _row(risk="no_record"),
    _row(answer=None, no_answer=True),
]


BOOKED = [
    {
        "id": n, "session_id": "11111111-2222-3333-4444-555555555555", "caller_name": EVIL,
        "occurred_at": "2027-01-01T12:00:00Z", "preferred_time": EVIL, "contact": EVIL,
        "question": EVIL, "email_state": state, "email_error": error, "attempts": 1,
        "sent_at": None,
    }
    for n, (state, error) in enumerate(
        [("pending", None), ("sent", None), ("failed", "smtp_550"), ("failed", "result_unknown")]
    )
]


@pytest.fixture
def opened(browser: Browser):
    page = browser.new_context(viewport={"width": 360, "height": 740}).new_page()
    asked: list[dict] = []

    def script(body: str):
        return lambda route: route.fulfill(
            body=body, content_type="text/javascript",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    def answer(route) -> None:
        url = urlparse(route.request.url)
        assert route.request.headers["authorization"] == "Bearer token-of-dana"
        asked.append({"path": url.path, **{k: v[0] for k, v in parse_qs(url.query).items()}})
        if url.path.endswith("/appointments"):
            route.fulfill(json={"appointments": BOOKED, "email_on": False, "next_before_id": None})
        elif url.path.endswith(".csv"):
            route.fulfill(body="Time\n", content_type="text/csv", headers={"X-Truncated": "true"})
        else:
            more = "cursor" not in url.query
            route.fulfill(json={"questions": ROWS if more else ROWS[:1],
                                "next_cursor": "c1" if more else None})

    page.route("**/firebase-app.js", script("export const initializeApp = () => ({});"))
    page.route("**/firebase-auth.js", script(AUTH))
    page.route("**/v1/sessions/public-config", lambda r: r.fulfill(json={
        "firebase_api_key": "k", "firebase_auth_domain": "d", "firebase_project_id": "p",
    }))
    page.route(re.compile(r"/v1/admin/(questions|appointments)"), answer)
    page.goto(f"{BACKEND_URL}/support-web/questions/")
    yield page, asked
    page.context.close()


def _sign_in(page: Page) -> None:
    page.get_by_role("button", name="Sign in with Google").click()
    expect(page.locator("#list li")).to_have_count(len(ROWS))


def test_nothing_without_sign_in(opened) -> None:
    page, asked = opened
    expect(page.locator("#message")).to_contain_text("Sign in with your lgitech.net account")
    expect(page.locator("#view")).to_be_hidden()
    assert asked == []


def test_the_words_of_a_caller_are_only_text(opened) -> None:
    page, asked = opened
    _sign_in(page)
    assert asked[0]["show"] == "review"
    rows = page.locator("#list li")
    expect(rows.nth(0)).to_contain_text(EVIL)
    expect(rows.nth(0)).to_contain_text("Emergency (declined)")
    expect(rows.nth(0).get_by_role("link")).to_have_attribute(
        "href", "../failures/#11111111-2222-3333-4444-555555555555"
    )
    expect(rows.nth(1).locator(".record")).to_contain_text("text risk-v1. Exact words: “" + WORDS)
    expect(rows.nth(1).locator(".tag")).to_have_text("Responsibility accepted")
    expect(rows.nth(2).locator(".tag")).to_have_text("Record missing")
    expect(rows.nth(3).locator(".tag")).to_have_text("No answer")
    assert page.locator("#list img, #list script").count() == 0
    assert page.evaluate("window.hacked") is None
    # No sideways scroll on a phone.
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_filters_pages_and_file(opened) -> None:
    page, asked = opened
    _sign_in(page)
    page.get_by_role("button", name="Show more").click()
    expect(page.locator("#list li")).to_have_count(len(ROWS) + 1)
    assert asked[-1]["cursor"] == "c1"
    page.get_by_role("button", name="All questions").click()
    expect(page.locator("#list li")).to_have_count(len(ROWS))
    page.get_by_label("Search the words").fill("50% & more")
    page.get_by_role("button", name="Search", exact=True).click()
    page.wait_for_function("document.querySelectorAll('#list li').length === 4")
    with page.expect_download() as download:
        page.get_by_role("button", name="Download CSV").click()
    assert download.value.suggested_filename == "questions.csv"
    expect(page.locator("#message")).to_contain_text("only the newest 5000")
    assert asked[-1] == {
        "path": asked[-1]["path"], "show": "all", "q": "50% & more",
    } and asked[-1]["path"].endswith("/v1/admin/questions/export.csv")


def test_appointments(opened) -> None:
    page, asked = opened
    page.goto(page.url + "?show=appointments")  # the link in the email
    _sign_in(page)
    assert asked[-1]["path"].endswith("/v1/admin/appointments")
    rows = page.locator("#list li")
    expect(rows.locator(".tag")).to_have_text(
        ["Email pending", "Email sent", "Email failed", "Email failed"]
    )
    expect(rows.nth(0)).to_contain_text(f"Contact: {EVIL}")
    expect(rows.nth(2)).to_contain_text("Last error: smtp_550. No email arrived.")
    expect(rows.nth(3)).to_contain_text("look in the support mailbox")
    expect(page.locator("#emailOff")).to_be_visible()
    expect(page.get_by_role("button", name="Download CSV")).to_be_hidden()
    assert page.evaluate("window.hacked") is None
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.get_by_role("button", name="Emergency and risky").click()
    expect(rows.first).to_contain_text("Emergency (declined)")
    expect(page.locator("#emailOff")).to_be_hidden()

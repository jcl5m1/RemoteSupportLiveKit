"""pytest-playwright configuration for the e2e harness."""

from __future__ import annotations

import os

import pytest

# Local test environment (scripts/testenv/): LiveKit is on a private address.
# A page Playwright serves through page.route() has no source IP, so Chrome
# treats it as public and its private-network checks block the LiveKit
# connection. Production uses a public LiveKit URL and doesn't need this.
_LOCAL_NETWORK_ARGS = (
    [
        "--disable-features=BlockInsecurePrivateNetworkRequests,PrivateNetworkAccessSendPreflights,"
        + "PrivateNetworkAccessRespectPreflightResults,LocalNetworkAccessChecks"
    ]
    if os.environ.get("E2E_LOCAL_NETWORK") == "1"
    else []
)


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    """Force Chromium to use fake camera/mic so tests run headless without real A/V hardware."""
    return {
        **browser_type_launch_args,
        "args": [
            *(browser_type_launch_args.get("args") or []),
            "--use-fake-device-for-media-stream",
            "--use-fake-ui-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            *_LOCAL_NETWORK_ARGS,
        ],
    }


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    """Grant camera/mic permissions in every browser context."""
    return {
        **browser_context_args,
        "permissions": [*(browser_context_args.get("permissions") or []), "camera", "microphone"],
    }


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "quota: spends finite LiveKit Cloud quota (AI agent inference, recording egress); "
        "run weekly, not nightly -- select with -m quota / exclude with -m 'not quota'",
    )

"""Synthetic browser smoke test for an already-running loopback vision stack."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

DISPLAY_NAME = "Vision demo"
AGENT_IDENTITY = "agent-vision-demo"
FALLBACK = "I couldn't get a reliable view or answer in time. Please try again."
FIXTURE_ALIAS = "vision-0000000000"
WRONG_ALIAS = "vision-1111111111"
SDK = "https://cdn.jsdelivr.net/npm/livekit-client@2.x/dist/livekit-client.umd.min.js"


CHROMIUM_FIXTURE = """(() => {
    const Original = window.RTCPeerConnection;
    window.RTCPeerConnection = class extends Original {
        constructor(config) { super({...config, iceServers: []}); }
        setConfiguration(config) { super.setConfiguration({...config, iceServers: []}); }
    };
    // Use real browser media tracks from our own drawn pictures. The actual app
    // publishes them over WebRTC exactly as it does a browser camera track.
    const camera = document.createElement('canvas');
    camera.width = 640;
    camera.height = 480;
    const ctx = camera.getContext('2d');
    let scene = 0, pulse = false;
    function draw() {
        ctx.fillStyle = '#f2f2f2';
        ctx.fillRect(0, 0, 640, 480);
        if (scene === 0) {
            ctx.fillStyle = '#d91821';
            ctx.beginPath();
            ctx.moveTo(320, 54);
            ctx.lineTo(130, 410);
            ctx.lineTo(510, 410);
            ctx.fill();
        } else {
            ctx.fillStyle = '#16a640';
            ctx.fillRect(150, 70, 340, 340);
        }
        // Keep the track producing frames even with a stationary subject.
        ctx.fillStyle = (pulse = !pulse) ? '#ddd' : '#eee';
        ctx.fillRect(0, 0, 12, 12);
    }
    window.setVisionFixture = value => { scene = value; draw(); };
    draw();
    setInterval(draw, 60);
    const getMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async constraints => {
        if (!constraints.video) return getMedia(constraints);
        const stream = camera.captureStream(15);
        if (constraints.audio) {
            const audio = await getMedia({video: false, audio: constraints.audio});
            for (const track of audio.getAudioTracks()) stream.addTrack(track);
        }
        return stream;
    };
})();"""


@asynccontextmanager
async def vision_agent(
    args, tester, *, timeout: float, settings_file: str | None = None, expect_refused=False
):
    repo = Path(__file__).resolve().parents[2]
    mode = (
        ["--settings-file", settings_file]
        if settings_file
        else [
            "--call-id",
            args.call_id,
            "--backend-url",
            args.backend_url,
            "--tester-identity",
            tester["identity"],
            "--tester-sid",
            tester["sid"],
        ]
    )
    # Never inherit provider or borrowed backend credentials into the guest.
    env = {key: os.environ[key] for key in ("PATH", "LANG", "HOME", "TMPDIR") if key in os.environ}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-m",
        "agent.vision_agent",
        *mode,
        "--model-url",
        args.model_url,
        "--timeout",
        str(timeout),
        cwd=repo / "agent",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    ready = asyncio.Event()
    statuses: asyncio.Queue[str] = asyncio.Queue()
    refused = False

    async def read_agent():
        nonlocal refused
        assert proc.stdout is not None
        try:
            async for line in proc.stdout:
                if b" camera_ready" in line:
                    ready.set()
                if b" alias_pairing_refused:" in line:
                    refused = True
                if b" answer status=" in line:
                    status = line.decode().strip()
                    statuses.put_nowait(status)
                    print(status, flush=True)
                if b" agent_stopped " in line or b" pair_closed reason=" in line:
                    print(line.decode().strip(), flush=True)
        finally:
            ready.set()  # A failed connect should fail immediately, not at the timeout.

    drain = asyncio.create_task(read_agent())
    try:
        if expect_refused:
            assert await asyncio.wait_for(proc.wait(), 8) == 1
            await drain
            assert refused and statuses.empty()
        else:
            await asyncio.wait_for(ready.wait(), 25)
            if drain.done():
                raise RuntimeError("vision agent exited before receiving video")
        yield statuses, proc
    finally:
        if proc.returncode is None:
            proc.send_signal(signal.SIGINT)  # Normal operator shutdown disconnects the guest.
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        await drain


async def ask(page, question: str, expected: int) -> str:
    start = time.monotonic()
    chat = page.locator("#chatInput")
    await chat.fill(question)
    await chat.press("Enter")
    await page.wait_for_function(
        "([name, n]) => testState.chatMessages.filter(m => !m.mine && m.name === name).length === n",
        arg=[DISPLAY_NAME, expected],
        timeout=40_000,
    )
    answer = await page.evaluate(
        "name => testState.chatMessages.filter(m => !m.mine && m.name === name).at(-1).text",
        DISPLAY_NAME,
    )
    assert (
        await page.locator("#chatMessages .chat-msg:not(.mine) .body").last.text_content() == answer
    )
    print(f"browser_turn={expected} total_s={time.monotonic() - start:.3f}", flush=True)
    return answer


def local_template(args) -> str:
    template = args.settings_file.read_text(encoding="utf-8")
    fields = dict(line.split("=", 1) for line in template.splitlines() if line)
    url = urlsplit(fields["LIVEKIT_URL"])
    if (
        url.scheme != "ws"
        or url.netloc != f"127.0.0.1:{url.port}"
        or url.path
        or url.query
        or url.fragment
        or fields["LIVEKIT_ROOM"] != f"call_{args.call_id}"
        or any(key.startswith("LIVEKIT_TESTER_") for key in fields)
    ):
        raise ValueError("use an unpaired loopback settings template for the fixture room")
    return template.rstrip("\n") + "\n"


async def join(page, args, name):
    await page.goto(f"{args.backend_url}/?call={args.call_id}")
    await page.locator("#prejoin:not([hidden])").wait_for()
    await page.locator("#nameInput").fill(name)
    await page.locator("#joinCallBtn").click()
    await page.wait_for_function(
        """() => testState.connected &&
        testState.room.localParticipant.getTrackPublication('camera')
        ?.track?.mediaStreamTrack?.readyState === 'live'""",
        timeout=25_000,
    )


async def smoke(args):
    template = local_template(args)
    js_bundle = args.bundle.read_bytes()
    async with async_playwright() as play:
        browser = await play.chromium.launch(
            executable_path=args.chromium,
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            ],
        )
        context = await browser.new_context(
            permissions=["camera", "microphone"], service_workers="block"
        )

        async def local_requests(route):
            url = route.request.url
            if url == SDK:
                await route.fulfill(body=js_bundle, content_type="application/javascript")
            elif url == f"{args.backend_url}/v1/calls/{args.call_id}/events":
                # No synthetic chat persistence. The backend/real web join are unchanged.
                await route.fulfill(status=202, json={"accepted": True})
            elif url.startswith(args.backend_url + "/"):
                await route.continue_()
            else:
                await route.abort()

        await context.route("**/*", local_requests)
        await context.add_init_script(CHROMIUM_FIXTURE)
        page = await context.new_page()
        await join(page, args, FIXTURE_ALIAS)
        tester = await page.evaluate("""() => {
            const {identity, sid} = testState.room.localParticipant;
            return {identity, sid};
        }""")
        await page.locator("#chatBtn").click()
        call_url = f"{args.backend_url}/v1/calls/{args.call_id}"
        try:
            async with vision_agent(args, tester, timeout=0.12) as (records, _):
                assert await ask(page, "What shape do you see?", 1) == FALLBACK
                assert "status=timeout " in await asyncio.wait_for(records.get(), 2)
                print("local guest pairing and deadline fallback correct", flush=True)
            await page.wait_for_function(
                "testState.room.remoteParticipants.size === 0", timeout=10_000
            )
            with NamedTemporaryFile(
                mode="w", dir=args.settings_file.parent, encoding="utf-8"
            ) as settings:

                def write_alias(alias):
                    settings.seek(0)
                    settings.write(template + f"LIVEKIT_TESTER_ALIAS={alias}\n")
                    settings.truncate()
                    settings.flush()

                async def refused():
                    async with vision_agent(
                        args, None, timeout=25, settings_file=settings.name, expect_refused=True
                    ):
                        assert not await page.evaluate(
                            "id => testState.room.remoteParticipants.has(id)", AGENT_IDENTITY
                        )

                write_alias(WRONG_ALIAS)
                await refused()
                print("alias lookup refused wrong name in real room", flush=True)
                write_alias(FIXTURE_ALIAS)
                other = await context.new_page()
                try:
                    await join(other, args, FIXTURE_ALIAS)
                    await page.wait_for_function(
                        "testState.room.remoteParticipants.size === 1", timeout=10_000
                    )
                    await refused()
                    print("alias lookup refused ambiguous real room", flush=True)
                    await other.locator("#hangupBtn").click(timeout=3_000)
                finally:
                    await other.close()
                await page.wait_for_function(
                    "testState.room.remoteParticipants.size === 0", timeout=10_000
                )
                async with vision_agent(args, None, timeout=25, settings_file=settings.name) as (
                    records,
                    proc,
                ):
                    first = await ask(page, "What shape and color do you see? Answer briefly.", 2)
                    assert "status=ok " in await asyncio.wait_for(records.get(), 2)
                    assert all(
                        re.search(word, first, re.IGNORECASE) for word in (r"\bred\b", r"\btriang")
                    ), "red triangle was not identified"
                    print("keyed first view: red triangle identified", flush=True)
                    await page.evaluate("setVisionFixture(1)")
                    await page.wait_for_timeout(
                        1200
                    )  # Let the new view reach the agent before t=0.
                    second = await ask(page, "And now?", 3)
                    assert "status=ok " in await asyncio.wait_for(records.get(), 2)
                    assert all(
                        re.search(word, second, re.IGNORECASE)
                        for word in (r"\bgreen\b", r"\bsquare\b")
                    ), "changed-view follow-up was not identified"
                    assert not re.search(r"\btriang", second, re.IGNORECASE)
                    print("keyed changed-view follow-up: green square identified", flush=True)
                    assert proc.returncode is None and await page.evaluate(
                        "id => testState.room.remoteParticipants.has(id)", AGENT_IDENTITY
                    ), "the keyed agent must still be connected at hangup"
                    async with page.expect_response(
                        lambda r: r.url == call_url + "/end" and r.request.method == "POST",
                        timeout=10_000,
                    ) as ended:
                        await page.locator("#hangupBtn").click(timeout=3_000)
                    assert (await ended.value).status == 202 and await page.evaluate(
                        "testState.endedSession"
                    )
                    assert await asyncio.wait_for(proc.wait(), 8) == 0, (
                        "agent did not leave on hangup"
                    )
                    info = await page.request.get(call_url)
                    assert info.ok and not (await info.json())["room_active"], (
                        "call still live after hangup"
                    )
                    print(
                        "browser hangup ended room; active keyed agent exited without a signal",
                        flush=True,
                    )
        finally:
            await context.close()
            await browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--bundle", type=Path, required=True, help="local LiveKit JS UMD bundle")
    parser.add_argument("--backend-url", required=True)
    parser.add_argument("--model-url", required=True)
    parser.add_argument(
        "--settings-file",
        type=Path,
        required=True,
        help="owner-only synthetic local settings, without tester fields",
    )
    parser.add_argument("--call-id", default="vision-local")
    args = parser.parse_args()
    for value in (args.backend_url, args.model_url):
        url = urlsplit(value)
        if (
            url.scheme != "http"
            or url.netloc != f"127.0.0.1:{url.port}"
            or url.path
            or url.query
            or url.fragment
        ):
            parser.error("use loopback URLs with explicit ports")
    asyncio.run(smoke(args))


if __name__ == "__main__":
    main()

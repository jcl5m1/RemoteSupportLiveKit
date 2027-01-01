"""Appointment requests and the email about them, with a fake SMTP server (#2909)."""

from __future__ import annotations

import asyncio
import email
import email.policy
import logging
import socketserver
import ssl
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import select, text, update

from app.config import Settings, get_settings
from app.deps import require_admin
from app.models import AppointmentRequest, MediaAccess, Session, SessionState
from app.services import appointments

KEY = {"X-Service-Key": get_settings().service_api_key}
URL = "/v1/admin/appointments"
START = datetime(2027, 1, 1, 12, tzinfo=UTC)


class _Smtp:
    """A mail server on a free port. ``answers``: the reply to a command, in place of the
    good one. "" closes the connection."""

    def __init__(self, tmp_path) -> None:
        self.answers: dict[str, str] = {}
        self.tls = True
        self.auth = False
        self.mails: list[bytes] = []
        self.commands: list[tuple[str, bool]] = []  # the command, and if it was encrypted
        self.before_text = lambda: None
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256())
        )
        self.cert = tmp_path / "cert.pem"
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file = tmp_path / "key.pem"
        key_file.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key_file)
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    fake._talk(self.request, context)
                except OSError:
                    pass  # the client refused the certificate

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _talk(self, sock, context) -> None:
        secure = False
        file = sock.makefile("rb")

        def say(line: str) -> None:
            sock.sendall(line.encode() + b"\r\n")

        say("220 localhost")
        while line := file.readline():
            command = line.decode().strip()
            word = command.split(":")[0].split(" ")[0].upper()
            self.commands.append((command, secure))
            good = {
                "EHLO": "250-localhost\r\n250 STARTTLS" if self.tls and not secure
                else "250-localhost\r\n250 AUTH PLAIN" if self.auth else "250 localhost",
                "AUTH": "235 welcome",
                "STARTTLS": "220 go", "DATA": "354 go", "QUIT": "221 bye",
            }.get(word, "250 ok")
            answer = self.answers.get(word, good)
            if not answer:
                sock.close()
                return
            say(answer)
            if word == "STARTTLS" and answer.startswith("220"):
                sock = context.wrap_socket(sock, server_side=True)
                file, secure = sock.makefile("rb"), True
            elif word == "DATA" and answer.startswith("354"):
                lines = []
                while (part := file.readline()) != b".\r\n":
                    lines.append(part)
                self.before_text()
                end = self.answers.get("TEXT", "250 ok")
                if end[:1] in ("2", ""):  # "": the server has it, but the answer is lost
                    self.mails.append(b"".join(lines))
                if not end:
                    sock.close()
                    return
                say(end)


@pytest.fixture
async def smtp(monkeypatch, app, db, support_user, tmp_path):
    await db.execute(text("TRUNCATE sessions, media_access CASCADE"))
    await db.commit()
    server = _Smtp(tmp_path)
    for name, value in {
        "smtp_host": "localhost", "smtp_port": server.server.server_address[1],
        "smtp_ehlo_name": "backend.example.com", "mail_from": "ExpertHelp <from@example.com>",
        "support_mailbox": "team@example.com", "app_link_host": "help.example.com",
        "public_base_path": "/livekit",
    }.items():
        monkeypatch.setattr(appointments.settings, name, value)
    monkeypatch.setattr(
        appointments, "_tls_context", lambda: ssl.create_default_context(cafile=server.cert)
    )
    yield server
    server.server.shutdown()
    server.server.server_close()


def _body(n: int = 1, **kw) -> dict:
    return {
        "client_event_id": f"event-id-{n}", "preferred_time": "Tomorrow after lunch",
        "contact": "+1 555 0100", "question": "How do I change a fuse?",
        "occurred_at": START.isoformat(), **kw,
    }


async def _session(db, **kw) -> uuid.UUID:
    kw = {"state": SessionState.COMPLETED, "started_at": START, "caller_name": "Sam", **kw}
    session = Session(room_name=f"rs_{uuid.uuid4().hex}", **kw)
    db.add(session)
    await db.commit()
    return session.id


async def _ask(client, sid, n: int = 1, headers=KEY, **kw):
    return await client.post(
        f"/v1/sessions/{sid}/appointment", json=_body(n, **kw), headers=headers
    )


async def _row(db) -> AppointmentRequest:
    return (
        await db.execute(select(AppointmentRequest).execution_options(populate_existing=True))
    ).scalar_one()


async def _make_due(db) -> None:
    await db.execute(update(AppointmentRequest).values(next_attempt_at=datetime.now(UTC)))
    await db.commit()


def _errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


# --- the request -------------------------------------------------------------


async def test_it_is_stored_one_time_and_three_in_a_call(client, db, smtp) -> None:
    sid = await _session(db)
    first = await _ask(client, sid)
    assert (first.status_code, first.json()) == (
        200, {"client_event_id": "event-id-1", "state": "stored", "duplicate": False},
    )
    again = await _ask(client, sid, preferred_time="Never")
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert (await _row(db)).preferred_time == "Tomorrow after lunch"
    both = await asyncio.gather(*(_ask(client, sid, n) for n in (2, 3, 4)))
    assert sorted(r.status_code for r in both) == [200, 200, 429]
    assert (await _ask(client, sid)).status_code == 200  # a retry is no new request
    assert (await _ask(client, await _session(db))).status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"preferred_time": " "}, {"preferred_time": "a" * 501}, {"contact": ""},
        {"contact": "1" * 201}, {"question": "a" * 2001}, {"contact": "\x00"},
        {"occurred_at": "0001-01-01T00:00:00+14:00"}, {"occurred_at": "9999-12-31T23:59:59-14:00"},
        {"occurred_at": "2027-01-01T12:00:00"}, {"client_event_id": "x"},
    ],
)
async def test_bad_input(client, db, smtp, change) -> None:
    assert (await _ask(client, await _session(db), **change)).status_code == 422


async def test_a_zero_character_is_left_out(client, db, smtp) -> None:
    assert (await _ask(client, await _session(db), question="a\x00b")).status_code == 200
    assert (await _row(db)).question == "ab"


@pytest.mark.parametrize("value,port", [("", 587), (" ", 587), ("25", 25)])
def test_an_empty_port_is_the_usual_one(monkeypatch, value, port) -> None:
    monkeypatch.setenv("SMTP_PORT", value)
    assert Settings().smtp_port == port


async def test_who_can_send_and_read(app, client, db, smtp) -> None:
    sid = await _session(db)
    for headers in ({}, {"X-Service-Key": "x"}, {"Authorization": "Bearer t"}):
        assert (await _ask(client, sid, headers=headers)).status_code == 401
    assert (await _ask(client, uuid.uuid4())).status_code == 404
    app.dependency_overrides.clear()
    assert (await client.get(URL)).status_code == 401
    assert (await client.get(URL, headers=KEY)).status_code == 401


# --- the email ---------------------------------------------------------------


async def test_the_email(client, db, smtp) -> None:
    sid = await _session(db)
    await _ask(client, sid, contact="sam.doe@example.org", question="Größe?\n.\nContact: evil")
    assert await appointments.send_due() == 1
    assert await appointments.send_due() == 0
    (raw,) = smtp.mails
    mail = email.message_from_bytes(raw, policy=email.policy.default)
    assert mail["Subject"] == "ExpertHelp: a caller asks for an appointment"
    assert (mail["To"], mail["Reply-To"]) == ("team@example.com", "sam.doe@example.org")
    assert str(sid) in mail["Message-ID"]
    lines = mail.get_content().splitlines()
    for line in (
        "Caller:         Sam", "Preferred time: Tomorrow after lunch",
        "Contact:        sam.doe@example.org", "Question:       Größe? . Contact: evil",
        "Time of the call: 2027-01-01 12:00 UTC", f"Call id:          {sid}",
        "All requests:     https://help.example.com/livekit/support-web/questions/"
        "?show=appointments",
    ):
        assert line in lines
    # Nothing but the greeting went out without TLS.
    assert [c for c, secure in smtp.commands if not secure] == [
        "ehlo backend.example.com", "STARTTLS",
    ]
    assert [c for c, secure in smtp.commands if secure][:3] == [
        "ehlo backend.example.com", "mail FROM:<from@example.com>", "rcpt TO:<team@example.com>",
    ]
    row = await _row(db)
    assert (row.email_state, row.attempts, row.last_error) == ("sent", 1, None)
    assert row.sent_at is not None


@pytest.mark.parametrize(
    "contact",
    [
        "+1 555 0100", "sam@example.org\r\nBcc: x@example.org", "sam@example.org, x@example.org",
        "Sam <sam@example.org>", "sam at example.org", "sam@example", "sam@exämple.org",
    ],
)
async def test_other_contacts_make_no_header(client, db, smtp, contact) -> None:
    await _ask(client, await _session(db, caller_name="Sam\r\nBcc: y@example.org"), contact=contact)
    await appointments.send_due()
    mail = email.message_from_bytes(smtp.mails[0], policy=email.policy.default)
    assert mail["Reply-To"] is None and mail["Bcc"] is None
    assert "Caller:         Sam Bcc: y@example.org" in mail.get_content().splitlines()
    assert [c for c, _ in smtp.commands if c.startswith("rcpt")] == ["rcpt TO:<team@example.com>"]


@pytest.mark.parametrize("case", ["no STARTTLS", "STARTTLS refused", "bad certificate"])
async def test_without_tls_nothing_goes_out(client, db, smtp, monkeypatch, case) -> None:
    smtp.tls = case != "no STARTTLS"
    if case == "STARTTLS refused":
        smtp.answers["STARTTLS"] = "454 not now"
    if case == "bad certificate":
        monkeypatch.setattr(appointments, "_tls_context", ssl.create_default_context)
    await _ask(client, await _session(db))
    await appointments.send_due()
    assert smtp.mails == [] and not any("FROM" in c for c, _ in smtp.commands)
    row = await _row(db)
    assert (row.email_state, row.last_error) == ("pending", {
        "no STARTTLS": "SMTPNotSupportedError", "STARTTLS refused": "smtp_454",
        "bad certificate": "SSLCertVerificationError",
    }[case])


@pytest.mark.parametrize("step", ["MAIL", "RCPT", "DATA", "TEXT"])
async def test_a_temporary_error_is_tried_again(client, db, smtp, step) -> None:
    await _ask(client, await _session(db))
    smtp.answers[step] = "451 later"
    for minutes in (1, 5, 30, 120, 120):
        before = datetime.now(UTC)
        assert await appointments.send_due() == 1
        row = await _row(db)
        assert (row.email_state, row.last_error) == ("pending", "smtp_451")
        assert timedelta(0) <= row.next_attempt_at - before - timedelta(minutes=minutes) < (
            timedelta(seconds=30)
        )
        assert await appointments.send_due() == 0  # not before its time
        await _make_due(db)
    smtp.answers.clear()
    assert await appointments.send_due() == 1
    row = await _row(db)
    assert (row.email_state, row.attempts, len(smtp.mails)) == ("sent", 6, 1)


async def test_it_gives_up_after_48_hours(client, db, smtp, caplog) -> None:
    assert sum(appointments.RETRY_MINUTES) == 36 + 48 * 60
    await _ask(client, await _session(db))
    smtp.answers["MAIL"] = ""
    await db.execute(update(AppointmentRequest).values(attempts=len(appointments.RETRY_MINUTES)))
    await db.commit()
    await appointments.send_due()
    row = await _row(db)
    assert (row.email_state, row.last_error) == ("failed", "SMTPServerDisconnected")
    assert len(_errors(caplog)) == 1


@pytest.mark.parametrize("step", ["RCPT", "TEXT"])
async def test_a_permanent_error(client, db, smtp, caplog, step) -> None:
    await _ask(client, await _session(db), contact="sam@example.org")
    smtp.answers[step] = "550 no team@example.com"
    await appointments.send_due()
    row = await _row(db)
    assert (row.email_state, row.last_error, smtp.mails) == ("failed", "smtp_550", [])
    assert _errors(caplog) == [f"appointment email failed: request={row.id} code=smtp_550"]
    assert "example" not in caplog.text and "fuse" not in caplog.text
    await _make_due(db)
    assert await appointments.send_due() == 0
    (shown,) = (await client.get(URL)).json()["appointments"]
    assert (shown["email_state"], shown["email_error"]) == ("failed", "smtp_550")


@pytest.mark.parametrize(
    "step,answer",
    [
        ("EHLO", "550 go away"), ("AUTH", "535 5.7.8 wrong password"), ("MAIL", "550 no sender"),
        ("MAIL", "550 5.7.1 relay denied"), ("RCPT", "550-5.7.1 relay denied\r\n550 5.7.1 x"),
        ("TEXT", "550 5.7.1 blocked"),
    ],
)
async def test_a_wrong_setting_is_tried_again(
    client, db, smtp, monkeypatch, caplog, step, answer
) -> None:
    if step == "AUTH":
        smtp.auth = True
        monkeypatch.setattr(appointments.settings, "smtp_user", "u")
        monkeypatch.setattr(appointments.settings, "smtp_password", "secret-word")
    await _ask(client, await _session(db))
    smtp.answers[step] = answer
    await appointments.send_due()
    row = await _row(db)
    assert (row.email_state, smtp.mails, _errors(caplog)) == ("pending", [], [])
    assert row.last_error and "secret" not in caplog.text
    smtp.answers.clear()
    await _make_due(db)
    await appointments.send_due()
    assert ((await _row(db)).email_state, len(smtp.mails)) == ("sent", 1)


async def test_no_second_email_if_the_answer_is_lost(client, db, smtp, caplog) -> None:
    await _ask(client, await _session(db))
    smtp.answers["TEXT"] = ""
    await appointments.send_due()
    await _make_due(db)
    assert await appointments.send_due() == 0
    row = await _row(db)
    assert (row.email_state, row.last_error, len(smtp.mails)) == ("failed", "result_unknown", 1)
    assert len(_errors(caplog)) == 1


async def test_two_workers_send_one_email_for_each_request(client, db, smtp) -> None:
    sid = await _session(db)
    for n in (1, 2, 3):
        await _ask(client, sid, n)
    tries = await asyncio.gather(*(appointments.send_due() for _ in range(4)))
    assert sum(tries) == len(smtp.mails) == 3


async def test_restart_before_the_text(client, db, smtp) -> None:
    """The worker stopped after its claim: the next one sends, but not too early."""
    await _ask(client, await _session(db))
    old = await appointments._claim()
    assert old is not None and await appointments.send_due() == 0
    await _make_due(db)
    assert await appointments.send_due() == 1
    # The old worker was only slow. It lost the row, so it stops before the text.
    assert await appointments._change(old, "pending", email_state="sending") is False
    assert len(smtp.mails) == 1


async def test_restart_while_the_text_goes_out(client, db, smtp, caplog) -> None:
    await _ask(client, await _session(db))
    claim = await appointments._claim()
    assert await appointments._change(claim, "pending", email_state="sending")
    (shown,) = (await client.get(URL)).json()["appointments"]
    assert shown["email_state"] == "pending"
    assert await appointments.send_due() == 0  # the claim is still good
    await _make_due(db)
    assert await appointments.send_due() == 0
    row = await _row(db)
    assert (row.email_state, row.last_error, smtp.mails) == ("failed", "result_unknown", [])
    assert len(_errors(caplog)) == 1


async def test_a_stop_of_the_backend_waits_for_the_result(client, db, smtp) -> None:
    await _ask(client, await _session(db))
    at_text, go = threading.Event(), threading.Event()
    smtp.before_text = lambda: (at_text.set(), go.wait(5))
    worker = asyncio.create_task(appointments.watch())
    await asyncio.to_thread(at_text.wait, 5)
    worker.cancel()
    await asyncio.sleep(0.05)
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert ((await _row(db)).email_state, len(smtp.mails)) == ("sent", 1)


@pytest.mark.parametrize("name", ["smtp_host", "mail_from", "support_mailbox"])
async def test_email_off_keeps_the_request(client, db, smtp, monkeypatch, name) -> None:
    monkeypatch.setattr(appointments.settings, name, "")
    await _ask(client, await _session(db))
    assert await appointments.send_due() == 0
    page = (await client.get(URL)).json()
    assert page["email_on"] is False and smtp.commands == []
    assert [(a["email_state"], a["attempts"]) for a in page["appointments"]] == [("pending", 0)]


async def test_login_only_with_a_user(client, db, smtp, monkeypatch) -> None:
    monkeypatch.setattr(appointments.settings, "smtp_user", "u")
    monkeypatch.setattr(appointments.settings, "smtp_password", "secret-word")
    await _ask(client, await _session(db))
    await appointments.send_due()
    # This server has no AUTH: no email without the login.
    assert ((await _row(db)).last_error, smtp.mails) == ("SMTPNotSupportedError", [])


# --- purge and page ----------------------------------------------------------


async def test_purge_deletes_it_and_stops_the_email(app, client, db, smtp, monkeypatch) -> None:
    async def nothing(*_):
        return 0

    monkeypatch.setattr("app.services.storage.delete_session_objects", nothing)
    monkeypatch.setattr("app.services.egress.reconcile_recordings", nothing)
    app.dependency_overrides[require_admin] = lambda: type("A", (), {"email": "a@test"})()
    sid = await _session(db)
    await _ask(client, sid)
    claim = await appointments._claim()  # a worker connects now
    assert (await client.delete(f"/v1/sessions/{sid}/data")).status_code == 200
    assert await appointments._change(claim, "pending", email_state="sending") is False
    assert await appointments.send_due() == 0 and smtp.mails == []
    assert (await client.get(URL)).json()["appointments"] == []
    assert (await _ask(client, sid)).status_code == 404


async def test_the_list(client, db, smtp) -> None:
    sid = await _session(db)
    for n, hours in ((1, 0), (2, 1), (3, 2)):
        await _ask(client, sid, n, occurred_at=(START + timedelta(hours=hours)).isoformat(),
                   preferred_time=f"time {n} 100%")
    first = (await client.get(URL, params={"limit": 2})).json()
    assert [a["preferred_time"] for a in first["appointments"]] == ["time 3 100%", "time 2 100%"]
    rest = (await client.get(URL, params={"before_id": first["next_before_id"]})).json()
    assert [a["preferred_time"] for a in rest["appointments"]] == ["time 1 100%"]
    assert rest["next_before_id"] is None and rest["email_on"] is True
    day = {"since": (START + timedelta(hours=1)).isoformat(),
           "until": (START + timedelta(hours=2)).isoformat()}
    for params, count in ((day, 1), ({"q": "SAM"}, 3), ({"q": "1 100%"}, 1), ({"q": "_"}, 0)):
        assert len((await client.get(URL, params=params)).json()["appointments"]) == count
    log = (await db.execute(select(MediaAccess.kind, MediaAccess.target))).all()
    assert set(log) == {("appointments", f"session/{sid}")}

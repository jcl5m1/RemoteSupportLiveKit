# Runbook: Switch On the Appointments by Email

The feature is in [15](../15-waiting-callers.md#appointments-by-email-2909). The code is in
production, and the offer is off. Do the steps in this order. **The email must work before the
agent offers an appointment**: if not, a caller waits for a contact that does not come.

All commands are on the VM, in the folder of `docker-compose.prod.yml`, with no active call:

```bash
C="sudo docker compose -f docker-compose.prod.yml"
echo "select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)" |
  $C exec -T postgres psql -U rs -d remote_support -At    # must be 0
```

**First merge and deploy the branch `appointment-digits-2909`** (agent only). It corrects
"seven one at the end, not one seven" in a phone number. It goes live together with the offer.

## 1. The mail settings

Write these four settings into `backend.env`, each one time (`sudo nano backend.env`):

| Setting | Value |
|---|---|
| `SMTP_HOST` | The mail server, for example `smtp-relay.gmail.com` |
| `SMTP_EHLO_NAME` | The public host name of the VM: `remotesupport.lgitech.net` |
| `MAIL_FROM` | The sender. The mail server must permit this address |
| `SUPPORT_MAILBOX` | The mailbox of the support team |

The port is 587 if `SMTP_PORT` is not there. A server with a login also needs `SMTP_USER` and
`SMTP_PASSWORD`. A relay without a login must permit the public IP address of the VM.

Then start the backend again. Requests that wait from before go out now.

```bash
sudo cp backend.env backend.env.before-mail    # before the change
$C up -d --no-deps --force-recreate backend
sleep 30; $C ps backend                        # must show "healthy"
```

## 2. A test request

1. Make a short test call in the app with the name "Test", and end it.
2. Send a request for this call from the agent container. It uses the key of the agent.

```bash
S=$(echo "select id from sessions where caller_name = 'Test' order by created_at desc limit 1" |
  $C exec -T postgres psql -U rs -d remote_support -At); echo "session: $S"
$C exec -T -e S="$S" agent python - <<'PY'
import datetime, os, uuid, httpx
from agent.config import AgentSettings
s = AgentSettings()
r = httpx.post(
    f"{s.backend_url}/v1/sessions/{os.environ['S']}/appointment",
    headers={"X-Service-Key": s.service_api_key},
    json={
        "client_event_id": str(uuid.uuid4()), "preferred_time": "TEST, please ignore",
        "contact": "test@example.com", "question": "This is a test of the email.",
        "occurred_at": datetime.datetime.now(datetime.UTC).isoformat(),
    },
)
print(r.status_code, r.text)
PY
```

3. The answer must be `200` with `"state":"stored"`.
4. After one minute, look at the state. It must be `sent`:

```bash
echo "select id, email_state, attempts, last_error from appointment_requests order by id desc limit 3" |
  $C exec -T postgres psql -U rs -d remote_support
$C logs --since 10m backend 2>&1 | grep "appointment email"
```

5. Ask the support team if the email is in the mailbox, and not in the spam folder.

**Stop here if the email did not arrive.** `last_error` has the code. Correct the setting, and
start the backend again. The next try comes after 1, 5 and 30 minutes, then every 2 hours.

## 3. Switch on the offer

```bash
sudo sed -i '/^APPOINTMENT_OFFER=/d' agent.env
echo "APPOINTMENT_OFFER=true" | sudo tee -a agent.env
$C up -d --no-deps --force-recreate agent
sleep 30; $C logs --since 2m agent 2>&1 | grep -E "registered worker|gemma answers"
```

Then make a test call while nobody is on duty. Say "I want to talk to a person, please." The
agent must offer an appointment. Finish the dialog, and look for the email.

## Switch it off

```bash
sudo sed -i '/^APPOINTMENT_OFFER=/d' agent.env
$C up -d --no-deps --force-recreate agent
```

The mail settings can stay. Requests from before still go out.

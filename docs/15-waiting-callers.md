# 15 — Alert for a waiting caller (#2666)

A caller asks for a person by voice or with a button. The supporters on duty get an
alert. The caller hears only what really happened.

## Design

```
caller: "Ask for a person" ─► agent ─┐
caller: button in the app ───────────┴► POST /v1/sessions/{id}/support-request
                                          │ waiting list (support_requests)
                                          ├► web push, no content ─► closed page: notification
                                          └► room metadata ─► app shows the result
supporter: /support-web/waiting/  ◄── asks each 5 s: list and sound in the open page
```

### Why web push

| Channel | Reaches a closed page or app | Download | Actions in a console | Decision |
|---|---|---|---|---|
| Sound and list in the open page | No | 0 | None | Used, but not sufficient alone |
| Web push (W3C, own VAPID key) | Yes: Chrome on Android; on a computer while the browser runs | 0 | None for the push | **Chosen** |
| Firebase Cloud Messaging in the Android app | Yes | One more Firebase package | A service account with a messaging role | Later, if web push is not reliable enough on real phones |

Web push is free and needs no new package. The push service is that of the browser
(Google, Mozilla, Microsoft or Apple). On an iPhone, web push works only for a page
on the Home Screen, and this page is not made for that yet.

**The page needs the Google sign-in in a browser.** The host must be an authorized
domain in Firebase (#2631), and `FIREBASE_WEB_API_KEY` must be set.

## What the caller hears

The words of the caller are found with fixed rules (`agent/agent/person_request.py`),
before the LLM gets them, and the answers are fixed text. So this also works with the
AI off and while the LLM is down. The prompt forbids the LLM to say that it connects
a person.

**An emergency comes first.** "I think I'm having a heart attack, I need a human" is one
sentence with two messages:

| The caller says | What happens |
|---|---|
| Only the request: "I want to talk to a person, please" | Alert, then the fixed text. No LLM |
| The request and other words | The alert goes out at once, without a word. The LLM answers the caller. Then comes the fixed text, when nobody speaks. After 60 s without such a moment, it does not come |
| Possibly a request: "support for my phone" | The LLM answers. Then: "Do you want me to alert a support person?" |

Two turns count as one: "My chest hurts." and then "I need a human", before an answer
came. The LLM then answers too, and its answer comes first.

While Gemma does not answer, the fixed text of `agent/agent/outage.py` comes first, then
the text about the alert. Without a request, the outage message says: "To get a person,
say: ask for a person." It does not say that a person can help: nobody has an alert yet.

"Hang up and get me a person" is a request for a person: the alert goes out, and the call
goes on. Only words that say nothing else end the call (#2751). While a supporter without
a sign-in is there, the end of the call is more important than the request. A request for
a person also closes the question "Do you want to end the call?". While the question is open, the agent does
not ask about the alert: a "yes" must have one meaning.

"Send the alert again" is always a request (#2806). "Tell them again" is one only after an
alert in this call. "Try again" and "Now call them" are one only as the next words after our
text about an alert.
The caller gets the normal result: a new alert, `waiting` or `limit`.

**A false claim gets the truth** (`agent/agent/claims.py`). The LLM sometimes said "I have
sent another alert" when no alert went out. The agent speaks the sentence, and adds the truth
directly after it: "Correction: I have not sent an alert.", "Correction: I sent an alert
earlier. I do not know if somebody will join." or "Correction: I cannot call anybody. If this
is an emergency, please contact your local emergency services." No word of the LLM is cut or
changed, because it can be part of an instruction. Only a sentence that is one claim from a
short list, with nothing else, is replaced. When the caller asks to read something ("What does
this letter say?"), the check is off: a letter can hold such words.
The patterns know only common English sentences, so a rare form can still pass.

There is no list of emergency words, because such a list always has gaps. The texts are
short (at most 18 words), and the caller can interrupt them. A new text replaces an old
one. When a supporter joins, the text stops and the spoken notice comes.

| `state` | Meaning |
|---|---|
| `alerted` | An alert went to `people` supporters now |
| `waiting` | The last alert is less than 2 minutes old. No new alert |
| `nobody_on_duty` | No alert. The caller is on the list |
| `not_reached` | Supporters are on duty, but no push service took the alert. This does not count for the limits |
| `sending` | Another request sends the alert at this moment |
| `unknown` | A push service did not answer in 5 seconds, or the backend stopped. The alert can have gone out |
| `limit` | Too many alerts. The caller stays on the list |
| `joined` | A supporter used the one place in this call |

If nobody joins in 2 minutes (`SUPPORT_ANSWER_SECONDS`), the caller hears "Nobody has
joined yet". If the caller is away at that moment, the text waits. When a supporter
joined, also for a short time, it does not come.

A supporter counts as alerted if a push service took the alert, or if a page with its
sound on asked for the list in the last 75 seconds. A browser permits no sound before a
click, also after a reload: then the page shows "Sound is off" and does not count.
Nobody can know if the person saw the alert. So the agent says "I sent an alert", not
"They know".

## On duty

- The switch is off until the supporter switches it on. It is for the person, not
  for one browser. Each browser where the switch was used gets the alerts.
- Before each alert, the server checks the email against the allowlist again. A
  supporter who did not open the page for 14 days gets no alert.
- "Sign out" on the page also switches the duty off, for all browsers of the person.
- The button "Send a test alert to me" proves the alert on a device.

## Protections

- **No private data in a push:** it has no content. The text of the notification is
  fixed in `sw.js`. Only a signed-in supporter sees the name in the list.
- **The join has all normal rules:** sign-in, consent, spoken notice, one supporter.
- **Limits** (`services/support_requests.py`): 3 alerts for a call, 2 minutes
  between them, 3 in an hour from one address, 30 in an hour in all. So one address can
  use at most a tenth of the limit of all. A request over a limit still puts the caller
  on the list, and an open page rings. The hour is a clock hour: around its end, twice
  the number is possible.
- **Only a caller in the call:** the button works only while LiveKit has the caller
  in the room.
- **Push addresses come from clients:** the server sends only to the known push
  services, with no redirect. The address is a secret and never goes to a log.

## Release

Do the steps in this order, with no active call: `NO_CALL_BEFORE_RESTART=1` makes the
deploy script look, and it stops before the restart when a call is active. All commands for the VM run in the
folder of `docker-compose.prod.yml`.

**0. Before:** the backend that is live must have the check for a newer database
(`database_is_newer` in `backend/alembic/env.py`). Then a rollback needs no downgrade.
This is so since `a8543cb` (2026-12-30).

The merge to main changes `mobile/`, so GitHub builds the app at once, as a prerelease.
This is before the backend deploy. Phones do not get it by themselves, but do the deploy
soon after the merge.

Give the live images fixed names, because the next deploy moves `:rollback`. Do this **one
time only**. A deploy that stops because of a call has already moved `:latest`, so a
second try would give the name to the new image. The commands stop if the name is there,
and they use the image that runs. On the VM:

```bash
R=us-central1-docker.pkg.dev/hermes-458420/remote-support
cat deployed-backend.txt deployed-agent.txt   # expected: a8543cb and 59504b2
for c in backend agent; do
  if sudo docker image inspect $R/$c:before-2666 >/dev/null 2>&1; then echo "$c: done before"; continue; fi
  id=$(sudo docker inspect -f '{{.Image}}' $(sudo docker compose -f docker-compose.prod.yml ps -q $c))
  [ -n "$id" ] && sudo docker tag $id $R/$c:before-2666 && echo "$c:before-2666 = $id"
done
```

Done on 2026-12-30 for the release `9bdc59f`: `backend:before-2666` is `b3b2bd031723`
(`a8543cb`), `agent:before-2666` is `0c8031104e4e` (`59504b2`).

**1. The key for web push**, one time, on the VM, before the deploy. It goes into
`backend.env`, and nobody sees it. If a key is there already, the command changes nothing.

```bash
( set -e
  sudo test -s backend.env || { echo "STOPPED: no backend.env in this folder" >&2; exit 1; }
  if sudo grep -q '^WEB_PUSH_PRIVATE_KEY=.' backend.env; then echo "a key is there"; exit 0; fi
  # Without a newline at the end, the key would join the last setting.
  [ -z "$(sudo tail -c1 backend.env)" ] || echo | sudo tee -a backend.env >/dev/null
  python3 -c "import secrets,base64; n=secrets.randbelow(2**255)+1; print('WEB_PUSH_PRIVATE_KEY='+base64.urlsafe_b64encode(n.to_bytes(32,'big')).decode().rstrip('='))" |
    sudo tee -a backend.env >/dev/null
  sudo grep -q '^WEB_PUSH_PRIVATE_KEY=.' backend.env && echo "key added" )
```

Never print the key or put it in a message. A new key makes all subscriptions invalid:
each supporter must open the page again. Without a key, only the open page rings.
`FIREBASE_WEB_API_KEY` must be in the same file (#2631).

**2. Backend, then agent, then the app.** This is not the usual order: the agent and the
app use the new request of the backend. An agent from before this release works with the
new backend.

```bash
NO_CALL_BEFORE_RESTART=1 scripts/deploy-backend-gcp.sh backend   # also starts the Android release
NO_CALL_BEFORE_RESTART=1 scripts/deploy-backend-gcp.sh agent
```

**3. Check.** Expected: `True`, the revision `20261230_0011_support_requests`, then
`200` and `401`.

```bash
# on the VM
C="sudo docker compose -f docker-compose.prod.yml"
$C exec -T backend python -c "from app.services import web_push; print(web_push.public_key() is not None)"
$C exec -T postgres psql -U rs -d remote_support -Atc "select version_num from alembic_version"
# from any machine
U=https://remotesupport.lgitech.net/livekit
curl -s -o /dev/null -w '%{http_code}\n' $U/support-web/waiting/
curl -s -o /dev/null -w '%{http_code}\n' $U/v1/support/waiting
# the Android release, in a checkout of the deployed commit
gh run list --workflow android-build.yml --limit 1
gh release view --json body --jq .body | grep -E '^(build-key|Deployed to production)'
git rev-parse HEAD HEAD:mobile
```

In the Android release, "deployed commit" must be the deployed commit, and `build-key`
must start with the tree `HEAD:mobile`. The line "Android build … of" at the top can name
an older commit: that commit has the same app, and there is no second build.

Then a supporter opens the page, switches "On duty" on, and uses "Send a test alert to
me" with the page closed.

**Rollback.** Production uses Gemma ([14](14-gemma.md)). So:

| Goal | How |
|---|---|
| Undo this release at once, keep Gemma | The commands below: agent, then backend |
| Undo it in the code | Revert its merge on main (`git revert -m 1`), but **keep the file** `backend/alembic/versions/20261230_0011_support_requests.py`. Deploy the agent, then the backend, with the deploy script. This also removes the changes of #2748 |
| The AI before Gemma (Kimi) | **Only `scripts/gemma/golive.sh rollback --keep-backend`**, on gx10. It is an outside LLM: the project owner must approve it |

These commands also undo each release after #2666. To undo only the release after it
(#2742, #2756, #2760), use the [runbook](runbooks/agent-worker-down.md).

On the VM. The commands stop when a call is active, and write the deploy record:

```bash
( R=us-central1-docker.pkg.dev/hermes-458420/remote-support
  C="sudo docker compose -f docker-compose.prod.yml"
  for p in agent:59504b2 backend:a8543cb; do
    c=${p%%:*}
    n=$(echo "select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)" |
      $C exec -T postgres psql -U rs -d remote_support -At)
    [ "$n" = 0 ] || { echo "STOPPED before $c. Active calls: ${n:-the check failed}" >&2; exit 1; }
    sudo docker tag $R/$c:before-2666 $R/$c:latest || exit 1
    $C up -d --no-deps --force-recreate $c || exit 1
    echo "rollback before-2666 ${p#*:} $(date -u +%Y-%m-%dT%H:%M:%SZ)" | sudo tee deployed-$c.txt
    sleep 30; $C ps $c
  done )
```

Then run `scripts/gemma/golive.sh answer` on gx10. The agent `59504b2` has Gemma and the
heartbeat of #2716. The backend `a8543cb` starts with the newer database, with no downgrade.
To undo only the agent, do only `agent`: it works with the new backend.

- **Keep the migration file.** The database stays at `0011`. Without the file, the backend
  does not know this revision and runs no migration, also no later one. The start then
  stops if the database does not fit the models. To remove the tables, make a new
  migration.
- **Which images start with the newer database:** `backend:before-2666` and
  `backend:before-gemma` (both `a8543cb`). `backend:rollback` is the same image directly
  after this release; each later deploy moves it. `backend:1aadc56` does not start: do the
  downgrade in the [runbook](runbooks/agent-worker-down.md) first, with
  `OLD=20261230_0010_join_guard`. It removes the duty and the browsers of the supporters.
- **`agent:rollback`** is `59504b2` directly after this release, and is valid then.
  `agent:before-gemma` is not valid with the settings of Gemma: only `golive.sh rollback`
  uses it.
- **Why `--keep-backend`:** after this release, the backend is newer than
  `backend:before-gemma`, so `golive.sh rollback` alone stops. The saved agent (`ffe4429`)
  works with the new backend, because it sends the heartbeat of #2716.
- With a new agent and an old backend, the caller hears "I do not know if the alert went
  out". The app shows the same. To take the app back, run
  `gh workflow run android-build.yml -f commit=<old commit> -f release=true`.

## Appointments by email (#2909)

If no person is available, the caller can ask for an appointment. The agent asks for the
preferred time and a contact, and sends them to `POST /v1/sessions/{id}/appointment`
([04](04-api-contract.md)). The backend stores the request first. Then a background task
sends an email to the support team (`backend/app/services/appointments.py`, with `smtplib`
of the Python standard library).

| Setting | Value |
|---|---|
| `SMTP_HOST` | For example `smtp-relay.gmail.com`. Empty: no email |
| `SMTP_PORT` | `587`. STARTTLS and a good certificate are always necessary |
| `SMTP_USER`, `SMTP_PASSWORD` | Empty for a relay that permits the address of the server |
| `SMTP_EHLO_NAME` | The public host name of the server. The relay can refuse a wrong name |
| `MAIL_FROM` | The sender, an address of a domain that the relay permits |
| `SUPPORT_MAILBOX` | The mailbox of the support team |

The spoken part is `agent/agent/appointment.py`, with fixed texts and no LLM. It is off until
`APPOINTMENT_OFFER=true` is in `agent.env` (then start the agent container again). Switch it
on only after a test email arrived: the steps are in the [runbook](runbooks/appointments.md).

| Step | The agent says | The caller |
|---|---|---|
| Nobody on duty, not reached, or nobody joined in time | "No support person is available right now. We can schedule one for a time that you prefer. Do you want that?" | "No": the call goes on |
| Time | "What day and time do you prefer?" One more question for a missing day or time | The words are kept. No date is calculated |
| Contact | "What phone number or email address can we use to reach you?" Then it reads the contact back | Two corrections at most. After it, the contact gets "(not confirmed by the caller)" |
| Question | "What do you need help with?" Only if the caller did not ask anything before | |
| Result | `SENT` only after the backend stored the request, else `FAILED` | |

"Never mind" or a supporter who joins stops the dialog. After another question, Gemma answers,
and then the open question comes again, two times at most. Then the agent says that it sent no
request. Before an answer with other words in it is taken, the plan of [14](14-gemma.md) looks
for an emergency. An emergency stops the dialog, and no offer comes after it. A new day or
clock time is added to the old one until the request is sent. After that, Gemma gets the rule that it cannot
change the request. After 12 s of silence, a question comes one more time. If the caller
leaves, or says nothing, after the contact was read back, the request still goes out with
"(not confirmed by the caller)". The contact is in the transcript, but in no log line.

The link in the email uses `APP_LINK_HOST` and `PUBLIC_BASE_PATH`.

Without `SMTP_HOST`, `MAIL_FROM` or `SUPPORT_MAILBOX`, the requests stay pending. They go
out when the three settings are there. The page `/support-web/questions/` shows all requests
with the filter "Appointments", also those with a failed email.

- Temporary error (also: no connection, no TLS, a refused login or sender, and each
  answer 5.7.x, for example when the relay does not permit our address): new tries after 1, 5 and 30 minutes, then
  every 2 hours for 48 hours. Then the email is failed.
- The server refuses the recipient or the text (5xx, but not 5.7.x): failed at once.
- `result_unknown`: the connection broke, or the backend stopped, while the text went to the
  server. The email possibly arrived. There is no new try, so that no email comes two times.

Each failed email is one ERROR line in the log: `appointment email failed: request=<id>
code=<code>`. It has no data of the caller. After a correction of the settings, send failed
emails again with this (not those with `result_unknown`, before you looked in the mailbox):

```sql
UPDATE appointment_requests SET email_state = 'pending', attempts = 0, next_attempt_at = now()
WHERE email_state = 'failed' AND last_error <> 'result_unknown';
```

A purge of the call deletes its requests, and an email that is not out does not go out. **A
purge cannot delete an email that was sent.** Delete it in the support mailbox by its call id.

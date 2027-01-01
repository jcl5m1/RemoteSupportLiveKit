# 08 — Security & Compliance

## Trust model

The caller is anonymous and therefore untrusted. A supporter without sign-in is
untrusted too, and is marked "not verified". A signed-in support user is
semi-trusted. The agent worker is trusted infrastructure.
Everything the backend does assumes a client may be hostile.

Concretely, that means:

- **Roles are server-assigned.** A client asks to create a session or to join
  with a code; it never states its role. The role is embedded in the signed
  LiveKit token metadata and in the identity prefix.
- **No client ever holds a LiveKit API secret**, GCS credential, or AI provider
  key. Clients hold only short-lived room tokens and (for support) an IdP JWT.
- **No client gets `room_admin`.** Room metadata — which carries the AI toggle
  and recording state — is mutated only by the backend with API-key credentials.
  A client with `can_update_own_metadata` could otherwise fake the recording
  indicator.
- **The agent re-authorizes the fast-path toggle locally.** The
  `rs.agent.control` data message bypasses the backend, so the agent checks the
  sender's identity prefix before applying it. Without that check a caller could
  mute the agent.

## Support authentication — Google SSO via Firebase

Support operators sign in with Google through Firebase Auth. Callers give only a
name. A supporter who has the join code of one call can also join without
sign-in; see Join-code security.

**Why Firebase rather than raw Google Sign-In.** Google's own ID token carries
`aud, email, email_verified, exp, family_name, given_name, iat, iss, name,
picture, sub` — no roles. `DELETE /v1/sessions/{id}/data` needs an `admin`
claim, so raw Google Sign-In would require a `support_users` table and a join on
every request. Firebase issues its own token with server-set **custom claims**,
making the admin gate a single JWT field. It also refreshes tokens
automatically, which matters because Google ID tokens expire hourly and support
operators routinely stay on calls longer than that.

**Verification** (`app/core/firebase_auth.py`):

| Check | Value |
|---|---|
| Algorithm | RS256 only |
| JWKS | `https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com` |
| Issuer | `https://securetoken.google.com/{FIREBASE_PROJECT_ID}` |
| Audience | `{FIREBASE_PROJECT_ID}` |
| Required claims | `exp`, `iat`, `sub`, `aud`, `iss` |
| Clock skew | 30 s leeway |

Signing keys are cached by `PyJWKClient` with a 1-hour lifespan, so a
steady-state request makes no outbound call.

**Authorization gate.** Signature validity only proves *a* Google account. It
does not prove an *authorized* one. On top of verification we require:

1. `email_verified` is true — an unverified email is spoofable, so the domain
   check would prove nothing without this.
2. The email's domain is in `SUPPORT_ALLOWED_DOMAINS`, or the address is in
   `SUPPORT_ALLOWED_EMAILS`.

Domain matching is **exact**, not suffix-based: `evil-lgitech.net`,
`lgitech.net.evil.com`, and `sub.lgitech.net` are all rejected against an
allowlist of `lgitech.net`.

We gate on the verified email domain rather than Google's `hd` claim. `hd` is
absent for consumer accounts and is not enumerated in Google's
`claims_supported`, so it is captured for audit but never used as the gate.

**Fails closed.** If neither allowlist is configured, every request is rejected
with `no_allowlist_configured`. A misconfigured deployment must admit nobody
rather than everybody. This is covered by
`backend/tests/test_support_auth.py::test_fails_closed_with_no_allowlist`.

**Admin.** `is_admin` comes from the `admin` custom claim, set server-side via
the Firebase Admin SDK. `SUPPORT_ADMIN_EMAILS` is a bootstrap path for the first
operator; clear it once real claims are set.

**Client-side `hostedDomain`** in `GoogleSignIn` filters the account picker for
convenience only. It is not a security control — the backend re-checks on every
request.

## Join-code security

A supporter can join **one** call with its join code and a name, without sign-in
(#2624, decision of 2026-12-30). All other support functions keep the Google
sign-in: join by session id, session lists, recordings, transcripts, the questions, appointments and failures
pages, the AI switch and all admin functions.

A code has 6 characters from 32 symbols, about 1.07 billion values. It is valid
only while the session is `pending` or `active`, and for `JOIN_CODE_TTL_SECONDS`
(30 minutes). The code alone is not strong. Four protections work together. **They
belong together: do not switch one off while the join without sign-in is on.**

| Protection | Rule | Code |
|---|---|---|
| Count over all addresses | At 50 wrong tries in 60 minutes (`JOIN_MAX_WRONG_TOTAL`), an alarm opens and supporters must sign in. It closes when at most 25 are left | `services/join_guard.py` |
| Single use | The first supporter uses up the code. Only that device gets a private token to reconnect | `routers/sessions.py` |
| The caller hears who joins | The agent says the name and "not verified". "Hang up" or "End the call" ends the call | `agent/join_notice.py` |
| Limit for each address | 10 wrong tries in any 60 minutes (`JOIN_MAX_WRONG_PER_ADDRESS`), without sign-in | `services/join_guard.py` |

- **Chance of a correct guess:** with 10 open codes and 50 tries in an hour, about
  1 in 2 million for each hour.
- **Wrong tries:** unknown, expired and used codes count. A refused request does not
  look at the code and does not count, so an attacker cannot keep the alarm open
  with refused requests.
- **Signed-in supporters** are never refused by the alarm or by the limit for
  addresses. Their own limits stay (table below). Their wrong tries count for the
  alarm.
- **Anybody can cause the alarm** with wrong codes from 5 or more addresses. Then
  the join needs a sign-in, as before #2624. This is the accepted trade.
- **Client address:** Caddy replaces a sent `X-Forwarded-For` header with the real
  address. The backend also reads only the last entry, which a client cannot set.
  One IPv6 `/64` network counts as one address.
- **Restart:** the counts, the alarm, the used codes and the token hashes are in
  Postgres. A restart changes nothing. The table `join_failures` holds addresses
  for at most one day after the next wrong try.
- **Same moment:** one database lock puts all look-ups in a row, so parallel
  requests cannot pass a limit. A lock on the session row lets only one supporter
  take the call.
- **Private token:** 256 random bits. The database holds only the SHA-256 hash. It
  works only while the call is on, and only for a new room token of the same
  identity. The device makes it before the join, so it can send the same join again
  if the answer gets lost.
- **No unheard join:** without sign-in, a supporter can use a code only while the
  caller and the agent are both in the room (`409 caller_not_ready`). The room token
  then permits only listening: no sound, picture or data. The agent gives the
  permission after the caller heard the notice.
- **After a reconnect:** LiveKit gives the client a new token with its present
  permissions, so a changed client can come back with the right to speak. The agent
  takes the right away at each new connection, and gives it back after the notice.
  A small message is possible before that: the test saw one after 0.06 s, but no sound.
  Without a working agent (no heartbeat for 5 s), the
  backend takes the right away, and the next agent repeats the notice.
- **Many joins:** the agent makes the audio of the notice once for each name. A
  supporter without sign-in who connects more than 5 times in one minute goes out at
  each new connection. `/support/reconnect` accepts 10 requests in one minute for
  each call. So a supporter cannot keep the agent from the words of the caller.
- **One right code, many requests:** a call accepts 20 joins without sign-in in one
  minute. The check with LiveKit holds no database lock.
- **After the end:** an ended call stays ended. If an old room token makes the room
  again, the backend closes the room.
- **Input of the agent:** only the audio of the caller. Text, data and audio of other
  people cannot give the agent an instruction.

**Alarm.** The backend writes `join_alarm` to its log and a `join_alarms` row, and
`GET /v1/sessions/public-config` shows `join_without_sign_in: false`. The timer
`rs-join-alarm.timer` on gx10 (`scripts/join-alarm/`) reads this value every 2
minutes and sends a worklog message when the alarm opens and when it closes.

**Names.** Every person gives a name for every type of call; the server refuses a
join without one (`400 name_required`). A name is untrusted text:
`services/names.py` removes control and direction characters and cuts it to 64
characters. The pages show it as text, never as HTML. It is not in the AI prompt,
the chat context or the transcript. The agent says only its letters and digits, at
most 40 characters. The words "not verified" are fixed text before and after the
name. A name of a supporter without sign-in cannot contain words that claim a role
or a check, for example "verified", "support" or "Google", and one word cannot mix
Latin with Cyrillic or Greek letters. This list cannot be complete; the mark next to
the name stays.

**If something fails:** without a speech service, the agent plays a recorded clip
with "not verified" (`agent/agent/assets/`). If the clip fails too, the agent removes
the supporter. It never closes the call because of a supporter. If speech-to-text fails, the caller ends the call with
the button.

## Consent

The consent gate is enforced at the point of token issuance, not in the UI, for
every person and every type of call:

| Person | Endpoint | Without a "yes" to the current text |
|---|---|---|
| Support caller | `POST /v1/sessions/{id}/consent`, `/token/refresh` | no token |
| Supporter | `POST /v1/sessions/join` | `403`, the session does not change |
| Open-call guest | `POST /v1/calls/{id}/join` | `403`, no room is created |
| Translation-call guest | `POST /v1/translation-calls/{id}/join` | `403`, no room, no worker (own text, not for training) |

A client that skips the question has no way to connect. As a second check, no
egress starts for a person without a stored "yes" (`services/egress.py`,
`services/call_recording.py`), and no composite without a "yes" from everyone.
Each join asks again. A LiveKit reconnect keeps its token and does not ask.

`consent_events` records each answer, also "no": the person (role, identity,
name), time, client IP, user agent, and `consent_text_version`. The text and its
version are together in `services/consent.py`, not in the environment, so that a
deployed setting cannot give the new text an old label. Never change a published
text: add a new version.

**Use for training:** only text v2.0 and later names development and training.
`recordings.consent_text_version` (also in the API), `training_allowed` and
`consents` in the exported `session.json`, and `consent_text_version` in the
`join` events of an open call's `_events.jsonl` say what people agreed to. An
export for training must skip a session unless `training_allowed` is true, and
an open-call file unless the `join` event of that identity has a version in
`TRAINING_CONSENT_VERSIONS`. Files without these fields are older: skip them.

The regression harness (`/internal/test/support-token`) stores a "yes" with the
user agent `test harness: synthetic media, no person`.

**This document is engineering guidance, not legal advice.** Recording laws vary
by jurisdiction; have counsel review the consent text and the retention period
before launch.

## Data protection

| Concern | Control |
|---|---|
| Media at rest | GCS default encryption; consider CMEK for regulated data |
| Media in transit | Egress writes over TLS; clients fetch via V4 signed URLs only |
| Signed URL lifetime | `SIGNED_URL_TTL_SECONDS`, default 900 |
| Bucket exposure | Uniform bucket-level access, no `allUsers`, public access prevention **enforced** |
| Transcript at rest | Postgres with encryption at rest; consider column encryption for `text` if calls carry PII |
| Secrets | Secret Manager (or equivalent); never in the repo, never in client bundles |
| Logs | `session_id` is fine to log; **never log transcript text, tokens, or join codes** |

### Access logs

| Log | Place | Retention |
|---|---|---|
| Who opened recordings, photos or transcripts | Table `media_access` in Postgres | No automatic deletion |
| Each HTTP request: time, IP address, method, path, status | Volume `access_logs` of the Caddy container | 30 days, at most 31 files of 20 MiB before compression |

The two logs stay when a container is replaced. The request log holds no query,
no headers, and no call code or join code (`infra/Caddyfile.prod`). To read it on
the VM:

```bash
sudo docker exec remote-support-caddy-1 sh -c 'cd /var/log/caddy && zcat -f access*'
```

`scripts/deploy-backend-gcp.sh` does not copy `infra/Caddyfile.prod` or
`infra/docker-compose.prod.yml` to the VM. Copy a change by hand, then recreate
only the `caddy` container. The compose file on the VM is not equal to the one in the
repository: change only the line, do not copy the file.

## Retention & deletion

**Periods (decision of 2026-12-30, #2642):**

| Call | Kept for |
|---|---|
| Every person accepted text v2.0 | 5 years (1,826 days) after the call |
| A person accepted only text v1.0, or gave no stored answer | Kept for now: at least 5 years, and no deletion without a new decision of the owner. Never use it for training |
| Unknown consent version or age, no stored answer while `RETENTION_V2_START` is not set, files without a row | Never deleted by the job; the list names them |

- **One job:** `scripts/retention.py` covers the bucket (`sessions/` and `calls/`),
  the database rows and the mirror on gx10. The timer `rs-retention.timer` on gx10
  runs it each day as a **dry run**: it writes a private list to
  `~/.local/state/remote-support-retention/` and deletes nothing. The lists have
  call codes, so do not share them. A failed run sends a worklog message.
- **Settings** (`backend/.env` on gx10, see `backend/.env.example`): deletion needs
  `RETENTION_DELETE_ENABLED=true` and the option `--delete`. Older calls also need
  `RETENTION_OLDER_DELETE=true` and `RETENTION_V2_START`. A run with more due calls
  than `RETENTION_MAX_DELETIONS` deletes nothing.
- **Exception for one call:** `scripts/retention.py hold call CODE --reason "..."
  --until 2027-06-30` (or `hold session ID`). `unhold` ends it.
- **Bucket rule: none.** The bucket had a rule that deleted all files under
  `sessions/` after 30 days. It was removed on 2026-12-30, because a rule cannot
  see the consent text. **Do not add a lifecycle rule to this bucket.** Only
  `scripts/retention.py` may delete by age. `RETENTION_BUCKET_RULE_DAYS=0` tells
  the job that there is no rule. To check (the answer must be `null`):
  ```bash
  gcloud storage buckets describe gs://$GCS_BUCKET --format="json(lifecycle_config)"
  ```
- **Soft delete:** the bucket keeps each deleted or replaced file for 7 more days,
  and a project owner can get it back. Thus a deletion on request is complete in
  the bucket only after 7 days. This setting never deletes a live file.
- **Files that wait for the upload** are on the production server only: the agent
  voice for at most 7 days, our recorder's files for at most 48 hours. If the
  upload does not work for that long, they are lost. The failure log shows it.
- **One call, everywhere:** `scripts/delete-call-data.py --session ID` or
  `--call CODE` (#2628), at any age: bucket, rows and mirror. To find a call of one
  person, search `consent_events.display_name`. The deletion removes the call for
  all its people.
- **On request:** `DELETE /v1/sessions/{id}/data` purges GCS objects, transcript
  rows, and exports; writes a `data_purges` tombstone; sets `state='purged'`.
  Requires an `admin` claim. The call must be over and its recordings saved, else `409`. It cannot reach the mirror on gx10: use
  `scripts/delete-call-data.py` for a request of a person. The retention job lists
  the mirror files that are left, and deletes them when deletion is on. The
  names in `session_participants` and `consent_events` stay in the skeleton.
  Database backups keep the purged rows for at most 14 days; see
  `docs/runbooks/database-backup.md`.

The tombstone is deliberate. Deleting the session row entirely would make the
audit log lie by omission — you could not distinguish "never existed" from
"deleted on request." Keep the skeleton, drop the content.

### Who can open the bucket

Checked on 2026-12-30 (#2645). The bucket has no public access: public access
prevention is enforced, and no `allUsers` or `allAuthenticatedUsers` has a role.

| Who | Right |
|---|---|
| The two owners of the Google Cloud project | All rights |
| One storage administrator | All rights on every bucket of the project |
| Service accounts of our services | Files of the bucket. #2700 reviews each right |
| Users with a verified account of our domain | No right on the bucket. They open recordings through the app, with links that end after 15 minutes. `media_access` logs it |

To list the rights, a project owner runs
`gcloud storage buckets get-iam-policy gs://$GCS_BUCKET` and
`gcloud projects get-iam-policy $PROJECT`. Project roles also count.

## Rate limits

| Endpoint | Limit |
|---|---|
| `POST /v1/sessions` | 5/min/IP, 20/hour/device_id |
| `POST /v1/sessions/join`, signed in | 10/min/user, 100/hour/IP |
| `POST /v1/sessions/join`, without sign-in | 10 wrong codes/hour/address, 100/hour/IP, and 50 wrong codes/hour over all addresses |
| `POST /v1/sessions/{id}/consent` | 5/min/session |
| `POST /v1/sessions/{id}/support-request` | 10/min/session. Alerts: 3 for a call, 3/hour/address, 30/hour in all ([15](15-waiting-callers.md)) |
| `POST /v1/sessions/{id}/agent` | 30/min/session |
| `POST /v1/sessions/{id}/utterances` | 600/min/session (service tier) |

Implement with a Redis token bucket if you already run Redis; otherwise a
Postgres-backed counter is adequate at this scale.

## Webhook verification

Use the LiveKit SDK's `WebhookReceiver` to verify the signature on every
`/v1/webhooks/livekit` request. Reject unverified requests with `401` before
parsing the body. Handlers must be idempotent — LiveKit retries, and a duplicate
`track_published` must not start a second egress. Key idempotency on
`(session_id, track_sid)` for egress starts and on `egress_id` for state updates.

## Abuse considerations

- A caller could create sessions in a loop to burn agent minutes. The
  `POST /v1/sessions` rate limit plus a per-device daily cap handles this;
  additionally, do not dispatch the agent until consent is granted, so
  abandoned sessions cost nothing.
- A session with a caller but no support and no activity should auto-terminate.
  Set `empty_timeout` and `departure_timeout` on the room, and add a sweeper that
  ends `active` sessions with nobody in the room for `IDLE_SESSION_TIMEOUT_SECONDS`
  (default 900).
- Agent cost per session is bounded by the room's `max_duration`. Set it
  (default 2 hours) so a forgotten call cannot run indefinitely.

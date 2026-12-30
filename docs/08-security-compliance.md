# 08 — Security & Compliance

## Trust model

The caller is anonymous and therefore untrusted. The support user is
authenticated and semi-trusted. The agent worker is trusted infrastructure.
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

Support operators sign in with Google through Firebase Auth. Callers are
unaffected and remain anonymous.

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

A 6-character code over a 28-symbol alphabet is ~481M combinations. That is not
cryptographically strong, so the security comes from the surrounding controls:

- Codes are valid only while the session is `pending`/`active`, and expire after
  `JOIN_CODE_TTL_SECONDS` (default 1800).
- A session accepts exactly one support participant (`ux_participants_session_role`).
  Guessing a live code races against the legitimate operator and fails once they
  join.
- `POST /v1/sessions/join` is rate-limited to 10 attempts/min/user and 100/hour/IP,
  with exponential backoff after 5 consecutive failures.
- Joining requires support authentication. An anonymous attacker cannot brute
  force the endpoint at all; the threat is a *malicious authenticated operator*,
  which is an insider-threat problem addressed by the audit log rather than by
  code entropy.

If the threat model later includes untrusted support users, lengthen the code to
8 characters and add a per-session nonce to the deep link.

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
only the `caddy` container.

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
  Requires an `admin` claim. It cannot reach the mirror on gx10: use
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
| `POST /v1/sessions/join` | 10/min/user, 100/hour/IP |
| `POST /v1/sessions/{id}/consent` | 5/min/session |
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

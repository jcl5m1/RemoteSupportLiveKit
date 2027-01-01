# 04 — API Contract

Base path `/v1`. JSON in, JSON out. All errors use the shape:

```json
{ "error": { "code": "role_occupied", "message": "…", "details": {} } }
```

## Authentication tiers

| Tier | Header | Used by |
|---|---|---|
| none | — | caller session creation (rate-limited by IP + device id) |
| caller session | `Authorization: Bearer <caller_session_jwt>` | caller, after session creation |
| support user | `Authorization: Bearer <idp_jwt>` | support app |
| service | `X-Service-Key: <SERVICE_API_KEY>` | agent worker → backend |
| webhook | `Authorization: <livekit signature>` | LiveKit → backend |

The **caller session JWT** is issued by the backend (not LiveKit), is scoped to
one `session_id`, and lives 60 minutes. It authorizes only that session's
endpoints. It is distinct from the LiveKit room token.

---

## Sessions

### `POST /v1/sessions`

Create a session. Auth: none. Rate limit: 5/min/IP, 20/hour/device.

**Request**
```json
{ "device_id": "opaque-stable-uuid", "display_name": "Sam", "locale": "en-US",
  "app_version": "261230_010203", "app_platform": "android" }
```

`display_name` is required (`400 name_required`). `app_version` and `app_platform`
are optional.

**Response `201`**
```json
{
  "session_id": "9f1c8a20-...",
  "join_code": "K7R2XM",
  "join_code_expires_at": "2026-08-19T18:30:00Z",
  "deep_link": "remotesupport://join?code=K7R2XM",
  "universal_link": "https://support.example.com/j/K7R2XM",
  "qr_payload": "https://support.example.com/j/K7R2XM",
  "caller_session_token": "eyJ…",
  "consent_required": true,
  "consent_text_version": "v2.0",
  "consent_text": "This call will be recorded. We record video, audio, a transcript and any feedback you give…"
}
```

No LiveKit token is returned here. That is the consent gate (FR-7.1).

### `POST /v1/sessions/{id}/consent`

Auth: caller session. Idempotent per session — a second call returns the
original decision with `200`.

**Request**
```json
{ "accepted": true, "consent_text_version": "v2.0" }
```
An "accepted" answer to any other version gets `403 consent_required` (below).

**Response `200` (accepted)** — this is the call that actually creates the room
and dispatches the agent.
```json
{
  "accepted": true,
  "session_state": "active",
  "livekit": {
    "ws_url": "wss://xyz.livekit.cloud",
    "token": "eyJ…",
    "room_name": "rs_9f1c8a20-...",
    "identity": "caller-3af91b0c",
    "expires_at": "2026-08-19T18:15:00Z"
  },
  "recording_enabled": true
}
```

**Response `200` (declined)** — ends the attempt and closes a room that a supporter opened early.
```json
{ "accepted": false, "session_state": "consent_declined", "livekit": null }
```

### `POST /v1/sessions/join`

A supporter joins by code or session id. Exactly one of `join_code` /
`session_id` must be set. Auth: with `session_id`, support user (Firebase ID
token). With `join_code`, none is necessary (#2624); with a token, the supporter
is verified. A bad token is `401`, not a join without sign-in.

`display_name` is required without sign-in. With a token and without a name, the
name of the Google account is used.

**Request**
```json
{ "join_code": "K7R2XM", "display_name": "Dana",
  "consent": { "accepted": true, "consent_text_version": "v2.0" } }
```
```json
{ "session_id": "9f1c8a20-...", "display_name": "Dana" }
```

`session_id` joins are used by authenticated operators following a short
`/join/<session_id>` link; they are not subject to the 6-char join-code TTL.

**Response `200`** — same `livekit` block as above, with
`identity: "support-u_412"` (`support-guest-…` without sign-in), plus a snapshot of current session state:
```json
{
  "session_id": "9f1c8a20-...",
  "livekit": { "...": "..." },
  "ai_enabled": true,
  "agent_mode": "SOLO",
  "recording_enabled": true,
  "caller_display_name": "Sam",
  "verified": true,
  "support_session_token": "…"
}
```

The room token has the attribute `verified` (`"true"` or `"false"`). The first join
uses up the code. The optional field `device_secret` (32 to 128 characters of
`A-Z a-z 0-9 _ -`, random) of the request becomes the `support_session_token`: the
same device can send the join again if the answer gets lost. Without sign-in, the
room token permits only listening until the agent told the caller who joined; wait
for the LiveKit event of changed permissions. `support_session_token` is private to the device: it is the only
way back into the call (`/support/reconnect`).

**Errors:** `400 invalid_request` (neither/both lookups set), `400 name_required`,
`400 name_not_allowed` (a name without sign-in with other words, such as "verified" or "support"),
`404 code_not_found`, `410 code_expired` (code joins only),
`409 role_occupied` (also a used code). Only without sign-in:
`403 sign_in_required` (the alarm is open), `429 too_many_wrong_codes`,
`409 caller_not_ready` (the caller or the agent is not in the room; the code stays
valid), and `401 sign_in_required` for a `session_id`. And the two consent errors:

- `403 consent_required`: no `consent`, or an answer to another text version.
  `details` = `{ "consent_text", "consent_text_version" }`. The client shows the
  text and sends the request again. Clients send the first request without
  `consent` on purpose, so they always show the current text. An app that
  cannot ask shows `message`, which asks for an app update.
- `403 consent_declined`: `accepted: false`. The answer is stored; no token.

### `GET /v1/sessions/public-config`

No auth. Firebase Web SDK config for browser Google sign-in (the API key is
not a secret — it ships in any sign-in client):

```json
{
  "firebase_api_key": "AIza...",
  "firebase_auth_domain": "your-project.firebaseapp.com",
  "firebase_project_id": "your-project",
  "join_without_sign_in": true
}
```

`join_without_sign_in` is `false` while the join-code alarm is open (docs/08).

### `GET /j/{code}`

The link and the QR code of a caller. Redirects (302) to `/?join=<code>`, the join
page. It does not say if the code is valid.

### `GET /join/{session_id}`

Short support join link. Redirects (302) to
`/support-web/?session=<session_id>`, where the web client runs the Google
sign-in flow and then calls `POST /v1/sessions/join` with the Firebase ID
token. Knowledge of the session UUID is required, and support auth +
allowlist checks still apply.

### `POST /v1/sessions/{id}/support/reconnect`

Auth: `Authorization: Bearer <support_session_token>` from the join. A new LiveKit
token for the same supporter, name and mark. Response is the `livekit` block.
`401` for any other token, `410 call_ended` after the call, `429` after 10 requests in
one minute.

### `POST /v1/sessions/{id}/token/refresh`

Auth: caller session **or** support user. Returns a fresh LiveKit token for the
same identity; `403 consent_required` if the caller has no stored "yes". Clients call this at T‑2min. Response is the `livekit` block.

### `GET /v1/sessions/{id}`

Auth: caller session, support user, or service. Full session state.

```json
{
  "session_id": "…", "state": "active", "room_name": "rs_…",
  "ai_enabled": true, "agent_mode": "ASSISTED", "recording_enabled": true,
  "metadata_version": 7,
  "participants": [
    {"role":"caller","identity":"caller-3af91b0c","display_name":"Sam","joined_at":"…","left_at":null},
    {"role":"support","identity":"support-u_412","display_name":"Dana","joined_at":"…","left_at":null},
    {"role":"agent","identity":"agent","joined_at":"…","left_at":null}
  ],
  "recordings": [{"kind":"participant","role":"caller","state":"active","gcs_uri":null}],
  "started_at": "…", "ended_at": null
}
```

### `POST /v1/sessions/{id}/end`

Auth: caller session, or service key (the agent, when the caller says "end the
call"). Deletes the LiveKit room, which cascades to egress shutdown and agent job
termination. Response `202`.

---

## A caller asks for a person

States and limits: [15](15-waiting-callers.md).

### `POST /v1/sessions/{id}/support-request`

Auth: caller session (the button) or service key (the agent, for a request by voice).
No body. Puts the caller on the waiting list and alerts the supporters on duty.
Response: `{"state", "people", "answer_seconds"}`. The room metadata gets the same
values in `support_request`, with `source` (`button` or `voice`) and `at`.
`409 caller_not_ready`: the caller is not in the room. `410 call_ended`. `429`: more
than 10 requests in a minute.

### `GET /v1/support/waiting`

Auth: support user. `{"on_duty", "push_public_key", "waiting": [{"session_id",
"caller_name", "requested_at", "alerted_at", "alerts"}]}`, oldest first. Query:
`rings=true` if the page can make a sound. Then an alert reaches this supporter also
without web push.

### `POST /v1/support/duty`

Auth: support user. Body: `{"on_duty": true, "push_endpoint": "https://…"}`. The
endpoint can be `null`. With `"on_duty": null`, the duty stays as it is, and the server
only stores the browser. Response: `{"on_duty"}`. `400 push_not_supported`: not a known push service.

### `POST /v1/support/push-test`

Auth: support user. Sends an alert to the browsers of this supporter only.
Response: `{"sent": 1}`. 5 in a minute.

## AI agent control

### `POST /v1/sessions/{id}/agent`

Auth: **support user only.** The caller cannot toggle the AI.

**Request**
```json
{ "enabled": false, "reason": "handling directly" }
```

**Response `200`**
```json
{ "ai_enabled": false, "metadata_version": 8, "applied_at": "2026-08-19T18:02:11Z" }
```

Side effects, in order: update `sessions.ai_enabled` → insert `agent_events` row
→ increment `metadata_version` → `RoomService.update_room_metadata`. If the
metadata update fails the DB write is **not** rolled back; the agent reconciles
from `GET /v1/sessions/{id}` on its next heartbeat (30 s).

### `POST /v1/sessions/{id}/agent/heartbeat`

Auth: service. Body `{"identity": "agent-AJ_x"}`. The agent calls it every second
while a supporter without sign-in is in the call. Answer:
`{"active": true, "silenced": false}`. `active` is false if a newer agent is in the
call. `silenced`: the backend took the right to speak from the supporter since the
last heartbeat, and this agent can give it back
([05 § the caller hears who joins](05-agent-design.md)).

### `POST /v1/sessions/{id}/agent/mode`

Auth: service (agent worker reporting) or support user (forcing a mode).
Body `{"mode": "WRAP_UP"}`. Writes `agent_events` and syncs room metadata.

---

## Transcripts

### `POST /v1/sessions/{id}/utterances`

Auth: service. Batched, idempotent. Called by the agent worker.

**Request**
```json
{
  "utterances": [
    {
      "client_utterance_id": "01J8…",
      "role": "support",
      "identity": "support-u_412",
      "source": "support_stt",
      "start_ms": 15200,
      "end_ms": 19000,
      "text": "Hi, this is Dana, I've got your details up.",
      "language": "en",
      "confidence": 0.91,
      "agent_mode": "ASSISTED",
      "ai_enabled": true
    }
  ]
}
```

**Response `200`** — `{"accepted": 1, "duplicates": 0}`.
Insert uses `ON CONFLICT (session_id, client_utterance_id) DO NOTHING`.

### `GET /v1/sessions/{id}/transcript`

Auth: support user or service. A read by a support user is stored in `media_access`.
Query: `?since_ms=0&limit=500&cursor=…`. Returns ordered utterances plus a
`next_cursor`. The support app polls this only as a fallback; the primary live
path is the LiveKit `lk.transcription` text stream (see [06](06-recording-transcripts.md)).

### `POST /v1/sessions/{id}/transcript/export`

Auth: service or support user. Forces the JSONL/VTT/TXT export. Normally
triggered automatically by the `room_finished` webhook; this endpoint exists for
retry. Response `202` with the three target `gs://` URIs.

---

## Recordings

### `GET /v1/sessions/{id}/recordings`

Auth: support user (or caller session if `ALLOW_CALLER_DOWNLOAD=true`).

```json
{
  "recordings": [
    {
      "kind": "participant", "role": "caller", "state": "complete",
      "mime_type": "video/mp4", "duration_ms": 412000, "size_bytes": 38210496,
      "download_url": "https://storage.googleapis.com/...&X-Goog-Signature=...",
      "url_expires_at": "2026-08-19T18:30:00Z"
    }
  ],
  "transcript": {
    "jsonl_url": "https://…", "vtt_url": "https://…", "txt_url": "https://…"
  }
}
```

`kind` is one of:

- `participant` — one person's camera and mic in one MP4 (H.264 + AAC). A
  session has one per human (`role` = `caller` or `support`); a rejoin adds
  another. Sessions since #2318 (2026-12-27).
- `room_composite` — the whole room in one MP4, `role` = `null`.
- `agent_voice` — what the agent said (M4A, audio only), `role` = `agent`. It
  arrives after the call. A worker restart in the call gives more than one.
- `track_audio`, `track_video` — legacy, one file per track. Only sessions
  recorded before #2318 have them. Clients must accept unknown kinds.

A normal support session lists three recordings: two `participant` and one
`room_composite`.

### `DELETE /v1/sessions/{id}/data`

Auth: support user with `admin` claim. Purges GCS objects, transcript rows, and
export files; writes a `data_purges` tombstone; sets state `purged`.
Response `200` with counts. `409 session_active` while the call is active: end the
call first. `409 recording_not_saved` until the last recording has its file: try again
in a few minutes. Nothing is deleted then.

---

## Failure log

See [06](06-recording-transcripts.md#failure-log) for the failure types.

### `POST /v1/sessions/{id}/failures`

Auth: service key (agent worker). Body: `{"failures": [{"client_failure_id",
"type", "occurred_at", "detail"}]}`. `type` is `agent_error`, `agent_no_answer`
or `agent_slow_answer`. `detail` accepts only `code`, `component`, `kind`,
`role`, `elapsed_ms` and `limit_ms`; other fields and free text give `422`.
Idempotent on `client_failure_id`. Response: `{"accepted": n}` (new rows).

### `PUT /v1/sessions/{id}/agent-voice/{recording_id}`

Auth: service key (agent worker), and only without the public proxy: a request
with `X-Forwarded-For` gets `404`. Query: `started_at`, `duration_ms`. Body: one
MP4 (AAC) file, at most `AGENT_VOICE_MAX_BYTES`. Idempotent for `recording_id`
(a ULID). Final answers: `409` recording not allowed (no consent, or recording
off), `410` session purged or unknown, `413` too large, `422` not a valid file.
The worker tries again after all others. See [06](06-recording-transcripts.md).

### `POST /v1/recorder/sync` and `PUT /v1/recorder/sessions/{id}/files/{file_id}`

Auth: service key (our own recorder, #2635), and only without the public proxy:
a request with `X-Forwarded-For` gets `404`. `sync` takes the joined rooms with
the people whose media is safe, and returns the people to record with a room
token. The `PUT` takes one MP4 or WebM file. Query: `role`, `started_at`,
`duration_ms`. Idempotent for `file_id`. Final answers: `409` no consent or
recording off, `410` session purged or unknown, `413` too large, `422` not valid.
See [06](06-recording-transcripts.md).

### `GET /v1/admin/failures`

Auth: support user. Sessions with failures, newest first.
Query: `days` (1-365, default 30), `failure_type`, `limit` (max 200), `before`
(the `next_before` of the previous page).

### `GET /v1/admin/failures/{session_id}`

Auth: support user. The failures with their position in the
session and in the best recording, the recordings with signed URLs, and the
transcript, and the feedback of the caller. `404` if the session has no
failures and no feedback.

## Spoken feedback

### `PUT /v1/sessions/{id}/feedback/{client_feedback_id}`

Auth: service key (agent worker). Body: `comment`, `status` (`complete` or
`partial`), `start_ms`, `end_ms`, `occurred_at`, `last_question`, `last_answer`,
`agent_mode`, `ai_enabled`. Idempotent. A second call replaces the comment, the
status and `end_ms`. The backend adds the consent text version of the session.
Response: `{"client_feedback_id", "training_allowed"}`. `404` for a purged session.

### `DELETE /v1/sessions/{id}/feedback/{client_feedback_id}`

Auth: service key. The caller took the feedback back in the call. `204`.

### `GET /v1/admin/feedback`

Auth: support user. All comments, newest first. Query: `days`, `limit` and
`before`, as `GET /v1/admin/failures`. Each read is stored in `media_access`, one
entry for each session.

## Responsibility for a risky question

### `POST /v1/sessions/{id}/responsibility`

Auth: service key (agent worker). The caller accepted or refused the responsibility for
a risky question (#2906). Body: `client_event_id` (8-64 characters), `accepted`,
`text_version` (for example `risk-v1`), `asked` (the text of the agent), `question`,
`words` (the exact words of the caller), `occurred_at` (ISO 8601 with the time zone).
Response: `{"client_event_id", "duplicate"}`. Idempotent: a second call with the same
`client_event_id` gives `200` and changes nothing. `404` for an unknown or a purged
session.

## Appointments

### `POST /v1/sessions/{id}/appointment`

Auth: service key (agent worker). No person is available, and the caller wants one at
another time (#2909). Body: `client_event_id` (8-64 characters), `preferred_time` (the
caller's own words, 1-500 characters), `contact` (phone or email, as the caller confirmed
it, 1-200), `question` (0-2000), `occurred_at` (ISO 8601 with the time zone). Response:
`{"client_event_id", "state": "stored", "duplicate"}`. `stored` says only that the request
is in the database; the email goes out later. Idempotent for `client_event_id`. `404`:
unknown or purged session. `422`: a field is not valid. `429`: this call has 3 requests.

### `GET /v1/admin/appointments`

Auth: support user. The requests, newest first, with `email_state` (`pending`, `sent`,
`failed`), `email_error` and `attempts`. `email_on`: the server can send email. Query: `q`,
`since`, `until` (not included), `limit` (max 200), `before_id` (the `next_before_id` of
the previous page). Each read is stored in `media_access`, one entry for each session.

## Questions of callers

### `GET /v1/admin/questions`

Auth: support user. What callers asked and what the AI answered, newest first, from
the transcript (#2907). Query: `show` (`review`, the default: emergency and risky;
`emergency`, `accepted`, `not_accepted`, `no_record`, `no_answer`, `all`), `q` (search),
`since`, `until` (not included), `limit` (max 200), `cursor` (the `next_cursor` of the
previous page). Each read is stored in `media_access`, one entry for each session.

### `GET /v1/admin/questions/export.csv`

Auth: support user. The same list as a file, at most 5000 rows. The header
`X-Truncated: true` says that there are more.

---

## Open calls

Plain multi-party A/V rooms joined by link only (no sign-in, no agent). Disabled unless `OPEN_CALLS_ENABLED=true`; all endpoints return `404`
otherwise. Rooms are named `call_<call_id>`, disjoint from session rooms
(`rs_<uuid>`). Call ids are 3–64 chars of `[a-z0-9-]`, lowercased.

### `GET /` — web client entry point
`200` HTML (the join screen; the server injects `window.APP_BASE` /
`window.APP_CALL_ID` and assets load from `/support-web/`). The **query
parameter name identifies the kind of link**, so new support types can share
the entry point:
- `?call=<code>` — open meeting (canonical meeting link, served directly).
- `?session=<id>` — support session (Google sign-in flow); `/join/<id>` redirects here.
- no parameter — new meeting: the client generates an editable `xxx-xxxx-xxx`
  code and offers "Start meeting".

Redirects (`302`) to `/?call=<code>`: non-canonical spellings
(`?call=Team-Sync`), nameless shorthands `?=<code>` and bare `?<code>`, the path
form `/call/<code>`, and `/call?call=<code>`. `/call` alone redirects to `/`.
Legacy `/support-web/?call=<code>` still works; the client rewrites the address
bar to `/?call=<code>`.

### `GET /v1/calls/{call_id}`
`{ "call_id", "recording_enabled", "recording_active", "room_active",
"participant_count", "maps_api_key", "maps_map_id", "consent_required",
"consent_text", "consent_text_version" }` — recording notice before
joining, whether the meeting is currently running, and the browser Maps key the
native app uses for "/show" maps (its web view loads with the public base URL as
origin, so the referrer restriction still applies).

### `POST /v1/calls/{call_id}/join`
Auth: none. Rate limit: `OPEN_CALL_JOIN_RATE_LIMIT`/min/IP (default 120). Body
`{ "display_name": string, "consent": { "accepted", "consent_text_version" } }`. Every
join needs a name (`400 name_required`; "Guest" is not a name) and a "yes" to the current text, also when recording is off: `403
consent_required` / `consent_declined` as in `POST /v1/sessions/join`.
Creates the room if needed (capped at `OPEN_CALL_MAX_PARTICIPANTS`, default 12)
and returns `{ "call_id", "livekit": LiveKitCredentials }` with a fresh
`guest-<name>-xxxxxxxx` identity, plus `recording_enabled`. `400 invalid_call_id`
on a malformed id.

### `POST /v1/translation-calls/{call_id}/join`
For `translation_mobile/` ([13](13-translation-agent.md)). `404` unless
`TRANSLATION_CALLS_ENABLED=true` (default off). Auth: none. Body and refusals as
in `POST /v1/calls/{call_id}/join`, but `details` holds the translation text: a
"yes" to the recording text does not count. Creates the room `tr_<call_id>` with
the translation worker and returns `{ "call_id", "livekit": LiveKitCredentials }`.
The token can publish a microphone only.

### `POST /v1/calls/{call_id}/end`
Called by the web client when the **last** participant hangs up (the hang-up
button otherwise just leaves). Auth: this call's LiveKit token (any participant). Stops all recording egress
(files finalize), sets room metadata `{"recording": false, "ended_by": <name>}`,
then deletes the LiveKit room, disconnecting everyone (`ROOM_DELETED`). `202`
`{ "ended": true, "ended_by" }`; idempotent if the room is already gone.

### `GET /v1/calls/{call_id}/media-check?url=<url>`
Validates a chat `/show <url>` link before it is sent. Auth: this call's
LiveKit token; 30/min/IP. Follows up to 5 redirects; every hop must be http(s)
and resolve only to public IPs (SSRF guard); only headers are read (HEAD, GET
fallback without reading the body). `200`
`{ "url", "final_url", "kind", "embed_url", "content_type", "status", "geo" }` with
`kind` ∈ `youtube | map | image | audio | video | webpage | link`; `embed_url`
is what receivers load full screen (YouTube/Maps embed URLs; `null` when a page
forbids framing). For maps, `geo` = `{lat, lng, zoom, label}` (from the link's
`@lat,lng,zoomz` / coordinate `q`, else OpenStreetMap Nominatim geocoding; `null`
if not found) drives an interactive Leaflet map; `embed_url` is the fallback. A `429` from the target counts as resolvable. Otherwise `422
media_unavailable` with a user-facing message (e.g. "Link didn't load (HTTP 404)").
The chat message carries the result as `show`; receivers re-validate it is
http(s) before rendering.

### `POST /v1/calls/{call_id}/recording/{start|stop|sync}`
Auth: `Authorization: Bearer <LiveKit token from /join>`; the token's room grant
must be this call's room (`401`/`403` otherwise). `403 recording_disabled` unless
`OPEN_CALL_RECORDING_ENABLED=true`. Returns `{ "recording", "started_by" }`.
Any participant may start or stop. `start` needs a stored "yes" of that person,
and only people with a stored "yes" are recorded (room metadata `no_consent`
counts the others). `sync` is a client nudge after publishing a
track so it is recorded immediately (a no-op when recording is off).

### `GET /v1/calls/{call_id}/recordings`
Auth: support user. The call link or a call token is not enough. Each read is
stored in `media_access` (viewer, kind, call, time). Returns `{ "call_id",
"recordings": [ { "name",
"participant", "identity", "source", "started_at", "size_bytes", "content_type",
"url" } ] }`, oldest first; `url` is a V4 signed GCS URL valid for
`SIGNED_URL_TTL_SECONDS`. Also `"event_logs": [ { "name", "started_at",
"size_bytes", "url" } ]` — the call's interaction logs (below).

### `POST /v1/calls/{call_id}/photos`
Auth: call token. Raw image body, `Content-Type: image/jpeg | image/png |
image/webp` (`415` otherwise; magic bytes must match, `400 invalid_photo`), ≤25 MB
(`413`); 20/min per identity. Query: `requested_by` (identity of who asked),
`width`, `height`. Stored at `calls/<call_id>/photos/<UTC ms>_<identity>_<hex>.<ext>`
and logged as a `photo` event. Returns `201 { "name", "participant", "identity",
"taken_at", "size_bytes", "content_type", "path", "url" }`; `path` is the stable
link below (relative to the app base), `url` a short-lived signed URL.

### `GET /v1/calls/{call_id}/photos/{filename}`
Auth: the `exp` and `sig` query values in the link (`path` in the upload
response), valid for `CALL_PHOTO_LINK_TTL_SECONDS` (4 hours). `302` to a fresh signed
URL; `404` for names that aren't call photos. The recordings list also returns
`"photos": [...]` (same shape).

**Remote phone camera (data topic `camctl`).** A phone client announces
`{type:"state", phone, cam, cams, torch, torchOn}` (to everyone on change, to
newcomers on join). Others send `{type:"cmd", op:"cycle"|"torch"|"photo", id,
on?}` to the phone only (`destinationIdentities`); it replies `{type:"result", id,
op, ok, error?}`. For `photo`, the phone captures a full-resolution still
(`ImageCapture.takePhoto`, else raises the track to its maximum size for one frame),
uploads it, and sends the requester a `chat` message whose `show` is the image
(`title: "Photo from <name>"`).

### `POST /v1/calls/{call_id}/events`
Auth: call token (as for recording). Body `{ "events": [ { "id", "type", "ts",
"data" } ] (≤100), "sent_at" }`; `ts`/`sent_at` are client epoch ms. Types:
`chat, pointer, mute, media_toggle, camera_switch, device_switch, stage_focus,
show_close, leave, data_packet, camera_control, torch`; `data` ≤8 KB; 120 events/min per identity;
duplicate `id`s are ignored. Returns `202 {"stored"}`. The server time of each
event is `ts + (received − sent_at)` (removes batching delay and client clock
skew; clamped to ±10 min).

**Interaction log.** Events (plus server-side `join`, `recording_start`,
`recording_stop`, `call_end`) are kept in `call_events` and exported as JSONL to
`calls/<call_id>/<UTC>_<room_sid>_events.jsonl`, one line per event:
`{ts, received_ts, client_ts, type, identity, name, data}`, sorted by `ts`
(ISO-8601 UTC, same clock as the recording file names). Re-exported 30 s after
new events and immediately on recording stop / call end.

**Recording.** State lives in LiveKit room metadata
(`{"recording", "started_by", "started_at" | "stopped_by", "skipped"}`) so every
client sees changes via `RoomMetadataChanged`. While on, a backend loop (every
3 s) plus `sync` start one Participant Egress per person who publishes audio or
video: their camera and mic muxed into one MP4 (H.264 + AAC) at
`calls/<call_id>/<UTC>_<identity>.mp4` in `GCS_BUCKET`. A camera turned on later
lands in the same file; late joiners get their own. `stop` stops every live
egress in the room; each start/stop cycle yields new files. One egress per
person (not per track) halves use of the LiveKit project's concurrent-egress
cap (observed 2–5 on the current plan); `skipped` counts people LiveKit refused,
retried every loop tick.

## Webhooks

### `POST /v1/webhooks/livekit`

Auth: LiveKit webhook signature (`WebhookReceiver.receive`). **Always return
`200` quickly** — enqueue work rather than doing it inline, and make every
handler idempotent, because LiveKit retries. The recordings start in the
background: LiveKit holds the later events of a room until the answer (#2756).

| Event | Handler action |
|---|---|
| `room_started` | mark session `active` |
| `participant_joined` | upsert `session_participants`; set `started_at` if null (caller or support only); if support → notify agent of mode change; if caller or support and `recording_enabled` → **start Participant Egress** for that person (idempotent: one live egress per role; 429 → background retry) |
| `track_published` | same idempotent Participant Egress start as a fallback (skip agent, skip if `recording_enabled=false`); when both humans have a recording row or this event supplies the second role, start Room Composite Egress |
| `track_unpublished` | no-op (egress ends on its own) |
| `participant_left` | set `left_at`; the mode follows the people who stay: caller alone `SOLO`, no caller `WRAP_UP` (it ends when the caller is back); log a dropped connection |
| `participant_connection_aborted` | log a dropped connection |
| `egress_started` | `recordings.state = active` |
| `egress_updated` | mirror state |
| `egress_ended` | set `state`, `gcs_uri`, `duration_ms`, `size_bytes`, or `error` |
| `room_finished` | set `ended_at`, state `completed`, trigger transcript export, check the session for missing parts (failure log) |

The agent joins with the identity `agent-<job id>`, which the LiveKit SDK sets.
Join and leave times come from the event, because LiveKit repeats webhooks.

A support session uses at most three concurrent egresses (two Participant, one
Room Composite). The LiveKit Cloud Build plan refuses concurrent egresses past
a small limit (`429 resource_exhausted`, observed 2–5); five per session (one
Track Egress per track, before #2318) lost a recording on every short call.
Participant Egress needs no track SID, so it starts on `participant_joined`,
the earliest moment.

---

## Health

`GET /healthz` — liveness. `GET /readyz` — checks Postgres, LiveKit API, GCS.
`GET /metrics` — Prometheus. Auth: service key. Labels hold route templates, never ids.

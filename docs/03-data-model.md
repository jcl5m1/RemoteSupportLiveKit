# 03 — Data Model

PostgreSQL 15+. SQLAlchemy 2.0 declarative models, Alembic migrations.
All timestamps are `TIMESTAMPTZ`, stored UTC.

## Enums

```sql
CREATE TYPE session_state AS ENUM (
  'pending',            -- created, awaiting consent
  'consent_declined',
  'active',             -- room exists, at least one human connected
  'completed',
  'failed',
  'purged'
);

CREATE TYPE participant_role AS ENUM ('caller', 'support', 'agent');

CREATE TYPE agent_mode AS ENUM ('SOLO', 'ASSISTED', 'WRAP_UP');

CREATE TYPE recording_kind AS ENUM (
  'track_video',     -- legacy: one Track Egress per track (before #2318)
  'track_audio',     -- legacy
  'room_composite',
  'participant',     -- one Participant Egress per person (#2318)
  'agent_voice'      -- the agent's own voice, saved by the worker (#2632)
);

CREATE TYPE recording_state AS ENUM (
  'starting', 'active', 'ending', 'complete', 'failed', 'aborted'
);

CREATE TYPE utterance_source AS ENUM (
  'agent_stt',       -- caller speech, via AgentSession STT
  'support_stt',     -- support speech, via parallel STT stream
  'agent_llm'        -- agent's own generated reply
);
```

## Tables

### `sessions`

| Column | Type | Notes |
|---|---|---|
| `id` | `uuid` PK | |
| `room_name` | `text` UNIQUE NOT NULL | `rs_{id}` |
| `state` | `session_state` NOT NULL | default `pending` |
| `join_code` | `char(6)` | nullable once expired; see partial unique index |
| `join_code_expires_at` | `timestamptz` | |
| `join_code_used_at` | `timestamptz` | set by the first supporter; the code does not work again |
| `support_token_hash` | `text` | SHA-256 of the token that lets the supporter's device reconnect |
| `caller_name` | `text` | name that the caller gave |
| `caller_identity` | `text` | assigned at consent time |
| `support_identity` | `text` | assigned at join time |
| `support_user_id` | `text` | FK to your identity provider's subject |
| `ai_enabled` | `boolean` NOT NULL default `true` | FR-4.4 |
| `agent_mode` | `agent_mode` NOT NULL default `'SOLO'` | |
| `metadata_version` | `integer` NOT NULL default 0 | the `v` field |
| `recording_enabled` | `boolean` NOT NULL default `true` | false if declined w/ fallback |
| `started_at` | `timestamptz` | first human media |
| `ended_at` | `timestamptz` | |
| `transcript_exported_at` | `timestamptz` | |
| `created_at` / `updated_at` | `timestamptz` NOT NULL | |

```sql
-- A join code must be unique only among sessions that can still be joined.
CREATE UNIQUE INDEX ux_sessions_active_join_code
  ON sessions (join_code)
  WHERE state IN ('pending','active') AND join_code IS NOT NULL;

CREATE INDEX ix_sessions_state_created ON sessions (state, created_at DESC);
```

`started_at` is the zero point for every transcript offset. It is set once, on
the first `participant_joined` webhook, and never updated.

### `session_participants`

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK → sessions ON DELETE CASCADE | |
| `role` | `participant_role` NOT NULL | |
| `identity` | `text` NOT NULL | |
| `display_name` | `text` | |
| `verified` | `boolean` | supporter: `false` without sign-in; null for the caller and the agent |
| `joined_at` / `left_at` | `timestamptz` | |

```sql
CREATE UNIQUE INDEX ux_participants_session_role
  ON session_participants (session_id, role);   -- enforces FR-1.8
```

### `recordings`

One row per egress, one `participant` row per file of our own recorder (#2635,
`egress_id` = `own:<file id>`), plus one `agent_voice` row (no egress, `egress_id` =
`agent-voice:<recording id>`). In the happy path: one `participant` row per
human (caller, support), one `room_composite` row and one `agent_voice` row. A rejoin adds a
`participant` row. Sessions recorded before #2318 have four `track_*` rows
plus the composite instead.

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK NOT NULL | |
| `egress_id` | `text` UNIQUE NOT NULL | from LiveKit |
| `kind` | `recording_kind` NOT NULL | |
| `role` | `participant_role` | null for `room_composite` |
| `track_sid` | `text` | legacy `track_*` rows only; null for `participant` and `room_composite` |
| `state` | `recording_state` NOT NULL | |
| `gcs_uri` | `text` | `gs://bucket/...`, set on completion |
| `mime_type` | `text` | |
| `duration_ms` | `bigint` | |
| `size_bytes` | `bigint` | |
| `error` | `text` | |
| `started_at` / `ended_at` | `timestamptz` | |
| `created_at` | `timestamptz` NOT NULL DEFAULT now() | row age for the lost-egress reconcile |

```sql
CREATE INDEX ix_recordings_session ON recordings (session_id);
```

### `transcript_utterances`

The core transcript table. One row per **finalized** utterance (FR-6.3: interims
are never persisted).

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK NOT NULL | |
| `client_utterance_id` | `text` NOT NULL | agent-generated ULID, for idempotency |
| `role` | `participant_role` NOT NULL | speaker |
| `identity` | `text` NOT NULL | |
| `source` | `utterance_source` NOT NULL | |
| `start_ms` | `bigint` NOT NULL | offset from `sessions.started_at` |
| `end_ms` | `bigint` | |
| `text` | `text` NOT NULL | |
| `language` | `text` | BCP-47, from STT |
| `confidence` | `real` | when the provider supplies it |
| `agent_mode` | `agent_mode` | mode at time of utterance |
| `ai_enabled` | `boolean` | AI state at time of utterance |
| `created_at` | `timestamptz` NOT NULL | |

```sql
CREATE UNIQUE INDEX ux_utterance_idem
  ON transcript_utterances (session_id, client_utterance_id);

CREATE INDEX ix_utterance_session_time
  ON transcript_utterances (session_id, start_ms);
```

The idempotency index is what makes the agent's retry-on-failure loop safe: it
can re-POST a batch after a network blip and use `ON CONFLICT DO NOTHING`.

Recording `agent_mode` and `ai_enabled` **on each utterance** is deliberate. It
means the transcript alone answers "was the AI muted when this was said?" without
a join against the event log, which matters when the export is read in isolation.

### `agent_events`

Audit log for everything the agent does that isn't speech.

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK NOT NULL | |
| `event_type` | `text` NOT NULL | see below |
| `actor` | `text` NOT NULL | `support-u_412`, `system`, `agent` |
| `payload` | `jsonb` NOT NULL default `'{}'` | |
| `occurred_at` | `timestamptz` NOT NULL | |

Event types: `agent_dispatched`, `agent_joined`, `mode_changed`,
`ai_enabled_changed`, `agent_interrupted`, `tool_called`, `agent_error`,
`agent_left`, `support_directive`, `responsibility_accepted`,
`responsibility_declined`.

The two `responsibility_*` events hold words of the caller (#2907, see
[06](06-recording-transcripts.md)). A purge of the session deletes them. The unique index
`ux_agent_events_client_event` on `(session_id, payload ->> 'client_event_id')` makes a
retry of the agent free.

### `session_failures`

One row for each failure in a support session (#2616). The backend and the agent
worker write it. Types and conditions: [06](06-recording-transcripts.md#failure-log).

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK NOT NULL | `ON DELETE CASCADE` |
| `failure_type` | `text` NOT NULL | for example `recording_failed` |
| `source` | `text` NOT NULL | `backend` or `agent` |
| `dedupe_key` | `text` NOT NULL | unique with `session_id`, so a repeated write has no effect |
| `detail` | `jsonb` NOT NULL default `'{}'` | codes and numbers only; never speech or error text |
| `occurred_at` | `timestamptz` NOT NULL | |
| `created_at` | `timestamptz` NOT NULL | |

### `session_feedback`

What a caller said after the word "feedback" (#2617, [05](05-agent-design.md#spoken-feedback)).

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK NOT NULL | `ON DELETE CASCADE`; a purge deletes the rows |
| `client_feedback_id` | `text` NOT NULL | from the agent; unique with `session_id` |
| `comment` | `text` NOT NULL | |
| `status` | `text` NOT NULL | `complete`, or `partial` if the call ended in the comment |
| `start_ms`, `end_ms` | `bigint` | from `sessions.started_at`, as the transcript |
| `occurred_at` | `timestamptz` NOT NULL | time in a recording: `occurred_at - recordings.started_at` |
| `last_question`, `last_answer` | `text` | the caller turn and the AI reply before the feedback |
| `agent_mode`, `ai_enabled` | `text`, `boolean` | at the start of the feedback |
| `consent_text_version` | `text` | the text that the caller accepted; written once |
| `training_allowed` | `boolean` NOT NULL default `false` | true only if that text names training. Never for `v1.0` |
| `created_at` | `timestamptz` NOT NULL | |

`sessions.app_version` and `sessions.app_platform` hold the version of the
caller's app. They are null for older apps.

### `consent_events`

| Column | Type | Notes |
|---|---|---|
| `id` | `bigserial` PK | |
| `session_id` | `uuid` FK | null for open calls |
| `accepted` | `boolean` NOT NULL | |
| `role` | `text` NOT NULL | `caller`, `support` or `guest` |
| `call_id` | `text` | open calls: the code; translation calls: the room name `tr_<code>`; `session_id` is then null |
| `identity`, `display_name` | `text` | the person who answered |
| `consent_text_version` | `text` NOT NULL | e.g. `v2.0`, see `services/consent.py` |
| `ip_address` | `inet` | |
| `user_agent` | `text` | |
| `occurred_at` | `timestamptz` NOT NULL | |

### `data_purges`

Tombstone left behind by `DELETE /v1/sessions/{id}/data`.

| Column | Type |
|---|---|
| `id` `bigserial` PK, `session_id` `uuid`, `requested_by` `text`, `objects_deleted` `int`, `utterances_deleted` `int`, `occurred_at` `timestamptz` |

Purging sets `sessions.state = 'purged'` and nulls out media/transcript content,
but keeps the session row and this tombstone so audits stay coherent.

### `appointment_requests`

A caller wants a person at another time (#2909). The row has the preferred time, the contact
and the question, and it is the outbox of the email: `email_state` (`pending`, `sending`,
`sent`, `failed`), `attempts`, `next_attempt_at`, `sent_at`, `last_error` (a code). Unique:
`(session_id, client_event_id)`. Deleted with the session and by a purge. See
[15](15-waiting-callers.md).

### `support_requests`, `support_duty`, `push_subscriptions`

For [15](15-waiting-callers.md) (#2666). `support_requests` has one row for each call
whose caller asked for a person: the time, and the time, the number and the reach of
the alerts. `support_duty` has one row for each supporter: email, `on_duty`, and the
last request of the open page. `push_subscriptions` has the push address of each
browser. The address is a secret. The row goes away when the push service says that
the browser is gone.

## GCS object layout

Single bucket, uniform bucket-level access, no public objects.

```
gs://{GCS_BUCKET}/
  sessions/{session_id}/
    media/
      caller-video-{track_sid}.mp4
      caller-audio-{track_sid}.ogg
      support-video-{track_sid}.mp4
      support-audio-{track_sid}.ogg
      composite.mp4
    transcript/
      transcript.jsonl
      transcript.vtt
      transcript.txt
    session.json          # denormalized metadata snapshot, written at export
```

Audio track egress produces Opus in an OGG container. Video container depends on
the negotiated codec — H.264 → `.mp4`, VP8 → `.ivf`. FR-2.4 forces H.264 so the
`.mp4` path is the only one exercised; the egress webhook handler must still read
the actual filename from `EgressInfo` rather than assuming an extension.

Clients never get bucket credentials. Media is served through
`GET /v1/sessions/{id}/recordings`, which returns V4 signed URLs with a
`SIGNED_URL_TTL_SECONDS` (default 900) lifetime.

## `transcript.jsonl` format

One JSON object per line, ordered by `start_ms`:

```jsonl
{"seq":1,"role":"agent","identity":"agent","source":"agent_llm","start_ms":1200,"end_ms":4300,"text":"Hi, thanks for calling support. What can I help you with?","agent_mode":"SOLO","ai_enabled":true}
{"seq":2,"role":"caller","identity":"caller-3af91b0c","source":"agent_stt","start_ms":5100,"end_ms":9800,"text":"My router keeps dropping the connection.","language":"en","confidence":0.94,"agent_mode":"SOLO","ai_enabled":true}
{"seq":3,"role":"support","identity":"support-u_412","source":"support_stt","start_ms":15200,"end_ms":19000,"text":"Hi, this is Dana, I've got your details up.","language":"en","confidence":0.91,"agent_mode":"ASSISTED","ai_enabled":true}
```

After the utterances, each responsibility record of the call (#2907) is one line. Only these
lines have the key `event`, and a `marker` such as `RESPONSIBILITY ACCEPTED (risk-v1)`.

`session.json` carries the header the JSONL omits: session id, room name,
participants, start/end times, mode timeline, AI toggle timeline, and the list of
media objects with their durations.

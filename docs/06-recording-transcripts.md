# 06 — Recording & Transcripts

## Egress plan

At most three egresses per session (since #2318, 2026-12-27):

| # | Type | Subject | Output | Container |
|---|---|---|---|---|
| 1 | Participant Egress | caller camera + mic | `caller-participant-{utc}` | `.mp4` (H.264 + AAC) |
| 2 | Participant Egress | support camera + mic | `support-participant-{utc}` | `.mp4` (H.264 + AAC) |
| 3 | Room Composite | whole room, grid layout | `composite` | `.mp4` |

1–2 give one file per person (FR-5.1). 3 exists because a single-clock file of
the whole call is much easier to review by hand (FR-5.2).

### ADR: one Participant Egress per person (#2318)

Until 2026-12 a session used five egresses: one Track Egress per human track
(caller audio, caller video, support audio, support video) plus the composite.
The LiveKit Cloud Build plan refuses concurrent egresses past a small limit
(`429 resource_exhausted`, observed 2–5, see [04](04-api-contract.md)). The 4th
or 5th start of every session failed. The background retry could not recover
on short calls, because the room was gone before the retry ran, so the weekly
E2E test lost a recording.

The fix uses fewer egresses, not a plan change (user decision, option A). A
Participant Egress records one person's camera and mic into one MP4. This is
the same pattern as open-call recording (`services/call_recording.py`). Two
people use two egresses instead of four.

Trade-offs:

- Audio and video of one person are now muxed into one file, not two. Extract
  a stream with `ffmpeg -map` when a separate file is necessary.
- Participant Egress transcodes (H.264 + AAC), so it costs more egress CPU per
  file than Track Egress. The file always plays, whatever codec the client
  publishes.
- The composite is kept. It is the only file that contains the agent's audio
  and the only file with one clock for both people. It does not duplicate the
  participant files: those keep each person at full resolution, separately.

Sessions recorded before #2318 keep their `track_audio` / `track_video` rows.
The API returns them unchanged.

The agent is **excluded** from participant egress. The composite has its voice,
and the agent worker saves the voice in its own file (next section).

## The agent's own voice (#2632)

A call with only the AI agent has no composite, so no egress file has the
agent's voice. The agent worker saves it, with no egress and no LiveKit quota.

```
AgentSession audio output ─► VoiceTap ─► speaker track in the room
                                │ copy (bounded queue, own thread)
                                ▼
         AGENT_VOICE_DIR/<session>_<recording>/  audio.pcm + index.jsonl (locked)
                                │ the lock is free: the job ended or was killed
                                ▼
         voice-uploader thread ─► ffmpeg (AAC, 48 kbit/s) ─► PUT …/agent-voice/<recording>
                                                                  │
                                    sessions/<id>/media/agent-voice-<utc>-<recording>.m4a
                                    recordings row: kind agent_voice, role agent
```

- **Content:** only what the caller heard. An interrupted sentence ends where
  the playback stopped. The pauses between the sentences are silence.
- **Alignment:** `started_at` plus the position in the file is the wall-clock
  time. In a local test, the voice in the file was 24 to 53 ms before a listener
  in the room heard it. Align with the `started_at` of the other files.
- **Consent:** the worker writes nothing before the backend says
  `recording_allowed` (recording on, and the caller's consent stored). The
  backend checks this again at the upload.
- **The call comes first:** an error, a slow disk or a limit stops the file, not
  the call. The failure log then has a `recording_failed` row with the kind
  `agent_voice`.
- **Limits:** `AGENT_VOICE_MAX_MB` (350, about two hours of speech) for one
  call, `AGENT_VOICE_SPOOL_MAX_MB` (2000) for all files that wait, and
  `AGENT_VOICE_MIN_FREE_MB` (1000) of free disk space.
- **Restart:** the folder is on the Docker volume `agent_voice`. After a crash or
  a deploy, the next worker sends the files that wait. A sentence that a hard
  kill cut ends at the last known second.
- **Retry:** the worker tries again for 7 days, then it deletes the file and logs
  `upload_expired`. The backend's answers 409, 410, 413 and 422 are final.
- **Deletion:** the file is in the session's folder, so the purge and the
  retention job delete it. The backend refuses a file for a purged session, and
  the worker then deletes its copy.
- **LiveKit Cloud:** the session starts with `record=False`, so a dashboard
  switch cannot send the audio to LiveKit observability.

The file arrives after the call, so `session.json` of the transcript export does
not list it. Use `GET /v1/sessions/{id}/recordings`.

**Later: no composite.** `ROOM_COMPOSITE_ENABLED=false` stops the composite. A
call with a supporter then uses two egresses, not three. Keep it `true` until a
production call proved the agent voice file.

## Our own recorder (#2635)

LiveKit egress has 60 free minutes per month. Our own recorder (`recorder/`)
needs no egress. It is a small Go service on the production VM.

```
backend ◄── POST /v1/recorder/sync, 1 per second ──► recorder ──► joins the room, hidden
   │        "record these people" / "these are safe"     │         and subscribe-only
   │                                                     ▼
   │                         spool/<session>/<role>_<time>_<sid>/*.rec   encoded frames
   │                                                     │ the person left
   │                                                     ▼
   └◄── PUT /v1/recorder/sessions/<id>/files/<file> ── mux.py ──► MP4 (H.264) or WebM (VP8)
            sessions/<id>/media/<role>-participant-own-<utc>-<id>.mp4
            recordings row: kind participant, egress_id own:<file id>
```

`RECORDER_MODE` (in `backend.env`):

| Mode | LiveKit egress | Our recorder |
|---|---|---|
| `cloud` (default) | records, as before | joins no call |
| `both` | records, as before | records too, for the comparison |
| `own` | only as the fallback; no composite | records |

- **Consent:** the backend names a person only if the last stored answer of this
  person is "yes" to text v2.0 and the person is in the room. The recorder subscribes to
  nobody else. The backend checks the consent again before it stores a file.
- **Quality:** the recorder copies the encoded frames. It does not decode or
  encode. It asks for the best video layer. Each person has separate files.
- **Several files for one person:** each connection gives a new file. A new video
  size (a turned phone) also starts a new file, because players show a change of
  the size in one file wrongly. Align the files with `started_at`.
- **Time:** `started_at` plus the position in the file is the wall-clock time on
  the VM when the frame arrived. Local tests: the picture is within 5 ms.
- **Fallback in mode `own`:** the recorder confirms each person every second,
  after the frames are on the disk. If the first confirmation takes longer than
  `RECORDER_CONFIRM_SECONDS` (6), or a later one is older than
  `RECORDER_SILENCE_SECONDS` (10), the backend logs `recorder_failed` and starts
  LiveKit egress for this person. Our recorder then leaves this person to
  LiveKit. In mode `both`, the backend only logs the failure.
- **End:** the recorder leaves when the last person leaves, when the session
  ends, after 15 s without a person, or after 3 hours. LiveKit does not keep a
  room open for it.
- **Restart:** after a crash, the recorder joins the calls again and finishes the
  files that it finds. A kill costs about 2 s of the recording.
- **Limits:** 512 MB of memory and 0.75 CPU. With more than 3000 MB of waiting
  files, or less than 2500 MB of free disk, it stops, and LiveKit takes over.
- **Deletion:** the recorder deletes its copy after the upload. The backend
  refuses files of a purged session, and the recorder then deletes them. A file
  that it cannot send for 48 hours is deleted.
- **Keys:** the recorder has only the service key. The backend gives it a token
  for one room, for 60 s, that cannot send or publish.
- **Open calls** do not use it yet.

Tests: `recorder/`, `backend/tests/test_recorder.py`, and end to end with a local
LiveKit server: `scripts/recorder-e2e/`. Operation:
[runbooks/recorder.md](runbooks/recorder.md).

### ADR: force H.264

The clients still publish H.264 (`videoCodec: 'h264'`, simulcast off). Track
Egress needed this, because it does no transcoding and writes VP8 as `.ivf`.
Participant Egress transcodes to H.264 anyway, but H.264 is hardware-encoded on
every iOS and Android device we care about, which is better for battery, and
legacy rows depend on it. With exactly one subscriber there is no simulcast
layer to choose.

The webhook handler reads the actual filename from `EgressInfo.file_results`
rather than assuming the requested path.

### When egress starts

`participant_joined` webhook → look up the role from the identity → start one
Participant Egress → insert a `recordings` row (`kind='participant'`) keyed on
the returned `egress_id`. A Participant Egress needs only the identity, not a
track SID, so it starts as early as possible. An early start also gives the 429
retry the most time before the call ends.

Every `track_published` calls the same start again as a fallback (missed join
webhook, failed start, rejoin). The start is idempotent: at most one live
(`starting`/`active`) participant egress per session and role. A
transaction-scoped Postgres advisory lock serializes concurrent starts for one
person, so a join and a publish webhook that arrive together start one egress.
A person who leaves and rejoins gets a new egress and a new file (the
`{utc}` stamp in the path keeps the first file).

The start runs in the background (#2756): it can take 10 s, and LiveKit sends an
event again and holds the later ones (`participant_left`) until the answer. No
recording gets lost by this:

- One start at a time runs for each person. An event during a start makes it look
  one time more. A start that failed is tried again after 2 s and 10 s also without an
  event. The failure log has the reason until a try works.
- After a start without a clear answer (a timeout), the next try asks `list_egress`
  first. So a start that LiveKit accepted gives no second recording.
- Nothing starts after the end of a call. A purge waits for the starts that run. It is
  refused while the call is active or a recording is not saved yet (#2793).
- A person can come back while the recording of the old connection still runs. When it
  ends, the backend starts the new one.
- The consent is checked at the moment of the start, not at the moment of the event.
- Before it stops, the backend waits up to 8 s for the starts that run. For this, the
  start command needs `exec uvicorn`: without `exec`, the shell keeps the stop signal.
- When it starts, the backend asks LiveKit who is in the rooms of the active calls,
  and starts each recording that is missing. This is also for a retry after a `429`
  that the stop ended. If LiveKit has an error, it asks again for 2.5 minutes, and then
  writes a failure for each person without a recording. Not with `RECORDER_MODE=own`:
  our recorder records then, and it logs its own failures.
- A `429` is in the failure log from the first refusal. A later start that works removes it.
- The check for missing recordings at the end of a call waits for a start that runs.

```python
await lkapi.egress.start_participant_egress(
    api.ParticipantEgressRequest(
        room_name=session.room_name,
        identity=identity,
        screen_share=False,
        file_outputs=[api.EncodedFileOutput(
            file_type=api.EncodedFileType.MP4,
            filepath=f"sessions/{session.id}/media/{role}-participant-{utc}.mp4",
            gcp=api.GCPUpload(credentials=..., bucket=...),
        )],
    )
)
```

Composite egress starts on the first `track_published` after both humans have
a recording row (or this event supplies the second role), also under an advisory lock,
because the starts of the two people can end at the same time. It uses
`EncodedFileOutput` with `EncodedFileType.MP4` and a grid layout.

```python
await lkapi.egress.start_room_composite_egress(
    api.RoomCompositeEgressRequest(
        room_name=session.room_name,
        layout="grid",
        audio_only=False,
        file_outputs=[api.EncodedFileOutput(
            file_type=api.EncodedFileType.MP4,
            filepath=f"sessions/{session.id}/media/composite.mp4",
            gcp=api.GCPUpload(credentials=..., bucket=...),
        )],
    )
)
```

### Sync and clocks

The participant files have independent start times. Each `recordings` row records
`started_at`, and the composite provides a single-clock reference. For any
downstream alignment work, use `started_at` deltas relative to
`sessions.started_at` — the same zero point the transcript uses. This is why
`sessions.started_at` is written once and never updated.

Be aware that LiveKit Cloud participant/track egress has known A/V drift reports
on long calls. The composite is the mitigation for human review; the separate
tracks are the archival source of truth. If drift becomes a product problem, the
fix is post-processing against transcript timestamps, not a different egress
type.

### Lifecycle and failure

`egress_started` / `egress_updated` / `egress_ended` webhooks mirror state into
`recordings`. All `EgressInfo` fields are Unix nanoseconds (timestamps and
`file_results[].duration`); the backend converts them. On `egress_ended`, read
`EgressInfo.file_results[0]` for `filename`, `size`, `duration`, and store
`gs://{bucket}/{filename}`.

LiveKit Cloud rejects an egress start past its concurrent-egress limit with
`429 resource_exhausted` (back-to-back calls hit it). The triggering webhook
fires once, so the backend retries the start in the background (5 s, 15 s,
45 s, 90 s) before giving up on the recording. A retry stops when the room is
gone (LiveKit then answers with a non-429 error).

A periodic reconcile polls `list_egress` for rows still in progress, so a lost
webhook can't leave a recording "starting" forever. If LiveKit no longer knows
the egress (`404`) and the row is older than 10 minutes, the row is marked
`failed` with `error='egress no longer known to LiveKit'`.

A failed egress sets `state='failed'` with the error text and **does not** end the
call (FR-5.6). The session record then shows a partial recording set, which is
strictly better than dropping a support call because a recorder hiccuped.

Egresses stop automatically when the room ends. Explicit `stop_egress` is only
needed for the "stop recording mid-call" feature, which is not in scope.

## Questions of callers

A support user reviews the questions of callers at `/support-web/questions/` (#2907).
There is no second log: the page reads `transcript_utterances`. A purge removes the
questions too, and the ingest endpoint refuses a late batch for a purged session.

- Caller sentences without other speech between them are one question. All that the
  agent says before the next caller sentence is the answer.
- "Emergency (declined)": the agent said the fixed text `DECLINED_TEXT`.
- Risky question: the agent said `RISK_QUESTION`. The entry also has the words about the
  responsibility and the answer after them. The result ("Responsibility accepted" or "not
  accepted") comes only from the stored record, never from the words. "Record missing":
  there is no record. The caller left, asked for a person or spoke about something else,
  or the record was lost.
- A fixed text that the caller cut off also counts, from 12 characters.

The backend finds the texts by their words: `KNOWN_TEXTS` in
`backend/app/services/questions.py`. For a new wording in the agent, add it there and
keep the old ones. A test compares the list with the agent.

## Responsibility record

The answer of the caller to `RISK_QUESTION` is a permanent record of the call (#2907): one
row in `agent_events` with the type `responsibility_accepted` or `responsibility_declined`,
the exact words, the text version, the time of the agent and the time of the server. It
has the same retention as the transcript, and a purge deletes it with the transcript. The
export has it in `session.json` (`responsibility`), in `transcript.jsonl` (the lines with
the key `event`, after the utterances) and in `transcript.txt`:

```
[00:42] *** RESPONSIBILITY ACCEPTED (risk-v1) 2027-01-01T12:00:42Z: "Yes, I accept ..." ***
```

The captions (`transcript.vtt`) do not have it. Code: `backend/app/services/responsibility.py`.

## Failure log

Each failure in a support session is one `session_failures` row (#2616). A
support user sees the failed sessions at `/support-web/failures/`: the list, then for
one session the failures, the recording at the time of the failure, and the
transcript.

| Type | Written by | Condition |
|---|---|---|
| `recording_refused` | backend | LiveKit refused the egress start, also after the retries. A later successful start removes the row. |
| `recording_failed` | backend, agent | an egress started, then failed or was aborted. Kind `agent_voice`: the worker could not save or send the voice; a later upload removes the row. |
| `recording_missing` | backend | at the end of the session, an expected egress has no `recordings` row and no refusal. Kind `agent_voice`: the agent spoke, and no file came in `AGENT_VOICE_GRACE_SECONDS` (900). |
| `recorder_failed` | backend | our own recorder did not confirm a person in time. Codes: `no_confirmation`, `stopped`, `disk_full` (#2635). |
| `dropped_connection` | backend | a person left with a LiveKit reason that is not a hang-up (for example `CONNECTION_TIMEOUT`), or could not finish the connection |
| `unclean_end` | backend | the idle sweeper closed the session (`room_gone`, `abandoned_room`), or the caller never joined |
| `agent_missing` | backend | the agent never joined the call, or it was lost and did not come back (code `not_back`) |
| `agent_error` | agent, backend | an STT, LLM or TTS error that the SDK does not retry, a crash of the job, or a lost agent connection |
| `agent_no_answer` | agent | no agent voice `NO_ANSWER_SECONDS` (20) after the caller stopped, or the caller left after a long wait |
| `agent_slow_answer` | agent | the agent voice started later than `SLOW_ANSWER_SECONDS` (6) after the caller stopped |

Rules:

- A row holds codes and numbers. It never holds speech or an error message,
  because a provider can put the caller's words in a message.
- Writes are idempotent (`dedupe_key`). A session has at most
  `FAILURE_MAX_PER_SESSION` (100) rows.
- An error in the log never breaks a call. The backend and the agent only write
  it to their container log.
- `recording_missing` and `agent_missing` need a call of at least
  `FAILURE_MIN_CALL_SECONDS` (10). Test sessions without metered features
  (`X-Test-Skip-Metered`) have no such rows.
- Open calls are not in this log.

Code: `backend/app/services/failures.py`, `backend/app/routers/failures.py`,
`agent/agent/failures.py`, `backend/app/static/support-web/failures/`. The
same page lists the spoken feedback of callers (#2617), also for sessions
without a failure.

The page uses Google sign-in in the browser. This needs `FIREBASE_WEB_API_KEY`
on the server, and the host name in the Firebase console under Authentication >
Settings > Authorized domains.

### Idle sweeper

The sweeper closes a session only when nobody is in its room. The `sessions`
row changes only on control events, not when people speak. After
`IDLE_SESSION_TIMEOUT_SECONDS` without a control event, the sweeper asks LiveKit
who is in the room. A caller or a supporter in the room keeps the session open.
If LiveKit gives no answer, the session stays open until the next sweep
(`backend/app/services/idle_sweeper.py`).

## Transcript pipeline

```
caller speech ─► AgentSession STT ─► user_input_transcribed (is_final) ─┐
support speech ► SupportTranscriber ─► FINAL_TRANSCRIPT ────────────────┼─► TranscriptSink
agent speech ──► conversation_item_added (role=assistant) ──────────────┘        │
                                                                                 │ batch
                                                                                 ▼
                                                          POST /v1/sessions/{id}/utterances
                                                                                 │
                                                                                 ▼
                                                                   transcript_utterances
                                                                                 │
                                                            room_finished        ▼
                                                            ──────────────► export to GCS
```

### Live captions on the client

The agent publishes transcriptions to the `lk.transcription` text stream topic
when `text_output=True`. Clients register a handler for that topic; each chunk
carries `lk.transcription_final` and `lk.transcribed_track_id` attributes, and
the stream's sender identity is the transcribed participant.

**Known upstream caveat:** there are open issues where transcription text streams
are only generated for one participant, and where the sender identity is reported
as the agent rather than the speaker. Do not build speaker attribution on the
client. The client stream is a *display* convenience only; the durable,
correctly-attributed transcript is the one the agent worker POSTs to the backend,
where attribution is structural. If the client stream misattributes, captions
look slightly wrong for a moment — the stored record stays correct.

The support transcript panel (FR-6.7) renders from the text stream for
low-latency interims, and reconciles against `GET /v1/sessions/{id}/transcript`
every 10 seconds for authoritative finals.

### Export

Triggered by `room_finished`, retryable via `POST .../transcript/export`.

1. Read all `transcript_utterances` for the session ordered by `start_ms`.
2. Write `transcript.jsonl` — one object per line, schema in [03](03-data-model.md).
3. Write `transcript.vtt` — WebVTT cues, speaker prefixed as
   `<v Caller>` / `<v Support>` / `<v Assistant>`, timings from `start_ms`/`end_ms`.
   This drops straight into a player alongside `composite.mp4`.
4. Write `transcript.txt` — `[mm:ss] SPEAKER: text`, one per line.
5. Write `session.json` — the header metadata, mode timeline, AI toggle timeline,
   and media manifest.
6. Set `sessions.transcript_exported_at`.

Export is idempotent: it overwrites the same five object paths. Re-running it
after a late-arriving utterance batch is safe and is the intended recovery path.

### Times

`start_ms` counts from `sessions.started_at`, the time when the first person
joined. The agent job often loads the session before that. It then asks the
backend every second until the start is known, and the transcript waits for it,
at most 10 s. After that, or if the call ends first, the times count from the
load of the session: an estimate, and the agent log says so. Before #2616 (up to
2026-12-30), most sessions have `start_ms` 0 in all rows.

### Diarization

There is no diarization model in this system, and that is the design. Each
utterance's speaker is known because it arrived on a specific participant's
track. Acoustic diarization on a mixed stream would be strictly worse: it
introduces speaker-confusion errors, adds latency, and costs money to solve a
problem we do not have.

The one thing structural attribution cannot do is separate two people speaking
into the *same* microphone. If that becomes a requirement (a caller hands the
phone to someone else), it is a new feature — speaker-change detection on a
single track — not a change to this design.

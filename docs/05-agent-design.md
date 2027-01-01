# 05 — AI Agent Design

The most subtle part of the system. Read this before writing any agent code.

## The core constraint

> The agent must **hear both** humans, but **speak to only one**.

`AgentSession` is a closed loop: input → VAD → turn detection → STT → LLM → TTS →
output. If you feed it both participants' audio, support's speech becomes a user
turn and the agent answers support out loud. That violates FR-3.4.

The fix is to use `RoomOptions.participant_identity` to bind the entire input
pipeline to the caller, and to handle support's audio **outside** the session:

```
caller mic ──► AgentSession (VAD, turn detect, STT, LLM, TTS) ──► agent speech
                     ▲
                     │ read-only context injection
                     │
support mic ──► SupportTranscriber (STT only, no VAD/turn logic)
                     │
                     └──► transcript sink ──► backend
```

`SupportTranscriber` has no path to `generate_reply()`. Structurally, not by
prompt instruction, support cannot make the agent talk. Prompt-level guardrails
are a defense-in-depth layer on top, never the primary mechanism.

## Worker skeleton

```python
# agent/agent/main.py
from livekit import agents, rtc
from livekit.agents import Agent, AgentSession, room_io

server = agents.AgentServer()

@server.rtc_session(agent_name="support-agent")
async def entrypoint(ctx: agents.JobContext):
    meta = json.loads(ctx.job.metadata or "{}")   # {"session_id", "caller_identity", ...}
    state = SessionState.from_backend(meta["session_id"])

    session = AgentSession(
        stt=STT_MODEL,          # "deepgram/nova-3:multi"
        llm=llm_guard,          # our Gemma (agent/gemma.py)
        tts=TTS_MODEL,          # "cartesia/sonic-3:<voice-id>"
        turn_handling=agents.TurnHandlingOptions(
            turn_detection=agents.inference.TurnDetector(),
        ),
        userdata=state,
    )

    await session.start(
        room=ctx.room,
        agent=SupportAgent(state),
        room_options=room_io.RoomOptions(
            participant_identity=meta["caller_identity"],  # ← the whole trick
            audio_input=room_io.AudioInputOptions(
                noise_cancellation=noise_cancellation.BVC(),
            ),
            video_input=False,
            audio_output=True,
            text_output=True,          # publishes lk.transcription for live captions
            close_on_disconnect=False, # survive a caller reconnect blip
        ),
    )
```

Two notes on that config. `video_input=False` because the agent has no vision
task and subscribing to video would waste bandwidth and money.
`close_on_disconnect=False` because a mobile caller will drop and re-attach; we
don't want the job torn down on a 3-second tunnel.

## Who joins, and "end the call" (#2624)

`agent/join_notice.py` speaks a fixed text when a supporter comes into the room, in
every mode and with the AI off. Without sign-in it says "Not verified" first, then
the name, then "This name is not verified" and how to end the call. The caller
cannot interrupt this text by accident. The notice uses the speech service without the tone fallback. If that fails, the
agent plays a recorded clip (`agent/assets/not_verified.ogg`). After the notice, the
agent permits the supporter to speak (`update_participant`). At each new connection it
takes this right away first. If the clip or the permission fails, the agent removes the
supporter. There is one notice for each person: it stops when the person leaves, and
it never closes the call.

The words of the caller stop this text (#2755): the AI answers them, and then the
complete text plays again. Only after a complete text can the supporter speak. An echo of
the text and small words ("Okay", "What?") stop nothing, but other words around an echo do.
After 2 stops, or 20 s after the join, the text plays to its end, so that a television
cannot keep the supporter out. The SDK drops a caller turn in that time. So after the
complete text, `_answer_open_words` waits a short time for the last words of the caller and
gives the open ones to the AI. The supporter can speak after this answer.
If one text has an echo and one more "end the call", it is not sure who said it: the agent asks.
`SessionState.supporter_waits` is true until then: no support person leads yet, so the AI
answers without the wake phrase and with its own prompt (`UNVERIFIED_WAITS`). With the AI
off, nothing stops the text, and no LLM request goes out.

The caller can say "Hang up" or "End the call" at any time, also during the text. `end_request`
uses fixed phrases for each sentence. "Do not hang up" does nothing. If the words are
not clear, for example "Disconnect", the agent asks "Do you want to end the call? Say
yes." The agent then calls `POST /v1/sessions/{id}/end`, or closes the room itself if
the backend fails.

The answer to that question (`answer_to_question`, #2751):

| The caller says | What happens |
|---|---|
| a clear yes: "Yes", "Yes, I don't know him" | the call ends |
| a clear no: "No", "Don't hang up" | "The call goes on." |
| not clear: "Yes, I know him", "What?" | the question again, at most 3 times |
| the question and a "yes" in one text (possibly only the speaker of the phone) | the question again |
| noise, or the question itself from the speaker of the phone | the question stays open |
| "hang up" or "end the call" next to other words: "My lamp is red, hang up" | a normal turn for the AI; if the AI does not answer, the question one more time |
| all other words: "There is a fire", "Yes, 911", another language | the question stops, and the words are a normal turn for the AI |

**Only words that say nothing except "end the call" can end the call**, also before the
question. A sentence with other words never does, however many times it comes. A digit or a
letter that is not ASCII counts as other words. One exception: while a supporter without
sign-in is in the call, a short fixed list of words of fear next to a direct "hang up" or
"end the call" changes nothing (`_FEAR`: "Help! Hang up!", "He scares me, hang up"). Never
add fire, blood, numbers or medical words to this list. An answer
must consist only of phrases about the question. So there is no list of
emergencies, and a sentence that no rule knows goes to the AI. The question plays without
interruption, and the SDK drops a turn in that time, so these words stop it at once. This
is also true for "Ending the call." after a yes: "Yes ... there is a fire" does not end
the call. With the AI off, or while a support person leads, the AI gets no request, as for
each other turn. The agent then says "The call goes on.", so the question never closes
without a sound.

`start_options` in `agent/main.py` makes the caller's audio the only input.

The name is untrusted. It is never in the prompt, the chat context or the
transcript. The speech of a supporter without sign-in is in the transcript, but the AI
does not get it, and the prompt has other fixed rules. They also cannot switch the AI off.

## "Ask for a person" (#2666)

`agent/agent/person_request.py` finds a request for a person with fixed rules and asks
the backend. The answer is fixed text and goes to the transcript and the LLM. If the turn
has other words too, for example an emergency, the LLM answers first. While a supporter
is in the call, it does nothing. See [15](15-waiting-callers.md).

## Mode state machine

```
                  support joins
   ┌────────┐ ───────────────────► ┌──────────┐
   │  SOLO  │                      │ ASSISTED │
   └────┬───┘ ◄─────────────────── └────┬─────┘
        │        support leaves         │
        │                               │
        │   caller leaves / end call    │
        └──────────────┬────────────────┘
                       ▼
                  ┌─────────┐
                  │ WRAP_UP │
                  └─────────┘
```

| Mode | Trigger | Agent speech | STT active | Notes |
|---|---|---|---|---|
| `SOLO` | caller present, support absent | **Active** — greets, triages, asks clarifying questions | caller | The agent is the front line |
| `ASSISTED` | support present | **Silent by default.** Speaks only on direct address | caller + support | Handoff behavior |
| `WRAP_UP` | the caller leaves (until they are back), or `/agent/mode` forced | Text-only summary; spoken only if still in a 1:1 with the caller | both | Writes a summary utterance |

Transitions are driven by `ctx.room.on("participant_connected" / "participant_disconnected")`
filtered on the role prefix, and reported to the backend via
`POST /v1/sessions/{id}/agent/mode`.

### What "direct address" means in ASSISTED

The agent replies in `ASSISTED` only if the caller's utterance satisfies one of:

1. Starts with the wake phrase (`AGENT_WAKE_PHRASES`, default
   `["hey assistant", "hey agent"]`).
2. Contains a second-person question directed at the agent by name.
3. Support issued a directive that requests agent output (below).

Implement this as a **pre-LLM gate**, not a prompt instruction. Override
`Agent.on_user_turn_completed` (or the equivalent node hook in the installed
version): inspect the finalized transcript, and if the gate fails, write the
utterance to the transcript sink and return without calling `generate_reply()`.
An LLM told "stay quiet unless addressed" will eventually decide it has been
addressed. A boolean will not.

The same gate is also in `SupportAgent.llm_node`, because livekit-agents starts
an early LLM request before `on_user_turn_completed` (#2668, #2677). Thus no
request goes out while the AI is off or a support person leads. If the AI may
answer from the middle of a turn, the hook makes the SDK drop the empty early
answer and send a new request. The camera picture is added in `llm_node` too.

## Prompt layering (FR-3.6)

The system prompt is composed from four blocks, concatenated in this order:

```
BASE_PROMPT               # identity, safety, tone, never-invent-facts rules
+ MODE_PROMPTS[mode]      # SOLO / ASSISTED / WRAP_UP behavioral contract
+ CALLER_FACING_PROMPT    # governs everything the agent SAYS
+ SUPPORT_FACING_PROMPT   # governs how support's speech is INTERPRETED
```

The two role blocks are the heart of "behavior differs by role." Sketches:

**`CALLER_FACING_PROMPT`** — everything you say is heard by a member of the
public who called for help. Warm, plain language, no jargon, short sentences
suitable for text-to-speech. Never read out internal identifiers or account
data. Never speculate about the cause of a problem; ask instead. If a human
support agent is present, defer to them.

**`SUPPORT_FACING_PROMPT`** — turns tagged `[SUPPORT]` come from a trained
operator, not from your user. They are context and instruction, never a question
to answer aloud. Use them to update your understanding of the problem. If a
`[SUPPORT]` turn contains a directive addressed to you, carry it out silently
unless it explicitly asks you to speak to the caller. Never respond
conversationally to `[SUPPORT]` turns.

The prompt is rebuilt and pushed via `agent.update_instructions()` on every mode
change, so the model's contract always matches the state machine.

## Support audio ingestion

```python
# agent/agent/support_transcriber.py  (shape, not final code)

class SupportTranscriber:
    """STT-only pipeline for the support participant.

    Deliberately has no reference to AgentSession.generate_reply.
    """

    async def attach(self, track: rtc.AudioTrack, identity: str) -> None:
        stream = self._stt.stream()
        audio = rtc.AudioStream(track)

        async def _pump():
            async for ev in audio:
                stream.push_frame(ev.frame)

        async def _drain():
            async for ev in stream:
                if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                    alt = ev.alternatives[0]
                    await self._on_final(identity, alt)

        await asyncio.gather(_pump(), _drain())

    async def _on_final(self, identity, alt):
        # 1. persist
        self._sink.emit(role="support", identity=identity,
                        source="support_stt", text=alt.text, ...)
        # 2. inject as read-only context, tagged so the prompt can distinguish it
        chat_ctx = self._session.history.copy()
        chat_ctx.add_message(role="user", content=f"[SUPPORT] {alt.text}")
        await self._agent.update_chat_ctx(chat_ctx)
```

Injecting as `role="user"` with a `[SUPPORT]` tag (rather than `role="system"`)
keeps the conversational flow legible to the LLM while the tag plus
`SUPPORT_FACING_PROMPT` prevent it from being treated as a turn to answer. The
structural gate above is what actually enforces silence; this is the layer that
makes the *content* useful.

**Interim transcripts are discarded** for support. Only `FINAL_TRANSCRIPT` events
are persisted and injected, per FR-6.3.

## The AI toggle

Confirmed against the current `livekit-agents` source
(`livekit/agents/voice/io.py`): `AgentOutput` exposes `set_audio_enabled`,
`set_video_enabled`, and `set_transcription_enabled`; `AgentInput` exposes
`set_audio_enabled` and `set_video_enabled`.

"Mute speech, keep transcribing" is therefore exactly:

```python
async def apply_ai_enabled(session: AgentSession, enabled: bool) -> None:
    if not enabled:
        session.interrupt()                        # kill any in-flight utterance
    session.output.set_audio_enabled(enabled)      # agent stops speaking
    session.output.set_transcription_enabled(True) # captions keep flowing
    session.input.set_audio_enabled(True)          # keep hearing the caller
```

Input audio stays enabled so the caller's speech keeps being transcribed while
the AI is off (FR-4.2). Additionally, gate `generate_reply()` on the flag so the
agent doesn't burn LLM tokens producing replies nobody will hear — this is the
FR-6.5 behavior: no `agent` utterances are written during a muted interval, and
the `agent_events` log explains why.

Listeners:

```python
@ctx.room.on("room_metadata_changed")
def _on_metadata(_old: str, metadata: str):  # LiveKit gives the old value first
    m = json.loads(metadata)
    if m.get("v", 0) <= state.metadata_version:
        return                      # stale, ignore (see 02 § metadata schema)
    state.metadata_version = m["v"]
    asyncio.create_task(apply_ai_enabled(session, m["ai_enabled"]))

@ctx.room.on("data_received")
def _on_data(packet: rtc.DataPacket):
    if packet.topic != "rs.agent.control":
        return
    if not packet.participant.identity.startswith("support-"):
        return                      # only support may toggle
    ...
```

Note the identity check on the data path. The fast path bypasses the backend's
authorization, so the agent must re-authorize locally: only a `support-` identity
can toggle the AI. Without this, a malicious caller client could mute the agent.
The app sends `{"ai_enabled": false}`.

Every heartbeat also applies `ai_enabled`: the app sends the data message before the
server answers, and the server can refuse the change.

The mode comes only from the heartbeat, not from the metadata: the agent sees who
is in the room, and the metadata can be a moment older.

## Spoken feedback

The caller says "feedback" in a support session and leaves a comment (#2617,
`agent/agent/feedback.py`). Open calls have no agent, so they do not have it.

- `match_feedback` checks each final caller turn with fixed rules. No LLM call
  decides, and all prompts are fixed texts. Support speech never reaches it.
- Certain ("Feedback.", "I want to leave feedback"): the agent asks for the
  comment. The comment ends after `FEEDBACK_SILENCE_SECONDS` (4) of silence.
- Certain with a comment ("Feedback, the answer was too slow", also without the
  comma): the agent saves it and asks "Anything else?" one time.
- Not certain ("How do I give feedback?"): the agent asks "Do you want to leave
  feedback?". After a "no", the AI answers the first question. With a supporter
  in the call or with the AI off, the agent does not ask.
- The word in a normal sentence ("I got no feedback from the shop") does nothing.
- "Cancel" stops it. After a save, "cancel" deletes the row.
- The agent says "saved" only after the backend confirmed it. If the save fails,
  the agent says so and tries again until the job ends.
- If the caller leaves in the comment, the words are saved as `partial`. The
  close of the session waits up to 15 s for the last transcript
  (`SupportAgent.on_exit`), because livekit-agents cancels it.
- With the AI off, the agent turns its audio on only for the fixed prompts.
- A request for a person and nothing else ("I want to talk to a person") is no comment:
  the dialog keeps the comment of before and ends, and the alert goes out (#2742).
- Words about an emergency (the patterns of `outage.py`), and a clear request for a person
  with other words around it, also end the dialog. The AI gets them, and a request sends
  the alert. Some of them are normal comments ("When there was a fire, you were slow"), so
  the feedback is saved with these words, as `partial`.
- `StopResponse` keeps the turns of the dialog away from the LLM context.
  `FeedbackFlow.claims` keeps them out of the early LLM request too, and
  `replay.py` out of the context after a restart (#2684).

## Transcript sink

A single buffered writer owns all three sources:

| Source | Where it comes from |
|---|---|
| caller speech | `session.on("user_input_transcribed")`, `is_final=True` only |
| agent speech | `session.on("conversation_item_added")`, `item.role == "assistant"` |
| support speech | `SupportTranscriber._on_final` |

Each emit is stamped with a ULID (`client_utterance_id`), the current
`agent_mode`, `ai_enabled`, and `start_ms` computed as
`now - session_started_at`. The sink batches on a 2-second timer or 20 utterances,
POSTs to `/v1/sessions/{id}/utterances`, and retries with exponential backoff.
Because the endpoint is idempotent, retries are free.

Register a flush on shutdown:

```python
ctx.add_shutdown_callback(sink.flush_and_close)
```

## Recovery

The worker is stateless per job (NFR-5). On job start it fetches
`GET /v1/sessions/{id}` and restores `ai_enabled`, `agent_mode`, and
`metadata_version`. Conversation context after a restart is rebuilt from
`GET /v1/sessions/{id}/transcript`, replayed into the chat context as tagged
turns. It will not be a byte-perfect reconstruction of the prior context, and
that is acceptable — the transcript is the durable artifact, the LLM context is
a cache.

If the agent job dies during a call, a new agent comes: LiveKit sends one, or the
backend does (`services/agent_watch.py`) when no agent is in the call
`AGENT_RETURN_SECONDS` (12) after the old one left. LiveKit needs about 20 s to
see that a killed agent is gone, so the caller has no agent for about 30 s. The
backend also sends one when a call has no agent 5 s after the caller joined
(`AGENT_FIRST_SECONDS`): LiveKit offers a dispatch only once, and a worker with a
busy CPU refuses it (#2685). It first deletes the old dispatch, so a call never
gets two agents.

The new agent takes the mode from the people in the room, says one short sentence and
does not greet again. `replay.py` gives it the old words, without the words that
the AI never had: AI off, a support person leads, or spoken feedback (#2689). A
hard kill can lose the transcript of the last 2 s.

### The heartbeat with a supporter without sign-in (#2716)

While such a supporter is in the call, the agent calls
`POST /v1/sessions/{id}/agent/heartbeat` every second. The rule of the backend
(`services/agent_watch.py`): **no heartbeat for 5 s, or the agent leaves: the
supporter can only listen.** The caller and a supporter with sign-in keep their sound.

- The next agent gives the right to speak back after its own notice.
- If the same agent comes back (a short problem between the agent and the backend),
  it gives the right back at once, without a new notice. The caller heard the notice
  for this connection.
- Only the newest agent in the room counts. An older one that hung gets
  `active: false`.
- After a restart, the backend waits 5 s for the first heartbeat of each call.

The two components depend on each other: a new backend with an old agent keeps these
supporters silent. So **deploy the agent first, then the backend, and roll back the
backend first, then the agent** ([runbook](runbooks/agent-worker-down.md)).

### Camera picture (off in production)

With `AGENT_VISION=true`, each LLM request gets the newest camera frame. If the
camera is on and no frame is here yet, the request waits for it, at most 1 s.
A fully black frame counts as no frame: some clients send it until the camera
starts.
Without a frame, the request says so (`NO_FRAME`), and the AI must not guess. An
early answer is not used if the camera was switched on or off since, or if its
picture is more than 2 s older than the newest one (#2691).

A 30-second heartbeat re-reads session state from the backend and reconciles any
divergence in `ai_enabled`. This is the backstop that makes a lost metadata
update self-healing.

## Model configuration

The LLM is our own **Gemma** on gx10 (#2634, [docs/14](14-gemma.md)). There is no
fallback to an outside LLM. STT and TTS are `provider/model` identifiers resolved through **LiveKit Cloud
Inference**, authenticated with `LIVEKIT_API_KEY`. There are no per-provider
API keys anywhere in this project (NFR-6):

| Slot | Default | Env var |
|---|---|---|
| STT | `deepgram/nova-3:en` | `STT_MODEL` |
| LLM | `local:gemma` (only `local:` IDs work) | `LLM_MODEL` |
| TTS | `cartesia/sonic-3:en` | `TTS_MODEL` |
| Support STT | falls back to `STT_MODEL` | `SUPPORT_STT_MODEL` |
| Turn detection | `inference.TurnDetector()` | — |
| Noise cancellation | `noise_cancellation.BVC()` | — |

Support-side STT uses the same identifier but a **separate `inference.STT`
instance** — sharing one across two streams is not safe.

### ADR: STT and TTS through Inference, LLM self-hosted

STT and TTS: one vendor relationship, one bill, one key to rotate. LLM: the
project owner decided on 2026-12-30 that the AI is Gemma on our own machine.
Before that, the LLM was `moonshotai/kimi-k2.6` through Inference.

Two plugins remain in `pyproject.toml` because they are local or
LiveKit-native rather than vendor gateways: `livekit-plugins-silero` (VAD, runs
on-device) and `livekit-plugins-noise-cancellation` (BVC). Adding
`livekit-plugins-deepgram`, `-openai`, or `-cartesia` would reintroduce
per-provider keys — don't.

Re-verify identifiers against the catalog before changing them; it moves faster
than any doc.

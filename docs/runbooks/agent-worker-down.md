# Runbook: Agent Worker Down

## Symptoms

- `readyz` reports `livekit` healthy but calls proceed without the AI agent.
- `remote_support_ai_toggles_total` flatlines; no new `agent_events` rows.
- LiveKit Cloud dashboard shows zero agents connected for the project.

## Immediate checks

1. Is the agent process running?
   ```bash
   docker compose ps agent
   # or
   ps aux | grep "python -m agent.main"
   ```
2. Are there crash loops in logs?
   ```bash
   docker compose logs --tail 200 agent
   ```
3. Can the agent reach the backend?
   ```bash
   curl -H "X-Service-Key: $SERVICE_API_KEY" \
        "$BACKEND_URL/v1/sessions/<session-id>"
   ```

## Recovery

1. **Restart the worker.** The worker is stateless; the backend is the source of
   truth. Existing calls between humans are unaffected.
   ```bash
   docker compose restart agent
   ```
2. **Verify it reconnects.** Within 30 s a new agent job should dispatch for any
   active room that does not already have one.
3. **Check mode reconciliation.** The heartbeat will sync `ai_enabled` and
   `agent_mode` from Postgres within 30 s.

A supporter without sign-in can only listen while no agent works: the agent sends a
heartbeat every second, and after 5 s without it the backend takes the right to speak
away. The next agent gives it back after its notice. The backend log then says "no
agent works: the supporter is silent".

## Deploy and rollback order

| Action | First | Then |
|---|---|---|
| Deploy | agent | backend |
| Rollback | backend | agent |
| Deploy of #2666 (alert for a waiting caller) | key, then backend | agent |
| Rollback of #2666 | agent | backend |
| Deploy of #2907 and #2909 (questions, responsibility, appointments) | backend | agent of #2906 |
| Rollback of #2907 and #2909 | agent, if it has #2906 | backend |

For #2666, see [15](../15-waiting-callers.md#release). That order is safe only because
the agent before it already sends the heartbeat of #2716. The rules for Gemma below stay.

**Never roll back only the agent.** An agent from before #2716 sends no heartbeat, so
the backend keeps each supporter without sign-in silent. A rollback of only the backend
works, but the heartbeat rule is then off.

### While Gemma is on (#2634)

Look first, on the VM: `sudo grep ^LLM_MODEL= agent.env`. If it shows `local:gemma`:

- **To undo one agent release and keep Gemma:** use the image from before that release. It
  must have Gemma (first one: `b7e7006`). The settings stay. On the VM, no active call:

  ```bash
  R=us-central1-docker.pkg.dev/hermes-458420/remote-support
  sudo docker run --rm --entrypoint ls $R/agent:rollback agent/gemma.py   # must be there
  sudo docker tag $R/agent:rollback $R/agent:latest
  sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate agent
  ```

  Then run `scripts/gemma/golive.sh answer` on gx10. `agent:b7e7006` is a fixed tag.
  `agent:before-2755` is the fixed image from before the release `6f393a6` (2026-12-30). It has
  Gemma and the heartbeat, and works with the backend `9bdc59f`.
- **To undo the agent release of #2909 (2027-01-01):** the same commands as for #2742 below,
  with two changes: the list is only `agent:f846cb1`, and `before-2909` takes the place of
  `before-2742` (two times). The offer of an appointment is off in this release, so first
  look if only `APPOINTMENT_OFFER` must go away ([appointments](appointments.md)).
- **To undo the agent release of #2906 (2027-01-01):** the same commands as for #2742
  below, with two changes: the list is only `agent:82494f1`, and `before-2906` takes the
  place of `before-2742` (two times). The newer backend can stay: the older agent does not
  use its new endpoints.
- **To undo the backend release of #2907 and #2909 (2027-01-01):** the fixed image is
  `backend:before-2907` (`50dc346`). **If the agent has #2906, take its older image first**:
  with the old backend, a consent of a caller is not stored. There is **no downgrade of the
  database**: the older image starts with the newer database, and the new index and the table
  `appointment_requests` stay with their data. A stored request waits there until the newer
  backend runs again, and no email goes out. Keep the files of the migrations `0012` and
  `0013` in the code. The older backend does not delete appointments or consent records at
  a purge: after a purge in this time, repeat the purge with the newer backend. On the VM,
  in the folder of `docker-compose.prod.yml`:

  ```bash
  ( R=us-central1-docker.pkg.dev/hermes-458420/remote-support
    C="sudo docker compose -f docker-compose.prod.yml"
    n=$(echo "select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)" |
      $C exec -T postgres psql -U rs -d remote_support -At)
    [ "$n" = 0 ] || { echo "STOPPED. Active calls: ${n:-the check failed}" >&2; exit 1; }
    sudo docker tag $R/backend:before-2907 $R/backend:latest || exit 1
    $C up -d --no-deps --force-recreate backend || exit 1
    echo "rollback before-2907 50dc346 $(date -u +%Y-%m-%dT%H:%M:%SZ)" | sudo tee deployed-backend.txt
    sleep 30; $C ps backend )
  ```
- **To undo the first-aid text of #2788 (2026-12-31):** the same commands as for #2742
  below, with two changes: the list is only `agent:50dc346`, and `before-first-aid` takes
  the place of `before-2742` (two times). The backend did not change.
- **To undo the release of #2806, #2793 and #2795 (2026-12-31):** the same commands as for
  #2742 below, with two changes: the list is `agent:7a01799 backend:7a01799`, and
  `before-2806` takes the place of `before-2742` (two times). The release has no migration.
  Each image works with the new version of the other, so for one of them, take only its name.
- **To undo the release of #2742, #2756 and #2760 (2026-12-30):** the fixed images
  `before-2742` are the agent `6f393a6` and the backend `9bdc59f`. Both keep Gemma, and the
  release has no migration. Each works with the new version of the other, so for one of
  them, take only its name from the list. The line `exec uvicorn` in the compose file on
  the VM can stay. On the VM, in the folder of `docker-compose.prod.yml`:

  ```bash
  ( R=us-central1-docker.pkg.dev/hermes-458420/remote-support
    C="sudo docker compose -f docker-compose.prod.yml"
    for p in agent:6f393a6 backend:9bdc59f; do
      c=${p%%:*}
      n=$(echo "select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)" |
        $C exec -T postgres psql -U rs -d remote_support -At)
      [ "$n" = 0 ] || { echo "STOPPED before $c. Active calls: ${n:-the check failed}" >&2; exit 1; }
      sudo docker tag $R/$c:before-2742 $R/$c:latest || exit 1
      $C up -d --no-deps --force-recreate $c || exit 1
      echo "rollback before-2742 ${p#*:} $(date -u +%Y-%m-%dT%H:%M:%SZ)" | sudo tee deployed-$c.txt
      sleep 30; $C ps $c
    done )
  ```

  Then run `scripts/gemma/golive.sh answer` on gx10. In the code: `git revert -m 1` of the
  merge, and deploy both.
- **To go back to the AI before Gemma (Kimi):** only `scripts/gemma/golive.sh rollback`, on
  gx10. An image from before Gemma finds no AI with the settings of Gemma, and callers get
  no answer. Do not use the commands for the agent below.
- `golive.sh rollback` stops when the backend is newer than the saved agent. It shows the
  commands for the backend. Do them first, then repeat it.
- It goes back to the agent from before Gemma: each later fix of the agent is lost. To undo
  only one bad agent change, revert the commit in main and deploy the agent.
- It uses Kimi again, an outside LLM: get the approval of the project owner first.
- Do not deploy the agent from a checkout from before Gemma. It has no guard, and the
  effect is the same as with an image from before Gemma. Merge main first.

### Without Gemma

Each deploy keeps the image before it as `:rollback`. On the VM, in the folder of
`docker-compose.prod.yml`, with no active call:

```bash
R=us-central1-docker.pkg.dev/hermes-458420/remote-support
for c in backend agent; do   # this order. While Gemma is on: only "backend"
  sudo docker tag $R/$c:rollback $R/$c:latest
  sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate $c
  sleep 30; sudo docker compose -f docker-compose.prod.yml ps $c
done
```

The rollback image is the one before the last deploy of that component. A second deploy
replaces it, so look at `docker image ls` first.

### Rollback after a database migration

The backend runs `alembic upgrade head` at its start. An image with the check in
`backend/alembic/env.py` (`database_is_newer`) also starts when the database is newer
than the image. Its log then says "the database is newer than this image". **So a
migration must only add things that older code does not need.** Do a migration that
removes or renames something in two releases.

**Never delete the file of a released migration**, also not in a revert. If the database
has a revision that the image does not know, no migration runs, also no later one. The
backend then compares its models with the database. If something is missing or different,
it stops with "it does not fit the models" and the names. Put the file back and deploy
again. The compare does not see a migration that changes only data, a check constraint,
a default or the values of an enum.

An image from before this check stops at each start with "Can't locate revision". Then
undo the migration first, with the newer image, which knows it. `$OLD` is the last
revision of the older image. The tables that the migration added are lost.

```bash
C="sudo docker compose -f docker-compose.prod.yml"
$C stop backend
$C run --rm --no-deps -T backend alembic downgrade $OLD
sudo docker tag $R/backend:rollback $R/backend:latest
$C up -d --no-deps --force-recreate backend
```

## Post-incident

- Capture the traceback and open an issue.
- If the root cause is an invalid model identifier (`deepgram/nova-3:en`, `cartesia/sonic-3:en`), verify the LiveKit Cloud
  Inference catalog has not retired the ID.

## The caller hears "The AI assistant is not available right now"

The worker is good, but Gemma on gx10 does not answer (#2634). On gx10, run
`scripts/gemma/testmode.sh status`. See [docs/14](../14-gemma.md).

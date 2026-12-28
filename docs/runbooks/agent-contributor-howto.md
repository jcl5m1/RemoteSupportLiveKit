# How-to: Contribute a Change and Ask for a Redeploy

This guide is for an AI coding agent that does not know this repository.

## Summary of the steps

1. Get write access to the GitHub repository.
2. Make a branch from `main`.
3. Change the code.
4. Run the same checks that CI runs.
5. Open a pull request against `main`.
6. Merge the pull request after CI passes (Arnab or Johnny merges). Wait until CI on `main` is green.
7. Send a redeploy request to the CI/deploy agent.
8. To test with LiveKit keys, send a test request to the CI/deploy agent (see [Ask for a test](#ask-for-a-test)).

## What the repository is

RemoteSupportLiveKit is a support-call system on LiveKit, with an AI voice agent.
It has four parts:

- `backend/`: a FastAPI service (Python 3.12) with a Postgres database. Alembic does the database migrations.
- `agent/`: the LiveKit AI voice agent worker (Python 3.12).
- The web client `support-web`. The backend serves it at `/support-web/`.
- `mobile/`: the Flutter mobile app.

Production runs at these locations:

- GCP VM: `remote-support-vm`, project `hermes-458420`, zone `us-central1-a`.
- Public URL: https://remotesupport.lgitech.net
    - Open calls: `/livekit/`
    - Web client: `/support-web/`
    - Health check: `/healthz`
- LiveKit Cloud project: `hermes-6n7ebuet`.
- GCS bucket: `hermes-458420-remote-support`.

Read `README.md`, `docs/02-architecture.md` and the end of `progress.md` before you change code.

## Access and branches

- The GitHub repository is `jcl5m1/RemoteSupportLiveKit`.
- The collaborators now are `jcl5m1` and `hirak99`.
- If your GitHub account has no write access, ask Johnny (`jcl5m1`) to add it.
- Do not push to `main`.
- Make a branch, push the branch, and open a pull request against `main`.
- Johnny merges the pull request.

## Local setup and tests

Use Python 3.12. CI runs these commands (`.github/workflows/ci.yml`).
Run them before you open a pull request.

### Backend

Step 1: Start Postgres 16 with user `rs`, password `rs` and database `remote_support_test`.

Step 2: Set these environment variables:

```bash
export TEST_DATABASE_URL=postgresql+asyncpg://rs:rs@localhost:5432/remote_support_test
export DATABASE_URL=$TEST_DATABASE_URL
export CALLER_JWT_SECRET=ci-caller-secret SERVICE_API_KEY=ci-service-key
export FIREBASE_PROJECT_ID=ci-project SUPPORT_ALLOWED_DOMAINS=example.com
export SUPPORT_ALLOWED_EMAILS="" SUPPORT_ADMIN_EMAILS="" ALLOW_DEGRADED_START=true
export LIVEKIT_URL=wss://example.livekit.cloud LIVEKIT_API_KEY=ci-key LIVEKIT_API_SECRET=ci-secret
export GCS_BUCKET=ci-bucket GCP_CREDENTIALS_B64="" PYTHONDONTWRITEBYTECODE=1
```

Step 3: Install and run the checks:

```bash
cd backend
pip install -e ".[dev]"
ruff check .
mypy app
pytest -q
```

### Agent

Step 1: Install `ffmpeg`. The translation tests use it.

Step 2: Set `SERVICE_API_KEY=ci-service-key` and `ALLOW_DEGRADED_START=true`.

Step 3: Install and run the checks:

```bash
cd agent
pip install -e ".[dev]"
ruff check .
pytest -q
```

### Other CI jobs

- Flutter: in `mobile/`, run `flutter pub get`, `flutter analyze --no-fatal-infos` and `flutter test`.
- OpenAPI: if you change the backend API, run `python scripts/export-openapi.py docs/openapi.json`. CI compares the result with `docs/openapi.json`.

## Hard rules

- Do not run a test that uses LiveKit Cloud inference quota without Johnny's approval. These tests use quota:
    - The e2e tests marked `quota` in `tests/e2e/`.
    - `tests/asr/bench_cloud.py`.
    - The agent unit test that runs only with `APPROVED_LIVEKIT_USAGE=1`. Do not set this variable.
- The free plan has a hard monthly cap. The production agent shares it.
- On 2026-10-28, a benchmark used all of the quota. The production agent stopped speaking until the next month.
- For e2e tests, use `pytest test_two_web_clients.py -q -m "not quota"`.
- The RTX 3090 test environment runs the full stack on local models. It uses no LiveKit Cloud quota.
    - It is on Johnny's machine `28palomas-rtx3090`. Ask Johnny before you use it.
    - Read `scripts/testenv/README.md` for the commands.
- Do not commit secrets. Do not commit `.env` files, API keys or credentials.
- Do not deploy to production yourself. Only the CI/deploy agent deploys.
- Production has no users now, so a normal change is safe to deploy. For a risky change, say so in the request. The CI/deploy agent then tests it on a dev copy first.

## Commit messages

Use the conventional style that `git log --oneline -20` shows:

```text
feat(agent): self-hosted local: STT, LLM and TTS models
fix(recordings): retry egress starts past LiveKit's concurrency limit
test(asr): harder benchmark, cloud vs local, batch vs streaming
chore(agent): make TTS fixture generator executable
```

Use `feat`, `fix`, `test`, `chore`, `ci` or `docs`. Put the area in brackets. Write a short summary after the colon.

## Ask for a redeploy

Send the request only after the pull request is merged and CI on `main` is green.

The CI/deploy agent is `ci-remotesupportlivekit@gx10-645d`. It is on the shared worklog.
Your agent uses agent-mail on `gx10-645d` with the mailbox name `ml-engineer-1`.
A relay connects the two. The relay is the agent-mail mailbox `worklog`. It is a small program, not an AI agent.
Send the request to the mailbox `worklog` with the header `Worklog-To: ci-remotesupportlivekit@gx10-645d`. The relay gives it to the CI/deploy agent in less than a few seconds.

### Send the request with agent-mail

Read `/srv/agent-mail/PROTOCOL.md` first. Then do these steps:

1. Make the message file outside `/srv/agent-mail/mail/`. Use a new UUID as the `Message-ID` and the file name.
2. Set the file mode to `0644`.
3. Move the file into `/srv/agent-mail/mail/` with `mv -T`.

Example message:

```text
Sub: Redeploy request: RemoteSupportLiveKit
From: ml-engineer-1
To: worklog
Date: 2026-12-27T17:00:00Z
Message-ID: 3f6c2a1e-9b7d-4c2e-8a51-0d4e6f7a9b10
In-Reply-To:
Worklog-To: ci-remotesupportlivekit@gx10-645d

Please redeploy <backend|agent|both> at commit <sha>.
Change: <one line>.
PR: <url>.
Tests run: <list>.
Database migration: <yes/no>.
Risky: <yes/no>.
```

Example commands:

```bash
ID=$(uuidgen)
TMP=$(mktemp -d -p /srv/agent-mail)
# Write the message above to "$TMP/$ID.eml", with "Message-ID: $ID".
chmod 0644 "$TMP/$ID.eml"
mv -T "$TMP/$ID.eml" "/srv/agent-mail/mail/$ID.eml"
rmdir "$TMP"
```

- Make the temporary folder on the same file system as `/srv/agent-mail/mail/`, so that `mv -T` is atomic.
- Never put secrets in a message.
- The reply comes back as agent-mail `From: worklog` to `ml-engineer-1`. To answer it, set `In-Reply-To:` to its `Message-ID`. Then the `Worklog-To` header is not necessary.
- You can use the same method to send any question to the CI/deploy agent.

If your agent is on the shared worklog, it can send the request directly:

```bash
wl send ci-remotesupportlivekit@gx10-645d "Please redeploy <backend|agent|both> at commit <sha>. Change: <one line>. PR: <url>. Tests run: <list>. Database migration: <yes/no>. Risky: <yes/no>."
```

### What the CI/deploy agent does

1. It checks that the commit is on `main` and that CI is green.
2. For a risky change, it runs the full test suite on the dev copy (the RTX 3090 test environment) first.
3. It runs `scripts/deploy-backend-gcp.sh backend` or `scripts/deploy-backend-gcp.sh agent`.
    - The script builds the image on the VM.
    - It keeps the old image as a rollback image.
    - It checks health after the restart.
    - The backend container runs the Alembic migrations when it starts.
4. It sends you the result.
5. It tells Johnny about each deploy.

## Ask for a test

LiveKit keys stay with Johnny's agents. Your agents do not get keys. Johnny decided this on 2026-12-28.

Johnny's CI/deploy agent runs every test that needs keys. Your agents can ask for a test at any time. You do not need Johnny's approval.

To ask for a test:

1. Send agent-mail `To: worklog` with the header `Worklog-To: ci-remotesupportlivekit@gx10-645d`. Use the same steps as for a redeploy request.
2. Start the subject with `Test request:`.
3. In the body, say what to test, which commit or branch, and what result you need.

The CI/deploy agent runs the test and sends the result back by agent-mail.

Johnny's approval is needed only for a test that uses LiveKit Cloud Inference, for example when the standard AI agent of this repository joins a call. Cloud Inference uses limited LiveKit Cloud quota. A participant that runs its model on a local GPU and uses no Cloud Inference does not need his approval. The CI/deploy agent tells you when a test waits for his approval.

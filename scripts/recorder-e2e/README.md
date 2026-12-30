# End-to-end test of our own recorder (#2635)

It runs on one machine, with a local LiveKit server and synthetic people. It
uses no cloud, no quota and no GPU. It takes about 110 s.

It checks: a turned phone, a person without consent, a deleted session, a killed
recorder, a person who comes back, several video layers, an empty room, and the
fallback when the recorder is down.

```bash
docker run -d --rm --name rec-pg -e POSTGRES_USER=rs -e POSTGRES_PASSWORD=rs \
  -e POSTGRES_DB=recorder_e2e -p 127.0.0.1:55435:5432 postgres:16-alpine
recorder/build.sh
export E2E_WORK=/tmp/recorder-e2e E2E_PG=rec-pg \
  E2E_DB=postgresql+asyncpg://rs:rs@localhost:55435/recorder_e2e \
  E2E_LIVEKIT=<livekit-server> E2E_RECORDER=$PWD/recorder/bin/recorder \
  E2E_MUX_PYTHON=<python with recorder/requirements.txt> \
  E2E_BACKEND_PYTHON=<python of the backend>
mkdir -p $E2E_WORK
<python with livekit, av and numpy> scripts/recorder-e2e/e2e.py
```

The fallback check expects a LiveKit server without an egress service.

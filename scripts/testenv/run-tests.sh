#!/usr/bin/env bash
# Run the project's test suites against the local stack (local models, self-
# hosted LiveKit -- no LiveKit Cloud quota), then stop the GPU services.
#
#   scripts/testenv/run-tests.sh [--pull] [--keep-up] [suite ...]
#     suites: backend agent e2e flutter   (default: all)
#     --pull     reset the checkout to origin/main first (the nightly timer)
#     --keep-up  leave the stack running afterwards
#
# Results: ~/rs-testenv/results/<timestamp>/ (JUnit XML, logs, summary.md);
# ~/rs-testenv/results/latest points at the newest run. If AGENT_TRIGGER_URL
# and AGENT_TRIGGER_TOKEN are set in ~/rs-testenv/secrets.env, a failing run
# is reported to the Discord agent harness.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$HERE/env.sh"
set -a; source "$SECRETS"; set +a

pull=0 keep_up=0 suites=() args=("$@")
for a in "$@"; do
  case $a in
    --pull) pull=1 ;;
    --keep-up) keep_up=1 ;;
    backend|agent|e2e|flutter) suites+=("$a") ;;
    *) echo "unknown argument $a" >&2; exit 2 ;;
  esac
done
[ ${#suites[@]} -gt 0 ] || suites=(backend agent e2e flutter)

exec 9>"$TESTENV/run/run-tests.lock"
flock -n 9 || { echo "another test run is in progress" >&2; exit 3; }

if [ $pull = 1 ]; then
  git -C "$REPO" fetch -q origin && git -C "$REPO" reset -q --hard origin/main || exit 4
  # Re-exec the freshly pulled runner, and bring the environment up to date.
  if [ -z "${RS_TESTENV_PULLED:-}" ]; then
    RS_TESTENV_PULLED=1 "$REPO/scripts/testenv/setup.sh" >"$LOGS/setup.log" 2>&1 ||
      echo "setup.sh failed (see $LOGS/setup.log)"
    exec 9>&-
    no_pull=()
    for a in "${args[@]}"; do [ "$a" = --pull ] || no_pull+=("$a"); done
    RS_TESTENV_PULLED=1 exec "$REPO/scripts/testenv/run-tests.sh" "${no_pull[@]}"
  fi
fi

OUT=$RESULTS/$(date +%Y%m%d-%H%M%S)
mkdir -p "$OUT"
ln -sfn "$OUT" "$RESULTS/latest"
commit=$(git -C "$REPO" rev-parse --short HEAD)
dirty=$(git -C "$REPO" status --porcelain | grep -c . || true)
declare -A status

run() {  # suite, command... (runs in a subshell; output to $OUT/<suite>.log)
  local suite=$1; shift
  echo "=== $suite"
  local t0=$SECONDS
  ( "$@" ) >"$OUT/$suite.log" 2>&1
  local rc=$?
  status[$suite]="$([ $rc = 0 ] && echo pass || echo FAIL) ($((SECONDS - t0)) s)"
  printf '%s\t%s\n' "$suite" "${status[$suite]}" >>"$OUT/status.tsv"
  echo "    ${status[$suite]}"
  tail -3 "$OUT/$suite.log" | sed 's/^/    /'
}

backend() {
  cd "$REPO/backend"
  # Unit tests get the same dummy settings as CI (.github/workflows/ci.yml),
  # pointed at the local test database -- not the running stack's settings.
  export TEST_DATABASE_URL DATABASE_URL
  TEST_DATABASE_URL=$(sed -n 's/^TEST_DATABASE_URL=//p' "$TESTENV/backend.env")
  DATABASE_URL=$TEST_DATABASE_URL
  export CALLER_JWT_SECRET=ci-caller-secret SERVICE_API_KEY=ci-service-key \
    FIREBASE_PROJECT_ID=ci-project SUPPORT_ALLOWED_DOMAINS=example.com SUPPORT_ALLOWED_EMAILS= \
    SUPPORT_ADMIN_EMAILS= ALLOW_DEGRADED_START=true LIVEKIT_URL=wss://example.livekit.cloud \
    LIVEKIT_API_KEY=ci-key LIVEKIT_API_SECRET=ci-secret GCS_BUCKET=ci-bucket GCP_CREDENTIALS_B64=
  "$HERE/up.sh" postgres
  .venv/bin/pytest -q --junitxml="$OUT/backend.xml" && .venv/bin/ruff check . && .venv/bin/mypy app
}

agent() {
  cd "$REPO/agent"
  # The loopback tests' small Whisper runs on CPU (as in CI), off the shared GPU.
  TRANSLATION_TEST_WHISPER_DEVICE=cpu .venv/bin/pytest -q --junitxml="$OUT/agent.xml" && .venv/bin/ruff check .
}

e2e() {
  "$HERE/up.sh" || return 1
  cd "$REPO"
  BACKEND_URL=http://127.0.0.1:$BACKEND_PORT LIVEKIT_URL=ws://$HOST_IP:$LIVEKIT_PORT E2E_LOCAL_NETWORK=1 \
    "$ENVS/e2e/bin/pytest" tests/e2e -q --browser chromium --junitxml="$OUT/e2e.xml" \
      --output "$OUT/e2e-artifacts" --tracing retain-on-failure
  local rc=$?
  for s in livekit speech llm backend agent translation; do
    cp "$LOGS/$s.log" "$OUT/service-$s.log" 2>/dev/null || true
  done
  return $rc
}

flutter() {
  [ -x "$HERE/flutter.sh" ] || { echo "flutter.sh not set up"; return 1; }
  "$HERE/flutter.sh" test
  cp -r "$RESULTS/flutter/." "$OUT/flutter/" 2>/dev/null || true
}

for s in "${suites[@]}"; do run "$s" "$s"; done
[ $keep_up = 1 ] || "$HERE/down.sh" >/dev/null

# Summary: per-suite status plus failing test names from the JUnit files.
python3 - "$OUT" "$commit" "$dirty" "${suites[@]}" >"$OUT/summary.md" <<'PY'
import sys, glob, os, xml.etree.ElementTree as ET
out, commit, dirty, *suites = sys.argv[1:]
status = dict(l.split("\t", 1) for l in open(os.path.join(out, "status.tsv")).read().splitlines())
print(f"# Local test run {os.path.basename(out)} -- commit {commit}"
      + (f" + {dirty} uncommitted change(s)" if dirty != "0" else ""))
print()
print("| Suite | Result | Tests | Failed | Skipped |")
print("|---|---|---|---|---|")
failures = []
for s in suites:
    tests = failed = skipped = "-"
    xml = os.path.join(out, f"{s}.xml")
    if os.path.exists(xml):
        root = ET.parse(xml).getroot()
        ts = root if root.tag == "testsuite" else root.find("testsuite")
        tests = int(ts.get("tests", 0)); skipped = int(ts.get("skipped", 0))
        failed = int(ts.get("failures", 0)) + int(ts.get("errors", 0))
        for tc in ts.iter("testcase"):
            bad = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
            if bad is not None:
                msg = (bad.get("message") or "").splitlines()[0][:160] if bad.get("message") else ""
                failures.append(f"- `{s}`: {tc.get('classname')}::{tc.get('name')} -- {msg}")
    print(f"| {s} | {status.get(s, '?')} | {tests} | {failed} | {skipped} |")
if failures:
    print("\n## Failures\n")
    print("\n".join(failures[:40]))
PY
cat "$OUT/summary.md"

failed=0
for s in "${suites[@]}"; do [[ ${status[$s]} == pass* ]] || failed=1; done
if [ $failed = 1 ] && [ -n "${AGENT_TRIGGER_URL:-}" ] && [ -n "${AGENT_TRIGGER_TOKEN:-}" ]; then
  python3 - "$OUT/summary.md" "$commit" <<'PY' | curl -fsS -m 30 -X POST "$AGENT_TRIGGER_URL" \
      -H "Authorization: Bearer $AGENT_TRIGGER_TOKEN" -H "Content-Type: application/json" \
      --data-binary @- >/dev/null || echo "could not notify the agent harness"
import json, os, socket, sys
summary, commit = sys.argv[1:]
print(json.dumps({"source": "testenv", "host": socket.gethostname(), "sha": commit,
                  "results_dir": os.path.dirname(summary), "summary": open(summary).read()[:3500]}))
PY
fi
exit $failed

#!/usr/bin/env bash
# Install (or remove with --remove) the nightly test run as a systemd user timer:
# rs-testenv-nightly.timer -> run-tests.sh --pull (resets the checkout to
# origin/main, updates the environment, runs every suite, stops the stack).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
UNIT_DIR=$HOME/.config/systemd/user
WHEN=${RS_TESTENV_SCHEDULE:-*-*-* 03:30:00}

if [ "${1:-}" = "--remove" ]; then
  systemctl --user disable --now rs-testenv-nightly.timer 2>/dev/null || true
  rm -f "$UNIT_DIR"/rs-testenv-nightly.{service,timer}
  systemctl --user daemon-reload
  echo "removed"; exit 0
fi

mkdir -p "$UNIT_DIR"
cat >"$UNIT_DIR/rs-testenv-nightly.service" <<EOF
[Unit]
Description=RemoteSupportLiveKit nightly local test run (scripts/testenv)

[Service]
Type=oneshot
Environment=PATH=$PATH
ExecStart=$REPO/scripts/testenv/run-tests.sh --pull
StandardOutput=append:$LOGS/nightly.log
StandardError=append:$LOGS/nightly.log
TimeoutStartSec=3h
EOF
cat >"$UNIT_DIR/rs-testenv-nightly.timer" <<EOF
[Unit]
Description=Nightly RemoteSupportLiveKit local test run

[Timer]
OnCalendar=$WHEN
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now rs-testenv-nightly.timer
systemctl --user list-timers rs-testenv-nightly.timer --no-legend

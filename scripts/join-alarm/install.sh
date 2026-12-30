#!/usr/bin/env bash
# Install the join-code alarm check on gx10 as a systemd user timer (#2624).
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
dest=$HOME/.local/lib/rs-join-alarm units=$HOME/.config/systemd/user
mkdir -p "$dest" "$units"
install -m 755 "$HERE/check.sh" "$dest/check.sh"
cat >"$units/rs-join-alarm.service" <<EOF
[Unit]
Description=Check the join-code alarm of RemoteSupport production

[Service]
Type=oneshot
Environment=PATH=$(dirname "$(command -v wl)"):/usr/local/bin:/usr/bin:/bin
ExecStart=$dest/check.sh
EOF
cat >"$units/rs-join-alarm.timer" <<'EOF'
[Unit]
Description=Check the join-code alarm every 2 minutes

[Timer]
OnCalendar=*:0/2
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now rs-join-alarm.timer

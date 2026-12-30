#!/usr/bin/env bash
# Install the database backup (#2633).
#   install.sh vm      copy rs-db-backup.sh to the production VM and start its daily timer
#   install.sh check   install the age check as a systemd user timer on this machine
# Neither step restarts a container.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
HOST=${DEPLOY_USER:-johnny_lgitech_net}@${DEPLOY_HOST:-35.253.224.64}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}

case "${1:-}" in
  vm)
    ssh -i "$KEY" -o BatchMode=yes "$HOST" \
      'sudo install -m 755 -o root -g root /dev/stdin /usr/local/sbin/rs-db-backup' <"$HERE/rs-db-backup.sh"
    ssh -i "$KEY" -o BatchMode=yes "$HOST" 'sudo bash -s' <<'VM'
set -euo pipefail
cat >/etc/systemd/system/rs-db-backup.service <<'U'
[Unit]
Description=Back up the RemoteSupport database
Requires=docker.service
After=docker.service network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/rs-db-backup backup daily
Restart=on-failure
RestartSec=10min
TimeoutStartSec=15min
Nice=10
U
cat >/etc/systemd/system/rs-db-backup.timer <<'U'
[Unit]
Description=Daily RemoteSupport database backup

[Timer]
OnCalendar=*-*-* 09:15:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
U
systemctl daemon-reload
systemctl enable --now rs-db-backup.timer
systemctl list-timers --no-pager rs-db-backup.timer
VM
    ;;
  check)
    dest=$HOME/.local/lib/rs-db-backup; units=$HOME/.config/systemd/user
    mkdir -p "$dest" "$units"
    install -m 755 "$HERE/check.sh" "$dest/check.sh"
    cat >"$units/rs-db-backup-check.service" <<EOU
[Unit]
Description=Check the age of the RemoteSupport production database backup

[Service]
Type=oneshot
Environment=PATH=$(dirname "$(command -v wl)"):/usr/local/bin:/usr/bin:/bin
ExecStart=$dest/check.sh
EOU
    cat >"$units/rs-db-backup-check.timer" <<'EOU'
[Unit]
Description=Check the RemoteSupport database backup every 4 hours

[Timer]
OnCalendar=*-*-* 00/4:40:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
EOU
    systemctl --user daemon-reload
    systemctl --user enable --now rs-db-backup-check.timer
    ;;
  *) echo "usage: $0 vm|check" >&2; exit 2 ;;
esac

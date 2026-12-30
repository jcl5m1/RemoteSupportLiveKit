#!/usr/bin/env bash
# Alarm when too many wrong join codes made the sign-in necessary (#2624).
# Runs on gx10 every 2 minutes (install.sh). It reads a public value of the
# production backend, so it needs no key. One worklog message when the alarm
# opens, and one when it closes.
#   PUBLIC_URL, ALARM_TO (ci-remotesupportlivekit@gx10-645d), ALARM_CMD (wl send --as rs-join-alarm@gx10-645d)
set -uo pipefail
URL=${PUBLIC_URL:-https://remotesupport.lgitech.net}/v1/sessions/public-config
STATE=${STATE_FILE:-$HOME/.local/state/rs-join-alarm}
send() { ${ALARM_CMD:-wl send --as rs-join-alarm@gx10-645d} "${ALARM_TO:-ci-remotesupportlivekit@gx10-645d}" "$1"; }

if ! open=$(curl -fsS -m 20 --retry 2 "$URL" | python3 -c '
import json, sys
print({True: "no", False: "yes"}[json.load(sys.stdin)["join_without_sign_in"]])'); then
  echo "could not read $URL" >&2
  exit 1
fi
if [ "$open" = yes ] && [ ! -e "$STATE" ]; then
  send "Alarm: too many wrong join codes on production (#2624). Somebody possibly guesses codes. Supporters must sign in with Google until the count is normal. See docs/08-security-compliance.md, Join-code security." || exit 1
  mkdir -p "$(dirname "$STATE")" && touch "$STATE"
elif [ "$open" = no ] && [ -e "$STATE" ]; then
  send "The join-code alarm on production is closed (#2624). Supporters can join without sign-in again." || exit 1
  rm -f "$STATE"
fi
echo "alarm open: $open"

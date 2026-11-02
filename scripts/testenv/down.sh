#!/usr/bin/env bash
# Stop the local stack, freeing the GPU (speech server, vLLM). Postgres keeps
# running unless --all is given (it is cheap and holds no GPU memory).
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
for s in translation agent backend llm speech livekit; do
  systemctl --user stop "rs-$s" 2>/dev/null || true
done
if [ "${1:-}" = "--all" ]; then
  pg_ctl -D "$TESTENV/pgdata" status >/dev/null 2>&1 && pg_ctl -D "$TESTENV/pgdata" -m fast stop >/dev/null
fi
echo "stopped"

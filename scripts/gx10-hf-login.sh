#!/usr/bin/env bash
# Store a Hugging Face read token on gx10, so agents can download gated models
# (for example the official Gemma 4 31B IT weights for Arnab's vision test).
# Run on gx10:  bash ~/github/jcl5m1/RemoteSupportLiveKit/scripts/gx10-hf-login.sh
set -euo pipefail

VENV="$HOME/hf-venv"

ask() {
  read -r -p "$1 [y/N] " a
  [[ "$a" == "y" || "$a" == "Y" ]]
}

cat <<'EOF'
This script stores a Hugging Face read token on gx10.

Before you start, do these steps in a web browser:
  1. Sign in at https://huggingface.co
  2. Open https://huggingface.co/google and find the Gemma 4 31B IT model page.
     Read the licence and accept it ("Agree and access repository").
  3. Open https://huggingface.co/settings/tokens and create a token.
     Choose type "Read". Copy the token.

The script then does these steps:
  A. Installs the Hugging Face command-line tool in its own folder: ~/hf-venv
     (no system packages change).
  B. Runs "hf auth login". You paste the token. The tool stores it in
     ~/.cache/huggingface/token with mode 600. It does not add a git credential.
  C. Runs "hf auth whoami" to show that the token works.
EOF
echo

if ! ask "Step A: install the Hugging Face tool in $VENV?"; then echo "Stopped."; exit 0; fi
if [[ ! -x "$VENV/bin/hf" ]]; then
  uv venv -q "$VENV"
  uv pip install -q --python "$VENV/bin/python" "huggingface_hub[cli]"
fi
echo "Installed: $("$VENV/bin/hf" version 2>/dev/null || echo hf)"
echo

if ! ask "Step B: log in now (paste the token when asked)?"; then echo "Stopped."; exit 0; fi
"$VENV/bin/hf" auth login
echo

echo "Step C: check the token."
"$VENV/bin/hf" auth whoami
echo
echo "Done. Tell the agent in Discord: \"hf token set\"."

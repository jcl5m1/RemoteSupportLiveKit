# Shared settings for the local test environment. Sourced by the other scripts.
# Everything lives under $TESTENV (default ~/rs-testenv); nothing needs sudo.

TESTENV=${TESTENV:-$HOME/rs-testenv}
REPO=${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
export PATH=$HOME/.pixi/bin:$HOME/.local/bin:$TESTENV/bin:$PATH

# Address clients (browsers, the emulator, other machines on the tailnet) use
# to reach LiveKit media. Defaults to the Tailscale IP, else the first LAN IP.
HOST_IP=${HOST_IP:-$( (tailscale ip -4 2>/dev/null || hostname -I) | awk '{print $1; exit}')}

PG_PORT=5432
LIVEKIT_PORT=7880
BACKEND_PORT=8000
SPEECH_PORT=8400
LLM_PORT=8401

# Local models. LLM_REPO is served by vLLM under the name LLM_NAME.
LLM_REPO=${LLM_REPO:-Qwen/Qwen3-4B-Instruct-2507}
LLM_NAME=${LLM_NAME:-qwen3-4b}
LLM_GPU_FRACTION=${LLM_GPU_FRACTION:-0.42}
STT_MODEL=${STT_MODEL:-whisper-large-v3-turbo}
TTS_VOICE=${TTS_VOICE:-af_heart}

ENVS=$TESTENV/envs
LOGS=$TESTENV/logs
RESULTS=$TESTENV/results
SECRETS=$TESTENV/secrets.env   # generated once by setup.sh, mode 0600

#!/usr/bin/env bash
# Start the local speech server (see server.py). Creates the venv on first run.
#   local_speech/run.sh --host 100.87.240.10 --preload qwen3-asr-1.7b
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
VENV=${LOCAL_SPEECH_VENV:-.venv}
if [ ! -f "$VENV/.ok" ]; then
  uv venv -q -p 3.12 "$VENV"
  # CUDA 12 torch: it brings the cuBLAS/cuDNN 12 libraries CTranslate2 (faster-whisper) needs.
  VIRTUAL_ENV=$VENV uv pip install -q --torch-backend cu128 -r requirements.txt
  touch "$VENV/.ok"
fi
SP=$("$VENV/bin/python" -c "import site; print(site.getsitepackages()[0])")
export LD_LIBRARY_PATH=$SP/nvidia/cublas/lib:$SP/nvidia/cudnn/lib:${LD_LIBRARY_PATH:-}
exec "$VENV/bin/python" server.py "$@"

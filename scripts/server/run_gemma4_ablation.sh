#!/usr/bin/env bash
# Pin the endpoint for swegemma eval --sandbox subprocess and its LiteLLM model registry.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
export PYTHONDONTWRITEBYTECODE=1 PYTHON_DOTENV_DISABLED=1
export OPSGUARD_PORT=${OPSGUARD_PORT:-18101}
[[ $OPSGUARD_PORT =~ ^181(0[0-9]|10)$ ]] || { echo 'Expected port 18100-18110' >&2; exit 2; }
export MODEL_PROXY_URL="http://127.0.0.1:$OPSGUARD_PORT/v1"
unset LITELLM_API_KEY LOCAL_API_KEY OPENAI_API_KEY MODEL_PROXY_API_KEY
if [[ -n ${OPSGUARD_VLLM_API_KEY:-} ]]; then export MODEL_PROXY_API_KEY="$OPSGUARD_VLLM_API_KEY"; fi
export PATH="$PWD/.venv-gemma/bin:$PATH"
exec python3 scripts/server/gemma_matrix.py "$@"

#!/usr/bin/env bash
# Sourced from an allocation. An optional command runs on the same loopback interface.
set -euo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1
port=$OPSGUARD_PORT
[[ $port =~ ^181(0[0-9]|10)$ ]] || { echo 'Expected port 18100-18110' >&2; exit 2; }
vllm=${OPSGUARD_VLLM:-/data1/xli/conda_envs/hello_agents/bin/vllm}
export PATH="$(dirname "$vllm"):/usr/local/cuda/bin:$PATH"
export VLLM_CACHE_ROOT=${OPSGUARD_VLLM_CACHE:-/data1/xli/vllm_cache}
export VLLM_USE_FLASHINFER_SAMPLER=0 VLLM_ALLREDUCE_USE_FLASHINFER=0 TOKENIZERS_PARALLELISM=false
export TMPDIR="$PWD/runs/tmp/${SLURM_JOB_ID:-$$}" XDG_CACHE_HOME="$PWD/runs/cache"
export HF_HOME="$XDG_CACHE_HOME/huggingface" TRITON_CACHE_DIR="$XDG_CACHE_HOME/triton"
export SINGULARITY_CACHEDIR="$XDG_CACHE_HOME/singularity" SINGULARITY_TMPDIR="$TMPDIR"
export MSWEA_CONFIG_DIR="$PWD/runs/mini-config" PYTHON_DOTENV_DISABLED=1
cmd=("$vllm" serve "$model" --served-model-name "$alias_name" --host 127.0.0.1 --port "$port"
     --tensor-parallel-size 2 --disable-custom-all-reduce --max-model-len 32768 "${options[@]}")
if [[ ${1:-} == --dry-run ]]; then printf '%q ' "${cmd[@]}"; printf '\n'; exit 0; fi
[[ -n ${SLURM_JOB_ID:-} && -d $model && -x $vllm ]] || { echo 'Check Slurm allocation, model and vLLM' >&2; exit 1; }
compat=${OPSGUARD_CUDA_COMPAT:-/data1/xli/vllm_cache/cuda_compat_13_0/usr/local/cuda-13.0/compat}
gpu_name=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n1 || true)
if [[ -d $compat && $gpu_name != *GeForce* ]]; then
    export LD_LIBRARY_PATH="$compat${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [[ " ${options[*]} " != *" --dtype "* ]]; then
    cc=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n1 | cut -d. -f1 || true)
    if [[ $cc =~ ^[0-9]+$ ]] && (( cc < 8 )); then
        cmd+=(--dtype half --enforce-eager)
    fi
fi
jobs=$(squeue --noheader --states=RUNNING,CONFIGURING,COMPLETING --nodelist="${SLURMD_NODENAME:?}" --format='%j')
if grep -iq wsdm <<< "$jobs"; then echo 'Node has a wsdm job, leaving allocation' >&2; exit 1; fi
attempts=${OPSGUARD_HEALTH_ATTEMPTS:-180}
[[ $attempts =~ ^[1-9][0-9]*$ ]] || { echo 'Expected positive health attempts' >&2; exit 2; }
unset VLLM_API_KEY
if [[ -n ${OPSGUARD_VLLM_API_KEY:-} ]]; then export VLLM_API_KEY="$OPSGUARD_VLLM_API_KEY"; fi
mkdir -p "$TMPDIR" "$XDG_CACHE_HOME" "$VLLM_CACHE_ROOT"
python3 - "$port" <<'PY'
import socket, sys
with socket.socket() as s:
    s.bind(("127.0.0.1", int(sys.argv[1])))
PY
"${cmd[@]}" &
pid=$!
# Only reap the direct child created by this job.
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
url="http://127.0.0.1:$port"
probe=(curl -q --noproxy '*' -fs --max-time 3)
for ((i=0; i<attempts; i++)); do
    kill -0 "$pid" 2>/dev/null || { echo "vLLM exited before readiness" >&2; exit 1; }
    if "${probe[@]}" "$url/health" >/dev/null &&
       printf 'Authorization: Bearer %s\n' "${VLLM_API_KEY:-}" | "${probe[@]}" -H @- "$url/v1/models" |
       python3 -c 'import json, sys
models = json.load(sys.stdin)["data"]
sys.exit(not any(m.get("id") == sys.argv[1] for m in models))' "$alias_name" 2>/dev/null; then
        echo "READY $alias_name $url/v1 on ${SLURMD_NODENAME:-localhost}"
        if (( $# )); then "$@"; else wait "$pid"; fi
        exit 0
    fi
    sleep 5
done
echo 'vLLM readiness timeout' >&2
exit 1

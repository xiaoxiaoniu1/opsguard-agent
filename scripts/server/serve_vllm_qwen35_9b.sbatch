#!/usr/bin/env bash
#SBATCH --job-name=opsguard-qwen
#SBATCH --partition=partition_1
#SBATCH --exclude=node1,node4
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gres=gpu:2
#SBATCH --cpus-per-task=8
#SBATCH --mem=40G
#SBATCH --output=opsguard-qwen-%j.log
set -euo pipefail
if [[ ${1:-} == --dry-run ]]; then
    cd "$(dirname "$0")/../.."
else
    cd "${OPSGUARD_REMOTE_DIR:-${SLURM_SUBMIT_DIR:-/data1/xli/AIOPs/OpsGuard-Agent}}"
fi
export OPSGUARD_PORT=${OPSGUARD_PORT:-18100}
model=${OPSGUARD_QWEN_MODEL_DIR:-/data1/xli/model_cache/modelscope/Qwen/Qwen3.5-9B}
alias_name=Qwen/Qwen3.5-9B
options=(--language-model-only --default-chat-template-kwargs '{"enable_thinking":false}')
source scripts/server/serve_vllm.sh

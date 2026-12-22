#!/usr/bin/env bash
#SBATCH --job-name=opsguard-gemma
#SBATCH --partition=partition_1
#SBATCH --exclude=node1,node4
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --gres=gpu:2
#SBATCH --cpus-per-task=16
#SBATCH --mem=64G
#SBATCH --output=opsguard-gemma-%j.log
set -euo pipefail
if [[ ${1:-} == --dry-run ]]; then
    cd "$(dirname "$0")/../.."
else
    cd "${OPSGUARD_REMOTE_DIR:-${SLURM_SUBMIT_DIR:-/data1/xli/AIOPs/OpsGuard-Agent}}"
fi
export OPSGUARD_PORT=${OPSGUARD_PORT:-18101}
model=${OPSGUARD_GEMMA_MODEL_DIR:-/data1/xli/model_cache/modelscope/gemma-4-31b-it-qat-w4a16-ct}
alias_name=gemma-4-31b-it-qat-w4a16-ct
options=(--enable-auto-tool-choice --tool-call-parser gemma4)
source scripts/server/serve_vllm.sh

#!/usr/bin/env bash
# Print the exact argv offline. Even rsync -n would otherwise contact the host.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
root=$(cd "$(dirname "$0")/../.." && pwd)
archive=${OPSGUARD_GEMMA_ARCHIVE:-"$HOME/Documents/ChatGPT/AIOPs/AIOps原版与Gemma4参赛资料"}
exp="$archive/05-改进实验"
remote=${OPSGUARD_REMOTE_DIR:-/data1/xli/AIOPs/OpsGuard-Agent}
target=${OPSGUARD_SSH_TARGET:-}
dry=0
if [[ ${1:-} == --dry-run ]]; then dry=1; shift; target=${target:-SSH_TARGET}; fi
if (( $# )) || [[ ! $target =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$ ||
                  ! $remote =~ ^/[a-zA-Z0-9_/-]+/OpsGuard-Agent$ ]]; then
    echo 'Set OPSGUARD_SSH_TARGET and an absolute OPSGUARD_REMOTE_DIR ending in /OpsGuard-Agent' >&2
    exit 2
fi
sync_files() {
    local dest=$remote$1
    shift
    local args=(rsync -az --safe-links -e "ssh -o BatchMode=yes -o ProxyCommand=none" "--rsync-path=mkdir -p $dest && rsync"
        --exclude=.git --exclude=runs/ --exclude=.venv/ --exclude=__pycache__/ --exclude='*.pyc'
        --exclude=.pytest_cache/ --exclude=.DS_Store --include=.env.example --exclude='.env*'
        --exclude='*.pem' --exclude='*.key' --exclude='credentials*' --exclude=settings.local.json
        --exclude=.ssh/ --exclude=.netrc --exclude=.git-credentials --exclude=.pypirc --exclude=.npmrc
        --exclude=reports/ --exclude=workspace/ --exclude=logs/ --exclude=data/ --exclude=models/
        --exclude=.codex/ --exclude=.agents/ --exclude=.aws/ --exclude='.venv-*' --exclude='*.log')
    if (( dry )); then
        python3 -c 'import shlex, sys; print(shlex.join(sys.argv[1:]))' \
            "${args[@]}" --dry-run "$@" "$target:$dest/"
    else
        "${args[@]}" "$@" "$target:$dest/"
    fi
}
# Only the immutable submissions, analyzer, split IDs (if present) and wheels.
sync_files "" --exclude=/gemma4/ "$root/"
sync_files /gemma4/C0 "$archive/03-我的四次提交/02-教学单角色/submission/"
for version in v5-单角色预算修正 v6-自研工具 v7-双角色v2 v8-零税精炼单角色; do
    sync_files "/gemma4/${version:0:2}" "$exp/$version/submission/"
done
v9="$exp/v9-证据门禁与提前收尾/submission"
if [[ ! -d "$v9" ]]; then v9="$root/gemma4/v9"; fi
if [[ -d "$v9" ]]; then sync_files /gemma4/v9 "$v9/"; fi
sync_files /gemma4/eval "$exp/eval/analyze_results.py"
for ids in "$exp/eval/subsets/"{train_30,holdout_99}.txt; do
    if [[ -f "$ids" ]]; then sync_files /gemma4/eval/subsets "$ids"; fi
done
sync_files /gemma4/wheels "$exp/赛后复测资料/"*.whl "$exp/赛后复测资料/SHA256.txt"

#!/usr/bin/env bash
# Deploy the tracked files to a configured SSH host.
#   WT_DEPLOY_HOST=wt-host bash deploy.sh --dry-run
#   WT_DEPLOY_HOST=wt-host bash deploy.sh
set -euo pipefail

HOST="${WT_DEPLOY_HOST:?Set WT_DEPLOY_HOST to your SSH host alias}"
REMOTE="${WT_DEPLOY_PATH:-/opt/wt-insights}"
SERVICE="wt-insights"
DRY=""
[[ "${1:-}" == "--dry-run" ]] && DRY="--dry-run"

cd "$(dirname "$0")"

# 只同步 git 跟踪的文件：凭据、数据库、样本都在 .gitignore 里，天然不会上传。
echo "── 同步代码 ──────────────────────────"
git ls-files -z | rsync -az $DRY \
    --files-from=- --from0 \
    --exclude='.git' \
    ./ "$HOST:$REMOTE/"

if [[ -n "$DRY" ]]; then
    echo "（dry-run，未改动服务器）"
    exit 0
fi

echo "── 依赖与迁移 ────────────────────────"
ssh "$HOST" bash -s <<REMOTE_SCRIPT
set -euo pipefail
cd "$REMOTE"
.venv/bin/pip install -q -r requirements.txt
# schema 用 CREATE TABLE IF NOT EXISTS，重复执行安全
.venv/bin/python manage.py init-db
if [[ -f data/vehicles.json ]]; then
    .venv/bin/python manage.py apply-catalog
fi
REMOTE_SCRIPT

echo "── 重启 ──────────────────────────────"
ssh "$HOST" "sudo -n systemctl restart $SERVICE"

echo "── 健康检查 ──────────────────────────"
for i in $(seq 1 12); do
    sleep 3
    state=$(ssh "$HOST" "systemctl is-active $SERVICE" || true)
    if [[ "$state" == "active" ]]; then
        health=$(ssh "$HOST" "curl -fs -m 10 http://127.0.0.1:8031/healthz" || true)
        if [[ -n "$health" ]]; then
            echo "  OK  $health"
            exit 0
        fi
    fi
    echo "  等待中… ($state)"
done

echo "  ✗ 启动失败，最近日志："
ssh "$HOST" "sudo -n journalctl -u $SERVICE -n 25 --no-pager | tail -15"
exit 1

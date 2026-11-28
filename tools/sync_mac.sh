#!/usr/bin/env bash
# 每日从远端机器增量拉取多 Agent 会话到本地 MAC_SYNC_DIR（只增不删，v2）。
# 1. JSONL 类日志使用 `rsync -az`（去掉 --update，防止跨机时钟偏差漏拉最新追加内容）；
# 2. 活跃 SQLite 数据库（OpenCode / ZCode / Antigravity 元数据）先在远端运行 remote_snapshot.py
#    做原生 `.backup()` 在线热备 + 水位线变更检测，彻底杜绝 `cp db+wal` 撕裂读损坏与无变化整库重传；
# 3. 优先拉取 Antigravity 官方结构化 `transcript_full.jsonl`；
# 4. 远端主机由 MAC_USER / MAC_HOSTS 配置（支持多候选探测），未配置或目标休眠时优雅跳过（退出码 0）。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${MAC_SYNC_DIR:-${KB_SYNC_DIR:-$HOME/agent_sync}}"
LOG="${LOG_PATH:-${HERMES_HOME:-$HOME/.hermes}/mac_sync.log}"
mkdir -p "$(dirname "$LOG")"

ts(){ date '+%Y-%m-%d %H:%M:%S'; }
log(){ echo "[$(ts)] $*" >> "$LOG"; }

read -r -a CANDIDATES <<< "${MAC_HOSTS:-} ${MAC_IP:-}"
if [ -z "${MAC_USER:-}" ] || [ "${#CANDIDATES[@]}" -eq 0 ]; then
  log "未配置 MAC_USER / MAC_HOSTS，跳过同步"; exit 0
fi

TARGET=""
for host in "${CANDIDATES[@]}"; do
  [ -z "$host" ] && continue
  if ping -c 1 -W 2 "$host" >/dev/null 2>&1; then TARGET="$host"; break; fi
done

log "开始同步"
if [ -z "$TARGET" ]; then
  log "⚠️ 目标机器离线/休眠（候选主机均不可达），跳过（下次增量会补上）"; exit 0
fi

MAC="${MAC_USER}@${TARGET}"
log "✓ 已定位目标机器: ${MAC}"

fail=0
pull(){ # $1=名称 $2=远端路径（~ 在远端展开） $3=本地路径 其余=rsync 过滤参数
  local name=$1 src=$2 dst=$3; shift 3
  mkdir -p "$dst"
  local before after; before=$(find "$dst" -type f | wc -l)
  if rsync -az --timeout=30 "$@" "$MAC:$src" "$dst" >> "$LOG" 2>&1; then
    after=$(find "$dst" -type f | wc -l)
    log "✓ ${name}: 本地文件 ${before} → ${after}（+$((after-before))）"
  else
    log "✗ ${name}: rsync 失败，退出码 $?"; fail=1
  fi
}

# shellcheck disable=SC2088  # ~ 交由远端 shell 展开
{
pull claude       "~/.claude/"                  "$BACKUP_DIR/claude/" \
     --include='*/' --include='*.jsonl' --include='*.md' --include='*.json' \
     --exclude='cache/***' --exclude='*'
pull codex        "~/.codex/sessions/"          "$BACKUP_DIR/codex/sessions/" \
     --include='*/' --include='*.jsonl' --exclude='*'
pull codex-archv  "~/.codex/archived_sessions/" "$BACKUP_DIR/codex/archived_sessions/" \
     --include='*/' --include='*.jsonl' --exclude='*'
pull dsh          "~/.dsh/sessions/"            "$BACKUP_DIR/dsh/sessions/" \
     --include='*/' --include='*.zstd' --include='*.jsonl' --include='*.json' --exclude='*'
pull grok         "~/.grok/sessions/"           "$BACKUP_DIR/grok/" \
     --include='*/' --include='updates.jsonl' --exclude='*'
for v in antigravity antigravity-cli antigravity-ide; do
  pull "agy-${v}" "~/.gemini/${v}/brain/" "$BACKUP_DIR/agy-transcripts/${v}/" \
       --prune-empty-dirs \
       --include='/*/' \
       --include='/*/.system_generated/' \
       --include='/*/.system_generated/logs/' \
       --include='/*/.system_generated/logs/transcript_full.jsonl' \
       --exclude='*'
done
}

# 活跃 SQLite 数据库：远端原生 .backup() 在线热备 + 水位线变更检测，无变化不覆写
SNAP_SCRIPT="$REPO/tools/remote_snapshot.py"
if [ -f "$SNAP_SCRIPT" ] && ssh -o BatchMode=yes -o ConnectTimeout=10 "$MAC" python3 - < "$SNAP_SCRIPT" >> "$LOG" 2>&1; then
  # shellcheck disable=SC2088
  pull opencode "~/.cache/hermes-kb-sync/opencode/" "$BACKUP_DIR/opencode/" --include='opencode.db' --exclude='*'
  # shellcheck disable=SC2088
  pull zcode    "~/.cache/hermes-kb-sync/zcode/"    "$BACKUP_DIR/zcode/"    --include='db.sqlite' --exclude='*'
  # shellcheck disable=SC2088
  pull agy-meta "~/.cache/hermes-kb-sync/agy-meta/" "$BACKUP_DIR/agy-meta/" --include='*.db' --exclude='*'
else
  log "✗ 远端 SQLite 热备失败"; fail=1
fi

if [ "$fail" -eq 0 ]; then log "同步完成（全部成功）"; else log "同步结束，有失败项，见上"; fi
exit "$fail"

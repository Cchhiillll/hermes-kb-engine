#!/usr/bin/env bash
# 每日单入口夜间流水线封装（v2）：同步会话/外部文档 → 切片入库 → 导出原始层 → 轻量体检与视图刷新 → 仅对 wiki 补向量 → Git 快照。
# 跨平台兼容 macOS Bash 3.2 与 Linux Bash 5；任何步骤失败以非 0 退出。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KB_HOME="${KB_HOME:-$REPO}"
ENV_FILE="${KB_ENV_FILE:-$HOME/.config/hermes-kb/env}"
if [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE"
fi
BRAIN="${KB_BRAIN_DIR:-$HOME/brain}"
PY="${PYTHON:-python3}"
QMD="${QMD_BIN:-qmd}"
BACKEND="${KB_RETRIEVAL_BACKEND:-qmd}"
L="${LOG_PATH:-$BRAIN/.state/nightly.log}"
mkdir -p "$(dirname "$L")"
fail=0

log(){ echo "$*" >> "$L"; }
step(){ # $1=名称 其余=命令
  local name=$1; shift
  log "--- ${name}"
  if "$@" >> "$L" 2>&1; then log "✓ ${name}"; else local rc=$?; log "✗ ${name} 退出码 ${rc}"; fail=1; fi
}
need(){ [ -e "$1" ] && return 0; log "✗ 缺少组件：${1}"; fail=1; return 1; }

log "===== $(date '+%F %T') nightly（KB_HOME=${KB_HOME}）====="

# 1. 从远端增量同步原始会话（未配置 MAC_USER/MAC_HOSTS 时跳过）
need "$KB_HOME/tools/sync_mac.sh" && step "sync_mac" bash "$KB_HOME/tools/sync_mac.sh"

# 1b. 可选外部文档增量同步与清洗
need "$KB_HOME/tools/sync_yuque.sh" && step "sync_yuque" bash "$KB_HOME/tools/sync_yuque.sh"

# 2. 会话切片入库（不可变锚点 + 凭证脱敏 + Cron 回声过滤）
need "$KB_HOME/kb/kb.py" && step "kb build" "$PY" "$KB_HOME/kb/kb.py" build

# 3. 导出只读原始 Markdown 层（仅冷存档，不进向量化）
need "$KB_HOME/kb/export_raw.py" && step "export_raw" "$PY" "$KB_HOME/kb/export_raw.py"

# 4. 轻量确定性图谱体检 + 内联视图刷新（index.md / _meta/map.md / log.md 轮转）
if [ -f "$KB_HOME/scripts/wiki_lint.py" ]; then
  step "wiki_lint" "$PY" "$KB_HOME/scripts/wiki_lint.py" --quiet
fi
if [ -f "$KB_HOME/scripts/wiki_housekeep.py" ]; then
  step "wiki_housekeep" "$PY" "$KB_HOME/scripts/wiki_housekeep.py"
fi

# 5. 正交检索索引更新：raw 仅走 kb.sqlite FTS5，向量索引只服务 wiki（及可选外部文档）
if [ "${KB_SKIP_QMD:-0}" = "1" ] || [ "$BACKEND" = "sqlite" ]; then
  log "· 已跳过独立 QMD 刷新（KB_SKIP_QMD=${KB_SKIP_QMD:-0}, backend=${BACKEND}）"
elif command -v "$QMD" >/dev/null 2>&1; then
  step "qmd update" "$QMD" update
  need "$KB_HOME/kb/qmd_embed_all.sh" && step "qmd embed" bash "$KB_HOME/kb/qmd_embed_all.sh"
else
  log "✗ 没有找到 qmd（设置 QMD_BIN、切换 KB_RETRIEVAL_BACKEND=sqlite，或设 KB_SKIP_QMD=1 显式跳过）"; fail=1
fi

# 6. 可选单进程串行提炼（仅当设置了 KB_NIGHTLY_EXTRACT=1 时启用）
if [ "${KB_NIGHTLY_EXTRACT:-0}" = "1" ] && [ -f "$KB_HOME/scripts/wiki_extract.py" ]; then
  step "wiki_extract" "$PY" "$KB_HOME/scripts/wiki_extract.py" --max "${KB_NIGHTLY_EXTRACT_MAX:-5}"
fi

# 7. Git 知识库快照（仅提交 wiki/，缓存与 SQLite 严格忽略）
if [ -d "$BRAIN/.git" ]; then
  git -C "$BRAIN" add wiki >> "$L" 2>&1 || fail=1
  if ! git -C "$BRAIN" diff --cached --quiet -- wiki; then
    step "git commit" git -C "$BRAIN" commit -qm "wiki nightly $(date +%F)"
  fi
fi

if [ "$fail" -eq 0 ]; then
  log "===== $(date '+%F %T') nightly finished（全部成功）====="
else
  log "===== $(date '+%F %T') nightly finished（有失败项，见上）====="
  echo "nightly 有失败项，详见 ${L}" >&2
fi
exit "$fail"

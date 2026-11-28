#!/usr/bin/env bash
# 正交向量索引刷新（v2）：
# 1. 仅刷新高密度精炼集合（wiki + 可选外部文档 yuque），彻底取消 raw 原始对话向量化；
# 2. 跨平台低优先级运行 + 非阻塞防叠跑；
# 3. 严禁在本脚本内执行 `git commit`（Git 提交统一由写事务 / nightly 串行入口完成，消除 .git/index.lock 争抢）。
set -uo pipefail

BRAIN="${KB_BRAIN_DIR:-$HOME/brain}"
QMD="${QMD_BIN:-qmd}"
L="${LOG_FILE:-$BRAIN/.state/qmd_refresh.log}"
mkdir -p "$(dirname "$L")"

run_low(){
  if command -v ionice >/dev/null 2>&1; then
    nice -n 19 ionice -c3 "$@"
  elif command -v taskpolicy >/dev/null 2>&1; then
    taskpolicy -b "$@"
  else
    nice -n 19 "$@"
  fi
}

with_lock(){
  if command -v flock >/dev/null 2>&1; then
    flock -n -E 75 /tmp/qmd_embed.lock "$@"
  else
    "$@"
  fi
}

{
  echo "== $(date '+%F %T') QMD Refresh (wiki-only) =="
  if command -v "$QMD" >/dev/null 2>&1; then
    run_low "$QMD" update || true
    with_lock run_low "$QMD" embed -c wiki || true
    if "$QMD" collection list 2>/dev/null | grep -qw yuque; then
      with_lock run_low "$QMD" embed -c yuque || true
    fi
  else
    echo "未安装 qmd，跳过独立向量刷新（可使用内置 sqlite 检索模式）"
  fi
} >> "$L" 2>&1

exit 0

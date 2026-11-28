#!/usr/bin/env bash
# 本地 / CI 统一门禁检查（v2）：Python 语法、Bash 语法、shellcheck、零泄露扫描、pytest。
# 跨平台兼容 macOS Bash 3.2 与 Linux Bash 5。
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
PY="${PYTHON:-python3}"
fail=0

PYS=()
while IFS= read -r line; do
  [ -n "$line" ] && PYS+=("$line")
done < <(git ls-files '*.py' 2>/dev/null || find . -name '*.py' -not -path './.git/*' -not -path './.venv/*')

SHS=()
while IFS= read -r line; do
  [ -n "$line" ] && SHS+=("$line")
done < <(git ls-files '*.sh' 2>/dev/null || find . -name '*.sh' -not -path './.git/*' -not -path './.venv/*')

echo "== py_compile（${#PYS[@]} 个文件）"
for f in "${PYS[@]}"; do
  "$PY" -c 'import ast,sys; ast.parse(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1])' "$f" || fail=1
done

echo "== bash -n（${#SHS[@]} 个文件）"
for f in "${SHS[@]}"; do
  bash -n "$f" || fail=1
done

if command -v shellcheck >/dev/null 2>&1; then
  echo "== shellcheck"
  shellcheck "${SHS[@]}" || fail=1
else
  echo "== shellcheck 未安装，跳过"
fi

echo "== zero-leak scan"
"$PY" scripts/kb_redact.py scan . || fail=1

echo "== pytest"
"$PY" -m pytest || fail=1
exit "$fail"

#!/usr/bin/env python3
"""前台记忆写入防火墙（v2）：堵住对话中内置 memory 工具绕过离线管线的旁路污染。

核心原则（Letta Sleep-Time Compute + 防自我防御退化）：
1. 长期记忆/Profile 只允许存「可验证的客观事实」；
2. 确定性拦截含「严禁/必须/不许/语气/汇报腔/检讨/别再」的祈使性说话规矩，防止规则自膨胀与互相打架；
3. 写入前做词项 Jaccard 相似度（>0.85）去重，防止一轮对话写入多条重复条目；
4. 强制字节预算上限，防止常驻记忆无限增长。

用法：
  python3 scripts/memory_firewall.py check "待写入条目" [--file ~/.hermes/memories/USER.md]
"""
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# 拦截“说话语气 / 沟通规矩 / 自我检讨 / 祈使禁令”写入长期记忆
IMPERATIVE_RULE = re.compile(
    r"(?:严禁|绝对不(?:能|许|要|可)|必须每次|一律禁止|切勿再|不要再(?:用|说|提)|别再(?:用|说|像)|"
    r"说话(?:方式|风格|语气)|汇报腔|机器狗|端着|不铺垫|自我检讨|以后都(?:要|必须|不许)|"
    r"\bnever\s+(?:say|use|sound|apologize)\b|\bmust\s+always\s+(?:reply|speak|respond)\b)",
    re.I,
)
DEFAULT_MAX_BYTES = 5000
DEDUPE_THRESHOLD = 0.85


def _toks(s: str) -> set[str]:
    s = (s or "").lower()
    out = set(re.findall(r"[a-z0-9_./\-]{2,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        out.update(run[i:i + 2] for i in range(max(len(run) - 1, 1)))
    return out


def similarity(a: str, b: str) -> float:
    ta, tb = _toks(a), _toks(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def validate_entry(entry: str, existing_lines=(), max_bytes: int = DEFAULT_MAX_BYTES) -> tuple[bool, str]:
    """校验一条待写入长期记忆的文本。返回 (allowed, reason)。"""
    text = re.sub(r"\s+", " ", str(entry or "")).strip()
    if len(text) < 4:
        return False, "条目过短或为空"
    if IMPERATIVE_RULE.search(text):
        return False, "拦截：长期记忆只存可验证事实，禁止写入说话语气、沟通禁令或自我检讨规矩"
    for line in existing_lines:
        clean = line.lstrip("-*• ").strip()
        if clean and similarity(text, clean) >= DEDUPE_THRESHOLD:
            return False, f"拦截：与已有记忆条目高度重复（相似度 ≥{DEDUPE_THRESHOLD:.0%}）"
    cur_bytes = sum(len((l + "\n").encode("utf-8")) for l in existing_lines)
    if cur_bytes + len((text + "\n").encode("utf-8")) > max_bytes:
        return False, f"拦截：超出记忆文件上限 {max_bytes} 字节，请先精简或归档旧条目"
    return True, "ok"


def check_file(entry: str, path: str | None = None, max_bytes: int = DEFAULT_MAX_BYTES) -> tuple[bool, str]:
    lines = []
    if path and os.path.exists(path):
        lines = [l.strip() for l in open(path, encoding="utf-8", errors="ignore") if l.strip()]
    return validate_entry(entry, lines, max_bytes=max_bytes)


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    if len(a) < 2 or a[0] != "check":
        print(__doc__)
        return 1
    entry = a[1]
    path = a[a.index("--file") + 1] if "--file" in a else None
    max_b = int(a[a.index("--max-bytes") + 1]) if "--max-bytes" in a else DEFAULT_MAX_BYTES
    ok, why = check_file(entry, path, max_b)
    print(why)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

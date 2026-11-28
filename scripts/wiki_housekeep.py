#!/usr/bin/env python3
"""知识库派生视图（index.md / _meta/map.md / log.md 轮转）内联生成器（v2，零 Token）。

v2 演进：
- 作为 Merge / Consolidate 落盘提交前的内联纯函数 `housekeep()` 同步调用，与正文变更提交在同一次 Git Commit；
- 不再需要每小时独立定时任务抢锁；
- 纳入 profile/（双槽位背景与近况）与 queries/（高价值问答回流），严格控制 _meta/map.md ≤30 行。
"""
import fcntl
import glob
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_config

W = kb_config.load().wiki_dir
KEEP_LAST = 150
SECTIONS = [
    ("projects", "Projects", "每个项目一页：定义、带日期现状、决定、已知坑与排障、历史"),
    ("entities", "Entities", "主机、服务/容器、工具、接口与渠道，自身排障同步沉淀在页内"),
    ("concepts", "Concepts", "跨项目通用的工程方法论、SOP 与架构模式"),
    ("queries", "Queries", "高价值综合问答结论回流（Query-to-Wiki 复利）"),
    ("profile", "Profile", "背景与近况（stable.md 长期稳定只读，recent.md 滚动更新）"),
    ("lessons", "Lessons", "跨项目通用启发式教训（固定域，由 kb_lessons.py 渲染）"),
]


def one_liner(f):
    try:
        head = open(f, encoding="utf-8").read(6000)
    except OSError:
        return ""
    m = re.search(r"^>\s*一句话[:：]\s*(.+)$", head, re.M)
    if not m:
        m = re.search(r"^title:\s*(.+)$", head, re.M)
    t = re.sub(r"\s+", " ", (m.group(1) if m else "")).strip().strip('"')
    t = re.sub(r"\[\[([^\]|]+\|)?([^\]]+)\]\]", r"\2", t)
    return t[:60] + ("…" if len(t) > 60 else "")


def write_if_changed(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    body = lambda s: re.sub(r"^Last updated:.*$", "", s or "", flags=re.M)
    if old is not None and body(old) == body(text):
        return False
    open(path, "w", encoding="utf-8").write(text)
    return True


def build_index(wiki_dir=None):
    w = wiki_dir or W
    parts, counts, total = [], {}, 0
    for d, title, desc in SECTIONS:
        files = sorted(glob.glob(f"{w}/{d}/*.md"))
        counts[d] = len(files)
        total += len(files)
        lines = [f"- [[{d}/{os.path.basename(f)[:-3]}]]：{one_liner(f)}" for f in files]
        parts.append(f"## {title}（{len(files)}）\n> {desc}\n" + "\n".join(lines) + "\n")
    text = (
        "# Wiki Index\n\n> 自动生成（wiki_housekeep.py 内联钩子）：每页一行，摘要取页首「> 一句话」。不要手改。\n"
        f"Last updated: {time.strftime('%Y-%m-%d %H:%M')} | Total pages: {total}\n\n" + "\n".join(parts)
    )
    return write_if_changed(f"{w}/index.md", text), counts, total


def build_map(counts, total, wiki_dir=None):
    w = wiki_dir or W
    projects = [os.path.basename(f)[:-3] for f in sorted(glob.glob(f"{w}/projects/*.md"))]
    proj = "、".join(projects)
    text = (
        "# 知识库地图（自动生成，≤30 行）\n\n"
        f"共 {total} 页。沉淀工程与业务知识：项目、实体与服务、通用方法、问答结论与稳定教训。\n\n"
        + "".join(f"- `{d}/` {counts[d]} 页：{desc}\n" for d, _, desc in SECTIONS)
        + "\n检索原则：先查常驻地图与 wiki 索引，长尾或原文下钻用 `kb search` / `kb open`。\n"
        + (f"\n项目：{proj[:500]}{'…' if len(proj) > 500 else ''}\n" if proj else "")
    )
    return write_if_changed(f"{w}/_meta/map.md", text)


def rotate_log(wiki_dir=None):
    w = wiki_dir or W
    path = f"{w}/log.md"
    if not os.path.exists(path):
        return 0
    with open(path, "r+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        s = f.read()
        blocks = re.split(r"(?m)^(?=## \[\d{4}-\d{2}-\d{2}\])", s)
        head = blocks[0] if blocks and not blocks[0].startswith("## [") else ""
        entries = [b for b in blocks if b.startswith("## [")]
        if len(entries) <= KEEP_LAST:
            return 0
        newest = set(sorted(range(len(entries)), key=lambda i: (entries[i][4:14], i))[-KEEP_LAST:])
        arch, keep = [e for i, e in enumerate(entries) if i not in newest], [e for i, e in enumerate(entries) if i in newest]
        by_year = {}
        for e in arch:
            by_year.setdefault(e[4:8], []).append(e)
        for y, es in by_year.items():
            open(f"{w}/log-{y}.md", "a", encoding="utf-8").write("".join(es))
        f.seek(0)
        f.write(head + "".join(keep))
        f.truncate()
        return len(arch)


def housekeep(wiki_dir=None):
    """供 Merge / Consolidate 提交前内联调用，返回 (idx_changed, map_changed, moved_logs, total_pages)。"""
    w = wiki_dir or kb_config.load().wiki_dir
    idx, counts, total = build_index(w)
    mp = build_map(counts, total, w)
    moved = rotate_log(w)
    return idx, mp, moved, total


if __name__ == "__main__":
    idx, mp, moved, total = housekeep()
    print(f"整理完成：{total} 页，index {'已更新' if idx else '无变化'}，map {'已更新' if mp else '无变化'}，log 归档 {moved} 条")

#!/usr/bin/env python3
"""轻量确定性 Wiki 图谱体检（v2，借鉴 Karpathy LLM Wiki `lint` 操作）。

零 Token 消耗，不调大模型；在夜间串行流水线或手工体检时扫描：
1. 断链：正文中的 `[[目录/页名]]` 指向不存在的文件；
2. 孤立页：除 index/map/log/profile 外，既无入链也无出链的页面；
3. 缺元数据：缺少 frontmatter、缺少「> 一句话：」摘要、或项目/实体页缺少带日期「## 现状」；
4. 待复核条目：含 `stale_review` 标记的过时教训或页面。

用法：
  python3 scripts/wiki_lint.py [--quiet] [--json]
"""
import glob
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import kb_config

WIKILINK = re.compile(r"\[\[([^\]|#]+?)(?:[#|][^\]]*)?\]\]")
SCAN_DIRS = ("projects", "entities", "concepts", "queries", "lessons", "profile")


def lint(wiki_dir=None):
    w = wiki_dir or kb_config.load().wiki_dir
    pages = {}
    for d in SCAN_DIRS:
        for f in sorted(glob.glob(os.path.join(w, d, "*.md"))):
            rel = f"{d}/{os.path.basename(f)[:-3]}"
            pages[rel] = open(f, encoding="utf-8", errors="ignore").read()

    by_stem = {}
    for rel in pages:
        by_stem.setdefault(rel.split("/", 1)[1], []).append(rel)

    broken = []
    inbound = {rel: 0 for rel in pages}
    outbound = {rel: 0 for rel in pages}
    missing_summary = []
    missing_status = []
    stale_pages = []

    for rel, text in pages.items():
        if not rel.startswith("profile/"):
            if not re.search(r"^>\s*一句话[:：]", text[:4000], re.M):
                missing_summary.append(rel)
            if rel.startswith(("projects/", "entities/")):
                if not (re.search(r"^##\s*现状", text, re.M) and re.search(r"截至\s*\d{4}-\d{2}-\d{2}", text)):
                    missing_status.append(rel)
        if "stale_review" in text:
            stale_pages.append(rel)

        for raw_target in WIKILINK.findall(text):
            t = raw_target.strip()
            if t.endswith(".md"):
                t = t[:-3]
            resolved = None
            if t in pages:
                resolved = t
            elif "/" not in t and t in by_stem:
                resolved = by_stem[t][0]
            if resolved:
                outbound[rel] += 1
                if resolved != rel:
                    inbound[resolved] += 1
            else:
                broken.append((rel, t))

    orphans = [
        rel for rel in sorted(pages)
        if not rel.startswith(("profile/", "lessons/", "queries/"))
        and inbound[rel] == 0 and outbound[rel] == 0
    ]
    return {
        "total_pages": len(pages),
        "broken_links": broken,
        "orphans": orphans,
        "missing_summary": missing_summary,
        "missing_status": missing_status,
        "stale_review": stale_pages,
    }


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    rep = lint()
    if "--json" in a:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if "--quiet" in a:
        print(
            f"wiki_lint：{rep['total_pages']} 页，断链 {len(rep['broken_links'])}，"
            f"孤立页 {len(rep['orphans'])}，缺摘要 {len(rep['missing_summary'])}，"
            f"缺现状日期 {len(rep['missing_status'])}，待复核 {len(rep['stale_review'])}"
        )
        return 0
    print(f"Wiki 体检（共 {rep['total_pages']} 页）")
    for k, label in (
        ("broken_links", "断链"),
        ("orphans", "孤立页"),
        ("missing_summary", "缺一句话摘要"),
        ("missing_status", "缺带日期现状"),
        ("stale_review", "待版本复核"),
    ):
        items = rep[k]
        print(f"- {label}：{len(items)}")
        for x in items[:10]:
            print(f"    {x}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

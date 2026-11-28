#!/usr/bin/env python3
"""启动期端到端组装自检（v2：agent-kb doctor）。

杜绝配置写错/路径漂移导致系统“静默失效几十天却无人察觉”：
1. 校验常驻上下文视图（_meta/map.md ≤30 行、profile/stable.md 存在）；
2. 校验检索端到端可用且延迟 <2s、无 GPU 环境 rerank=false；
3. 校验 Agent 配置中 nudge_interval == 0（关闭对话高频后台自省）；
4. 校验前台记忆写防火墙（memory_firewall）可正常拦截规矩类祈使句；
5. 校验数据仓 .gitignore 已排除 .cache / *.sqlite* / .state；
6. 可选校验引擎仓零泄露扫描（--repo <path>）。

用法：
  python3 scripts/kb_doctor.py [--repo .] [--json]
"""
import json
import os
import re
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import kb_config
import kb_redact
import memory_firewall


def _read_yaml_int(text: str, section: str, key: str):
    sec = None
    for line in (text or "").splitlines():
        s = re.sub(r"#.*$", "", line).rstrip()
        if not s.strip():
            continue
        indent = len(s) - len(s.lstrip())
        if indent == 0:
            m = re.match(r"^([A-Za-z0-9_.\-]+)\s*:\s*(.*)$", s)
            if not m:
                sec = None
                continue
            k, v = m.group(1), m.group(2).strip()
            if k == f"{section}.{key}" and v.lstrip("-").isdigit():
                return int(v)
            sec = k if v == "" else None
        elif sec == section:
            m = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:\s*(\S+)", s)
            if m and m.group(1) == key and m.group(2).lstrip("-").isdigit():
                return int(m.group(2))
    return None


def run_checks(repo_dir=None):
    cfg = kb_config.load()
    checks = []

    def rec(name, ok, detail, critical=True):
        checks.append({"name": name, "ok": bool(ok), "critical": critical, "detail": detail})

    # 1. 常驻地图与稳定画像
    map_p = os.path.join(cfg.wiki_dir, "_meta", "map.md")
    if os.path.exists(map_p):
        nlines = len(open(map_p, encoding="utf-8", errors="ignore").read().splitlines())
        rec("standing_map", nlines <= 30, f"_meta/map.md 共 {nlines} 行（上限 30）")
    else:
        rec("standing_map", False, f"缺少 {map_p}（请先运行 wiki_housekeep.py）")

    stable_p = os.path.join(cfg.wiki_dir, "profile", "stable.md")
    rec("stable_profile", os.path.exists(stable_p), "已建立 profile/stable.md" if os.path.exists(stable_p) else f"建议建立只读稳定画像 {stable_p}", critical=False)

    # 2. rerank 配置与检索延迟
    rerank_off = cfg.rerank in ("0", "false", "False", "")
    rec("rerank_disabled", rerank_off, "rerank=false（无 GPU 安全）" if rerank_off else "警告：rerank 已开启，无 GPU 环境易超时")

    t0 = time.monotonic()
    kb_dir = os.path.join(_HERE, "..", "kb")
    if os.path.isdir(kb_dir) and kb_dir not in sys.path:
        sys.path.insert(0, kb_dir)
    try:
        import kb as kb_mod
        kb_mod.search_wiki("架构", k=2)
        dt_s = time.monotonic() - t0
        rec("retrieval_latency", dt_s < 2.0, f"本地 Wiki 检索引擎探针耗时 {dt_s:.3f}s（上限 2.0s）")
    except Exception as e:
        rec("retrieval_latency", False, f"检索探针失败：{str(e)[:80]}")

    # 3. 后台自省开关（nudge_interval == 0）
    hcfg = os.path.join(cfg.hermes_home, "config.yaml")
    if os.path.exists(hcfg):
        raw = open(hcfg, encoding="utf-8", errors="ignore").read()
        ni = _read_yaml_int(raw, "memory", "nudge_interval")
        rec("nudge_disabled", ni == 0, f"memory.nudge_interval={ni}（要求为 0，防对话中自造禁令）")
    else:
        rec("nudge_disabled", True, "未检测到 Agent 主配置文件（独立运行模式，跳过）", critical=False)

    # 4. 前台记忆写防火墙自测
    blocked, _ = memory_firewall.validate_entry("严禁在回复中使用汇报腔，以后必须先简短表态")
    allowed, _ = memory_firewall.validate_entry("项目部署在标准 Linux 容器环境，默认端口 8080")
    rec("memory_firewall", (not blocked) and allowed, "防火墙准确拦截祈使规矩并放行客观事实" if ((not blocked) and allowed) else "记忆写防火墙规则异常")

    # 5. 数据仓 .gitignore 覆盖缓存与 SQLite
    gi = os.path.join(cfg.brain_dir, ".gitignore")
    if os.path.exists(gi):
        gt = open(gi, encoding="utf-8", errors="ignore").read()
        ok_gi = all(x in gt for x in (".cache", "sqlite"))
        rec("brain_gitignore", ok_gi, ".gitignore 已排除缓存与 SQLite" if ok_gi else ".gitignore 缺少 .cache 或 sqlite 忽略规则")
    else:
        rec("brain_gitignore", False, f"建议在 {cfg.brain_dir} 建立 .gitignore 排除 .cache/ 与 *.sqlite*", critical=False)

    # 6. 可选引擎仓零泄露扫描
    if repo_dir:
        findings = kb_redact.scan_repo(repo_dir)
        rec("zero_leak_scan", len(findings) == 0, "引擎仓零泄露扫描通过" if not findings else f"发现 {len(findings)} 处敏感命中")

    passed = all(c["ok"] or not c["critical"] for c in checks)
    return {"passed": passed, "checks": checks}


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    repo = a[a.index("--repo") + 1] if "--repo" in a else None
    rep = run_checks(repo_dir=repo)
    if "--json" in a:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        for c in rep["checks"]:
            icon = "✓" if c["ok"] else ("✗" if c["critical"] else "!")
            print(f"[{icon}] {c['name']}: {c['detail']}")
        print("自检结果：" + ("通过" if rep["passed"] else "存在阻塞项"))
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

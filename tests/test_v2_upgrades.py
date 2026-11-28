"""v2 核心架构升级全链路测试（脱敏门禁、原生热备、双时态、写防火墙、分区收敛、死信队列、技能冷归档、自检与无尘冒烟）。"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

import pytest

from conftest import LONG, REPO, claude_jsonl, hermes_db
from helpers import add_chunks


def test_tiered_redaction_preserves_sha_and_scans_external_denylist(kbenv):
    kr = kbenv.load("kb_redact")
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    sample = f"commit={sha} api_key=supersecret999 token=sk-abc12345678901234567890"
    out = kr.redact_secrets(sample)
    assert sha in out                                      # Level 1 保留 Git Commit SHA
    assert "supersecret999" not in out and "78901234567890" not in out

    # Level 2 扫描 + 仓外敏感词表
    repo_dir = kbenv.tmp / "fake-repo"
    (repo_dir / "docs").mkdir(parents=True)
    (repo_dir / "docs/a.md").write_text("host=192.168.1.99 key=prod.pem user=secret_alias\n", encoding="utf-8")
    deny = kbenv.tmp / "outside-denylist.txt"
    deny.write_text("# private terms outside repo\nsecret_alias\n", encoding="utf-8")
    hits = kr.scan_repo(str(repo_dir), denylist_path=str(deny))
    rules = {h[2] for h in hits}
    assert {"private_ipv4", "ssh_pem_key", "denylist"} <= rules


def test_remote_snapshot_native_wal_backup_and_watermark(kbenv):
    rs = kbenv.load_path("remote_snapshot", "tools/remote_snapshot.py")
    src = kbenv.tmp / "live.db"
    c = sqlite3.connect(src)
    c.execute("pragma journal_mode=WAL")
    c.execute("create table items(id integer primary key, val text)")
    c.execute("insert into items(val) values('v1')")
    c.commit()
    dst = kbenv.tmp / "snap/live.db"
    wm = str(dst) + ".watermark"
    assert rs.backup_sqlite(str(src), str(dst), wm) == "updated"
    assert rs.backup_sqlite(str(src), str(dst), wm) == "unchanged"     # 水位线未变跳过覆写
    c.execute("insert into items(val) values('v2')")
    c.commit()
    assert rs.backup_sqlite(str(src), str(dst), wm) == "updated"
    c.close()
    verify = sqlite3.connect(dst)
    assert verify.execute("select count(*) from items").fetchone()[0] == 2
    verify.close()


def test_kb_v2_sources_cron_echo_soft_rewrite_and_wiki_search(kbenv):
    # 1. Antigravity 官方 transcript_full.jsonl
    agy = kbenv.home / ".gemini/antigravity/brain/conv-111/.system_generated/logs/transcript_full.jsonl"
    agy.parent.mkdir(parents=True)
    agy.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"role": "user", "timestamp": "2026-11-20T01:00:00Z", "content": "<user_request>如何排查容器 OOM</user_request>"},
            {"role": "assistant", "timestamp": "2026-11-20T01:00:05Z", "content": "看 dmesg 与 cgroup 内存上限"},
        ]) + "\n",
        encoding="utf-8",
    )
    # 2. OpenCode SQLite
    odb = kbenv.home / ".local/share/opencode/opencode.db"
    odb.parent.mkdir(parents=True)
    oc = sqlite3.connect(odb)
    oc.execute("create table session(id text, directory text, time_updated real)")
    oc.execute("create table message(id text, session_id text, time_created real, data text)")
    oc.execute("create table part(id text, message_id text, data text)")
    oc.execute("insert into session values('ses_oc1', '/tmp/proj', 1763600000000)")
    oc.execute("insert into message values('m1', 'ses_oc1', 1763600000000, ?)", (json.dumps({"role": "user"}),))
    oc.execute("insert into message values('m2', 'ses_oc1', 1763600001000, ?)", (json.dumps({"role": "assistant"}),))
    oc.execute("insert into part values('p1', 'm1', ?)", (json.dumps({"type": "text", "text": "opencode 调试命令"}),))
    oc.execute("insert into part values('p2', 'm2', ?)", (json.dumps({"type": "text", "text": "执行 pytest 验证"}),))
    oc.commit()
    oc.close()
    # 3. Cron 回声拦截
    hermes_db(kbenv.home / ".hermes/state.db", {
        "cron_daily_001": ("chat", [("user", "自动播报"), ("assistant", "卡片内容")]),
        "real_chat_001": ("chat", [
            ("user", "[Cron delivery: 早报] 定时卡片"),
            ("assistant", "收到"),
            ("user", "真正的人类对话内容"),
            ("assistant", "正常回答"),
        ]),
    })
    # 4. JSONL 头部改写软重导
    cf = claude_jsonl(kbenv.home / ".claude/projects/p/rewrite1.jsonl", [("第一版旧问题", "第一版旧回答")])
    kb = kbenv.load("kb")
    kb.build()
    c = sqlite3.connect(kbenv.db)
    srcs = {r[0] for r in c.execute("select src from chunks")}
    assert {"tp-agy", "tp-opencode", "tp-hermes", "tp-claude"} <= srcs
    users = [r[0] for r in c.execute("select user from chunks where src='tp-hermes'")]
    assert users == ["真正的人类对话内容"]
    c.close()

    # 改写 JSONL 头部内容触发软归档，保留旧行不断链且默认 search 排除 superseded
    claude_jsonl(cf, [("压缩后的全新问题", "全新回答")])
    os.utime(cf, (time.time() + 10, time.time() + 10))
    kb.build()
    c = sqlite3.connect(kbenv.db)
    sup = c.execute("select count(*) from chunk_status where superseded=1").fetchone()[0]
    assert sup == 1
    c.close()
    assert not kb.search("第一版")
    assert kb.search("压缩后的全新问题")

    # 5. 轻量双时态内置 wiki 检索：默认过滤 ## 历史
    kbenv.write(
        "projects/acme.md",
        "# acme\n## 现状\n- 使用端口 9000\n## 历史\n- 早期使用已废弃端口 7777\n",
        base=kbenv.wiki,
    )
    assert kb.search_wiki("端口 9000", exclude_history=True)
    assert not kb.search_wiki("7777", exclude_history=True)


def test_stable_profile_readonly_guard_and_inline_housekeep(kbenv, capsys):
    kb = kbenv.load("kb")
    add_chunks(kb, [("tp-claude:s:1", "问" + LONG, LONG)])
    kbenv.write("profile/stable.md", "# 稳定事实\n- 核心配置不变\n", base=kbenv.wiki)
    wf = kbenv.load("wiki_feed")
    wf.feed("history", 10 ** 6)
    batch = capsys.readouterr().out.split("批次号：")[1].split("（")[0]

    # 若日常并入擅自修改 profile/stable.md，交卷必须被拒绝
    kbenv.write("profile/stable.md", "# 被意外改写\n", base=kbenv.wiki)
    kbenv.write("projects/p1.md", "# p1\n> 一句话：测试项目\n- 结论 ^[kb:tp-claude:s:1]\n", base=kbenv.wiki)
    kbenv.write(f"{batch}.log.md", "- 更新 projects/p1\n", base=kbenv.brain / "kb/batches")
    with pytest.raises(SystemExit) as e:
        wf.done(batch)
    assert e.value.code == 1
    assert "profile/stable.md" in capsys.readouterr().out

    # 还原 profile/stable.md 后交卷通过，并自动内联生成 index.md 与 _meta/map.md
    kbenv.write("profile/stable.md", "# 稳定事实\n- 核心配置不变\n", base=kbenv.wiki)
    wf.done(batch)
    assert (kbenv.wiki / "index.md").exists()
    assert (kbenv.wiki / "_meta/map.md").exists()
    assert "projects/p1" in (kbenv.wiki / "index.md").read_text(encoding="utf-8")


def test_consolidate_partitioned_ticks_and_dead_letter_queue(kbenv, capsys):
    kb = kbenv.load("kb")
    add_chunks(kb, [("tp-claude:s:0", "问", "答")])
    orig = (
        "---\ntitle: demo\n---\n# demo\n"
        "- 当前使用 `active-cmd` 启动服务，说明足够长 ^[kb:tp-claude:s:0]\n"
        "## 历史\n"
        "- 早期废弃命令 `old-cmd-1` `old-cmd-2` `old-cmd-3` 已经停用 ^[kb:tp-claude:s:0]\n"
    )
    kbenv.write("projects/demo.md", orig, base=kbenv.wiki)
    wc = kbenv.load("wiki_consolidate")
    wc.pick()
    gid = re.search(r"组号：(\S+)", capsys.readouterr().out).group(1)

    # 清理 ## 历史 中的 3 个废弃命令，只要保留有效区 `active-cmd` 即应通过分区校验
    cleaned = (
        "---\ntitle: demo\n---\n# demo\n"
        "## 现状\n- 截至 2026-10-08 当前使用 `active-cmd` 启动服务，说明足够长 ^[kb:tp-claude:s:0]\n"
        "## 历史\n- 早期旧命令已清理。\n"
    )
    open(f"{wc.STAGE}/{gid}/projects/demo.md", "w", encoding="utf-8").write(cleaned)
    wc.done(gid, check_only=True)
    assert "检查通过" in capsys.readouterr().out

    # 验证死信队列：连续 2 次失败直接 quarantined=1，不再无限重试
    c = wc.conn()
    wc.fail(c, gid, "超时1")
    assert not wc.is_quarantined(c, gid)
    wc.fail(c, gid, "超时2")
    assert wc.is_quarantined(c, gid)
    wc.unquarantine(gid)
    assert not wc.is_quarantined(c, gid)


def test_memory_firewall_and_lessons_v2_features(kbenv):
    mf = kbenv.load("memory_firewall")
    ok_bad, _ = mf.validate_entry("严禁在回复里用汇报腔，以后必须先简短表态")
    ok_good, _ = mf.validate_entry("测试服务默认监听 8080 端口")
    ok_dup, _ = mf.validate_entry("测试服务默认监听 8080 端口", existing_lines=["- 测试服务默认监听 8080 端口"])
    assert (ok_bad, ok_good, ok_dup) == (False, True, False)

    kl = kbenv.load("kb_lessons")
    pb = kl.load()
    # 1. 自由造域自动归一化至标准域「通用」；语气禁令被拦截
    res = kl.apply_ops(
        pb,
        [
            {"op": "ADD", "domain": "随便造的碎片域XYZ", "text": "上线前先跑健康检查确认端口监听", "scope_version": "app<=1.0", "basis": "user", "sources": ["tp-cli:s1:0"], "confirmed": True},
            {"op": "ADD", "domain": "运维", "text": "严禁使用汇报腔回复用户", "basis": "user", "sources": ["tp-cli:s1:1"]},
        ],
    )
    assert res[0][1] == "added" and res[1][1] == "rejected"
    lid = res[0][2]
    assert pb["lessons"][lid]["domain"] == "通用"
    kl.promote(pb, regressed=False)
    assert pb["lessons"][lid]["status"] == "stable"

    # 2. 版本变更触发 stale_review
    marked = kl.mark_stale_for_component(pb, "app", new_version="2.0")
    assert marked == [lid] and pb["lessons"][lid]["stale_review"] is True

    # 3. 高频注入但低有效归因率 → 自动降级淘汰
    for _ in range(15):
        kl.record_attribution(pb, lid, "neutral")
    decayed = dict(kl.decay(pb))
    assert decayed.get(lid) == "demoted" and pb["lessons"][lid]["status"] == "draft"


def test_skills_v2_pending_workflow_and_archive_stale(kbenv, capsys):
    kbenv.write(".hermes/skills/old-skill/SKILL.md", "---\nname: old-skill\ndescription: 旧技能\n---\n" + "line\n" * 160)
    old_p = kbenv.home / ".hermes/skills/old-skill/SKILL.md"
    os.utime(old_p, (time.time() - 90 * 86400, time.time() - 90 * 86400))
    sr = kbenv.load("skill_review_feed")
    # 无需虚假的 config.yaml write_approval 键即可归档 60 天未用技能
    moved = sr.archive_stale_skills(days=60, dry_run=False)
    assert len(moved) == 1 and moved[0][0] == "old-skill"
    assert (kbenv.home / ".hermes/skills/_archive/old-skill/SKILL.md").exists()


def test_recall_v2_entity_window_abstention_and_draft_exclusion(kbenv, monkeypatch):
    kbenv.write("projects/billing.md", "---\ntitle: Billing\nupdated: 2026-11-20\n---\n> 一句话：计费服务部署与重启步骤\n", base=kbenv.wiki)
    kbenv.write(
        "lessons/运维.md",
        "---\ntitle: 教训 · 运维\n---\n## 稳定\n- [L-11111111] 变更计费配置前先备份 👍2 👎0 ^[kb:tp-cli:s1:0]\n"
        "## 草稿（观察池，默认不注入对话）\n- [L-22222222] 草稿教训计费配置不能进对话 👍0 👎0 ^[kb:tp-cli:s1:1]\n",
        base=kbenv.wiki,
    )
    lg = kbenv.load_path("kb_recall_logic", "plugins/kb-recall/logic.py")
    seen_q = []

    def fake_query(text, cols):
        seen_q.append(text)
        if "闲聊" in text:
            return [{"file": "wiki/projects/billing.md", "score": 0.2}]   # 低于 MIN_SCORE 应被拒答
        return [
            {"file": "wiki/projects/billing.md", "score": 0.85},
            {"file": "wiki/lessons/运维.md", "score": 0.82},
        ]

    monkeypatch.setattr(lg, "_query", fake_query)
    # 1. 硬拒答阈值拦截低相关结果 → 零注入
    assert lg.recall("今天闲聊一下天气", platform="cli", session_id="S10") is None
    # 2. 命中项目页与稳定教训，草稿教训绝不注入
    out1 = lg.recall("计费服务配置怎么更新", platform="cli", session_id="S10")
    assert "L-11111111" in out1 and "L-22222222" not in out1
    # 3. 下一轮短句追问自动拼接上轮活跃实体 billing
    lg.recall("那怎么重启它？", platform="cli", session_id="S10")
    assert "billing" in seen_q[-1]


def test_eval_v2_three_metrics_and_lint_and_doctor_cleanroom(kbenv):
    # Eval v2 三指标
    ev = kbenv.load("kb_eval")
    items = [
        {"q": "正样本", "expect": ["wiki/projects/a.md"], "forbidden": ["wiki/_archive/"]},
        {"q": "纯闲聊负样本", "expect": []},
    ]
    summary, _ = ev.evaluate(items, searcher=lambda q, cols, k: ["wiki/projects/a.md"] if "正样本" in q else [])
    assert summary["pass@5"] == 1.0 and summary["fp_rate"] == 0.0 and summary["freshness_acc"] == 1.0

    # Lint 断链与孤立页
    kbenv.write("projects/a.md", "---\ntitle: A\n---\n> 一句话：项目A\n## 现状\n- 截至 2026-11-20 正常\n关联 [[entities/missing]]\n", base=kbenv.wiki)
    kbenv.write("projects/orphan.md", "# 孤立页\n", base=kbenv.wiki)
    rep = kbenv.load("wiki_lint").lint(str(kbenv.wiki))
    assert ("projects/a", "entities/missing") in rep["broken_links"]
    assert "projects/orphan" in rep["orphans"]

    # Clean-Room 端到端冒烟：全新随机用户 + 无网 + 零 QMD（sqlite 模式）→ doctor 全绿
    kbenv.write("profile/stable.md", "# 稳定事实\n- 合成环境\n", base=kbenv.wiki)
    kbenv.write(".gitignore", ".cache/\n*.sqlite*\n.state/\n", base=kbenv.brain)
    kbenv.write(".hermes/config.yaml", "memory:\n  nudge_interval: 0\n")
    kbenv.load("wiki_housekeep").housekeep(str(kbenv.wiki))
    doc = kbenv.load("kb_doctor").run_checks(repo_dir=REPO)
    assert doc["passed"], doc

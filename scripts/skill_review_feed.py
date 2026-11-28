#!/usr/bin/env python3
"""技能复盘与生命周期治理（v2：有进有出、防提示词肥胖）。

v2 核心修复：
1. 审批落地不再死绑主框架里不存在的 `write_approval` 假配置键（消除静默空跑 45 天）：
   默认将复盘候选输出到独立待审目录 `pending/skills/` 生成人工 Diff，由人工审阅后合入；
   （若配置显式设 `KB_REQUIRE_YAML_APPROVAL=1` 则仍校验 config.yaml 标记）；
2. 单技能硬预算检查：扫描超过 `skill_max_lines`（默认 150 行）的肥胖技能并提醒拆入 `references/`；
3. 常驻技能目录预算治理：超过 `active_skills_max`（默认 30 个）时列出最久未用清单；
4. 60 天零调用冷归档：`archive_stale_skills()` 将长期零使用技能安全移入 `skills/_archive/`，
   移出常驻 System Prompt 清单但保留按需找回能力。

用法：
  skill_review_feed.py [--date YYYY-MM-DD] [--max 5]
  skill_review_feed.py --done <批次号>
  skill_review_feed.py --archive-stale [--days 60] [--dry-run]
"""
import datetime as dt
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import kb_config
import kb_md

MIN_CMDS = 3
BUDGET = 24000
CORRECTION = re.compile(r"不对|错了|不是这样|搞错|别这样|还是不行|没用|不管用|wrong|incorrect|doesn'?t work", re.I)


def conn(cfg=None):
    cfg = cfg or kb_config.load()
    os.makedirs(os.path.dirname(cfg.db), exist_ok=True)
    c = sqlite3.connect(cfg.db)
    c.execute("create table if not exists skill_review(session text primary key, batch text, fed real, done real)")
    return c


def yaml_flag(text, section, key):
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
            k, v = m.group(1), m.group(2).strip().lower()
            if k == f"{section}.{key}":
                return v in ("true", "yes", "1", "on")
            sec = k if v == "" else None
        elif sec == section:
            m = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:\s*(\S+)", s)
            if m and m.group(1) == key:
                return m.group(2).lower() in ("true", "yes", "1", "on")
    return False


def approval_on(cfg=None):
    cfg = cfg or kb_config.load()
    p = os.path.join(cfg.hermes_home, "config.yaml")
    if not os.path.exists(p):
        return False, f"找不到 {p}"
    t = open(p, encoding="utf-8", errors="ignore").read()
    miss = [f"{s}.write_approval" for s in ("skills", "memory") if not yaml_flag(t, s, "write_approval")]
    return (not miss), ("已开启审批" if not miss else f"未开启 {' 和 '.join(miss)}")


def skills(cfg=None):
    cfg = cfg or kb_config.load()
    root = os.path.join(cfg.hermes_home, "skills")
    out = []
    for f in sorted(glob.glob(os.path.join(root, "**", "SKILL.md"), recursive=True)):
        if "/_archive/" in f.replace("\\", "/"):
            continue
        raw = open(f, encoding="utf-8", errors="ignore").read()
        fm, _ = kb_md.split_frontmatter(raw)
        name = fm.get("name") or os.path.basename(os.path.dirname(f))
        desc = fm.get("description") or ""
        nlines = raw.count("\n") + 1
        out.append((name, desc, f, nlines))
    return out


def stale_skills(c, sk_list, days=None):
    cfg = kb_config.load()
    days = int(days if days is not None else cfg.skill_archive_idle_days)
    cutoff_ts = time.time() - days * 86400
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    has_chunks = bool(c.execute("select 1 from sqlite_master where name='chunks'").fetchone())
    out = []
    for name, _, path, _ in sk_list:
        try:
            if os.path.getmtime(path) > cutoff_ts:
                continue
        except OSError:
            continue
        hit = None
        if has_chunks:
            hit = c.execute(
                "select 1 from chunks where date>=? and (instr(user, ?) or instr(reply, ?) or instr(cmds, ?)) limit 1",
                (since, name, name, name),
            ).fetchone()
        if not hit:
            out.append((name, path))
    return out


def archive_stale_skills(days=None, dry_run=False, cfg=None):
    """将连续超过 days 天零调用的技能目录冷归档至 skills/_archive/，控住常驻系统提示词体积。"""
    cfg = cfg or kb_config.load()
    c = conn(cfg)
    sk_list = skills(cfg)
    stale = stale_skills(c, sk_list, days=days)
    arch_root = os.path.join(cfg.hermes_home, "skills", "_archive")
    moved = []
    for name, skill_md in stale:
        sdir = os.path.dirname(skill_md)
        dst = os.path.join(arch_root, os.path.basename(sdir))
        if not dry_run:
            os.makedirs(arch_root, exist_ok=True)
            if os.path.exists(dst):
                dst = f"{dst}-{int(time.time())}"
            shutil.move(sdir, dst)
        moved.append((name, sdir, dst))
    return moved


def candidates(c, date):
    if not c.execute("select 1 from sqlite_master where name='chunks'").fetchone():
        return []
    rows = c.execute(
        f"select src, session, group_concat(id, ' '), count(*) from chunks "
        f"where date = ? and {kb_config.non_conversation_sql()} group by src, session order by min(ts)",
        (date,),
    ).fetchall()
    done_set = {r[0] for r in c.execute("select session from skill_review")}
    out = []
    for src, sess, ids, n in rows:
        key = f"{src}:{sess}"
        if key in done_set:
            continue
        chunks = c.execute("select id, user, reply, cmds from chunks where src=? and session=? order by seq", (src, sess)).fetchall()
        ncmd = sum(len(json.loads(x[3] or "[]")) for x in chunks)
        if ncmd < MIN_CMDS or any(CORRECTION.search(x[1] or "") for x in chunks):
            continue
        out.append((key, chunks, ncmd))
    return out


def feed(argv):
    cfg = kb_config.load()
    if os.environ.get("KB_REQUIRE_YAML_APPROVAL") == "1":
        ok, why = approval_on(cfg)
        if not ok:
            print(f"NO_TARGET：{why}。")
            print(json.dumps({"wakeAgent": False}))
            return 0
    date = argv[argv.index("--date") + 1] if "--date" in argv else (dt.date.today() - dt.timedelta(days=1)).isoformat()
    mx = int(argv[argv.index("--max") + 1]) if "--max" in argv else 5
    c = conn(cfg)
    cand = candidates(c, date)[:mx]
    if not cand:
        print(f"NO_TARGET：{date} 没有值得复盘的多步操作会话。")
        print(json.dumps({"wakeAgent": False}))
        return 0
    sk = skills(cfg)
    max_lines = int(cfg.skill_max_lines)
    max_active = int(cfg.active_skills_max)
    oversized = [(n, nl) for n, _, _, nl in sk if nl > max_lines]
    stale = [n for n, _ in stale_skills(c, sk)]
    batch = "s" + hashlib.sha1(",".join(k for k, _, _ in cand).encode()).hexdigest()[:9]
    os.makedirs(cfg.batch_dir, exist_ok=True)
    os.makedirs(cfg.pending_dir, exist_ok=True)
    lines = [
        f"# 技能复盘材料（批次 {batch}，{date}，{len(cand)} 个会话）",
        f"审批策略：严禁直接修改常驻技能；所有新增/修补草稿统一写入待审目录 `{cfg.pending_dir}`，人工确认后合入。",
        f"硬预算约束：单技能正文 ≤{max_lines} 行（长参考拆入 references/）；常驻技能总数上限 {max_active} 个（当前 {len(sk)} 个）。",
        "",
        "## 现有技能",
    ]
    lines += [f"- {n}（{nl} 行）：{d}" for n, d, _, nl in sk] or ["- （暂无技能）"]
    if oversized:
        lines += ["", f"## 超过 {max_lines} 行的技能（修补时必须等价精简）", "- " + "、".join(f"{n}({nl}行)" for n, nl in oversized)]
    if stale:
        lines += ["", f"## {cfg.skill_archive_idle_days} 天零调用技能（可运行 --archive-stale 冷归档）", "- " + "、".join(stale)]
    used = 0
    for key, chunks, ncmd in cand:
        lines += ["", f"## 会话 {key}（命令 {ncmd} 次）"]
        for cid, user, reply, cmds in chunks:
            block = f"[{cid}] 用户：{(user or '')[:800]}\n命令：{' | '.join(json.loads(cmds or '[]'))}\n助手：{(reply or '')[:1200]}"
            if used + len(block) > BUDGET:
                lines.append("（后面省略）")
                break
            lines.append(block)
            used += len(block)
    path = os.path.join(cfg.batch_dir, f"{batch}.md")
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    now = time.time()
    c.executemany(
        "insert into skill_review(session, batch, fed, done) values(?,?,?,null) "
        "on conflict(session) do update set batch=excluded.batch, fed=excluded.fed",
        [(k, batch, now) for k, _, _ in cand],
    )
    c.commit()
    print(f"批次号：{batch}（技能复盘，{len(cand)} 个会话）")
    print(f"材料文件：{path}")
    print(f"待审目录：{cfg.pending_dir}")
    print(f"记录文件：{os.path.join(cfg.batch_dir, batch + '.log.md')}")
    print(f"今天日期：{dt.date.today().isoformat()}")
    return 0


def done(batch):
    cfg = kb_config.load()
    rec = os.path.join(cfg.batch_dir, f"{batch}.log.md")
    text = open(rec, encoding="utf-8").read().strip() if os.path.exists(rec) else ""
    if not text:
        print(f"拒绝标记：缺少记录文件 {rec}。请写明提交到 {cfg.pending_dir} 的技能 Diff 或「无可做：原因」。")
        return 1
    c = conn(cfg)
    n = c.execute("update skill_review set done=? where batch=? and done is null", (time.time(), batch)).rowcount
    c.commit()
    pend = len(glob.glob(os.path.join(cfg.pending_dir, "**", "*"), recursive=True))
    os.makedirs(cfg.wiki_dir, exist_ok=True)
    with open(os.path.join(cfg.wiki_dir, "log.md"), "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(f"\n## [{dt.date.today().isoformat()}] skill-review | {batch}\n{text}\n")
    os.remove(rec)
    try:
        os.remove(os.path.join(cfg.batch_dir, f"{batch}.md"))
    except FileNotFoundError:
        pass
    print(f"已标记技能复盘批次 {batch}：{n} 个会话。待审目录现有 {pend} 项待确认。")
    return 0


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    if "--done" in a:
        return done(a[a.index("--done") + 1])
    if "--archive-stale" in a:
        days = int(a[a.index("--days") + 1]) if "--days" in a else None
        moved = archive_stale_skills(days=days, dry_run="--dry-run" in a)
        print(f"{'[预演] ' if '--dry-run' in a else ''}冷归档 {len(moved)} 个长期未用技能：" + ("、".join(m[0] for m in moved) or "无"))
        return 0
    return feed(a)


if __name__ == "__main__":
    sys.exit(main())

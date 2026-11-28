#!/usr/bin/env python3
"""知识库学习与并入送料及强验收（v2）。

v2 核心升级：
1. 长期稳定画像只读保护：领活时记录 `profile/stable.md` 指纹，交卷 `--done` 检测到被改直接拒收，
   要求改为向 `_meta/stable_proposals.md` 追加变更提案；
2. 交卷成功自动内联调用 `wiki_housekeep.housekeep()` 同步刷新 `index.md` / `_meta/map.md` / `log.md`，
   不再依赖独立每小时定时任务抢锁；
3. 保留 500 字漏读闸门、区间出处展开与违规后缀页名拦截。
"""
import datetime as dt
import fcntl
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_config

CFG = kb_config.load()
DB = CFG.db
BATCH_DIR = CFG.batch_dir
USER_MAX = 20000
SKIP = f"coalesce(user, '') not like 'The following is the Codex agent history%' and {kb_config.non_conversation_sql()}"
INJECTED = (
    "Base directory for this skill:",
    "# Instructions (read first)",
    "## Referenced chats with Codex:",
    "# MCP app context:",
    "# Update Config Skill",
)
INJECTED_NOTE = "（系统注入的技能/指令说明，已省略）"
MIN_SEG = 500
WIKI = CFG.wiki_dir
SEG_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*:[0-9A-Za-z_\-]+:r?\d+")
SUFFIX = re.compile(r"(规程|规范|铁律|准则|红线|守则)$")


def skip_ids(text):
    out = set()
    for line in (text or "").splitlines():
        if "无可记" in line:
            out.update(SEG_ID.findall(line))
    return out


def fed_len(user, reply):
    u = 20 if (user or "").lstrip().startswith(INJECTED) else min(len(user or ""), USER_MAX)
    return u + len(reply or "")


def cited_ids():
    txt = "".join(
        open(f, encoding="utf-8", errors="ignore").read()
        for d in ("projects", "entities", "concepts", "queries", "comparisons", "lessons", "profile", "me")
        for f in glob.glob(f"{WIKI}/{d}/**/*.md", recursive=True)
    )
    ids = set()
    for x in re.findall(r"kb:([^\]\s,]+)", txt):
        ids.add(x)
        m = re.match(r"(.*):(\d+)[-–~](\d+)$", x)
        if m:
            ids.update(f"{m[1]}:{i}" for i in range(int(m[2]), int(m[3]) + 1))
    return ids


def stable_profile_hash():
    p = os.path.join(WIKI, "profile", "stable.md")
    if not os.path.exists(p):
        return None
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def snapshot_batch_guards(batch):
    """记录领活时的已有页列表与 profile/stable.md 哈希，交卷时验收。"""
    os.makedirs(BATCH_DIR, exist_ok=True)
    pages = sorted(
        f[len(WIKI) + 1:-3]
        for d in ("concepts", "projects", "entities", "queries")
        for f in glob.glob(f"{WIKI}/{d}/*.md")
    )
    json.dump(pages, open(f"{BATCH_DIR}/{batch}.pages.json", "w", encoding="utf-8"), ensure_ascii=False)
    json.dump({"stable_sha": stable_profile_hash()}, open(f"{BATCH_DIR}/{batch}.guard.json", "w", encoding="utf-8"))


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute("create table if not exists hermes_read(id text primary key, batch text, fed real, done real)")
    c.execute("create table if not exists gap_read(id text primary key, batch text, fed real, done real)")
    c.execute("create table if not exists extracted(id text primary key, batch text, fed real, done real)")
    return c


def keep(s, n, tail):
    s = (s or "").strip()
    return s if len(s) <= n else s[:n - tail] + "\n…（中间省略）…\n" + s[-tail:]


def progress(c):
    if not c.execute("select 1 from sqlite_master where name='chunks'").fetchone():
        return 0, 0
    total = c.execute(f"select count(*) from chunks where src != 'page' and {SKIP}").fetchone()[0]
    done_n = c.execute(
        f"select count(*) from hermes_read h join chunks k on k.id = h.id where h.done is not null and {SKIP}"
    ).fetchone()[0]
    return done_n, total


def busy_batches(c):
    now = time.time()
    recent = {
        r[0]
        for tbl in ("hermes_read", "gap_read", "extracted")
        for r in c.execute(f"select distinct batch from {tbl} where done is null and fed > ?", (now - 1800,))
        if r[0]
    }
    return recent


def feed(mode="history", budget=24000):
    c = conn()
    if not c.execute("select 1 from sqlite_master where name='chunks'").fetchone():
        print("NO_MATERIAL：chunks 表不存在。")
        return
    busy = busy_batches(c)
    skip_b = ",".join(repr(x) for x in busy) or "''"
    where = f"k.src != 'page' and {SKIP} and k.id not in (select id from hermes_read where done is not null) and k.id not in (select id from extracted)"
    if mode == "new":
        since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
        where += f" and k.date >= '{since}'"
    rows = c.execute(
        f"select k.id, k.date, k.src, k.project, k.user, k.reply, k.cmds from chunks k "
        f"left join hermes_read h on h.id = k.id "
        f"where {where} and (h.batch is null or h.batch not in ({skip_b})) "
        f"order by k.ts, k.seq limit 200"
    ).fetchall()
    if not rows:
        print("NO_MATERIAL：没有未读对话。")
        return
    chosen, lines, used = [], [], 0
    for cid, date, src, proj, user, reply, cmds in rows:
        u = INJECTED_NOTE if (user or "").lstrip().startswith(INJECTED) else keep(user, USER_MAX, 5000)
        r = keep(reply, 12000, 4000)
        block = f"## [{cid}] {date} · {src} · {proj or '-'}\n用户：{u}\n助手：{r}\n"
        if chosen and used + len(block) > budget:
            break
        chosen.append(cid)
        lines.append(block)
        used += len(block)
    batch = hashlib.sha1(",".join(chosen).encode()).hexdigest()[:10]
    os.makedirs(BATCH_DIR, exist_ok=True)
    path = f"{BATCH_DIR}/{batch}.md"
    open(path, "w", encoding="utf-8").write(
        f"# 待整理对话材料（批次 {batch}，{len(chosen)} 段）\n\n" + "\n".join(lines)
    )
    now = time.time()
    c.executemany(
        "insert into hermes_read(id, batch, fed, done) values(?,?,?,null) "
        "on conflict(id) do update set batch=excluded.batch, fed=excluded.fed",
        [(i, batch, now) for i in chosen],
    )
    c.commit()
    snapshot_batch_guards(batch)
    print(f"批次号：{batch}（{len(chosen)} 段，约 {used} 字）")
    print(f"材料文件：{path}")
    print(f"记录文件：{BATCH_DIR}/{batch}.log.md")


def new_page_problems(batch):
    f = f"{BATCH_DIR}/{batch}.pages.json"
    if not os.path.exists(f):
        return []
    before = set(json.load(open(f, encoding="utf-8")))
    now = {
        g[len(WIKI) + 1:-3]
        for d in ("concepts", "projects", "entities", "queries")
        for g in glob.glob(f"{WIKI}/{d}/*.md")
    }
    homes = {
        re.sub(r"[-_\s]", "", os.path.basename(p).lower()): p
        for p in now
        if p.split("/")[0] in ("projects", "entities")
    }
    out = []
    for p in sorted(now - before):
        name = os.path.basename(p)
        if SUFFIX.search(name):
            out.append(f"{p}：页名不加「规程/规范/铁律/准则」这类后缀，用主题本身命名并优先并入已有页")
        k = re.sub(r"[-_\s]", "", name.lower())
        h = max((h for h in homes if len(h) >= 3 and k.startswith(h) and homes[h] != p), key=len, default=None)
        if p.startswith("concepts/") and h:
            out.append(f"{p}：属于 {homes[h]} 专属内容，请写进 {homes[h]}.md 的「做法与排障」，不单独开页")
    return out


def stable_profile_violated(batch):
    gf = f"{BATCH_DIR}/{batch}.guard.json"
    if not os.path.exists(gf):
        return False
    try:
        old_sha = json.load(open(gf, encoding="utf-8")).get("stable_sha")
    except (OSError, ValueError):
        return False
    cur_sha = stable_profile_hash()
    return old_sha is not None and cur_sha != old_sha


def done(batch):
    LOG = os.path.join(WIKI, "log.md")
    REC = f"{BATCH_DIR}/{batch}.log.md"
    log = open(LOG, encoding="utf-8").read() if os.path.exists(LOG) else ""
    rec = open(REC, encoding="utf-8").read().strip() if os.path.exists(REC) else None
    if rec is None and f"| {batch}" not in log:
        print(
            f"拒绝标记：没有找到这批的记录。请把记录写进 {REC}"
            f"（列出新建/更新的页面；无可记的段写 `- 无可记：段id（原因）`），再运行 --done。"
        )
        sys.exit(1)
    if stable_profile_violated(batch):
        print(
            "拒绝标记：日常并入严禁直接修改 profile/stable.md。"
            "请还原 profile/stable.md，把疑似长期变化追加到 _meta/stable_proposals.md 待人工确认，再运行 --done。"
        )
        sys.exit(1)
    c = conn()
    m = re.search(rf"^##[^\n]*\| {batch}\b.*?(?=^## |\Z)", log, re.S | re.M)
    table = {"g": "gap_read", "x": "extracted"}.get(batch[0], "hermes_read")
    skip = skip_ids(rec if rec is not None else (m.group(0) if m else ""))
    cited = cited_ids()
    rows = c.execute(
        f"select k.id, k.user, k.reply from {table} h join chunks k on k.id = h.id where h.batch=? and h.done is null",
        (batch,),
    ).fetchall()
    miss = [i for i, u, r in rows if fed_len(u, r) >= MIN_SEG and i not in cited and i not in skip]
    if miss:
        print(
            f"拒绝标记：这批里 {len(miss)} 段（每段 {MIN_SEG} 字以上）在知识页里还没有出处：{'、'.join(miss)}。\n"
            f"请补充出处 ^[kb:段id] 或在 {REC} 写明 `- 无可记：段id（原因）` 后再运行 --done。"
        )
        sys.exit(1)
    bad = new_page_problems(batch)
    if bad:
        print("拒绝标记：本批新开的页不合规矩：\n- " + "\n- ".join(bad))
        sys.exit(1)
    if rec is not None:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        body = re.sub(r"^#+[^\n]*\n", "", rec, count=1) if rec.startswith("#") else rec
        with open(LOG, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(f"\n## [{dt.date.today().isoformat()}] ingest | {batch}\n{body}\n")
        os.remove(REC)
    n = c.execute(f"update {table} set done=? where batch=? and done is null", (time.time(), batch)).rowcount
    if table == "extracted":
        c.execute(
            "insert into hermes_read(id, batch, fed, done) select id, batch, fed, done from extracted where batch=? "
            "on conflict(id) do update set batch=excluded.batch, done=excluded.done",
            (batch,),
        )
        c.execute("update extract_batches set merged=? where batch=?", (time.time(), batch))
    c.commit()
    for suf in (".md", ".pages.json", ".guard.json"):
        try:
            os.remove(f"{BATCH_DIR}/{batch}{suf}")
        except FileNotFoundError:
            pass
    # v2 内联刷新派生视图（index.md / _meta/map.md / log.md 轮转），无需独立每小时定时任务
    try:
        import wiki_housekeep
        wiki_housekeep.housekeep(WIKI)
    except Exception:
        pass
    try:
        import kb_lock
        kb_lock.release("merge")
    except Exception:
        pass
    d, total = progress(c)
    print(f"已标记批次 {batch}：{n} 段。进度：{d}/{total}")


def stats():
    d, total = progress(conn())
    print(f"已读 {d}/{total} 段对话（{d / max(total, 1):.1%}）")


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--done" in a:
        done(a[a.index("--done") + 1])
    elif "--stats" in a:
        stats()
    else:
        feed(
            a[a.index("--mode") + 1] if "--mode" in a else "history",
            int(a[a.index("--budget") + 1]) if "--budget" in a else 24000,
        )

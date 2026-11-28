#!/usr/bin/env python3
"""知识库反熵增收敛（v2）：碎页合并 + 超限大页物理拆分重构。

v2 核心修复（根治 Goodhart 死锁与僵尸重试）：
1. 分区反引号保留率校验：仅对原页「有效正文区」（现状、做法与排障、决定等，排除 `## 历史` / `## 已废弃` 区块）
   核算具体命令/路径/端口保留率（默认 ≥85% 且跨拆分后的子页合并计分子），清理历史废弃命令不再触发死锁；
2. 死信队列（Dead-Letter Queue）：连续 `MAX_FAILS=2` 次失败直接标记 `quarantined=1` 移出自动队列，
   杜绝 24 小时无限循环重试空烧 Token（支持 `--unquarantine <gid>` 人工解除）；
3. 暂存区起草 + 提交前核对原文件 SHA 防并发覆盖 + 提交后同步内联调用 `wiki_housekeep.housekeep()`。
"""
import collections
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_config
import kb_lock

CFG = kb_config.load()
W = CFG.wiki_dir
DB = CFG.db
STAGE = CFG.stage_dir
LOG = os.path.join(W, "log.md")
PLAN_FILE = os.environ.get("CONSOLIDATE_PLAN") or os.path.join(CFG.brain_dir, "kb", "consolidate_plan.json")
REC_BASE = os.environ.get("CONSOLIDATE_REC") or os.path.join(CFG.batch_dir, "consolidate")

MAX_PAGES = 8
BIG_BYTES = 40000
BIG_LINES = 400
MAX_BYTES = 42000
MAX_LINES = 450
MAX_SUBS = 6
MAX_TOTAL_RATIO = 1.25
MIN_KEEP_ACTIVE = 0.85          # v2：有效区（排除历史/已废弃）保留率门槛
MAX_LINE_CHARS = 1000
MAX_CITES_PER_LINE = 4
LEASE = 50 * 60
COMMIT_WAIT = 180
MAX_FAILS = 2                   # v2：连续 2 次失败进死信队列（不再无限 24h 重试）

KB_ID = re.compile(r"kb:([a-z][a-z0-9]*(?:-[a-z0-9]+)*:[0-9A-Za-z_\-]+:r?\d+)")
CITE = re.compile(r"\s*\^\[kb:[^\]]+\]")
TICK = re.compile(r"`([^`\n]{2,80})`")
PROC_SUFFIX = ("规程", "规范", "准则", "铁律")
HISTORY_HEAD = re.compile(r"^##\s*(?:历史|已废弃|过时|history|archived)\b", re.I)


def norm(s):
    return re.sub(r"[-_\s]", "", (s or "").lower())


def rec_path(gid):
    os.makedirs(os.path.dirname(REC_BASE), exist_ok=True)
    return f"{REC_BASE}-{gid}.log.md"


def strip_history_sections(text: str) -> str:
    """剥离 ## 历史 / ## 已废弃 区块，供分区反引号保留率校验使用。"""
    kept = []
    for sec in re.split(r"(?m)^(?=## )", text or ""):
        first = sec.splitlines()[0] if sec.strip() else ""
        if HISTORY_HEAD.match(first):
            continue
        kept.append(sec)
    return "".join(kept)


def inline_ids(text):
    out = set()
    for line in (text or "").split("\n"):
        ids = KB_ID.findall(line)
        if not ids:
            continue
        body = re.sub(r"[\s\-*#>|:：、，,。.()（）]", "", CITE.sub("", line))
        if len(body) >= 10:
            out |= set(ids)
    return out


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute(
        "create table if not exists wiki_consolidate("
        "gid text primary key, key text, pages text, home text, leased real default 0, "
        "done real default 0, result text, fails integer default 0, redo text, fail_ts real default 0, "
        "quarantined integer default 0)"
    )
    c.execute(
        "create table if not exists wiki_refine_runs("
        "ts real, page text, action text, before_bytes integer, after_bytes integer)"
    )
    for col_sql in (
        "alter table wiki_consolidate add column fails integer default 0",
        "alter table wiki_consolidate add column redo text",
        "alter table wiki_consolidate add column fail_ts real default 0",
        "alter table wiki_consolidate add column quarantined integer default 0",
    ):
        try:
            c.execute(col_sql)
        except sqlite3.OperationalError:
            pass
    return c


def procedure_page(path):
    base = (path or "").split("/")[-1]
    return any(base.endswith(s) for s in PROC_SUFFIX)


def homes():
    out = {}
    for d in ("projects", "entities"):
        for f in glob.glob(f"{W}/{d}/*.md"):
            n = os.path.basename(f)[:-3]
            out[norm(n)] = f"{d}/{n}"
    return out


def groups():
    hs = homes()
    g = collections.defaultdict(list)
    for f in sorted(glob.glob(f"{W}/concepts/*.md")):
        n = os.path.basename(f)[:-3]
        k = norm(n)
        best = max((h for h in hs if len(h) >= 3 and k.startswith(h)), key=len, default=None)
        if best:
            g["→" + hs[best]].append(f"concepts/{n}")
    out, seen = [], set()
    for key, pages in g.items():
        for i in range(0, len(pages), MAX_PAGES):
            chunk = pages[i:i + MAX_PAGES]
            gid = "g" + hashlib.sha1(("|".join(chunk)).encode()).hexdigest()[:8]
            out.append((gid, key, chunk, key[1:]))
            seen |= set(chunk)
    try:
        plan = json.load(open(PLAN_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        plan = []
    for grp in plan:
        pages = [p for p in grp.get("pages", []) if p not in seen and os.path.exists(f"{W}/{p}.md")]
        target = grp.get("target")
        if not target or not 1 <= len(pages) <= MAX_PAGES or pages == [target]:
            continue
        gid = "g" + hashlib.sha1(("|".join(pages)).encode()).hexdigest()[:8]
        home = None if procedure_page(target) else target
        out.append((gid, ("→" + target) if home else ("move:" + pages[0]), pages, home))
        seen |= set(pages)
    out.sort(key=lambda x: -len(x[2]))
    return out


def size(p):
    try:
        return os.path.getsize(f"{W}/{p}.md")
    except OSError:
        return 0


def fail(c, gid, why):
    """记一次失败；满 MAX_FAILS 次直接进入死信队列 quarantined=1，绝不无限重试空烧 Token。"""
    c.execute(
        "update wiki_consolidate set fails=coalesce(fails,0)+1, fail_ts=?, leased=0 where gid=?",
        (time.time(), gid),
    )
    row = c.execute("select fails from wiki_consolidate where gid=?", (gid,)).fetchone()
    if row and (row[0] or 0) >= MAX_FAILS:
        c.execute("update wiki_consolidate set quarantined=1 where gid=?", (gid,))
    c.commit()


def is_quarantined(c, gid):
    r = c.execute("select quarantined, fails from wiki_consolidate where gid=?", (gid,)).fetchone()
    return bool(r and (r[0] or (r[1] or 0) >= MAX_FAILS))


def unquarantine(gid):
    c = conn()
    n = c.execute("update wiki_consolidate set quarantined=0, fails=0, leased=0 where gid=?", (gid,)).rowcount
    c.commit()
    print(f"已从死信队列恢复：{gid}" if n else f"未找到组号：{gid}")


def ticks_substantive(text):
    out = set()
    for line in (text or "").split("\n"):
        items = TICK.findall(line)
        if not items:
            continue
        body = re.sub(r"[\s\-*#>|:：、，,。.()（）]", "", CITE.sub("", TICK.sub("", line)))
        if len(items) > 4 and len(body) < 8 * len(items):
            continue
        if re.search(r"旧快照里(还)?出现过|曾出现过的(命令|路径|配置)", line):
            continue
        out |= set(items)
    return out


def sha(p):
    try:
        return hashlib.sha1(open(f"{W}/{p}.md", "rb").read()).hexdigest()
    except OSError:
        return None


def stage(gid, pages):
    pages = list(pages) + [
        f"{os.path.dirname(x)}/{os.path.basename(f)[:-3]}" for x in pages for f in glob.glob(f"{W}/{x}-*.md")
    ]
    pages = list(dict.fromkeys(pages))
    S = f"{STAGE}/{gid}"
    shutil.rmtree(S, ignore_errors=True)
    os.makedirs(S, exist_ok=True)
    man = {}
    for p in pages:
        man[p] = sha(p)
        if man[p]:
            os.makedirs(os.path.dirname(f"{S}/{p}.md"), exist_ok=True)
            shutil.copy2(f"{W}/{p}.md", f"{S}/{p}.md")
            orig = f"{S}/.orig/{p}.md"
            os.makedirs(os.path.dirname(orig), exist_ok=True)
            shutil.copy2(f"{W}/{p}.md", orig)
    json.dump(man, open(f"{S}/.manifest.json", "w", encoding="utf-8"), ensure_ascii=False)
    return S


def claimed(c, now):
    out = set()
    for pages, home in c.execute(
        "select pages, home from wiki_consolidate where coalesce(done,0)=0 and leased>?", (now - LEASE,)
    ):
        out |= set(json.loads(pages)) | ({home} if home else set())
    return out


def pick(peek=False, force=False, job=None, prefer="small"):
    if peek:
        return _pick(peek, prefer)
    os.makedirs(STAGE, exist_ok=True)
    with open(f"{STAGE}/.pick.lock", "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        return _pick(peek, prefer)


def _pick(peek, prefer):
    c = conn()
    now = time.time()
    todo = []
    busy = set() if peek else claimed(c, now)
    for gid, key, pages, home in groups():
        r = c.execute("select leased, done, fails from wiki_consolidate where gid=?", (gid,)).fetchone()
        if r and r[1]:
            continue
        if not peek and r and r[0] and now - r[0] >= LEASE:
            fail(c, gid, "领走超时未交卷")
            shutil.rmtree(f"{STAGE}/{gid}", ignore_errors=True)
            r = (0, 0, 0)
        if r and r[0]:
            continue
        if is_quarantined(c, gid):
            continue
        if home and size(home) > MAX_BYTES:
            continue
        if any(size(x) > MAX_BYTES for x in pages):
            continue
        if busy & set(pages + ([home] if home else [])):
            continue
        todo.append((gid, key, pages, home))
    bigs = [b for b in big_pages(c, now) if b[0] not in busy]
    if peek:
        print(
            f"还剩 {len(todo)} 组、{sum(len(t[2]) for t in todo)} 页待收敛；"
            f"concepts/ 现有 {len(glob.glob(W + '/concepts/*.md'))} 页；待重整大页 {len(bigs)} 个"
        )
        for gid, key, pages, home in todo[:10]:
            print(f"  {gid} {key} {len(pages)} 页 → {home or '目标主题页'}")
        for p, b, l in bigs[:5]:
            print(f"  大页 {p}（{b} 字节、{l} 行）")
        qrows = c.execute(
            "select gid, key, fails from wiki_consolidate where (coalesce(quarantined,0)=1 or coalesce(fails,0)>=?) and coalesce(done,0)=0",
            (MAX_FAILS,),
        ).fetchall()
        if qrows:
            print(f"  死信队列（需人工处理，共 {len(qrows)} 个）：" + "、".join(f"{g}({k})" for g, k, _ in qrows[:8]))
        return
    really_big = [b for b in bigs if b[1] > BIG_BYTES or b[2] > BIG_LINES]
    small_big = [b for b in bigs if not (b[1] > BIG_BYTES or b[2] > BIG_LINES)]
    order = {"big": ["big", "group", "fill"], "light": ["fill"]}.get(prefer, ["group", "fill", "big"])
    for kind in order:
        if kind == "big" and really_big:
            return pick_big(c, now, really_big[0])
        if kind == "fill" and small_big:
            return pick_big(c, now, small_big[0])
        if kind == "group" and todo:
            break
    else:
        print("NO_TARGET：目前没有可领的整理任务。")
        print(json.dumps({"wakeAgent": False}))
        return
    gid, key, pages, home = todo[0]
    c.execute(
        "insert into wiki_consolidate(gid, key, pages, home, leased) values(?,?,?,?,?) "
        "on conflict(gid) do update set leased=excluded.leased",
        (gid, key, json.dumps(pages, ensure_ascii=False), home, now),
    )
    c.commit()
    S = stage(gid, pages + ([home] if home else []))
    print(f"组号：{gid}（{len(pages)} 页并进 {home or '主题页'}）")
    print(f"暂存目录：{S}")
    print(f"记录文件：{rec_path(gid)}")


def big_pages(c, now):
    out, rest = [], []
    members = set()
    for gid, key, pages, home in groups():
        r = c.execute("select done from wiki_consolidate where gid=?", (gid,)).fetchone()
        if not (r and r[0]):
            members |= set(pages)
    allp = {
        f"{d}/{os.path.basename(f)[:-3]}"
        for d in ("projects", "entities", "concepts")
        for f in glob.glob(f"{W}/{d}/*.md")
    }
    for d in ("projects", "entities", "concepts"):
        for f in glob.glob(f"{W}/{d}/*.md"):
            p = f"{d}/{os.path.basename(f)[:-3]}"
            is_sub = any(p.startswith(n + "-") for n in allp if n != p)
            text = open(f, encoding="utf-8").read()
            b = os.path.getsize(f)
            l = text.count("\n")
            big = b > BIG_BYTES or l > BIG_LINES
            undated = (
                d in ("projects", "entities")
                and not is_sub
                and p not in members
                and not (re.search(r"^## 现状", text, re.M) and re.search(r"截至 ?\d{4}-\d{2}-\d{2}", text))
            )
            if not big and not undated:
                continue
            bg = "big-" + hashlib.sha1(p.encode()).hexdigest()[:8]
            r = c.execute("select leased, done from wiki_consolidate where gid=?", (bg,)).fetchone()
            if r and (now - (r[1] or 0) < 7 * 86400 or now - r[0] < LEASE) or is_quarantined(c, bg):
                continue
            (out if big else rest).append((p, b, l))
    return sorted(out, key=lambda x: -x[1]) + sorted(rest, key=lambda x: -x[1])


def pick_big(c, now, big):
    p, b, l = big
    gid = "big-" + hashlib.sha1(p.encode()).hexdigest()[:8]
    b = os.path.getsize(f"{W}/{p}.md")
    l = open(f"{W}/{p}.md", encoding="utf-8").read().count("\n")
    r = c.execute("select leased, done, fails from wiki_consolidate where gid=?", (gid,)).fetchone()
    if r and r[0] and not r[1]:
        fail(c, gid, "上次领走超时未交卷")
        shutil.rmtree(f"{STAGE}/{gid}", ignore_errors=True)
    snap = f"_archive/snapshots/{os.path.basename(p)}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    c.execute(
        "insert into wiki_consolidate(gid, key, pages, home, leased, done, result) values(?,?,?,?,?,0,null) "
        "on conflict(gid) do update set leased=excluded.leased, pages=excluded.pages, done=0",
        (gid, "big", json.dumps([p, snap], ensure_ascii=False), p, now),
    )
    c.commit()
    S = stage(gid, [p])
    open(f"{S}/.snapshot_rel", "w", encoding="utf-8").write(snap)
    print(f"任务类型：重整大页\n组号：{gid}\n目标页：{p}.md（{b} 字节、{l} 行）")
    print(f"暂存目录：{S}")
    print(f"记录文件：{rec_path(gid)}")


def commit(c, gid, S, writes, archive=(), links=(), snapshot=None):
    man = json.load(open(f"{S}/.manifest.json", encoding="utf-8"))
    end = time.time() + COMMIT_WAIT
    while True:
        ok, prev = kb_lock.acquire(f"commit-{gid}", pid=str(os.getpid()), work=f"提交整理 {gid}")
        if ok:
            break
        if time.time() > end:
            print(f"没收尾：知识库仍被占（{kb_lock.describe(prev)}）")
            sys.exit(1)
        time.sleep(15)
    try:
        changed = [p for p, h in man.items() if sha(p) != h]
        changed += [p for p in writes if p not in man and os.path.exists(f"{W}/{p}.md")]
        if changed:
            c.execute("update wiki_consolidate set leased=0 where gid=?", (gid,))
            c.commit()
            shutil.rmtree(S, ignore_errors=True)
            print(f"作废：起草期间 {'、'.join(changed[:5])} 被修改，请直接结束。")
            sys.exit(2)
        if snapshot:
            rel, src = snapshot
            os.makedirs(os.path.dirname(f"{W}/{rel}"), exist_ok=True)
            shutil.copy2(src, f"{W}/{rel}")
        for p in writes:
            os.makedirs(os.path.dirname(f"{W}/{p}.md"), exist_ok=True)
            tmp = f"{W}/{p}.md.tmp"
            shutil.copy2(f"{S}/{p}.md", tmp)
            os.replace(tmp, f"{W}/{p}.md")
        os.makedirs(f"{W}/_archive/merged", exist_ok=True)
        for p in archive:
            if os.path.exists(f"{W}/{p}.md"):
                shutil.move(f"{W}/{p}.md", f"{W}/_archive/merged/{p.split('/', 1)[1]}.md")
        n = sum(rewrite_links(o, nw) for o, nw in links)
    finally:
        kb_lock.release(f"commit-{gid}")
    shutil.rmtree(S, ignore_errors=True)
    return n


def cite_dates(ids):
    ids = list(ids)
    if not ids:
        return {}
    k = sqlite3.connect(DB)
    out = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        out.update(k.execute(f"select id, date from chunks where id in ({','.join('?' * len(part))})", part).fetchall())
    return out


def no_stage(gid):
    print(f"作废：{gid} 的暂存区已不在。")
    sys.exit(2)


def done_big(c, gid, pages, check_only=False):
    p, snap = pages
    S = f"{STAGE}/{gid}"
    if not os.path.exists(f"{S}/.manifest.json"):
        no_stage(gid)
    subs = sorted(f[len(S) + 1:-3] for f in glob.glob(f"{S}/{p}-*.md"))
    new = open(f"{S}/{p}.md", encoding="utf-8").read()
    alltext = new + "".join(open(f"{S}/{s}.md", encoding="utf-8").read() for s in subs)
    orig = f"{S}/.orig/{p}.md"
    old_path = orig if os.path.exists(orig) else f"{W}/{snap}"
    oldtext = open(old_path, encoding="utf-8").read()
    old_ids = set(KB_ID.findall(oldtext))
    kept = old_ids & set(KB_ID.findall(alltext))
    lines = new.split("\n")
    nb = len(new.encode())
    problems = []

    for s in [p] + subs:
        t = open(f"{S}/{s}.md", encoding="utf-8").read()
        n_l, n_b = t.count("\n") + 1, len(t.encode())
        if n_l > MAX_LINES or n_b > MAX_BYTES:
            problems.append(f"{s}：{n_l} 行、{n_b} 字节，超过上限；请按主题拆分到子页 {p}-主题.md")

    total, cap = len(alltext.encode()), max(MAX_BYTES, int(MAX_TOTAL_RATIO * len(oldtext.encode())))
    if total > cap:
        problems.append(f"本页加子页共 {total} 字节，超过上限 {cap} 字节")

    numbered = [x for x in subs if re.search(r"-\d+$", x)]
    if numbered or len(subs) > MAX_SUBS:
        problems.append(f"子页数量或命名不合规：{len(subs)} 个（禁止按编号切块）")

    # v2 分区反引号保留率校验：只考核有效正文区（排除 ## 历史 / ## 已废弃），跨子页合并统计分子
    bo = ticks_substantive(strip_history_sections(oldtext))
    bn = ticks_substantive(alltext)
    if bo and len(bo & bn) < MIN_KEEP_ACTIVE * len(bo):
        miss = sorted(bo - bn)
        problems.append(
            f"有效区 {len(bo)} 个具体项（反引号内的命令/路径/端口）只保留了 {len(bo & bn)} 个，"
            f"需至少保留 {MIN_KEEP_ACTIVE:.0%}（可拆入子页；已废弃项在 ## 历史 中清理不受限），缺：{'、'.join(miss[:10])}"
        )

    long_ = [i + 1 for i, l in enumerate(lines) if len(CITE.sub("", l)) > MAX_LINE_CHARS]
    if long_:
        problems.append(f"第 {', '.join(map(str, long_[:5]))} 行过长（超过 {MAX_LINE_CHARS} 字）")
    piled = [i + 1 for i, l in enumerate(lines) if len(KB_ID.findall(l)) > MAX_CITES_PER_LINE]
    if piled:
        problems.append(f"第 {', '.join(map(str, piled[:5]))} 行出处超过 {MAX_CITES_PER_LINE} 个")

    m = re.search(r"^## 现状\s*\n(.*?)(?=^## |\Z)", new, re.M | re.S)
    if not m:
        problems.append("缺「## 现状」一节")
    else:
        bullets = [l for l in m.group(1).split("\n") if l.lstrip().startswith(("-", "*"))]
        bad = [l.strip()[:30] for l in bullets if not re.search(r"截至 ?\d{4}-\d{2}-\d{2}", l) or not KB_ID.search(l)]
        if not bullets:
            problems.append("「现状」一节为空")
        elif bad:
            problems.append(f"「现状」有 {len(bad)} 条缺「截至 YYYY-MM-DD」或出处，例如：{bad[0]}…")
        dates = cite_dates({i for l in bullets for i in KB_ID.findall(l)})
        wrong = []
        for l in bullets:
            m2 = re.search(r"截至 ?(\d{4}-\d{2}-\d{2})", l)
            ds = [dates[i] for i in KB_ID.findall(l) if dates.get(i)]
            if m2 and ds and m2.group(1) > max(ds):
                wrong.append(f"「截至 {m2.group(1)}」应为「截至 {max(ds)}」")
        if wrong:
            problems.append("「现状」截至日期晚于出处日期：" + "；".join(wrong[:5]))

    if problems:
        print("没收尾，先改好：\n- " + "\n- ".join(problems))
        sys.exit(1)
    if check_only:
        print("检查通过（只检查，没有提交）。运行 --done 提交。")
        return
    commit(c, gid, S, [p] + subs, snapshot=(snap, orig))
    c.execute("update wiki_consolidate set redo=null, quarantined=0, fails=0, done=?, result=? where gid=?", (time.time(), p, gid))
    sb = os.path.getsize(f"{W}/{snap}")
    c.execute("insert into wiki_refine_runs values(?,?,?,?,?)", (time.time(), p, "restructure", sb, nb))
    c.commit()
    with open(LOG, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(f"\n## [{time.strftime('%Y-%m-%d')}] restructure | {p}\n- {sb} → {nb} 字节，保留出处 {len(kept)}/{len(old_ids)}，快照 {snap}\n")
    try:
        import wiki_housekeep
        wiki_housekeep.housekeep(W)
    except Exception:
        pass
    print(f"完成：{p} 重整 {sb} → {nb} 字节、{len(lines)} 行；有效具体项保留 {len(bo & bn)}/{len(bo)}。")


def rewrite_links(old, new):
    oname = old.split("/", 1)[1]
    pat = re.compile(r"\[\[(?:" + re.escape(old) + "|" + re.escape(oname) + r")(\|[^\]]*)?\]\]")
    n = 0
    for f in glob.glob(f"{W}/**/*.md", recursive=True):
        if "/_archive/" in f:
            continue
        s = open(f, encoding="utf-8").read()
        t, k = pat.subn(lambda m: f"[[{new}{m.group(1) or ''}]]", s)
        if k:
            open(f, "w", encoding="utf-8").write(t)
            n += k
    return n


def done(gid, check_only=False):
    c = conn()
    r = c.execute("select key, pages, home from wiki_consolidate where gid=?", (gid,)).fetchone()
    if not r:
        sys.exit(f"没有这个组号：{gid}")
    key, pages, home = r[0], json.loads(r[1]), r[2]
    if key == "big":
        return done_big(c, gid, pages, check_only)
    REC = rec_path(gid)
    text = open(REC, encoding="utf-8").read() if os.path.exists(REC) else ""
    pairs = re.findall(
        r"并入\s*\[*\s*((?:concepts|entities|projects)/[^\]>]+?)(?:\.md)?\s*\]*\s*(?:->|→)\s*\[*\s*((?:concepts|entities|projects|queries)/[^\]>]+?)(?:\.md)?\s*\]*\s*$",
        text,
        re.M,
    )
    if not pairs:
        sys.exit(f"记录文件 {REC} 缺少「并入 concepts/旧页 -> 目录/新页」格式行。")
    S = f"{STAGE}/{gid}"
    if not os.path.exists(f"{S}/.manifest.json"):
        no_stage(gid)
    problems, moved = [], []
    for old, new in pairs:
        of, nf = f"{W}/{old}.md", f"{S}/{new}.md"
        if old == new:
            continue
        if old not in pages:
            problems.append(f"{old}：不属于本组 {gid}")
            continue
        if procedure_page(old) and str(new).startswith("concepts/"):
            problems.append(f"{old} → {new}：做法页应并回所属项目/实体页")
            continue
        if not os.path.exists(of) or not os.path.exists(nf):
            problems.append(f"{old} → {new}：源文件或目标文件缺失")
            continue
        lost = set(KB_ID.findall(open(of, encoding="utf-8").read())) - inline_ids(open(nf, encoding="utf-8").read())
        if lost:
            problems.append(f"{old} → {new}：正文缺 {len(lost)} 个内联出处")
        moved.append((old, new))
    targets_ = sorted({n for _, n in moved})
    subs = sorted({f[len(S) + 1:-3] for t in targets_ for f in glob.glob(f"{S}/{t}-*.md")})
    for t in targets_ + subs:
        if os.path.exists(f"{S}/{t}.md"):
            tx = open(f"{S}/{t}.md", encoding="utf-8").read()
            if tx.count("\n") + 1 > MAX_LINES or len(tx.encode()) > MAX_BYTES:
                problems.append(f"{t}：合并后超上限，请按主题拆分")
    if problems:
        print("没收尾，先补齐：\n- " + "\n- ".join(problems))
        sys.exit(1)
    if check_only:
        print("检查通过（只检查，没有提交）。运行 --done 提交。")
        return
    sizes = [(old, size(old), os.path.getsize(f"{S}/{new}.md")) for old, new in moved]
    links = commit(c, gid, S, targets_ + subs, archive=[o for o, _ in moved], links=moved)
    for old, sb, sa in sizes:
        c.execute("insert into wiki_refine_runs values(?,?,?,?,?)", (time.time(), old, "merged", sb, sa))
    c.execute("update wiki_consolidate set done=?, quarantined=0, fails=0, result=? where gid=?", (time.time(), ", ".join(targets_), gid))
    c.commit()
    with open(LOG, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(f"\n## [{time.strftime('%Y-%m-%d')}] consolidate | {gid} {key.lstrip('→')}\n" + "".join(f"- 并入 {o} → {n}\n" for o, n in moved))
    try:
        import wiki_housekeep
        wiki_housekeep.housekeep(W)
    except Exception:
        pass
    print(f"完成：{len(moved)} 页并进 {', '.join(targets_)}；更新 {links} 处双链。")


USAGE = """用法：
  wiki_consolidate.py                      领一组活
  wiki_consolidate.py --check 组号           只校验不提交
  wiki_consolidate.py --done 组号            校验并原子提交
  wiki_consolidate.py --peek                 查看队列与死信队列
  wiki_consolidate.py --unquarantine 组号    人工解除死信隔离"""

if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) == 2 and a[0] == "--done":
        done(a[1])
    elif len(a) == 2 and a[0] == "--check":
        done(a[1], check_only=True)
    elif len(a) == 2 and a[0] == "--unquarantine":
        unquarantine(a[1])
    elif a == ["--peek"]:
        pick(peek=True)
    elif not a:
        pick()
    else:
        print(USAGE)
        sys.exit(2)

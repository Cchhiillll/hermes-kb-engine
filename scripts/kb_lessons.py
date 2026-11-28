#!/usr/bin/env python3
"""学习闭环 · 教训手册（v2，融合 ACE 增量 Playbook + 受控域 + 四元组防僵化 + 有效归因淘汰）。

v2 核心升级：
1. 受控域治理：默认强制归一化到标准顶层域枚举（KB_LESSONS_DOMAINS）或已存在的 Wiki 实体/项目 slug，
   彻底消除自由造域名导致的百域碎片爆炸（设置 KB_LESSONS_DOMAINS=* 可放开）；
2. 四元组结构契约：每条教训支持 trigger / action / scope_version / evidence；
   当对应组件版本变更时，mark_stale_for_component() 自动标为 stale_review 防规则僵化；
3. 前台安全边界：草稿态默认不注入对话（由 kb-recall 过滤），仅 stable 参与召回；
   同时集成 memory_firewall 拦截说话语气/自我检讨类祈使规矩；
4. 有效归因率淘汰：新增 injected 计数与显式因果归因接口 record_attribution()；
   累计注入 ≥15 次且有效 <2 次的高频背景噪音自动降级/退役；时间衰减仅作用于无绑定实体的泛策略；
5. CLI 无参默认运行 maintain（修复旧版默认 stats 导致 cron 空转的缺陷）。
"""
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import kb_config
import memory_firewall

GENERATOR = "hermes-kb/kb_lessons"
SEG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*:[0-9A-Za-z_\-]+:r?\d+$")
SIM_SAME, SIM_CONFLICT = 0.8, 0.5
NEG = re.compile(r"不要|别|禁止|不能|不可|切勿|避免|不应|don'?t|never|avoid|\bnot\b", re.I)
CORRECTION = re.compile(r"不对|错了|不是这样|搞错|说错|别这样|不要这样|还是不行|不行|没用|不管用|你又|wrong|incorrect|that'?s not|doesn'?t work", re.I)
POSITIVE = re.compile(r"对的|没错|可以了|好了|搞定|成功了|解决了|谢谢|有用|管用|works|thanks|perfect|great", re.I)
DRAFT_TTL_DAYS = 90
NOISE_MIN_INJECTED = 15
NOISE_MAX_HELPFUL = 1
REPLY_WAIT = 600
REPLY_GIVEUP = 86400


def _cfg():
    return kb_config.load()


def paths():
    c = _cfg()
    d = os.path.join(c.wiki_dir, "lessons")
    return d, os.path.join(d, "_playbook.json"), os.path.join(c.brain_dir, "kb", "lessons_pending.jsonl")


def today(now=None):
    return dt.date.fromtimestamp(now or time.time()).isoformat()


def toks(s):
    s = (s or "").lower()
    out = set(re.findall(r"[a-z0-9_./\-]{2,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        out.update(run[i:i + 2] for i in range(max(len(run) - 1, 1)))
    return out


def jaccard(a, b):
    ta, tb = toks(a), toks(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def slug(domain):
    s = re.sub(r"[\\/:*?\"<>|\s]+", "-", (domain or "").strip()).strip("-.")
    return s[:40] or "通用"


def _known_entity_slugs():
    w = _cfg().wiki_dir
    out = set()
    for d in ("projects", "entities"):
        for f in glob.glob(os.path.join(w, d, "*.md")):
            out.add(os.path.basename(f)[:-3].lower())
    return out


def normalize_domain(raw_domain: str) -> str:
    """受控域归一化：优先命中标准域或已有 Wiki 实体 slug；不在白名单中时回落到「通用」。"""
    d = str(raw_domain or "通用").strip()[:40] or "通用"
    spec = (_cfg().lessons_domains or "").strip()
    if spec == "*":
        return d
    allowed = [x.strip() for x in spec.split(",") if x.strip()]
    if not allowed:
        return d
    low_map = {x.lower(): x for x in allowed}
    if d.lower() in low_map:
        return low_map[d.lower()]
    entities = _known_entity_slugs()
    if d.lower() in entities:
        return d
    # 前缀/包含匹配标准域（如 "nginx-配置" 若 nginx 是实体页直接归入 nginx）
    for ent in sorted(entities, key=len, reverse=True):
        if len(ent) >= 3 and d.lower().startswith(ent):
            return ent
    return allowed[0]


def load(path=None):
    path = path or paths()[1]
    try:
        pb = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        pb = {}
    pb.setdefault("version", 2)
    pb.setdefault("lessons", {})
    pb.setdefault("cursor", 0)
    return pb


def save(pb, path=None):
    path = path or paths()[1]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(pb, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def active(pb, domain=None):
    return [l for l in pb["lessons"].values() if l["status"] != "retired" and (domain is None or l["domain"] == domain)]


def sessions_of(sources):
    return {s.rsplit(":", 1)[0] for s in sources}


def _hist(l, now, op, note=""):
    l.setdefault("history", []).append({"date": today(now), "op": op, "note": note[:200]})
    l["history"] = l["history"][-10:]


def _basis(b):
    if isinstance(b, str):
        b = [b]
    return sorted({x for x in (b or []) if x in ("user", "output", "agent")}) or ["agent"]


def apply_ops(pb, ops, now=None):
    now = now or time.time()
    out = []
    for op in ops:
        kind = str(op.get("op", "")).upper()
        try:
            out.append((kind,) + {"ADD": _add, "UPDATE": _update, "REMOVE": _remove}[kind](pb, op, now))
        except KeyError:
            out.append((kind, "rejected", "不认识的操作"))
    return out


def _check_sources(op):
    src = [s for s in (op.get("sources") or op.get("seg") or []) if isinstance(s, str) and SEG.match(s)]
    return sorted(set(src))


def _add(pb, op, now):
    text = re.sub(r"\s+", " ", str(op.get("text") or "")).strip()
    src = _check_sources(op)
    if len(text) < 6:
        return "rejected", "教训太短或为空"
    if not src:
        return "rejected", "没有有效出处（sources 需填段 id）"
    if memory_firewall.IMPERATIVE_RULE.search(text):
        return "rejected", "拦截：禁止将说话语气或自我检讨规矩写入教训库"
    domain = normalize_domain(op.get("domain"))
    basis = _basis(op.get("basis"))
    best, sim = None, 0.0
    for l in active(pb, domain):
        s = jaccard(text, l["text"])
        if s > sim:
            best, sim = l, s
    if best and sim >= SIM_SAME:
        best["sources"] = sorted(set(best["sources"]) | set(src))
        best["basis"] = sorted(set(best["basis"]) | set(basis))
        best["confirmed"] = bool(best.get("confirmed") or op.get("confirmed"))
        if op.get("scope_version"):
            best["scope_version"] = str(op["scope_version"]).strip()
        best["updated"] = today(now)
        _hist(best, now, "merge", f"合并相似条目（{sim:.2f}）")
        return "merged", best["id"]
    lid = "L-" + hashlib.sha1(f"{domain}\x00{text}".encode()).hexdigest()[:8]
    if lid in pb["lessons"]:
        old = pb["lessons"][lid]
        if old["status"] == "retired":
            return "rejected", f"与已退役条目 {lid} 重复（{old.get('retired_reason', '')}）"
        return "merged", lid
    l = {
        "id": lid,
        "domain": domain,
        "text": text,
        "trigger": str(op.get("trigger") or "").strip(),
        "action": str(op.get("action") or "").strip(),
        "scope_version": str(op.get("scope_version") or "").strip(),
        "stale_review": False,
        "status": "draft",
        "basis": basis,
        "sources": src,
        "confirmed": bool(op.get("confirmed")),
        "injected": 0,
        "helpful": 0,
        "harmful": 0,
        "created": today(now),
        "updated": today(now),
        "last_used": "",
        "conflict_with": [],
    }
    if best and sim >= SIM_CONFLICT and bool(NEG.search(text)) != bool(NEG.search(best["text"])):
        l["conflict_with"] = [best["id"]]
        best.setdefault("conflict_with", []).append(lid)
        _hist(best, now, "conflict", f"与 {lid} 说法相反")
    _hist(l, now, "add")
    pb["lessons"][lid] = l
    _cap(pb, domain, now)
    return ("conflict" if l["conflict_with"] else "added"), lid


def _cap(pb, domain, now):
    mx = int(os.environ.get("KB_LESSONS_MAX") or _cfg().lessons_max or 50)
    act = active(pb, domain)
    drafts = sorted(
        (l for l in act if l["status"] == "draft"),
        key=lambda l: (l["helpful"] - l["harmful"], l.get("last_used") or l["created"], l["created"]),
    )
    while len(act) > mx and drafts:
        l = drafts.pop(0)
        _retire(l, now, f"领域条目超过 {mx} 条上限，移除低效草稿")
        act = active(pb, domain)


def _retire(l, now, why):
    l["status"] = "retired"
    l["retired_reason"] = why
    l["updated"] = today(now)
    _hist(l, now, "retire", why)


def _update(pb, op, now):
    l = pb["lessons"].get(op.get("id"))
    if not l or l["status"] == "retired":
        return "rejected", f"没有在用的 {op.get('id')}"
    src = _check_sources(op)
    if not src:
        return "rejected", "UPDATE 需带有效出处"
    basis = _basis(op.get("basis"))
    if l["status"] == "stable" and not set(basis) & {"user", "output"}:
        return "rejected", "稳定条目只接受用户或实测依据的修改"
    text = re.sub(r"\s+", " ", str(op.get("text") or "")).strip()
    if text and text != l["text"]:
        _hist(l, now, "update", "原说法：" + l["text"])
        l["text"] = text
    for field in ("trigger", "action", "scope_version"):
        if op.get(field) is not None:
            l[field] = str(op[field]).strip()
    if op.get("clear_stale"):
        l["stale_review"] = False
    l["sources"] = sorted(set(l["sources"]) | set(src))
    l["basis"] = sorted(set(l["basis"]) | set(basis))
    if op.get("confirmed"):
        l["confirmed"] = True
    if op.get("resolve_conflict"):
        for o in l.get("conflict_with", []):
            other = pb["lessons"].get(o)
            if other:
                other["conflict_with"] = [x for x in other.get("conflict_with", []) if x != l["id"]]
        l["conflict_with"] = []
    l["updated"] = today(now)
    return "updated", l["id"]


def _remove(pb, op, now):
    l = pb["lessons"].get(op.get("id"))
    if not l or l["status"] == "retired":
        return "rejected", f"没有在用的 {op.get('id')}"
    why = str(op.get("reason") or "").strip()
    if not why:
        return "rejected", "REMOVE 需写原因"
    _retire(l, now, why)
    for o in l.get("conflict_with", []):
        other = pb["lessons"].get(o)
        if other:
            other["conflict_with"] = [x for x in other.get("conflict_with", []) if x != l["id"]]
    return "retired", l["id"]


def mark_stale_for_component(pb, component: str, new_version: str = "", now=None):
    """实体/组件版本变更时，自动将关联旧版本教训标为 stale_review，防规则僵化。"""
    now = now or time.time()
    comp = (component or "").strip().lower()
    if not comp:
        return []
    marked = []
    for l in active(pb):
        sv = (l.get("scope_version") or "").lower()
        if comp in sv or l.get("domain", "").lower() == comp:
            if new_version and new_version.lower() in sv:
                continue
            l["stale_review"] = True
            l["updated"] = today(now)
            _hist(l, now, "stale_review", f"{component} 变更至 {new_version or '新版本'}")
            marked.append(l["id"])
    return marked


def record_attribution(pb, lid: str, outcome: str, note: str = "", now=None):
    """显式高信号因果归因接口（取代下一句正则连坐）：outcome ∈ {'helpful', 'harmful', 'neutral'}。"""
    now = now or time.time()
    l = pb["lessons"].get(lid)
    if not l or l["status"] == "retired":
        return False
    l["injected"] = int(l.get("injected", 0)) + 1
    l["last_used"] = today(now)
    if outcome in ("helpful", "harmful"):
        l[outcome] = int(l.get(outcome, 0)) + 1
        _hist(l, now, outcome, note[:80])
    return True


def promotable(l):
    if l["status"] != "draft" or l.get("conflict_with") or l.get("stale_review"):
        return False
    grounded = bool(set(l["basis"]) & {"user", "output"})
    if l.get("confirmed"):
        return True
    if not grounded:
        return False
    return len(sessions_of(l["sources"])) >= 2 or (l["helpful"] >= 2 and l["harmful"] == 0)


def promote(pb, now=None, regressed=None):
    now = now or time.time()
    if regressed is None:
        try:
            import kb_eval
            regressed = kb_eval.latest_regressed()
        except Exception:
            regressed = False
    if regressed:
        return []
    up = []
    for l in pb["lessons"].values():
        if promotable(l):
            l["status"] = "stable"
            l["updated"] = today(now)
            _hist(l, now, "promote")
            up.append(l["id"])
    return up


def decay(pb, now=None):
    now = now or time.time()
    changed = []
    cutoff = today(now - DRAFT_TTL_DAYS * 86400)
    entities = _known_entity_slugs()
    for l in pb["lessons"].values():
        if l["status"] == "retired":
            continue
        inj = int(l.get("injected", 0))
        if l["harmful"] >= 2 and l["harmful"] > l["helpful"]:
            if l["status"] == "stable":
                l["status"] = "draft"
                l["confirmed"] = False
                _hist(l, now, "demote", f"👎{l['harmful']} > 👍{l['helpful']}")
                changed.append((l["id"], "demoted"))
            else:
                _retire(l, now, f"被判有害次数多于有用（👎{l['harmful']} / 👍{l['helpful']}）")
                changed.append((l["id"], "retired"))
        elif l["status"] == "stable" and inj >= NOISE_MIN_INJECTED and l["helpful"] <= NOISE_MAX_HELPFUL:
            # v2 有效归因率淘汰：高频注入却几乎从未奏效的万金油噪音直接降级
            l["status"] = "draft"
            l["confirmed"] = False
            _hist(l, now, "demote", f"低有效归因率（注入 {inj} 次仅有效 {l['helpful']} 次）")
            changed.append((l["id"], "demoted"))
        elif (
            l["status"] == "draft"
            and not l.get("confirmed")
            and l.get("domain", "").lower() not in entities
            and (l.get("last_used") or l["created"]) < cutoff
        ):
            _retire(l, now, f"{DRAFT_TTL_DAYS} 天未被用到且未确认")
            changed.append((l["id"], "retired"))
    return changed


def _state_dbs():
    h = _cfg().hermes_home
    return [
        p
        for p in [os.path.join(h, "state.db")] + sorted(glob.glob(os.path.join(h, "profiles", "*", "state.db")))
        if os.path.exists(p)
    ]


def next_user_message(session, after):
    for p in _state_dbs():
        try:
            st = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            r = st.execute(
                "select content from messages where session_id=? and role='user' and timestamp>? order by timestamp limit 1",
                (session, after),
            ).fetchone()
        except sqlite3.Error:
            continue
        if r:
            return r[0] or ""
    return None


def feedback(pb, now=None, log_path=None, regex_scoring=None):
    """读取命中日志统计注入次数；默认仅在显式开启 regex_scoring（或未禁用）时才使用正则打分，推荐生产走高信号因果归因。"""
    now = now or time.time()
    log_path = log_path or _cfg().recall_log
    if regex_scoring is None:
        regex_scoring = os.environ.get("KB_LESSONS_REGEX_FEEDBACK", "1") != "0"
    n = up = down = 0
    recs = []
    for p in (log_path + ".1", log_path):
        try:
            for line in open(p, encoding="utf-8"):
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
        except OSError:
            pass
    cursor = pb.get("cursor", 0)
    for r in sorted(recs, key=lambda r: r.get("ts", 0)):
        ts = r.get("ts", 0)
        if ts <= cursor or not r.get("lessons"):
            continue
        if now - ts < REPLY_WAIT:
            break
        reply = next_user_message(r["session"], ts) if (regex_scoring and r.get("session")) else None
        if regex_scoring and reply is None and now - ts < REPLY_GIVEUP and r.get("session"):
            break
        verdict = ""
        if regex_scoring and reply:
            verdict = "harmful" if CORRECTION.search(reply) else "helpful" if POSITIVE.search(reply) else ""
        for lid in r["lessons"]:
            l = pb["lessons"].get(lid)
            if not l:
                continue
            l["injected"] = int(l.get("injected", 0)) + 1
            l["last_used"] = today(ts)
            if verdict:
                l[verdict] += 1
                _hist(l, now, verdict, (reply or "")[:60])
        up += verdict == "helpful"
        down += verdict == "harmful"
        n += 1
        pb["cursor"] = ts
    return n, up, down


def _cites(l, k=3):
    return " ".join(f"^[kb:{s}]" for s in l["sources"][-k:])


def render(pb, now=None, lessons_dir=None):
    d = lessons_dir or paths()[0]
    os.makedirs(d, exist_ok=True)
    by = {}
    for l in pb["lessons"].values():
        by.setdefault(l["domain"], []).append(l)
    written = set()
    for domain, ls in sorted(by.items()):
        st = sorted((l for l in ls if l["status"] == "stable"), key=lambda l: (-l["helpful"], l["id"]))
        dr = sorted((l for l in ls if l["status"] == "draft"), key=lambda l: (-l["helpful"], l["id"]))
        old = sorted((l for l in ls if l["status"] == "retired"), key=lambda l: l["id"])
        if not st and not dr and not old:
            continue

        def fmt(l):
            meta = []
            if l.get("scope_version"):
                meta.append(f"适用:{l['scope_version']}")
            if l.get("stale_review"):
                meta.append("stale_review")
            if l.get("conflict_with"):
                meta.append("有冲突:" + "、".join(l["conflict_with"]))
            extra = f"（{'；'.join(meta)}）" if meta else ""
            return f"- [{l['id']}] {l['text']}{extra} 👍{l['helpful']} 👎{l['harmful']} {_cites(l)}"

        lines = (
            [
                "---",
                f'title: "教训 · {domain}"',
                f"updated: {today(now)}",
                f'generator: "{GENERATOR}"',
                "---",
                f"# 教训 · {domain}",
                "",
                f"> 一句话：{domain} 的经验教训（稳定 {len(st)} 条、草稿 {len(dr)} 条）。由 kb_lessons.py 渲染，勿手改。",
                "",
                "## 稳定",
            ]
            + ([fmt(l) for l in st] or ["- 暂无"])
            + ["", "## 草稿（观察池，默认不注入对话）"]
            + ([fmt(l) for l in dr] or ["- 暂无"])
            + ["", "## 历史"]
            + ([f"- [{l['id']}] ~~{l['text']}~~（{l.get('retired_reason', '')}，{l['updated']}）" for l in old[-30:]] or ["- 暂无"])
        )
        text = "\n".join(lines) + "\n"
        path = os.path.join(d, slug(domain) + ".md")
        written.add(os.path.abspath(path))
        cur = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        strip = lambda s: re.sub(r"^updated: .*$", "", s or "", flags=re.M)
        if strip(cur) != strip(text):
            open(path, "w", encoding="utf-8").write(text)
    for f in glob.glob(os.path.join(d, "*.md")):
        if os.path.abspath(f) not in written and GENERATOR in open(f, encoding="utf-8", errors="ignore").read(400):
            os.remove(f)
    return len(written)


def _locked(fn):
    import kb_lock

    ok, prev = kb_lock.acquire("lessons", pid=str(os.getpid()), work="更新教训手册")
    if not ok:
        return False, prev
    try:
        return True, fn()
    finally:
        kb_lock.release("lessons")


def apply_or_queue(ops, now=None):
    ops = [o for o in ops if isinstance(o, dict)]
    if not ops:
        return []

    def run():
        pb = load()
        res = apply_ops(pb, ops, now)
        promote(pb, now)
        save(pb)
        render(pb, now)
        return res

    ok, res = _locked(run)
    if ok:
        return res
    pend = paths()[2]
    os.makedirs(os.path.dirname(pend), exist_ok=True)
    with open(pend, "a", encoding="utf-8") as f:
        for o in ops:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    return None


def maintain(now=None):
    def run():
        pb = load()
        pend = paths()[2]
        ops = []
        if os.path.exists(pend):
            ops = [json.loads(l) for l in open(pend, encoding="utf-8") if l.strip()]
            os.remove(pend)
        res = apply_ops(pb, ops, now)
        fb = feedback(pb, now)
        dc = decay(pb, now)
        up = promote(pb, now)
        save(pb)
        render(pb, now)
        return res, fb, dc, up

    return _locked(run)


def stats(pb):
    c = {"stable": 0, "draft": 0, "retired": 0}
    for l in pb["lessons"].values():
        c[l["status"]] += 1
    return c


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    cmd = a[0] if a else "maintain"
    if cmd == "apply":
        src = a[1] if len(a) > 1 else "-"
        data = json.load(sys.stdin if src == "-" else open(src, encoding="utf-8"))
        res = apply_or_queue(data if isinstance(data, list) else data.get("ops", []))
        if res is None:
            print("知识库正被占用，操作已排队。")
            return 0
        for r in res:
            print(" ".join(map(str, r)))
        return 0 if all(r[1] != "rejected" for r in res) else 1
    if cmd == "maintain":
        ok, r = maintain()
        if not ok:
            print("跳过：知识库正被占用")
            return 0
        res, (n, up, down), dc, prom = r
        print(f"教训维护：应用排队 {len(res)} 条；反馈 {n} 次（👍{up} 👎{down}）；衰减 {len(dc)} 条；升级 {len(prom)} 条")
        return 0
    pb = load()
    if cmd == "feedback":
        n, up, down = feedback(pb)
        save(pb)
        render(pb)
        print(f"反馈 {n} 次：👍{up} 👎{down}")
    elif cmd == "decay":
        dc = decay(pb)
        save(pb)
        render(pb)
        print(f"衰减 {len(dc)} 条：" + "、".join(f"{i}({s})" for i, s in dc))
    elif cmd == "render":
        print(f"渲染 {render(pb)} 个领域页")
    elif cmd == "stats":
        s = stats(pb)
        print(f"教训：稳定 {s['stable']}、草稿 {s['draft']}、历史 {s['retired']}")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

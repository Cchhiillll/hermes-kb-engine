"""kb-recall 运行时预注入逻辑（v2：三道防误注入闸门 + Push/Pull 协同）。

v2 演进：
1. 多轮指代消解滑窗：按 session 缓存近 3 轮命中的实体/项目 slug，用户短句追问（如“怎么重启它？”）自动拼接上轮活跃实体词检索；
2. 硬置信度拒答阈值（Abstention Floor）：低于 MIN_SCORE 直接返回 None（零注入），绝不凑数；
3. 严格只注入稳定态教训（`## 稳定` 节），草稿态教训默认不进入对话；
4. 硬 Token 预算上限（默认 1200 tokens ≈ 2400 字符），且每条附带截至日期与防过时提示；
5. 支持零守护进程回退：当 KB_RETRIEVAL_BACKEND=sqlite 时直接调 kb.search_wiki(exclude_history=True)。
"""
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.request

log = logging.getLogger("kb-recall")


def _cfg():
    here = os.path.dirname(os.path.realpath(__file__))
    for p in (os.path.join(here, "..", "..", "scripts"), os.path.expanduser("~/.hermes/scripts")):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.append(p)
    try:
        import kb_config
        c = kb_config.load()
        return (
            c.mcp_url,
            c.wiki_dir,
            c.now_file,
            c.yuque_dir,
            c.raw_dir,
            c.recall_log,
            c.retrieval_backend,
            float(c.recall_min_score),
            int(c.recall_max_tokens),
        )
    except Exception:
        e = lambda k, d: os.path.expanduser(os.environ.get(k, d))
        return (
            os.environ.get("KB_MCP_URL", "http://127.0.0.1:8181/mcp"),
            e("KB_WIKI_DIR", "~/brain/wiki"),
            e("KB_NOW_FILE", "~/brain/kb/now.md"),
            e("KB_YUQUE_DIR", "~/brain/sources/yuque"),
            e("RAW_DIR", "~/brain/raw/conversations"),
            e("KB_RECALL_LOG", "~/brain/kb/recall_hits.jsonl"),
            os.environ.get("KB_RETRIEVAL_BACKEND", "qmd"),
            float(os.environ.get("KB_RECALL_MIN_SCORE", "0.55")),
            int(os.environ.get("KB_RECALL_MAX_TOKENS", "1200")),
        )


MCP, WIKI, NOW, YUQUE, RAW, HITLOG, BACKEND, MIN_SCORE, MAX_TOKENS = _cfg()
ROOTS = {"wiki": WIKI, "yuque": YUQUE, "raw": RAW}
HITLOG_MAX = 5 * 1024 * 1024
HISTORY_Q = re.compile(r"上次|之前|以前|那次|当时|聊过|说过|讨论过|提过|问过|记得|哪天|几号|昨天|前天|上周|上个月|历史记录|原话")
PLATFORMS = {p.strip() for p in os.environ.get("KB_RECALL_PLATFORMS", "chat,cli,feishu,discord").split(",") if p.strip()}
COLLECTIONS = [
    c.strip()
    for c in (os.environ.get("KB_RECALL_COLLECTIONS") or ("wiki,yuque" if os.path.isdir(YUQUE) else "wiki")).split(",")
    if c.strip()
]
SKIP_FILES = re.compile(r"(^|/)(index\.md|log[^/]*\.md|SCHEMA\.md)$|/_meta/|/_archive/|/profile/stable\.md$")
TOP, TIMEOUT = 4, 4
STATUS_Q = re.compile(r"现在|目前|当前|还剩|剩多少|额度|进度|状态|在跑|跑着|通不通|正常吗|正常不|挂了|好了没|多少了|怎么样了|最近在|在做什么|在忙|还活着|出错|报错|卡住|停了")
PRONOUN_FOLLOWUP = re.compile(r"^(?:那|它|这个|那个|刚才那个|怎么|如何|端口|日志|重启|路径|配置|在哪)")
LESSON = re.compile(r"^- \[(L-[0-9a-f]{8})\] (.+?)(?: 👍\d+ 👎\d+.*)?$")

# 近 3 轮会话实体滑窗（session_id -> [entity_slug, ...]）
_SESSION_ENTITIES: dict[str, list[str]] = {}


def _status():
    try:
        age = int((time.time() - os.path.getmtime(NOW)) / 60)
        txt = open(NOW, encoding="utf-8").read()[:3500]
    except OSError:
        return ""
    return (
        f"【现状页（{age} 分钟前实测）】\n{txt}\n"
        "回答实时状态以这页或现场命令输出为准。\n\n"
    )


def _post(payload, sid=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        h["mcp-session-id"] = sid
    r = urllib.request.urlopen(urllib.request.Request(MCP, json.dumps(payload).encode(), h), timeout=TIMEOUT)
    return r.headers.get("mcp-session-id"), r.read().decode()


def _query(text, cols):
    if BACKEND == "sqlite":
        here = os.path.dirname(os.path.realpath(__file__))
        kb_dir = os.path.join(here, "..", "..", "kb")
        if os.path.isdir(kb_dir) and kb_dir not in sys.path:
            sys.path.insert(0, kb_dir)
        import kb as kb_mod
        return kb_mod.search_wiki(text, k=TOP * 2, exclude_history=True)
    sid, _ = _post(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "kb-recall", "version": "2.0"}},
        }
    )
    _, raw = _post(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "query",
                "arguments": {
                    "searches": [{"type": "lex", "query": text}, {"type": "vec", "query": text}],
                    "collections": cols,
                    "limit": TOP * 2,
                    "rerank": False,
                },
            },
        },
        sid,
    )
    for line in raw.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            break
    data = json.loads(raw)
    sc = (data.get("result") or {}).get("structuredContent") or {}
    return sc.get("results") or []


def route(msg):
    cols = list(COLLECTIONS)
    if HISTORY_Q.search(msg) and os.environ.get("KB_RECALL_RAW", "1") != "0" and "raw" not in cols:
        cols.append("raw")
    return cols


def _search(text, collections=None):
    cols = collections or COLLECTIONS
    try:
        return _query(text, cols)
    except Exception:
        if len(cols) < 2:
            raise
        return _query(text, cols[:1])


def _bigrams(s):
    s = (s or "").lower()
    out = set(re.findall(r"[a-z0-9_./\-]{2,}", s))
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        out.update(run[i:i + 2] for i in range(max(len(run) - 1, 1)))
    return out


def _meta(path):
    try:
        head = open(path, encoding="utf-8", errors="ignore").read(4000)
    except OSError:
        return "", "", "", ""
    t = re.search(r"^title:\s*(.+)$", head, re.M)
    u = re.search(r"^updated(?:_at)?:\s*(\S+)", head, re.M)
    url = re.search(r"^(?:url|source_url):\s*(\S+)", head, re.M)
    one = re.search(r"^>\s*一句话[:：]\s*(.+)$", head, re.M)
    summ = (one.group(1) if one else "").strip()
    summ = re.sub(r"\s*\^\[kb:[^\]]+\]", "", summ)
    if not summ:
        body = re.sub(r"\A---.*?---\s*", "", head, flags=re.S)
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith(("#", ">", "---")):
                summ = re.sub(r"\s*\^\[kb:[^\]]+\]", "", s)[:120]
                break
    return (
        (t.group(1).strip().strip('"') if t else ""),
        (u.group(1).strip().strip('"')[:10] if u else ""),
        (url.group(1).strip().strip('"') if url else ""),
        summ,
    )


def _pick_lessons(path, query, limit=3):
    """v2：严格只从「## 稳定」节提取相关教训；草稿观察池默认不注入对话。"""
    try:
        text = open(path, encoding="utf-8", errors="ignore").read()
    except OSError:
        return []
    m = re.search(r"^## 稳定\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not m:
        return []
    qt = _bigrams(query)
    scored = []
    for line in m.group(1).splitlines():
        lm = LESSON.match(line.strip())
        if not lm:
            continue
        lid, body = lm.group(1), re.sub(r"\s*\^\[kb:[^\]]+\]", "", lm.group(2)).strip()
        if "stale_review" in body:
            continue
        ov = len(qt & _bigrams(body))
        if ov > 0:
            scored.append((ov, lid, body))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(lid, body) for _, lid, body in scored[:limit]]


def _remember_entities(session_id, shown):
    if not session_id:
        return
    ent = _SESSION_ENTITIES.setdefault(session_id, [])
    for h in shown:
        f = h.get("file", "")
        m = re.match(r"^wiki/(?:projects|entities)/([^/]+)\.md$", f)
        if m:
            slug = m.group(1)
            if slug in ent:
                ent.remove(slug)
            ent.append(slug)
    _SESSION_ENTITIES[session_id] = ent[-3:]


def _augment_query(msg, session_id):
    """若为短句追问且该会话近 3 轮有活跃实体，自动拼接实体词消解指代。"""
    if not session_id or session_id not in _SESSION_ENTITIES:
        return msg
    ents = _SESSION_ENTITIES.get(session_id) or []
    if not ents:
        return msg
    if len(msg) <= 24 or PRONOUN_FOLLOWUP.search(msg):
        if not any(e.lower() in msg.lower() for e in ents):
            return f"{' '.join(ents[-2:])} {msg}"
    return msg


def _log_hit(platform, msg, cols, shown, kw):
    try:
        os.makedirs(os.path.dirname(HITLOG), exist_ok=True)
        if os.path.exists(HITLOG) and os.path.getsize(HITLOG) > HITLOG_MAX:
            os.replace(HITLOG, HITLOG + ".1")
        les = [lid for h in shown for lid in h.get("lessons", [])]
        rec = {
            "ts": round(time.time(), 2),
            "platform": platform or "",
            "session": kw.get("session_id") or "",
            "msg_sha1": hashlib.sha1(msg.encode("utf-8", errors="ignore")).hexdigest()[:16],
            "q_hash": hashlib.sha1(msg.encode("utf-8", errors="ignore")).hexdigest()[:12],
            "collections": cols,
            "hits": [{"file": h["file"], "score": h.get("score", 0)} for h in shown],
            "lessons": les,
        }
        with open(HITLOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def recall(user_message="", platform=None, **kw):
    if platform and platform not in PLATFORMS:
        return None
    msg = (user_message or "").strip()
    if len(msg) < 4:
        return None
    t0 = time.time()
    session_id = kw.get("session_id") or ""
    status = _status() if STATUS_Q.search(msg) else ""
    q = _augment_query(msg[:300], session_id)
    cols = route(msg)
    try:
        hits = _search(q, cols)
    except Exception:
        return status or None

    lines, shown = [], []
    char_budget = MAX_TOKENS * 2
    used_chars = 0
    for h in hits or []:
        f = (h.get("file") or "").removeprefix("qmd://")
        sc = float(h.get("score") or 0)
        if not f or sc < MIN_SCORE or SKIP_FILES.search(f):
            continue
        coll, _, rel = f.partition("/")
        base = ROOTS.get(coll)
        if not base or not rel:
            continue
        full = os.path.join(base, rel)
        title, upd, url, summ = _meta(full)
        entry_info = {"file": f, "score": round(sc, 3)}
        if coll == "wiki" and rel.startswith("lessons/"):
            les = _pick_lessons(full, q)
            if not les:
                continue
            entry_info["lessons"] = [lid for lid, _ in les]
            line = f"- 《{title or rel}》（{rel}）里和这句话相关的教训：" + "".join(
                f"\n  - [{lid}] {body}" for lid, body in les
            )
        elif coll == "raw":
            line = f"- 〔原始对话〕{rel}：{summ}"
        elif coll == "yuque":
            line = (
                f"- 〔语雀〕《{title or h.get('title') or rel}》（yuque/{rel}，语雀更新于 {upd or '不详'}"
                + (f"，原文 {url}" if url else "")
                + f"）：{summ}"
            )
        else:
            line = f"- 《{title or h.get('title') or rel}》（{rel}，页面最后更新 {upd or '不详'}）：{summ}"
        if lines and used_chars + len(line) > char_budget:
            break
        lines.append(line)
        shown.append(entry_info)
        used_chars += len(line)
        if len(lines) >= TOP:
            break

    if shown:
        _remember_entities(session_id, shown)
        _log_hit(platform, msg, cols, shown, kw)
    log.info("kb-recall 命中 %d 条，%.2f 秒", len(lines), time.time() - t0)
    kb = (
        "【知识库高相关参考（自动检索）】\n"
        + "\n".join(lines)
        + "\n这些是从历史整理出的笔记，反映当时状态：经验与规范可参考；"
        "涉及机器、服务、配置等实时状态请现场核实，切勿把旧记录当成当前事实。"
        "相关条目可按路径读取全文，不相关请直接忽略。"
    ) if lines else ""
    return (status + kb) or None

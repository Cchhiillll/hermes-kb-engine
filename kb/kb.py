#!/usr/bin/env python3
"""通用多 Agent 对话知识库引擎（v2）：多端历史对话 → 清洗脱敏 → 一问一答切片 → SQLite FTS5 全文检索。

核心演进（v2）：
- 分级凭证脱敏（Level 1）：委托 kb_redact.redact_secrets，只脱高置信凭证，保留 Commit SHA / 容器 ID / 拓扑端口；
- 不可变原生锚点：支持记录源日志原始序号 raw_seq，避免清洗规则升级导致历史 ^[kb:src:sid:seq] 引用偏移；
- JSONL 头部 4KB 哈希 + 偏移状态追踪：文件被 /compact 改写或截断时自动软归档旧行（chunk_status.superseded=1），不物理破坏引用；
- 多源升级：新增 Antigravity 官方结构化 transcript_full.jsonl、OpenCode SQLite、DSH v4 系统注入过滤、Cron 推送回声拦截；
- 正交轻检索：raw 独占 SQLite FTS5，同时提供 search_wiki(exclude_history=True) 支持零守护进程 MVP 检索与轻量双时态隔离。

使用方法：
  kb build [--full]                增量收录变动会话；--full 全量重建
  kb search 查询词 [-k 8]          检索一问一答切片
  kb wiki-search 查询词 [-k 6]     内置轻量双时态检索（自动排除 ## 历史 区块）
  kb open <id> [--around 2]        查看切片全文及上下文
  kb stats                         查看各来源片段统计
"""
import datetime as dt
import glob
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import unquote

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "..", "scripts"), os.path.expanduser("~/.hermes/scripts")):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
import kb_config
import kb_redact

CFG = kb_config.load()
HOME = os.path.expanduser("~")
DB = CFG.db
SYNC = CFG.sync_dir
HERMES = CFG.hermes_home
WIKI = CFG.wiki_dir
LOCAL, REMOTE = CFG.local_prefix, CFG.sync_prefix
ROOT = (CFG.project_root.rstrip("/") + "/") if CFG.project_root else ""
DSH_MARK = (os.path.basename(ROOT.rstrip("/")).replace(" ", "~0020") + "-") if ROOT else ""
_ORDER = ("claude", "dsh", "codex", "agy", "opencode", "openclaw", "hermes", "zcode", "grok")


def rank(src):
    if src in kb_config.NON_CONVERSATION_SRCS:
        return -1
    pre, _, fam = src.partition("-")
    return (_ORDER.index(fam) if fam in _ORDER else len(_ORDER)) * 2 + (0 if pre == REMOTE else 1)


REPLY_MAX = 12000
NOISE = (
    "[Your previous response",
    "Current runtime context",
    "No response requested",
    "<turn_aborted",
    "[Request interrupted",
    "[Cron delivery:",
    "[Scheduled task",
)
SYS_PREFIX = (
    "<command-", "<local-command", "<system-reminder", "<bash-", "<task-notification",
    "<user-prompt-submit", "<ide_", "[Request interrupted", "This session is being continued",
    "Caveat: The messages below", "[System note", "[SYSTEM", "<environment_context",
    "<user_instructions", "# AGENTS.md", "<permissions", "[Cron delivery:", "[Scheduled task",
)


# ---------------- 基础清洗、脱敏与辅助函数 ----------------
def iso2ep(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def txt(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(
            x.get("text", "")
            for x in c
            if isinstance(x, dict) and x.get("type") in ("text", "input_text", "output_text")
        )
    return ""


def redact(s):
    """Level 1：只脱敏高置信度凭据，保留 Commit SHA、容器 ID 与排查端口。"""
    return kb_redact.redact_secrets(s)


def cut(s, n):
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s if len(s) <= n else s[:n] + "…"


def unwrap(t):
    if "cc-connect" in t and "User message:" in t:
        t = re.sub(r"^\s*\[cc-connect[^\]]*\]\s*", "", t.rsplit("User message:", 1)[1])
    return t.strip()


def _is_cron_session(session_id: str) -> bool:
    return str(session_id or "").lower().startswith(("cron_", "cron-", "scheduled_"))


def _file_prefix_hash(path: str) -> tuple[int, str]:
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(4096)
        return sz, hashlib.sha256(head).hexdigest()
    except OSError:
        return 0, ""


# ---------------- 切词 ----------------
CJK = r"\u3400-\u9fff\uf900-\ufaff"


def toks(s):
    out = []
    for m in re.finditer(rf"[{CJK}]+|[A-Za-z0-9][A-Za-z0-9._\-]*", s or ""):
        w = m.group(0)
        if re.match(rf"[{CJK}]", w):
            out += [w] if len(w) == 1 else [w[i:i + 2] for i in range(len(w) - 1)]
        else:
            w = w.lower().strip("._-")
            if w:
                out.append(w)
    return out


# ---------------- 各来源解析器 ----------------
def project_of(cwd):
    if ROOT and cwd and cwd.startswith(ROOT):
        return cwd[len(ROOT):].split("/")[0] or ""
    return ""


def sid(raw, keep=8):
    clean = re.sub(r"[^0-9A-Za-z-]", "", str(raw))
    if clean and len(clean) <= 16:
        return clean
    return (clean[:keep] or "s") + "-" + hashlib.sha1(str(raw).encode()).hexdigest()[:6]


def first_cwd(f, key):
    for l in open(f, errors="ignore"):
        try:
            d = json.loads(l)
        except Exception:
            continue
        c = d.get("cwd") if key == "claude" else ((d.get("payload") or {}).get("cwd") if d.get("type") == "session_meta" else None)
        if c:
            return c
    return ""


def ev_claude(f):
    for lineno, l in enumerate(open(f, errors="ignore"), 1):
        try:
            d = json.loads(l)
        except Exception:
            continue
        if d.get("isSidechain"):
            continue
        m = d.get("message") or {}
        c = m.get("content")
        ts = iso2ep(d.get("timestamp"))
        if d.get("type") == "user":
            if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
                continue
            t = unwrap(txt(c))
            if t and not any(t.startswith(p) for p in SYS_PREFIX):
                yield ts, "user", t, lineno
        elif d.get("type") == "assistant" and isinstance(c, list):
            for x in c:
                if not isinstance(x, dict):
                    continue
                if x.get("type") == "text" and x.get("text", "").strip():
                    yield ts, "reply", x["text"], lineno
                elif x.get("type") == "tool_use":
                    i = x.get("input") or {}
                    yield ts, "cmd", str(i.get("command") or i.get("file_path") or i.get("description") or x.get("name")), lineno


def ev_codex(f):
    for lineno, l in enumerate(open(f, errors="ignore"), 1):
        try:
            d = json.loads(l)
        except Exception:
            continue
        p = d.get("payload") or {}
        ts = iso2ep(d.get("timestamp"))
        it = p.get("item") or {}
        if d.get("type") == "event_msg" and it.get("type") == "UserMessage":
            t = re.sub(r"\[@\w+\]\(plugin://[^)]*\)\s*", "", txt(it.get("content"))).strip()
            if t and not any(t.startswith(pr) for pr in SYS_PREFIX):
                yield ts, "user", t, lineno
        elif d.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "assistant":
            t = txt(p.get("content")).strip()
            if t:
                yield ts, "reply", t, lineno
        elif d.get("type") == "response_item" and p.get("type") == "function_call":
            try:
                a = json.loads(p.get("arguments") or "{}")
            except Exception:
                a = {}
            cmd = a.get("cmd") or a.get("command") or a.get("path") or p.get("name")
            yield ts, "cmd", " ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd), lineno


def ev_openclaw(f):
    for lineno, l in enumerate(open(f, errors="ignore"), 1):
        try:
            d = json.loads(l)
        except Exception:
            continue
        if d.get("type") != "message":
            continue
        m = d.get("message") or {}
        ts = d.get("timestamp")
        ts = (ts / 1000 if ts > 1e11 else ts) if isinstance(ts, (int, float)) else iso2ep(ts)
        if m.get("role") == "user":
            t = txt(m.get("content")).strip()
            t = re.sub(r"^\[message_id:[^\]]*\]\s*", "", t)
            if CFG.openclaw_user_prefix:
                t = re.sub(rf"^{re.escape(CFG.openclaw_user_prefix)}:\s*", "", t)
            if t and not any(t.startswith(p) for p in SYS_PREFIX):
                yield ts, "user", t, lineno
        elif m.get("role") == "assistant" and isinstance(m.get("content"), list):
            for x in m["content"]:
                if not isinstance(x, dict):
                    continue
                if x.get("type") == "text" and x.get("text", "").strip():
                    yield ts, "reply", x["text"], lineno
                elif x.get("type") == "toolCall":
                    a = x.get("arguments") if isinstance(x.get("arguments"), dict) else {}
                    yield ts, "cmd", str(a.get("command") or a.get("path") or x.get("name")), lineno


def _decode_dsh_proj(raw_name: str) -> str:
    """解码 DSH 目录名里的 ~XXXX 十六进制字符编码。"""
    s = re.sub(r"~([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), raw_name or "")
    return s.strip("-")


def ev_dsh(f):
    try:
        raw = subprocess.run(["zstd", "-dc", f], capture_output=True, timeout=120).stdout.decode("utf-8", "ignore")
    except Exception:
        return
    for lineno, l in enumerate(raw.splitlines(), 1):
        try:
            d = json.loads(l)
        except Exception:
            continue
        ts = (d.get("time") or 0) / 1000 or None
        t = d.get("type")
        data = d.get("data") or {}
        if t == "user/message":
            # v4 会话：只保留真人用户消息，过滤系统自动注入
            if (data.get("source") or {}).get("kind", "user") != "user":
                continue
            s = txt(data.get("content")).strip()
            if s and not any(s.startswith(p) for p in SYS_PREFIX):
                yield ts, "user", s, lineno
        elif t == "assistant/message":
            for x in (data.get("message") or {}).get("content") or []:
                if isinstance(x, dict) and x.get("type") == "text" and x.get("text", "").strip():
                    yield ts, "reply", x["text"], lineno
                elif isinstance(x, dict) and x.get("type") in ("toolCall", "tool_use"):
                    a = x.get("arguments") or x.get("input") or {}
                    yield ts, "cmd", str((a.get("command") if isinstance(a, dict) else None) or x.get("name")), lineno


def _clean_agy_user(raw: str) -> str:
    t = unwrap(raw or "")
    m = re.search(r"<user_request>\s*(.*?)\s*</user_request>", t, re.S)
    if m:
        t = m.group(1).strip()
    elif "User message:" in t:
        t = t.rsplit("User message:", 1)[1].strip()
    return t


def ev_agy_transcript(f):
    """Antigravity 官方结构化 transcript_full.jsonl 解析（优先使用，无 protobuf 漏词问题）。"""
    for lineno, line in enumerate(open(f, encoding="utf-8", errors="ignore"), 1):
        try:
            d = json.loads(line)
        except Exception:
            continue
        ts = iso2ep(d.get("timestamp") or d.get("created_at")) or os.path.getmtime(f)
        role = str(d.get("role") or d.get("type") or "").lower()
        content = d.get("content") or d.get("text") or (d.get("message") or {}).get("content")
        if role in ("user", "human", "user_message"):
            t = _clean_agy_user(txt(content))
            if t and not any(t.startswith(p) for p in SYS_PREFIX):
                yield ts, "user", t, lineno
        elif role in ("assistant", "model", "agent", "assistant_message"):
            t = txt(content).strip()
            if t:
                yield ts, "reply", t, lineno
            for tc in d.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("name") or (tc.get("function") or {}).get("name") or ""
                    args = tc.get("arguments") or (tc.get("function") or {}).get("arguments") or ""
                    if fn or args:
                        yield ts, "cmd", f"{fn} {args}".strip(), lineno


# Antigravity 旧格式：SQLite 内 steps.step_payload protobuf 线格式兼容解析
def _pb(b, depth=0):
    i, n = 0, len(b)

    def varint():
        nonlocal i
        v = s = 0
        while i < n:
            c = b[i]
            i += 1
            v |= (c & 0x7F) << s
            s += 7
            if c < 0x80:
                return v
        raise ValueError

    try:
        while i < n:
            key = varint()
            wt = key & 7
            if wt == 0:
                yield "int", varint()
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                ln = varint()
                seg = b[i:i + ln]
                i += ln
                if len(seg) != ln:
                    return
                try:
                    s = seg.decode("utf-8")
                    if s and sum(ch.isprintable() or ch in "\n\t" for ch in s) / len(s) > 0.95:
                        yield "str", s
                except UnicodeDecodeError:
                    pass
                if depth < 8:
                    yield from _pb(seg, depth + 1)
            else:
                return
    except (ValueError, IndexError):
        return


def _pb_time(b):
    for k, v in _pb(b or b""):
        if k == "int" and 1_700_000_000 < v < 1_900_000_000:
            return float(v)
    return None


def ev_agy(f):
    try:
        con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
    except Exception:
        return
    last = os.path.getmtime(f)
    try:
        rows = con.execute("select idx, step_type, metadata, step_payload from steps order by idx").fetchall()
    except Exception:
        return
    for idx, st, meta, p in rows:
        if st not in (14, 15) or not p:
            continue
        ts = _pb_time(meta) or last
        strs = [s for k, s in _pb(p) if k == "str"]
        if st == 14:
            u = [s for s in strs if "User request:" in s or "User message:" in s]
            if not u:
                continue
            t = re.split(r"User (?:request|message):", max(u, key=len))[-1]
            t = re.sub(r"^\s*\[cc-connect[^\]]*\]\s*", "", t).strip()
            if t:
                yield ts, "user", t, idx
        else:
            cj = lambda s: len(re.findall(rf"[{CJK}]", s))
            nat = [s for s in strs if len(s) >= 4 and cj(s) >= 0.2 * len(s) and not s.lstrip().startswith(("{", "["))]
            if nat:
                yield ts, "reply", max(nat, key=len), idx


def opencode_sessions(db):
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except Exception:
        return []
    try:
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        if "session" not in tables:
            return []
        cols = {r[1] for r in con.execute("pragma table_info(session)")}
        dir_col = "directory" if "directory" in cols else "''"
        upd_col = "time_updated" if "time_updated" in cols else ("updated_at" if "updated_at" in cols else "0")
        return con.execute(f"select id, {dir_col}, {upd_col} from session").fetchall()
    except Exception:
        return []
    finally:
        con.close()


def ev_opencode(db, sid_val):
    """OpenCode SQLite 会话解析（兼容 part / session_part 文本与工具调用提取）。"""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except Exception:
        return
    try:
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        part_table = "part" if "part" in tables else ("session_part" if "session_part" in tables else None)
        if not part_table or "message" not in tables:
            return
        rows = con.execute(
            f"select m.id, m.time_created, json_extract(m.data, '$.role'), p.data "
            f"from message m join {part_table} p on p.message_id = m.id "
            f"where m.session_id=? order by m.time_created, p.rowid",
            (sid_val,),
        ).fetchall()
    except Exception:
        return
    finally:
        con.close()
    msgs = {}
    order = []
    for mid, ts, role, pdata in rows:
        if mid not in msgs:
            msgs[mid] = [ts, role, [], []]
            order.append(mid)
        try:
            pd = json.loads(pdata)
        except Exception:
            continue
        pt = pd.get("type")
        if pt == "text" and str(pd.get("text") or "").strip():
            msgs[mid][2].append(str(pd["text"]))
        elif pt in ("tool", "tool-invocation", "tool_use"):
            tool_name = pd.get("tool") or pd.get("name") or ""
            inp = pd.get("input") or (pd.get("state") or {}).get("input") or {}
            cmd = inp.get("command") or inp.get("path") or tool_name if isinstance(inp, dict) else tool_name
            if cmd:
                msgs[mid][3].append(str(cmd))
    for seq_idx, mid in enumerate(order):
        ts, role, parts, cmds = msgs[mid]
        kind = {"user": "user", "assistant": "reply"}.get(role)
        t = float(ts) / 1000.0 if ts and float(ts) > 1e12 else float(ts or 0)
        text = "\n".join(parts).strip()
        if kind and text and not (kind == "user" and any(text.startswith(p) for p in SYS_PREFIX)):
            yield t, kind, text, seq_idx
        for cm in cmds:
            yield t, "cmd", cm, seq_idx


def ev_zcode(db, sid_val):
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except Exception:
        try:
            con = sqlite3.connect(db, timeout=10)
        except Exception:
            return
    try:
        rows = con.execute(
            "select m.id, m.time_created, json_extract(m.data, '$.role'), p.data "
            "from message m join part p on p.message_id = m.id "
            "where m.session_id=? and json_extract(p.data, '$.type')='text' "
            "order by m.time_created, m.sequence, p.sequence",
            (sid_val,),
        ).fetchall()
    except Exception:
        return
    msgs = {}
    order = []
    for mid, ts, role, pdata in rows:
        if mid not in msgs:
            msgs[mid] = [ts, role, []]
            order.append(mid)
        try:
            text = json.loads(pdata).get("text") or ""
        except Exception:
            continue
        if str(text).strip():
            msgs[mid][2].append(str(text))
    for seq_idx, mid in enumerate(order):
        ts, role, parts = msgs[mid]
        kind = {"user": "user", "assistant": "reply"}.get(role)
        text = "\n".join(parts).strip()
        if not kind or not text:
            continue
        t = float(ts) / 1000.0 if ts and float(ts) > 1e12 else float(ts or 0)
        yield t, kind, text, seq_idx


def ev_grok(f):
    out = []
    cur = None
    buf = []
    ts0 = None
    ln0 = 0

    def flush():
        nonlocal cur, buf, ts0, ln0
        if cur and buf:
            text = "".join(buf).strip()
            if text:
                out.append((ts0 or 0, cur, text, ln0))
        buf = []
        cur = None
        ts0 = None

    for lineno, line in enumerate(open(f, encoding="utf-8"), 1):
        try:
            d = json.loads(line)
        except Exception:
            continue
        u = (d.get("params") or {}).get("update") or {}
        role = {"user_message_chunk": "user", "agent_message_chunk": "reply"}.get(u.get("sessionUpdate"))
        if not role:
            continue
        c = u.get("content") or {}
        text = c.get("text") if isinstance(c, dict) else (c if isinstance(c, str) else "")
        if role != cur:
            flush()
            cur = role
            ts0 = d.get("timestamp") or 0
            ln0 = lineno
        if text:
            buf.append(text)
    flush()
    for item in out:
        yield item


def hermes_sessions(db):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    out = {}
    for mid, sid_val, role, content, tcs, ts in con.execute(
        "select id, session_id, role, content, tool_calls, timestamp from messages order by id"
    ):
        if _is_cron_session(sid_val):
            continue
        ev = out.setdefault(sid_val, [])
        if role == "user" and content and not any(str(content).startswith(p) for p in SYS_PREFIX):
            ev.append((ts, "user", str(content), mid))
        elif role == "assistant":
            if content and str(content).strip() and not any(str(content).startswith(p) for p in NOISE):
                ev.append((ts, "reply", str(content), mid))
            try:
                for tc in json.loads(tcs or "[]") or []:
                    a = json.loads((tc.get("function") or {}).get("arguments") or "{}")
                    ev.append((ts, "cmd", str(a.get("command") or a.get("path") or (tc.get("function") or {}).get("name")), mid))
            except Exception:
                pass
    return out


_CJK_SP = re.compile(r"(?<=[\u3000-\u9fff\uff00-\uffef])\s+(?=[\u3000-\u9fff\uff00-\uffef])")


def ev_voice_live(f):
    turns = []
    for lineno, line in enumerate(open(f, encoding="utf-8"), 1):
        try:
            d = json.loads(line)
        except Exception:
            continue
        role = {"input": "user", "output": "reply"}.get(d.get("direction"))
        text = d.get("text") or ""
        if not role or not text.strip():
            continue
        try:
            ts = dt.datetime.fromisoformat(d["ts"].replace("Z", "+00:00")).timestamp()
        except Exception:
            ts = os.path.getmtime(f)
        if turns and turns[-1][1] == role:
            turns[-1][2] += text
        else:
            turns.append([ts, role, text, lineno])
    for ts, role, text, ln in turns:
        yield ts, role, _CJK_SP.sub("", text).strip(), ln


def ev_page(f, topic, exclude_history=False):
    ts = os.path.getmtime(f)
    for sec in re.split(r"(?m)^(?=## )", open(f, encoding="utf-8", errors="ignore").read()):
        title = sec.splitlines()[0].lstrip("#> ").strip() if sec.strip() else ""
        if exclude_history and re.match(r"^(?:历史|已废弃|history|archived)\b", title, re.I):
            continue
        body = "\n".join(sec.splitlines()[1:]).strip()
        if body and body != "暂无":
            yield ts, "user", f"【整理页】{topic}｜{title}"
            yield ts, "reply", body


def ev_yuque(f):
    from kb_md import split_frontmatter

    fm, body = split_frontmatter(open(f, encoding="utf-8", errors="ignore").read())
    ts = iso2ep(fm.get("updated_at")) or os.path.getmtime(f)
    title, book = fm.get("title") or _stem(f), fm.get("book") or ""
    for n, sec in enumerate(re.split(r"(?m)^(?=## )", body)):
        if not sec.strip():
            continue
        head = sec.splitlines()[0].lstrip("#> ").strip() if sec.startswith("## ") else "概述"
        text = "\n".join(sec.splitlines()[1:] if sec.startswith("## ") else sec.splitlines()).strip()
        if text:
            yield ts, "user", f"【外部文档】{book}｜{title}｜{head}", n
            yield ts, "reply", text, n


def yuque_docs():
    from kb_md import split_frontmatter

    for f in sorted(glob.glob(f"{CFG.yuque_dir}/**/*.md", recursive=True)):
        fm, _ = split_frontmatter(open(f, encoding="utf-8", errors="ignore").read(2000))
        key = fm.get("doc_key") or "h" + hashlib.sha1(os.path.relpath(f, CFG.yuque_dir).encode()).hexdigest()[:10]
        yield sid(key), fm.get("book") or "", f


def _stem(f):
    return os.path.basename(f).split(".")[0]


def sources():
    """生成所有待收录会话: (来源, 会话, 项目, 文件或键, 修改时间, 事件生成器)。"""
    g = lambda p, r=False: glob.glob(p, recursive=r)
    roots = ((LOCAL, HOME), (REMOTE, SYNC))

    # 1. Claude Code
    for pre, base in roots:
        pats = (
            [f"{base}/.claude/projects/*/*.jsonl", f"{base}/.claude/backups/*/*/*.jsonl"]
            if base == HOME
            else [f"{base}/claude/projects/*/*.jsonl", f"{base}/claude/backups/*/*/*.jsonl"]
        )
        for pat in pats:
            for f in g(pat):
                yield f"{pre}-claude", sid(_stem(f)), project_of(first_cwd(f, "claude")) or "Claude Code", f, os.path.getmtime(f), lambda f=f: ev_claude(f)

    # 2. Codex
    for pre, base in roots:
        d = f"{base}/.codex" if base == HOME else f"{base}/codex"
        for pat in (f"{d}/sessions/**/rollout-*.jsonl", f"{d}/archived_sessions/**/*.jsonl"):
            for f in g(pat, True):
                yield f"{pre}-codex", sid(os.path.basename(f)[28:64] or _stem(f)), project_of(first_cwd(f, "codex")), f, os.path.getmtime(f), lambda f=f: ev_codex(f)

    # 3. DSH（zstd 压缩，兼容 v4 过滤与目录解码）
    for pre, base in roots:
        d = f"{base}/.dsh/sessions" if base == HOME else f"{base}/dsh/sessions"
        for f in g(f"{d}/**/session*.jsonl.zstd", True):
            if "session.v2" not in f and os.path.exists(f.replace("session.jsonl.zstd", "session.v2.jsonl.zstd")):
                continue
            m = re.search(r"session-([0-9a-f\-]{8,})", f)
            dname = os.path.basename(os.path.dirname(os.path.dirname(f)))
            proj = _decode_dsh_proj(dname.split(DSH_MARK)[-1]) if DSH_MARK and DSH_MARK in dname else ""
            yield f"{pre}-dsh", sid(m.group(1) if m else f), proj, f, os.path.getmtime(f), lambda f=f: ev_dsh(f)

    # 4. Grok
    for pre, base in roots:
        pat = f"{base}/.grok/sessions/**/updates.jsonl" if base == HOME else f"{base}/grok/**/updates.jsonl"
        for f in g(pat, True):
            s_ = os.path.basename(os.path.dirname(f))
            parent = os.path.basename(os.path.dirname(os.path.dirname(f)))
            yield f"{pre}-grok", sid(s_), project_of(unquote(parent)) or "Grok", f, os.path.getmtime(f), lambda f=f: ev_grok(f)

    # 5. ZCode 会话库
    for pre, zdb in ((LOCAL, f"{HOME}/.zcode/cli/db/db.sqlite"), (REMOTE, f"{SYNC}/zcode/db.sqlite")):
        if not os.path.exists(zdb):
            continue
        try:
            zc = sqlite3.connect(f"file:{zdb}?mode=ro", uri=True, timeout=10)
            for s_, directory, updated in zc.execute("select id, directory, time_updated from session"):
                mt = float(updated) / 1000.0 if updated and float(updated) > 1e12 else float(updated or 0)
                yield f"{pre}-zcode", sid(s_.replace("sess_", "")), project_of(directory or "") or "ZCode", zdb + ":" + s_, mt, lambda db=zdb, s_=s_: ev_zcode(db, s_)
        except Exception:
            pass

    # 6. OpenCode 会话库（本机 + 远端热备快照）
    for pre, odb in ((LOCAL, f"{HOME}/.local/share/opencode/opencode.db"), (REMOTE, f"{SYNC}/opencode/opencode.db")):
        if not os.path.exists(odb):
            continue
        for s_, directory, updated in opencode_sessions(odb):
            mt = float(updated) / 1000.0 if updated and float(updated) > 1e12 else float(updated or 0)
            yield f"{pre}-opencode", sid(str(s_).replace("ses_", "")), project_of(directory or "") or "OpenCode", odb + ":" + str(s_), mt, lambda db=odb, s_=s_: ev_opencode(db, s_)

    # 7. Antigravity（优先官方结构化 transcript_full.jsonl，兼容旧 protobuf .db）
    seen_agy = set()
    for pre, pat in (
        (LOCAL, f"{HOME}/.gemini/antigravity*/brain/*/.system_generated/logs/transcript_full.jsonl"),
        (REMOTE, f"{SYNC}/agy-transcripts/*/*/.system_generated/logs/transcript_full.jsonl"),
    ):
        for f in g(pat):
            conv = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(f))))
            seen_agy.add(conv)
            yield f"{pre}-agy", sid(conv), "Antigravity", f, os.path.getmtime(f), lambda f=f: ev_agy_transcript(f)
    for f in g(f"{HOME}/.gemini/antigravity-cli/conversations/*.db"):
        if _stem(f) in seen_agy:
            continue
        yield f"{LOCAL}-agy", sid(_stem(f)), "Antigravity", f, os.path.getmtime(f), lambda f=f: ev_agy(f)

    # 8. OpenClaw
    for f in g(f"{HOME}/.openclaw/agents/*/sessions/*.jsonl*"):
        if ".trajectory" in f or f.endswith(".json"):
            continue
        agent = f.split("/agents/", 1)[1].split("/", 1)[0]
        yield f"{LOCAL}-openclaw", sid(_stem(f)), f"{agent}(openclaw)", f, os.path.getmtime(f), lambda f=f: ev_openclaw(f)

    # 9. Agent 主库及各 profile（自动发现 + 强排除 cron 会话）
    dbs = [("hermes", f"{HERMES}/state.db", CFG.hermes_sources, "Hermes")]
    for pdb in sorted(g(f"{HERMES}/profiles/*/state.db")):
        prof = os.path.basename(os.path.dirname(pdb))
        dbs.append((prof, pdb, CFG.profile_sources, prof))
    for name, db, wanted, label in dbs:
        if not os.path.exists(db):
            continue
        names = {s_.strip(): f"{label}({s_.strip()})" for s_ in wanted.split(",") if s_.strip()}
        src = f"{LOCAL}-" + (re.sub(r"[^a-z]", "", name.lower()) or "profile")
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            keep = {
                r[0]: (r[1], r[2] or 0)
                for r in con.execute(
                    "select id, source, last_activity_at from sessions where source in (%s)" % ",".join("?" * len(names)),
                    list(names),
                )
                if not _is_cron_session(r[0])
            }
            hs = hermes_sessions(db)
            for s_, (source, la) in keep.items():
                if s_ in hs:
                    yield src, sid(s_), names[source], f"{name}:{s_}", float(la), lambda e=hs[s_]: iter(e)
        except Exception:
            pass

    # 10. 实时通话记录
    for f in g(f"{HERMES}/profiles/*/voice-live-notes/*.jsonl"):
        mt = os.path.getmtime(f)
        if time.time() - mt < 120:
            continue
        prof = f.split("/profiles/", 1)[1].split("/", 1)[0]
        src = f"{LOCAL}-" + (re.sub(r"[^a-z]", "", prof.lower()) or "profile")
        yield src, "call-" + os.path.basename(f)[11:26], f"{prof}(实时通话)", f, mt, lambda f=f: ev_voice_live(f)

    # 11. Wiki 结构化页面（按配置支持双时态过滤历史区块）
    excl_hist = CFG.exclude_history_from_vec == "1"
    for f in g(f"{WIKI}/*/*.md"):
        if "/_archive/" in f or "/_meta/" in f:
            continue
        topic = os.path.basename(f)[:-3]
        yield "page", topic, topic, f, os.path.getmtime(f), lambda f=f, topic=topic, eh=excl_hist: ev_page(f, topic, exclude_history=eh)

    # 12. 外部文档源
    for session, book, f in yuque_docs():
        yield "yuque-doc", session, book, f, os.path.getmtime(f), lambda f=f: ev_yuque(f)


# ---------------- 一问一答切片 ----------------
def norm(s):
    return re.sub(r"\s+", " ", s or "").strip()


def exchanges(evs):
    """把事件流切成 (seq, ts, user, reply, cmds)；若事件含原始序号则记录在 raw_seq 供锚点稳定追溯。"""
    cleaned = [e for e in evs if len(e) >= 3 and e[2] and str(e[2]).strip() and not str(e[2]).lstrip().startswith(NOISE)]
    us = [i for i, e in enumerate(cleaned) if e[1] == "user"]
    for n, a in enumerate(us):
        b = us[n + 1] if n + 1 < len(us) else len(cleaned)
        mid = cleaned[a + 1:b]
        reply = "\n".join(e[2] for e in mid if e[1] == "reply").strip()
        cmds = [cut(e[2], 140) for e in mid if e[1] == "cmd"][:6]
        if len(reply) > REPLY_MAX:
            reply = reply[:REPLY_MAX - 4000] + "\n…（中间过程省略）…\n" + reply[-4000:]
        yield n, cleaned[a][0], cleaned[a][2], reply, cmds


def exchanges_with_raw_seq(evs):
    """同 exchanges，额外返回原生序号 raw_seq（用于锚点防漂移与软重导追踪）。"""
    cleaned = [e for e in evs if len(e) >= 3 and e[2] and str(e[2]).strip() and not str(e[2]).lstrip().startswith(NOISE)]
    us = [i for i, e in enumerate(cleaned) if e[1] == "user"]
    for n, a in enumerate(us):
        b = us[n + 1] if n + 1 < len(us) else len(cleaned)
        mid = cleaned[a + 1:b]
        reply = "\n".join(e[2] for e in mid if e[1] == "reply").strip()
        cmds = [cut(e[2], 140) for e in mid if e[1] == "cmd"][:6]
        if len(reply) > REPLY_MAX:
            reply = reply[:REPLY_MAX - 4000] + "\n…（中间过程省略）…\n" + reply[-4000:]
        raw_seq = str(cleaned[a][3]) if len(cleaned[a]) >= 4 and cleaned[a][3] is not None else str(n)
        yield n, raw_seq, cleaned[a][0], cleaned[a][2], reply, cmds


# ---------------- 数据库管理 ----------------
def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB)
    c.executescript(
        """
    create table if not exists chunks(id text primary key, src text, session text, project text, ts real, date text,
        seq integer, user text, reply text, cmds text, h text unique);
    create index if not exists chunks_sess on chunks(src, session, seq);
    create virtual table if not exists fts using fts5(tok, content='', tokenize='unicode61 remove_diacritics 0');
    create table if not exists fts_map(rid integer primary key, id text unique);
    create table if not exists files(key text primary key, src text, session text, mtime real);
    create table if not exists file_state(key text primary key, size integer, prefix_hash text, updated real);
    create table if not exists chunk_status(id text primary key, superseded integer default 0, raw_seq text);
    """
    )
    return c


def _delete_fts_for_id(c, cid):
    r = c.execute("select rid from fts_map where id=?", (cid,)).fetchone()
    if r:
        old = c.execute("select user, reply, project from chunks where id=?", (cid,)).fetchone()
        if old:
            c.execute("insert into fts(fts, rowid, tok) values('delete', ?, ?)", (r[0], " ".join(toks((old[0] or "") + " " + (old[1] or "") + " " + (old[2] or "")))))
        c.execute("delete from fts_map where rid=?", (r[0],))


def drop_session(c, src, session, soft=False):
    ids = [r[0] for r in c.execute("select id from chunks where src=? and session=?", (src, session))]
    for i in ids:
        _delete_fts_for_id(c, i)
        if soft:
            c.execute(
                "insert into chunk_status(id, superseded, raw_seq) values(?,1,'') "
                "on conflict(id) do update set superseded=1",
                (i,),
            )
    if not soft:
        c.execute("delete from chunks where src=? and session=?", (src, session))
        c.execute("delete from chunk_status where id like ?", (f"{src}:{session}:%",))


def known_identity(c, key, src, session):
    r = c.execute("select src, session from files where key=?", (key,)).fetchone()
    if not r:
        return src, session
    old_src, old_sess = r
    fam = src.split("-", 1)[-1]
    hit = c.execute(
        "select src from chunks where session=? and (src=? or src like ?) limit 1",
        (old_sess, old_src, f"%-{fam}"),
    ).fetchone()
    return (hit[0] if hit else old_src), old_sess


def build(full=False):
    c = conn()
    if full:
        c.executescript(
            "delete from chunks; insert into fts(fts) values('delete-all'); "
            "delete from fts_map; delete from files; delete from file_state; delete from chunk_status;"
        )
    seen = {r[0]: r[1] for r in c.execute("select key, mtime from files")}
    prev_state = {r[0]: (r[1], r[2]) for r in c.execute("select key, size, prefix_hash from file_state")}
    todo, keys = [], set()
    for t in sources():
        if t[3] in keys:
            continue
        keys.add(t[3])
        todo.append(t)
    todo.sort(key=lambda s: (rank(s[0]), s[4]))
    added = skipped = sess = soft_rewrites = 0
    for src, session, project, key, mtime, evf in todo:
        if seen.get(key) == mtime:
            continue
        src, session = known_identity(c, key, src, session)
        is_file = os.path.isfile(key)
        rewritten = False
        if is_file:
            sz, ph = _file_prefix_hash(key)
            old_sz, old_ph = prev_state.get(key, (0, ""))
            # 文件头部 4KB 哈希变化或被截断（如 /compact）：软归档旧切片，防止已引用的历史锚点物理丢失
            if old_ph and (ph != old_ph or sz < old_sz) and src not in kb_config.NON_CONVERSATION_SRCS:
                rewritten = True
                soft_rewrites += 1
        drop_session(c, src, session, soft=rewritten)
        sess += 1
        for seq, raw_seq, ts, user, reply, cmds in exchanges_with_raw_seq(list(evf())):
            user, reply = redact(user).strip(), redact(reply)
            if len(user) < 2 and not reply:
                continue
            h = hashlib.sha1((norm(user)[:400] + "\x00" + norm(reply)[:400]).encode()).hexdigest()
            cid = f"{src}:{session}:{seq}"
            date = dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else ""
            if rewritten:
                # 若旧行仍以同 ID 存在（被软归档），用带后缀的唯一 ID 记录新版本，保留历史原行不断链
                exists = c.execute("select 1 from chunks where id=?", (cid,)).fetchone()
                if exists:
                    cid = f"{src}:{session}:r{seq}"
            try:
                c.execute(
                    "insert into chunks values(?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, src, session, project, ts or 0, date, seq, user, reply, json.dumps([redact(x) for x in cmds], ensure_ascii=False), h),
                )
            except sqlite3.IntegrityError:
                skipped += 1
                continue
            c.execute("insert or replace into chunk_status(id, superseded, raw_seq) values(?,0,?)", (cid, raw_seq))
            rid = c.execute("insert into fts_map(id) values(?)", (cid,)).lastrowid
            c.execute("insert into fts(rowid, tok) values(?, ?)", (rid, " ".join(toks(user + " " + reply + " " + project))))
            added += 1
        c.execute("insert or replace into files values(?,?,?,?)", (key, src, session, mtime))
        if is_file:
            sz, ph = _file_prefix_hash(key)
            c.execute("insert or replace into file_state values(?,?,?,?)", (key, sz, ph, time.time()))
        if sess % 50 == 0:
            c.commit()
    gone = 0
    for key, src, session in c.execute("select key, src, session from files where src='yuque-doc'").fetchall():
        if not os.path.exists(key):
            drop_session(c, src, session)
            c.execute("delete from files where key=?", (key,))
            gone += 1
    c.commit()
    msg = f"收录完成：处理 {sess} 个会话，新增片段 {added}，重复跳过 {skipped}"
    if soft_rewrites:
        msg += f"，文件改写软重导 {soft_rewrites} 个"
    if gone:
        msg += f"，移除已删除的外部文档 {gone} 篇"
    print(msg)


# ---------------- 检索 ----------------
def _snip(text, qt, n):
    t = norm(text)
    pos = min([p for p in (t.lower().find(x) for x in qt) if p >= 0] or [0])
    a = max(0, pos - n // 3)
    return ("…" if a else "") + t[a:a + n] + ("…" if a + n < len(t) else "")


def search(q, k=8, src=None, project=None, since=None, include_superseded=False):
    c = conn()
    qt = list(dict.fromkeys(toks(q)))
    if not qt:
        return []
    match = " OR ".join('"' + t.replace('"', "") + '"' for t in qt)
    rows = c.execute(
        """select m.id, bm25(fts) from fts join fts_map m on m.rid = fts.rowid
           where fts match ? order by bm25(fts) limit 400""",
        (match,),
    ).fetchall()
    now = dt.datetime.now().timestamp()
    out = []
    for cid, bm in rows:
        if not include_superseded:
            st = c.execute("select superseded from chunk_status where id=?", (cid,)).fetchone()
            if st and st[0]:
                continue
        r = c.execute("select src, project, ts, date, user, reply from chunks where id=?", (cid,)).fetchone()
        if not r:
            continue
        s_, p_, ts, date, user, reply = r
        if src and s_ != src:
            continue
        if project and project not in (p_ or ""):
            continue
        if since and date < since:
            continue
        body = (user + " " + reply).lower()
        cover = sum(1 for t in qt if t in body) / len(qt)
        age = max(0, (now - (ts or 0)) / 86400)
        score = -bm * (0.5 + cover) * (1 + 0.5 * math.exp(-age / 60))
        out.append((score, cid, s_, p_, date, user, reply))
    out.sort(key=lambda x: -x[0])
    return out[:k]


def search_wiki(q, k=6, exclude_history=True):
    """内置零守护进程 Wiki 检索（MVP 单文件模式）：基于页面与非历史区块的词项覆盖度打分。"""
    qt = list(dict.fromkeys(toks(q)))
    if not qt or not os.path.isdir(WIKI):
        return []
    results = []
    for sub in ("projects", "entities", "concepts", "queries", "lessons"):
        for f in glob.glob(os.path.join(WIKI, sub, "*.md")):
            rel = os.path.relpath(f, WIKI).replace("\\", "/")
            text = open(f, encoding="utf-8", errors="ignore").read()
            if exclude_history:
                parts = []
                for sec in re.split(r"(?m)^(?=## )", text):
                    head = sec.splitlines()[0].lstrip("#> ").strip() if sec.strip() else ""
                    if re.match(r"^(?:历史|已废弃|history|archived)\b", head, re.I):
                        continue
                    parts.append(sec)
                text = "\n".join(parts)
            low = text.lower()
            hits = sum(1 for t in qt if t in low)
            if not hits:
                continue
            stem = os.path.basename(f)[:-3].lower()
            title_bonus = 0.35 if any(t in stem for t in qt) else 0.0
            score = min(1.0, (hits / len(qt)) * 0.75 + title_bonus)
            results.append({"file": f"wiki/{rel}", "score": round(score, 4)})
    results.sort(key=lambda x: (-x["score"], x["file"]))
    return results[:k]


def cmd_search(argv):
    k = int(argv[argv.index("-k") + 1]) if "-k" in argv else 8
    opt = lambda f: argv[argv.index(f) + 1] if f in argv else None
    skip = {i for f in ("-k", "--src", "--project", "--since") if f in argv for i in (argv.index(f), argv.index(f) + 1)}
    q = " ".join(a for i, a in enumerate(argv) if i not in skip).strip()
    res = search(q, k, opt("--src"), opt("--project"), opt("--since"))
    if not res:
        print("未检索到匹配内容。")
        return
    qt = [t.lower() for t in toks(q)]
    for n, (sc, cid, s_, p_, date, user, reply) in enumerate(res, 1):
        print(f"[{n}] {date} · {s_} · {p_ or '-'} · {cid}")
        print(f"    问：{_snip(user, qt, 150)}")
        if reply:
            print(f"    答：{_snip(reply, qt, 220)}")
    print("\n查看全文：kb open <id> [--around 2]")


def cmd_open(argv):
    cid = argv[0]
    around = int(argv[argv.index("--around") + 1]) if "--around" in argv else 0
    c = conn()
    r = c.execute("select src, session, seq from chunks where id=?", (cid,)).fetchone()
    if not r:
        print("未找到该 ID 对应的记录")
        return
    for x in c.execute(
        "select id, date, project, user, reply, cmds from chunks where src=? and session=? and seq between ? and ? order by seq",
        (r[0], r[1], r[2] - around, r[2] + around),
    ):
        mark = "▶ " if x[0] == cid else ""
        print(f"===== {mark}{x[0]} · {x[1]} · {x[2] or '-'}\n问：{x[3]}\n")
        cm = json.loads(x[5] or "[]")
        if cm:
            print("命令调用：" + " | ".join(cm) + "\n")
        print(f"答：{x[4]}\n")


def cmd_stats():
    c = conn()
    for s, n, a, b in c.execute("select src, count(*), min(date), max(date) from chunks group by src order by src"):
        print(f"{s:14} {n:>7} 条  {a} ~ {b}")
    print("合计总片段数:", c.execute("select count(*) from chunks").fetchone()[0])


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        sys.exit(0)
    if a[0] == "build":
        build("--full" in a)
    elif a[0] == "search":
        cmd_search(a[1:])
    elif a[0] == "wiki-search":
        k = int(a[a.index("-k") + 1]) if "-k" in a else 6
        q = " ".join(x for i, x in enumerate(a[1:]) if x != "-k" and (i == 0 or a[i] != "-k"))
        print(json.dumps(search_wiki(q, k), ensure_ascii=False, indent=2))
    elif a[0] == "open":
        cmd_open(a[1:])
    elif a[0] == "stats":
        cmd_stats()
    else:
        print(__doc__)

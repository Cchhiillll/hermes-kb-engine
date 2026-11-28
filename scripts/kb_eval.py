#!/usr/bin/env python3
"""动态检索与召回质量评测（v2：Eval v2）。

覆盖三项核心指标（不仅测招回，还测误注入与防过时）：
1. 召回率（pass@1 / pass@5 / pass@10 / MRR）：正样本（expect 非空）命中排位；
2. 无关注入噪音率（fp_rate）：负样本（expect 为空数组 []，如纯闲聊）是否被错误注入（目标 ≤ 5%）；
3. 时效一致性（freshness_acc）：带 forbidden（过期旧事实词）断言的样本是否未将已失效内容召回。

支持从真实 `recall_hits.jsonl` 半自动导出候选样本，避免评测集僵死在几道手工题上：
  kb_eval.py [--golden PATH] [--backend qmd|kb|sqlite] [--k 10] [--no-save]
  kb_eval.py export-candidates [--limit 20] [--out PATH]
"""
import hashlib
import importlib.util
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import kb_config

KS = (1, 5, 10)


def load_golden(path):
    items = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        it = json.loads(line)
        exp = it.get("expect", [])
        if isinstance(exp, str):
            exp = [exp]
        it["expect"] = [e.removeprefix("qmd://") for e in exp]
        items.append(it)
    return items


def _recall_logic():
    for p in (
        os.path.join(_HERE, "..", "plugins", "kb-recall", "logic.py"),
        os.path.join(kb_config.load().hermes_home, "plugins", "kb-recall", "logic.py"),
    ):
        p = os.path.realpath(p)
        if os.path.exists(p):
            spec = importlib.util.spec_from_file_location("kb_recall_logic_eval", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError("找不到 kb-recall/logic.py")


def search_qmd(q, collections, k):
    lg = _recall_logic()
    hits = lg._query(q, collections or lg.COLLECTIONS) if hasattr(lg, "_query") else lg._search(q)
    return [(h.get("file") or "").removeprefix("qmd://") for h in hits][:k]


def search_kb(q, collections, k):
    for p in (os.path.join(_HERE, "..", "kb"), os.path.expanduser("~/brain/kb")):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import kb
    return [r[1] for r in kb.search(q, k)]


def search_sqlite_wiki(q, collections, k):
    for p in (os.path.join(_HERE, "..", "kb"), os.path.expanduser("~/brain/kb")):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import kb
    return [h["file"] for h in kb.search_wiki(q, k=k, exclude_history=True)]


BACKENDS = {"qmd": search_qmd, "kb": search_kb, "sqlite": search_sqlite_wiki}


def rank_of(results, expect):
    for i, r in enumerate(results, 1):
        if any(r == e or r.endswith("/" + e) for e in expect):
            return i
    return None


def evaluate(items, backend="qmd", k=10, searcher=None):
    rows = []
    pos_rows, neg_rows, fresh_rows = [], [], []
    for it in items:
        be = it.get("backend") or backend
        fn = searcher or BACKENDS[be]
        try:
            res = fn(it["q"], it.get("collections"), max(k, max(KS)))
            err = ""
        except Exception as e:
            res, err = [], str(e)[:120]
        exp = it["expect"]
        forbidden = it.get("forbidden") or []
        if exp:
            rk = rank_of(res, exp)
            row = {"q": it["q"], "kind": "pos", "backend": be, "rank": rk, "top": res[:5], "error": err}
            pos_rows.append(row)
        else:
            fp = bool(res)
            row = {"q": it["q"], "kind": "neg", "backend": be, "rank": None, "false_positive": fp, "top": res[:5], "error": err}
            neg_rows.append(row)
        if forbidden:
            violated = any(any(fb in r for r in res[:5]) for fb in forbidden)
            row["freshness_ok"] = not violated
            fresh_rows.append(row)
        rows.append(row)

    np = max(len(pos_rows), 1)
    summary = {f"pass@{kk}": round(sum(1 for r in pos_rows if r["rank"] and r["rank"] <= kk) / np, 4) for kk in KS}
    summary["mrr"] = round(sum(1 / r["rank"] for r in pos_rows if r["rank"]) / np, 4)
    summary["n"] = len(rows)
    summary["n_pos"] = len(pos_rows)
    summary["n_neg"] = len(neg_rows)
    summary["fp_rate"] = round(sum(1 for r in neg_rows if r.get("false_positive")) / len(neg_rows), 4) if neg_rows else 0.0
    summary["freshness_acc"] = (
        round(sum(1 for r in fresh_rows if r.get("freshness_ok")) / len(fresh_rows), 4) if fresh_rows else 1.0
    )
    summary["errors"] = sum(1 for r in rows if r["error"])
    return summary, rows


def export_candidates(limit=20, log_path=None, out_path=None):
    """从真实 recall_hits.jsonl 抽样候选评测条目，帮助动态扩充 golden.jsonl。"""
    cfg = kb_config.load()
    log_path = log_path or cfg.recall_log
    if not os.path.exists(log_path):
        return []
    seen, out = set(), []
    for line in reversed(open(log_path, encoding="utf-8").read().splitlines()):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        qh = r.get("q_hash")
        if not qh or qh in seen:
            continue
        seen.add(qh)
        hits = [h.get("file") for h in r.get("hits") or [] if h.get("file")]
        out.append({"q_hash": qh, "collections": r.get("collections") or ["wiki"], "expect": hits[:2], "q": "<请填真实查询词>"})
        if len(out) >= limit:
            break
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            for item in out:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    return out


def _history(path):
    try:
        return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
    except OSError:
        return []


def latest_regressed(eval_dir=None):
    h = _history(os.path.join(eval_dir or kb_config.load().eval_dir, "history.jsonl"))
    return bool(h and h[-1].get("regressed"))


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    cfg = kb_config.load()
    opt = lambda f, d=None: a[a.index(f) + 1] if f in a else d
    if a and a[0] == "export-candidates":
        lim = int(opt("--limit", 20))
        out_p = opt("--out", os.path.join(cfg.eval_dir, "candidates.jsonl"))
        cands = export_candidates(limit=lim, out_path=out_p)
        print(f"已导出 {len(cands)} 条候选评测样本 → {out_p}")
        return 0
    golden = opt("--golden", os.path.join(cfg.eval_dir, "golden.jsonl"))
    backend = opt("--backend", "qmd")
    k = int(opt("--k", 10))
    if not os.path.exists(golden):
        print(f"没有评测集：{golden}（参考 eval/golden.example.jsonl 建立 30~50 条动态回归集）")
        return 1
    items = load_golden(golden)
    summary, rows = evaluate(items, backend, k)
    gid = hashlib.sha1(open(golden, "rb").read()).hexdigest()[:10]
    hist_path = os.path.join(cfg.eval_dir, "history.jsonl")
    prev = next((h for h in reversed(_history(hist_path)) if h.get("golden") == gid and h.get("backend") == backend), None)
    tol = float(os.environ.get("KB_EVAL_TOLERANCE") or 0.05)
    regressed = bool(
        prev
        and (
            summary["pass@5"] < prev["pass@5"] - tol
            or summary["fp_rate"] > prev.get("fp_rate", 0.0) + tol
            or summary["freshness_acc"] < prev.get("freshness_acc", 1.0) - tol
        )
    )
    print(
        f"评测 {len(items)} 题（{backend}）："
        + "，".join(f"{kk} {summary[kk]:.0%}" for kk in ("pass@1", "pass@5", "pass@10"))
        + f"，MRR {summary['mrr']:.3f}，误注入率 {summary['fp_rate']:.0%}，时效一致 {summary['freshness_acc']:.0%}"
        + ("（退步了）" if regressed else "")
    )
    if "--no-save" not in a:
        os.makedirs(cfg.eval_dir, exist_ok=True)
        rec = {"ts": time.strftime("%F %T"), "golden": gid, "backend": backend, **summary, "regressed": regressed}
        json.dump({"summary": rec, "rows": rows}, open(os.path.join(cfg.eval_dir, "last.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        with open(hist_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return 2 if regressed else 0


if __name__ == "__main__":
    sys.exit(main())

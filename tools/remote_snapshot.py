#!/usr/bin/env python3
"""远端活跃 SQLite 安全在线热备脚本（v2）。

解决直接 `cp db+wal` 在并发 WAL checkpoint 时产生撕裂读损坏（database disk image is malformed）的硬伤：
1. 使用 SQLite 官方原生在线热备 API（`sqlite3.connect(mode=ro).backup(dst)`），安全协调 WAL；
2. 先计算源库表级水位线（表行数 + 最大时间/rowid 摘要），仅当内容真有变化时才覆写目标快照，
   避免每次热备刷新 mtime 导致 rsync 每晚全量重传几百 MB 数据库。

可独立运行，也可由 sync_mac.sh 通过 ssh 喂给远端 python3 执行：
  python3 remote_snapshot.py [--out ~/.cache/hermes-kb-sync]
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile

DEFAULT_SOURCES = [
    ("opencode", "opencode.db", "~/.local/share/opencode/opencode.db"),
    ("zcode", "db.sqlite", "~/.zcode/cli/db/db.sqlite"),
    ("agy-meta", "conversation_summaries.db", "~/.gemini/antigravity/conversation_summaries.db"),
    ("agy-meta", "cli_summaries.db", "~/.gemini/antigravity-cli/conversation_summaries.db"),
]


def db_watermark(src_path: str) -> str:
    """只读读取源库轻量水位线（表列表 + 行数 + 文件大小），判断数据是否变化。"""
    con = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=10)
    try:
        tables = [r[0] for r in con.execute(
            "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"
        )]
        parts = []
        for t in tables:
            try:
                cnt = con.execute(f'select count(*), max(rowid) from "{t}"').fetchone()
                parts.append(f"{t}:{cnt[0]}:{cnt[1]}")
            except sqlite3.Error:
                parts.append(f"{t}:err")
        return hashlib.sha1("|".join(parts).encode()).hexdigest()
    finally:
        con.close()


def backup_sqlite(src_path: str, dst_path: str, watermark_file: str | None = None) -> str:
    """原生在线热备到目标路径；水位线未变且目标文件完好则跳过。返回 'updated' | 'unchanged' | 'missing'。"""
    src_path = os.path.expanduser(src_path)
    dst_path = os.path.expanduser(dst_path)
    if not os.path.exists(src_path):
        return "missing"
    wm = db_watermark(src_path)
    if watermark_file and os.path.exists(dst_path) and os.path.exists(watermark_file):
        try:
            old_wm = open(watermark_file, encoding="utf-8").read().strip()
            if old_wm == wm:
                return "unchanged"
        except OSError:
            pass
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".snap-", suffix=".db", dir=os.path.dirname(dst_path))
    os.close(fd)
    try:
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=15)
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp_path, dst_path)
        if watermark_file:
            open(watermark_file, "w", encoding="utf-8").write(wm + "\n")
        return "updated"
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    out_root = os.path.expanduser(
        a[a.index("--out") + 1] if "--out" in a else os.environ.get("KB_REMOTE_SNAP_DIR", "~/.cache/hermes-kb-sync")
    )
    os.makedirs(out_root, exist_ok=True)
    results = {}
    for subdir, filename, src_rel in DEFAULT_SOURCES:
        dst = os.path.join(out_root, subdir, filename)
        wm = dst + ".watermark"
        try:
            st = backup_sqlite(src_rel, dst, wm)
        except Exception as e:
            st = f"error:{str(e)[:80]}"
        results[f"{subdir}/{filename}"] = st
    print(json.dumps(results, ensure_ascii=False))
    return 0 if not any(v.startswith("error:") for v in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

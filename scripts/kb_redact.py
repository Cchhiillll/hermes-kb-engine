#!/usr/bin/env python3
"""分级脱敏与零泄露发布扫描门禁（v2）。

两级职责分离：
1. Level 1 · 私有库入库脱敏（redact_secrets）：
   只脱敏高置信度凭据（API Key / Bearer / JWT / PEM 私钥 / .env 赋值 / 证件银行卡号），
   刻意保留 Git Commit SHA、Docker Container ID、排查所需的内网拓扑端口，避免误伤技术可用性。
2. Level 2 · 跨仓导出/公开分享扫描（scan_repo）：
   全量检查内网/Tailscale IP、绝对用户家目录、IM 平台 ID（ou_* / 雪花 ID）、SSH 密钥名（*.pem）、
   密钥凭据模式，以及从仓外文件（默认 ~/.config/hermes-kb/denylist.txt）加载的自定义敏感词。
   私有敏感词表绝不入源码仓，消除 DENYLIST 自泄密陷阱。

用法：
  python3 scripts/kb_redact.py scan [目录] [--denylist /path/to/denylist.txt]
"""
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# ---------- Level 1：高置信度凭据脱敏（入私有库用） ----------
_SECRET_RULES = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "<privkey>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "<jwt>"),
    (re.compile(r"\b(sk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]{10,}\b"), r"\1***"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{6})[A-Za-z0-9]{20,}\b"), r"\1***"),
    (re.compile(r"\b(AKIA[0-9A-Z]{4})[0-9A-Z]{12}\b"), r"\1***"),
    (
        re.compile(
            r"(?i)(password|passwd|secret|token|api[_-]?key|authorization)"
            r"(\s*[:=]\s*|\s+bearer\s+)(['\"]?)([^\s'\"<>]{6,})\3"
        ),
        r"\1\2\3<redacted>\3",
    ),
    # 18 位中国大陆身份证号（简单出生年份 19xx/20xx 约束，避免误伤长数字串）
    (re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"), "<id_card>"),
]


def redact_secrets(text: str) -> str:
    """Level 1：只脱敏高置信度凭据，保留 Commit SHA / 容器 ID / 内网端口等工程信息。"""
    if not text:
        return ""
    s = str(text)
    for rx, rep in _SECRET_RULES:
        s = rx.sub(rep, s)
    return s


# ---------- Level 2：跨仓导出/公开分享扫描（Fail-Closed） ----------
_EXPORT_PATTERNS = [
    ("private_ipv4", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ("tailscale_ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("abs_user_path", re.compile(r"(?:/Users/(?!example\b|demo\b|alice\b|user\b)[A-Za-z0-9._\-]+|/home/(?!ci_runner_xxx\b|example\b|demo\b|user\b|alice\b)[A-Za-z0-9._\-]+)")),
    ("im_open_id", re.compile(r"\bou_[A-Za-z0-9]{12,}\b")),
    ("ssh_pem_key", re.compile(r"[A-Za-z0-9._\-/]+\.pem\b")),
    ("api_key_like", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
]

_SCAN_EXTS = (".py", ".sh", ".md", ".json", ".toml", ".yaml", ".yml", ".example", ".txt")
_SKIP_DIRS = {".git", "__pycache__", ".venv", ".pytest_cache", "node_modules", ".cache"}


def load_denylist(path=None):
    """读取仓外私有敏感词表（每行一个词，# 开头为注释）。文件不存在返回空列表。"""
    if path is None:
        try:
            import kb_config
            path = kb_config.load().denylist_file
        except Exception:
            path = os.path.expanduser("~/.config/hermes-kb/denylist.txt")
    path = os.path.expanduser(path)
    if not path or not os.path.exists(path):
        return []
    words = []
    for line in open(path, encoding="utf-8", errors="ignore"):
        w = line.strip()
        if w and not w.startswith("#"):
            words.append(w)
    return words


def scan_text(text: str, denylist=()):
    """扫描单段文本，返回 [(规则名, 命中片段), ...]。"""
    hits = []
    for name, rx in _EXPORT_PATTERNS:
        for m in rx.finditer(text):
            hits.append((name, m.group(0)))
    low = text.lower()
    for w in denylist:
        if w.lower() in low:
            hits.append(("denylist", w))
    return hits


def scan_repo(root: str, denylist_path=None, include_tests=False):
    """递归扫描目录，返回 [(相对路径, 行号, 规则名, 命中片段), ...]。"""
    denylist = load_denylist(denylist_path)
    findings = []
    root = os.path.abspath(root)
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and (include_tests or d != "tests")]
        for fn in sorted(files):
            if not fn.endswith(_SCAN_EXTS):
                continue
            full = os.path.join(cur, fn)
            rel = os.path.relpath(full, root)
            # 跳过脱敏器自身正则定义文件，避免正则字面量误报
            if rel.replace("\\", "/") == "scripts/kb_redact.py":
                continue
            try:
                lines = open(full, encoding="utf-8", errors="ignore").read().splitlines()
            except OSError:
                continue
            for idx, line in enumerate(lines, 1):
                if "kb-redact: allow" in line:
                    continue
                for rule, val in scan_text(line, denylist):
                    findings.append((rel, idx, rule, val))
    return findings


def main(argv=None):
    a = sys.argv[1:] if argv is None else argv
    if not a or a[0] != "scan":
        print(__doc__)
        return 1
    target = "."
    denylist_path = None
    include_tests = "--include-tests" in a
    i = 1
    while i < len(a):
        if a[i] == "--denylist" and i + 1 < len(a):
            denylist_path = a[i + 1]
            i += 2
        elif a[i].startswith("--"):
            i += 1
        else:
            target = a[i]
            i += 1
    findings = scan_repo(target, denylist_path=denylist_path, include_tests=include_tests)
    if not findings:
        print("零泄露扫描通过：0 命中")
        return 0
    for rel, idx, rule, val in findings[:50]:
        print(f"✗ {rel}:{idx} [{rule}] {val}")
    if len(findings) > 50:
        print(f"… 共 {len(findings)} 处命中")
    return 1


if __name__ == "__main__":
    sys.exit(main())

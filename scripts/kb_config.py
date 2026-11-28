#!/usr/bin/env python3
"""知识库统一配置（v2）：所有脚本统一从此处读取路径、模型端点、检索与自我成长边界开关。

优先级：环境变量 > 配置文件 > 默认值。
配置文件：$KB_CONFIG，默认 ~/.config/hermes-kb/config.toml（Python 3.11+ tomllib）。
安全边界：密钥（OPENAI_API_KEY、YUQUE_TOKEN 等）只从环境变量或 env 文件读取，
配置文件里写了也会被显式忽略，避免密钥进入版本控制。

  python3 kb_config.py          打印当前生效的配置（不打印密钥）
  python3 kb_config.py get KEY  只打印一个配置项（给 shell 脚本用；不能取密钥）
"""
import os
import sys

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

NON_CONVERSATION_SRCS = ("page", "yuque-doc")
SECRET_KEYS = {"api_key", "openai_api_key", "yuque_token", "token", "password"}
DEFAULT_LESSONS_DOMAINS = "通用,运维,网络,数据库,部署,检索,安全,工具链,自动化,架构"

# 键 -> (环境变量名列表（前面的优先，后面的兼容旧名）, 默认值)
_SPEC = {
    "brain_dir": (["KB_BRAIN_DIR"], "~/brain"),
    "db": (["KB_DB", "KB_DB_PATH"], "{brain_dir}/kb/kb.sqlite"),
    "wiki_dir": (["KB_WIKI_DIR", "WIKI_DIR"], "{brain_dir}/wiki"),
    "raw_dir": (["RAW_DIR"], "{brain_dir}/raw/conversations"),
    "batch_dir": (["KB_BATCH_DIR"], "{brain_dir}/kb/batches"),
    "stage_dir": (["KB_STAGE"], "{brain_dir}/kb/staging"),
    "lock_file": (["KB_LOCK"], "{brain_dir}/kb/write.lock"),
    "now_file": (["KB_NOW_FILE"], "{brain_dir}/kb/now.md"),
    "state_dir": (["KB_STATE_DIR"], "{brain_dir}/.state"),
    "cache_dir": (["KB_CACHE_DIR"], "{brain_dir}/.cache"),
    "sync_dir": (["MAC_SYNC_DIR", "KB_SYNC_DIR"], "~/agent_sync"),
    "hermes_home": (["HERMES_HOME"], "~/.hermes"),
    "pending_dir": (["KB_PENDING_DIR"], "{hermes_home}/pending/skills"),
    "denylist_file": (["KB_DENYLIST"], "~/.config/hermes-kb/denylist.txt"),
    # 会话 cwd 落在这个目录下时，取下一级目录名当「项目」；空 = 不识别项目
    "project_root": (["KB_PROJECT_ROOT"], ""),
    # 来源前缀：本机记 <local_prefix>-xxx，远端同步记 <sync_prefix>-xxx
    "local_prefix": (["KB_LOCAL_PREFIX"], "tp"),
    "sync_prefix": (["KB_SYNC_PREFIX"], "mac"),
    # Agent 主库 / 各 profile 采集的真人交互渠道（逗号分隔；cron/子代理始终排除）
    "hermes_sources": (["KB_HERMES_SOURCES"], "chat,cli,feishu,discord"),
    "profile_sources": (["KB_PROFILE_SOURCES"], "chat,discord"),
    "openclaw_user_prefix": (["KB_OPENCLAW_USER_PREFIX"], ""),
    # 检索层（v2 正交索引 + 轻量双时态 + 拒答阈值）
    "retrieval_backend": (["KB_RETRIEVAL_BACKEND"], "qmd"),
    "mcp_url": (["KB_MCP_URL"], "http://127.0.0.1:8181/mcp"),
    "rerank": (["KB_RERANK"], "0"),
    "exclude_history_from_vec": (["KB_EXCLUDE_HISTORY_VEC"], "1"),
    "recall_min_score": (["KB_RECALL_MIN_SCORE"], "0.55"),
    "recall_max_tokens": (["KB_RECALL_MAX_TOKENS"], "1200"),
    "recall_log": (["KB_RECALL_LOG"], "{brain_dir}/kb/recall_hits.jsonl"),
    "eval_dir": (["KB_EVAL_DIR"], "{brain_dir}/kb/eval"),
    # 模型：单一 OpenAI 兼容端点（无写死厂商或模型名）
    "model": (["KB_MODEL"], ""),
    "provider": (["KB_PROVIDER"], "custom"),
    "base_url": (["OPENAI_BASE_URL"], ""),
    # 自我成长硬边界（v2）
    "lessons_domains": (["KB_LESSONS_DOMAINS"], DEFAULT_LESSONS_DOMAINS),
    "lessons_max": (["KB_LESSONS_MAX"], "50"),
    "skill_max_lines": (["KB_SKILL_MAX_LINES"], "150"),
    "active_skills_max": (["KB_ACTIVE_SKILLS_MAX"], "30"),
    "skill_archive_idle_days": (["KB_SKILL_ARCHIVE_DAYS"], "60"),
    # 可选外部文档源（如语雀导出）
    "yuque_tool": (["KB_YUQUE_TOOL"], ""),
    "yuque_export_dir": (["KB_YUQUE_EXPORT_DIR"], "{brain_dir}/sources/yuque-export"),
    "yuque_dir": (["KB_YUQUE_DIR"], "{brain_dir}/sources/yuque"),
    "yuque_base_url": (["KB_YUQUE_BASE_URL"], ""),
}


def _config_file():
    return os.path.expanduser(os.environ.get("KB_CONFIG") or "~/.config/hermes-kb/config.toml")


def _file_values():
    path = _config_file()
    if not tomllib or not os.path.exists(path):
        return {}
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError) as e:
        print(f"[kb_config] 配置文件读取失败，忽略：{path}（{e}）", file=sys.stderr)
        return {}
    flat = {}
    for k, v in data.items():
        if isinstance(v, dict):
            for k2, v2 in v.items():
                flat.setdefault(k2, v2)
                flat[f"{k}_{k2}"] = v2
        else:
            flat[k] = v
    return {k: v for k, v in flat.items() if k.lower() not in SECRET_KEYS}


class Config(dict):
    __getattr__ = dict.__getitem__


def load():
    fv = _file_values()
    out = {}
    for key, (envs, default) in _SPEC.items():
        val = next((os.environ[e] for e in envs if os.environ.get(e) not in (None, "")), None)
        if val is None:
            val = fv.get(key, default)
        if isinstance(val, bool):
            val = "1" if val else "0"
        elif isinstance(val, (int, float)):
            val = str(val)
        elif isinstance(val, list):
            val = ",".join(str(x) for x in val)
        out[key] = val
    for _ in range(3):
        for k, v in list(out.items()):
            if isinstance(v, str) and "{" in v:
                try:
                    out[k] = v.format(**out)
                except KeyError:
                    pass
    path_keys = {
        "brain_dir", "db", "wiki_dir", "raw_dir", "batch_dir", "stage_dir",
        "lock_file", "now_file", "state_dir", "cache_dir", "sync_dir", "hermes_home",
        "pending_dir", "denylist_file", "project_root", "recall_log", "eval_dir",
        "yuque_export_dir", "yuque_dir",
    }
    for k in path_keys:
        if out.get(k):
            out[k] = os.path.expanduser(out[k])
    return Config(out)


def _read_env_file(path):
    vals = {}
    if not path or not os.path.exists(path):
        return vals
    try:
        for line in open(path, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                vals[k] = v
    except OSError:
        pass
    return vals


def hermes_env():
    cfg = load()
    vals = {}
    for p in (
        os.path.join(cfg.hermes_home, ".env"),
        os.path.expanduser(os.environ.get("KB_ENV_FILE") or "~/.config/hermes-kb/env"),
    ):
        vals.update(_read_env_file(p))
    return vals


def secret(name):
    return os.environ.get(name) or hermes_env().get(name, "")


def non_conversation_sql(col="src"):
    vals = ",".join(repr(x) for x in NON_CONVERSATION_SRCS)
    return f"{col} not in ({vals})"


if __name__ == "__main__":
    cfg = load()
    a = sys.argv[1:]
    if len(a) >= 2 and a[0] == "get":
        k = a[1]
        if k.lower() in SECRET_KEYS:
            print("拒绝输出密钥配置项", file=sys.stderr)
            sys.exit(2)
        if k not in cfg:
            print(f"未知配置项：{k}", file=sys.stderr)
            sys.exit(1)
        print(cfg[k])
    else:
        for k, v in sorted(cfg.items()):
            print(f"{k} = {v}")

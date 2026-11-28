#!/usr/bin/env python3
"""知识库模型选择（v2）：彻底解耦，只认单一 OpenAI 兼容端点，零私有供应商/模型写死。

  export KB_MODEL="your-model-name"          # 必填
  export OPENAI_BASE_URL="https://api.../v1" # 必填
  export OPENAI_API_KEY="..."                # 密钥只放环境变量或 ~/.config/hermes-kb/env

pick() 返回 (名字, 模型, provider, 说明)；未配好时名字为 None，调用方自动让路、不叫醒模型。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_config


def pick():
    cfg = kb_config.load()
    base = (cfg.base_url or kb_config.hermes_env().get("OPENAI_BASE_URL", "")).strip()
    if cfg.model and base:
        return ("custom", cfg.model, cfg.provider or "custom", f"使用 KB_MODEL={cfg.model}（OpenAI 兼容端点）")
    notes = f"KB_MODEL{'已' if cfg.model else '未'}设置、OPENAI_BASE_URL{'已' if base else '未'}设置"
    return (None, None, None, notes)


if __name__ == "__main__":
    name, model, provider, notes = pick()
    print(f"选中：{name or '未就绪'}（模型: {model}, provider: {provider}, 状态: {notes}）")
    sys.exit(0 if name else 1)

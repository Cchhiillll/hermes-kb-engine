# Wiki Schema (v2)

## Domain
面向自主 AI Agent 的自增长、自愈型结构化 Markdown 知识库规范：沉淀项目、实体与服务、跨项目工程方法论、高价值问答结论及受控经验教训。

## 三层正交存储与不可变锚点
1. **Layer 1 · 原始语料层 (`raw/conversations/<source>/`)**：纯追加只读留底，不参与向量化；原文检索独占 `kb.sqlite` FTS5。
2. **Layer 2 · 索引层 (`kb.sqlite` + 可选 `QMD`)**：向量检索只服务精炼后的 `wiki/` 与稳定教训，建索引时默认过滤 `## 历史` 与已失效条目（轻量双时态）。
3. **Layer 3 · 活知识层 (`wiki/`)**：唯一纳入 Git 版本控制的核心资产；每条事实段尾强绑定不可变锚点 `^[kb:<source>:<session_id>:<raw_seq>]`。

## 目录结构与读写契约
- `projects/`：项目页（定义、带日期 `## 现状`、决策、`## 已知坑与排障`、`## 历史`）
- `entities/`：实体页（主机、服务/容器、工具、接口与渠道；自身排障同步写入本页）
- `concepts/`：跨项目通用工程方法与架构模式（禁止以规程/规范/铁律/准则命名孤立碎页）
- `queries/`：高价值综合问答结论回流（Query-to-Wiki 复利）
- `profile/`：双槽位背景与近况——**`profile/stable.md` 对日常自动并入严格只读**（疑似变化写进 `_meta/stable_proposals.md` 人工周审）；`profile/recent.md` 滚动更新动态近况
- `lessons/`：跨项目通用启发式教训（固定顶层域，由 `kb_lessons.py` 从 `_playbook.json` 渲染；草稿观察池默认不注入对话）
- `_meta/`：`map.md`（内联自动生成，严格 ≤30 行）、`stable_proposals.md`
- `_archive/`：被合并或废弃的旧页与快照

## Frontmatter 格式
```yaml
---
title: 页面标题
created: YYYY-MM-DD
updated: YYYY-MM-DD
type: project | entity | concept | query | profile
tags: [project, machine, service, tool, decision, howto, fix]
sources: [kb:local-cli:s1:0]
confidence: high | medium | low
---
```
每页首段需提供 `> 一句话：...` 摘要，供内联 `housekeep()` 确定性生成 `index.md`。

## 证据分级与防退化规则
- **依据分级（`basis`）**：`user`（用户明确陈述）/ `output`（可见命令输出或报错实测）/ `agent`（Agent 单方推断，必须保留 `（未核实）` 前缀且**严禁写入 `## 现状`**）。
- **静态知识 vs 实时现状**：易变状态条目必须标注 `截至 YYYY-MM-DD`（不晚于出处日期）；回答即时状态以现场实查为准。
- **反熵增门禁**：日常优先局部 `patch`（增量 Delta，防上下文塌陷）；单页超 400 行优先按主题物理拆分到子页，有效正文区保留 ≥85% 反引号具体项，`## 历史` 区块可自由精简；连续 2 次收敛失败进死信队列待人工处理。
- **严禁写入**：任何密钥、Token、私钥、个人敏感标识，以及“说话语气/沟通禁忌/自我检讨”类祈使规矩。

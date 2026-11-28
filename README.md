# Hermes KB Engine (v2)

> 一套 **100% 脱敏、零私有环境耦合、零第三方运行时依赖（纯 Python 3.11+ 标准库）** 的 Agent 外部知识库与克制型自我成长引擎。

完整架构剖析、2026 行业范式对标（Karpathy LLM Wiki / Letta Sleep-Time Compute / Zep-Graphiti 双时态 / Hindsight Standing Views / ACE Playbook）与三阶段落地路线图见 **[ARCHITECTURE.md](./ARCHITECTURE.md)**。

---

## 核心特性（v2）

1. **双仓物理隔离 + 四道零泄露防线**：
   - 通用引擎仓（本仓库）与私有数据仓（`~/brain`）彻底隔离；非敏感配置外置 `~/.config/hermes-kb/config.toml`，密钥仅走 `~/.config/hermes-kb/env`。
   - **分级脱敏**（`scripts/kb_redact.py`）：入私有库仅脱高置信凭据（API Key / JWT / PEM 私钥 / 证件号），不误伤 Commit SHA 与排查端口；跨仓分享/CI 跑全量扫描 + **仓外私有敏感词表**（`~/.config/hermes-kb/denylist.txt`，绝不入源码仓）。
2. **多源采集 + 原子热备 + 不可变锚点**：
   - 支持 Claude Code、Codex、DeepSeek Harness (v4)、Antigravity（优先官方结构化 `transcript_full.jsonl`）、OpenCode、ZCode、Grok、OpenClaw、Hermes 主库及外部文档源；
   - 活跃 SQLite 通过 `tools/remote_snapshot.py` 原生 `.backup()` 在线热备 + 水位线变更检测，根治 `cp db+wal` 撕裂读与无变化全量重传；
   - JSONL 头部 4KB 哈希监测改写并软归档旧行（`superseded`），防止已引用锚点断链；硬过滤 `cron_*` 会话与自动投递回声。
3. **每日单进程串行流水线 + 正交混合检索**：
   - `raw/` 仅进 `kb.sqlite` FTS5（取消原文向量化）；向量检索只服务精炼后的 `wiki/` 与稳定教训（默认过滤 `## 历史` 区块实现轻量双时态隔离）；
   - Phase 1 MVP 可直接用内置零守护进程 `sqlite` 模式，规模破千页再按需切换常驻 `QMD`（服务端与 CLI 双端强制 `rerank=false`）；
   - `wiki_feed.py --done` / `wiki_consolidate.py --done` 原子合入时**内联刷新** `index.md`、`_meta/map.md`（≤30 行）与 `log.md` 轮转，消灭独立定时任务抢锁；
   - `wiki_consolidate.py` 采用**分区反引号保留率校验**（排除 `## 历史` 防 Goodhart 死锁）+ **2 次失败进死信队列**。
4. **克制型、可验证的自我成长闭环**：
   - **先止血**：`memory.nudge_interval = 0` + 前台记忆写入防火墙（`scripts/memory_firewall.py`）拦禁令/语气规矩、去重与控字节；日常 `Merge` 严禁直接修改 `profile/stable.md`；
   - **Lessons v2**：客观排障直入 Wiki 实体页，跨项目通用策略走固定域观察池（草稿不注入对话）+ 四元组（`trigger / action / scope_version / evidence`）+ 高信号归因与有效率淘汰；
   - **Skills v2**：单技能 ≤150 行、常驻上限 30 个、候选一律进 `pending/skills/` 人工确认、60 天零调用冷归档至 `_archive/`；
   - **Eval v2 + Doctor**：动态回归评测覆盖 `pass@5`、误注入噪音率、时效一致性；`scripts/kb_doctor.py` 一键做启动期端到端自检。

---

## 快速上手（Phase 1 MVP，1～2 天跑通）

### 1. 初始化配置与私有数据仓
```bash
mkdir -p ~/.config/hermes-kb ~/brain/wiki/{projects,entities,concepts,queries,profile,lessons,_meta,_archive}
cp config.example.toml ~/.config/hermes-kb/config.toml
cp env.example ~/.config/hermes-kb/env && chmod 600 ~/.config/hermes-kb/env
cp wiki/SCHEMA.md ~/brain/wiki/SCHEMA.md

# 初始化私有数据仓（与本引擎仓严格分离）
cat > ~/brain/.gitignore <<'EOF'
.cache/
.state/
kb/*.sqlite*
kb/*.lock*
kb/batches/
kb/staging/
EOF
git -C ~/brain init
```

编辑 `~/.config/hermes-kb/config.toml` 与 `~/.config/hermes-kb/env`，填入任意 OpenAI 兼容端点与模型名。  
如需本地发布脱敏门禁，可在**仓外**新建 `~/.config/hermes-kb/denylist.txt`（每行一个需拦截的私有词，切勿提交到任何 Git 仓）。

### 2. 跑一次采集、入库、视图刷新与启动自检
```bash
# MVP 单文件零守护进程模式：无需先装 QMD
KB_RETRIEVAL_BACKEND=sqlite KB_SKIP_QMD=1 bash tools/nightly.sh

# 启动期端到端自检（校验地图、检索延迟 <2s、防火墙、.gitignore 与引擎仓零泄露）
python3 scripts/kb_doctor.py --repo .
```

### 3. 本地校验与测试套件
```bash
# 一键执行：Python 语法 + Bash 语法 + shellcheck + 零泄露扫描 + pytest 全量单测
bash tools/check.sh
```

---

## 常用运维命令

| 场景 | 命令 |
|---|---|
| 增量收录与原文搜索 | `python3 kb/kb.py build` / `python3 kb/kb.py search "关键词"` |
| 内置轻量双时态检索（自动排除历史） | `python3 kb/kb.py wiki-search "主题"` |
| 轻量确定性图谱体检（断链/孤立页） | `python3 scripts/wiki_lint.py` |
| 两步提炼与并入 | `python3 scripts/wiki_extract.py --max 5` / `python3 scripts/wiki_merge_feed.py` |
| 查看收敛队列与死信队列 | `python3 scripts/wiki_consolidate.py --peek` |
| 技能 60 天零调用冷归档 | `python3 scripts/skill_review_feed.py --archive-stale --dry-run` |
| 动态回归评测与候选抽样 | `python3 scripts/kb_eval.py --backend sqlite` / `python3 scripts/kb_eval.py export-candidates` |
| 跨仓发布前零泄露扫描 | `python3 scripts/kb_redact.py scan .` |

---

## 目录速览

```text
hermes-kb-engine/
├── ARCHITECTURE.md            # v2 完整剖析、行业对标矩阵与三阶段落地蓝图
├── config.example.toml        # 非敏感配置模板
├── env.example                # 环境变量与密钥名模板（零真实值）
├── kb/                        # 多源解析切片、FTS5 + 轻量双时态检索、原文导出
├── plugins/kb-recall/         # 运行时预注入插件（3 轮实体滑窗 + 拒答阈值 + 预算控制）
├── scripts/                   # 脱敏门禁、写防火墙、提炼/并入/收敛/体检/教训/技能/评测/自检
├── tools/                     # 远端 SQLite 原生热备、增量同步、nightly、统一检查脚本
├── cron/hermes_kb_jobs.json   # 分阶段调度模板（默认 attach_to_session=false）
└── tests/                     # 100% 合成夹具单测 + 无尘冒烟测试
```

## License

MIT

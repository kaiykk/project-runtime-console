# 🧭 Project Runtime Console (PRC)

**本地优先、证据可逐字核验的 Coding Agent 复盘与受控自我进化控制台。**

> 不翻几千行 JSONL，不盲信 Agent 自述「已修复」——10 秒看清任务在哪一步跑偏，2 次点击直达逐字原文，把跨会话反复踩的坑沉淀为经人审批、可安全撤销的 `AGENTS.md` 进化规则。

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/offline--first-100%25%20local-10B981" alt="100% Local Offline">
  <img src="https://img.shields.io/badge/agents-6%20mainstream%20tools-6366F1" alt="6 Mainstream Agent Tools">
  <img src="https://img.shields.io/badge/schema-prc.events.v1-F59E0B" alt="prc.events.v1">
  <img src="https://img.shields.io/badge/zero--build-pure%20stdlib%20%2B%20HTML%2FJS-111827" alt="Zero Build">
</p>

<table align="center">
  <tr>
    <td align="center"><b>🧭 4 大复盘面</b><br/><sub>Work · Agents · Trace · Evolve</sub></td>
    <td align="center"><b>🔌 6 大 Agent 工具</b><br/><sub>Codex · Claude · AGY · DSH · Gemini · Pi</sub></td>
    <td align="center"><b>🔒 100% 本地离线</b><br/><sub>默认零扫盘 · 零 Token 消耗</sub></td>
    <td align="center"><b>🛡️ 安全可控进化</b><br/><sub>乐观锁 · 备份快照 · Safe Undo</sub></td>
  </tr>
</table>

---

## 🤔 你是不是也被这些卡住了

你每天同时跑 Codex、Claude Code、Antigravity、DSH 等多个 Coding Agent，多代理并行一跑半小时——回头一看全是黑盒：

- 😫 **不知道哪一步开始跑偏**：上千条对话和工具调用滚过去，最后交付偏了，翻日志像大海捞针
- 😫 **Agent 嘴上说「全部通过」，实则命令报错了**：模型自述（`Self-Report`）和真实执行结果（`Exit Code` / 文件改写）混在一起，极易被忽悠
- 😫 **子 Agent 散落在十几个独立文件里**：谁派的、给了什么权限、有没有越权改文件，靠翻隐藏目录根本拼不出来
- 😫 **同样的坑这周踩完下周继续踩**：每次在聊天里口头纠偏，换个新会话 Agent 失忆照犯，又不敢让 AI 自动乱改 `AGENTS.md`

**PRC 把「事后翻日志 → 查证分工 → 沉淀规则 → 验证复发」做成了一套零构建、纯本地的四面合一工作台。**

---

## 🗺️ 为什么是 PRC（对比同类工具）

| 维度 | **Project Runtime Console (PRC)** | LangSmith / Langfuse / Phoenix | 直接翻本地 `.jsonl` / CLI 历史 |
|---|---|---|---|
| **核心定位** | 面向开发者的 **Coding Agent 任务复盘 + 规则进化闭环** | 面向线上应用的通用 LLM Trace 监控平台 | 原始调试日志 |
| **部署与隐私** | **100% 本地回环、零外部依赖、零默认扫盘** | 需云端上报或部署 ClickHouse / Docker 栈 | 本地零隐私外泄，但不可读 |
| **多工具覆盖** | 原生统一解析 **6 大本地 Coding Agent** 并自动配对父子进程 | 需在代码内手动埋点 SDK / OTel | 各工具格式割裂（JSONL / Zstd / JSON） |
| **认知诚实度** | 区分「自述 vs 实测」；缺证据诚实标 `UNCLASSIFIED`；强制剥离隐藏推理 | 侧重展示调用树与耗时/Token | 无结构化取证与偏差校验 |
| **规则自进化** | 离线 Dreaming 聚类跨会话摩擦 + 人工审 Diff + 乐观锁写盘 + Safe Undo + 复发审计 | 无本地 `AGENTS.md` 进化与安全撤销闭环 | 纯靠人工记忆手工维护 |

---

## ⚡ 30 秒跑起来

零前端构建、零第三方 Python 服务端依赖（Python 3.11+ 标准库直启；支持 `.jsonl.zstd` 需 Python 3.14 标准库 `compression.zstd` 或 `zstandard`）：

```bash
git clone https://github.com/kaiykk/project-runtime-console.git
cd project-runtime-console

# 启动本地四面控制台（仅监听 127.0.0.1，默认零被动扫盘）
python3 apps/console/server.py 4173

# 若要让 4. Evolve 关联目标项目的白名单规则文件（如 AGENTS.md），显式传入仓库根目录：
PRC_REPO_ROOT=/path/to/your/repo python3 apps/console/server.py 4173
```

打开 **`http://127.0.0.1:4173`**：
1. **想先 10 秒看效果**：点 **「先载入匿名演示样例逛一圈」**，立刻体验 `Work → Agents → Trace → Evolve` 完整交互；
2. **用你本机真实会话**：点 **「扫描本机近 7 天会话（推荐）」**，按工具/项目勾选导入（自动配对散落的子 Agent 日志）；
3. **让你自己的 Agent 帮你挑**：将 [skills/prc-review/SKILL.md](skills/prc-review/SKILL.md) 接入你的日常 Agent，或直接执行命令行发现工具：

```bash
# 仅在显式调用时只读扫描近 7 天元数据（输出零本机绝对路径）
python3 apps/console/discovery.py discover --days 7

# 仅整包导入你勾选的候选 ID
python3 apps/console/discovery.py import --ids cand_xxxxxxxxxxxx
```

---

## 🏗️ 系统架构总览

```mermaid
flowchart LR
  subgraph S["1. 显式数据源（默认零被动扫盘）"]
    P1["Codex / Claude Code<br/>自动配对父子日志"]
    P2["Antigravity / DSH (.zstd)<br/>Gemini CLI / Pi / TraceVista"]
    P3["Pi 1.10+ Opt-in 录制扩展<br/>extensions/prc-pi/"]
  end

  subgraph C["2. 规范化防腐层 & 本地注册表"]
    CAN["canonical.py<br/>递归剥离隐藏推理与密钥<br/>SHA-256 完整性校核"]
    REG["SQLite Registry (~/.prc)<br/>已注册规范事件 prc.events.v1"]
  end

  subgraph V["3. 两段式投影引擎（100% 离线确定性默认）"]
    W["1. Work<br/>推进阶段 · 跑偏/返工拐点"]
    A["2. Agents<br/>空间分工 · 4段取证 · 偏差检查"]
    T["3. Trace<br/>轮次/工具链 · 逐字原文 · 无损返回"]
  end

  subgraph E["4. 受控自我进化闭环"]
    D["Offline Dreaming<br/>跨会话聚类 · Eval/安全检疫"]
    AP["4. Evolve Format C 抽屉<br/>人工审 Diff · 乐观锁写盘 · Safe Undo"]
    RA["Recurrence Audit<br/>下周实测复发审计"]
  end

  P1 & P2 & P3 --> CAN --> REG
  REG --> W & A & T
  REG --> D --> AP --> RA
  AP -.双向证据定位.-> W & A & T
```

一句话总结 PRC 的工程分层：

```text
Layer 1 · 供给与清洗层  extensions/prc-pi + packages/importers   统一 6 大工具为 prc.events.v1，边界剥离思维链与密钥
Layer 2 · 投影与取证层  packages/projection (Work/Agents/Trace)  确定性事实投影与可选语义层物理隔离，每句结论可回溯行号
Layer 3 · 进化与审计层  packages/dreaming (Dreaming/Ledger)      跨周期候选缓冲 + 白名单原子写盘 + Safe Undo + 复发追踪
Layer 4 · 控制台交互层  apps/console (Zero-Build 4-Surface UI)   本地回环 + CSRF/Origin 校验 + 4 面无损跳转与 7–30 天发现
Layer 5 · 自动化门禁层  eval/golden_v1 + scripts/qa_gate.py      往返属性测试 + 隔离真实语料回放 + Playwright 黑盒验收
```

---

## 🧩 四面合一工作台

| 界面 | 你用它解决什么问题 | 核心硬保证 |
|---|---|---|
| **`1. Work`**（默认首屏） | 10 秒看懂初始目标、推进阶段、红色跑偏/返工拐点与故事线子代理卡片 | 支持单 Agent 线性推进绝不空白；支持 `只看跑偏与拐点` 筛选与直达 Trace |
| **`2. Agents`**（`PRC / FIELD`） | 三栏空间分工画布 + 四段式取证侧栏：`01 为什么被派来 → 02 实际动作 → 03 最后回复 ≠ 已验证 → 04 Trace 原文` | 严格区分 `AGENT_SELF_REPORT` 与真实命令退出码；缺明文派发依据诚实锁定 `UNCLASSIFIED` |
| **`3. Trace`** | 按 `turn_occurrence_id` 防混叠查看工具调用、退出码、文件写入证据等级与单字段逐字原文弹窗 | 顶部吸顶「← 返回」无损恢复之前的缩放比例、画布平移、筛选条件与抽屉状态 |
| **`4. Evolve`**（Format C） | 点击「运行离线 Dreaming 整合」沉淀跨会话高频摩擦，在极简清单与滑出抽屉中逐条审批 | 仅限 repo-local 白名单（`AGENTS.md` / `CLAUDE.md` / `docs/RULES.md`）；`sha256` 乐观锁 + 备份快照 + 非破坏性 Safe Undo |

---

## 🔌 支持的 Agent 工具矩阵

| Agent 工具 | 发现/导入入口 | 特殊处理能力 |
|---|---|---|
| **Codex CLI / Desktop** | `~/.codex/sessions/**/*.jsonl` | 自动按 `parent_thread_id` 将散落子 rollout 整包配对；自动识别 >8KB 首行；过滤 `# AGENTS.md` 系统包装 |
| **Claude Code (`cc`)** | `~/.claude/projects/**/*.jsonl` | 自动关联 `<stem>/subagents/*.jsonl` 子代理日志 |
| **Antigravity / Orca** | `~/Library/Application Support/orca/agy-sessions/**/transcript.jsonl` | 自动剥离 `thinking` 与 `<USER_REQUEST>` 外壳标签 |
| **DeepSeek Harness (`dsh`)** | `~/.dsh/sessions/**/session*.jsonl.zstd` | 64 MiB 有界流式 Zstd 解压；剥离 `reasoning` 与非人类系统提醒 |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/session-*.json` | 自动剥离 `thoughts` 思维链 |
| **Pi Coding Agent** | `~/.pi/agent/sessions/**/*.jsonl` + `extensions/prc-pi/` | 同时支持历史导入与 Pi 1.10+ 实时 Fail-Open 录制扩展 |
| **TraceVista** | Web 手动上传 `.agent-state.json` | 兼容导入历史状态快照 |

---

## 🧪 三层自动化 QA 与隐私门禁

为避免「合成假数据单测全绿、真实日志一跑就炸」，PRC 内置 3 层可复现门禁：

```bash
# Layer 1 · 全量单测（含 160+ 对抗载荷往返属性测试、6 工具契约、API 安全与 Playwright E2E）
python3 -m unittest discover -s tests -v
node --check apps/console/prc-v1.js
python3 -W error -m compileall -q apps packages tests eval scripts

# Eval & 隐私卫生门禁（零远端调用，检查全部代码与文档无本机路径与硬编码凭据）
python3 eval/golden_v1/run_eval.py --mode offline --enforce
python3 eval/golden_v1/run_eval.py --mode pr2-dev --enforce
python3 eval/golden_v1/run_eval.py --mode pr3-dev --enforce

# Layer 2 · 隔离真实语料回放门禁（在一次性临时 PRC_HOME 中回放本机多工具会话，零污染 ~/.prc/）
python3 scripts/qa_gate.py --days 14 --max-per-provider 8 --enforce
```

---

## 📁 仓库结构

```text
project-runtime-console/
├── apps/console/              # 本地回环服务 (server.py / v1_api.py)、6 工具发现 CLI (discovery.py) 与四面前端
├── packages/
│   ├── importers/             # 规范化清洗校验器 (canonical.py)、6 大 Agent 导入器、SQLite 注册表与 Pi 关联器
│   ├── projection/            # 两段式 Work / Agents / Trace 投影引擎
│   └── dreaming/              # 离线 Dreaming 整合、安全写盘账本 (乐观锁/Safe Undo) 与复发审计引擎
├── extensions/prc-pi/         # Pi 1.10+ Opt-in 实时事件录制扩展 (TypeScript)
├── schemas/                   # prc.events.v1.schema.json (JSON Schema Draft 2020-12)
├── skills/prc-review/         # 供 Claude / Codex / Antigravity / DSH / Pi 调用的发现与导入 Skill
├── scripts/qa_gate.py         # Layer 2 隔离真实语料回放门禁
├── eval/golden_v1/            # L1/L2/L3 评测框架、隐私卫生扫描器与各阶段验收回执
├── docs/                      # 北极星方向 (NORTH_STAR.md)、v1 冻结规格 (PRC_V1_SPEC.md) 与当前状态
└── tests/                     # 单元测试、往返属性测试、API 安全并发测试与 Playwright E2E
```

---

## 🛡️ 隐私、安全与诚实边界

- **严格只读、默认零扫盘**：控制台启动时绝不被动扫描本机聊天目录；所有外部语义模型调用默认关闭，确定性 `Work / Agents / Trace` 100% 离线可用。
- **隐藏推理与凭据边界剥离**：在采集与导入边界递归剥离 `thinking` / `redacted_thinking` / `reasoning` / `thoughts` 与密钥/Token，不进入可读层或 Git。
- **唯一受控写盘例外（`Evolve`）**：仅在人工确认精确 `proposal_hash` + Diff 后写入 repo-local 白名单指令文件，强制 `sha256` 乐观锁防并发覆盖，且支持保留后续手工修改的 Safe Undo。
- **已知演进方向（v2 探索中）**：
  - 定期（每 7 天）跨项目自动健康体检与归类报告（免去从数十条历史会话中手工挑单）；
  - 任务开跑前的 **Prompt 隐含前提与风险推演（Premortem）** 契约；
  - 无人值守长任务的 **外置实时日志尾哨兵与跑偏早期强提醒**。

详细规格见 [docs/PRC_V1_SPEC.md](docs/PRC_V1_SPEC.md)，产品方向见 [docs/NORTH_STAR.md](docs/NORTH_STAR.md)，问题反馈请前往 [Issues #2](https://github.com/kaiykk/project-runtime-console/issues/2)。

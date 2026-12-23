<div align="center">

# Project Runtime Console (PRC)

**面向 Coding Agent 的本地优先运行时观测、实时防跑偏护栏与受控自进化控制台。**

[English](README.md) | **简体中文**

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-111827?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![100% 本地离线](https://img.shields.io/badge/runtime-100%25%20%E6%9C%AC%E5%9C%B0%E7%A6%BB%E7%BA%BF-0f766e?style=flat-square)](#安全隐私与验证门禁)
[![6 大 Agent 工具](https://img.shields.io/badge/agents-6%20%E5%A4%A7%E4%B8%BB%E6%B5%81%E5%B7%A5%E5%85%B7-1d4ed8?style=flat-square)](#支持的-agent-工具)
[![零前端构建](https://img.shields.io/badge/ui-%E9%9B%B6%E6%9E%84%E5%BB%BA%E6%A0%87%E5%87%86%E5%BA%93-374151?style=flat-square)](#快速启动)
[![Schema](https://img.shields.io/badge/schema-prc.events.v1-b45309?style=flat-square)](schemas/prc.events.v1.schema.json)

<br/>

<img src="docs/images/hero-live-guard.png" alt="Project Runtime Console — 实时监控执行树与防跑偏护栏" width="100%" />

</div>

---

**Project Runtime Console (PRC)** 是一套零前端构建、纯本地回环运行的工程控制台，统一接入 **Codex、Claude Code、Antigravity / Orca、DeepSeek Harness (DSH)、Gemini CLI 与 Pi** 六大主流本地 Coding Agent。

无需人工翻阅上千行原始 JSONL，也不再轻信模型自述的“测试已全部通过”，PRC 在单一本地工作台内打通 Agent 全生命周期：

- **运行中实时盯盘**：以可展开、持续生长的任务执行树实时同步运行步骤，配合 Git 护栏与行为防跑偏检测。
- **跨项目周期体检**：通过物理隔离的 SQLite 缓存对近 7–30 天全部项目自动分诊，不执行任何仓库构建脚本。
- **事后证据级复盘**：在 `Work` / `Agents` / `Trace` 三面之间无损跳转，精准定位跑偏拐点、多代理分工与逐字原文。
- **零 Git 门槛自进化**：采用 OpenViking / AutoDream 架构将跨会话经验沉淀至本机规则库（`~/.prc/rules/INDEX.md`），内置复发回测、轻量规则剪枝 GC 与可选离线 Reflector。

---

## 快速启动

零前端构建、零第三方服务端依赖，仅需 Python 3.11+ 标准库（解析 DSH `.jsonl.zstd` 需 Python 3.14 标准库 `compression.zstd` 或 `zstandard`）：

```bash
git clone https://github.com/kaiykk/project-runtime-console.git
cd project-runtime-console

# 启动本地控制台（仅监听 127.0.0.1，启动默认零被动扫盘）
python3 apps/console/server.py 4173
```

浏览器打开 **`http://127.0.0.1:4173`**：

1. **实时监控正在跑的任务**：点击 **`实时监控`** → 一键选中本机活跃会话，零表单即可展开实时流程树与三道护栏。
2. **跨项目全局体检**：点击 **`0. 体检`** → 显式触发近 7–30 天跨项目健康扫描。
3. **可选仓库同步目标**：若希望支持一键将 `~/.prc/rules/` 规则同步写进特定仓库的 `AGENTS.md`，启动时可传入 `PRC_REPO_ROOT`：

```bash
PRC_REPO_ROOT=/path/to/your/repo python3 apps/console/server.py 4173
```

---

## 核心工作面

### 1. 实时监控（Live Guard）— 动态任务执行树与三道防跑偏护栏

零配置直连正在运行的本地会话。后台按字节增量追踪规范事件流，实时续写可展开的多轮任务执行树：

- **分阶段清晰流程**：每轮对话自动按 **查资料 → 改代码 → 跑测试 / 命令** 归类分支，轮次间以流程箭头连线持续生长。
- **区分试错与真实报错**：自动识别「中途试错（已通过）」与「未解决报错」，支持一键点击直达异常步骤。
- **三道确定性护栏**：基准文件与测试防删/防跳过保护、可选目录红线、行为防跑偏检测（连续报错死循环、A–B 来回改、评审轮次封顶、命令绑定自述矛盾）。
- **大白话纠偏面板**：右侧以直白语言总结每步动作与问题，支持一键复制纠偏指令发给正在执行的 Agent。

> 见顶部主图。同时提供独立 CLI 与 Hook 退出码模式（`python3 -m packages.guard.cli`）及宿主技能 [skills/prc-guard/SKILL.md](skills/prc-guard/SKILL.md)。

---

### 2. 跨项目健康体检（`0. 体检`）

在完全独立于主注册表的本地缓存中，对近 7–30 天所有项目的 6 类 Agent 会话执行有界体检：

<p align="center">
  <img src="docs/images/health-checkup.png" alt="PRC 跨项目健康体检与项目证据抽屉" width="96%" />
</p>

- **跨 Worktree 统一项目身份**：纯只读解析 `git_common_dir` 并以本机随机盐生成 HMAC `project_key`，自动归并主仓与所有临时工作树，不泄漏本机绝对路径。
- **问题状态 × 证据覆盖度双维分诊**：严格区分 `需处理`、`值得关注`、`近期未发现明确问题` 与证据缺口，绝不将缺日志误报为健康。
- **两级人工核实与安全深挖**：在抽屉中一键确认真实纠偏或排除误报，并通过 SHA-256 漂移校验一键深挖进入 `1. Work`。

---

### 3. 轨迹复盘与多代理取证（`1. Work` · `2. Agents` · `3. Trace`）

围绕单次复杂运行提供三面联动取证，并内置无损返回栈（`← 返回` 完整恢复缩放、平移、抽屉与滚动位置）：

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/images/work-drift-flow.png" alt="1. Work — 阶段推进与跑偏拐点流程图" width="100%" />
      <p align="center"><sub><b>1. Work</b> — 确定性阶段推进图、跑偏拐点、返工回路与子代理故事线。</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/images/agents-field.png" alt="2. Agents — 多代理空间分工与四段取证" width="100%" />
      <p align="center"><sub><b>2. Agents (PRC / FIELD)</b> — 三栏空间分工画布与「自述 ≠ 已验证」四段取证面板。</sub></p>
    </td>
  </tr>
</table>

- **认知诚实边界**：严格区分模型自述（`AGENT_SELF_REPORT`）与真实命令退出码、文件改动证据；缺失明文派发指令的子代理诚实标为待确认任务，拒绝幻觉猜测。
- **逐字证据锚定（`3. Trace`）**：所有结论、告警与进化提案均锚定至精确 `(source_id, event_id, line, field)` 原文，隐藏思维链在采集边界即递归剥离。

---

### 4. 零 Git 本机规则库与 Dreaming v2（`4. Evolve`）

参考 **OpenViking** 与 **AutoDream** 范式，将「跨会话经验沉淀」与「写入 Git 仓库文件」彻底解耦：

<p align="center">
  <img src="docs/images/evolve-library-gc.png" alt="4. Evolve — 零 Git 本机规则库、规则剪枝 GC 与可选离线 Reflector" width="96%" />
</p>

- **零 Git / GitHub 门槛（`~/.prc/rules/INDEX.md`）**：无论是代码仓、Skill 目录还是普通文档/笔记目录，审批通过的经验默认原子写入（`0600`）本机规则库并实时更新统一索引 `~/.prc/rules/INDEX.md`，供所有 Agent 复用。
- **可选同步至项目 `AGENTS.md`**：仅在需要时将规则同步一份至本地 Git 仓库，支持自动候选匹配（免手填路径）、`project_key` 双重强校验、`sha256` 乐观锁与非破坏性 Safe Undo。
- **复发回测闭环**：持续追踪已生效规则在后续会话中是否仍发生同类问题，复发失效时置顶提醒并支持一键 Safe Undo。
- **轻量规则剪枝 GC**：自动识别同项目重复/高重叠规则、复发失效规则与超 30 天/已被覆盖的陈旧缓冲，仅在人工点击后经 Safe Undo 安全淘汰并刷新索引。
- **可选离线 Reflector**：内置零网络泛化归纳（覆盖任意人工核实纠偏），并提供显式可选的 **`✨ AI 深度提炼`** 按钮（调用本机只读 CLI，产出仍 100% 强制通过 L1 安全、防注入与逐字证据门禁，异常自动无感回退）。

---

## 支持的 Agent 工具

| Agent 工具 | 显式发现 / 导入路径 | 原生增强能力 |
|---|---|---|
| **Codex CLI / Desktop** | `~/.codex/sessions/**/*.jsonl` | 基于 `parent_thread_id` 自动配对子 rollout；支持 >8 KB 首行；过滤系统指令包装 |
| **Claude Code (`cc`)** | `~/.claude/projects/**/*.jsonl` | 自动关联 `<stem>/subagents/*.jsonl` 子代理日志 |
| **Antigravity / Orca** | `~/Library/Application Support/orca/agy-sessions/**/transcript.jsonl` | 自动剥离 `thinking` 隐藏推理与外壳标签；支持实时增量追踪 |
| **DeepSeek Harness (`dsh`)** | `~/.dsh/sessions/**/session*.jsonl.zstd` | 64 MiB 有界流式 Zstd 解压；剥离 `reasoning` 与非人类中继提示 |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/session-*.json` | 递归剥离嵌套 `thoughts` 与 `thought:true` 隐藏推理 |
| **Pi Coding Agent** | `~/.pi/agent/sessions/**/*.jsonl` + `extensions/prc-pi/` | 同时支持历史导入与 Pi 1.10+ Opt-in Fail-Open 实时录制扩展 |
| **TraceVista** | Web 手动上传 `.agent-state.json` | 兼容导入历史派生状态快照 |

---

## 系统架构

```mermaid
flowchart LR
  subgraph IN["1. 显式数据源（默认零被动扫盘）"]
    A1["6 大本地 Coding Agent<br/>Codex · Claude · AGY · DSH · Gemini · Pi"]
    A2["Pi 1.10+ Opt-In 录制扩展<br/>extensions/prc-pi/"]
  end

  subgraph CORE["2. 规范清洗边界与项目身份"]
    CAN["canonical.py<br/>递归剥离隐藏推理与密钥<br/>SHA-256 校核 · prc.events.v1"]
    ID["project_identity.py<br/>只读 git_common_dir HMAC 归并"]
    DB["~/.prc/ 本机隔离存储 (0600)<br/>registry.sqlite · audits/cache.sqlite"]
  end

  subgraph OBS["3. 确定性观测与实时护栏"]
    H["0. 体检<br/>7–30 天跨项目健康分诊"]
    WAT["1. Work · 2. Agents · 3. Trace<br/>两段式投影与逐字证据锚定"]
    G["实时监控 (Live Guard)<br/>增量流 · 动态执行树 · 三道护栏"]
  end

  subgraph EVO["4. 受控自进化闭环（Dreaming v2）"]
    DR["Dreaming + 可选离线 Reflector<br/>跨会话聚类 + L1 安全门禁"]
    LIB["~/.prc/rules/INDEX.md<br/>零 Git 门槛本机规则库"]
    GC["复发审计与轻量规则 GC<br/>Safe Undo · 可选同步 AGENTS.md"]
  end

  A1 & A2 --> CAN --> ID --> DB
  DB --> H & WAT & G
  DB --> DR --> LIB --> GC
  GC -.双向逐字证据跳转.-> WAT
```

---

## CLI 与宿主 Agent 技能

| 入口 | 命令 / 路径 | 用途 |
|---|---|---|
| **本地控制台** | `python3 apps/console/server.py 4173` | 启动本地回环 6 工作面控制台 |
| **显式发现 CLI** | `python3 apps/console/discovery.py discover --days 7` | 只读扫描近 7 天会话元数据（输出零本机绝对路径） |
| **周期体检 CLI** | `python3 apps/console/weekly_audit.py run --days 7` | 在隔离缓存中生成跨项目健康体检快照 |
| **防跑偏护栏 CLI** | `python3 -m packages.guard.cli check --pin <id>` | Hook 兼容（`0`/`2`/`3`/`1`）的 Git 与行为守卫检查 |
| **复盘 Skill** | [skills/prc-review/SKILL.md](skills/prc-review/SKILL.md) | 让日常 Agent 按需发现并导入会话包 |
| **守卫 Skill** | [skills/prc-guard/SKILL.md](skills/prc-guard/SKILL.md) | 锁定 3 行任务基线并运行早期外部产物裁判 |

---

## 安全、隐私与验证门禁

- **纯本地回环 · 默认零扫盘**：仅监听 `127.0.0.1`，启动不主动扫描本机聊天目录；所有写接口强制 POST-only + 同源 `Origin`/`Host` 端口一致校验 + 会话级 CSRF 令牌。
- **入口级隐私与思维链剥离**：在导入边界递归清除 `thinking`、`redacted_thinking`、`reasoning`、`thoughts`、密钥凭据与本机家目录路径，严禁进入可读层与接口响应。
- **受控写盘与 Safe Undo**：本机规则库（`~/.prc/rules/`）与可选项目 `AGENTS.md` 写入均执行 `0600` 原子替换、全路径禁符号链接、预备份快照、`sha256` 乐观锁与保留后续编辑的外科级 Safe Undo。
- **三层自动化 QA 门禁**：

```bash
# Layer 1 · 全量单测、API 安全并发测试、往返属性测试与 Playwright E2E（95 项）
python3 -m unittest discover -s tests -v
node --check apps/console/prc-v1.js
python3 -W error -m compileall -q apps packages tests eval scripts

# 隐私卫生与离线 L1/L2/L3 Eval 门禁（零外部网络请求）
python3 eval/golden_v1/run_eval.py --mode offline --enforce
python3 eval/golden_v1/run_eval.py --mode pr2-dev --enforce
python3 eval/golden_v1/run_eval.py --mode pr3-dev --enforce

# Layer 2 · 隔离真实语料回放门禁（运行于一次性临时 PRC_HOME，零污染 ~/.prc/）
python3 scripts/qa_gate.py --days 14 --max-per-provider 8 --enforce
```

---

## 仓库结构

```text
project-runtime-console/
├── apps/console/        # 本地回环服务、v1 API、发现/体检 CLI 与零构建 6 工作面前端
├── packages/
│   ├── importers/       # 规范化清洗器 (prc.events.v1)、6 工具导入器、项目身份与注册表
│   ├── projection/      # 确定性 Work / Agents / Trace 两段式投影引擎
│   ├── audit/           # 6 工具全覆盖有界扫描器、独立 SQLite 缓存与跨项目分诊引擎
│   ├── guard/           # 3 行任务基线、Chromium/金丝雀早期裁判、实时监控器与 Hook CLI
│   └── dreaming/        # 离线 Dreaming、零 Git 本机规则库、仓库绑定、复发审计、规则 GC 与 Reflector
├── extensions/prc-pi/   # Pi 1.10+ Opt-in Fail-Open 实时录制扩展 (TypeScript)
├── schemas/             # prc.events.v1.schema.json (JSON Schema Draft 2020-12)
├── skills/              # 宿主 Agent 技能 (prc-review, prc-guard)
├── eval/golden_v1/      # 离线 Eval 基准、Clopper-Pearson 统计指标与隐私卫生扫描器
├── scripts/qa_gate.py   # 隔离真实语料回放门禁
├── docs/                # 规格书、UI 契约、架构文档与产品截图
└── tests/               # 单元测试、对抗安全回归、属性测试与 Playwright E2E
```

---

## 延伸文档

- [系统规格说明书 (`PRC_V1_SPEC.md`)](docs/PRC_V1_SPEC.md)
- [产品北极星 (`NORTH_STAR.md`)](docs/NORTH_STAR.md)
- [当前状态与已落地能力 (`current-state.md`)](docs/current-state.md)
- [实时监控 UI 契约 (`D1_WEB_GUARD_UI_CONTRACT.md`)](docs/D1_WEB_GUARD_UI_CONTRACT.md)
- [体检工作面 UI 契约 (`D2_P3_HEALTH_UI_CONTRACT.md`)](docs/D2_P3_HEALTH_UI_CONTRACT.md)
- [English README (`README.md`)](README.md)

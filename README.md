# Project Runtime Console (PRC)

PRC 是一个本地优先、证据可逐字核验的 **Agent 工作复盘与受控自我进化控制台**（v1 交付版：已完成 `T00` 规格与 Schema 冻结、`PR-1` 采集与导入层、`PR-2` 两段式投影与 Eval Gate B、`PR-3` 离线 Dreaming 与安全写盘/复发审计、`PR-4` 四面合一本地控制台 + 6 工具适配 + 3 层自动化 QA 门禁）。

> **诚实边界声明**：所有离线投影、安全门禁、隔离真实语料回放与独立黑盒浏览器 QA 已实机验证；真实多工具场景下的人类体验打磨与下一代能力（实时防跑偏埋点、Prompt 事前风险审视、周期性全项目体检）持续迭代中。

---

## 核心四面体验（详见 [docs/PRC_V1_SPEC.md](docs/PRC_V1_SPEC.md)）

- **`1. Work`（默认首屏）**：10 秒看懂任务初始目标、推进阶段、跑偏/返工拐点与未验证项；支持单 Agent 线性推进与 `只看跑偏与拐点` 筛选，点击任意阶段可定位关联子代理与原文证据。
- **`2. Agents`**：多代理空间分工画布（`PRC / FIELD` 三栏：左工作区导航 + 中点阵分工图 + 右四段式取证侧栏 `01 为什么被派来 → 02 实际观察到的动作 → 03 最后回复 ≠ 已验证 → 04 Trace 原文依据`）；缺明文派发依据时诚实锁定 `UNCLASSIFIED`，绝不编造任务。
- **`3. Trace`**：结构化展示轮次（`turn_occurrence_id` 防同名混叠）、工具调用/结果、文件写入证据等级与单字段逐字原文弹窗，顶部吸顶「← 返回」无损恢复原视图、缩放、滚动位置与抽屉上下文。
- **`4. Evolve`**：异步离线 Dreaming（适配 `pi-sleep-agent` MIT 范式）汇总跨会话重复摩擦，经 Eval 与安全检疫门禁进入 Format C 清单抽屉；仅经人工确认精确 Diff 后带 `sha256` 乐观锁与备份快照原子写入 repo-local 白名单规则文件（`AGENTS.md` / `CLAUDE.md` / `docs/RULES.md`），支持非破坏性安全撤销（Safe Undo）与后续复发审计。

---

## 支持的 Agent 数据源（默认零被动扫盘）

控制台启动时严格 **Fail-Closed**（不自动扫描本机历史目录）。支持 3 种显式数据接入方式：

1. **Web 页一键显式发现（推荐）**：点击「扫描本机近 7 天会话」后只读解析文件头元数据，按工具/项目筛选并勾选导入，自动将散落的子代理日志与主会话整包配对：
   - **Codex CLI / Desktop**（自动配对 `parent_thread_id` 子 rollout）
   - **Claude Code**（自动配对 `subagents/*.jsonl`）
   - **Antigravity / Orca**（`transcript.jsonl`）
   - **DeepSeek Harness / DSH**（流式有界解压 `.jsonl.zstd` / `.jsonl`）
   - **Gemini CLI**（`session-*.json`）
   - **Pi Coding Agent**（历史会话 `.jsonl`）
2. **宿主 Agent 技能 / CLI 接入**：将 [skills/prc-review/SKILL.md](skills/prc-review/SKILL.md) 接入你的日常 Agent，通过 `apps/console/discovery.py` 列出候选会话、由你挑选后一键导入。
3. **手动导入 & Pi 1.10+ Opt-in 实时录制扩展**：支持 Web 拖拽手动上传（含 TraceVista `.agent-state.json`）及 `extensions/prc-pi/` 实时事件采集扩展（输出标准 `schemas/prc.events.v1.schema.json`）。

---

## 快速开始

### 1. 启动本地四面控制台（仅监听 `127.0.0.1`，100% 离线可用）

```bash
python3 apps/console/server.py 4173
# 若需要让 4. Evolve 关联某个本地仓库的白名单规则文件（如 AGENTS.md），可显式指定：
PRC_REPO_ROOT=/path/to/your/repo python3 apps/console/server.py 4173
```

打开浏览器访问 `http://127.0.0.1:4173`：
- 点击 **「扫描本机近 7 天会话（推荐）」** 选择你的真实会话导入；
- 或点击 **「先载入匿名演示样例逛一圈」** 快速浏览四面交互。

### 2. 通过 CLI / 宿主 Agent 发现并导入近期会话

```bash
# 仅在显式调用时扫描近 7 天元数据（输出零本机绝对路径）
python3 apps/console/discovery.py discover --days 7

# 仅导入用户明确勾选的候选 ID
python3 apps/console/discovery.py import --ids cand_xxxxxxxxxxxx
```

### 3. 运行测试、Eval 门禁与自动化 QA 验证

```bash
# 1. 全量 Python 单元测试（含 Layer 1 往返属性测试、PR-1~PR-4 契约、安全与 Playwright E2E）
python3 -m unittest discover -s tests -v

# 2. 遗留前端数据不变量回归与语法检查
node tests/test_c_data.cjs
node --check apps/console/prc-v1.js
python3 -W error -m compileall -q apps packages tests eval scripts

# 3. 离线隐私卫生扫描与 PR-2 / PR-3 Dev Eval 门禁（零远端调用）
python3 eval/golden_v1/run_eval.py --mode offline --enforce
python3 eval/golden_v1/run_eval.py --mode pr2-dev --enforce
python3 eval/golden_v1/run_eval.py --mode pr3-dev --enforce

# 4. Layer 2 隔离真实语料回放门禁（在一次性临时 PRC_HOME 中回放，不污染 ~/.prc/）
python3 scripts/qa_gate.py --days 14 --max-per-provider 8 --enforce
```

---

## 仓库目录结构

- `schemas/prc.events.v1.schema.json`：标准规范事件 Schema（Draft 2020-12）。
- `extensions/prc-pi/`：Pi 1.10+ Opt-in 实时事件录制扩展（Fail-Open、递归剥离隐藏推理与密钥）。
- `packages/importers/`：规范化清洗/校验器与 6 大 Agent + TraceVista 历史导入器、SQLite 数据源注册表与 Pi 血缘关联器。
- `packages/projection/`：两段式 `Work` / `Agents` / `Trace` 投影引擎（默认 100% 离线确定性，支持显式授权语义增强）。
- `packages/dreaming/`：离线 Dreaming 整合、跨周期候选缓冲、白名单乐观锁/快照安全写盘与复发审计台账。
- `apps/console/`：本地回环控制台服务（`server.py` / `v1_api.py`）、显式发现 CLI（`discovery.py`）与四面合一零构建前端（`index.html` / `prc-v1.css` / `prc-v1.js`）。
- `skills/prc-review/SKILL.md`：供 Claude Code / Codex / Antigravity / DSH / Pi 等宿主 Agent 调用的发现与导入技能。
- `eval/golden_v1/` & `scripts/qa_gate.py` & `tests/`：L1/L2/L3 评测基准、往返属性测试、隔离真实语料回放门禁与 Playwright 端到端测试。

---

## 隐私与安全边界

- **只读观测与默认零扫盘**：服务启动绝不被动遍历本机聊天目录；遗留诊断视图 quarantined 在 `PRC_LOCAL_DIAGNOSTICS=1` 显式开关之后；不拦截或篡改运行中的 Agent。
- **隐藏推理与密钥剥离**：在采集/导入边界递归剥离 `thinking` / `redacted_thinking` / `reasoning` / `thoughts` 与敏感凭据，不进入可读层或 Git。
- **唯一受控写盘例外（`Evolve`）**：仅在人工确认精确 Diff 后带 `sha256` 乐观锁、备份快照与 Safe Undo 写入仓库白名单指令文件；所有外部语义调用默认关闭，需显式授权。
- 项目 Issue 入口：https://github.com/kaiykk/project-runtime-console/issues/2

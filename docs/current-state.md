# 当前状态（Current State）

更新：2026-12-22。产品状态：**V2_RELEASED_AND_VERIFIED**（已完成 v1 全部 4 个阶段 `PR-1`~`PR-4`、主干接缝地基止血 `T09`、v2 方向 1 实时防跑偏监控 `T07`/`T08`/`T10` 与 v2 方向 2 跨项目健康体检 + 零 Git 本机规则库 + Dreaming v2 剪枝 GC 与可选离线 Reflector `T05`/`T06`/`T11`/`T12`，全量 95 项单测与 3 层 QA 门禁全绿并已发布至 `main`）。

## 已完成并发布的核心能力

### v1 底座（`T00` ~ `T04`）
1. **规范事件契约与采集防腐层（`packages/importers/`、`extensions/prc-pi/`、`schemas/`）**：统一 `Codex`、`Claude Code`、`Antigravity / Orca`、`DeepSeek Harness (.jsonl.zstd)`、`Gemini CLI`、`Pi 1.10+` 与 `TraceVista` 为 `prc.events.v1`，在入口边界递归剥离隐藏思维链与密钥凭据。
2. **两段式投影与逐字取证（`packages/projection/`）**：`1. Work` 阶段推进与跑偏拐点图、`2. Agents`（`PRC / FIELD` 三栏空间分工与“自述 ≠ 已验证”四段取证）、`3. Trace` 单字段逐字原文弹窗与跨面无损返回栈。
3. **L1/L2/L3 Eval 与隐私卫生门禁（`eval/golden_v1/`、`scripts/qa_gate.py`）**：离线确定性评测、Clopper-Pearson 区间指标、外部物理隔离盲测 Gate B 验证、以及隔离真实语料回放门禁。

### v2 方向 1 · 运行中实时防跑偏守卫（`T07`、`T08`、`T10`）
4. **精益守卫内核与 CLI（`packages/guard/`、`skills/prc-guard/SKILL.md`）**：3 行 Fail-Closed 任务基线锁定（`pin.py`）、5 分钟早期产物 Chromium 几何与管道金丝雀外部裁判（`slice_judge.py`）、只读 Git 护栏 + 评审轮次封顶 + A–B 交替检测 + 命令绑定自述矛盾（`checker.py`）与 Hook 兼容退出码（`0`/`2`/`3`/`1`）。
5. **Web 实时监控（`实时监控`）**：零表单 1 步直连正在运行的本机任务，实时续写可展开的任务执行树（`查资料 → 改代码 → 跑测试` 分支与轮次流程箭头），区分「中途试错（已通过）」与「未解决报错」，双端防跳顶，并以大白话输出排查与纠偏指令。

### v2 方向 2 · 跨项目体检与 Dreaming v2 自进化（`T05`、`T06`、`T09`、`T11`、`T12`）
6. **跨 Worktree 统一项目身份与独立体检引擎（`packages/importers/project_identity.py`、`packages/audit/`）**：纯只读 `git_common_dir` HMAC 归并主仓与全部工作树、过滤已删除临时工作树与子目录噪音；7–30 天全覆盖有界扫描与独立 `~/.prc/audits/cache.sqlite` 缓存，`0. 体检` 首页支持双维分诊、两级人工确认与 SHA-256 漂移保护的一键深挖。
7. **零 Git 门槛本机规则库与可选仓库同步（`packages/dreaming/{ledger,bindings}.py`）**：对齐 OpenViking / AutoDream 架构，审批通过的经验默认原子写入 `~/.prc/rules/` 并实时生成统一索引 `~/.prc/rules/INDEX.md`（不依赖 Git/GitHub）；同步至项目 `AGENTS.md` 降级为可选项并支持自动匹配本地候选仓库、乐观锁与非破坏性 Safe Undo。
8. **Dreaming v2：轻量规则剪枝 GC 与可选离线 Reflector（`packages/dreaming/{pruner,reflector,engine}.py`）**：自动检测同项目重复/高重叠规则、复发失效规则与超 30 天/已被覆盖缓冲（经人工点击安全淘汰）；内置零网络泛化归纳与显式可选的本机只读 AI CLI 深度提炼，全部产出严格过 L1 安全、防注入与逐字证据门禁。

## 已知边界

- **延后实机项**：Spec §5.4 Tier C（`pi /login` 认证后的真实多轮、并行/链式子代理与热重载实机验证）保留显式豁免。
- **权限与协作**：详见 `AGENTS.md`。未经用户明确授权不合并 `main`、不推送远端、不上传私人会话记录或密钥。

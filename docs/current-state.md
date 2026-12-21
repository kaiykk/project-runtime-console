# 当前状态

更新：2026-12-20。产品状态：**NOT_ACCEPTED**（处于 v1 Spec 冻结与 G0 排雷阶段，尚未进入 PR-1~PR-4 产品实现）。

## 已批准 v1 方向（详见 `docs/PRC_V1_SPEC.md`）
- 四面合一本地优先控制台：`Work`（10 秒推进与跑偏图）· `Agents`（空间分工 + 四段取证 + 单 Agent 主链）· `Trace`（结构化步骤与单字段逐字原文 + 无损返回）· `Evolve`（异步离线 Dreaming + Eval 门禁 + 人工审批快照写盘与复发审计）。
- 工程选型：Pi 1.10+（`@earendil-works/pi-coding-agent`）Opt-in 录制扩展首发 + 手动上传历史 Claude/Codex/TraceVista 日志；Eval 门禁作为核心投入；默认无密本地 CLI 通道（优先 `codex exec`，兼容 `claude -p` 与 API Key / `promptfoo`，需显式披露远端推理边界并保留 100% 离线确定性降级）。

## 当前实际已验证基线（保留代码 + T00-R1 排雷资产）
- **既有代码基线（`422e2db` + T00-R2 隔离加固）**：保留纯 Python 本地服务、Codex 只读读取、来源定位、稳定 `occurrence`、Shadow 非干预链路与既有单测（20 项旧单测 + `test_c_data.cjs` 通过）。`apps/console/server.py` 与 `prc-core.js` 已实施默认 Fail-Closed 运行时隔离：默认零私人 Session 枚举，仅当显式设置 `PRC_LOCAL_DIAGNOSTICS=1` 或 `PRC_LEGACY_DEMO=1` 时启用遗留诊断/B2 参考案例。
- **形式化事件契约（`schemas/prc.events.v1.schema.json`）**：已定义 12 组必填/可选契约（身份、时间、血缘强度、来源通道与可信级别、认知状态、隐私标记、单字段逐字证据定位等）。
- **G0a Pi 1.10.0 扩展探针（`experiments/g0a_pi_hook_probe/`）**：
  - `REAL_PI_HOST_BOOT_ONLY`：真实 `pi 1.10.0 --offline --mode rpc -e` 启停采集通过；
  - `REAL_CHILD_ENV_HINT_ONLY`：独立子进程 Pi RPC 接收环境提示并诚实标为 `ENV_DIR_HINT / PROVISIONAL`（未获父侧关联前绝不标 `CONFIRMED`）；
  - `SYNTHETIC_IN_PROCESS_REGRESSION`：统一深层隐藏推理（含嵌套 `redacted_thinking` 键与 `type="reasoning_content"`）及凭据零泄漏、root reload 保持单调递增 `event_id` 与行号且不误判子代理、并发子代理清除歧义环境变量、`cli_print` 降权、`agent_settled.aborted`、`file_change` 证据等级、`PRC_LLM_INVOKED=1` 递归防护及 Fail-Open 禁用态验证全部通过；
  - 真实模型驱动的 Pi 完整多轮运行与真实父子关联并行/链式子代理（依赖用户 `pi /login` 与 subagent 扩展）留待 PR-1 实机验收（标记 `UNAVAILABLE`）。
- **G0b Dev/Regression 评测基线（`eval/golden_v1/`）**：
  - 39 题脱敏开发与回归集（`DEV_AND_REGRESSION_ONLY`，18 正例 / 21 强负例与反事实对；**不是最终独立盲测集**，最终 Gate B 盲测集将在外部物理隔离构建）；
  - 默认 `--mode offline`（零远端调用）；远端 CLI 需显式 `--allow-remote-cli` 且隐私扫描失败立即阻断外发；完成零标签/零隐藏推理盲化序列化、零分母 `INCONCLUSIVE` 保护、全范围 16 文件脱敏隐私扫描（0 命中）与完整 `--enforce` 谓词。

## 仍未完成（PR-1 ~ PR-4 路线）
- PR-1：Pi 1.10+ 正式录制扩展 + 三类手动历史导入器（Claude Code / Codex / TraceVista）+ 默认零私密扫描的数据源注册表。
- PR-2：真实长轨迹与中文对抗集 + 独立外部盲测集隔离 + 校准版 L2 Judge + 两段式 `Work / Agents` 投影引擎。
- PR-3：异步离线 Dreaming（适配 `pi-sleep-agent` MIT）+ 候选证据跨周期缓冲 + 白名单原子写盘/乐观锁/安全撤销 + 复发审计台账。
- PR-4：四面合一正式前端接入真 API + 空态/单 Agent 态/统一导航恢复 + Gate C 人类盲测验收。

## 权限与协作
- 详见 `AGENTS.md` 与主仓 `PROGRESS.md`。未经用户明确授权不合并 `main`、不推送远端、不上传私人记录。

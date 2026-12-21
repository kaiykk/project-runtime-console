# Project Runtime Console

PRC 是本地优先、证据可核验的 Agent 工作复盘与自我进化控制台。**当前状态：`NOT_ACCEPTED`**（仓库已完成 v1 规格冻结、正式事件 Schema 与 G0 排雷验证，PR-1 ~ PR-4 产品实现尚未交付）。

## v1 目标定位（详见 [PRC_V1_SPEC.md](docs/PRC_V1_SPEC.md)）

- **`Work`（默认首屏）**：10 秒看懂任务目标、推进阶段、跑偏/返工拐点与未验证项（单 Agent 线性展示，绝不空白）。
- **`Agents`**：多代理空间分工（区分派生意图、授权边界、实际动作与偏差；缺证据诚实归入 `UNCLASSIFIED`）+ 四段式取证侧栏。
- **`Trace`**：从步骤/节点下钻到轮次、工具调用/结果与单字段逐字原文，无损返回原视口与选区。
- **`Evolve`**：离线异步 Dreaming + 三层 Eval 门禁 + Format C 极简清单与滑出抽屉；仅经人工确认精确 Diff 后带快照写入白名单规则文件，支持安全撤销与后续复发审计。

## 当前基线可运行命令

> **提示**：旧预览服务 `apps/console/server.py` 默认已 Fail-Closed 隔离（不扫描 `~/.codex/sessions`，不自动加载 B2 案例）；仅显式设置 `PRC_LOCAL_DIAGNOSTICS=1` / `PRC_LEGACY_DEMO=1` 时启用遗留诊断视图。不要将旧界面当作 v1 已验收成果。

```bash
# 1. 运行仓库全部单元测试（含 20 项旧基线 + Golden Eval L1/防泄漏/隐私卫生/服务隔离测试）
python3 -m unittest discover -s tests -v
node tests/test_c_data.cjs
python3 -m compileall -q apps packages tests eval

# 2. 运行 G0a Pi 1.10+ 扩展探针（需已安装 @earendil-works/pi-coding-agent >= 1.10.0）
node experiments/g0a_pi_hook_probe/run_g0a.mts

# 3. 运行默认离线 G0b 隐私卫生扫描与 Dev/Regression L1 门禁（零远端调用）
python3 eval/golden_v1/run_eval.py --mode offline --enforce

# 4. 遗留预览服务（默认零私密扫描）
python3 apps/console/server.py 4173
```

## 边界

- 观测层严格只读且 Fail-Open；不干预正在运行的 Agent，不构建编排控制面。
- 隐藏推理（`thinking / redacted_thinking / reasoning`）递归剥离，严禁进入可读层或作为依据。
- 不提交原始私人 Session、凭证、隐藏推理或本机个人路径到 Git。
- `Evolve` 是唯一人工批准后的受控写盘例外（仅限 repo-local 白名单指令文件，带 `sha256` 乐观锁、快照与安全撤销）。
- 项目 Issue 入口：https://github.com/kaiykk/project-runtime-console/issues/2

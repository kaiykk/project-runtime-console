# 当前状态

更新：2026-12-22。产品状态：**V1_IMPLEMENTED_AND_PUBLISHED_FOR_LIVE_ITERATION**（已完成 `T00` 规格与 Schema 冻结以及 `PR-1` ~ `PR-4` 完整端到端实现、6 工具适配与 3 层自动化 QA 门禁；真实多工具场景下的人类体验打磨与下一代防跑偏/体检能力持续演进中）。

## 已完成并合入主干的 v1 能力（详见 `docs/PRC_V1_SPEC.md`）

1. **T00 · 规范事件契约与隔离基线**：冻结 `docs/PRC_V1_SPEC.md` 与 `schemas/prc.events.v1.schema.json`，实现旧版预览服务默认 Fail-Closed 隔离（`PRC_LOCAL_DIAGNOSTICS != 1` 零被动扫盘），补齐 G0a Pi 1.10+ 探针与 G0b 隐私卫生/Eval L1 门禁。
2. **PR-1 · 采集扩展与历史导入注册层**：交付 `extensions/prc-pi/`（Pi 1.10+ Opt-in 录制扩展，Fail-Open + 隐藏推理/密钥剥离）、`packages/importers/`（规范化清洗与校验器、Codex / Claude Code / TraceVista 导入器、SQLite 已注册数据源仓库、Pi 父子关联器）。
3. **PR-2 · 两段式投影引擎与 Gate B 盲测门禁**：交付 `packages/projection/`（`Work` / `Agents` / `Trace` 两段式确定性 + 可选语义投影）、精确 Clopper-Pearson 评测指标与外部物理隔离盲测 Gate B 验证（见 `eval/golden_v1/PR2_RECEIPT.md`）。
4. **PR-3 · 离线 Dreaming 与安全写盘/复发审计**：交付 `packages/dreaming/`（适配 `pi-sleep-agent` MIT 离线整合、跨周期候选缓冲、repo-local 白名单 `sha256` 乐观锁/快照原子写盘与 Safe Undo、复发审计台账）及 Gate B 验证（见 `eval/golden_v1/PR3_RECEIPT.md`）。
5. **PR-4 · 四面合一本地控制台、6 工具适配与 3 层自动化 QA 闭环**：
   - 交付 `apps/console/{v1_api.py,discovery.py,index.html,prc-v1.css,prc-v1.js}` 与 `skills/prc-review/SKILL.md`，支持 `1. Work` / `2. Agents`（`PRC / FIELD` 三栏与单代理退化态）/ `3. Trace`（逐字弹窗与无损返回）/ `4. Evolve`（Format C 抽屉与安全撤销）。
   - 统一接入 6 大主流本地 Agent（`Codex` / `Claude Code` / `Antigravity` / `DSH .jsonl.zstd` / `Gemini CLI` / `Pi`）+ `TraceVista`，提供显式授权的近 7–30 天元数据发现与父子自动配对。
   - 落地 3 层自动化 QA 门禁：Layer 1 往返属性与 6 工具契约测试（`tests/test_qa_roundtrip_and_corpus.py`）、Layer 2 隔离真实语料回放门禁（`scripts/qa_gate.py --enforce`）、Layer 3 独立黑盒浏览器 QA 子代理端到端验证（见 `eval/golden_v1/PR4_RECEIPT.md`）。

## 已知边界与下一阶段演进方向

- **已暴露的 v1 体验债（待下一阶段优化）**：
  - `2. Agents` 对加密/缺派发正文的 Codex 子代理虽诚实锁定 `UNCLASSIFIED`，但文案偏向工程术语，需改成更直白的大白话解释与行为摘要；
  - 发现弹窗在数十个历史会话并存时仅靠首句预览难以快速筛选，需要更智能的按项目聚合、异常高亮（高失败/多返工/多子代理优先）与一键整项目复盘体验。
- **拟评估的下一代能力（v2 候选，详见后续立项评审）**：
  - 运行前 **Prompt 事前风险/隐含假设审视**（Premortem & 边界拷问）；
  - 运行中 **关键节点跑偏早期预警与断路器通知**（针对无人值守长任务防半小时返工）；
  - **每 7 天全项目自动体检、归类与进化报告**。
- **延后实机项**：Spec §5.4 Tier C（`pi /login` 认证后的真实多轮、并行/链式子代理与热重载实机验证）仍保留显式豁免待补验。

## 权限与协作

- 详见 `AGENTS.md`。未经用户明确授权不合并 `main`、不推送远端、不上传私人会话记录或密钥。

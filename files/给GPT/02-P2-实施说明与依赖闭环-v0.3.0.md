# P2 实施说明与依赖闭环 · v0.3.0 · P2-3（引擎 + 四 Agent + 输入边界 + quarantine 消费边界）

> 依据：P2-3 任务书 v3 §一 B.12 / v3.1 依赖闭包要求；实施计划修订 1 §①.2 #19。
> 基线：`agent-arena` HEAD `ce9e4dd`（未 commit）；`arcanum-spark` master
> `a96626a10ca4fa9a8c38291086670baee7a560b5` **只读**。
> 本文为新增文件（授权清单第 19 项）；只记来源/改动原因/许可/测试覆盖。

## 一、来源与许可（@a96626a，MIT）

| P2-3 文件 | 来源（arcanum-spark codeark @ a96626a） | 源 sha16 | 改动原因 | 许可 |
|---|---|---|---|---|
| `agent/analysis/report_lang.py`（方案 A 扩展） | `codeark/report_lang.py`（317 行 / 18,242 B） | `7c1beba4055dc784` | BLOCKED-1 方案 A：P1 仅 is_en 的 632 B 就地扩展 t()+_STRINGS 98 键 | MIT |
| `agent/analysis/agents/scout.py`（提示词） | `codeark/agents/scout_agent.SCOUT_SYSTEM_PROMPT` | 同仓 | strands 工具注册段不适用（LLM 只经 ModelGatewayPort）裁剪；职责/铁律逐字保留 | MIT |
| `agent/analysis/agents/verify.py`（提示词） | `codeark/agents/verify_agent` 单假设验证官提示词核心段 | 同仓 | 同上 | MIT |
| `agent/analysis/agents/deepen.py`（提示词） | `codeark/agents/deepen_agent` 提示词核心段 | 同仓 | 同上 | MIT |
| `agent/analysis/agents/arbiter.py`（提示词 + 兜底） | `codeark/agents/arbiter_agent`（`_deterministic_fallback_report`） | 同仓 | 兜底口径逐条搬运；输出形态改 dict（手写校验） | MIT |
| `agent/analysis/agents/report.py` | `codeark/agents/report_agent`（职责域：severity_floor/risk_score/双语模板键） | 同仓 | mock 流水线报告构建器（非 828 行全量移植）；t() 键同源 | MIT |
| `agent/analysis/agents/agent0.py` | `codeark/agents/agent0_pitax.py` | 同仓 | 调 P1 已迁 pitax_scan；journal 轨迹为 P2-3 新增 | MIT |
| `agent/analysis/graph/pipeline.py` | `codeark/graph/pipeline.py`（编排语义） | 同仓 | async→同步（M16）；quarantine 边界强化（H6）；`_dry_*` 不搬 | MIT |
| `agent/analysis/engine.py` | R3 §4.1.1 输入边界（设计文档） | — | 新写（协议包装 + 输入边界） | MIT（本仓） |
| `agent/analysis/redact.py` | — | — | 新写（H1/H6 输出侧脱敏） | MIT（本仓） |
| `agent/analysis/agents/__init__.py` | `reports/m15-schema-equivalence/handwritten_validator.py` **语义移植** | 见 M15 manifest | 九模型手写校验共享支撑；**产品代码不 import 证据目录** | MIT |
| 九模型规格（scout/verify/deepen/arbiter 内） | `codeark/models/schemas.py`（9 BaseModel） | 同仓 | M15 语义对照锁定（208 golden）；AgentHandoff 不搬 | MIT |
| 降级 dry.* 文案 | `codeark/graph/pipeline._dry_scout/_dry_verify/_dry_chains` + report_lang dry.* | 同仓 | 仅搬运**降级语义文案**；`_dry_*` 捷径函数名/入口不搬（H1 禁令） | MIT |

PITAX 规则元数据（Arcanum PITAX taxonomy，CC BY 4.0）随 P1 工具沿用，见
`THIRD_PARTY_NOTICES.md`（既有，未改）。

## 二、依赖闭环（import 方向；R3 §2.2）

```
agent.analysis.contracts / ports / quarantine / tools/** / report_lang   （既有，只调用）
        │
        ├─ agents/__init__（校验支撑；仅 stdlib: math/json/typing/dataclasses）
        ├─ agents/{agent0,scout,verify,deepen,arbiter,report}
        ├─ redact.py（stdlib re）
        ├─ graph/pipeline.py
        └─ engine.py（→ graph.pipeline；→ tools.pitax_scan.make_bound_tool）
```

- `agent/analysis/**` 无文件 I/O / 网络 / 子进程（`test_architecture_imports.py` 自动断言）；
  journal 经 `RunJournalPort` 注入；evidence 经 `EvidenceBridge` 注入。
- 不 import `agent.evidence_store` / `task_runner` / `gates` / `checkpoint` /
  `budget` / `limiter` / `clock` / `codeark` / 任何模型网络 SDK。
- LLM 只经 `ModelGatewayPort`；工具只经 `agent/analysis/tools/**`（类别 1 直调）。
- 零第三方依赖（stdlib only；测试用 unittest + unittest.mock）。

## 三、既有文件改动（唯一例外）

| 文件 | 基线（P1） | 修改后 | 改动 |
|---|---|---|---|
| `agent/analysis/report_lang.py` | 632 B / sha256 `bdaaf31dafc610e37c8f12fcc537c620dc9e763820ffe48b0f41c1ac5f9297fa` | 18,565 B / sha256 `3445dafc3c9808d7acb3950ec79b2022ce6f530ca9dd50179b4079eeac57f9a2` | `is_en()` 逐字保留；追加 `t()` + `_STRINGS` 98 键 + 模块 docstring 增补（【P2-3 方案 A 扩展】段）+ `__all__` 加 `"t"` |

其余既有文件（contracts/ports/quarantine/tools/adapters/evidence_*/verify-arena.sh/
既有测试）**零修改**（实施前后 sha 对照见实施回执）。

## 四、测试覆盖映射

| 文件 | 测试 | 验收项 |
|---|---|---|
| engine/pipeline/agents/redact | `tests/test_analysis_engine_mock.py`（27 项） | H1 H2 H3 H4 H8 H9 |
| engine 输入边界/quarantine/bound_tool | `tests/test_analysis_input_boundary.py`（17 项） | H6 H9 |
| report_lang | `tests/test_analysis_report_lang.py`（12 项） | H10 H9 |
| 回归 | 既有 644 项 + `verify-arena.sh` + 旧 88 | H7 |

未测空白（如实标注，见实施回执未决清单）：整篇报告与主项目 report_agent
逐字节金标（NOT TESTED，见 test_analysis_report_lang.py docstring）；
超长输入 input_limit 层（M15 遗留 U-1）；U-2 自由函数。

---
*P2-3 实施期新增；2026-12-29。*

## P2-4 追加段（2026-12-29；TaskRunner engine 分支）

> 依据：P2-4 任务书 v0.4.2（冻结）+ 代码实施授权；仅新增 engine 分支，mock 路径逐行不变。
> 本段为授权清单内「仅追加」；前文 P2-3 内容一字未改。

### P2-4.1 来源与许可

| 文件 | 来源 | 改动原因 | 许可 |
|---|---|---|---|
| `agent/task_runner.py`（engine 分支） | 本仓既有文件就地扩展；`has_verified_candidate` 判据来自任务书 §三 D（V4-1/V4-5）；十场景 stop_reason 表来自任务书 §三 F | ARENA_ANALYSIS_MODE=engine 分支：注入 AnalysisEngine、T-11/T-32、T-33 no-submit、脱敏 summary | MIT（本仓） |
| `tests/test_task_runner_engine_mode.py` | 新写 | 任务书 §四 #1 至 #13 全量测试 | MIT（本仓） |

不 import `agent.analysis.engine` / `graph` / `adapters` / `evidence_bridge`；
只依赖 `agent.analysis.contracts`（AnalysisError/AnalysisRequest/AnalysisResult/
ConfigSnapshot/TaskInput）与 `agent.analysis.ports.AnalysisEngine` 协议。
T-32 脱敏在 task_runner 内最小实现（不 import agent.analysis.redact）。

### P2-4.2 关键语义备忘

- `stage_models` 四阶段 `"mock"` = P2-4 模型路由配置用 Mock 配置，**不代表** engine 分支是 mock 路径。
- `max_model_calls_per_run=64` = AnalysisEngine 单次运行调用上限，非赛事预算。
- `budget_snapshot={}` = 未提供预算快照（契约只读字段；引擎/流水线不消费该字段，预检已核）。
- `has_verified_candidate`：非降级 CONFIRMED + evidence 非空；verdict 显式 str 检查；信号缺失一律 False。
- T-33：eligible 但 P2 无 SubmissionPayload → `submission_status="deferred"` 等三字段；无 intent/proof/submit/ledger submission_result。
- `task.stop_reason` 十场景仅按 `_map_task_stop_reason` 表写入；禁止 `AnalysisResult.stop_reason` 直接覆盖。

### P2-4.3 测试覆盖

`tests/test_task_runner_engine_mode.py` 29 项：#1 mock 不变 / #2 engine 调一次 /
#3 无注入 ValueError / #4 非法 mode fail-closed / #5 Request 字段语义 /
#6 T-33 / #6b 无候选不 eligible / #6c 畸形 verifications / #6d 严格类型（含 verdict str）/
#7 partial T-31 / #8 三类 T-32 不重试 / #9 非 AnalysisError 与非 AnalysisResult /
#10 T-11 三次尝试 + attempt audit + 恢复 / #11 三出口脱敏 / #12 十场景表驱动+集成+特别断言 /
#13 deferred 字段约束 / mock 闭环回归。

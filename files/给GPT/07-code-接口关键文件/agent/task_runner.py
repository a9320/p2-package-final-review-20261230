"""TaskRunner 状态机（v0.2.3e §4；M1 正常闭环 + M3a 提交不确定性/双 Gate）。

M1 路径：IDLE →(T-01) SYNCING →(T-02) READY →(T-07) RUNNING →(T-09) VERIFYING
        →(T-14 write-ahead) SUBMITTING →(T-17) SETTLED →(T-26) SYNCING(下一题)
M3a 路径：T-17a settled-only、T-18 AMBIGUOUS→SUBMISSION_UNKNOWN、T-19 REJECTED→修复、
        T-21～T-25 只读对账、T-02a 拒绝后修复恢复；SubmitGate(NORMAL)/RetrySubmitGate(RETRY) 分离。
不变量（§4.3 补充）：SUBMITTING 唯一在飞意图；先落盘提交意图再调用 submit；checkpoint 不授权执行。
【P1-2】SETTLED ≠ ACCEPTED：仅平台明确 accepted 写 submission_proof。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from pathlib import Path

from adapters.local_mock_model import LocalMockModel
from adapters.local_mock_scheduler import LocalMockScheduler

from .budget import BudgetManager, BudgetUnreliableError, LedgerConflictError
from .checkpoint import CheckpointManager
from .clock import TIME_FMT, PlatformClock, format_platform_time, now_utc
from .evidence_store import EvidenceStore
from .gates import RetrySubmitGate, SubmitGate
from .retry_protocol import (
    ProtocolError,
    ProtocolPaths,
    RetryProtocol,
    RetryStatus,
    load_anchor as _load_retry_anchor,
    load_auth as _load_retry_auth,
)
from .types import (
    ExternalOpStatus,
    GateResult,
    PlatformOutcome,
    PlatformSnapshot,
    PlatformTaskState,
    RunConfig,
    RunState,
    SubmissionStatus,
    SubmitGatePath,
    SubmitOutcome,
)
from datetime import datetime, timezone

# 【P2-4】engine 分支只依赖 contracts / ports 协议（不 import engine/graph/adapters）
from agent.analysis.contracts import (
    AnalysisError,
    AnalysisRequest,
    AnalysisResult,
    ConfigSnapshot,
    TaskInput,
)
from agent.analysis.ports import AnalysisEngine

# v0 占位单价（估算，非官方/非真实计费）
MOCK_COST_PER_CALL = 0.001

# 注入 API 未传参哨兵（与显式 None 区分）
_UNSET = object()

# 【P2-4】ARENA_ANALYSIS_MODE：未设置/空/mock → mock；精确 engine → engine；
# 其他非空值 → ValueError（fail-closed，不静默回退）
_ANALYSIS_MODE_MOCK = "mock"
_ANALYSIS_MODE_ENGINE = "engine"

# 【P2-4 T-11】port_unavailable 最多 3 次尝试（含首次；最多 2 次重试）
_PORT_UNAVAILABLE_MAX_ATTEMPTS = 3
# 【P2-4 T-11】重试退避秒数（可注入 sleeper）
_PORT_UNAVAILABLE_BACKOFF_S = 0.5


# 【P2-4 V3-1/V4-1/V4-5】verified-candidate 严格判据（模块级，便于测试直调）
def has_verified_candidate(result) -> bool:
    """必须存在非降级的 CONFIRMED 验证记录且 evidence 非空；信号缺失/类型错误一律 False。

    判据要点（任务书 §三 D）：verifications 必须 list；元素必须 dict；
    verdict 必须 str 且严格 == "CONFIRMED"；degraded 必须 bool 且 is False；
    degraded_reason 必须 str 且 strip 后为空；evidence 必须 str 且 strip 后非空。
    """
    verifications = getattr(result, "verifications", None)
    if not isinstance(verifications, list):
        return False
    for item in verifications:
        if not isinstance(item, dict):
            continue
        verdict = item.get("verdict")
        if not isinstance(verdict, str) or verdict != "CONFIRMED":
            continue
        if item.get("degraded") is not False:
            continue
        degraded_reason = item.get("degraded_reason")
        evidence = item.get("evidence")
        if not isinstance(degraded_reason, str):
            continue
        if degraded_reason.strip():
            continue
        if not isinstance(evidence, str) or not evidence.strip():
            continue
        return True
    return False


# 【P2-4 T-32】最小脱敏（task_runner 内实现；不 import agent.analysis.redact）
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"]*")
_POSIX_PATH_RE = re.compile(r"(?<![\w\x7e.])/(?:[\w.\-]+/)+[\w.\-]+")


def _redact_error_summary(exc: BaseException) -> str:
    """脱敏+限长稳定摘要：异常类型名 + 短消息；路径→<path>；去换行；≤200 字符。"""
    raw = f"{type(exc).__name__}: {exc}"
    msg = _WIN_PATH_RE.sub("<path>", raw)
    msg = _POSIX_PATH_RE.sub("<path>", msg)
    msg = msg.replace("\r", " ").replace("\n", " ")
    return msg[:200]


# 【P2-4 F】task.stop_reason 十场景表（AnalysisResult.stop_reason/stop_detail → 写入值）
# 返回 (task_stop_reason 或 None 表示不写保持 none, 附加 checkpoint 字段, 审计事件名或 None, 特殊状态或 None)
def _map_task_stop_reason(
    stop_reason, stop_detail
) -> tuple[str | None, dict, str | None, str | None]:
    """仅由 TaskRunner 按表写入；禁止 AnalysisResult.stop_reason 直接覆盖 task.stop_reason。"""
    key = (stop_reason, stop_detail)
    if key == (None, None):
        return None, {}, None, None
    if key == ("deadline", None):
        return "deadline", {}, "task_closed_deadline", None
    if key == ("budget_hard", None):
        return "budget_hard", {}, "task_closed_budget_hard", None
    if key == ("cancelled", "internal"):
        return None, {
            "analysis_stop_reason": "cancelled",
            "analysis_stop_detail": "internal",
        }, "analysis_internal_stop", None
    if key == ("cancelled", "external"):
        return None, {"analysis_stop_detail": "external"}, "external_cancel", None
    if key == ("cancelled", "platform_settled"):
        return "platform_settled", {"platform_task_state": "settled"}, None, None
    if key == ("cancelled", "platform_expired"):
        # 归一化为 platform_settled；ledger 保留 expired（不与 settled 混淆）
        return "platform_settled", {"platform_task_state": "expired"}, None, None
    if key == ("cancelled", "platform_inconsistent"):
        return None, {"blocked_reason": "platform_inconsistent"}, \
            "platform_inconsistent", "BLOCKED"
    if key == ("cancelled", "fatal"):
        return "fatal", {}, "halted", "HALTED"
    if key == ("cancelled", "operator_dev"):
        # 仅本地 dev/mock；不写入正式任务状态
        return None, {}, None, None
    # 未识别组合：保守不写
    return None, {}, None, None


def mock_echo_tool(text: str) -> str:
    """M1 本地 mock 工具（唯一工具）：确定性输出，含演示 flag。"""
    return f"echo:{text} | flag=FLAG{{local_mock_{hashlib.sha256(text.encode()).hexdigest()[:8]}}}"


class TaskRunner:
    def __init__(self, cfg: RunConfig, base_dir: Path | None = None,
                 run_id: str | None = None, *,
                 analysis_engine: AnalysisEngine | None = None,
                 sleeper=None):
        self.cfg = cfg
        self.base = Path(base_dir or cfg.data_dir)
        self.state_dir = self.base / "state"
        self.evidence_path = self.base / "evidence" / "evidence.jsonl"
        self.audit_path = self.base / "audit" / "audit.jsonl"
        self.clock = PlatformClock()
        self.scheduler = LocalMockScheduler(self.clock)
        self.model = LocalMockModel()
        self.evidence = EvidenceStore(self.evidence_path)
        self.checkpoint = CheckpointManager(self.state_dir)
        self.budget = BudgetManager(self.base / "ledger" / "ledger.jsonl")
        self.state = RunState.IDLE
        self.state_history: list[str] = []
        self.op_seq = 0
        # 【G6】run_id 构造时注入（None 才自生成）；一次运行全部 audit 同一 run_id
        self.run_id = run_id or uuid.uuid4().hex[:8]
        # 【M3a】双 Gate 与外部副作用生命周期
        self.submit_gate = SubmitGate()
        self.retry_submit_gate = RetrySubmitGate()
        self.sent_idempotency_keys: set[str] = set()
        self.external_ops: list[dict] = []
        # 【G1】同题只提交一次；【G2】本地事实（当前题上下文）
        self._submitted_task_ids: set[str] = set()
        self.current_task_id: str | None = None
        self.current_segment_id: str | None = None
        # 【G4/M3b §7】deadline/budget 判定源（bool|None；fail-closed）
        # 私有字段由 __init__/refresh 直写；public 赋值=按字段注入（跨 refresh 保留）
        self._budget_ok: bool | None = None
        self._deadline_ok: bool | None = None
        self._budget_ok_injected: bool = False
        self._deadline_ok_injected: bool = False
        # 【G7】已 audit 的平台 note（含 init 探测；保证 note 必进 audit）
        self._audited_platform_notes: set[str] = set()
        # 【P2-4 A/B】ARENA_ANALYSIS_MODE + 注入引擎（fail-closed）
        self.analysis_mode = self._resolve_analysis_mode()
        self.analysis_engine = analysis_engine
        if self.analysis_mode == _ANALYSIS_MODE_ENGINE and analysis_engine is None:
            raise ValueError(
                "ARENA_ANALYSIS_MODE=engine requires analysis_engine injection"
            )
        # 【P2-4 T-11】可注入 sleeper（默认 time.sleep；测试注入可断言退避）
        self._sleeper = sleeper if sleeper is not None else time.sleep
        self._audit("run_start", {"run_id": self.run_id, "data_dir": str(self.base)})
        self._sync_platform_notes_to_audit(source="init_probe")

    @staticmethod
    def _resolve_analysis_mode() -> str:
        """ARENA_ANALYSIS_MODE：未设置/空/mock → mock；精确 engine → engine；
        其他非空值 → ValueError（fail-closed，不静默回退 mock）。"""
        raw = os.environ.get("ARENA_ANALYSIS_MODE")
        if raw is None or raw == "" or raw == _ANALYSIS_MODE_MOCK:
            return _ANALYSIS_MODE_MOCK
        if raw == _ANALYSIS_MODE_ENGINE:
            return _ANALYSIS_MODE_ENGINE
        raise ValueError(
            f"ARENA_ANALYSIS_MODE must be empty/'mock'/'engine', got {raw!r}"
        )

    # ---------- budget/deadline 权威属性（§7.4 注入标志生命周期） ----------
    @property
    def _budget_deadline_injected(self) -> bool:
        return self._budget_ok_injected or self._deadline_ok_injected

    @property
    def budget_ok(self) -> bool | None:
        return self._budget_ok

    @budget_ok.setter
    def budget_ok(self, value: bool | None) -> None:
        # 仅服务外部/测试注入；生产禁用（test_property_assignment_guard）
        self._budget_ok = value
        self._budget_ok_injected = True

    @property
    def deadline_ok(self) -> bool | None:
        return self._deadline_ok

    @deadline_ok.setter
    def deadline_ok(self, value: bool | None) -> None:
        self._deadline_ok = value
        self._deadline_ok_injected = True

    def inject_budget_deadline(self, *, budget_ok: bool | None = _UNSET,
                               deadline_ok: bool | None = _UNSET) -> None:
        """测试/外部注入 API；生产禁调用（属性赋值守卫 b）。显式传 None 也算注入。"""
        if budget_ok is not _UNSET:
            self._budget_ok = budget_ok
            self._budget_ok_injected = True
        if deadline_ok is not _UNSET:
            self._deadline_ok = deadline_ok
            self._deadline_ok_injected = True

    def clear_budget_deadline_injection(self) -> None:
        """测试清理 API；生产禁调用。"""
        self._budget_ok_injected = False
        self._deadline_ok_injected = False
        self._budget_ok = None
        self._deadline_ok = None

    def refresh_budget_deadline(self) -> None:
        """权威检查：budget 累计 + deadline 公式；直写私有字段（不经 setter）。

        - budget_ok = ledger model_usage 累计 vs 阈值（未配置=不触发；来源不可靠→None）
        - deadline_ok = remaining > ARENA_DEADLINE_MARGIN_S（默认 20）
        - 已注入字段不覆盖；异常→两字段回置 None（未注入侧）
        """
        if self._budget_deadline_injected:
            self._audit("budget_deadline_check", {
                "skipped": "injected",
                "budget_ok": self._budget_ok,
                "deadline_ok": self._deadline_ok,
                "budget_injected": self._budget_ok_injected,
                "deadline_injected": self._deadline_ok_injected,
            })
            # 未注入字段仍重算（G4 单侧注入兼容）
            if not self._budget_ok_injected or not self._deadline_ok_injected:
                self._refresh_partial()
            return
        self._refresh_partial()

    def _refresh_partial(self) -> None:
        try:
            task_id = self.current_task_id
            if task_id is None:
                snap0 = self.scheduler.get_snapshot()
                if snap0.task is not None:
                    task_id = snap0.task.local_task_id
            if not self._budget_ok_injected:
                self._budget_ok = self.budget.check_budget(task_id)
            snap = self.scheduler.get_snapshot()
            if not self._deadline_ok_injected:
                self._deadline_ok = self._compute_deadline_ok(snap)
            self._audit("budget_deadline_check", {
                "budget_ok": self._budget_ok,
                "deadline_ok": self._deadline_ok,
                "task_id": task_id,
            })
        except Exception as e:
            if not self._budget_ok_injected:
                self._budget_ok = None
            if not self._deadline_ok_injected:
                self._deadline_ok = None
            self._audit("budget_deadline_check_failed", {
                "error": e.__class__.__name__,
            })

    def _t14_gate_flags(self) -> tuple[bool | None, bool | None]:
        """T-14 首次提交门传参。

        - 未注入：传 refresh 权威结果（False/None → SubmitGate 拒，fail-closed）
        - 注入 False：仅作 T-19/20 分流旗标（M3a G4 语义；88 项断言 submit_count=1），
          不否决首次提交；注入 None → 仍拒。
        - 注入 True / 未注入 False：按值传递。
        """
        b = self._budget_ok
        d = self._deadline_ok
        if self._budget_ok_injected and b is False:
            b = True
        if self._deadline_ok_injected and d is False:
            d = True
        return b, d

    def _compute_deadline_ok(self, snap: PlatformSnapshot | None) -> bool | None:
        """deadline_at = received_at + calibrated_seconds；remaining=deadline_at−now；
        ok = remaining > margin；缺失/未校准/倒退/校准失效 → None。
        """
        try:
            margin = float(self.cfg.deadline_margin_s)
            if margin != margin:
                return None
            env_m = os.environ.get("ARENA_DEADLINE_MARGIN_S")
            if env_m is not None and str(env_m).strip() != "":
                margin = float(str(env_m).strip())
        except Exception:
            return None
        if snap is None or snap.task is None:
            return None
        task = snap.task
        if task.calibrated_seconds is None:
            return None
        try:
            cal = float(task.calibrated_seconds)
            if cal != cal or cal < 0:
                return None
            received = datetime.strptime(task.received_at_platform_time, TIME_FMT)
            received = received.replace(tzinfo=timezone.utc)
            now_s = self.clock.now_platform()
            now_dt = datetime.strptime(now_s, TIME_FMT).replace(tzinfo=timezone.utc)
        except Exception:
            return None
        # F-32：时间倒退或校准失效
        if now_dt < received:
            return None
        deadline_at = received.timestamp() + cal
        remaining = deadline_at - now_dt.timestamp()
        return remaining > margin

    # ---------- 基础设施 ----------
    def _next_op_id(self) -> str:
        self.op_seq += 1
        return f"op-{self.run_id}-{self.op_seq:04d}"

    def _audit(self, event: str, detail: dict | None = None) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        import json
        with open(self.audit_path, "a", encoding="utf-8", newline="") as f:
            f.write(json.dumps({
                "event": event,
                "run_id": self.run_id,
                "platform_time": format_platform_time(now_utc()),
                "detail": detail or {},
            }, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()

    def _set_state(self, new_state: RunState, reason: str) -> None:
        self.state = new_state
        self.state_history.append(new_state.value)
        self._audit("state_transition", {"to": new_state.value, "reason": reason})

    # 【G5】phase → run_state 同批对齐表（run_state=恢复权威；task.phase=题内辅助镜像）
    _PHASE_TO_STATE = {
        "READY": RunState.READY.value,
        "RUNNING": RunState.RUNNING.value,
        "VERIFYING": RunState.VERIFYING.value,
        "SUBMITTING": RunState.SUBMITTING.value,
        "SUBMISSION_UNKNOWN": RunState.SUBMISSION_UNKNOWN.value,
        "SETTLED": RunState.SETTLED.value,
        "BLOCKED": RunState.BLOCKED.value,
    }

    def _save_checkpoint(self, extra: dict | None = None, crash_after_step: int | None = None) -> dict:
        extra = extra or {}
        # 【G5】各 phase 自洽：凡 phase 映射 RunState，save 同批写同一 run_state
        # （含 T-18 SUBMISSION_UNKNOWN，消除 run_state/phase 矛盾快照）
        run_state_value = self.state.value
        phase = extra.get("phase")
        if phase in self._PHASE_TO_STATE:
            run_state_value = self._PHASE_TO_STATE[phase]
        state_obj = {
            "run_state": run_state_value,
            "task": extra,
            "run_id": self.run_id,
            "note": "checkpoint is history only; it never authorizes execution",
            # 【F1/G7】平台原子能力假设随 checkpoint 持久化（init 探测，非本轮新 note）
            "platform_notes": self.checkpoint.snapshot_platform_notes(),
        }
        res = self.checkpoint.save(state_obj, crash_after_step=crash_after_step)
        # 【G7】所有 note（含 init 探测与步骤④/⑤新 note）必进 audit：
        # audit 立即持久化；checkpoint 镜像已在本次/下次 record 内（不补 save）
        self._sync_platform_notes_to_audit(source="CheckpointManager.save")
        return res

    def _sync_platform_notes_to_audit(self, source: str) -> None:
        """把尚未 audit 的平台 note 立即写入 audit（init 探测 + save 新增全覆盖）。"""
        for note in self.checkpoint.snapshot_platform_notes():
            if note in self._audited_platform_notes:
                continue
            self._audited_platform_notes.add(note)
            self._audit("platform_note", {
                "note": note,
                "source": source,
                "sync": "audit_immediate; checkpoint_mirror_same_or_next_save",
                "implication": "degraded atomicity: tmp+verify+dual-copy+startup-select",
            })

    @staticmethod
    def check_snapshot_consistency(ck_state: dict) -> bool:
        """【G5】快照自洽检查：run_state（权威）与 task.phase（辅助）矛盾 → False。"""
        if not isinstance(ck_state, dict):
            return False
        run_state = ck_state.get("run_state")
        task = ck_state.get("task") or {}
        phase = task.get("phase")
        submission = task.get("submission") or {}
        mapped = TaskRunner._PHASE_TO_STATE.get(phase)
        if mapped is not None and run_state != mapped:
            return False
        # write-ahead/提交期：IN_FLIGHT 意图必须在 SUBMITTING 快照内
        if phase == "SUBMITTING" and submission.get("status") == "IN_FLIGHT":
            return run_state == RunState.SUBMITTING.value
        return True

    def _current_ckpt_submission(self) -> dict | None:
        """当前 checkpoint 内提交意图（只读；供保留意图/前置校验）。"""
        ck = self.checkpoint.load_latest()
        if ck is None:
            return None
        return (ck.get("state", {}).get("task") or {}).get("submission") or None

    # ---------- mock 工具调用 + 证据 ----------
    def _call_mock_tool(self, task_id: str, segment_id: str, cycle_id: str) -> dict:
        op_id = self._next_op_id()
        result = mock_echo_tool(task_id)
        self.evidence.append({
            "operation_id": op_id, "task_id": task_id, "segment_id": segment_id,
            "cycle_id": cycle_id, "kind": "tool_result",
            "source": {"type": "tool", "name": "mock_echo", "call_id": op_id,
                       "args_digest": hashlib.sha256(task_id.encode()).hexdigest(),
                       "phase": "RUNNING"},
            "created_at_platform_time": self.clock.now_platform(),
            "created_at_local": format_platform_time(now_utc()),
            "content": {"result": result},
            "summary": "mock tool output",
        })
        self.budget.record_model_usage(task_id, segment_id, op_id, 8, 16, MOCK_COST_PER_CALL)
        return {"operation_id": op_id, "result": result}

    # ---------- 【P2-4】engine 分支（ARENA_ANALYSIS_MODE=engine） ----------
    def _build_analysis_request(self, task) -> tuple[AnalysisRequest, str]:
        """T-07 后构造 AnalysisRequest（字段语义见任务书 §三 C）。"""
        analysis_run_id = f"{self.run_id}-{uuid.uuid4().hex[:8]}"
        # stage_models 四阶段 "mock" = P2-4 的模型路由配置使用 Mock 模型配置，
        # 不代表 TaskRunner engine 分支本身是 mock 路径。
        # max_model_calls_per_run=64 = AnalysisEngine 单次运行调用上限，
        # 不是赛事预算，也不是 TaskRunner 全局预算。
        # budget_snapshot={} = 「未提供预算快照」（契约只读字段；引擎不消费）。
        config_snapshot = ConfigSnapshot(
            max_model_calls_per_run=64,
            lang="zh",
            stage_models={
                "scout": "mock", "verify": "mock",
                "deepen": "mock", "arbiter": "mock",
            },
            runtime={"engine": "p2-4/0.3.0"},
        )
        request = AnalysisRequest(
            task_id=task.local_task_id,
            run_id=analysis_run_id,
            task_input=TaskInput(
                files={},
                prompt_text=task.prompt_text,
                metadata={
                    "local_task_id": task.local_task_id,
                    "segment_id": task.segment_id,
                },
                origin_ref=task.local_task_id,
            ),
            config_snapshot=config_snapshot,
            config_hash=config_snapshot.config_hash(),
            budget_snapshot={},
            tool_policy={},
            resume=False,
            seed=None,
            flags={},
        )
        return request, analysis_run_id

    def _engine_close_t32(self, task, summary: dict, *, analysis_run_id: str,
                          error_kind: str, error_stage: str, exc: BaseException,
                          attempts: int) -> dict:
        """T-32：AnalysisError/非 AnalysisError 致命收口（不重试）。"""
        redacted = _redact_error_summary(exc)
        ckpt_extra = {
            "task_id": task.local_task_id,
            "phase": "SETTLED",
            "analysis_run_id": analysis_run_id,
            "analysis_error_kind": error_kind,
            "analysis_error_stage": error_stage,
            "analysis_error_summary": redacted,
        }
        if error_kind == "port_unavailable":
            ckpt_extra["final_analysis_error_kind"] = error_kind
            ckpt_extra["final_analysis_error_stage"] = error_stage
            ckpt_extra["analysis_attempts"] = attempts
        self._audit("analysis_error", {
            "analysis_run_id": analysis_run_id,
            "analysis_error_kind": error_kind,
            "analysis_error_stage": error_stage,
            "analysis_error_summary": redacted,
        })
        self._audit("task_closed_engine_fatal", {
            "analysis_run_id": analysis_run_id,
            "analysis_error_kind": error_kind,
            "analysis_error_stage": error_stage,
            "analysis_error_summary": redacted,
        })
        ev_op = self._next_op_id()
        self.evidence.append({
            "operation_id": ev_op,
            "task_id": task.local_task_id,
            "segment_id": task.segment_id,
            "cycle_id": f"cycle-{self.run_id}",
            "kind": "analysis_error",
            "source": {"type": "system", "name": "task_runner_engine",
                       "call_id": ev_op, "args_digest": "", "phase": "RUNNING"},
            "created_at_platform_time": self.clock.now_platform(),
            "created_at_local": format_platform_time(now_utc()),
            "content": {
                "analysis_error_kind": error_kind,
                "analysis_error_stage": error_stage,
                "analysis_error_summary": redacted,
            },
            "summary": redacted,
        })
        self._set_state(RunState.SETTLED, "T-32 engine fatal")
        self._save_checkpoint(ckpt_extra)
        summary["ok"] = False
        summary["analysis_error_kind"] = error_kind
        summary["analysis_error_stage"] = error_stage
        summary["analysis_error_summary"] = redacted
        summary["analysis_run_id"] = analysis_run_id
        summary["transitions"] = list(self.state_history)
        summary["task_id"] = task.local_task_id
        return summary

    def _run_engine_path(self, task, summary: dict) -> dict:
        """P2-4 engine 分支主流程（T-07 RUNNING 后）。

        T-07→RUNNING→analyze→T-09 VERIFYING→eligibility→
        （eligible：T-14 纯评估→T-33 no-submit）/（非 eligible：T-31）→SETTLED；
        AnalysisError/非 AnalysisError → T-32。
        """
        request, analysis_run_id = self._build_analysis_request(task)
        self._audit("analysis_request", {
            "analysis_run_id": analysis_run_id,
            "task_id": task.local_task_id,
            "segment_id": task.segment_id,
            "analysis_mode": "engine",
            "config_hash": request.config_hash,
        })
        self._save_checkpoint({
            "task_id": task.local_task_id,
            "phase": "RUNNING",
            "analysis_mode": "engine",
            "analysis_run_id": analysis_run_id,
        })

        # ---- analyze：T-11（port_unavailable 最多 3 次）/ T-32（其余直接）----
        result: AnalysisResult | None = None
        attempts = 0
        attempt_log: list[dict] = []
        while True:
            attempts += 1
            try:
                out = self.analysis_engine.analyze(request)
                if not isinstance(out, AnalysisResult):
                    raise TypeError(
                        f"analysis_engine returned {type(out).__name__}, "
                        "expected AnalysisResult"
                    )
                result = out
                attempt_log.append({
                    "attempt_index": attempts, "stage": "engine",
                    "kind": "ok", "result": "ok",
                })
                self._audit("analysis_attempt", {
                    "attempt_index": attempts, "stage": "engine",
                    "kind": "ok", "result": "ok",
                    "analysis_run_id": analysis_run_id,
                })
                break
            except AnalysisError as exc:
                attempt_log.append({
                    "attempt_index": attempts, "stage": exc.stage,
                    "kind": exc.kind, "result": "error",
                })
                self._audit("analysis_attempt", {
                    "attempt_index": attempts, "stage": exc.stage,
                    "kind": exc.kind, "result": "error",
                    "analysis_run_id": analysis_run_id,
                })
                # internal max_retries=0；input_limit/contract 直接 T-32
                if exc.kind != "port_unavailable":
                    return self._engine_close_t32(
                        task, summary,
                        analysis_run_id=analysis_run_id,
                        error_kind=exc.kind, error_stage=exc.stage,
                        exc=exc, attempts=attempts,
                    )
                if attempts >= _PORT_UNAVAILABLE_MAX_ATTEMPTS:
                    return self._engine_close_t32(
                        task, summary,
                        analysis_run_id=analysis_run_id,
                        error_kind=exc.kind, error_stage=exc.stage,
                        exc=exc, attempts=attempts,
                    )
                # T-11 重试：退避（可注入 sleeper）→ 重查 deadline/budget
                self._sleeper(_PORT_UNAVAILABLE_BACKOFF_S)
                self.refresh_budget_deadline()
                # 重试前重检 deadline/budget（fail-closed：仅显式 True 放行；
                # False/None/未知一律不重试 → T-32。cancel 信号见回执边界披露）
                if self._deadline_ok is not True or self._budget_ok is not True:
                    return self._engine_close_t32(
                        task, summary,
                        analysis_run_id=analysis_run_id,
                        error_kind=exc.kind, error_stage=exc.stage,
                        exc=exc, attempts=attempts,
                    )
            except Exception as exc:
                # 非 AnalysisError（含返回非 AnalysisResult）→ internal 类 T-32；
                # 不捕获 BaseException（进程级不可恢复异常记录边界）
                attempt_log.append({
                    "attempt_index": attempts, "stage": "engine",
                    "kind": "internal", "result": "error",
                })
                self._audit("analysis_attempt", {
                    "attempt_index": attempts, "stage": "engine",
                    "kind": "internal", "result": "error",
                    "analysis_run_id": analysis_run_id,
                })
                return self._engine_close_t32(
                    task, summary,
                    analysis_run_id=analysis_run_id,
                    error_kind="internal", error_stage="engine",
                    exc=exc, attempts=attempts,
                )

        # ---- T-09 VERIFYING + eligibility ----
        self._set_state(RunState.VERIFYING, "T-09 engine analysis complete")
        candidate = has_verified_candidate(result)
        eligible = (result.completion_state == "complete") and candidate
        reasons = []
        if result.completion_state != "complete":
            reasons.append(f"completion_state:{result.completion_state}")
        if not candidate:
            reasons.append("no_verified_candidate")
        eligibility = {
            "eligible": eligible,
            "reasons": reasons,
            "policy_version": "p2-4/0.3.0",
            "computed_in_state": "VERIFYING",
        }
        self._audit("analysis_result", {
            "analysis_run_id": analysis_run_id,
            "status": result.status,
            "completion_state": result.completion_state,
            "stop_reason": result.stop_reason,
            "stop_detail": result.stop_detail,
        })
        self._audit("analysis_eligibility", {
            "analysis_run_id": analysis_run_id, **eligibility,
        })

        # ---- task.stop_reason 十场景映射（禁止 result.stop_reason 直接覆盖）----
        task_stop, stop_ckpt, stop_audit, special_state = _map_task_stop_reason(
            result.stop_reason, result.stop_detail
        )
        if stop_audit:
            self._audit(stop_audit, {
                "analysis_run_id": analysis_run_id,
                "result_stop_reason": result.stop_reason,
                "result_stop_detail": result.stop_detail,
                "task_stop_reason": task_stop,
            })

        base_ckpt = {
            "task_id": task.local_task_id,
            "analysis_run_id": analysis_run_id,
            "analysis_status": result.status,
            "completion_state": result.completion_state,
            "eligibility": eligibility,
        }
        base_ckpt.update(stop_ckpt)
        if task_stop is not None:
            base_ckpt["stop_reason"] = task_stop

        if special_state == "BLOCKED":
            self._set_state(RunState.BLOCKED, "T-32/BLOCKED platform_inconsistent")
            self._save_checkpoint({**base_ckpt, "phase": "BLOCKED"})
            summary["ok"] = False
            summary["blocked_reason"] = "platform_inconsistent"
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        if special_state == "HALTED":
            self._set_state(RunState.HALTED, "T-29 fatal")
            self._save_checkpoint({**base_ckpt, "phase": "HALTED"})
            summary["ok"] = False
            summary["halted_reason"] = "fatal"
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        if not eligible:
            # T-31：不 eligible → SETTLED
            self._set_state(RunState.SETTLED, "T-31 closed ineligible")
            self._audit("task_closed_ineligible", {
                "analysis_run_id": analysis_run_id,
                "reasons": reasons,
            })
            self._save_checkpoint({**base_ckpt, "phase": "SETTLED"})
            summary["ok"] = True
            summary["eligible"] = False
            summary["analysis_run_id"] = analysis_run_id
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        # ---- T-14 纯评估（无副作用）+ T-33 no-submit ----
        self.refresh_budget_deadline()
        t14_budget, t14_deadline = self._t14_gate_flags()
        snap = self.scheduler.get_snapshot()
        gate = self.submit_gate.evaluate(
            snap,
            has_verified_candidate=candidate,
            idempotency_key=None,
            sent_idempotency_keys=self.sent_idempotency_keys,
            budget_ok=t14_budget,
            deadline_ok=t14_deadline,
            halted=False,
            task_open=snap.task_state == PlatformTaskState.OPEN,
        )
        self._record_gate_decision(gate)
        self._audit("analysis_submit_gate", {
            "analysis_run_id": analysis_run_id,
            **gate.to_ledger_detail(),
        })
        # T-33：eligible 但 P2 无 SubmissionPayload → 明确 no-submit 终态
        t33_fields = {
            "submission_status": "deferred",
            "submission_disposition": "deferred_no_payload",
            "submission_deferred_reason": "no_payload_adapter_p2",
            "submit_gate_decision": gate.to_ledger_detail(),
        }
        self._audit("analysis_no_submit_deferred", {
            "analysis_run_id": analysis_run_id, **t33_fields,
        })
        self._set_state(RunState.SETTLED, "T-33 no-submit deferred")
        self._save_checkpoint({
            **base_ckpt, "phase": "SETTLED", **t33_fields,
        })
        summary["ok"] = True
        summary["eligible"] = True
        summary["submission_status"] = "deferred"
        summary["submission_disposition"] = "deferred_no_payload"
        summary["submission_deferred_reason"] = "no_payload_adapter_p2"
        summary["analysis_run_id"] = analysis_run_id
        summary["transitions"] = list(self.state_history)
        summary["task_id"] = task.local_task_id
        return summary

    # ---------- 主流程：一题闭环 ----------
    def run_one_task(self) -> dict:
        """跑通一题 M1 闭环；返回摘要 dict。"""
        summary: dict = {"transitions": [], "ok": False}

        # T-01: IDLE → SYNCING
        self._set_state(RunState.SYNCING, "T-01 startup")
        snap = self.scheduler.get_snapshot()
        self.clock.calibrate(snap.server_time)

        if snap.task is None or snap.task_state != PlatformTaskState.OPEN:
            self._set_state(RunState.WAITING, "T-03 no open task")
            summary["transitions"] = self.state_history
            return summary

        task = snap.task
        # 【G1】同题只提交一次：已 submit 过（无论结果）不得再走 T-02 重来
        if task.local_task_id in self._submitted_task_ids:
            self._set_state(RunState.BLOCKED,
                            "G1 task already attempted this run, no double submit")
            summary["transitions"] = self.state_history
            summary["blocked_reason"] = "already_attempted"
            return summary
        # T-02 guard（§4.2 S-06）：仅 submission_status=NONE 才进 READY
        if snap.submission_status != SubmissionStatus.NONE:
            self._set_state(RunState.BLOCKED, "T-04 submission_status not NONE")
            summary["transitions"] = self.state_history
            return summary

        # 【G2】记录本地题上下文（同 segment/task 校验的事实来源）
        self.current_task_id = task.local_task_id
        self.current_segment_id = task.segment_id

        # 【M3b §7.2】T-02 READY 前 refresh
        self.refresh_budget_deadline()

        # T-02: → READY
        self._set_state(RunState.READY, "T-02 consistent, task open, status NONE")
        self._save_checkpoint({"task_id": task.local_task_id, "phase": "READY"})

        # T-07: → RUNNING
        cycle_id = f"cycle-{uuid.uuid4().hex[:8]}"
        self._set_state(RunState.RUNNING, "T-07 start solving")
        # 【P2-4】engine 分支：注入 AnalysisEngine 编排路径（mock 默认路径逐行不变）
        if self.analysis_mode == _ANALYSIS_MODE_ENGINE:
            return self._run_engine_path(task, summary)
        tool_out = self._call_mock_tool(task.local_task_id, task.segment_id, cycle_id)
        note = self.model.complete(task.prompt_text)
        self.budget.record_model_usage(task.local_task_id, task.segment_id,
                                       self._next_op_id(), note["usage"]["tokens_in"],
                                       note["usage"]["tokens_out"], note["cost_estimate"])

        # T-09: → VERIFYING（候选 flag 关联 evidence）
        self._set_state(RunState.VERIFYING, "T-09 candidate produced")
        claim_op = self._next_op_id()
        self.evidence.append({
            "operation_id": claim_op, "task_id": task.local_task_id,
            "segment_id": task.segment_id, "cycle_id": cycle_id, "kind": "claim",
            "source": {"type": "model", "name": self.model.name, "call_id": claim_op,
                       "args_digest": "", "phase": "VERIFYING"},
            "created_at_platform_time": self.clock.now_platform(),
            "created_at_local": format_platform_time(now_utc()),
            "content": {"candidate": tool_out["result"]},
            "summary": "candidate flag from mock tool",
            "links": {"parent_ids": [tool_out["operation_id"]], "supports": [], "refutes": []},
        })
        # 验证（mock：确定性匹配）
        ver_op = self._next_op_id()
        verified = "FLAG{" in tool_out["result"]
        self.evidence.append({
            "operation_id": ver_op, "task_id": task.local_task_id,
            "segment_id": task.segment_id, "cycle_id": cycle_id, "kind": "verification",
            "source": {"type": "system", "name": "mock_verifier", "call_id": ver_op,
                       "args_digest": "", "phase": "VERIFYING"},
            "created_at_platform_time": self.clock.now_platform(),
            "created_at_local": format_platform_time(now_utc()),
            "content": {"verified": verified},
            "summary": "mock verification",
            "links": {"parent_ids": [claim_op], "supports": [claim_op] if verified else [],
                      "refutes": []},
        })
        if not verified:
            self._set_state(RunState.SETTLED, "verification failed, close without submit")
            summary["transitions"] = self.state_history
            return summary

        # T-14: SubmitGate(NORMAL) → write-ahead 提交意图 → SUBMITTING
        self.refresh_budget_deadline()
        t14_budget, t14_deadline = self._t14_gate_flags()
        snap = self.scheduler.get_snapshot()
        gate = self.submit_gate.evaluate(
            snap,
            has_verified_candidate=True,
            idempotency_key=None,
            sent_idempotency_keys=self.sent_idempotency_keys,
            budget_ok=t14_budget,
            deadline_ok=t14_deadline,
            halted=False,
            task_open=snap.task_state == PlatformTaskState.OPEN,
        )
        self._record_gate_decision(gate)
        if gate.result != GateResult.ALLOW:
            self._set_state(RunState.BLOCKED, f"T-14 SubmitGate DENIED: {gate.reason}")
            summary["transitions"] = self.state_history
            summary["gate"] = gate.to_ledger_detail()
            return summary

        submit_op = self._next_op_id()
        idem_key = f"idem-{uuid.uuid4().hex[:12]}"
        intent = {
            "status": SubmissionStatus.IN_FLIGHT.value,
            "idempotency_key": idem_key,
            "operation_id": submit_op,
            "task_id": task.local_task_id,
            "intent_at_platform_time": self.clock.now_platform(),
            "gate_path": SubmitGatePath.NORMAL.value,
        }
        self._save_checkpoint({"task_id": task.local_task_id, "phase": "SUBMITTING",
                               "submission": intent})
        self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                      {"idempotency_key": idem_key, "gate_path": "NORMAL"}, None)
        self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.INTENT_RECORDED)
        self._set_state(RunState.SUBMITTING, "T-14 write-ahead intent persisted, then submit")
        self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.REQUEST_SENT)
        # 【G1】标记该题已发起提交（无论终态如何，同题不重来）
        self._submitted_task_ids.add(task.local_task_id)

        try:
            result = self.scheduler.submit(task.local_task_id,
                                           {"flag": tool_out["result"]}, idem_key, submit_op)
        except Exception as e:
            # 传输层异常 = AMBIGUOUS（T-18）
            self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.UNKNOWN)
            self._handle_submit_ambiguous(task, submit_op, idem_key, ver_op, cycle_id,
                                          reason=f"transport_exception:{e.__class__.__name__}",
                                          summary=summary)
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        self.sent_idempotency_keys.add(idem_key)
        return self._handle_submit_result(
            result, task, submit_op, idem_key, ver_op, cycle_id, summary)

    def _record_gate_decision(self, gate) -> None:
        self.budget.record_gate_decision(
            gate.gate_path.value, gate.result.value, gate.reason,
            authorization_id=gate.authorization_id, rechecks=gate.rechecks or None,
        )
        self._audit("gate_decision", gate.to_ledger_detail())

    def _track_external_op(self, operation_id: str, task_id: str, status: ExternalOpStatus) -> None:
        rec = {
            "operation_id": operation_id,
            "task_id": task_id,
            "status": status.value,
            "platform_time": self.clock.now_platform(),
        }
        self.external_ops.append(rec)
        self._audit("external_op_status", rec)

    def _map_platform_outcome(self, result) -> PlatformOutcome:
        """【P1-2】SubmitResult → PlatformOutcome；settled-only → CLOSED/UNKNOWN，绝不推导 ACCEPTED。"""
        if result.outcome == SubmitOutcome.CONFIRMED_ACCEPTED and result.message_code != "settled_only":
            return PlatformOutcome.ACCEPTED
        if result.outcome == SubmitOutcome.CONFIRMED_REJECTED:
            return PlatformOutcome.REJECTED
        if result.message_code == "settled_only":
            return PlatformOutcome.CLOSED
        return PlatformOutcome.UNKNOWN

    def _handle_submit_result(self, result, task, submit_op: str, idem_key: str,
                              ver_op: str, cycle_id: str, summary: dict) -> dict:
        outcome = self._map_platform_outcome(result)

        if result.outcome == SubmitOutcome.CONFIRMED_ACCEPTED and outcome == PlatformOutcome.ACCEPTED:
            # T-17：仅平台明确 accepted → proof + SETTLED
            self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.CONFIRMED)
            self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                          {"idempotency_key": idem_key},
                                          {"outcome": result.outcome.value,
                                           "platform_outcome": outcome.value,
                                           "submission_ref": result.submission_ref})
            self._write_submission_proof(task, submit_op, result, ver_op, cycle_id,
                                         platform_outcome=outcome)
            self._set_state(RunState.SETTLED, "T-17 confirmed accepted")
            self._save_checkpoint({"task_id": task.local_task_id, "phase": "SETTLED",
                                   "submission_ref": result.submission_ref,
                                   "platform_outcome": outcome.value})
            self.scheduler.advance()
            summary["ok"] = True
            summary["submission_ref"] = result.submission_ref
            summary["platform_outcome"] = outcome.value
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        if result.outcome == SubmitOutcome.CONFIRMED_REJECTED:
            self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.REJECTED)
            snap_now = self.scheduler.get_snapshot()
            task_open = snap_now.task_state == PlatformTaskState.OPEN
            # 【M3b §7.2】T-19/T-20 判定前 refresh
            self.refresh_budget_deadline()
            # 【G4】T-19/T-20 分流：OPEN ∧ deadline_ok ∧ budget_ok → T-19 修复；
            # 否则 T-20（已过期/关闭）SETTLED 不重提；预算不足 → BLOCKED 不进修复提交
            # fail-closed：只显式 True 放行（False/None 全拒）
            if self.budget_ok is not True:
                self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                              {"idempotency_key": idem_key},
                                              {"outcome": result.outcome.value,
                                               "platform_outcome": outcome.value,
                                               "transcript": "budget_insufficient_blocked"})
                self._audit("submission_result", {
                    "platform_outcome": outcome.value,
                    "transcript": "G4 budget insufficient, BLOCKED, no repair submit",
                    "operation_id": submit_op,
                })
                self._set_state(RunState.BLOCKED, "T-19/T-20 budget insufficient")
                self._save_checkpoint({"task_id": task.local_task_id, "phase": "BLOCKED",
                                       "resume_reason": "budget_insufficient",
                                       "platform_outcome": outcome.value})
                summary["ok"] = False
                summary["blocked_reason"] = "budget_insufficient"
                summary["platform_outcome"] = outcome.value
                summary["transitions"] = list(self.state_history)
                summary["task_id"] = task.local_task_id
                return summary

            if task_open and self.deadline_ok is True:
                # T-19：明确拒绝且 OPEN+未过期+预算允许 → 回退修复
                self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                              {"idempotency_key": idem_key},
                                              {"outcome": result.outcome.value,
                                               "platform_outcome": outcome.value})
                # 【G4】T-19 记 Evidence（kind=submission_result，非 submission_proof）
                t19_op = self._next_op_id()
                self.evidence.append({
                    "operation_id": t19_op, "task_id": task.local_task_id,
                    "segment_id": task.segment_id, "cycle_id": cycle_id,
                    "kind": "submission_result",
                    "source": {"type": "platform", "name": "local_mock_scheduler",
                               "call_id": submit_op, "args_digest": result.raw_digest,
                               "phase": "SUBMITTING"},
                    "created_at_platform_time": self.clock.now_platform(),
                    "created_at_local": format_platform_time(now_utc()),
                    "content": {"platform_outcome": outcome.value, "via": "T-19",
                                "action": "rejected_repair"},
                    "summary": "T-19 rejected, back to repair (not accepted proof)",
                    "links": {"parent_ids": [ver_op] if ver_op else [],
                              "supports": [], "refutes": [ver_op] if ver_op else []},
                })
                self._audit("submission_result", {
                    "platform_outcome": outcome.value, "transcript": "T-19 rejected, repair",
                    "operation_id": submit_op,
                })
                self._set_state(RunState.VERIFYING, "T-19 CONFIRMED_REJECTED, back to repair")
                self._save_checkpoint({"task_id": task.local_task_id, "phase": "VERIFYING",
                                       "resume_reason": "rejected_repair",
                                       "platform_outcome": outcome.value})
                summary["ok"] = False
                summary["platform_outcome"] = outcome.value
                summary["transitions"] = list(self.state_history)
                summary["task_id"] = task.local_task_id
                return summary

            # T-20：REJECTED + 已过期/关闭 → SETTLED，不重提
            self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                          {"idempotency_key": idem_key},
                                          {"outcome": result.outcome.value,
                                           "platform_outcome": outcome.value,
                                           "transcript": "T-20 closed/expired, no resubmit"})
            t20_op = self._next_op_id()
            self.evidence.append({
                "operation_id": t20_op, "task_id": task.local_task_id,
                "segment_id": task.segment_id, "cycle_id": cycle_id,
                "kind": "submission_result",
                "source": {"type": "platform", "name": "local_mock_scheduler",
                           "call_id": submit_op, "args_digest": result.raw_digest,
                           "phase": "SUBMITTING"},
                "created_at_platform_time": self.clock.now_platform(),
                "created_at_local": format_platform_time(now_utc()),
                "content": {"platform_outcome": PlatformOutcome.CLOSED.value,
                            "via": "T-20", "action": "closed_no_resubmit"},
                "summary": "T-20 rejected but task expired/closed, SETTLED no resubmit",
                "links": {"parent_ids": [ver_op] if ver_op else [],
                          "supports": [], "refutes": [ver_op] if ver_op else []},
            })
            self._audit("submission_result", {
                "platform_outcome": PlatformOutcome.CLOSED.value,
                "transcript": "T-20 rejected+expired/closed → SETTLED, no resubmit",
                "operation_id": submit_op,
            })
            self._set_state(RunState.SETTLED, "T-20 rejected but expired/closed")
            self._save_checkpoint({"task_id": task.local_task_id, "phase": "SETTLED",
                                   "platform_outcome": PlatformOutcome.CLOSED.value,
                                   "note": "t20_closed_no_resubmit"})
            self.scheduler.advance()
            summary["ok"] = True
            summary["accepted"] = False
            summary["platform_outcome"] = PlatformOutcome.CLOSED.value
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        if result.message_code == "settled_only":
            # T-17a：settled-only → SETTLED，记 closed/unknown，不写 proof
            self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.UNKNOWN)
            self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                          {"idempotency_key": idem_key},
                                          {"outcome": "settled_only",
                                           "platform_outcome": outcome.value})
            self._audit("submission_result", {
                "platform_outcome": outcome.value,
                "transcript": "T-17a settled-only, no proof, not accepted",
                "operation_id": submit_op,
            })
            self._set_state(RunState.SETTLED, "T-17a settled-only (SETTLED ≠ ACCEPTED)")
            self._save_checkpoint({"task_id": task.local_task_id, "phase": "SETTLED",
                                   "platform_outcome": outcome.value,
                                   "note": "settled_only_no_proof"})
            self.scheduler.advance()
            summary["ok"] = True  # 任务关闭，但不算 accepted 成功
            summary["platform_outcome"] = outcome.value
            summary["accepted"] = False
            summary["transitions"] = list(self.state_history)
            summary["task_id"] = task.local_task_id
            return summary

        # T-18：AMBIGUOUS
        self._handle_submit_ambiguous(task, submit_op, idem_key, ver_op, cycle_id,
                                      reason=f"ambiguous:{result.message_code}",
                                      summary=summary)
        summary["transitions"] = list(self.state_history)
        summary["task_id"] = task.local_task_id
        return summary

    def _handle_submit_ambiguous(self, task, submit_op: str, idem_key: str,
                                 ver_op: str, cycle_id: str, reason: str,
                                 summary: dict) -> None:
        """T-18：不重试、不返回 RUNNING；意图 IN_FLIGHT→UNKNOWN；转 SUBMISSION_UNKNOWN。"""
        self._track_external_op(submit_op, task.local_task_id, ExternalOpStatus.UNKNOWN)
        self.budget.record_submission(task.local_task_id, task.segment_id, submit_op,
                                      {"idempotency_key": idem_key},
                                      {"outcome": "AMBIGUOUS", "platform_outcome": "UNKNOWN",
                                       "reason": reason})
        self._audit("submission_result", {
            "platform_outcome": PlatformOutcome.UNKNOWN.value,
            "transcript": f"T-18 {reason}; no retry, no return to RUNNING",
            "operation_id": submit_op,
        })
        self._save_checkpoint({
            "task_id": task.local_task_id, "phase": "SUBMISSION_UNKNOWN",
            "submission": {
                "status": SubmissionStatus.UNKNOWN.value,
                "idempotency_key": idem_key,
                "operation_id": submit_op,
                "task_id": task.local_task_id,
            },
        })
        self._set_state(RunState.SUBMISSION_UNKNOWN, f"T-18 {reason}")
        summary["ok"] = False
        summary["platform_outcome"] = PlatformOutcome.UNKNOWN.value
        summary["submission_unknown"] = True

    def _write_submission_proof(self, task, submit_op: str, result, ver_op: str,
                                cycle_id: str, platform_outcome: PlatformOutcome) -> None:
        """仅 platform_outcome=ACCEPTED 时写 submission_proof（P1-2）。"""
        assert platform_outcome == PlatformOutcome.ACCEPTED
        self.evidence.append({
            "operation_id": submit_op, "task_id": task.local_task_id,
            "segment_id": task.segment_id, "cycle_id": cycle_id,
            "kind": "submission_proof",
            "source": {"type": "platform", "name": "local_mock_scheduler",
                       "call_id": submit_op, "args_digest": result.raw_digest,
                       "phase": "SUBMITTING"},
            "created_at_platform_time": self.clock.now_platform(),
            "created_at_local": format_platform_time(now_utc()),
            "content": {"submission_ref": result.submission_ref,
                        "message_code": result.message_code,
                        "platform_outcome": platform_outcome.value},
            "summary": "platform confirmed accepted (local mock)",
            "links": {"parent_ids": [ver_op] if ver_op else [],
                      "supports": [ver_op] if ver_op else [], "refutes": []},
        })

    # ---------- M3a：T-02a 拒绝后修复恢复 ----------
    def t02a_rejected_repair(self) -> dict:
        """T-02a：REJECTED 后修复恢复；不经 READY、不写新提交意图。

        【G2】六项前置全查（v0.2.3e T-02a）：
        ① eligibility=ACTIVE ② task_state=OPEN ③ submission_status=REJECTED
        ④ 本地同 segment/task（事实来源=Runner.current_* 对 snapshot.task）
        ⑤ 无 in-flight/UNKNOWN 提交意图（运行态 state 或 checkpoint task.submission）
        ⑥ 本地状态 ∈ {RUNNING, VERIFYING}
        任一不满足 → BLOCKED，不生成新提交意图。
        """
        summary: dict = {"ok": False, "transitions": []}
        before = len(self.state_history)

        def _fail(reason: str) -> dict:
            self._set_state(RunState.BLOCKED, f"T-02a {reason}")
            summary["transitions"] = self.state_history[before:]
            summary["reason"] = reason
            return summary

        # 【M3b §7.2】t02a 入口 refresh
        self.refresh_budget_deadline()
        snap = self.scheduler.get_snapshot()

        # ① eligibility
        if snap.eligibility != "ACTIVE":
            return _fail(f"eligibility_not_active:{snap.eligibility}")
        # ② task_state
        if snap.task_state != PlatformTaskState.OPEN:
            return _fail(f"task_not_open:{snap.task_state.value}")
        # ③ submission_status
        if snap.submission_status != SubmissionStatus.REJECTED:
            return _fail(f"submission_status_not_rejected:{snap.submission_status.value}")
        # ④ 同 segment/task（本地事实=Runner.current_* ；须已有题上下文且与快照一致）
        if snap.task is None:
            return _fail("no_task_in_snapshot")
        if self.current_task_id is None or self.current_segment_id is None:
            return _fail("no_local_task_context")
        if (self.current_task_id != snap.task.local_task_id
                or self.current_segment_id != snap.task.segment_id):
            return _fail("segment_task_mismatch")
        # ⑤ 无 in-flight/UNKNOWN 提交意图（运行态 或 checkpoint）
        if self.state in (RunState.SUBMITTING, RunState.SUBMISSION_UNKNOWN):
            return _fail(f"runtime_intent_open:{self.state.value}")
        ck = self.checkpoint.load_latest()
        if ck is not None:
            sub = (ck.get("state", {}).get("task") or {}).get("submission") or {}
            if sub.get("status") in (SubmissionStatus.IN_FLIGHT.value,
                                     SubmissionStatus.UNKNOWN.value):
                return _fail(f"checkpoint_intent_open:{sub.get('status')}")
        # ⑥ 本地状态 ∈ {RUNNING, VERIFYING}
        if self.state not in (RunState.RUNNING, RunState.VERIFYING):
            return _fail(f"local_state_not_repairable:{self.state.value}")

        # 全部满足：恢复修复；不经 READY、不写新意图
        self._set_state(RunState.VERIFYING, "T-02a resume rejected_repair (no READY, no new intent)")
        self._audit("resume_reason", {"resume_reason": "rejected_repair"})
        self._save_checkpoint({
            "task_id": snap.task.local_task_id,
            "segment_id": snap.task.segment_id,
            "phase": "VERIFYING",
            "resume_reason": "rejected_repair",
        })
        summary["ok"] = True
        summary["resume_reason"] = "rejected_repair"
        summary["transitions"] = self.state_history[before:]
        return summary

    # ---------- M3a：T-21～T-25 只读对账 ----------
    def reconcile_unknown(self, task_id: str | None = None) -> dict:
        """SUBMISSION_UNKNOWN 只读对账（T-21）→ T-22/T-22a/T-24/T-25。

        【M3b】T-23 受控重提由 `try_retry_submit()` 提供入口（四条件满足后调用）；
        本函数保持只读对账语义，不自动 submit。
        """
        summary: dict = {"ok": False, "transitions": []}
        before = len(self.state_history)
        if self.state != RunState.SUBMISSION_UNKNOWN:
            self._set_state(RunState.BLOCKED, "T-21 precondition: not SUBMISSION_UNKNOWN")
            summary["transitions"] = self.state_history[before:]
            summary["reason"] = "not_submission_unknown"
            return summary

        tid = task_id or (self.scheduler.get_snapshot().task.local_task_id
                          if self.scheduler.get_snapshot().task else "unknown")
        # T-21：只读查询（T-23 重提走 try_retry_submit，不在此路径）
        self._set_state(RunState.SYNCING, "T-21 reconcile: read-only query")
        q = self.scheduler.query_submission_outcome(tid)
        self._audit("reconcile_query", {"task_id": tid, **q})
        # 【M3b】若需受控重提：Reconcile 后由调用方在四条件满足时调用
        # TaskRunner.try_retry_submit() → RetryProtocol.try_retry_submit（唯一 submit 点）。
        _ = RetryProtocol  # 引用保证 retry_protocol 已接入

        if not q.get("available"):
            # T-24：平台不可用 → BLOCKED（保留 unknown 语义与既有提交意图）
            self._set_state(RunState.BLOCKED, "T-24 query unavailable")
            prev_sub = self._current_ckpt_submission() or {"status": SubmissionStatus.UNKNOWN.value}
            self._save_checkpoint({"task_id": tid, "phase": "BLOCKED",
                                   "submission": prev_sub})
            summary["transitions"] = self.state_history[before:]
            summary["reason"] = "T-24"
            summary["platform_outcome"] = PlatformOutcome.UNKNOWN.value
            return summary

        outcome = q["outcome"]
        if outcome == PlatformOutcome.ACCEPTED:
            # T-22：明确 accepted → proof + SETTLED
            ver_op = self._next_op_id()
            self.evidence.append({
                "operation_id": ver_op, "task_id": tid,
                "segment_id": "local-mock://segment-01", "cycle_id": "reconcile",
                "kind": "submission_proof",
                "source": {"type": "platform", "name": "query",
                           "call_id": ver_op, "args_digest": "", "phase": "SUBMISSION_UNKNOWN"},
                "created_at_platform_time": self.clock.now_platform(),
                "created_at_local": format_platform_time(now_utc()),
                "content": {"platform_outcome": outcome.value, "via": "T-22"},
                "summary": "platform confirmed accepted via reconcile (local mock)",
                "links": {"parent_ids": [], "supports": [], "refutes": []},
            })
            self.budget.record_submission(tid, "local-mock://segment-01", ver_op,
                                          {"via": "T-22"},
                                          {"platform_outcome": outcome.value})
            self._set_state(RunState.SETTLED, "T-22 confirmed accepted via reconcile")
            self._save_checkpoint({"task_id": tid, "phase": "SETTLED",
                                   "platform_outcome": outcome.value})
            self.scheduler.advance()
            summary["ok"] = True
            summary["platform_outcome"] = outcome.value
            summary["transitions"] = self.state_history[before:]
            return summary

        if outcome == PlatformOutcome.CLOSED:
            # 【G3】T-22a：仅 CLOSED（settled-only）→ SETTLED，不写 proof
            self.budget.record_submission(tid, "local-mock://segment-01", self._next_op_id(),
                                          {"via": "T-22a"},
                                          {"platform_outcome": outcome.value})
            self._audit("submission_result", {
                "platform_outcome": outcome.value,
                "transcript": "T-22a settled-only via reconcile; no proof",
            })
            self._set_state(RunState.SETTLED, "T-22a settled-only (no proof)")
            self._save_checkpoint({"task_id": tid, "phase": "SETTLED",
                                   "platform_outcome": outcome.value,
                                   "note": "settled_only_no_proof"})
            self.scheduler.advance()
            summary["ok"] = True
            summary["accepted"] = False
            summary["platform_outcome"] = outcome.value
            summary["transitions"] = self.state_history[before:]
            return summary

        if outcome == PlatformOutcome.UNKNOWN:
            # 【G3】T-24：不可判定 → BLOCKED（保留 UNKNOWN 语义与既有意图），不得 SETTLED
            self._audit("submission_result", {
                "platform_outcome": outcome.value,
                "transcript": "T-24 query inconclusive; BLOCKED keep UNKNOWN, no SETTLED",
            })
            self._set_state(RunState.BLOCKED,
                            "T-24 query unknown, BLOCKED keep UNKNOWN (not SETTLED)")
            prev_sub = self._current_ckpt_submission() or {"status": SubmissionStatus.UNKNOWN.value}
            self._save_checkpoint({"task_id": tid, "phase": "BLOCKED",
                                   "submission": prev_sub,
                                   "platform_outcome": outcome.value})
            summary["transitions"] = self.state_history[before:]
            summary["reason"] = "T-24"
            summary["platform_outcome"] = PlatformOutcome.UNKNOWN.value
            summary["settled"] = False
            return summary

        if outcome == PlatformOutcome.EXPIRED:
            # T-25：过期 → SETTLED，记 expired，不写 proof
            self.budget.record_submission(tid, "local-mock://segment-01", self._next_op_id(),
                                          {"via": "T-25"},
                                          {"platform_outcome": outcome.value})
            self._audit("submission_result", {
                "platform_outcome": outcome.value, "transcript": "T-25 expired",
            })
            self._set_state(RunState.SETTLED, "T-25 expired")
            self._save_checkpoint({"task_id": tid, "phase": "SETTLED",
                                   "platform_outcome": outcome.value})
            summary["ok"] = True
            summary["accepted"] = False
            summary["platform_outcome"] = outcome.value
            summary["transitions"] = self.state_history[before:]
            return summary

        if outcome == PlatformOutcome.REJECTED:
            # 平台对账明确拒绝：T-25 语义关闭（不再提交）；修复重提走 T-19 路径（非本函数）
            self._audit("submission_result", {
                "platform_outcome": outcome.value,
                "transcript": "reconcile rejected; close, no auto-resubmit",
            })
            self._set_state(RunState.SETTLED, "T-25/reconcile rejected close")
            self._save_checkpoint({"task_id": tid, "phase": "SETTLED",
                                   "platform_outcome": outcome.value})
            summary["ok"] = True
            summary["accepted"] = False
            summary["platform_outcome"] = outcome.value
            summary["transitions"] = self.state_history[before:]
            return summary

        # 默认保守
        self._set_state(RunState.SUBMISSION_UNKNOWN, "reconcile inconclusive")
        summary["transitions"] = self.state_history[before:]
        summary["reason"] = "inconclusive"
        return summary

    # ---------- M3b T-23a：受控重提入口 ----------
    def _retry_paths(self) -> ProtocolPaths:
        return ProtocolPaths(self.state_dir)

    def _retry_protocol(self) -> RetryProtocol:
        return RetryProtocol(paths=self._retry_paths(), clock=self.clock,
                             run_id=self.run_id)

    # ---------- QA-R1/R2/R4 + O-1=A：T-23a 接线 helper ----------
    def _resolve_evidence_context(self, task_id: str, event: dict | None) -> tuple:
        """ver_op/cycle_id（§3.3/F-1）：用 EvidenceStore.list(task_id, kind="verification")
        取最后一条（seq 最大）的 operation_id 与 cycle_id；
        无匹配→("", cycle-retry-<evt8>)，links 由调用方条件化落 []（不造非法链）。
        """
        ver_op, cycle_id = "", ""
        eid = ((event or {}).get("event_id") or "evt")[:8]
        try:
            rows = self.evidence.list(task_id, kind="verification")
            if rows:
                last = max(rows, key=lambda r: (r.get("seq") or 0))
                ver_op = last.get("operation_id") or ""
                cycle_id = last.get("cycle_id") or ""
        except Exception:
            ver_op, cycle_id = "", ""
        if not cycle_id:
            cycle_id = f"cycle-retry-{eid}"
        return ver_op, cycle_id

    def _compensate_hook_failure(self, task_id: str, idem_key: str, operation_id: str,
                                 orig_err: Exception) -> None:
        """【QA-R1 #6/#7/#8】checkpoint 已写 SUBMITTING 而 state 未成/需回退时补偿。

        补偿成功→G5 对齐（SUBMISSION_UNKNOWN）；补偿失败→fail-closed：
        不宣称 G5 已恢复（audit checkpoint_compensate_failed）。
        """
        self._audit("state_checkpoint_divergence", {
            "task_id": task_id, "operation_id": operation_id,
            "error": orig_err.__class__.__name__})
        try:
            self._set_state(RunState.SUBMISSION_UNKNOWN,
                            "pre_submit_hook_failed_revert")
        except Exception:
            pass
        try:
            self._save_checkpoint({
                "task_id": task_id, "phase": "SUBMISSION_UNKNOWN",
                "submission": {"status": "UNKNOWN",
                               "idempotency_key": idem_key,
                               "operation_id": operation_id,
                               "task_id": task_id},
            })
            self._audit("hook_compensated", {"task_id": task_id,
                                             "operation_id": operation_id})
        except Exception as ce:
            self._audit("checkpoint_compensate_failed", {
                "task_id": task_id, "operation_id": operation_id,
                "error": ce.__class__.__name__,
                "orig": orig_err.__class__.__name__})

    def _retry_pre_submit_commit(self, *, operation_id: str, idempotency_key: str,
                                 new_attempt_id: str, event: dict,
                                 authorization_id: str | None,
                                 rechecks: dict | None) -> None:
        """【QA-R1】pre_submit_hook 体（v2 §3.2 顺序写死；8 行失败矩阵语义）。

        顺序：ledger 三行 → external track → checkpoint 成功后 set_state(SUBMITTING)
        → G1 add。任一步失败→ProtocolError(UNKNOWN) 且 submit=0；已写账目保留不假回滚。
        """
        eid = (event or {}).get("event_id") or ""
        if eid and eid in getattr(self, "_hooked_event_ids", set()):
            raise ProtocolError(RetryStatus.UNKNOWN, "hook_already_executed")
        if not hasattr(self, "_hooked_event_ids"):
            self._hooked_event_ids = set()
        self._hooked_event_ids.add(eid)
        task_id = self.current_task_id or "unknown"
        seg = self.current_segment_id or "-"
        authz_id = authorization_id

        def _fail(step: str, e: Exception) -> None:
            self._audit("pre_submit_hook_failed",
                        {"step": step, "error": e.__class__.__name__,
                         "event_id": eid})
            raise ProtocolError(RetryStatus.UNKNOWN,
                                f"pre_submit_hook_failed:{step}")

        # 1 retry_authorization_consumed
        try:
            self.budget.record_retry_authorization_consumed(
                task_id=task_id, segment_id=seg, operation_id=operation_id,
                authorization_id=authz_id or "",
                new_attempt_id=new_attempt_id,
                consumed_at_platform_time=self.clock.now_platform(),
                event_id=eid,
                event_checksum=(event or {}).get("checksum") or "",
            )
        except LedgerConflictError:
            raise ProtocolError(RetryStatus.UNKNOWN,
                                "pre_submit_hook_failed:ledger_consumed_conflict")
        except Exception as e:
            _fail("ledger_consumed", e)
        try:
            self._audit("retry_authorization_consumed",
                        {"event_id": eid, "authorization_id": authz_id,
                         "new_attempt_id": new_attempt_id})
        except Exception:
            self._audit("retry_authorization_consumed_audit_gap",
                        {"event_id": eid})
        # 2 submission_attempt
        try:
            self.budget.record_submission(
                task_id, seg, operation_id,
                {"idempotency_key": idempotency_key, "gate_path": "RETRY",
                 "authorization_id": authz_id, "retry_event_id": eid}, None)
        except Exception as e:
            _fail("ledger_submission_attempt", e)
        # 3 gate_decision ALLOW
        try:
            self._record_retry_gate_decision(
                result="ALLOW", reason="retry_gate_allow",
                authorization_id=authz_id, rechecks=rechecks,
                task_id=task_id, operation_id=operation_id)
        except Exception as e:
            _fail("ledger_gate_decision", e)
        # 4 external track（INTENT_RECORDED；REQUEST_SENT 在 submit 边界后记）
        try:
            self._track_external_op(operation_id, task_id,
                                    ExternalOpStatus.INTENT_RECORDED)
        except Exception as e:
            _fail("external_track", e)
        # 5 checkpoint → 6 set_state → 7 G1（5 后失败含补偿）
        checkpoint_ok = False
        try:
            self._save_checkpoint({
                "task_id": task_id, "phase": "SUBMITTING",
                "submission": {"status": "IN_FLIGHT",
                               "idempotency_key": idempotency_key,
                               "operation_id": operation_id,
                               "task_id": task_id, "gate_path": "RETRY"},
            })
            checkpoint_ok = True
            self._set_state(RunState.SUBMITTING,
                            "T-23a retry intent persisted (A/B/C+hook)")
            self._submitted_task_ids.add(task_id)
        except Exception as e:
            if checkpoint_ok:
                self._compensate_hook_failure(task_id, idempotency_key,
                                              operation_id, e)
            _fail("checkpoint_state_g1", e)

    def _record_retry_gate_decision(self, *, result: str, reason: str,
                                    authorization_id: str | None,
                                    rechecks: dict | None = None,
                                    task_id: str | None = None,
                                    operation_id: str | None = None) -> dict:
        """【P-3】RETRY gate_decision：ALLOW/DENIED 落账、UNKNOWN 不落（不伪装）。

        【QA-R3】DENIED 幂等：同 authorization_id+result+reason 不重复追加。
        authorization_id 缺失不编造（按 schema 缺省）。
        """
        tid = task_id or self.current_task_id or "-"
        if result == "DENIED":
            for row in self.budget._find_rows("gate_decision", "task_id", tid):
                s = row.get("source") or {}
                if (s.get("gate_path") == "RETRY"
                        and s.get("result") == result
                        and s.get("authorization_id") == authorization_id
                        and s.get("reason") == reason):
                    self._audit("gate_decision_denied_idempotent",
                                {"authorization_id": authorization_id,
                                 "reason": reason})
                    return row
        row = self.budget.record_gate_decision(
            "RETRY", result, reason, task_id=tid,
            operation_id=operation_id,
            authorization_id=authorization_id, rechecks=rechecks)
        self._audit("gate_decision", {"gate_path": "RETRY", "result": result,
                                      "reason": reason,
                                      "authorization_id": authorization_id})
        return row

    def _write_retry_authorization_ledger(self, *, authorization_id: str,
                                          auth: dict, C1: str, C2: str,
                                          target_store_epoch: int,
                                          created_at_platform_time: str,
                                          previous_attempt_id: str) -> dict:
        """【M-2/O-1】创建回调专用：写入 retry_authorization + 立即读回校验 + 回执。

        仅供 t23_create(on_authorized=…) 创建路径使用（生产创建必须传本方法或
        同等完成写入+读回+回执的回调）。写入/读回/校验失败：抛错（含
        LedgerConflictError 不吞），不返回假成功、不写 ok audit。
        """
        self.budget.record_retry_authorization(
            task_id=self.current_task_id or "unknown",
            segment_id=self.current_segment_id or "-",
            operation_id=self._next_op_id(),
            authorization_id=authorization_id,
            previous_attempt_id=previous_attempt_id,
            prepared_checksum=C1,
            expected_active_checksum=C2,
            target_store_epoch=int(target_store_epoch),
            created_at_platform_time=created_at_platform_time,
            auth_state="ACTIVE",
        )
        rows = self.budget._find_rows("retry_authorization", "authorization_id",
                                      authorization_id)
        if not rows:
            raise RuntimeError("retry_authorization_readback_missing")
        got = rows[-1]
        entry_id = got.get("entry_id") or ""
        if (not entry_id
                or got.get("authorization_id") != authorization_id
                or got.get("previous_attempt_id") != previous_attempt_id
                or got.get("expected_active_checksum") != C2):
            raise RuntimeError("retry_authorization_readback_mismatch")
        self._audit("retry_authorization_ledger_ok", {
            "authorization_id": authorization_id,
            "entry_id": entry_id,
            "previous_attempt_id": previous_attempt_id,
            "expected_active_checksum": C2,
        })
        return {
            "entry_id": entry_id,
            "authorization_id": authorization_id,
            "previous_attempt_id": previous_attempt_id,
            "expected_active_checksum": C2,
        }

    def _creation_confirmed(self, authorization_id: str, entry_id: str) -> bool:
        """§5.3 创建成功确认：audit 有 retry_authorization_ledger_ok 且
        entry_id 与该 ledger 行一致（由 _write_retry_authorization_ledger 成功时写）。
        """
        if not self.audit_path.exists():
            return False
        import json as _json
        try:
            with open(self.audit_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = _json.loads(line)
                    except Exception:
                        continue
                    if (isinstance(row, dict)
                            and row.get("event") == "retry_authorization_ledger_ok"
                            and (row.get("detail") or {}).get("entry_id") == entry_id
                            and (row.get("detail") or {}).get("authorization_id")
                            == authorization_id):
                        return True
        except Exception:
            return False
        return False

    def _verify_retry_authorization_ledger(self, auth: dict | None) -> dict | None:
        """【M-2/O-1】消费入口只读校验（try_retry_submit 专用）。

        **不得调用 budget.record_retry_authorization、不得任何补写**。
        校验：行存在 + 字段一致（authorization_id/previous_attempt_id/
        expected_active_checksum ∈ (C2, auth.record_checksum)/entry_id）
        + §5.3 创建成功确认（audit retry_authorization_ledger_ok 的 entry_id 匹配）。
        只有 ledger 行、无有效创建成功确认 → 失败（fail-closed）。
        任一不满足→None。
        """
        if not isinstance(auth, dict):
            return None
        authz_id = auth.get("authorization_id")
        if not authz_id:
            return None
        rows = self.budget._find_rows("retry_authorization", "authorization_id",
                                      authz_id)
        if not rows:
            self._audit("retry_authorization_ledger_verify_failed",
                        {"authorization_id": authz_id, "reason": "row_missing"})
            return None
        got = rows[-1]
        entry_id = got.get("entry_id") or ""
        if not entry_id:
            self._audit("retry_authorization_ledger_verify_failed",
                        {"authorization_id": authz_id, "reason": "entry_id_missing"})
            return None
        if got.get("previous_attempt_id") != auth.get("previous_attempt_id"):
            self._audit("retry_authorization_ledger_verify_failed",
                        {"authorization_id": authz_id, "reason": "previous_mismatch"})
            return None
        intent = {}
        try:
            anchor = _load_retry_anchor(self._retry_paths())
            intent = (anchor or {}).get("auth_create_intent") or {}
        except Exception:
            intent = {}
        c2 = intent.get("expected_active_checksum") or ""
        rec_cs = auth.get("record_checksum") or ""
        allowed = {x for x in (c2, rec_cs) if x}
        if got.get("expected_active_checksum") not in allowed:
            self._audit("retry_authorization_ledger_verify_failed",
                        {"authorization_id": authz_id, "reason": "checksum_mismatch"})
            return None
        if not self._creation_confirmed(authz_id, entry_id):
            self._audit("retry_authorization_ledger_verify_failed",
                        {"authorization_id": authz_id,
                         "reason": "creation_confirmation_missing",
                         "entry_id": entry_id})
            return None
        self._audit("retry_authorization_ledger_verify_ok",
                    {"authorization_id": authz_id, "entry_id": entry_id})
        return got

    def _authoritative_previous_attempt_id(self) -> str | None:
        """权威 previous_attempt_id：ledger submission_attempt.operation_id
        与 checkpoint task.submission.operation_id 对账一致；不一致/缺→None（不猜）。
        """
        ck = self.checkpoint.load_latest()
        ck_sub = ((ck or {}).get("state", {}) or {}).get("task", {}) or {}
        ck_op = (ck_sub.get("submission") or {}).get("operation_id")
        ledger_op = None
        ledger_path = self.base / "ledger" / "ledger.jsonl"
        if ledger_path.exists():
            import json as _json
            try:
                with open(ledger_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        row = _json.loads(line)
                        if (isinstance(row, dict)
                                and row.get("kind") == "submission_attempt"
                                and row.get("task_id") == self.current_task_id):
                            ledger_op = row.get("operation_id")
            except Exception:
                return None
        if not ck_op or not ledger_op:
            return None
        if ck_op != ledger_op:
            return None
        return ck_op

    def try_retry_submit(self, *, platform_not_received_reconfirm: bool = False,
                         task_open: bool = False,
                         no_other_pending_attempt: bool = False,
                         safety_policy_ok: bool = False,
                         payload: dict | None = None) -> dict:
        """T-23a 受控重提入口（M3b + Q-A v2 接线）。

        前置：state==SUBMISSION_UNKNOWN；四条件**全部默认 False**，
        任一缺失或非 True → DENIED（0 submit）。入口先 refresh_budget_deadline()。
        【QA-R2/Q-A v2】proto 返回后按格 A-G 分派：submit_called=True 时接入
        `_handle_submit_result`/`_handle_submit_ambiguous`（签名不变）；
        DENIED/UNKNOWN/RECOVER 不进 T-17至T-20；返回保留 proto 全部原键
        + dispatched/summary/state_after。
        """
        if self.state != RunState.SUBMISSION_UNKNOWN:
            self._audit("try_retry_submit_denied",
                        {"reason": "not_submission_unknown", "state": self.state.value})
            return {"ok": False, "status": RetryStatus.DENIED.value,
                    "reason": "not_submission_unknown", "submit_called": False}
        # 【R-1】四条件统一 fail-closed：is not True → DENIED
        four = {
            "platform_not_received_reconfirm": platform_not_received_reconfirm,
            "task_open": task_open,
            "no_other_pending_attempt": no_other_pending_attempt,
            "safety_policy_ok": safety_policy_ok,
        }
        for name, val in four.items():
            if val is not True:
                self._audit("try_retry_submit_denied",
                            {"reason": f"{name}_not_true", "value": val})
                return {"ok": False, "status": RetryStatus.DENIED.value,
                        "reason": f"{name}_not_true", "submit_called": False}

        # §7.2 第 3 条：入口 refresh
        self.refresh_budget_deadline()
        prev_op = self._authoritative_previous_attempt_id()
        if prev_op is None:
            self._audit("try_retry_submit_denied",
                        {"reason": "authoritative_previous_attempt_id_unavailable"})
            return {"ok": False, "status": RetryStatus.UNKNOWN.value,
                    "reason": "authoritative_previous_attempt_id_unavailable",
                    "submit_called": False}

        proto = self._retry_protocol()
        auth = _load_retry_auth(self._retry_paths())

        # 【M-2/O-1】T-23a 消费前只读校验（不补写；缺行/缺创建确认→fail-closed）
        if self._verify_retry_authorization_ledger(auth) is None:
            return {"ok": False, "status": RetryStatus.UNKNOWN.value,
                    "reason": "retry_authorization_ledger_unavailable",
                    "submit_called": False}

        def _submit_fn(*, operation_id, idempotency_key, new_attempt_id,
                       payload=None, event=None):
            return self.scheduler.submit(
                self.current_task_id or "unknown",
                payload or {}, idempotency_key, operation_id)

        # 【QA-R1.7】生产 retry 必传 hook（不得绕过）
        try:
            out = proto.try_retry_submit(
                submit_fn=_submit_fn,
                budget_ok=self.budget_ok,
                deadline_ok=self.deadline_ok,
                authoritative_previous_attempt_id=prev_op,
                task_open=task_open,
                no_other_pending_attempt=no_other_pending_attempt,
                safety_policy_ok=safety_policy_ok,
                platform_not_received_reconfirm=platform_not_received_reconfirm,
                sent_idempotency_keys=self.sent_idempotency_keys,
                payload=payload,
                pre_submit_hook=self._retry_pre_submit_commit,
            )
        except ProtocolError as e:
            # hook/A-B-C 失败 → 格 F（UNKNOWN；submit=0；state 未驻留 SUBMITTING）
            out = {"ok": False, "status": RetryStatus.UNKNOWN.value,
                   "reason": str(e), "submit_called": False,
                   "authorization_id": (auth or {}).get("authorization_id")}

        return self._dispatch_retry_result(out, auth, payload)

    def _dispatch_retry_result(self, out: dict, auth: dict | None,
                               payload: dict | None) -> dict:
        """【Q-A v2 格 A-G】proto 结果 → M3a 处理器/只读语义分派。"""
        out = dict(out)
        authz_id = out.get("authorization_id") or (auth or {}).get("authorization_id")
        out["authorization_id"] = authz_id
        task_id = self.current_task_id or "unknown"

        # ---- 未提交分支（格 E/F/G）：不进 T-17至T-20 ----
        if not out.get("submit_called"):
            status = out.get("status")
            if status == RetryStatus.RECOVER.value:
                # 【QA-R1】RECOVER 先锚点+事件（proto 已验）→ 再查 checkpoint 镜像差异
                ck_mirror_ok = True
                try:
                    ck = self.checkpoint.load_latest() or {}
                    ck_sub = ((ck.get("state") or {}).get("task") or {}).get("submission") or {}
                    ev_op = out.get("operation_id")
                    if ev_op and ck_sub.get("operation_id") not in (None, ev_op):
                        ck_mirror_ok = False
                except Exception:
                    ck_mirror_ok = False
                out["checkpoint_unverified"] = not ck_mirror_ok
                self._audit("retry_recover_reconcile", {
                    "status": out.get("status"), "reason": out.get("reason"),
                    "new_attempt_id": out.get("new_attempt_id"),
                    "operation_id": out.get("operation_id"),
                    "no_new_consumption": out.get("no_new_consumption"),
                    "checkpoint_mirror_ok": ck_mirror_ok,
                })
                if not ck_mirror_ok:
                    self._audit("recover_checkpoint_unverified",
                                {"operation_id": out.get("operation_id")})
                self._audit("try_retry_submit", {
                    "status": status, "submit_called": False,
                    "dispatched": "RECOVER",
                })
                out.update({"ok": False, "dispatched": "RECOVER",
                            "state_after": self.state.value})
                return out
            if status == RetryStatus.DENIED.value:
                # 【P-3】DENIED 落 gate_decision（RETRY/DENIED；幂等）；不编造 authorization_id
                self._record_retry_gate_decision(
                    result="DENIED", reason=out.get("reason") or "denied",
                    authorization_id=authz_id, rechecks=None)
                self._audit("try_retry_submit", {
                    "status": status, "reason": out.get("reason"),
                    "submit_called": False, "dispatched": "DENIED",
                })
                out.update({"ok": False, "dispatched": "DENIED",
                            "state_after": self.state.value})
                return out
            # UNKNOWN（含 hook 失败/pending/缺锚点授权）：audit-only，不落 gate_decision
            self._audit("try_retry_submit", {
                "status": status, "reason": out.get("reason"),
                "submit_called": False, "dispatched": "UNKNOWN",
            })
            out.update({"ok": False, "dispatched": "UNKNOWN",
                        "state_after": self.state.value})
            return out

        # ---- submit_called=True：QA-R4 全分支登记 sent key（登记≠平台收到）----
        self.sent_idempotency_keys.add(out.get("idempotency_key") or "")
        self._track_external_op(
            out.get("operation_id") or "", task_id, ExternalOpStatus.REQUEST_SENT)

        summary: dict = {"ok": False, "transitions": []}
        task = self.scheduler.get_snapshot().task
        submit_op = out.get("operation_id") or ""
        idem_key = out.get("idempotency_key") or ""
        ver_op, cycle_id = self._resolve_evidence_context(task_id, out.get("event"))

        # 【QA-R2】hook 异常（false/UNKNOWN）与 submit 异常（true/T-18）严格分开；
        # submit_result=None 不单凭 None 判 AMBIGUOUS（submit_called+异常字段合判）
        if out.get("submit_exception") is not None:
            reason = f"transport_exception:{out['submit_exception']}"
            self._handle_submit_ambiguous(task, submit_op, idem_key, ver_op,
                                          cycle_id, reason=reason, summary=summary)
            label = "T-18"
        elif out.get("submit_result") is None:
            self._handle_submit_ambiguous(task, submit_op, idem_key, ver_op,
                                          cycle_id, reason="unmappable_result",
                                          summary=summary)
            label = "T-18"
        else:
            result = out["submit_result"]
            self._handle_submit_result(result, task, submit_op, idem_key,
                                       ver_op, cycle_id, summary)
            # 标签在 handler 之后按终态判定（G4 分流以内存旗标刷新后为准）
            label = self._classify_after_handler(result, summary)

        summary["transitions"] = list(self.state_history)
        summary["task_id"] = task_id
        self._audit("try_retry_submit", {
            "status": out.get("status"), "submit_called": True,
            "dispatched": label, "budget_ok": self.budget_ok,
            "deadline_ok": self.deadline_ok,
        })
        out.update({"ok": bool(summary.get("ok")), "dispatched": label,
                    "summary": summary, "state_after": self.state.value})
        return out

    def _classify_after_handler(self, result, summary: dict) -> str:
        """handler 落账后按终态/summary 判定 dispatch 标签（与 G4 分流一致）。"""
        if summary.get("blocked_reason"):
            return "BLOCKED"
        if result.message_code == "settled_only":
            return "T-17a"
        if (result.outcome == SubmitOutcome.CONFIRMED_ACCEPTED
                and result.message_code != "settled_only"):
            return "T-17"
        if result.outcome == SubmitOutcome.CONFIRMED_REJECTED:
            return "T-19" if self.state == RunState.VERIFYING else "T-20"
        return "T-18"

    def _retry_dispatch_label(self, result) -> str:
        """与 _handle_submit_result 分支一一对应的标签（只读判定）。"""
        if (result.outcome == SubmitOutcome.CONFIRMED_ACCEPTED
                and result.message_code != "settled_only"):
            return "T-17"
        if result.message_code == "settled_only":
            return "T-17a"
        if result.outcome == SubmitOutcome.CONFIRMED_REJECTED:
            if self.budget_ok is not True:
                return "BLOCKED"
            snap_now = self.scheduler.get_snapshot()
            if (snap_now.task_state == PlatformTaskState.OPEN
                    and self.deadline_ok is True):
                return "T-19"
            return "T-20"
        return "T-18"

    def _is_terminal_close(self, result: dict) -> bool:
        """【G1】显式终态集合：state=SETTLED 且 platform_outcome ∈ {ACCEPTED, CLOSED, EXPIRED}，
        或 SETTLED 的验证失败关单（无提交、无 platform_outcome）。

        不只看 ok：SUBMISSION_UNKNOWN/BLOCKED/VERIFYING/WAITING 一律非终态。
        """
        if self.state != RunState.SETTLED:
            return False
        po = result.get("platform_outcome")
        if po in (PlatformOutcome.ACCEPTED.value, PlatformOutcome.CLOSED.value,
                  PlatformOutcome.EXPIRED.value):
            return True
        # 验证失败关单：无提交结果
        return po is None and not result.get("submission_unknown")

    def run_all(self, max_tasks: int = 8) -> list[dict]:
        """跑多题。【G1】仅显式终态后才进下一题；非终态停止并保留 state。"""
        results: list[dict] = []
        for _ in range(max_tasks):
            snap = self.scheduler.get_snapshot()
            if snap.task is None:
                break
            before = len(self.state_history)
            r = self.run_one_task()
            r["transitions"] = self.state_history[before:]
            results.append(r)
            if not self._is_terminal_close(r):
                # 非终态：不重置 IDLE、不 advance、停止循环
                r["stopped_reason"] = f"non_terminal:{self.state.value}"
                self._audit("run_all_stop", {
                    "reason": r["stopped_reason"], "task_id": r.get("task_id"),
                })
                return results
            # 显式终态（SETTLED+accepted/closed/expired）→ T-26 回 IDLE 取下一题
            self.state = RunState.IDLE
        return results

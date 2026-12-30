"""P2-1/P2-2 分析引擎契约对象（R3 §4 + R3.1 A/B/C + M1/M4 + F1–F5 + C.1）。

来源：`docs/架构-v0.3.0-总体架构设计-修订稿R3-20261225.md` §4.1–§4.6 +
`docs/架构-v0.3.0-总体架构设计-补充修订R3.1-20261225.md` A/B/C +
P2-2 开工单 F1–F5 + §十一 C.1。
零第三方依赖（stdlib dataclass）；只放定义与最小序列化辅助，不放实现。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

__all__ = [
    # 枚举
    "AnalysisStatus", "CompletionState", "StageStatus",
    "StopReason", "StopDetail", "ErrorKind", "ErrorStage",
    "CANONICAL_STAGES", "JOURNAL_EVENTS",
    # F3 degraded_reason
    "MODEL_CALL_UNKNOWN",
    # 契约对象
    "StageDetail", "AnalysisResult", "AnalysisError",
    "TaskInput", "InputManifestEntry", "ConfigSnapshot",
    "AnalysisRequest",
    "ModelCallRequest", "ModelResponse", "SubmissionPayload",
    "ToolCallRecord",
    # F2 fail-closed 容量校验
    "require_finite_model_call_capacity",
    "UNCONFIGURED_MODEL_CALL_CAPACITY",
    "RECOMMENDED_MODEL_CALL_CAPACITY",
    # 辅助
    "canonical_json",
]


# ── 枚举（R3.1 A.1 / B / C 的唯一合法值）──────────────────────────────

class AnalysisStatus(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"
    STOPPED = "stopped"


class CompletionState(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    STOPPED_EARLY = "stopped_early"


class StageStatus(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"
    SKIPPED = "skipped"


class StopReason(str, Enum):
    DEADLINE = "deadline"
    BUDGET_HARD = "budget_hard"
    CANCELLED = "cancelled"
    # null 用 None 表示，不用枚举成员


class StopDetail(str, Enum):
    """仅 stop_reason == cancelled 时允许非 None。"""
    EXTERNAL = "external"
    PLATFORM_SETTLED = "platform_settled"
    PLATFORM_EXPIRED = "platform_expired"
    PLATFORM_INCONSISTENT = "platform_inconsistent"
    INTERNAL = "internal"
    FATAL = "fatal"
    OPERATOR_DEV = "operator_dev"


class ErrorKind(str, Enum):
    """R3.1 A.1：唯一合法 kind（4 个）；input 不是合法 kind。"""
    INPUT_LIMIT = "input_limit"
    CONTRACT = "contract"
    INTERNAL = "internal"
    PORT_UNAVAILABLE = "port_unavailable"


class ErrorStage(str, Enum):
    INPUT = "input"
    AGENT0 = "agent0"
    QUARANTINE = "quarantine"
    SCOUT = "scout"
    VERIFY = "verify"
    DEEPEN = "deepen"
    ARBITER = "arbiter"
    REPORT = "report"
    PORT = "port"


#: 7 个规范阶段，按规范顺序（R3 §3.3.1）
CANONICAL_STAGES: tuple[str, ...] = (
    "agent0", "quarantine", "scout", "verify", "deepen", "arbiter", "report",
)

#: F5：Journal 十事件（R3 §4.7 唯一规范）
JOURNAL_EVENTS: tuple[str, ...] = (
    "run_started", "stage_started", "stage_completed",
    "model_call_requested", "model_call_settled",
    "tool_call_started", "tool_call_completed",
    "stage_artifact_written", "run_finished", "run_persisted",
)

#: F3：degraded_reason UNKNOWN 精确枚举（唯一成员）
#: 三情形（发送后超时 / 响应丢失 / 无法确认执行状态）统一映射到该值
MODEL_CALL_UNKNOWN = "model_call_unknown"


# ── 序列化辅助 ────────────────────────────────────────────────────────

def canonical_json(obj: Any) -> str:
    """确定性 JSON 序列化（sorted_keys, 紧凑分隔, UTF-8 非 ASCII 转义）。"""
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


# ── StageDetail（R3 §3.3.1，三字段全必填）─────────────────────────────

@dataclass
class StageDetail:
    stage: str          # agent0|quarantine|scout|verify|deepen|arbiter|report
    status: str         # ok|degraded|skipped
    reason: str | None  # ok 时必须 None；degraded/skipped 时必须非空 str

    def to_dict(self) -> dict:
        return {"stage": self.stage, "status": self.status, "reason": self.reason}


# ── AnalysisError（R3 §4.3 + R3.1 A.1）────────────────────────────────

class AnalysisError(Exception):
    """分析引擎统一错误。kind 只有 4 个合法值（R3.1 A.1）。"""

    def __init__(self, stage: str, kind: str, message: str = ""):
        self.stage = stage   # input|agent0|quarantine|scout|verify|deepen|arbiter|report|port
        self.kind = kind     # input_limit|contract|internal|port_unavailable
        self.message = message
        super().__init__(f"[{stage}/{kind}] {message}")


# ── AnalysisResult（R3 §4.2）─────────────────────────────────────────

@dataclass
class AnalysisResult:
    schema_version: str = "analysis-result/0.3.0"
    task_id: str = ""
    run_id: str = ""
    status: str = "ok"                          # ok|degraded|stopped
    completion_state: str = "complete"          # complete|partial|stopped_early
    stages_completed: list[str] = field(default_factory=list)
    stages_skipped: list[str] = field(default_factory=list)
    stages_degraded: list[str] = field(default_factory=list)
    stage_details: list[StageDetail] = field(default_factory=list)
    degradation_notes: list[str] = field(default_factory=list)
    stop_reason: str | None = None              # deadline|budget_hard|cancelled|None
    stop_detail: str | None = None              # 仅 cancelled 时非 None
    # 业务键名（R2/R3 §4.2，主项目键名保留）
    agent0_findings: list[dict] = field(default_factory=list)
    hypothesis_set: dict = field(default_factory=dict)
    verifications: list[dict] = field(default_factory=list)
    attack_chains: list[dict] = field(default_factory=list)
    final_report: dict | None = None
    reports: list[dict] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    node_errors: dict = field(default_factory=dict)
    quarantine_stats: dict = field(default_factory=dict)
    deepen_failures: list[dict] = field(default_factory=list)
    verify_degraded: bool = False
    severity_floor_upgraded: bool = False
    input_hash: str = ""
    input_skips: list[dict] = field(default_factory=list)
    config_hash: str = ""
    usage: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    run_journal_ref: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "status": self.status,
            "completion_state": self.completion_state,
            "stages_completed": self.stages_completed,
            "stages_skipped": self.stages_skipped,
            "stages_degraded": self.stages_degraded,
            "stage_details": [s.to_dict() for s in self.stage_details],
            "degradation_notes": self.degradation_notes,
            "stop_reason": self.stop_reason,
            "stop_detail": self.stop_detail,
            "agent0_findings": self.agent0_findings,
            "hypothesis_set": self.hypothesis_set,
            "verifications": self.verifications,
            "attack_chains": self.attack_chains,
            "final_report": self.final_report,
            "reports": self.reports,
            "tool_calls": self.tool_calls,
            "node_errors": self.node_errors,
            "quarantine_stats": self.quarantine_stats,
            "deepen_failures": self.deepen_failures,
            "verify_degraded": self.verify_degraded,
            "severity_floor_upgraded": self.severity_floor_upgraded,
            "input_hash": self.input_hash,
            "input_skips": self.input_skips,
            "config_hash": self.config_hash,
            "usage": self.usage,
            "provenance": self.provenance,
            "run_journal_ref": self.run_journal_ref,
        }


# ── TaskInput（R3 §4.1.1）───────────────────────────────────────────

@dataclass
class TaskInput:
    files: dict[str, str] = field(default_factory=dict)  # 已解码的 str
    prompt_text: str = ""
    metadata: dict = field(default_factory=dict)
    origin_ref: str = ""

    def to_dict(self) -> dict:
        return {
            "files": self.files,
            "prompt_text": self.prompt_text,
            "metadata": self.metadata,
            "origin_ref": self.origin_ref,
        }


# ── InputManifest（M1）───────────────────────────────────────────────

@dataclass
class InputManifestEntry:
    """所有枚举到的文件（included 与 skipped）的身份与哈希。"""
    path: str
    size: int
    sha256: str        # 按原始字节流式计算
    included: bool
    reason: str | None = None  # included=False 时必填

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "size": self.size,
            "sha256": self.sha256,
            "included": self.included,
            "reason": self.reason,
        }


def compute_input_hash(entries: list[InputManifestEntry]) -> str:
    """input_hash = sha256(canonical_json(input_manifest))。"""
    manifest = [e.to_dict() for e in entries]
    return hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()


# ── ToolCallRecord（F4：R3 §4.2 tool_calls 全量 10 字段）──────────────

@dataclass
class ToolCallRecord:
    """AnalysisResult.tool_calls 每条的全量记录（R3 §4.2）。"""
    tool_call_id: str = ""
    stage: str = ""
    tool: str = ""
    hypothesis_id: str = ""          # 可选
    args_digest: str = ""
    result_sha256: str = ""
    output_bytes: int = 0
    truncated: bool = False
    elapsed_ms: float = 0.0
    status: str = ""                 # ok|error

    def to_dict(self) -> dict:
        return {
            "tool_call_id": self.tool_call_id,
            "stage": self.stage,
            "tool": self.tool,
            "hypothesis_id": self.hypothesis_id,
            "args_digest": self.args_digest,
            "result_sha256": self.result_sha256,
            "output_bytes": self.output_bytes,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
            "status": self.status,
        }


# ── ConfigSnapshot（R3 §4.1.2 + M4 + F1/C.1/F2）───────────────────────

#: F2 sentinel：0 仅表示「未配置」，任何可执行模型调用路径不得解释为不限。
UNCONFIGURED_MODEL_CALL_CAPACITY = 0

#: F2 参考推荐值（非默认、不自动生效；依据见 p2-2 终版回执 §B-F2.4）。
#: 每 attempt 元数据约 0.9 KB（账本行约 289 B + journal requested/settled 约 612 B）；
#: 512 × 0.9 KB 约等于 460 KB，落在单 run 调用元数据约 1 MB 预算内。
RECOMMENDED_MODEL_CALL_CAPACITY = 512


def require_finite_model_call_capacity(value: object) -> int:
    """F2 fail-closed：校验 max_model_calls_per_run 必须是有限正整数。

    接受：int 且 > 0（bool 虽是 int 子类，显式拒绝）。
    拒绝：None / 未提供等价 / 0（含 UNCONFIGURED_MODEL_CALL_CAPACITY）/
    负数 / bool / 非 int（float/str/...）→ ValueError。
    返回合法容量本身。不提供「无限」可用形态。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_model_calls_per_run must be a finite positive int, "
            f"got {type(value).__name__}: {value!r}"
        )
    if value <= 0:
        raise ValueError(
            "max_model_calls_per_run must be a finite positive int "
            f"(> 0); 0/None means unconfigured and unlimited capacity is "
            f"forbidden (fail-closed); got {value!r}"
        )
    return value


@dataclass
class ConfigSnapshot:
    prompt_version: str = ""
    prompt_hashes: dict = field(default_factory=dict)    # 4 阶段
    tool_version: str = ""
    tool_hashes: dict = field(default_factory=dict)      # 5 工具
    schema_version: str = ""
    ruleset_version: str = ""                            # pitax-taxonomy-1.6.1
    model_ids: dict = field(default_factory=dict)
    runtime: dict = field(default_factory=dict)          # python, engine version
    deps: dict = field(default_factory=dict)             # pydantic/strands 版本或 None
    # M4：每阶段 prompt 最终组装后、调用端口前检查；超限 → input_limit
    max_rendered_prompt_bytes: int = 0
    # F1：stage_models 唯一权威（阶段→逻辑模型名字典）
    stage_models: dict = field(default_factory=dict)
    # C.1：报告语言（zh/en）+ 阶段超时（阶段→timeout_s 秒）
    lang: str = "zh"
    stage_timeouts: dict = field(default_factory=dict)
    # F2：调用账本容量上限（必须有限正整数；0=未配置 sentinel，
    # 不得当作不限；构造 gateway/可执行调用配置时经 model_call_capacity() 拒绝）
    max_model_calls_per_run: int = UNCONFIGURED_MODEL_CALL_CAPACITY

    def model_call_capacity(self) -> int:
        """返回可执行的有限容量；未配置/0/非法 → ValueError（fail-closed）。

        ConfigSnapshot 本身允许 0=未配置（便于纯序列化/哈希场景）；
        任何进入可执行模型调用的路径必须先过本方法或
        require_finite_model_call_capacity，禁止默认无限。
        """
        return require_finite_model_call_capacity(self.max_model_calls_per_run)

    def to_dict(self) -> dict:
        return {
            "prompt_version": self.prompt_version,
            "prompt_hashes": self.prompt_hashes,
            "tool_version": self.tool_version,
            "tool_hashes": self.tool_hashes,
            "schema_version": self.schema_version,
            "ruleset_version": self.ruleset_version,
            "model_ids": self.model_ids,
            "runtime": self.runtime,
            "deps": self.deps,
            "max_rendered_prompt_bytes": self.max_rendered_prompt_bytes,
            "stage_models": self.stage_models,
            "lang": self.lang,
            "stage_timeouts": self.stage_timeouts,
            "max_model_calls_per_run": self.max_model_calls_per_run,
        }

    def config_hash(self) -> str:
        return hashlib.sha256(canonical_json(self.to_dict()).encode("utf-8")).hexdigest()


# ── AnalysisRequest（R3 §4.1）────────────────────────────────────────

@dataclass
class AnalysisRequest:
    schema_version: str = "analysis-request/0.3.0"
    task_id: str = ""
    run_id: str = ""
    task_input: TaskInput = field(default_factory=TaskInput)
    budget_snapshot: dict = field(default_factory=dict)  # 只读快照
    tool_policy: dict = field(default_factory=dict)
    config_snapshot: ConfigSnapshot = field(default_factory=ConfigSnapshot)
    config_hash: str = ""
    resume: bool = False
    seed: int | None = None
    flags: dict = field(default_factory=dict)
    # M1：InputManifest 由输入适配层计算，经 AnalysisRequest 交给引擎
    input_manifest: list[InputManifestEntry] = field(default_factory=list)
    decode_replacements: int = 0

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "task_input": self.task_input.to_dict(),
            "budget_snapshot": self.budget_snapshot,
            "tool_policy": self.tool_policy,
            "config_snapshot": self.config_snapshot.to_dict(),
            "config_hash": self.config_hash,
            "resume": self.resume,
            "seed": self.seed,
            "flags": self.flags,
            "input_manifest": [e.to_dict() for e in self.input_manifest],
            "decode_replacements": self.decode_replacements,
        }


# ── ModelCallRequest / ModelResponse（R3 §4.4）───────────────────────

@dataclass
class ModelCallRequest:
    request_id: str          # 逻辑调用身份（不含 attempt）
    attempt: int             # >=1；重试递增
    operation_id: str        # arena 账本操作身份（每 attempt 唯一）
    stage: str
    model: str | None = None
    messages: list[dict] = field(default_factory=list)
    response_format: dict | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    timeout_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "attempt": self.attempt,
            "operation_id": self.operation_id,
            "stage": self.stage,
            "model": self.model,
            "messages": self.messages,
            "response_format": self.response_format,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "timeout_s": self.timeout_s,
        }


@dataclass
class ModelResponse:
    request_id: str
    attempt: int
    operation_id: str
    content: str = ""
    parsed: dict | None = None
    usage: dict = field(default_factory=dict)  # {"model_reported": {}, "gateway_measured": {}}
    model_id: str = ""
    model_version: str | None = None
    finish_reason: str | None = None
    latency_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "attempt": self.attempt,
            "operation_id": self.operation_id,
            "content": self.content,
            "parsed": self.parsed,
            "usage": self.usage,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "finish_reason": self.finish_reason,
            "latency_s": self.latency_s,
        }


# ── SubmissionPayload（R3 §4.6，信封 only）───────────────────────────

@dataclass
class SubmissionPayload:
    schema_version: str = "submission/0.3.0"
    task_id: str = ""
    run_id: str = ""
    payload_kind: str = ""
    body: Any = None                # 待官方（P4）
    evidence_refs: list[str] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "payload_kind": self.payload_kind,
            "body": self.body,
            "evidence_refs": self.evidence_refs,
            "provenance": self.provenance,
            "created_at": self.created_at,
        }

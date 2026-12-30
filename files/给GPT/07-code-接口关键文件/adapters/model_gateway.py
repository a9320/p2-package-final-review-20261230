"""MockModelGateway — ModelGatewayPort 的 Mock 实现（R3 §4.4 + F2/F3 + M9）。

确定性 MockModel（同输入同输出）；三身份 request_id / attempt / operation_id；
每 attempt 一条账本：REQUESTED → SUCCEEDED/FAILED/UNKNOWN/RATE_LIMITED/QUOTA_EXCEEDED。
UNKNOWN 必带 billing_state=possibly_billed、不记零费用；响应丢失抛
ModelCallUnknownError、默认禁止自动重发。
可注入故障 6 类：结构化输出非法 / 超时 / 429 / 响应丢失 / 额度耗尽 / 端口不可用。
F2：max_model_calls_per_run 必须有限正整数，构造即 fail-closed（0/None/负/非 int
→ ValueError）；满额 → 发出前拒绝，不产生新请求、不覆盖旧账目。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from agent.analysis.contracts import (
    MODEL_CALL_UNKNOWN,
    canonical_json,
    require_finite_model_call_capacity,
    ModelCallRequest,
    ModelResponse,
)
from agent.analysis.ports import BudgetSnapshot, ModelCallUnknownError

__all__ = ["MockModelGateway", "CallLedgerEntry", "FaultType"]

# F3：degraded_reason UNKNOWN 精确枚举（已移至 contracts.MODEL_CALL_UNKNOWN）

#: 6 类故障（M9）
_FAULT_TYPES = frozenset({
    "structured_output_invalid", "timeout", "rate_limited",
    "response_lost", "quota_exceeded", "port_unavailable",
})


class FaultType:
    STRUCTURED_OUTPUT_INVALID = "structured_output_invalid"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    RESPONSE_LOST = "response_lost"
    QUOTA_EXCEEDED = "quota_exceeded"
    PORT_UNAVAILABLE = "port_unavailable"


@dataclass
class CallLedgerEntry:
    """每 attempt 一条账本记录（R3 §4.4）。"""
    request_id: str = ""
    attempt: int = 1
    operation_id: str = ""
    stage: str = ""
    model: str = ""
    prompt_hash: str = ""
    request_sha256: str = ""
    status: str = "REQUESTED"      # REQUESTED → 终态
    billing_state: str = ""        # UNKNOWN 时 = possibly_billed
    cost: float = 0.0

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "attempt": self.attempt,
            "operation_id": self.operation_id,
            "stage": self.stage,
            "model": self.model,
            "prompt_hash": self.prompt_hash,
            "request_sha256": self.request_sha256,
            "status": self.status,
            "billing_state": self.billing_state,
            "cost": self.cost,
        }


class MockModelGateway:
    """Mock 模型网关，实现 ModelGatewayPort 协议。

    确定性：同输入同输出。可按阶段或 request_id 注入故障。
    F2 fail-closed：max_model_calls_per_run 必须显式有限正整数；
    0 / None / 负数 / 非 int → 构造抛 ValueError，不存在无限容量网关。
    """

    def __init__(
        self,
        *,
        max_model_calls_per_run: int | None = None,
        budget: BudgetSnapshot | None = None,
    ):
        if max_model_calls_per_run is None:
            raise ValueError(
                "max_model_calls_per_run is required (finite positive int); "
                "unlimited capacity is forbidden (fail-closed)"
            )
        # F2：构造即 fail-closed（0/负/bool/非 int 全拒）
        self._max_calls = require_finite_model_call_capacity(max_model_calls_per_run)
        self._ledger: list[CallLedgerEntry] = []
        self._faults: dict[str, str] = {}   # request_id 或 stage → fault_type
        self._budget = budget or BudgetSnapshot(remaining=1e9, limit=1e9)
        self._cancelled: set[str] = set()
        self._call_count = 0

    # ── 故障注入 ──────────────────────────────────────────────────────

    def inject_fault(self, key: str, fault_type: str) -> None:
        """按 request_id 或 stage 注入故障。"""
        if fault_type not in _FAULT_TYPES:
            raise ValueError(f"unknown fault: {fault_type!r}")
        self._faults[key] = fault_type

    def clear_faults(self) -> None:
        self._faults.clear()

    # ── ModelGatewayPort ──────────────────────────────────────────────

    def remaining_budget(self) -> BudgetSnapshot:
        return self._budget

    def cancel(self, request_id: str) -> None:
        self._cancelled.add(request_id)

    def complete(self, call: ModelCallRequest) -> ModelResponse:
        # F2：满额检查（发出前拒绝 fail-closed；构造已保证 _max_calls > 0）
        if self._call_count >= self._max_calls:
            raise RuntimeError(
                f"model call quota exhausted: {self._call_count}/{self._max_calls}"
            )

        # 预算检查
        if self._budget.remaining <= 0:
            raise RuntimeError("budget exhausted")

        # 取消检查
        if call.request_id in self._cancelled:
            raise RuntimeError(f"request cancelled: {call.request_id}")

        # 三身份（R3 §4.4）
        request_id = call.request_id
        attempt = call.attempt
        operation_id = call.operation_id or f"{request_id}:a{attempt}"

        # prompt_hash / request_sha256
        prompt_hash = hashlib.sha256(
            json.dumps(call.messages, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        request_sha256 = hashlib.sha256(
            canonical_json(call.to_dict()).encode("utf-8")
        ).hexdigest()[:16]

        # REQUESTED 账本（write-ahead 由 journal 层负责）
        entry = CallLedgerEntry(
            request_id=request_id, attempt=attempt, operation_id=operation_id,
            stage=call.stage, model=call.model or "mock",
            prompt_hash=prompt_hash, request_sha256=request_sha256,
        )
        self._ledger.append(entry)
        self._call_count += 1

        # 故障注入判定
        fault = self._faults.get(request_id) or self._faults.get(call.stage)

        if fault == FaultType.PORT_UNAVAILABLE:
            entry.status = "FAILED"
            raise ConnectionError(f"port unavailable: {request_id}")

        if fault == FaultType.QUOTA_EXCEEDED:
            entry.status = "QUOTA_EXCEEDED"
            raise RuntimeError(f"quota exceeded: {request_id}")

        if fault == FaultType.RATE_LIMITED:
            entry.status = "RATE_LIMITED"
            raise RuntimeError(f"rate limited: {request_id}")

        if fault == FaultType.RESPONSE_LOST:
            entry.status = "UNKNOWN"
            entry.billing_state = "possibly_billed"
            # 不记零费用：cost 保持 0 但 billing_state 标注
            raise ModelCallUnknownError(request_id, attempt, operation_id)

        if fault == FaultType.TIMEOUT:
            entry.status = "UNKNOWN"
            entry.billing_state = "possibly_billed"
            raise ModelCallUnknownError(request_id, attempt, operation_id)

        # 确定性 MockModel：同输入同输出
        content = self._deterministic_response(call)
        parsed = None
        if fault == FaultType.STRUCTURED_OUTPUT_INVALID:
            content = "NOT_VALID_JSON{{{"
            entry.status = "FAILED"
        else:
            entry.status = "SUCCEEDED"
            try:
                parsed = json.loads(content)
            except (json.JSONDecodeError, TypeError):
                parsed = None

        return ModelResponse(
            request_id=request_id, attempt=attempt, operation_id=operation_id,
            content=content, parsed=parsed,
            usage={
                "model_reported": {"prompt_tokens": 0, "completion_tokens": 0},
                "gateway_measured": {"latency_s": 0.0},
            },
            model_id=call.model or "mock",
            model_version="1.0",
            finish_reason="stop",
            latency_s=0.0,
        )

    def _deterministic_response(self, call: ModelCallRequest) -> str:
        """确定性响应：同 messages 内容 → 同输出。"""
        raw = json.dumps(call.messages, sort_keys=True, ensure_ascii=True)
        h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return json.dumps(
            {"mock": True, "hash": h, "stage": call.stage, "request_id": call.request_id},
            sort_keys=True,
        )

    # ── 账本查询 ──────────────────────────────────────────────────────

    @property
    def ledger(self) -> list[CallLedgerEntry]:
        return self._ledger

    def ledger_dict(self) -> list[dict]:
        return [e.to_dict() for e in self._ledger]

    def unknown_calls(self) -> list[CallLedgerEntry]:
        return [e for e in self._ledger if e.status == "UNKNOWN"]

    @property
    def call_count(self) -> int:
        return self._call_count

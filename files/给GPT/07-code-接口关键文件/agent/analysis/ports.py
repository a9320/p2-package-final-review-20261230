"""P2-1/P2-2 分析引擎端口定义（R3 §4.3–§4.7 + F4/F5）。

五个 Protocol：AnalysisEngine / ModelGatewayPort / ToolPort /
RunContextPort / RunJournalPort。只放定义，不放实现（实现在适配层）。

来源：`docs/架构-v0.3.0-总体架构设计-修订稿R3-20261225.md` §4.3–§4.7。
零第三方依赖（stdlib typing.Protocol）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from agent.analysis.contracts import (
    AnalysisRequest,
    AnalysisResult,
    ModelCallRequest,
    ModelResponse,
    ToolCallRecord,
)

__all__ = [
    "AnalysisEngine", "ModelGatewayPort", "ToolPort",
    "RunContextPort", "RunJournalPort",
    "BudgetSnapshot", "ModelCallUnknownError",
]


# ── 类型与异常 ────────────────────────────────────────────────────────

@dataclass
class BudgetSnapshot:
    """预算只读快照（来自 arena 账本，权威）。"""
    remaining: float = 0.0
    limit: float = 0.0
    used: float = 0.0
    currency: str = "USD"

    def to_dict(self) -> dict:
        return {
            "remaining": self.remaining,
            "limit": self.limit,
            "used": self.used,
            "currency": self.currency,
        }


class ModelCallUnknownError(Exception):
    """模型响应丢失（已发出调用但未收到响应）。

    记 UNKNOWN + billing_state=possibly_billed；默认禁止自动重发。
    """

    def __init__(self, request_id: str, attempt: int, operation_id: str):
        self.request_id = request_id
        self.attempt = attempt
        self.operation_id = operation_id
        super().__init__(
            f"model call unknown: request_id={request_id} attempt={attempt} "
            f"operation_id={operation_id}"
        )


# ── 五个 Protocol ─────────────────────────────────────────────────────

@runtime_checkable
class AnalysisEngine(Protocol):
    """分析引擎（R3 §4.3）。同步单次；LLM 只经 ModelGatewayPort。"""
    name: str
    version: str

    def analyze(self, request: AnalysisRequest) -> AnalysisResult: ...


@runtime_checkable
class ModelGatewayPort(Protocol):
    """模型网关端口（R3 §4.4）。三身份：request_id / attempt / operation_id。"""

    def complete(self, call: ModelCallRequest) -> ModelResponse: ...

    def cancel(self, request_id: str) -> None: ...

    def remaining_budget(self) -> BudgetSnapshot: ...


@runtime_checkable
class ToolPort(Protocol):
    """外部工具端口（R3 §4.5 + F4）。

    类别 1 工具（纯本地只读确定性）由引擎进程内直调，不经此端口；
    类别 2/3 工具经此端口 → ToolRegistry（P2 后续批次实现）。
    F4：execute 返回 ToolCallRecord（含 R3 §4.2 全量 10 字段所需信息）。
    """

    def execute(
        self,
        tool_id: str,
        args: dict[str, Any],
        *,
        tool_call_id: str = "",
    ) -> ToolCallRecord: ...


@runtime_checkable
class RunContextPort(Protocol):
    """运行上下文只读端口（R3 §4.4/§4.1.3）。"""

    def budget_remaining(self) -> BudgetSnapshot: ...

    def cancelled(self) -> bool: ...


@runtime_checkable
class RunJournalPort(Protocol):
    """阶段级运行记录端口（R3 §4.7 + F5）。

    十事件（JOURNAL_EVENTS）照 R3 §4.7 唯一规范，不得自行改造。
    外层实现/持有（AnalysisRunJournal），经端口注入。
    M5 时序：model_call_requested fsync 先于端口调用；
    tool_call_started fsync 先于工具执行。
    """

    def append(self, event: str, data: dict[str, Any]) -> None: ...

    def flush(self) -> None: ...

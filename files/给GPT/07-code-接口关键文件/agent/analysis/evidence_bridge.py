"""EvidenceBridge — 分析结果与阶段产物 → EvidenceStore 索引行（R3 §5.5）。

行类型：analysis_run / analysis_agent0_finding / analysis_hypothesis /
analysis_tool_call / analysis_verification / analysis_attack_chain /
analysis_node_error / analysis_final_report。
operation_id = f"{run_id}:{kind}:{local_key}" 幂等。
稳定 ID 规则照 R3 §5.5。拓扑序写、父引用 DAG 校验。
不 import agent.evidence_store（分层：只依赖 contracts + 注入回调）。
"""
from __future__ import annotations

import hashlib
from typing import Any, Callable

from agent.analysis.contracts import canonical_json

__all__ = ["EvidenceBridge", "make_stable_id"]


def make_stable_id(kind: str, **kwargs: str) -> str:
    """R3 §5.5 稳定 ID 规则。"""
    if kind == "analysis_agent0_finding":
        h = kwargs.get("content_hash", "")
        return f"A0:{h[:16]}"
    if kind == "analysis_hypothesis":
        n = kwargs.get("index", "1")
        return f"H{n}"
    if kind == "analysis_verification":
        hid = kwargs.get("hypothesis_id", "")
        return f"V:{hid}"
    if kind == "analysis_attack_chain":
        sid = kwargs.get("source_hypothesis_id", "")
        return f"AC:{sid}"
    if kind == "analysis_tool_call":
        stage = kwargs.get("stage", "")
        seq = kwargs.get("seq", "0001")
        return f"TC:{stage}:{seq}"
    if kind == "analysis_node_error":
        stage = kwargs.get("stage", "")
        return f"NE:{stage}"
    if kind == "analysis_final_report":
        return "FR"
    if kind == "analysis_run":
        return "RUN"
    return kind


class EvidenceBridge:
    """经注入回调写 EvidenceStore（不直接 import）。

    append_fn: Callable[[dict], dict] — 外层注入 EvidenceStore.append。
    """

    def __init__(
        self,
        run_id: str,
        append_fn: Callable[[dict], dict],
    ):
        self.run_id = run_id
        self._append = append_fn
        self._written: set[str] = set()   # 幂等：已写 operation_id
        self._rows: list[dict] = []

    def _op_id(self, kind: str, local_key: str) -> str:
        return f"{self.run_id}:{kind}:{local_key}"

    def _content_sha256(self, data: dict) -> str:
        """content_sha256：排除 summary / parent_evidence_ids。"""
        excluded = {k: v for k, v in data.items()
                    if k not in ("summary", "parent_evidence_ids")}
        return hashlib.sha256(canonical_json(excluded).encode("utf-8")).hexdigest()

    def _write(self, kind: str, local_key: str, data: dict,
               parent_ids: list[str] | None = None) -> dict:
        op_id = self._op_id(kind, local_key)
        if op_id in self._written:
            return {}  # 幂等跳过
        # 父引用存在性校验
        for pid in (parent_ids or []):
            if pid not in self._written:
                raise ValueError(f"parent evidence not found: {pid} (for {op_id})")
        row = {
            "operation_id": op_id,
            "kind": kind,
            "content_sha256": self._content_sha256(data),
            "summary": data.get("summary", ""),
            "parent_evidence_ids": parent_ids or [],
            **data,
        }
        result = self._append(row)
        self._written.add(op_id)
        self._rows.append(row)
        return result

    # ── 各行类型 ──────────────────────────────────────────────────────

    def write_run(self, **data: Any) -> dict:
        return self._write("analysis_run", "RUN", data)

    def write_agent0_finding(self, content_hash: str, **data: Any) -> dict:
        fid = make_stable_id("analysis_agent0_finding", content_hash=content_hash)
        return self._write("analysis_agent0_finding", fid, data)

    def write_hypothesis(self, index: str, **data: Any) -> dict:
        hid = make_stable_id("analysis_hypothesis", index=index)
        parents = data.pop("parent_evidence_ids", [])
        return self._write("analysis_hypothesis", hid, data, parents)

    def write_tool_call(self, stage: str, seq: str, **data: Any) -> dict:
        tid = make_stable_id("analysis_tool_call", stage=stage, seq=seq)
        return self._write("analysis_tool_call", tid, data)

    def write_verification(self, hypothesis_id: str, **data: Any) -> dict:
        vid = make_stable_id("analysis_verification", hypothesis_id=hypothesis_id)
        parents = data.pop("parent_evidence_ids", [])
        return self._write("analysis_verification", vid, data, parents)

    def write_attack_chain(self, source_hypothesis_id: str, **data: Any) -> dict:
        aid = make_stable_id("analysis_attack_chain",
                             source_hypothesis_id=source_hypothesis_id)
        parents = data.pop("parent_evidence_ids", [])
        return self._write("analysis_attack_chain", aid, data, parents)

    def write_node_error(self, stage: str, **data: Any) -> dict:
        nid = make_stable_id("analysis_node_error", stage=stage)
        return self._write("analysis_node_error", nid, data)

    def write_final_report(self, **data: Any) -> dict:
        return self._write("analysis_final_report", "FR", data)

    @property
    def rows(self) -> list[dict]:
        return self._rows

    @property
    def written_ids(self) -> set[str]:
        return self._written

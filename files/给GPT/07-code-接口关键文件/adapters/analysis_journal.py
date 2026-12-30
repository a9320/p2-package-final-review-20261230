"""AnalysisRunJournal — RunJournalPort 的 arena 侧实现（R3 §4.7 + §5.4 + F5 + M5）。

{data_dir}/analysis_runs/<run_id>/journal.jsonl，append-only，write-ahead + fsync。
十事件照 JOURNAL_EVENTS 唯一规范。run_persisted 是唯一持久化完成标记。
崩溃恢复：requested 无 settled = UNKNOWN/possibly_billed、不自动重发；
tool_call_started 无 completed = interrupted_unknown、默认不重放。
Resume 默认关闭（fail-closed）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.analysis.contracts import JOURNAL_EVENTS

__all__ = ["AnalysisRunJournal", "ResumeState", "RecoveryView"]


@dataclass
class ResumeState:
    """崩溃恢复状态（R3 §4.7 形状）。

    {run_id, journal_ref, completed_stages, model_calls, tool_calls}
    """
    run_id: str = ""
    journal_ref: dict = field(default_factory=dict)      # {path, sha256}
    completed_stages: list[dict] = field(default_factory=list)  # [{stage, output_ref, sha256}]
    model_calls: list[dict] = field(default_factory=list)       # 全部模型调用
    tool_calls: list[dict] = field(default_factory=list)        # 全部工具调用

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "journal_ref": self.journal_ref,
            "completed_stages": self.completed_stages,
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
        }


@dataclass
class RecoveryView:
    """辅助对象：崩溃恢复的便捷视图（UNKNOWN / interrupted / persisted）。"""
    run_id: str = ""
    unknown_model_calls: list[dict] = field(default_factory=list)
    interrupted_tools: list[dict] = field(default_factory=list)
    run_persisted: bool = False
    events: list[dict] = field(default_factory=list)


class AnalysisRunJournal:
    """append-only JSONL journal，write-ahead + fsync。

    实现 RunJournalPort 协议（append / flush）。
    """

    def __init__(self, data_dir: str | Path, run_id: str):
        self.run_id = run_id
        self._dir = Path(data_dir) / "analysis_runs" / run_id
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "journal.jsonl"
        self._seq = self._read_max_seq()
        self._fh = None  # lazy open

    def _read_max_seq(self) -> int:
        """读已有 journal.jsonl 的最大 seq，续号。"""
        if not self._path.exists():
            return 0
        max_seq = 0
        with open(self._path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rec = json.loads(line)
                        max_seq = max(max_seq, rec.get("seq", 0))
                    except json.JSONDecodeError:
                        continue
        return max_seq

    @property
    def path(self) -> Path:
        return self._path

    def _ensure_open(self) -> None:
        if self._fh is None:
            self._fh = open(self._path, "a", encoding="utf-8")

    def append(self, event: str, data: dict[str, Any]) -> None:
        """write-ahead：写入并 fsync 后才返回。"""
        if event not in JOURNAL_EVENTS:
            raise ValueError(f"unknown journal event: {event!r}")
        self._seq += 1
        record = {
            "seq": self._seq,
            "event": event,
            "ts": time.time(),
            **data,
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        self._ensure_open()
        self._fh.write(line)
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def flush(self) -> None:
        self._ensure_open()
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None

    def sha256(self) -> str:
        """journal 文件内容 sha256。"""
        return hashlib.sha256(self._path.read_bytes()).hexdigest()

    # ── 崩溃恢复 ──────────────────────────────────────────────────────

    @classmethod
    def recover(cls, data_dir: str | Path, run_id: str) -> ResumeState:
        """读回 journal，生成 ResumeState（R3 §4.7 形状）。"""
        path = Path(data_dir) / "analysis_runs" / run_id / "journal.jsonl"
        state = ResumeState(run_id=run_id)
        if not path.exists():
            return state

        import hashlib as _hashlib
        raw = path.read_bytes()
        state.journal_ref = {
            "path": str(path),
            "sha256": _hashlib.sha256(raw).hexdigest(),
        }

        events = []
        for line in raw.decode("utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))

        settled_ops: set[str] = set()
        completed_tools: set[str] = set()
        stage_outputs: dict[str, dict] = {}
        model_calls: list[dict] = []
        tool_calls: list[dict] = []

        for ev in events:
            etype = ev.get("event", "")
            if etype == "model_call_settled":
                settled_ops.add(ev.get("operation_id", ""))
            elif etype == "tool_call_completed":
                completed_tools.add(ev.get("tool_call_id", ""))
            elif etype == "stage_completed":
                stage_outputs[ev.get("stage", "")] = {
                    "stage": ev.get("stage", ""),
                    "output_ref": ev.get("output_sha256", ""),
                    "sha256": ev.get("output_sha256", ""),
                }
            elif etype == "run_persisted":
                pass  # completed_stages 从 stage_completed 收集

        for ev in events:
            etype = ev.get("event", "")
            if etype == "model_call_requested":
                model_calls.append({
                    "request_id": ev.get("request_id", ""),
                    "attempt": ev.get("attempt", 1),
                    "operation_id": ev.get("operation_id", ""),
                    "stage": ev.get("stage", ""),
                    "settled": ev.get("operation_id", "") in settled_ops,
                })
            elif etype == "tool_call_started":
                tool_calls.append({
                    "tool_call_id": ev.get("tool_call_id", ""),
                    "stage": ev.get("stage", ""),
                    "tool": ev.get("tool", ""),
                    "completed": ev.get("tool_call_id", "") in completed_tools,
                })

        state.completed_stages = list(stage_outputs.values())
        state.model_calls = model_calls
        state.tool_calls = tool_calls
        return state

    @classmethod
    def recover_view(cls, data_dir: str | Path, run_id: str) -> RecoveryView:
        """辅助视图：UNKNOWN / interrupted / persisted（便捷查询）。"""
        path = Path(data_dir) / "analysis_runs" / run_id / "journal.jsonl"
        view = RecoveryView(run_id=run_id)
        if not path.exists():
            return view

        events = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                events.append(json.loads(line))
        view.events = events

        settled_ops: set[str] = set()
        completed_tools: set[str] = set()
        for ev in events:
            if ev.get("event") == "model_call_settled":
                settled_ops.add(ev.get("operation_id", ""))
            elif ev.get("event") == "tool_call_completed":
                completed_tools.add(ev.get("tool_call_id", ""))
            elif ev.get("event") == "run_persisted":
                view.run_persisted = True

        for ev in events:
            if ev.get("event") == "model_call_requested":
                op = ev.get("operation_id", "")
                if op not in settled_ops:
                    view.unknown_model_calls.append({
                        "request_id": ev.get("request_id", ""),
                        "attempt": ev.get("attempt", 1),
                        "operation_id": op,
                        "stage": ev.get("stage", ""),
                    })
            elif ev.get("event") == "tool_call_started":
                tcid = ev.get("tool_call_id", "")
                if tcid not in completed_tools:
                    view.interrupted_tools.append({
                        "tool_call_id": tcid,
                        "stage": ev.get("stage", ""),
                        "tool": ev.get("tool", ""),
                    })
        return view

    def is_resume_enabled(self) -> bool:
        """阶段级 resume 默认关闭（fail-closed）。"""
        return False

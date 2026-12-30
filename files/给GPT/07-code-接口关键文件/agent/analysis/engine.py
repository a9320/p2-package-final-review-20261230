"""CodeRiskGraphEngine — AnalysisEngine 包装层（H1/H3/H6/H7）。

职责（实施计划 ①.2 #1）：
- `run(AnalysisRequest) -> AnalysisResult`（`analyze` 同义，满足 ports 协议）；
- 包装 `graph.pipeline.run_pipeline`；同步单次；不碰 TaskRunner/Checkpoint/
  SubmitGate/ledger；
- **容量校验入口**（H3/S-1）：入口做一次 `config.model_call_capacity()`
  fail-fast（0/未配置 → ValueError→AnalysisError(contract)；**不替代**各调用点校验）；
- **输入边界**（H6 / R3 §4.1.1）：路径规范化与拒绝、max_files / max_file_bytes /
  max_total_bytes / prompt_text 上限、二进制跳过、input_manifest + input_hash、
  `make_bound_tool` 不可变快照。
"""
from __future__ import annotations

import hashlib
from types import MappingProxyType
from typing import Any

from agent.analysis.contracts import (
    AnalysisError,
    AnalysisRequest,
    AnalysisResult,
    InputManifestEntry,
    compute_input_hash,
)
from agent.analysis.graph.pipeline import run_pipeline
from agent.analysis.tools.pitax_scan import make_bound_tool

__all__ = [
    "CodeRiskGraphEngine",
    "InputLimits",
    "prepare_task_input",
    "PreparedInput",
]

# ── R3 §4.1.1 默认上限 ────────────────────────────────────────────────


class InputLimits:
    max_files = 2000                 # 超过 → 拒绝整个输入（input_limit）
    max_file_bytes = 512 * 1024      # 单文件超限 → 跳过 + 披露 file_too_large
    max_total_bytes = 8 * 1024 * 1024  # 确定性装填；超量跳过 + total_limit
    max_prompt_text_bytes = 64 * 1024  # prompt_text 超限 → 拒绝（input_limit）


class PreparedInput:
    """输入边界处理产物（快照 + 清单 + 跳过披露）。"""

    def __init__(self, files, manifest, skips, input_hash, prompt_text,
                 metadata, origin_ref, bound_tool):
        self.files = files                  # MappingProxyType 快照
        self.manifest: list[InputManifestEntry] = manifest
        self.skips: list[dict] = skips
        self.input_hash = input_hash
        self.prompt_text = prompt_text
        self.metadata = metadata
        self.origin_ref = origin_ref
        self.bound_tool = bound_tool        # make_bound_tool 快照闭包


def _normalize_path(raw: str) -> str:
    """路径规范化（UTF-8 str；\\→/；去前导 ./）。非法 → ValueError。"""
    if not isinstance(raw, str):
        raise ValueError("path must be str")
    if "\x00" in raw:
        raise ValueError("path contains NUL")
    p = raw.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p:
        raise ValueError("empty path")
    if p.startswith("/") or (len(p) >= 2 and p[1] == ":"):
        raise ValueError(f"absolute path rejected: {raw!r}")
    parts = p.split("/")
    if any(seg == ".." for seg in parts):
        raise ValueError(f"path segment '..' rejected: {raw!r}")
    if any(seg == "." for seg in parts):
        raise ValueError(f"path segment '.' rejected: {raw!r}")
    return p


def _is_binary(text: str) -> bool:
    return "\x00" in text[:4096]


def prepare_task_input(task_input, *, limits: InputLimits | None = None) -> PreparedInput:
    """引擎入口输入边界强制（H6；R3 §4.1.1）。

    - 值必须 str / 路径合法性 / 规范化后重复 → `contract`；
    - max_files 超限 / prompt_text 超限 → `input_limit`（拒绝整个输入）；
    - 单文件超限 / 二进制 / 总量超限 → 跳过 + `input_skips` 披露；
    - 产出不可变文件快照 + `make_bound_tool` 绑定（快照语义）。
    """
    lim = limits or InputLimits()
    files_in = task_input.files or {}
    prompt_text = task_input.prompt_text or ""

    pb = len(prompt_text.encode("utf-8"))
    if pb > lim.max_prompt_text_bytes:
        raise AnalysisError("input", "input_limit",
                            f"prompt_text {pb} bytes > limit {lim.max_prompt_text_bytes}")

    if len(files_in) > lim.max_files:
        raise AnalysisError("input", "input_limit",
                            f"file count {len(files_in)} > max_files {lim.max_files}")

    # 路径规范化 + 合法性 + 去重（contract）
    normalized: dict[str, str] = {}
    for raw_path, content in files_in.items():
        if not isinstance(content, str):
            raise AnalysisError("input", "contract",
                                f"value must be str: {raw_path!r}")
        try:
            p = _normalize_path(raw_path)
        except ValueError as exc:
            raise AnalysisError("input", "contract", str(exc)) from None
        if p in normalized:
            raise AnalysisError("input", "contract",
                                f"duplicate path after normalization: {p!r}")
        normalized[p] = content

    # 确定性装填：规范化路径 UTF-8 升序
    skips: list[dict] = []
    manifest: list[InputManifestEntry] = []
    included: dict[str, str] = {}
    total = 0
    for p in sorted(normalized.keys()):
        content = normalized[p]
        raw_bytes = content.encode("utf-8")
        size = len(raw_bytes)
        sha = hashlib.sha256(raw_bytes).hexdigest()
        reason = None
        ok = True
        if _is_binary(content):
            ok, reason = False, "binary"
        elif size > lim.max_file_bytes:
            ok, reason = False, "file_too_large"
        elif total + size > lim.max_total_bytes:
            ok, reason = False, "total_limit"
        if ok:
            included[p] = content
            total += size
            manifest.append(InputManifestEntry(
                path=p, size=size, sha256=sha, included=True))
        else:
            skips.append({"path": p, "reason": reason})
            manifest.append(InputManifestEntry(
                path=p, size=size, sha256=sha, included=False, reason=reason))

    input_hash = compute_input_hash(manifest)
    snapshot = MappingProxyType(dict(included))
    bound_tool = make_bound_tool(snapshot)  # 闭包绑定快照；改原字典不影响
    return PreparedInput(
        files=snapshot, manifest=manifest, skips=skips,
        input_hash=input_hash, prompt_text=prompt_text,
        metadata=dict(task_input.metadata or {}),
        origin_ref=task_input.origin_ref or "",
        bound_tool=bound_tool,
    )


class CodeRiskGraphEngine:
    """AnalysisEngine 包装（ports.AnalysisEngine 协议：name/version/analyze）。"""

    name = "code-risk-graph"
    version = "0.3.0"

    def __init__(self, *, gateway: Any, journal: Any = None,
                 evidence: Any = None, limits: InputLimits | None = None):
        self._gateway = gateway
        self._journal = journal
        self._evidence = evidence
        self._limits = limits or InputLimits()

    def run(self, request: AnalysisRequest) -> AnalysisResult:
        """入口：容量 fail-fast（H3）→ 输入边界（H6）→ run_pipeline（M16-8）。"""
        config = request.config_snapshot
        # H3/S-1：引擎入口一次总校验（fail-fast；不替代各调用点校验）
        try:
            config.model_call_capacity()
        except ValueError as exc:
            raise AnalysisError("input", "contract",
                                f"model_call_capacity: {exc}") from None

        prepared = prepare_task_input(request.task_input, limits=self._limits)
        result = run_pipeline(
            dict(prepared.files),
            config,
            gateway=self._gateway,
            journal=self._journal,
            evidence=self._evidence,
            run_id=request.run_id or "",
            task_id=request.task_id or "",
            model=None,
            input_hash=prepared.input_hash,
            input_skips=prepared.skips,
        )
        # input_manifest 进结果 provenance（M1：含被跳过文件身份与哈希）
        result.provenance["input_manifest"] = [
            e.to_dict() for e in prepared.manifest]
        return result

    def analyze(self, request: AnalysisRequest) -> AnalysisResult:
        """ports.AnalysisEngine 协议入口（与 run 同义）。"""
        return self.run(request)

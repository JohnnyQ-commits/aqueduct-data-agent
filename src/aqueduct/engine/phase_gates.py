"""Phase 完成硬门槛（ClaudeCode 架构借鉴升级区 P0）。

"errors 被静默忽略"的状态机形态根治：done 不是"节点跑完了"，是
"产出在场且工具链无未处理错误"。

两件事：
1. node_sql 的 sql_done 打标时机挪到工具链之后（工具链异常进 errors
   → 不打标，checkpoint 冻结判据/UI 进度/resume 前缀不再被骗过）
2. phase_completion(state) 是全管道完成状态的唯一权威判据——UI/
   checkpoint/报告从此只从这里派生，不读散落的 metadata 键。
"""

from __future__ import annotations

from .state import WorkflowState

# 各 Phase 的 done 标记键（metadata 内）。完成判据 = 标记为 "true"
# 且 state["errors"] 无未处理项。
_PHASE_MARKERS: dict[str, str] = {
    "phase4": "sql_done",
    "phase45": "review_done",
    "phase5": "dqc_done",
    "phase6": "report_done",
}


def _marker_is_true(state: WorkflowState, key: str) -> bool:
    return (state.get("metadata") or {}).get(key) == "true"


def phase_completion(state: WorkflowState) -> dict:
    """全管道完成状态唯一权威判据。

    Returns:
        {"phase4": bool, "phase45": bool, "phase5": bool, "phase6": bool,
         "unhandled_errors": [...], "all_done": bool}

    all_done = 全部 Phase 标记为 true **且** errors 为空——errors 非空
    （存在未处理错误）时即使各标记齐备也不算完成：标记可以由降级路径
    打上（如缺章横幅降级后 review_done=true），但 errors 在场说明管道
    实际状态与标记不一致，硬门槛拒绝承认。
    """
    unhandled = list(state.get("errors") or [])
    result: dict = {phase: _marker_is_true(state, key) for phase, key in _PHASE_MARKERS.items()}
    result["unhandled_errors"] = unhandled
    result["all_done"] = all(result[p] for p in _PHASE_MARKERS) and not unhandled
    return result

"""REST + SSE 端点 — API 契约实现（模型见 schemas.py）。

状态映射（CurrentRun.status）：
- result 非 None：success→done / halted→halted / 否则→failed
- pending_confirm 非 None：waiting_confirm
- worker 已死但无 result（防御兜底）：failed（合成错误，与 Gradio app.py 对齐）
- 其余：running
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException

from . import registry as reg
from .schemas import RunAccepted, RunRequest, RunSummary

router = APIRouter(prefix="/api")


def _status_of(sess) -> str:
    if sess.result is not None:
        if sess.result.halted:
            return "halted"
        return "done" if sess.result.success else "failed"
    if sess.pending_confirm is not None:
        return "waiting_confirm"
    if not sess.is_alive():
        return "failed"  # worker 死未落终态（防御兜底）
    return "running"


def _result_payload(sess) -> dict:
    """终态载荷；worker 死未落终态时合成错误（SSE/快照共用）。"""
    if sess.result is not None:
        return {
            "success": sess.result.success,
            "halted": sess.result.halted,
            "errors": list(sess.result.errors),
            "degradations": list(sess.result.degradations),
            "artifacts": [Path(a).name for a in sess.result.artifacts],
        }
    return {
        "success": False,
        "halted": False,
        "errors": ["任务线程已退出但未落终态，请检查输出目录"],
        "degradations": [],
        "artifacts": [],
    }


@router.get("/runs", response_model=list[RunSummary])
def list_runs() -> list[RunSummary]:
    items = [RunSummary(**r) for r in reg.scan_run_dirs()]
    r = reg.registry
    sess = r.session
    if sess is not None:
        artifacts = [Path(a).name for a in sess.result.artifacts] if sess.result else []
        live = RunSummary(
            name=r.run_name,
            status=_status_of(sess),
            created_at=datetime.fromtimestamp(r.started_at, tz=timezone.utc).isoformat(),
            artifact_count=len(artifacts),
            artifacts=artifacts,
            current=True,
        )
        items = [live] + [i for i in items if i.name != live.name]
    return items


@router.post("/run", response_model=RunAccepted, status_code=201)
def create_run(payload: RunRequest) -> RunAccepted:
    if reg.registry.is_running():
        raise HTTPException(409, "已有运行中任务（单会话约束），请等待完成或先停止")
    if not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        raise HTTPException(422, "LLM key 未配置：请设置 ANTHROPIC_AUTH_TOKEN 环境变量后重启服务")
    name = reg.registry.start(payload.requirement, payload.name)
    return RunAccepted(name=name)

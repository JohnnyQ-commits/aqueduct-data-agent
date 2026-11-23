"""REST + SSE 端点 — API 契约实现（模型见 schemas.py）。

状态映射（CurrentRun.status）：
- result 非 None：success→done / halted→halted / 否则→failed
- pending_confirm 非 None：waiting_confirm
- worker 已死但无 result（防御兜底）：failed（合成错误，与 Gradio app.py 对齐）
- 其余：running
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse

from . import registry as reg
from .schemas import (
    ConfirmAck,
    ConfirmPayload,
    ConfirmQuestion,
    CurrentRun,
    LineageField,
    LineagePayload,
    LogTail,
    RunAccepted,
    RunRequest,
    RunResult,
    RunSummary,
)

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
        run_dir = reg.get_output_dir() / r.run_name
        # 运行中：终态 result 未到，产物清单从盘上实时派生（Phase 文件
        # 边跑边写）——checklist 的「验证产物」证据来源（2026-11-16 实录：
        # 只读 result 时运行中证据恒为空）。
        if not artifacts and run_dir.is_dir():
            artifacts = sorted(
                f.name
                for f in run_dir.iterdir()
                if f.is_file()
                and not f.name.startswith("task.")
                and f.name != ".pipeline_manifest.json"
            )
        live = RunSummary(
            name=r.run_name,
            status=_status_of(sess),
            created_at=datetime.fromtimestamp(r.started_at, tz=timezone.utc).isoformat(),
            artifact_count=len(artifacts),
            artifacts=artifacts,
            # 耗时/阶段耗时与历史条目同源（task log 推导）——步骤条时长显示
            # 依赖这两个字段（2026-11-16 实录：live 分支漏带 → 时长恒空）
            duration_seconds=reg._duration_from_task_log(run_dir),
            phase_durations=reg._phase_durations_from_task_log(run_dir),
            current=True,
        )
        items = [live] + [i for i in items if i.name != live.name]
    return items


@router.post("/run", response_model=RunAccepted, status_code=201)
def create_run(payload: RunRequest) -> RunAccepted:
    if reg.registry.is_running():  # 快路径；真正的原子门在 start_once
        raise HTTPException(409, "已有运行中任务（单会话约束），请等待完成或先停止")
    if not os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        raise HTTPException(422, "LLM key 未配置：请设置 ANTHROPIC_AUTH_TOKEN 环境变量后重启服务")
    name = reg.registry.start_once(payload.requirement, payload.name)
    if name is None:  # 竞态兜底：快路径后另一请求已抢先 start
        raise HTTPException(409, "已有运行中任务（单会话约束），请等待完成或先停止")
    return RunAccepted(name=name)


@router.get("/runs/current", response_model=CurrentRun)
def current_run() -> CurrentRun:
    r = reg.registry
    sess = r.session
    if sess is None:
        return CurrentRun(exists=False)
    if sess.result is not None and r.finished_at is None:
        r.finished_at = time.time()  # 终态耗时冻结
    duration = None
    if r.started_at:
        end = r.finished_at or time.time()
        duration = round(end - r.started_at, 1)
    confirm = None
    if sess.pending_confirm is not None:
        confirm = ConfirmQuestion(
            summary=sess.pending_confirm.summary,
            questions=list(sess.pending_confirm.questions),
        )
    # 运行中/等待确认：result 必须为 null——它是前端判断「是否终态」的唯一
    # 信号（checklist/stepper 只在未终态渲染）。_result_payload 的合成错误
    # 只属于「worker 死未落终态」的 failed 兜底（2026-11-16 实录：无条件
    # 合成让运行中页面永远显示「线程已退出」且 checklist 永不出现）。
    status = _status_of(sess)
    result = RunResult(**_result_payload(sess)) if status in ("done", "failed", "halted") else None
    return CurrentRun(
        exists=True,
        name=r.run_name,
        status=status,
        idx=sess.current_idx,
        duration_seconds=duration,
        requirement=r.requirement_text,
        confirm=confirm,
        result=result,
    )


@router.post("/confirm", response_model=ConfirmAck)
def confirm(payload: ConfirmPayload) -> ConfirmAck:
    sess = reg.registry.session
    if sess is None:
        return ConfirmAck(accepted=False)
    if payload.action == "skip":
        # 与 600s 答题超时降级同一引擎语义：空答案继续
        return ConfirmAck(accepted=sess.submit("continue", []))
    return ConfirmAck(accepted=sess.submit(payload.action, payload.answers))


SSE_POLL_SECONDS = 0.5


def _compact_snapshot() -> tuple[str, bool]:
    """紧凑快照 JSON + 是否终态（SSE 载荷——字段少，前端收到事件后再拉全量快照）。"""
    sess = reg.registry.session
    if sess is None:
        return json.dumps({"status": "idle"}, ensure_ascii=False), False
    result = None
    terminal = False
    if sess.result is not None:
        result = _result_payload(sess)
        terminal = True
    elif not sess.is_alive():
        result = _result_payload(sess)  # 死未落终态 → 合成错误，也按终态关流
        terminal = True
    payload = {
        "status": _status_of(sess),
        "idx": sess.current_idx,
        "confirm": sess.pending_confirm is not None,
        "result": result,
    }
    return json.dumps(payload, ensure_ascii=False), terminal


@router.get("/events")
async def events() -> StreamingResponse:
    """快照 diff 转推送：0.5s 读一次快照，有变化才 yield；终态事件后关流。

    线程握手契约不改——快照读取全是普通属性访问，asyncio.sleep 让出事件循环。
    """

    async def gen():
        last = ""
        while True:
            snap, terminal = _compact_snapshot()
            if snap != last:
                last = snap
                yield f"data: {snap}\n\n"
            if terminal:
                return
            await asyncio.sleep(SSE_POLL_SECONDS)

    return StreamingResponse(gen(), media_type="text/event-stream")


def _safe_run_dir(name: str) -> Path:
    """解析运行目录并防穿越（file_path 层校验在 read_artifact）。"""
    out = reg.get_output_dir().resolve()
    run_dir = (out / name).resolve()
    if not run_dir.is_relative_to(out) or not run_dir.is_dir():
        raise HTTPException(404, "run not found")
    return run_dir


@router.get("/runs/{name}/artifacts/{file_path:path}")
def read_artifact(name: str, file_path: str) -> FileResponse:
    run_dir = _safe_run_dir(name)
    target = (run_dir / file_path).resolve()
    if not target.is_relative_to(run_dir) or not target.is_file():
        raise HTTPException(404, "artifact not found")
    return FileResponse(target)


@router.get("/runs/{name}/logs", response_model=LogTail)
def read_logs(name: str, tail: int = 200) -> LogTail:
    """task log 尾部 N 行（前端实时日志面板；运行中轮询此端点追加渲染）。"""
    from collections import deque

    run_dir = _safe_run_dir(name)
    logs = sorted(run_dir.glob("task.*.log"))
    if not logs:
        raise HTTPException(404, "该运行无 task log")
    tail = max(1, min(tail, 1000))  # 上限防一次性拖全量日志
    with logs[-1].open(encoding="utf-8", errors="replace") as f:
        lines = list(deque(f, maxlen=tail))
    return LogTail(lines=[ln.rstrip("\n") for ln in lines])


@router.put("/runs/{name}/artifacts/{file_path:path}")
async def write_artifact(name: str, file_path: str, request: Request) -> dict:
    """可编辑保存（交付物编辑版）：仅限 run 目录内的既有文件，防穿越。"""
    run_dir = _safe_run_dir(name)
    target = (run_dir / file_path).resolve()
    if not target.is_relative_to(run_dir) or not target.is_file():
        raise HTTPException(404, "artifact not found")
    content = await request.body()
    if not content:
        raise HTTPException(422, "内容为空，拒绝覆盖")
    target.write_bytes(content)
    return {"saved": True, "bytes": len(content)}


@router.get("/runs/{name}/lineage", response_model=LineagePayload)
def lineage(name: str) -> LineagePayload:
    """重跑 LineageParser 提取结构化血缘（纯解析、确定性强，历史运行同样可用）。"""
    run_dir = _safe_run_dir(name)
    sqls = sorted(run_dir.glob("Phase4-*.sql"))
    if not sqls:
        raise HTTPException(404, "该运行无 ETL SQL 产物，无法生成血缘")
    from ..tools.lineage import LineageParser

    parser = LineageParser(str(sqls[0]))
    parser.load_sql()
    parser.parse_table_lineage()
    parser.parse_field_lineage()
    return LineagePayload(
        target_table=parser.target_table or "",
        source_tables=list(parser.source_tables or []),
        field_lineage=[LineageField(**f) for f in parser.field_lineage],
    )


# ---------------------------------------------------------------------------
# 知识库页 v1（只读浏览器）——2026-11-16 设计文档
# docs/superpowers/specs/2026-11-16-knowledge-page-design.md
# ---------------------------------------------------------------------------


@router.get("/knowledge")
def knowledge_list() -> list[dict]:
    """域清单：双知识目录合并派生（sample 优先 / mtime 降序 / 不可解析跳过）。"""
    return reg.scan_knowledge_domains()


@router.get("/knowledge/{domain_id}")
def knowledge_detail(domain_id: str) -> dict:
    body = reg.knowledge_domain_detail(domain_id)
    if body is None:
        raise HTTPException(404, "knowledge domain not found")
    return body


@router.get("/knowledge/{domain_id}/semantic-model.md")
def knowledge_semantic_md(domain_id: str) -> PlainTextResponse:
    """单域 semantic-model.md 全文（mermaid ER 图直接由前端 md 渲染）。"""
    text = reg.knowledge_semantic_md(domain_id)
    if text is None:
        raise HTTPException(404, "semantic-model.md not found")
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

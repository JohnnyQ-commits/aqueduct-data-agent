"""UI 会话状态与线程握手 — 纯标准库，不依赖 gradio。

线程模型（单会话演示，快照轮询）::

    UI 线程 (Gradio)                     worker 线程 (daemon)
    ────────────────                     ────────────────────
    生成器循环:                           Aqueduct().dev(...)  [interactive=True]
      每 0.5s 读 snapshot() 比对  <─────   on_progress → current_idx 推进
      有变化才 yield 组件更新              on_confirm → pending_confirm 挂起
                                           answers.get(timeout=…) ← 限时等作答，
                                                                     超时按未作答降级
    确认按钮 → submit(...) ──────────────→
                                           QA 落盘 + 更新 state
                                           dev 返回 → result 落 session

契约（2026-10-26 快照根治）：UI 渲染需要「当前状态」语义，旧 events 队列的
「事件一次性分发」语义在多标签页下互抢事件（QA 面板可能落在别的标签）、
新标签恢复需重放历史事件、SSE 流靠消费到 done 才能终止。根治 = session
持有全部状态（current_idx / pending_confirm / result），UI 侧快照轮询，
无队列消费。answers 队列保留（请求-响应本就是队列语义），submit 带陈旧
守卫：无待答请求时提交丢弃（超时降级/已结束后另一标签页迟到的回答）。
"""

from __future__ import annotations

import queue
import threading
from dataclasses import dataclass, field

from ..core import Aqueduct, AqueductResult
from ..engine.state import WorkflowState
from ..utils.qa import append_qa_to_file, format_qa_section, parse_questions

# dev 管道 7 阶段（与 core.py _DEV_PHASES 对应）及其中文显示名
DEV_PHASE_LABELS: list[tuple[str, str]] = [
    ("requirement", "需求理解"),
    ("design", "设计方案"),
    ("ddl", "DDL 生成"),
    ("sql", "SQL 开发"),
    ("review", "代码审查"),
    ("dqc", "DQC 质检"),
    ("report", "报告交付"),
]

# 等待 UI 作答的超时秒数——超时按「全部未作答继续」降级。
# run 10 实录（2026-10-22）：原 answers.get() 无超时，原标签页丢失后
# 管道线程静默冻结 47min（task log/产物三处静止）。
ANSWER_TIMEOUT_SECONDS = 600


@dataclass
class ConfirmRequest:
    """Phase 1 确认请求：需求摘要 + 待确认问题（供 UI 渲染问答面板）。"""

    summary: str
    questions: list[str] = field(default_factory=list)


def pair_answers(questions: list[str], answer_lines: list[str]) -> list[dict]:
    """按行对齐回答；缺行补「(未回答)」，多余行忽略。"""
    pairs = []
    for i, q in enumerate(questions):
        answer = answer_lines[i].strip() if i < len(answer_lines) else ""
        pairs.append({"question": q, "answer": answer or "(未回答)"})
    return pairs


class UiSession:
    """单次运行会话：持有全部可渲染状态，worker 与 UI 各持引用。

    状态字段（UI 快照轮询的唯一数据源）：
    - current_idx：进度游标（phase N+1 开始即视为 N 完成）
    - pending_confirm：非空 = worker 正等待作答，页面刷新据此重挂问答面板
    - result：dev() 终态（正常完成 / halt / 异常合成），None = 未结束
    """

    def __init__(self, answer_timeout: float = ANSWER_TIMEOUT_SECONDS) -> None:
        self.answers: queue.Queue = queue.Queue()
        self.answer_timeout = answer_timeout
        self.current_idx: int = 0
        # worker 线程引用（start_worker 创建）——is_alive 供 UI 防重复开始
        # 与刷新恢复判定（2026-10-16 实录：QA 等待中重复点开始 → 双 worker
        # 并发写同一输出目录 + 旧 worker 永久阻塞泄漏）
        self._worker: threading.Thread | None = None
        # 待作答的确认请求：非空 = worker 正阻塞等待 UI 作答
        self.pending_confirm: ConfirmRequest | None = None
        self.result: AqueductResult | None = None

    def snapshot(self) -> dict:
        """当前状态快照——UI 渲染的唯一数据源，任意标签页任意时刻可读。"""
        return {
            "idx": self.current_idx,
            "confirm": self.pending_confirm,
            "result": self.result,
        }

    def is_alive(self) -> bool:
        """worker 线程是否仍在运行（未收到 done / 未异常退出）。"""
        return self._worker is not None and self._worker.is_alive()

    def start_worker(
        self,
        requirement_text: str,
        output_dir: str | None = None,
        resume: bool = False,
        requirement_name: str | None = None,
    ) -> threading.Thread:
        """创建并启动 worker daemon 线程（run 的线程化入口）。"""
        self._worker = threading.Thread(
            target=self.run,
            args=(requirement_text, output_dir, resume, requirement_name),
            daemon=True,
        )
        self._worker.start()
        return self._worker

    # ---- worker 侧回调（传给 Aqueduct.dev）----

    def on_progress(self, phase_name: str, idx: int, total: int, state: WorkflowState) -> None:
        self.current_idx = idx

    def on_confirm(self, state: WorkflowState) -> bool:
        """Phase 1 交互确认：挂起确认请求后限时等待 UI 作答。

        等待超过 answer_timeout 秒按「全部未作答继续」降级（页面丢失/
        用户离开不再冻结管道，run 10 实录），errors 留痕。
        返回 True 续跑 / False 停止（halt）。
        """
        summary = state.get("requirement_summary", "")
        if not summary:
            return True

        questions = parse_questions(summary)
        request = ConfirmRequest(summary=summary, questions=questions)
        self.pending_confirm = request
        try:
            resp = self.answers.get(timeout=self.answer_timeout)
        except queue.Empty:
            state.setdefault("errors", []).append(
                f"Phase1 确认等待超时（{int(self.answer_timeout)}s），已按未作答继续"
            )
            resp = {"action": "continue", "answers": []}
        self.pending_confirm = None
        if resp.get("action") != "continue":
            return False

        qa_pairs = pair_answers(questions, resp.get("answers") or [])
        append_qa_to_file(state, qa_pairs)
        state["requirement_summary"] = summary.rstrip() + format_qa_section(qa_pairs)
        return True

    # ---- UI 侧调用 ----

    def submit(self, action: str, answers: list[str]) -> bool:
        """UI 作答入口：确认继续（带逐行回答）或停止。

        陈旧守卫：无待答请求时丢弃（返回 False）——超时已降级或管道已
        结束后，另一标签页迟到的提交不得送达。
        """
        if self.pending_confirm is None:
            return False
        self.answers.put({"action": action, "answers": answers})
        return True

    # ---- worker 线程入口 ----

    def run(
        self,
        requirement_text: str,
        output_dir: str | None = None,
        resume: bool = False,
        requirement_name: str | None = None,
    ) -> None:
        """daemon 线程入口：跑完整 dev 管道，终态（或异常合成结果）必落 result 快照。"""
        try:
            result = Aqueduct().dev(
                requirement_text,
                output_dir=output_dir,
                interactive=True,
                on_confirm=self.on_confirm,
                on_progress=self.on_progress,
                resume=resume,
                requirement_name=requirement_name,
            )
        except Exception as e:  # UI 必须能看到终态，任何异常都合成结果
            result = AqueductResult(
                {"errors": [f"dev() 异常: {e!s}"], "artifacts": []}, halted=True
            )
        self.result = result

    # ---- 进度渲染（纯函数，供 app.py 调用）----

    def render_progress(self) -> str:
        """渲染 7 阶段进度 Markdown：之前 ✅、当前 ▶️、之后 ⬜。"""
        lines = ["## 管道进度", ""]
        for i, (_name, label) in enumerate(DEV_PHASE_LABELS, 1):
            if i < self.current_idx:
                mark = "✅"
            elif i == self.current_idx:
                mark = "▶️"
            else:
                mark = "⬜"
            lines.append(f"- {mark} {i}/7 {label}")
        return "\n".join(lines)

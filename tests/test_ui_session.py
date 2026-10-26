"""ui/session.py — UiSession 快照模型与作答通道单元测试（无 gradio 依赖）。

契约（2026-10-26 快照根治）：UI 渲染需要「当前状态」语义，旧 events 队列的
「事件一次性分发」语义在多标签页下互抢事件（QA 面板可能落在别的标签）、
新标签恢复需重放历史事件——根治 = session 持有全部状态（current_idx/
pending_confirm/result），UI 侧快照轮询，无队列消费。answers 队列保留
（请求-响应本就是队列语义），加陈旧守卫：无待答请求时提交丢弃。
"""

import threading

import pytest

from src.aqueduct.ui.session import ANSWER_TIMEOUT_SECONDS, ConfirmRequest, UiSession, pair_answers


def _summary_with_questions(n: int = 2) -> str:
    questions = "\n".join(f"{i}. 问题{i}" for i in range(1, n + 1))
    return f"## 需求摘要\n\n### 待确认问题\n\n{questions}\n"


class TestSnapshot:
    """UI 渲染数据源 = snapshot()，任意时刻可完整重画（多标签同源）。"""

    def test_snapshot_reflects_state_fields(self):
        session = UiSession()
        snap = session.snapshot()
        assert snap["idx"] == 0
        assert snap["confirm"] is None
        assert snap["result"] is None

        session.on_progress("design", 2, 7, {})
        session.pending_confirm = ConfirmRequest(summary="摘要", questions=["问题1"])
        result = object()
        session.result = result

        snap = session.snapshot()
        assert snap["idx"] == 2
        assert snap["confirm"] is session.pending_confirm
        assert snap["result"] is result

    def test_two_readers_see_identical_snapshots(self):
        """根治验证：两个"标签页"同时读快照，看到完全一致的状态——
        旧队列模型下第二个读者会拿不到事件。"""
        session = UiSession()
        session.on_progress("sql", 4, 7, {})
        session.pending_confirm = ConfirmRequest(summary="摘要", questions=["问题1"])

        s1 = session.snapshot()
        s2 = session.snapshot()
        assert s1 == s2


class TestProgress:
    def test_progress_updates_idx(self):
        session = UiSession()
        session.on_progress("requirement", 1, 7, {})
        assert session.current_idx == 1
        session.on_progress("design", 2, 7, {})
        assert session.current_idx == 2


class TestConfirm:
    def test_confirm_with_answers_continues_and_updates_state(self, tmp_path):
        summary = _summary_with_questions(2)
        state = {
            "requirement_summary": summary,
            "metadata": {"output_dir": str(tmp_path)},
        }
        (tmp_path / "Phase1-需求理解摘要.md").write_text(summary, encoding="utf-8")

        session = UiSession()
        result_holder = {}

        def worker():
            result_holder["ret"] = session.on_confirm(state)

        t = threading.Thread(target=worker)
        t.start()

        # 轮询快照等待确认请求（UI 侧新契约，不再有 events 队列可阻塞等）
        for _ in range(100):
            if session.snapshot()["confirm"] is not None:
                break
        assert session.snapshot()["confirm"].questions == ["问题1", "问题2"]

        assert session.submit("continue", ["答案一", "答案二"]) is True
        t.join(timeout=5)
        assert result_holder["ret"] is True

        # 挂起确认已清空（刷新恢复依据：pending_confirm 非空 = 面板应重挂）
        assert session.pending_confirm is None

        # state 更新（后续 phase 读 requirement_summary）
        assert "### 用户澄清记录" in state["requirement_summary"]
        assert "**A1**: 答案一" in state["requirement_summary"]
        # 文件追加
        content = (tmp_path / "Phase1-需求理解摘要.md").read_text(encoding="utf-8")
        assert "### 用户澄清记录" in content

    def test_pending_confirm_visible_during_wait(self, tmp_path):
        """等待作答期间 pending_confirm 持有请求——刷新恢复面板的数据源。"""
        state = {
            "requirement_summary": _summary_with_questions(1),
            "metadata": {"output_dir": str(tmp_path)},
        }
        (tmp_path / "Phase1-需求理解摘要.md").write_text(
            state["requirement_summary"], encoding="utf-8"
        )
        session = UiSession()
        t = threading.Thread(target=lambda: session.on_confirm(state))
        t.start()
        for _ in range(100):
            if session.snapshot()["confirm"] is not None:
                break
        assert session.pending_confirm is not None
        assert session.pending_confirm.questions == ["问题1"]
        session.submit("continue", ["答案一"])
        t.join(timeout=5)
        assert session.pending_confirm is None

    def test_confirm_stop_returns_false(self, tmp_path):
        state = {
            "requirement_summary": _summary_with_questions(1),
            "metadata": {"output_dir": str(tmp_path)},
        }
        session = UiSession()
        ret = {}

        t = threading.Thread(target=lambda: ret.update(val=session.on_confirm(state)))
        t.start()
        for _ in range(100):
            if session.snapshot()["confirm"] is not None:
                break
        session.submit("stop", [])
        t.join(timeout=5)

        assert ret["val"] is False
        assert session.pending_confirm is None
        assert "### 用户澄清记录" not in state["requirement_summary"]

    def test_confirm_no_summary_short_circuits(self):
        session = UiSession()
        assert session.on_confirm({"requirement_summary": ""}) is True
        assert session.snapshot()["confirm"] is None


class TestSubmitGuard:
    """陈旧作答守卫：无待答请求时提交丢弃（超时降级/已结束后另一标签页
    迟到的回答不得污染——run 10 实录原标签页丢失后 47min 静默冻结）。"""

    def test_submit_without_pending_is_dropped(self):
        session = UiSession()
        assert session.submit("continue", ["答案"]) is False

    def test_submit_with_pending_is_delivered(self):
        session = UiSession()
        state = {"requirement_summary": _summary_with_questions(1)}
        t = threading.Thread(target=lambda: session.on_confirm(state))
        t.start()
        for _ in range(100):
            if session.snapshot()["confirm"] is not None:
                break
        assert session.submit("continue", ["答案一"]) is True
        t.join(timeout=5)


class TestConfirmTimeout:
    """answers.get 无超时 = 页面丢失后管道静默冻结（run 10 实录 47min）。

    修复契约：等待作答限时，超时按「全部未作答继续」降级——
    返回 True 续跑、QA 记录补 (未回答)、errors 留痕。
    """

    def test_timeout_degrades_to_continue_unanswered(self, tmp_path):
        assert ANSWER_TIMEOUT_SECONDS == 600
        assert UiSession().answer_timeout == 600

        summary = _summary_with_questions(2)
        state = {
            "requirement_summary": summary,
            "metadata": {"output_dir": str(tmp_path)},
        }
        (tmp_path / "Phase1-需求理解摘要.md").write_text(summary, encoding="utf-8")

        session = UiSession(answer_timeout=0.2)
        ret = {}
        t = threading.Thread(target=lambda: ret.update(val=session.on_confirm(state)))
        t.start()
        for _ in range(100):
            if session.snapshot()["confirm"] is not None:
                break
        t.join(timeout=5)  # 故意不作答，等超时

        assert ret["val"] is True  # 降级继续，不是 halt
        assert session.pending_confirm is None
        # QA 记录落盘为未回答（文件 + state 摘要都可追溯）
        assert "**A1**: (未回答)" in state["requirement_summary"]
        content = (tmp_path / "Phase1-需求理解摘要.md").read_text(encoding="utf-8")
        assert "### 用户澄清记录" in content
        # errors 留痕（终态报告可见）
        assert any("超时" in e for e in state.get("errors", []))


class TestPairAnswers:
    def test_pads_missing_answers(self):
        pairs = pair_answers(["问题1", "问题2"], ["答案一"])
        assert pairs == [
            {"question": "问题1", "answer": "答案一"},
            {"question": "问题2", "answer": "(未回答)"},
        ]

    def test_ignores_extra_lines(self):
        pairs = pair_answers(["问题1"], ["答案一", "多余行"])
        assert pairs == [{"question": "问题1", "answer": "答案一"}]


class TestRun:
    def test_run_synthesizes_error_result_on_exception(self):
        # dev() 抛异常（如 LLM 未配置）时 result 必须落 session 快照，UI 轮询可见
        from src.aqueduct.ui import session as session_mod

        session = UiSession()

        class _Boom:
            def dev(self, *args, **kwargs):
                raise RuntimeError("LLM 未配置")

        monkey = pytest.MonkeyPatch()
        monkey.setattr(session_mod, "Aqueduct", _Boom)
        try:
            session.run("需求文本")
        finally:
            monkey.undo()

        snap = session.snapshot()
        assert snap["result"] is not None
        assert snap["result"].halted is True
        assert any("LLM 未配置" in e for e in snap["result"].errors)

    def test_run_stores_normal_result(self):
        from src.aqueduct.ui import session as session_mod

        session = UiSession()
        sentinel = object()

        class _Ok:
            def dev(self, *args, **kwargs):
                return sentinel

        monkey = pytest.MonkeyPatch()
        monkey.setattr(session_mod, "Aqueduct", _Ok)
        try:
            session.run("需求文本")
        finally:
            monkey.undo()

        assert session.snapshot()["result"] is sentinel


class TestLifecycle:
    """worker 存活跟踪（2026-10-16 实录：QA 等待中重复点开始 → 双 worker
    并发写同一输出目录 + 旧 worker 永久阻塞泄漏）。is_alive 是防重复
    开始与刷新恢复的判定依据。"""

    def test_start_worker_tracks_thread_liveness(self):
        from src.aqueduct.ui import session as session_mod

        release = threading.Event()
        entered = threading.Event()

        class _Blocking:
            def dev(self, *args, **kwargs):
                entered.set()
                release.wait(timeout=5)

        session = UiSession()
        mp = pytest.MonkeyPatch()
        mp.setattr(session_mod, "Aqueduct", _Blocking)
        try:
            assert session.is_alive() is False
            session.start_worker("需求文本")
            assert entered.wait(timeout=5)
            assert session.is_alive() is True
        finally:
            release.set()
            session._worker.join(timeout=5)
            mp.undo()
        assert session.is_alive() is False


class TestRenderProgress:
    def test_render_progress_marks_phases(self):
        session = UiSession()
        session.on_progress("design", 2, 7, {})
        md = session.render_progress()
        # 之前 ✅、当前 ▶️、之后 ⬜
        assert "需求理解" in md and "✅" in md
        assert "设计方案" in md and "▶️" in md
        assert "报告交付" in md and "⬜" in md


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

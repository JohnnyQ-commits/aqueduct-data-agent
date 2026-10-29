"""ui/app.py — 快照轮询驱动单元测试（需要 gradio，CI 无 gradio 时干净跳过）。

契约（2026-10-26 快照根治）：UI 生成器读 session.snapshot() 轮询比对，
不再消费 events 队列——多标签页各自读同一份状态互不干扰，worker 结束
以 result 字段为准（不是靠消费到 done 事件才能终止）。
"""

import threading
from types import SimpleNamespace

import pytest

gradio = pytest.importorskip("gradio")

POLL = 0.01  # 测试用轮询间隔（monkeypatch ui_app.POLL_SECONDS）


def _final_result(**overrides):
    base = {"success": True, "halted": False, "errors": [], "artifacts": [], "degradations": []}
    base.update(overrides)
    return SimpleNamespace(**base)


def _extract_start_fn(demo):
    fns = demo.fns.values() if hasattr(demo.fns, "values") else demo.fns
    fn = next(f for f in fns if getattr(f.fn, "__name__", "") == "_start")
    return fn.fn


def _extract_fn(demo, name: str):
    fns = demo.fns.values() if hasattr(demo.fns, "values") else demo.fns
    return next(f for f in fns if getattr(f.fn, "__name__", "") == name).fn


def _locate_components(demo):
    """按类型+定义顺序定位 create_app 内的组件（定义顺序即布局顺序）。

    Markdown: [标题, 进度, 状态, 问答信息]；Button: [开始, 确认, 停止]。
    """
    blocks = list(demo.blocks.values())
    mds = [b for b in blocks if type(b).__name__ == "Markdown"]
    btns = [b for b in blocks if type(b).__name__ == "Button"]
    group = next(b for b in blocks if type(b).__name__ == "Group")
    state = next(b for b in blocks if type(b).__name__ == "State")
    return {
        "progress": mds[1],
        "status": mds[2],
        "qa_md": mds[3],
        "btn_start": btns[0],
        "group": group,
        "state": state,
    }


def _get(update, key):
    """gradio 6 的 gr.update() 返回 dict；兼容对象属性与裸值（State 可直接
    yield session 本体）两种形态。"""
    if isinstance(update, dict):
        return update.get(key)
    value = getattr(update, key, None)
    return value if value is not None else update


class FakeSession:
    """预演真实时序的假 session：开始后先挂起确认，随后落终态。

    run()/start_worker() 不真跑管道；is_alive 恒 True（防重复开始与
    恢复分支按存活处理）。
    """

    def __init__(self):
        self.current_idx = 0
        self.pending_confirm = None
        self.result = None
        self.started = False

    def is_alive(self):
        return True

    def start_worker(self, *args, **kwargs):
        self.started = True
        threading.Timer(0.02, self._raise_confirm).start()

    def _raise_confirm(self):
        self.current_idx = 1
        self.pending_confirm = ConfirmRequestStub(summary="摘要", questions=["问题1"])
        threading.Timer(0.05, self._finish).start()

    def _finish(self):
        self.current_idx = 7
        self.pending_confirm = None
        self.result = _final_result()

    def render_progress(self):
        from src.aqueduct.ui.session import DEV_PHASE_LABELS

        lines = ["## 管道进度", ""]
        for i, (_name, label) in enumerate(DEV_PHASE_LABELS, 1):
            mark = "▶️" if i == self.current_idx else "✅" if i < self.current_idx else "⬜"
            lines.append(f"- {mark} {i}/7 {label}")
        return "\n".join(lines)


class ConfirmRequestStub:
    def __init__(self, summary, questions):
        self.summary = summary
        self.questions = questions


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    from src.aqueduct.ui import app as ui_app

    monkeypatch.setattr(ui_app, "POLL_SECONDS", POLL)


class TestStartDrivesSnapshot:
    def test_start_renders_confirm_then_final(self, monkeypatch):
        """_start 快照轮询全链路：确认面板出现 → 终态渲染 → 生成器终止。"""
        from src.aqueduct.ui import app as ui_app

        # 必须替换 ui_app 命名空间的 UiSession——否则 _start 会起真管道打 LLM
        monkeypatch.setattr(ui_app, "UiSession", FakeSession)
        demo = ui_app.create_app()
        start = _extract_start_fn(demo)
        comp = _locate_components(demo)

        updates = list(start("需求文本", None))
        assert demo._aq_session_holder["session"].started

        # 确认面板出现（快照 pending_confirm 非 None）
        confirm_yield = next(
            u
            for u in updates[1:]
            if comp["group"] in u and _get(u[comp["group"]], "visible") is True
        )
        assert "问题1" in _get(confirm_yield[comp["qa_md"]], "value")

        # 终态：横幅 + 按钮恢复，生成器正常终止（result 字段落定即退出）
        final = updates[-1]
        assert "✅" in _get(final[comp["status"]], "value")
        assert _get(final[comp["btn_start"]], "interactive") is True

    def test_two_drivers_both_reach_final(self, monkeypatch):
        """根治验证：两个驱动循环（开始 + 新标签恢复）同读快照都到终态。

        旧 events 队列模型下 restore 会因事件被 start 消费完而永远等不到
        done（挂死）；快照模型下各读各的，互不干扰。
        """
        from src.aqueduct.ui import app as ui_app

        # 必须替换 ui_app 命名空间的 UiSession——否则 _start 会起真管道打 LLM
        monkeypatch.setattr(ui_app, "UiSession", FakeSession)
        demo = ui_app.create_app()
        start = _extract_start_fn(demo)
        restore = _extract_fn(demo, "_restore")
        comp = _locate_components(demo)

        updates_a = list(start("需求文本", None))
        updates_b = list(restore())  # worker 存活（FakeSession.is_alive 恒 True）

        assert "✅" in _get(updates_a[-1][comp["status"]], "value")
        assert "✅" in _get(updates_b[-1][comp["status"]], "value")


class TestDuplicateStartGuard:
    """防重复开始（2026-10-16 实录：QA 等待中再次点开始 → 双 worker 并发
    写同一输出目录 + 旧 worker 永久阻塞泄漏 + 任务日志双写）。"""

    def test_start_rejects_when_session_alive(self):
        from src.aqueduct.ui import app as ui_app

        started = []

        class AliveSession(FakeSession):
            def start_worker(self, *args, **kwargs):
                started.append(1)

        demo = ui_app.create_app()
        demo._aq_session_holder["session"] = AliveSession()
        start = _extract_start_fn(demo)
        comp = _locate_components(demo)

        updates = list(start("需求文本", None))
        assert started == []  # 未起新 worker
        # 状态块提示运行中 + 按钮保持禁用 + 重新挂 session（恢复作答通道）
        assert "运行中" in _get(updates[-1][comp["status"]], "value")
        assert _get(updates[-1][comp["btn_start"]], "interactive") is False
        assert _get(updates[-1][comp["state"]], "value") is not None

    def test_start_allowed_after_session_finished(self, monkeypatch):
        from src.aqueduct.ui import app as ui_app
        from src.aqueduct.ui.session import UiSession

        started = []

        class DeadSession(UiSession):
            def is_alive(self):
                return False

            def start_worker(self, *args, **kwargs):
                started.append(1)

            def run(self, *args, **kwargs):
                pass

        # 必须替换 ui_app 命名空间的 UiSession——否则 _start 会起真管道打 LLM
        monkeypatch.setattr(ui_app, "UiSession", DeadSession)
        demo = ui_app.create_app()
        demo._aq_session_holder["session"] = DeadSession()
        start = _extract_start_fn(demo)

        gen = start("需求文本", None)
        next(gen)  # 第一次 yield 即已起新 worker
        assert started == [1]


class TestRestoreOnLoad:
    """页面加载恢复：读快照重画（进度 + QA 面板），不依赖事件重放。"""

    def test_restore_reattaches_live_session_with_pending_confirm(self):
        from src.aqueduct.ui import app as ui_app

        session = FakeSession()
        session.current_idx = 3
        session.pending_confirm = ConfirmRequestStub(summary="摘要内容待恢复", questions=["问题1"])

        demo = ui_app.create_app()
        demo._aq_session_holder["session"] = session
        restore = _extract_fn(demo, "_restore")
        comp = _locate_components(demo)
        # 恢复后管道继续推进到终态（否则 _drive 轮询无退出条件）；
        # 必须在 create_app 之后启动——建 Blocks 需数秒，提前启动会把
        # pending_confirm 提前清掉，恢复面板断言就永远等不到了
        threading.Timer(0.1, session._finish).start()

        updates = list(restore())
        # 首个 yield：进度快照 + QA 面板重挂 + session 重新挂载（作答通道接回）
        first = updates[0]
        assert "▶️" in _get(first[comp["progress"]], "value")
        assert _get(first[comp["group"]], "visible") is True
        assert "摘要内容待恢复" in _get(first[comp["qa_md"]], "value")
        assert _get(first[comp["btn_start"]], "interactive") is False
        assert _get(first[comp["state"]], "value") is session

    def test_restore_empty_when_no_session(self):
        from src.aqueduct.ui import app as ui_app

        demo = ui_app.create_app()
        restore = _extract_fn(demo, "_restore")
        assert list(restore()) == []

    def test_restore_renders_last_result_after_finish(self):
        from src.aqueduct.ui import app as ui_app
        from src.aqueduct.ui.session import UiSession

        class DeadSession(UiSession):
            def is_alive(self):
                return False

        session = DeadSession()
        demo = ui_app.create_app()
        demo._aq_session_holder["session"] = session
        demo._aq_session_holder["last_result"] = (session, _final_result(artifacts=["a.sql"]))
        restore = _extract_fn(demo, "_restore")
        comp = _locate_components(demo)

        updates = list(restore())
        final = updates[-1]
        assert "✅" in _get(final[comp["status"]], "value")
        assert _get(final[comp["btn_start"]], "interactive") is True

    def test_restore_declared_outputs_cover_yield_keys(self):
        """回归实录（2026-10-29 UI 首次实跑）：跑完后刷新页面 toast 报错
        「Returned component not specified as output of function」——
        _restore 的 demo.load 输出声明漏了 deliverables（File），而
        last_result 分支 yield _final_update 含该组件，Gradio 6 校验拒绝。

        契约：事件生成器 yield 的 dict 键必须 ⊆ 声明的 outputs 组件集。"""
        from src.aqueduct.ui import app as ui_app
        from src.aqueduct.ui.session import UiSession

        class DeadSession(UiSession):
            def is_alive(self):
                return False

        session = DeadSession()
        demo = ui_app.create_app()
        demo._aq_session_holder["session"] = session
        demo._aq_session_holder["last_result"] = (session, _final_result(artifacts=["a.sql"]))
        fns = demo.fns.values() if hasattr(demo.fns, "values") else demo.fns
        listener = next(f for f in fns if getattr(f.fn, "__name__", "") == "_restore")
        declared = set(listener.outputs)
        # 页面有两个 File（上传 req_file 在前、交付物 deliverables 在后），取后者
        file_comp = [b for b in demo.blocks.values() if type(b).__name__ == "File"][-1]

        # 交付物 File 必须在 _restore 声明输出里（跑完刷新要能渲染下载清单）
        assert file_comp in declared
        # 且生成器 yield 的每个 dict 键都不越界
        for upd in listener.fn():
            assert set(upd.keys()) <= declared
        # 终态 yield 确实把交付物清单填进 File
        final = listener.fn()
        last = None
        for last in final:
            if file_comp in last:
                assert _get(last[file_comp], "value") == ["a.sql"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

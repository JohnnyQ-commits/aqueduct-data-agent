"""DQC 批量执行平台限流治理测试（run10b 实录：20 用例 18 死「调用过于频繁」）。

限流是提交级拒绝（~600ms 失败）而非 SQL 缺陷，且引擎链 presto→spark→hive
每次降引擎都再烧一次提交配额——18 连死全是无信息量噪音。治理：同引擎
指数退避重试 + 用例间固定间隔主动降速。
"""

from __future__ import annotations

import pytest

from src.aqueduct.tools.executor import (
    BATCH_CASE_INTERVAL,
    RATE_LIMIT_RETRY_DELAYS,
    SQLExecutorTool,
)

RATE_LIMIT_MSG = "提交失败: {'ok': False, 'message': '调用过于频繁，存在安全风险，请稍后再试'}"


class _QR:
    def __init__(self, success: bool, error: str = "", rows=None):
        self.success = success
        self.error = error
        self.rows = rows or []
        self.row_count = len(rows or [])


class _FakeTool:
    """按脚本顺序返回结果的假 HiveExecuteTool。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []

    def execute(self, sql, engine="hive", **_kw):
        self.calls.append((engine, sql))
        return self.script.pop(0) if self.script else _QR(False, RATE_LIMIT_MSG)


@pytest.fixture()
def fast_sleep(monkeypatch):
    calls: list[float] = []
    monkeypatch.setattr("src.aqueduct.tools.executor.time.sleep", calls.append)
    return calls


def _tool_with(script) -> tuple[SQLExecutorTool, _FakeTool]:
    tool = SQLExecutorTool()
    fake = _FakeTool(script)
    tool._hive_tool = fake
    return tool, fake


class TestRateLimitRetry:
    def test_retry_same_engine_until_success(self, fast_sleep):
        """限流后同引擎退避重试——不烧引擎链配额。"""
        ok = _QR(True, rows=[(0,)])
        tool, fake = _tool_with([_QR(False, RATE_LIMIT_MSG), _QR(False, RATE_LIMIT_MSG), ok])
        qr = tool._execute_with_engine_chain("select 1")
        assert qr.success
        assert all(engine == "presto" for engine, _ in fake.calls), "重试留在同引擎"
        assert len(fast_sleep) == 2

    def test_persistent_limit_exhausts_then_next_engine(self, fast_sleep):
        n_per_engine = len(RATE_LIMIT_RETRY_DELAYS) + 1
        tool, fake = _tool_with([_QR(False, RATE_LIMIT_MSG)] * (3 * n_per_engine))
        qr = tool._execute_with_engine_chain("select 1")
        assert not qr.success
        engines = [e for e, _ in fake.calls]
        assert set(engines) == {"presto", "spark", "hive"}
        assert engines.count("presto") == n_per_engine, "每引擎烧满重试次数才降级"

    def test_non_rate_limit_error_not_retried(self, fast_sleep):
        """普通编译错误直接降引擎，不吃限流退避。"""
        tool, fake = _tool_with([_QR(False, "ParseException: ..."), _QR(True, rows=[(1,)])])
        qr = tool._execute_with_engine_chain("select 1")
        assert qr.success
        assert len(fake.calls) == 2
        assert fast_sleep == [], "非限流错误不 sleep"


class TestBatchPacing:
    def test_interval_between_cases_not_before_first(self, monkeypatch):
        intervals: list[float] = []
        monkeypatch.setattr(
            "src.aqueduct.tools.executor.time.sleep",
            lambda s: intervals.append(s),
        )
        monkeypatch.setattr("src.aqueduct.tools.executor.BATCH_CASE_INTERVAL", 2.0)
        ok = _QR(True, rows=[(1,)])
        tool, _fake = _tool_with([ok, ok, ok])
        batch = tool.execute_batch(sqls=["select 1", "select 2", "select 3"])
        assert batch.data["passed"] == 3
        assert intervals == [2.0, 2.0], "n 条用例 n-1 次间隔，首条不 sleep"

    def test_default_interval_positive(self):
        assert BATCH_CASE_INTERVAL > 0
        assert len(RATE_LIMIT_RETRY_DELAYS) >= 2

"""SQLExecutorTool 单元测试。

覆盖工具注册、配置检测、健康检查、批量执行。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.aqueduct.config.settings import get_settings
from src.aqueduct.tools.registry import get_tool, is_tool_registered


@pytest.fixture(autouse=True)
def _isolate_dp_credentials(tmp_path, monkeypatch):
    """钉死「无凭证」前提：os.environ 无 DP_*，project_root 指向无 .env 的 tmp，
    HOME 指向无 session.json 的 tmp。

    load_dp_env() 会回退项目 .env（2026-09-15 bdp 批）——不隔离的话
    本机真实 .env（含过期 cookie）会让 without_config 系列发起真实 HTTP；
    2026-09-18 又加第三层 ~/.bdp/session.json——本机有真实登录态时同样
    击穿「无凭证」前提（三层都得钉死）。
    """
    for key in ("DP_BASE_URL", "DP_COOKIE", "DP_USER_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(get_settings(), "project_root", tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))


class TestExecutorRegistration:
    """工具注册测试。"""

    def test_executor_registered(self):
        """executor 工具注册成功。"""
        assert is_tool_registered("executor")

    def test_get_tool_returns_instance(self):
        """get_tool('executor') 返回有效实例。"""
        tool = get_tool("executor")
        assert tool.name == "executor"
        assert tool.description != ""


class TestExecutorHealthCheck:
    """健康检查测试。"""

    def test_health_check_without_config(self):
        """未配置 DP_* 环境变量时 health_check 返回 unavailable。"""
        tool = get_tool("executor")
        result = tool.health_check()
        assert result.success is False
        assert result.data["status"] == "unavailable"
        assert "数据平台" in result.data["message"]

    def test_health_check_with_mock_config(self):
        """Mock adapter 存在时 health_check 返回 ok。"""
        tool = get_tool("executor")
        _ = tool._tool  # 触发延迟初始化
        mock_adapter = MagicMock()
        mock_adapter.execute_hive_query.return_value = {
            "status": "success",
            "data": [],
            "row_count": 0,
        }
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None

        result = tool.health_check()
        assert result.success is True
        assert result.data["status"] == "ok"

        # 清理
        tool._hive_tool.adapter = None


class TestExecutorExecute:
    """单条执行测试。"""

    def test_execute_without_config(self):
        """未配置时 execute 返回 success=False + 明确错误。"""
        tool = get_tool("executor")
        result = tool.execute(sql="SELECT 1")
        assert result.success is False
        assert "数据平台" in result.error or "未配置" in result.error

    def test_execute_with_mock(self):
        """Mock adapter 时 execute 返回成功结果。"""
        tool = get_tool("executor")
        _ = tool._tool  # 触发延迟初始化
        mock_adapter = MagicMock()
        mock_adapter.execute_hive_query.return_value = {
            "status": "success",
            "data": [{"cnt": 42}],
            "row_count": 1,
        }
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None

        result = tool.execute(sql="SELECT COUNT(*) as cnt FROM test_table")
        assert result.success is True
        assert result.data["row_count"] == 1
        assert result.data["rows"] == [[42]]
        assert result.data["sql_preview"] != ""

        # 清理
        tool._hive_tool.adapter = None


class TestExecutorBatch:
    """批量执行测试。"""

    def test_execute_batch_empty(self):
        """空 SQL 列表返回空结果。"""
        tool = get_tool("executor")
        result = tool.execute_batch(sqls=[])
        assert result.success is True
        assert result.data["total"] == 0
        assert result.data["results"] == []

    def test_execute_batch_partial_fail(self, monkeypatch):
        """部分失败不中断，结果包含每条状态。"""
        # 限流治理的用例间间隔在单测里归零（生产 2s 防连发限流）
        monkeypatch.setattr("src.aqueduct.tools.executor.BATCH_CASE_INTERVAL", 0.0)
        tool = get_tool("executor")
        _ = tool._tool  # 触发延迟初始化
        mock_adapter = MagicMock()

        def side_effect(sql, wait_attempts=60, engine="hive"):
            if "nonexistent" in sql.lower():
                # 引擎链下三引擎全拒，最终以 hive 错误为准记录失败
                raise RuntimeError("Table not found")
            return {"status": "success", "data": [{"cnt": 100}], "row_count": 1}

        mock_adapter.execute_hive_query.side_effect = side_effect
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None

        result = tool.execute_batch(
            sqls=[
                "SELECT COUNT(*) as dup FROM t HAVING cnt > 1",
                "SELECT * FROM nonexistent_table",
                "SELECT COUNT(*) as cnt FROM good_table",
            ]
        )

        assert result.success is True  # batch 本身成功
        assert result.data["total"] == 3
        assert result.data["passed"] == 2
        assert result.data["failed"] == 1
        assert result.data["results"][0]["success"] is True
        assert result.data["results"][1]["success"] is False
        assert "Table not found" in result.data["results"][1]["error"]
        assert result.data["results"][2]["success"] is True

        # 清理
        tool._hive_tool.adapter = None


class TestDQCNodeIntegration:
    """DQC 节点集成测试。"""

    def test_dqc_node_skip_when_no_exec(self):
        """DQC 节点在无执行能力时正常跳过，不抛异常。"""
        from src.aqueduct.engine.nodes.dqc import _auto_execute_dqc

        state: dict = {}
        # 不应抛出异常
        _auto_execute_dqc(state, "SELECT 'DQC-001' AS rule_name, 0 AS cnt;")
        assert state.get("dqc_execution_skipped") is True


class TestWaitAttemptsPassthrough:
    """探查超时适配（run 3 实录）：wait_attempts 从 executor 工具一路透传到
    dp_client.execute_hive_query——探查通道用 120 次（10 分钟）避开 MR 慢队列。"""

    def test_execute_forwards_wait_attempts(self):
        from unittest.mock import MagicMock

        tool = get_tool("executor")
        _ = tool._tool  # 触发延迟初始化
        mock_adapter = MagicMock()
        mock_adapter.execute_hive_query.return_value = {
            "status": "success",
            "data": [{"cnt": 1}],
            "row_count": 1,
        }
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None
        try:
            result = tool.execute(sql="select 1", wait_attempts=120)
        finally:
            tool._hive_tool.adapter = None

        assert result.success is True
        _, kwargs = mock_adapter.execute_hive_query.call_args
        assert kwargs.get("wait_attempts") == 120

    def test_execute_forwards_engine(self):
        from unittest.mock import MagicMock

        tool = get_tool("executor")
        _ = tool._tool
        mock_adapter = MagicMock()
        mock_adapter.execute_hive_query.return_value = {
            "status": "success",
            "data": [{"cnt": 1}],
            "row_count": 1,
        }
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None
        try:
            result = tool.execute(sql="select 1", engine="presto")
        finally:
            tool._hive_tool.adapter = None

        assert result.success is True
        _, kwargs = mock_adapter.execute_hive_query.call_args
        assert kwargs.get("engine") == "presto"


class TestBatchEngineChain:
    """DQC 批量执行快车道（2026-10-20 用户拍板）：批量通道与探查同引擎链
    presto→spark→hive，不兼容先转换后降级；超时立即中止整条链。"""

    def _install_adapter(self, tool, side_effect):
        from unittest.mock import MagicMock

        mock_adapter = MagicMock()
        mock_adapter.execute_hive_query.side_effect = side_effect
        tool._hive_tool.adapter = mock_adapter
        tool._hive_tool._init_error = None
        return mock_adapter

    def test_rejection_falls_through_engine_chain(self):
        """presto/spark 拒绝 → 链式降级，hive 收尾成功；引擎块序 presto→spark→hive。"""
        from itertools import groupby

        tool = get_tool("executor")
        _ = tool._tool
        engines: list[str] = []

        def side_effect(sql, wait_attempts=60, engine="hive"):
            engines.append(engine)
            if engine != "hive":
                raise RuntimeError("Invalid function: X")
            return {"status": "success", "data": [{"cnt": 1}], "row_count": 1}

        self._install_adapter(tool, side_effect)
        try:
            result = tool.execute_batch(sqls=["select count(distinct a) from t"])
        finally:
            tool._hive_tool.adapter = None

        assert result.data["passed"] == 1 and result.data["failed"] == 0
        blocks = [k for k, _ in groupby(engines)]
        assert blocks == ["presto", "spark", "hive"]

    def test_timeout_aborts_chain(self):
        """首引擎超时立即中止，不再白等后续引擎。"""
        tool = get_tool("executor")
        _ = tool._tool
        engines: list[str] = []

        def side_effect(sql, wait_attempts=60, engine="hive"):
            engines.append(engine)
            raise RuntimeError("任务超时 (5 min)")

        self._install_adapter(tool, side_effect)
        try:
            result = tool.execute_batch(sqls=["select 1"])
        finally:
            tool._hive_tool.adapter = None

        assert result.data["failed"] == 1
        assert len(engines) == 1

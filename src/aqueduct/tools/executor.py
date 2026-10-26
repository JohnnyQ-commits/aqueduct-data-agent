"""SQL 执行工具 — SQLExecutorTool。

统一 SQL 执行入口，封装 HiveExecuteTool，提供 execute/health_check/execute_batch。
通过 @register_tool 注册到全局工具注册中心。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from ..config.settings import get_settings
from ..mcp.tools.execute_sql import HiveExecuteTool
from .base import BaseTool, ToolResult
from .registry import register_tool

logger = logging.getLogger(__name__)

# 平台提交级限流（run10b 实录：20 用例 18 死「调用过于频繁」——~600ms
# 拒绝非 SQL 缺陷，且引擎链每次降引擎都再烧一次提交配额，18 连死全是
# 无信息量噪音）。同引擎指数退避重试 + 用例间固定间隔主动降速。
_RE_RATE_LIMIT = re.compile(r"调用过于频繁|过于频繁|安全风险")

RATE_LIMIT_RETRY_DELAYS: tuple[float, ...] = (5.0, 10.0, 20.0)  # 退避覆盖 35s 窗口
BATCH_CASE_INTERVAL: float = 2.0  # 用例间间隔，防连发触发限流


@register_tool
class SQLExecutorTool(BaseTool):
    """统一 SQL 执行入口 — 注册到全局工具注册中心。

    封装 HiveExecuteTool，提供：
    - execute(sql): 执行单条 SQL
    - health_check(): 检查数据平台连接
    - execute_batch(sqls): 批量执行，单条失败不中断

    支持参数:
        sql: SQL 语句（execute 必填）
        sqls: SQL 语句列表（execute_batch 必填）
        action: 操作类型 — "execute" / "health_check" / "execute_batch"
    """

    name = "executor"
    description = (
        "SQL 执行工具 — 执行单条 SQL、健康检查、批量执行。用于 DQC 验证和未来的 ETL 执行。"
    )

    def __init__(self) -> None:
        self._hive_tool: HiveExecuteTool | None = None

    @property
    def _tool(self) -> HiveExecuteTool:
        """延迟初始化 HiveExecuteTool，避免导入时失败影响全层。"""
        if self._hive_tool is None:
            self._hive_tool = HiveExecuteTool()
        return self._hive_tool

    def execute(self, **kwargs: Any) -> ToolResult:
        """根据 action 参数分发到具体方法。"""
        action = kwargs.get("action", "execute")

        if action == "health_check":
            return self.health_check()
        elif action == "execute_batch":
            sqls = kwargs.get("sqls", [])
            return self.execute_batch(sqls=sqls)
        else:
            sql = kwargs.get("sql", "")
            if not sql:
                return ToolResult(success=False, error="缺少必填参数 sql")
            return self._execute_sql(
                sql,
                wait_attempts=kwargs.get("wait_attempts", 60),
                engine=kwargs.get("engine", "hive"),
            )

    def health_check(self) -> ToolResult:
        """检查数据平台连接是否可用。"""
        settings = get_settings()
        if not settings.execution_enabled:
            return ToolResult(
                success=False,
                data={
                    "status": "unavailable",
                    "message": "执行能力已禁用 (execution_enabled=false)",
                },
            )

        result = self._tool.health_check()
        is_ok = result["status"] == "ok"
        return ToolResult(
            success=is_ok,
            data=result,
        )

    def execute_batch(self, *, sqls: list[str]) -> ToolResult:
        """批量执行多条 SQL，单条失败不中断。"""
        if not sqls:
            return ToolResult(
                success=True,
                data={
                    "results": [],
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "total_time_ms": 0,
                },
            )

        results: list[dict[str, Any]] = []
        passed = 0
        failed = 0
        batch_start = time.time()

        for idx, sql in enumerate(sqls):
            if idx > 0:
                # 用例间主动降速（run10b 实录：连发提交撞平台限流）
                time.sleep(BATCH_CASE_INTERVAL)
            start = time.time()
            qr = self._execute_with_engine_chain(sql)
            elapsed_ms = int((time.time() - start) * 1000)

            if qr.success:
                passed += 1
                results.append(
                    {
                        "index": idx,
                        "success": True,
                        "rows": qr.rows,
                        "row_count": qr.row_count,
                        "time_ms": elapsed_ms,
                    }
                )
            else:
                failed += 1
                results.append(
                    {
                        "index": idx,
                        "success": False,
                        "error": qr.error,
                        "time_ms": elapsed_ms,
                    }
                )

        total_time_ms = int((time.time() - batch_start) * 1000)

        return ToolResult(
            success=True,
            data={
                "results": results,
                "total": len(sqls),
                "passed": passed,
                "failed": failed,
                "total_time_ms": total_time_ms,
            },
        )

    def _execute_with_engine_chain(self, sql: str) -> Any:
        """快车道执行单条 SQL（DQC 批量通道，2026-10-20 用户拍板）：引擎链
        presto→spark→hive，不兼容先转换语法同引擎重试再降级；超时立即中止
        整条链——后续引擎只会更慢。链序/转换见 utils/sql_engine。"""
        from ..utils.sql_engine import is_timeout_error, iter_engine_attempts

        last_qr = None
        for engine, attempt_sql in iter_engine_attempts(sql):
            last_qr = self._tool.execute(attempt_sql, engine=engine)
            # 限流退避：同引擎重试，不烧引擎链配额；普通错误不 sleep
            for delay in RATE_LIMIT_RETRY_DELAYS:
                if last_qr.success or not _RE_RATE_LIMIT.search(last_qr.error or ""):
                    break
                logger.warning(
                    "平台限流（调用过于频繁），%.0fs 后同引擎重试: engine=%s", delay, engine
                )
                time.sleep(delay)
                last_qr = self._tool.execute(attempt_sql, engine=engine)
            if last_qr.success or is_timeout_error(last_qr.error):
                return last_qr
        return last_qr

    def _execute_sql(self, sql: str, wait_attempts: int = 60, engine: str = "hive") -> ToolResult:
        """执行单条 SQL。wait_attempts 透传 dp_client（探查通道 120 = 10 分钟）；
        engine 透传换控制器路径（探查快车道 presto，run 4 实录）。"""
        settings = get_settings()
        if not settings.execution_enabled:
            return ToolResult(
                success=False,
                error="执行能力已禁用 (execution_enabled=false)",
            )

        start = time.time()
        qr = self._tool.execute(
            sql, limit=settings.execution_max_rows, wait_attempts=wait_attempts, engine=engine
        )
        elapsed_ms = int((time.time() - start) * 1000)

        if not qr.success:
            return ToolResult(success=False, error=qr.error)

        return ToolResult(
            success=True,
            data={
                "rows": qr.rows,
                "row_count": qr.row_count,
                "execution_time_ms": elapsed_ms,
                "sql_preview": sql[:200],
            },
        )

    def validate(self, **kwargs: Any) -> list[str]:
        """校验输入参数。"""
        errors: list[str] = []
        action = kwargs.get("action", "execute")
        if action == "execute" and not kwargs.get("sql"):
            errors.append("action=execute 时缺少必填参数: sql")
        if action == "execute_batch" and not kwargs.get("sqls"):
            errors.append("action=execute_batch 时缺少必填参数: sqls")
        return errors

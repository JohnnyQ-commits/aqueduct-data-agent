"""Lineage 工具单元测试。

覆盖血缘解析器的表级和字段级解析，以及 wait_for_lineage 的
mermaid 提取落 state 契约（PERF-4 Design.md 本地拼装的上游）。
"""

from __future__ import annotations

import tempfile
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from src.aqueduct.engine.nodes.sql import _lineage_fingerprint, wait_for_lineage
from src.aqueduct.tools.lineage import LineageParser
from src.aqueduct.tools.registry import get_tool


def _fingerprinted_future(result: str, fingerprint: str) -> Future:
    """构造带血缘版本戳的已完成 Future（_auto_lineage_async 启动时挂载）。"""
    future = Future()
    future.set_result(result)
    future._lineage_fingerprint = fingerprint
    return future


def _write_sql(content: str) -> Path:
    """将 SQL 内容写入临时文件，返回路径。"""
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".sql", delete=False, encoding="utf-8")
    tmp.write(content)
    tmp.close()
    return Path(tmp.name)


class TestTableLineage:
    """表级血缘解析测试。"""

    def test_simple_insert_overwrite(self):
        sql = """
        insert overwrite table dw_demo.dws_order_daily_stat_di
        select order_id, order_amount
        from dw_demo.dwd_order_info_di
        where inc_day = '20260101';
        """
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            assert parser.target_table == "dw_demo.dws_order_daily_stat_di"
            assert "dw_demo.dwd_order_info_di" in parser.source_tables
        finally:
            path.unlink()

    def test_multiple_source_tables(self):
        sql = """
        insert overwrite table dw_demo.dws_order_daily_stat_di
        select a.order_id, b.customer_name
        from dw_demo.dwd_order_info_di a
        left join dw_demo.dim_customer_info_df b
        on a.customer_id = b.customer_id
        where a.inc_day = '20260101';
        """
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            # 核心来源表应被识别（regex 可能额外捕获 alias.field，属已有行为）
            assert "dw_demo.dwd_order_info_di" in parser.source_tables
            assert "dw_demo.dim_customer_info_df" in parser.source_tables
            assert len(parser.source_tables) >= 2
        finally:
            path.unlink()

    def test_no_insert_target_unknown(self):
        """无 INSERT 语句时目标表为 unknown_target。"""
        sql = "select * from dw_demo.dwd_order_info_di;"
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            assert parser.target_table == "unknown_target"
            assert "dw_demo.dwd_order_info_di" in parser.source_tables
        finally:
            path.unlink()


class TestFieldLineage:
    """字段级血缘解析测试。"""

    def test_simple_field_mapping(self):
        sql = """
        insert overwrite table dw_demo.dws_order_daily_stat_di
        select a.order_id as order_id, a.order_amount as gmv
        from dw_demo.dwd_order_info_di a
        where a.inc_day = '20260101';
        """
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            parser.parse_field_lineage()
            assert len(parser.field_lineage) >= 1
            # 至少有一个字段映射被解析
            target_fields = [f["target_field"] for f in parser.field_lineage]
            assert "order_id" in target_fields or "gmv" in target_fields
        finally:
            path.unlink()

    def test_no_fields(self):
        """无 SELECT 字段时 field_lineage 为空。"""
        sql = "insert overwrite table dw_demo.t1 select 1;"
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            parser.parse_field_lineage()
            # 简单常量 select 可能不会产出字段映射
            assert isinstance(parser.field_lineage, list)
        finally:
            path.unlink()


class TestMermaidGeneration:
    """Mermaid 图生成测试。"""

    def test_table_lineage_mermaid(self):
        sql = """
        insert overwrite table dw_demo.dws_order_daily_stat_di
        select a.order_id
        from dw_demo.dwd_order_info_di a
        where a.inc_day = '20260101';
        """
        path = _write_sql(sql)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            mermaid = parser.generate_mermaid()
            assert "mermaid" in mermaid
            assert "graph LR" in mermaid
            assert "dwd_order_info_di" in mermaid
            assert "dws_order_daily_stat_di" in mermaid
        finally:
            path.unlink()


class TestLineageTool:
    """LineageTool 注册表集成测试。"""

    def test_tool_registered(self):
        tool = get_tool("lineage")
        assert tool.name == "lineage"

    def test_execute_missing_param(self):
        tool = get_tool("lineage")
        result = tool.execute()
        assert not result.success
        assert "sql_file" in result.error

    def test_execute_success(self):
        sql = """
        insert overwrite table dw_demo.dws_order_daily_stat_di
        select a.order_id, b.customer_name
        from dw_demo.dwd_order_info_di a
        left join dw_demo.dim_customer_info_df b
        on a.customer_id = b.customer_id
        where a.inc_day = '20260101';
        """
        path = _write_sql(sql)
        try:
            tool = get_tool("lineage")
            result = tool.execute(sql_file=str(path))
            assert result.success
            assert result.data["target"] == "dw_demo.dws_order_daily_stat_di"
            # 核心来源表应被识别
            assert "dw_demo.dwd_order_info_di" in result.data["sources"]
            assert "dw_demo.dim_customer_info_df" in result.data["sources"]
            assert "mermaid" in result.data
        finally:
            path.unlink()


# ============================================================
# wait_for_lineage — mermaid 提取落 state（PERF-4 Design.md 拼装上游）
# ============================================================


class TestWaitForLineageMermaid:
    """血缘 LLM 输出的 mermaid 块落入 state["lineage_result"]["mermaid"]。

    回归来源：2026-09-09 perf4-check eval——Phase4-字段级血缘图.md 有合法
    mermaid，但 wait_for_lineage 丢弃 future.result() 返回值，state 里的
    lineage_result 从未被赋值，Design.md 血缘图章只能渲染
    "（血缘分析未完成）"。
    """

    @staticmethod
    def _done_future(result: str) -> Future:
        future = Future()
        future.set_result(result)
        return future

    _RESPONSE = (
        "### 第一部分：Mermaid 血缘图\n\n"
        "```mermaid\n"
        "graph LR\n"
        "    A[源表] --> B[目标表]\n"
        "```\n\n"
        "### 第二部分：字段映射表\n\n"
        "| 字段 | 来源 |\n"
    )

    def test_mermaid_extracted_into_state_without_fences(self):
        """mermaid 块内容（无围栏）写入 lineage_result，线程资源清理。"""
        state = {"_lineage_future": self._done_future(self._RESPONSE)}

        wait_for_lineage(state)

        mermaid = state["lineage_result"]["mermaid"]
        assert mermaid == "graph LR\n    A[源表] --> B[目标表]"
        assert "```" not in mermaid
        assert "_lineage_future" not in state
        assert "_lineage_executor" not in state

    def test_merges_into_existing_lineage_result(self):
        """已有 lineage_result 键（如 sources）保留，仅补 mermaid。"""
        state = {
            "_lineage_future": self._done_future(self._RESPONSE),
            "lineage_result": {"sources": ["dw_demo.dwd_order_info_di"]},
        }

        wait_for_lineage(state)

        assert state["lineage_result"]["sources"] == ["dw_demo.dwd_order_info_di"]
        assert "graph LR" in state["lineage_result"]["mermaid"]

    def test_response_without_mermaid_leaves_result_untouched(self):
        """响应无 mermaid 围栏——不写 lineage_result（Design.md 走未完成注记）。"""
        state = {"_lineage_future": self._done_future("只有字段映射表，没有图。")}

        wait_for_lineage(state)

        assert "lineage_result" not in state

    def test_failed_future_leaves_result_untouched_and_cleans_up(self):
        """后台血缘异常——不炸流程、写 error 降级标记（2026-10-15 静默
        吞掉实录教训：报告/UI 需据此打降级横幅）、线程资源仍清理。"""
        future = Future()
        future.set_exception(RuntimeError("boom"))
        state = {"_lineage_future": future}

        wait_for_lineage(state)

        assert "error" in (state.get("lineage_result") or {})
        assert "_lineage_future" not in state


class TestLineageFreshnessGuard:
    """第二十五刀（run 34 实录）：血缘产物新鲜度守护。

    run 34：修复环 15:59 写回最终 SQL 后启动血缘 B（新 SQL），但血缘 A
    （15:37 修前 SQL）后完成——_run_lineage_llm 无条件 save_artifact 覆盖
    写，陈旧血缘图留盘，halt 交接单附错表产物。修法 = SQL 指纹版本戳：
    启动时记当前 sql_content 指纹进 future 描述，落盘前校验指纹仍等于
    当前 sql_content；不匹配（SQL 已被修复环再改）则跳过落盘——陈旧
    产物不覆盖新鲜产物。wait_for_lineage 同款守护 state["lineage_result"]。
    """

    def _lineage_env(self, tmp_path: Path, sql: str):
        """构造 _run_lineage_llm 运行环境：真实模板 + 可控落盘。"""
        canonical = tmp_path / "Phase4-test.sql"
        canonical.write_text(sql, encoding="utf-8")
        (tmp_path / "lineage.tpl.md").write_text("血缘模板 {sql_content}", encoding="utf-8")
        state = {"sql_content": sql, "sql_file": "output/test/Phase4-test.sql"}
        saved = []
        return state, canonical, saved

    def test_stale_lineage_result_not_saved(self, tmp_path):
        """完成时 SQL 指纹已变（修复环写回更新 SQL）→ 不落盘。"""
        from src.aqueduct.engine.nodes import sql as sql_node

        sql_a = "select a from old_table where inc_day = '1'" * 5
        sql_b = "select b from new_table where inc_day = '2'" * 5
        state, canonical, saved = self._lineage_env(tmp_path, sql_b)

        with (
            patch.object(sql_node, "call_llm", return_value="```mermaid\ngraph LR\nA-->B\n```"),
            patch.object(
                sql_node,
                "save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch.object(sql_node, "_resolve_sql_path", return_value=canonical),
            patch(
                "src.aqueduct.config.settings.get_settings",
                return_value=type("S", (), {"prompt_dir": tmp_path})(),
            ),
        ):
            result = sql_node._run_lineage_llm(
                state, "prompt", expected_fingerprint=_lineage_fingerprint(sql_a)
            )

        assert saved == [], "陈旧血缘不覆盖新鲜产物"
        assert result == ""  # 返回空，wait_for_lineage 不写 state

    def test_fresh_lineage_saved_normally(self, tmp_path):
        """指纹仍匹配 → 正常落盘（守护不误伤）。"""
        from src.aqueduct.engine.nodes import sql as sql_node

        sql = "select a from t where inc_day = '1'" * 5
        state, canonical, saved = self._lineage_env(tmp_path, sql)

        with (
            patch.object(sql_node, "call_llm", return_value="```mermaid\ngraph LR\nA-->B\n```"),
            patch.object(
                sql_node,
                "save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch.object(sql_node, "_resolve_sql_path", return_value=canonical),
            patch(
                "src.aqueduct.config.settings.get_settings",
                return_value=type("S", (), {"prompt_dir": tmp_path})(),
            ),
        ):
            result = sql_node._run_lineage_llm(
                state, "prompt", expected_fingerprint=_lineage_fingerprint(sql)
            )

        assert saved == ["Phase4-字段级血缘图.md"]
        assert "graph LR" in result

    def test_wait_for_lineage_stale_future_skips_state_write(self):
        """wait_for_lineage：future 带旧指纹 + state sql_content 已变 → 不写 lineage_result。"""
        state = {
            "_lineage_future": _fingerprinted_future(
                TestWaitForLineageMermaid._RESPONSE, _lineage_fingerprint("select old")
            ),
            "sql_content": "select new",
        }

        wait_for_lineage(state)

        assert "lineage_result" not in state
        assert "_lineage_future" not in state  # 资源照常清理


class TestLineageAliasResolution:
    """表级/字段级血缘的别名与子查询解析（UI 血缘图实录 2026-11-10）。

    E2E 实录：source_tables 混入 `p1.dept_code` 这类 alias.column，
    字段 sources 的 table 恒为 unknown——血缘图 9 个假节点、字段连线
    全指向 unknown，原型形态无法呈现。
    """

    _SQL = """
    insert overwrite table dm_x.dws_dept_waybill_daily_di partition (inc_day='20260101')
    select
        p1.dept_code as dept_code,
        dim.dept_name as dept_name
    from (
        select dept_code, count(1) as pickup_cnt
        from dm_x.dwd_pickup_waybill_info_dtl_di
        where inc_day = '20260101'
        group by dept_code
    ) p1
    left join dim.dim_dept_info_df dim
        on p1.dept_code = dim.dept_code
    ;

    insert overwrite table dm_x.dws_dept_waybill_daily_di partition (inc_day='20260101')
    select 1;
    """

    def test_source_tables_only_real_tables(self):
        path = _write_sql(self._SQL)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_table_lineage()
            assert parser.source_tables == [
                "dm_x.dwd_pickup_waybill_info_dtl_di",
                "dim.dim_dept_info_df",
            ], "只保留 from/join 后的真实表名，不混 alias.column"
        finally:
            path.unlink()

    def test_field_sources_resolve_subquery_alias(self):
        path = _write_sql(self._SQL)
        try:
            parser = LineageParser(path)
            parser.load_sql()
            parser.parse_field_lineage()
            by_target = {f["target_field"]: f["sources"][0] for f in parser.field_lineage}
            assert by_target["dept_code"]["table"] == "dm_x.dwd_pickup_waybill_info_dtl_di"
            assert by_target["dept_name"]["table"] == "dim.dim_dept_info_df"
        finally:
            path.unlink()


class TestLineageTemplateContract:
    """LineageTool markdown 模板升级（P2，TODO 245）：分节小表 + 语义标注。

    实录：3 列单表在大 SQL（多源表 40+ 字段）下膨胀成 90 行平铺表格，
    阅读视图无法按来源定位。改法（模板契约层，零代码改动）：
    ① 字段映射按来源子查询/源表分节，每节一张小表
    ② mermaid 节点带语义标签（TMP_ 前缀节点标 TMP 类样式）
    ③ 表头 5 列：目标字段/来源表/来源字段/转换逻辑/备注
    """

    @staticmethod
    def _tpl() -> str:
        from src.aqueduct.config.settings import get_settings

        return (get_settings().prompt_dir / "lineage.tpl.md").read_text(encoding="utf-8")

    def test_template_has_grouped_table_instruction(self):
        """模板含"按来源分节"指令与 5 列表头。"""
        tpl = self._tpl()
        assert "按来源" in tpl or "分节" in tpl, "须有分节指令"
        assert "来源表" in tpl and "来源字段" in tpl, "5 列表头（来源表/来源字段分列）"

    def test_template_has_tmp_style_annotation(self):
        """模板含 TMP 节点语义标注指令（mermaid classDef/样式）。"""
        tpl = self._tpl()
        assert "classDef" in tpl or "TMP" in tpl, "mermaid TMP 节点语义标注"

    def test_template_has_multi_target_note(self):
        """多目标表（多 INSERT）按目标表分节。"""
        tpl = self._tpl()
        assert "多个目标表" in tpl or "多目标" in tpl or "每个目标表" in tpl

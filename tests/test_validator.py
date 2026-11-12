"""Validator 工具单元测试。

覆盖 SQL 校验器的 7 项检查规则 + SQL 规范确定性校验（P0-1）：
新规则（金样本校准，见知识库"金样本特征提取与linter规则校准"）：
  8. CTE 禁止（§6.3）           9. 分区违禁词（§1.1）
  10. CROSS JOIN 禁止（§10.6）  11. 临时表库 tmp_ 前缀（§1.3）
校准：除法分母白名单（nullif/count）、字符串剥离、裸 sum 降 INFO。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from src.aqueduct.platform import NoneAdapter
from src.aqueduct.tools.registry import get_tool
from src.aqueduct.tools.validator import Validator


def _write_sql(content: str) -> Path:
    """将 SQL 内容写入临时文件，返回路径。"""
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".sql", delete=False, encoding="utf-8")
    tmp.write(content)
    tmp.close()
    return Path(tmp.name)


class TestCheckSelectStar:
    """检查 1: SELECT * 禁止。"""

    def test_select_star_detected(self):
        path = _write_sql("select * from dw_demo.dwd_order_info_di;")
        v = Validator(path)
        v.lines = ["select * from dw_demo.dwd_order_info_di;"]
        v.check_select_star()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"
        assert "SELECT *" in v.results[0]["message"]

    def test_select_star_allowed_in_union(self):
        """UNION ALL 场景下 SELECT * 允许。"""
        v = Validator("")
        v.lines = [
            "select * from table_a",
            "union all",
            "select * from table_b",
        ]
        v.check_select_star()
        assert len(v.results) == 0

    def test_explicit_columns_ok(self):
        v = Validator("")
        v.lines = ["select order_id, order_amount from dw_demo.dwd_order_info_di;"]
        v.check_select_star()
        assert len(v.results) == 0

    def test_qualified_select_star_detected(self):
        """select 别名.* 同样违规（sql_standards §2.3：派生表字段必须显式列出）。

        sql_develop 模板新增"禁止 select d.*"约束后 linter 需对齐——裸
        select * 正则漏检限定别名形态。
        """
        v = Validator("")
        v.lines = ["select d.* from (select order_id from t) d;"]
        v.check_select_star()
        assert len(v.results) == 1, "select 别名.* 必须被 linter 拦截"
        assert v.results[0]["level"] == "ERROR"

    def test_arithmetic_star_not_flagged(self):
        """select 1 * 2 算术星号不是 select *，不得误报。"""
        v = Validator("")
        v.lines = ["select amount * 2, 1 * 2 as ratio from t;"]
        v.check_select_star()
        assert len(v.results) == 0


class TestCheckPartitionFilter:
    """检查 2: 分区过滤。"""

    def test_missing_partition_filter(self):
        v = Validator("")
        v.lines = [
            "select order_id from dw_demo.dwd_order_info_di",
            "where order_status >= '20';",
        ]
        v.check_partition_filter()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "WARN"
        assert "分区" in v.results[0]["message"]

    def test_with_partition_filter(self):
        v = Validator("")
        v.lines = [
            "select order_id from dw_demo.dwd_order_info_di",
            "where inc_day = '20260101'",
            "  and order_status >= '20';",
        ]
        v.check_partition_filter()
        assert len(v.results) == 0

    def test_no_where_clause(self):
        """无 WHERE 子句时不报警。"""
        v = Validator("")
        v.lines = ["select count(*) from dw_demo.dwd_order_info_di;"]
        v.check_partition_filter()
        assert len(v.results) == 0


class TestCheckKeywordCase:
    """检查 3: 关键字大小写。"""

    def test_uppercase_keywords_warned(self):
        v = Validator("")
        v.lines = ["SELECT order_id FROM dw_demo.dwd_order_info_di;"]
        v.check_keyword_case()
        assert len(v.results) >= 1
        assert any("小写" in r["message"] for r in v.results)

    def test_lowercase_keywords_ok(self):
        v = Validator("")
        v.lines = ["select order_id from dw_demo.dwd_order_info_di;"]
        v.check_keyword_case()
        assert len(v.results) == 0


class TestCheckDivision:
    """检查 4: 除法判零。"""

    def test_raw_division_warned(self):
        v = Validator("")
        v.lines = ["select a / b as ratio from test;"]
        v.check_division()
        assert len(v.results) == 1
        assert "除法" in v.results[0]["message"]

    def test_message_carries_denominator_and_snippet(self):
        """第十二刀（run 14 实录）：除法报错消息内嵌分母名 + 原行片段。

        三 run 实录修复环修不掉内联除法——(line N) 锚点在修复环里失效：
        行号随修复漂移、一行多条除法无法区分、LLM 要自己回猜原文。
        构造性锚点（7c DDL 列对齐同思路）：消息自带可搜索原文 + 具名改写公式，
        补丁模式 SEARCH 可直接命中。
        """
        v = Validator("")
        v.lines = ["select order_id, total / cnt as ratio\nfrom dw_demo.dwd_order_info_di;"]
        v.check_division()
        div = [r for r in v.results if "除法" in r["message"]]
        assert len(div) == 1
        msg = div[0]["message"]
        assert "cnt" in msg, "消息必须点名分母"
        assert "total / cnt as ratio" in msg, "消息必须内嵌原行片段（可搜索锚点）"
        assert "case when cnt = 0 then null else a / cnt end" in msg, "必须给出该分母的具名改写公式"

    def test_snippet_truncated_for_long_lines(self):
        """超长行片段截断到 80 字符——消息可读，锚点仍在行首。"""
        long_expr = "x" * 200
        v = Validator("")
        v.lines = [f"select {long_expr} / cnt as ratio from test;"]
        v.check_division()
        div = [r for r in v.results if "除法" in r["message"]]
        assert len(div) == 1
        snippet = div[0]["message"].split("原行片段：")[1].split("）")[0]
        assert len(snippet) <= 80, "片段截断到 80 字符"

    def test_snippet_is_raw_line_not_stripped(self):
        """片段必须取原始行（含字面量）——剥离后的 clean 行与原文字节不一致，
        补丁模式 SEARCH 会失配（锚点失去意义）。"""
        v = Validator("")
        v.lines = ["select 'yyyy/MM/dd' as fmt, total / cnt as ratio from test;"]
        v.check_division()
        div = [r for r in v.results if "除法" in r["message"]]
        assert len(div) == 1
        assert "'yyyy/MM/dd' as fmt, total / cnt as ratio" in div[0]["message"], (
            "片段保留字面量原文（字节级锚点）"
        )

    def test_nvl_protected_division_ok(self):
        v = Validator("")
        v.lines = ["select nvl(a, 0) / nvl(b, 1) as ratio from test;"]
        v.check_division()
        assert len(v.results) == 0


class TestCheckJoinWithoutOn:
    """检查 5: JOIN ON 条件。"""

    def test_join_without_on_warned(self):
        v = Validator("")
        v.lines = [
            "select a.id from table_a a",
            "left join table_b b",
            "where a.status = 1;",
        ]
        v.check_join_without_on()
        assert len(v.results) >= 1
        assert "ON" in v.results[0]["message"]

    def test_join_with_on_ok(self):
        v = Validator("")
        v.lines = [
            "select a.id from table_a a",
            "left join table_b b on a.id = b.id;",
        ]
        v.check_join_without_on()
        assert len(v.results) == 0


class TestJoinOnNestedSubquery:
    """检查 5 补: 括号深度感知——嵌套子查询 JOIN 的 ON 在闭合括号之后。

    run 11 实录：`full outer join (` 起子查询体 12 行，`) p` 闭合后才出现
    ON，固定 10 行窗口 + 「见 JOIN 即断」双重罩不住，审查人工核验后判
    linter 假阳性。修法：子查询体内（depth>0）碰到 JOIN 不断（嵌套兄弟），
    回到闭合深度才认 ON / 断兄弟。
    """

    def test_nested_subquery_join_on_after_close_ok(self):
        # run 11 真实形态复刻（合成表名）：ON 距 JOIN 14 行且隔闭合括号
        v = Validator("")
        v.lines = [
            "select d.emp_code, p.inc_day",
            "from (",
            "    select emp_code, inc_day, count(distinct waybill_no) as deliver_volume",
            "    from dwd_deliver_waybill_info_dtl_di",
            "    where inc_day between '20260601' and '20260607'",
            "    group by emp_code, inc_day",
            ") d",
            "full outer join (",
            "    -- 子查询体超过旧 10 行窗口",
            "    select emp_code, inc_day, count(distinct waybill_no) as pickup_volume,",
            "        count(distinct case when scene_type = 'pickup' then waybill_no end) as pickup_v2,",
            "        max(emp_name) as emp_name,",
            "        split(max(concat(coalesce(dept_code, ''), '||', dept_type_code)), '\\|\\|')[0] as dept_code,",
            "        count(distinct case when dept_type in ('A01','A02','A03','A04') then waybill_no end) as ecom_pickup",
            "    from dwd_pickup_waybill_info_dtl_di",
            "    where inc_day between '20260601' and '20260607'",
            "    group by emp_code, inc_day",
            ") p",
            "on d.emp_code = p.emp_code and d.inc_day = p.inc_day;",
        ]
        v.check_join_without_on()
        assert len(v.results) == 0

    def test_on_same_line_as_close_paren_ok(self):
        v = Validator("")
        v.lines = [
            "select a.id, b.cnt",
            "from table_a a",
            "left join (",
            "    select id, count(*) as cnt",
            "    from table_b",
            "    group by id",
            ") b on a.id = b.id;",
        ]
        v.check_join_without_on()
        assert len(v.results) == 0

    def test_sibling_join_still_warns(self):
        # 子查询缺 ON，回到闭合深度后的兄弟 JOIN 处仍要断并报警
        v = Validator("")
        v.lines = [
            "select a.id, b.cnt, c.name",
            "from table_a a",
            "left join (",
            "    select id, count(*) as cnt",
            "    from table_b",
            "    group by id",
            ") b",
            "left join table_c c",
            "on a.id = c.id;",
        ]
        v.check_join_without_on()
        assert len(v.results) == 1
        assert "ON" in v.results[0]["message"]


class TestCheckNvl:
    """检查 6: SUM NVL。"""

    def test_raw_sum_warned(self):
        v = Validator("")
        v.lines = ["select SUM(order_amount) from dw_demo.dwd_order_info_di;"]
        v.check_nvl()
        assert len(v.results) == 1
        assert "NVL" in v.results[0]["message"]

    def test_sum_with_nvl_ok(self):
        v = Validator("")
        v.lines = ["select SUM(nvl(order_amount, 0)) from dw_demo.dwd_order_info_di;"]
        v.check_nvl()
        assert len(v.results) == 0


class TestCheckStrict:
    """检查 7: 分号结尾（严格模式）。"""

    def test_missing_semicolon_strict(self):
        v = Validator("", strict=True)
        v.lines = ["select 1"]
        v.check_strict()
        assert len(v.results) == 1
        assert "分号" in v.results[0]["message"]

    def test_missing_semicolon_non_strict(self):
        v = Validator("", strict=False)
        v.lines = ["select 1"]
        v.check_strict()
        assert len(v.results) == 0

    def test_with_semicolon_ok(self):
        v = Validator("", strict=True)
        v.lines = ["select 1;"]
        v.check_strict()
        assert len(v.results) == 0


class TestValidatorRun:
    """Validator.run() 集成测试。"""

    def test_file_not_found(self):
        v = Validator("/nonexistent/path.sql")
        result = v.run()
        assert "error" in result

    def test_clean_sql(self):
        sql = (
            "select order_id, nvl(sum(order_amount), 0) as total\n"
            "from dw_demo.dwd_order_info_di\n"
            "where inc_day = '20260101'\n"
            "group by order_id;"
        )
        path = _write_sql(sql)
        try:
            v = Validator(path)
            result = v.run()
            assert result["error_count"] == 0
            assert "issues" in result
        finally:
            path.unlink()

    def test_multiple_issues(self):
        sql = "SELECT * FROM table_a\nleft join table_b\n"
        path = _write_sql(sql)
        try:
            v = Validator(path, strict=True)
            result = v.run()
            assert result["error_count"] >= 1  # SELECT *
            assert result["warn_count"] >= 1  # uppercase keywords, JOIN ON
        finally:
            path.unlink()


class TestValidatorTool:
    """ValidatorTool 注册表集成测试。"""

    def test_tool_registered(self):
        tool = get_tool("validator")
        assert tool.name == "validator"

    def test_execute_missing_param(self):
        tool = get_tool("validator")
        result = tool.execute()
        assert not result.success
        assert "sql_file" in result.error

    def test_execute_success(self):
        sql = "select order_id from dw_demo.dwd_order_info_di where inc_day = '20260101';"
        path = _write_sql(sql)
        try:
            tool = get_tool("validator")
            result = tool.execute(sql_file=str(path))
            assert result.success
        finally:
            path.unlink()


# ============================================================
# P0-1: SQL 规范确定性校验（金样本校准后的规则）
# ============================================================


class TestCheckCte:
    """检查 8: 禁止 CTE（WITH 子句，sql_standards §6.3）。"""

    def test_cte_detected(self):
        v = Validator("")
        v.lines = [
            "with base as (",
            "    select dept_code from dwd.dwd_order_detail_di where inc_day = '20260101'",
            ")",
            "insert overwrite table dw_demo.ads_x",
            "select * from base;",
        ]
        v.check_cte()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"
        assert "CTE" in v.results[0]["message"]

    def test_cte_after_semicolon_detected(self):
        """多语句场景：分号后的 with 也是 CTE。"""
        v = Validator("")
        v.lines = [
            "select 1 from dual;",
            "with b as (select 2 from dual)",
            "select * from b;",
        ]
        v.check_cte()
        assert len(v.results) == 1

    def test_subquery_not_cte(self):
        """普通子查询不是 CTE，不误报。"""
        v = Validator("")
        v.lines = [
            "select b.dept_code",
            "from (",
            "    select dept_code from dwd.dwd_order_detail_di where inc_day = '20260101'",
            ") b;",
        ]
        v.check_cte()
        assert len(v.results) == 0

    def test_comment_line_ignored(self):
        v = Validator("")
        v.lines = ["-- with base as (旧写法备注)", "select 1 from dual;"]
        v.check_cte()
        assert len(v.results) == 0


class TestCheckForbiddenPartitionCols:
    """检查 9: 分区字段违禁词（sql_standards §1.1，统一 inc_day）。"""

    def test_cur_date_detected(self):
        v = Validator("")
        v.lines = ["select order_id from dwd.dwd_order_di where cur_date = '20260101';"]
        v.check_forbidden_partition_cols()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"
        assert "inc_day" in v.results[0]["message"]

    def test_data_date_detected(self):
        v = Validator("")
        v.lines = ["select 1 from t where data_date = '20260101';"]
        v.check_forbidden_partition_cols()
        assert len(v.results) == 1

    def test_inc_day_ok(self):
        v = Validator("")
        v.lines = ["select 1 from t where inc_day = '20260101';"]
        v.check_forbidden_partition_cols()
        assert len(v.results) == 0

    def test_comment_ignored(self):
        v = Validator("")
        v.lines = ["-- 源表用的是 cur_date（历史遗留），映射为 inc_day", "select 1 from t;"]
        v.check_forbidden_partition_cols()
        assert len(v.results) == 0

    def test_inline_comment_partition_word_not_flagged(self):
        """行中注释里的违禁词（如 cur_date）不应报错。

        回归来源：check_division 同款行中注释缺陷——
        行中 `-- 注释` 里的 cur_date 若不剥离会误报。
        """
        v = Validator("")
        v.lines = [
            "  and inc_day = '$[time(yyyyMMdd,-1)]'  -- 兼容旧分区 cur_date 写法",
        ]
        v.check_forbidden_partition_cols()
        assert len(v.results) == 0


class TestCheckCrossJoin:
    """检查 10: 禁止 CROSS JOIN 造维度骨架（sql_standards §10.6）。"""

    def test_cross_join_detected(self):
        v = Validator("")
        v.lines = [
            "from dim_dept d",
            "cross join (select distinct period from t) dp;",
        ]
        v.check_cross_join()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"
        assert "CROSS JOIN" in v.results[0]["message"]

    def test_inner_join_ok(self):
        v = Validator("")
        v.lines = ["inner join (select distinct dept_code from dim) d on a.id = d.id;"]
        v.check_cross_join()
        assert len(v.results) == 0


class TestCheckTmpDatabase:
    """检查 11: 临时表库名必须 tmp_ 前缀（sql_standards §1.3，金样本校准：tmp_ + 业务库）。"""

    def test_create_table_non_tmp_db_detected(self):
        v = Validator("")
        v.lines = [
            "create table dw_demo.tmp_base stored as parquet as",
            "select dept_code from dwd.dwd_order_detail_di;",
        ]
        v.check_tmp_database()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"
        assert "tmp_" in v.results[0]["message"]

    def test_create_table_tmp_db_ok(self):
        """金样本真实模式：tmp_ + 业务库（tmp_dm_tc_waybillinfo），零误报。"""
        v = Validator("")
        v.lines = [
            "create table tmp_dw_demo.tmp_base_$[time(yyyyMMdd,-1d)] stored as parquet as",
            "select dept_code from dwd.dwd_order_detail_di;",
        ]
        v.check_tmp_database()
        assert len(v.results) == 0

    def test_drop_if_exists_non_tmp_detected(self):
        v = Validator("")
        v.lines = ["drop table if exists dw_demo.tmp_base;"]
        v.check_tmp_database()
        assert len(v.results) == 1

    def test_create_if_not_exists_ok(self):
        """DDL 正式表（create table if not exists）不受限。"""
        v = Validator("")
        v.lines = ["create table if not exists dw_demo.ads_x (order_cnt bigint);"]
        v.check_tmp_database()
        assert len(v.results) == 0

    def test_create_external_ok(self):
        """外部表 DDL 不受限。"""
        v = Validator("")
        v.lines = ["create external table dw_demo.ads_x (order_cnt bigint);"]
        v.check_tmp_database()
        assert len(v.results) == 0


class TestCheckDivisionCalibration:
    """检查 4 校准：分母白名单 + 字符串剥离 + 级别升 ERROR。"""

    def test_nullif_protected_now_warns(self):
        """nullif 已从分母白名单移除（run 3 实录：平台不支持该函数，
        SemanticException 10011），nullif 分母回到除法检查视野。"""
        v = Validator("")
        v.lines = ["select round(a / nullif(b, 0), 4) as ratio from t;"]
        v.check_division()
        assert any("除法" in r["message"] for r in v.results)

    def test_count_denominator_ok(self):
        """金样本 CR-001 模式：sum / count(distinct inc_day) 周日均分母，合法。"""
        v = Validator("")
        v.lines = [
            "select round(sum(order_cnt) / count(distinct inc_day), 2) as daily_avg",
            "from t group by dept_code;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_format_string_not_division(self):
        """格式串 'yyyy/MM/dd' 中的斜杠不是除法（字符串剥离）。"""
        v = Validator("")
        v.lines = [
            "select date_format(to_date(inc_day, 'yyyyMMdd'), 'yyyy/MM/dd') as dt from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_inline_comment_division_not_flagged(self):
        """行中注释里的斜杠短语（如 label_time/label_name）不是除法。

        回归来源：金样本公交共配标签 L39 行中注释误报。
        """
        v = Validator("")
        v.lines = [
            "       ,is_bus_common  -- ★ 本次新增：公交共配属性标签，不参与 label_time/label_name 变更检测",
            "FROM",
            "(",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_raw_division_is_error(self):
        """裸除法升级为 ERROR（§7.2 金样本全部合规）。"""
        v = Validator("")
        v.lines = ["select a / b as ratio from t;"]
        v.check_division()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"

    def test_division_error_message_recommends_case_when(self):
        """报错文案必须处方平台支持的 CASE WHEN 等价形式。

        第五刀 5a（run 7 实录）：原文案"应写为 a / nullif(b, 0)"被逐字喂进
        修复环，LLM 照抄产出 25 处 nullif，试跑全部报 Invalid function nullif
        ——文案本身是教唆犯。平台 Hive 不支持 nullif。
        """
        v = Validator("")
        v.lines = ["select a / b as ratio from t;"]
        v.check_division()
        msg = v.results[0]["message"]
        assert "case when" in msg.lower(), "文案必须给出 CASE WHEN 等价写法"
        assert "nullif" not in msg.lower(), "文案不得再处方平台不支持的 nullif"


class TestDivisionCaseGuard:
    """检查 4 补全：CASE WHEN 分母守护识别（跨行/同行形态）。

    回归来源：2026-09-09 perf4-check eval——canonical SQL 写的是
    case when t1.order_count = 0 then null else cast(t1.gmv / t1.order_count ...)，
    旧逻辑只认"上一行 when ... > 0"单行形态：跨行守护 + = 0 判零 + 限定名
    分母（t1.order_count 捕获成 t1）三重漏判，eval 误判 FAIL。
    """

    def test_multiline_case_zero_guard_ok(self):
        """跨行 = 0 守护（eval 实际形态）：零分支置 null、除法在 else，合法。"""
        v = Validator("")
        v.lines = [
            "select",
            "    case when t1.order_count = 0 then null",
            "        else cast(t1.gmv / t1.order_count as decimal(20,4))",
            "    end as avg_order_amount",
            "from t1;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_one_line_case_zero_guard_ok(self):
        """守护与除法同行：case when x = 0 then null else ... / x，合法。"""
        v = Validator("")
        v.lines = [
            "select case when order_count = 0 then null else cast(gmv / order_count as decimal(20,4)) end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_positive_guard_then_branch_ok(self):
        """> 0 守护 + 除法在 then 分支（守护成立才除），合法。"""
        v = Validator("")
        v.lines = [
            "select case when order_count > 0 then gmv / order_count else null end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_division_in_zero_branch_still_flagged(self):
        """除法位于 = 0 分支内（恰在分母为零时执行）——必须仍报，修复不得过度放行。"""
        v = Validator("")
        v.lines = [
            "select case when order_count = 0 then gmv / order_count else null end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 1

    def test_guard_on_other_column_still_flagged(self):
        """守护条件是别的字段（与分母无关）——必须仍报。"""
        v = Validator("")
        v.lines = [
            "select",
            "    case when other_flag = 0 then null",
            "        else cast(t1.gmv / t1.order_count as decimal(20,4))",
            "    end as x",
            "from t;",
        ]
        v.check_division()
        assert len(v.results) == 1

    def test_multiline_ne_zero_guard_ok(self):
        """跨行 != 0 守护：then 支路除法（守护成立才除），合法。"""
        v = Validator("")
        v.lines = [
            "select",
            "    case when a.order_count != 0 then",
            "        cast(a.gmv / a.order_count as decimal(18,4))",
            "    else null end as avg_order_amount",
            "from t1;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_one_line_ne_zero_guard_ok(self):
        """同行 != 0 守护 + 限定名分母：case when t1.cnt != 0 then t1.gmv / t1.cnt。"""
        v = Validator("")
        v.lines = [
            "select case when t1.cnt != 0 then t1.gmv / t1.cnt else null end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_angle_bracket_ne_zero_guard_ok(self):
        """<> 0 守护形态（标准 SQL 不等号写法）。"""
        v = Validator("")
        v.lines = [
            "select case when order_count <> 0 then gmv / order_count end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_ne_zero_with_not_null_combo_ok(self):
        """is not null and != 0 复合守护：先判空再判零，合法。"""
        v = Validator("")
        v.lines = [
            "select case when b is not null and b != 0 then a / b else null end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 0

    def test_ne_zero_division_in_else_branch_flagged(self):
        """!= 0 守护下除法在 else 支路（恰在分母为零时执行）——必须仍报。"""
        v = Validator("")
        v.lines = [
            "select case when order_count != 0 then null else gmv / order_count end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 1

    def test_gt_zero_division_in_else_branch_flagged(self):
        """> 0 守护下除法在 else 支路——同样必须报（正守护只保护 then 支路）。"""
        v = Validator("")
        v.lines = [
            "select case when order_count > 0 then null else gmv / order_count end as x from t;",
        ]
        v.check_division()
        assert len(v.results) == 1

    def test_prev_line_positive_guard_then_null_flagged(self):
        """上一行正守护 + then 置空、除法在下一行 else 支路——旧单行捷径误放行，必须报。"""
        v = Validator("")
        v.lines = [
            "select",
            "    case when order_count > 0 then null",
            "        else gmv / order_count",
            "    end as x",
            "from t;",
        ]
        v.check_division()
        assert len(v.results) == 1


class TestCheckKeywordCaseLevel:
    """检查 3 校准：关键字大写升级为 ERROR（§2.1 硬规范，金样本校准确认）。"""

    def test_uppercase_keyword_is_error(self):
        v = Validator("")
        v.lines = ["SELECT  emp_code"]
        v.check_keyword_case()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "ERROR"


class TestCheckNvlDowngrade:
    """检查 6 校准：裸 sum 降为 INFO（金样本遍地 sum(裸字段)，合法写法）。"""

    def test_raw_sum_is_info(self):
        v = Validator("")
        v.lines = ["select sum(order_amount) from t;"]
        v.check_nvl()
        assert len(v.results) == 1
        assert v.results[0]["level"] == "INFO"


class TestContentMode:
    """内容模式：review 修复循环复检需要直接校验 state['sql_content']，不落盘。"""

    def test_validate_from_content(self):
        sql = "select a / b from t;"
        v = Validator("", content=sql)
        report = v.run()
        assert report["error_count"] >= 1

    def test_content_mode_skips_file_check(self):
        """content 模式下文件不存在也正常（修复循环场景 SQL 只在内存）。"""
        v = Validator("/nonexistent/path.sql", content="select 1 from t;")
        report = v.run()
        assert "error" not in report

    def test_golden_style_clean(self):
        """金样本风格合成 SQL（脱敏）：tmp_demo 库 + case-when 除法保护（nullif
        已被检查 12 封禁，run 3 实录平台不支持）+ count(distinct inc_day)
        分母 + 周范围过滤，全规则零 ERROR——linter 上线的零误报基准。"""
        sql = "\n".join(
            [
                "-- ============================================================================",
                "-- 测试金样本风格 SQL（合成，脱敏自电商网点效能周表）",
                "-- 目标表: dw_demo.ads_demo_stat_di",
                "-- ============================================================================",
                "drop table if exists tmp_demo.tmp_demo_weekly_$[time(yyyyMMdd,-1d)];",
                "create table tmp_demo.tmp_demo_weekly_$[time(yyyyMMdd,-1d)]",
                "stored as parquet as",
                "select",
                "    dept_code,",
                "    sum(order_cnt)                                            as order_cnt,",
                "    round(sum(order_amount) / case when sum(order_cnt) = 0 then null else sum(order_cnt) end, 4)   as avg_amount,",
                "    round(sum(pickup_cnt) / count(distinct inc_day), 2)       as daily_avg",
                "from (",
                "    select",
                "        dept_code,",
                "        inc_day,",
                "        order_cnt,",
                "        order_amount,",
                "        pickup_cnt",
                "    from dwd.dwd_order_detail_di",
                "    where inc_day between '$[monday(yyyyMMdd,-1d)]'",
                "                      and date_format(date_add(to_date('$[monday(yyyyMMdd,-1d)]', 'yyyyMMdd'), 6), 'yyyyMMdd')",
                ") d",
                "group by dept_code",
                ";",
                "",
                "insert overwrite table dw_demo.ads_demo_stat_di partition (inc_day = '$[time(yyyyMMdd,-1d)]')",
                "select",
                "    dept_code,",
                "    order_cnt,",
                "    avg_amount,",
                "    daily_avg",
                "from tmp_demo.tmp_demo_weekly_$[time(yyyyMMdd,-1d)]",
                ";",
            ]
        )
        v = Validator("", content=sql)
        report = v.run()
        assert report["error_count"] == 0, f"金样本零误报失败: {report['issues']}"


class TestReviewLintInjection:
    """review 节点注入确定性校验结果：ERROR → Critical → 触发修复循环。

    平台适配器 patch 为 NoneAdapter：试跑门禁按能力门禁跳过——
    本组测试聚焦 lint/LLM 注入逻辑，不应真连数据平台
    （实录：DP_COOKIE 过期时 health_check 失败静默跳过=假绿，
    重新登录后试跑真执行，合成表名不存在 → Critical 误报）。
    """

    @patch("src.aqueduct.platform.get_platform_adapter", return_value=NoneAdapter())
    @patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative")
    @patch("src.aqueduct.engine.nodes.review.start_dqc_speculative")
    @patch("src.aqueduct.engine.nodes.review.save_artifact")
    @patch("src.aqueduct.engine.nodes.review.call_llm")
    def test_review_injects_lint_critical(
        self, mock_llm, mock_save, mock_spec, mock_kn_spec, _mock_adapter
    ):
        """LLM 审查通过但 SQL 含 CTE → 规范 Critical 注入 issues 并触发修复循环。"""
        from src.aqueduct.engine.nodes.review import node_review

        mock_llm.return_value = (
            "审查通过，未发现问题。\n**审查结论**: Critical: 0, Warning: 0, Confirm: 0"
        )
        state = {
            "sql_content": (
                "with base as (\n"
                "    select dept_code from dwd.dwd_order_detail_di where inc_day = '20260101'\n"
                ")\n"
                "insert overwrite table dw_demo.ads_x\n"
                "select dept_code, count(*) as cnt from base group by dept_code;"
            ),
            "metadata": {"requirement_name": "lint_injection_test"},
            "errors": [],
            "artifacts": [],
        }
        result = node_review(state)
        assert result["_needs_fix_loop"] is True
        assert any(
            i["severity"] == "Critical" and "CTE" in i["message"] for i in result["_review_issues"]
        )

    @patch("src.aqueduct.platform.get_platform_adapter", return_value=NoneAdapter())
    @patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative")
    @patch("src.aqueduct.engine.nodes.review.start_dqc_speculative")
    @patch("src.aqueduct.engine.nodes.review.save_artifact")
    @patch("src.aqueduct.engine.nodes.review.call_llm")
    def test_review_clean_sql_no_loop(
        self, mock_llm, mock_save, mock_spec, mock_kn_spec, _mock_adapter
    ):
        """干净 SQL + LLM 审查通过 → 不触发修复循环。"""
        from src.aqueduct.engine.nodes.review import node_review

        mock_llm.return_value = (
            "审查通过，未发现问题。\n**审查结论**: Critical: 0, Warning: 0, Confirm: 0"
        )
        state = {
            "sql_content": (
                "insert overwrite table dw_demo.ads_x partition (inc_day = '20260101')\n"
                "select dept_code, count(*) as cnt\n"
                "from (\n"
                "    select dept_code from dwd.dwd_order_detail_di where inc_day = '20260101'\n"
                ") d\n"
                "group by dept_code;"
            ),
            "metadata": {"requirement_name": "lint_clean_test"},
            "errors": [],
            "artifacts": [],
        }
        result = node_review(state)
        assert result.get("_needs_fix_loop") is False


class TestCheckCteMultiline:
    """第七刀 7b：换行 CTE 形态漏检修复。

    run 9 实录：最终 SQL 用 `insert overwrite ...\nwith\ndlr as (...)` 的
    分行 CTE（§6.3 禁止），check_cte 逐行 match 只认「with 名 as」同行形态，
    CTE 全文逃检、规范 linter 0C0W 假绿。
    """

    def test_with_alone_on_line_detected(self):
        sql = (
            "insert overwrite table tmp_demo.t partition (inc_day = '1')\n"
            "with\nfoo as (\n    select a from t\n)\n"
            "select a from foo;"
        )
        report = Validator("", content=sql).run()
        msgs = [i["message"] for i in report["issues"] if i["level"] == "ERROR"]
        assert any("CTE" in m for m in msgs), "with 单独成行的 CTE 应被检出"

    def test_with_name_same_line_still_detected(self):
        sql = "with foo as (select a from t)\nselect a from foo;"
        report = Validator("", content=sql).run()
        msgs = [i["message"] for i in report["issues"] if i["level"] == "ERROR"]
        assert any("CTE" in m for m in msgs), "原有同行形态回归保护"


class TestCheckUnsupportedFunctions:
    """检查 12: 平台方言不支持函数黑名单（ERROR）。

    run 3 实录（2026-10-19）：修复环按上轮审查建议加 nullif 除法保护，
    平台 Hive 方言直接拒绝——SemanticException [Error 10011]: Invalid
    function nullif，2 轮修复未绕出 → halt。此类错误应被 Phase 4 静态
    校验确定性拦住（给出可执行的替代写法），而不是等试跑炸。
    """

    def test_nullif_flagged_with_replacement_hint(self):
        v = Validator("")
        v.lines = [
            "select round(t.san_pickup_cnt / nullif(t.pickup_cnt, 0), 4)",
            "  as loose_pickup_ratio",
            "from t;",
        ]
        v.check_unsupported_functions()
        errs = [r for r in v.results if r["level"] == "ERROR"]
        assert len(errs) == 1
        assert "nullif" in errs[0]["message"]
        assert "case when" in errs[0]["message"].lower(), "必须给出替代写法"

    def test_commented_nullif_ignored(self):
        v = Validator("")
        v.lines = ["-- 参考写法：nullif(a, 0) 在部分平台不可用", "select 1 as x from t;"]
        v.check_unsupported_functions()
        assert v.results == []

    def test_count_if_flagged_with_replacement_hint(self):
        """run12R 实录（2026-10-27）：DQC 波动监控用 count_if，平台 Hive
        SemanticException [Error 10011]: Invalid function count_if。"""
        v = Validator("")
        v.lines = [
            "select sum(count_if(san_flag = 1)) as san_cnt",
            "from dm.t;",
        ]
        v.check_unsupported_functions()
        errs = [r for r in v.results if r["level"] == "ERROR"]
        assert len(errs) == 1
        assert "count_if" in errs[0]["message"]
        assert "case when" in errs[0]["message"].lower(), "必须给出替代写法"

    def test_nullif_no_longer_counts_as_safe_denominator(self):
        """nullif 从除法安全分母白名单移除——平台不支持，不能再视为已保护。"""
        v = Validator("")
        v.lines = ["select a / nullif(b, 0) as ratio from t;"]
        v.check_division()
        assert any("除法" in r["message"] for r in v.results)


class TestPartitionBoundGuard:
    """检查 12: 分区谓词上界必须带下界（run 6 实录）。

    维表取最新分区写法 `where inc_day <= '${bizdate}'` 无剪枝下界，单维表
    扫 3209 个分区撞平台护栏 PartitionOverLimitException (max 400)——
    试跑通道 Phase 4.5 才炸（每轮修复环重试一次）。静态校验应在生成后
    秒级拦住：等值放行；年份窗口（有下界）放行；裸上界拦截并给出两种
    正确形态。
    """

    def _bound_issues(self, content: str) -> list[dict]:
        v = Validator("", content=content)
        v.run()
        return [r for r in v.results if "下界" in r["message"] or "上界" in r["message"]]

    def test_unbounded_upper_bound_flagged(self):
        sql = (
            "insert overwrite table dm.t partition (inc_day = '${bizdate}')\n"
            "select a.dept_code, d.dept_name\n"
            "from dm.f a\n"
            "left join (\n"
            "    select dept_code, dept_name from dim.dim_info\n"
            "    where inc_day <= '${bizdate}'\n"
            ") d on a.dept_code = d.dept_code\n"
            "where a.inc_day = '${bizdate}'\n"
        )
        issues = self._bound_issues(sql)
        assert issues, "无下界的 inc_day <= 应被拦截"
        assert issues[0]["level"] == "ERROR"
        assert "年份窗口" in issues[0]["message"], "必须给出替代写法"

    def test_max_subquery_unbounded_flagged(self):
        """run 6 原形：max(inc_day) 子查询 + inc_day <= 关联。"""
        sql = (
            "select t.dept_code, d.dept_name\n"
            "from dm.t t\n"
            "left join (\n"
            "    select dd.dept_code, dd.dept_name\n"
            "    from dim.dim_info dd\n"
            "    join (select max(inc_day) as max_inc_day from dim.dim_info\n"
            "          where inc_day <= '${bizdate}') m\n"
            "        on dd.inc_day = m.max_inc_day\n"
            ") d on t.dept_code = d.dept_code\n"
            "where t.inc_day = '${bizdate}'\n"
        )
        issues = self._bound_issues(sql)
        assert issues, "维表 max+<= 无下界应被拦截"
        assert issues[0]["line"] == 7, "行号应指向 inc_day <= 所在行"

    def test_year_window_lower_bound_not_flagged(self):
        sql = (
            "select dd.dept_code from dim.dim_info dd\n"
            "join (select max(inc_day) as max_inc_day from dim.dim_info\n"
            "      where inc_day >= '20260101' and inc_day <= '${bizdate}') m\n"
            "    on dd.inc_day = m.max_inc_day;\n"
        )
        assert self._bound_issues(sql) == [], "年份窗口（有下界）放行"

    def test_equality_not_flagged(self):
        sql = "select a.dept_code from dm.f a where a.inc_day = '${bizdate}';\n"
        assert self._bound_issues(sql) == [], "等值过滤是标准写法"

    def test_comment_only_occurrence_ignored(self):
        sql = "-- 历史写法: where inc_day <= '${bizdate}'\nselect 1 as x from t;\n"
        assert self._bound_issues(sql) == []


class TestChecksSummary:
    """校验报告格式对齐（2026-10-22 对比实录）：run() 返回逐检查项结果汇总。

    只给 issues 列表时「通过项」全部不可见，报告渲染不出 skill 蓝本的
    检查项结果表格（13 行逐项 ✅/❌）。issues 同时带 check 标签，
    方言专项节按标签过滤。
    """

    CLEAN_SQL = (
        "select order_id, count(1) as cnt\n"
        "from dw_demo.dwd_order_info_di\n"
        "where inc_day = '20260101'\n"
        "group by order_id;"
    )

    def test_run_returns_checks_list(self):
        path = _write_sql(self.CLEAN_SQL)
        try:
            result = Validator(path).run()
            checks = result["checks"]
            assert len(checks) == 17
            assert all(c["error"] == 0 and c["warn"] == 0 and c["info"] == 0 for c in checks), (
                "干净 SQL 全部检查项应零问题"
            )
            labels = [c["check"] for c in checks]
            assert "SELECT * 禁止" in labels
            assert "平台方言函数" in labels
            assert "分区谓词上下界" in labels
        finally:
            path.unlink()

    def test_issues_stamped_with_check_label(self):
        path = _write_sql("SELECT * FROM dm.table_a\nwhere inc_day = '20260101';\n")
        try:
            result = Validator(path).run()
            assert result["issues"][0]["check"] == "SELECT * 禁止"
            row = next(c for c in result["checks"] if c["check"] == "SELECT * 禁止")
            assert row["error"] == 1
            others = [c for c in result["checks"] if c["check"] != "SELECT * 禁止"]
            assert all(c["error"] == 0 for c in others if c["check"] != "关键字小写")
        finally:
            path.unlink()

    def test_dialect_issue_tagged(self):
        path = _write_sql(
            "select a / nullif(b, 0) as x\nfrom dm.table_a\nwhere inc_day = '20260101';\n"
        )
        try:
            result = Validator(path).run()
            dialect = [i for i in result["issues"] if i.get("check") == "平台方言函数"]
            assert dialect, "nullif 应命中方言检查并带标签"
            assert any("nullif" in i["message"] for i in dialect)
        finally:
            path.unlink()


class TestJoinColumnAmbiguity:
    """检查 14: JOIN 后外层 SELECT 未限定来源别名（run11 实录，ERROR）。

    外层 select 裸列在 JOIN 的 ≥2 个派生表中都输出 → 试跑必报
    SemanticException「Column X Found in more than One Tables/Subqueries」，
    修复循环 2 轮修不掉一个加别名前缀的机械修改——Phase 4 静态期确定性拦。
    """

    AMBIG_SQL = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    dept_code,
    pickup_cnt,
    pickup_emp_cnt
from (
    select
        dept_code,
        count(distinct waybill_no) as pickup_cnt
    from dm.dwd_pickup_di
    where inc_day = '${bizdate}'
    group by dept_code
) p1
left join (
    select
        dept_code,
        count(distinct emp_code) as pickup_emp_cnt
    from dm.dwd_pickup_di
    where inc_day = '${bizdate}'
    group by dept_code
) p2
    on p1.dept_code = p2.dept_code
;
"""

    def _issues(self, sql: str) -> list[dict]:
        path = _write_sql(sql)
        try:
            v = Validator(path)
            v.run()
            return [r for r in v.results if r.get("check") == "JOIN 列歧义"]
        finally:
            path.unlink()

    def test_ambiguous_bare_column_flagged(self):
        issues = self._issues(self.AMBIG_SQL)
        assert len(issues) == 1
        assert issues[0]["level"] == "ERROR"
        assert "dept_code" in issues[0]["message"]
        assert "p1" in issues[0]["message"] and "p2" in issues[0]["message"], (
            "消息应给出两个冲突来源别名"
        )
        assert issues[0]["line"] == 3, "锚定在外层 select 的 dept_code 行"

    def test_qualified_column_not_flagged(self):
        sql = self.AMBIG_SQL.replace("    dept_code,", "    p1.dept_code,", 1)
        assert self._issues(sql) == []

    def test_single_branch_column_not_flagged(self):
        """裸列只在 1 个派生表输出时 Hive 可唯一解析，不得误报。"""
        sql = self.AMBIG_SQL.replace(
            "    dept_code,\n    pickup_cnt,", "    pickup_cnt,", 1
        ).replace(
            "count(distinct waybill_no) as pickup_cnt",
            "dept_code, count(distinct waybill_no) as pickup_cnt",
        )
        assert self._issues(sql) == []

    def test_no_join_not_flagged(self):
        sql = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    dept_code,
    pickup_cnt
from (
    select dept_code, count(distinct waybill_no) as pickup_cnt
    from dm.dwd_pickup_di
    where inc_day = '${bizdate}'
    group by dept_code
) p1
;
"""
        assert self._issues(sql) == []

    def test_coalesce_qualified_outer_not_flagged(self):
        """外层用 别名.列（run11 Step3 形态）合法。"""
        sql = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    coalesce(p1.dept_code, p2.dept_code) as dept_code,
    p1.pickup_cnt,
    p2.pickup_emp_cnt
from (
    select dept_code, count(1) as pickup_cnt
    from dm.dwd_pickup_di where inc_day = '${bizdate}' group by dept_code
) p1
left join (
    select dept_code, count(distinct emp_code) as pickup_emp_cnt
    from dm.dwd_pickup_di where inc_day = '${bizdate}' group by dept_code
) p2
    on p1.dept_code = p2.dept_code
;
"""
        assert self._issues(sql) == []

    def test_registry_includes_check(self):
        path = _write_sql(self.AMBIG_SQL)
        try:
            checks = Validator(path).run()["checks"]
            assert any(c["check"] == "JOIN 列歧义" and c["error"] == 1 for c in checks)
        finally:
            path.unlink()


class TestScalarSubquery:
    """检查 15: SELECT 列表标量子查询（run12R 实录，ERROR）。

    run12R DQC 波动监控 4 例（2026-10-27）：环比用例在外层 SELECT 列表写
    `(select cnt from 昨日分区 ...)`，平台 Hive 直接 ParseException
    「cannot recognize input near '(' 'select' 'count' in expression
    specification」——hive 不支持输出列表表达式中的标量子查询。FROM 派生
    表 / where in / exists 里的子查询合法不检查；替代写法：昨日聚合下沉
    为 LEFT JOIN 派生表。
    """

    SCALAR_SQL = (
        "insert overwrite table dm.t partition (inc_day = '${bizdate}')\n"
        "select\n"
        "    cur.dept_code,\n"
        "    cur.cnt,\n"
        "    (select y.cnt from dm.y y where y.dept_code = cur.dept_code) as prev_cnt\n"
        "from dm.cur cur\n"
        "where cur.inc_day = '${bizdate}';\n"
    )

    def _issues(self, content: str) -> list[dict]:
        v = Validator("", content=content)
        v.run()
        return [r for r in v.results if "标量子查询" in r["message"]]

    def test_select_list_scalar_subquery_flagged(self):
        issues = self._issues(self.SCALAR_SQL)
        assert issues, "SELECT 列表标量子查询应被拦截"
        assert issues[0]["level"] == "ERROR"
        assert "left join" in issues[0]["message"].lower(), "必须给出 LEFT JOIN 替代写法"
        assert issues[0]["line"] == 5, "行号应指向 (select 所在行"

    def test_no_from_pure_scalar_select_flagged(self):
        """run12R 原形：无 FROM 的纯标量子查询 select（波动监控环比），hive 同样炸。"""
        sql = (
            "select\n"
            "    (select count(*) from dm.t where inc_day = '${bizdate}') as today_cnt,\n"
            "    (select count(*) from dm.t where inc_day = date_sub('${bizdate}', 1)) as yesterday_cnt;\n"
        )
        issues = self._issues(sql)
        assert len(issues) == 2, "无 FROM 纯标量子查询两个输出项都应拦截"
        assert issues[0]["level"] == "ERROR"
        assert issues[0]["line"] == 2

    def test_from_derived_table_ok(self):
        sql = (
            "select p.dept_code, p.cnt\n"
            "from (\n"
            "    select dept_code, count(1) as cnt from dm.t\n"
            "    where inc_day = '${bizdate}' group by dept_code\n"
            ") p;\n"
        )
        assert self._issues(sql) == [], "FROM 派生表合法"

    def test_where_in_subquery_ok(self):
        sql = (
            "select dept_code from dim.dept\n"
            "where inc_day = '${bizdate}'\n"
            "  and area_code in (select area_code from dim.area where lvl = 1);\n"
        )
        assert self._issues(sql) == [], "where in 子查询合法"

    def test_where_exists_subquery_ok(self):
        sql = (
            "select dept_code from dim.dept d\n"
            "where inc_day = '${bizdate}'\n"
            "  and exists (select 1 from dim.area a where a.dept_code = d.dept_code);\n"
        )
        assert self._issues(sql) == [], "exists 子查询合法"

    def test_cte_not_flagged(self):
        sql = (
            "with base as (\n"
            "    select dept_code, count(1) as cnt from dm.t\n"
            "    where inc_day = '${bizdate}' group by dept_code\n"
            ")\n"
            "select dept_code, cnt from base;\n"
        )
        assert self._issues(sql) == [], "CTE 的 as (select 合法"

    def test_join_derived_table_ok(self):
        """run12R 修复版环比形态：昨日聚合下沉为 LEFT JOIN 派生表，零误报。"""
        sql = (
            "select cur.dept_code, cur.cnt, y.cnt as prev_cnt\n"
            "from (\n"
            "    select dept_code, count(1) as cnt from dm.t\n"
            "    where inc_day = '${bizdate}' group by dept_code\n"
            ") cur\n"
            "left join (\n"
            "    select dept_code, count(1) as cnt from dm.t\n"
            "    where inc_day = date_add('${bizdate}', -1) group by dept_code\n"
            ") y on cur.dept_code = y.dept_code;\n"
        )
        assert self._issues(sql) == []

    def test_commented_subquery_ignored(self):
        sql = "-- 参考: (select cnt from y) 昨日对比\nselect dept_code from dm.t;\n"
        assert self._issues(sql) == []

    def test_registry_includes_check(self):
        path = _write_sql(self.SCALAR_SQL)
        try:
            checks = Validator(path).run()["checks"]
            assert any(c["check"] == "SELECT 列表标量子查询" and c["error"] == 1 for c in checks)
        finally:
            path.unlink()


class TestCrossSubqueryColumnSubset:
    """检查 16: 跨子查询引用列 ⊆ 投影列（2026-11-11 提级 P0，同族错误第 3 次复发）。

    外层 JOIN ON / SELECT 引用 `别名.列`，但该列不在被引用子查询的投影
    清单内 → 平台编译期 SemanticException「Column Not Found in Subquery」。
    三次实录：第 21 刀 e.persk / 低效表A t1.city_code / CR-011 表1
    STEP2.5 e.dept_code——全部是试跑才炸、修复环 2 轮修不掉的机械缺陷。
    判据：只查派生表（静态可知投影）；基表列不可知，不查（试跑兜底）。
    """

    BAD_SQL = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    p1.dept_code,
    p1.pickup_cnt,
    p2.pickup_emp_cnt,
    e.position_name
from (
    select dept_code, count(distinct waybill_no) as pickup_cnt
    from dm.dwd_pickup_di
    where inc_day = '${bizdate}'
    group by dept_code
) p1
left join (
    select dept_code, count(distinct emp_code) as pickup_emp_cnt
    from dm.dwd_pickup_di
    where inc_day = '${bizdate}'
    group by dept_code
) p2
    on p1.dept_code = p2.dept_code
left join (
    select
        dept_code,
        positionname,
        status
    from dm.dim_emp
    where inc_day = '${bizdate}'
) e
    on p1.dept_code = e.dept_code
;
"""

    def _issues(self, sql: str) -> list[dict]:
        path = _write_sql(sql)
        try:
            v = Validator(path)
            v.run()
            return [r for r in v.results if r.get("check") == "跨子查询引用列"]
        finally:
            path.unlink()

    def test_join_on_referencing_missing_column_flagged(self):
        """JOIN ON 引用子查询不存在的列（e.persk 形态）→ ERROR 带投影提示。"""
        sql = self.BAD_SQL.replace("on p1.dept_code = e.dept_code", "on e.persk = p1.dept_code")
        issues = self._issues(sql)
        # SELECT 的 e.position_name 同样是真缺陷——两条都报
        assert len(issues) == 2
        assert all(i["level"] == "ERROR" for i in issues)
        persk_issue = next(i for i in issues if "persk" in i["message"])
        assert "e" in persk_issue["message"], "消息应点名子查询别名"
        assert "positionname" in persk_issue["message"] or "投影" in persk_issue["message"], (
            "消息应给出子查询实际投影清单（构造性锚点）"
        )

    def test_select_referencing_missing_column_flagged(self):
        """外层 SELECT 引用子查询不存在的列（t1.city_code 形态）→ ERROR。"""
        issues = self._issues(self.BAD_SQL)
        assert len(issues) == 1
        assert issues[0]["level"] == "ERROR"
        assert "position_name" in issues[0]["message"]
        assert "positionname" in issues[0]["message"], "给出正确列名（笔误形态的构造性锚点）"

    def test_valid_qualified_columns_not_flagged(self):
        """全部引用都在投影内 → 零误报。"""
        sql = self.BAD_SQL.replace("    e.position_name", "    e.positionname")
        assert self._issues(sql) == []

    def test_base_table_refs_not_flagged(self):
        """基表引用（非派生表别名）不查——列不可静态得知，试跑兜底。"""
        sql = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    a.order_id,
    b.cust_level
from dm.dwd_order_di a
left join dm.dim_customer_df b
    on a.cust_code = b.cust_code
;
"""
        assert self._issues(sql) == []

    def test_nested_subquery_projection_respected(self):
        """子查询内再嵌子查询：取最外层派生表的实际投影。"""
        sql = """insert overwrite table dm.t partition (inc_day = '${bizdate}')
select
    p.pickup_cnt,
    p.city_name
from (
    select
        dept_code,
        count(1) as pickup_cnt
    from (
        select dept_code, city_name, waybill_no
        from dm.dwd_pickup_di
        where inc_day = '${bizdate}'
    ) base
    group by dept_code
) p
;
"""
        issues = self._issues(sql)
        assert len(issues) == 1
        assert "city_name" in issues[0]["message"], "内层有 city_name 但派生表 p 没投影 → 仍报"


class TestNonCorrelatedExists:
    """检查 17: EXISTS 子查询必须关联外层（Hive 硬约束，ERROR）。

    converge-20261112b 实录：`exists (select 1 ...)` 无外层引用，平台报
    `Invalid SubQuery expression: For Exists/Not Exists operator SubQuery
    must be Correlated`，修复环 3 轮未消除。确定性拦截 + 构造性锚点。
    """

    def _issues(self, sql: str):
        return Validator("", content=sql).run()["issues"]

    def test_uncorrelated_exists_flagged(self):
        sql = (
            "select dept_code from dim.dept d\n"
            "where inc_day = '${bizdate}'\n"
            "  and exists (select 1 from dim.area a where a.lvl = 1);\n"
        )
        issues = self._issues(sql)
        errs = [i for i in issues if i["level"] == "ERROR"]
        assert len(errs) == 1
        assert "关联外层" in errs[0]["message"]
        assert "exists (select 1 from dim.area a where a.lvl = 1)" in errs[0]["message"]

    def test_correlated_exists_not_flagged(self):
        sql = (
            "select dept_code from dim.dept d\n"
            "where inc_day = '${bizdate}'\n"
            "  and exists (select 1 from dim.area a where a.dept_code = d.dept_code);\n"
        )
        assert [i for i in self._issues(sql) if i["level"] == "ERROR"] == []

    def test_not_exists_uncorrelated_flagged(self):
        sql = (
            "select dept_code from dim.dept d\n"
            "where not exists (select 1 from dim.area a where a.lvl = 1);\n"
        )
        errs = [i for i in self._issues(sql) if i["level"] == "ERROR"]
        assert len(errs) == 1

    def test_registry_includes_check(self):
        sql = "select dept_code from dim.dept d where exists (select 1 from dim.area a where a.lvl = 1);\n"
        checks = Validator("", content=sql).run()["checks"]
        assert any(c["check"] == "EXISTS 子查询关联" and c["error"] == 1 for c in checks)

"""DQC greenfield 验证路径——目标表未建时临时表物化 + UNVERIFIED 分类。

2026-10-29 UI 首跑实录：合成需求目标表 dm_tc_waybillinfo.dws_dept_waybill_daily_di
不在平台（greenfield），20 个 DQC 用例 19 个死 Table not found——全是「未验证」
而非质量 FAIL，仪表盘红成一片信息量为零（run10b 限流 18 连死同族问题）。

两段修法（用户拍板 2026-10-29）：
1. **临时表路径（主路）**：tmp_ 前缀库权限探针实测通过（create/select/drop 全 OK），
   目标表未建时把 Phase4 ETL SELECT 物化为 tmp_<db>.<tbl>，DQC 用例改指临时表
   实跑，跑完清理；
2. **UNVERIFIED 分类（兜底）**：临时表建失败（权限/引擎）时，Table not found
   类失败标 UNVERIFIED，与真实 FAIL 分流——仪表盘不再把环境性失败记成质量缺陷。
"""

from __future__ import annotations

import re

from src.aqueduct.engine.nodes.dqc import (
    _classify_status,
    _extract_etl_select,
    _rewrite_sql_target,
    _temp_table_name,
)

_TARGET = "dm_tc_waybillinfo.dws_dept_waybill_daily_di"

_ETL = """insert overwrite table dm_tc_waybillinfo.dws_dept_waybill_daily_di partition(inc_day)
select
    coalesce(p.dept_code, k.dept_code) as dept_code,
    dim.dept_name
from dm_tc_waybillinfo.dwd_deliver_waybill_info_dtl_di p
;
"""

# 多语句 ETL（DWS+ADS 两段），临时表只物化目标表那一段
_ETL_MULTI = (
    _ETL
    + """
insert overwrite table dm_tc_waybillinfo.ads_dept_waybill_weekly partition(inc_day)
select dept_code, sum(pickup_cnt) from dm_tc_waybillinfo.dws_dept_waybill_daily_di
group by dept_code
;
"""
)

# 带调度参数哨兵的 ETL（生产实证第二轮：CTAS 不替换 ${bizdate} 直接编译死）
_ETL_BIZ = """insert overwrite table dm_tc_waybillinfo.dws_dept_waybill_daily_di partition(inc_day)
select coalesce(p.dept_code, k.dept_code) as dept_code
from dm_tc_waybillinfo.dwd_deliver_waybill_info_dtl_di p
where p.inc_day = '${bizdate}'
;
"""


class TestTempTableHelpers:
    def test_temp_table_name_qualified(self):
        assert _temp_table_name(_TARGET) == "tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di"

    def test_temp_table_name_bare_fallback(self):
        assert _temp_table_name("dws_x") == "tmp__direct.dws_x"

    def test_extract_etl_select_simple(self):
        sel = _extract_etl_select(_ETL)
        assert sel is not None
        assert sel.lstrip().startswith("select")
        assert "insert" not in sel.lower()
        assert "dwd_deliver_waybill_info_dtl_di" in sel

    def test_extract_etl_select_multi_statement_picks_target(self):
        sel = _extract_etl_select(_ETL_MULTI)
        assert sel is not None
        assert "dwd_deliver_waybill_info_dtl_di" in sel
        assert "ads_dept_waybill_weekly" not in sel.lower()

    def test_extract_etl_select_none_when_no_insert(self):
        assert _extract_etl_select("select 1 as x") is None


class TestTempTableCtasSql:
    """CTAS 语句构造：哨兵替换 + inc_day 分区列物化（生产实证第二轮实录）。

    目标表按 inc_day 分区而 SELECT 体不含分区列（insert partition 子句提供），
    DQC 用例全带 where inc_day 过滤——临时表缺 inc_day 列 20 例全死
    SemanticException 10004；调度参数 ${bizdate} 不替换 CTAS 直接编译死。
    """

    def _ctas_sql(self, etl: str) -> str:
        executor = _FakeExecutor(target_exists=False, ctas_ok=True)
        state = _make_state()
        state["sql_content"] = etl
        from unittest.mock import patch

        with (
            patch("src.aqueduct.tools.registry.get_tool", return_value=executor),
            patch("src.aqueduct.engine.nodes.dqc.save_artifact"),
        ):
            from src.aqueduct.engine.nodes.dqc import _auto_execute_dqc

            _auto_execute_dqc(state, _DQC_SQL)
        return next(s for s in executor.executed if s.lower().startswith("create table"))

    def test_ctas_wraps_inc_day_and_sentinel(self):
        ctas = self._ctas_sql(_ETL)
        # 派生表包装 + inc_day 哨兵列（与 _finalize_dqc_stmt 同一哨兵值，用例过滤能命中）
        assert "as inc_day from (" in ctas
        assert "'__AQ_TRIAL_SENTINEL__' as inc_day" in ctas
        # SELECT 体原样保留在派生表内
        assert "dwd_deliver_waybill_info_dtl_di" in ctas
        # 别名禁下划线开头——平台 Hive 词法拒绝 `_aq_ctas_src`
        # （生产实证第三轮：ParseException cannot recognize input near '_aq_ctas_src'）
        assert re.search(r"\)\s*aq_ctas_src\b", ctas)
        assert not re.search(r"\b_aq_ctas_src\b", ctas)

    def test_ctas_replaces_scheduler_params(self):
        ctas = self._ctas_sql(_ETL_BIZ)
        assert "${bizdate}" not in ctas
        assert "'__AQ_TRIAL_SENTINEL__'" in ctas

    def test_rewrite_sql_target_qualified_and_bare(self):
        sql = f"""select count(*) from {_TARGET} t
left join dim.dim_dept_info_df d on t.dept_code = d.dept_code
union all
select dept_code from dws_dept_waybill_daily_di"""
        rewritten = _rewrite_sql_target(
            sql, _TARGET, "tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di"
        )
        # 原名作为独立表引用必须消失（tmp_ 前缀产物天然含原子串，按引用形态断言）
        assert "from dm_tc_waybillinfo.dws_dept_waybill_daily_di" not in rewritten
        assert "from dws_dept_waybill_daily_di" not in rewritten
        assert rewritten.count("tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di") == 2
        assert "dim.dim_dept_info_df" in rewritten, "其他表不受影响"

    def test_rewrite_sql_target_does_not_touch_other_tables(self):
        sql = "select count(*) from dm_tc_waybillinfo.dws_dept_waybill_daily_x"
        rewritten = _rewrite_sql_target(
            sql, _TARGET, "tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di"
        )
        assert "dws_dept_waybill_daily_x" in rewritten


class TestClassifyStatus:
    def _merged(self, error: str) -> dict:
        return {"name": "-- [唯一性-主键重复] 检查", "success": False, "error": error, "time_ms": 1}

    def test_pass(self):
        assert _classify_status({"success": True, "error": ""}, _TARGET) == "PASS"

    def test_table_not_found_is_unverified(self):
        err = (
            "提交失败: {'ok': False, 'message': \"Error while compiling statement: "
            "FAILED: SemanticException [Error 10001]: Line 6:5 Table not found "
            "'dws_dept_waybill_daily_di'\"}"
        )
        assert _classify_status(self._merged(err), _TARGET) == "UNVERIFIED"

    def test_real_error_is_fail(self):
        err = "提交失败: ParseException in expression specification"
        assert _classify_status(self._merged(err), _TARGET) == "FAIL"


# ---------------------------------------------------------------------------
# 编排：探测 → 临时表物化 → 改写执行 → 清理 → 三分类
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from src.aqueduct.engine.nodes.dqc import _auto_execute_dqc  # noqa: E402

_DQC_SQL = """\
-- [唯一性-主键重复] 检查主键是否重复
select dept_code, count(*) as cnt
from dm_tc_waybillinfo.dws_dept_waybill_daily_di
group by dept_code
having count(*) > 1
;
-- 预期: 0 行

-- [边界值-负数] 计数指标无负值
select count(*) as bad from dm_tc_waybillinfo.dws_dept_waybill_daily_di
where pickup_waybill_cnt < 0
;
-- 预期: 0
"""


class _FakeExecutor:
    """按 SQL 形态分流的假执行器：probe/drop/CTAS/batch 行为可配置。"""

    def __init__(self, target_exists=False, ctas_ok=True):
        self.target_exists = target_exists
        self.ctas_ok = ctas_ok
        self.executed: list[str] = []
        self.execute_kwargs: list[dict] = []
        self.batch_sqls: list[list[str]] = []

    def health_check(self):
        return SimpleNamespace(success=True, data={"message": "ok"})

    def execute(self, sql, **kwargs):
        self.executed.append(sql)
        self.execute_kwargs.append(kwargs)
        s = sql.strip().lower()
        if s.startswith("select 1 from"):
            if self.target_exists:
                return SimpleNamespace(success=True, data={"rows": [[1]]})
            return SimpleNamespace(
                success=False,
                error="SemanticException [Error 10001]: Table not found 'dws_dept_waybill_daily_di'",
            )
        if s.startswith("create table"):
            if self.ctas_ok:
                return SimpleNamespace(success=True, data={"rows": []})
            return SimpleNamespace(success=False, error="Access Denied: no privilege to create")
        return SimpleNamespace(success=True, data={"rows": []})

    def execute_batch(self, sqls):
        self.batch_sqls.append(list(sqls))
        if self.ctas_ok:
            results = [
                {"success": True, "rows": [[0]], "row_count": 1, "error": "", "time_ms": 5}
                for _ in sqls
            ]
        else:
            results = [
                {
                    "success": False,
                    "rows": [],
                    "row_count": 0,
                    "error": "SemanticException [Error 10001]: Line 5:5 Table not found "
                    "'dws_dept_waybill_daily_di'",
                    "time_ms": 5,
                },
                {
                    "success": False,
                    "rows": [],
                    "row_count": 0,
                    "error": "ParseException in expression specification",
                    "time_ms": 5,
                },
            ]
        passed = sum(1 for r in results if r["success"])
        return SimpleNamespace(
            success=True,
            data={
                "results": results,
                "passed": passed,
                "failed": len(results) - passed,
                "total_time_ms": 10,
            },
        )


def _make_state() -> dict:
    return {
        "target_table": _TARGET,
        "sql_content": _ETL,
        "metadata": {"requirement_name": "greenfield_test"},
        "errors": [],
    }


def _run_auto(state: dict, executor: _FakeExecutor) -> dict:
    from unittest.mock import patch

    with (
        patch("src.aqueduct.tools.registry.get_tool", return_value=executor),
        patch("src.aqueduct.engine.nodes.dqc.save_artifact") as mock_save,
    ):
        _auto_execute_dqc(state, _DQC_SQL)
    saved = {c.args[1]: c.args[2] for c in mock_save.call_args_list}
    return saved


class TestAutoExecuteGreenfield:
    def test_target_exists_runs_direct(self):
        executor = _FakeExecutor(target_exists=True)
        state = _make_state()
        _run_auto(state, executor)

        assert state["dqc_verification_mode"] == "直接执行"
        assert state["dqc_results"][0]["status"] == "PASS"
        # 未做任何临时表操作
        assert not any(s.startswith("create table") for s in executor.executed)
        # 用例原样执行
        assert all("tmp_" not in s for s in executor.batch_sqls[0])

    def test_greenfield_builds_temp_and_rewrites(self):
        executor = _FakeExecutor(target_exists=False, ctas_ok=True)
        state = _make_state()
        _run_auto(state, executor)

        # CTAS 物化（Phase4 SELECT 体）+ 前后 drop 清理
        creates = [s for s in executor.executed if s.lower().startswith("create table")]
        assert len(creates) == 1
        assert creates[0].startswith(
            "create table tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di as"
        )
        assert "dwd_deliver_waybill_info_dtl_di" in creates[0]
        # CTAS 大表物化超 5 分钟默认轮询（生产实证 run12 8800 万行 336.9s 超时）
        # ——CTAS 单独用 120 attempts = 10 分钟（探查通道同款）
        ctas_kwargs = next(
            kw
            for kw, s in zip(executor.execute_kwargs, executor.executed, strict=False)
            if s.lower().startswith("create table")
        )
        assert ctas_kwargs.get("wait_attempts") == 120
        # executed 顺序：probe → drop-before → CTAS → … → drop-after
        assert executor.executed[1].lower().startswith("drop table if exists tmp_")
        assert executor.executed[-1].lower().startswith("drop table if exists tmp_")

        # 用例改指临时表
        assert all(
            "tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di" in s for s in executor.batch_sqls[0]
        )
        assert state["dqc_verification_mode"] == "临时表"
        assert all(m["status"] == "PASS" for m in state["dqc_results"])

    def test_ctas_fails_falls_back_unverified(self):
        executor = _FakeExecutor(target_exists=False, ctas_ok=False)
        state = _make_state()
        _run_auto(state, executor)

        # CTAS 尝试过但失败，用例原样执行（未改指临时表）
        assert all("tmp_" not in s for s in executor.batch_sqls[0])
        assert state["dqc_verification_mode"] == "目标表未建"
        statuses = [m["status"] for m in state["dqc_results"]]
        assert statuses == ["UNVERIFIED", "FAIL"], "目标表未建=UNVERIFIED，真实错误=FAIL"


class TestReportUnverified:
    def test_report_three_way_summary_and_honesty_note(self):
        from src.aqueduct.engine.nodes.dqc import _generate_dqc_execution_report

        merged = [
            {
                "name": "-- [唯一性-主键] 检查",
                "success": True,
                "error": "",
                "time_ms": 5,
                "status": "PASS",
            },
            {
                "name": "-- [边界值-负数] 检查",
                "success": False,
                "error": "Table not found 'dws_dept_waybill_daily_di'",
                "time_ms": 5,
                "status": "UNVERIFIED",
            },
            {
                "name": "-- [波动监控-环比] 检查",
                "success": False,
                "error": "ParseException",
                "time_ms": 5,
                "status": "FAIL",
            },
        ]
        batch = {"passed": 1, "failed": 2, "total_time_ms": 15}
        report = _generate_dqc_execution_report(
            merged,
            batch,
            mode="临时表",
            temp_table="tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di",
        )
        assert "1 PASS / 1 FAIL / 1 UNVERIFIED" in report
        assert "UNVERIFIED（目标表未建，语义未行使）" in report
        assert "tmp_dm_tc_waybillinfo.dws_dept_waybill_daily_di" in report, "诚实性声明含临时表名"
        assert "CTAS" in report

    def test_report_legacy_entries_fallback_to_success_flag(self):
        from src.aqueduct.engine.nodes.dqc import _generate_dqc_execution_report

        merged = [{"name": "-- [唯一性-主键] 检查", "success": True, "error": "", "time_ms": 5}]
        report = _generate_dqc_execution_report(
            merged, {"passed": 1, "failed": 0, "total_time_ms": 5}
        )
        assert "1 PASS / 0 FAIL / 0 UNVERIFIED" in report


class TestDashboardUnverified:
    def test_dashboard_marks_unverified_grey(self):
        from src.aqueduct.engine.nodes.dqc import _generate_quality_dashboard

        state = _make_state()
        state["dqc_results"] = [
            {
                "name": "-- [唯一性-主键重复] 检查主键是否重复",
                "success": True,
                "error": "",
                "time_ms": 5,
                "status": "PASS",
            },
            {
                "name": "-- [边界值-负数] 计数指标无负值",
                "success": False,
                "error": "Table not found 'dws_dept_waybill_daily_di'",
                "time_ms": 5,
                "status": "UNVERIFIED",
            },
        ]
        state["dqc_verification_mode"] = "目标表未建"
        dashboard = _generate_quality_dashboard(state, _DQC_SQL)
        assert "未验证" in dashboard
        assert "目标表未建" in dashboard


class TestExecutionReportNoteCompression:
    """P1（2026-11-16 用户实跑实录）：DQC 执行报告备注列塞满平台原始 error。

    用户实录：备注列 3000+ 字符 Java 堆栈（Could not find status of job
    全栈轨迹）塞进 Markdown 表格单元格，不可读。修法 = 失败原因压缩：
    只保留业务可读首行（message 的首个关键句），剥离 Java 堆栈/JSON 结构；
    报告尾部加「失败用例详情」节保留完整错误供排查（信息不丢，只挪位置）。
    """

    RAW_ERROR = (
        "任务执行失败: {'resultId': 'd632a74b', 'log': ['INFO : Stage-3 map = 100%', "
        "\"ERROR : Ended Job = job_xxx with exception 'java.io.IOException("
        "Could not find status of job:job_xxx)'\", "
        "'java.io.IOException: Could not find status of job:job_xxx', "
        "'\tat org.apache.hadoop.hive.ql.exec.mr.HadoopJobExecHelper.progress("
        "HadoopJobExecHelper.java:298)', '\tat org.apache.hadoop.hive.ql.Driver.run("
        "Driver.java:1182)'], 'isFinish': True, "
        "'message': 'Error while processing statement: FAILED: Execution Error, "
        "return code 1 from org.apache.hadoop.hive.ql.exec.mr.MapRedTask. "
        "Could not find status of job:job_xxx', 'isSuccess': False}"
    )

    def _report(self, error: str) -> str:
        from src.aqueduct.engine.nodes.dqc import _generate_dqc_execution_report

        merged = [
            {
                "name": "波动监控-网点数环比",
                "success": False,
                "time_ms": 159665,
                "error": error,
                "status": "FAIL",
            }
        ]
        return _generate_dqc_execution_report(merged, {"total_time_ms": 160000})

    def test_note_cell_is_compressed(self):
        """备注单元格不含堆栈/制表符——压缩为业务可读摘要（规则库命中则翻译）。"""
        report = self._report(self.RAW_ERROR)
        row = next(ln for ln in report.splitlines() if "波动监控-网点数环比" in ln)
        assert "at org.apache" not in row, "堆栈帧不得进表格单元格"
        assert "\t" not in row, "制表符不得进表格单元格（破坏 Markdown 表格）"
        assert "resultId" not in row and "'log'" not in row, "原始 dict 结构不进单元格"
        # 该形态命中规则库（YARN 瞬时故障）——输出业务可读建议而非堆栈原文
        assert "YARN" in row or "重跑" in row, "根因被翻译成业务语言+处置建议"

    def test_full_error_preserved_in_detail_section(self):
        """完整错误挪到报告尾部详情节——信息不丢只挪位置。"""
        report = self._report(self.RAW_ERROR)
        assert "失败用例详情" in report
        assert "HadoopJobExecHelper" in report, "完整堆栈在详情节可查"

    def test_pass_case_no_note_noise(self):
        """PASS 用例备注列保持空。"""
        from src.aqueduct.engine.nodes.dqc import _generate_dqc_execution_report

        merged = [{"name": "用例A", "success": True, "time_ms": 100, "error": "", "status": "PASS"}]
        report = _generate_dqc_execution_report(merged, {"total_time_ms": 100})
        row = next(ln for ln in report.splitlines() if "用例A" in ln)
        assert row.rstrip().endswith("| |") or row.rstrip().endswith("|  |")


class TestDashboardGateVsMonitorClassification:
    """质量仪表盘补全（TODO 256 剩余两项）：硬门禁/监控分类表 + 告警升级路径。

    现状：接入调度说明有硬门禁/监控两分类的一句话，但缺 ①逐类别归类表
    （唯一性/反证/一致性/边界=硬门禁，波动=监控——skill 蓝本口径）
    ②告警升级路径（告警→值班→升级条件）。
    """

    def test_dashboard_has_gate_vs_monitor_table(self):
        """逐类别「硬门禁 or 监控」归类表在场。"""
        from src.aqueduct.engine.nodes.dqc import _generate_quality_dashboard

        state = _make_state()
        dashboard = _generate_quality_dashboard(state, _DQC_SQL)
        assert "硬门禁" in dashboard
        assert "监控" in dashboard
        # 逐类别归类：四大确定性类别=硬门禁，波动=监控
        assert "唯一性" in dashboard and "波动" in dashboard

    def test_dashboard_has_alert_escalation_path(self):
        """告警升级路径节在场（告警→处置→升级条件）。"""
        from src.aqueduct.engine.nodes.dqc import _generate_quality_dashboard

        state = _make_state()
        dashboard = _generate_quality_dashboard(state, _DQC_SQL)
        assert "告警升级" in dashboard, "缺告警升级路径节"
        assert "升级" in dashboard

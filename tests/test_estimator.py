"""EstimatorTool 误报修复单元测试。

2026-10-15 实录（同需求受控对比）：真实 3 源表 SQL 被报"来源表 30 张"
（RE_TABLE_NAME 把 alias.column 配对当表名），full outer join + inner join
链被报"JOIN 多于 ON 疑似笛卡尔积"（全局裸计数，未感知 join 变体与注释）。
误报的成本预警比没有更糟。
"""

from __future__ import annotations

import pytest

from src.aqueduct.tools.estimator import CostEstimator


@pytest.fixture()
def write_sql(tmp_path):
    def _write(content: str):
        f = tmp_path / "Phase4-t.sql"
        f.write_text(content, encoding="utf-8")
        return CostEstimator(f)

    return _write


class TestExtractTables:
    def test_alias_column_pairs_not_counted(self, write_sql):
        est = write_sql(
            """
            insert overwrite table dm.target partition (inc_day='${bizdate}')
            select t.dept_code, w.guid, d.dept_name
            from dm.a t
            left join dm.b w on t.id = w.id
            left join dim.c d on t.dept_code = d.dept_code
            where t.inc_day = '${bizdate}'
            """
        )
        est.load_sql()
        est.extract_tables()
        # 修复前：t.dept_code/w.guid/d.dept_name 等 alias.column 全被当表 → 30 张
        assert sorted(est.tables) == ["dim.c", "dm.a", "dm.b"]

    def test_case_insensitive_dedup(self, write_sql):
        est = write_sql(
            "select * from DM.A t where t.inc_day='1' and exists (select 1 from dm.a s where s.inc_day='1')"
        )
        est.load_sql()
        est.extract_tables()
        assert est.tables == ["DM.A"]

    def test_comments_and_strings_not_counted(self, write_sql):
        est = write_sql(
            """
            -- 参考: ods.raw.user_log 不在本任务范围
            select 'x.y' as tag, t.*
            from dm.a t
            where t.inc_day='1'
            """
        )
        est.load_sql()
        est.extract_tables()
        assert est.tables == ["dm.a"]

    def test_subquery_is_not_a_table(self, write_sql):
        est = write_sql(
            """
            select t.a from (select a from dm.a where inc_day='1') t where t.a is not null
            """
        )
        est.load_sql()
        est.extract_tables()
        assert est.tables == ["dm.a"]


class TestCartesianRisk:
    def test_full_outer_join_chain_no_false_positive(self, write_sql):
        est = write_sql(
            """
            select coalesce(a.k, b.k) as k
            from (select k from dm.a where inc_day='1') a
            full outer join (select k from dm.b where inc_day='1') b on a.k = b.k
            left join (select k from dim.c where inc_day='1') c on coalesce(a.k, b.k) = c.k
            """
        )
        est.load_sql()
        est.check_risks()
        assert not any("笛卡尔积" in r for r in est.risks)

    def test_join_without_on_flagged(self, write_sql):
        est = write_sql(
            """
            select t.a, w.b from dm.a t
            inner join dm.b w
            where t.inc_day='1'
            """
        )
        est.load_sql()
        est.check_risks()
        assert any("笛卡尔积" in r for r in est.risks)

    def test_join_mentioned_in_comment_ignored(self, write_sql):
        est = write_sql(
            """
            -- 历史版本曾 join dm.old on old.id 未走索引
            select t.a from dm.a t where t.inc_day='1'
            """
        )
        est.load_sql()
        est.check_risks()
        assert not any("笛卡尔积" in r for r in est.risks)


class TestReportCount:
    def test_report_shows_real_table_count(self, write_sql):
        est = write_sql(
            """
            select t.dept_code, w.guid
            from dm.a t left join dm.b w on t.id = w.id
            where t.inc_day='1'
            """
        )
        est.load_sql()
        est.extract_tables()
        est.check_risks()
        report = est.generate_report()
        assert "来源表数量**: 2" in report


class TestReportFormat:
    """成本预警格式对齐 skill 深度（2026-10-22 对比：CLI 全是三行结论，
    skill 版有逐表扫描量表/计算特征/建议节）——H1 标题 + 逐风险处理建议。"""

    def test_report_starts_with_h1(self, write_sql):
        est = write_sql("select t.a from dm.a t where t.inc_day='1'")
        est.load_sql()
        est.check_risks()
        assert est.generate_report().startswith("# 资源成本预警")

    def test_each_risk_has_suggestion(self, write_sql):
        """有风险时给「处理建议」节：分区缺失/笛卡尔积各有对应建议。"""
        est = write_sql(
            """
            select t.a, w.b from dm.a t
            inner join dm.b w
            """
        )
        est.load_sql()
        est.check_risks()
        report = est.generate_report()
        assert "### 处理建议" in report
        assert any("分区" in line for line in report.splitlines())  # 分区谓词建议
        assert any("ON" in line for line in report.splitlines())  # 笛卡尔积建议

    def test_no_risk_no_suggestion_section(self, write_sql):
        est = write_sql(
            "select t.a from dm.a t where t.inc_day='1' and t.b = (select 1)"
        )
        est.load_sql()
        est.check_risks()
        report = est.generate_report()
        assert "### 处理建议" not in report
        assert "未检测到显著性能风险" in report


class TestScanVolumeSection:
    """Phase 4 成本预警拼装：探查 profiles 的逐表行数进「逐表扫描量」节
    （skill 蓝本：40,482,023 级别的量级感知是成本预警的核心价值）。"""

    def test_appends_table_with_rows(self):
        from src.aqueduct.engine.nodes.sql import _append_scan_volume_section

        profiles = {
            "dm.a": "表: dm.a（探查分区 20261022，以下为平台实测数据）\n行数: 40482023"
        }
        report = _append_scan_volume_section("# 资源成本预警", profiles)
        assert "逐表扫描量" in report
        assert "dm.a" in report
        assert "20261022" in report
        assert "40,482,023" in report

    def test_timeout_probe_marks_dash(self):
        from src.aqueduct.engine.nodes.sql import _append_scan_volume_section

        profiles = {
            "dm.b": "表: dm.b\n数据探查: 探查超时（10 分钟未返回，MR 慢队列）"
            "——超时未探查，枚举/画像值未实测，禁止作为已验证口径"
        }
        report = _append_scan_volume_section("# 资源成本预警", profiles)
        assert "dm.b" in report
        assert "探查超时" in report

    def test_no_rows_line_shows_dash(self):
        from src.aqueduct.engine.nodes.sql import _append_scan_volume_section

        profiles = {"dm.c": "表: dm.c（探查分区 20261022）\n行数: 探查失败"}
        report = _append_scan_volume_section("# 资源成本预警", profiles)
        assert "dm.c" in report
        assert "探查失败" in report

    def test_no_profiles_unchanged(self):
        from src.aqueduct.engine.nodes.sql import _append_scan_volume_section

        assert _append_scan_volume_section("# 资源成本预警", {}) == "# 资源成本预警"

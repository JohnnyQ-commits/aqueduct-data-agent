"""Phase5 质量仪表盘测试（2026-10-22 对比实录：skill 有、CLI 缺的产物）。

skill 蓝本价值：类别分组概览表 + 执行状态 + 门禁/监控分类 + 调度接入
说明——CLI 只有执行结果表，用例的监控语义（哪些是硬门禁、怎么接调度）
全部不可见。仪表盘从既有结构化数据本地拼装（用例名解析 + dqc_results），
零 LLM 调用。
"""

from __future__ import annotations

from unittest.mock import patch

from src.aqueduct.engine.nodes.dqc import (
    _generate_quality_dashboard,
    node_dqc,
)

DQC_SQL = """-- [唯一性-分区唯一] 当日分区不应出现重复行
select count(1) as cnt from dm.t where inc_day = '${bizdate}' having count(1) > 1;
;
-- 预期: 0 行
-- [唯一性-核心指标非空] 核心指标不应为 NULL
select count(1) as cnt from dm.t where inc_day = '${bizdate}' and gmv is null;
;
-- 预期: 0 行
-- [业务反证-GMV非负] GMV 不应为负
select count(1) as cnt from dm.t where inc_day = '${bizdate}' and gmv < 0;
;
-- 预期: 0 行
"""


def _make_state(tmp_path, dqc_results=None, skipped=None, reason=""):
    state = {
        "metadata": {"requirement_name": "t", "output_dir": str(tmp_path / "out")},
        "dqc_sql_placeholder": True,
    }
    if dqc_results is not None:
        state["dqc_results"] = dqc_results
    if skipped is not None:
        state["dqc_execution_skipped"] = skipped
        state["dqc_execution_reason"] = reason
    return state


class TestDashboardAssembly:
    def test_overview_table_groups_by_category(self, tmp_path):
        state = _make_state(tmp_path, dqc_results=[])
        md = _generate_quality_dashboard(state, DQC_SQL)
        assert "# 质量仪表盘" in md
        assert "## 仪表盘概览" in md
        assert "| # | 类别 | 用例 |" in md
        assert "唯一性" in md
        assert "业务反证" in md
        assert "分区唯一" in md
        assert "GMV非负" in md

    def test_status_from_execution_results(self, tmp_path):
        results = [
            {
                "name": "-- [唯一性-分区唯一] 当日分区不应出现重复行",
                "success": True,
                "time_ms": 120,
            },
            {
                "name": "-- [唯一性-核心指标非空] 核心指标不应为 NULL",
                "success": False,
                "error": "调用过于频繁",
                "time_ms": 0,
            },
        ]
        state = _make_state(tmp_path, dqc_results=results)
        md = _generate_quality_dashboard(state, DQC_SQL)
        assert "🟢" in md
        assert "🔴" in md
        assert "调用过于频繁" in md

    def test_skipped_execution_marks_pending(self, tmp_path):
        state = _make_state(tmp_path, skipped=True, reason="平台不可达")
        md = _generate_quality_dashboard(state, DQC_SQL)
        assert "未执行" in md
        assert "平台不可达" in md
        assert "⚪" in md

    def test_category_summary(self, tmp_path):
        state = _make_state(tmp_path, dqc_results=[])
        md = _generate_quality_dashboard(state, DQC_SQL)
        assert "## 类别汇总" in md
        assert "| 唯一性 | 2 |" in md
        assert "| 业务反证 | 1 |" in md

    def test_scheduling_notes(self, tmp_path):
        state = _make_state(tmp_path, dqc_results=[])
        md = _generate_quality_dashboard(state, DQC_SQL)
        assert "接入调度" in md
        assert "${bizdate}" in md
        assert "硬门禁" in md


class TestNodeWiring:
    def test_node_saves_dashboard_artifact(self, tmp_path):
        state = _make_state(tmp_path)
        with (
            patch("src.aqueduct.engine.nodes.dqc.take_speculative_dqc", return_value=None),
            patch(
                "src.aqueduct.engine.nodes.dqc._generate_dqc_split",
                return_value=f"```sql\n{DQC_SQL}\n```",
            ),
            patch("src.aqueduct.engine.nodes.dqc._auto_execute_dqc") as mock_exec,
            patch("src.aqueduct.engine.nodes.dqc.extract_sql_block", return_value=DQC_SQL),
        ):
            node_dqc(state)
        out = tmp_path / "out" / "Phase5-质量仪表盘.md"
        assert out.exists(), "node_dqc 应落盘质量仪表盘"
        assert mock_exec.called
        md = out.read_text(encoding="utf-8")
        assert "## 仪表盘概览" in md

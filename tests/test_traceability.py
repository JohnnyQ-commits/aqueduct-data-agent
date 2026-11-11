"""缺陷溯源链测试（立项 B）。

"错在哪一步"的结构化回答：审查发现（Critical/Warning）的锚点（表名/
字段名 token）机械匹配各 Phase 产物文本，标注「锚点最早出现于 Phase X」
——纯事实陈述（产物接触过该实体的最早时点），归因解读留给人工/评分卡
读者。零 LLM、零平台、密封可测。

锚点提取复用 review.py 的 _IDENT_RE + _IDENT_STOPLIST 同款纪律；
Phase 文本源 = state 既有键（requirement/requirement_summary/
design_scheme/ddl_content/sql_content），顺序即管道时序。
"""

from __future__ import annotations

import src.aqueduct.evals as evals_mod
from src.aqueduct.engine.traceability import trace_findings


def _state() -> dict:
    return {
        "requirement": "统计各仓库库存周转，源表 dwd_inventory_snapshot_di",
        "requirement_summary": "## 需求理解\n主表 dwd_inventory_snapshot_di，指标 turnover_days",
        "design_scheme": (
            "## 设计方案\n字段映射：| daily_outbound | dwd_stock_movement_di.quantity | SUM |\n"
            "turnover_days = 7 / outbound_7d_avg（设计方案口径原文）"
        ),
        "ddl_content": "create table dws_inventory_turnover_di (daily_outbound bigint, turnover_days decimal)",
        "sql_content": (
            "insert overwrite table dws_inventory_turnover_di select daily_outbound, "
            "case when outbound_7d_avg = 0 then null else 7 / outbound_7d_avg end as turnover_days "
            "from dwd_stock_movement_di"
        ),
    }


class TestTraceFindings:
    def test_design_root_cause_flagged(self):
        """设计侧自生实体（outbound_7d_avg 只在设计/SQL 出现）→ earliest=Phase2。"""
        state = _state()
        findings = [
            {
                "severity": "Critical",
                "message": "[对齐] outbound_7d_avg 除零保护与设计方案不一致",
            }
        ]
        traced = trace_findings(findings, state)
        assert traced[0]["trace"]["earliest_phase"] == "Phase2"
        # 证据矩阵：Phase2 起各产物都接触过
        ev = traced[0]["trace"]["evidence"]
        assert ev["Phase2"] >= 1 and ev["Phase4"] >= 1

    def test_sql_only_defect_flagged(self):
        """SQL 侧自生实体（derived_col_x 只在 SQL）→ earliest=Phase4。"""
        state = _state()
        state["sql_content"] = (
            "insert overwrite table dws_inventory_turnover_di "
            "select daily_outbound, case when outbound_7d_avg = 0 then null else 7/outbound_7d_avg end as turnover_days "
            "from tmp_derived_outbound_7d"
        )
        findings = [
            {"severity": "Critical", "message": "tmp_derived_outbound_7d 未注册（清单外表）"}
        ]
        traced = trace_findings(findings, state)
        assert traced[0]["trace"]["earliest_phase"] == "Phase4"

    def test_requirement_named_table_earliest(self):
        """锚点是需求点名的表 → earliest=需求（环境/元数据侧形态）。"""
        state = _state()
        findings = [{"severity": "Critical", "message": "dwd_inventory_snapshot_di 未带分区过滤"}]
        traced = trace_findings(findings, state)
        assert traced[0]["trace"]["earliest_phase"] == "需求"

    def test_dotted_table_name_extracted(self):
        """库限定表名（db.tbl）整名提取匹配，不被 snake 停用词切碎。"""
        state = _state()
        state["design_scheme"] = "主表 dw_demo.dwd_inventory_snapshot_di 取数"
        findings = [
            {"severity": "Warning", "message": "dw_demo.dwd_inventory_snapshot_di 分区过滤缺失"}
        ]
        traced = trace_findings(findings, state)
        assert traced[0]["trace"]["earliest_phase"] == "Phase2"

    def test_no_anchor_match_reports_none(self):
        """锚点在所有产物都不出现（纯审查幻觉/表述漂移）→ earliest=None。"""
        state = _state()
        findings = [{"severity": "Critical", "message": "zombie_column_xyz 缺失"}]
        traced = trace_findings(findings, state)
        assert traced[0]["trace"]["earliest_phase"] is None

    def test_short_bare_words_not_anchors(self):
        """短裸词（qty/total 类）不收为锚点——歧义大防误归因。"""
        from src.aqueduct.engine.traceability import _extract_anchors

        assert _extract_anchors("sum(qty) 除法未判零") == []
        assert _extract_anchors("turnover_days 口径") == ["turnover_days"]

    def test_findings_without_message_pass_through(self):
        """无 message 的发现不炸，trace 全空。"""
        traced = trace_findings([{"severity": "Critical"}], _state())
        assert traced[0]["trace"]["earliest_phase"] is None
        assert traced[0]["trace"]["anchors"] == []

    def test_original_keys_preserved(self):
        """溯源不覆盖原字段（severity/message 原样保留）。"""
        findings = [{"severity": "Warning", "message": "sum(qty) 未判零", "dimension": "逻辑"}]
        traced = trace_findings(findings, _state())
        assert traced[0]["severity"] == "Warning"
        assert traced[0]["dimension"] == "逻辑"
        assert "sum(qty)" in traced[0]["message"]


class TestScorecardTraceColumn:
    """评分卡按用例渲染溯源表（立项 B 验收：评分卡回答"错在哪个 Phase"）。"""

    def _score(self, tmp_path, state):
        case = evals_mod.EvalCase(
            name="trace_demo",
            requirement="cases/demo.md",
            required_artifacts=["Phase2-设计方案.md"],
            required_keywords={},
        )
        out = tmp_path / "out"
        out.mkdir()
        (out / "Phase2-设计方案.md").write_text(
            "# 设计\n\n| 目标字段 | 源字段 | 转换逻辑 |\n|---|---|---|\n| a | b | c |\n\n"
            "取数：inc_day 分区，数据来源 dwd.t。\n决策点：粒度待确认。\n",
            encoding="utf-8",
        )
        return evals_mod.score_case(case, out, state)

    def test_score_attaches_findings_trace(self, tmp_path):
        state = {
            "errors": [],
            "requirement": "需求 dwd_a_source_table",
            "requirement_summary": "主表 dwd_a_source_table",
            "design_scheme": "取自 dwd_a_source_table",
            "ddl_content": "create table t (a string)",
            "sql_content": "select new_metric_col from tmp_only_in_sql",
            "_review_issues": [
                {"severity": "Critical", "message": "tmp_only_in_sql 未注册"},
            ],
        }
        score = self._score(tmp_path, state)
        assert score.findings_trace
        assert score.findings_trace[0]["earliest_phase"] == "Phase4"

    def test_scorecard_renders_trace_table(self, tmp_path):
        state = {
            "errors": [],
            "requirement": "需求 dwd_a_source_table",
            "requirement_summary": "主表 dwd_a_source_table",
            "design_scheme": "取自 dwd_a_source_table",
            "ddl_content": "",
            "sql_content": "select new_metric_col from tmp_only_in_sql",
            "_review_issues": [
                {"severity": "Critical", "message": "tmp_only_in_sql 未注册"},
                {"severity": "Warning", "message": "dwd_a_source_table 分区过滤缺失"},
            ],
        }
        score = self._score(tmp_path, state)
        card = evals_mod.render_scorecard([score], "2026-11-10")
        assert "最早出现" in card
        assert "Phase4" in card
        assert "需求" in card  # dwd_a_source_table 最早在需求文档

    def test_no_findings_no_trace_table(self, tmp_path):
        state = {"errors": [], "_review_issues": []}
        score = self._score(tmp_path, state)
        card = evals_mod.render_scorecard([score], "2026-11-10")
        assert "最早出现" not in card

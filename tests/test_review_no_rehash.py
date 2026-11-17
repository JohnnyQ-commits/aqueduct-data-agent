"""审查翻旧账防护测试（P1，ui-checklist-demo5 实录）。

死循环形态：轨迹 15→12→1→2→2——SQL 按上轮审查建议删了维表 JOIN，
下轮审查又拿设计方案原文判 Critical（设计方案要求 LEFT JOIN），
修复环在「设计方案」与「审查意见」两个权威之间来回横跳修不动。

防护设计（对齐"查实质"哲学——给审查上下文而非机械放行）：
- 修复环写回时记录采纳清单 state["_adopted_fixes"]（本轮被修复消化的
  审查发现摘要）
- 审查 prompt 注入 $adopted_fixes + 纪律：已采纳的差异不是缺陷不得翻
  旧账；若该修改引入新问题，按新问题报
"""

from __future__ import annotations

from unittest.mock import patch

from src.aqueduct.engine.nodes.helpers import build_sql_fix_prompt
from src.aqueduct.engine.nodes.review import _build_dimension_prompt


class TestAdoptedFixesRecording:
    """修复环侧：采纳清单记录。"""

    def test_record_adopted_fixes_appends(self):
        from src.aqueduct.core import _record_adopted_fixes

        state = {"_adopted_fixes": ["上轮: 删除维表 JOIN（审查建议）"]}
        _record_adopted_fixes(
            state,
            [
                {"severity": "Critical", "message": "维表 LEFT JOIN 与设计方案矛盾，建议移除"},
                {"severity": "Warning", "message": "嵌套超层"},
            ],
        )
        # 预置 1 条保留 + 新采纳 2 条（全部发现均记录，不分级过滤——
        # Warning 也可能是修复模型该知悉的历史建议）
        assert len(state["_adopted_fixes"]) == 3
        assert any("维表 LEFT JOIN" in f for f in state["_adopted_fixes"])

    def test_record_dedup_and_cap(self):
        from src.aqueduct.core import _record_adopted_fixes

        state = {"_adopted_fixes": []}
        msg = {"severity": "Critical", "message": "同一发现" * 20}
        _record_adopted_fixes(state, [msg])
        _record_adopted_fixes(state, [msg])  # 同一发现重复不重复记
        assert len(state["_adopted_fixes"]) == 1
        assert len(state["_adopted_fixes"][0]) <= 120, "单条摘要截断防 prompt 膨胀"


class TestReviewPromptCarriesAdoptedFixes:
    """审查侧：维度 prompt 注入采纳清单。"""

    def test_dimension_prompt_includes_adopted(self):
        state = {
            "requirement_summary": "需求",
            "sql_content": "select 1",
            "domain_context": "",
            "validation_result": {},
            "design_scheme": "方案",
            "ddl_content": "",
            "_adopted_fixes": ["已按上轮审查建议移除维表 JOIN（设计方案 1.2 与审查意见冲突）"],
        }
        dim = {"name": "需求与设计对齐", "focus": "对齐检查", "example": ""}
        with patch("src.aqueduct.engine.nodes.review.get_skill") as mock_skill:
            mock_skill.return_value.execute.return_value = type(
                "R", (), {"success": True, "data": {"prompt": "p"}, "error": ""}
            )()
            _build_dimension_prompt(state, dim)

        inp = mock_skill.return_value.execute.call_args[0][0].input
        assert "已按上轮审查建议移除维表" in inp["adopted_fixes"]

    def test_dimension_prompt_empty_adopted_placeholder(self):
        state = {
            "requirement_summary": "需求",
            "sql_content": "select 1",
            "domain_context": "",
            "validation_result": {},
            "design_scheme": "方案",
            "ddl_content": "",
        }
        dim = {"name": "逻辑正确性", "focus": "x", "example": ""}
        with patch("src.aqueduct.engine.nodes.review.get_skill") as mock_skill:
            mock_skill.return_value.execute.return_value = type(
                "R", (), {"success": True, "data": {"prompt": "p"}, "error": ""}
            )()
            _build_dimension_prompt(state, dim)

        inp = mock_skill.return_value.execute.call_args[0][0].input
        assert inp["adopted_fixes"]  # 占位文本在场（非空串）


class TestFixPromptMarksAdopted:
    """修复 prompt 侧：issues_formatted 带上轮采纳上下文（防修复模型重复横跳）。"""

    def test_fix_prompt_notes_prior_adoption(self):
        prompt = build_sql_fix_prompt(
            "select 1",
            "- [Critical] 维表 JOIN 与设计方案矛盾",
            ddl_content="",
            adopted_fixes=["已按上轮审查建议移除维表 JOIN"],
        )
        assert "上轮已采纳" in prompt
        assert "移除维表 JOIN" in prompt

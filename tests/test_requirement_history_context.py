"""P1-2 需求字段语义勘误 — 历史交付物兜底检索 + 模板勘误节 + 契约门禁对齐。

guid 案（run 10b vs skill 对比实录）：CLI 探查了 guid distinct/空值（信息全有）
但没质疑需求字面「收件量=COUNT(DISTINCT guid)（guid=运单号）」，全程 guid 去重；
skill 的勘误关键 = 命中了历史项目的字段语义沉淀。修复两层：
①domain_context 为空时按源表名检索 output/ 历史交付物，注入 Phase 1 参考
②requirement_and_design 模板加「字段语义勘误」节，契约门禁同步对齐
"""

from __future__ import annotations

from unittest.mock import patch

# ---------------------------------------------------------------------------
# ① 历史交付物兜底检索（_recall_history_context）
# ---------------------------------------------------------------------------


class TestRecallHistoryContext:
    def test_doc_hits_included(self, tmp_path):
        """知识文档命中：路径 + 命中行注入参考文本（skill 勘误的命中形态）。"""
        from src.aqueduct.engine.nodes.requirement import _recall_history_context

        note = tmp_path / "knowledge" / "fields.md"
        note.parent.mkdir()
        note.write_text(
            "# 字段勘误沉淀\n\n"
            "- dwd_pickup_waybill_info_dtl_di 的 guid 系 AOI 长编码非运单号，"
            "运单标识是 waybill_no\n",
            encoding="utf-8",
        )

        ctx = _recall_history_context(["dwd_pickup_waybill_info_dtl_di"], project_root=tmp_path)

        assert "knowledge/fields.md" in ctx.replace("\\", "/")
        assert "waybill_no" in ctx

    def test_sql_and_domain_hits_included(self, tmp_path):
        """交付 SQL 与语义模型命中同样注入（分类标记可读）。"""
        from src.aqueduct.engine.nodes.requirement import _recall_history_context

        sql = tmp_path / "output" / "run1" / "Phase4-etl.sql"
        sql.parent.mkdir(parents=True)
        sql.write_text(
            "insert overwrite table dwd_pickup_waybill_info_dtl_di\nselect 1;\n",
            encoding="utf-8",
        )
        domain = tmp_path / "knowledge" / "domains" / "pickup.json"
        domain.parent.mkdir(parents=True)
        domain.write_text('{"tables": ["dwd_pickup_waybill_info_dtl_di"]}', encoding="utf-8")

        ctx = _recall_history_context(["dwd_pickup_waybill_info_dtl_di"], project_root=tmp_path)

        assert "Phase4-etl.sql" in ctx
        assert "pickup.json" in ctx

    def test_no_hits_returns_empty(self, tmp_path):
        from src.aqueduct.engine.nodes.requirement import _recall_history_context

        assert _recall_history_context(["dwd.some_table"], project_root=tmp_path) == ""

    def test_no_tables_returns_empty(self, tmp_path):
        from src.aqueduct.engine.nodes.requirement import _recall_history_context

        assert _recall_history_context([], project_root=tmp_path) == ""


# ---------------------------------------------------------------------------
# ② 节点接线：domain_context 为空才检索，结果进 SkillContext 注入模板
# ---------------------------------------------------------------------------


def _run_requirement(state, history_ctx: str, domain_ctx: str):
    """跑 node_requirement，捕获 SkillContext.input 与 _recall_history_context 调用。"""
    from src.aqueduct.engine.nodes.requirement import node_requirement

    captured: dict = {}
    saved: dict[str, str] = {}

    def fake_recall(tables, project_root=None):
        captured["tables"] = tables
        return history_ctx

    def fake_domain_recall(state):
        if domain_ctx:
            state["domain_context"] = domain_ctx

    def fake_llm(state, task_type, prompt):
        return (
            "## 需求理解摘要\n\n| 目标表 | dm.t |\n\n### 待确认问题\n无\n\n"
            "## 设计方案\n\n### 取数逻辑\nx（inc_day 分区过滤）\n\n### 字段映射\n| 目标字段 | 源字段 | 转换逻辑 |\n\n"
            "### 上下游依赖\nx（更新策略待确认）\n"
        )

    def fake_save(st, filename, content):
        saved[filename] = content
        return filename

    class _R:
        success = True
        data = {"prompt": "p"}
        error = ""

    with (
        patch(
            "src.aqueduct.engine.nodes.requirement._recall_domain_knowledge",
            side_effect=fake_domain_recall,
        ),
        patch("src.aqueduct.engine.nodes.requirement._query_table_schemas", return_value={}),
        patch("src.aqueduct.engine.nodes.requirement._profile_source_tables", return_value={}),
        patch(
            "src.aqueduct.engine.nodes.requirement._recall_history_context",
            side_effect=fake_recall,
        ),
        patch("src.aqueduct.engine.nodes.requirement.get_skill") as mock_skill,
        patch("src.aqueduct.engine.nodes.requirement.call_llm", side_effect=fake_llm),
        patch("src.aqueduct.engine.nodes.requirement.save_artifact", side_effect=fake_save),
    ):
        mock_skill.return_value.execute.return_value = _R()
        node_requirement(state)
        captured["input"] = mock_skill.return_value.execute.call_args.args[0].input

    return captured


class TestNodeHistoryWiring:
    def test_history_injected_when_domain_empty(self):
        """domain_context 为空 → 按需求源表检索历史沉淀，注入 skill 输入。"""
        state = {
            "requirement": "统计每日各网点收派件量，来源 dm_tc_waybillinfo.dwd_pickup_waybill_info_dtl_di",
            "metadata": {"requirement_name": "hist_wiring_test"},
            "errors": [],
            "artifacts": [],
        }
        captured = _run_requirement(state, history_ctx="历史勘误参考", domain_ctx="")

        assert captured["tables"] == ["dm_tc_waybillinfo.dwd_pickup_waybill_info_dtl_di"]
        assert captured["input"]["history_context"] == "历史勘误参考"
        assert state["history_context"] == "历史勘误参考"

    def test_history_skipped_when_domain_present(self):
        """domain_context 已命中语义库 → 不再检索历史交付物（语义库优先）。"""
        state = {
            "requirement": "统计每日各网点收派件量，来源 dm_tc_waybillinfo.dwd_pickup_waybill_info_dtl_di",
            "metadata": {"requirement_name": "hist_wiring_test"},
            "errors": [],
            "artifacts": [],
        }
        captured = _run_requirement(state, history_ctx="不应被用", domain_ctx="语义库上下文")

        assert captured["input"]["history_context"] == ""


# ---------------------------------------------------------------------------
# ③ 模板勘误节 + skill 渲染 + 契约门禁对齐
# ---------------------------------------------------------------------------


class TestTemplateErratumSection:
    def test_template_has_erratum_section_and_step(self):
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "requirement_and_design.tpl.md").read_text(
            encoding="utf-8"
        )

        assert "$history_context" in tpl
        assert "字段语义勘误" in tpl
        assert "核实需求字段语义" in tpl

    def test_skill_renders_history_context(self):
        from src.aqueduct.skills.base import SkillContext
        from src.aqueduct.skills.requirement_and_design import RequirementAndDesignSkill

        skill = RequirementAndDesignSkill()
        state = {"requirement": "统计每日各城市订单数量", "history_context": "历史勘误参考文本"}
        result = skill.execute(SkillContext(input={}, state=state))
        assert result.success
        assert "历史勘误参考文本" in result.data["prompt"]

    def test_skill_renders_placeholder_when_no_history(self):
        from src.aqueduct.skills.base import SkillContext
        from src.aqueduct.skills.requirement_and_design import RequirementAndDesignSkill

        skill = RequirementAndDesignSkill()
        state = {"requirement": "统计每日各城市订单数量"}
        result = skill.execute(SkillContext(input={}, state=state))
        assert "无历史命中" in result.data["prompt"]

    def test_contract_requires_erratum_section(self):
        """契约门禁与模板对齐：Phase1 摘要必须有「字段语义勘误」章节规则。"""
        from src.aqueduct.engine.contract import CONTRACTS

        labels = [r.label for r in CONTRACTS["Phase1-需求理解摘要.md"]]
        assert "字段语义勘误" in labels

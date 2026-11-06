"""P1 喂料测试 — 探查实证（table_profiles）注入 design_ddl / sql_develop 生成节点。

去模板化 P1：table_profiles（Phase 1 确定性实查：行数/枚举/唯一性等实测）
此前只喂 requirement_and_design，Phase 2（design_ddl）与 Phase 4（sql_gen）
拿不到——设计文档的口径只能靠猜，SQL 的量级感知为零。本文件锁定：
- skill 层：design_ddl / sql_develop 渲染 $table_profiles（含实证文本），
  无探查时如实标注"未探查"（禁冒充实测）
- 节点层：node_design / node_sql 把 state["table_profiles"] 装进 SkillContext.input
镜像 requirement_and_design 的既有喂料模式（test_requirement_profile.py）。
"""

from __future__ import annotations

from unittest.mock import patch

from src.aqueduct.skills.base import SkillContext, SkillResult

PROFILE_TEXT = (
    "表: dwd.order_detail（探查分区 20261026，行数: 88000000）\n- status: 枚举=['1','2','3']"
)


class TestDesignDdlSkillFeed:
    def test_design_ddl_renders_table_profiles(self):
        from src.aqueduct.skills.design_ddl import DesignDDLSkill

        skill = DesignDDLSkill()
        ctx = SkillContext(
            input={
                "requirement_doc": "统计每日各城市订单数量",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        prompt = result.data["prompt"]
        assert "行数: 88000000" in prompt
        assert "枚举=['1','2','3']" in prompt

    def test_design_ddl_profiles_from_state(self):
        from src.aqueduct.skills.design_ddl import DesignDDLSkill

        skill = DesignDDLSkill()
        ctx = SkillContext(
            input={"requirement_doc": "统计每日各城市订单数量", "domain_context": ""},
            state={"table_profiles": {"dwd.order_detail": PROFILE_TEXT}},
        )
        result = skill.execute(ctx)
        assert result.success
        assert "行数: 88000000" in result.data["prompt"]

    def test_design_ddl_without_profiles_placeholder(self):
        """无探查（离线/失败）时如实标注，不冒充实测。"""
        from src.aqueduct.skills.design_ddl import DesignDDLSkill

        skill = DesignDDLSkill()
        ctx = SkillContext(
            input={"requirement_doc": "统计每日各城市订单数量", "domain_context": ""},
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        assert "未探查" in result.data["prompt"]

    def test_design_ddl_usage_guidance_present(self):
        """模板带使用纪律：实证为口径依据、引用实测值、未实测不冒充已验证。"""
        from src.aqueduct.skills.design_ddl import DesignDDLSkill

        skill = DesignDDLSkill()
        ctx = SkillContext(
            input={
                "requirement_doc": "统计每日各城市订单数量",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            },
            state={},
        )
        prompt = skill.execute(ctx).data["prompt"]
        assert "探查实证" in prompt
        assert "未实测" in prompt


class TestSqlDevelopSkillFeed:
    def test_sql_develop_renders_table_profiles(self):
        from src.aqueduct.skills.sql_develop import SQLDevelopSkill

        skill = SQLDevelopSkill()
        ctx = SkillContext(
            input={
                "requirement_doc": "统计每日各城市订单数量",
                "ddl_content": "CREATE TABLE t (city string, order_cnt bigint);",
                "design_scheme": "从 dwd.order_detail 取数",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        prompt = result.data["prompt"]
        assert "行数: 88000000" in prompt
        assert "枚举=['1','2','3']" in prompt

    def test_sql_develop_without_profiles_placeholder(self):
        from src.aqueduct.skills.sql_develop import SQLDevelopSkill

        skill = SQLDevelopSkill()
        ctx = SkillContext(
            input={
                "requirement_doc": "统计每日各城市订单数量",
                "ddl_content": "CREATE TABLE t (city string);",
                "design_scheme": "从 dwd.order_detail 取数",
                "domain_context": "",
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        assert "未探查" in result.data["prompt"]


class _CapturingSkill:
    """捕获 SkillContext.input 后短路，避免走节点下游 LLM/工具链。"""

    def __init__(self):
        self.captured_input: dict = {}

    def execute(self, context: SkillContext) -> SkillResult:
        inp = context.input if isinstance(context.input, dict) else {}
        self.captured_input = dict(inp)
        return SkillResult(success=False, error="interrupt")


class TestNodeFeedsTableProfiles:
    def test_node_design_passes_table_profiles(self):
        from src.aqueduct.engine.nodes import design as design_node

        fake = _CapturingSkill()
        state = {
            "requirement": "统计每日各城市订单数量",
            "mode": "dev",
            "metadata": {"requirement_name": "feed_test"},
            "errors": [],
            "artifacts": [],
            "domain_context": "",
            "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
        }
        with patch.object(design_node, "get_skill", return_value=fake):
            design_node.node_design(state)

        assert fake.captured_input.get("table_profiles") == {"dwd.order_detail": PROFILE_TEXT}

    def test_node_sql_passes_table_profiles(self):
        from src.aqueduct.engine.nodes import sql as sql_node

        fake = _CapturingSkill()
        state = {
            "requirement": "统计每日各城市订单数量",
            "mode": "dev",
            "metadata": {"requirement_name": "feed_test"},
            "errors": [],
            "artifacts": [],
            "domain_context": "",
            "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
        }
        with patch.object(sql_node, "get_skill", return_value=fake):
            sql_node.node_sql(state)

        assert fake.captured_input.get("table_profiles") == {"dwd.order_detail": PROFILE_TEXT}


class TestDqcQualitySkillFeed:
    """DQC 要枚举值做断言——探查实证是唯一来源。"""

    def test_dqc_full_mode_renders_profiles(self):
        from src.aqueduct.skills.dqc_quality import DQCQualitySkill

        skill = DQCQualitySkill()
        ctx = SkillContext(
            input={
                "ddl_content": "create table t (status string) partitioned by (inc_day string)",
                "sql_content": "select status from t",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        prompt = result.data["prompt"]
        assert "行数: 88000000" in prompt
        assert "枚举=['1','2','3']" in prompt

    def test_dqc_category_mode_renders_profiles(self):
        from src.aqueduct.skills.dqc_quality import DQCQualitySkill

        skill = DQCQualitySkill()
        ctx = SkillContext(
            input={
                "ddl_content": "create table t (status string)",
                "sql_content": "select status from t",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
                "category": {"name": "业务逻辑反证", "focus": "无效数据不得进入", "example": ""},
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        assert "枚举=['1','2','3']" in result.data["prompt"]

    def test_dqc_without_profiles_placeholder(self):
        from src.aqueduct.skills.dqc_quality import DQCQualitySkill

        skill = DQCQualitySkill()
        ctx = SkillContext(
            input={"ddl_content": "create table t (a string)", "sql_content": "select a from t"},
            state={},
        )
        prompt = skill.execute(ctx).data["prompt"]
        assert "未探查" in prompt

    def test_dqc_prompt_usage_guidance(self):
        """枚举断言以实证为准；未实测禁止写成确定性断言。"""
        from src.aqueduct.skills.dqc_quality import DQCQualitySkill

        skill = DQCQualitySkill()
        ctx = SkillContext(
            input={
                "ddl_content": "create table t (a string)",
                "sql_content": "select a from t",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
                "category": {"name": "业务逻辑反证", "focus": "x", "example": ""},
            },
            state={},
        )
        prompt = skill.execute(ctx).data["prompt"]
        assert "探查实证" in prompt
        assert "未实测" in prompt


class TestDqcNodeFeed:
    def test_build_dqc_category_prompt_passes_profiles(self):
        from src.aqueduct.engine.nodes.dqc import build_dqc_category_prompt

        fake = _CapturingSkill()
        state = {
            "ddl_content": "create table t (a string)",
            "sql_content": "select a from t",
            "domain_context": "",
            "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
        }
        with patch.object(
            __import__("src.aqueduct.engine.nodes.dqc", fromlist=["get_skill"]),
            "get_skill",
            return_value=fake,
        ):
            result = build_dqc_category_prompt(
                state, {"name": "唯一性", "focus": "主键不重复", "example": ""}
            )

        assert result is None  # 假 skill 返回失败
        assert fake.captured_input.get("table_profiles") == {"dwd.order_detail": PROFILE_TEXT}


class TestReportDeliverySkillFeed:
    def test_report_renders_profiles(self):
        from src.aqueduct.skills.report_delivery import ReportDeliverySkill

        skill = ReportDeliverySkill()
        ctx = SkillContext(
            input={
                "requirement_name": "feed_test",
                "design_scheme": "方案",
                "dqc_result": "",
                "domain_context": "",
                "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            },
            state={},
        )
        result = skill.execute(ctx)
        assert result.success
        prompt = result.data["prompt"]
        assert "行数: 88000000" in prompt
        assert "枚举=['1','2','3']" in prompt

    def test_report_without_profiles_placeholder(self):
        from src.aqueduct.skills.report_delivery import ReportDeliverySkill

        skill = ReportDeliverySkill()
        ctx = SkillContext(input={"requirement_name": "x", "design_scheme": "方案"}, state={})
        prompt = skill.execute(ctx).data["prompt"]
        assert "未探查" in prompt

    def test_node_report_passes_profiles(self):
        """node_report 的 doc_gen 输入包含 table_profiles（量级感知）。"""
        from src.aqueduct.engine.nodes import report as report_node

        fake = _CapturingSkill()
        state = {
            "requirement": "统计",
            "mode": "dev",
            "metadata": {"requirement_name": "feed_test"},
            "errors": [],
            "artifacts": [],
            "design_scheme": "方案",
            "table_profiles": {"dwd.order_detail": PROFILE_TEXT},
            "lineage_result": {},
        }
        with (
            patch.object(report_node, "get_skill", return_value=fake),
            patch.object(report_node, "wait_for_lineage"),
        ):
            report_node.node_report(state)

        assert fake.captured_input.get("table_profiles") == {"dwd.order_detail": PROFILE_TEXT}

"""SQL 开发 Skill — SQLDevelopSkill。

对应 Phase 4: SQL 开发。
负责编写核心 ETL SQL，遵循代码规范。
"""

from __future__ import annotations

from .base import BaseSkill, SkillContext, SkillResult
from .registry import register_skill


@register_skill
class SQLDevelopSkill(BaseSkill):
    """SQL 开发 Skill — 注册到全局 Skill 注册中心。"""

    name = "sql_develop"
    description = "SQL 开发 — 编写核心 ETL SQL，遵循代码规范"
    version = "1.0.0"
    prompt_template_path = "sql_develop.tpl.md"

    def execute(self, context: SkillContext) -> SkillResult:
        """执行 SQL 开发流程。

        步骤:
          1. 读取原始需求文档 + 需求摘要 + DDL + 设计方案
          2. 引用语义层模型
          3. 编写 SQL（遵循模板内置编码规范）
          4. 调用 ValidatorTool 进行自动校验
        """
        inp = context.input if isinstance(context.input, dict) else {}

        requirement_doc = (
            inp.get("requirement_doc")
            or context.state.get("requirement_doc", "")
            or context.state.get("requirement", "")
        )
        requirement_summary = inp.get("requirement_summary") or context.state.get(
            "requirement_summary", ""
        )
        ddl_content = inp.get("ddl_content") or context.state.get("ddl_content", "")
        design_scheme = inp.get("design_scheme") or context.state.get("design_scheme", "")

        # MCP 查询的真实源表结构（Phase 1 写入 state）——字段名/类型以此为准，
        # 而非摘要/设计方案的转述（转述两层后有损，SQL 字段引用需原文）
        table_schemas = inp.get("table_schemas") or context.state.get("table_schemas", {})
        if isinstance(table_schemas, dict):
            table_schemas_text = "\n\n".join(table_schemas.values()) if table_schemas else "未获取"
        else:
            table_schemas_text = str(table_schemas) if table_schemas else "未获取"

        # 数据探查实证（去模板化 P1：Phase 1 确定性实查，失败/无能力时为空）
        table_profiles = inp.get("table_profiles") or context.state.get("table_profiles", {})
        if isinstance(table_profiles, dict) and table_profiles:
            table_profiles_text = "\n\n".join(table_profiles.values())
        else:
            table_profiles_text = "未探查（平台无 sql_execute 能力或探查失败）"

        # 加载 Prompt 模板
        prompt = self.load_prompt_template(
            requirement_doc=requirement_doc,
            requirement_summary=requirement_summary,
            ddl_content=ddl_content,
            design_scheme=design_scheme,
            table_schemas=table_schemas_text,
            table_profiles=table_profiles_text,
            domain_context=context.state.get("domain_context", ""),
        )

        return SkillResult(
            success=True,
            data={"prompt": prompt},
            metadata={"status": "sql_ready"},
        )

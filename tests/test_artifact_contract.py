"""P0-2 交付物结构契约测试。

契约与 prompt 模板的输出格式指令**对齐**（模板要求的章节 = 契约校验的章节）：
合法素材直接取自各模板「输出格式/示例」区，缺陷素材取自 v5 管道实际输出
（Phase2-设计方案.md 仅含单个标题，LLM 偏离模板契约且无校验直接落盘）。

门禁三段式：校验 → 缺章触发 1 次定向重生成 → 仍缺则横幅降级 + errors 记录（不死管道）。
"""

from __future__ import annotations

from src.aqueduct.engine.contract import (
    build_retry_prompt,
    build_skeleton_prompt,
    ensure_structure,
    scan_degradation,
    validate_structure,
)

# ---------------------------------------------------------------------------
# 合法素材：与模板示例输出对齐
# ---------------------------------------------------------------------------

# requirement_and_design.tpl.md「输出格式 · 第一部分」示例
VALID_PHASE1 = """- 目标表: dm.city_daily_stats
- 数据来源: dwd.order_detail
- 过滤条件: status = 'valid'（有效订单）、inc_day = '$[0]'（分区过滤）
- 关联关系: 无（单表聚合）
- 核心指标: order_count = COUNT(order_id)
- 表结构状态: 已获取

### 待确认问题
无

### 字段语义勘误
需求字段表述与实证一致，无勘误
"""

# requirement_and_design.tpl.md「输出格式 · 第二部分」示例（OPT-5 三合一，H3 小节）
VALID_PHASE2_OPT5 = """## 设计方案

### 取数逻辑

- 数据来源: dwd.order_detail
- 过滤条件: status = 'valid' AND inc_day = '$[0]'

### 字段映射

| 目标字段 | 源字段 | 转换逻辑 |
|----------|--------|----------|
| city | city | 直接映射，GROUP BY 键 |

### 上下游依赖

- 上游: dwd.order_detail
- 下游: 无（待确认）
"""

# design_ddl.tpl.md「输出格式 · 第一部分」示例（OPT-4 二合一，H2 直出无总标题）
VALID_PHASE2_OPT4 = """## 取数逻辑

- 数据来源: dwd.order_detail
- 过滤条件: inc_day = '$[0]'（分区过滤）

## 字段映射

| 目标字段 | 源字段 | 转换逻辑 |
|----------|--------|----------|

## 上下游依赖

- 上游: dwd.order_detail
- 更新策略（待确认）: 分区覆盖写
"""

# Design.md 章节要求（report.py _assemble_design_doc 本地拼装 + 契约校验，
# PERF-4 前为 report_delivery.tpl.md「推理步骤 6」）
# （需求背景 / 设计方案 / 表结构 / 核心 SQL / 血缘图）
VALID_DESIGN_DOC = """# 每日订单统计 — 设计文档

## 需求背景

统计每日各城市订单量。

## 设计方案

单表聚合。

## 表结构(DDL)

```sql
CREATE TABLE IF NOT EXISTS dm.city_daily_stats (city string, order_cnt bigint);
```

## 核心 SQL

```sql
INSERT OVERWRITE TABLE dm.city_daily_stats
SELECT city, count(*) FROM dwd.order_detail WHERE inc_day = '$[0]' GROUP BY city;
```

## 血缘图

```mermaid
graph LR
  A[dwd.order_detail] --> B[dm.city_daily_stats]
```
"""

# knowledge_extract.tpl.md「任务」的 5 章结构
VALID_KNOWLEDGE = """# 知识沉淀 — 每日订单统计

### 一、业务域知识

核心实体: Order (order_id, city, inc_day)

### 二、表结构经验

分区字段统一 inc_day。

### 三、SQL 开发经验

宽表模式。

### 四、指标口径

order_count = COUNT(order_id)。

### 五、待确认 / 待沉淀事项

枚举值待验证。
"""


class TestValidateStructure:
    """validate_structure：必需章节正则校验。"""

    def test_valid_phase1_passes(self):
        """模板示例 Phase1（目标表列表 + 待确认问题）→ 无缺失。"""
        assert validate_structure("Phase1-需求理解摘要.md", VALID_PHASE1) == []

    def test_phase1_missing_confirm_section(self):
        """缺「待确认问题」章节 → 报缺失。"""
        content = VALID_PHASE1.split("### 待确认问题")[0]
        missing = validate_structure("Phase1-需求理解摘要.md", content)
        assert "待确认问题" in missing

    def test_phase1_missing_target_table(self):
        """缺「目标表」列表项 → 报缺失。"""
        content = "\n".join(line for line in VALID_PHASE1.splitlines() if "目标表" not in line)
        missing = validate_structure("Phase1-需求理解摘要.md", content)
        assert "目标表" in missing

    def test_valid_phase2_both_template_styles(self):
        """两条模板路径的示例输出都通过（OPT-5 H3 小节 / OPT-4 H2 直出）。"""
        assert validate_structure("Phase2-设计方案.md", VALID_PHASE2_OPT5) == []
        assert validate_structure("Phase2-设计方案.md", VALID_PHASE2_OPT4) == []

    def test_phase2_v5_single_heading_intercepted(self):
        """v5 实际缺陷样本：仅有 '## 设计方案' 单标题，三条实质不变量全缺。"""
        missing = validate_structure("Phase2-设计方案.md", "## 设计方案\n\n文本内容。")
        assert missing == ["字段映射表", "取数实质", "决策点"]

    def test_valid_design_doc_passes(self):
        """模板要求的 Design.md 五章节齐全 → 无缺失。"""
        assert validate_structure("Phase6-Design.md", VALID_DESIGN_DOC) == []

    def test_design_doc_missing_lineage(self):
        """缺血缘图（标题与 mermaid 块均无）→ 报缺失。"""
        content = VALID_DESIGN_DOC.replace("## 血缘图", "## 数据流").replace("mermaid", "text")
        missing = validate_structure("Phase6-Design.md", content)
        assert "血缘图" in missing

    def test_design_doc_mermaid_block_satisfies_lineage(self):
        """无「血缘图」标题但有 mermaid 块 → 血缘关系已表达，不报缺失。"""
        content = VALID_DESIGN_DOC.replace("## 血缘图", "## 数据流")
        assert validate_structure("Phase6-Design.md", content) == []

    def test_valid_knowledge_doc_passes(self):
        """知识沉淀 5 章结构齐全 → 无缺失。"""
        assert validate_structure("Phase6-知识沉淀.md", VALID_KNOWLEDGE) == []

    def test_knowledge_doc_missing_chapters(self):
        """缺「指标口径」「待确认」章节 → 报缺失。"""
        content = VALID_KNOWLEDGE.split("### 四、指标口径")[0]
        missing = validate_structure("Phase6-知识沉淀.md", content)
        assert "指标口径" in missing
        assert "待确认事项" in missing

    def test_unknown_artifact_not_checked(self):
        """未定义契约的交付物（SQL/内部报告）不校验，返回空。"""
        assert validate_structure("Phase3-表结构.sql", "CREATE TABLE t;") == []
        assert validate_structure("Phase4-SQL校验报告.md", "随便什么") == []

    def test_empty_content_not_checked(self):
        """空内容不校验（空响应由 call_llm 层重试，契约层不拦）。"""
        assert validate_structure("Phase2-设计方案.md", "") == []
        assert validate_structure("Phase2-设计方案.md", "   \n") == []


# 去模板化 P4 实录素材（after-batch1b）：个性化文档无模板小节框架，
# 但实质齐备——字段映射表/分区过滤与数据来源/决策点清单。
PERSONALIZED_PHASE2 = """## 设计方案（按本需求定制结构）

本需求核心难点：明细层 waybill_no 为 array 可能一单多行，先按 inner_order_no 去重再聚合。

- 数据来源：dw_demo.dwd_order_info_di（inc_day = '${bizdate}' 分区过滤）；维表当日快照
- 安全纪律：无 SELECT *、JOIN 显式 ON

| 目标字段 | 源字段 | 转换逻辑 |
|----------|--------|----------|
| order_count | o.inner_order_no | 去重后 COUNT(DISTINCT) |
| gmv | 待业务确认 | 确认前落 NULL |

**方案确认 — 关键决策点**

| # | 决策点 | 方案 |
|---|---|---|
| 1 | 粒度 | 订单 × 日 |
| 2 | 更新策略 | 分区覆盖写 |

调度依赖上游两表分区就绪；重跑幂等。
"""


class TestPhase2SubstanceContract:
    """P4：Phase2 门禁查实质不查 shape（去模板化第四刀）。

    after-batch1b 实录：实质最丰富的方案（实证引用 5/决策点 16）因缺
    「取数逻辑/字段映射/上下游依赖」标题被判 fail，定向重生成还修不回——
    门禁在惩罚个性化。改为三条实质不变量：
    - 字段映射表：含「目标字段」列头的表格（逐字段映射是文档的硬核心）
    - 取数实质：分区过滤信号 ×（来源/源表/join）信号同时在场
    - 决策点：决策点/待确认/方案确认至少出现一处
    章节组织放开；模板仍建议结构，但门禁不再强制标题。
    """

    def test_personalized_doc_without_template_headings_passes(self):
        """个性化结构 + 实质齐备 → 通过（旧契约判 fail 的样本）。"""
        assert validate_structure("Phase2-设计方案.md", PERSONALIZED_PHASE2) == []

    def test_shape_without_substance_fails_mapping(self):
        """有标题无实质：字段映射标题下无映射表 → 报缺失（旧契约放行的漏网）。"""
        doc = "### 取数逻辑\n文本\n\n### 字段映射\n见下文\n\n### 上下游依赖\n无"
        missing = validate_structure("Phase2-设计方案.md", doc)
        assert "字段映射表" in missing
        assert "决策点" in missing

    def test_substance_free_doc_reports_all_three(self):
        """v5 缺陷样本（单标题空文档）→ 三条实质不变量全缺。"""
        missing = validate_structure("Phase2-设计方案.md", "## 设计方案\n\n文本内容。")
        assert missing == ["字段映射表", "取数实质", "决策点"]

    def test_partition_alone_not_enough_for_data_logic(self):
        """只提分区不提来源 → 取数实质缺失（两信号缺一不可）。"""
        doc = (
            "## 设计方案\n\n按 inc_day 分区处理。\n\n"
            "| 目标字段 | 源字段 | 转换逻辑 |\n|---|---|---|\n| a | b | c |\n\n"
            "决策点：粒度待确认。"
        )
        assert "取数实质" in validate_structure("Phase2-设计方案.md", doc)


class TestEnsureStructure:
    """ensure_structure：校验 → 1 次定向重生成 → 仍缺横幅降级。"""

    def test_valid_passthrough(self):
        """结构合规 → 原样返回，不调用重生成。"""
        calls: list[list[str]] = []

        def regenerate(missing):
            calls.append(missing)
            return VALID_PHASE2_OPT5

        content, missing = ensure_structure("Phase2-设计方案.md", VALID_PHASE2_OPT5, regenerate)
        assert missing == []
        assert content == VALID_PHASE2_OPT5
        assert calls == []

    def test_regenerate_recovers(self):
        """缺章 → 重生成补全 → 复检通过 → 返回新内容。"""
        bad = "## 设计方案\n\n只有总体说明。"
        calls: list[list[str]] = []

        def regenerate(missing):
            calls.append(missing)
            return VALID_PHASE2_OPT5

        content, missing = ensure_structure("Phase2-设计方案.md", bad, regenerate)
        assert missing == []
        assert content == VALID_PHASE2_OPT5
        # 重生成回调收到的是缺失不变量清单
        assert calls == [["字段映射表", "取数实质", "决策点"]]

    def test_still_missing_degrades_with_banner(self):
        """重生成后仍缺 → 内容头部加横幅降级，缺失清单返回（不死管道）。"""
        bad = "## 设计方案\n\n只有总体说明。"
        worse = "## 设计方案\n\n还是缺小节。"

        def regenerate(missing):
            return worse

        content, missing = ensure_structure("Phase2-设计方案.md", bad, regenerate)
        assert missing == ["字段映射表", "取数实质", "决策点"]
        assert content.startswith("> ⚠️")
        assert "字段映射表" in content.splitlines()[0]
        # 降级内容 = 横幅 + 重生成版本（取较新的一次）
        assert worse in content

    def test_no_regenerate_degrades_directly(self):
        """无重生成回调（调用方不支持重试）→ 直接横幅降级。"""
        bad = "## 设计方案\n\n只有总体说明。"
        content, missing = ensure_structure("Phase2-设计方案.md", bad)
        assert missing == ["字段映射表", "取数实质", "决策点"]
        assert content.startswith("> ⚠️")
        assert bad in content

    def test_regenerate_exception_degrades(self):
        """重生成回调抛异常 → 捕获降级（原内容 + 横幅），不向上抛。"""

        def regenerate(missing):
            raise RuntimeError("网关炸了")

        bad = "## 设计方案\n\n只有总体说明。"
        content, missing = ensure_structure("Phase2-设计方案.md", bad, regenerate)
        assert missing == ["字段映射表", "取数实质", "决策点"]
        assert content.startswith("> ⚠️")
        assert bad in content


class TestBuildRetryPrompt:
    """build_retry_prompt：定向重生成提示拼接。"""

    def test_hint_appended_to_original_prompt(self):
        """原 prompt 完整保留，缺章清单与文件名出现在警示区。"""
        prompt = "你是一名资深数据仓库架构师。"
        retry = build_retry_prompt(prompt, "Phase2-设计方案.md", ["取数逻辑", "字段映射"])
        assert prompt in retry
        assert "取数逻辑" in retry
        assert "字段映射" in retry
        assert "Phase2-设计方案.md" in retry
        assert retry.index(prompt) < retry.index("取数逻辑")


class TestBuildSkeletonPrompt:
    """build_skeleton_prompt：骨架填空式重试（第十五刀：极简独立形态）。

    run 20 实录：第十四刀版把骨架追加在原 prompt（含模板 persona 与
    domain_context）尾部，模型仍自代入「写入被拒的知识库维护 agent」
    产出补丁纪要——维护文体来自 domain_context，骨架压不住 persona。
    """

    def test_skeleton_first_facts_last(self):
        """骨架置开头（首位权重），交付物事实在骨架之后（素材仍要给）。"""
        facts = "需求名称: 每日订单统计\n\n核心 SQL: select 1"
        prompt = build_skeleton_prompt(facts, ["指标口径"])
        assert prompt.index("# 知识沉淀") < prompt.index("交付物事实")
        assert facts in prompt
        assert "指标口径" in prompt  # 缺章清单在场

    def test_all_five_sections_always_present(self):
        """骨架恒含全 5 章（部分骨架产出新残缺永不收敛，第十四刀测试实录）。"""
        prompt = build_skeleton_prompt("f", ["指标口径"])
        for heading in ("业务域知识", "表结构经验", "SQL 开发经验", "指标口径", "待确认事项"):
            assert f"## {heading}" in prompt

    def test_bans_memo_genre(self):
        """明令禁止纪要文体（run 20 实录：模型自写知识库更新纪要+落盘操作）。"""
        prompt = build_skeleton_prompt("f", [])
        assert "知识库更新纪要" in prompt
        assert "落盘" in prompt


class TestScanDegradation:
    """scan_degradation：横幅标记扫描（供节点统一记 errors）。"""

    def test_finds_banner_lines(self):
        content = "正文第一行\n> ⚠️ **结构门禁告警**：本文档缺少必需章节——血缘图。\n正文最后一行"
        found = scan_degradation(content)
        assert len(found) == 1
        assert "血缘图" in found[0]

    def test_no_banner_returns_empty(self):
        assert scan_degradation(VALID_DESIGN_DOC) == []


# ---------------------------------------------------------------------------
# 节点集成：门禁接入 node_requirement / node_report
# ---------------------------------------------------------------------------

# 三合一完整响应（requirement_and_design.tpl.md 输出格式）
_FULL_TRIPLE = (
    "## 需求理解摘要\n\n"
    "- 目标表: dm.city_daily_stats\n"
    "- 数据来源: dwd.order_detail\n\n"
    "### 待确认问题\n无\n\n### 字段语义勘误\n需求字段表述与实证一致，无勘误\n\n"
    "## 设计方案\n\n"
    "### 取数逻辑\n- 数据来源: dwd.order_detail\n- 分区过滤: inc_day = '$[0]'\n\n"
    "### 字段映射\n| 目标字段 | 源字段 | 转换逻辑 |\n\n"
    "### 上下游依赖\n- 上游: dwd.order_detail\n- 更新策略（待确认）: 分区覆盖写\n\n"
    "```sql\nCREATE TABLE dm.city_daily_stats (city string COMMENT '城市');\n```\n"
)

# v5 风格缺章响应：Phase1 缺待确认问题，Phase2 缺三条实质不变量
_BAD_TRIPLE = (
    "## 需求理解摘要\n\n"
    "- 目标表: dm.city_daily_stats\n\n"
    "## 设计方案\n\n"
    "单表聚合，具体字段见 DDL。\n\n"
    "```sql\nCREATE TABLE dm.city_daily_stats (city string COMMENT '城市');\n```\n"
)


def _req_state() -> dict:
    return {
        "requirement": "统计每日各城市订单数量",
        "mode": "dev",
        "metadata": {"requirement_name": "contract_gate_test"},
        "errors": [],
        "artifacts": [],
    }


def _run_requirement(state, responses: list[str]) -> tuple[list[str], dict[str, str], list[str]]:
    """跑 node_requirement，返回 (design_ddl 调用 prompts, saved artifacts, errors)。

    P1-1 拆分后 node_requirement 固定 A(design_ddl) ∥ B(ddl_gen) 两次调用，
    这里只统计 design_ddl（门禁路径）；ddl_gen 返回同源响应（含 sql 块可提取，
    且两 fixture 的映射表无数据行 → 一致性校验跳过，不干扰 errors 断言）。
    """
    from unittest.mock import patch

    from src.aqueduct.engine.nodes.requirement import node_requirement

    prompts: list[str] = []
    saved: dict[str, str] = {}

    def fake_llm(state, task_type, prompt):
        if task_type == "design_ddl":
            prompts.append(prompt)
            return responses[min(len(prompts) - 1, len(responses) - 1)]
        return responses[-1]

    def fake_save(state, filename, content):
        saved[filename] = content
        return filename

    with (
        patch("src.aqueduct.engine.nodes.requirement._recall_domain_knowledge"),
        patch("src.aqueduct.engine.nodes.requirement._query_table_schemas", return_value={}),
        patch("src.aqueduct.engine.nodes.requirement.get_skill") as mock_skill,
        patch("src.aqueduct.engine.nodes.requirement.call_llm", side_effect=fake_llm),
        patch("src.aqueduct.engine.nodes.requirement.save_artifact", side_effect=fake_save),
    ):
        mock_skill.return_value.execute.return_value = type(
            "R", (), {"success": True, "data": {"prompt": "基础 prompt"}, "error": ""}
        )()
        node_requirement(state)

    return prompts, saved, state["errors"]


class TestNodeRequirementGate:
    """node_requirement 三合一响应的结构门禁。"""

    def test_contract_pass_no_retry(self):
        """响应符合契约 → 单次调用，落盘无横幅，errors 无记录。"""
        prompts, saved, errors = _run_requirement(_req_state(), [_FULL_TRIPLE])

        assert len(prompts) == 1
        assert errors == []
        assert not saved["Phase1-需求理解摘要.md"].startswith(">")
        assert not saved["Phase2-设计方案.md"].startswith(">")
        assert "待确认问题" in saved["Phase1-需求理解摘要.md"]

    def test_missing_sections_retry_then_recover(self):
        """首响应缺章 → 定向重生成 1 次（prompt 带结构警示）→ 补全落盘，无 errors。"""
        prompts, saved, errors = _run_requirement(_req_state(), [_BAD_TRIPLE, _FULL_TRIPLE])

        assert len(prompts) == 2
        assert "结构警示" in prompts[1]
        assert errors == []
        assert "### 字段映射" in saved["Phase2-设计方案.md"]
        assert not saved["Phase2-设计方案.md"].startswith(">")

    def test_retry_still_missing_degrades(self):
        """重生成仍缺 → 横幅降级落盘 + errors 记录（管道不死）。"""
        prompts, saved, errors = _run_requirement(_req_state(), [_BAD_TRIPLE, _BAD_TRIPLE])

        assert len(prompts) == 2
        assert saved["Phase2-设计方案.md"].startswith("> ⚠️")
        assert any("结构缺章" in e for e in errors)
        # Phase1 也缺章（待确认问题），同样降级（标题规范后 H1 先于横幅）
        p1 = saved["Phase1-需求理解摘要.md"]
        assert p1.startswith("# 需求理解摘要：")
        assert "结构门禁告警" in p1


def _report_state() -> dict:
    return {
        "requirement": "需求文档",
        "requirement_summary": "需求摘要",
        "design_scheme": "设计方案",
        "ddl_content": "CREATE TABLE t (id bigint)",
        "sql_content": "SELECT 1",
        "review_result": "审查通过",
        "dqc_result": {"results": []},
        "validation_result": {"issues": []},
        "lineage_result": {"sources": ["t"], "mermaid": "graph LR"},
        "domain_context": "域上下文",
        "metadata": {"requirement_name": "report_gate_test"},
        "errors": [],
        "artifacts": [],
    }


class TestNodeReportGate:
    """node_report Phase6 文档的结构门禁。"""

    @staticmethod
    def _run_report(doc_responses: list[str], kn_responses: list[str]):
        from unittest.mock import patch

        from src.aqueduct.engine.nodes.report import node_report

        state = _report_state()
        doc_prompts: list[str] = []
        kn_prompts: list[str] = []
        saved: dict[str, str] = {}

        def fake_llm(state, task_type, prompt):
            if task_type == "doc_gen":
                doc_prompts.append(prompt)
                return doc_responses[min(len(doc_prompts) - 1, len(doc_responses) - 1)]
            if task_type == "knowledge_extract":
                kn_prompts.append(prompt)
                return kn_responses[min(len(kn_prompts) - 1, len(kn_responses) - 1)]
            return "other"

        def fake_save(state, filename, content):
            saved[filename] = content
            return filename

        with (
            patch("src.aqueduct.engine.nodes.report.wait_for_lineage"),
            patch("src.aqueduct.engine.nodes.report.call_llm", side_effect=fake_llm),
            patch("src.aqueduct.engine.nodes.report.save_artifact", side_effect=fake_save),
            patch("src.aqueduct.tools.registry.get_tool"),
        ):
            node_report(state)

        return state, doc_prompts, kn_prompts, saved

    # PERF-4 后 doc_gen 只产洞察两章，血缘图等 4 章由节点本地拼装、确定性在场——
    # 「doc_gen 响应缺血缘图」场景已不可能。Design 门禁的缺章重试/降级
    # （唯一可缺章 = 需求背景）由 tests/test_design_split.py 覆盖。

    def test_design_doc_pass_no_retry(self):
        """doc_gen 响应含需求背景 → 单次调用无降级。"""
        state, doc_prompts, _, saved = self._run_report([VALID_DESIGN_DOC], [VALID_KNOWLEDGE])

        assert len(doc_prompts) == 1
        assert not saved["Phase6-Design.md"].startswith(">")
        assert state["errors"] == []

    def test_knowledge_doc_retry_then_degrade(self):
        """knowledge_extract 缺章 → 重生成 1 次 → 仍缺 → 骨架填空第 3 次 →
        仍缺才横幅落盘 + errors 记录（第十四刀：三次调用全失败路径）。"""
        # 缺指标口径与待确认两章（保留 ≥100 字符不走 fallback）
        bad_kn = VALID_KNOWLEDGE.split("### 四、指标口径")[0] + "x" * 60
        state, _, kn_prompts, saved = self._run_report([VALID_DESIGN_DOC], [bad_kn, bad_kn, bad_kn])

        assert len(kn_prompts) == 3
        assert "结构警示" in kn_prompts[1]
        assert "骨架填空" in kn_prompts[2]
        assert saved["Phase6-知识沉淀.md"].startswith("> ⚠️")
        assert any("Phase6-知识沉淀.md" in e and "缺章" in e for e in state["errors"])

    def test_knowledge_doc_skeleton_third_attempt_recovers(self):
        """run 17 实录（第十四刀）：重试后模型仍写知识库更新纪要文体（连续
        无视结构警示）→ 骨架填空式第三次调用——prompt 逐字给出 5 章骨架行，
        输出合规即收、无横幅无降级。"""
        bad_kn = VALID_KNOWLEDGE.split("### 四、指标口径")[0] + "x" * 60
        state, _, kn_prompts, saved = self._run_report(
            [VALID_DESIGN_DOC], [bad_kn, bad_kn, VALID_KNOWLEDGE]
        )

        assert len(kn_prompts) == 3
        # 骨架行逐字在场（标题行原文复制，编号剥离——正文标题不带"一、"）
        for heading in ("业务域知识", "表结构经验", "SQL 开发经验", "指标口径", "待确认事项"):
            assert f"## {heading}" in kn_prompts[2], heading
        assert not saved["Phase6-知识沉淀.md"].startswith("> ⚠️")
        assert state["errors"] == []

    def test_knowledge_skeleton_retry_minimal_prompt(self):
        """run 20 实录（第十五刀靶 A）：骨架重试改极简独立 prompt——剥离
        模板 persona 与 domain_context（维护文体的模仿对象），骨架置开头。"""
        bad_kn = VALID_KNOWLEDGE.split("### 四、指标口径")[0] + "x" * 60
        _, _, kn_prompts, _ = self._run_report([VALID_DESIGN_DOC], [bad_kn, bad_kn, bad_kn])

        skeleton_prompt = kn_prompts[2]
        assert "域上下文" not in skeleton_prompt, "domain_context 不进骨架重试 prompt"
        assert "资深数据仓库知识管理专家" not in skeleton_prompt, "模板 persona 剥离"
        assert "骨架填空" in skeleton_prompt
        assert skeleton_prompt.index("# 知识沉淀") < skeleton_prompt.index("交付物事实")
        # 交付物事实仍在（骨架填空需要素材），但不含审查/域知识等无关输入
        assert "SELECT 1" in skeleton_prompt
        assert "审查通过" not in skeleton_prompt


class TestPhase1SubstanceContract:
    """P4 第二刀（after-p4 实录）：Phase1 勘误查实质不查标题。

    greenfield 方案实质做了逐字段勘误（「已逐字段比对元数据」+ array 类型
    一单多行警示 + 分区字段名缺失挂待确认），但没写「字段语义勘误」章节
    标题——被 shape 门禁判 fail，定向重生成也修不回（LLM 认为自己已勘误）。
    与 Phase2 同款：勘误实质在场即放行，章节组织交还模型。
    """

    PERSONALIZED_PHASE1 = """# 需求理解摘要：订单日活统计

基于订单明细表 `dwd_order_info_di`，按天产出订单日活统计指标，落地至 `dm.dws_order_daily_stat_di`（ORC，inc_day 分区）。

## 数据来源核对（已逐字段比对元数据，非凭记忆）

| 角色 | 表 | 核对结论 |
|------|-----|----------|
| 主表 | `dwd_order_info_di` | ✅ 已核对。`waybill_no` 为 array 类型，一单可能多行，去重必须先于金额聚合 |
| 辅表 | `dim_customer_info_df` | ✅ 已核对，但分区字段名未在元数据中体现（见待确认 4） |

### 待确认问题
见上文各「待确认」编号。

## 指标口径
order_count / customer_count / gmv / avg_order_amount。
"""

    def test_personalized_phase1_with_evidence_passes(self):
        """实质勘误（逐字段比对 + 类型警示 + 字段缺失挂起）在场 → 无缺章。"""
        assert validate_structure("Phase1-需求理解摘要.md", self.PERSONALIZED_PHASE1) == []

    def test_no_correction_evidence_still_flagged(self):
        """无任何勘误实质（也没写勘误章）→ 照报缺失。"""
        doc = "- 目标表: dm.t\n\n### 待确认问题\n无\n"
        missing = validate_structure("Phase1-需求理解摘要.md", doc)
        assert "字段语义勘误" in missing

    def test_heading_style_still_passes(self):
        """传统标题写法照常通过（向后兼容）。"""
        doc = "- 目标表: dm.t\n\n### 待确认问题\n无\n\n### 字段语义勘误\n需求字段表述与实证一致，无勘误\n"
        assert validate_structure("Phase1-需求理解摘要.md", doc) == []

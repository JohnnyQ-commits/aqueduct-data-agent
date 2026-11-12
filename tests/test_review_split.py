"""PERF-11 sql_review 维度拆分并行 + 审查解析契约修复测试。

隐性缺陷实录（2026-09-09 四个 eval 报告交叉验证）：审查报告全部含高质量
Critical（GMV 口径失真、目标表名冲突、string 字典序比较），但可解析格式
（`[Critical]` 行）匹配数全为 0——code_review.tpl.md 教模型输出表格，
_parse_review_issues 只认方括号列表行，LLM 审查发现从未进入修复循环
（历次绿跑 "issues=0" 是解析盲区，修复循环只被 linter/试跑注入触发过）。

契约（本批修复 + 拆分）：
- 输出格式锁定列表行：`- [Critical] / - [Warning] / - [Confirm] 描述`
- 严重级别三分：Critical=代码层可修复缺陷（触发修复循环）、Warning=质量
  问题、Confirm=需人工确认的口径/依赖问题——greenfield 待确认是常态，
  不得因"需确认"触发修复循环空转或 halt
- 单块审查拆 3 维度并行（P0-3 DQC 拆分范式）：同输入不同审查透镜，
  每维一次小调用，固定顺序合并；单维失败重试一次后降级（banner+errors），
  全维失败走既有审查失败降级路径
- 分块路径（>100 行多语句）保持全量模板不拆
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.aqueduct.engine.nodes.review import (
    _REVIEW_DIMENSIONS,
    _parse_review_issues,
    _review_by_dimensions,
    node_review,
)
from src.aqueduct.skills.base import SkillContext
from src.aqueduct.skills.code_review import CodeReviewDimensionSkill


@pytest.fixture(autouse=True)
def _hive_only_trial_chain(monkeypatch):
    """试跑引擎链 spark→hive 会让按调用次数出牌的假 executor 计数错位；
    本文件测修复环/重试/门禁逻辑，与引擎管道正交（引擎链有专属测试
    TestTrialEngineChain）——钉住 hive 单引擎保持原语义。"""
    import src.aqueduct.utils.sql_engine as _se

    monkeypatch.setattr(_se, "TRIAL_CHAIN", ("hive",))


_DESIGN = "## 取数逻辑\n订单主表按城市聚合，zz_design_marker 仅统计有效订单"
_DDL = "CREATE TABLE zz_ddl_marker (id bigint, city string) PARTITIONED BY (inc_day string)"
# 短于 50 字符：node 层测试绕开 _lint_sql_issues 的真实 Validator
_SQL = "select city, count(1) from t where inc_day='d'"

_DIM_NAMES = [d["name"] for d in _REVIEW_DIMENSIONS]


def _make_state() -> dict:
    """Phase 4.5 时点的最小 state（Phase 2/3/4 产物均已就位）。"""
    return {
        "requirement_summary": "统计每日各城市订单量",
        "sql_content": _SQL,
        "domain_context": "",
        "validation_result": {"issues": []},
        "design_scheme": _DESIGN,
        # 7b 起 DDL 门禁会对「无 insert 的产出表」报 Critical——默认置空，
        # 需要 DDL 的测试（对齐/prompt 标记）各自显式设置
        "ddl_content": "",
        "metadata": {"requirement_name": "test"},
        "errors": [],
        "artifacts": [],
    }


def _dim_response(name: str, issues: list[str]) -> str:
    """构造合法的单维度响应（含解析契约要求的审查结论标记行）。"""
    counts = {"Critical": 0, "Warning": 0, "Confirm": 0}
    lines = [f"### {name} — 分析", "", "本维度核对完毕。", "", f"### {name} — 发现的问题", ""]
    for line in issues:
        sev = line.split("]")[0].lstrip("- [")
        counts[sev] = counts.get(sev, 0) + 1
        lines.append(line)
    if not issues:
        lines.append("- 无")
    lines += [
        "",
        f"**审查结论**: Critical: {counts['Critical']}, "
        f"Warning: {counts['Warning']}, Confirm: {counts['Confirm']}",
    ]
    return "\n".join(lines)


# ── 维度定义 ─────────────────────────────────────────────────────────────────


class TestReviewDimensions:
    """_REVIEW_DIMENSIONS：拆分单元的定义契约。"""

    def test_three_dimensions_unique_keys(self):
        """3 个维度、key 唯一、顺序稳定（合并顺序即此顺序）。"""
        assert [d["key"] for d in _REVIEW_DIMENSIONS] == ["alignment", "logic", "standards"]
        assert len({d["name"] for d in _REVIEW_DIMENSIONS}) == 3

    def test_focus_nonempty_no_cross_dimension_name(self):
        """每个维度 focus 非空，且不含其他维度的完整名（prompt 识别依赖）。"""
        for dim in _REVIEW_DIMENSIONS:
            assert dim.get("focus")
            for other in _REVIEW_DIMENSIONS:
                if other["key"] != dim["key"]:
                    assert other["name"] not in dim["focus"], (
                        f"{dim['key']} 的 focus 不得包含 {other['name']}（prompt 维度识别会串）"
                    )


# ── 解析契约 ─────────────────────────────────────────────────────────────────


class TestParseContract:
    """_parse_review_issues：[Confirm] 级别纳入解析。"""

    def test_confirm_line_parsed(self):
        issues = _parse_review_issues("- [Confirm] 源表无实付金额字段，gmv 口径需业务确认")
        assert issues == [
            {
                "severity": "Confirm",
                "message": "源表无实付金额字段，gmv 口径需业务确认",
                "dimension": "",
            }
        ]

    def test_mixed_severities_parsed(self):
        text = (
            "- [Critical] 除法未判零 (line 42)\n"
            "- [Warning] 子查询嵌套 3 层\n"
            "- [Confirm] 状态码字典未知\n"
        )
        issues = _parse_review_issues(text)
        assert [i["severity"] for i in issues] == ["Critical", "Warning", "Confirm"]

    def test_dedupe_across_dimension_sections(self):
        """同一问题被两个维度发现 → 合并报告里只解析一次。"""
        text = (
            "## 维度审查: A\n- [Critical] 缺分区过滤\n\n## 维度审查: B\n- [Critical] 缺分区过滤\n"
        )
        assert len(_parse_review_issues(text)) == 1

    def test_issues_carry_dimension_from_section_header(self):
        """记分卡按维度细分（P2）：每条发现归属最近的「## 维度审查:」章节。"""
        text = (
            "## 维度审查: 需求与设计对齐\n"
            "- [Critical] 需求指标 rose 未在 SQL 中体现\n\n"
            "## 维度审查: 逻辑正确性\n"
            "- [Warning] JOIN 扇出放大 sum 指标\n"
        )
        issues = _parse_review_issues(text)
        assert [(i["message"], i["dimension"]) for i in issues] == [
            ("需求指标 rose 未在 SQL 中体现", "需求与设计对齐"),
            ("JOIN 扇出放大 sum 指标", "逻辑正确性"),
        ]

    def test_issues_without_section_header_get_empty_dimension(self):
        """单块审查（维度拆分降级回退）无章节头 → dimension 为空串（记分卡渲染「综合」）。"""
        issues = _parse_review_issues("- [Warning] 子查询嵌套 3 层")
        assert issues[0]["dimension"] == ""


class TestDeterministicIssueDimensions:
    """lint/试跑发现是确定性透镜，归属固定维度（不经 LLM 章节推断）。"""

    def test_lint_issues_tagged_standards(self):
        from src.aqueduct.engine.nodes.review import _lint_sql_issues

        issues = _lint_sql_issues(
            "select * from dwd.dwd_order_detail_di where inc_day = '20260101';"
        )
        assert issues, "select * 应触发 linter Critical"
        assert all(i["dimension"] == "规范" for i in issues)

    def test_trial_run_issues_tagged_trial(self):
        from src.aqueduct.engine.nodes.review import _trial_run_issues

        state = _make_state() | {"sql_content": _SQL + " group by city having count(1) > 0"}
        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_tool,
            patch(
                "src.aqueduct.engine.nodes.sql._run_trial_selects",
                return_value={"errors": ["表不存在: dm_demo.foo"], "passed": 0, "tested": 1},
            ),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            mock_tool.return_value.execute.return_value.success = True
            issues = _trial_run_issues(state)
        assert issues, "试跑失败应注入 Critical"
        assert all(i["dimension"] == "试跑" for i in issues)

    def test_trial_gate_timeout_is_confirm_not_critical(self):
        """第六刀 6b：试跑超时是慢查询标注（Confirm），不是 SQL 缺陷（Critical）。

        run 8 实录：两轮修复环被同 2 条超时 Critical 卡死终止，而终版 SQL
        门禁复跑 3/3 通过——大表 count 全分区扫描真实耗时在 5min 阈值边缘
        抖动，超时改判 Confirm 不触发修复环（语法错/字段错仍 Critical）。
        """
        from src.aqueduct.engine.nodes.review import _trial_run_issues

        state = _make_state() | {"sql_content": _SQL + " group by city having count(1) > 0"}
        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_tool,
            patch(
                "src.aqueduct.engine.nodes.sql._run_trial_selects",
                return_value={
                    "errors": [],
                    "timeouts": ["SELECT #1: 任务超时 (5 min)"],
                    "passed": 1,
                    "tested": 1,
                },
            ),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            mock_tool.return_value.execute.return_value.success = True
            issues = _trial_run_issues(state)
        assert issues, "超时须落盘待确认标注，不得静默"
        assert all(i["severity"] == "Confirm" for i in issues), "超时不得触发修复环"
        assert all(i["dimension"] == "试跑" for i in issues)
        assert all("超时" in i["message"] for i in issues)


class TestTrialSelectsTimeoutClassification:
    """第六刀 6b：_run_trial_selects 超时错误单列（errors 不含超时）。

    超时 = 平台已受理并执行（语法/字段无错），只是慢——与"表不存在/
    字段不对齐"类硬失败分桶，门禁据此降级 Confirm。
    """

    def test_timeout_error_goes_to_timeouts_bucket(self):
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            exec_result = MagicMock()
            exec_result.success = False
            exec_result.error = "任务超时 (5 min)"
            mock_get_tool.return_value.execute.return_value = exec_result
            trial = _run_trial_selects("select city, count(1) from t group by city;")
        assert trial["errors"] == [], "超时不是 SQL 硬失败"
        assert trial["timeouts"] and "SELECT #1" in trial["timeouts"][0]
        assert trial["timeouts"][0].endswith("任务超时 (5 min)")

    def test_hard_error_stays_in_errors_bucket(self):
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            exec_result = MagicMock()
            exec_result.success = False
            exec_result.error = "编译失败: 列 `sign_time` 不存在"
            mock_get_tool.return_value.execute.return_value = exec_result
            trial = _run_trial_selects("select sign_time from t;")
        assert len(trial["errors"]) == 1, "字段错等硬失败仍进 errors（Critical）"
        assert trial["timeouts"] == []

    def test_timeout_counts_as_passed_for_scoring(self):
        """超时计入通过数（SQL 语义有效，仅慢）——记分卡真实试跑不因平台负载误判。"""
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            exec_result = MagicMock()
            exec_result.success = False
            exec_result.error = "任务超时 (5 min)"
            mock_get_tool.return_value.execute.return_value = exec_result
            trial = _run_trial_selects("select 1;")
        assert trial["passed"] == trial["tested"], "超时语句计入通过（慢查询标注另行列出）"


class TestTrialSelectsNetworkRetry:
    """网络瞬时错误重试：WinError 10060 类平台不可达不是 SQL 缺陷。

    2026-10-15 实录：真实需求跑（ui-run-dept-daily）试跑单发遇
    WinError 10060 直接落 errors 报 0/1，SQL 本身未经验证——重试后
    仍不通的进 env_errors 独立桶（与 6b 超时/8a 承接表同构改判，
    不触发修复环 Critical）。
    """

    def test_transient_error_retries_then_passes(self):
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
            patch("src.aqueduct.engine.nodes.sql.time.sleep") as mock_sleep,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            fail = MagicMock(success=False, error="[WinError 10060] 连接尝试失败")
            ok = MagicMock(success=True, error=None)
            mock_get_tool.return_value.execute.side_effect = [fail, ok]
            trial = _run_trial_selects("select city, count(1) from t group by city;")
        assert trial["passed"] == 1 and trial["errors"] == []
        assert trial["env_errors"] == [], "重试成功不落环境桶"
        assert mock_get_tool.return_value.execute.call_count == 2
        mock_sleep.assert_called_once()

    def test_transient_error_exhausted_goes_to_env_bucket(self):
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
            patch("src.aqueduct.engine.nodes.sql.time.sleep"),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            fail = MagicMock(success=False, error="[WinError 10060] 连接尝试失败")
            mock_get_tool.return_value.execute.return_value = fail
            trial = _run_trial_selects("select city, count(1) from t group by city;")
        assert trial["errors"] == [], "网络不通不是 SQL 硬失败（不触发修复环）"
        assert len(trial["env_errors"]) == 1
        assert "SELECT #1" in trial["env_errors"][0]
        assert trial["passed"] == 0, "SQL 未被验证不计入通过"
        assert mock_get_tool.return_value.execute.call_count == 3, "首跑 + 2 次重试"

    def test_hard_error_no_retry(self):
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
            patch("src.aqueduct.engine.nodes.sql.time.sleep") as mock_sleep,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            fail = MagicMock(success=False, error="编译失败: 列 `sign_time` 不存在")
            mock_get_tool.return_value.execute.return_value = fail
            trial = _run_trial_selects("select sign_time from t;")
        assert len(trial["errors"]) == 1, "硬失败仍进 errors"
        assert trial["env_errors"] == []
        assert mock_get_tool.return_value.execute.call_count == 1, "硬失败不重试"
        mock_sleep.assert_not_called()


class TestTrialGateEnvErrorConfirm:
    """审查门禁：env_errors（平台不可达）改判 Confirm，不触发修复环。"""

    def test_env_error_is_confirm_not_critical(self):
        from src.aqueduct.engine.nodes.review import _trial_run_issues

        state = _make_state() | {"sql_content": _SQL + " group by city having count(1) > 0"}
        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_tool,
            patch(
                "src.aqueduct.engine.nodes.sql._run_trial_selects",
                return_value={
                    "errors": [],
                    "env_errors": ["SELECT #1: [WinError 10060] 连接尝试失败"],
                    "timeouts": [],
                    "blocked": [],
                    "passed": 0,
                    "tested": 1,
                },
            ),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            mock_tool.return_value.execute.return_value.success = True
            issues = _trial_run_issues(state)
        assert issues, "环境失败须落盘待确认标注，不得静默"
        assert all(i["severity"] == "Confirm" for i in issues), "平台不可达不得触发修复环"
        assert all(i["dimension"] == "试跑" for i in issues)
        assert all("环境" in i["message"] for i in issues)


# ── 维度 prompt（skill 层） ──────────────────────────────────────────────────


class TestDimensionPrompt:
    """CodeReviewDimensionSkill：维度名/focus 注入 + 上下文解析。"""

    def test_prompt_contains_focus_and_context(self):
        skill = CodeReviewDimensionSkill()
        context = SkillContext(
            input={
                "requirement_desc": "统计每日各城市订单量",
                "sql_content": _SQL,
                "design_scheme": _DESIGN,
                "ddl_content": _DDL,
                "validation_result": {"issues": []},
                "dimension": {
                    "key": "alignment",
                    "name": "需求与设计对齐",
                    "focus": "zz_focus_marker 逐项核对需求覆盖",
                },
            },
            state={},
        )
        result = skill.execute(context)
        assert result.success
        prompt = result.data["prompt"]
        assert "需求与设计对齐" in prompt
        assert "zz_focus_marker" in prompt
        assert "zz_design_marker" in prompt
        assert "zz_ddl_marker" in prompt

    def test_state_fallback_and_placeholder(self):
        """input 缺失从 state 兜底；两处都没有渲染占位，不泄漏 $变量。"""
        skill = CodeReviewDimensionSkill()
        context = SkillContext(
            input={
                "requirement_desc": "统计每日各城市订单量",
                "sql_content": _SQL,
                "dimension": {
                    "key": "logic",
                    "name": "逻辑正确性",
                    "focus": "zz_focus_marker",
                },
            },
            state={"design_scheme": _DESIGN},
        )
        result = skill.execute(context)
        assert result.success
        prompt = result.data["prompt"]
        assert "zz_design_marker" in prompt, "design_scheme 应从 state 兜底"
        assert prompt.count("未获取") >= 1, "缺失的 ddl_content 渲染占位"
        assert "$ddl_content" not in prompt
        assert "$dimension_name" not in prompt
        assert "$dimension_focus" not in prompt


# ── 拆分执行（并行 + 降级） ──────────────────────────────────────────────────


class TestReviewByDimensions:
    """_review_by_dimensions：3 维并行、固定顺序合并、失败降级。"""

    @staticmethod
    def _call_router(queues: dict[str, list[str]]):
        """按 prompt 中的维度名路由到各自的响应队列（识别即拆分的核心）。"""

        def fake_call_llm(state, task_type, prompt):
            for dim in _REVIEW_DIMENSIONS:
                if dim["name"] in prompt:
                    return queues[dim["key"]].pop(0)
            raise AssertionError(f"prompt 未识别维度: {prompt[:120]}")

        return fake_call_llm

    def test_merges_in_dimension_order(self):
        state = _make_state()
        queues = {
            d["key"]: [_dim_response(d["name"], ["- [Warning] w1"])] for d in _REVIEW_DIMENSIONS
        }
        with patch(
            "src.aqueduct.engine.nodes.review.call_llm",
            side_effect=self._call_router(queues),
        ):
            merged = _review_by_dimensions(state, _SQL, "test")

        positions = [merged.find(f"## 维度审查: {n}") for n in _DIM_NAMES]
        assert all(p >= 0 for p in positions), "每个维度一个章节"
        assert positions == sorted(positions), "章节顺序 = _REVIEW_DIMENSIONS 顺序"

    def test_invalid_response_retried_once(self):
        """无审查结论标记的响应（罐头错误）→ 重试一次，有效即接受。"""
        state = _make_state()
        queues = {d["key"]: [_dim_response(d["name"], [])] for d in _REVIEW_DIMENSIONS}
        queues["logic"] = ["网关拥塞 55 字符罐头错误", _dim_response("逻辑正确性", [])]
        calls: list[str] = []

        def fake_call_llm(st, task_type, prompt):
            calls.append(prompt)
            return self._call_router(queues)(st, task_type, prompt)

        with patch("src.aqueduct.engine.nodes.review.call_llm", side_effect=fake_call_llm):
            merged = _review_by_dimensions(state, _SQL, "test")

        assert len(calls) == 4, "3 维度 + 1 次重试"
        assert "审查降级" not in merged
        assert "逻辑正确性 — 分析" in merged

    def test_single_dimension_degrades(self):
        """单维两次无效 → 降级 banner + errors 记录，其余维度正常。"""
        state = _make_state()
        queues = {d["key"]: [_dim_response(d["name"], [])] for d in _REVIEW_DIMENSIONS}
        queues["standards"] = ["罐头错误A", "罐头错误B"]
        with patch(
            "src.aqueduct.engine.nodes.review.call_llm",
            side_effect=self._call_router(queues),
        ):
            merged = _review_by_dimensions(state, _SQL, "test")

        assert "[审查降级]" in merged
        assert "规范与影响" in merged, "降级章节仍保留维度名"
        assert "需求与设计对齐 — 分析" in merged, "未失败维度不受影响"
        assert any("规范与影响" in e for e in state["errors"]), "降级记 errors"

    def test_all_dimensions_fail_returns_none(self):
        """全部维度失败 → None（调用方走既有审查失败降级路径）。"""
        state = _make_state()
        queues = {d["key"]: ["罐头", "罐头"] for d in _REVIEW_DIMENSIONS}
        with patch(
            "src.aqueduct.engine.nodes.review.call_llm",
            side_effect=self._call_router(queues),
        ):
            assert _review_by_dimensions(state, _SQL, "test") is None


# ── node 接线 ────────────────────────────────────────────────────────────────


class TestNodeReviewWiring:
    """node_review：单块路径走拆分、Confirm 路由、分块路径不拆。"""

    def test_single_block_uses_dimension_split(self):
        """单语句 SQL → 3 次维度调用（每维一次），报告落盘。"""
        state = _make_state()
        queues = {d["key"]: [_dim_response(d["name"], [])] for d in _REVIEW_DIMENSIONS}
        saved: list[str] = []

        def fake_call_llm(st, task_type, prompt):
            assert task_type == "sql_review"
            return TestReviewByDimensions._call_router(queues)(st, task_type, prompt)

        with (
            patch("src.aqueduct.engine.nodes.review.call_llm", side_effect=fake_call_llm),
            patch(
                "src.aqueduct.engine.nodes.review.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "output/x.md",
            ),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
        ):
            node_review(state)

        assert saved == ["Phase5-test_审查报告.md"]
        assert state["_needs_fix_loop"] is False
        assert state.get("review_confirmations") == []

    def test_confirm_routed_not_fix_loop(self):
        """[Confirm] 进 review_confirmations，不进 _review_issues、不触发修复循环。"""
        state = _make_state()
        queues = {
            "alignment": [
                _dim_response("需求与设计对齐", ["- [Confirm] 源表无实付金额字段，口径需业务确认"])
            ],
            "logic": [_dim_response("逻辑正确性", [])],
            "standards": [_dim_response("规范与影响", ["- [Confirm] 状态码字典未知"])],
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
        ):
            node_review(state)

        assert state["_needs_fix_loop"] is False, "Confirm 不得触发修复循环"
        assert len(state["review_confirmations"]) == 2
        assert state.get("_review_issues") is None or state["_review_issues"] == []

    def test_critical_triggers_fix_loop(self):
        """[Critical]（代码可修复缺陷）照常触发修复循环，进 _review_issues。"""
        state = _make_state()
        queues = {
            "alignment": [_dim_response("需求与设计对齐", [])],
            "logic": [
                _dim_response("逻辑正确性", ["- [Critical] 除法未判零 (line 42) — 加 nullif"])
            ],
            "standards": [_dim_response("规范与影响", [])],
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
        ):
            node_review(state)

        assert state["_needs_fix_loop"] is True
        criticals = [i for i in state["_review_issues"] if i["severity"] == "Critical"]
        assert criticals == [
            {
                "severity": "Critical",
                "message": "除法未判零 (line 42) — 加 nullif",
                "dimension": "逻辑正确性",
            }
        ]
        assert state["review_confirmations"] == []

    def test_warning_only_no_false_max_iterations_log(self, caplog):
        """仅 Warning 时不得打"已达最大修复次数"假消息（perf11-check2 实录：
        Critical 走 halt 分支到不了该消息，历史 warning_count 恒 0 掩盖，解析
        契约修复后 warning>0 首次触发——消息对 fix_iterations=0 是谎言）。"""
        state = _make_state()
        queues = {
            d["key"]: [_dim_response(d["name"], ["- [Warning] w1"])] for d in _REVIEW_DIMENSIONS
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            caplog.at_level("INFO", logger="src.aqueduct.engine.nodes.review"),
        ):
            node_review(state)

        assert state["_needs_fix_loop"] is False
        logged = [r.getMessage() for r in caplog.records]
        assert any("跳过修复循环" in m for m in logged), "应有 Warning-only 跳过消息"
        assert not any("已达最大修复次数" in m for m in logged), "不得打假的最大轮数消息"

    def test_chunk_path_not_split(self):
        """>100 行多语句 → 分块路径（全量模板），不进维度拆分。"""
        state = _make_state()
        # 两条顶层语句各 60 行 → 121 行、2 块 → _should_parallel_review
        stmt = "\n".join(f"-- 注释行 {i}" for i in range(59)) + "\nselect 1;"
        state["sql_content"] = stmt + "\n" + stmt
        prompts: list[str] = []

        def fake_call_llm(st, task_type, prompt):
            prompts.append(prompt)
            return "审查结果"

        with (
            patch("src.aqueduct.engine.nodes.review.call_llm", side_effect=fake_call_llm),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            # 本机有真实登录态时长 SQL 会触发真实平台试跑——钉死离线
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
        ):
            mock_adapter.return_value.has_capability.return_value = False
            node_review(state)

        assert len(prompts) == 2, "2 块 = 2 次调用（非 3 维度拆分）"
        assert "[审查第 1/2 个 SQL 语句块，对应完整脚本第 1 行起" in prompts[0]


# ── 刀① 分块伪影治理（2026-09-18 run 5 复盘） ────────────────────────────────


class TestChunkBoundaryArtifacts:
    """分块审查的切分伪影：块边界截断误判 + 行号错位（run 5 残留 Critical
    约 1/4 为假阳性）。

    审查报告原话（逐字）：「块末尾 drop table if exists tmp_detail 语句不完整，
    缺少分号或后续子句……若完整文件中语句连续则可降级为切分伪影」；
    「校验器疑似对整个脚本而非本块执行了校验，行号完全无法对应」。

    契约：
    - 拆分消费掉的结尾分号在 prompt 中补回（块以完整语句呈现，模型不再
      把「无分号」判成「语句不完整」）
    - 校验结果按块重算（块内行号），整脚本校验结果不再进分块 prompt
    - prompt 头标注本块对应完整脚本的起始行（LLM 发现可与整脚本坐标互查）
    """

    def test_chunk_prompt_appends_missing_semicolon(self):
        """拆分消费掉结尾分号的块，prompt 中以完整语句呈现。"""
        from src.aqueduct.engine.nodes.review import _build_chunk_prompt

        state = _make_state()
        prompt = _build_chunk_prompt(state, "select a from t1", 1, 2)
        assert "select a from t1\n;" in prompt, "补回的分号应独占一行（防落在行尾注释内）"

    def test_chunk_prompt_no_double_semicolon(self):
        """块本身以分号结尾（如文件末块）→ 不得出现双分号。"""
        from src.aqueduct.engine.nodes.review import _build_chunk_prompt

        state = _make_state()
        prompt = _build_chunk_prompt(state, "select 1;", 2, 2)
        assert "select 1;;" not in prompt

    def test_chunk_prompt_validation_scoped_to_block(self):
        """校验结果按块重算：块内违规以块内行号呈现，整脚本发现不再进块 prompt。"""
        from src.aqueduct.engine.nodes.review import _build_chunk_prompt

        state = _make_state()
        state["validation_result"] = {
            "filename": "etl.sql",
            "error_count": 1,
            "warn_count": 0,
            "issues": [
                {
                    "level": "ERROR",
                    "message": "整脚本第 300 行的违规 zz_whole_script_marker",
                    "line": 300,
                }
            ],
        }
        block = "-- 块内首行触发 select * 违规\nselect * from dwd.dwd_order_detail_di where inc_day='20260101'"
        prompt = _build_chunk_prompt(state, block, 1, 2)
        assert "SELECT *" in prompt.upper() or "select *" in prompt, "块内违规应在本块 prompt"
        assert "zz_whole_script_marker" not in prompt, "整脚本校验发现不得进分块 prompt"

    def test_chunk_header_announces_global_start_line(self):
        """prompt 头标注本块对应完整脚本的起始行，校验结果行号口径同步声明。"""
        from src.aqueduct.engine.nodes.review import _build_chunk_prompt

        state = _make_state()
        prompt = _build_chunk_prompt(state, "select a from t1", 2, 3, start_line=120)
        assert "第 120 行" in prompt
        assert "块内行号" in prompt, "行号口径必须显式声明，否则模型仍按整脚本坐标猜"

    def test_split_blocks_with_offsets(self):
        """分块附带起始行号（1 基），供 prompt 头标注全局坐标。"""
        from src.aqueduct.engine.nodes.review import _split_sql_blocks_with_offsets

        sql = "-- header\nselect a from t1;\nselect b\nfrom t2;"
        blocks = _split_sql_blocks_with_offsets(sql)
        assert [b for b, _ in blocks] == ["-- header\nselect a from t1", "select b\nfrom t2"]
        assert [line for _, line in blocks] == [1, 3]

    def test_parallel_review_prompts_are_block_scoped(self):
        """接线：并行审查的每块 prompt 带分号补全 + 全局起始行标注。"""
        state = _make_state()
        # 块 1（59 行，末行 select a from t1;）接块 2（60 行起）
        stmt1 = "\n".join(f"-- 注释行 {i}" for i in range(58)) + "\nselect a from t1"
        stmt2 = "\n".join(f"-- 尾块注释 {i}" for i in range(58)) + "\nselect b from t2;"
        state["sql_content"] = stmt1 + ";\n" + stmt2
        prompts: list[str] = []

        def fake_call_llm(st, task_type, prompt):
            prompts.append(prompt)
            return "审查结果"

        with (
            patch("src.aqueduct.engine.nodes.review.call_llm", side_effect=fake_call_llm),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            # 本机有真实登录态时长 SQL 会触发真实平台试跑——钉死离线
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
        ):
            mock_adapter.return_value.has_capability.return_value = False
            node_review(state)

        assert len(prompts) == 2
        assert "select a from t1\n;" in prompts[0], "块 1 末尾补分号"
        assert "对应完整脚本第 1 行" in prompts[0], "块 1 起始行=1"
        assert "对应完整脚本第 60 行" in prompts[1], "块 2 起始行=语句行(含分号)+1"


class TestDdlColumnAlignment:
    """第七刀 7c：最终 INSERT select 与目标表 DDL 的确定性列对齐门禁。

    run 9 实录：唯一存活 Critical 是 LLM 审查发现（最终 select 8 列 vs
    DDL 11 列，缺 3 列 + 顺序错位），修复环 2 轮没修掉——列数/列序
    比对是纯机械活，LLM 审查不如确定性检查可靠。门禁在 review 层注入
    Critical（带 DDL 字段清单，修复环有构造性锚点），与 linter/试跑同构。
    """

    _DDL = """
    create table if not exists tmp_dw_demo.tmp_knight_base (
        emp_code string comment '员工编码',
        emp_name string comment '姓名',
        dept_code string comment '部门编码'
    );
    create table if not exists ads_dw_demo.ads_knight_weekly_di (
        emp_code string comment '员工编码',
        emp_name string comment '姓名',
        dept_code string comment '部门编码',
        position_name string comment '岗位',
        hire_date string comment '入职日期',
        is_new_emp tinyint comment '是否新员工'
    ) partitioned by (week_partition string);
    """

    @staticmethod
    def _insert(tbl: str, cols: list[str]) -> str:
        joiner = ",\n    "
        return (
            f"insert overwrite table {tbl} partition (week_partition = '2026-W24')\n"
            f"select\n    {joiner.join(cols)}\n"
            "from tmp_dw_demo.tmp_knight_base\nwhere dept_code is not null;"
        )

    def _issues(self, sql: str, ddl: str | None = None) -> list[dict[str, str]]:
        from src.aqueduct.engine.nodes.review import _ddl_column_alignment_issues

        state = _make_state() | {"sql_content": sql}
        if ddl is not None:
            state["ddl_content"] = ddl
        return _ddl_column_alignment_issues(state)

    def test_column_count_mismatch_is_critical_with_ddl_column_list(self):
        cols = ["emp_code", "concat(emp_name, 'x') as emp_name"]
        issues = self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL)
        assert len(issues) == 1, "8列 vs 6列类缺陷应报 1 条 Critical"
        assert issues[0]["severity"] == "Critical"
        assert issues[0]["dimension"] == "对齐"
        msg = issues[0]["message"]
        assert "2" in msg and "6" in msg, "消息含 select 列数与 DDL 列数"
        assert "position_name" in msg, "消息内嵌 DDL 字段清单（修复环构造性锚点）"
        assert "insert overwrite 按位置映射" in msg, "点名后果（错位写入）"

    def test_aligned_insert_passes(self):
        cols = [
            "emp_code",
            "emp_name",
            "dept_code",
            "position_name",
            "hire_date",
            "is_new_emp",
        ]
        assert self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL) == []

    def test_partition_column_not_counted_in_select(self):
        """分区字段在 partition (...) 子句，不进 select 列数比对。"""
        cols = [
            "emp_code",
            "emp_name",
            "dept_code",
            "position_name",
            "hire_date",
            "is_new_emp",
        ]
        sql = self._insert("ads_dw_demo.ads_knight_weekly_di", cols).replace(
            "partition (week_partition = '2026-W24')\n", ""
        )
        assert self._issues(sql, self._DDL) == []

    def test_expression_parens_do_not_inflate_count(self):
        """case when / 函数括号内的逗号不是列分隔符。

        列名门禁收紧后别名须与该位 DDL 列名同名同序（is_core_dept 这类
        自造名在 dept_code 位会被列名比对拦截——那是真错位，不是误报）。"""
        cols = [
            "emp_code",
            "emp_name",
            "nvl(dept_code, '未知') as dept_code",
            "coalesce(position_name, '未知') as position_name",
            "hire_date",
            "is_new_emp",
        ]
        assert self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL) == []

    def test_insert_target_not_in_ddl_skipped(self):
        """目标表不在 DDL（tmp CTAS 等）→ 不做列数比对（零误报原则）。

        7b 后未知目标不再整单静默：未插入的 DDL 产出表由 coverage 检查
        兜底报 Critical，但列数比对只对 DDL 在册目标生效。
        """
        cols = ["a", "b"]
        issues = self._issues(self._insert("tmp_dw_demo.tmp_other", cols), self._DDL)
        assert all("列数" not in i["message"] for i in issues), "未知目标表不做列数比对"

    def test_no_ddl_content_skipped(self):
        cols = ["a", "b"]
        # _make_state 默认带 zz_ddl_marker 夹具 DDL，须显式清空才走「DDL 缺失跳过」分支
        assert self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), "") == []

    def test_inline_comment_between_columns_ignored(self):
        cols = [
            "emp_code, -- 员工编码",
            "emp_name",
            "dept_code",
            "position_name",
            "hire_date",
            "is_new_emp",
        ]
        assert self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL) == []

    def test_node_review_injects_alignment_critical(self):
        """接线：对齐 Critical 进审查 issues 触发修复循环（与 linter 同路）。"""
        from src.aqueduct.engine.nodes.review import node_review

        state = _make_state() | {
            "sql_content": self._insert(
                "ads_dw_demo.ads_knight_weekly_di", ["emp_code", "emp_name"]
            ),
            "ddl_content": self._DDL,
        }
        with (
            patch("src.aqueduct.engine.nodes.review.call_llm", return_value="审查结论: 无问题"),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
        ):
            mock_adapter.return_value.has_capability.return_value = False
            node_review(state)
        dims = {i["dimension"] for i in state["_review_issues"]}
        assert "对齐" in dims, "对齐发现应进 _review_issues 触发修复循环"

    def test_name_mismatch_at_position_is_critical(self):
        """run 9（UI）二次实录：列数对齐但输出别名 wb_cnt 系缩写 vs DDL
        waybill_cnt 系全称——insert 按位置映射，列名错位=语义错位写入。
        列数门禁对此沉默，LLM 审查抓到后修复环没 DDL 锚点修不齐 → halt。
        确定性列名比对：同名同序契约下逐位核对，错位报 Critical。"""
        cols = [
            "emp_code",
            "emp_name",
            "dept_code",
            "coalesce(position_name, '未知') as position_nm",  # ≠ position_name
            "hire_date",
            "is_new_emp",
        ]
        issues = self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL)
        assert len(issues) == 1, "列数匹配但列名错位应报 1 条 Critical"
        assert issues[0]["severity"] == "Critical"
        msg = issues[0]["message"]
        assert "position_nm" in msg and "position_name" in msg, "消息点名 select 名与 DDL 名"
        assert "hire_date" in msg, "消息内嵌 DDL 字段清单（修复环构造性锚点）"

    def test_bare_column_name_mismatch_detected(self):
        """裸列（无 as 别名）同样参与逐位列名比对。"""
        cols = [
            "emp_code",
            "emp_name",
            "dept_cd",  # 裸列 ≠ DDL dept_code
            "position_name",
            "hire_date",
            "is_new_emp",
        ]
        issues = self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL)
        assert len(issues) == 1
        assert "dept_cd" in issues[0]["message"] and "dept_code" in issues[0]["message"]

    def test_unaliased_expression_position_skipped(self):
        """未别名表达式无可比名 → 该位跳过（零误报原则），其余位正常比对。"""
        cols = [
            "emp_code",
            "emp_name",
            "dept_code",
            "position_name",
            "hire_date",
            "case when dept_code = 'D01' then 1 else 0 end",  # 未别名表达式
        ]
        assert self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL) == []

    def test_table_qualified_column_name_stripped(self):
        """t.emp_code 形态取末段标识符比对。"""
        cols = [
            "b.emp_code",
            "b.emp_name",
            "b.dept_code",
            "b.position_name",
            "b.hire_date",
            "b.is_new_emp",
        ]
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di "
            "partition (week_partition = '2026-W24')\n"
            "select\n    " + ",\n    ".join(cols) + "\n"
            "from tmp_dw_demo.tmp_knight_base b\nwhere b.dept_code is not null;"
        )
        assert self._issues(sql, self._DDL) == []

    def test_name_mismatch_all_positions_listed(self):
        """多位错位一次列全（修复环一轮改齐，不逐位消耗修复预算）。"""
        cols = [
            "emp_code",
            "emp_nm",
            "dept_cd",
            "pos_name",
            "hire_dt",
            "is_new",
        ]
        issues = self._issues(self._insert("ads_dw_demo.ads_knight_weekly_di", cols), self._DDL)
        assert len(issues) == 1
        msg = issues[0]["message"]
        for ddl_name in ("emp_name", "dept_code", "position_name", "hire_date", "is_new_emp"):
            assert ddl_name in msg, f"DDL 列名 {ddl_name} 应在锚点清单里"


class TestDdlDeliveryCoverage:
    """第七刀 7b（修正定性）：DDL 产出表缺 insert overwrite = 交付缺表。

    run 9 实录：manifest keyword fail（day 表名 / hl_scene_type 缺失）
    最初定性为「keyword 检查脆弱」，核对产物后推翻——最终 SQL 只有
    小时表一条 INSERT，day 表（SQL-1）整个缺失，keyword 检查抓的是真
    缺陷。确定性门禁延伸：DDL 非临时表没有对应 insert overwrite 目标 →
    Critical（tmp_ 前缀表由 CTAS 落地，不在其列）。
    """

    _DDL = """
    create table if not exists ads_dw_demo.ads_knight_weekly_di (
        emp_code string comment '员工编码',
        dept_code string comment '部门编码'
    ) partitioned by (inc_day string);
    create table if not exists ads_dw_demo.ads_knight_weekly_hour_di (
        emp_code string comment '员工编码',
        hour_bucket string comment '小时桶'
    ) partitioned by (inc_day string);
    """

    def _issues(self, sql: str, ddl: str = _DDL) -> list[dict[str, str]]:
        from src.aqueduct.engine.nodes.review import _ddl_column_alignment_issues

        return _ddl_column_alignment_issues(
            _make_state() | {"sql_content": sql, "ddl_content": ddl}
        )

    def test_ddl_table_without_insert_is_critical(self):
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    dept_code\n"
            "from tmp_dw_demo.tmp_base\nwhere inc_day = '1';"
        )
        issues = self._issues(sql)
        assert len(issues) == 1, "hour 表缺 insert 应报 1 条 Critical"
        assert issues[0]["severity"] == "Critical"
        assert "ads_knight_weekly_hour_di" in issues[0]["message"], "点名缺交付的表"
        assert "无对应 insert overwrite" in issues[0]["message"]

    def test_all_ddl_tables_inserted_passes(self):
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    dept_code\nfrom tmp_dw_demo.tmp_base\nwhere inc_day = '1';\n"
            "insert overwrite table ads_dw_demo.ads_knight_weekly_hour_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    hour_bucket\nfrom tmp_dw_demo.tmp_base\nwhere inc_day = '1';"
        )
        assert self._issues(sql) == []

    def test_tmp_prefix_table_without_insert_skipped(self):
        ddl = """
        create table if not exists tmp_dw_demo.tmp_knight_base (
            emp_code string comment '员工编码'
        );
        create table if not exists ads_dw_demo.ads_knight_weekly_di (
            emp_code string comment '员工编码'
        ) partitioned by (inc_day string);
        """
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di partition (inc_day = '1')\n"
            "select\n    emp_code\nfrom dwd.src\nwhere inc_day = '1';"
        )
        assert self._issues(sql, ddl) == [], "tmp_ 前缀表由 CTAS 落地，不要求 insert"

    def test_dws_intermediate_table_without_insert_is_warning(self):
        """第十八刀(c) run 24 实录：DWS 中间层缺 insert 降为 Warning——

        Phase 2 设计了 DWS 中间表、Phase 4 走模板明确允许的「多层合并」
        （DWD+DWS 合并进 ADS），run 24 的 3 条 Critical 全是这类设计偏离
        而非真缺交付（两个真实 ADS INSERT 列数全对）。ADS 最终产出表缺失
        仍保持 Critical（run 9 真缺陷不放松）；未知前缀保守默认 Critical。
        """
        ddl = (
            self._DDL
            + """
        create table if not exists dm_dw_demo.dws_knight_weekly_agg_di (
            dept_code string comment '部门编码'
        ) partitioned by (inc_day string);
        """
        )
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    dept_code\n"
            "from tmp_dw_demo.tmp_base\nwhere inc_day = '1';\n"
            "insert overwrite table ads_dw_demo.ads_knight_weekly_hour_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    hour_bucket\nfrom tmp_dw_demo.tmp_base\nwhere inc_day = '1';"
        )
        issues = self._issues(sql, ddl)
        dws_issues = [i for i in issues if "dws_knight_weekly_agg_di" in i["message"]]
        assert len(dws_issues) == 1, "DWS 中间表缺 insert 应报 1 条"
        assert dws_issues[0]["severity"] == "Warning", "中间层降 Warning，不进修复环"
        assert "多层合并" in dws_issues[0]["message"], "说明降级依据供人工判断"

    def test_unknown_prefix_table_without_insert_stays_critical(self):
        """非 ads_ 也非已知中间层前缀 → 保守默认 Critical（不放松 run 9 防护）。"""
        ddl = (
            self._DDL
            + """
        create table if not exists report_dw_demo.rpt_knight_weekly (
            dept_code string comment '部门编码'
        ) partitioned by (inc_day string);
        """
        )
        sql = (
            "insert overwrite table ads_dw_demo.ads_knight_weekly_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    dept_code\n"
            "from tmp_dw_demo.tmp_base\nwhere inc_day = '1';\n"
            "insert overwrite table ads_dw_demo.ads_knight_weekly_hour_di partition (inc_day = '1')\n"
            "select\n    emp_code,\n    hour_bucket\nfrom tmp_dw_demo.tmp_base\nwhere inc_day = '1';"
        )
        issues = self._issues(sql, ddl)
        rpt_issues = [i for i in issues if "rpt_knight_weekly" in i["message"]]
        assert len(rpt_issues) == 1
        assert rpt_issues[0]["severity"] == "Critical"


class TestTrialSelectsStagingTableBlocked:
    """第八刀 8a：承接表依赖改判——脚本自建表的 Table not found 不是 SQL 缺陷。

    run 10 实录：day 表回归后 SQL 改用 tmp 承接表策略（前置 drop+create...
    as select），试跑门禁只单句执行 SELECT，承接表从未被创建 → 3 条
    Table not found Critical 全部修复环结构性修不掉，2 轮空转 → halt。
    与 6b 同构：错误对 SQL 语义无罪，门禁不得注入修不掉的 Critical。
    """

    _SQL_WITH_STAGING = (
        "drop table if exists tmp_dm_pd.tmp_knight_dtl_0601_0607;\n"
        "create table tmp_dm_pd.tmp_knight_dtl_0601_0607 as\n"
        "select emp_code from dwd.detail where inc_day = '1';\n"
        "insert overwrite table ads.t partition (inc_day = '1')\n"
        "select emp_code, count(1) as cnt from tmp_dm_pd.tmp_knight_dtl_0601_0607 group by emp_code;"
    )

    def _trial(self, error: str, sql: str) -> dict:
        from src.aqueduct.engine.nodes.sql import _run_trial_selects

        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_get_tool,
        ):
            mock_adapter.return_value.has_capability.return_value = True
            exec_result = MagicMock()
            exec_result.success = False
            exec_result.error = error
            mock_get_tool.return_value.execute.return_value = exec_result
            return _run_trial_selects(sql)

    def test_table_not_found_of_self_created_is_blocked(self):
        err = (
            "提交失败: {'ok': False, 'message': \"SemanticException [Error 10001]: "
            "Table not found 'tmp_knight_dtl_0601_0607'\"}"
        )
        trial = self._trial(err, self._SQL_WITH_STAGING)
        assert trial["errors"] == [], "自建承接表缺失不是 SQL 硬失败"
        assert len(trial["blocked"]) == 1 and "SELECT #1" in trial["blocked"][0]
        assert trial["passed"] == trial["tested"], "改判语句计入通过"

    def test_table_not_found_unknown_still_error(self):
        err = "SemanticException [Error 10001]: Table not found 'totally_absent_tbl'"
        trial = self._trial(err, "select a from totally_absent_tbl;")
        assert len(trial["errors"]) == 1, "脚本外表缺失仍进 errors（Critical）"
        assert trial["blocked"] == []

    def test_review_gate_blocked_is_confirm(self):
        from src.aqueduct.engine.nodes.review import _trial_run_issues

        state = _make_state() | {"sql_content": self._SQL_WITH_STAGING}
        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_tool,
            patch(
                "src.aqueduct.engine.nodes.sql._run_trial_selects",
                return_value={
                    "errors": [],
                    "timeouts": [],
                    "blocked": ["SELECT #1: Table not found 'tmp_knight_dtl_0601_0607'"],
                    "passed": 1,
                    "tested": 1,
                },
            ),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            mock_tool.return_value.execute.return_value.success = True
            issues = _trial_run_issues(state)
        assert issues, "改判须落盘待确认标注，不得静默"
        assert all(i["severity"] == "Confirm" for i in issues), "承接表依赖不触发修复环"
        assert all(i["dimension"] == "试跑" for i in issues)
        assert "承接表" in issues[0]["message"]


class TestDdlAlignmentDynamicPartition:
    """第八刀 8c：动态分区 insert 的分区列不参与列数比对。

    run 10/11 实录：5 条「列数不一致」全是整齐 +1——insert 用动态分区
    `partition (inc_day)`（不带值），此形态 select 末尾必须携带分区列，
    SQL 完全正确；门禁把分区列计入 select 列数 → 假 Critical 修复环
    修不掉（2 轮空转 halt）。静态分区（partition (p = 'v')）多选分区列
    仍应报错。
    """

    _DDL = """
    create table if not exists dm.dws_t (
        emp_code string comment '工号',
        dept_code string comment '部门'
    ) partitioned by (inc_day string);
    """

    def _issues(self, sql: str) -> list[dict[str, str]]:
        from src.aqueduct.engine.nodes.review import _ddl_column_alignment_issues

        return _ddl_column_alignment_issues(
            _make_state() | {"sql_content": sql, "ddl_content": self._DDL}
        )

    def test_dynamic_partition_column_in_select_passes(self):
        """动态分区 partition (inc_day)：select 携带分区列 = 正确形态。"""
        sql = (
            "insert overwrite table dm.dws_t partition (inc_day)\n"
            "select\n    emp_code,\n    dept_code,\n    inc_day\n"
            "from tmp_dm_pd.tmp_t;"
        )
        assert self._issues(sql) == []

    def test_static_partition_extra_column_still_flagged(self):
        """静态分区 partition (inc_day = 'x')：select 多带分区列仍是真错。"""
        sql = (
            "insert overwrite table dm.dws_t partition (inc_day = '1')\n"
            "select\n    emp_code,\n    dept_code,\n    inc_day\n"
            "from tmp_dm_pd.tmp_t;"
        )
        issues = self._issues(sql)
        assert len(issues) == 1 and "3" in issues[0]["message"] and "2" in issues[0]["message"]


# ── 第二十一刀：审查语法类 Critical 的 oracle 改判（run 31 实录）──────────────
# run 31（2026-10-13）实录：终审 2 个 Critical（「work_hours_before_13h 表达式
# 残缺」「ao 子查询块整体残缺」）经 3 轮修复无法收敛触发 [终止]——事后逐字节
# 核对磁盘 SQL：两处均完好（表达式完整、子查询结构齐全），sqlglot 全量解析
# 通过。审查 LLM 幻觉语法缺陷 → 修复循环治不存在的病 → 轮次耗尽 halt。
# 契约：LLM 来源的 Critical 若消息声称语法级残缺（残缺/断裂/语法/无法编译/
# 编译失败/截断/非法/缺失比较条件），先过 sqlglot（hive 方言）机械解析——
# 解析干净 → 降级 Confirm（[oracle改判] 前缀）进人工确认清单，不再喂修复循环；
# 解析器也报错 → 保持 Critical（oracle 与审查一致，真问题）。确定性来源
# （试跑/linter/DDL 对齐）不参与改判。oracle 失能（sqlglot 缺失/开关关闭）
# 时一切照旧。


class TestParseOracleAdjudication:
    """node_review：语法声称 Critical 的机械改判接线。"""

    def _run_node_review(self, logic_issues: list[str], sql: str | None = None) -> dict:
        state = _make_state()
        if sql is not None:
            state["sql_content"] = sql
        queues = {
            "alignment": [_dim_response("需求与设计对齐", [])],
            "logic": [_dim_response("逻辑正确性", logic_issues)],
            "standards": [_dim_response("规范与影响", [])],
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
        ):
            node_review(state)
        return state

    def test_hallucinated_syntax_critical_downgraded(self):
        """run 31 同款：声称表达式残缺但 SQL 解析干净 → 降级 Confirm 不进修复环。"""
        state = self._run_node_review(
            [
                "- [Critical] work_hours_before_13h 表达式残缺："
                "sum(case when substr(hour_bucket, 1, 2)  0 then 1 else 0 end) "
                "缺失 '< '13'' 比较条件（注释声称 Critical#6 修复补全比较条件）"
            ]
        )
        assert state["_needs_fix_loop"] is False, "幻觉语法 Critical 不得触发修复循环"
        adjudicated = [c for c in state["review_confirmations"] if "[oracle改判]" in c["message"]]
        assert len(adjudicated) == 1, "降级项须带 [oracle改判] 前缀进人工确认清单"
        remaining = [
            i for i in state.get("_review_issues") or [] if i["severity"].lower() == "critical"
        ]
        assert remaining == [], "降级后不得残留 Critical"

    def test_subquery_break_claim_downgraded(self):
        """run 31 第二条同款：声称子查询断裂 → 同样降级。"""
        state = self._run_node_review(
            [
                "- [Critical] ao 子查询块整体残缺：sum(case when ecom_aoi_vol "
                "之后直接跳到派件分支的 where 尾巴，select/from/group by 整段缺失，"
                "当前 SQL 语法非法无法编译"
            ]
        )
        assert state["_needs_fix_loop"] is False

    def test_nonsyntax_critical_not_adjudicated(self):
        """非语法声称的 Critical（除法判零）不碰 oracle，照常触发修复循环。"""
        with patch("src.aqueduct.engine.nodes.review._parse_sql_oracle") as oracle_mock:
            state = self._run_node_review(["- [Critical] 除法未判零 (line 42) — 加 nullif"])
        oracle_mock.assert_not_called()
        assert state["_needs_fix_loop"] is True

    def test_parser_agrees_broken_keeps_critical(self):
        """解析器也报错 → 审查与 oracle 一致，保持 Critical 触发修复循环。"""
        with patch(
            "src.aqueduct.engine.nodes.review._parse_sql_oracle",
            return_value=["Line 1, Col: 49: Expected END after CASE"],
        ):
            state = self._run_node_review(
                ["- [Critical] work_hours_before_13h 表达式残缺，缺失 '< '13'' 比较条件"]
            )
        assert state["_needs_fix_loop"] is True

    def test_oracle_unavailable_keeps_critical(self):
        """sqlglot 不可用（oracle 返回 None）→ 不改判，照旧触发修复循环。"""
        with patch(
            "src.aqueduct.engine.nodes.review._parse_sql_oracle",
            return_value=None,
        ):
            state = self._run_node_review(["- [Critical] work_hours_before_13h 表达式残缺"])
        assert state["_needs_fix_loop"] is True


class TestParseSqlOracle:
    """_parse_sql_oracle：机械解析 oracle 的方向性契约（干净=[]/残缺=报错）。"""

    def test_clean_sql_returns_empty(self):
        from src.aqueduct.engine.nodes.review import _parse_sql_oracle

        assert (
            _parse_sql_oracle(
                "select sum(case when substr(hour_bucket, 1, 2) < '13' "
                "and hour_total_volume > 0 then 1 else 0 end) as x from t;"
            )
            == []
        )

    def test_broken_expression_reports_error(self):
        from src.aqueduct.engine.nodes.review import _parse_sql_oracle

        result = _parse_sql_oracle(
            "select sum(case when substr(hour_bucket, 1, 2)  0 then 1 else 0 end) as x from t;"
        )
        assert result, "缺失比较条件的表达式必须被解析器抓到"

    def test_multistatement_one_broken_reports(self):
        from src.aqueduct.engine.nodes.review import _parse_sql_oracle

        result = _parse_sql_oracle("select a from t; select sum(case when x  1 then 1 end) from u;")
        assert result


class TestHaltFollowupChecklist:
    """第二十二刀（run 33 实录）：halt 时产出人工跟进清单交接单。

    run 33 终局：AOI 分母口径 Critical（无 oracle 语义类）2 轮修不动 →
    [终止] 只剩一行日志，「转人工」没有承接机制。修法：halt 分支落
    `Phase5-{req}_人工跟进清单.md`——终止原因 + 未解决 Critical 清单 +
    待确认事项（含 [oracle改判] 降级项）+ 交接物指引，让 enforce 终态
    从「管道终止」变成「管道终止 + 交接单」。
    """

    def _run_halt(self, logic_issues: list[str]):
        import pytest as _pytest

        from src.aqueduct.exceptions import WorkflowHaltError

        state = _make_state()
        saved: list[tuple[str, str]] = []
        queues = {
            "alignment": [_dim_response("需求与设计对齐", [])],
            "logic": [_dim_response("逻辑正确性", logic_issues)],
            "standards": [_dim_response("规范与影响", [])],
        }

        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch(
                "src.aqueduct.engine.nodes.review.save_artifact",
                side_effect=lambda st, name, content: (
                    saved.append((name, content)) or "output/x.md"
                ),
            ),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            patch("src.aqueduct.config.settings.get_settings") as gs,
        ):
            gs.return_value.review_enforce = True
            gs.return_value.max_fix_iterations = 0  # 首轮 Critical 即 halt
            gs.return_value.review_parse_oracle = True
            with _pytest.raises(WorkflowHaltError):
                node_review(state)
        return saved, state

    def test_halt_writes_followup_checklist(self):
        """halt 分支必须落交接单：终止原因 + 未解决 Critical + 确认事项。"""
        saved, _ = self._run_halt(["- [Critical] 除法未判零 (line 42) — 加 nullif"])
        checklist = [(n, c) for n, c in saved if "人工跟进清单" in n]
        assert len(checklist) == 1, "halt 必须产出人工跟进清单"
        name, content = checklist[0]
        assert name == "Phase5-test_人工跟进清单.md"
        assert "除法未判零" in content, "未解决 Critical 须带原文进清单"
        assert "终止原因" in content and "未解决 Critical" in content

    def test_no_halt_no_checklist(self):
        """无 Critical 不 halt → 不产出交接单（正常路径零开销）。"""
        state = _make_state()
        saved: list[str] = []
        queues = {
            "alignment": [_dim_response("需求与设计对齐", [])],
            "logic": [_dim_response("逻辑正确性", [])],
            "standards": [_dim_response("规范与影响", ["- [Confirm] 状态码字典未知"])],
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch(
                "src.aqueduct.engine.nodes.review.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "output/x.md",
            ),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
        ):
            node_review(state)

        assert state["_needs_fix_loop"] is False
        assert not [n for n in saved if "人工跟进清单" in n], "非 halt 不得产出交接单"

    def test_checklist_includes_confirmations(self):
        """交接单须带待人工确认事项（含 [oracle改判] 降级项）。"""
        saved, _ = self._run_halt(["- [Critical] 除法未判零 (line 42) — 加 nullif"])
        _, content = next((n, c) for n, c in saved if "人工跟进清单" in n)
        assert "待人工确认事项" in content

    def test_checklist_no_double_prefix(self):
        """run 34 实录：确定性消息自带 [试跑] 前缀，不得再叠维度双前缀。"""
        from src.aqueduct.engine.nodes.review import _save_halt_followup

        saved: list[tuple[str, str]] = []
        state = {
            "metadata": {"requirement_name": "test"},
            "review_confirmations": [],
            "errors": [],
            "artifacts": [],
        }
        with patch(
            "src.aqueduct.engine.nodes.review.save_artifact",
            side_effect=lambda st, name, content: saved.append((name, content)) or "output/x.md",
        ):
            _save_halt_followup(
                state,
                "test",
                [
                    {
                        "severity": "Critical",
                        "dimension": "试跑",
                        "message": "[试跑] SELECT #1 编译失败",
                    }
                ],
                "[终止] 测试终止",
            )
        _, content = next((n, c) for n, c in saved if "人工跟进清单" in n)
        assert "1. [试跑] SELECT #1 编译失败" in content, "不得出现 [试跑] [试跑] 双前缀"


class TestDdlPartitionDuplicateGate:
    """DDL 同名重复列门禁（converge-20261106 振荡实录）。

    inc_day 同时声明为普通列与分区列 → Hive 建表直接报错；7c 对齐门禁
    会据坏 DDL 推出错误期望列数，修复环反复改写 select 永远修不好 → 3 轮
    耗尽 halt。门禁把「坏 DDL」单独报成 Critical（建表锚词触发 DDL 修复
    通道），并让对齐门禁跳过该表。
    """

    _DDL_DUP = """
    create table dw_demo.dws_order_daily_stat_di (
        inc_day string comment '统计日期',
        order_count bigint comment '订单数'
    )
    partitioned by (inc_day string)
    ;
    """

    _DDL_OK = """
    create table dw_demo.dws_order_daily_stat_di (
        order_count bigint comment '订单数'
    )
    partitioned by (inc_day string)
    ;
    """

    def test_duplicate_partition_column_detected(self):
        from src.aqueduct.engine.nodes.review import _ddl_duplicate_partition_cols

        assert _ddl_duplicate_partition_cols(self._DDL_DUP) == {
            "dw_demo.dws_order_daily_stat_di": ["inc_day"]
        }

    def test_clean_ddl_no_duplicate(self):
        from src.aqueduct.engine.nodes.review import _ddl_duplicate_partition_cols

        assert _ddl_duplicate_partition_cols(self._DDL_OK) == {}

    def test_issue_carries_creation_anchor(self):
        """消息必须带「建表」锚词——修复环 DDL 通道据此触发。"""
        from src.aqueduct.engine.nodes.review import _ddl_partition_duplicate_issues

        issues = _ddl_partition_duplicate_issues({"ddl_content": self._DDL_DUP})
        assert len(issues) == 1
        assert issues[0]["severity"] == "Critical"
        assert "建表" in issues[0]["message"]
        assert "PARTITIONED BY" in issues[0]["message"]

    def test_alignment_gate_skips_duplicate_table(self):
        """坏 DDL 的表不做列对齐比对（期望列数由坏 DDL 推导 = 不可满足噪声）。"""
        from src.aqueduct.engine.nodes.review import _ddl_column_alignment_issues

        sql = (
            "insert overwrite table dw_demo.dws_order_daily_stat_di "
            "partition (inc_day = '20260101')\nselect order_count from t"
        )
        state = {"ddl_content": self._DDL_DUP, "sql_content": sql}
        assert _ddl_column_alignment_issues(state) == []

    def test_duplicate_ddl_flows_into_review_issues(self):
        """node_review 把 DDL 有效性发现并入 _review_issues（触发修复环）。"""
        state = _make_state()
        state["ddl_content"] = self._DDL_DUP
        state["sql_content"] = (
            "insert overwrite table dw_demo.dws_order_daily_stat_di "
            "partition (inc_day = '20260101')\nselect order_count from t"
        )
        queues = {
            "alignment": [_dim_response("需求与设计对齐", [])],
            "logic": [_dim_response("逻辑正确性", [])],
            "standards": [_dim_response("规范与影响", [])],
        }
        with (
            patch(
                "src.aqueduct.engine.nodes.review.call_llm",
                side_effect=TestReviewByDimensions._call_router(queues),
            ),
            patch("src.aqueduct.engine.nodes.review.save_artifact", return_value="output/x.md"),
            patch("src.aqueduct.engine.nodes.review.start_dqc_speculative"),
            patch("src.aqueduct.engine.nodes.review.start_knowledge_speculative"),
            patch("src.aqueduct.config.settings.get_settings") as gs,
        ):
            gs.return_value.review_enforce = True
            gs.return_value.max_fix_iterations = 3
            gs.return_value.review_parse_oracle = True
            node_review(state)

        msgs = [i.get("message", "") for i in state.get("_review_issues", [])]
        assert any("建表语句" in m and "inc_day" in m for m in msgs), "重复列 Critical 注入"


class TestConvergenceAwareBudget:
    """收敛感知预算（converge-20261110 实录）：Critical 严格下降就继续修。

    case 3 逐轮 18→15→6→4 被固定 3 轮卡死；case 2 3→2→2→2 平台期应早停。
    判据：历史严格下降 → 超出 max_fix_iterations 仍放行（硬上限 5）；
    平台期/回升 → 按原 max 轮数 halt。
    """

    def test_decide_extends_budget_while_decreasing(self):
        from src.aqueduct.engine.nodes.review import _decide_fix_budget

        # 历史 [18,15,6]，本轮 4 → 严格下降，fix_iterations=3(max) 仍放行
        assert _decide_fix_budget([18, 15, 6, 4], fix_iterations=3, max_rounds=3) == "fix"
        # 已到硬上限 5 → 不再放行
        assert _decide_fix_budget([18, 15, 6, 4, 3], fix_iterations=5, max_rounds=3) == "halt"
        # 平台期 2→2 → halt
        assert _decide_fix_budget([3, 2, 2], fix_iterations=3, max_rounds=3) == "halt"
        # 回升 4→7 → halt
        assert _decide_fix_budget([4, 7], fix_iterations=3, max_rounds=3) == "halt"
        # 未达 max 一律 fix（保持既有语义）
        assert _decide_fix_budget([5], fix_iterations=0, max_rounds=3) == "fix"


class TestTrialEnvironmentalTableNotFoundGate:
    """管道侧：纯 Table not found 改判 Confirm（环境性），不 halt。

    converge-20261112 实录：case 1 唯一存活 Critical 是
    `Table not found 'dwd_order_info_di'`（demo 表不在租户），平台期
    halt 后 eval 全灭——与记分卡「纯缺表判环境性 skip」必须同源。
    混合错误（缺表+语法错）仍 Critical。
    """

    def _issues(self, errors: list[str]):
        from src.aqueduct.engine.nodes.review import _trial_run_issues

        state = _make_state() | {"sql_content": _SQL + " group by city having count(1) > 0"}
        with (
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
            patch("src.aqueduct.tools.registry.get_tool") as mock_tool,
            patch(
                "src.aqueduct.engine.nodes.sql._run_trial_selects",
                return_value={"errors": errors, "passed": 0, "tested": len(errors)},
            ),
        ):
            mock_adapter.return_value.has_capability.return_value = True
            mock_tool.return_value.execute.return_value.success = True
            return _trial_run_issues(state)

    def test_all_table_not_found_downgraded_to_confirm(self):
        issues = self._issues(
            [
                "SELECT #1: 提交失败: SemanticException [Error 10001]: "
                "Line 29:13 Table not found 'dwd_order_info_di'",
                "SELECT #2: 提交失败: SemanticException [Error 10001]: "
                "Table not found 'dim_customer_info_df'",
            ]
        )
        assert issues, "环境性缺表仍要进人工确认清单（不能静默）"
        assert all(i["severity"] == "Confirm" for i in issues)
        assert "环境" in issues[0]["message"]
        assert "dwd_order_info_di" in issues[0]["message"]

    def test_mixed_errors_keep_critical(self):
        issues = self._issues(
            [
                "SELECT #1: Table not found 'x'",
                "SELECT #2: Invalid column reference 'y'",
            ]
        )
        assert any(i["severity"] == "Critical" for i in issues), "混合错误必须保持 Critical"

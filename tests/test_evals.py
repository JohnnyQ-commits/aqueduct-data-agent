"""评估层测试 — src/aqueduct/evals.py（Agent 测试阶段 1：最小评估闭环）。

评估 = 跑管道 + 门禁重组为评分卡。本文件全部密封（无 LLM、无数据平台）：
- load_manifest：manifest.json 解析与缺省值
- score_case：七类检查（产物完整 / 结构契约 / 关键内容 / 规范 linter /
  DQC 用例 / 真实试跑 / 管道错误）的通过、失败、跳过路径
- render_scorecard：评分卡渲染
- run_evals：注入假管道的编排（真实管道由 scripts/run_evals.py 冒烟）

评分器直接复用门禁实现（_lint_sql_issues / validate_structure /
_parse_dqc_sql / _trial_run_issues），不复制逻辑。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.aqueduct.evals import (
    EvalCase,
    design_quality_metrics,
    load_manifest,
    render_scorecard,
    run_evals,
    score_case,
)

# ---------------------------------------------------------------- fixtures --


@pytest.fixture(autouse=True)
def _seal_trial_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """全文件密封：默认关闭真实试跑开关。

    本机 .env 带平台凭证时 execution_enabled 为 True，score_case 会经
    _trial_run_issues 真连数据平台（health_check + LIMIT 10 试跑）——
    单测绝不能依赖网络与 cookie 有效性。试跑专项测试自行覆盖为 True。
    """
    monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: False)


# linter 干净的 Phase4 SQL：小写关键字 / 无 CTE / 分区过滤 / case-when 除法保护（nullif 平台不支持，检查 12）
GOOD_SQL = """\
-- 需求: demo 订单日统计
insert overwrite table dw_demo.dws_order_daily_stat
partition (inc_day = '$[time(yyyyMMdd,-1d)]')
select
    city,
    count(distinct order_id) as order_count,
    sum(pay_amount) / case when count(distinct customer_id) = 0 then null else count(distinct customer_id) end as avg_amount
from dw_demo.dwd_order_info_di
where inc_day = '$[time(yyyyMMdd,-1d)]'
group by city
;
"""

# linter 必报 Critical 的 SQL：大写关键字 + CTE
BAD_SQL = """\
-- 需求: demo 订单日统计（反面教材）
WITH base AS (
    SELECT city, order_id, pay_amount FROM dw_demo.dwd_order_info_di
)
INSERT OVERWRITE TABLE dw_demo.dws_order_daily_stat PARTITION (inc_day = '20260901')
SELECT city, COUNT(order_id) AS order_count FROM base GROUP BY city;
"""

# 12 条带 `-- [...]` 头的 DQC 用例（阈值 10）
DQC_SQL = (
    "\n".join(
        f"-- [完整性-检查{i}]\n"
        f"select count(*) from dw_demo.dws_order_daily_stat "
        f"where inc_day = '20260901' and city is not null;"
        for i in range(12)
    )
    + "\n"
)

REQUIRED_ARTIFACTS = [
    "Phase1-需求理解摘要.md",
    "Phase2-设计方案.md",
    "Phase3-表结构.sql",
    "Phase4-demo.sql",
    "Phase5-数据质量测试.sql",
    "Phase6-Design.md",
    "Phase6-知识沉淀.md",
]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_case(**overrides) -> EvalCase:
    base = {
        "name": "demo_case",
        "requirement": "cases/demo.md",
        "scenario": "greenfield",
        "required_artifacts": REQUIRED_ARTIFACTS,
        "required_keywords": {"Phase3-表结构.sql": ["order_count", "inc_day"]},
        "min_dqc_cases": 10,
    }
    base.update(overrides)
    return EvalCase(**base)


def _write_good_artifacts(out: Path) -> None:
    _write(
        out / "Phase1-需求理解摘要.md",
        "# 需求理解摘要\n\n- 目标表：dw_demo.dws_order_daily_stat\n\n"
        "### 待确认问题\n- Q1: 统计粒度是否为城市？\n\n"
        "### 字段语义勘误\n需求字段表述与实证一致，无勘误\n",
    )
    _write(
        out / "Phase2-设计方案.md",
        "## 取数逻辑\n单表聚合，按城市分组，取 inc_day = '${bizdate}' 分区。\n\n"
        "## 字段映射\n| 目标字段 | 来源 | 转换逻辑 |\n|---|---|---|\n| order_count | count(order_id) | 聚合 |\n\n"
        "## 上下游依赖\n上游：dwd_order_info_di。\n\n"
        "决策点：更新策略为分区覆盖写（待确认）。\n",
    )
    _write(
        out / "Phase3-表结构.sql",
        "create table if not exists dw_demo.dws_order_daily_stat (\n"
        "    city string,\n    order_count bigint,\n"
        "    avg_amount decimal(16,2)\n)\n"
        "partitioned by (inc_day string)\nstored as parquet;\n",
    )
    _write(out / "Phase4-demo.sql", GOOD_SQL)
    _write(out / "Phase5-数据质量测试.sql", DQC_SQL)
    _write(
        out / "Phase6-Design.md",
        "# 需求背景\n订单日统计。\n\n## 设计方案\n单表聚合。\n\n"
        "## 表结构\n见 DDL。\n\n## 核心SQL\n见 ETL。\n\n"
        "```mermaid\ngraph LR\nA[dwd] --> B[dws]\n```\n",
    )
    _write(
        out / "Phase6-知识沉淀.md",
        "# 知识沉淀\n\n## 业务域知识\n电商订单。\n\n## 表结构经验\n分区表。\n\n"
        "## SQL开发经验\nnullif 保护。\n\n## 指标口径\norder_count 去重。\n\n"
        "## 待确认事项\n无。\n",
    )


def _good_state() -> dict:
    return {"errors": [], "fix_iterations": 1, "sql_content": GOOD_SQL}


def _check(score, name):
    return next(c for c in score.checks if c.name == name)


# ------------------------------------------------------------ load_manifest --


class TestLoadManifest:
    def test_parses_cases(self, tmp_path: Path) -> None:
        manifest = {
            "cases": [
                {
                    "name": "demo_case",
                    "requirement": "cases/demo.md",
                    "scenario": "greenfield",
                    "required_artifacts": ["Phase1-需求理解摘要.md"],
                    "required_keywords": {"Phase1-需求理解摘要.md": ["目标表"]},
                    "min_dqc_cases": 10,
                }
            ]
        }
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        cases = load_manifest(path)

        assert len(cases) == 1
        assert cases[0].name == "demo_case"
        assert cases[0].requirement == "cases/demo.md"
        assert cases[0].scenario == "greenfield"
        assert cases[0].min_dqc_cases == 10
        assert cases[0].required_keywords == {"Phase1-需求理解摘要.md": ["目标表"]}

    def test_defaults(self, tmp_path: Path) -> None:
        manifest = {
            "cases": [
                {
                    "name": "minimal",
                    "requirement": "cases/minimal.md",
                    "required_artifacts": ["Phase1-需求理解摘要.md"],
                }
            ]
        }
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")

        (case,) = load_manifest(path)

        assert case.scenario == "greenfield"
        assert case.required_keywords == {}
        assert case.min_dqc_cases == 10

    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_manifest(tmp_path / "nope.json")


# -------------------------------------------------------------- score_case --


class TestScoreCase:
    def test_all_checks_pass(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)

        score = score_case(_make_case(), out, _good_state())

        assert score.passed
        failed = [c for c in score.checks if c.status == "fail"]
        assert failed == []
        # 单元测试环境无数据平台凭证，试跑应跳过而非失败
        trial = _check(score, "真实试跑")
        assert trial.status == "skip"

    def test_review_metrics_from_state(self, tmp_path: Path) -> None:
        """PERF-11 观测：审查发现 C/W/待确认计数进记分卡（来自管道终态）。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        state = _good_state() | {
            "_review_issues": [
                {"severity": "Critical", "message": "除法未判零"},
                {"severity": "Warning", "message": "嵌套超层"},
                {"severity": "Warning", "message": "COUNT DISTINCT 热点"},
            ],
            "review_confirmations": [
                {"severity": "Confirm", "message": "去重键待业务确认"},
                {"severity": "Confirm", "message": "状态码字典未知"},
                {"severity": "Confirm", "message": "表名冲突待裁决"},
            ],
        }

        score = score_case(_make_case(), out, state)

        assert score.review_critical == 1
        assert score.review_warning == 2
        assert score.review_confirmations == 3
        card = render_scorecard([score], "2026-09-10")
        assert "C1 W2 · 确认3" in card, "汇总表应有审查发现列"

    def test_review_metrics_absent_renders_dash(self, tmp_path: Path) -> None:
        """审查未跑（无键）→ 计数 0，汇总表渲染 —。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)

        score = score_case(_make_case(), out, _good_state())

        assert score.review_critical == 0
        assert score.review_warning == 0
        assert score.review_confirmations == 0
        card = render_scorecard([score], "2026-09-10")
        assert "C0 W0 · 确认0" not in card
        assert "—" in card

    def test_review_by_dimension_breakdown(self, tmp_path: Path) -> None:
        """P2 按维度细分：review_by_dimension 计数 + 明细区按维度拆列表。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        state = _good_state() | {
            "_review_issues": [
                {"severity": "Critical", "message": "rose 未体现", "dimension": "需求与设计对齐"},
                {"severity": "Warning", "message": "JOIN 扇出", "dimension": "逻辑正确性"},
                {"severity": "Warning", "message": "嵌套超层", "dimension": "逻辑正确性"},
                {"severity": "Critical", "message": "缺分区过滤"},  # 无维度键（旧数据）→ 综合
            ],
        }

        score = score_case(_make_case(), out, state)

        assert score.review_by_dimension == {
            "需求与设计对齐": {"critical": 1, "warning": 0},
            "逻辑正确性": {"critical": 0, "warning": 2},
            "综合": {"critical": 1, "warning": 0},
        }
        card = render_scorecard([score], "2026-09-16")
        assert "审查维度" in card, "明细区应有按维度拆列表"
        assert "需求与设计对齐" in card
        assert "综合" in card

    def test_review_by_dimension_absent_renders_no_breakdown(self, tmp_path: Path) -> None:
        """审查未跑 → 无按维度拆列表（不渲染空壳）。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)

        score = score_case(_make_case(), out, _good_state())

        assert score.review_by_dimension == {}
        card = render_scorecard([score], "2026-09-16")
        assert "审查维度" not in card

    def test_missing_artifact_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        (out / "Phase6-Design.md").unlink()

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "产物完整")
        assert check.status == "fail"
        assert "Phase6-Design.md" in check.detail

    def test_missing_contract_section_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        # 抹掉 Phase2 的"字段映射"章节（契约要求三选三）
        _write(
            out / "Phase2-设计方案.md",
            "## 取数逻辑\n单表聚合。\n\n## 上下游依赖\n上游：dwd_order_info_di。\n",
        )

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "结构契约")
        assert check.status == "fail"
        assert "Phase2-设计方案.md" in check.detail

    def test_missing_keyword_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write(
            out / "Phase3-表结构.sql",
            "create table dw_demo.t (city string);\n",  # 缺 order_count / inc_day
        )

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "关键内容")
        assert check.status == "fail"
        assert "order_count" in check.detail

    def test_linter_critical_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write(out / "Phase4-demo.sql", BAD_SQL)

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "规范 linter")
        assert check.status == "fail"
        assert "Critical" in check.detail

    def test_linter_ignores_audit_copies(self, tmp_path: Path) -> None:
        """run 15 实录（第十三刀）：记分卡 linter 用 glob 扫全部 Phase4-*.sql，
        被拒审计副本（设计上就带伤）与上轮遗留文件全被计入——规范产物 0 error
        仍被判 fail。只 lint manifest 声明的规范 SQL，审计副本剔除。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write(out / "Phase4-demo_fix1.sql", BAD_SQL)  # 被拒修复的审计副本
        _write(out / "Phase4-demo_selffix1.sql", BAD_SQL)

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "规范 linter")
        assert check.status == "pass", "审计副本不进记分卡，规范产物 0 error 即 pass"

    def test_dqc_below_minimum_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write(out / "Phase5-数据质量测试.sql", DQC_SQL.split("\n")[0] + "\n")

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "DQC 用例")
        assert check.status == "fail"
        assert "有效用例" in check.detail  # 报告实际条数与阈值差距

    def test_dqc_degraded_marker_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write(out / "Phase5-数据质量测试.sql", DQC_SQL + "-- [DQC降级] 本次为降级产出\n")

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "DQC 用例")
        assert check.status == "fail"
        assert "降级" in check.detail

    def test_pipeline_errors_fail(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        state = _good_state() | {"errors": ["Phase4: LLM 超时"]}

        score = score_case(_make_case(), out, state)

        assert not score.passed
        check = _check(score, "管道错误")
        assert check.status == "fail"
        assert "LLM 超时" in check.detail

    def test_trial_issues_fail_when_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        monkeypatch.setattr(
            "src.aqueduct.evals._trial_run_issues",
            lambda state: [{"severity": "Critical", "message": "试跑失败: 表不存在"}],
        )

        score = score_case(_make_case(), out, _good_state())

        assert not score.passed
        check = _check(score, "真实试跑")
        assert check.status == "fail"
        assert "表不存在" in check.detail

    def test_fix_iterations_recorded(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        state = _good_state() | {"fix_iterations": 3}

        score = score_case(_make_case(), out, state)

        assert score.fix_iterations == 3

    def test_trial_selfskip_renders_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """平台不可用时 _trial_run_issues 自跳过返回 []——必须记 skip 而非 pass。

        首次真实评估踩到：迭代用例评分时 cookie 已 302，试跑从未执行，
        评分卡却记"试跑通过"。区分信号 = _trial_run_issues 真跑时会写
        state["trial_run_result"]（review.py:205）。
        """
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        # 模拟 health_check 302 → 零误报自跳过（不写 trial_run_result）
        monkeypatch.setattr("src.aqueduct.evals._trial_run_issues", lambda state: [])

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "skip"
        assert score.passed  # skip 不拖垮整体

    def test_trial_confirm_timeout_is_pass_with_annotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """第六刀 6b 收尾：试跑超时 Confirm 标注不是 fail——run 9 实录。

        evals 此前 `if issues: fail` 把 6b 的 Confirm 慢查询标注也判 fail
        （run 9 记分卡"真实试跑"项因此误报）。只有 Critical 才 fail；
        Confirm-only = 试跑无硬失败、超时已标注 → pass 带标注明细。
        """
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)

        def _confirm_only(state: dict) -> list:
            state["trial_run_result"] = {
                "total": 2,
                "tested": 2,
                "passed": 2,
                "errors": [],
                "timeouts": ["SELECT #1: 任务超时 (5 min)"],
            }
            return [
                {
                    "severity": "Confirm",
                    "message": "[试跑] SELECT #1: 任务超时 (5 min)（超时改判）",
                    "dimension": "试跑",
                }
            ]

        monkeypatch.setattr("src.aqueduct.evals._trial_run_issues", _confirm_only)

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "pass", "超时 Confirm 标注不是 SQL 缺陷，不得 fail"
        assert "超时" in check.detail, "明细应带慢查询标注"

    def test_trial_critical_still_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """硬失败（Critical）仍判 fail——6b 只降级超时，不放过真缺陷。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        monkeypatch.setattr(
            "src.aqueduct.evals._trial_run_issues",
            lambda state: [
                {
                    "severity": "Critical",
                    "message": "[试跑] SELECT #1: 列 `dept_code` 不存在",
                    "dimension": "试跑",
                }
            ],
        )

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "fail"

    def test_trial_pass_only_when_actually_ran(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """真跑过的判定：_trial_run_issues 落盘 trial_run_result 才算 pass。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)

        def _real_run(state: dict) -> list:
            state["trial_run_result"] = {"total": 2, "tested": 2, "passed": 2, "errors": []}
            return []

        monkeypatch.setattr("src.aqueduct.evals._trial_run_issues", _real_run)

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "pass"
        assert "2" in check.detail  # 实测语句数进明细

    def test_trial_stale_result_not_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """管道遗留的陈旧 trial_run_result 不得采信——现场重跑后以新结果为准。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        # state 携带管道早前的"成功"结果，但现场重跑自跳过（不写新结果）
        stale_state = _good_state() | {
            "trial_run_result": {"total": 2, "tested": 2, "passed": 2, "errors": []}
        }
        monkeypatch.setattr("src.aqueduct.evals._trial_run_issues", lambda state: [])

        score = score_case(_make_case(), out, stale_state)

        check = _check(score, "真实试跑")
        assert check.status == "skip"


# ---------------------------------------------------------- render_scorecard --


class TestRenderScorecard:
    def test_contains_summary_and_case_rows(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        score = score_case(_make_case(), out, _good_state())

        md = render_scorecard([score], date="2026-09-07")

        assert "2026-09-07" in md
        assert "demo_case" in md
        assert "greenfield" in md
        assert "通过 1/1" in md  # 汇总行
        assert "修复轮数" in md  # 过程指标列

    def test_failed_case_marked(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        (out / "Phase1-需求理解摘要.md").unlink()
        score = score_case(_make_case(), out, _good_state())

        md = render_scorecard([score], date="2026-09-07")

        assert "通过 0/1" in md
        assert "FAIL" in md


# ------------------------------------------------------- 运行健康度（网关附注）--

# 取自首跑迭代用例 task.2026-09-07.log 的真实污染指纹
POLLUTED_LOG_LINES = [
    "2026-09-07 19:48:29 [WARNING] aqueduct.engine.nodes.sql: 试跑发现 1 个错误: "
    "SELECT #1: Redirect response '302 Found' for url "
    "'https://data.example.com/bdp-fc-ide-external-controller/hive/execute'",
    "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/302",
    "2026-09-07 20:02:25 [INFO] aqueduct.engine.nodes.dqc: DQC 执行跳过: "
    "连接失败: Redirect response '302 Found' for url 'https://example.com/hive/execute'",
    "2026-09-07 20:17:25 [ERROR] aqueduct.llm.claude: [model=claude-opus-4-8] "
    "LLM CLI 调用超时: timeout=900s, attempt=1/3, prompt_size=20791 字符",
    "2026-09-07 20:17:25 [WARNING] aqueduct.llm.claude: [model=claude-opus-4-8] "
    "LLM 超时，1s 后以相同超时（900s）重试",
    "2026-09-07 20:23:34 [WARNING] aqueduct.engine.contract: [Phase6-Design.md] "
    "结构契约重生成后仍缺: 需求背景，降级落盘",
    "2026-09-07 20:23:34 [WARNING] aqueduct.engine.nodes.report: "
    "Design.md 结构缺章降级落盘: 需求背景",
]
CLEAN_LOG_LINES = [
    "2026-09-07 17:22:03 [INFO] aqueduct.engine.nodes.requirement: MCP 查询到 2 个表的结构",
    "2026-09-07 17:51:27 [INFO] aqueduct.core: 管道结束: success=True, halted=False, artifacts=14",
]


def _write_log(out: Path, lines: list[str]) -> None:
    _write(out / "task.2026-09-07.log", "\n".join(lines) + "\n")


class TestExtractRunHealth:
    def test_counts_from_polluted_log(self, tmp_path: Path) -> None:
        from src.aqueduct.evals import extract_run_health

        out = tmp_path / "runs" / "demo_case"
        _write_log(out, POLLUTED_LOG_LINES)

        health = extract_run_health(out)

        assert health.llm_timeouts == 1
        assert health.llm_retries == 1
        assert health.platform_errors == 2  # 试跑 302 + DQC 执行 302
        assert health.degradations == 2
        assert health.llm_polluted

    def test_clean_log(self, tmp_path: Path) -> None:
        from src.aqueduct.evals import extract_run_health

        out = tmp_path / "runs" / "demo_case"
        _write_log(out, CLEAN_LOG_LINES)

        health = extract_run_health(out)

        assert health.llm_timeouts == 0
        assert health.llm_retries == 0
        assert health.platform_errors == 0
        assert health.degradations == 0
        assert not health.llm_polluted
        assert health.summary() == "净"

    def test_no_log_is_zero(self, tmp_path: Path) -> None:
        from src.aqueduct.evals import extract_run_health

        health = extract_run_health(tmp_path)

        assert health.llm_timeouts == 0
        assert not health.llm_polluted

    def test_health_attached_to_score(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write_log(out, POLLUTED_LOG_LINES)

        score = score_case(_make_case(), out, _good_state())

        assert score.health.llm_timeouts == 1
        assert score.health.platform_errors == 2

    def test_scorecard_annotates_polluted_failure(self, tmp_path: Path) -> None:
        """FAIL + LLM 网关异常 → 评分卡必须标注污染警示（首跑实测教训）。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write_log(out, POLLUTED_LOG_LINES)
        (out / "Phase6-Design.md").unlink()  # 制造 FAIL

        score = score_case(_make_case(), out, _good_state())
        md = render_scorecard([score], date="2026-09-07")

        assert not score.passed
        assert score.health.llm_polluted
        assert "疑似网关污染" in md
        assert "LLM超时1" in md  # 汇总列带计数

    def test_scorecard_clean_pass_no_warning(self, tmp_path: Path) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        _write_log(out, CLEAN_LOG_LINES)

        score = score_case(_make_case(), out, _good_state())
        md = render_scorecard([score], date="2026-09-07")

        assert score.passed
        assert "疑似网关污染" not in md
        assert "净" in md


class TestHealthRunScoping:
    """刀③ 记分卡修尺子（run 5 复盘，2026-09-18）。

    run 5 实录：health 计数扫产物目录**所有** task.*.log，runs 3/4 的
    历史旧账计入本次（"重试75"）；task log 实际 GBK 编码，utf-8
    errors=replace 解码后中文模式匹配不上（静默漏计）。
    契约：
    - run_evals 在跑管道前快照既有日志字节数，health 只计快照之后
      追加的内容（跨 run 累积根除）
    - 快照后新出现的日志文件全额计入
    - 编码自适应：utf-8 优先，GBK 回退
    """

    def test_health_only_counts_content_after_snapshot(self, tmp_path: Path) -> None:
        from src.aqueduct.evals import extract_run_health, snapshot_log_offsets

        out = tmp_path / "runs" / "demo_case"
        _write_log(out, POLLUTED_LOG_LINES)  # 旧 run 的历史污染
        offsets = snapshot_log_offsets(out)
        # 本次 run 追加的干净内容
        log = out / "task.2026-09-07.log"
        with log.open("a", encoding="utf-8") as f:
            f.write("\n".join(CLEAN_LOG_LINES) + "\n")

        health = extract_run_health(out, log_offsets=offsets)

        assert health.llm_timeouts == 0, "历史旧账不得计入本次 run"
        assert health.llm_retries == 0
        assert health.platform_errors == 0
        assert health.degradations == 0

    def test_health_counts_appended_pollution(self, tmp_path: Path) -> None:
        """快照后追加污染内容 → 计入（而非一刀切全忽略）。"""
        from src.aqueduct.evals import extract_run_health, snapshot_log_offsets

        out = tmp_path / "runs" / "demo_case"
        _write_log(out, CLEAN_LOG_LINES)
        offsets = snapshot_log_offsets(out)
        log = out / "task.2026-09-07.log"
        with log.open("a", encoding="utf-8") as f:
            f.write("\n".join(POLLUTED_LOG_LINES) + "\n")

        health = extract_run_health(out, log_offsets=offsets)

        assert health.llm_timeouts == 1
        assert health.llm_retries == 1

    def test_health_new_log_file_after_snapshot_fully_counted(self, tmp_path: Path) -> None:
        """快照后新出现的日志文件（跨天新 task log）→ 从头计入。"""
        from src.aqueduct.evals import extract_run_health, snapshot_log_offsets

        out = tmp_path / "runs" / "demo_case"
        _write_log(out, POLLUTED_LOG_LINES)
        offsets = snapshot_log_offsets(out)
        assert offsets["task.2026-09-07.log"] > 0
        _write(out / "task.2026-09-18.log", "\n".join(CLEAN_LOG_LINES) + "\n")

        health = extract_run_health(out, log_offsets=offsets)

        assert health.llm_timeouts == 0, "旧文件按偏移跳过"
        # 新文件无快照记录 → offset 默认 0 全读（本行内容干净，计数 0 不炸即可）

    def test_health_reads_gbk_log(self, tmp_path: Path) -> None:
        """GBK 编码日志（Windows task log 实际编码）→ 中文指纹能匹配。"""
        from src.aqueduct.evals import extract_run_health

        out = tmp_path / "runs" / "demo_case"
        out.mkdir(parents=True)
        (out / "task.2026-09-18.log").write_bytes(
            ("\n".join(POLLUTED_LOG_LINES) + "\n").encode("gbk")
        )

        health = extract_run_health(out)

        assert health.llm_timeouts == 1, "GBK 解码回退后「LLM CLI 调用超时」应命中"
        assert health.degradations == 2

    def test_run_evals_scopes_health_to_current_run(self, tmp_path: Path) -> None:
        """编排接线：run_evals 快照 → 假管道追加历史污染之外的日志 → 只计本次。"""
        manifest_path = self._write_manifest_single(tmp_path)
        out = tmp_path / "runs" / "case_pass"
        out.mkdir(parents=True)
        _write_log(out, POLLUTED_LOG_LINES)  # 上一次 run 的旧账

        def pipeline_with_pollution(case: EvalCase, output_dir: Path) -> dict:
            _write_good_artifacts(output_dir)
            log = output_dir / "task.2026-09-07.log"
            with log.open("a", encoding="utf-8") as f:
                f.write("\n".join(CLEAN_LOG_LINES) + "\n")
            return {"errors": [], "fix_iterations": 0, "sql_content": GOOD_SQL}

        scores = run_evals(manifest_path, tmp_path / "runs", pipeline=pipeline_with_pollution)

        assert scores[0].health.llm_timeouts == 0, "旧 run 污染不得计入本次记分卡"

    def _write_manifest_single(self, root: Path) -> Path:
        manifest = {
            "cases": [
                {
                    "name": "case_pass",
                    "requirement": "cases/pass.md",
                    "required_artifacts": REQUIRED_ARTIFACTS,
                    "required_keywords": {"Phase3-表结构.sql": ["order_count", "inc_day"]},
                    "min_dqc_cases": 10,
                }
            ]
        }
        path = root / "manifest.json"
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return path


# ----------------------------------------------------------------- run_evals --


class TestRunEvals:
    def _write_manifest(self, root: Path) -> Path:
        manifest = {
            "cases": [
                {
                    "name": "case_pass",
                    "requirement": "cases/pass.md",
                    "required_artifacts": REQUIRED_ARTIFACTS,
                    "required_keywords": {"Phase3-表结构.sql": ["order_count", "inc_day"]},
                    "min_dqc_cases": 10,
                },
                {
                    "name": "case_fail",
                    "requirement": "cases/fail.md",
                    "required_artifacts": ["Phase1-需求理解摘要.md"],
                },
            ]
        }
        path = root / "manifest.json"
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return path

    @staticmethod
    def _fake_pipeline(case: EvalCase, output_dir: Path) -> dict:
        if case.name == "case_pass":
            _write_good_artifacts(output_dir)
            return {"errors": [], "fix_iterations": 1, "sql_content": GOOD_SQL}
        # 失败用例：只产出一个文档，且管道带错误
        _write(output_dir / "Phase1-需求理解摘要.md", "# 需求理解摘要\n")
        return {"errors": ["Phase4: 重试耗尽"], "fix_iterations": 0}

    def test_orchestrates_cases_and_scores(self, tmp_path: Path) -> None:
        manifest_path = self._write_manifest(tmp_path)

        scores = run_evals(manifest_path, tmp_path / "runs", pipeline=self._fake_pipeline)

        assert [s.case.name for s in scores] == ["case_pass", "case_fail"]
        assert scores[0].passed
        assert not scores[1].passed
        # 每个用例有独立产物目录
        assert (tmp_path / "runs" / "case_pass" / "Phase1-需求理解摘要.md").exists()
        assert (tmp_path / "runs" / "case_fail" / "Phase1-需求理解摘要.md").exists()

    def test_case_filter(self, tmp_path: Path) -> None:
        manifest_path = self._write_manifest(tmp_path)

        scores = run_evals(
            manifest_path,
            tmp_path / "runs",
            pipeline=self._fake_pipeline,
            case_filter="case_pass",
        )

        assert [s.case.name for s in scores] == ["case_pass"]

    def test_default_pipeline_is_real_dev(self) -> None:
        # 不传 pipeline 时必须用真实 Aqueduct().dev（防止假管道悄悄成为默认）
        import inspect

        from src.aqueduct import evals as evals_mod

        src = inspect.getsource(evals_mod)
        assert "Aqueduct()" in src


# ------------------------------------------------ 真实数据集一致性守卫 --

# 管道固定产物名（各节点 save_artifact 的全集，除按需求名参数化的两个外）
PIPELINE_ARTIFACTS = {
    "Phase1-需求理解摘要.md",
    "Phase2-设计方案.md",
    "Phase3-表结构.sql",
    "Phase4-SQL校验报告.md",
    "Phase4-试跑报告.md",
    "Phase4-字段级血缘图.md",
    "Phase4-成本预警.md",
    "Phase5-数据质量测试.sql",
    "Phase5-DQC执行报告.md",
    "Phase6-Design.md",
    "Phase6-交付总报告.md",
    "Phase6-知识沉淀.md",
    "Phase6-提效看板.md",
}
_REPO_ROOT = Path(__file__).resolve().parents[1]


class TestRealManifest:
    """守护 evals/manifest.json 与真实管道产物名的一致性。

    起因：manifest 曾误写「Phase5-质量仪表盘.md」（插件模式清单串入），
    若不拦截要真跑 43 分钟才发现产物名对不上。此契约测试先行拦截：
    节点 save_artifact 改名时，这里必须同步（与 test_context_alignment
    的键链路快照同思路）。
    """

    def _load(self) -> list[EvalCase]:
        return load_manifest(_REPO_ROOT / "evals" / "manifest.json")

    @staticmethod
    def _is_known(name: str, stem: str) -> bool:
        return (
            name in PIPELINE_ARTIFACTS
            or name == f"Phase4-{stem}.sql"
            or name == f"Phase5-{stem}_审查报告.md"
        )

    def test_artifact_names_known_to_pipeline(self) -> None:
        for case in self._load():
            stem = Path(case.requirement).stem
            for name in case.required_artifacts:
                assert self._is_known(name, stem), (
                    f"{case.name}: {name} 不是管道产物名（查节点 save_artifact）"
                )

    def test_phase4_sql_matches_requirement_stem(self) -> None:
        for case in self._load():
            stem = Path(case.requirement).stem
            assert f"Phase4-{stem}.sql" in case.required_artifacts, case.name

    def test_keyword_files_are_required_artifacts(self) -> None:
        # 关键词锚点只应打在必含产物上（否则缺文件时检查被静默跳过）
        for case in self._load():
            for filename in case.required_keywords:
                assert filename in case.required_artifacts, f"{case.name}: {filename}"

    def test_requirement_paths_exist(self) -> None:
        manifest_dir = _REPO_ROOT / "evals"
        for case in self._load():
            assert (manifest_dir / case.requirement).exists(), case.name


# ------------------------------------------------- design_quality_metrics --


class TestDesignQualityRubric:
    """设计方案个性化质量度量（去模板化 P-rubric）——观察不门禁。

    查实质不查 shape：三个机器可数维度——
    - evidence_refs：实证引用（实测/探查/枚举/唯一性/行数等确定性实查痕迹行数）
    - decision_points：关键决策点（方案确认节表格行 + 待确认标记）
    - keyword_coverage：需求关键词在方案中的覆盖率
    目的：先建 before 基线，P1 喂料/P2 effort 的效果用它收账。
    """

    DESIGN_WITH_EVIDENCE = (
        "# Phase 2 — 设计方案：订单日统计\n\n"
        "## 1. 取数逻辑说明\n"
        "- status 枚举实测=['1','2','3']（探查实证）\n"
        "- 源表分区行数实测 88000000\n"
        "- order_id 唯一性：distinct=2（< 行数，存在重复）\n\n"
        "## 5. 方案确认 — 关键决策点清单\n\n"
        "| # | 决策点 | 方案 |\n"
        "|---|---|---|\n"
        "| 1 | 目标表粒度 | 城市 × 日 |\n"
        "| 2 | 更新策略 | 分区覆盖写 |\n"
        "| 3 | 源表取舍 | 仅 dwd_order_info_di |\n\n"
        "调度粒度待确认。"
    )

    def test_counts_evidence_refs(self) -> None:
        m = design_quality_metrics(self.DESIGN_WITH_EVIDENCE)
        assert m["evidence_refs"] == 3

    def test_counts_decision_points_from_table_and_flags(self) -> None:
        m = design_quality_metrics(self.DESIGN_WITH_EVIDENCE)
        assert m["decision_points"] == 4  # 3 表格行 + 1 待确认标记

    def test_keyword_coverage_fraction(self) -> None:
        m = design_quality_metrics("统计每日各城市订单数量，含城市名", ["城市", "订单", "缺失词"])
        assert m["keyword_coverage"] == {"covered": 2, "total": 3}

    def test_no_keywords_zero_total(self) -> None:
        m = design_quality_metrics("方案正文")
        assert m["keyword_coverage"] == {"covered": 0, "total": 0}

    def test_score_case_attaches_metrics(self, tmp_path: Path) -> None:
        """产物目录有 Phase2-设计方案.md 时记进 CaseScore（观察字段，不影响门禁）。"""
        out = tmp_path / "out"
        _write_good_artifacts(out)
        _write(out / "Phase2-设计方案.md", self.DESIGN_WITH_EVIDENCE)
        case = _make_case(
            required_keywords={
                "Phase3-表结构.sql": ["order_count"],
                "Phase2-设计方案.md": ["城市"],
            }
        )
        score = score_case(case, out, _good_state())
        assert score.design_quality["evidence_refs"] == 3
        assert score.design_quality["keyword_coverage"]["total"] == 1

    def test_score_case_without_phase2_empty(self, tmp_path: Path) -> None:
        out = tmp_path / "out"
        _write_good_artifacts(out)
        (out / "Phase2-设计方案.md").unlink()
        score = score_case(_make_case(), out, _good_state())
        assert score.design_quality == {}

    def test_scorecard_renders_design_quality(self, tmp_path: Path) -> None:
        out = tmp_path / "out"
        _write_good_artifacts(out)
        _write(out / "Phase2-设计方案.md", self.DESIGN_WITH_EVIDENCE)
        score = score_case(_make_case(), out, _good_state())
        card = render_scorecard([score], "2026-10-30")
        assert "实证引用3" in card
        assert "决策点4" in card

    def test_metrics_do_not_gate(self, tmp_path: Path) -> None:
        """零实证的模板化方案不被判 fail——rubric 是观察项，先建基线。"""
        out = tmp_path / "out"
        _write_good_artifacts(out)
        case = _make_case()
        score = score_case(case, out, _good_state())
        assert score.passed  # 原有 Phase2 文件零实证仍 PASS


class TestTrialEnvironmentalTableNotFound:
    """试跑 Table not found = 环境性失败（demo 表不在租户）→ skip 不 fail。

    converge-20261112 前实录：ecommerce_refund_iterative 恒 FAIL，
    错误全是 `Table not found 'dwd_order_info_di'`——表不在当前离线租户，
    与 SQL 质量无关。记 fail 会把环境缺失混进质量基线。
    """

    def test_all_table_not_found_is_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        monkeypatch.setattr(
            "src.aqueduct.evals._trial_run_issues",
            lambda state: [
                {
                    "severity": "Critical",
                    "message": "[试跑] SELECT #1: 提交失败: Table not found 'dwd_order_info_di'",
                },
                {
                    "severity": "Critical",
                    "message": "[试跑] SELECT #2: 提交失败: Table not found 'dim_customer_info_df'",
                },
            ],
        )

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "skip"
        assert "环境" in check.detail
        assert "dwd_order_info_di" in check.detail
        assert score.passed, "环境性缺表不得拖垮用例"

    def test_mixed_errors_still_fail(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """混合错误（缺表 + 语法/字段错）仍判 fail——只豁免纯缺表场景。"""
        out = tmp_path / "runs" / "demo_case"
        _write_good_artifacts(out)
        monkeypatch.setattr("src.aqueduct.evals._trial_enabled", lambda: True)
        monkeypatch.setattr(
            "src.aqueduct.evals._trial_run_issues",
            lambda state: [
                {"severity": "Critical", "message": "Table not found 'x'"},
                {"severity": "Critical", "message": "Invalid column reference 'y'"},
            ],
        )

        score = score_case(_make_case(), out, _good_state())

        check = _check(score, "真实试跑")
        assert check.status == "fail"

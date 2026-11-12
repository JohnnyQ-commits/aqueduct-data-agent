"""评估层（Agent 测试阶段 1：最小评估闭环）。

评估 = 跑一遍 dev 管道 + 把 v0.6.0 门禁重组为评分卡。评分器直接
import 门禁实现，不复制逻辑——门禁改了，评估口径自动跟着改。

定位（见 Agent测试体系规划）：模板变更守门 + 定期回归。
永不进 per-commit CI——单次评估 = 1 次真实 LLM 跑（43-96 分钟），
且网关不稳定会污染结果。入口是 ``aqueduct eval`` CLI 子命令
（评估固化收尾批升级为一等命令；scripts/run_evals.py 保留为等价脚本入口）。

评估产物写 ``evals/runs/``，与真实交付 ``output/`` 分离：
评估产物是回归基准，不是交付物。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .engine.contract import validate_structure
from .engine.nodes.dqc import _parse_dqc_sql
from .engine.nodes.review import _lint_sql_issues, _trial_run_issues

# 评分卡检查项名称
ARTIFACT_CHECK = "产物完整"
CONTRACT_CHECK = "结构契约"
KEYWORD_CHECK = "关键内容"
LINT_CHECK = "规范 linter"
DQC_CHECK = "DQC 用例"
TRIAL_CHECK = "真实试跑"
ERROR_CHECK = "管道错误"

# dqc.py 部分类别生成失败时的降级标记（出现即视为无效产出）
DQC_DEGRADED_MARKER = "[DQC降级]"


@dataclass
class EvalCase:
    """一个评估用例：需求文档 + 期望产物清单（三级断言的最小集）。

    不做全文 golden diff——对 LLM 输出太脆（措辞变化即误报），
    复用 P0-2「契约锚定模板而非金样本」的结论。
    """

    name: str
    requirement: str  # 相对 manifest.json 所在目录
    required_artifacts: list[str]
    scenario: str = "greenfield"  # greenfield（全新）| iterative（迭代）
    required_keywords: dict[str, list[str]] = field(default_factory=dict)
    min_dqc_cases: int = 10


@dataclass
class CheckResult:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""


@dataclass
class RunHealth:
    """运行健康度计数（从 task log 提取，FAIL 归因用——不做门禁）。

    首跑教训：迭代用例 FAIL 的根因是 LLM 网关 ConnectionRefused，
    评分卡能抓失败但不能自归因；把网关指纹计进评分卡，判定退步
    先排除污染（对齐规划的风险对策表）。
    """

    llm_timeouts: int = 0  # "LLM CLI 调用超时"（ERROR）
    llm_retries: int = 0  # "…以相同超时（…）重试"（WARNING）
    platform_errors: int = 0  # 数据平台 302 / 连接失败（cookie 过期等）
    degradations: int = 0  # 各类降级落盘（结构缺章 / DQC 降级）

    @property
    def llm_polluted(self) -> bool:
        """LLM 网关是否异常——True 时该用例的 FAIL 可能是污染非退步。"""
        return self.llm_timeouts > 0 or self.llm_retries > 0

    def summary(self) -> str:
        parts = []
        if self.llm_timeouts:
            parts.append(f"LLM超时{self.llm_timeouts}")
        if self.llm_retries:
            parts.append(f"重试{self.llm_retries}")
        if self.platform_errors:
            parts.append(f"平台连接异常{self.platform_errors}")
        if self.degradations:
            parts.append(f"降级{self.degradations}")
        return "·".join(parts) if parts else "净"


def snapshot_log_offsets(output_dir: Path | str) -> dict[str, int]:
    """快照产物目录既有 task 日志的字节数（刀③：health 只计本次 run 的增量）。

    run 5 实录：health 扫目录所有 task.*.log，历史 run 的旧账计入本次
    记分卡（"重试75"为前几次 run 累积）。评估编排先快照、跑完按偏移
    只读追加部分——跨 run 累积根除。快照后新出现的文件（跨天新日志）
    不在快照里，按 0 偏移全额读取。
    """
    return {log.name: log.stat().st_size for log in sorted(Path(output_dir).glob("task.*.log"))}


def _read_log_lines(log: Path, start: int) -> list[str]:
    """按起始字节读取日志行，编码自适应（utf-8 优先，GBK 回退）。

    Windows task log 实际 GBK 编码——utf-8 errors=replace 解码会把中文
    打成乱码，"LLM CLI 调用超时" 等中文指纹静默匹配不上（run 5 计数
    偏低实测）。切片按字节偏移对齐 utf-8/GBK 均为多字节整字符边界
    （快照点是行尾，不会切在多字节中间）。
    """
    raw = log.read_bytes()[start:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    return text.splitlines()


def extract_run_health(
    output_dir: Path | str, log_offsets: dict[str, int] | None = None
) -> RunHealth:
    """从产物目录的 task.*.log 提取健康度计数。

    模式取自首跑真实日志（llm/claude.py、contract.py、dqc.py 的落日志点）；
    MCP「表不存在」不计——demo 虚构表属数据集特性，非运行异常。
    传 log_offsets（snapshot_log_offsets 的快照）时只计快照之后追加的
    内容——评估与历史 run 共用产物目录时旧账不再累积。
    """
    health = RunHealth()
    for log in sorted(Path(output_dir).glob("task.*.log")):
        start = (log_offsets or {}).get(log.name, 0)
        for line in _read_log_lines(log, start):
            if "LLM CLI 调用超时" in line:
                health.llm_timeouts += 1
            elif "重试" in line and "aqueduct.llm" in line:
                health.llm_retries += 1
            if "302 Found" in line or "连接失败" in line:
                health.platform_errors += 1
            if "降级" in line:
                health.degradations += 1
    return health


@dataclass
class CaseScore:
    case: EvalCase
    checks: list[CheckResult]
    errors: list[str]
    fix_iterations: int = 0
    health: RunHealth = field(default_factory=RunHealth)
    # PERF-11 观测：审查发现计数（来自管道终态 _review_issues / review_confirmations）
    review_critical: int = 0
    review_warning: int = 0
    review_confirmations: int = 0
    # P2 按维度细分：维度名 → {"critical": n, "warning": n}
    # （lint→规范 / 试跑→试跑 确定性归属；LLM 发现按审查章节头归属；
    # 无维度信息的发现归「综合」；审查未跑为空 dict）
    review_by_dimension: dict[str, dict[str, int]] = field(default_factory=dict)
    # 去模板化 P-rubric：设计方案个性化质量度量（观察项，不门禁）
    design_quality: dict = field(default_factory=dict)
    # 立项 B：审查发现溯源摘要（[{severity, message, anchors, earliest_phase}]，
    # 观察项不门禁——锚点机械匹配各 Phase 产物的最早出现时点）
    findings_trace: list = field(default_factory=list)

    @property
    def review_summary(self) -> str:
        """审查发现汇总列：全零（审查未跑）渲染 —。"""
        if not (self.review_critical or self.review_warning or self.review_confirmations):
            return "—"
        return f"C{self.review_critical} W{self.review_warning} · 确认{self.review_confirmations}"

    @property
    def passed(self) -> bool:
        # skip 不算失败：无数据平台环境（CI/本地）试跑天然跳过
        return all(c.status != "fail" for c in self.checks)


def _trial_enabled() -> bool:
    """数据平台试跑是否启用。

    沿用 P1-2 的严格判断口径：``execution_enabled is not True``
    （缺配置/False/None）一律视为未启用，评估记 skip 而非 fail。
    """
    from .config.settings import get_settings

    return get_settings().execution_enabled is True


# 去模板化 P-rubric: 设计方案个性化质量的机器可数痕迹。
# 刻意只认确定性实查的措辞（实测/探查/枚举/唯一性/行数）——
# 「详略得当」「个性化」这类主观词机器数不了，也不该数。
_EVIDENCE_MARKERS = ("实测", "探查", "枚举", "唯一", "行数", "distinct=")


def design_quality_metrics(design_md: str, required_keywords: list[str] | None = None) -> dict:
    """设计方案个性化质量度量（观察项，不门禁——先建 before 基线再收账）。

    三个机器可数维度：
    - evidence_refs：实证引用数——含确定性实查痕迹的行数（去重按行）
    - decision_points：关键决策点数——「方案确认」节决策表格行（扣表头）
      + 全文「待确认」标记数
    - keyword_coverage：需求关键词覆盖率 {"covered": n, "total": k}
    """
    lines = design_md.splitlines()
    evidence_refs = sum(1 for ln in lines if any(m in ln for m in _EVIDENCE_MARKERS))

    in_decision_section = False
    table_rows = 0
    for ln in lines:
        if re.match(r"^#{1,6}\s", ln):
            in_decision_section = "方案确认" in ln or "决策点" in ln
            continue
        if (
            in_decision_section
            and re.match(r"^\s*\|", ln)
            and not re.match(r"^\s*\|[\s:|-]+\|?\s*$", ln)
        ):
            table_rows += 1
    decision_points = max(table_rows - 1, 0)  # -1 扣表头行
    decision_points += design_md.count("待确认")

    kws = list(required_keywords or [])
    covered = sum(1 for k in kws if k in design_md)
    return {
        "evidence_refs": evidence_refs,
        "decision_points": decision_points,
        "keyword_coverage": {"covered": covered, "total": len(kws)},
    }


def load_manifest(path: Path | str) -> list[EvalCase]:
    """解析评估清单 manifest.json，返回用例列表。"""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"评估清单不存在: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    return [EvalCase(**case) for case in data["cases"]]


def score_case(
    case: EvalCase, output_dir: Path | str, state: dict, log_offsets: dict[str, int] | None = None
) -> CaseScore:
    """对单个用例的产物目录 + 管道终态打分（密封：无 LLM、无平台副作用）。"""
    output_dir = Path(output_dir)
    errors = list(state.get("errors") or [])
    fix_iterations = int(state.get("fix_iterations") or 0)
    # PERF-11 观测：解析契约修复后审查发现首次可解析——计数进记分卡，
    # 未来模板/审查变更的守门不再只看"修复轮数"这一个间接信号
    review_issues = list(state.get("_review_issues") or [])
    review_critical = sum(1 for i in review_issues if i.get("severity") == "Critical")
    review_warning = sum(1 for i in review_issues if i.get("severity") == "Warning")
    review_confirmations = len(list(state.get("review_confirmations") or []))
    # P2 按维度细分：守门时能看单一维度退化（合并 C/W 只能看总量）
    review_by_dimension: dict[str, dict[str, int]] = {}
    for issue in review_issues:
        if issue.get("severity") not in ("Critical", "Warning"):
            continue
        dim = issue.get("dimension") or "综合"
        bucket = review_by_dimension.setdefault(dim, {"critical": 0, "warning": 0})
        bucket["critical" if issue["severity"] == "Critical" else "warning"] += 1
    checks: list[CheckResult] = []

    # 1. 产物完整
    missing = [a for a in case.required_artifacts if not (output_dir / a).exists()]
    checks.append(
        CheckResult(
            ARTIFACT_CHECK,
            "fail" if missing else "pass",
            "缺失: " + ", ".join(missing)
            if missing
            else f"{len(case.required_artifacts)} 个产物齐全",
        )
    )

    # 2. 结构契约（只查在场的文档；缺文件已由产物完整扣分）
    contract_issues: list[str] = []
    checked = 0
    for name in case.required_artifacts:
        path = output_dir / name
        if not path.exists():
            continue
        missing_secs = validate_structure(name, path.read_text(encoding="utf-8"))
        checked += 1
        if missing_secs:
            contract_issues.append(f"{name} 缺 {', '.join(missing_secs)}")
    checks.append(
        CheckResult(
            CONTRACT_CHECK,
            "fail" if contract_issues else "pass",
            "; ".join(contract_issues) if contract_issues else f"{checked} 个文档契约通过",
        )
    )

    # 3. 关键内容（口径锚点：指标名、表名等必须出现）
    keyword_issues: list[str] = []
    for filename, keywords in case.required_keywords.items():
        path = output_dir / filename
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8")
        absent = [k for k in keywords if k not in content]
        if absent:
            keyword_issues.append(f"{filename} 缺 {', '.join(absent)}")
    checks.append(
        CheckResult(
            KEYWORD_CHECK,
            "fail" if keyword_issues else "pass",
            "; ".join(keyword_issues) if keyword_issues else "关键词全部命中",
        )
    )

    # 4. 规范 linter（复用 P0-1，Critical 一票否决，Warning 只记录）
    # 第十三刀（run 15 实录）：只 lint manifest 声明的规范 SQL——glob 全扫会把
    # 被拒审计副本（_fixN/_selffixN，设计上就带伤）与上轮遗留文件计入，
    # 规范产物 0 error 仍被判 fail。
    declared_sql = {
        a for a in case.required_artifacts if a.startswith("Phase4-") and a.endswith(".sql")
    }
    sql_files = [p for p in sorted(output_dir.glob("Phase4-*.sql")) if p.name in declared_sql]
    if not sql_files:
        checks.append(CheckResult(LINT_CHECK, "skip", "未找到 Phase4 SQL"))
    else:
        issues = []
        for path in sql_files:
            issues.extend(_lint_sql_issues(path.read_text(encoding="utf-8")))
        critical = [i for i in issues if i["severity"] == "Critical"]
        warnings = [i for i in issues if i["severity"] == "Warning"]
        if critical:
            detail = "; ".join(i["message"] for i in critical[:3])
            checks.append(
                CheckResult(
                    LINT_CHECK,
                    "fail",
                    f"{len(critical)} Critical / {len(warnings)} Warning: {detail}",
                )
            )
        else:
            checks.append(CheckResult(LINT_CHECK, "pass", f"0 Critical / {len(warnings)} Warning"))

    # 5. DQC 用例（复用 P0-3 解析器；降级标记 = 无效产出直接 fail）
    dqc_path = output_dir / "Phase5-数据质量测试.sql"
    if not dqc_path.exists():
        checks.append(CheckResult(DQC_CHECK, "skip", "文件缺失（见产物完整）"))
    else:
        content = dqc_path.read_text(encoding="utf-8")
        if DQC_DEGRADED_MARKER in content:
            checks.append(
                CheckResult(DQC_CHECK, "fail", "存在 [DQC降级] 标记——降级产出不计有效用例")
            )
        else:
            n_cases = len(_parse_dqc_sql(content))
            if n_cases < case.min_dqc_cases:
                checks.append(
                    CheckResult(
                        DQC_CHECK, "fail", f"有效用例 {n_cases} < 要求 {case.min_dqc_cases}"
                    )
                )
            else:
                checks.append(
                    CheckResult(DQC_CHECK, "pass", f"有效用例 {n_cases} >= {case.min_dqc_cases}")
                )

    # 6. 真实试跑（复用 P1-2；无平台环境跳过）
    if not _trial_enabled():
        checks.append(
            CheckResult(TRIAL_CHECK, "skip", "数据平台未启用（execution_enabled 非 True）")
        )
    else:
        # 真跑过与否的区分信号：_trial_run_issues 执行时会写
        # state["trial_run_result"]（review.py:205）；返回 [] 但未写 =
        # 零误报自跳过（health_check 302 / SQL 无效），记 skip 而非 pass。
        # 管道遗留的陈旧结果先清掉，只认现场这次。
        state.pop("trial_run_result", None)
        issues = _trial_run_issues(state)
        # 第六刀 6b 收尾（run 9 实录）：只有 Critical 才 fail——超时已由
        # 门禁改判 Confirm 慢查询标注（非语法/字段错误），不得拖垮记分卡。
        hard_issues = [i for i in issues if i["severity"].lower() == "critical"]
        confirm_issues = [i for i in issues if i["severity"].lower() == "confirm"]
        if hard_issues:
            # 环境性缺表（converge-20261112 前实录）：全部 Critical 都是
            # Table not found 时，缺陷在租户目录（demo 表未建），不在 SQL
            # 质量——记 skip + 点名表，不污染质量基线。混合错误仍 fail。
            not_found = [i["message"] for i in hard_issues if "Table not found" in i["message"]]
            if len(not_found) == len(hard_issues):
                tables = sorted(
                    {m.split("Table not found", 1)[1].strip().strip("'\"") for m in not_found}
                )
                checks.append(
                    CheckResult(
                        TRIAL_CHECK,
                        "skip",
                        "环境性缺表（表不在当前租户目录，非 SQL 质量）: " + ", ".join(tables[:5]),
                    )
                )
            else:
                checks.append(
                    CheckResult(
                        TRIAL_CHECK, "fail", "; ".join(i["message"] for i in hard_issues[:3])
                    )
                )
        elif "trial_run_result" not in state:
            checks.append(CheckResult(TRIAL_CHECK, "skip", "平台不可用或 SQL 无效，试跑未执行"))
        else:
            trial = state["trial_run_result"]
            detail = f"试跑通过（{trial.get('passed', '?')}/{trial.get('tested', '?')} 条语句）"
            if confirm_issues:
                detail += "；慢查询标注: " + "; ".join(i["message"] for i in confirm_issues[:2])
            checks.append(CheckResult(TRIAL_CHECK, "pass", detail))

    # 7. 管道错误（含修复循环收敛后的遗留 errors）
    checks.append(
        CheckResult(
            ERROR_CHECK,
            "fail" if errors else "pass",
            "; ".join(errors[:3]) if errors else "无错误",
        )
    )

    # 去模板化 P-rubric: 设计方案个性化质量度量（观察项，不门禁）
    design_quality: dict = {}
    design_md_path = output_dir / "Phase2-设计方案.md"
    if design_md_path.exists():
        design_quality = design_quality_metrics(
            design_md_path.read_text(encoding="utf-8"),
            case.required_keywords.get("Phase2-设计方案.md"),
        )

    # 立项 B: 缺陷溯源（观察项）——Critical/Warning 发现按锚点机械匹配
    # 各 Phase 产物文本，标注最早出现时点；异常不阻断评分
    traceable = [i for i in review_issues if i.get("severity") in ("Critical", "Warning")]
    try:
        from .engine.traceability import trace_findings

        findings_trace = [
            {
                "severity": t["severity"],
                "message": t.get("message", "")[:60],
                "anchors": t["trace"]["anchors"],
                "earliest_phase": t["trace"]["earliest_phase"],
            }
            for t in trace_findings(traceable, state)
        ]
    except Exception:
        findings_trace = []

    return CaseScore(
        case=case,
        checks=checks,
        errors=errors,
        fix_iterations=fix_iterations,
        health=extract_run_health(output_dir, log_offsets=log_offsets),
        review_critical=review_critical,
        review_warning=review_warning,
        review_confirmations=review_confirmations,
        review_by_dimension=review_by_dimension,
        design_quality=design_quality,
        findings_trace=findings_trace,
    )


def render_scorecard(scores: list[CaseScore], date: str) -> str:
    """渲染 Markdown 评分卡（汇总表 + 每用例明细）。"""
    passed = sum(1 for s in scores if s.passed)
    lines = [
        "# Aqueduct 评估报告",
        "",
        f"- 日期：{date}",
        f"- 结果：通过 {passed}/{len(scores)}",
        "",
        "| 用例 | 场景 | 结果 | 修复轮数 | 审查发现 | 网关健康 | 失败项 |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in scores:
        failed = [c.name for c in s.checks if c.status == "fail"]
        lines.append(
            f"| {s.case.name} | {s.case.scenario} | {'PASS' if s.passed else 'FAIL'} "
            f"| {s.fix_iterations} | {s.review_summary} | {s.health.summary()} "
            f"| {', '.join(failed) or '—'} |"
        )
    # 网关污染警示：FAIL 且 LLM 网关异常时，退步判定前先查 task log
    for s in scores:
        if not s.passed and s.health.llm_polluted:
            lines += [
                "",
                f"> ⚠️ **{s.case.name} 评估期间 LLM 网关异常（{s.health.summary()}）"
                "——疑似网关污染，先查 task log 排除网关因素再判定质量退步。**",
            ]
    lines += ["", "## 明细", ""]
    for s in scores:
        lines += [
            f"### {s.case.name}（{s.case.scenario}）",
            "",
            f"- 网关健康：{s.health.summary()}",
            f"- 审查发现：{s.review_summary}"
            + (f"（修复轮数 {s.fix_iterations}）" if s.fix_iterations else ""),
            "- 管道遗留错误：" + ("；".join(s.errors) if s.errors else "无"),
        ]
        # 去模板化 P-rubric: 设计质量观察行（无 Phase2 度量不渲染空壳）
        if s.design_quality:
            q = s.design_quality
            cov = q["keyword_coverage"]
            lines.append(
                f"- 设计质量：实证引用{q['evidence_refs']} · 决策点{q['decision_points']}"
                f" · 关键词覆盖{cov['covered']}/{cov['total']}"
            )
        lines += [
            "",
            "| 检查 | 结果 | 说明 |",
            "|---|---|---|",
        ]
        for c in s.checks:
            lines.append(f"| {c.name} | {c.status} | {c.detail} |")
        # P2 按维度细分：守门时能看单一维度退化（无发现不渲染空壳）
        if s.review_by_dimension:
            lines += [
                "",
                "| 审查维度 | Critical | Warning |",
                "|---|---|---|",
            ]
            for dim, counts in s.review_by_dimension.items():
                lines.append(f"| {dim} | {counts['critical']} | {counts['warning']} |")
        # 立项 B：缺陷溯源列——审查发现按锚点机械匹配各 Phase 产物，
        # 标注最早出现时点（None = 纯审查幻觉/表述漂移，oracle 改判姊妹信号）
        if s.findings_trace:
            lines += [
                "",
                "| 缺陷（Critical/Warning） | 锚点 | 最早出现 |",
                "|---|---|---|",
            ]
            for t in s.findings_trace:
                lines.append(
                    f"| [{t['severity']}] {t['message'][:40]} "
                    f"| {', '.join(t['anchors'][:2]) or '—'} "
                    f"| {t['earliest_phase'] or '（无命中）'} |"
                )
        lines.append("")

    # 立项 A：badcase 形态重放节（全拦住 = 守护链无退化；库为空不渲染空壳）
    lines += _render_badcase_section()
    return "\n".join(lines)


def _render_badcase_section() -> list[str]:
    """badcase 重放摘要（评分卡尾部）。库缺失/为空时返回空（不渲染空壳）。"""
    try:
        from .evals_badcases import load_badcases, replay_all
    except Exception:
        return []
    try:
        if not load_badcases():
            return []
        summary = replay_all()
    except Exception:
        return []
    head = ["", "## badcase 形态重放", ""]
    if not summary["failed"]:
        return head + [f"- ✅ 全部拦住（{summary['passed']}/{summary['total']}）——守护链无退化", ""]
    return head + [
        f"- ❌ {summary['passed']}/{summary['total']} 通过，退化: "
        + "、".join(summary["failed"])
        + "——守护被后续改动打穿，先修再发版",
        "",
    ]


def _default_pipeline(case: EvalCase, manifest_dir: Path, output_dir: Path) -> dict:
    """真实 dev 管道（唯一非密封路径）。返回管道终态 dict。"""
    from .core import Aqueduct

    requirement = (manifest_dir / case.requirement).resolve()
    result = Aqueduct().dev(requirement=str(requirement), output_dir=str(output_dir))
    return result.state


def run_evals(
    manifest_path: Path | str,
    runs_dir: Path | str,
    pipeline: Callable[[EvalCase, Path], dict] | None = None,
    case_filter: str | None = None,
) -> list[CaseScore]:
    """评估编排：逐用例跑管道 → 产物落 runs 目录 → 打分。

    Args:
        manifest_path: manifest.json 路径。
        runs_dir: 评估产物根目录（每用例一个子目录）。用 evals/runs/，
            不要指向 output/——评估产物不是交付物。
        pipeline: 管道函数 (case, output_dir) -> state dict；
            传 None 用真实 ``Aqueduct().dev``（测试注入假管道密封）。
        case_filter: 只跑名称含该子串的用例。

    Returns:
        每用例的 CaseScore，顺序与 manifest 一致。
    """
    cases = load_manifest(manifest_path)
    if case_filter:
        cases = [c for c in cases if case_filter in c.name]
    runs_dir = Path(runs_dir)
    manifest_dir = Path(manifest_path).parent

    scores = []
    for case in cases:
        output_dir = runs_dir / case.name
        output_dir.mkdir(parents=True, exist_ok=True)
        # 刀③：跑管道前快照既有 task 日志——health 只计本次 run 增量
        log_offsets = snapshot_log_offsets(output_dir)
        state = (
            _default_pipeline(case, manifest_dir, output_dir)
            if pipeline is None
            else pipeline(case, output_dir)
        )
        scores.append(score_case(case, output_dir, state, log_offsets=log_offsets))
    return scores

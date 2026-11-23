"""Aqueduct — 顶层入口类。

提供简洁的 Python API，封装 DAG 工作流执行。
支持开发模式、审查模式和变更管理模式。

用法:
    from aqueduct import Aqueduct

    agent = Aqueduct()
    result = agent.dev("requirement.md")
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine.nodes import (
    node_change_archive,
    node_change_document,
    node_change_identify,
    node_change_merge,
    node_change_review,
    node_change_sql,
    node_ddl,
    node_design,
    node_dqc,
    node_report,
    node_requirement,
    node_review,
    node_sql,
)
from .engine.phase_gates import phase_completion
from .engine.recovery import ErrorSeverity, RecoveryStrategy
from .engine.state import WorkflowState
from .exceptions import WorkflowHaltError
from .utils.task_logger import remove_task_handler, setup_task_logging

logger = logging.getLogger(__name__)

# 开发模式节点流水线
_DEV_PHASES: list[tuple[str, Any]] = [
    ("requirement", node_requirement),
    ("design", node_design),
    ("ddl", node_ddl),
    ("sql", node_sql),
    ("review", node_review),
    ("dqc", node_dqc),
    ("report", node_report),
]

# checkpoint 产物判据：phase → 必须在场的 state 产物键（report 为末 Phase
# 无需续跑判据；dqc_result 实为 DQC SQL 文本，见 dqc.py）
_CHECKPOINT_PRODUCT_KEYS: dict[str, str] = {
    "requirement": "requirement_summary",
    "design": "design_scheme",
    "ddl": "ddl_content",
    "sql": "sql_content",
    "review": "review_result",
    "dqc": "dqc_result",
}

# phase 名 → phase_gates 判据键（完成即证据映射用）
_PHASE_TO_GATE: dict[str, str] = {
    "sql": "phase4",
    "review": "phase45",
    "dqc": "phase5",
    "report": "phase6",
}

# 变更管理节点流水线
_CHANGE_PHASES: list[tuple[str, Any]] = [
    ("change_identify", node_change_identify),
    ("change_document", node_change_document),
    ("change_sql", node_change_sql),
    ("change_review", node_change_review),
    ("change_merge", node_change_merge),
    ("change_archive", node_change_archive),
]

# 审查模式节点流水线（与 dev 共用 requirement/review/dqc/report 节点）
_REVIEW_PHASES: list[tuple[str, Any]] = [
    ("requirement", node_requirement),
    ("review", node_review),
    ("dqc", node_dqc),
    ("report", node_report),
]

# 确认回调类型：接收 WorkflowState，返回 True 继续 / False 停止
ConfirmCallback = Callable[[WorkflowState], bool]
# 进度回调类型：接收 (阶段名, 阶段序号, 总阶段数, 状态)
ProgressCallback = Callable[[str, int, int, WorkflowState], None]
# Phase 完成回调类型：接收 (阶段名, 状态) —— P1-3 断点续跑 checkpoint 落盘点
PhaseCompleteCallback = Callable[[str, WorkflowState], None]


def _completed_prefix_len(completed: list[str], phase_names: list[str]) -> int:
    """计算 completed 与当前 Phase 序列一致的真前缀长度。

    防御异构/损坏 manifest：首项不匹配即 0（全量重跑），
    尾部未知 Phase 名截断到已知前缀。
    """
    n = 0
    for done, current in zip(completed, phase_names, strict=False):
        if done != current:
            break
        n += 1
    return n


def _is_halt_error(error_msg: str) -> bool:
    """判断错误消息是否表示工作流应终止。

    优先依赖结构化异常 WorkflowHaltError（参见 _run_pipeline 中的捕获）。
    此函数仅作降级辅助：当节点未抛出 WorkflowHaltError 但错误消息
    明确包含终止标记时，仍然终止工作流。
    """
    lowered = error_msg.lower()
    # 精确匹配终止标记，避免误判（如"终止符"、"terminated"等非致命场景）
    halt_markers = ["[终止]", "终止工作流", "halt", "fatal"]
    return any(marker in lowered for marker in halt_markers)


# 第十刀补丁解析器已下沉 helpers（RE_PATCH_BLOCK / apply_sql_patches），
# core 与 sql._self_check_fix 共用（第十一刀 11a，run 13 实录自检层漏接）。
def _record_adopted_fixes(state: WorkflowState, issues: list) -> None:
    """记录本轮修复环采纳的审查发现（P1 翻旧账防护，ui-checklist-demo5 实录）。

    摘要截断 120 字符防 prompt 膨胀；同 message 去重（跨轮同一发现不重复记）；
    上限 20 条防历史堆积。消费方：审查维度 prompt 的 $adopted_fixes 纪律区
    + 修复 prompt 的"上轮已采纳"节。
    """
    existing = list(state.get("_adopted_fixes") or [])
    seen = set(existing)
    for issue in issues:
        msg = str(issue.get("message") or "")[:120]
        if not msg or msg in seen:
            continue
        seen.add(msg)
        existing.append(msg)
    state["_adopted_fixes"] = existing[-20:]


def _build_rejection_feedback(rejected_lint: list[str], fix_count: int) -> str:
    """被拒修复的反馈 prompt 节（第 26 刀 b：小步修纪律）。

    enforce-check refund 实录：修复模型每轮输出 5000+ 字符大改版试图
    一并修全部语义 Critical，反而引入新 lint ERROR（1→2→5）被门禁全拒，
    3 轮零成效。根因是模型不知道"被拒=改动面太大"，重复大改版。
    反馈明示小步修纪律：只修 1-2 项、其余逐字不动——lint ERROR 数是
    门禁的接受标准，改动面越小引入新错的概率越低。
    """
    names = "\n".join(f"- {m}" for m in rejected_lint)
    return (
        "\n\n## 上一次修复被拒绝的原因（第 "
        f"{fix_count} 次尝试，本次必须改变策略）\n"
        "上一次修复引入了以下新的规范/语法错误，已被门禁整体回退，原 SQL 未变：\n"
        f"{names}\n\n"
        "**小步修纪律（强制）**：上一次失败的原因是改动面太大——试图一次修"
        "所有问题反而引入新错误。本次**只修复问题清单中的前 1-2 项**（优先"
        "机械类：大小写/缺分区/除法保护），**其余部分保持与原 SQL 逐字相同**"
        "——包括空行、注释、缩进、未点名问题的写法。修复项之外的任何改动"
        "都可能触发门禁再次拒绝。"
    )


def _run_fix_loop(state: WorkflowState) -> WorkflowState:
    """审查→修复循环：根据审查发现的问题让 LLM 修复 SQL。"""
    from .config.settings import get_settings
    from .engine.nodes.helpers import (
        RE_PATCH_BLOCK,
        apply_sql_patches,
        call_llm,
        extract_sql_block,
        is_valid_sql,
        save_artifact,
    )

    req_name = state.get("metadata", {}).get("requirement_name", "unknown")
    sql_content = state.get("sql_content", "")
    issues = state.get("_review_issues", [])

    if not sql_content or not issues:
        return state

    # 本轮修复的问题清单即"采纳记录"——审查复检时据此防翻旧账
    # （ui-checklist-demo5 实录：SQL 按上轮审查建议删维表 JOIN，下轮
    # 审查又拿设计方案原文判 Critical，两个权威间横跳 3 轮修不动）
    _record_adopted_fixes(state, issues)

    # 最大迭代保护：防止无限循环。收敛感知（converge-20261111）：review 侧
    # 已按「Critical 严格下降可超 max、平台期/回升 halt」决策，这里必须同源
    # ——否则 review 放行第 4 轮而 core 按固定 max 跳过，残留 Critical 却
    # success=True（假通过实录）。
    from .engine.nodes.review import _decide_fix_budget

    fix_iterations = state.get("fix_iterations", 0)
    max_fix_iterations = get_settings().max_fix_iterations
    history = state.get("_critical_history") or []
    if _decide_fix_budget(history, fix_iterations, max_fix_iterations) == "halt":
        logger.warning(
            "[task=%s] 修复循环: 预算判定 halt（已用 %d 轮，Critical 轨迹 %s），跳过",
            req_name,
            fix_iterations,
            "→".join(map(str, history)) or "-",
        )
        state["_needs_fix_loop"] = False
        return state

    # 格式化审查问题（刀②：条目携带维度归属——确定性条目自带 [规范]/[试跑]
    # 原文前缀不再重复贴维度；LLM 发现补维度给修复模型定位上下文）
    issues_lines = []
    for i, issue in enumerate(issues, 1):
        severity = issue.get("severity", "Unknown")
        message = issue.get("message", "")
        dimension = issue.get("dimension", "")
        if dimension and not message.startswith("["):
            issues_lines.append(f"{i}. [{severity}][{dimension}] {message}")
        else:
            issues_lines.append(f"{i}. [{severity}] {message}")
    issues_formatted = "\n".join(issues_lines)

    # after-batch1b 实录（2026-11-02）：修复环两轮都因「引入新 lint ERROR」
    # 被整体回退，模型始终不知道自己改坏了什么 → 重复同类修复 → 3/3 用例
    # 确定性 halt。回退门禁正确，缺的是反馈回路：被拒修复引入的规范错误
    # 必须进下一轮 prompt。
    rejected_lint = state.get("_rejected_fix_lint") or []
    if rejected_lint:
        issues_formatted += _build_rejection_feedback(
            rejected_lint, state.get("_rejected_fix_count", 0)
        )

    # DDL 修复通道（converge-20261103b 实录，2026-11-04）：审查 Critical 锚在
    # Phase3 的 DDL（如 inc_day 同时出现在普通列与 PARTITIONED BY，建表直接
    # 报错）时，重写 ETL SQL 修不动目标——2 轮预算全烧空后确定性 halt。
    # 命中 DDL 锚 → 先走一次 ddl_gen 定向重生成（旧 DDL 全文 + 审查发现原文
    # 为修复基础），成功就地更新 DDL 并回写交付文件，本轮不消耗 ETL 预算、
    # 不再叠加 SQL 修复（交回审查复检）；失败保留旧 DDL，回退 ETL 修复路径。
    # 每管道至多 1 次（converge-20261104 跑飞实录：DDL 不变量不递增预算，
    # 锚词过宽命中「SELECT vs DDL」类 SQL 侧缺陷 → 审查→DDL 修复无界循环）。
    ddl_anchored = _ddl_anchored_issues(issues)
    if (
        ddl_anchored
        and state.get("ddl_content")
        and state.get(_DDL_FIX_COUNT_KEY, 0) < 1
        and _try_fix_ddl(state, ddl_anchored, call_llm, extract_sql_block, save_artifact)
    ):
        state["_needs_fix_loop"] = False
        return state
    # DDL 修复失败（或无 DDL 锚/已用尽）：errors 已记录，继续走下方 ETL 修复路径

    # 组装修复 prompt（与 Phase 4 生成自检共用同一提示词契约）
    # run 9（UI）实录：修复 prompt 注入 DDL——对齐类 Critical（输出别名
    # 缩写 vs DDL 全称）没列名权威清单修不齐，2 轮烧完 halt
    from .engine.nodes.helpers import build_sql_fix_prompt

    prompt = build_sql_fix_prompt(
        sql_content,
        issues_formatted,
        ddl_content=state.get("ddl_content", ""),
        adopted_fixes=state.get("_adopted_fixes") or [],
    )

    logger.info("[task=%s] 修复循环: 发送修复 prompt（%d 字符）", req_name, len(prompt))

    try:
        fix_response = call_llm(state, "sql_fix", prompt)
    except Exception as e:
        # 修复失败不应炸管道（v4 实测：空响应重试耗尽曾杀死 Phase 6）——
        # 降级：记录错误、保留未修复 SQL、清除回环标志、继续后续阶段。
        # 第九刀 9b（run 12 实录）：失败尝试同样消耗预算——否则网关持续
        # 故障时审查→失败→复审 无界循环（review 的 halt 条件够不着）。
        state.setdefault("errors", []).append(f"修复循环 LLM 调用失败，保留未修复 SQL: {e!s}")
        logger.error(
            "[task=%s] 修复循环: LLM 调用失败，保留原 SQL 继续管道: %s",
            req_name,
            e,
            exc_info=True,
        )
        state["fix_iterations"] = state.get("fix_iterations", 0) + 1
        state["_needs_fix_loop"] = False
        return state

    # 第十刀：响应含补丁块 → 逐块应用（SEARCH 恰好命中 1 次），未改动
    # 区域逐字节保留；任一块失配 → 整次修复被拒，按 9b 消耗预算。
    # 无补丁块 → 回退全文重写路径（向后兼容）。
    if RE_PATCH_BLOCK.search(fix_response):
        patched = apply_sql_patches(sql_content, fix_response)
        if patched is None:
            logger.warning(
                "[task=%s] 修复循环: 补丁块应用失败（SEARCH 未恰好命中 1 次），拒绝本次修复",
                req_name,
            )
            state["fix_iterations"] = state.get("fix_iterations", 0) + 1
            state["_needs_fix_loop"] = False
            return state
        fixed_sql = patched
    else:
        fixed_sql = extract_sql_block(fix_response)

        if not is_valid_sql(fixed_sql):
            logger.warning(
                "[task=%s] 修复循环: LLM 修复输出无效（%d 字符），保留原 SQL",
                req_name,
                len(fixed_sql),
            )
            state["fix_iterations"] = state.get("fix_iterations", 0) + 1
            state["_needs_fix_loop"] = False
            return state

    # 第十一刀 11b（run 13 实录）：截断防护——第 3 轮全文重写接受了 2094
    # 字符微缩输出（原 29KB），语句删一半 re-lint ERROR 数自然降，门禁只数
    # 错误不看覆盖面。体量骤减一半以上 = 删内容不是修内容，拒绝并消耗预算。
    if len(fixed_sql) < len(sql_content) * 0.5:
        logger.warning(
            "[task=%s] 修复循环: 疑似截断（%d → %d 字符，<50%%），拒绝本次修复",
            req_name,
            len(sql_content),
            len(fixed_sql),
        )
        state["fix_iterations"] = state.get("fix_iterations", 0) + 1
        state["_needs_fix_loop"] = False
        return state

    # run 5 实录：fix2 与修复前 SQL 逐字节相同（diff 为空）——零改动修复
    # 曾被照单接受，白烧一轮 LLM 修复 + 一轮完整复审。拒绝并标记
    # _fix_no_progress，管道据此跳过无意义重审直接终止转人工
    # （用户拍板 2026-10-20）。第九刀 9b 语义：被拒尝试同样消耗预算。
    if fixed_sql.strip() == sql_content.strip():
        logger.warning(
            "[task=%s] 修复循环: 零改动（修复输出与修复前 SQL 相同），拒绝本次修复",
            req_name,
        )
        state["fix_iterations"] = state.get("fix_iterations", 0) + 1
        state["_needs_fix_loop"] = False
        state["_fix_no_progress"] = True
        return state

    # 刀②（run 5 复盘）：本地 re-lint 门禁——修复环曾越修越多
    # （7→10 个 Critical 振荡实录）。ERROR 数回退 = 本次修复在引入新问题，
    # 拒绝并保留原 SQL；有净改善（含部分修复）则接受，交回审查复检。
    # 第九刀 9b（run 12 实录）：被拒尝试同样消耗预算——旧语义「不增，
    # 清标志防死循环」防不住复审重置回环标志（审查→被拒→复审 无界循环，
    # halt 条件 fix_iterations>=max 永远够不着）。预算按尝试次数计：
    # 连续 3 次被拒后 review 节点确定性 halt。
    from .engine.nodes.review import _lint_sql_issues

    def _lint_key(issue: dict) -> str:
        """比较用键：剥离行号（修复会推移行号，同一问题不算「新引入」）。"""
        msg = issue.get("message", "")
        return msg.split(" (line ")[0].strip()

    before_lint = [i for i in _lint_sql_issues(sql_content) if i["severity"] == "Critical"]
    before_errors = len(before_lint)
    fixed_lint = _lint_sql_issues(fixed_sql)
    after_errors = sum(1 for i in fixed_lint if i["severity"] == "Critical")
    if after_errors > before_errors:
        logger.warning(
            "[task=%s] 修复循环: 本地 re-lint 回退（ERROR %d→%d），拒绝本次修复，保留原 SQL",
            req_name,
            before_errors,
            after_errors,
        )
        # 第 26 刀 a)（enforce-check refund 实录）：拒绝路径落审计副本——
        # 此前只有接受路径落 _fixN，拒绝零材料复盘（3 轮全拒看不到模型
        # 到底改了什么、新 ERROR 出在哪行）
        try:
            reject_no = state.get("fix_iterations", 0) + 1
            save_artifact(state, f"Phase4-{req_name}_reject{reject_no}.sql", fixed_sql)
        except Exception:
            logger.warning("[task=%s] 拒绝修复审计副本落盘失败", req_name, exc_info=True)
        # 反馈回路（after-batch1b 实录）：把本次修复引入的错误留给下一轮 prompt，
        # 否则模型重复同类修复、两轮耗尽后确定性 halt。
        before_keys = {_lint_key(i) for i in before_lint}
        introduced = [
            i.get("message", "")
            for i in fixed_lint
            if i["severity"] == "Critical" and _lint_key(i) not in before_keys
        ]
        state["_rejected_fix_lint"] = introduced or [
            i.get("message", "") for i in fixed_lint if i["severity"] == "Critical"
        ]
        state["_rejected_fix_count"] = state.get("_rejected_fix_count", 0) + 1
        state["fix_iterations"] = state.get("fix_iterations", 0) + 1
        state["_needs_fix_loop"] = False
        return state
    if after_errors:
        logger.info(
            "[task=%s] 修复循环: re-lint 仍有 %d 项 ERROR（原 %d 项，净改善），交回审查复检",
            req_name,
            after_errors,
            before_errors,
        )
    # 修复被接受：上一轮被拒反馈已失效，清空避免污染后续轮次
    state.pop("_rejected_fix_lint", None)

    # 保存修复后的 SQL
    fix_iterations = state.get("fix_iterations", 0)
    req_name = state.get("metadata", {}).get("requirement_name", "etl_sql")
    # 规范文件回写：Phase4-{req}.sql 是交付物本体（evals 对全部 Phase4-*.sql
    # 做 linter、下游按规范文件消费），_fixN 只作审计副本——不回写等于
    # 交付物停留在修复前版本
    canonical_sql_file = state.get("sql_file", "")
    sql_path = save_artifact(state, f"Phase4-{req_name}_fix{fix_iterations + 1}.sql", fixed_sql)
    state["sql_content"] = fixed_sql
    state["sql_file"] = canonical_sql_file or sql_path
    state["fix_iterations"] = fix_iterations + 1
    state["_needs_fix_loop"] = False

    if canonical_sql_file:
        try:
            from .engine.nodes.sql import _resolve_sql_path

            _resolve_sql_path(state, canonical_sql_file).write_text(fixed_sql, encoding="utf-8")
            logger.info(
                "[task=%s] 修复循环: 修复 SQL 已回写规范文件 %s", req_name, canonical_sql_file
            )
        except Exception:
            logger.warning(
                "[task=%s] 修复循环: 规范 SQL 文件回写失败（审计副本已保存）",
                req_name,
                exc_info=True,
            )

        # run 7 实录：回写后工具链产物联动刷新——校验报告/血缘图/成本预警
        # 曾停留在修前快照（校验报告引用已消失的旧别名，审查判"过期信息"，
        # state 的 validation_result 同样陈旧并污染复审 prompt）。试跑报告
        # 不刷：平台调用昂贵且 Phase 4 有专属 trialfix 环，不在修复环重复。
        from .engine.nodes.sql import _auto_cost_estimate, _auto_lineage_async, _auto_validate

        try:
            _auto_validate(state, canonical_sql_file)
            _auto_lineage_async(state, canonical_sql_file)
            _auto_cost_estimate(state, canonical_sql_file)
        except Exception:
            logger.warning(
                "[task=%s] 修复循环: 工具链产物刷新失败（交付物可能停留在修前版本）",
                req_name,
                exc_info=True,
            )

    logger.info(
        "[task=%s] 修复循环完成: fix_iterations=%d, fixed_sql=%d 字符",
        req_name,
        fix_iterations + 1,
        len(fixed_sql),
    )

    return state


# 审查发现消息中「DDL 自身缺陷」的锚词——converge-20261104 跑飞实录：
# 裸 \bDDL\b 会命中「SELECT 输出列 vs DDL」类 SQL 侧缺陷（DDL 是权威、
# 缺陷在 SELECT 列表），DDL 通道被反复误触发。只认真正指向建表侧的信号：
# 「建表语句/建表直接报错」「PARTITIONED BY」「重复列」。
_DDL_ANCHOR_RE = re.compile(r"建表|PARTITIONED\s+BY|重复列", re.IGNORECASE)

# DDL 定向重生成审计副本计数（state 级，从 1 起：_fix1/_fix2…）
_DDL_FIX_COUNT_KEY = "_ddl_fix_count"


def _ddl_anchored_issues(issues: list) -> list:
    """筛出消息锚在 DDL 上的审查发现（Critical 优先，全级别均可触发）。"""
    return [
        i
        for i in issues
        if i.get("severity", "").lower() in ("critical", "error", "warning")
        and _DDL_ANCHOR_RE.search(i.get("message", ""))
    ]


def _try_fix_ddl(
    state: WorkflowState,
    ddl_issues: list,
    call_llm,
    extract_sql_block,
    save_artifact,
) -> bool:
    """DDL 定向重生成：审查发现 + 旧 DDL 全文 → ddl_gen → 校验就地更新。

    Returns:
        True=DDL 已更新（本轮到此为止，交回审查复检）；False=失败
        （旧 DDL 保留，errors 已记录，调用方回退 ETL 修复路径）。
    """
    req_name = state.get("metadata", {}).get("requirement_name", "unknown")
    old_ddl = state.get("ddl_content", "")
    # 尝试即消耗（成功/失败都算）：converge-20261104 跑飞实录，失败不计数 +
    # 预算不过 ERT 轮 → 同一缺陷反复重试无界循环。
    state[_DDL_FIX_COUNT_KEY] = state.get(_DDL_FIX_COUNT_KEY, 0) + 1

    issues_formatted = "\n".join(
        f"- [{i.get('severity', 'Unknown')}] {i.get('message', '')}" for i in ddl_issues
    )
    prompt = (
        "你是数据仓库 DDL 修复专家。审查环节发现当前目标表 DDL 存在以下问题，"
        "请修复后重新输出**完整 DDL**（SQL 代码块包裹，逐表建齐，不要省略任何表）。\n\n"
        f"## 审查发现的问题\n\n{issues_formatted}\n\n"
        f"## 当前 DDL（修复基础，在其上修复而非另起炉灶）\n\n"
        f"```sql\n{old_ddl}\n```\n\n"
        "要求：\n"
        "1. 只修审查点名的问题，未点名的表/列/注释保持逐字节不变；\n"
        "2. 只输出 CREATE TABLE 语句——严禁输出 INSERT/INSERT OVERWRITE 等 DML"
        "（本文件是表结构交付物，加工 SQL 属另一交付物）；\n"
        "3. 分区列不得同时出现在普通列定义与 PARTITIONED BY 中（Hive/Spark"
        "会因同名重复列直接报错）——重复的分区列只保留 PARTITIONED BY 声明。"
    )

    try:
        resp = call_llm(state, "ddl_gen", prompt)
    except Exception as e:
        state.setdefault("errors", []).append(f"DDL 定向修复 LLM 调用失败，保留旧 DDL: {e!s}")
        logger.warning("[task=%s] DDL 定向修复调用失败: %s", req_name, e)
        return False

    new_ddl = extract_sql_block(resp)
    # 与 P1-1 一致性兜底同一阈值：>50 字符且含 create table 才算有效产出
    if len(new_ddl) <= 50 or not re.search(r"create\s+table", new_ddl, re.IGNORECASE):
        logger.warning(
            "[task=%s] DDL 定向修复输出无效（%d 字符），保留旧 DDL", req_name, len(new_ddl)
        )
        state.setdefault("errors", []).append("DDL 定向修复输出无效，保留旧 DDL")
        return False

    # 零改动防护（converge-20261104 跑飞实录）：模型原样吐回 DDL 时若照单
    # 接受，审查会再次报同样的 DDL 缺陷 → 无界循环。逐字节相同 = 没修。
    # 第二十四刀（after-p4 实录）：零改动 ≠ 管道错误——审查锚词误触发
    # （SQL 侧缺陷消息带「PARTITIONED BY」等建表词）时 DDL 本无毛病，
    # 模型原样吐回是正确行为；记入 errors 会污染记分卡（refund_iterative
    # 唯一 FAIL 就是这条遥测）。降为日志警告 + 通道计数，回退 ETL 路径照旧。
    if new_ddl.strip() == old_ddl.strip():
        logger.warning("[task=%s] DDL 定向修复零改动（与原 DDL 相同），回退 ETL 修复路径", req_name)
        state["_ddl_fix_zero_change"] = state.get("_ddl_fix_zero_change", 0) + 1
        return False

    # 表结构交付物不得混入 DML（converge-20261106 实录：修复输出把
    # INSERT OVERWRITE 追加进 Phase3-表结构.sql）——无效产出，保留旧 DDL。
    if re.search(r"\binsert\s+(?:overwrite|into)\b", new_ddl, re.IGNORECASE):
        logger.warning("[task=%s] DDL 定向修复输出混入 DML 语句，视为无效", req_name)
        state.setdefault("errors", []).append("DDL 定向修复输出混入 DML 语句，保留旧 DDL")
        return False

    fix_no = state[_DDL_FIX_COUNT_KEY]
    # 规范文件回写（与 ETL 修复同语义）：Phase3-表结构.sql 是交付物本体
    canonical_ddl_file = state.get("ddl_file", "")
    ddl_path = save_artifact(state, f"Phase3-表结构_fix{fix_no}.sql", new_ddl)
    state["ddl_content"] = new_ddl
    if canonical_ddl_file:
        state["ddl_file"] = canonical_ddl_file
        try:
            from .engine.nodes.sql import _resolve_sql_path

            _resolve_sql_path(state, canonical_ddl_file).write_text(new_ddl, encoding="utf-8")
            logger.info("[task=%s] DDL 定向修复已回写规范文件 %s", req_name, canonical_ddl_file)
        except Exception:
            logger.warning(
                "[task=%s] DDL 规范文件回写失败（审计副本已保存）", req_name, exc_info=True
            )
    else:
        state["ddl_file"] = ddl_path

    logger.info(
        "[task=%s] DDL 定向修复完成: %d → %d 字符（%d 项 DDL 锚定发现）",
        req_name,
        len(old_ddl),
        len(new_ddl),
        len(ddl_issues),
    )
    return True


def _run_pipeline(
    state: WorkflowState,
    phases: list[tuple[str, Any]],
    interactive: bool = False,
    confirm_after: str | None = None,
    on_confirm: ConfirmCallback | None = None,
    on_progress: ProgressCallback | None = None,
    on_phase_complete: PhaseCompleteCallback | None = None,
) -> AqueductResult:
    """统一的工作流管线执行器。

    Args:
        state: 初始工作流状态。
        phases: 节点流水线列表，每项为 (阶段名, 节点函数)。
        interactive: 是否启用交互模式。
        confirm_after: 在该阶段完成后触发确认回调（如 "requirement"）。
        on_confirm: 确认回调函数。
        on_progress: 进度回调函数。
        on_phase_complete: Phase 真正完成后的回调（P1-3 断点续跑 checkpoint）。
            触发时机：节点成功返回且未 halt；审查→修复回环中不触发
            （回环 continue 跳过），回环收敛后触发一次。回调异常只告警不阻塞管道。

    Returns:
        AqueductResult 包含所有产出物和状态。
    """
    total = len(phases)
    halted = False
    errors: list[str] = []

    # 设置任务级日志（不创建目录，FileHandler 在目录不存在时优雅降级）
    req_name = state.get("metadata", {}).get("requirement_name", "unknown")
    # 落点与产物目录同源（helpers.get_output_dir）——2026-11-23 实录：
    # 此处自行拼接 project_root/"output"/相对路径，--output output/x 时
    # 双写 output/output/x，UI 运行列表按 task.*.log 判据永远不认该 run
    from .engine.nodes.helpers import get_output_dir

    out_dir = get_output_dir(state)
    log_file_path = out_dir / f"task.{datetime.now():%Y-%m-%d}.log"
    task_handler = setup_task_logging(
        req_name, log_file_path, logger_name=__name__.split(".", 1)[0]
    )

    logger.info("[task=%s] 管道启动: phases=%d", req_name, total)

    # 平台能力横幅（开源通用化）：启动时可见本次运行声明了哪些平台能力
    from .platform import log_platform_banner

    log_platform_banner()

    # 初始化错误恢复策略
    recovery = RecoveryStrategy()

    # P1-3 checkpoint 产物判据（run12 实录 2026-10-27 替代 errors 基线冻结）：
    # 旧规则「任一 Phase 完成时 errors 超启动基线 → 永久冻结」在 Phase1 良性
    # 降级（勘误注记类 errors）时冻结全程，--resume 永远失效。新规则：前缀内
    # 每个已知 Phase 的产物 state 键在场即可 checkpoint——降级但产物完整
    # （如修复循环保留原 SQL）可续跑；产物真缺失（fixbatch 实录 sql_gen 超时
    # → sql_content 缺失）冻结在本 Phase 及其后，resume 不会跳过失败 Phase。
    checkpoint_products_missing = False

    i = 0
    while i < len(phases):
        phase_name, node_func = phases[i]
        idx = i + 1

        # 进度回调
        if on_progress:
            on_progress(phase_name, idx, total, state)

        # 带恢复策略的节点执行（临时错误可重试）
        attempt = 0
        max_retries = recovery._policy.max_retries

        while attempt <= max_retries:
            attempt += 1
            try:
                state = node_func(state)
                break
            except WorkflowHaltError as e:
                state.setdefault("errors", []).append(f"{phase_name}: {e!s}")
                logger.warning("[task=%s] 管道终止: phase=%s, 原因=%s", req_name, phase_name, e)
                halted = True
                break
            except Exception as e:
                severity = recovery.classify_error(e)

                if severity == ErrorSeverity.TRANSIENT and attempt < max_retries:
                    result = recovery.recover(phase_name, e, attempt)
                    logger.warning(
                        "[task=%s] 阶段 '%s' 临时错误，第 %d/%d 次重试 (%.1fs): %s",
                        req_name,
                        phase_name,
                        attempt,
                        max_retries,
                        result.delay_seconds,
                        e,
                    )
                    recovery.wait_and_retry(result)
                    continue

                # 非临时错误或已达重试上限
                if severity == ErrorSeverity.VALIDATION:
                    result = recovery.recover(phase_name, e, attempt)
                    state.setdefault("errors", []).append(f"{phase_name}: {result.message}")
                    logger.warning(
                        "[task=%s] 阶段 '%s' 校验错误，跳过: %s",
                        req_name,
                        phase_name,
                        e,
                    )
                    break

                # 致命错误
                state.setdefault("errors", []).append(f"{phase_name}: {e!s}")
                logger.error("阶段 '%s' 异常: %s", phase_name, e, exc_info=True)
                break

        if halted:
            break

        # 检查是否有致命错误需要终止（基于错误消息中的终止标记）
        errors = state.get("errors", [])
        if errors and _is_halt_error(errors[-1]):
            logger.warning(
                "[task=%s] 管道终止: phase=%s, 原因=%s",
                req_name,
                phase_name,
                errors[-1],
            )
            halted = True
            break

        # 审查→修复回环
        if phase_name == "review" and state.get("_needs_fix_loop"):
            from .config.settings import get_settings

            fix_iterations = state.get("fix_iterations", 0)
            max_fix_iterations = get_settings().max_fix_iterations
            if fix_iterations >= max_fix_iterations:
                logger.warning(
                    "[task=%s] 修复循环: 已达最大迭代次数 %d/%d，跳过回环，继续后续阶段",
                    req_name,
                    fix_iterations,
                    max_fix_iterations,
                )
                state["_needs_fix_loop"] = False
            else:
                logger.info("[task=%s] 审查→修复回环：回到审查阶段重新审查", req_name)
                state = _run_fix_loop(state)
                # run 5 实录：零改动修复（输出与修复前 SQL 相同）——重审
                # 同一份 SQL 只会得到同一批发现，跳过无意义重审直接终止，
                # 与审查门禁 halt 同样落人工跟进清单
                if state.get("_fix_no_progress"):
                    state["_fix_no_progress"] = False
                    msg = "[终止] 修复循环零改动（修复输出与修复前 SQL 相同），重审无意义，管道终止"
                    state.setdefault("errors", []).append(f"review: {msg}")
                    logger.error("[task=%s] %s", req_name, msg)

                    from .engine.nodes.review import _save_halt_followup

                    _save_halt_followup(state, req_name, state.get("_review_issues") or [], msg)
                    halted = True
                    break
                # 回到 review 节点重新审查（修复后的 SQL 已在 state 中）
                review_idx = next(
                    (j for j, (name, _) in enumerate(phases) if name == "review"),
                    None,
                )
                if review_idx is not None:
                    i = review_idx
                    continue

        # P1-3 断点续跑：Phase 真正完成后落 checkpoint
        # （halt 的 Phase、回环 continue 重审中的 review 均不会走到这里）
        # 产物在场判据：本 Phase 产物键缺失 → 本 Phase 及其后不 checkpoint
        # （前缀完整性——resume 不得跳过产物缺失的失败 Phase）；
        # 降级但产物完整 → 照常 checkpoint（resume 从断点续跑而非从头重来）
        if on_phase_complete is not None and not halted:
            required_key = _CHECKPOINT_PRODUCT_KEYS.get(phase_name)
            if required_key and not state.get(required_key):
                checkpoint_products_missing = True
                logger.warning(
                    "[task=%s] 断点续跑: phase=%s 产物 %s 缺失，"
                    "checkpoint 冻结在本 Phase 及其后，--resume 将从本 Phase 重跑",
                    req_name,
                    phase_name,
                    required_key,
                )
            elif not checkpoint_products_missing:
                try:
                    # 完成即证据（P1，ClaudeCode 借鉴区）：Phase 完成事件时
                    # 把 evidence 快照进 metadata——UI/交付总报告直接引用
                    # （校验报告/审查报告/血缘图路径），不再按文件名 pattern 猜
                    phase_key = f"{phase_name}_evidence"
                    completion = phase_completion(state)
                    evidence = completion.get("evidence", {}).get(
                        _PHASE_TO_GATE.get(phase_name, ""), []
                    )
                    if evidence:
                        state["metadata"] = {
                            **(state.get("metadata", {})),
                            phase_key: evidence,
                        }
                    on_phase_complete(phase_name, state)
                except Exception:
                    logger.warning("断点续跑 checkpoint 回调异常（不阻塞管道）", exc_info=True)

        # 交互确认：在指定阶段完成后暂停等待用户确认
        if (
            interactive
            and confirm_after
            and phase_name == confirm_after
            and on_confirm
            and not on_confirm(state)
        ):
            logger.info("用户确认停止工作流")
            halted = True
            break

        i += 1

    logger.info(
        "[task=%s] 管道结束: success=%s, halted=%s, artifacts=%d, errors=%d",
        req_name,
        len(errors) == 0 and not halted,
        halted,
        len(state.get("artifacts", [])),
        len(errors),
    )

    # 清理后台线程资源（防止线程泄漏）
    lineage_executor = state.get("_lineage_executor")
    if lineage_executor is not None:
        with contextlib.suppress(Exception):
            lineage_executor.shutdown(wait=False)
        state.pop("_lineage_executor", None)
        state.pop("_lineage_future", None)

    # 清理任务日志处理器
    remove_task_handler(task_handler)

    return AqueductResult(state, halted=halted)


class AqueductResult:
    """工作流执行结果。"""

    def __init__(self, state: WorkflowState, halted: bool = False) -> None:
        self._state = state
        self._halted = halted

    @property
    def state(self) -> WorkflowState:
        """完整工作流状态。"""
        return self._state

    @property
    def artifacts(self) -> list[str]:
        """产出文件路径列表。"""
        return self._state.get("artifacts", [])

    @property
    def errors(self) -> list[str]:
        """错误消息列表。"""
        return self._state.get("errors", [])

    @property
    def degradations(self) -> list[str]:
        """降级清单（试跑环境失败/血缘生成失败/DQC 部分降级）。

        与 errors 的区别：errors 含真实 SQL 缺陷（修复环职责）；
        degradations 只含环境性未验证——success=True 也可能带降级，
        UI/调用方据此提示"交付物完整性低于标准"。
        """
        from .engine.nodes.report import _collect_degradations

        return _collect_degradations(self._state)

    @property
    def success(self) -> bool:
        """是否执行成功（无致命错误且未中途终止）。"""
        return len(self.errors) == 0 and not self._halted

    @property
    def halted(self) -> bool:
        """工作流是否中途终止（用户取消或致命错误）。"""
        return self._halted

    @property
    def sql(self) -> str:
        """生成的 ETL SQL 内容。"""
        return self._state.get("sql_content", "")

    @property
    def ddl(self) -> str:
        """生成的 DDL 内容。"""
        return self._state.get("ddl_content", "")

    @property
    def design(self) -> str:
        """设计方案内容。"""
        return self._state.get("design_scheme", "")

    def __repr__(self) -> str:
        if self._halted:
            status = "halted"
        elif self.success:
            status = "success"
        else:
            status = f"failed ({len(self.errors)} errors)"
        return f"AqueductResult({status}, {len(self.artifacts)} artifacts)"


class Aqueduct:
    """Aqueduct 数据开发自动化框架入口。

    三种模式:
        dev()    — 从需求文档到完整交付
        review() — 验证 SQL 变更正确性
        change() — 管理交付后的需求变更

    用法:
        agent = Aqueduct()
        result = agent.dev("requirement.md", output_dir="output/project")
        print(result.artifacts)
        print(result.sql)
    """

    def dev(
        self,
        requirement: str,
        output_dir: str | None = None,
        interactive: bool = False,
        on_confirm: ConfirmCallback | None = None,
        on_progress: ProgressCallback | None = None,
        external_sql_path: str | None = None,
        resume: bool = False,
        requirement_name: str | None = None,
    ) -> AqueductResult:
        """开发模式：从需求文档到完整交付。

        Args:
            requirement: 需求文档路径（.md 文件）或需求文本内容。
            output_dir: 输出目录路径。默认 output/{需求名}/。
            interactive: 是否启用交互模式（Phase 1 后暂停确认）。
            on_confirm: 确认回调（interactive=True 时用于 Phase 1 后确认）。
            on_progress: 进度回调，每个阶段开始时调用。
            external_sql_path: 外部 SQL 文件路径。非空时 Phase 4 跳过 LLM 生成。
            resume: 断点续跑（P1-3）。True 时读取 output_dir 的 checkpoint，
                需求哈希匹配则跳过已完成 Phase 前缀，从断点继续；
                无 checkpoint / 需求已变更时自动退化为全量运行。

        失败自动断点续跑（AQUEDUCT_AUTO_RESUME_ATTEMPTS，默认 1）：降级收尾
        （success=False 且未 halt）且有干净 checkpoint 前缀时，自动带 resume
        重启只重跑降级部分；前缀无增长（确定性缺陷）即停，首 Phase 降级与
        halt 不续跑。

        Returns:
            AqueductResult 包含所有产出物和内容。
        """
        req_path = Path(requirement)
        if req_path.exists():
            from .utils.file_parser import parse_requirement_file

            requirement_text = parse_requirement_file(req_path)
            req_name = req_path.stem
        else:
            requirement_text = requirement
            # 文本输入（UI 粘贴）：从标题/首行派生可读名，不再硬编码 "requirement"
            from .utils.file_parser import derive_requirement_name

            req_name = derive_requirement_name(requirement)
        # 显式指定（CLI 文件名 / API 调用方）优先于派生
        if requirement_name:
            req_name = requirement_name

        from .config.settings import get_settings
        from .utils.table_cache import TableSchemaCache

        settings = get_settings()
        auto_attempts_left = settings.auto_resume_attempts

        # 失败自动断点续跑：降级收尾时带 resume 重启（外层循环）。
        # 每次尝试从干净基态重建 state + 快照覆盖——降级尝试残留的
        # 中间产物（sql_content 等）不得泄漏进下一次尝试（手动 resume
        # 的干净语义同样适用于进程内自动续跑）。
        while True:
            state: WorkflowState = {
                "requirement": requirement_text,
                "mode": "dev",
                "metadata": {"requirement_name": req_name},
                "errors": [],
                "artifacts": [],
            }
            if output_dir:
                state["metadata"]["output_dir"] = output_dir
            if external_sql_path:
                state["external_sql_path"] = external_sql_path

            # 注入表结构缓存（跨 Phase 共享，避免重复 MCP 查询）
            cache_persist_path = settings.project_root / ".cache" / "table_schemas.json"
            state["_table_schema_cache"] = TableSchemaCache(
                ttl_seconds=86400,  # 24 小时
                persist_path=cache_persist_path,
            )

            # P1-3 断点续跑：读取 checkpoint，跳过已完成 Phase 前缀
            phases = _DEV_PHASES
            completed_phases: list[str] = []
            restored_prefix_len = 0
            if resume:
                from .engine.nodes.helpers import get_output_dir
                from .utils.change_analyzer import ChangeAnalyzer

                checkpoint = ChangeAnalyzer(output_dir=get_output_dir(state)).load_checkpoint(
                    requirement_text
                )
                if checkpoint is not None:
                    # 快照不含运行时对象（表结构缓存等），dev() 已注入的实例保持有效
                    ChangeAnalyzer.restore_state(state, checkpoint["state_snapshot"])
                    prefix_len = _completed_prefix_len(
                        checkpoint["phases_completed"], [name for name, _ in _DEV_PHASES]
                    )
                    completed_phases = checkpoint["phases_completed"][:prefix_len]
                    restored_prefix_len = prefix_len
                    phases = _DEV_PHASES[prefix_len:]
                    logger.info(
                        "[task=%s] 断点续跑: 跳过已完成 Phase %s",
                        req_name,
                        completed_phases,
                    )
                    if not phases:
                        logger.info(
                            "[task=%s] 断点续跑: 全部 Phase 已完成，直接返回上次结果", req_name
                        )
                        return AqueductResult(state, halted=False)

            def _save_checkpoint(
                phase_name: str, st: WorkflowState, _completed: list[str] = completed_phases
            ) -> None:
                from .engine.nodes.helpers import get_output_dir
                from .utils.change_analyzer import ChangeAnalyzer

                _completed.append(phase_name)
                ChangeAnalyzer(output_dir=get_output_dir(st)).save_checkpoint(
                    st.get("requirement", ""), _completed, st
                )

            result = _run_pipeline(
                state,
                phases,
                interactive=interactive,
                confirm_after="requirement",
                on_confirm=on_confirm,
                on_progress=on_progress,
                on_phase_complete=_save_checkpoint,
            )

            # 失败自动断点续跑：降级收尾（未 halt）且有干净前缀可复用、
            # 本轮前缀有增长（确定性缺陷重跑不增长，立即停）时带 resume 重启
            if (
                not result.success
                and not result.halted
                and auto_attempts_left > 0
                and len(completed_phases) > restored_prefix_len
            ):
                auto_attempts_left -= 1
                resume = True
                logger.info(
                    "[task=%s] 自动断点续跑: 管道失败收尾（errors=%d），"
                    "从干净前缀 %s 续跑（剩余自动续跑 %d 次）",
                    req_name,
                    len(result.errors),
                    completed_phases,
                    auto_attempts_left,
                )
                continue
            return result

    def change(
        self,
        original: str,
        new: str,
        desc: str = "",
        output_dir: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AqueductResult:
        """变更管理：管理交付后的需求变更。

        Args:
            original: 原始需求文档路径。
            new: 新需求文档路径。
            desc: 变更描述。
            output_dir: 输出目录路径。
            on_progress: 进度回调，每个阶段开始时调用。

        Returns:
            AqueductResult 包含 CR 编号和归档信息。
        """
        orig_path = Path(original)
        new_path = Path(new)

        state: WorkflowState = {
            "requirement": "",
            "mode": "change",
            "original_requirement": orig_path.read_text(encoding="utf-8"),
            "new_requirement": new_path.read_text(encoding="utf-8"),
            "change_description": desc,
            "metadata": {"requirement_name": orig_path.stem},
            "errors": [],
            "artifacts": [],
        }
        if output_dir:
            state["metadata"]["output_dir"] = output_dir

        return _run_pipeline(state, _CHANGE_PHASES, on_progress=on_progress)

    def review_mode(
        self,
        online: str,
        changed: str,
        desc: str = "",
        output_dir: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AqueductResult:
        """审查模式：对比线上 SQL 与变更 SQL，产出审查报告。

        Args:
            online: 线上版本 SQL 文件路径。
            changed: 变更版本 SQL 文件路径。
            desc: 审查背景描述。
            output_dir: 输出目录路径。
            on_progress: 进度回调，每个阶段开始时调用。

        Returns:
            AqueductResult 包含审查报告与差异分析。
        """
        online_path = Path(online)
        changed_path = Path(changed)

        state: WorkflowState = {
            "requirement": desc,
            "mode": "review",
            "online_sql": online_path.read_text(encoding="utf-8"),
            "changed_sql": changed_path.read_text(encoding="utf-8"),
            "metadata": {"requirement_name": online_path.stem},
            "errors": [],
            "artifacts": [],
        }
        if output_dir:
            state["metadata"]["output_dir"] = output_dir

        return _run_pipeline(state, _REVIEW_PHASES, on_progress=on_progress)

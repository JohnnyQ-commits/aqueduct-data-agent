"""Phase 5: DQC 质检节点。"""

from __future__ import annotations

import logging
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import TypedDict

from ...exceptions import LLMError
from ...skills.base import SkillContext
from ...skills.registry import get_skill
from ..state import WorkflowState
from .helpers import call_llm, extract_sql_block, is_valid_sql, save_artifact

logger = logging.getLogger(__name__)


class _DqcCategory(TypedDict):
    """DQC 测试类别定义（P0-3 拆分生成的单元）。"""

    key: str  # 唯一标识（合并排序键）
    name: str  # 类别名（prompt 与 -- [分类-名称] 前缀）
    focus: str  # 本类测试要求（单类 prompt 的核心指令）
    example: str  # 本类格式示例


# P0-3: 5 类测试拆 5 次小调用的类别定义（源自 dqc_quality.tpl.md 全量模板，
# 顺序即合并顺序）。根因（v5 实测）：单发大 prompt 要求同时覆盖 5 类 ×
# 严格注释格式 × 业务反证，约束密度过高——always-thinking 模型 9/9 确定性
# 思考螺旋（烧满 32768 零正文）。单类 prompt 只保留本类指令 + 全局格式契约。
_DQC_CATEGORIES: list[_DqcCategory] = [
    {
        "key": "uniqueness",
        "name": "唯一性",
        "focus": (
            "- 主键字段必须检查两种：重复（group by ... having count(*) > 1）与 NULL\n"
            "- 核心业务字段（度量值、维度键）逐个做非空检查\n"
            '- 主键不明确时，标注"主键待确认"并给出候选主键的唯一性测试'
        ),
        "example": (
            "-- [唯一性-主键重复] 检查 order_id 是否重复\n"
            "-- 权重: High\n"
            "-- 阈值: >0\n"
            "select\n"
            "    order_id,\n"
            "    count(*) as cnt\n"
            "from order_stats\n"
            "where inc_day = '${bizdate}'\n"
            "group by order_id\n"
            "having count(*) > 1\n"
            ";\n"
            "-- 预期: 0 行（主键不应重复）"
        ),
    },
    {
        "key": "refutation",
        "name": "业务逻辑反证",
        "focus": (
            '- 从 domain_context 提取业务规则，反证"不该出现的数据确实没出现"\n'
            "  （如负数金额、非法状态流转、未来日期）\n"
            "- 必须是业务语义反证，不能只检查 NULL\n"
            "- 业务规则有歧义时生成测试并加 -- TODO: clarify 注释"
        ),
        "example": (
            "-- [业务逻辑反证-金额正数] 检查金额是否大于 0\n"
            "-- 权重: High\n"
            "-- 阈值: <=0\n"
            "select\n"
            "    count(*) as invalid_count\n"
            "from order_stats\n"
            "where inc_day = '${bizdate}'\n"
            "  and amount <= 0\n"
            ";\n"
            "-- 预期: 0（金额必须为正）"
        ),
    },
    {
        "key": "consistency",
        "name": "跨表一致性",
        "focus": (
            "- 目标表与源表（从核心 SQL 的输入表识别）总量对比\n"
            "- 维度字段与源表/维表对齐检查\n"
            "- 差异判定写相对值或明确的判定条件，不写绝对值"
        ),
        "example": (
            "-- [跨表一致性-总量对比] 与源表总量对比\n"
            "-- 权重: Medium\n"
            "-- 阈值: 差异>0\n"
            "select\n"
            "    (select count(*) from order_stats where inc_day = '${bizdate}') as target_count,\n"
            "    (select count(*) from source_order where inc_day = '${bizdate}') as source_count\n"
            ";\n"
            "-- 预期: target_count = source_count（或差异在可接受范围内）"
        ),
    },
    {
        "key": "boundary",
        "name": "边界值",
        "focus": (
            "- 数值字段极值合理性（如年龄 > 150 为异常）\n"
            "- 空字符串与特殊字符检查\n"
            "- 格式类字段用正则匹配校验"
        ),
        "example": (
            "-- [边界值-城市非空] 检查 city 是否为空字符串\n"
            "-- 权重: Medium\n"
            "-- 阈值: >0\n"
            "select\n"
            "    count(*) as empty_count\n"
            "from order_stats\n"
            "where inc_day = '${bizdate}'\n"
            "  and (city is null or city = '')\n"
            ";\n"
            "-- 预期: 0（city 不应为空）"
        ),
    },
    {
        "key": "fluctuation",
        "name": "波动监控",
        "focus": (
            "- 总量环比波动率检测（如 |今日-昨日|/昨日 > 50% 为异常），用相对值不用绝对值\n"
            "- 与上一分区对比：inc_day = date_sub('${bizdate}', 1)\n"
            "- 若该表无历史数据场景，改为基于当日分布的异常检测"
        ),
        "example": (
            "-- [波动监控-总量环比] 与昨日总量对比\n"
            "-- 权重: Low\n"
            "-- 阈值: 波动率>50%\n"
            "select\n"
            "    (select count(*) from order_stats where inc_day = '${bizdate}') as today_count,\n"
            "    (select count(*) from order_stats where inc_day = date_sub('${bizdate}', 1)) as yesterday_count\n"
            ";\n"
            "-- 预期: 波动率 < 50%（突增突降需关注）"
        ),
    },
]


def _dqc_input_hash(state: WorkflowState) -> int:
    """计算投机 DQC 的输入指纹（sql + ddl）。

    修复循环改写 SQL 后哈希变化，node_dqc 据此丢弃过期投机结果。
    """
    return hash((state.get("sql_content", ""), state.get("ddl_content", "")))


def build_dqc_category_prompt(state: WorkflowState, category: _DqcCategory) -> str | None:
    """构建单类 DQC prompt（P0-3 拆分模式）。

    Returns:
        prompt 文本。Skill 执行失败时返回 None。
    """
    skill = get_skill("dqc_quality")
    context = SkillContext(
        input={
            "ddl_content": state.get("ddl_content", ""),
            "sql_content": state.get("sql_content", ""),
            "domain_context": state.get("domain_context", ""),
            # TODO-6: 需求摘要 + 设计方案直达 DQC——从 SQL 反推业务规则是
            # 循环论证，业务反证类用例必须知道「SQL 该做什么」
            "requirement_summary": state.get("requirement_summary", ""),
            "design_scheme": state.get("design_scheme", ""),
            # 去模板化 P1 第二批: 探查实证（枚举/唯一性/行数实测）喂给 DQC——
            # 用例的取值域与阈值以实测为准
            "table_profiles": state.get("table_profiles", {}),
            "category": dict(category),
        },
        state=state,
    )
    result = skill.execute(context)
    if not result.success:
        return None
    return result.data.get("prompt", "")


def _has_case_header(sql: str) -> bool:
    """检查 SQL 是否含 DQC 用例注释头（-- [...]）。

    与 _parse_dqc_sql 的拆分契约一致：无注释头的响应无法解析为用例
    （冒烟实测：网关拥塞时返回 55 字符罐头错误文本，非空但无内容）。
    """
    return any(line.strip().startswith("-- [") for line in sql.split("\n"))


def _generate_dqc_split(state: WorkflowState) -> str:
    """P0-3: 拆分生成 DQC —— 每类测试一次小调用，5 类并行，固定顺序合并。

    单类失败降级跳过（合并结果末尾附 [DQC降级] 注释，node_dqc 据此记
    errors），全类失败才抛错——部分降级不再炸整轮（对齐修复循环降级模式）。

    Returns:
        合并后的 DQC SQL（按 _DQC_CATEGORIES 顺序）。
    Raises:
        LLMError: 全部类别生成失败。
    """
    prompts: list[tuple[_DqcCategory, str]] = []
    for cat in _DQC_CATEGORIES:
        prompt = build_dqc_category_prompt(state, cat)
        if prompt is None:
            logger.warning("DQC 类别「%s」prompt 构建失败，该类降级", cat["name"])
            continue
        prompts.append((cat, prompt))

    results: dict[str, str] = {}  # key -> 提取后的 SQL
    failures: list[str] = []  # 失败类别名（含空响应/异常/格式无效）

    def _call_one(cat: _DqcCategory, prompt: str) -> str:
        """单类生成：响应无 -- [ 注释头视为无效（罐头错误/答非所问），
        重试一次，仍无效抛 LLMError（由外层降级）。"""
        for attempt in (1, 2):
            response = call_llm(state, "dqc_gen", prompt)
            sql = extract_sql_block(response).strip()
            if sql and _has_case_header(sql):
                return sql
            logger.warning(
                "DQC 类别「%s」响应无有效用例注释头（尝试 %d/2），响应片段: %.80r",
                cat["name"],
                attempt,
                response,
            )
        raise LLMError(f"类别「{cat['name']}」响应无有效用例（格式不符）")

    with ThreadPoolExecutor(
        max_workers=max(1, len(prompts)), thread_name_prefix="dqc-split"
    ) as pool:
        future_to_cat = {pool.submit(_call_one, cat, prompt): cat for cat, prompt in prompts}
        for fut in as_completed(future_to_cat):
            cat = future_to_cat[fut]
            try:
                results[cat["key"]] = fut.result()
            except Exception as e:
                logger.warning("DQC 类别「%s」生成失败（已降级跳过）: %s", cat["name"], e)
                failures.append(cat["name"])

    if not results:
        raise LLMError(f"DQC 拆分生成失败: 全部 {len(failures)} 类生成失败")

    parts = [results[cat["key"]] for cat in _DQC_CATEGORIES if cat["key"] in results]
    if failures:
        parts.append("-- [DQC降级] 类别「" + "、".join(failures) + "」本轮生成失败，已跳过该类测试")
        logger.warning(
            "DQC 拆分生成部分降级: %d/%d 类成功，失败: %s",
            len(results),
            len(_DQC_CATEGORIES),
            "、".join(failures),
        )
    return "\n\n".join(parts)


def start_dqc_speculative(state: WorkflowState) -> None:
    """投机启动 DQC 生成（PERF-9）：与 Phase 4.5 审查并行。

    DQC 的输入（ddl/sql/domain_context）不依赖审查结果，唯一串行原因是
    修复循环可能改写 SQL——node_dqc 消费时用输入哈希护栏兜住：
    哈希不一致即丢弃、走正常重新生成（见 take_speculative_dqc）。

    Future/executor 存 state（同 _lineage_future 范式）；
    修复循环重跑 review 时，本函数会关闭并替换上一轮的投机。
    失败不阻塞：不启动投机，Phase 5 走正常路径。
    """
    try:
        # 清理上一轮（修复循环重跑 review）的旧投机
        old_executor = state.pop("_dqc_spec_executor", None)
        state.pop("_dqc_spec_future", None)
        state.pop("_dqc_spec_input_hash", None)
        if old_executor:
            old_executor.shutdown(wait=False)

        sql_content = state.get("sql_content", "")
        # 与血缘守卫一致：无效/过短 SQL 不启动（含单测短 SQL 场景）
        if not is_valid_sql(sql_content):
            return

        # P0-3: 投机也走拆分生成（5 类并行小调用，单 future 返回合并结果，
        # PERF-9 的 state 管道不变）
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dqc-spec")
        future = executor.submit(_generate_dqc_split, state)
        state["_dqc_spec_future"] = future
        state["_dqc_spec_executor"] = executor
        state["_dqc_spec_input_hash"] = _dqc_input_hash(state)
        logger.info("投机 DQC 拆分生成已在后台启动（5 类并行，与审查并行，PERF-9/P0-3）")
    except Exception:
        logger.warning("投机 DQC 启动失败，Phase 5 走正常路径", exc_info=True)
        state.pop("_dqc_spec_future", None)
        executor = state.pop("_dqc_spec_executor", None)
        state.pop("_dqc_spec_input_hash", None)
        if executor:
            executor.shutdown(wait=False)


def take_speculative_dqc(state: WorkflowState) -> str | None:
    """消费投机 DQC 结果：输入哈希一致才复用，否则丢弃。

    Returns:
        LLM 响应文本。无投机/哈希不一致/调用失败时返回 None（调用方走正常路径）。
    """
    future: Future | None = state.pop("_dqc_spec_future", None)
    executor: ThreadPoolExecutor | None = state.pop("_dqc_spec_executor", None)
    input_hash = state.pop("_dqc_spec_input_hash", None)

    if future is None:
        return None

    try:
        if input_hash != _dqc_input_hash(state):
            logger.info("投机 DQC 丢弃：SQL 已被修复循环改写（输入哈希不一致）")
            return None

        from ...config.settings import get_settings

        timeout = get_settings().llm_timeout_seconds
        response = future.result(timeout=timeout)
        logger.info("投机 DQC 命中：复用与审查并行生成的结果（PERF-9）")
        return response
    except Exception:
        logger.warning("投机 DQC 消费失败，走正常路径", exc_info=True)
        return None
    finally:
        if executor:
            executor.shutdown(wait=False)


def node_dqc(state: WorkflowState) -> WorkflowState:
    """Phase 5: DQC 质检节点。

    P0-3: 拆分生成 —— 每类测试一次小调用（5 类并行）后按固定顺序合并，
    根治单发大 prompt 的确定性思考螺旋（v5 实测 9/9 烧满 32768 零正文）。
    优先消费 Phase 4.5 投机启动的并行结果（PERF-9，哈希护栏校验）。
    """
    req_name = state.get("metadata", {}).get("requirement_name", "unknown")
    start = time.time()
    logger.info("[task=%s, phase=5] DQC 质检开始", req_name)

    try:
        # PERF-9: 优先复用与审查并行的投机结果
        llm_response = take_speculative_dqc(state)

        if llm_response is None:
            llm_response = _generate_dqc_split(state)

        dqc_sql = extract_sql_block(llm_response)
        # 文件头（目标表/用例数/调度参数语义）——头部是纯注释行，
        # _parse_dqc_sql 按 `-- [` 拆分不受影响
        dqc_sql = _dqc_file_header(state, dqc_sql)

        save_artifact(state, "Phase5-数据质量测试.sql", dqc_sql)
        state["dqc_result"] = dqc_sql
        state["metadata"] = {**(state.get("metadata", {})), "dqc_done": "true"}

        # P0-3: 部分类别降级时记 errors（用户可见，不炸整轮）
        for line in dqc_sql.split("\n"):
            if "[DQC降级]" in line:
                degraded_msg = f"DQC 部分类别降级: {line.strip()}"
                state.setdefault("errors", []).append(degraded_msg)
                logger.warning("[task=%s] %s", req_name, degraded_msg)

        # 尝试自动执行 DQC 测试用例
        _auto_execute_dqc(state, dqc_sql)

        # 质量仪表盘（2026-10-22 对比实录：skill 有、CLI 缺的产物）——
        # 执行与否都生成：跳过时如实标注原因，用例的监控语义可见
        try:
            dashboard = _generate_quality_dashboard(state, dqc_sql)
            save_artifact(state, "Phase5-质量仪表盘.md", dashboard)
        except Exception:
            logger.warning("质量仪表盘生成失败，跳过", exc_info=True)

        elapsed = time.time() - start
        logger.info(
            "[task=%s, phase=5] DQC 质检完成: dqc=%d 字符, 耗时=%.1fs",
            req_name,
            len(dqc_sql),
            elapsed,
        )
    except Exception as e:
        elapsed = time.time() - start
        state.setdefault("errors", []).append(f"DQC 质检异常: {e!s}")
        logger.error(
            "[task=%s, phase=5] DQC 质检异常: %s, 耗时=%.1fs",
            req_name,
            e,
            elapsed,
            exc_info=True,
        )

    return state


def _auto_execute_dqc(state: WorkflowState, dqc_sql: str) -> None:
    """通过注册工具执行 DQC 测试用例。

    执行失败不阻塞流程，标记 dqc_execution_skipped 继续。
    """
    try:
        from ...tools.registry import get_tool

        executor = get_tool("executor")

        # 先检查连接
        health = executor.health_check()
        if not health.success:
            logger.info("DQC 执行跳过: %s", health.data.get("message", ""))
            state["dqc_execution_skipped"] = True
            state["dqc_execution_reason"] = health.data.get("message", "")
            return

        # 解析 DQC SQL 为多条测试
        test_cases = _parse_dqc_sql(dqc_sql)
        if not test_cases:
            logger.info("DQC SQL 中未解析出测试用例")
            state["dqc_execution_skipped"] = True
            state["dqc_execution_reason"] = "未解析出测试用例"
            return

        # greenfield 探测：目标表未建 → 临时表物化路径（2026-10-29 用户拍板）
        # tmp_ 前缀库权限已实测通过（create/select/drop 全 OK）；CTAS 失败落
        # UNVERIFIED 兜底，用例语义未行使与真实质量 FAIL 分流
        target = state.get("target_table", "")
        temp_table: str | None = None
        mode = "直接执行"
        if target and "." in target:
            probe = executor.execute(sql=f"select 1 from {target} where 1=0")
            if not probe.success and _RE_TABLE_NOT_FOUND.search(str(probe.error) or ""):
                mode = "目标表未建"
                temp_table = _try_build_temp_table(state, executor, target)
                if temp_table:
                    mode = "临时表"

        test_sqls = [tc["sql"] for tc in test_cases]
        if temp_table:
            test_sqls = [_rewrite_sql_target(s, target, temp_table) for s in test_sqls]

        # 批量执行
        batch_result = executor.execute_batch(sqls=test_sqls)

        # 临时表清理（无论用例成败）
        if temp_table:
            executor.execute(sql=f"drop table if exists {temp_table}")

        # 合并结果 + 三分类（PASS / FAIL / UNVERIFIED）
        merged = _merge_dqc_results(test_cases, batch_result.data)
        for m in merged:
            m["status"] = _classify_status(m, target)
        state["dqc_results"] = merged
        state["dqc_execution_skipped"] = False
        state["dqc_verification_mode"] = mode

        # 生成执行报告
        report = _generate_dqc_execution_report(
            merged, batch_result.data, mode=mode, temp_table=temp_table
        )
        save_artifact(state, "Phase5-DQC执行报告.md", report)

        logger.info(
            "Phase 5 DQC 执行完成: %d passed, %d failed",
            batch_result.data.get("passed", 0),
            batch_result.data.get("failed", 0),
        )
    except Exception:
        logger.warning("DQC 执行异常，不阻塞流程", exc_info=True)
        state["dqc_execution_skipped"] = True
        state["dqc_execution_reason"] = "执行异常"


def _finalize_dqc_stmt(lines: list[str]) -> str:
    """用例收尾：剥语句终结分号 + 调度参数哨兵替换。

    run 8 实录（2026-10-21，22 failed 解剖）：DQC 模板每条用例是
    `SQL` + `;` 行 + `-- 预期:` 注释行——rstrip(";") 只剥字符串末尾
    （末尾是注释），夹在中间的 `;` 原样进引擎 → ParseException
    `near ';' <EOF>`；占位符 '${bizdate}' 未替换直接进引擎（试跑通道
    有哨兵替换，DQC 通道没对齐）。两种形态都让检查 SQL 的真实可执行性
    验证失效，报告全是无信息量语法错。
    """
    sql = "\n".join(lines).strip()
    # 剥语句终结分号：行尾分号（含 `;` 独立行），字符串字面量内分号不受影响
    # （DQC SQL 由本框架模板生成，行尾分号即终结符）
    sql = re.sub(r";\s*(?:--.*)?$", "", sql, flags=re.MULTILINE)
    sql = sql.strip()
    # 调度参数哨兵（对齐试跑通道，sql.py 两段式替换同源）：先带引号形态
    # 再裸占位补引号，避免产出 ''...'' 非法字面量
    from .sql import _RE_SCHED_PARAM, _RE_SCHED_PARAM_QUOTED, _TRIAL_PARAM_SENTINEL

    sql = _RE_SCHED_PARAM_QUOTED.sub(f"'{_TRIAL_PARAM_SENTINEL}'", sql)
    sql = _RE_SCHED_PARAM.sub(f"'{_TRIAL_PARAM_SENTINEL}'", sql)
    return sql


def _parse_dqc_sql(dqc_sql: str) -> list[dict[str, str]]:
    """解析 DQC SQL，按 '-- [' 注释拆分为多条测试用例。"""
    test_cases: list[dict[str, str]] = []
    current_name: str | None = None
    current_lines: list[str] = []

    for line in dqc_sql.split("\n"):
        stripped = line.strip()
        if stripped.startswith("-- ["):
            # 保存前一条
            if current_name and current_lines:
                sql = _finalize_dqc_stmt(current_lines)
                if sql:
                    test_cases.append({"name": current_name, "sql": sql})
            current_name = stripped
            current_lines = []
        else:
            current_lines.append(line)

    # 保存最后一条
    if current_name and current_lines:
        sql = _finalize_dqc_stmt(current_lines)
        if sql:
            test_cases.append({"name": current_name, "sql": sql})

    return test_cases


def _merge_dqc_results(
    test_cases: list[dict[str, str]],
    batch_data: dict,
) -> list[dict]:
    """将测试用例名称与执行结果合并。"""
    merged: list[dict] = []
    results = batch_data.get("results", [])

    for idx, tc in enumerate(test_cases):
        if idx < len(results):
            r = results[idx]
            merged.append(
                {
                    "name": tc["name"],
                    "success": r.get("success", False),
                    "rows": r.get("rows", []),
                    "row_count": r.get("row_count", 0),
                    "error": r.get("error", ""),
                    "time_ms": r.get("time_ms", 0),
                }
            )
        else:
            merged.append(
                {
                    "name": tc["name"],
                    "success": False,
                    "error": "未执行",
                    "time_ms": 0,
                }
            )

    return merged


def _compress_error_note(error: str) -> str:
    """失败原因压缩（2026-11-16 用户实跑实录：备注列塞满 Java 堆栈）。

    复用 _diagnose_failure（规则先行 + 截断兜底），前置堆栈剥离——
    平台 error dict 里的 Java 堆栈帧/at 包名路径先清掉再进规则匹配，
    制表符破坏 Markdown 表格结构一并清洗。
    """
    if not error:
        return ""
    text = error.replace("\\t", " ").replace("\t", " ")
    text = re.sub(r"at\s+[\w.]+\([\w.]+:\d+\)", " ", text)
    return _diagnose_failure(text)


def _generate_dqc_execution_report(
    merged: list[dict],
    batch_data: dict,
    mode: str = "",
    temp_table: str | None = None,
) -> str:
    """生成 DQC 执行报告 Markdown（三分类：PASS / FAIL / UNVERIFIED）。"""
    from datetime import datetime

    def _status_of(m: dict) -> str:
        return m.get("status") or ("PASS" if m["success"] else "FAIL")

    passed = sum(1 for m in merged if _status_of(m) == "PASS")
    failed = sum(1 for m in merged if _status_of(m) == "FAIL")
    unverified = sum(1 for m in merged if _status_of(m) == "UNVERIFIED")
    total_time_ms = batch_data.get("total_time_ms", 0)

    lines = [
        "# DQC 执行报告",
        "",
        f"> 执行时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"> 执行耗时：{total_time_ms / 1000:.1f}s",
        f"> 结果：{passed} PASS / {failed} FAIL / {unverified} UNVERIFIED",
    ]
    if mode:
        lines.append(f"> 验证方式：{mode}")
    if mode == "临时表" and temp_table:
        lines.append(
            f"> **诚实性声明**：目标表未建，Phase4 ETL SELECT 经 CTAS 物化为临时表"
            f" {temp_table} 后实测（DQC 语义等同，结果未落正式表）；用例执行后临时表已清理"
        )
    if unverified:
        lines.append(
            "> UNVERIFIED（目标表未建，语义未行使）＝环境性未验证，非质量缺陷；"
            "目标表建成接入调度后须复测"
        )
    lines += [
        "",
        "| # | 规则名称 | 结果 | 耗时 | 备注 |",
        "|---|---------|------|------|------|",
    ]

    for i, m in enumerate(merged, 1):
        status = _status_of(m)
        time_str = f"{m['time_ms']}ms"
        raw_error = m.get("error", "") if not m["success"] else ""
        note = _compress_error_note(raw_error).replace("|", "\\|")
        name = m["name"].replace("|", "\\|")
        lines.append(f"| {i} | {name} | {status} | {time_str} | {note} |")

    # 失败用例详情节：完整错误挪出表格（信息不丢只挪位置）
    failed_items = [
        (i, m) for i, m in enumerate(merged, 1) if _status_of(m) == "FAIL" and m.get("error")
    ]
    if failed_items:
        lines += ["", "## 失败用例详情", ""]
        for i, m in failed_items:
            lines += [f"### #{i} {m['name']}", "", "```", str(m.get("error", ""))[:2000], "```", ""]

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# greenfield 临时表验证路径（2026-10-29 UI 首跑实录，用户拍板）
# ---------------------------------------------------------------------------

# 目标表未建的引擎报错形态（SemanticException [Error 10001]: Table not found 'x'）
_RE_TABLE_NOT_FOUND = re.compile(r"table\s+not\s+found\s+'?([a-z0-9_]+)'?", re.IGNORECASE)


def _temp_table_name(target: str) -> str:
    """目标表 → 临时表名：`db.tbl` → `tmp_db.tbl`（用户约定的临时库.表名形态）。

    裸表名（无库前缀）无临时库归属，落 tmp__direct 专用库并保持原表名。
    """
    if "." in target:
        db, tbl = target.split(".", 1)
        return f"tmp_{db}.{tbl}"
    return f"tmp__direct.{target}"


def _extract_etl_select(etl_sql: str) -> str | None:
    """从 Phase4 ETL SQL 提取目标表的 SELECT 体（供 CTAS 物化临时表）。

    多语句 ETL（DWS+ADS）取 insert 指向目标表的那一段；无匹配返回 None。
    """
    for stmt in etl_sql.split(";"):
        s = stmt.strip()
        if not s:
            continue
        m = re.search(
            r"insert\s+(?:overwrite\s+(?:table\s+)?|into\s+(?:table\s+)?)"
            r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*",
            s,
            re.IGNORECASE,
        )
        if not m:
            continue
        rest = s[m.end() :]
        sel = re.search(r"\bselect\b|\bwith\b", rest, re.IGNORECASE)
        if sel is None:
            continue
        return rest[sel.start() :].strip()
    return None


def _rewrite_sql_target(sql: str, target: str, temp: str) -> str:
    """DQC 用例改指临时表：qualified 与裸表名单遍交替替换（词边界）。

    单遍是硬约束——两遍替换会让裸名二次命中已替换产物（tmp_db.tbl 内含
    裸表名）；词边界保证 dws_dept_waybill_daily_x 等近名表不受影响。
    """
    bare = target.split(".", 1)[1] if "." in target else target
    pattern = rf"\b(?:{re.escape(target)}|{re.escape(bare)})\b"
    return re.sub(pattern, temp, sql)


def _classify_status(merged: dict, target: str) -> str:
    """用例结果三分类：PASS / FAIL（真实缺陷）/ UNVERIFIED（环境性未验证）。

    UNVERIFIED 判据：执行失败且错误为目标表 Table not found（greenfield
    目标表未建，用例语义无法行使）——与 run10b 限流 18 连死同族的环境性
    失败，不得记成质量 FAIL 污染仪表盘。
    """
    if merged.get("success"):
        return "PASS"
    error = str(merged.get("error", ""))
    bare = target.split(".")[-1] if "." in target else target
    m = _RE_TABLE_NOT_FOUND.search(error)
    if m and m.group(1).lower() == bare.lower():
        return "UNVERIFIED"
    return "FAIL"


def _try_build_temp_table(state: WorkflowState, executor, target: str) -> str | None:
    """目标表未建时物化临时表：Phase4 SELECT → CTAS tmp_<db>.<tbl>。

    成功返回临时表名；任何一步失败返回 None（调用方落 UNVERIFIED 兜底，
    不阻塞流程）。建前 drop if exists 保证重跑幂等。
    """
    etl = state.get("sql_content", "")
    select_body = _extract_etl_select(etl)
    if not select_body:
        logger.info("临时表物化跳过: Phase4 SQL 未解析出目标表 SELECT 体")
        return None
    temp = _temp_table_name(target)
    drop = executor.execute(sql=f"drop table if exists {temp}")
    if not drop.success:
        logger.warning("临时表 drop 失败: %s", str(drop.error)[:200])
        return None
    # 哨兵替换对齐试跑通道（两段式，先带引号再裸占位补引号）——${bizdate}
    # 不替换 CTAS 直接编译死（生产实证第二轮）
    from .sql import _RE_SCHED_PARAM, _RE_SCHED_PARAM_QUOTED, _TRIAL_PARAM_SENTINEL

    select_body = _RE_SCHED_PARAM_QUOTED.sub(f"'{_TRIAL_PARAM_SENTINEL}'", select_body)
    select_body = _RE_SCHED_PARAM.sub(f"'{_TRIAL_PARAM_SENTINEL}'", select_body)
    # 分区列物化：目标表按 inc_day 分区而 SELECT 体不含分区列（insert partition
    # 子句提供），DQC 用例全带 where inc_day 过滤——缺列 20 例全死 10004
    # （生产实证第二轮）。包一层派生表补 inc_day 哨兵列，与 _finalize_dqc_stmt
    # 同一哨兵值保证用例过滤能命中；SELECT 体自带 inc_day 输出时重复列致
    # CTAS 失败 → UNVERIFIED 兜底，不静默造假
    # 120 attempts = 10 分钟（探查通道同款）：大表 CTAS 超 5 分钟默认轮询
    # （生产实证 run12 8800 万行 FULL OUTER JOIN 336.9s 撞默认上限）
    ctas = executor.execute(
        sql=(
            f"create table {temp} as select *, '{_TRIAL_PARAM_SENTINEL}' as inc_day "
            f"from ({select_body}) aq_ctas_src"
        ),
        wait_attempts=120,
    )
    if not ctas.success:
        logger.warning("临时表 CTAS 失败（tmp 库权限或引擎拒绝）: %s", str(ctas.error)[:200])
        return None
    logger.info("临时表物化成功: %s（DQC 用例改指临时表实测）", temp)
    return temp


# 用例名形态：`-- [类别-子类] 描述`（DQC 模板契约，_parse_dqc_sql 同源）
_RE_DQC_CASE_NAME = re.compile(r"^--\s*\[([^\]]+)\]")


# 平台报错关键句 → (原因归类, 建议动作)。ui-checklist-demo5 实录：
# 仪表盘备注塞整条 dp_client 报错对象（20+ 行日志/堆栈），有用信息一句话。
_FAILURE_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (
        "Could not find status of job",
        "YARN 作业状态接口瞬时故障（作业已跑完，取状态时丢失）",
        "属于执行环境抖动，重跑该用例即可",
    ),
    (
        "PartitionOverLimit",
        "分区扫描数超平台上限（未做分区裁剪）",
        "给 WHERE 补 inc_day 分区过滤后再跑",
    ),
    ("Table not found", "引用的表在平台/当前租户不存在", "确认表已部署或改用真实表名（防幻觉表）"),
    (
        "Invalid function",
        "使用了平台 Hive 不支持的函数",
        "按审查替代写法改写（如 nullif → case when）",
    ),
    ("ParseException", "SQL 语法解析失败", "检查报错行附近的 SQL 语法"),
    ("Invalid column reference", "引用了子查询/表中不存在的列", "对照投影清单修正列名或别名"),
    ("semantic_exception", "语义校验失败（列/表/分区级）", "按报错行号定位修正"),
)


def _diagnose_failure(error: str) -> str:
    """失败备注提炼：确定性规则先行，未命中截断兜底（LLM 总结在仪表盘层做）。

    返回一句话「原因 + 建议」，不含日志堆栈/resultId。
    """
    err = str(error)
    for key, cause, advice in _FAILURE_PATTERNS:
        if key.lower() in err.lower():
            return f"{cause}；{advice}"
    # 未命中：压缩空白后截断兜底（完整错误在 DQC 执行报告）
    compact = " ".join(err.split())
    return compact[:160] + ("…" if len(compact) > 160 else "")


def _dqc_file_header(state: WorkflowState, dqc_sql: str) -> str:
    """DQC SQL 文件头（2026-10-22 对比实录：CLI 的 DQC sql 直接以用例注释
    开头，目标表/用例数/调度参数语义不可见）。

    头部全部为 `--` 注释行且不含 `[`——_parse_dqc_sql 按 `-- [` 拆分，
    头部行落入首用例前的无名块被丢弃，解析零影响。
    """
    cases = _parse_dqc_sql(dqc_sql)
    cats = "、".join(sorted({_split_case_name(tc["name"])[0] for tc in cases}))
    target = state.get("target_table", "") or "见 Phase3-表结构.sql"
    # 短横线横幅（skill 蓝本形态，2026-11-16 用户实录：= 长横幅视觉太重，
    # 用例块与 SQL 粘连难区分；横幅行不含 `[`，_parse_dqc_sql 拆分不受影响）
    dash = "-- " + "-" * 76
    lines = [
        dash,
        "-- Aqueduct Phase 5 · DQC 数据质量测试用例",
        f"-- 目标表: {target}",
        f"-- 用例数: {len(cases)}（类别: {cats or '未解析'}）",
        "-- 调度参数: ${bizdate} 为业务日期 T-1，接入调度时按平台实际命名替换",
        "-- 执行说明: 用例语义与接入方式见 Phase5-质量仪表盘.md",
        dash,
        "",
    ]
    return "\n".join(lines) + dqc_sql


def _split_case_name(name: str) -> tuple[str, str]:
    """用例名拆 (类别, 用例)：`唯一性-分区唯一` → (唯一性, 分区唯一)。

    无 `-` 时用例列回退为全名，类别归「其他」。
    """
    m = _RE_DQC_CASE_NAME.match(name.strip())
    content = m.group(1) if m else name.strip()
    if "-" in content:
        cat, case = content.split("-", 1)
        return cat, case
    return "其他", content


def _generate_quality_dashboard(state: WorkflowState, dqc_sql: str) -> str:
    """生成 Phase5 质量仪表盘（2026-10-22 对比实录：skill 有、CLI 缺的产物）。

    skill 蓝本价值：类别分组概览 + 执行状态 + 门禁/监控分类 + 调度接入
    说明。从既有结构化数据本地拼装（用例名解析 + dqc_results），零 LLM
    调用；执行被跳过时如实标注原因，不冒充实测。
    """
    from datetime import datetime

    test_cases = _parse_dqc_sql(dqc_sql)
    results = state.get("dqc_results") or []
    by_name = {r.get("name", ""): r for r in results}
    skipped = state.get("dqc_execution_skipped")
    reason = state.get("dqc_execution_reason", "")

    rows: list[tuple[str, str, str, str, str]] = []  # (idx, cat, case, result, status)
    cat_stats: dict[str, list[str]] = {}  # PASS / FAIL / UNVERIFIED / SKIP
    for i, tc in enumerate(test_cases, 1):
        cat, case = _split_case_name(tc["name"])
        if skipped:
            result_note, status = "-", "⚪ 未执行"
            cat_stats.setdefault(cat, []).append("SKIP")
        else:
            r = by_name.get(tc["name"])
            if r is None:
                result_note, status = "未执行", "⚪"
                cat_stats.setdefault(cat, []).append("SKIP")
            elif r.get("success"):
                result_note, status = "PASS", "🟢"
                cat_stats.setdefault(cat, []).append("PASS")
            elif r.get("status") == "UNVERIFIED":
                err = str(r.get("error", ""))[:60]
                result_note, status = f"未验证（{err}）", "⚪ 未验证"
                cat_stats.setdefault(cat, []).append("UNVERIFIED")
            else:
                err = str(r.get("error", ""))[:60]
                result_note, status = f"FAIL（{err}）", "🔴"
                cat_stats.setdefault(cat, []).append("FAIL")
        rows.append((str(i), cat, case, result_note, status))

    n_cases = len(test_cases)
    n_cats = len(cat_stats)
    mode = state.get("dqc_verification_mode", "")
    if skipped:
        exec_note = f"未执行（原因：{reason or '未说明'}）——接入调度后按分区日期实测"
    elif results and mode:
        exec_note = f"平台实测（验证方式：{mode}）{datetime.now().strftime('%Y-%m-%d %H:%M')}"
    elif results:
        exec_note = f"平台实测 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    else:
        exec_note = "平台未执行（无凭证/健康检查未过）——接入调度后按分区日期实测"

    lines = [
        "# 质量仪表盘",
        "",
        f"> 对应用例：Phase5-数据质量测试.sql（{n_cases} 个用例，{n_cats} 大类别）",
        f"> 执行状态：{exec_note}",
        "",
        "## 仪表盘概览",
        "",
        "| # | 类别 | 用例 | 结果 | 状态 |",
        "|---|------|------|------|------|",
    ]
    for idx, cat, case, result_note, status in rows:
        lines.append(f"| {idx} | {cat} | {case} | {result_note} | {status} |")

    lines += [
        "",
        "## 类别汇总",
        "",
        "| 类别 | 用例数 | PASS | FAIL | UNVERIFIED |",
        "|------|--------|------|------|------------|",
    ]
    for cat, statuses in cat_stats.items():
        passed = sum(1 for s in statuses if s == "PASS")
        failed = sum(1 for s in statuses if s == "FAIL")
        unverified = sum(1 for s in statuses if s == "UNVERIFIED")
        lines.append(f"| {cat} | {len(statuses)} | {passed} | {failed} | {unverified} |")

    lines += [
        "",
        "## 接入调度说明",
        "",
        "1. 唯一性/业务反证/跨表一致性/边界类用例建议作**硬门禁**接入（结果非 0 告警/阻断）；"
        "波动类为**监控信息**（记录趋势，超阈值排查）",
        "2. 需将本文件用例接入平台 DQC 调度（依赖目标表任务完成后触发）"
        "——未接入调度的用例只是文档，不构成持续监控",
        "3. `${bizdate}` 等调度参数按平台调度系统实际命名替换（如 `${bizdate-1}`）",
        "",
        "## 硬门禁 vs 监控分类（逐类别）",
        "",
        "| 类别 | 定位 | 接入方式 | 失败处置 |",
        "|------|------|----------|----------|",
        "| 唯一性 | 硬门禁 | 结果非 0 告警/阻断 | 任务置失败，禁止下游消费 |",
        "| 业务逻辑反证 | 硬门禁 | 结果非 0 告警/阻断 | 任务置失败，禁止下游消费 |",
        "| 跨表一致性 | 硬门禁 | 差异超阈值告警 | 排查上游后再放行 |",
        "| 边界值与格式 | 硬门禁 | 结果非 0 告警/阻断 | 任务置失败，禁止下游消费 |",
        "| 波动监控 | 监控信息 | 记录趋势，超阈值告警 | 不阻断，人工判读趋势 |",
        "",
        "## 告警升级路径",
        "",
        "1. **首次告警**：DQC 用例失败 → 平台告警通知值班开发（IM/电话按平台配置）",
        "2. **值班处置**：按本仪表盘「失败用例详情」定位——编译类（表/字段不存在）"
        "查上游任务；数据类（重复/越界）跑探查 SQL 定位脏数据范围",
        "3. **升级条件**：同一用例连续 3 天告警、或告警后 2 小时未响应、或影响"
        "下游报表已消费脏数据 → 升级至数据组负责人并评估数据回滚/补数",
        "4. **闭环**：修复后人工重跑该分区用例确认 PASS，并在「备注」记录根因，"
        "沉淀到知识库 known_issues",
        "",
    ]
    return "\n".join(lines)

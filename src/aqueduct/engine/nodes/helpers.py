"""节点辅助函数 — 所有节点共享的通用工具。

包含：
- _get_output_dir: 获取输出目录
- _save_artifact: 保存产出文件
- _call_llm: 调用 LLM
- _extract_sql_block: 从 LLM 回复中提取 SQL 代码块
- _strip_llm_meta: 剥离 LLM 元信息（思维泄露）
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from ...llm.base import LLMMessage
from ...llm.router import ModelRouter
from ..state import WorkflowState

logger = logging.getLogger(__name__)

# 项目根目录
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent.parent

# 第十刀（run 12 复盘）：补丁模式 sql_fix——修复 LLM 输出 SEARCH/REPLACE
# 补丁块，未改动区域逐字节保留，从结构上根除「全文重写抽签」。解析器放
# helpers 供 core._run_fix_loop 与 sql._self_check_fix 共用（run 13 实录：
# 自检层漏接，LLM 遵模板输出补丁块被 extract 路径判"无效"，自检报废）。
RE_PATCH_BLOCK = re.compile(
    r"<<{5,}\s*SEARCH[^\n]*\n(.*?)\n={5,}[^\n]*\n(.*?)\n>{5,}\s*REPLACE",
    re.DOTALL,
)

# 网络瞬时错误（2026-10-15 实录）：平台/网关不可达（WinError 10060 类）不是
# 任务缺陷——call_llm 与试跑共用同一判据小步重试，重试仍不通才降级/抛出。
# 血缘生成与 DQC 拆分生成等走 call_llm 的通道自动受益。
RE_NETWORK_TRANSIENT = re.compile(
    r"winerror\s*100\d{2}"
    r"|connection(?:ed|refused|reset|\s*died)?"
    r"|timed?\s*out"
    r"|\bunreachable\b"
    r"|getaddrinfo"
    r"|\bnetwork\b",
    re.IGNORECASE,
)
NETWORK_RETRY_DELAYS = (3.0, 6.0)  # 网络瞬时错误重试间隔（秒），首跑后最多 2 次


def chat_with_network_retry(
    llm, messages, max_tokens: int, thinking_budget, log_ctx: str, effort: str = ""
):
    """带网络瞬时错误小步重试的单次 LLM 调用。

    与试跑（sql.py _auto_trial_run）同款策略：错误串命中 RE_NETWORK_TRANSIENT
    时按 NETWORK_RETRY_DELAYS 间隔重试最多 2 次；非瞬时错误或重试耗尽原样抛出。
    """
    for retry in range(len(NETWORK_RETRY_DELAYS) + 1):
        try:
            kwargs = {"max_tokens": max_tokens, "thinking_budget": thinking_budget}
            if effort:
                kwargs["effort"] = effort
            return llm.chat(messages, **kwargs)
        except Exception as e:
            if retry < len(NETWORK_RETRY_DELAYS) and RE_NETWORK_TRANSIENT.search(str(e)):
                delay = NETWORK_RETRY_DELAYS[retry]
                logger.warning(
                    "%s 网络瞬时错误（%s），%.0f 秒后第 %d/%d 次重试",
                    log_ctx,
                    str(e)[:120],
                    delay,
                    retry + 1,
                    len(NETWORK_RETRY_DELAYS),
                )
                time.sleep(delay)
                continue
            raise


def apply_sql_patches(original: str, fix_response: str) -> str | None:
    """将修复响应中的补丁块应用到原文。

    每块 SEARCH 必须在当前文本中恰好命中 1 次（0 次或多于 1 次 → 整次
    修复被拒，由调用方按第九刀 9b 消耗预算）——歧义不猜测。无补丁块返回
    None（调用方回退全文重写路径，向后兼容）。
    """
    blocks = RE_PATCH_BLOCK.findall(fix_response)
    if not blocks:
        return None
    patched = original
    for search_text, replace_text in blocks:
        if patched.count(search_text) != 1:
            return None
        patched = patched.replace(search_text, replace_text)
    return patched


def get_output_dir(state: WorkflowState) -> Path:
    """获取输出目录，优先使用 metadata 中的 output_dir，否则用 output/。

    纯路径计算，不创建目录。目录在 save_artifact() 写入文件时按需创建。
    """
    metadata = state.get("metadata", {})
    raw_dir = metadata.get("output_dir") or metadata.get("requirement_name", "output")
    output_dir = raw_dir.replace("\\", "/")
    out = Path(output_dir)
    if not out.is_absolute():
        out = _PROJECT_ROOT / "output" / out.name
    return out


def save_artifact(state: WorkflowState, filename: str, content: str) -> str:
    """保存产出文件到输出目录，返回相对路径。"""
    out_dir = get_output_dir(state)
    out_dir.mkdir(parents=True, exist_ok=True)
    filepath = out_dir / filename
    filepath.write_text(content, encoding="utf-8")
    try:
        rel = str(filepath.relative_to(_PROJECT_ROOT))
    except ValueError:
        # 产出目录在项目根之外（如 evals/runs 绝对路径）——退化为绝对路径
        rel = str(filepath)
    state.setdefault("artifacts", []).append(rel)
    return rel


def call_llm(state: WorkflowState, task_type: str, prompt: str) -> str:
    """通过 ModelRouter 调用 LLM，带完整日志和空响应检测。

    OPT-6: 超过 8000 字符的 prompt 自动应用规则压缩（无 LLM 成本）。
    压缩只去除冗余内容（图片、重复分隔线、过长表结构），保留任务指令。

    Args:
        state: 工作流状态（用于传递 LLM 实例）。
        task_type: 任务类型（sql_gen, ddl_gen 等）。
        prompt: 发送给 LLM 的 Prompt。

    Returns:
        LLM 回复的文本内容。

    Raises:
        LLMEmptyResponseError: LLM 多次返回空响应时抛出。
        LLMTimeoutError: LLM 调用超时。
        LLMError: 其他 LLM 调用失败。
    """
    from ...exceptions import LLMEmptyResponseError

    req_name = state.get("metadata", {}).get("requirement_name", "unknown")

    router = state.get("_llm_router")
    if router is None:
        router = ModelRouter()
        state["_llm_router"] = router

    # OPT-6: 长 prompt 自动规则压缩（不用于压缩任务本身，避免循环）
    if task_type != "prompt_compress" and len(prompt) > 8000:
        from ...utils.prompt_optimizer import PromptCompressor

        original_len = len(prompt)
        prompt = PromptCompressor().compress_rule(prompt)
        logger.info(
            "[task=%s] OPT-6 规则压缩: %d → %d 字符（减少 %.0f%%）",
            req_name,
            original_len,
            len(prompt),
            (1 - len(prompt) / original_len) * 100 if original_len > 0 else 0,
        )

    llm = router.route(task_type)

    # PERF-8: 思考预算按任务分档——任务覆盖 > 全局单值（默认空映射零行为变化）
    from ...config.settings import get_settings

    thinking_budget = get_settings().thinking_budget_for(task_type)

    # 去模板化 P2: effort 按任务分档（任务覆盖 > 全局回退），空串不发参数
    cli_effort = get_settings().cli_effort_for(task_type)

    logger.info(
        "[task=%s] LLM 调用开始: task_type=%s, model=%s, prompt=%d 字符",
        req_name,
        task_type,
        llm.model_id,
        len(prompt),
    )

    # 空响应自动重试（LLM CLI 子进程可能静默失败，重试常能恢复）
    max_empty_retries = 2
    last_content = ""

    for attempt in range(max_empty_retries + 1):
        start_time = time.time()
        try:
            messages = [LLMMessage(role="user", content=prompt)]
            response = chat_with_network_retry(
                llm,
                messages,
                max_tokens=32768,
                thinking_budget=thinking_budget,
                log_ctx=f"[task={req_name}] LLM 调用:",
                effort=cli_effort,
            )
            elapsed = time.time() - start_time
            last_content = response.content

            logger.info(
                "[task=%s] LLM 调用完成: task_type=%s, model=%s, "
                "response=%d 字符, tokens(prompt=%d, completion=%d), "
                "耗时=%.1fs",
                req_name,
                task_type,
                llm.model_id,
                len(response.content),
                response.usage.prompt_tokens if response.usage else 0,
                response.usage.completion_tokens if response.usage else 0,
                elapsed,
            )

            # 空响应检测：重试（避免 LLM CLI 静默失败污染下游）
            if _is_empty_response(response.content):
                if attempt < max_empty_retries:
                    logger.warning(
                        "[task=%s] LLM 返回空响应，%d 秒后第 %d/%d 次重试",
                        req_name,
                        5,
                        attempt + 1,
                        max_empty_retries,
                    )
                    time.sleep(5)
                    continue
                # 重试耗尽，抛出异常（不再返回占位符污染下游）
                raise LLMEmptyResponseError(
                    f"LLM 返回空响应（已重试 {max_empty_retries} 次）: "
                    f"task_type={task_type}, model={llm.model_id}"
                )

            # 剥离 LLM 元信息（"Based on all the context..." 等思维泄露）
            return _strip_llm_meta(response.content)

        except LLMEmptyResponseError:
            raise

        except Exception as e:
            elapsed = time.time() - start_time
            logger.error(
                "[task=%s] LLM 调用失败: task_type=%s, model=%s, error=%s, 耗时=%.1fs",
                req_name,
                task_type,
                llm.model_id,
                str(e),
                elapsed,
            )
            raise

    # 兜底（理论上不会到达）
    raise LLMEmptyResponseError(
        f"LLM 返回空响应: task_type={task_type}, model={llm.model_id}, "
        f"last_content={last_content!r}"
    )


def build_sql_fix_prompt(
    sql_content: str,
    issues_formatted: str,
    ddl_content: str = "",
    adopted_fixes: list[str] | None = None,
) -> str:
    """组装 sql_fix 修复 prompt（sql_fix.tpl.md 优先，缺模板/异常走内置回退）。

    审查修复循环（core._run_fix_loop）与 Phase 4 生成自检（sql._self_check_fix）
    共用同一提示词契约：$sql_content + $issues_formatted + $ddl_content。

    run 9（UI）实录：对齐类 Critical（输出别名 wb_cnt 系缩写 vs DDL
    waybill_cnt 系全称）审查抓到后修复环 2 轮修不齐——修复 prompt 只有
    SQL + 问题清单，修复模型没有 DDL 列名权威清单可对照逐字改名。
    注入 ddl_content 后模板声明 DDL 是输出列名唯一权威。

    adopted_fixes（P1 翻旧账防护，ui-checklist-demo5 实录）：上轮已采纳
    的审查建议清单——修复 prompt 声明这些差异是主动修改非缺陷，修复模型
    不再在「设计方案」与「审查意见」两个权威间横跳（轨迹 15→12→1→2→2）。
    """
    ddl_section = ddl_content.strip() or "未提供（以问题清单中内嵌的字段清单为准）"
    adopted_section = ""
    if adopted_fixes:
        adopted_section = (
            "\n\n## 上轮已采纳的审查建议（本轮修复不得回退这些修改）\n"
            + "\n".join(f"- {f}" for f in adopted_fixes)
            + "\n\n下述问题清单中若与上述已采纳修改相关的项（如恢复被移除的"
            "逻辑），请勿机械回退——按问题清单的具体指示处理或保留现状。"
        )
    try:
        from string import Template

        from ...config.settings import get_settings

        tpl_path = get_settings().prompt_dir / "sql_fix.tpl.md"
        if tpl_path.exists():
            return Template(tpl_path.read_text(encoding="utf-8")).safe_substitute(
                sql_content=sql_content,
                issues_formatted=issues_formatted + adopted_section,
                ddl_content=ddl_section,
            )
    except Exception:
        logger.warning("sql_fix 模板加载失败，使用内置回退 prompt", exc_info=True)
    fallback = (
        f"你是一个 SQL 工程师。以下 SQL 在校验中发现了问题，请修复。\n\n"
        f"## 原始 SQL\n```sql\n{sql_content}\n```\n\n"
        f"## 发现的问题\n{issues_formatted}{adopted_section}\n\n"
        f"## 目标表 DDL（输出列名唯一权威）\n{ddl_section}\n\n"
        f"涉及目标表列名/别名的问题以 DDL 列名为准逐字改名（同名同序，"
        f"禁止自造缩写）。\n\n"
        f"请修复上述问题，输出完整的修复后 SQL。"
    )
    return fallback


def _is_empty_response(content: str) -> bool:
    """判断 LLM 响应是否为实质空内容（含 CLI 后端的占位符）。"""
    if not content:
        return True
    stripped = content.strip()
    if not stripped:
        return True
    # claude.py 在 CLI 后端 stdout/stderr 都为空时返回的占位符
    return stripped.startswith("[LLM 调用返回为空]")


def extract_sql_block(text: str) -> str:
    """从 LLM 回复中提取 ```sql ... ``` 代码块。

    如果没有找到代码块，返回原始文本。
    """
    m = re.search(r"```sql\s*\n(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip()

    m = re.search(r"```\s*\n(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip()

    return text.strip()


def is_valid_sql(content: str) -> bool:
    """检查内容是否为有效 SQL（至少包含 SELECT/INSERT/CREATE 之一且长度 > 50）。

    用于在 extract_sql_block 后做有效性兜底校验，
    防止 LLM 超时/异常产出的垃圾内容被当作正常 SQL 保存。
    """
    if not content or len(content) <= 50:
        return False
    keywords = ["select", "insert", "create", "update", "merge"]
    lower = content.lower()
    return any(kw in lower for kw in keywords)


# ---------------------------------------------------------------------------
# LLM 元信息剥离（防止思维泄露到产出物）
# ---------------------------------------------------------------------------

# LLM 常见的元信息开头模式（Claude 尤其容易在回复开头输出这些）
_META_PATTERNS = [
    r"^(?:Based on|Now I have|Now that I have|I now have)\s+all\s+(?:the\s+)?.*?(?:context|information|data)",
    r"^(?:I(?:'ll| will)\s+(?:now\s+)?(?:proceed|generate|create|analyze|write|start))",
    r"^(?:Let me\s+(?:now\s+)?(?:proceed|generate|create|analyze|write|start|work on))",
    r"^With all (?:the\s+)?(?:context|information|data)\s+(?:gathered|collected|available)",
    r"^As a\s+(?:data\s+)?(?:engineer|developer|analyst).*?,?\s+I\s+",
    r"^(?:The\s+(?:following|below)\s+(?:is|contains|represents)\s+(?:the\s+)?)?(?:my\s+)?(?:analysis|response|output|result)",
    r"^After\s+(?:reviewing|analyzing|considering)\s+all\s+",
]

_META_RE = [re.compile(p, re.IGNORECASE) for p in _META_PATTERNS]


def _strip_llm_meta(content: str) -> str:
    """剥离 LLM 回复开头的元信息/思维泄露，保留实际内容。

    对比实验发现 Phase 1/2 产出物以 "Based on all the context gathered..." 等
    LLM 元信息开头，暴露了内部推理过程。本函数剥离这些前缀行。

    多次迭代剥离（最多 3 行），直到内容以正常文本开头。
    """
    lines = content.split("\n")
    stripped_count = 0
    max_strip = 3  # 最多剥离前 3 行

    while stripped_count < max_strip and lines:
        first_line = lines[0].strip()
        if not first_line:
            break

        matched = False
        for pattern in _META_RE:
            if pattern.match(first_line):
                lines.pop(0)
                stripped_count += 1
                matched = True
                logger.debug("剥离 LLM 元信息: %s", first_line[:80])
                break

        if not matched:
            break

    return "\n".join(lines)

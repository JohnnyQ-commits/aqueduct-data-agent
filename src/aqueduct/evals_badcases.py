"""badcase 结构化沉淀（立项 A）。

真实事故形态的机器可重放库：每条 badcase 录 {id, source, defect, guard,
input, expect, fixed_in, test}。重放 = 密封调用守护函数喂录得输入、断言
拦截行为——零 LLM、零平台、毫秒级，可进 CI 守护链回归。

形态入库纪律：每把新刀（守护类修复）落地时，把录得的缺陷形态追加进
BADCASES_PATH（evals/badcases.jsonl）——"第 N 刀"从测试注释升级为
可重放资产。回归 eval 报告可附 replay_all() 摘要节（全拦住 = 守护链
无退化；有 fail = 守护被后续改动打穿，先修再发版）。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .engine.contract import validate_structure
from .engine.nodes.sql import _hallucinated_tables

BADCASES_PATH = Path(__file__).resolve().parent.parent.parent / "evals" / "badcases.jsonl"


def _guard_hallucinated_tables(input: dict) -> list[str]:
    """守护适配：幻觉表静态拦截（knife 20/22，required 豁免）。"""
    return _hallucinated_tables(
        input["sql_content"], input.get("table_schemas") or {}, required=input.get("required") or []
    )


def _guard_validate_structure(input: dict) -> list[str]:
    """守护适配：结构契约缺章/实质不变量（P0-2/P4）。"""
    return validate_structure(input["filename"], input["content"])


# 守护注册表：guard 名 → (执行函数, 结果键)。重放断言 = 结果与 expect[结果键] 一致。
GUARDS: dict[str, tuple[Callable[[dict], Any], str]] = {
    "hallucinated_tables": (_guard_hallucinated_tables, "flagged"),
    "validate_structure": (_guard_validate_structure, "missing"),
}


def load_badcases(path: Path | None = None) -> list[dict]:
    """加载 badcase 库（jsonl，一行一条）。文件缺失返回空列表。"""
    p = path or BADCASES_PATH
    if not p.exists():
        return []
    cases = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def replay_badcase(case: dict) -> dict:
    """重放单条 badcase：守护函数（录得输入）结果与期望比对。

    fail closed：未知守护名、守护抛异常、结果与 expect 不符都判
    passed=False——守护退化或库损坏必须显性暴露，不静默跳过。
    """
    cid = case.get("id", "?")
    entry = GUARDS.get(case.get("guard", ""))
    if entry is None:
        return {"id": cid, "passed": False, "detail": f"unknown guard: {case.get('guard')}"}
    func, result_key = entry
    try:
        result = func(case.get("input") or {})
    except Exception as e:
        return {"id": cid, "passed": False, "detail": f"guard raised: {e!r}"}
    expected = (case.get("expect") or {}).get(result_key)
    if result != expected:
        return {
            "id": cid,
            "passed": False,
            "detail": f"expect {result_key}={expected!r}, got {result!r}",
        }
    return {"id": cid, "passed": True, "detail": "ok"}


def replay_all() -> dict:
    """重放全库，返回摘要 {total, passed, failed, results}（评分卡重放节直接渲染）。"""
    results = [replay_badcase(c) for c in load_badcases()]
    failed = [r["id"] for r in results if not r["passed"]]
    return {
        "total": len(results),
        "passed": len(results) - len(failed),
        "failed": failed,
        "results": results,
    }

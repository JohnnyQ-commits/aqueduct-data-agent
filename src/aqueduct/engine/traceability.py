"""缺陷溯源链（立项 B）。

"错在哪一步"的结构化回答：审查发现的锚点（表名/字段名 token）机械
匹配各 Phase 产物文本，标注「锚点最早出现于 Phase X」——纯事实陈述
（产物接触过该实体的最早时点），归因解读留给人工/评分卡读者。零 LLM、
零平台、毫秒级。

锚点纪律（与 review.py 跨维去重同源）：snake_case 标识符 + 库限定表名
整名提取，停用词过滤；匹配 = 子串包含（产物是超集文本，锚点是实体名）。
Phase 顺序即管道时序：需求 → Phase1（摘要）→ Phase2（设计）→ Phase3
（DDL）→ Phase4（SQL）。评分卡溯源列渲染 earliest（None = 纯审查
幻觉/表述漂移，oracle 改判的姊妹信号）。
"""

from __future__ import annotations

import re

# snake_case 标识符 + 库限定表名（_IDENT_RE 同源纪律 + dotted 扩展）——
# dotted 分支必须在前（\b 在点号边界会先截出裸表名）
_IDENT_RE = re.compile(r"\b[a-z][\w]*\.[a-z][\w]*\b|\b([a-z][a-z0-9_]{3,})\b", re.IGNORECASE)
_IDENT_STOPLIST = frozenset(
    {
        "select",
        "from",
        "where",
        "group",
        "order",
        "left",
        "right",
        "inner",
        "outer",
        "join",
        "case",
        "when",
        "then",
        "else",
        "end",
        "insert",
        "overwrite",
        "table",
        "partition",
        "having",
        "union",
        "with",
        "as",
        "on",
        "and",
        "not",
        "null",
        "cast",
        "round",
        "sum",
        "count",
        "coalesce",
        "string",
        "bigint",
        "decimal",
        "inc_day",  # 通用分区列，无溯源价值
        "severity",
        "critical",
        "warning",
        "confirm",
        "align",
        "message",
        "审查",
    }
)

# Phase 产物源（state 键 → 展示名），顺序 = 管道时序
_PHASE_SOURCES: list[tuple[str, tuple[str, ...]]] = [
    ("需求", ("requirement",)),
    ("Phase1", ("requirement_summary",)),
    ("Phase2", ("design_scheme",)),
    ("Phase3", ("ddl_content",)),
    ("Phase4", ("sql_content",)),
]


def _extract_anchors(message: str) -> list[str]:
    """从审查发现消息提取锚点：dotted 表名整名优先，snake 标识符过滤停用词。"""
    anchors: list[str] = []
    seen: set[str] = set()
    for m in _IDENT_RE.finditer(message):
        # dotted 分支无捕获组（group(0) 整名）；snake 分支有捕获组
        token = (m.group(1) or m.group(0)).lower()
        if not token or token in seen:
            continue
        if "." in token:
            seen.add(token)
            anchors.append(token)
        elif token not in _IDENT_STOPLIST and len(token) >= 5 and "_" in token:
            # 裸 snake 词：带下划线才收（qty/total 类短裸词歧义大不收）
            seen.add(token)
            anchors.append(token)
    return anchors


def trace_findings(findings: list[dict], state: dict) -> list[dict]:
    """为每条审查发现附加 trace：{anchors, evidence, earliest_phase}。

    evidence = {Phase: 锚点命中数}；earliest_phase = 最早命中 ≥1 锚点的
    产物（无命中 = None，纯审查幻觉/表述漂移）。原字段原样保留，仅添加
    "trace" 键。
    """
    phase_texts: list[tuple[str, str]] = []
    for phase_name, keys in _PHASE_SOURCES:
        text = " ".join(str(state.get(k) or "") for k in keys).lower()
        phase_texts.append((phase_name, text))

    traced: list[dict] = []
    for finding in findings:
        message = str(finding.get("message") or "")
        anchors = _extract_anchors(message)
        evidence: dict[str, int] = {}
        earliest: str | None = None
        for phase_name, text in phase_texts:
            if not text:
                continue
            hits = sum(1 for a in anchors if a in text)
            if hits:
                evidence[phase_name] = hits
                if earliest is None:
                    earliest = phase_name
        traced.append(
            {
                **finding,
                "trace": {"anchors": anchors, "evidence": evidence, "earliest_phase": earliest},
            }
        )
    return traced

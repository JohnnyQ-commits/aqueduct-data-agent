"""SQL 校验工具 — ValidatorTool。

提供 7 项 SQL 规范性检查，通过 @register_tool 注册到全局工具注册中心。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, TypedDict

from ..tools.base import BaseTool, ToolResult
from ..tools.registry import register_tool
from ..utils.regex import PARTITION_FIELD_PATTERNS, RE_COMMENT, RE_JOIN, RE_ON

logger = logging.getLogger(__name__)


class Issue(TypedDict):
    """校验问题条目。"""

    level: str  # "ERROR" | "WARN" | "INFO"
    message: str
    line: int | None
    check: str  # 所属检查项显示名（run() 执行时打标，供报告方言专项节过滤）


# Validator 专用正则（不与其他工具共享）
# SELECT * 禁止（含 select 别名.* 形态——sql_standards §2.3 派生表字段
# 必须显式列出；算术星号 select 1 * 2 不受影响）
_RE_SELECT_STAR = re.compile(r"\bselect\s+(?:\w+\.)?\*", re.IGNORECASE)
_RE_UNION = re.compile(r"\bunion\s+all\b|\bunion\b", re.IGNORECASE)
_RE_WHERE = re.compile(r"\bwhere\b", re.IGNORECASE)
_RE_DIVISION_VAR = re.compile(r"[a-zA-Z0-9_)]\s*/\s*([a-zA-Z_][\w.]*)")
_RE_SUM_NVL = re.compile(r"\bSUM\s*\(\s*(nvl|coalesce|case)", re.IGNORECASE)
_RE_SUM_RAW = re.compile(r"\bSUM\s*\(\s*[a-zA-Z_]", re.IGNORECASE)

# P0-1 SQL 规范确定性校验（金样本校准，见知识库"金样本特征提取与linter规则校准"）
_RE_STRING_LITERAL = re.compile(r"'[^']*'")
_RE_CTE_LINE = re.compile(r"^\s*with\s+\w+\s+as\b", re.IGNORECASE)
# 换行 CTE 形态（run 9 实录）：`insert overwrite ...\nwith\ndlr as (...)` 的
# with 单独成行，逐行 match 认不出「with 名 as」同行形态，CTE 全文逃检。
# Hive 里 with 单独成行只能是 CTE 起点，零误报。
_RE_CTE_WITH_ALONE = re.compile(r"^\s*with\s*$", re.IGNORECASE)
_RE_FORBIDDEN_PARTITION = re.compile(r"\b(cur_date|data_date|riqi)\b", re.IGNORECASE)
_RE_CROSS_JOIN = re.compile(r"\bcross\s+join\b", re.IGNORECASE)
_RE_CREATE_TABLE_DB = re.compile(
    r"\bcreate\s+table\s+(?!if\s+not\s+exists\b)(?!external\b)(\w+)\.", re.IGNORECASE
)
_RE_DROP_TABLE_DB = re.compile(r"\bdrop\s+table\s+if\s+exists\s+(\w+)\.", re.IGNORECASE)

# 平台方言不支持函数黑名单（run 3 实录 2026-10-19）：修复环按审查建议加
# nullif 除法保护，平台 Hive 直接拒绝——SemanticException [Error 10011]:
# Invalid function nullif，2 轮修复未绕出 → halt。此错误必须在 Phase 4
# 静态校验确定性拦住并给出替代写法，不能依赖试跑炸出来。
# 替代写法：nullif(x, 0) → case when x = 0 then null else y end / case when x is null ...
# count_if（run12R 实录 2026-10-27）：DQC 波动监控用例 SemanticException
# Invalid function count_if（presto/spark 支持，生成产物原生方言 hive 不支持）
_UNSUPPORTED_FUNCS: dict[str, str] = {
    "nullif": "case when {denom} = 0 then null else ... end",
    "count_if": "sum(case when <条件> then 1 else 0 end)",
}
_RE_UNSUPPORTED_FUNC = re.compile(r"\b(" + "|".join(_UNSUPPORTED_FUNCS) + r")\s*\(", re.IGNORECASE)

# 除法分母白名单：这些函数做分母时语义上已非零/有保护
# （nvl/coalesce/if/case 显式保护；count 聚合分组内 >=1，金样本 CR-001 周日均模式）
# nullif 已移除——平台不支持该函数（run 3 实录），不能再视为已保护
_DIV_DENOM_SAFE = {"nvl", "coalesce", "if", "case", "count"}
_RE_LINE_COMMENT = re.compile(r"--.*$")

# JOIN 列歧义检查（run 11 实录）：外层 SELECT 裸列在 JOIN 的 ≥2 个派生表
# 都输出 → 试跑必报 SemanticException「Column X Found in more than One
# Tables/Subqueries」，修复循环 2 轮修不掉加别名前缀的机械修改。
_RE_IDENT = re.compile(r"\b([a-zA-Z_]\w*)\b")
_RE_AS_ALIAS_TAIL = re.compile(r"\bas\s+\w+\s*$", re.IGNORECASE)
_RE_ALIAS_AFTER_PAREN = re.compile(r"\s*([a-zA-Z_]\w*)")
_RE_FROM_KEYWORD = re.compile(r"\bfrom\b", re.IGNORECASE)
# 跨子查询引用列（检查 16）：别名限定引用 `alias.column`——
# 只查限定引用（裸列歧义归检查 14，基表列不可知不查）
_RE_QUALIFIED_IDENT = re.compile(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b")
# SELECT 列表标量子查询（run12R 实录 2026-10-27）：外层 SELECT 输出列表中的
# (select ...) 平台 Hive 直接 ParseException「cannot recognize input near
# '(' 'select' ... in expression specification」——hive 不支持输出列表表达式
# 中的标量子查询；FROM 派生表 / where in / exists 里的子查询合法。
_RE_PAREN_SELECT = re.compile(r"\(\s*select\b", re.IGNORECASE)
_AMB_SKIP_WORDS = frozenset(
    {
        "select",
        "from",
        "where",
        "group",
        "by",
        "having",
        "order",
        "limit",
        "insert",
        "overwrite",
        "table",
        "partition",
        "join",
        "on",
        "union",
        "all",
        "case",
        "when",
        "then",
        "else",
        "end",
        "and",
        "or",
        "not",
        "null",
        "is",
        "in",
        "as",
        "between",
        "like",
        "exists",
        "distinct",
        "cast",
        "string",
        "bigint",
        "int",
        "double",
        "decimal",
        "boolean",
        "true",
        "false",
        "asc",
        "desc",
        "outer",
        "inner",
        "left",
        "right",
        "full",
        "cross",
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "coalesce",
        "nvl",
        "if",
        "round",
        "concat",
        "substr",
        "trim",
        "lower",
        "upper",
        "length",
        "date_add",
        "datediff",
        "to_date",
        "from_unixtime",
        "unix_timestamp",
        "current_date",
        "current_timestamp",
        "abs",
        "floor",
        "ceil",
        "mod",
        "greatest",
        "least",
        "div",
    }
)


# 检查项注册表：(显示名, 方法名)——run() 按序执行并汇总逐项结果。
# 校验报告的「检查项结果」表格由此渲染（2026-10-22 格式对齐 skill 深度：
# 只给 issues 列表时通过项全部不可见）。
_CHECK_REGISTRY: tuple[tuple[str, str], ...] = (
    ("SELECT * 禁止", "check_select_star"),
    ("分区过滤", "check_partition_filter"),
    ("关键字小写", "check_keyword_case"),
    ("除法判零保护", "check_division"),
    ("JOIN 关联条件", "check_join_without_on"),
    ("JOIN 列歧义", "check_join_column_ambiguity"),
    ("SUM 空值处理", "check_nvl"),
    ("分号结尾", "check_strict"),
    ("CTE 禁止", "check_cte"),
    ("分区字段违禁词", "check_forbidden_partition_cols"),
    ("CROSS JOIN 禁止", "check_cross_join"),
    ("临时表库名前缀", "check_tmp_database"),
    ("平台方言函数", "check_unsupported_functions"),
    ("分区谓词上下界", "check_partition_bound"),
    ("SELECT 列表标量子查询", "check_scalar_subquery"),
    ("跨子查询引用列", "check_cross_subquery_columns"),
    ("EXISTS 子查询关联", "check_exists_correlated"),
)


def _strip_literals_and_comments(line: str) -> str:
    """剥离字符串字面量与行中注释，供除法/分区违禁词匹配。

    顺序：先剥字符串（'...' → ''）再剥 -- 注释——
    行中注释里的斜杠短语（如 label_time/label_name）与违禁词不进入匹配，
    字符串里的 --（如 'a--b'）已先被替换，不受注释剥离误伤。
    """
    return _RE_LINE_COMMENT.sub("", _RE_STRING_LITERAL.sub("''", line))


_RE_EXISTS_KW = re.compile(r"\b(?:not\s+)?exists\s*\(", re.IGNORECASE)
_RE_FROM_JOIN_ALIAS = re.compile(
    r"\b(?:from|join)\s+([a-zA-Z_][\w.]*)"
    r"(?:\s+(?:as\s+)?([a-zA-Z_]\w*))?",
    re.IGNORECASE,
)
_SQL_CLAUSE_WORDS = {
    "where",
    "on",
    "group",
    "order",
    "having",
    "limit",
    "union",
    "join",
    "left",
    "right",
    "inner",
    "full",
    "cross",
    "select",
    "as",
    "and",
    "or",
}


def _aliases_in(segment: str) -> set[str]:
    """提取 from/join 引入的表别名（无别名时用表名末段）。"""
    aliases: set[str] = set()
    for m in _RE_FROM_JOIN_ALIAS.finditer(segment):
        table, alias = m.group(1), m.group(2)
        if alias and alias.lower() not in _SQL_CLAUSE_WORDS:
            aliases.add(alias.lower())
        else:
            aliases.add(table.rsplit(".", 1)[-1].lower())
    return aliases


class Validator:
    """SQL 校验器（核心逻辑，与原脚本保持一致）。

    检查项:
      1. SELECT * 禁止
      2. 分区过滤检查 (inc_day 等分区字段)
      3. 关键字大写 (团队规范要求全小写, ERROR)
      4. 除法未判空判零 (ERROR)
      5. JOIN 未指定关联条件
      6. SUM 聚合未使用 NVL 处理空值 (INFO, 金样本校准: 裸 sum 为合法写法)
      7. 分号结尾 (严格模式)
      8. CTE 禁止 (sql_standards §6.3, ERROR)
      9. 分区字段违禁词 cur_date/data_date/riqi (§1.1, ERROR)
      10. CROSS JOIN 禁止造维度骨架 (§10.6, ERROR)
      11. 临时表库名必须 tmp_ 前缀 (§1.3, ERROR, 金样本校准: tmp_ + 业务库)
    """

    def __init__(
        self,
        filepath: str | Path,
        strict: bool = False,
        content: str | None = None,
    ) -> None:
        self.filepath = Path(filepath)
        self.strict = strict
        # 内容模式：直接校验内存中的 SQL（review 修复循环复检场景，不落盘）
        self._content = content
        self.results: list[dict[str, Any]] = []
        self.lines: list[str] = []
        self.content = ""

    def _log(self, level: str, message: str, line_num: int | None = None) -> None:
        """记录一个校验问题。"""
        self.results.append(
            {
                "level": level,
                "message": message,
                "line": line_num,
                "check": getattr(self, "_current_check", None),
            }
        )

    def check_select_star(self) -> None:
        """检查 1: 禁止 SELECT * (UNION ALL 合并场景除外)。"""
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            if _RE_SELECT_STAR.search(line):
                context_start = max(0, i - 3)
                context_end = min(len(self.lines), i + 2)
                context = " ".join(self.lines[context_start:context_end])
                if _RE_UNION.search(context):
                    continue
                self._log("ERROR", "使用了 SELECT *，必须显式列出字段", i)

    def check_partition_filter(self) -> None:
        """检查 2: 分区过滤。"""
        has_where = False
        has_partition = False
        for _i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            if _RE_WHERE.search(line):
                has_where = True
            for pat in PARTITION_FIELD_PATTERNS:
                if pat.search(line):
                    has_partition = True
                    break
        if has_where and not has_partition:
            self._log("WARN", "WHERE 条件中未找到分区字段过滤 (inc_day/day/data_day)")

    def check_keyword_case(self) -> None:
        """检查 3: 关键字应全小写（§2.1 硬规范，ERROR）。"""
        line_start_keywords = [
            "select",
            "from",
            "where",
            "group by",
            "having",
            "order by",
            "left join",
            "right join",
            "inner join",
            "full join",
            "join",
            "union all",
            "union",
            "insert",
            "insert overwrite",
            "create table",
            "drop table",
            "with",
        ]
        for i, line in enumerate(self.lines, 1):
            stripped = line.strip()
            if not stripped or RE_COMMENT.match(line):
                continue
            line_lower = stripped.lower()
            for kw in line_start_keywords:
                if line_lower.startswith(kw):
                    actual_kw = stripped[: len(kw)]
                    if actual_kw != actual_kw.lower():
                        self._log("ERROR", f"关键字应全小写：{actual_kw}", i)
                        break

    def check_division(self) -> None:
        """检查 4: 除法未判空判零（§7.2，ERROR）。

        金样本校准：分母为 nullif/nvl/coalesce/if/case/count 视为已保护；
        字符串与行中注释先剥离再匹配，防止 'yyyy/MM/dd' 格式串、
        注释里的斜杠短语（label_time/label_name）误报。
        CASE WHEN 守护（= 0 / is null / > 0 / != 0 / <> 0，跨行或同行）
        同样视为已保护——_division_case_guarded 识别；除法位于危险支路
        （零守护的零分支、正守护的 else/后续 when）仍报。
        """
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            clean = _strip_literals_and_comments(line)
            m = _RE_DIVISION_VAR.search(clean)
            if m and m.group(1).lower() not in _DIV_DENOM_SAFE:
                if self._division_case_guarded(i - 1, m.group(1), m.start()):
                    continue
                # 第十二刀（run 14 实录）：消息内嵌分母名 + 原行片段——
                # 三 run 实录修复环修不掉内联除法，(line N) 锚点随修复漂移、
                # 一行多条除法无法区分。构造性锚点（7c DDL 列对齐同思路）：
                # 消息自带可搜索原文 + 具名改写公式，补丁模式 SEARCH 可直接命中。
                # 片段取原始行（非剥离后的 clean）——字节级一致才是有效锚点。
                denom = m.group(1)
                snippet = line.strip()[:80]
                self._log(
                    "ERROR",
                    f"除法未做判空判零保护：分母 {denom} 未受保护"
                    f"（原行片段：{snippet}），"
                    f"应改写为 case when {denom} = 0 then null else a / {denom} end（§7.2）",
                    i,
                )

    def _division_case_guarded(self, div_idx: int, denom: str, div_start: int) -> bool:
        """识别分母的 CASE WHEN 守护：从除法行向上（含本行）扫 ≤6 行。

        守护形态：分母 = 0 / is null（零守护）或 > 0 / != 0 / <> 0（正守护），
        且与除法同属一个 CASE 分支（守护与除法之间存在 then）。
        零守护要求除法在 else 支路（between 见 then 置空）；正守护要求除法
        在 then 支路（between 出现 then 置空说明除法在 else/后续 when——
        恰在守护不成立时执行，仍危险）。同行守护须在除法之前；守护与除法
        之间出现 end / ; 视为跨 scope，止步。
        """
        guard_re = re.compile(
            rf"\b{re.escape(denom)}\s*(?:"
            rf"(?P<zero>=\s*0\b|is\s+null\b)|"
            rf"(?P<pos>!=\s*0\b|<>\s*0\b|>\s*0\b)"
            rf")",
            re.IGNORECASE,
        )
        for j in range(div_idx, max(div_idx - 6, -1), -1):
            clean = _strip_literals_and_comments(self.lines[j])
            m = guard_re.search(clean)
            if m and (j < div_idx or m.end() <= div_start):
                if j == div_idx:
                    between = clean[m.end() : div_start]
                else:
                    between = clean[m.end() :]
                    for k in range(j + 1, div_idx):
                        between += " " + _strip_literals_and_comments(self.lines[k])
                    between += " " + _strip_literals_and_comments(self.lines[div_idx])[:div_start]
                if re.search(r"\bend\b", between, re.IGNORECASE):
                    return False
                if not re.search(r"\bthen\b", between, re.IGNORECASE):
                    return False
                then_null = re.search(r"\bthen\s+(?:null|0)\b", between, re.IGNORECASE)
                # 零守护：除法须在 else 支路（then 置空）；正守护：除法须在
                # then 支路（then 置空出现在 between = 除法在危险支路）
                return bool(then_null) if m.group("zero") else not then_null
            if j != div_idx and (
                clean.rstrip().endswith(";") or re.search(r"\bend\b", clean, re.IGNORECASE)
            ):
                break
        return False

    def check_join_without_on(self) -> None:
        """检查 5: JOIN 未指定关联条件（括号深度感知）。"""
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            if RE_JOIN.search(line):
                if RE_ON.search(line):
                    continue
                if self._on_follows_at_baseline(i - 1):
                    continue
                self._log("WARN", "JOIN 语句缺少 ON 条件", i)

    def _on_follows_at_baseline(self, join_idx: int) -> bool:
        """从 JOIN 行向后找 ON，遇到闭合回基线的兄弟 JOIN 才断。

        第九刀 9a（run 11 实录）：嵌套子查询 JOIN（`full outer join (`）
        的 ON 在闭合括号之后，子查询体可超旧固定 10 行窗口且体内可能有
        嵌套 JOIN——深度回基线（depth <= 0）才认 ON / 断兄弟 JOIN。
        """
        depth = self._net_paren_delta(self.lines[join_idx])
        for line in self.lines[join_idx + 1 : join_idx + 300]:
            clean = self._strip_inline_comment(line)
            if not clean.strip():
                continue
            if depth <= 0 and RE_JOIN.search(clean) and not RE_ON.search(clean):
                return False
            if RE_ON.search(clean) and (depth <= 0 or depth + self._net_paren_delta(clean) <= 0):
                # depth<=0: ON 在基线行；depth+delta<=0: `) 别名 on ...`
                # 闭合与 ON 同行（ON 语法上在闭合括号之后）
                return True
            depth += self._net_paren_delta(clean)
        return False

    @staticmethod
    def _strip_inline_comment(line: str) -> str:
        return line.split("--", 1)[0] if "--" in line else line

    @staticmethod
    def _net_paren_delta(line: str) -> int:
        return line.count("(") - line.count(")")

    def check_nvl(self) -> None:
        """检查 6: SUM 聚合未使用 NVL 处理空值（INFO，金样本校准：裸 sum 为合法写法）。"""
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            if _RE_SUM_RAW.search(line) and not _RE_SUM_NVL.search(line):
                self._log("INFO", "SUM 聚合未使用 NVL 处理空值", i)

    def check_strict(self) -> None:
        """检查 7: 文件末尾分号（严格模式）。"""
        if not self.strict:
            return
        last_content_line: str | None = None
        for line in reversed(self.lines):
            if line.strip() and not RE_COMMENT.match(line):
                last_content_line = line.strip()
                break
        if last_content_line and not last_content_line.endswith(";"):
            self._log("WARN", "文件末尾语句缺少分号")

    # ── P0-1 SQL 规范确定性校验（金样本校准规则）────────────────────────────

    def check_cte(self) -> None:
        """检查 8: 禁止 CTE/WITH 子句（§6.3，ERROR）。

        替代方案：子查询派生表内联，或 TMP 临时表（drop + create）。
        """
        for i, line in enumerate(self.lines, 1):
            if _RE_CTE_LINE.match(line) or _RE_CTE_WITH_ALONE.match(line):
                self._log(
                    "ERROR",
                    "禁止使用 CTE（WITH 子句），改用子查询派生表或 TMP 临时表（§6.3）",
                    i,
                )

    def check_forbidden_partition_cols(self) -> None:
        """检查 9: 分区字段违禁词（§1.1，ERROR）——统一使用 inc_day。"""
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            clean = _strip_literals_and_comments(line)
            m = _RE_FORBIDDEN_PARTITION.search(clean)
            if m:
                self._log(
                    "ERROR",
                    f"禁止分区字段 {m.group(1)}，统一使用 inc_day（§1.1）",
                    i,
                )

    def check_cross_join(self) -> None:
        """检查 10: 禁止 CROSS JOIN 造维度骨架（§10.6，ERROR）。"""
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            if _RE_CROSS_JOIN.search(line):
                self._log(
                    "ERROR",
                    "禁止 CROSS JOIN 造维度骨架，聚合阶段用 CASE WHEN 列打平（§10.6）",
                    i,
                )

    def check_tmp_database(self) -> None:
        """检查 11: 临时表库名必须 tmp_ 前缀（§1.3，ERROR）。

        金样本校准：真实模式为 tmp_ + 业务库名（如 tmp_dw_demo.tmp_xxx），
        规范文档中的 tmp_demo 仅为示例环境写法。
        DDL 正式表（create table if not exists / create external table）不受限。
        """
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            for pattern in (_RE_CREATE_TABLE_DB, _RE_DROP_TABLE_DB):
                m = pattern.search(line)
                if m and not m.group(1).lower().startswith("tmp_"):
                    self._log(
                        "ERROR",
                        f"临时表库名 {m.group(1)} 必须 tmp_ 前缀（如 tmp_dw_demo.tmp_xxx，§1.3）",
                        i,
                    )

    def check_unsupported_functions(self) -> None:
        """检查 12: 平台方言不支持函数（run 3 实录，ERROR）。

        nullif 等函数平台 Hive 直接拒绝（Invalid function），修复环 2 轮
        绕不出——试跑炸出来太晚，Phase 4 静态校验确定性拦住并内嵌替代
        写法（构造性锚点先例：给具体形态优于给抽象禁令）。
        """
        for i, line in enumerate(self.lines, 1):
            if RE_COMMENT.match(line):
                continue
            clean = _strip_literals_and_comments(line)
            m = _RE_UNSUPPORTED_FUNC.search(clean)
            if m:
                fn = m.group(1).lower()
                hint = _UNSUPPORTED_FUNCS[fn]
                self._log(
                    "ERROR",
                    f"平台 Hive 不支持函数 {fn}（试跑必报 Invalid function），"
                    f"替代写法：{hint}（§方言限制）",
                    i,
                )

    def check_scalar_subquery(self) -> None:
        """检查 15: SELECT 列表标量子查询（run12R 实录，ERROR）。

        run12R DQC 波动监控 4 例：环比用例在外层 SELECT 列表写
        `(select cnt from 昨日分区 ...)`，平台 Hive ParseException
        「cannot recognize input near '(' 'select' ... in expression
        specification」。只检查最外层 SELECT→FROM 区间——该区间内任何
        (select 都是输出表达式中的标量子查询，hive 一律不支持；
        FROM 派生表 / where in / exists / CTE 的子查询合法不检查。
        """
        text = re.sub(r"'[^'\n]*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", self.content)
        text = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), text)

        stmt_starts = [0] + [m.end() for m in re.finditer(r";", text)]
        for stmt_start in stmt_starts:
            stmt_end = len(text)
            for m in re.finditer(r";", text[stmt_start:]):
                stmt_end = stmt_start + m.start()
                break
            self._check_scalar_in_statement(text, stmt_start, stmt_end)

    def _check_scalar_in_statement(self, text: str, start: int, end: int) -> None:
        """对单条语句做标量子查询判定（text 已脱敏字符串与注释，位置与原文一致）。"""
        seg = text[start:end]

        from_pos = self._find_depth0(seg, _RE_FROM_KEYWORD)
        if from_pos < 0:
            # 无 FROM 的纯标量 select（run12R 波动监控实录形态
            # `select (select count(*) ...) as today, ...`）：整条语句即输出列表
            sel_m = None
            for m in re.finditer(r"\bselect\b", seg, re.IGNORECASE):
                if self._depth_at(seg, m.start()) == 0:
                    sel_m = m
                    break
            if sel_m is None:
                return
            region_end = len(seg)
        else:
            sel_m = None
            for m in re.finditer(r"\bselect\b", seg[:from_pos], re.IGNORECASE):
                if self._depth_at(seg, m.start()) == 0:
                    sel_m = m  # 取 from 前最后一个深度 0 的 select
            if sel_m is None:
                return
            region_end = from_pos

        # SELECT 输出列表区间内任何 (select 都是标量子查询
        for m in _RE_PAREN_SELECT.finditer(seg, sel_m.end(), region_end):
            line = text.count("\n", 0, start + m.start()) + 1
            self._log(
                "ERROR",
                "SELECT 输出列表含标量子查询 (select ...)——平台 Hive 不支持"
                "（试跑必报 ParseException in expression specification），"
                "替代写法：子查询聚合下沉为 LEFT JOIN 派生表（如环比对比："
                "left join (select 键, count(1) as prev_cnt from ... "
                "where inc_day = 昨日 group by 键) y on 主表.键 = y.键）（§方言限制）",
                line,
            )

    def check_partition_bound(self) -> None:
        """检查 12: 分区谓词上界必须带下界（run 6 实录，ERROR）。

        维表取最新分区写法 `where inc_day <= '${bizdate}'` 无剪枝下界，
        单维表扫 3209 个分区撞平台护栏 PartitionOverLimitException
        (max 400)——试跑通道 Phase 4.5 才炸且每轮修复环重试一次。静态
        拦截：等值/年份窗口（有下界）放行，裸上界拦截并给出两种正确形态。

        作用域取**最内层括号块**：同一语句里事实子查询的 `inc_day =`
        不能替维表子查询的 `inc_day <=` 担保下界。
        """
        _RE_FIELD_BOUND = re.compile(r"\b(inc_day|data_day|day)\b\s*<=?\s*['\"${\w]", re.IGNORECASE)
        text = re.sub(r"--[^\n]*", "", self.content)  # 剥行注释，保换行

        def _enclosing_span(pos: int) -> tuple[int, int]:
            """包含 pos 的最内层括号块；不在括号内返回全文范围。"""
            best: tuple[int, int] | None = None
            stack: list[int] = []
            for idx, ch in enumerate(text):
                if ch == "(":
                    stack.append(idx)
                elif ch == ")" and stack:
                    s = stack.pop()
                    if s < pos < idx and (best is None or s > best[0]):
                        best = (s, idx)
            return best if best else (0, len(text))

        def _has_lower_or_eq(block: str, field: str) -> bool:
            return re.search(rf"\b{field}\b\s*(>=|>|=)", block, re.IGNORECASE) is not None

        for m in _RE_FIELD_BOUND.finditer(text):
            field = m.group(1).lower()
            start, end = _enclosing_span(m.start())
            if _has_lower_or_eq(text[start:end], field):
                continue
            line_num = text.count("\n", 0, m.start()) + 1
            self._log(
                "ERROR",
                f"分区谓词 {field} 只带上界（<=/<）无下界，将全分区扫描撞平台护栏"
                f"（PartitionOverLimitException max 400）。改为等值 {field} = '${{bizdate}}'，"
                f"或年份窗口 {field} >= '当年年初' AND {field} <= '${{bizdate}}'（剪枝后分区数可控）",
                line_num,
            )

    def check_join_column_ambiguity(self) -> None:
        """检查 14: JOIN 后外层 SELECT 未限定来源别名（run 11 实录，ERROR）。

        只做派生表能静态判断的形态：FROM 区内前导词为 from/join 的顶层
        括号组（`) 别名`），收集各派生表输出列名；外层 SELECT 列表裸标识符
        出现在 ≥2 个派生表输出中 → 报错并给出两个冲突别名（构造性锚点）。
        基表列名不可静态得知，不检查（试跑兜底）。
        """
        text = re.sub(r"'[^'\n]*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", self.content)
        text = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), text)

        stmt_starts = [0] + [m.end() for m in re.finditer(r";", text)]
        for stmt_start in stmt_starts:
            stmt_end = len(text)
            for m in re.finditer(r";", text[stmt_start:]):
                stmt_end = stmt_start + m.start()
                break
            self._check_ambiguity_in_statement(text, stmt_start, stmt_end)

    def _check_ambiguity_in_statement(self, text: str, start: int, end: int) -> None:
        """对单条语句做列歧义判定（text 已脱敏字符串与注释，位置与原文一致）。"""
        seg = text[start:end]

        from_pos = self._find_depth0(seg, _RE_FROM_KEYWORD)
        if from_pos < 0:
            return
        sel_m = None
        for m in re.finditer(r"\bselect\b", seg[:from_pos], re.IGNORECASE):
            if self._depth_at(seg, m.start()) == 0:
                sel_m = m  # 取 from 前最后一个深度 0 的 select
        if sel_m is None:
            return

        # 派生表收集：FROM 区内前导词为 from/join 的顶层括号组
        groups: list[tuple[str, set[str]]] = []
        for o, c in self._top_level_paren_spans(seg, from_pos):
            prefix = re.findall(r"([a-zA-Z_]+)\s*$", seg[max(0, o - 12) : o].lower())
            if not prefix or prefix[0] not in ("from", "join"):
                continue
            alias_m = _RE_ALIAS_AFTER_PAREN.match(seg[c + 1 :])
            if not alias_m:
                continue
            cols = self._derived_output_cols(seg[o + 1 : c])
            if cols:
                groups.append((alias_m.group(1).lower(), cols))
        if len(groups) < 2:
            return

        # 外层 SELECT 列表逐项（顶层逗号切分）取裸标识符
        sel_list = seg[sel_m.end() : from_pos]
        for item_m in re.finditer(r"[^,]+", sel_list):
            if self._depth_at(sel_list, item_m.start()) != 0:
                continue
            item_text = item_m.group(0)
            leading = len(item_text) - len(item_text.lstrip())
            item = _RE_AS_ALIAS_TAIL.sub("", item_text)
            item_pos = start + sel_m.end() + item_m.start() + leading
            for ident_m in _RE_IDENT.finditer(item):
                name = ident_m.group(1)
                lo = name.lower()
                if lo in _AMB_SKIP_WORDS:
                    continue
                before = item[: ident_m.start()].rstrip()
                after_idx = ident_m.end()
                after = item[after_idx : after_idx + 1]
                if before.endswith(".") or after == "." or after == "(":
                    continue  # 别名限定 / 别名本体 / 函数名
                sources = [alias for alias, cols in groups if lo in cols]
                if len(sources) < 2:
                    continue
                line_num = self.content.count("\n", 0, item_pos) + 1
                self._log(
                    "ERROR",
                    f"外层 SELECT 引用列 {name} 未限定来源别名，且该列在 JOIN 的"
                    f" {len(sources)} 个子查询（{'、'.join(sources)}）中都输出——试跑必报"
                    f" SemanticException「Column {name} Found in more than One Tables/"
                    f"Subqueries」。改为 {'.'.join([sources[0], name])}（外层逐列限定别名）",
                    line_num,
                )

    def check_cross_subquery_columns(self) -> None:
        """检查 16: 跨子查询引用列 ⊆ 投影列（2026-11-11 提级 P0，ERROR）。

        同族错误 3 次复发（第 21 刀 e.persk / 低效表A t1.city_code /
        CR-011 表1 STEP2.5 e.dept_code）：外层 SELECT / JOIN ON 引用
        `别名.列`，该列不在被引用子查询投影内 → 平台编译期
        SemanticException「Column Not Found in Subquery」，修复环修机械
        笔误效率极低。只查派生表（投影静态可知）；基表列不可知不查
        （试跑兜底）。检查 14 同款基建复用（顶层括号组 + 派生表输出列）。
        """
        text = re.sub(r"'[^'\n]*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", self.content)
        text = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), text)

        stmt_starts = [0] + [m.end() for m in re.finditer(r";", text)]
        for stmt_start in stmt_starts:
            stmt_end = len(text)
            for m in re.finditer(r";", text[stmt_start:]):
                stmt_end = stmt_start + m.start()
                break
            self._check_cross_subquery_in_statement(text, stmt_start, stmt_end)

    def _check_cross_subquery_in_statement(self, text: str, start: int, end: int) -> None:
        """对单条语句做跨子查询引用列校验（text 已脱敏，位置与原文一致）。"""
        seg = text[start:end]

        from_pos = self._find_depth0(seg, _RE_FROM_KEYWORD)
        if from_pos < 0:
            return
        sel_m = None
        for m in re.finditer(r"\bselect\b", seg[:from_pos], re.IGNORECASE):
            if self._depth_at(seg, m.start()) == 0:
                sel_m = m
        if sel_m is None:
            return

        # 派生表收集（检查 14 同款）：别名 → 输出列集合
        groups: dict[str, set[str]] = {}
        for o, c in self._top_level_paren_spans(seg, from_pos):
            prefix = re.findall(r"([a-zA-Z_]+)\s*$", seg[max(0, o - 12) : o].lower())
            if not prefix or prefix[0] not in ("from", "join"):
                continue
            alias_m = _RE_ALIAS_AFTER_PAREN.match(seg[c + 1 :])
            if not alias_m:
                continue
            cols = self._derived_output_cols(seg[o + 1 : c])
            if cols:
                groups[alias_m.group(1).lower()] = cols
        if not groups:
            return

        # 扫描区 = 外层 SELECT 列表 + FROM 区（JOIN ON 全在其中）
        # 到语句尾的 WHERE/ORDER 等也含别名引用——一并扫描，
        # 跳过嵌套括号内部的引用（那是子查询自己的作用域）
        scan_start = start + sel_m.end()

        def _scan_refs(s: str, base_offset: int) -> None:
            for m in _RE_QUALIFIED_IDENT.finditer(s):
                alias, col = m.group(1).lower(), m.group(2).lower()
                if alias not in groups:
                    continue  # 基表别名，列不可知不查
                if col in groups[alias]:
                    continue
                # 嵌套括号内的引用跳过（属于子查询内部作用域）
                if self._depth_at(s, m.start()) != 0:
                    continue
                line_num = self.content.count("\n", 0, base_offset + m.start()) + 1
                projection = ", ".join(sorted(groups[alias])[:8])
                self._log(
                    "ERROR",
                    f"引用 {alias}.{col} 不在子查询 {alias} 的投影清单内——试跑必报"
                    f" SemanticException「Column Not Found in Subquery」。"
                    f"{alias} 实际投影: {projection}"
                    + (f" 等 {len(groups[alias])} 列" if len(groups[alias]) > 8 else "")
                    + "；改用投影内列名，或在子查询 SELECT 中补出该列",
                    line_num,
                )

        # 扫描到语句尾；嵌套子查询内部（深度>0）的引用在遍历时按深度过滤
        _scan_refs(seg[sel_m.end() :], scan_start)

    @staticmethod
    def _find_depth0(s: str, pattern: re.Pattern[str], start: int = 0) -> int:
        """返回第一个处于括号深度 0 的 pattern 匹配位置；无则 -1。"""
        for m in pattern.finditer(s, start):
            if s.count("(", 0, m.start()) == s.count(")", 0, m.start()):
                return m.start()
        return -1

    @staticmethod
    def _depth_at(s: str, pos: int) -> int:
        return s.count("(", 0, pos) - s.count(")", 0, pos)

    @staticmethod
    def _top_level_paren_spans(s: str, from_pos: int) -> list[tuple[int, int]]:
        """FROM 区（from_pos 起）内顶层括号对 [(open, close), ...]。"""
        spans: list[tuple[int, int]] = []
        stack: list[int] = []
        for i in range(from_pos, len(s)):
            ch = s[i]
            if ch == "(":
                stack.append(i)
            elif ch == ")" and stack:
                o = stack.pop()
                if not stack:
                    spans.append((o, i))
        return spans

    def _derived_output_cols(self, inner: str) -> set[str]:
        """派生表（内层括号文本）的输出列名集合（as 别名 / 裸列名）。"""
        m = re.search(r"\bselect\b", inner, re.IGNORECASE)
        if not m:
            return set()
        frm = self._find_depth0(inner, _RE_FROM_KEYWORD, m.end())
        if frm < 0:
            return set()
        cols: set[str] = set()
        for item_m in re.finditer(r"[^,]+", inner[m.end() : frm]):
            if self._depth_at(inner[m.end() :], item_m.start()) != 0:
                continue
            item = item_m.group(0).strip()
            alias = re.search(r"\bas\s+([a-zA-Z_]\w*)\s*$", item, re.IGNORECASE)
            if alias:
                cols.add(alias.group(1).lower())
                continue
            simple = re.fullmatch(r"([a-zA-Z_]\w*)", item)
            if simple and simple.group(1).lower() not in _AMB_SKIP_WORDS:
                cols.add(simple.group(1).lower())
        return cols

    def check_exists_correlated(self) -> None:
        """检查 17: EXISTS 子查询必须关联外层（Hive 硬约束，ERROR）。

        converge-20261112b 实录：`exists (select 1 from t where t.lvl=1)`
        无外层引用 → 平台 `Invalid SubQuery expression: For Exists/Not Exists
        operator SubQuery must be Correlated`，修复环 3 轮未消除。
        判定：子查询体内未出现任何外层别名的限定引用（alias.）即判未关联；
        外层无别名（无从比对）时跳过，零误报优先。
        """
        text = re.sub(r"'[^'\n]*'", lambda m: "'" + " " * (len(m.group(0)) - 2) + "'", self.content)
        text = re.sub(r"--[^\n]*", lambda m: " " * len(m.group(0)), text)

        stmt_starts = [0] + [m.end() for m in re.finditer(r";", text)]
        for stmt_start in stmt_starts:
            stmt_end = len(text)
            for m in re.finditer(r";", text[stmt_start:]):
                stmt_end = stmt_start + m.start()
                break
            self._check_exists_in_statement(text[stmt_start:stmt_end], stmt_start)

    def _check_exists_in_statement(self, seg: str, base_offset: int) -> None:
        all_aliases = _aliases_in(seg)
        if not all_aliases:
            return  # 无别名可比对：跳过（零误报优先）
        for m in _RE_EXISTS_KW.finditer(seg):
            open_idx = m.end() - 1
            depth = 0
            close = -1
            for i in range(open_idx, len(seg)):
                if seg[i] == "(":
                    depth += 1
                elif seg[i] == ")":
                    depth -= 1
                    if depth == 0:
                        close = i
                        break
            if close < 0:
                continue
            inner = seg[open_idx + 1 : close]
            outer = all_aliases - _aliases_in(inner)
            if not outer:
                continue
            if any(re.search(rf"\b{re.escape(a)}\s*\.", inner, re.IGNORECASE) for a in outer):
                continue
            snippet = " ".join(seg[m.start() : close + 1].split())
            if len(snippet) > 140:
                snippet = snippet[:140] + "…"
            line_num = self.content.count("\n", 0, base_offset + m.start()) + 1
            self._log(
                "ERROR",
                "EXISTS 子查询未关联外层——平台 Hive 硬约束「For Exists/Not Exists "
                "operator SubQuery must be Correlated」，试跑必报 Invalid SubQuery "
                "expression。在子查询 WHERE 中补外层关联条件（如 a.x = d.x），"
                f"或改用 IN/JOIN。锚点：{snippet}",
                line_num,
            )

    def run(self) -> dict[str, Any]:
        """执行全部校验，返回结构化报告。

        内容模式（content 非空）直接校验内存 SQL，不读文件——
        供 review 修复循环对 state 中最新 SQL 现场复检。
        """
        if self._content is not None:
            self.content = self._content
        else:
            if not self.filepath.exists():
                return {"error": f"文件不存在: {self.filepath}"}
            self.content = self.filepath.read_text(encoding="utf-8")
        self.lines = self.content.split("\n")

        checks: list[dict[str, Any]] = []
        for label, method in _CHECK_REGISTRY:
            before = len(self.results)
            self._current_check = label
            getattr(self, method)()
            new = self.results[before:]
            counts = {
                lvl.lower(): sum(1 for r in new if r["level"] == lvl)
                for lvl in ("ERROR", "WARN", "INFO")
            }
            checks.append({"check": label, **counts})
        self._current_check = None

        return {
            "filename": self.filepath.name if self._content is None else "<content>",
            "error_count": len([r for r in self.results if r["level"] == "ERROR"]),
            "warn_count": len([r for r in self.results if r["level"] == "WARN"]),
            "issues": self.results,
            "checks": checks,
        }


# ============================================================
# BaseTool 包装器
# ============================================================


@register_tool
class ValidatorTool(BaseTool):
    """SQL 校验工具 — 注册到全局工具注册中心。

    支持参数:
        sql_file: SQL 文件路径（必填）
        strict: 是否启用严格模式（可选，默认 False）
    """

    name = "validator"
    description = (
        "SQL 规范校验 — 检查 SELECT *、分区过滤、关键字大小写、除法判零、JOIN ON、SUM NVL 等 6+1 项"
    )

    def execute(self, **kwargs: Any) -> ToolResult:
        sql_file = kwargs.get("sql_file")
        if not sql_file:
            return ToolResult(
                success=False,
                error="缺少必填参数 sql_file",
            )

        strict = kwargs.get("strict", False)
        logger.info("校验开始: file=%s", sql_file)

        validator = Validator(sql_file, strict=strict)
        report = validator.run()

        if "error" in report:
            logger.warning("校验异常: %s", report["error"])
            return ToolResult(success=False, error=report["error"])

        logger.info(
            "校验完成: errors=%d, warnings=%d",
            report["error_count"],
            report["warn_count"],
        )

        return ToolResult(
            success=report["error_count"] == 0,
            data=report,
            metadata={
                "error_count": report["error_count"],
                "warn_count": report["warn_count"],
                "issue_count": len(report["issues"]),
            },
        )

    def validate(self, **kwargs: Any) -> list[str]:
        errors = []
        if not kwargs.get("sql_file"):
            errors.append("缺少必填参数: sql_file")
        return errors

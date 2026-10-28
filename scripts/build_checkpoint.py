"""从已有 output/ 产物重建 checkpoint 并（可选）续跑。

run12 救活实录（2026-10-27）：外接 SQL 跨全新 run 有结构性缺陷——每轮
DDL/设计由 LLM 重生成，对齐门禁必然误杀，修复循环把 SQL 改成乱麻。
正确姿势=从上一轮产物重建 state 注入 checkpoint，dev(resume=True) 跳过
已完成前缀（requirement→sql），从 review 起续跑——DDL 与 SQL 天然对齐。

重建映射（产物文件 → state 键，与 checkpoint 产物判据键一致）：
- Phase1-需求理解摘要.md → requirement_summary
- Phase2-设计方案.md → design_scheme
- Phase3-表结构.sql → ddl_content（target_table 从 CREATE TABLE 解析）
- Phase4-<name>.sql 规范名（剔除 _fixN/_selffixN 审计副本）→ sql_content
- lineage_result.sources 从 sql_content 的 from/join 表名机械提取

用法：
    python scripts/build_checkpoint.py <requirement.md> <output_dir> [--phases a,b] [--resume]

局限（如实声明）：lineage mermaid 图与 trial_run_result 等 state 运行时
产物不重建——续跑的 Phase 6 报告血缘图章节会落"未生成"兜底注记，
审查/DQC 从 sql 起照常重跑。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from src.aqueduct.core import Aqueduct
from src.aqueduct.engine.nodes.requirement import _extract_requirement_title
from src.aqueduct.utils.change_analyzer import ChangeAnalyzer

# phase → 产物文件名（Phase1-3 固定名；Phase4 规范名按 requirement_name 发现）
_PHASE_PRODUCT_FILE = {
    "requirement": "Phase1-需求理解摘要.md",
    "design": "Phase2-设计方案.md",
    "ddl": "Phase3-表结构.sql",
}
_STATE_KEY_FOR_PHASE = {
    "requirement": "requirement_summary",
    "design": "design_scheme",
    "ddl": "ddl_content",
    "sql": "sql_content",
}
DEFAULT_PHASES = ["requirement", "design", "ddl", "sql"]

# Phase4 审计副本后缀（被拒修复/自检快照，不得充当规范 SQL 续跑）
_RE_FIX_SUFFIX = re.compile(r"_(?:fix|selffix)\d+$", re.IGNORECASE)
_RE_CREATE_TABLE = re.compile(
    r"\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+)", re.IGNORECASE
)
_RE_SOURCE_TABLE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+)", re.IGNORECASE)


def _canonical_sql_file(output_dir: Path) -> Path | None:
    """发现 Phase4 规范 SQL（剔除审计副本；多候选取最新 mtime）。"""
    candidates = [p for p in output_dir.glob("Phase4-*.sql") if not _RE_FIX_SUFFIX.search(p.stem)]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def build_state(
    requirement_text: str,
    output_dir: Path,
    phases: list[str] | None = None,
) -> dict:
    """从产物文件重建可续跑 state。缺产物抛 FileNotFoundError（含文件名）。"""
    phases = list(phases) if phases else list(DEFAULT_PHASES)
    for phase in phases:
        if phase not in _STATE_KEY_FOR_PHASE:
            raise ValueError(f"未知 phase: {phase}（支持 {sorted(_STATE_KEY_FOR_PHASE)}）")

    state: dict = {
        "requirement": requirement_text,
        "mode": "dev",
        "errors": [],
        "artifacts": [],
    }

    for phase in phases:
        key = _STATE_KEY_FOR_PHASE[phase]
        if phase == "sql":
            sql_file = _canonical_sql_file(output_dir)
            if sql_file is None:
                raise FileNotFoundError(
                    f"Phase4 规范 SQL 未找到（{output_dir}/Phase4-*.sql 无非审计副本）"
                )
            state[key] = sql_file.read_text(encoding="utf-8")
            state["metadata"] = {
                "requirement_name": _RE_FIX_SUFFIX.sub("", sql_file.stem).removeprefix("Phase4-"),
                "output_dir": str(output_dir),
            }
        else:
            product = output_dir / _PHASE_PRODUCT_FILE[phase]
            if not product.exists():
                raise FileNotFoundError(f"缺少产物 {product}，无法重建 {phase} 产物键 {key}")
            state[key] = product.read_text(encoding="utf-8")

    if "ddl_content" in state:
        m = _RE_CREATE_TABLE.search(state["ddl_content"])
        state["target_table"] = m.group(1) if m else ""

    if "sql_content" in state:
        sources: list[str] = []
        for src in _RE_SOURCE_TABLE.findall(state["sql_content"]):
            if src.lower() not in [s.lower() for s in sources]:
                sources.append(src)
        state["lineage_result"] = {"sources": sources}

    if "metadata" not in state:
        state["metadata"] = {"output_dir": str(output_dir)}
    if "metadata" in state and "requirement_name" in state["metadata"]:
        state["metadata"]["requirement_title"] = _extract_requirement_title(
            requirement_text, state["metadata"]["requirement_name"]
        )
    return state


def build_checkpoint(
    requirement_text: str,
    output_dir: Path,
    phases: list[str] | None = None,
) -> dict:
    """重建 state 并写入 manifest checkpoint，返回写盘的 manifest 内容。"""
    state = build_state(requirement_text, output_dir, phases)
    ChangeAnalyzer(output_dir=output_dir).save_checkpoint(
        requirement_text, phases or list(DEFAULT_PHASES), state
    )
    return json.loads((output_dir / ".pipeline_manifest.json").read_text(encoding="utf-8"))


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("requirement", help="需求文档路径（resume 时 hash 必须与之匹配）")
    parser.add_argument("output_dir", help="已有产物的输出目录")
    parser.add_argument(
        "--phases",
        default=None,
        help="重建前缀（逗号分隔，默认 requirement,design,ddl,sql）",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="写入 checkpoint 后立即 dev(resume=True, interactive=False) 续跑",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = create_parser().parse_args(argv)

    req_path = Path(args.requirement)
    if not req_path.exists():
        print(f"[ERROR] 需求文档不存在: {req_path}")
        return 1
    requirement_text = req_path.read_text(encoding="utf-8")
    output_dir = Path(args.output_dir)

    phases = [p.strip() for p in args.phases.split(",")] if args.phases else None
    try:
        manifest = build_checkpoint(requirement_text, output_dir, phases)
    except (FileNotFoundError, ValueError) as e:
        print(f"[ERROR] {e}")
        return 1

    print(
        f"[OK] checkpoint 已写入 {output_dir / '.pipeline_manifest.json'} "
        f"phases={manifest['phases_completed']}"
    )

    if args.resume:
        result = Aqueduct().dev(
            str(req_path),
            output_dir=str(output_dir),
            interactive=False,
            resume=True,
        )
        print(
            f"[OK] 续跑结束 halted={result.halted} artifacts={len(result.artifacts)} "
            f"errors={len(result.state.get('errors', []))}"
        )
        if result.halted or result.state.get("errors"):
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

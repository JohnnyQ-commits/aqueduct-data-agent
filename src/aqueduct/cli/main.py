"""CLI 入口 — 基于 argparse 的命令行界面。

提供 aqueduct CLI 命令，支持开发/审查双模式工作流执行。
零外部依赖，仅使用 Python 标准库 argparse。

Windows GBK 编码兼容：强制 UTF-8 stdout/stderr，所有输出使用 ASCII 符号。

用法:
    aqueduct dev req.md
    aqueduct review online.sql changed.sql
    aqueduct validate sql_file.sql --strict
    aqueduct status
    aqueduct knowledge sync
    aqueduct search-history ads_xxx dm_yyy --doc 需求文档.md
"""

from __future__ import annotations

import argparse
import io
import logging
import sys
from collections.abc import Callable
from pathlib import Path

# Windows GBK 编码兼容：强制 UTF-8 输出
# 注意：在 pytest 环境下跳过，避免干扰测试捕获
if sys.platform == "win32" and not getattr(sys, "pytest_running", False):
    # 检查是否在 pytest 环境下
    import os

    if "PYTEST_CURRENT_TEST" not in os.environ:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# 导入 Skills 和 Tools 以触发 @register_skill / @register_tool 装饰器注册
from .. import (
    skills,  # noqa: F401
    tools,  # noqa: F401
)
from ..config.settings import get_settings
from ..core import Aqueduct, AqueductResult
from ..engine.state import WorkflowState
from ..exceptions import AqueductError
from ..utils.platform_status import platform_execution_lines
from ..utils.qa import append_qa_to_file, format_qa_section, parse_questions

logger = logging.getLogger(__name__)


def _make_progress_callback() -> Callable:
    """创建进度回调函数，用于实时打印阶段信息。"""

    def on_progress(phase_name: str, idx: int, total: int, state: WorkflowState) -> None:
        print(f"  [RUNNING] Phase {idx}/{total}: {phase_name}", flush=True)

    return on_progress


def _parse_questions(summary: str) -> list[str]:
    """从需求理解摘要中提取待确认问题列表（实现在 utils/qa.py，与 Gradio UI 共享）。"""
    return parse_questions(summary)


def _collect_qa(questions: list[str]) -> list[dict]:
    """逐条展示问题，收集用户回答。"""
    print(f"\n--- 待确认问题 ({len(questions)} 条) ---", flush=True)
    qa_pairs = []
    for i, q in enumerate(questions, 1):
        print(f"\nQ{i}: {q}", flush=True)
        try:
            answer = input(f"A{i}: ").strip()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        qa_pairs.append({"question": q, "answer": answer or "(未回答)"})
    return qa_pairs


def _format_qa_section(qa_pairs: list[dict]) -> str:
    """将 Q&A 列表格式化为「### 用户澄清记录」段落（实现在 utils/qa.py，与 Gradio UI 共享）。"""
    return format_qa_section(qa_pairs)


def _append_qa_to_file(state: WorkflowState, qa_pairs: list[dict]) -> None:
    """将 Q&A 记录追加到 Phase1-需求理解摘要.md（实现在 utils/qa.py，CLI 版带打印反馈）。"""
    if append_qa_to_file(state, qa_pairs):
        print(f"\n[OK] 已追加 {len(qa_pairs)} 条澄清记录到 Phase1-需求理解摘要.md", flush=True)


def _make_confirm_callback() -> Callable:
    """创建确认回调函数，用于 Phase 1 后的用户交互确认。"""

    def on_confirm(state: WorkflowState) -> bool:
        summary = state.get("requirement_summary", "")
        if not summary:
            return True

        print(f"\n{'=' * 60}", flush=True)
        print("[Phase 1 Complete] 需求理解摘要:", flush=True)
        print(f"{'=' * 60}", flush=True)
        print(summary, flush=True)
        print(f"{'=' * 60}", flush=True)

        # 检测非交互环境（如 Claude Code 子进程、CI/CD 管道等）
        if not sys.stdin.isatty():
            print(
                "\n[WARNING] 非交互环境（stdin 不是 TTY），无法等待用户确认。",
                flush=True,
            )
            print(
                "工作流已暂停。如需跳过确认，请使用 Python API: "
                "Aqueduct().dev(..., interactive=False)",
                flush=True,
            )
            return False

        # --- Q&A 收集环节 ---
        questions = _parse_questions(summary)
        if questions:
            print(f"\n是否要逐个回答以上 {len(questions)} 个待确认问题？(Y/n): ", flush=True)
            try:
                want_qa = input().strip().lower()
            except (EOFError, KeyboardInterrupt):
                want_qa = "n"

            if want_qa in ("", "y", "yes"):
                qa_pairs = _collect_qa(questions)
                _append_qa_to_file(state, qa_pairs)

                # 更新 state 中的摘要，供后续 Phase 使用
                state["requirement_summary"] = summary.rstrip() + _format_qa_section(qa_pairs)

        # --- 确认环节 ---
        print("\n请确认以上内容是否正确？", flush=True)
        print("  [Y] 确认，继续后续阶段", flush=True)
        print("  [N] 停止，需要修改需求文档", flush=True)
        print("  [Q] 退出", flush=True)
        try:
            choice = input("\nYour choice (y/N/q): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            choice = "n"  # Ctrl+C / Ctrl+D 默认停止（安全优先）

        if choice in ("y", "yes"):
            return True
        elif choice in ("q",):
            print("\n[INFO] Exit.", flush=True)
            return False
        else:
            print(
                "\n[INFO] Stopping workflow. Please update requirement doc.",
                flush=True,
            )
            return False

    return on_confirm


def _print_result(result: AqueductResult) -> None:
    """打印工作流执行结果。"""
    if result.success:
        print(
            f"\n[OK] Workflow completed, {len(result.artifacts)} artifact(s):",
            flush=True,
        )
        for artifact in result.artifacts:
            print(f"  [FILE] {artifact}", flush=True)
    elif result.halted:
        print("\n[WARN] Workflow halted.", flush=True)
        _print_partial_result(result)
    else:
        _print_partial_result(result)


def _print_partial_result(result: AqueductResult) -> None:
    """打印中途终止/失败时的部分产出物和错误。"""
    if result.artifacts:
        print(f"\n已生成 {len(result.artifacts)} 个产出物:", flush=True)
        for a in result.artifacts:
            print(f"  [FILE] {a}", flush=True)
    if result.errors:
        print(f"\n错误记录 ({len(result.errors)}):", flush=True)
        for e in result.errors:
            print(f"  - {e}", flush=True)


def _dev_ui(args: argparse.Namespace) -> int:
    """--ui 入口：检查 gradio → 读取可选需求文档预填 → 启动 Blocks。"""
    import importlib.util

    if importlib.util.find_spec("gradio") is None:
        print("[ERROR] --ui 需要 Gradio。请安装: pip install 'aqueduct[ui]'", flush=True)
        return 2

    req_text = ""
    if args.requirement:
        req_path = Path(args.requirement)
        if not req_path.exists():
            print(f"[ERROR] Requirement file not found: {args.requirement}")
            return 1
        req_text = req_path.read_text(encoding="utf-8")

    from ..ui.app import launch  # 惰性导入：非 --ui 路径永不触碰 gradio

    # 需求名透传：文件输入取文件名 stem，替换交付物里的 "requirement" 占位
    port = _pick_free_port(7860)
    if port != 7860:
        print(f"[WARN] 端口 7860 被占用，自动改用 {port}", flush=True)
    launch(
        requirement_text=req_text,
        output_dir=args.output,
        resume=getattr(args, "resume", False),
        requirement_name=Path(args.requirement).stem if args.requirement else None,
        server_port=port,
    )
    return 0


def _pick_free_port(preferred: int, max_probe: int = 20) -> int:
    """端口被占时从 preferred 起顺延探测空闲端口（最多试 max_probe 个）。

    converge-20261110 会话实录：Windows 常驻服务（CLodop 打印）占 8000，
    aqueduct ui 直接起不来。显式 --port 优先于探测；探测失败回落 preferred
    （让 uvicorn 自己报错，不静默换到任意远端口）。
    """
    import socket

    for offset in range(max_probe):
        candidate = preferred + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                # Windows 默认允许第二个 socket bind 同一端口（不设此选项时
                # bind 探测假阴性，被占端口被误判空闲）——必须显式独占。
                # 该常量仅 Windows 存在；Linux/macOS 上监听态端口默认不可复用。
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
        return candidate
    return preferred


def _ui_mode(args: argparse.Namespace) -> int:
    """aqueduct ui：新前端（FastAPI 托管 frontend/dist）；未构建时回退 Gradio。"""
    import types

    try:
        import uvicorn

        from ..api.main import create_app
    except ImportError:
        print("[ERROR] Web UI 需要 FastAPI。请安装: pip install 'aqueduct[webui]'")
        return 1

    from ..config.settings import get_settings

    dist = get_settings().project_root / "frontend" / "dist"
    if not (dist / "index.html").exists():
        print("[WARN] frontend/dist 未构建，回退 Gradio。构建新前端：")
        print("       cd frontend && npm install && npm run build")
        return _dev_ui(types.SimpleNamespace(requirement=None, output=None))

    import threading
    import webbrowser

    requested = getattr(args, "port", None) or 8000
    port = _pick_free_port(requested)
    if port != requested:
        print(f"[WARN] 端口 {requested} 被占用，自动改用 {port}")
    url = f"http://127.0.0.1:{port}"
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"[INFO] Aqueduct Web UI: {url} (Ctrl+C 停止)")
    uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning")
    return 0


def _dev_mode(args: argparse.Namespace) -> int:
    """开发模式：从需求文档到完整交付。"""
    if getattr(args, "ui", False):
        return _dev_ui(args)

    if args.requirement is None:
        print("[ERROR] aqueduct dev 需要需求文档路径（或使用 --ui 打开网页界面）")
        return 1

    req_path = Path(args.requirement)
    if not req_path.exists():
        print(f"[ERROR] Requirement file not found: {args.requirement}")
        return 1

    print(f"[INFO] Reading requirement: {args.requirement}", flush=True)
    print("[INFO] Starting development mode workflow...", flush=True)

    # 加载外部插件（skill / tool）
    if args.skill_dir:
        from ..skills.registry import load_plugins

        try:
            new_skills = load_plugins(args.skill_dir)
            print(f"[INFO] Loaded {len(new_skills)} external skill(s): {new_skills}", flush=True)
        except FileNotFoundError as e:
            print(f"[ERROR] {e}", flush=True)
            return 1

    if args.tool_dir:
        from ..tools.registry import load_plugins

        try:
            new_tools = load_plugins(args.tool_dir)
            print(f"[INFO] Loaded {len(new_tools)} external tool(s): {new_tools}", flush=True)
        except FileNotFoundError as e:
            print(f"[ERROR] {e}", flush=True)
            return 1

    # 外部 SQL 文件路径
    external_sql_path = getattr(args, "sql_file", None)
    if external_sql_path:
        sql_path = Path(external_sql_path)
        if not sql_path.exists():
            print(f"[ERROR] SQL file not found: {external_sql_path}")
            return 1
        print(f"[INFO] Using external SQL: {external_sql_path}", flush=True)

    agent = Aqueduct()
    result = agent.dev(
        args.requirement,
        output_dir=args.output,
        interactive=True,
        on_confirm=_make_confirm_callback(),
        on_progress=_make_progress_callback(),
        external_sql_path=external_sql_path,
        resume=getattr(args, "resume", False),
    )

    _print_result(result)
    return 0 if result.success else 1


def _review_mode(args: argparse.Namespace) -> int:
    """审查模式：验证 SQL 变更的正确性。"""
    online_path = Path(args.online_sql)
    changed_path = Path(args.changed_sql)

    if not online_path.exists():
        print(f"[ERROR] Online version not found: {args.online_sql}")
        return 1
    if not changed_path.exists():
        print(f"[ERROR] Changed version not found: {args.changed_sql}")
        return 1

    print(f"[INFO] Online version: {args.online_sql}")
    print(f"[INFO] Changed version: {args.changed_sql}")

    print("[INFO] Starting review mode workflow...")

    try:
        agent = Aqueduct()
        result = agent.review_mode(str(online_path), str(changed_path), desc=args.desc or "")

        if result.errors:
            print(f"\n[WARN] Review completed with {len(result.errors)} error(s):")
            for err in result.errors:
                print(f"  - {err}")
            return 1

        print("\n[OK] Review mode workflow completed")
        return 0

    except AqueductError as e:
        print(f"\n[ERROR] Review failed: {e}")
        return 1


def _change_mode(args: argparse.Namespace) -> int:
    """变更管理模式：管理需求交付后的变更。"""
    original_path = Path(args.original)
    new_path = Path(args.new)

    if not original_path.exists():
        print(f"[ERROR] Original requirement not found: {args.original}")
        return 1
    if not new_path.exists():
        print(f"[ERROR] New requirement not found: {args.new}")
        return 1

    print(f"[INFO] Original requirement: {args.original}")
    print(f"[INFO] New requirement: {args.new}")
    if args.desc:
        print(f"[INFO] Change description: {args.desc}")

    print("[INFO] Starting change management workflow...")

    agent = Aqueduct()
    result = agent.change(
        args.original,
        args.new,
        desc=args.desc or "",
        output_dir=args.output,
        on_progress=_make_progress_callback(),
    )

    if result.success:
        cr_number = result.state.get("cr_number", "")
        cr_dir = result.state.get("cr_dir", "")
        print("\n[OK] Change management workflow completed", flush=True)
        print(f"  [CR] CR-{cr_number}", flush=True)
        if cr_dir:
            print(f"  [DIR] {cr_dir}", flush=True)
        return 0

    _print_result(result)
    return 1


def _validate_sql(args: argparse.Namespace) -> int:
    """校验 SQL 文件的规范性。"""
    from ..tools.registry import get_tool

    path = Path(args.sql_file)
    if not path.exists():
        print(f"[ERROR] File not found: {args.sql_file}")
        return 1

    tool = get_tool("validator")
    result = tool.execute(sql_file=str(path), strict=args.strict)

    if result.success:
        print(f"[OK] {path.name} validation passed")
        return 0
    else:
        print(f"[ERROR] {path.name} validation failed: {result.error}")
        return 1


def _knowledge_sync(args: argparse.Namespace) -> int:
    """重建知识库文档：INDEX.md + 各域审计文档（SemanticTool）。"""
    from ..tools.semantic import SemanticTool

    result = SemanticTool().execute(
        domains_dir=str(get_settings().project_root / "knowledge/domains"),
        mode="all",
    )
    if not result.success:
        print(f"[FAIL] {result.error}", file=sys.stderr)
        return 1

    data = result.data or {}
    files = data.get("files", [])
    print(f"[OK] knowledge docs regenerated ({data.get('domain_count', 0)} domains)")
    for f in files:
        print(f"  - {f}")
    return 0


def _search_history(args: argparse.Namespace) -> int:
    """历史交付物检索：按表名扫描 output/ 历史交付物与 knowledge/ 知识库。"""
    from ..memory.history import extract_table_names, format_report, search_history

    tables: list[str] = []
    for t in args.tables:
        t = t.strip().lower()
        if t and t not in tables:
            tables.append(t)

    if args.doc:
        doc_path = Path(args.doc)
        if not doc_path.is_file():
            print(f"[ERROR] Requirement doc not found: {args.doc}")
            return 1
        doc_text = doc_path.read_text(encoding="utf-8", errors="replace")
        for t in extract_table_names(doc_text):
            if t not in tables:
                tables.append(t)

    if not tables:
        print(
            "Usage: aqueduct search-history <table ...> [--doc req.md] [--root DIR]",
            file=sys.stderr,
        )
        return 1

    root = Path(args.root).resolve() if args.root else get_settings().project_root
    print(format_report(search_history(tables, root)))
    return 0


def _status(args: argparse.Namespace) -> int:
    """项目状态概览。"""
    settings = get_settings()
    root = settings.project_root

    # 统计各层模块
    tools_dir = root / "src/aqueduct/tools"
    tools_count = len(list(tools_dir.glob("*.py"))) - 1 if tools_dir.exists() else 0

    skills_dir = root / "src/aqueduct/skills"
    skills_count = len(list(skills_dir.glob("*.py"))) - 1 if skills_dir.exists() else 0

    # 统计测试
    tests_count = len(list((root / "tests").glob("test_*.py")))

    # 统计文档
    docs_count = sum(
        1
        for d in root.glob("**/*.md")
        if ".git" not in str(d) and ".venv" not in str(d) and "egg-info" not in str(d)
    )

    # 统计知识库（支持域目录模式和扁平模式）
    domains_dir = root / "knowledge/domains"
    if domains_dir.exists():
        nested = list(domains_dir.glob("*/domain.json"))
        flat = list(domains_dir.glob("*.json")) if not nested else []
        domains_count = len(nested) + len(flat)
    else:
        domains_count = 0

    print("=== Aqueduct Project Status ===")
    print(f"  Tools (tools/):                {tools_count}")
    print(f"  Skills (skills/):              {skills_count}")
    print(f"  Test files:                    {tests_count}")
    print(f"  Documentation (.md):           {docs_count}")
    print(f"  Domain models:                 {domains_count}")

    print()
    print("=== 平台执行状态（试跑门禁 / DQC 真跑）===")
    for line in platform_execution_lines(env_file=root / ".env"):
        print(line)

    return 0


def _eval_mode(args: argparse.Namespace) -> int:
    """eval 命令入口 — 评估编排（真实 LLM 管道：模板变更守门 + 定期回归）。

    单次评估 = 每用例一次完整 dev 管道（43-96 分钟），永不进 per-commit CI。
    """
    from datetime import date as date_cls

    from ..config.settings import get_settings
    from ..evals import load_manifest, render_scorecard, run_evals

    root = get_settings().project_root
    manifest = Path(args.manifest)
    if not manifest.is_absolute():
        manifest = root / manifest
    try:
        load_manifest(manifest)
    except FileNotFoundError:
        print(f"评估清单不存在: {manifest}（评估数据集说明见 evals/README.md）", file=sys.stderr)
        return 1

    runs_dir = root / args.out
    print(f"[evals] manifest={manifest} filter={args.case or '-'}")
    print("[evals] 开始逐用例跑 dev 管道（真实 LLM，单用例 43-96 分钟）...")
    scores = run_evals(manifest, runs_dir, case_filter=args.case)

    report = runs_dir / f"report-{date_cls.today():%Y%m%d}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        render_scorecard(scores, date=f"{date_cls.today():%Y-%m-%d}"), encoding="utf-8"
    )

    passed = sum(1 for s in scores if s.passed)
    print(f"\n[evals] 通过 {passed}/{len(scores)}，评分卡: {report}")
    for s in scores:
        failed = ", ".join(c.name for c in s.checks if c.status == "fail") or "—"
        print(
            f"  {'PASS' if s.passed else 'FAIL'}  {s.case.name}（{s.case.scenario}）"
            f"修复轮数={s.fix_iterations} 失败项={failed}"
        )
    return 0 if scores and passed == len(scores) else 1


def create_parser() -> argparse.ArgumentParser:
    """创建 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="aqueduct",
        description="Data Engineering Automation Agent -- From requirement to deployment",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # dev 命令
    dev_parser = subparsers.add_parser(
        "dev",
        help="Development mode: from requirement to full delivery",
    )
    dev_parser.add_argument(
        "requirement",
        nargs="?",
        default=None,
        help="Requirement document path (.md file); optional with --ui (pre-fills the UI)",
    )
    dev_parser.add_argument("--output", "-o", help="Output directory")
    dev_parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the minimal Gradio web UI (requires 'pip install aqueduct[ui]')",
    )
    dev_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from the last checkpoint (skip completed phases, P1-3)",
    )
    dev_parser.add_argument(
        "--sql-file",
        help="External SQL file path (skip LLM SQL generation in Phase 4)",
    )
    dev_parser.add_argument(
        "--skill-dir",
        help="External skill plugin directory path",
    )
    dev_parser.add_argument(
        "--tool-dir",
        help="External tool plugin directory path",
    )

    # review 命令
    review_parser = subparsers.add_parser(
        "review",
        help="Review mode: validate SQL changes",
    )
    review_parser.add_argument("online_sql", help="Online version SQL path")
    review_parser.add_argument("changed_sql", help="Changed version SQL path")
    review_parser.add_argument("--desc", "-d", help="Requirement description")

    # validate 命令
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate SQL file规范性",
    )
    validate_parser.add_argument("sql_file", help="SQL file path")
    validate_parser.add_argument("--strict", "-s", action="store_true", help="Enable strict mode")

    # ui 命令 — 新前端（FastAPI 托管 frontend/dist，未构建回退 Gradio）
    ui_parser = subparsers.add_parser(
        "ui",
        help="Launch web UI (React frontend; falls back to Gradio if not built)",
    )
    ui_parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to serve the web UI on (default: 8000; "
        "override when 8000 is occupied, e.g. by CLodop print service)",
    )

    # status 命令
    subparsers.add_parser(
        "status",
        help="Project status overview",
    )

    # eval 命令 — 评估编排（模板变更守门 + 定期回归，真实 LLM）
    eval_parser = subparsers.add_parser(
        "eval",
        help="Run evaluation cases (real LLM pipeline + gate scorecard, minutes-scale)",
    )
    eval_parser.add_argument("--case", help="只跑名称含该子串的用例")
    eval_parser.add_argument(
        "--out", default="evals/runs", help="评估产物根目录（相对项目根，默认 evals/runs）"
    )
    eval_parser.add_argument(
        "--manifest",
        default="evals/manifest.json",
        help="评估清单路径（相对项目根或绝对路径，默认 evals/manifest.json；"
        "内部真实用例评估传独立清单，如 internal-evals/manifest.json）",
    )

    # knowledge 命令 — 知识库文档管理
    knowledge_parser = subparsers.add_parser(
        "knowledge",
        help="Knowledge base management",
    )
    knowledge_subparsers = knowledge_parser.add_subparsers(dest="knowledge_command")
    knowledge_subparsers.add_parser(
        "sync",
        help="Regenerate knowledge/INDEX.md and per-domain docs from knowledge/domains/",
    )

    # change 命令 — 变更管理
    change_parser = subparsers.add_parser(
        "change",
        help="Change management: manage post-delivery requirement changes",
    )
    change_parser.add_argument(
        "original", help="Original requirement document path (before change)"
    )
    change_parser.add_argument("new", help="New requirement document path (after change)")
    change_parser.add_argument("--desc", "-d", help="Change description / summary")
    change_parser.add_argument("--output", "-o", help="Output directory")

    # search-history 命令 — 历史交付物检索
    search_parser = subparsers.add_parser(
        "search-history",
        help="Search historical deliverables (output/ & knowledge/) by table names",
    )
    search_parser.add_argument("tables", nargs="*", help="Table names to search")
    search_parser.add_argument(
        "--doc",
        help="Requirement document path (extract table names and merge)",
    )
    search_parser.add_argument(
        "--root",
        help="Project root directory (default: auto-detect from settings)",
    )

    return parser


def _knowledge(args: argparse.Namespace) -> int:
    """knowledge 命令入口 — 按 knowledge_command 分发。"""
    if args.knowledge_command == "sync":
        return _knowledge_sync(args)
    print("Usage: aqueduct knowledge sync", file=sys.stderr)
    return 1


def main() -> int:
    """CLI 入口点（pyproject.toml 入口）。"""
    parser = create_parser()
    args = parser.parse_args()

    # 初始化日志系统
    from ..utils.logging_config import setup_logging

    setup_logging(level="DEBUG" if args.verbose else "INFO")

    if not args.command:
        parser.print_help()
        return 1

    commands = {
        "dev": _dev_mode,
        "ui": _ui_mode,
        "review": _review_mode,
        "change": _change_mode,
        "validate": _validate_sql,
        "status": _status,
        "eval": _eval_mode,
        "knowledge": _knowledge,
        "search-history": _search_history,
    }

    handler = commands.get(args.command)
    if handler:
        return handler(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

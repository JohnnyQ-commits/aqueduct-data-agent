"""运行注册表 — 内存 session 持有 + output/ 目录扫描派生历史。

无数据库：运行中状态来自内存（单会话），历史状态从磁盘产物派生。
引擎零改动：这里只是 UiSession（aqueduct.ui.session）的第二个消费者，
与 Gradio app.py 的 holder 模式同构。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ..config.settings import get_settings
from ..ui.session import UiSession

# 历史状态判据（扫盘派生）：交付总报告在场 = 完成，否则视为中断/失败
REPORT_MARKER = "Phase6-交付总报告.md"
_LOG_PREFIX = "task."
_CHECKPOINT = ".pipeline_manifest.json"


def get_output_dir() -> Path:
    """产物根目录（测试注入点）。"""
    return get_settings().output_dir


# ---------------------------------------------------------------------------
# 知识库扫描（知识库页 v1，2026-11-16 设计文档
# docs/superpowers/specs/2026-11-16-knowledge-page-design.md）
# ---------------------------------------------------------------------------

# semantic-model.md 里 mermaid 代码块标记（has_er 判据之一）
_MD_MERMAID_MARK = "```mermaid"


def _domain_dirs() -> list[tuple[Path, str]]:
    """双知识域目录及来源标签：[(sample_dir, "sample"), (run_dir, "run")]。

    目录语义与 settings/report.py 一致：knowledge_dir 即 sample 域集合；
    dynamic_knowledge_dir 本身是 internal/knowledge，域集合在其 domains/ 子目录。
    """
    from ..config.settings import get_settings

    st = get_settings()
    dirs: list[tuple[Path, str]] = []
    if st.knowledge_dir.is_dir():
        dirs.append((st.knowledge_dir, "sample"))
    run_dir = st.dynamic_knowledge_dir / "domains"
    if run_dir.is_dir():
        dirs.append((run_dir, "run"))
    return dirs


def _find_domain_dir(domain_id: str) -> tuple[Path, str] | None:
    """按 id 在双目录查域目录（sample 优先）；防穿越：id 剥离路径成分后必须
    与目录名完全相等。"""
    for base, source in _domain_dirs():
        cand = (base / domain_id).resolve()
        if not cand.is_relative_to(base.resolve()) or not cand.is_dir():
            continue
        return cand, source
    return None


def _load_domain_json(domain_dir: Path) -> dict | None:
    """读 domain.json；不可解析返回 None（零误报：跳过该域）。"""
    try:
        data = json.loads((domain_dir / "domain.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("domain_id"):
        return None
    return data


def _count_field(v) -> int:
    """entities/metrics/business_rules 计数：dict/list 取 len，缺失/异常记 0。"""
    return len(v) if isinstance(v, (dict, list)) else 0


def scan_knowledge_domains() -> list[dict]:
    """双知识目录域清单派生（sample 优先 / mtime 降序 / 不可解析跳过）。"""
    merged: dict[str, dict] = {}
    for base, source in _domain_dirs():
        for domain_dir in sorted(base.glob("*/")):
            data = _load_domain_json(domain_dir)
            if data is None:
                continue
            domain_id = str(data.get("domain_id"))
            if domain_id in merged:
                continue  # sample 优先：后扫的 run 侧同名跳过
            md_path = domain_dir / "semantic-model.md"
            has_er = bool(data.get("relationships")) or (
                md_path.exists()
                and _MD_MERMAID_MARK in md_path.read_text(encoding="utf-8", errors="replace")
            )
            merged[domain_id] = {
                "id": domain_id,
                "name": str(data.get("name") or domain_id),
                "description": str(data.get("description") or ""),
                "version": str(data.get("version") or ""),
                "source": source,
                "entity_count": _count_field(data.get("entities")),
                "metric_count": _count_field(data.get("metrics")),
                "rule_count": _count_field(data.get("business_rules")),
                "updated_at": datetime.fromtimestamp(
                    (domain_dir / "domain.json").stat().st_mtime, tz=timezone.utc
                ).isoformat(),
                "has_er": has_er,
            }
    return sorted(merged.values(), key=lambda d: d["updated_at"], reverse=True)


def knowledge_domain_detail(domain_id: str) -> dict | None:
    """单域结构化全量 + 溯源（referenced_by_runs / semantic_md_available）。"""
    found = _find_domain_dir(domain_id)
    if found is None:
        return None
    domain_dir, source = found
    data = _load_domain_json(domain_dir)
    if data is None:
        return None
    md_path = domain_dir / "semantic-model.md"
    return {
        "id": str(data.get("domain_id") or domain_id),
        "name": str(data.get("name") or domain_id),
        "description": str(data.get("description") or ""),
        "version": str(data.get("version") or ""),
        "source": source,
        "entities": data.get("entities") or {},
        "metrics": data.get("metrics") or {},
        "business_rules": data.get("business_rules") or [],
        "axioms": data.get("axioms") or [],
        "filter_rules": data.get("filter_rules") or [],
        "hierarchy": data.get("hierarchy") or {},
        "relationships": data.get("relationships") or [],
        "referenced_by_runs": sorted(
            d.name for d in get_output_dir().iterdir() if d.is_dir() and d.name == domain_id
        )
        if get_output_dir().is_dir()
        else [],
        "semantic_md_available": md_path.exists(),
        "updated_at": datetime.fromtimestamp(
            (domain_dir / "domain.json").stat().st_mtime, tz=timezone.utc
        ).isoformat(),
        "has_er": bool(data.get("relationships"))
        or (
            md_path.exists()
            and _MD_MERMAID_MARK in md_path.read_text(encoding="utf-8", errors="replace")
        ),
    }


def knowledge_semantic_md(domain_id: str) -> str | None:
    """单域 semantic-model.md 全文；域或文档缺失返回 None。"""
    found = _find_domain_dir(domain_id)
    if found is None:
        return None
    md_path = found[0] / "semantic-model.md"
    if not md_path.exists():
        return None
    return md_path.read_text(encoding="utf-8")


def derive_run_name(requirement_text: str) -> str:
    """从需求首个 markdown 标题派生运行名；无标题用时间戳兜底。

    保留中文与连字符，其余字符折叠为下划线，截断到 64 字符。
    """
    m = re.search(r"^\s*#\s+(.+)$", requirement_text, re.MULTILINE)
    raw = m.group(1).strip() if m else ""
    name = re.sub(r"[^\w一-鿿-]+", "_", raw).strip("_")
    if not name:
        name = "webui_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    return name[:64]


def _recover_run_identity(d: Path) -> tuple[str, str]:
    """从产物恢复（业务标题, 需求摘要）——列表行展示用。

    标题优先级：checkpoint 需求原文首 H1 → Phase1 摘要的「# 需求理解摘要：X」
    前缀剥离 → 目录名。摘要取需求正文首段非标题非表格行（约 60 字）。
    目录名是 slug（ui-test-run12），点名需求的业务身份不在这里。
    """
    requirement = ""
    cp = d / _CHECKPOINT
    if cp.exists():
        try:
            import json

            requirement = (
                json.loads(cp.read_text(encoding="utf-8"))
                .get("state_snapshot", {})
                .get("requirement", "")
            )
        except Exception:
            requirement = ""
    if not requirement:
        # 无 checkpoint（旧运行）：Phase1 H1 → Phase2 设计方案标题 → 交付总报告
        for fname, strip_prefixes, strip_suffix in (
            ("Phase1-需求理解摘要.md", ("需求理解摘要：",), None),
            ("Phase2-设计方案.md", (), ("数据设计方案", "设计方案")),
            ("Phase6-交付总报告.md", (), ("项目交付总报告",)),
        ):
            f = d / fname
            if not f.exists():
                continue
            try:
                first = ""
                for line in f.read_text(encoding="utf-8").split("\n"):
                    if line.strip().startswith("# "):
                        first = line.strip()[2:].strip()
                        break
            except Exception:
                continue
            if not first:
                continue
            for prefix in strip_prefixes:
                if first.startswith(prefix):
                    first = first[len(prefix) :]
            if strip_suffix:
                for suf in strip_suffix:
                    if suf in first:
                        first = first.split(suf, 1)[0]
                        break
                first = first.strip(" —-·")
            if first:
                return first, ""
        return d.name, ""

    from ..engine.nodes.requirement import _extract_requirement_title

    title = _extract_requirement_title(requirement, d.name)
    # 需求文档习惯写「# 需求：X」——列表展示剥掉口径前缀留纯业务名
    for prefix in ("需求：", "需求:"):
        if title.startswith(prefix):
            title = title[len(prefix) :].strip()
            break
    digest = ""
    for line in requirement.split("\n"):
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("|") or s.startswith("-"):
            continue
        digest = s[:60]
        break
    return title, digest


_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def _duration_from_task_log(d: Path) -> float | None:
    """task log 首尾时间戳差 = 运行耗时；解析不到返回 None（前端显示 —）。"""
    logs = sorted(d.glob("task.*.log"))
    if not logs:
        return None
    first = last = None
    try:
        with logs[-1].open(encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _TS_RE.match(line)
                if not m:
                    continue
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                if first is None:
                    first = ts
                last = ts
    except Exception:
        return None
    if first is None or last is None or last < first:
        return None
    return (last - first).total_seconds()


_PHASE_RE = re.compile(r"phase=([\d.]+)")


def _phase_durations_from_task_log(d: Path) -> dict[str, float]:
    """各阶段耗时（步骤条每格下方时长）：phase=N 行首尾时间戳差。"""
    logs = sorted(d.glob("task.*.log"))
    if not logs:
        return {}
    spans: dict[str, list[datetime]] = {}
    try:
        with logs[-1].open(encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _TS_RE.match(line)
                if not m:
                    continue
                pm = _PHASE_RE.search(line)
                if not pm:
                    continue
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                span = spans.setdefault(pm.group(1), [ts, ts])
                span[0] = min(span[0], ts)
                span[1] = max(span[1], ts)
    except Exception:
        return {}
    return {
        k: (v[1] - v[0]).total_seconds()
        for k, v in spans.items()
        if (v[1] - v[0]).total_seconds() > 0
    }


def scan_run_dirs() -> list[dict]:
    """扫描 output/ 下每个运行子目录，派生只读历史条目（新→旧）。

    非「运行目录」的游离工作目录（cache、无任何 Phase 产物/检查点的
    子目录）不进列表——converge-20261110 会话实录：根 output/ 下的
    「output」「requirement」目录被当成失败运行展示，点开全是坏链。
    判据：目录内无 Phase* 产物且无 .pipeline_manifest.json = 不是运行。
    """
    out_dir = get_output_dir()
    if not out_dir.is_dir():
        return []
    runs: list[dict] = []
    for d in sorted(out_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir():
            continue
        artifacts = sorted(
            f.name
            for f in d.iterdir()
            if f.is_file() and not f.name.startswith(_LOG_PREFIX) and f.name != _CHECKPOINT
        )
        if not artifacts and not (d / _CHECKPOINT).exists():
            continue
        # 无 task log 的 Phase 产物目录 = 从未真正跑过管道（手工拷贝/半途
        # 搬运的残片，如 output/output、output/requirement）——状态无从
        # 判定，产物引用也是坏链，不进列表
        if not any(f.name.startswith(_LOG_PREFIX) for f in d.iterdir() if f.is_file()):
            continue
        title, digest = _recover_run_identity(d)
        runs.append(
            {
                "name": d.name,
                "title": title,
                "digest": digest,
                "status": "completed" if (d / REPORT_MARKER).exists() else "failed",
                "created_at": datetime.fromtimestamp(
                    d.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
                "artifact_count": len(artifacts),
                "artifacts": artifacts,
                "duration_seconds": _duration_from_task_log(d),
                "phase_durations": _phase_durations_from_task_log(d),
                "current": False,
            }
        )
    return runs


class RunRegistry:
    """单会话运行持有者（无并发运行；POST /api/run 前置校验 is_running）。"""

    def __init__(self) -> None:
        self.session: UiSession | None = None
        self.requirement_text: str = ""
        self.run_name: str = ""
        self.started_at: float = 0.0
        self.finished_at: float | None = None
        # 409 检查与 start 的原子门：并发 POST /api/run 不再可能双 worker
        self._lock = threading.Lock()

    def _make_session(self) -> UiSession:
        return UiSession()  # 测试注入点

    def is_running(self) -> bool:
        return self.session is not None and self.session.is_alive()

    def start(self, requirement_text: str, name: str | None = None) -> str:
        """起 worker（调用方已保证无运行中任务）。返回最终运行名。"""
        final_name = name or derive_run_name(requirement_text)
        out = get_output_dir()
        if (out / final_name).exists():  # 撞历史目录名 → 追加时间戳
            final_name = f"{final_name}_{datetime.now().strftime('%H%M%S')}"
        self.requirement_text = requirement_text
        self.run_name = final_name
        self.started_at = time.time()
        self.finished_at = None
        self.session = self._make_session()
        self.session.start_worker(requirement_text, requirement_name=final_name)
        return final_name

    def start_once(self, requirement_text: str, name: str | None = None) -> str | None:
        """原子地「检查空闲 + 起 worker」——封死 is_running 与 start 之间的
        竞态窗口（并发 POST 双 worker 写同一输出目录，session.py:82 警告场景）。
        已有运行中任务返回 None（调用方翻译为 409），成功返回最终运行名。
        """
        with self._lock:
            if self.is_running():
                return None
            return self.start(requirement_text, name)


# 模块级单例：routes.py / fresh_registry fixture 经 reg.registry 访问
registry = RunRegistry()

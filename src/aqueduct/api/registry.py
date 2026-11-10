"""运行注册表 — 内存 session 持有 + output/ 目录扫描派生历史。

无数据库：运行中状态来自内存（单会话），历史状态从磁盘产物派生。
引擎零改动：这里只是 UiSession（aqueduct.ui.session）的第二个消费者，
与 Gradio app.py 的 holder 模式同构。
"""

from __future__ import annotations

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
        runs.append(
            {
                "name": d.name,
                "status": "completed" if (d / REPORT_MARKER).exists() else "failed",
                "created_at": datetime.fromtimestamp(
                    d.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
                "artifact_count": len(artifacts),
                "artifacts": artifacts,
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

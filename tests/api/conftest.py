"""API 层测试基建：FakeSession 替身 + fresh_registry fixture。

FakeSession 只实现 routes.py 触碰的 UiSession 表面（快照三字段 + submit +
start_worker + is_alive），语义与 src/aqueduct/ui/session.py 对齐：
- submit 陈旧守卫 → 无 pending_confirm 时返回 False
- result 非 None = 终态
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest


@dataclass
class FakeResult:
    success: bool = True
    halted: bool = False
    errors: list[str] = field(default_factory=list)
    degradations: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)  # 与引擎一致：完整路径


@dataclass
class FakeConfirm:
    summary: str = "需求理解摘要"
    questions: list[str] = field(default_factory=list)


class FakeSession:
    def __init__(self) -> None:
        self.current_idx = 0
        self.pending_confirm: FakeConfirm | None = None
        self.result: FakeResult | None = None
        self._alive = True
        self.submitted: list[tuple[str, list[str]]] = []
        self.worker_args: dict = {}

    def is_alive(self) -> bool:
        return self._alive

    def submit(self, action: str, answers: list[str]) -> bool:
        ok = self.pending_confirm is not None
        self.submitted.append((action, answers))
        return ok

    def start_worker(self, text, output_dir=None, resume=False, requirement_name=None):
        self.worker_args = {
            "text": text,
            "output_dir": output_dir,
            "resume": resume,
            "requirement_name": requirement_name,
        }


@pytest.fixture(autouse=True)
def _fake_llm_key(monkeypatch):
    """POST /api/run 与 /resume 要求 ANTHROPIC_AUTH_TOKEN 存在（无 key 返回 422）。

    测试默认注入假 token，避免断言依赖开发者 shell / CI 环境变量；
    专测"缺 key → 422"的用例可在测试体内 monkeypatch.delenv 覆盖。
    """
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-token")


@pytest.fixture
def fake_session() -> FakeSession:
    return FakeSession()


@pytest.fixture
def fresh_registry(monkeypatch, tmp_path):
    """全新 RunRegistry（注入 FakeSession）+ 扫盘目录指向 tmp_path。

    routes.py 通过 `from . import registry as reg` 访问，因此 setattr 模块
    属性即可让端点用到替身（延迟属性访问的收益）。
    """
    from aqueduct.api import registry as reg

    r = reg.RunRegistry()
    monkeypatch.setattr(r, "_make_session", lambda: FakeSession())
    monkeypatch.setattr(reg, "registry", r)
    monkeypatch.setattr(reg, "get_output_dir", lambda: tmp_path)
    return r

"""LLM effort 按任务分档测试（去模板化 P2）。

CLI 后端全局单值 AQUEDUCT_LLM_CLI_EFFORT 与 PERF-8 思考预算同样的病：
重判断任务（design_ddl/sql_gen 健康思考分布 17000~22000）与轻量任务
（summarize/统计）共用一档，只能齐涨齐跌。而 budget_tokens 在大 prompt
下被网关忽略（网关三硬结论），--effort 是唯一服务端限思考通道——
所以按任务分档 effort：AQUEDUCT_LLM_CLI_EFFORT_BY_TASK='{"design_ddl": "high"}'
（JSON），解析链三层——Settings.cli_effort_for（任务覆盖 > 全局回退，
仅认 low/high/max，medium 档网关 400 直接视为未配置）
→ helpers.call_llm 经 chat(effort=...) 传入
→ _chat_cli kwargs 优先、未传回退全局单值（旧路径不变）。
默认空映射 = 零行为变化。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.aqueduct.config.settings import get_settings
from src.aqueduct.engine.nodes.helpers import call_llm
from src.aqueduct.llm.base import LLMMessage, LLMResponse
from src.aqueduct.llm.claude import ClaudeLLM


@pytest.fixture
def fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ============================================================
# 层 1: Settings 解析 —— 任务覆盖 > 全局回退，非法档位过滤
# ============================================================


class TestEffortResolution:
    def test_default_empty_falls_back_to_global(self, fresh_settings, monkeypatch):
        """默认空映射：回退全局单值（零行为变化锚定）。"""
        monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", raising=False)
        monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT", raising=False)
        settings = get_settings()
        assert settings.llm_cli_effort_by_task == {}
        assert settings.cli_effort_for("design_ddl") == ""

    def test_per_task_override_wins_unlisted_falls_back(self, fresh_settings, monkeypatch):
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT", "low")
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", '{"design_ddl": "high"}')
        settings = get_settings()
        assert settings.cli_effort_for("design_ddl") == "high"
        assert settings.cli_effort_for("doc_gen") == "low"

    def test_invalid_effort_value_rejected(self, fresh_settings, monkeypatch):
        """medium 档网关 400（三硬结论）——非法值视为未配置，不透传。"""
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", '{"design_ddl": "medium"}')
        assert get_settings().cli_effort_for("design_ddl") == ""

    def test_case_insensitive(self, fresh_settings, monkeypatch):
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", '{"design_ddl": "HIGH"}')
        assert get_settings().cli_effort_for("design_ddl") == "high"


# ============================================================
# 层 2: helpers.call_llm —— 解析结果传入 chat kwargs
# ============================================================


class _FakeLLM:
    model_id = "fake-model"

    def __init__(self):
        self.chat_kwargs: list[dict] = []

    def chat(self, messages, **kwargs):
        self.chat_kwargs.append(kwargs)
        return LLMResponse(content="正文内容", model="fake-model")


class _FakeRouter:
    def __init__(self, llm: _FakeLLM):
        self._llm = llm

    def route(self, task_type: str):
        return self._llm


class TestCallLlmPassesEffort:
    def test_call_llm_passes_resolved_effort(self, fresh_settings, monkeypatch):
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT", "low")
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", '{"design_ddl": "high"}')

        llm = _FakeLLM()
        state = {"metadata": {"requirement_name": "p2_test"}, "_llm_router": _FakeRouter(llm)}
        with patch("src.aqueduct.engine.nodes.helpers._strip_llm_meta", side_effect=lambda c: c):
            call_llm(state, "design_ddl", "写设计方案")

        assert llm.chat_kwargs
        assert llm.chat_kwargs[0].get("effort") == "high"

    def test_call_llm_empty_effort_omits_kwarg(self, fresh_settings, monkeypatch):
        """未配置任何 effort：不发 kwarg（旧路径零变化）。"""
        monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT", raising=False)
        monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", raising=False)

        llm = _FakeLLM()
        state = {"metadata": {"requirement_name": "p2_test"}, "_llm_router": _FakeRouter(llm)}
        with patch("src.aqueduct.engine.nodes.helpers._strip_llm_meta", side_effect=lambda c: c):
            call_llm(state, "doc_gen", "写文档")

        assert llm.chat_kwargs
        assert "effort" not in llm.chat_kwargs[0]


# ============================================================
# 层 3: _chat_cli —— kwarg 优先，未传回退全局
# ============================================================


def _run_cli_chat(monkeypatch, recorded: dict, *, effort_kwarg=None, global_effort=None) -> None:
    """驱动 _chat_cli 走真解析链，用假 subprocess 捕获命令行参数。"""

    def fake_run(args, **kwargs):
        recorded["args"] = args
        stdout = kwargs["stdout"]
        stdout.write("回复正文")
        return None

    monkeypatch.setenv("AQUEDUCT_LLM_BACKEND", "cli")
    monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT", raising=False)
    monkeypatch.delenv("AQUEDUCT_LLM_CLI_EFFORT_BY_TASK", raising=False)
    if global_effort:
        monkeypatch.setenv("AQUEDUCT_LLM_CLI_EFFORT", global_effort)
    get_settings.cache_clear()

    llm = ClaudeLLM(model_id="claude-sonnet-4-6-20250514")
    llm._backend = "cli"
    llm._claude_cli_path = "fake-claude"

    kwargs: dict = {"max_tokens": 1024}
    if effort_kwarg is not None:
        kwargs["effort"] = effort_kwarg
    with patch("src.aqueduct.llm.claude.subprocess.run", side_effect=fake_run):
        llm.chat([LLMMessage(role="user", content="t")], **kwargs)


class TestCliAppliesEffort:
    def test_kwarg_effort_appended(self, fresh_settings, monkeypatch):
        recorded: dict = {}
        _run_cli_chat(monkeypatch, recorded, effort_kwarg="high")

        args = recorded["args"]
        assert "--effort" in args
        assert args[args.index("--effort") + 1] == "high"

    def test_no_kwarg_falls_back_to_global(self, fresh_settings, monkeypatch):
        recorded: dict = {}
        _run_cli_chat(monkeypatch, recorded, global_effort="low")

        args = recorded["args"]
        assert args[args.index("--effort") + 1] == "low"

    def test_neither_configured_no_param(self, fresh_settings, monkeypatch):
        """全局与 kwarg 均未配置：不下发 --effort（官方 CLI 默认行为）。"""
        recorded: dict = {}
        _run_cli_chat(monkeypatch, recorded)

        assert "--effort" not in recorded["args"]

    def test_kwarg_beats_global(self, fresh_settings, monkeypatch):
        recorded: dict = {}
        _run_cli_chat(monkeypatch, recorded, effort_kwarg="max", global_effort="low")

        args = recorded["args"]
        assert args[args.index("--effort") + 1] == "max"

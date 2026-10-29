"""端点契约测试：409 重复提交 / 422 缺 key / 列表合并 / 快照语义。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aqueduct.api.main import create_app


@pytest.fixture
def client(fresh_registry):
    return TestClient(create_app())


def _start(r, text="# 需求X\n正文"):
    return r.start(text)


def test_list_merges_live_run_over_history(client, fresh_registry, tmp_path):
    r = fresh_registry
    _start(r)
    # start() 撞已有目录名会追加时间戳，因此"同名"唯一现实场景是 live 运行
    # 自己的输出目录在运行中途被扫盘看到（worker 边跑边写产物）
    (tmp_path / "需求X").mkdir()
    (tmp_path / "需求X" / "Phase1-需求理解摘要.md").write_text("x", encoding="utf-8")
    resp = client.get("/api/runs")
    assert resp.status_code == 200
    items = resp.json()
    live = [i for i in items if i["current"]]
    assert len(live) == 1 and live[0]["name"] == "需求X"
    assert live[0]["status"] == "running"


def test_list_idle_only_history(client, fresh_registry, tmp_path):
    (tmp_path / "old_run").mkdir()
    (tmp_path / "old_run" / "Phase6-交付总报告.md").write_text("x", encoding="utf-8")
    resp = client.get("/api/runs")
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["status"] == "completed" and items[0]["current"] is False


def test_create_run_201(client, fresh_registry):
    r = fresh_registry
    resp = client.post("/api/run", json={"requirement": "# 需求X\n正文"})
    assert resp.status_code == 201
    assert resp.json()["name"] == "需求X"
    assert r.session.worker_args["requirement_name"] == "需求X"


def test_create_run_409_when_running(client, fresh_registry):
    _start(fresh_registry)
    resp = client.post("/api/run", json={"requirement": "# 另一个"})
    assert resp.status_code == 409


def test_create_run_422_no_llm_key(client, fresh_registry, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    resp = client.post("/api/run", json={"requirement": "# 需求X"})
    assert resp.status_code == 422
    assert "ANTHROPIC_AUTH_TOKEN" in resp.json()["detail"]


def test_create_run_422_empty_body(client):
    resp = client.post("/api/run", json={"requirement": ""})
    assert resp.status_code == 422

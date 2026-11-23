"""端点契约测试：409 重复提交 / 422 缺 key / 列表合并 / 快照语义。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aqueduct.api.main import create_app
from tests.api.conftest import FakeConfirm, FakeResult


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
    assert len(items) == 1  # 同名历史条目被 live 替换而非并存
    assert live[0]["status"] == "running"


def test_list_idle_only_history(client, fresh_registry, tmp_path):
    (tmp_path / "old_run").mkdir()
    (tmp_path / "old_run" / "Phase6-交付总报告.md").write_text("x", encoding="utf-8")
    # 扫盘判据：有产物还需有 task log 才算运行目录（registry 扫盘契约）
    (tmp_path / "old_run" / "task.2026-10-28.log").write_text("log", encoding="utf-8")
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


def test_current_idle(client, fresh_registry):
    body = client.get("/api/runs/current").json()
    assert body == {
        "exists": False,
        "name": "",
        "status": "idle",
        "idx": 0,
        "duration_seconds": None,
        "requirement": "",
        "confirm": None,
        "result": None,
    }


def test_current_waiting_confirm(client, fresh_registry):
    r = fresh_registry
    _start(r)
    r.session.pending_confirm = FakeConfirm(summary="摘要", questions=["Q1", "Q2"])
    body = client.get("/api/runs/current").json()
    assert body["status"] == "waiting_confirm"
    assert body["name"] == "需求X"
    assert body["confirm"] == {"summary": "摘要", "questions": ["Q1", "Q2"]}
    assert body["requirement"] == "# 需求X\n正文"
    assert body["duration_seconds"] is not None


def test_current_done_freezes_duration(client, fresh_registry):
    r = fresh_registry
    _start(r)
    r.session._alive = False
    r.session.result = FakeResult(artifacts=["E:/x/output/需求X/Phase3-表结构.sql"])
    body = client.get("/api/runs/current").json()
    assert body["status"] == "done"
    assert body["result"]["artifacts"] == ["Phase3-表结构.sql"]
    d1 = body["duration_seconds"]
    body2 = client.get("/api/runs/current").json()
    assert body2["duration_seconds"] == d1  # finished_at 已冻结


def test_current_dead_without_result_synthesizes_error(client, fresh_registry):
    r = fresh_registry
    _start(r)
    r.session._alive = False
    body = client.get("/api/runs/current").json()
    assert body["status"] == "failed"
    assert "未落终态" in body["result"]["errors"][0]


def test_confirm_continue_with_answers(client, fresh_registry):
    r = fresh_registry
    _start(r)
    r.session.pending_confirm = FakeConfirm(questions=["Q1"])
    resp = client.post("/api/confirm", json={"action": "continue", "answers": ["答1"]})
    assert resp.json() == {"accepted": True}
    assert r.session.submitted == [("continue", ["答1"])]


def test_confirm_skip_maps_to_empty_continue(client, fresh_registry):
    """skip = 与 600s 超时降级同一引擎语义（空答案继续）。"""
    r = fresh_registry
    _start(r)
    r.session.pending_confirm = FakeConfirm(questions=["Q1"])
    client.post("/api/confirm", json={"action": "skip", "answers": []})
    assert r.session.submitted == [("continue", [])]


def test_confirm_stale_guard(client, fresh_registry):
    """无待答请求 → accepted=False（陈旧提交丢弃）。"""
    r = fresh_registry
    _start(r)
    resp = client.post("/api/confirm", json={"action": "continue", "answers": []})
    assert resp.json() == {"accepted": False}


def test_confirm_invalid_action(client):
    resp = client.post("/api/confirm", json={"action": "explode", "answers": []})
    assert resp.status_code == 422


def test_artifact_read_ok(client, fresh_registry, tmp_path):
    d = tmp_path / "run1"
    d.mkdir()
    (d / "Phase3-表结构.sql").write_text("CREATE TABLE t(x INT);", encoding="utf-8")
    resp = client.get("/api/runs/run1/artifacts/Phase3-表结构.sql")
    assert resp.status_code == 200
    assert "CREATE TABLE" in resp.text


def test_artifact_path_traversal_blocked(client, fresh_registry, tmp_path):
    # 必须先建 run1 目录：否则 _safe_run_dir 的 run 级检查先 404，
    # 文件级穿越防护（target.is_relative_to）得不到覆盖
    (tmp_path / "run1").mkdir()
    # .. 必须百分号编码：httpx 测试客户端会做点段归一化，裸 .. 到不了端点
    # （归一化后路由不匹配 → 命中 SPA 回落返回 200，防护逻辑根本没被执行）
    resp = client.get("/api/runs/run1/artifacts/%2e%2e/%2e%2e/pyproject.toml")
    assert resp.status_code == 404
    assert "artifact not found" in resp.json()["detail"]  # 文件级 404，非 run 级


def test_artifact_missing(client, fresh_registry, tmp_path):
    (tmp_path / "run1").mkdir()
    resp = client.get("/api/runs/run1/artifacts/nope.sql")
    assert resp.status_code == 404


def test_lineage_from_sql(client, fresh_registry, tmp_path):
    d = tmp_path / "run1"
    d.mkdir()
    (d / "Phase4-run1.sql").write_text(
        "INSERT OVERWRITE TABLE dw.target\nSELECT a.uid AS user_id, b.amt AS total_amt\n"
        "FROM ods.orders a JOIN ods.pay b ON a.uid=b.uid;",
        encoding="utf-8",
    )
    resp = client.get("/api/runs/run1/lineage")
    assert resp.status_code == 200
    body = resp.json()
    assert body["target_table"]
    assert body["field_lineage"]  # 解析出字段映射


def test_lineage_404_without_sql(client, fresh_registry, tmp_path):
    (tmp_path / "run2").mkdir()
    resp = client.get("/api/runs/run2/lineage")
    assert resp.status_code == 404


def test_logs_tail_returns_last_lines(client, fresh_registry, tmp_path):
    """/api/runs/{name}/logs：tail 模式读取 task log，前端实时日志面板数据源。

    converge-20261110 会话实录：原型有彩色日志面板，实施计划 Task 13
    草案将其砍掉——按原型补回。tail=N 默认 200 行，日志缺失 404。
    """
    _ = fresh_registry  # fixture：隔离 output 目录（tmp_path 注入）
    run_dir = tmp_path / "需求X"
    run_dir.mkdir()
    log = run_dir / "task.2026-11-10.log"
    log.write_text(
        "\n".join(f"2026-11-10 11:00:{i:02d} [INFO] line{i}" for i in range(300)),
        encoding="utf-8",
    )

    client = TestClient(create_app())
    resp = client.get("/api/runs/需求X/logs", params={"tail": 50})
    assert resp.status_code == 200
    lines = resp.json()["lines"]
    assert len(lines) == 50
    assert lines[-1].endswith("line299")

    resp404 = client.get("/api/runs/不存在的运行/logs")
    assert resp404.status_code == 404


def test_current_running_has_null_result(client, fresh_registry):
    """运行中 / 等待确认：result 必须为 null，前端据此渲染 checklist。

    2026-11-16 实录：current 端点无条件返回合成 RunResult（"任务线程已退出"），
    前端 `live && !live.result` 永远为假 → step checklist 不显示，且运行中
    误报"线程已退出"错误横幅。
    """
    r = fresh_registry
    _start(r)
    r.session._alive = True
    body = client.get("/api/runs/current").json()
    assert body["status"] == "running"
    assert body["result"] is None


def test_current_waiting_confirm_has_null_result(client, fresh_registry):
    r = fresh_registry
    _start(r)
    r.session.pending_confirm = FakeConfirm(questions=["Q1"])
    body = client.get("/api/runs/current").json()
    assert body["status"] == "waiting_confirm"
    assert body["result"] is None
    assert body["confirm"]["questions"] == ["Q1"]


def test_list_live_run_derives_artifacts_from_disk(client, fresh_registry, tmp_path):
    """运行中条目的产物清单从盘上实时派生——checklist 证据来源。"""
    r = fresh_registry
    name = _start(r)
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "Phase1-需求理解摘要.md").write_text("x", encoding="utf-8")
    (run_dir / "Phase2-设计方案.md").write_text("x", encoding="utf-8")
    (run_dir / "task.2026-11-16.log").write_text("log", encoding="utf-8")

    live = next(i for i in client.get("/api/runs").json() if i["current"])
    assert live["artifacts"] == ["Phase1-需求理解摘要.md", "Phase2-设计方案.md"]
    assert live["artifact_count"] == 2


def test_list_live_run_derives_durations(client, fresh_registry, tmp_path):
    """live 条目同样带耗时/阶段耗时（从盘上 task log 推导）——步骤条时长显示。

    2026-11-16 实录：scan_run_dirs 有 duration/phase_durations，但 live
    条目分支没带这两个字段 → 运行详情页步骤条时长恒为空。
    """
    r = fresh_registry
    name = _start(r)
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "task.2026-11-16.log").write_text(
        "2026-11-16 14:57:34 [INFO] x: [task=t, phase=1] start\n"
        "2026-11-16 14:58:40 [INFO] x: [task=t, phase=1] done\n",
        encoding="utf-8",
    )

    live = next(i for i in client.get("/api/runs").json() if i["current"])
    assert live["duration_seconds"] == 66.0
    assert live["phase_durations"] == {"1": 66.0}


def test_artifact_put_updates_file(client, fresh_registry, tmp_path):
    """可编辑保存：PUT 交付物（限 run 目录内，防穿越）。"""
    r = fresh_registry
    name = _start(r)
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "Phase1-需求理解摘要.md").write_text("旧内容", encoding="utf-8")

    resp = client.put(
        f"/api/runs/{name}/artifacts/Phase1-需求理解摘要.md",
        content="# 新内容".encode(),
        headers={"Content-Type": "text/markdown"},
    )
    assert resp.status_code == 200
    assert (run_dir / "Phase1-需求理解摘要.md").read_text(encoding="utf-8") == "# 新内容"

    # 防穿越：路径含 .. 规范化后逃出 run 目录 → 404（测试客户端会拒绝
    # 含 .. 的原始路径，故直接对 _safe_run_dir 层断言）
    from fastapi import HTTPException

    from aqueduct.api.routes import _safe_run_dir

    with pytest.raises(HTTPException) as exc:
        _safe_run_dir("../outside")
    assert exc.value.status_code == 404


def test_unknown_api_path_returns_404_json_not_spa(client):
    """未知 /api/* 路径必须 404，不得回落 SPA index.html。

    2026-11-23 知识库防穿越测试实录：SPA catch-all 把未匹配的 /api/* 路径
    全部回 index.html（200 HTML）——404 被伪装成 200，测试与前端排障双重
    误导（防穿越断言拿到的是 index.html 而非 404）。
    """
    r = client.get("/api/definitely_not_an_endpoint")
    assert r.status_code == 404
    assert "text/html" not in r.headers.get("content-type", "")

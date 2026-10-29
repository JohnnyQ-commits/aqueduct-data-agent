"""SSE 契约：变更才推事件（快照 diff）；终态单事件后关流。

注：idle/diff 两测用真实 uvicorn 服务器——starlette TestClient 的
receive() 在响应完成前不返回 http.disconnect，无法表达"客户端中途断开"，
无限流会在 with 退出时挂死（1.8.0 实测）。终态两测流由服务端关闭，
TestClient 可直接覆盖。
"""

from __future__ import annotations

import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from aqueduct.api.main import create_app

from .conftest import FakeResult, FakeSession


@pytest.fixture
def client(fresh_registry):
    return TestClient(create_app())


@pytest.fixture
def live_client(fresh_registry):
    """真实 uvicorn 服务器上的 httpx 客户端（支持客户端中途断开 SSE 流）。"""
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn 10s 内未就绪"
    port = server.servers[0].sockets[0].getsockname()[1]
    yield httpx.Client(base_url=f"http://127.0.0.1:{port}")
    server.should_exit = True
    thread.join(timeout=5)


def _attach(r) -> FakeSession:
    """把一个可控 FakeSession 挂到 registry 上。"""
    s = FakeSession()
    r.session = s
    r.started_at = time.time()
    return s


def _data_lines(client) -> list[str]:
    with client.stream("GET", "/api/events") as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        return [line for line in resp.iter_lines() if line.startswith("data: ")]


def test_sse_idle_first_event(live_client, fresh_registry):
    """无 session → 首条 idle 事件可读（流保持，由客户端断开结束）。"""
    with live_client.stream("GET", "/api/events") as resp:
        first = next(resp.iter_lines())
    assert first.startswith("data: ")
    assert '"status": "idle"' in first


def test_sse_terminal_single_event_then_close(client, fresh_registry):
    r = fresh_registry
    s = _attach(r)
    s.result = FakeResult(success=True, artifacts=["E:/x/Phase3-表结构.sql"])
    s._alive = False
    lines = _data_lines(client)
    assert len(lines) == 1
    assert '"status": "done"' in lines[0]
    assert "Phase3-表结构.sql" in lines[0]


def test_sse_pushes_on_change(live_client, fresh_registry):
    """idx 变化 → 恰好多推一条（diff 推送而非周期广播）。"""
    r = fresh_registry
    s = _attach(r)

    with live_client.stream("GET", "/api/events") as resp:
        stream = resp.iter_lines()
        events = [next(stream)]  # 首条 running

        def bump():
            time.sleep(1.2)
            s.current_idx = 1

        t = threading.Thread(target=bump)
        t.start()
        while len(events) < 2:  # 客户端断流前收到的全部事件
            line = next(stream)
            if line.startswith("data: "):
                events.append(line)
        t.join()
        assert '"idx": 0' in events[0]
        assert '"idx": 1' in events[1]
    assert len(events) == 2


def test_sse_dead_without_result_terminal_error(client, fresh_registry):
    """防御兜底：worker 死未落终态 → 合成错误事件并关流。"""
    r = fresh_registry
    s = _attach(r)
    s._alive = False
    lines = _data_lines(client)
    assert len(lines) == 1
    assert '"status": "failed"' in lines[0]

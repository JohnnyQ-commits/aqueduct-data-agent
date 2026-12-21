"""知识库 API 契约测试：双目录合并/计数解析/防穿越/来源优先级。

设计文档：docs/superpowers/specs/2026-11-16-knowledge-page-design.md
目录语义（与 settings/report.py 一致）：
- knowledge_dir = knowledge/domains（sample，git 跟踪）
- dynamic_knowledge_dir = internal/knowledge，其 domains/ 子目录为 run 域集合
"""

from __future__ import annotations

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from aqueduct.api.main import create_app


@pytest.fixture
def kb_client(monkeypatch, tmp_path):
    """双知识目录钉到 tmp_path：sample = tmp/knowledge/domains，run = tmp/internal/knowledge/domains。"""
    from aqueduct.config.settings import get_settings

    st = get_settings()
    sample_dir = tmp_path / "knowledge" / "domains"
    run_dir = tmp_path / "internal" / "knowledge" / "domains"
    sample_dir.mkdir(parents=True)
    run_dir.mkdir(parents=True)
    monkeypatch.setattr(st, "knowledge_dir", sample_dir, raising=False)
    monkeypatch.setattr(st, "dynamic_knowledge_dir", run_dir.parent, raising=False)
    # referenced_by_runs 读 settings.output_dir（默认仓库根 output/）——钉到 tmp，
    # 避免依赖运行环境是否恰好存在 output/<域ID> 目录（CI 干净环境必失败）。
    monkeypatch.setattr(st, "output_dir", tmp_path / "output", raising=False)
    client = TestClient(create_app())
    return client, sample_dir, run_dir, tmp_path


def _mk_domain(root, domain_id, *, name=None, entities=1, metrics=1, rules=1, mtime=None):
    d = root / domain_id
    d.mkdir(parents=True, exist_ok=True)
    data = {
        "domain_id": domain_id,
        "name": name or domain_id,
        "version": "1.0.0",
        "entities": {f"E{i}": {} for i in range(entities)},
        "metrics": {f"M{i}": {} for i in range(metrics)},
        "business_rules": [f"rule{i}" for i in range(rules)],
    }
    (d / "domain.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if mtime is not None:
        os.utime(d / "domain.json", (mtime, mtime))
    return d


class TestKnowledgeList:
    def test_list_merges_both_dirs(self, kb_client):
        client, sample, run, _ = kb_client
        _mk_domain(sample, "ecommerce_order", name="电商订单分析")
        _mk_domain(run, "网点每日收派件汇总", name="网点每日收派件汇总")
        items = client.get("/api/knowledge").json()
        assert len(items) == 2
        src = {i["id"]: i["source"] for i in items}
        assert src["ecommerce_order"] == "sample"
        assert src["网点每日收派件汇总"] == "run"

    def test_same_id_sample_wins(self, kb_client):
        client, sample, run, _ = kb_client
        _mk_domain(sample, "dup")
        _mk_domain(run, "dup")
        items = client.get("/api/knowledge").json()
        assert len(items) == 1
        assert items[0]["source"] == "sample"

    def test_count_fields_dict_and_list(self, kb_client):
        client, sample, _, _ = kb_client
        _mk_domain(sample, "d1", entities=3, metrics=2, rules=5)
        item = client.get("/api/knowledge").json()[0]
        assert item["entity_count"] == 3
        assert item["metric_count"] == 2
        assert item["rule_count"] == 5

    def test_unparsable_json_skipped(self, kb_client):
        client, sample, _, _ = kb_client
        bad = sample / "broken"
        bad.mkdir()
        (bad / "domain.json").write_text("{invalid", encoding="utf-8")
        _mk_domain(sample, "good")
        items = client.get("/api/knowledge").json()
        assert [i["id"] for i in items] == ["good"]

    def test_missing_dynamic_dir(self, monkeypatch, tmp_path):
        from aqueduct.config.settings import get_settings

        st = get_settings()
        sample_dir = tmp_path / "knowledge" / "domains"
        _mk_domain(sample_dir, "ecommerce_order")
        monkeypatch.setattr(st, "knowledge_dir", sample_dir, raising=False)
        monkeypatch.setattr(st, "dynamic_knowledge_dir", tmp_path / "nope", raising=False)
        items = TestClient(create_app()).get("/api/knowledge").json()
        assert len(items) == 1

    def test_sorted_mtime_desc(self, kb_client):
        client, sample, _, _ = kb_client
        now = time.time()
        _mk_domain(sample, "old", mtime=now - 1000)
        _mk_domain(sample, "new", mtime=now)
        ids = [i["id"] for i in client.get("/api/knowledge").json()]
        assert ids == ["new", "old"]


class TestKnowledgeDetail:
    def test_detail_returns_full_json(self, kb_client, tmp_path):
        client, _, run, _ = kb_client
        _mk_domain(run, "网点每日收派件汇总")
        r = client.get("/api/knowledge/网点每日收派件汇总")
        assert r.status_code == 200
        body = r.json()
        assert body["name"] == "网点每日收派件汇总"
        assert body["semantic_md_available"] is False
        # 2026-11-23 实录：详情漏 updated_at（列表有），前端「更新于」渲染 NaN 空白
        assert body["updated_at"]

    def test_detail_traversal_404(self, kb_client):
        client, _, _, _ = kb_client
        for bad in ["..", "..%2F..%2F..", "a/b", "a\\b"]:
            assert client.get(f"/api/knowledge/{bad}").status_code == 404

    def test_detail_unknown_id_404(self, kb_client):
        client, _, _, _ = kb_client
        assert client.get("/api/knowledge/nope").status_code == 404

    def test_referenced_by_runs(self, kb_client, tmp_path):
        from aqueduct.api import registry as reg

        _ = reg.get_settings
        client, _, run, _ = kb_client
        _mk_domain(run, "网点每日收派件汇总")
        # output/ 下建同名 run 目录
        out = tmp_path / "output"
        (out / "网点每日收派件汇总").mkdir(parents=True)
        r = client.get("/api/knowledge/网点每日收派件汇总")
        assert r.json()["referenced_by_runs"] == ["网点每日收派件汇总"]


class TestKnowledgeSemanticMd:
    def test_semantic_md_returns_text(self, kb_client):
        client, _, run, _ = kb_client
        d = _mk_domain(run, "withmd")
        (d / "semantic-model.md").write_text("# ER 图\n```mermaid\ngraph LR\n```", encoding="utf-8")
        r = client.get("/api/knowledge/withmd/semantic-model.md")
        assert r.status_code == 200
        assert "text/markdown" in r.headers["content-type"]
        assert "graph LR" in r.text

    def test_semantic_md_missing_404(self, kb_client):
        client, _, run, _ = kb_client
        _mk_domain(run, "nomd")
        assert client.get("/api/knowledge/nomd/semantic-model.md").status_code == 404

    def test_has_er_flag(self, kb_client):
        client, _, run, _ = kb_client
        d = _mk_domain(run, "withmd")
        (d / "semantic-model.md").write_text("```mermaid\ngraph LR\n```", encoding="utf-8")
        items = {i["id"]: i for i in client.get("/api/knowledge").json()}
        assert items["withmd"]["has_er"] is True

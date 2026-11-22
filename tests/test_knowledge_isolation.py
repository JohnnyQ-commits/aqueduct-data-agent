"""知识库写入隔离测试（套件泄漏写真实 internal/knowledge 的回归钉）。

缺陷实录（2026-09-11 发现）：report.py 的 ``_update_domain_json`` /
``_regenerate_semantic_docs`` 硬编码 ``project_root/internal/knowledge/domains``，
而 node_report 无条件执行两者——任何带 DDL/SQL 的测试都会把实体/指标合并进
真实内部知识库并重写全部 semantic-model.md。实锤痕迹：

- ``internal/knowledge/domains/kn_spec_test/``（2026-09-09 14:27 创建）——
  域名即 tests/test_knowledge_speculative.py 的 requirement_name，纯测试泄漏产物
- ``order_refund_iterative/semantic-model.md`` 在一次全量跑测窗口内被重写
  （mtime 19:53:34 恰在 pytest 运行区间），召回语料漂移 → recall Top-K 翻转 →
  ``test_memory.py::test_recall_populates_domain_context`` 环境性失败

修复两层：
1. 两个写点改走 ``settings.dynamic_knowledge_dir``（生产默认解析路径不变，
   仍为 internal/knowledge/domains——零行为变化，但变为可重定向）
2. conftest autouse fixture 把 dynamic_knowledge_dir 重定向到 tmp_path
   （测试永不写真库，兜底未来新写点）
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.aqueduct.engine.nodes.report import _update_domain_json

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_REAL_DOMAINS = _PROJECT_ROOT / "internal" / "knowledge" / "domains"

_DDL = (
    "CREATE TABLE IF NOT EXISTS dw_demo.isolation_probe (\n"
    "    order_id STRING COMMENT '订单ID',\n"
    "    amount DECIMAL(18,2) COMMENT '金额'\n"
    ") COMMENT '隔离探针表';\n"
)


def _redirect_dynamic_dir(monkeypatch, tmp_path) -> Path:
    """把 settings.dynamic_knowledge_dir 钉到 tmp（与 conftest autouse 同语义）。"""
    from src.aqueduct.config.settings import get_settings

    fake_dynamic = tmp_path / "dynamic_knowledge"
    monkeypatch.setattr(get_settings(), "dynamic_knowledge_dir", fake_dynamic, raising=False)
    return fake_dynamic


def _make_state() -> dict:
    return {
        "requirement": "隔离探针需求",
        "mode": "dev",
        "metadata": {"requirement_name": "isolation_probe"},
        "errors": [],
        "artifacts": [],
        "ddl_content": _DDL,
        "sql_content": "",
    }


class TestUpdateDomainJsonIsolation:
    """_update_domain_json 写点必须走 settings.dynamic_knowledge_dir。"""

    def test_writes_under_redirected_dynamic_dir(self, monkeypatch, tmp_path):

        fake_dynamic = _redirect_dynamic_dir(monkeypatch, tmp_path)
        state = _make_state()

        _update_domain_json(state)

        assert (fake_dynamic / "domains" / "isolation_probe" / "domain.json").is_file()

    def test_never_creates_domain_in_real_knowledge(self, monkeypatch, tmp_path):

        _redirect_dynamic_dir(monkeypatch, tmp_path)
        state = _make_state()

        _update_domain_json(state)

        assert not (_REAL_DOMAINS / "isolation_probe").exists()


class TestRegenerateSemanticDocsIsolation:
    """_regenerate_semantic_docs 写点必须走 settings.dynamic_knowledge_dir，
    且真实知识库语义文档一个字节都不能动（19:53 重写事故的回归钉）。"""

    def test_writes_semantic_doc_under_redirected_dir(self, monkeypatch, tmp_path):
        from src.aqueduct.engine.nodes.report import (
            _regenerate_semantic_docs,
        )

        fake_dynamic = _redirect_dynamic_dir(monkeypatch, tmp_path)
        state = _make_state()
        _update_domain_json(state)

        _regenerate_semantic_docs(state)

        assert (fake_dynamic / "domains" / "isolation_probe" / "semantic-model.md").is_file()

    def test_real_semantic_doc_untouched(self, monkeypatch, tmp_path):
        sentinel = _REAL_DOMAINS / "order_refund_iterative" / "semantic-model.md"
        if not sentinel.is_file():
            pytest.skip("本机无 order_refund_iterative 域（开源环境），跳过真库哨兵检查")
        before = sentinel.read_bytes()

        from src.aqueduct.engine.nodes.report import (
            _regenerate_semantic_docs,
        )

        _redirect_dynamic_dir(monkeypatch, tmp_path)
        state = _make_state()
        _update_domain_json(state)
        _regenerate_semantic_docs(state)

        assert sentinel.read_bytes() == before


class TestDomainMergeOnWrite:
    """知识沉淀域合并（P1 架构升级第一刀，TODO 672）：写入前归属既有域。

    病根实录：domain_id 取需求名 → 迭代/复跑/同语义需求各建碎片域
    （人员管理×2 实证）——「沉淀→召回→复用」断在沉淀端。修法：写入前
    用 MemoryStore.match_domain 以需求文本做语义匹配，命中既有域（≥0.3
    阈值）即合并进该域（merge_domain_updates 只增不覆盖 + version 递增），
    不新建碎片域；显式指定 state["domain_id"] 仍最高优先（change-management
    等调用方依赖）。
    """

    @staticmethod
    def _state(req_name: str, requirement: str) -> dict:
        return {
            "requirement": requirement,
            "mode": "dev",
            "metadata": {"requirement_name": req_name},
            "errors": [],
            "artifacts": [],
        }

    @staticmethod
    def _seed_domain(tmp_path: Path, domain_id: str, name: str) -> None:
        import json

        d = tmp_path / "domains" / domain_id  # impl 传 dynamic_dir/"domains"，seed 对齐
        d.mkdir(parents=True)
        # 实体/属性丰度模拟真实域（match_domain 按关键词打分阈值 0.3，
        # 单实体薄域分数不够——真实域多实体多属性天然过阈值）
        (d / "domain.json").write_text(
            json.dumps(
                {
                    "domain_id": domain_id,
                    "name": name,
                    "version": "1.0.0",
                    "description": f"{name}域：员工标签、员工信息、员工工号管理",
                    "entities": {
                        "emp": {
                            "primary_key": "emp_code",
                            "description": "员工信息表，含员工工号 emp_code",
                            "attributes": [
                                {"name": "emp_code", "type": "string", "description": "员工工号"},
                                {"name": "emp_name", "type": "string", "description": "员工姓名"},
                                {"name": "emp_tag", "type": "string", "description": "员工标签"},
                            ],
                        },
                        "emp_label": {
                            "primary_key": "emp_code",
                            "description": "员工标签表，标签编码与生效状态",
                            "attributes": [
                                {"name": "tag_coding", "type": "string", "description": "标签编码"},
                                {"name": "tag_status", "type": "string", "description": "标签状态"},
                            ],
                        },
                    },
                    "relationships": [],
                    "metrics": {},
                    "filter_rules": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def test_similar_requirement_merges_into_existing_domain(self, tmp_path, monkeypatch):
        """同语义需求（含既有域名关键词）→ 合并进既有域，不新建碎片域。"""

        # 既有域：员工管理（name 含"员工管理"）
        self._seed_domain(tmp_path, "emp_manage", "员工管理")
        monkeypatch.setattr(
            "src.aqueduct.config.settings.get_settings",
            lambda: type(
                "S", (), {"dynamic_knowledge_dir": tmp_path, "knowledge_dir": tmp_path / "static"}
            )(),
        )
        # 新需求提到"员工管理"→ match_domain 命中既有域
        state = self._state("员工管理-新增标签", "员工管理模块新增两类员工标签，涉及 emp_code 关联")
        state["ddl_content"] = (
            "create table dm.new_tag (\n"
            "    emp_code string comment '工号',\n"
            "    is_new_tag bigint comment '新标签'\n"
            ")\n"
            "comment '员工新标签'\n"
            "partitioned by (inc_day string)\n"
            "stored as parquet;"
        )
        _update_domain_json(state)

        domains = [d.name for d in (tmp_path / "domains").iterdir() if d.is_dir()]
        assert "emp_manage" in domains
        # 不新建以需求名命名的碎片域
        assert not any("新增标签" in d or d == "员工管理-新增标签" for d in domains), (
            f"碎片域被创建: {domains}"
        )
        # 合并生效：既有域吸收新实体 + version 递增
        import json

        merged = json.loads(
            (tmp_path / "domains" / "emp_manage" / "domain.json").read_text(encoding="utf-8")
        )
        assert any("tag" in k.lower() for k in merged["entities"]), "新实体并入既有域"
        assert merged["version"] != "1.0.0", "version 递增"

    def test_no_match_creates_new_domain(self, tmp_path, monkeypatch):
        """语义不匹配（阈值以下）→ 保留新建行为（真新需求）。"""

        self._seed_domain(tmp_path, "emp_manage", "员工管理")
        monkeypatch.setattr(
            "src.aqueduct.config.settings.get_settings",
            lambda: type(
                "S", (), {"dynamic_knowledge_dir": tmp_path, "knowledge_dir": tmp_path / "static"}
            )(),
        )
        # 需求与员工管理完全无关（无任何共享关键词，召回低于 0.3）
        state = self._state("库存周转分析", "仓库库存周转天数与缺货预警分析")
        state["ddl_content"] = (
            "create table dm.inv_turnover (\n"
            "    warehouse_id string comment '仓',\n"
            "    turnover_days decimal(10,2) comment '周转天数'\n"
            ")\n"
            "partitioned by (inc_day string)\n"
            "stored as parquet;"
        )
        _update_domain_json(state)

        domains = sorted(d.name for d in (tmp_path / "domains").iterdir() if d.is_dir())
        assert "emp_manage" in domains, "既有域不动"
        assert any("库存" in d for d in domains), "真新需求照常建域"

    def test_explicit_domain_id_wins_over_match(self, tmp_path, monkeypatch):
        """显式指定 state["domain_id"] → 跳过语义归属（调用方权威优先）。"""

        self._seed_domain(tmp_path, "emp_manage", "员工管理")
        monkeypatch.setattr(
            "src.aqueduct.config.settings.get_settings",
            lambda: type(
                "S", (), {"dynamic_knowledge_dir": tmp_path, "knowledge_dir": tmp_path / "static"}
            )(),
        )
        state = self._state("某需求", "员工管理相关需求")
        state["domain_id"] = "custom_domain"
        state["ddl_content"] = (
            "create table dm.x (emp_code string comment '工号')\n"
            "partitioned by (inc_day string)\n"
            "stored as parquet;"
        )
        _update_domain_json(state)

        domains = [d.name for d in (tmp_path / "domains").iterdir() if d.is_dir()]
        assert "custom_domain" in domains, "显式 domain_id 优先于语义匹配"
        merged = json.loads(
            (tmp_path / "domains" / "emp_manage" / "domain.json").read_text(encoding="utf-8")
        )
        assert merged["version"] == "1.0.0", "既有域未被语义匹配误改"

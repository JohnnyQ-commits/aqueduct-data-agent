"""build_checkpoint 脚本测试——从 output/ 产物重建 checkpoint 并续跑。

run12 救活实录（2026-10-27）：外接 SQL 跨全新 run 有结构性缺陷（每轮
DDL/设计 LLM 重生成 → 对齐门禁误杀、修复循环把 SQL 改成乱麻），正确
姿势=从上一轮产物手工重建 state 注入 checkpoint，dev(resume=True) 跳过
已完成前缀——DDL 天然对齐。本脚本把该手工模式沉淀为可复用工具。

重建映射（产物文件 → state 键，与 checkpoint 产物判据键一致）：
- Phase1-需求理解摘要.md → requirement_summary
- Phase2-设计方案.md → design_scheme
- Phase3-表结构.sql → ddl_content（target_table 从 CREATE TABLE 解析）
- Phase4-<name>.sql 规范名（剔除 _fixN/_selffixN 审计副本）→ sql_content
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from src.aqueduct.utils.change_analyzer import MANIFEST_FILENAME, ChangeAnalyzer

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_checkpoint.py"
_spec = importlib.util.spec_from_file_location("build_checkpoint", _SCRIPT)
bc = importlib.util.module_from_spec(_spec)
sys.modules["build_checkpoint"] = bc
_spec.loader.exec_module(bc)

REQ_TEXT = "# 需求：网点每日收派件汇总\n\n统计各网点收派件量。"


def _make_artifacts(out: Path, name: str = "demo_req") -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "Phase1-需求理解摘要.md").write_text(
        "# 需求理解摘要：网点每日收派件汇总\n\n目标表见设计方案。", encoding="utf-8"
    )
    (out / "Phase2-设计方案.md").write_text(
        "## 取数逻辑\n\n- 数据来源：dwd 明细表。", encoding="utf-8"
    )
    (out / "Phase3-表结构.sql").write_text(
        "CREATE TABLE IF NOT EXISTS dm_x.dws_demo_daily_di (\n    dept_code string\n);",
        encoding="utf-8",
    )
    (out / f"Phase4-{name}.sql").write_text(
        "insert overwrite table dm_x.dws_demo_daily_di partition (inc_day = '${bizdate}')\n"
        "select dept_code, count(1) as cnt\n"
        "from dm_x.dwd_detail_di\n"
        "left join dm_x.dim_dept on dm_x.dwd_detail_di.dept_code = dm_x.dim_dept.dept_code\n"
        "where inc_day = '${bizdate}'\n"
        "group by dept_code;",
        encoding="utf-8",
    )
    # 审计副本：不得被选为规范 SQL
    (out / f"Phase4-{name}_fix1.sql").write_text("-- 被拒修复副本\nselect 1;", encoding="utf-8")
    (out / f"Phase4-{name}_selffix1.sql").write_text("-- 自检副本\nselect 2;", encoding="utf-8")


class TestBuildState:
    """产物文件 → state 重建。"""

    def test_full_artifacts_state_keys(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)

        state = bc.build_state(REQ_TEXT, out)

        assert state["mode"] == "dev"
        assert state["errors"] == []
        assert state["requirement"] == REQ_TEXT
        assert "需求理解摘要" in state["requirement_summary"]
        assert "取数逻辑" in state["design_scheme"]
        assert "CREATE TABLE" in state["ddl_content"]
        assert "insert overwrite" in state["sql_content"]
        # 审计副本不充当规范 SQL
        assert "被拒修复副本" not in state["sql_content"]

    def test_metadata_from_sql_filename(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)

        state = bc.build_state(REQ_TEXT, out)

        assert state["metadata"]["requirement_name"] == "demo_req"
        assert state["metadata"]["output_dir"] == str(out)
        assert "网点每日收派件汇总" in state["metadata"]["requirement_title"]

    def test_target_table_parsed_from_ddl(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)

        state = bc.build_state(REQ_TEXT, out)

        assert state["target_table"] == "dm_x.dws_demo_daily_di"

    def test_lineage_sources_from_sql(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)

        state = bc.build_state(REQ_TEXT, out)

        sources = state["lineage_result"]["sources"]
        assert "dm_x.dwd_detail_di" in sources
        assert "dm_x.dim_dept" in sources
        assert len(sources) == len(set(sources)), "重复源表去重"
        # 目标表不是源表（insert overwrite 的表名在 from/join 之外）
        assert "dm_x.dws_demo_daily_di" not in sources

    def test_missing_artifact_raises(self, tmp_path):
        out = tmp_path / "out"
        out.mkdir()
        (out / "Phase1-需求理解摘要.md").write_text("# 摘要", encoding="utf-8")

        try:
            bc.build_state(REQ_TEXT, out)
            raise AssertionError("缺 Phase2/3/4 产物应报错")
        except FileNotFoundError as e:
            assert "Phase2" in str(e)

    def test_no_canonical_sql_raises(self, tmp_path):
        """只有 _fixN 审计副本、无规范 SQL → 报错（不拿审计副本续跑）。"""
        out = tmp_path / "out"
        out.mkdir()
        for f, content in (
            ("Phase1-需求理解摘要.md", "# 摘要"),
            ("Phase2-设计方案.md", "方案"),
            ("Phase3-表结构.sql", "create table t;"),
            ("Phase4-demo_fix1.sql", "select 1;"),
        ):
            (out / f).write_text(content, encoding="utf-8")

        try:
            bc.build_state(REQ_TEXT, out)
            raise AssertionError("无规范 Phase4 SQL 应报错")
        except FileNotFoundError as e:
            assert "Phase4" in str(e)

    def test_phases_subset_restricts_keys(self, tmp_path):
        """--phases 指定前缀子集时只要求并只填对应产物键。"""
        out = tmp_path / "out"
        _make_artifacts(out)

        state = bc.build_state(REQ_TEXT, out, phases=["requirement", "design"])

        assert "requirement_summary" in state
        assert "design_scheme" in state
        assert "sql_content" not in state


class TestBuildCheckpoint:
    """checkpoint 写盘与 resume 往返。"""

    def test_checkpoint_roundtrip_and_resume_loadable(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)

        manifest = bc.build_checkpoint(REQ_TEXT, out)

        assert manifest["phases_completed"] == ["requirement", "design", "ddl", "sql"]
        loaded = ChangeAnalyzer(output_dir=out).load_checkpoint(REQ_TEXT)
        assert loaded is not None, "同需求文本 load 应命中（hash 一致）"
        assert loaded["state_snapshot"]["sql_content"] == manifest["state_snapshot"]["sql_content"]
        # OPT-7 兼容：phase1_outputs 同步派生（load_checkpoint 契约只透传两键，看原文）
        raw = json.loads((out / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        assert raw["phase1_outputs"]["requirement_summary"]

    def test_changed_requirement_hash_mismatch(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)
        bc.build_checkpoint(REQ_TEXT, out)

        assert ChangeAnalyzer(output_dir=out).load_checkpoint("别的需求") is None


class TestCli:
    """CLI 参数解析与 --resume 透传。"""

    def test_parser_defaults(self, tmp_path):
        args = bc.create_parser().parse_args([str(tmp_path), str(tmp_path / "out")])
        assert args.phases is None
        assert args.resume is False

    def test_resume_passes_to_dev(self, tmp_path, monkeypatch):
        out = tmp_path / "out"
        _make_artifacts(out)
        req_file = tmp_path / "req.md"
        req_file.write_text(REQ_TEXT, encoding="utf-8")

        calls: dict = {}

        class _FakeResult:
            halted = False
            artifacts: list = []
            state: dict = {}

        class _FakeAgent:
            def dev(self, requirement, **kwargs):
                calls.update(kwargs)
                calls["requirement"] = requirement
                return _FakeResult()

        monkeypatch.setattr(bc, "Aqueduct", _FakeAgent)
        rc = bc.main([str(req_file), str(out), "--resume"])

        assert rc == 0
        assert calls["resume"] is True
        assert calls["interactive"] is False
        assert calls["output_dir"] == str(out)

    def test_main_writes_manifest_without_resume(self, tmp_path):
        out = tmp_path / "out"
        _make_artifacts(out)
        req_file = tmp_path / "req.md"
        req_file.write_text(REQ_TEXT, encoding="utf-8")

        rc = bc.main([str(req_file), str(out)])

        assert rc == 0
        assert (out / MANIFEST_FILENAME).exists()

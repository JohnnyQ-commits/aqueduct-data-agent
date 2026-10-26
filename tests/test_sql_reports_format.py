"""Phase 4 工具链报告格式对齐 skill 深度（2026-10-22 对比实录）。

CLI 的校验/试跑报告曾是三行结论 bullet——检查项通过态、探查量级参照
全部不可见（skill 校验报告 1.8K vs CLI 112B）。本文件锁定两份报告的
升级格式契约：检查项结果表格、方言专项节、探查画像量级参照。
"""

from __future__ import annotations

import pytest

from src.aqueduct.engine.nodes import sql as sql_mod

CLEAN_SQL = (
    "insert overwrite table dm.target partition (inc_day='${bizdate}')\n"
    "select order_id, count(1) as cnt\n"
    "from dw_demo.dwd_order_info_di\n"
    "where inc_day = '${bizdate}'\n"
    "group by order_id;"
)

SELECT_STAR_SQL = (
    "insert overwrite table dm.target partition (inc_day='${bizdate}')\n"
    "SELECT * FROM dw_demo.dwd_order_info_di\n"
    "WHERE inc_day = '${bizdate}';"
)

NULLIF_SQL = (
    "insert overwrite table dm.target partition (inc_day='${bizdate}')\n"
    "select order_id, a / nullif(b, 0) as ratio\n"
    "from dw_demo.dwd_order_info_di\n"
    "where inc_day = '${bizdate}';"
)

PROFILES = {"dm.a": "表: dm.a（探查分区 20261022，以下为平台实测数据）\n行数: 40482023"}


def _make_state(tmp_path, sql_text: str = CLEAN_SQL, profiles: dict | None = None):
    sql_file = tmp_path / "Phase4-t.sql"
    sql_file.write_text(sql_text, encoding="utf-8")
    state = {"metadata": {"output_dir": str(tmp_path / "out")}}
    if profiles is not None:
        state["table_profiles"] = profiles
    return state, str(sql_file), tmp_path / "out"


class TestValidationReport:
    """①校验报告：检查项结果表格 + 方言专项节 + 探查量级参照。"""

    def test_check_table_renders_all_checks(self, tmp_path):
        state, sql, out = _make_state(tmp_path)
        sql_mod._auto_validate(state, sql)
        report = (out / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "## 检查项结果" in report
        assert "| 检查项 | ERROR | WARN | 结果 |" in report
        assert "SELECT * 禁止" in report
        assert "✅ 通过" in report

    def test_erroring_check_marked(self, tmp_path):
        state, sql, out = _make_state(tmp_path, sql_text=SELECT_STAR_SQL)
        sql_mod._auto_validate(state, sql)
        report = (out / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "❌" in report, "SELECT * 命中的检查项应标 ❌"

    def test_dialect_section_clean(self, tmp_path):
        state, sql, out = _make_state(tmp_path)
        sql_mod._auto_validate(state, sql)
        report = (out / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "### 方言兼容" in report
        assert "未检出平台方言不兼容函数" in report

    def test_dialect_section_lists_nullif(self, tmp_path):
        state, sql, out = _make_state(tmp_path, sql_text=NULLIF_SQL)
        sql_mod._auto_validate(state, sql)
        report = (out / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "### 方言兼容" in report
        assert "nullif" in report

    def test_probe_profiles_cited(self, tmp_path):
        state, sql, out = _make_state(tmp_path, profiles=PROFILES)
        sql_mod._auto_validate(state, sql)
        report = (out / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "逐表扫描量" in report
        assert "40,482,023" in report


class TestTrialReport:
    """③试跑报告：LIMIT 采样形态说明 + 探查量级参照。"""

    @pytest.fixture()
    def fake_trial(self, monkeypatch):
        monkeypatch.setattr(
            sql_mod,
            "_run_trial_selects",
            lambda *_a, **_k: {
                "total": 1,
                "tested": 1,
                "passed": 1,
                "errors": [],
                "timeouts": [],
                "blocked": [],
                "env_errors": [],
            },
        )

    def test_limit_sampling_note_and_profiles(self, tmp_path, fake_trial):
        state, sql, out = _make_state(tmp_path, profiles=PROFILES)
        sql_mod._auto_trial_run(state, sql)
        report = (out / "Phase4-试跑报告.md").read_text(encoding="utf-8")
        assert "LIMIT" in report, "试跑形态（LIMIT 采样）必须显式说明"
        assert "逐表扫描量" in report, "应引用探查画像作全量量级参照"
        assert "40,482,023" in report

    def test_no_profiles_no_section(self, tmp_path, fake_trial):
        state, sql, out = _make_state(tmp_path)
        sql_mod._auto_trial_run(state, sql)
        report = (out / "Phase4-试跑报告.md").read_text(encoding="utf-8")
        assert "逐表扫描量" not in report
        assert "LIMIT" in report

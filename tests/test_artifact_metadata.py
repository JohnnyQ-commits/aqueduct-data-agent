"""标题/元数据规范测试（2026-10-22 run10b vs skill 对比实录）。

三症状：①Phase1-需求理解摘要.md 无 H1（直接表格开头）②交付物标题用
文件名 slug（ui-test-requirement-real）而 skill 以业务名命名 ③DQC
sql 无文件头（目标表/用例数/调度参数语义不可见）。全部本地确定性修，
零模板变更零 LLM 调用。
"""

from __future__ import annotations

from unittest.mock import patch

from src.aqueduct.engine.nodes.dqc import (
    _dqc_file_header,
    _parse_dqc_sql,
    node_dqc,
)
from src.aqueduct.engine.nodes.requirement import _extract_requirement_title

DQC_SQL = """-- [唯一性-分区唯一] 当日分区不应出现重复行
select count(1) as cnt from dm.t where inc_day = '${bizdate}' having count(1) > 1;
;
-- 预期: 0 行
-- [业务反证-GMV非负] GMV 不应为负
select count(1) as cnt from dm.t where inc_day = '${bizdate}' and gmv < 0;
;
-- 预期: 0 行
"""


class TestRequirementTitle:
    def test_extract_from_doc_h1(self):
        assert (
            _extract_requirement_title("# 网点每日收派件汇总\n\n统计每日...", "fallback")
            == "网点每日收派件汇总"
        )

    def test_skips_non_h1_headers(self):
        assert _extract_requirement_title("## 背景\n# 真标题\n", "fallback") == "真标题"

    def test_fallback_without_h1(self):
        assert _extract_requirement_title("没有标题的需求正文", "my_req") == "my_req"


def _run_requirement(state):
    """跑 node_requirement，捕获 save_artifact 落盘内容（复用 history_context 测试同款桩）。"""
    from src.aqueduct.engine.nodes.requirement import node_requirement

    saved: dict[str, str] = {}

    def fake_llm(state, task_type, prompt):
        return (
            "## 需求理解摘要\n\n| 目标表 | dm.t |\n\n### 待确认问题\n无\n\n"
            "### 字段语义勘误\n需求字段表述与实证一致，无勘误\n\n"
            "## 设计方案\n\n### 取数逻辑\nx（inc_day 分区过滤）\n\n### 字段映射\n| 目标字段 | 源字段 | 转换逻辑 |\n\n"
            "### 上下游依赖\nx（更新策略待确认）\n"
        )

    def fake_save(st, filename, content):
        saved[filename] = content
        return filename

    class _R:
        success = True
        data = {"prompt": "p"}
        error = ""

    with (
        patch("src.aqueduct.engine.nodes.requirement._recall_domain_knowledge"),
        patch("src.aqueduct.engine.nodes.requirement._query_table_schemas", return_value={}),
        patch("src.aqueduct.engine.nodes.requirement._profile_source_tables", return_value={}),
        patch("src.aqueduct.engine.nodes.requirement._recall_history_context", return_value=""),
        patch("src.aqueduct.engine.nodes.requirement.get_skill") as mock_skill,
        patch("src.aqueduct.engine.nodes.requirement.call_llm", side_effect=fake_llm),
        patch("src.aqueduct.engine.nodes.requirement.save_artifact", side_effect=fake_save),
    ):
        mock_skill.return_value.execute.return_value = _R()
        node_requirement(state)
    return saved


class TestPhase1SummaryH1:
    def test_prepends_h1_with_doc_title(self, tmp_path):
        state = {
            "requirement": "# 网点每日收派件汇总\n\n统计每日收派件量",
            # output_dir 钉 tmp——否则 get_output_dir 落到真实 output/<name>，
            # 撞历史 run 的 manifest 触发增量跳过分支
            "metadata": {
                "requirement_name": "ui-test-requirement-real",
                "output_dir": str(tmp_path / "out"),
            },
            "errors": [],
            "artifacts": [],
        }
        saved = _run_requirement(state)
        summary = saved["Phase1-需求理解摘要.md"]
        assert summary.startswith("# 需求理解摘要：网点每日收派件汇总")
        # split 消费「## 需求理解摘要」标记行，LLM 正文（表格行）保留
        assert "| 目标表 | dm.t |" in summary
        assert "### 字段语义勘误" in summary

    def test_keeps_existing_h1(self, tmp_path):
        state = {
            "requirement": "正文需求",
            "metadata": {"requirement_name": "t", "output_dir": str(tmp_path / "out")},
            "errors": [],
            "artifacts": [],
        }
        # LLM 自己带了 H1 时不重复加
        with (
            patch("src.aqueduct.engine.nodes.requirement._recall_domain_knowledge"),
            patch("src.aqueduct.engine.nodes.requirement._query_table_schemas", return_value={}),
            patch("src.aqueduct.engine.nodes.requirement._profile_source_tables", return_value={}),
            patch(
                "src.aqueduct.engine.nodes.requirement._recall_history_context",
                return_value="",
            ),
            patch("src.aqueduct.engine.nodes.requirement.get_skill") as mock_skill,
            patch(
                "src.aqueduct.engine.nodes.requirement.call_llm",
                side_effect=lambda s, t, p: (
                    "# 网点收派件日报\n\n## 需求理解摘要\n| 目标表 | dm.t |\n\n"
                    "### 待确认问题\n无\n\n"
                    "### 字段语义勘误\n需求字段表述与实证一致，无勘误\n"
                ),
            ),
            patch(
                "src.aqueduct.engine.nodes.requirement.save_artifact",
                side_effect=lambda s, f, c: f,
            ) as mock_save,
        ):

            class _R:
                success = True
                data = {"prompt": "p"}
                error = ""

            mock_skill.return_value.execute.return_value = _R()
            from src.aqueduct.engine.nodes.requirement import node_requirement

            node_requirement(state)
        content = mock_save.call_args.args[2]
        assert not content.startswith("# 需求理解摘要："), "已有 H1 不得重复包标题"

    def test_title_stored_in_metadata(self, tmp_path):
        state = {
            "requirement": "# 电商每日统计\n\n正文",
            "metadata": {"requirement_name": "ecommerce", "output_dir": str(tmp_path / "out")},
            "errors": [],
            "artifacts": [],
        }
        _run_requirement(state)
        assert state["metadata"]["requirement_title"] == "电商每日统计"


class TestDqcFileHeader:
    def test_header_contains_target_and_counts(self):
        state = {"target_table": "dm.t_summary"}
        header = _dqc_file_header(state, DQC_SQL)
        assert header.startswith("-- -")
        assert "dm.t_summary" in header
        assert "用例数: 2" in header
        assert "唯一性" in header and "业务反证" in header

    def test_header_fallback_without_target(self):
        header = _dqc_file_header({}, DQC_SQL)
        assert "Phase3-表结构.sql" in header

    def test_headered_sql_still_parses(self):
        """文件头不得破坏用例解析（-- [ 拆分器必须仍识别出全部用例）。"""
        headered = _dqc_file_header({"target_table": "dm.t"}, DQC_SQL)
        assert len(_parse_dqc_sql(headered)) == 2

    def test_node_saves_headered_sql(self, tmp_path):
        state = {
            "metadata": {"requirement_name": "t", "output_dir": str(tmp_path / "out")},
            "target_table": "dm.t_summary",
            "errors": [],
            "artifacts": [],
        }
        with (
            patch("src.aqueduct.engine.nodes.dqc.take_speculative_dqc", return_value=None),
            patch(
                "src.aqueduct.engine.nodes.dqc._generate_dqc_split",
                return_value=f"```sql\n{DQC_SQL}\n```",
            ),
            patch("src.aqueduct.engine.nodes.dqc._auto_execute_dqc"),
            patch("src.aqueduct.engine.nodes.dqc.extract_sql_block", return_value=DQC_SQL),
        ):
            node_dqc(state)
        saved = (tmp_path / "out" / "Phase5-数据质量测试.sql").read_text(encoding="utf-8")
        assert saved.startswith("-- -")
        assert "dm.t_summary" in saved
        assert "-- [唯一性-分区唯一]" in saved, "用例本体保留"


class TestReportDisplayName:
    def test_delivery_report_uses_title(self):
        from src.aqueduct.engine.nodes.report import _generate_delivery_report

        state = {
            "metadata": {
                "requirement_name": "ui-test-requirement-real",
                "requirement_title": "网点每日收派件汇总",
            },
            "artifacts": [],
            "errors": [],
        }
        report = _generate_delivery_report(state)
        first_line = report.split("\n", 1)[0]
        assert first_line.startswith("# 网点每日收派件汇总"), f"got: {first_line}"

    def test_delivery_report_falls_back_to_name(self):
        from src.aqueduct.engine.nodes.report import _generate_delivery_report

        state = {"metadata": {"requirement_name": "my_req"}, "artifacts": [], "errors": []}
        report = _generate_delivery_report(state)
        assert report.split("\n", 1)[0].startswith("# my_req")


class TestDqcCommentBanners:
    """DQC SQL 用注释横幅区隔：文件头/每个用例块用 `-- ---` 短横线包裹。

    2026-11-16 用户实录：纯 `-- [分类-名称] ...` 注释块与 SQL 粘连，
    视觉难区分；skill 蓝本形态是每个用例上下各一条 `-- ---` 分隔线。
    """

    def test_header_uses_dash_banner(self):
        state = {"target_table": "dm_x.dws_t"}
        header = _dqc_file_header(state, "-- [唯一性-主键] x")
        assert "-- ------" in header or "-- ---" in header, "文件头用短横线横幅"
        assert header.count("-- -== ") == 0, "放弃 = 长横幅（与 skill 蓝本统一）"

    def test_header_still_no_bracket_lines(self):
        """横幅行不含 `[`——_parse_dqc_sql 按 `-- [` 拆分，解析契约不破坏。"""
        state = {"target_table": "dm_x.dws_t"}
        header = _dqc_file_header(state, "-- [唯一性-主键] x")
        for line in header.split("\n")[:-1]:  # 最后一行是原 dqc_sql 首行
            if line.startswith("--"):
                assert "[" not in line, f"头部注释行不得含 [: {line}"


class TestScanVolumeTableParses:
    """逐表扫描量表必须是合法 GFM 表格（行间无空行）。

    2026-11-16 用户实录：section 用 \n\n join，表格每行之间都被空行
    隔开 → marked/GFM 表格解析失败 → 阅读视图原样显示管道符文本。
    """

    def test_table_rows_single_newline(self):
        from src.aqueduct.engine.nodes.sql import _append_scan_volume_section

        profiles = {"dm.t1": "探查分区: 20261115\n行数: 100\n"}
        out = _append_scan_volume_section("R", profiles)
        i = out.find("| 源表")
        block = out[i:]
        lines = [ln for ln in block.split("\n") if ln.startswith("|")]
        # 表头/分隔/数据行必须单换行相连（中间无空行）
        joined = block[: block.find("> 行数")]
        assert "\n\n|" not in joined, "表格行之间不得有空行（破坏 GFM 解析）"
        assert len(lines) >= 3, "表头+分隔+至少一行数据"

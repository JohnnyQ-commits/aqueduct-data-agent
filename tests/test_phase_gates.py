"""Phase 完成硬门槛测试（ClaudeCode 架构借鉴升级区 P0）。

每个 Phase 标记 done 的条件代码化：done 不是"节点跑完了"，是"产出在
场且工具链无未处理错误"。Phase 4 实录病根：sql_done=true 在工具链运行
前打标——_auto_validate/_self_check_fix/_auto_trial_run/_auto_lineage/
_auto_cost 任一异常进 errors 后，metadata 仍声称完成（checkpoint 冻结
判据、UI 进度、resume 前缀全被骗过）。

本文件锁定两条硬门槛：
- Phase 4：sql_done 只能在工具链跑完后打标；工具链未处理 error → 不打标
- 完成判据函数 phase_completion(state) 是唯一权威（UI/checkpoint/报告
  全部从它派生，不读散落的 metadata 键）
"""

from __future__ import annotations

from unittest.mock import patch

from src.aqueduct.engine.nodes.sql import node_sql
from src.aqueduct.engine.phase_gates import phase_completion


class TestPhase4CompletionGate:
    """Phase 4：sql_done 打标时机 + 工具链错误门槛。"""

    @staticmethod
    def _state() -> dict:
        return {
            "requirement": "统计每日各城市订单数量，源表 dw_demo.dwd_order_info_di",
            "mode": "dev",
            "metadata": {"requirement_name": "gate_test"},
            "errors": [],
            "artifacts": [],
            "table_schemas": {},
        }

    @staticmethod
    def _patches(responses: list[str]):
        from src.aqueduct.engine.nodes import sql as sql_node

        skill_patch = patch.object(sql_node, "get_skill")
        return (
            skill_patch,
            patch.object(sql_node, "call_llm", side_effect=lambda s, t, p: responses.pop(0)),
            patch.object(sql_node, "save_artifact", side_effect=lambda st, n, c: f"output/{n}"),
            patch.object(sql_node, "_resolve_sql_path", return_value=None),
            patch.object(sql_node, "_auto_validate"),
            patch.object(sql_node, "_self_check_fix"),
            patch.object(sql_node, "_auto_trial_run"),
            patch.object(sql_node, "_auto_lineage_async"),
            patch.object(sql_node, "_auto_cost_estimate"),
        )

    def test_happy_path_marks_done_after_toolchain(self, tmp_path):
        """正常路径：sql_done=true（工具链 mock 全过）。"""
        state = self._state()
        sql = (
            "insert overwrite table dm.t partition (inc_day = '1')\n"
            "select city, count(1) as order_cnt\n"
            "from dm.dwd_order_di\n"
            "where inc_day = '1'\n"
            "group by city\n;"
        )
        patches = self._patches([f"```sql\n{sql}\n```"])
        with (
            patches[0] as skill,
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
        ):
            skill.return_value.execute.return_value = type(
                "R", (), {"success": True, "data": {"prompt": "p"}, "error": ""}
            )()
            node_sql(state)

        assert state["metadata"]["sql_done"] == "true"

    def test_toolchain_error_does_not_mark_done(self, tmp_path):
        """工具链异常进 errors → sql_done 不得为 true（硬门槛核心）。"""
        state = self._state()
        sql = (
            "insert overwrite table dm.t partition (inc_day = '1')\n"
            "select city, count(1) as order_cnt\n"
            "from dm.dwd_order_di\n"
            "where inc_day = '1'\n"
            "group by city\n;"
        )
        patches = self._patches([f"```sql\n{sql}\n```"])
        with patches[0] as skill, patches[1], patches[2], patches[3], patches[4] as validate:
            skill.return_value.execute.return_value = type(
                "R", (), {"success": True, "data": {"prompt": "p"}, "error": ""}
            )()
            validate.side_effect = RuntimeError("validator exploded")
            node_sql(state)

        assert state["metadata"].get("sql_done") != "true", (
            "工具链有未处理错误时 Phase 4 不得标记完成"
        )
        assert any("validator exploded" in e for e in state["errors"])


class TestPhaseCompletion:
    """phase_completion：全管道完成状态的唯一权威判据。"""

    def test_all_phases_done(self):
        state = {
            "metadata": {
                "sql_done": "true",
                "review_done": "true",
                "dqc_done": "true",
                "report_done": "true",
            },
            "errors": [],
        }
        result = phase_completion(state)
        assert result["phase4"] is True
        assert result["phase45"] is True
        assert result["phase5"] is True
        assert result["phase6"] is True
        assert result["all_done"] is True

    def test_phase4_incomplete_without_marker(self):
        state = {"metadata": {}, "errors": []}
        result = phase_completion(state)
        assert result["phase4"] is False
        assert result["all_done"] is False

    def test_unhandled_errors_block_completion(self):
        """errors 非空 = 存在未处理错误 → 全 done 标记也不算完成。"""
        state = {
            "metadata": {
                "sql_done": "true",
                "review_done": "true",
                "dqc_done": "true",
                "report_done": "true",
            },
            "errors": ["SQL 开发异常: boom"],
        }
        result = phase_completion(state)
        assert result["all_done"] is False
        assert result["unhandled_errors"] == ["SQL 开发异常: boom"]


class TestPhaseEvidence:
    """complete 事件带证据引用（P1，ClaudeCode 借鉴区）。

    "完成即证据"：phase_completion 扩展 evidence 提取——每个 Phase 完成
    时附其在 artifacts 中的验证产物路径清单（校验报告/审查报告/血缘图等），
    UI 与交付总报告直接引用，不再自己按文件名 pattern 猜。
    """

    def test_evidence_of_phase4_artifacts(self):
        state = {
            "metadata": {"sql_done": "true"},
            "errors": [],
            "artifacts": [
                "output/x/Phase1-需求理解摘要.md",
                "output/x/Phase4-demo.sql",
                "output/x/Phase4-SQL校验报告.md",
                "output/x/Phase4-成本预警.md",
                "output/x/Phase4-字段级血缘图.md",
                "output/x/Phase5-数据质量测试.sql",
            ],
        }
        result = phase_completion(state)
        ev4 = result["evidence"]["phase4"]
        assert "Phase4-demo.sql" in "".join(ev4)
        assert "Phase4-SQL校验报告.md" in "".join(ev4)
        assert all("Phase5" not in p for p in ev4), "Phase4 证据不含后续 Phase 产物"

    def test_evidence_review_phase(self):
        state = {
            "metadata": {"review_done": "true"},
            "errors": [],
            "artifacts": [
                "output/x/Phase4-demo.sql",
                "output/x/Phase5-x_审查报告.md",
                "output/x/Phase5-x_人工跟进清单.md",
            ],
        }
        result = phase_completion(state)
        ev = result["evidence"]["phase45"]
        assert any("审查报告" in p for p in ev)

    def test_evidence_empty_when_no_artifacts(self):
        state = {"metadata": {"sql_done": "true"}, "errors": [], "artifacts": []}
        result = phase_completion(state)
        assert result["evidence"]["phase4"] == []

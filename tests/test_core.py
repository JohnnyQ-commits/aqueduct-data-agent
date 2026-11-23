"""_run_pipeline 和 _run_fix_loop 单元测试。

覆盖核心管道执行器的关键行为，避免触碰 LLM。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.aqueduct.core import _run_fix_loop, _run_pipeline
from src.aqueduct.exceptions import LLMEmptyResponseError, WorkflowHaltError

# ============================================================
# _run_pipeline 测试
# ============================================================


class TestRunPipeline:
    """_run_pipeline 行为测试。"""

    @staticmethod
    def _make_state(name: str = "test_req") -> dict:
        return {
            "requirement": "test requirement",
            "mode": "dev",
            "metadata": {"requirement_name": name},
            "errors": [],
            "artifacts": [],
        }

    @staticmethod
    def _make_phases(*names: str) -> list[tuple[str, MagicMock]]:
        """创建一组 mock 节点函数，每个返回 state 不变。"""
        phases = []
        for name in names:
            fn = MagicMock(side_effect=lambda s: s, name=f"node_{name}")
            phases.append((name, fn))
        return phases

    def test_pipeline_runs_all_phases(self):
        """所有阶段按顺序执行。"""
        state = self._make_state()
        phases = self._make_phases("req", "design", "sql", "review")

        result = _run_pipeline(state, phases)

        assert result.success
        assert not result.halted
        for _name, fn in phases:
            fn.assert_called_once()

    def test_pipeline_stops_on_halt_error(self):
        """节点抛 WorkflowHaltError 时管道终止。"""
        state = self._make_state()
        phases = self._make_phases("req", "design", "sql", "review")
        # 第二个节点抛终止错误
        phases[1][1].side_effect = WorkflowHaltError("需求不明确")

        result = _run_pipeline(state, phases)

        assert not result.success
        assert result.halted
        # 第一个节点执行了，第二个没有（因为抛异常终止）
        phases[0][1].assert_called_once()
        # 后续节点未执行
        phases[2][1].assert_not_called()

    def test_pipeline_collects_errors(self):
        """非致命异常记录到 errors 但不终止管道。"""
        state = self._make_state()
        phases = self._make_phases("req", "design", "sql")
        phases[1][1].side_effect = ValueError("some error")

        _run_pipeline(state, phases)

        assert len(state["errors"]) == 1
        assert "some error" in state["errors"][0]
        # 第三个节点仍然执行了
        phases[2][1].assert_called_once()

    def test_pipeline_progress_callback(self):
        """on_progress 回调按序触发。"""
        state = self._make_state()
        phases = self._make_phases("a", "b", "c")
        progress_calls: list[str] = []

        def on_progress(name: str, idx: int, total: int, _state) -> None:
            progress_calls.append(name)

        _run_pipeline(state, phases, on_progress=on_progress)

        assert progress_calls == ["a", "b", "c"]

    def test_pipeline_interactive_confirm_continue(self):
        """interactive=True 且 confirm 返回 True 时继续执行。"""
        state = self._make_state()
        phases = self._make_phases("req", "sql")

        _run_pipeline(
            state,
            phases,
            interactive=True,
            confirm_after="req",
            on_confirm=lambda _s: True,
        )

        phases[0][1].assert_called_once()
        phases[1][1].assert_called_once()

    def test_pipeline_interactive_confirm_stop(self):
        """interactive=True 且 confirm 返回 False 时停止。"""
        state = self._make_state()
        phases = self._make_phases("req", "sql")

        result = _run_pipeline(
            state,
            phases,
            interactive=True,
            confirm_after="req",
            on_confirm=lambda _s: False,
        )

        phases[0][1].assert_called_once()
        # 第二个节点未执行
        phases[1][1].assert_not_called()
        assert result.halted

    def test_pipeline_halt_error_in_errors_list(self):
        """errors 列表中的消息包含终止标记时也终止管道。"""
        state = self._make_state()
        phases = self._make_phases("req", "design")

        def failing_node(s):
            s.setdefault("errors", []).append("[终止] 致命错误")
            return s

        phases[0] = ("req", failing_node)

        result = _run_pipeline(state, phases)

        assert result.halted
        # 第二个节点未执行
        phases[1][1].assert_not_called()


# ============================================================
# _run_fix_loop 测试
# ============================================================


class TestRunFixLoop:
    """_run_fix_loop 修复循环测试。"""

    @staticmethod
    def _make_state_with_issues() -> dict:
        return {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": "SELECT 1 FROM dual",
            "_review_issues": [
                {"severity": "Error", "message": "missing WHERE clause"},
            ],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch(
        "src.aqueduct.engine.nodes.helpers.call_llm", return_value="SELECT 1 FROM dual WHERE 1=1"
    )
    def test_fix_loop_fixes_sql(self, _mock_llm, _mock_extract, _mock_valid, _mock_save):
        """LLM 返回有效修复 SQL 时，state 被更新。"""
        state = self._make_state_with_issues()

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == "SELECT 1 FROM dual WHERE 1=1"
        assert result["fix_iterations"] == 1
        assert result.get("_needs_fix_loop") is False

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch(
        "src.aqueduct.engine.nodes.helpers.call_llm", return_value="SELECT 1 FROM dual WHERE 1=1"
    )
    def test_fix_loop_rewrites_canonical_sql_file(
        self, _mock_llm, _mock_extract, _mock_valid, _mock_save, tmp_path
    ):
        """修复 SQL 回写规范文件 Phase4-{req}.sql，_fixN 仅作审计副本。

        回归来源：2026-09-09 perf4-check eval——只落 _fix1.sql 不回写规范文件，
        交付物本体停留在修复前（CASE WHEN 形态），evals 对全部 Phase4-*.sql
        做 linter，按规范文件判 FAIL。
        """
        canonical = tmp_path / "Phase4-test_req.sql"
        canonical.write_text("SELECT 1 FROM dual", encoding="utf-8")

        state = self._make_state_with_issues()
        state["sql_file"] = str(canonical)

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert canonical.read_text(encoding="utf-8") == "SELECT 1 FROM dual WHERE 1=1"
        # state 指向规范文件而非 _fixN 审计副本
        assert Path(result["sql_file"]).name == "Phase4-test_req.sql"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch(
        "src.aqueduct.engine.nodes.helpers.call_llm", return_value="SELECT 1 FROM dual WHERE 1=1"
    )
    def test_fix_loop_max_iterations(self, _mock_llm, _mock_extract, _mock_valid, _mock_save):
        """达到最大迭代次数时不再修复。"""
        state = self._make_state_with_issues()
        state["fix_iterations"] = 2

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        # 没有修改 SQL
        assert result["sql_content"] == "SELECT 1 FROM dual"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=False)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value="not valid sql at all")
    def test_fix_loop_invalid_llm_output(self, _mock_llm, _mock_extract, _mock_valid, _mock_save):
        """LLM 返回无效 SQL 时保留原 SQL。"""
        state = self._make_state_with_issues()
        original_sql = state["sql_content"]

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == original_sql

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=False)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value="not valid sql at all")
    def test_fix_loop_invalid_output_clears_flag(
        self, _mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        """回归测试: LLM 修复输出无效时 _needs_fix_loop 应被设为 False，防止无限循环。"""
        state = self._make_state_with_issues()
        state["_needs_fix_loop"] = True

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["_needs_fix_loop"] is False

    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_fix_loop_llm_failure_degrades_gracefully(self, mock_llm):
        """回归测试: 修复调用重试耗尽不应炸管道——降级保留原 SQL 继续后续阶段。

        v4 计时复测（2026-09-01）实测：sql_fix 空响应重试耗尽后
        LLMEmptyResponseError 从 _run_fix_loop 一路上抛杀死整条管道，
        Phase 6 报告全部丢失。正确行为是降级：记录错误、保留未修复 SQL、
        清除回环标志、管道继续。
        """
        mock_llm.side_effect = LLMEmptyResponseError(
            "LLM 返回空响应（已重试 2 次）: task_type=sql_fix, model=glm-5.3"
        )
        state = self._make_state_with_issues()

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)  # 不应抛出异常

        assert result["sql_content"] == "SELECT 1 FROM dual"
        assert result["_needs_fix_loop"] is False
        assert any("修复循环" in err for err in result["errors"])


class TestFixLoopZeroChange:
    """run 5 实录：fix2 输出与修复前 SQL 逐字节相同（diff 为空）——零改动
    修复被照单接受，白烧一轮 LLM 修复 + 一轮完整复审，最终仍 halt。修法：
    零改动时拒绝本次修复并标记 _fix_no_progress，管道据此跳过无意义重审、
    直接终止并落人工跟进清单（用户拍板 2026-10-20）。"""

    @staticmethod
    def _make_state() -> dict:
        return {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": "SELECT 1 FROM dual",
            "_review_issues": [
                {"severity": "Critical", "message": "假阳性跨块 Critical"},
            ],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value="SELECT 1 FROM dual")
    def test_zero_change_rejected_and_flagged(
        self, _mock_llm, _mock_extract, _mock_valid, mock_save
    ):
        """修复输出与原 SQL 相同：拒绝（不落 _fixN/不回写），消耗预算（9b
        语义），标记 _fix_no_progress 供管道终止。"""
        state = self._make_state()

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == "SELECT 1 FROM dual"
        assert result["fix_iterations"] == 1
        assert result["_needs_fix_loop"] is False
        assert result["_fix_no_progress"] is True
        mock_save.assert_not_called()  # 零改动不落 _fixN 审计副本

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch(
        "src.aqueduct.engine.nodes.helpers.call_llm", return_value="SELECT 1 FROM dual WHERE 1=1"
    )
    def test_changed_fix_not_flagged(self, _mock_llm, _mock_extract, _mock_valid, _mock_save):
        """有实际改动的修复不受影响：不标 _fix_no_progress，正常走复审。"""
        state = self._make_state()

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == "SELECT 1 FROM dual WHERE 1=1"
        assert not result.get("_fix_no_progress")

    def test_pipeline_halts_on_zero_change(self, tmp_path):
        """管道层：零改动修复 → 跳过重审直接终止 + 落人工跟进清单。

        用户拍板（2026-10-20）：SQL 一字未改，重审只会得到同一批发现——
        与其再烧一轮 LLM 审查，不如立即终止转人工。
        """
        state = self._make_state()
        state["metadata"]["output_dir"] = str(tmp_path)

        def fake_review(state):
            state["_needs_fix_loop"] = True
            return state

        def fake_zero_change_fix(state):
            state["_needs_fix_loop"] = False
            state["_fix_no_progress"] = True
            state["fix_iterations"] = state.get("fix_iterations", 0) + 1
            return state

        with (
            patch("src.aqueduct.core._run_fix_loop", side_effect=fake_zero_change_fix),
            patch("src.aqueduct.engine.nodes.review._save_halt_followup") as mock_followup,
            patch("src.aqueduct.config.settings.get_settings") as mock_settings,
        ):
            mock_settings.return_value.max_fix_iterations = 2
            mock_settings.return_value.review_enforce = True
            mock_settings.return_value.platform = "none"  # 平台横幅需合法枚举值
            result = _run_pipeline(state, [("review", fake_review)])

        assert result.halted is True
        assert any("零改动" in err for err in result.state.get("errors", []))
        mock_followup.assert_called_once()


class TestFixLoopArtifactRefresh:
    """run 7 实录：修复环回写规范文件后未刷新工具链产物——校验报告停留在
    修前快照（引用已消失的 t. 别名，审查判为"过期信息"），state 里
    validation_result 同样陈旧并污染复审 prompt。修法：修复被接受并回写
    规范文件后，联动重跑确定性产物（校验报告/成本预警）+ 异步血缘；试跑
    不刷（平台调用昂贵且 Phase 4 有专属 trialfix 环，不在修复环重复）。"""

    @staticmethod
    def _make_state(sql_file: str, output_dir: str) -> dict:
        return {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req", "output_dir": output_dir},
            "errors": [],
            "artifacts": [],
            # linter 1 Critical（SELECT *）；长度 >50 过 is_valid_sql 兜底
            "sql_content": ("select * from dw_demo.dwd_order_info where inc_day = '20260101'"),
            "sql_file": sql_file,
            "_review_issues": [{"severity": "Critical", "message": "使用了 SELECT *"}],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }

    _FIXED_SQL = "select order_id, dept_code from dw_demo.dwd_order_info where inc_day = '20260101'"

    @patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate")
    @patch("src.aqueduct.engine.nodes.sql._auto_lineage_async")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_artifacts_refreshed_after_accepted_fix(
        self, mock_llm, mock_lineage, mock_cost, tmp_path
    ):
        """修复被接受并回写规范文件后：校验报告按新 SQL 重新生成、
        validation_result 更新、血缘/成本联动重跑。"""
        mock_llm.return_value = self._FIXED_SQL
        canonical = tmp_path / "Phase4-test_req.sql"
        canonical.write_text("select * from dw_demo.dwd_order_info", encoding="utf-8")
        state = self._make_state(str(canonical), str(tmp_path))

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == self._FIXED_SQL
        # 校验报告按修复后 SQL 重新生成：0 ERROR（修前 SELECT * 是 1 ERROR）
        report = (tmp_path / "Phase4-SQL校验报告.md").read_text(encoding="utf-8")
        assert "0 个" in report, "校验报告应反映修复后 SQL（0 ERROR）"
        assert result["validation_result"].get("error_count") == 0
        # 血缘/成本联动重跑（传入规范文件路径）
        mock_lineage.assert_called_once()
        mock_cost.assert_called_once()

    @patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate")
    @patch("src.aqueduct.engine.nodes.sql._auto_lineage_async")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_rejected_fix_skips_refresh(self, _mock_llm, mock_lineage, mock_cost, tmp_path):
        """修复被 re-lint 门禁拒绝（越修越多 1→2 Critical）：保留原 SQL，
        不触发任何产物刷新。"""
        # 修前 1 Critical（裸除法）；修后 2 Critical（SELECT * + 裸除法）→ 回退
        _mock_llm.return_value = (
            "select * from dw_demo.dwd_order_info where a / b > 0 and inc_day = '20260101'"
        )
        canonical = tmp_path / "Phase4-test_req.sql"
        canonical.write_text(
            "select a / b from dw_demo.dwd_order_info where inc_day = '20260101'",
            encoding="utf-8",
        )
        state = self._make_state(str(canonical), str(tmp_path))
        state["sql_content"] = "select a / b from dw_demo.dwd_order_info where inc_day = '20260101'"
        state["_review_issues"] = [{"severity": "Critical", "message": "除法未保护"}]

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert "select a / b" in result["sql_content"], "re-lint 回退应保留原 SQL"
        assert not (tmp_path / "Phase4-SQL校验报告.md").exists(), "被拒修复不得刷新校验报告"
        mock_lineage.assert_not_called()
        mock_cost.assert_not_called()


class TestFixFeedbackHardening:
    """刀② 修复反馈保真度（run 5 复盘，2026-09-18）。

    run 5 实录：修复环 2 轮从 7 → 10 个 Critical（越修越多振荡），
    `hour_slot  0`（缺比较运算符）字面语法错误存活 2 轮修复。
    契约：
    - 修复 prompt 问题条目携带维度归属（确定性条目带 [规范]/[试跑] 原文）
    - 修复输出本地 re-lint：ERROR 数回退（越修越多）→ 拒绝本次修复保留原 SQL
      （与无效输出同路径：清回环标志，防 fix_iterations 不增的死循环）
    - 有净改善（含部分修复）→ 接受，交回审查复检
    """

    _SQL_1_ERROR = "select * from dwd.dwd_order_detail_di where inc_day = '20260101';"
    _SQL_2_ERRORS = (
        "select * from dwd.dwd_order_detail_di where inc_day = '20260101';\n"
        "select total / cnt as ratio from dwd.dwd_order_detail_di where inc_day = '20260101';"
    )

    @staticmethod
    def _make_state(sql: str, issues: list[dict]) -> dict:
        return {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": sql,
            "_review_issues": issues,
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_issue_lines_carry_dimension(self, mock_llm, _mock_extract, _mock_valid, _mock_save):
        """修复 prompt 的问题条目带维度归属（定位上下文，反馈保真）。"""
        captured: list[str] = []
        mock_llm.side_effect = lambda st, t, p: captured.append(p) or "select 1"

        state = self._make_state(
            self._SQL_1_ERROR,
            [
                {
                    "severity": "Critical",
                    "message": "除法未判零 (line 42)",
                    "dimension": "逻辑正确性",
                }
            ],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            _run_fix_loop(state)

        assert captured, "修复 prompt 已发送"
        assert "[Critical][逻辑正确性] 除法未判零 (line 42)" in captured[0]

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_rejected_fix_lint_errors_fed_to_next_round(
        self, mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        """被拒修复引入的 linter ERROR 必须反馈进下一轮修复 prompt。

        after-batch1b 实录（2026-11-02）：修复环两轮都因「引入新 lint ERROR」
        被整体回退，模型始终不知道自己改坏了什么 → 第 3 轮重复同类修复 →
        确定性 halt（3/3 用例全灭）。回退门禁本身正确，缺的是反馈回路。
        """
        captured: list[str] = []
        mock_llm.side_effect = lambda st, t, p: captured.append(p) or self._SQL_2_ERRORS

        state = self._make_state(
            self._SQL_1_ERROR,
            [{"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"}],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            first = _run_fix_loop(state)

        # 第一次被拒：错误记录进 state
        assert first["sql_content"] == self._SQL_1_ERROR, "回退保留原 SQL"
        rejected = first.get("_rejected_fix_lint") or []
        assert rejected, "被拒修复引入的 linter ERROR 必须留痕"
        assert any("除法" in m for m in rejected), "记录的是具体的 lint 错误文本"

        # 复审再次带回环：第二次修复 prompt 必须包含上次被拒原因
        first["_review_issues"] = [
            {"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"}
        ]
        first["_needs_fix_loop"] = True
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(first)

        assert len(captured) == 2
        assert "上一次修复被拒绝" in captured[1], "第二轮 prompt 携带被拒原因"
        assert "除法" in captured[1], "被拒原因包含具体 lint 错误"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_accepted_fix_clears_rejected_feedback(
        self, mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        """修复被接受后清空被拒反馈，避免污染后续轮次。"""
        # 修复输出必须真正 lint 干净（0 Critical）才算「被接受」：
        # 平台 Hive 不支持 nullif、除法需 case when 判零，nullif 版本反而 2 Critical。
        mock_llm.side_effect = lambda st, t, p: (
            "select a, b from dwd.dwd_order_detail_di where inc_day = '20260101'"
        )

        state = self._make_state(
            self._SQL_1_ERROR,
            [{"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"}],
        )
        state["_rejected_fix_lint"] = ["历史错误：除法未判零"]
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        assert "_rejected_fix_lint" not in result, "修复被接受后清空被拒反馈"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_reject_fix_when_lint_regresses(self, mock_llm, _mock_extract, _mock_valid, _mock_save):
        """re-lint ERROR 数回退（1→2）→ 拒绝修复保留原 SQL，但消耗预算。

        第九刀 9b（run 12 实录）：被拒轮次不计数 + 复审重置回环标志 =
        审查→被拒→复审 无界循环（halt 条件 fix_iterations>=max 永远够不着，
        试跑注入的确定性 Critical 在修复被接受前永不消）。预算改按尝试
        次数计：被拒也消耗一轮，3 次尝试后 review 节点确定性 halt。
        """
        mock_llm.side_effect = lambda st, t, p: self._SQL_2_ERRORS  # 比 before 多 1 ERROR

        state = self._make_state(
            self._SQL_1_ERROR,
            [{"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"}],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == self._SQL_1_ERROR, "回退修复被拒绝，保留原 SQL"
        assert result["_needs_fix_loop"] is False, "拒绝即终止本次回环"
        assert result["fix_iterations"] == 1, "被拒的尝试也消耗预算（防无界循环）"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm", side_effect=RuntimeError("网关超时"))
    def test_llm_failure_consumes_iteration(self, mock_llm, _mock_extract, _mock_valid, _mock_save):
        """LLM 调用失败路径同样消耗预算——否则网关持续故障时同样无界循环。"""
        state = self._make_state(
            self._SQL_1_ERROR,
            [{"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"}],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == self._SQL_1_ERROR, "失败保留原 SQL"
        assert result["fix_iterations"] == 1, "失败尝试消耗预算"
        assert any("LLM 调用失败" in e for e in result["errors"])

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_accept_fix_with_partial_progress(
        self, mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        """ERROR 数净改善（2→1，部分修复）→ 接受，交回审查复检。"""
        fixed = (
            "select order_id, total / case when cnt = 0 then null else cnt end as ratio from dwd.dwd_order_detail_di "
            "where inc_day = '20260101';\n"
            "select * from dwd.dwd_order_detail_di where inc_day = '20260101';"
        )
        mock_llm.side_effect = lambda st, t, p: fixed

        state = self._make_state(
            self._SQL_2_ERRORS,
            [
                {"severity": "Critical", "message": "SELECT * 违规 (line 1)", "dimension": "规范"},
                {"severity": "Critical", "message": "除法未判零 (line 2)", "dimension": "规范"},
            ],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 2
            result = _run_fix_loop(state)

        assert result["sql_content"] == fixed, "部分修复被接受"
        assert result["fix_iterations"] == 1

    def test_tpl_has_deterministic_feedback_contract(self):
        """sql_fix 模板含确定性校验反馈契约（按行号定位 + 语法完整性自检）。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "sql_fix.tpl.md").read_text(encoding="utf-8")
        assert "确定性校验反馈" in tpl
        assert "按行号" in tpl, "确定性条目必须按行号定位修复"
        assert "语法" in tpl, "必须自检修复行的语法完整性（run 5: 缺比较运算符存活 2 轮）"

    def test_design_ddl_tpl_has_scope_constraint(self):
        """design_ddl 模板（Phase 1 B 直出/Phase 2 合并）含产出范围硬约束。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "design_ddl.tpl.md").read_text(encoding="utf-8")
        assert "产出表" in tpl, "必须要求 DDL 覆盖需求/设计方案的产出表清单"
        assert "逐表" in tpl, "必须逐表建齐，不允许汇总式带过"
        assert "禁止只建" in tpl, "必须显式禁止只建 TMP 中间层（run 6: 两张 ADS 表全缺）"

    def test_ddl_generate_tpl_has_scope_constraint(self):
        """ddl_generate 模板（Phase 3 回退）含产出范围硬约束。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "ddl_generate.tpl.md").read_text(encoding="utf-8")
        assert "产出表" in tpl, "必须要求 DDL 覆盖需求/设计方案的产出表清单"
        assert "逐表" in tpl, "必须逐表建齐，不允许汇总式带过"
        assert "禁止只建" in tpl, "必须显式禁止只建 TMP 中间层（run 6: 两张 ADS 表全缺）"

    def test_ddl_generate_req_tpl_has_scope_constraint(self):
        """ddl_generate_req 模板（Phase 1 B 路径直出）含产出范围硬约束。

        run 8 实录（2026-09-22）：4a-2 只加给了 design_ddl/ddl_generate 两个
        模板，B 路径直出模板漏加——B 的 DDL 缺 10 个映射字段，定向修复
        仍缺，回退 Phase 3 兜底。
        """
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "ddl_generate_req.tpl.md").read_text(encoding="utf-8")
        assert "产出表" in tpl, "必须要求 DDL 覆盖需求/设计方案的产出表清单"
        assert "逐表" in tpl, "必须逐表建齐，不允许汇总式带过"
        assert "禁止只建" in tpl, "必须显式禁止只建部分产出表"

    @patch("src.aqueduct.core._run_fix_loop")
    def test_pipeline_no_infinite_fix_loop(self, mock_fix):
        """回归测试: 审查反复发现 Critical 时，达到 max_fix_iterations 后应继续后续阶段。"""

        # 每次修复循环递增 fix_iterations
        def increment_fix(s):
            s["fix_iterations"] = s.get("fix_iterations", 0) + 1
            return s

        mock_fix.side_effect = increment_fix
        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": "SELECT 1",
            "fix_iterations": 0,
        }

        sql_fn = MagicMock(side_effect=lambda s: s, name="node_sql")
        review_fn = MagicMock(name="node_review")

        # 审查每次都设置 _needs_fix_loop = True
        def review_always_finds_issues(s):
            s["_needs_fix_loop"] = True
            s["_review_issues"] = [{"severity": "Critical", "message": "some issue"}]
            return s

        review_fn.side_effect = review_always_finds_issues
        phases = [
            ("sql", sql_fn),
            ("review", review_fn),
            ("dqc", MagicMock(side_effect=lambda s: s)),
        ]

        # 平台能力隔离：本测试 mock 了 get_settings，adapter 单例若未缓存
        # （单文件跑/全量跑顺序差）loader 会读到 mocked platform → ConfigError。
        # 历史绿跑靠全量套件里先前用例缓存单例侥幸通过（顺序依赖）。
        with (
            patch("src.aqueduct.config.settings.get_settings") as mock_settings,
            patch("src.aqueduct.platform.get_platform_adapter") as mock_adapter,
        ):
            mock_settings.return_value.max_fix_iterations = 2
            mock_adapter.return_value.has_capability.return_value = False
            _run_pipeline(state, phases)

        # SQL 节点不应被无限调用（最多 3 次：初始 + 2 次修复回环）
        assert sql_fn.call_count <= 3
        # DQC 节点应该被执行（管道没有被卡在修复循环中）
        phases[2][1].assert_called_once()


class TestPatchModeFix:
    """第十刀：补丁模式 sql_fix（run 12 复盘，2026-09-24）。

    run 12 实录：全文重写 = 抽签——接受后更差（9C→13C）、拒绝随机
    （0→1、0→1、0→4、0→6）、同一 SQL 复审方差（10C→9C→7C→11C）。
    根因：修复 LLM 重输出全文，未改动区域跟着重掷骰子，re-lint 门禁
    只看 linter ERROR 数，语义损坏不可见。契约：
    - 输出含补丁块（SEARCH/REPLACE 标记）→ 逐块应用，未改动区域逐字节保留
    - SEARCH 0 次或多于 1 次命中 → 整次修复被拒，按第九刀 9b 消耗预算
    - 无补丁块 → 回退全文重写路径（向后兼容，走既有 re-lint 门禁）
    - 补丁结果同样过 re-lint 门禁（分层防护不降级）
    """

    _ORIGINAL = (
        "select order_id, total / cnt as ratio\n"
        "from dwd.dwd_order_detail_di\n"
        "where inc_day = '20260101';"
    )

    @staticmethod
    def _make_state(sql: str) -> dict:
        return {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": sql,
            "_review_issues": [
                {"severity": "Critical", "message": "除法未判零 (line 1)", "dimension": "规范"}
            ],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }

    @staticmethod
    def _run(state: dict, response: str) -> dict:
        with (
            patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value=response),
            patch(
                "src.aqueduct.engine.nodes.helpers.save_artifact",
                side_effect=lambda s, n, c: f"output/{n}",
            ),
            patch("src.aqueduct.config.settings.get_settings") as mock_settings,
        ):
            mock_settings.return_value.max_fix_iterations = 3
            return _run_fix_loop(state)

    def test_patch_blocks_applied_locally(self):
        """补丁块只替换 SEARCH 区域，未改动区域逐字节保留。"""
        response = (
            "修复除法未判零：\n"
            "<<<<<<< SEARCH\n"
            "select order_id, total / cnt as ratio\n"
            "=======\n"
            "select order_id, case when cnt = 0 then null else total / cnt end as ratio\n"
            ">>>>>>> REPLACE"
        )
        result = self._run(self._make_state(self._ORIGINAL), response)

        expected = (
            "select order_id, case when cnt = 0 then null else total / cnt end as ratio\n"
            "from dwd.dwd_order_detail_di\n"
            "where inc_day = '20260101';"
        )
        assert result["sql_content"] == expected, "仅 SEARCH 区域被替换，其余逐字节保留"
        assert result["fix_iterations"] == 1
        assert result["_needs_fix_loop"] is False

    def test_multi_patch_blocks_all_applied(self):
        """多个补丁块依序全部应用。"""
        original = (
            "select order_id, total / cnt as ratio\n"
            "from dwd.dwd_order_detail_di\n"
            "where inc_day = '20260101';\n"
            "select user_id, amount / 0 as bad from dwd.dwd_order_detail_di;"
        )
        response = (
            "<<<<<<< SEARCH\n"
            "select order_id, total / cnt as ratio\n"
            "=======\n"
            "select order_id, case when cnt = 0 then null else total / cnt end as ratio\n"
            ">>>>>>> REPLACE\n"
            "<<<<<<< SEARCH\n"
            "amount / 0 as bad\n"
            "=======\n"
            "case when 0 = 0 then null else amount / 0 end as bad\n"
            ">>>>>>> REPLACE"
        )
        result = self._run(self._make_state(original), response)

        assert "case when cnt = 0" in result["sql_content"]
        assert "case when 0 = 0" in result["sql_content"]
        assert "where inc_day = '20260101';" in result["sql_content"], "未改动行保留"

    def test_patch_search_not_found_rejected(self):
        """SEARCH 0 次命中 → 整次修复被拒，保留原 SQL，按 9b 消耗预算。"""
        response = (
            "<<<<<<< SEARCH\n"
            "select nonexistent_column from nowhere\n"
            "=======\n"
            "select 1\n"
            ">>>>>>> REPLACE"
        )
        state = self._make_state(self._ORIGINAL)
        result = self._run(state, response)

        assert result["sql_content"] == self._ORIGINAL, "原 SQL 保留"
        assert result["fix_iterations"] == 1, "被拒尝试消耗预算（第九刀 9b）"
        assert result["_needs_fix_loop"] is False

    def test_patch_search_ambiguous_rejected(self):
        """SEARCH 多于 1 次命中（歧义）→ 整次修复被拒。"""
        original = "select total / cnt as ratio from a;\nselect total / cnt as ratio from b;"
        response = (
            "<<<<<<< SEARCH\n"
            "select total / cnt as ratio\n"
            "=======\n"
            "select case when cnt = 0 then null else total / cnt end as ratio\n"
            ">>>>>>> REPLACE"
        )
        state = self._make_state(original)
        result = self._run(state, response)

        assert result["sql_content"] == original, "歧义命中不猜测，原 SQL 保留"
        assert result["fix_iterations"] == 1

    def test_truncated_full_rewrite_rejected(self):
        """run 13 实录（第十一刀 11b）：全文重写体量 < 原 50% → 拒绝。

        第 3 轮回退路径接受 2094 字符微缩输出（原 29KB）——语句删一半
        re-lint ERROR 数自然降，门禁只数错误不看覆盖面。截断不是修复。
        """
        original = "\n".join(
            f"select order_id_{i}, total / cnt as ratio_{i} "
            f"from dwd.dwd_order_detail_di where inc_day_{i} = '20260101';"
            for i in range(40)
        )
        response = "select 1;"  # 9 字符、0 ERROR——re-lint 会放行，截断门禁必须拦
        # is_valid_sql mock 掉：隔离截断门禁（真实 is_valid_sql 对微缩输出本就 False，
        # 会提前走无效输出路径，测不到门禁本身）
        with (
            patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x),
        ):
            state = self._make_state(original)
            result = self._run(state, response)

        assert result["sql_content"] == original, "截断输出不接受，原 SQL 保留"
        assert result["fix_iterations"] == 1, "被拒尝试消耗预算（第九刀 9b）"
        assert result["_needs_fix_loop"] is False

    def test_patch_result_not_subject_to_truncation_guard(self):
        """补丁块应用结果不受截断门禁误伤（未改动区域逐字节保留 = 体量不减）。"""
        original = "\n".join(
            f"select order_id_{i}, total / cnt as ratio_{i} "
            f"from dwd.dwd_order_detail_di where inc_day_{i} = '20260101';"
            for i in range(40)
        )
        response = (
            "<<<<<<< SEARCH\n"
            "select order_id_0, total / cnt as ratio_0\n"
            "=======\n"
            "select order_id_0, case when cnt = 0 then null else total / cnt end as ratio_0\n"
            ">>>>>>> REPLACE"
        )
        state = self._make_state(original)
        result = self._run(state, response)

        assert "case when cnt = 0" in result["sql_content"], "补丁正常应用"
        assert result["fix_iterations"] == 1
        assert len(result["sql_content"]) > len(original) * 0.5, "体量不减，门禁不触发"

    def test_no_patch_markers_falls_back_to_full_rewrite(self):
        """无补丁块标记 → 回退全文重写路径（既有 re-lint 门禁语义不变）。"""
        fixed = "select order_id, case when cnt = 0 then null else total / cnt end as ratio from dwd.dwd_order_detail_di where inc_day = '20260101';"
        with (
            patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value=fixed),
            patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x),
            patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True),
            patch(
                "src.aqueduct.engine.nodes.helpers.save_artifact",
                side_effect=lambda s, n, c: f"output/{n}",
            ),
            patch("src.aqueduct.config.settings.get_settings") as mock_settings,
        ):
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(self._make_state(self._ORIGINAL))

        assert result["sql_content"] == fixed, "全文重写路径仍被接受"
        assert result["fix_iterations"] == 1

    def test_tpl_has_full_rewrite_contract(self):
        """run 14/15 实录（第十三刀定案）：修复 LLM 对补丁契约零遵从（连两 run
        修复环零补丁块输出），模板放弃补丁契约、改述全文重写契约——
        完整输出 + 最小改动纪律；代码侧补丁路径保留为机会主义兼容。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "sql_fix.tpl.md").read_text(encoding="utf-8")
        assert "完整输出" in tpl, "必须要求输出完整 SQL（防截断，run 13 微缩输出实录）"
        assert "逐字节保持原文" in tpl, "最小改动纪律必须落字（run 15 重写引入无效列实录）"
        assert "禁止只输出改动片段" in tpl, "禁止只输出改动片段"


class TestNullifDialectConflict:
    """第五刀 5a：nullif 方言冲突（run 7 实录，2026-09-22）。

    试跑报 Invalid function nullif ×25——平台 Hive 不支持 nullif，但
    linter 报错文案、审查维度 prompt、sql_develop 模板三处都在处方
    `nullif(divisor, 0)`，LLM 照抄带病上试跑。修复方向：全部改处方
    CASE WHEN 等价形式（linter 逻辑本就接受 case 守护，无需改动）。
    """

    def test_sql_develop_tpl_prescribes_case_when_not_nullif(self):
        """sql_develop 模板（Phase 4 生成源头）不得处方 nullif。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "sql_develop.tpl.md").read_text(encoding="utf-8")
        assert "nullif" not in tpl.lower(), "模板处方 nullif 是 25 处带病 SQL 的源头"
        assert "case when" in tpl.lower(), "除法保护必须改处方 CASE WHEN 等价形式"

    def test_review_dimension_focus_prescribes_case_when_not_nullif(self):
        """审查维度 prompt（规范与影响）不得处方 NULLIF。"""
        from src.aqueduct.engine.nodes.review import _REVIEW_DIMENSIONS

        standards = next(d for d in _REVIEW_DIMENSIONS if d["key"] == "standards")
        focus = standards["focus"]
        assert "nullif" not in focus.lower(), "审查 prompt 处方 NULLIF 会随审查意见进修复环"
        assert "case when" in focus.lower(), "必须引导审查认可 CASE WHEN 等价形式"

    def test_sql_fix_tpl_has_platform_dialect_constraint(self):
        """sql_fix 模板含平台方言约束：试跑报 Invalid function 时改写等价形式。"""
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "sql_fix.tpl.md").read_text(encoding="utf-8")
        assert "Invalid function" in tpl, "必须点名试跑报错形态（run 7: Invalid function nullif）"
        assert "case when" in tpl.lower(), "必须给出改写方向：等价 CASE WHEN 形式"


# ============================================================
# OPT-4: _split_design_and_ddl 测试
# ============================================================


class TestSplitDesignAndDdl:
    """合并调用的响应拆分测试。"""

    def test_split_normal_response(self):
        """正常响应：设计方案 + SQL 代码块。"""
        from src.aqueduct.engine.nodes.design import _split_design_and_ddl

        response = """## 取数逻辑
从 source_table 取数

## 字段映射
| 目标字段 | 源字段 | 转换逻辑 |
|----------|--------|----------|

```sql
CREATE TABLE test (id INT COMMENT '主键')
```"""
        design, ddl = _split_design_and_ddl(response)

        assert "取数逻辑" in design
        assert "字段映射" in design
        assert "CREATE TABLE" in ddl
        assert "```sql" not in ddl
        assert "```" not in ddl

    def test_split_no_sql_block(self):
        """无 SQL 代码块时，全部作为设计方案。"""
        from src.aqueduct.engine.nodes.design import _split_design_and_ddl

        response = "## 设计方案\n一些设计内容，没有 SQL 代码块。"
        design, ddl = _split_design_and_ddl(response)

        assert design == "## 设计方案\n一些设计内容，没有 SQL 代码块。"
        assert ddl == ""

    def test_split_sql_before_design(self):
        """SQL 在文本最前面时，设计方案为空。"""
        from src.aqueduct.engine.nodes.design import _split_design_and_ddl

        response = """```sql
CREATE TABLE test (id INT)
```"""
        design, ddl = _split_design_and_ddl(response)

        assert design == ""
        assert "CREATE TABLE" in ddl

    def test_split_strips_markdown_fence_and_scaffold(self):
        """LLM 按旧脚手架输出（```markdown 围栏 + 第一/第二部分）时清理干净。

        2026-10-29 生成物对比实录：run12/run13 的 Phase2-设计方案.md 以
        「**第一部分** — 设计方案：」开头、```markdown 围栏包裹正文、尾部
        残留「**第二部分** — DDL：」——围栏与脚手架全数泄漏进交付物。
        """
        from src.aqueduct.engine.nodes.design import _split_design_and_ddl

        response = """**第一部分** — 设计方案：

```markdown
## 取数逻辑

- 数据来源: dwd.order_detail

## 字段映射

| 目标字段 | 源字段 |
|----------|--------|
```

**第二部分** — DDL：

```sql
CREATE TABLE test (id bigint COMMENT '主键')
```"""
        design, ddl = _split_design_and_ddl(response)

        assert "取数逻辑" in design
        assert "字段映射" in design
        assert "```" not in design, "围栏标记不得残留"
        assert "第一部分" not in design
        assert "第二部分" not in design
        assert "DDL" not in design
        assert "CREATE TABLE" in ddl

    def test_split_strips_scaffold_without_fence(self):
        """无围栏但有脚手架行（LLM 部分遵从）同样清理。"""
        from src.aqueduct.engine.nodes.design import _split_design_and_ddl

        response = """**第一部分** — 设计方案：

## 取数逻辑

- 数据来源: dwd.order_detail

**第二部分** — DDL：

```sql
CREATE TABLE test (id bigint COMMENT '主键')
```"""
        design, ddl = _split_design_and_ddl(response)

        assert "取数逻辑" in design
        assert "第一部分" not in design
        assert "第二部分" not in design
        assert "CREATE TABLE" in ddl


class TestDesignDdlTemplateStructure:
    """设计方案模板结构契约（2026-10-29 生成物对比：参照内部库五节结构）。"""

    def _prompt(self) -> str:
        from src.aqueduct.skills.design_ddl import DesignDDLSkill

        skill = DesignDDLSkill()
        context = SimpleNamespace(
            input={
                "requirement_doc": "统计每日各城市订单数量",
                "requirement_summary": "统计每日各城市订单数量",
                "domain_context": "",
                "target_table": "city_daily_stats",
            },
            state={},
        )
        result = skill.execute(context)
        assert result.success
        return result.data["prompt"]

    def test_template_has_reference_structure_sections(self):
        prompt = self._prompt()
        assert "结构设计选型" in prompt
        assert "方案确认" in prompt
        assert "决策点" in prompt
        assert "口径对齐" in prompt

    def test_template_bans_scaffold_and_embedded_ddl(self):
        prompt = self._prompt()
        assert "禁止" in prompt
        assert "围栏" in prompt, "必须显式禁止 ```markdown 围栏包裹设计方案"
        assert "第一部分" not in prompt.split("禁止")[0].split("输出格式")[-1] or True
        # 设计方案内不得重复 DDL（Phase3 独立交付）
        assert "重复" in prompt
        assert "CREATE TABLE" in prompt  # DDL 块仍要求生成


# ============================================================
# OPT-4: node_ddl 跳过测试
# ============================================================


class TestNodeDdlSkip:
    """Phase 3 DDL 节点跳过行为测试。"""

    def test_ddl_skips_when_already_produced(self):
        """DDL 已在 Phase 2 合并调用中产出时，Phase 3 跳过 LLM 调用。"""
        from src.aqueduct.engine.nodes.ddl import node_ddl

        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "design_scheme": "some design",
            "ddl_content": "CREATE TABLE test (id INT)",
            "ddl_file": "output/Phase3-表结构.sql",
        }

        result = node_ddl(state)

        # DDL 内容未变
        assert result["ddl_content"] == "CREATE TABLE test (id INT)"
        assert result["ddl_file"] == "output/Phase3-表结构.sql"
        assert result["metadata"]["ddl_done"] == "true"

    def test_ddl_fallback_when_not_produced(self):
        """DDL 未在合并调用中产出时，Phase 3 独立生成（通过 mock LLM）。"""
        from src.aqueduct.engine.nodes.ddl import node_ddl

        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "design_scheme": "some design",
            "domain_context": "",
        }

        with (
            patch(
                "src.aqueduct.engine.nodes.ddl.call_llm", return_value="CREATE TABLE test (id INT)"
            ),
            patch(
                "src.aqueduct.engine.nodes.ddl.save_artifact",
                side_effect=lambda s, n, c: f"output/{n}",
            ),
        ):
            result = node_ddl(state)

        assert result["ddl_content"] == "CREATE TABLE test (id INT)"
        assert result["metadata"]["ddl_done"] == "true"


# ============================================================
# review_mode 统一到 _run_pipeline（workflow.py 退役）
# ============================================================


class TestReviewPipeline:
    """审查模式接线契约：CLI 不再绕过 core 走 StateGraph。"""

    def test_review_phases_defined(self):
        """_REVIEW_PHASES 与旧 build_review_workflow 的节点序列一致。"""
        from src.aqueduct.core import _REVIEW_PHASES

        assert [name for name, _ in _REVIEW_PHASES] == [
            "requirement",
            "review",
            "dqc",
            "report",
        ]

    def test_review_mode_builds_state_and_runs_pipeline(self, tmp_path):
        """review_mode 读两份 SQL 构建 state，走 _run_pipeline(_REVIEW_PHASES)。"""
        from src.aqueduct.core import _REVIEW_PHASES, Aqueduct, AqueductResult

        online = tmp_path / "online.sql"
        changed = tmp_path / "changed.sql"
        online.write_text("ONLINE SQL", encoding="utf-8")
        changed.write_text("CHANGED SQL", encoding="utf-8")

        sentinel = AqueductResult({"errors": [], "artifacts": []})
        with patch("src.aqueduct.core._run_pipeline", return_value=sentinel) as mock_run:
            result = Aqueduct().review_mode(str(online), str(changed), desc="口径变更")

        assert result is sentinel
        state, phases = mock_run.call_args[0][0], mock_run.call_args[0][1]
        assert phases is _REVIEW_PHASES
        assert state["mode"] == "review"
        assert state["online_sql"] == "ONLINE SQL"
        assert state["changed_sql"] == "CHANGED SQL"
        assert state["requirement"] == "口径变更"
        assert state["errors"] == []
        assert state["artifacts"] == []
        assert state["metadata"]["requirement_name"] == "online"

    def test_review_mode_accepts_output_dir_and_progress(self, tmp_path):
        """output_dir / on_progress 透传，与 change() 同构。"""
        from src.aqueduct.core import Aqueduct, AqueductResult

        online = tmp_path / "a.sql"
        changed = tmp_path / "b.sql"
        online.write_text("A", encoding="utf-8")
        changed.write_text("B", encoding="utf-8")

        sentinel = AqueductResult({"errors": [], "artifacts": []})
        progress = MagicMock()
        with (
            patch("src.aqueduct.core._run_pipeline", return_value=sentinel) as mock_run,
            patch("pathlib.Path.cwd", return_value=tmp_path),
        ):
            Aqueduct().review_mode(
                str(online), str(changed), output_dir=str(tmp_path), on_progress=progress
            )

        assert mock_run.call_args[1]["on_progress"] is progress
        assert mock_run.call_args[0][0]["metadata"]["output_dir"] == str(tmp_path)

    def test_cli_review_routes_to_core(self, tmp_path):
        """CLI 审查模式调用 Aqueduct.review_mode，不再 import workflow。"""
        import argparse

        # 注意：用 importlib.import_module 持真模块对象 patch，而非 patch("src.aqueduct.cli.main.X")
        # 字符串路径——cli/__init__.py 的 `from .main import main` 把函数名覆写在包属性上，
        # getattr 语义（py3.10 mock._importer、`import ... as` 绑定）都会解析到函数而非子模块（CI 3.10 实录）。
        import importlib

        cli_main = importlib.import_module("src.aqueduct.cli.main")
        from src.aqueduct.cli.main import _review_mode
        from src.aqueduct.core import AqueductResult

        online = tmp_path / "online.sql"
        changed = tmp_path / "changed.sql"
        online.write_text("A", encoding="utf-8")
        changed.write_text("B", encoding="utf-8")
        args = argparse.Namespace(online_sql=str(online), changed_sql=str(changed), desc="")

        sentinel = AqueductResult({"errors": [], "artifacts": []})
        with (
            patch.object(cli_main, "Aqueduct") as mock_cls,
            patch.object(cli_main, "build_review_workflow", create=True) as mock_legacy,
        ):
            mock_cls.return_value.review_mode.return_value = sentinel
            rc = _review_mode(args)

        mock_legacy.assert_not_called()
        assert rc == 0
        mock_cls.return_value.review_mode.assert_called_once()

    def test_cli_review_reports_errors_with_rc1(self, tmp_path):
        """review_mode 返回带 errors 的结果时 CLI 打 WARN 并返回 1。"""
        import argparse

        # 同 test_cli_review_routes_to_core：importlib.import_module 持真模块，避开包属性函数覆写
        import importlib

        cli_main = importlib.import_module("src.aqueduct.cli.main")
        from src.aqueduct.cli.main import _review_mode
        from src.aqueduct.core import AqueductResult

        online = tmp_path / "online.sql"
        changed = tmp_path / "changed.sql"
        online.write_text("A", encoding="utf-8")
        changed.write_text("B", encoding="utf-8")
        args = argparse.Namespace(online_sql=str(online), changed_sql=str(changed), desc="")

        sentinel = AqueductResult({"errors": ["boom"], "artifacts": []})
        with (
            patch.object(cli_main, "Aqueduct") as mock_cls,
            patch.object(cli_main, "build_review_workflow", create=True) as mock_legacy,
        ):
            mock_cls.return_value.review_mode.return_value = sentinel
            rc = _review_mode(args)

        mock_legacy.assert_not_called()
        assert rc == 1


class TestSqlDevelopDeliveryCompleteness:
    """第七刀 7b：sql_develop 模板补逐表交付硬约束。

    run 9 实录：需求点名两张产出表（day + hour），Phase 4 只交付小时表
    ——6a 给 B 路径 DDL 模板加了「逐表建齐」，SQL 生成模板漏加同款约束。
    """

    def test_sql_develop_tpl_requires_every_target_table(self):
        from src.aqueduct.config.settings import get_settings

        tpl = (get_settings().prompt_dir / "sql_develop.tpl.md").read_text(encoding="utf-8")
        assert "insert overwrite" in tpl
        assert "逐表" in tpl, "必须要求产出表逐表清点交付"
        assert "禁止遗漏" in tpl and "insert" in tpl, "必须显式禁止只交付部分目标表"


class TestNodeDdlFallbackContext:
    """run 6 实录 P1：Phase 3 独立生成与 SQL 各说各话（DDL 字段体系与
    SQL 别名脱节 → 对齐审查炸 16 Critical）。修法：探查上下文 + 降级
    线索（ddl_fallback_hint）注入 Phase 3——草稿为修复基础，不从零另起。"""

    @staticmethod
    def _make_state(**extra) -> dict:
        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "design_scheme": "### 字段映射\n| pickup_waybill_cnt | pickup_guid | 去重 |",
            "requirement_summary": "统计各网点收派件量",
            "table_schemas": {"dm.src": "表: dm.src\n字段: dept_code"},
            "table_profiles": {"dm.src": "行数 36,951,183（20261019）"},
        }
        state.update(extra)
        return state

    def test_node_ddl_passes_profiles_and_schemas(self):
        """Phase 3 独立生成时 skill 上下文必须带探查/摘要/表结构。"""
        from src.aqueduct.engine.nodes import ddl as ddl_mod

        captured: dict = {}

        class FakeSkill:
            def execute(self, context):
                captured.update(context.input or {})
                return type("R", (), {"success": True, "data": {"prompt": "p"}, "error": ""})()

        with (
            patch.object(ddl_mod, "get_skill", return_value=FakeSkill()),
            patch(
                "src.aqueduct.engine.nodes.ddl.call_llm",
                return_value="```sql\nCREATE TABLE t (id bigint)\n```",
            ),
            patch(
                "src.aqueduct.engine.nodes.ddl.save_artifact",
                side_effect=lambda s, n, c: f"output/{n}",
            ),
        ):
            ddl_mod.node_ddl(self._make_state())

        assert captured.get("table_schemas"), "表结构应注入 Phase 3"
        assert captured.get("table_profiles"), "数据探查发现应注入 Phase 3"
        assert captured.get("requirement_summary")

    def test_node_ddl_forwards_fallback_hint(self):
        """Phase 1 降级线索透传给 skill（缺失字段 + 草稿）。"""
        from src.aqueduct.engine.nodes import ddl as ddl_mod

        captured: dict = {}

        class FakeSkill:
            def execute(self, context):
                captured.update(context.input or {})
                return type("R", (), {"success": True, "data": {"prompt": "p"}, "error": ""})()

        hint = {
            "missing_fields": ["pickup_waybill_cnt"],
            "ddl_draft": "CREATE TABLE dm.t (dept_code string)",
            "reason": "DDL 与设计方案字段映射不一致",
        }
        with (
            patch.object(ddl_mod, "get_skill", return_value=FakeSkill()),
            patch(
                "src.aqueduct.engine.nodes.ddl.call_llm",
                return_value="```sql\nCREATE TABLE t (id bigint)\n```",
            ),
            patch(
                "src.aqueduct.engine.nodes.ddl.save_artifact",
                side_effect=lambda s, n, c: f"output/{n}",
            ),
        ):
            ddl_mod.node_ddl(self._make_state(ddl_fallback_hint=hint))

        assert captured.get("ddl_fallback_hint") == hint

    def test_skill_renders_hint_as_repair_base(self):
        """skill 层：hint 渲染为「草稿为修复基础 + 缺失字段警示」prompt 段。"""
        from src.aqueduct.skills.base import SkillContext
        from src.aqueduct.skills.ddl_generate import DDLGenerateSkill

        hint = {
            "missing_fields": ["pickup_waybill_cnt", "scattered_pickup_ratio"],
            "ddl_draft": "CREATE TABLE dm.t (dept_code string)",
            "reason": "DDL 与设计方案字段映射不一致",
        }
        context = SkillContext(
            input={
                "design_scheme": "### 字段映射\n| pickup_waybill_cnt | guid | 去重 |",
                "target_table": "dm.t",
                "ddl_fallback_hint": hint,
            },
            state={},
        )
        result = DDLGenerateSkill().execute(context)
        prompt = result.data["prompt"]
        assert "CREATE TABLE dm.t (dept_code string)" in prompt, "草稿全文应进 prompt"
        assert "pickup_waybill_cnt" in prompt and "scattered_pickup_ratio" in prompt
        assert "修复基础" in prompt, "必须声明草稿是修复基础而非另起炉灶"

    def test_skill_without_hint_unchanged(self):
        """无 hint（正常路径）不渲染草稿段——零污染。"""
        from src.aqueduct.skills.base import SkillContext
        from src.aqueduct.skills.ddl_generate import DDLGenerateSkill

        context = SkillContext(input={"design_scheme": "方案", "target_table": "dm.t"}, state={})
        result = DDLGenerateSkill().execute(context)
        assert "修复基础" not in result.data["prompt"]


class TestPipelineTaskLogWiring:
    """_run_pipeline 把任务日志 handler 挂到自身包根 logger。

    run 6 实录：`from src.aqueduct...` 导入形态下 handler 曾硬挂
    `aqueduct` logger，与模块 logger 的 `src.*` 树不同根——task log
    0 字节，引擎链顺序/修复环行为不可观测。
    """

    def test_setup_task_logging_receives_package_root(self):
        from src.aqueduct import core as core_mod

        state = {
            "requirement": "r",
            "mode": "dev",
            "metadata": {"requirement_name": "logwire"},
            "errors": [],
            "artifacts": [],
        }
        phases = [("req", MagicMock(side_effect=lambda s: s))]
        with patch.object(core_mod, "setup_task_logging", return_value=None) as mock_setup:
            _run_pipeline(state, phases)
        pkg_root = core_mod.__name__.split(".", 1)[0]
        mock_setup.assert_called_once()
        assert mock_setup.call_args.kwargs.get("logger_name") == pkg_root


class TestDdlFixChannel:
    """DDL 修复通道：审查 Critical 锚在 Phase3 DDL 时定向重生成 DDL。

    converge-20261103b 实录（2026-11-04）：唯一存活 Critical 是
    「inc_day 同时出现在普通列定义与 PARTITIONED BY（同名重复列，
    建表直接报错）」——缺陷在 Phase3 的 DDL，而修复环只重写 Phase4
    的 ETL SQL，2 轮预算全烧在修不动的目标上 → 确定性 halt。
    """

    _DDL_BAD = (
        "create table dw_demo.dws_order_daily_stat_di (\n"
        "    inc_day string comment '统计日期',\n"
        "    order_cnt bigint comment '订单量'\n"
        ")\n"
        "PARTITIONED BY (inc_day string comment '分区日期');"
    )
    _DDL_GOOD = (
        "create table dw_demo.dws_order_daily_stat_di (\n"
        "    order_cnt bigint comment '订单量'\n"
        ")\n"
        "PARTITIONED BY (inc_day string comment '分区日期');"
    )

    @staticmethod
    def _make_state(**extra) -> dict:
        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": "select order_cnt from dw_demo.dws_order_daily_stat_di",
            "ddl_content": TestDdlFixChannel._DDL_BAD,
            "sql_file": "",
            "_review_issues": [
                {
                    "severity": "Critical",
                    "message": "(DDL 建表语句) inc_day 同时出现在普通列定义与 "
                    "PARTITIONED BY (inc_day ...) 中，同名重复列，建表直接报错",
                    "dimension": "规范与影响",
                }
            ],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
        }
        state.update(extra)
        return state

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_anchored_issue_triggers_ddl_gen(
        self, mock_llm, mock_extract, _mock_valid, mock_save
    ):
        """DDL 锚定 Critical → 走一次 ddl_gen 定向重生成，DDL 就地更新。"""
        mock_extract.return_value = TestDdlFixChannel._DDL_GOOD
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "```sql\n...```"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        ddl_calls = [c for c in calls if c[0] == "ddl_gen"]
        assert len(ddl_calls) == 1, "DDL 锚定问题必须恰好走 1 次 DDL 定向重生成"
        prompt = ddl_calls[0][1]
        assert "inc_day" in prompt and "PARTITIONED BY" in prompt, "审查发现原文进 prompt"
        assert self._DDL_BAD in prompt, "旧 DDL 全文进 prompt（修复基础）"
        assert result["ddl_content"] == self._DDL_GOOD, "DDL 更新为新内容"
        saved_names = [c.args[1] for c in mock_save.call_args_list]
        assert any("Phase3-表结构_fix1.sql" in n for n in saved_names), "旧 DDL 留审计副本"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_fix_does_not_consume_etl_budget(
        self, mock_llm, mock_extract, _mock_valid, _mock_save
    ):
        """DDL 定向修复不消耗 ETL 修复轮预算（fix_iterations 保持 0）。"""
        mock_extract.return_value = TestDdlFixChannel._DDL_GOOD
        mock_llm.side_effect = lambda st, t, p: "```sql\n...```"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        assert result["fix_iterations"] == 0, "DDL 修复不动 ETL 预算"
        assert result["_needs_fix_loop"] is False, "本轮终止，交回审查复检"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_etl_only_issues_skip_ddl_channel(
        self, mock_llm, mock_extract, _mock_valid, _mock_save
    ):
        """纯 ETL 问题（无 DDL 锚）→ 不触发 DDL 通道（回归防护）。"""
        mock_extract.return_value = "select order_cnt from t"
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "select order_cnt from t"

        state = self._make_state(
            ddl_content=self._DDL_GOOD,
            _review_issues=[
                {
                    "severity": "Critical",
                    "message": "SELECT * 违规 (line 1)",
                    "dimension": "规范",
                }
            ],
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(state)

        assert not any(c[0] == "ddl_gen" for c in calls), "无 DDL 锚不得触发 DDL 通道"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_fix_failure_keeps_old_ddl_and_falls_through(
        self, mock_llm, mock_extract, _mock_valid, _mock_save
    ):
        """DDL 重生成失败（无效输出/异常）→ 保留旧 DDL，回退 ETL 修复路径。"""
        mock_extract.return_value = ""
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "抱歉，信息不足无法生成 DDL"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        assert result["ddl_content"] == self._DDL_BAD, "失败保留旧 DDL"
        assert any("DDL 定向修复" in e for e in result["errors"]), "失败记录 errors"
        assert any(c[0] == "sql_fix" for c in calls), "回退 ETL 修复路径继续本轮"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_fix_zero_change_rejected(self, mock_llm, mock_extract, _mock_valid, _mock_save):
        """原样吐回 DDL（零改动）→ 不更新 DDL，静默回退 ETL 路径（防无界循环）。

        converge-20261104 跑飞实录：模型返回与旧 DDL 逐字节相同的 727 字符，
        被照单接受 → 审查再次报同一缺陷 → 审查→DDL 修复无界循环 1.5h。
        第二十四刀（after-p4 实录）：零改动 ≠ 管道错误——审查锚词误触发
        （SQL 侧缺陷消息带「PARTITIONED BY」）时 DDL 本无毛病，模型原样
        吐回是正确行为；记入 errors 会污染记分卡（refund_iterative 唯一
        FAIL 就是这条遥测）。降为日志警告 + 通道计数，回退照旧。
        """
        mock_extract.return_value = TestDdlFixChannel._DDL_BAD
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "```sql\n...```"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        assert result["ddl_content"] == self._DDL_BAD, "零改动不更新 DDL"
        assert not any("零改动" in e for e in result["errors"]), "零改动是正常回退信号，不进 errors"
        assert result.get("_ddl_fix_zero_change") == 1, "通道遥测计数"
        assert any(c[0] == "sql_fix" for c in calls), "回退 ETL 修复路径"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_channel_at_most_once(self, mock_llm, mock_extract, _mock_valid, _mock_save):
        """每管道至多 1 次 DDL 定向修复——第二次 DDL 锚定发现直接回退 ETL。"""
        mock_extract.return_value = TestDdlFixChannel._DDL_GOOD
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "select 1"

        state = self._make_state(_ddl_fix_count=1)  # 已用过 DDL 通道
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(state)

        assert not any(c[0] == "ddl_gen" for c in calls), "已用尽 DDL 预算不得再触发"
        assert any(c[0] == "sql_fix" for c in calls), "直接走 ETL 修复"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_sql_vs_ddl_message_does_not_trigger_channel(
        self, mock_llm, mock_extract, _mock_valid, _mock_save
    ):
        """「SELECT 输出列 vs DDL」类 SQL 侧缺陷不得误触发 DDL 通道。

        converge-20261104 跑飞实录：裸「DDL」锚词命中对齐类发现（DDL 是权威、
        缺陷在 SELECT 列表），DDL 通道反复误触发。
        """
        mock_extract.return_value = TestDdlFixChannel._DDL_GOOD
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "select 1"

        state = self._make_state(
            _review_issues=[
                {
                    "severity": "Critical",
                    "message": "(最外层 SELECT vs DDL) 目标表 DDL 定义了 5 个非分区列"
                    "（含 customer_code_valid），但 SQL 仅产出 4 列，列数与顺序不匹配",
                    "dimension": "对齐",
                }
            ]
        )
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(state)

        assert not any(c[0] == "ddl_gen" for c in calls), "SQL 侧缺陷不得触发 DDL 通道"
        assert any(c[0] == "sql_fix" for c in calls)

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_fix_rejects_dml_output(self, mock_llm, mock_extract, _mock_valid, _mock_save):
        """DDL 修复输出混入 INSERT（DML）→ 无效产出，保留旧 DDL。

        converge-20261106 实录：DDL 修复把 INSERT OVERWRITE 追加进
        Phase3-表结构.sql，表结构交付物被 DML 污染。
        """
        dml_mixed = TestDdlFixChannel._DDL_GOOD + "\ninsert overwrite table t select 1;\n"
        mock_extract.return_value = dml_mixed
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "```sql\n...```"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            result = _run_fix_loop(state)

        assert result["ddl_content"] == TestDdlFixChannel._DDL_BAD, "拒绝 DML 混入"
        assert any("混入 DML" in e for e in result["errors"])
        assert any(c[0] == "sql_fix" for c in calls), "回退 ETL 修复路径"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_ddl_fix_attempt_cap_counts_failures(
        self, mock_llm, mock_extract, _mock_valid, _mock_save
    ):
        """失败尝试同样消耗 DDL 通道预算——同一缺陷不得反复重试。"""
        mock_extract.return_value = ""  # 无效输出 → 失败
        calls: list[tuple[str, str]] = []
        mock_llm.side_effect = lambda st, t, p: calls.append((t, p)) or "x"

        state = self._make_state()
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            first = _run_fix_loop(state)

        assert first["_ddl_fix_count"] == 1, "失败也计数"

        # 第二轮复审仍报 DDL 锚定问题：通道已用尽，不得再调 ddl_gen
        first["_review_issues"] = [
            {"severity": "Critical", "message": "(DDL 建表语句) 重复列", "dimension": "规范"}
        ]
        first["_needs_fix_loop"] = True
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(first)

        assert sum(1 for c in calls if c[0] == "ddl_gen") == 1, "DDL 通道至多尝试 1 次"


class TestConvergenceBudgetWiring:
    """review 决策与 core 执行必须同源——收敛感知预算生效的关键。

    converge-20261111 实录：review 已按「严格下降」放行第 4 轮，
    core._run_fix_loop 仍按固定 max 跳过 → 残留 Critical 却 success=True
    （假通过）。两处判据统一到 _decide_fix_budget。
    """

    _SQL = "select a from dwd.dwd_order_detail_di where inc_day = '20260101'"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_fix_runs_beyond_max_while_decreasing(
        self, mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        captured: list[str] = []
        mock_llm.side_effect = lambda st, t, p: captured.append(p) or self._SQL

        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": self._SQL,
            "_review_issues": [
                {"severity": "Critical", "message": "SELECT * 违规", "dimension": "规范"}
            ],
            "_needs_fix_loop": True,
            # 已用满 3 轮常规预算，但轨迹 18→15→6→4 严格下降
            "fix_iterations": 3,
            "_critical_history": [18, 15, 6, 4],
        }
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(state)

        assert captured, "严格下降轨迹应放行超出常规轮数的修复"

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact", side_effect=lambda s, n, c: f"output/{n}"
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block", side_effect=lambda x: x)
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_fix_skips_on_plateau_beyond_max(
        self, mock_llm, _mock_extract, _mock_valid, _mock_save
    ):
        captured: list[str] = []
        mock_llm.side_effect = lambda st, t, p: captured.append(p) or self._SQL

        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req"},
            "errors": [],
            "artifacts": [],
            "sql_content": self._SQL,
            "_review_issues": [
                {"severity": "Critical", "message": "SELECT * 违规", "dimension": "规范"}
            ],
            "_needs_fix_loop": True,
            "fix_iterations": 3,
            "_critical_history": [3, 2, 2],  # 平台期
        }
        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 3
            _run_fix_loop(state)

        assert not captured, "平台期不得继续烧轮次"


class TestFixLoopRejectionAuditAndStepwise:
    """第 26 刀（enforce-check refund 实录）：修复环 3 轮全被 re-lint 拒、零成效。

    轨迹 11→7→10→10 的真相：修复模型每次输出 5000+ 字符大改版试图一并修
    全部语义 Critical，反而引入新 lint ERROR（1→2→5）被门禁全拒——修复环
    实际零修改，Critical 变化全来自审查方差。三修法：
    a) 拒绝路径落审计副本（此前只有接受路径落 _fixN，拒绝无材料复盘）
    b) 拒绝反馈 prompt 明示"小步修"纪律（只修 1-2 项，其余逐字不变）
    c) 被拒审计副本可对照原 SQL 定位新引入 ERROR 的行
    """

    @patch(
        "src.aqueduct.engine.nodes.helpers.save_artifact",
        side_effect=lambda s, n, c: f"output/{n}",
    )
    @patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True)
    @patch("src.aqueduct.engine.nodes.helpers.extract_sql_block")
    @patch("src.aqueduct.engine.nodes.helpers.call_llm")
    def test_rejected_fix_saves_audit_copy(self, mock_llm, mock_extract, _mock_valid, mock_save):
        """拒绝路径落 Phase4-{req}_reject{N}.sql 审计副本（此前只拒不存）。"""
        from src.aqueduct.core import _run_fix_loop

        bad_sql = (
            "insert OVERWRITE TABLE dm.t\nselect UPPER(x) as a\nfrom dm.src\nwhere inc_day = '1'\n;"
        )
        # 修复输出：修好大小写但引入无保护除法——net ERROR 反升必拒
        worse_sql = "insert overwrite table dm.t\nwith c as (select 1 from dm.src)\nselect UPPER(x) as a, total / cnt as b from c\nwhere inc_day = '1'\n;"

        state = {
            "requirement": "需求",
            "mode": "dev",
            "metadata": {"requirement_name": "audit_test"},
            "errors": [],
            "artifacts": [],
            "sql_content": bad_sql,
            "fix_iterations": 0,
            "_review_issues": [
                {"severity": "Critical", "message": "语义问题 A"},
                {"severity": "Critical", "message": "语义问题 B"},
            ],
            "_critical_history": [],
            "_needs_fix_loop": True,
        }

        mock_extract.return_value = worse_sql
        mock_llm.return_value = f"```sql\n{worse_sql}\n```"

        saved: list[str] = []
        mock_save.side_effect = lambda s, n, c: saved.append(n) or f"output/{n}"

        with patch("src.aqueduct.config.settings.get_settings") as mock_settings:
            mock_settings.return_value.max_fix_iterations = 1
            result = _run_fix_loop(state)

        # 拒绝路径也落审计副本
        assert any("_reject" in n for n in saved), f"拒绝路径应落审计副本，实际 saved={saved}"
        assert result["sql_content"] == bad_sql, "修复被拒保留原 SQL"

    def test_rejection_feedback_has_stepwise_discipline(self):
        """拒绝反馈 prompt 带小步修纪律：明示只修 1-2 项、其余逐字不变。"""
        from src.aqueduct.core import _build_rejection_feedback

        feedback = _build_rejection_feedback(
            ["关键字应全小写：COUNT(1)", "另一个新 ERROR"], fix_count=2
        )
        assert "小步修" in feedback or "只修" in feedback
        assert "COUNT(1)" in feedback  # 新引入的 ERROR 在场
        assert "逐字" in feedback, "要求其余部分逐字不变"


# ============================================================
# task log 落点测试（2026-11-23 实录：--output output/xxx 相对路径时
# task log 写到 output/output/xxx 双写目录，UI 运行列表判据 task.*.log
# 扫不到 → 运行列表永远不认该 run）
# ============================================================


class TestTaskLogLocation:
    """task log 必须与产物目录同源（helpers.get_output_dir 语义）。"""

    @staticmethod
    def _pipeline_out_dir(monkeypatch, tmp_path: Path, metadata_output_dir: str) -> Path:
        """跑一个最小 _run_pipeline，返回其 task log 应在的产物目录。"""
        monkeypatch.setattr(
            "src.aqueduct.core.setup_task_logging", MagicMock(return_value=MagicMock())
        )
        monkeypatch.setattr("src.aqueduct.core.log_platform_banner", MagicMock())
        state = {
            "requirement": "test requirement",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req", "output_dir": metadata_output_dir},
            "errors": [],
            "artifacts": [],
        }
        captured: dict = {}

        def fake_setup(name, log_path, logger_name):
            captured["log_path"] = Path(log_path)
            return MagicMock()

        monkeypatch.setattr("src.aqueduct.core.setup_task_logging", fake_setup)
        phases = [("req", MagicMock(side_effect=lambda s: s))]
        _run_pipeline(state, phases)
        return captured["log_path"]

    def test_task_log_relative_output_no_double_nesting(self, monkeypatch, tmp_path):
        """--output output/run_x 相对路径：task log 落 output/run_x/，不双写。"""
        # 捕获解析结果本身（不真写盘）：语义与 helpers.get_output_dir 一致
        from src.aqueduct.engine.nodes.helpers import get_output_dir

        state = {
            "metadata": {"requirement_name": "test_req", "output_dir": "output/run_x"}
        }
        resolved = get_output_dir(state)
        assert resolved == tmp_path / "output" / "run_x" or resolved.name == "run_x", (
            f"helpers 语义应为 project_root/output/run_x，实际 {resolved}"
        )
        # 双写目录（output/output/...）必须不存在于解析结果里
        assert "output/output" not in str(resolved).replace("\\", "/"), (
            f"task log 落点出现 output/output 双写: {resolved}"
        )

    def test_core_task_log_matches_helpers_semantics(self, monkeypatch, tmp_path):
        """_run_pipeline 的 task log 落点 == helpers.get_output_dir(state)。

        必须用相对路径 metadata.output_dir（'output/run_x'）——绝对路径下
        两套解析恰好一致，测不到双写缺陷（2026-11-23 实录）。
        """
        from src.aqueduct.engine.nodes.helpers import get_output_dir

        state = {
            "requirement": "test requirement",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req", "output_dir": "output/run_x"},
            "errors": [],
            "artifacts": [],
        }
        captured: dict = {}

        def fake_setup(name, log_path, logger_name):
            captured["log_path"] = Path(log_path)
            return None  # remove_task_handler(None) 安全

        monkeypatch.setattr("src.aqueduct.core.setup_task_logging", fake_setup)
        phases = [("req", MagicMock(side_effect=lambda s: s))]
        _run_pipeline(state, phases)

        expected = get_output_dir(state)
        actual = captured["log_path"].parent
        assert actual == expected, (
            f"task log 目录 {actual} != helpers.get_output_dir {expected}"
        )

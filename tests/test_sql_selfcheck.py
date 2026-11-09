"""TODO-8 Phase 4 生成自检循环测试。

linter Critical 留到审查侧的成本链：review(~13min) 发现 → sql_fix →
re-review(~13min)——一次本地零 token 可判定的违规要付两轮审查。生成端
在 _auto_validate 后就地自修正（一次 sql_fix），试跑/血缘/成本与审查
都基于修复后的 SQL。

守护：仅 ERROR 级触发（与 review 侧 ERROR→Critical 映射同口径）；
修复必须让 ERROR 数严格下降才接受，否则回退原 SQL；轮数上限
AQUEDUCT_SQL_SELF_FIX_ROUNDS（默认 1，0=关闭）；修不动保持原状——
审查侧 P1-2 现场复检门禁照常兜底，语义不变。
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.aqueduct.config.settings import get_settings
from src.aqueduct.engine.nodes.sql import _self_check_fix, node_sql


@pytest.fixture(autouse=True)
def _hive_only_trial_chain(monkeypatch):
    """试跑引擎链 spark→hive 会让按调用次数出牌的假 executor 计数错位；
    本文件测修复环/重试/门禁逻辑，与引擎管道正交（引擎链有专属测试
    TestTrialEngineChain）——钉住 hive 单引擎保持原语义。"""
    import src.aqueduct.utils.sql_engine as _se

    monkeypatch.setattr(_se, "TRIAL_CHAIN", ("hive",))


@pytest.fixture
def fresh_settings():
    """每个测试前后清空 settings 缓存，确保环境变量修改生效。"""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _vr(*messages: str) -> dict:
    """构造 validation_result：每条 message 一个 ERROR issue。"""
    return {
        "issues": [
            {"level": "ERROR", "message": m, "line": 10 + i} for i, m in enumerate(messages)
        ],
    }


class TestSelfCheckSetting:
    """sql_self_fix_rounds 配置。"""

    def test_default_is_one(self, fresh_settings, monkeypatch):
        monkeypatch.delenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", raising=False)
        assert get_settings().sql_self_fix_rounds == 1

    def test_env_override(self, fresh_settings, monkeypatch):
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "2")
        assert get_settings().sql_self_fix_rounds == 2

    def test_zero_disables(self, fresh_settings, monkeypatch):
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "0")
        assert get_settings().sql_self_fix_rounds == 0


class TestSelfCheckFix:
    """_self_check_fix：linter ERROR 就地自修正。"""

    @staticmethod
    def _make_state(tmp_path: Path, vr: dict) -> dict:
        canonical = tmp_path / "Phase4-test.sql"
        canonical.write_text("select 1 as original", encoding="utf-8")
        return {
            "requirement": "需求",
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": "select 1 as original",
            "sql_file": "output/test/Phase4-test.sql",
            "validation_result": vr,
        }

    @staticmethod
    def _patches(tmp_path: Path, validate_queue: list[dict]):
        """返回 patch 上下文集合：可控复检 + 规范路径解析 + 审计副本记录。"""
        saved: list[str] = []
        validate_calls: list[str] = []

        def fake_validate(st, _path):
            validate_calls.append("validate")
            if validate_queue:
                st["validation_result"] = validate_queue.pop(0)

        return saved, validate_calls, fake_validate

    def test_no_error_no_fix(self, tmp_path, fresh_settings, monkeypatch):
        """无 ERROR（仅 WARN/无 issue）→ 不触发修复。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(
            tmp_path, {"issues": [{"level": "WARN", "message": "w", "line": 1}]}
        )
        saved, _, fake_validate = self._patches(tmp_path, [])

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm") as llm,
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
        ):
            _self_check_fix(state)

        llm.assert_not_called()
        assert state["sql_content"] == "select 1 as original"
        assert saved == []

    def test_error_triggers_fix_accepted(self, tmp_path, fresh_settings, monkeypatch):
        """1 个 ERROR → sql_fix 修复 → 复检清零 → 接受（state+规范文件+审计副本）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("除法未判零"))
        saved, validate_calls, fake_validate = self._patches(tmp_path, [{"issues": []}])
        canonical = tmp_path / "Phase4-test.sql"

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nselect 1 fixed\n```"
            ) as llm,
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value="select 1 fixed"),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert llm.call_count == 1
        # prompt 携带违规信息与原 SQL
        prompt = llm.call_args[0][2]
        assert "除法未判零" in prompt
        assert "select 1 as original" in prompt
        # 接受：state 与规范文件更新，审计副本落盘
        assert state["sql_content"] == "select 1 fixed"
        assert canonical.read_text(encoding="utf-8") == "select 1 fixed"
        assert saved == ["Phase4-test_selffix1.sql"]
        # 修复后复检一次
        assert validate_calls == ["validate"]

    def test_fix_rejected_when_not_improved(self, tmp_path, fresh_settings, monkeypatch):
        """修复后 ERROR 未降反升 → 回退原 SQL，规范文件与复检结果还原。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("e1", "e2"))
        # 复检队列：修复后更差（3 个）→ 回退还原（原 2 个）
        saved, validate_calls, fake_validate = self._patches(
            tmp_path, [_vr("e1", "e2", "e3"), _vr("e1", "e2")]
        )
        canonical = tmp_path / "Phase4-test.sql"

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nbad\n```"),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value="select bad"),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == "select 1 as original"
        assert canonical.read_text(encoding="utf-8") == "select 1 as original"
        # 复检两次：修复后一次 + 回退还原一次
        assert len(validate_calls) == 2

    def test_patch_response_applied_to_original(self, tmp_path, fresh_settings, monkeypatch):
        """run 13 实录（第十一刀 11a）：自检轮 LLM 遵模板输出补丁块 →
        逐块应用到原 SQL（旧 extract 路径判"输出无效"，自检层报废）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("除法未判零"))
        saved, validate_calls, fake_validate = self._patches(tmp_path, [{"issues": []}])
        canonical = tmp_path / "Phase4-test.sql"

        patch_response = (
            "修复除法未判零：\n"
            "<<<<<<< SEARCH\n"
            "select 1 as original\n"
            "=======\n"
            "select case when cnt = 0 then null else 1 end as original\n"
            ">>>>>>> REPLACE"
        )
        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value=patch_response),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        expected = "select case when cnt = 0 then null else 1 end as original"
        assert state["sql_content"] == expected, "补丁块应用到原 SQL，未改动区域逐字节保留"
        assert canonical.read_text(encoding="utf-8") == expected
        assert saved == ["Phase4-test_selffix1.sql"]
        assert validate_calls == ["validate"], "补丁接受后照常复检"

    def test_patch_response_search_not_found_keeps_original(
        self, tmp_path, fresh_settings, monkeypatch
    ):
        """自检轮补丁块 SEARCH 0 次命中 → 保持原 SQL 交审查侧兜底（歧义不猜测）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("除法未判零"))
        saved, _, fake_validate = self._patches(tmp_path, [])

        patch_response = (
            "<<<<<<< SEARCH\nselect nonexistent from nowhere\n=======\nselect 1\n>>>>>>> REPLACE"
        )
        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value=patch_response),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == "select 1 as original", "失配保持原 SQL"
        assert saved == [], "不落审计副本（修复未应用）"

    def test_llm_failure_keeps_original(self, tmp_path, fresh_settings, monkeypatch):
        """sql_fix LLM 调用失败 → 吞异常保持原 SQL（自检降级不炸管道）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("e1"))
        saved, validate_calls, fake_validate = self._patches(tmp_path, [])
        canonical = tmp_path / "Phase4-test.sql"

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                side_effect=RuntimeError("LLM 超时"),
            ),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)  # 不抛

        assert state["sql_content"] == "select 1 as original"
        assert saved == []
        assert validate_calls == []  # LLM 失败不触发复检

    def test_invalid_fix_output_keeps_original(self, tmp_path, fresh_settings, monkeypatch):
        """修复输出非有效 SQL → 保持原 SQL，不写盘不复检。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._make_state(tmp_path, _vr("e1"))
        saved, validate_calls, fake_validate = self._patches(tmp_path, [])
        canonical = tmp_path / "Phase4-test.sql"

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value="垃圾输出"),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value="垃圾输出"),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=False),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == "select 1 as original"
        assert canonical.read_text(encoding="utf-8") == "select 1 as original"
        assert saved == []
        assert validate_calls == []

    def test_rounds_zero_disables(self, tmp_path, fresh_settings, monkeypatch):
        """rounds=0 → 有 ERROR 也不触发（开关锚定）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "0")
        state = self._make_state(tmp_path, _vr("e1"))
        saved, _, fake_validate = self._patches(tmp_path, [])

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm") as llm,
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
        ):
            _self_check_fix(state)

        llm.assert_not_called()
        assert saved == []

    def test_two_rounds_progress_to_clean(self, tmp_path, fresh_settings, monkeypatch):
        """rounds=2：2 ERROR → 修复一轮降 1 → 再修复清零，两份审计副本。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "2")
        state = self._make_state(tmp_path, _vr("e1", "e2"))
        saved, validate_calls, fake_validate = self._patches(tmp_path, [_vr("e2"), {"issues": []}])
        canonical = tmp_path / "Phase4-test.sql"
        fixed_outputs = iter(["select fixed1", "select fixed2"])

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nx\n```") as llm,
            patch(
                "src.aqueduct.engine.nodes.sql.extract_sql_block",
                side_effect=lambda _r: next(fixed_outputs),
            ),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert llm.call_count == 2
        assert state["sql_content"] == "select fixed2"
        assert canonical.read_text(encoding="utf-8") == "select fixed2"
        assert saved == ["Phase4-test_selffix1.sql", "Phase4-test_selffix2.sql"]
        assert validate_calls == ["validate", "validate"]  # 每轮接受后复检一次

    def test_failed_round_consumes_budget_and_retries(self, tmp_path, fresh_settings, monkeypatch):
        """run 20 实录（第十五刀靶 B）：修复失败（ERROR 未下降）回退后消耗
        1 轮继续循环——原实现直接 return，1 次失败尝试烧光全部预算
        （AQUEDUCT_SQL_SELF_FIX_ROUNDS=3 的轮 2/3 从未执行）。
        rounds=2：轮 1 修复未改善回退，轮 2 修复生效清零。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "2")
        state = self._make_state(tmp_path, _vr("e1", "e2"))
        # 复检队列：轮1 试接受(3) → 回退还原(2) → 轮2 接受(0)
        saved, validate_calls, fake_validate = self._patches(
            tmp_path, [_vr("e1", "e2", "e3"), _vr("e1", "e2"), {"issues": []}]
        )
        canonical = tmp_path / "Phase4-test.sql"
        fixed_outputs = iter(["select bad1", "select fixed2"])

        with (
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nx\n```") as llm,
            patch(
                "src.aqueduct.engine.nodes.sql.extract_sql_block",
                side_effect=lambda _r: next(fixed_outputs),
            ),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert llm.call_count == 2, "失败轮消耗 1 轮预算，轮 2 继续重试"
        assert state["sql_content"] == "select fixed2", "轮 2 修复被接受"
        assert canonical.read_text(encoding="utf-8") == "select fixed2"
        # 轮 1 失败副本（审计存档）+ 轮 2 接受副本
        assert saved == ["Phase4-test_selffix1.sql", "Phase4-test_selffix2.sql"]
        # 复检 3 次：轮1 试接受 + 轮1 回退还原 + 轮2 接受
        assert len(validate_calls) == 3


class TestTrialSelfFix:
    """第十六/十七刀：试跑硬失败（分区超限 / 幻觉表）定向自修。

    第十六刀（run 22 实录）：分区超限自修；第十七刀（run 23 实录）泛化为
    试跑定向自修：(a) 幻觉表（Table not found）同样可自愈——prompt 注入
    table_schemas 真实表清单，强制换表或删逻辑；(b) 接受门禁按错误类别
    分桶（partition/table/other）——分区修好但残留其他类错误=部分改善应
    接受（run 23：全有全无门禁否决了分区已修好的 SQL）；(c) 分区 prompt
    静态点名缺 inc_day 的表引用。修后复跑经分桶门禁且 linter 复检无 ERROR
    才接受；仅一轮，失败保持原状（试跑结果照旧记录）。
    """

    _SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u where u.is_deleted = 0"
    )
    _PARTITION_ERR = (
        "SELECT #1: 任务执行失败: FAILED: Hive Internal Error: "
        "com.sf.bdp.hive.hooks.PartitionOverLimitException"
        "(can only query max 400 partition,but current query partitions is 1455)"
    )
    _FIXED_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u "
        "where u.is_deleted = 0 and u.inc_day = '20260601'"
    )
    _TABLE_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from dw.dw_first_working_detail_tmp20260507 u where u.is_deleted = 0"
    )
    _TABLE_ERR = (
        "FAILED: SemanticException [Error 10001]: "
        "Table not found 'dw_first_working_detail_tmp20260507'"
    )
    _TABLE_FIXED_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u "
        "where u.is_deleted = 0 and u.inc_day = '20260601'"
    )
    _OTHER_ERR = "SELECT #1: 任务执行失败: FAILED: RuntimeException: 无关执行错误"
    _SQL_MULTI = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u where u.is_deleted = 0"
        ";\n"
        "insert overwrite table dw.t2 partition (inc_day = '${bizdate}')\n"
        "select x.name from dw.dw_first_working_detail_tmp20260507 x where x.is_deleted = 0"
    )
    _PARTIAL_FIXED_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u "
        "where u.is_deleted = 0 and u.inc_day = '20260601'"
        ";\n"
        "insert overwrite table dw.t2 partition (inc_day = '${bizdate}')\n"
        "select x.name from dw.dw_first_working_detail_tmp20260507 x where x.is_deleted = 0"
    )

    @staticmethod
    def _make_state(tmp_path: Path, sql: str | None = None) -> dict:
        sql = sql if sql is not None else TestTrialSelfFix._SQL
        canonical = tmp_path / "Phase4-test.sql"
        canonical.write_text(sql, encoding="utf-8")
        return {
            "requirement": "需求",
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": sql,
            "sql_file": "output/test/Phase4-test.sql",
            "table_schemas": {
                "ods_rmds.tb_res_user": "-- 用户表\nname string",
                "dwd.trade_order_di": "-- 交易订单\norder_id string",
            },
            "validation_result": {"issues": []},
        }

    @staticmethod
    def _executor(exec_results: list[bool], error: str):
        return TestTrialSelfFix._executor_seq([(ok, error) for ok in exec_results])

    @staticmethod
    def _executor_seq(results: list[tuple[bool, str]]):
        calls = {"n": 0}

        class _T:
            def execute(self, **kwargs):
                ok, err = results[min(calls["n"], len(results) - 1)]
                calls["n"] += 1
                return type("R", (), {"success": ok, "error": None if ok else err})()

        return _T()

    @staticmethod
    def _run(state, tmp_path, executor, llm_side_effect, validate_queue):
        """跑 _auto_trial_run，返回 (llm_calls, saved, validate_calls)。"""
        canonical = tmp_path / "Phase4-test.sql"
        llm_calls: list[str] = []
        saved: list[str] = []
        validate_calls: list[str] = []

        def fake_llm(_st, task_type, prompt):
            llm_calls.append(prompt)
            if isinstance(llm_side_effect, Exception):
                raise llm_side_effect
            return llm_side_effect

        def fake_validate(st, _path):
            validate_calls.append("validate")
            if validate_queue:
                st["validation_result"] = validate_queue.pop(0)

        adapter = MagicMock()
        adapter.has_capability.return_value = True

        with (
            patch("src.aqueduct.platform.get_platform_adapter", return_value=adapter),
            patch("src.aqueduct.tools.registry.get_tool", return_value=executor),
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                side_effect=fake_llm,
            ),
            patch(
                "src.aqueduct.engine.nodes.sql._auto_validate",
                side_effect=fake_validate,
            ),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch(
                "src.aqueduct.engine.nodes.sql._resolve_sql_path",
                return_value=canonical,
            ),
        ):
            from src.aqueduct.engine.nodes.sql import _auto_trial_run

            _auto_trial_run(state, "output/test/Phase4-test.sql")

        return llm_calls, saved, validate_calls

    def test_partition_over_limit_fix_accepted(self, tmp_path):
        """分区超限 → 定向自修 → 复跑通过 + linter 干净 → 接受（回写+审计副本）。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False, True], self._PARTITION_ERR)

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{self._FIXED_SQL}\n```", [{"issues": []}]
        )

        assert llm_calls, "分区超限必须触发定向自修 LLM 调用"
        prompt = llm_calls[0]
        assert "PartitionOverLimit" in prompt  # 错误信息在场
        assert "inc_day" in prompt  # 分区硬规则在场
        assert self._SQL in prompt  # 原 SQL 在场
        assert "400" in prompt  # 平台分区上限背景在场
        # 接受：state 与规范文件更新，审计副本落盘
        assert state["sql_content"] == self._FIXED_SQL
        assert (tmp_path / "Phase4-test.sql").read_text(encoding="utf-8") == self._FIXED_SQL
        assert "Phase4-test_trialfix.sql" in saved
        # 试跑结果更新为修复后的复跑（通过）
        assert state["trial_run_result"]["passed"] == 1
        assert state["trial_run_result"]["errors"] == []
        # 接受前 linter 复检一次
        assert validate_calls == ["validate"]

    def test_partition_fix_rejected_when_retrial_still_fails(self, tmp_path):
        """修复后复跑同类别错误未减少 → 保持原 SQL，试跑结果维持首次记录。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False, False], self._PARTITION_ERR)

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{self._FIXED_SQL}\n```", []
        )

        assert len(llm_calls) == 1  # 仅一轮，不重试
        assert state["sql_content"] == self._SQL
        assert (tmp_path / "Phase4-test.sql").read_text(encoding="utf-8") == self._SQL
        assert "Phase4-test_trialfix.sql" not in saved
        assert validate_calls == []
        assert state["trial_run_result"]["passed"] == 0
        assert state["trial_run_result"]["errors"]  # 原样记录

    def test_non_selffixable_error_no_fix(self, tmp_path):
        """不可自愈类试跑错误（语法等）→ 不触发定向自修（走既有门禁）。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False], "ParseException: 语法错误 near 'form'")

        llm_calls, saved, validate_calls = self._run(state, tmp_path, executor, "x", [])

        assert llm_calls == []
        assert "Phase4-test_trialfix.sql" not in saved
        assert validate_calls == []
        assert state["sql_content"] == self._SQL

    def test_partition_fix_llm_failure_keeps_original(self, tmp_path):
        """LLM 调用失败 → 保持原 SQL，试跑结果照旧记录。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False], self._PARTITION_ERR)

        llm_calls, saved, _validate_calls = self._run(
            state, tmp_path, executor, RuntimeError("网关炸了"), []
        )

        assert len(llm_calls) == 1
        assert state["sql_content"] == self._SQL
        assert "Phase4-test_trialfix.sql" not in saved
        assert state["trial_run_result"]["errors"]

    def test_partition_fix_rolled_back_on_linter_error(self, tmp_path):
        """复跑通过但修复引入 linter ERROR → 回退原 SQL 并还原校验结果。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False, True], self._PARTITION_ERR)

        llm_calls, saved, validate_calls = self._run(
            state,
            tmp_path,
            executor,
            f"```sql\n{self._FIXED_SQL}\n```",
            [{"issues": [{"level": "ERROR", "message": "除法未判零", "line": 3}]}, {"issues": []}],
        )

        assert len(llm_calls) == 1
        assert state["sql_content"] == self._SQL  # 回退
        assert (tmp_path / "Phase4-test.sql").read_text(encoding="utf-8") == self._SQL
        # 审计副本已留痕（与 _self_check_fix 同语义：失败尝试不抹除）
        assert "Phase4-test_trialfix.sql" in saved
        # 复检两次：接受尝试一次 + 回退还原一次
        assert len(validate_calls) == 2
        assert state["trial_run_result"]["passed"] == 0  # 保持首次（失败）记录

    def test_table_not_found_fix_accepted(self, tmp_path):
        """第十七刀(a)：幻觉表 → 定向自修，prompt 注入真实表清单 → 换表后接受。"""
        state = self._make_state(tmp_path, self._TABLE_SQL)
        executor = self._executor([False, True], self._TABLE_ERR)

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{self._TABLE_FIXED_SQL}\n```", [{"issues": []}]
        )

        assert llm_calls, "Table not found 必须触发定向自修 LLM 调用"
        prompt = llm_calls[0]
        assert "Table not found" in prompt  # 错误信息在场
        assert "ods_rmds.tb_res_user" in prompt  # 真实表清单注入
        assert "dwd.trade_order_di" in prompt
        assert self._TABLE_SQL in prompt  # 原 SQL 在场
        # 第十八刀(a) run 24 实录：换表要求必须连带分区规则——run 24 模型换表
        # 成功（table 1→0）但换上的裸表撞分区钩子（partition 0→1），一错换一错
        assert "换上的表必须带 inc_day 分区过滤" in prompt
        # 接受：换表 SQL 回写 + 审计副本落盘
        assert state["sql_content"] == self._TABLE_FIXED_SQL
        assert "Phase4-test_trialfix.sql" in saved
        assert state["trial_run_result"]["passed"] == 1
        assert validate_calls == ["validate"]

    def test_partition_prompt_names_unfiltered_tables(self, tmp_path):
        """第十七刀(c)：分区 prompt 静态点名缺 inc_day 的表引用（构造性锚点）。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False, True], self._PARTITION_ERR)

        llm_calls, _saved, _v = self._run(
            state, tmp_path, executor, f"```sql\n{self._FIXED_SQL}\n```", [{"issues": []}]
        )

        prompt = llm_calls[0]
        assert "未检测到 inc_day 分区过滤" in prompt
        # 原 SQL 里出现一次，锚点点名再出现一次
        assert prompt.count("ods_rmds.tb_res_user") >= 2

    def test_partial_improvement_accepted(self, tmp_path):
        """第十七刀(b) run 23 实录：分区修好但残留 table 类错误 = 部分改善，接受。"""
        state = self._make_state(tmp_path, self._SQL_MULTI)
        executor = self._executor_seq(
            [
                (False, self._PARTITION_ERR),  # 首次试跑 SELECT #1：分区超限
                (False, self._TABLE_ERR),  # 首次试跑 SELECT #2：幻觉表
                (True, ""),  # 复跑 SELECT #1：已修好
                (False, self._TABLE_ERR),  # 复跑 SELECT #2：仍幻觉表
            ]
        )

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{self._PARTIAL_FIXED_SQL}\n```", [{"issues": []}]
        )

        assert len(llm_calls) == 1
        # 部分改善应被接受（原门禁全有全无会否决）
        assert state["sql_content"] == self._PARTIAL_FIXED_SQL
        assert "Phase4-test_trialfix.sql" in saved
        # 试跑结果=复跑的部分通过记录
        assert state["trial_run_result"]["passed"] == 1
        assert len(state["trial_run_result"]["errors"]) == 1
        assert "Table not found" in state["trial_run_result"]["errors"][0]
        assert validate_calls == ["validate"]

    def test_category_worse_rejected(self, tmp_path):
        """分区修好但引入新类别错误（幻觉表）→ not_worse 不满足 → 拒绝保持原状。"""
        state = self._make_state(tmp_path)
        worse_sql = self._TABLE_SQL  # 去掉分区过滤 + 换成幻觉表
        executor = self._executor_seq([(False, self._PARTITION_ERR), (False, self._TABLE_ERR)])

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{worse_sql}\n```", []
        )

        assert len(llm_calls) == 1
        assert state["sql_content"] == self._SQL
        assert "Phase4-test_trialfix.sql" not in saved
        assert validate_calls == []
        assert state["trial_run_result"]["passed"] == 0

    def test_minified_output_rejected(self, tmp_path):
        """修复输出长度 < 原 SQL 一半（丢逻辑嫌疑）→ 直接拒绝，不进入复跑。"""
        state = self._make_state(tmp_path)
        executor = self._executor([False], self._PARTITION_ERR)

        llm_calls, saved, validate_calls = self._run(
            state,
            tmp_path,
            executor,
            "```sql\ninsert overwrite table dw.t partition (inc_day = 'x')\nselect 1\n```",
            [],
        )

        assert len(llm_calls) == 1
        assert state["sql_content"] == self._SQL
        assert "Phase4-test_trialfix.sql" not in saved
        assert validate_calls == []
        assert state["trial_run_result"]["passed"] == 0  # 首次（失败）记录原样

    def test_dual_heal_accepts_despite_new_other_error(self, tmp_path):
        """第十九刀(b) run 25 实录：使命类别（partition+table）双清零时，
        other 新增错误不再一票否决——「二换一」应被接受，残留 other 交审查
        门禁处理（run 25：partition+table 全修好却被 other 0→1 否决，且被拒
        SQL 无留痕无法归因）。"""
        state = self._make_state(tmp_path, self._SQL_MULTI)
        executor = self._executor_seq(
            [
                (False, self._PARTITION_ERR),  # 首次 #1：分区超限
                (False, self._TABLE_ERR),  # 首次 #2：幻觉表
                (True, ""),  # 复跑 #1：已修好
                (False, self._OTHER_ERR),  # 复跑 #2：新 other 执行错误
            ]
        )
        # 修复 SQL：#1 补分区 + #2 换真表（使命类别全清），#2 换表后引入 other
        fixed_sql = (
            "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
            "select u.name from ods_rmds.tb_res_user u "
            "where u.is_deleted = 0 and u.inc_day = '20260601'"
            ";\n"
            "insert overwrite table dw.t2 partition (inc_day = '${bizdate}')\n"
            "select x.name from ods_rmds.tb_res_user x where x.is_deleted = 0"
        )

        llm_calls, saved, validate_calls = self._run(
            state, tmp_path, executor, f"```sql\n{fixed_sql}\n```", [{"issues": []}]
        )

        assert len(llm_calls) == 1
        # 双修好 + other 新增 → 接受（run 25 被一票否决的反例）
        assert state["sql_content"] == fixed_sql
        assert "Phase4-test_trialfix.sql" in saved
        assert "Phase4-test_trialfix_reject.sql" not in saved  # 接受不留 reject 副本
        assert state["trial_run_result"]["passed"] == 1
        assert len(state["trial_run_result"]["errors"]) == 1
        assert validate_calls == ["validate"]

    def test_bucket_rejection_saves_reject_audit_copy(self, tmp_path, caplog):
        """第十九刀(a)：分桶拒绝时留痕——被拒修复 SQL 存 trialfix_reject
        审计副本，复跑错误文本进日志（_self_check_fix 同语义：失败尝试
        不抹除，事后可归因）。"""
        state = self._make_state(tmp_path)
        worse_sql = self._TABLE_SQL  # 换成幻觉表（分区修好但引入 table 错）
        executor = self._executor_seq([(False, self._PARTITION_ERR), (False, self._TABLE_ERR)])

        with caplog.at_level(logging.WARNING, logger="src.aqueduct.engine.nodes.sql"):
            llm_calls, saved, validate_calls = self._run(
                state, tmp_path, executor, f"```sql\n{worse_sql}\n```", []
            )

        assert len(llm_calls) == 1
        assert state["sql_content"] == self._SQL  # 保持原状
        assert "Phase4-test_trialfix_reject.sql" in saved  # 被拒修复留痕
        assert "Phase4-test_trialfix.sql" not in saved
        assert validate_calls == []
        # 复跑错误文本进日志（事后归因）
        assert "Table not found" in caplog.text

    def test_other_increase_without_mission_clear_still_rejected(self):
        """other 豁免仅在使命类别双清零时生效——部分改善+other 新增仍拒绝。

        分桶 {p:1,t:1,o:0} → {p:0,t:1,o:1}：分区修好但幻觉表残留且 other
        新增——mission 未清，other 豁免不适用，应拒绝（防「换进更差 other」）。
        """
        from src.aqueduct.engine.nodes.sql import _classify_trial_errors

        old = _classify_trial_errors([self._PARTITION_ERR, self._TABLE_ERR])
        new = _classify_trial_errors([self._TABLE_ERR, self._OTHER_ERR])
        assert old == {"partition": [self._PARTITION_ERR], "table": [self._TABLE_ERR], "other": []}
        assert new["partition"] == [] and new["table"] and new["other"]

        healable = ("partition", "table")
        improved = any(len(new[k]) < len(old[k]) for k in healable)
        not_worse = all(len(new[k]) <= len(old[k]) for k in healable)
        mission_cleared = all(len(new[k]) == 0 for k in healable if old[k])
        other_ok = len(new["other"]) <= len(old["other"]) or mission_cleared
        assert improved and not_worse  # 使命类别维度看是部分改善
        assert not other_ok  # mission 未清 + other 新增 → 拒绝


class TestHallucinationGuard:
    """第二十刀（run 29 实录）：生成端幻觉表静态拦截。

    幻觉表 5/8 run 复发（run 17/23/24/25/29），模板禁止清单外表规则持续
    被 LLM 方差击穿。修法：生成后、试跑前静态比对 FROM/JOIN 表引用与
    table_schemas 在册清单（扣除脚本自建表与 CTE 别名），命中即定向重
    生成一轮——省掉一次注定失败的平台试跑；复检仍引用清单外表则保持
    原 SQL 留痕（trialfix 自修兜底）。
    """

    _SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name, h.tag from ods_rmds.tb_res_user u\n"
        "left join dm_x.halluc_tmp20260507 h on u.name = h.name\n"
        "where u.is_deleted = 0"
    )
    _CURED_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name from ods_rmds.tb_res_user u where u.is_deleted = 0"
    )
    _STILL_SQL = (
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select u.name, h.tag from ods_rmds.tb_res_user u\n"
        "left join dm_y.halluc_other_tmp20260508 h on u.name = h.name\n"
        "where u.is_deleted = 0"
    )
    _SCHEMAS = {
        "ods_rmds.tb_res_user": "-- 用户表\nname string",
        "dwd.trade_order_di": "-- 交易订单\norder_id string",
    }

    @staticmethod
    def _make_state() -> dict:
        return {
            "requirement": "需求",
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": TestHallucinationGuard._SQL,
            "table_schemas": dict(TestHallucinationGuard._SCHEMAS),
        }

    def test_flags_unknown_refs_skips_known_cte_and_self_created(self):
        """清单外表（库限定+裸表）标记；在册表/CTE 别名/脚本自建表/注释提及放行。"""
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        sql = (
            "with agg as (select 1 as x from dwd.trade_order_di)\n"
            "insert overwrite table dw.t partition (inc_day = '1')\n"
            "select a.x, u.name from agg a\n"
            "join ods_rmds.tb_res_user u on a.x = u.id\n"
            "left join DM_X.HALLUC_TMP20260507 h on u.name = h.name\n"
            "-- 注释里提到 dm_fake.comment_table 不算\n"
            "union all select 2 from dw_stage.bare_unknown"
        )
        schemas = dict(self._SCHEMAS)
        schemas["dw_stage.real_stage"] = "-- st"
        assert _hallucinated_tables(sql, schemas) == [
            "dm_x.halluc_tmp20260507",
            "dw_stage.bare_unknown",
        ]

    def test_bare_ref_matches_dotted_schema_key(self):
        """裸表名引用与库限定 schema key 互认，不误报。"""
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        sql = "select name from tb_res_user where inc_day = '1'"
        assert _hallucinated_tables(sql, dict(self._SCHEMAS)) == []

    def test_empty_schemas_disables_check(self):
        """table_schemas 为空（元数据未获取）→ 直接放行防误杀。"""
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        assert _hallucinated_tables(self._SQL, {}) == []

    def test_required_tables_exempt_from_guard(self):
        """需求点名表不在元数据清单 → 豁免拦截（第二十二刀，fixeffort 实录）。

        dw_demo 目录脱节：需求点名的事实表 MCP 查不到，sql_gen 正确引用
        后被拦截，重生成 prompt 的"清单外表视为不存在"纪律让 LLM 把核心
        取数逻辑静默切除——交付 daily_outbound=常量0 的合规空壳。需求文档
        是源表的最高权威：点名的表元数据不可得 ≠ 表不存在。
        """
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        sql = (
            "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
            "select s.warehouse_id from dwd_inventory_snapshot_di s\n"
            "left join dwd_stock_movement_di m on s.sku_id = m.sku_id"
        )
        # 无豁免：两张表都不在清单 → 拦截
        assert _hallucinated_tables(sql, dict(self._SCHEMAS)) == [
            "dwd_inventory_snapshot_di",
            "dwd_stock_movement_di",
        ]
        # 有豁免：需求点名 → 放行
        assert (
            _hallucinated_tables(
                sql,
                dict(self._SCHEMAS),
                required=["dwd_inventory_snapshot_di", "dwd_stock_movement_di"],
            )
            == []
        )

    def test_required_exempt_does_not_cover_true_hallucination(self):
        """run 24 真幻觉表不在需求点名清单 → 照拦（豁免不重开旧洞）。"""
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        assert _hallucinated_tables(
            self._SQL, dict(self._SCHEMAS), required=["ods_rmds.tb_res_user"]
        ) == ["dm_x.halluc_tmp20260507"]

    def test_partial_name_required_match(self):
        """需求以裸表名点名、SQL 用库限定名（或反之）→ 互认豁免。"""
        from src.aqueduct.engine.nodes.sql import _hallucinated_tables

        sql = "select a from dm_x.dwd_inventory_snapshot_di where inc_day = '1'"
        assert (
            _hallucinated_tables(sql, dict(self._SCHEMAS), required=["dwd_inventory_snapshot_di"])
            == []
        )

    def test_regen_accepts_cured_sql(self, tmp_path, caplog):
        """重生成清零清单外表 → 采用修复 SQL，审计副本落盘，prompt 带靶。"""
        from src.aqueduct.engine.nodes.sql import _hallucination_regenerate

        prompts: list[str] = []
        saved: list[str] = []
        state = self._make_state()

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                side_effect=lambda _st, _tt, p: (
                    prompts.append(p) or f"```sql\n{self._CURED_SQL}\n```"
                ),
            ),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            caplog.at_level(logging.INFO, logger="src.aqueduct.engine.nodes.sql"),
        ):
            result = _hallucination_regenerate(state, self._SQL, ["dm_x.halluc_tmp20260507"])

        assert result == self._CURED_SQL
        assert "Phase4-test_hallucfix.sql" in saved
        assert len(prompts) == 1
        assert "halluc_tmp20260507" in prompts[0]  # 幻觉表点名
        assert "tb_res_user" in prompts[0]  # 真实表清单在场
        assert "inc_day" in prompts[0]  # 换表分区要求在场
        assert "清单外的表视为不存在" in prompts[0]

    def test_regen_rejected_when_still_hallucinated(self, tmp_path, caplog):
        """复检仍引用清单外表（换了个新幻觉表）→ 保持原 SQL + 拒绝留痕。"""
        from src.aqueduct.engine.nodes.sql import _hallucination_regenerate

        saved: list[str] = []
        state = self._make_state()

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                return_value=f"```sql\n{self._STILL_SQL}\n```",
            ),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            caplog.at_level(logging.WARNING, logger="src.aqueduct.engine.nodes.sql"),
        ):
            result = _hallucination_regenerate(state, self._SQL, ["dm_x.halluc_tmp20260507"])

        assert result is None
        assert "Phase4-test_hallucfix_reject.sql" in saved
        assert "halluc_other_tmp20260508" in caplog.text  # 复检点名新幻觉表
        assert "保持原 SQL" in caplog.text

    def test_regen_rejected_on_invalid_output(self, tmp_path, caplog):
        """重生成输出非 SQL → 拒绝留痕，不采用。"""
        from src.aqueduct.engine.nodes.sql import _hallucination_regenerate

        saved: list[str] = []
        state = self._make_state()

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                return_value="抱歉，我无法完成这个任务。",
            ),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            caplog.at_level(logging.WARNING, logger="src.aqueduct.engine.nodes.sql"),
        ):
            result = _hallucination_regenerate(state, self._SQL, ["dm_x.halluc_tmp20260507"])

        assert result is None
        assert "Phase4-test_hallucfix_reject.sql" in saved
        assert "无效" in caplog.text

    def test_node_sql_regeneration_hook(self, tmp_path):
        """node_sql 接线：生成含幻觉表 → 重生成清零 → 后续链路基于修复后 SQL。"""
        order: list[str] = []
        saved_contents: list[tuple[str, str]] = []
        prompts: list[str] = []
        responses = [f"```sql\n{self._SQL}\n```", f"```sql\n{self._CURED_SQL}\n```"]

        state = {
            "requirement": "需求文档" * 20,
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": "",
            "sql_file": "output/test/Phase4-test.sql",
            "table_schemas": dict(self._SCHEMAS),
        }
        skill = MagicMock()
        skill.execute.return_value = MagicMock(success=True, data={"prompt": "p"})

        def fake_llm(_st, _tt, prompt):
            prompts.append(prompt)
            return responses[len(prompts) - 1]

        def mark(name):
            return MagicMock(side_effect=lambda *a, **k: order.append(name) or None)

        with (
            patch("src.aqueduct.engine.nodes.sql.get_skill", return_value=skill),
            patch("src.aqueduct.engine.nodes.sql.call_llm", side_effect=fake_llm),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: (
                    saved_contents.append((name, content)) or "output/test/x.sql"
                ),
            ),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", mark("validate")),
            patch("src.aqueduct.engine.nodes.sql._self_check_fix", mark("self_check")),
            patch("src.aqueduct.engine.nodes.sql._auto_trial_run", mark("trial")),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async", mark("lineage")),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate", mark("cost")),
        ):
            node_sql(state)

        assert len(prompts) == 2  # sql_gen + 幻觉表定向重生成
        assert "halluc_tmp20260507" in prompts[1]
        assert state["sql_content"] == self._CURED_SQL
        # 规范文件保存的是清零后的 SQL
        canonical = [c for name, c in saved_contents if name == "Phase4-test.sql"]
        assert canonical == [self._CURED_SQL]
        assert order == ["validate", "self_check", "trial", "lineage", "cost"]

    def test_node_sql_no_hallucination_single_llm_call(self, tmp_path):
        """生成 SQL 无幻觉表 → 不触发重生成，全程仅 1 次 LLM 调用。"""
        clean_sql = (
            "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
            "select u.name from ods_rmds.tb_res_user u where u.is_deleted = 0"
        )
        prompts: list[str] = []
        state = {
            "requirement": "需求文档" * 20,
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": "",
            "sql_file": "output/test/Phase4-test.sql",
            "table_schemas": dict(self._SCHEMAS),
        }
        skill = MagicMock()
        skill.execute.return_value = MagicMock(success=True, data={"prompt": "p"})

        def fake_llm(_st, _tt, prompt):
            prompts.append(prompt)
            return f"```sql\n{clean_sql}\n```"

        with (
            patch("src.aqueduct.engine.nodes.sql.get_skill", return_value=skill),
            patch("src.aqueduct.engine.nodes.sql.call_llm", side_effect=fake_llm),
            patch("src.aqueduct.engine.nodes.sql.save_artifact", return_value="x"),
            patch("src.aqueduct.engine.nodes.sql._auto_validate"),
            patch("src.aqueduct.engine.nodes.sql._self_check_fix"),
            patch("src.aqueduct.engine.nodes.sql._auto_trial_run"),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async"),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate"),
        ):
            node_sql(state)

        assert len(prompts) == 1
        assert state["sql_content"] == clean_sql


class TestNodeSqlWiring:
    """node_sql 接线：自检在 validate 之后、试跑/血缘/成本之前（基于修复后 SQL）。"""

    def test_self_check_order(self, tmp_path):
        order: list[str] = []

        state = {
            "requirement": "需求文档" * 20,
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": "",
            "sql_file": "output/test/Phase4-test.sql",
        }

        skill = MagicMock()
        skill.execute.return_value = MagicMock(success=True, data={"prompt": "p"})

        def mark(name):
            return MagicMock(side_effect=lambda *a, **k: order.append(name) or None)

        with (
            patch("src.aqueduct.engine.nodes.sql.get_skill", return_value=skill),
            patch("src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nselect 1\n```"),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value="select 1"),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql.save_artifact", return_value="output/test/x.sql"),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", mark("validate")),
            patch("src.aqueduct.engine.nodes.sql._self_check_fix", mark("self_check")),
            patch("src.aqueduct.engine.nodes.sql._auto_trial_run", mark("trial")),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async", mark("lineage")),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate", mark("cost")),
        ):
            node_sql(state)

        assert order == ["validate", "self_check", "trial", "lineage", "cost"]


class TestSqlGenInvalidRetry:
    """第二十二刀配套（run 27 实录）：sql_gen 输出无效重试一轮。

    run 27：网关截断返回 222 字符字段列表碎片（55 completion tokens / 585s），
    is_valid_sql 拦下后直接死整轮 run，无重试。修法：输出无效时以同一 prompt
    全新重生成一次（不追加警示——第十五刀极简重试纪律：尾部警示压不住开头
    persona，换形态优于补丁），两次皆无效才走原失败路径。
    """

    _VALID = (
        "```sql\ninsert overwrite table dw.t partition (inc_day = 'd')\n"
        "select u.name from ods_rmds.tb_res_user u where u.is_deleted = 0\n```"
    )
    _GARBAGE = "```\n抱歉，我无法完成该任务\n```"

    def _state(self) -> dict:
        return {
            "requirement": "需求文档" * 20,
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": "",
            "sql_file": "output/test/Phase4-test.sql",
            "table_schemas": {},
        }

    def _wiring(self):
        skill = MagicMock()
        skill.execute.return_value = MagicMock(success=True, data={"prompt": "p"})
        order: list[str] = []
        mark = lambda name: MagicMock(  # noqa: E731
            side_effect=lambda *a, **k: order.append(name) or None
        )
        return skill, order, mark

    def test_invalid_output_retries_once(self):
        """首次输出无效 → 同 prompt 重试一次 → 重试有效则继续后续链路。"""
        from src.aqueduct.engine.nodes.sql import node_sql

        skill, order, mark = self._wiring()
        prompts: list[str] = []
        responses = [self._GARBAGE, self._VALID]

        def fake_llm(_st, _tt, prompt):
            prompts.append(prompt)
            return responses[len(prompts) - 1]

        saved: list[tuple[str, str]] = []
        with (
            patch("src.aqueduct.engine.nodes.sql.get_skill", return_value=skill),
            patch("src.aqueduct.engine.nodes.sql.call_llm", side_effect=fake_llm),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: (
                    saved.append((name, content)) or "output/test/x.sql"
                ),
            ),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", mark("validate")),
            patch("src.aqueduct.engine.nodes.sql._self_check_fix", mark("self_check")),
            patch("src.aqueduct.engine.nodes.sql._auto_trial_run", mark("trial")),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async", mark("lineage")),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate", mark("cost")),
        ):
            node_sql(self._state())

        assert len(prompts) == 2, "无效输出必须恰好重试一次"
        assert prompts[0] == prompts[1], "重试用同一 prompt（极简重试纪律）"
        assert order == ["validate", "self_check", "trial", "lineage", "cost"]
        canonical = [c for name, c in saved if name == "Phase4-test.sql"]
        assert canonical and "ods_rmds.tb_res_user" in canonical[0]

    def test_double_invalid_fails_gracefully(self):
        """两次皆无效 → 走原失败路径，不炸管道、不再多打 LLM。"""
        from src.aqueduct.engine.nodes.sql import node_sql

        skill, order, mark = self._wiring()
        calls: list[int] = []

        def fake_llm(_st, _tt, _prompt):
            calls.append(1)
            return self._GARBAGE

        state = self._state()
        with (
            patch("src.aqueduct.engine.nodes.sql.get_skill", return_value=skill),
            patch("src.aqueduct.engine.nodes.sql.call_llm", side_effect=fake_llm),
            patch("src.aqueduct.engine.nodes.sql.save_artifact", return_value="x"),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", mark("validate")),
            patch("src.aqueduct.engine.nodes.sql._self_check_fix", mark("self_check")),
            patch("src.aqueduct.engine.nodes.sql._auto_trial_run", mark("trial")),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async", mark("lineage")),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate", mark("cost")),
        ):
            node_sql(state)

        assert len(calls) == 2, "只重试一次，不得无界打 LLM"
        assert order == [], "生成失败不得进入后续链路"
        assert any("有效 SQL" in e for e in state.get("errors", []))


class TestFixPromptDdlContent:
    """run 9（UI）实录：对齐类 Critical（输出别名 wb_cnt 系 vs DDL
    waybill_cnt 系）审查抓到后修复环 2 轮修不齐——修复 prompt 只有
    SQL + 问题清单，没有 DDL 列名权威清单，修复模型无从逐字改名。
    修法：build_sql_fix_prompt 注入 ddl_content（sql_fix.tpl.md 声明
    DDL 是输出列名唯一权威），core 修复环与 Phase 4 生成自检两处同源。"""

    _DDL = (
        "create table ads_dw_demo.ads_dept_waybill_di (\n"
        "    dept_code string comment '网点编码',\n"
        "    pickup_waybill_cnt bigint comment '揽收量'\n"
        ") partitioned by (inc_day string);"
    )

    def test_prompt_carries_ddl_and_authority_instruction(self):
        """有 DDL → prompt 含 DDL 全文与「唯一权威」改名指令。"""
        from src.aqueduct.engine.nodes.helpers import build_sql_fix_prompt

        prompt = build_sql_fix_prompt("select 1 as x", "1. [对齐] 列名错位", ddl_content=self._DDL)
        assert "pickup_waybill_cnt" in prompt, "DDL 全文进修复 prompt"
        assert "唯一权威" in prompt or "同名同序" in prompt, "带改名权威指令"

    def test_prompt_without_ddl_uses_placeholder(self):
        """无 DDL → 占位文本（不产生 $ddl_content 未替换残留）。"""
        from src.aqueduct.engine.nodes.helpers import build_sql_fix_prompt

        prompt = build_sql_fix_prompt("select 1 as x", "1. [规范] x")
        assert "$ddl_content" not in prompt, "模板变量必须被替换"
        assert "未提供" in prompt

    def test_self_check_passes_state_ddl(self, tmp_path, fresh_settings, monkeypatch):
        """接线：_self_check_fix 把 state.ddl_content 传进修复 prompt。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = TestSelfCheckFix._make_state(tmp_path, _vr("除法未判零"))
        state["ddl_content"] = self._DDL
        saved, _, fake_validate = TestSelfCheckFix._patches(tmp_path, [{"issues": []}])
        canonical = tmp_path / "Phase4-test.sql"

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm", return_value="```sql\nselect 1 fixed\n```"
            ) as llm,
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value="select 1 fixed"),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        prompt = llm.call_args[0][2]
        assert "pickup_waybill_cnt" in prompt, "state 的 ddl_content 进生成自检修复 prompt"

    def test_core_fix_loop_passes_state_ddl(self, tmp_path):
        """接线：core._run_fix_loop 把 state.ddl_content 传进修复 prompt。"""
        from src.aqueduct.core import _run_fix_loop

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        ddl = "create table ads_dw_demo.ads_t (pickup_waybill_cnt bigint);"
        state = {
            "requirement": "test",
            "mode": "dev",
            "metadata": {"requirement_name": "test_req", "output_dir": str(out_dir)},
            "errors": [],
            "artifacts": [],
            "sql_content": (
                "select * from dm_tc_waybillinfo.dwd_order_info where inc_day = '20260101'"
            ),
            "_review_issues": [{"severity": "Critical", "message": "x"}],
            "_needs_fix_loop": True,
            "fix_iterations": 0,
            "ddl_content": ddl,
        }
        with (
            patch("src.aqueduct.engine.nodes.helpers.build_sql_fix_prompt") as mock_build,
            patch("src.aqueduct.engine.nodes.helpers.call_llm", return_value="x" * 100),
            patch("src.aqueduct.engine.nodes.helpers.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate"),
            patch("src.aqueduct.engine.nodes.sql._auto_lineage_async"),
            patch("src.aqueduct.engine.nodes.sql._auto_cost_estimate"),
        ):
            mock_build.return_value = "prompt"
            _run_fix_loop(state)

        assert mock_build.call_args.kwargs.get("ddl_content") == ddl, (
            "修复环必须把 state.ddl_content 传进修复 prompt（列名权威锚点）"
        )


class TestSelfCheckGuards:
    """第二十三刀（after-p4 实录）：自检修复的破坏性输出守护。

    fixeffort 通道修 linter ERROR 时，sql_fix 把需求点名的事实表全换成
    清单外 `_df` 变体（9552→2757 字符，-71%），ERROR 清零但核心取数逻辑
    被切除——接受门禁只看 ERROR 数守不住"修复比缺陷更糟"的形态。
    与幻觉表重生成同款双守护：长度腰斩拒 + 需求点名表被删拒。
    """

    _SQL = (
        "-- 需求: 库存周转\n"
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select\n    s.warehouse_id,\n    s.sku_id,\n    sum(case when s.inc_day = '${bizdate}' then s.qty else 0 end) as daily_outbound,\n"
        "    sum(s.qty) as outbound_7d_sum\n"
        "from dwd_inventory_snapshot_di s\n"
        "left join dwd_stock_movement_di m on s.sku_id = m.sku_id and m.inc_day = '${bizdate}'\n"
        "where s.inc_day = '${bizdate}'\n"
        "group by s.warehouse_id, s.sku_id\n;"
    )
    # "修复"版：ERROR 清零但需求表被换成 dim 表（幻觉变体），长度腰斩
    _BAD_FIX = (
        "-- 需求: 库存周转\n"
        "insert overwrite table dw.t partition (inc_day = '${bizdate}')\n"
        "select warehouse_id, sku_id from dim_sku_info_df where inc_day = '${bizdate}';"
    )

    @staticmethod
    def _guard_state(tmp_path: Path) -> dict:
        canonical = tmp_path / "Phase4-test.sql"
        canonical.write_text(TestSelfCheckGuards._SQL, encoding="utf-8")
        return {
            "requirement": "库存周转分析，源表 dwd_inventory_snapshot_di 与 dwd_stock_movement_di",
            "mode": "dev",
            "metadata": {"requirement_name": "test"},
            "errors": [],
            "artifacts": [],
            "sql_content": TestSelfCheckGuards._SQL,
            "sql_file": "output/test/Phase4-test.sql",
            "validation_result": _vr("除法未判零"),
            "table_schemas": {"dim_sku_info_df": "-- 维表"},
        }

    def test_fix_dropping_required_tables_rejected(self, tmp_path, fresh_settings, monkeypatch):
        """修复把需求点名表换掉/删掉 → 回退原 SQL（ERROR 数不是唯一接受标准）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._guard_state(tmp_path)
        canonical = tmp_path / "Phase4-test.sql"
        # 复检清零——若无新守护，坏修复会因"ERROR 下降"被接受
        saved, _validate_calls, fake_validate = TestSelfCheckFix._patches(
            tmp_path, [{"issues": []}]
        )

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                return_value=f"```sql\n{self._BAD_FIX}\n```",
            ),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value=self._BAD_FIX),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == self._SQL
        assert canonical.read_text(encoding="utf-8") == self._SQL

    def test_fix_halving_length_rejected(self, tmp_path, fresh_settings, monkeypatch):
        """修复输出长度腰斩（丢逻辑嫌疑）→ 回退原 SQL，即使 ERROR 清零。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._guard_state(tmp_path)
        state["requirement"] = "普通需求"  # 无需求点名表——只触发长度守护
        canonical = tmp_path / "Phase4-test.sql"
        saved, _validate_calls, fake_validate = TestSelfCheckFix._patches(
            tmp_path, [{"issues": []}]
        )

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm",
                return_value=f"```sql\n{self._BAD_FIX}\n```",
            ),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value=self._BAD_FIX),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == self._SQL

    def test_legit_fix_still_accepted(self, tmp_path, fresh_settings, monkeypatch):
        """正常修复（保留全部表、长度近似）→ 照常接受（守护不误伤）。"""
        monkeypatch.setenv("AQUEDUCT_SQL_SELF_FIX_ROUNDS", "1")
        state = self._guard_state(tmp_path)
        canonical = tmp_path / "Phase4-test.sql"
        good_fix = self._SQL.replace("sum(s.qty)", "coalesce(sum(s.qty),0)")
        saved, _validate_calls, fake_validate = TestSelfCheckFix._patches(
            tmp_path, [{"issues": []}]
        )

        with (
            patch(
                "src.aqueduct.engine.nodes.sql.call_llm", return_value=f"```sql\n{good_fix}\n```"
            ),
            patch("src.aqueduct.engine.nodes.sql.extract_sql_block", return_value=good_fix),
            patch("src.aqueduct.engine.nodes.sql.is_valid_sql", return_value=True),
            patch("src.aqueduct.engine.nodes.sql._auto_validate", side_effect=fake_validate),
            patch(
                "src.aqueduct.engine.nodes.sql.save_artifact",
                side_effect=lambda st, name, content: saved.append(name) or "",
            ),
            patch("src.aqueduct.engine.nodes.sql._resolve_sql_path", return_value=canonical),
        ):
            _self_check_fix(state)

        assert state["sql_content"] == good_fix
        assert canonical.read_text(encoding="utf-8") == good_fix

"""badcase 结构化沉淀测试（立项 A）。

badcase = 真实事故形态的结构化沉淀（第 N 刀实录从测试注释升级为可重放
资产）。每条记录：{id, source, defect 形态描述, guard, input, expect,
fixed_in, test}。重放 = 密封调用守护函数喂录得输入，断言拦截行为——
不依赖真实 LLM/平台，可进 CI。evals.badcases 模块加载 jsonl + 逐条重放；
回归 eval 报告附重放节（全拦住 = 守护链无退化）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.aqueduct.evals_badcases import (
    load_badcases,
    replay_all,
    replay_badcase,
)


@pytest.fixture
def _seed_badcases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """重定向 badcase 库到临时目录并注入种子数据。"""
    path = tmp_path / "badcases.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(case, ensure_ascii=False)
            for case in [
                {
                    "id": "halluc-table-run29",
                    "source": "run 29 实录",
                    "defect": "SQL 引用清单外幻觉表 dm_x.halluc_tmp20260507",
                    "guard": "hallucinated_tables",
                    "input": {
                        "sql_content": (
                            "insert overwrite table dw.t partition (inc_day = '1')\n"
                            "select u.name from ods_rmds.tb_res_user u\n"
                            "left join dm_x.halluc_tmp20260507 h on u.name = h.name"
                        ),
                        "table_schemas": {"ods_rmds.tb_res_user": "name string"},
                        "required": [],
                    },
                    "expect": {"flagged": ["dm_x.halluc_tmp20260507"]},
                    "fixed_in": "第二十刀",
                    "test": "tests/test_sql_selfcheck.py::TestHallucinationGuard",
                },
                {
                    "id": "shape-over-substance-after-batch1b",
                    "source": "after-batch1b 实录",
                    "defect": "个性化方案（实质齐备）被章节标题门禁误杀",
                    "guard": "validate_structure",
                    "input": {
                        "filename": "Phase2-设计方案.md",
                        "content": (
                            "## 设计方案\n\n| 目标字段 | 源字段 | 转换逻辑 |\n"
                            "|---|---|---|\n| a | b | c |\n\n"
                            "取数：inc_day 分区过滤，数据来源 dwd.order_detail。\n"
                            "决策点：粒度待确认。"
                        ),
                    },
                    "expect": {"missing": []},
                    "fixed_in": "P4 第一刀",
                    "test": "tests/test_artifact_contract.py::TestPhase2SubstanceContract",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("src.aqueduct.evals_badcases.BADCASES_PATH", path)
    return path


class TestLoadBadcases:
    def test_loads_jsonl_lines(self, _seed_badcases):
        cases = load_badcases()
        assert [c["id"] for c in cases] == [
            "halluc-table-run29",
            "shape-over-substance-after-batch1b",
        ]

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.aqueduct.evals_badcases.BADCASES_PATH", tmp_path / "nope.jsonl")
        assert load_badcases() == []


class TestReplayBadcase:
    def test_hallucination_guard_replay(self, _seed_badcases):
        """幻觉表形态：守护标记录得的幻觉表。"""
        cases = {c["id"]: c for c in load_badcases()}
        result = replay_badcase(cases["halluc-table-run29"])
        assert result["passed"] is True
        assert result["id"] == "halluc-table-run29"

    def test_structure_contract_replay(self, _seed_badcases):
        """个性化文档形态：实质门禁放行（missing 为空）。"""
        cases = {c["id"]: c for c in load_badcases()}
        result = replay_badcase(cases["shape-over-substance-after-batch1b"])
        assert result["passed"] is True

    def test_unknown_guard_fails_closed(self, _seed_badcases):
        """未知守护名 → 重放失败（fail closed，不静默跳过）。"""
        cases = load_badcases()
        case = dict(cases[0], guard="nonexistent_guard")
        result = replay_badcase(case)
        assert result["passed"] is False
        assert "unknown guard" in result["detail"]

    def test_guard_regression_detected(self, _seed_badcases):
        """守护退化（豁免语义反转：required 不再豁免）→ 重放失败。"""
        base = load_badcases()[0]
        case = {
            **base,
            "id": "required-exempt-regression",
            "input": dict(
                base["input"],
                sql_content="select a from dwd_inventory_snapshot_di where inc_day = '1'",
                table_schemas={"dim_sku_info_df": "a string"},
                required=["dwd_inventory_snapshot_di"],
            ),
            "expect": {"flagged": []},
        }
        result = replay_badcase(case)
        assert result["passed"] is True  # 当前实现：required 豁免生效

    def test_exempt_semantics_reversal_detected(self, _seed_badcases):
        """守护退化实录：required 豁免被回退时重放必须 fail（立项 A 的存在意义）。"""
        base = load_badcases()[0]
        case = {
            **base,
            "input": dict(
                base["input"],
                sql_content="select a from dwd_inventory_snapshot_di where inc_day = '1'",
                table_schemas={"dim_sku_info_df": "a string"},
                required=[],  # 豁免失效形态
            ),
            "expect": {"flagged": []},  # 仍期望放行 → 守护拦了 → fail
        }
        result = replay_badcase(case)
        assert result["passed"] is False
        assert "expect" in result["detail"]


class TestReplayAll:
    def test_replay_all_summary(self, _seed_badcases):
        summary = replay_all()
        assert summary["total"] == 2
        assert summary["passed"] == 2
        assert summary["failed"] == []
        assert all(r["passed"] for r in summary["results"])

    def test_real_badcases_file_loads(self):
        """仓库 badcases.jsonl 本体可解析（守护名全部已注册）。"""
        cases = load_badcases()
        assert cases, "仓库 badcase 库不应为空"
        from src.aqueduct.evals_badcases import GUARDS

        for c in cases:
            assert c["guard"] in GUARDS, f"未注册守护: {c['guard']}（{c['id']}）"


class TestScorecardReplaySection:
    """评分卡尾部渲染 badcase 重放节（立项 A 验收：回归报告附重放节）。"""

    def _card(self, monkeypatch, cases):
        import src.aqueduct.evals as evals_mod

        monkeypatch.setattr("src.aqueduct.evals_badcases.load_badcases", lambda: cases)
        return evals_mod.render_scorecard([], "2026-11-10")

    def test_card_renders_replay_section_all_pass(self, monkeypatch):
        card = self._card(
            monkeypatch,
            [
                {
                    "id": "x",
                    "guard": "validate_structure",
                    "input": {
                        "filename": "Phase2-设计方案.md",
                        "content": "## 设计方案\n\n| 目标字段 | 源字段 | 转换逻辑 |\n|---|---|---|\n| a | b | c |\n\n取数：inc_day 分区，数据来源 t。\n决策点：待确认。",
                    },
                    "expect": {"missing": []},
                }
            ],
        )
        assert "## badcase 形态重放" in card
        assert "全部拦住（1/1）" in card

    def test_card_renders_failures_with_names(self, monkeypatch):
        card = self._card(
            monkeypatch,
            [
                {
                    "id": "regressed-case",
                    "guard": "validate_structure",
                    "input": {"filename": "Phase2-设计方案.md", "content": "只有一句话。"},
                    "expect": {"missing": []},
                }
            ],
        )
        assert "badcase 形态重放" in card
        assert "regressed-case" in card
        assert "先修再发版" in card

    def test_card_without_badcases_no_section(self, monkeypatch):
        card = self._card(monkeypatch, [])
        assert "badcase 形态重放" not in card

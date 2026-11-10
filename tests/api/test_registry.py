"""registry 单测：扫盘状态判据、运行名派生、单会话持有。"""

from __future__ import annotations

from aqueduct.api import registry as reg


def _make_run(out, name: str, with_report: bool):
    d = out / name
    d.mkdir(parents=True)
    (d / "Phase1-需求理解摘要.md").write_text("x", encoding="utf-8")
    (d / "task.2026-10-28.log").write_text("log", encoding="utf-8")
    if with_report:
        (d / "Phase6-交付总报告.md").write_text("r", encoding="utf-8")


def test_scan_derives_completed_and_failed(fresh_registry, tmp_path):
    _make_run(tmp_path, "run_a", with_report=True)
    _make_run(tmp_path, "run_b", with_report=False)
    runs = reg.scan_run_dirs()
    by = {r["name"]: r for r in runs}
    assert by["run_a"]["status"] == "completed"
    assert by["run_b"]["status"] == "failed"
    # task.log 不算交付物
    assert by["run_a"]["artifacts"] == ["Phase1-需求理解摘要.md", "Phase6-交付总报告.md"]
    assert by["run_a"]["artifact_count"] == 2
    assert by["run_a"]["current"] is False


def test_scan_skips_files(fresh_registry, tmp_path):
    (tmp_path / "stray.txt").write_text("x", encoding="utf-8")
    assert reg.scan_run_dirs() == []


def test_scan_missing_dir(fresh_registry, tmp_path):
    """output 目录不存在时不抛异常。"""
    import aqueduct.api.registry as r2

    original = r2.get_output_dir
    r2.get_output_dir = lambda: tmp_path / "nope"
    try:
        assert reg.scan_run_dirs() == []
    finally:
        r2.get_output_dir = original


def test_derive_run_name_from_heading():
    assert reg.derive_run_name("# 电商每日统计\n\n正文") == "电商每日统计"
    assert reg.derive_run_name("# no heading / with space!") == "no_heading_with_space"
    assert len(reg.derive_run_name("# " + "x" * 200)) <= 64


def test_derive_run_name_fallback_timestamp():
    assert reg.derive_run_name("无标题").startswith("webui_")


def test_registry_start_uses_session(fresh_registry):
    r = fresh_registry
    name = r.start("# 需求A\n内容", name=None)
    assert name == "需求A"
    assert r.session.worker_args["requirement_name"] == "需求A"
    assert r.is_running() is True


def test_registry_name_collision_gets_suffix(fresh_registry, tmp_path):
    r = fresh_registry
    (tmp_path / "需求A").mkdir()
    name = r.start("# 需求A", name=None)
    assert name != "需求A"  # 带时间戳后缀


def test_start_once_concurrent_single_winner(fresh_registry):
    """并发 start_once：恰好 1 个成功，其余拿到 409 信号（None），session 唯一。"""
    from concurrent.futures import ThreadPoolExecutor

    r = fresh_registry
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda i: r.start_once(f"# 并发需求{i}"), range(10)))
    winners = [n for n in results if n is not None]
    assert len(winners) == 1
    assert winners[0].startswith("并发需求")
    assert r.is_running() is True
    assert r.session is not None
    assert r.session.worker_args["requirement_name"] == winners[0]


def test_scan_excludes_checkpoint_and_skips_root_state_dirs(fresh_registry, tmp_path):
    """.pipeline_manifest.json 不算交付物；「output/requirement」这类工作目录不进列表。

    converge-20261110 会话实录：列表首行出现「output 失败 4 个交付物」——
    根 output/ 下混进了游离工作目录（cache/子产物平铺），点开全是坏链。
    """
    _make_run(tmp_path, "run_ok", with_report=True)
    d = tmp_path / "run_ok"
    (d / ".pipeline_manifest.json").write_text("{}", encoding="utf-8")
    # 游离目录：有 Phase 产物但无 task log（手工拷贝/搬运残片，从未跑过管道）
    stray = tmp_path / "output"
    stray.mkdir()
    (stray / "Phase1-需求理解摘要.md").write_text("x", encoding="utf-8")
    # 纯工作目录：既无产物也无 checkpoint
    junk = tmp_path / "ui_repro"
    junk.mkdir()

    runs = {r["name"]: r for r in reg.scan_run_dirs()}
    assert "run_ok" in runs
    assert ".pipeline_manifest.json" not in runs["run_ok"]["artifacts"]
    assert "output" not in runs, "无 task log 的产物残片不进列表"
    assert "ui_repro" not in runs, "空工作目录不进列表"


def test_scan_recovers_business_title_and_digest(fresh_registry, tmp_path):
    """列表展示业务标题 + 需求摘要（恢复自 Phase1 首标题/checkpoint），不是目录名。

    用户实测实录（2026-11-10）：原型列表行是「电商每日统计 + # 电商每日统计
    需求 — 统计每日订单核心指标…」两行卡片；实现只给目录 slug（ui-test-run12）
    单行——点名需求的业务身份丢了。
    """
    _make_run(tmp_path, "ui-test-run12", with_report=True)
    d = tmp_path / "ui-test-run12"
    (d / "task.2026-10-28.log").write_text("log", encoding="utf-8")
    (d / "Phase1-需求理解摘要.md").write_text(
        "# 需求理解摘要：网点每日收派件汇总\n\n| 维度 | 说明 |\n"
        "|------|------|\n| 目标表 | dws_dept_waybill_daily_di |\n",
        encoding="utf-8",
    )
    import json as _json

    (d / ".pipeline_manifest.json").write_text(
        _json.dumps(
            {
                "state_snapshot": {
                    "requirement": (
                        "# 需求：网点每日收派件汇总\n\n"
                        "网点运营侧需要每日观察各网点的收派件作业量，用于人力排班。\n"
                    )
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    runs = {r["name"]: r for r in reg.scan_run_dirs()}
    item = runs["ui-test-run12"]
    assert item["title"] == "网点每日收派件汇总"
    assert item["digest"].startswith("网点运营侧需要每日观察")


def test_scan_derives_duration_from_task_log(fresh_registry, tmp_path):
    """列表/详情展示运行耗时——从 task log 首尾时间戳推导（原型列表有时长列）。

    历史运行无内存会话，耗时只能读日志；解析不到（日志无时间戳/单行）返回 None。
    """
    _make_run(tmp_path, "run_t", with_report=True)
    (tmp_path / "run_t" / "task.2026-10-28.log").write_text(
        "2026-10-28 09:15:20 [INFO] start\n"
        "2026-10-28 09:23:26 [INFO] end\n",
        encoding="utf-8",
    )
    item = {r["name"]: r for r in reg.scan_run_dirs()}["run_t"]
    assert item["duration_seconds"] == 486.0  # 8m6s


def test_scan_duration_none_when_unparseable(fresh_registry, tmp_path):
    _make_run(tmp_path, "run_u", with_report=False)
    (tmp_path / "run_u" / "task.2026-10-28.log").write_text("no timestamps\n", encoding="utf-8")
    item = {r["name"]: r for r in reg.scan_run_dirs()}["run_u"]
    assert item["duration_seconds"] is None


def test_title_fallback_to_phase2_design_heading(fresh_registry, tmp_path):
    """旧运行无 checkpoint、Phase1 无 H1 → 用 Phase2「# X — 数据设计方案」标题。"""
    _make_run(tmp_path, "old_run", with_report=True)
    (tmp_path / "old_run" / "Phase1-需求理解摘要.md").write_text(
        "| 维度 | 说明 |\n|------|------|\n", encoding="utf-8"
    )
    (tmp_path / "old_run" / "Phase2-设计方案.md").write_text(
        "**第一部分** — 设计方案：\n\n```markdown\n# 网点每日收派件汇总 — 数据设计方案\n```\n",
        encoding="utf-8",
    )
    item = {r["name"]: r for r in reg.scan_run_dirs()}["old_run"]
    assert item["title"] == "网点每日收派件汇总"


def test_scan_derives_phase_durations(fresh_registry, tmp_path):
    """步骤条各阶段耗时——从 task log 的 phase=N 行首尾时间戳推导。

    原型步骤条每个阶段下方显示耗时（38s / 1m12s…），实现此前只有总耗时。
    """
    _make_run(tmp_path, "run_p", with_report=True)
    (tmp_path / "run_p" / "task.2026-10-28.log").write_text(
        "2026-10-28 09:15:00 [INFO] x: [task=r, phase=1] 需求理解开始\n"
        "2026-10-28 09:15:38 [INFO] x: [task=r, phase=1] 需求理解完成\n"
        "2026-10-28 09:15:38 [INFO] x: [task=r, phase=2] 方案设计开始\n"
        "2026-10-28 09:16:50 [INFO] x: [task=r, phase=2] 方案设计完成\n"
        "2026-10-28 09:16:50 [INFO] x: [task=r, phase=4] SQL 开发开始\n"
        "2026-10-28 09:20:33 [INFO] x: [task=r, phase=4] SQL 开发完成\n",
        encoding="utf-8",
    )
    item = {r["name"]: r for r in reg.scan_run_dirs()}["run_p"]
    assert item["phase_durations"]["1"] == 38.0
    assert item["phase_durations"]["2"] == 72.0
    assert item["phase_durations"]["4"] == 223.0

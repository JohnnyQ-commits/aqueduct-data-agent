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

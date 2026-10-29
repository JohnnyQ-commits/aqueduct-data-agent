"""CLI 入口测试。

注意：cli.main 模块在 Windows 上会替换 sys.stdout，
因此测试中延迟导入，避免影响 pytest 的 stdout capture。
"""

from __future__ import annotations


def _get_parser():
    """延迟导入 create_parser，避免 Windows stdout 替换问题。"""
    from src.aqueduct.cli.main import create_parser

    return create_parser()


class TestCLIParser:
    """CLI 参数解析测试。"""

    def test_create_parser(self):
        parser = _get_parser()
        assert parser is not None
        assert parser.prog == "aqueduct"

    def test_dev_command(self):
        parser = _get_parser()
        args = parser.parse_args(["dev", "req.md"])
        assert args.command == "dev"
        assert args.requirement == "req.md"

    def test_dev_with_output(self):
        parser = _get_parser()
        args = parser.parse_args(["dev", "req.md", "-o", "custom_output"])
        assert args.output == "custom_output"

    def test_review_command(self):
        parser = _get_parser()
        args = parser.parse_args(["review", "online.sql", "changed.sql"])
        assert args.command == "review"
        assert args.online_sql == "online.sql"
        assert args.changed_sql == "changed.sql"

    def test_validate_command(self):
        parser = _get_parser()
        args = parser.parse_args(["validate", "test.sql"])
        assert args.command == "validate"
        assert args.sql_file == "test.sql"

    def test_validate_strict_mode(self):
        parser = _get_parser()
        args = parser.parse_args(["validate", "test.sql", "--strict"])
        assert args.strict is True

    def test_status_command(self):
        parser = _get_parser()
        args = parser.parse_args(["status"])
        assert args.command == "status"

    def test_no_command_returns_none(self):
        parser = _get_parser()
        args = parser.parse_args([])
        assert args.command is None

    def test_verbose_flag(self):
        parser = _get_parser()
        args = parser.parse_args(["--verbose", "status"])
        assert args.verbose is True

    def test_dev_with_verbose(self):
        parser = _get_parser()
        args = parser.parse_args(["--verbose", "dev", "req.md"])
        assert args.verbose is True
        assert args.command == "dev"


class TestUICommand:
    """aqueduct ui 子命令测试。"""

    def test_ui_subcommand_registered(self):
        """aqueduct ui 进 subparser（command 识别）。"""
        args = _get_parser().parse_args(["ui"])
        assert args.command == "ui"

    def test_ui_falls_back_to_gradio_without_dist(self, monkeypatch):
        """frontend/dist 缺失 → 走 Gradio 兜底（_dev_ui 被调用，返回其退出码）。

        前提：本机不存在 frontend/dist 目录（当前仓库从未构建过前端）。
        若未来构建了 frontend/dist，本测试会走 FastAPI 分支而失效。
        """
        import importlib
        import types

        # 注意：cli/__init__.py 把 main 函数 re-export 到包属性上，
        # `from ...cli import main` 拿到的是函数而非模块，须走 sys.modules 取模块本体
        cli_main = importlib.import_module("src.aqueduct.cli.main")

        called = {}

        def fake_dev_ui(a):
            # _dev_ui 直接访问 args.requirement 和 args.output（非 getattr），
            # 兜底命名空间必须带上这两个属性
            called["dev_ui"] = True
            called["requirement"] = getattr(a, "requirement", "<missing>")
            called["output"] = getattr(a, "output", "<missing>")
            return 0

        monkeypatch.setattr(cli_main, "_dev_ui", fake_dev_ui)
        args = types.SimpleNamespace(command="ui", verbose=False)
        code = cli_main._ui_mode(args)
        assert code == 0
        assert called["dev_ui"] is True
        assert called["requirement"] is None
        assert called["output"] is None

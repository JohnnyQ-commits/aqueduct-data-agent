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

    def test_ui_falls_back_to_gradio_without_dist(self, monkeypatch, tmp_path):
        """frontend/dist 缺失 → 走 Gradio 兜底（_dev_ui 被调用，返回其退出码）。

        环境无关：monkeypatch 把 project_root 指到空 tmp_path，
        dist/index.html 必不存在，强制走 fallback 分支——
        即使本机已构建 frontend/dist 也不受影响。
        """
        import importlib
        import types

        # 注意：cli/__init__.py 把 main 函数 re-export 到包属性上，
        # `from ...cli import main` 拿到的是函数而非模块，须走 sys.modules 取模块本体
        cli_main = importlib.import_module("src.aqueduct.cli.main")

        from src.aqueduct.config.settings import get_settings

        monkeypatch.setattr(get_settings(), "project_root", tmp_path)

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

    def test_ui_serves_fastapi_with_dist(self, monkeypatch, tmp_path):
        """frontend/dist 存在 → 走 FastAPI 分支（uvicorn.run 被调用，端口 8000）。

        不碰真端口：uvicorn.run / threading.Timer / webbrowser.open 全部
        monkeypatch 掉（三者都是 _ui_mode 函数内 import，每次从 sys.modules
        取模块对象，patch 模块属性即可生效）。
        """
        import importlib
        import types

        cli_main = importlib.import_module("src.aqueduct.cli.main")

        from src.aqueduct.config.settings import get_settings

        dist_dir = tmp_path / "frontend" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html></html>", encoding="utf-8")

        monkeypatch.setattr(get_settings(), "project_root", tmp_path)
        # 本测只关心 --port 管道：探测 patch 成恒等（本机 8000 被 CLodop 占用，
        # 真探测会顺延干扰断言）
        monkeypatch.setattr(cli_main, "_pick_free_port", lambda p, max_probe=20: p)

        called = {}

        def fake_run(app, host, port, **kwargs):
            called["uvicorn"] = True
            called["host"] = host
            called["port"] = port

        # 实际调用形式：uvicorn.run(create_app(), host="127.0.0.1", port=8000, log_level="warning")
        monkeypatch.setattr("uvicorn.run", fake_run)

        class FakeTimer:
            def __init__(self, interval, fn):
                called["timer"] = True

            def start(self):
                pass  # 不真开浏览器

        # threading / webbrowser 是 _ui_mode 函数内 import，patch 模块属性最稳
        monkeypatch.setattr("threading.Timer", FakeTimer)
        monkeypatch.setattr("webbrowser.open", lambda url: called.update(opened=url))

        args = types.SimpleNamespace(command="ui", verbose=False)
        code = cli_main._ui_mode(args)
        assert code == 0
        assert called.get("uvicorn") is True
        assert called.get("host") == "127.0.0.1"
        assert called.get("port") == 8000

    def test_ui_port_override_skips_occupied_8000(self, monkeypatch, tmp_path):
        """--port 显式指定生效（CLodop 等服务常驻 8000 的 Windows 常态）。

        converge-20261110 会话实录：8000 被 CLodopPrint64.exe 占用，
        aqueduct ui 起不来，只能手写启动脚本换 8010——端口必须是参数。
        """
        import importlib
        import types

        cli_main = importlib.import_module("src.aqueduct.cli.main")

        from src.aqueduct.config.settings import get_settings

        dist_dir = tmp_path / "frontend" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html></html>", encoding="utf-8")

        monkeypatch.setattr(get_settings(), "project_root", tmp_path)
        monkeypatch.setattr(cli_main, "_pick_free_port", lambda p, max_probe=20: p)

        called = {}

        def fake_run(app, host, port, **kwargs):
            called["port"] = port

        monkeypatch.setattr("uvicorn.run", fake_run)

        class FakeTimer:
            def __init__(self, interval, fn):
                self._fn = fn

            def start(self):
                self._fn()  # 立即触发（webbrowser.open 已被替换）

        monkeypatch.setattr("threading.Timer", FakeTimer)
        monkeypatch.setattr("webbrowser.open", lambda url: called.update(opened=url))

        args = types.SimpleNamespace(command="ui", verbose=False, port=8010)
        code = cli_main._ui_mode(args)
        assert code == 0
        assert called.get("port") == 8010
        assert called.get("opened") == "http://127.0.0.1:8010"

    def test_ui_auto_picks_free_port_when_default_occupied(self, monkeypatch, tmp_path):
        """默认端口被占 → 自动顺延探测空闲端口（无需人肉指定 --port）。"""
        import importlib
        import socket
        import types

        cli_main = importlib.import_module("src.aqueduct.cli.main")

        from src.aqueduct.config.settings import get_settings

        dist_dir = tmp_path / "frontend" / "dist"
        dist_dir.mkdir(parents=True)
        (dist_dir / "index.html").write_text("<html></html>", encoding="utf-8")

        monkeypatch.setattr(get_settings(), "project_root", tmp_path)

        # 找一个必然空闲的临时端口占住（本机 8000 可能已被 CLodop 占用，
        # 不能假设默认端口状态）。Windows 用 SO_EXCLUSIVEADDRUSE 确保占位对
        # 探测可见（该常量仅 Windows 存在，Linux 上监听态端口本身就不可复用）。
        holder = socket.socket()
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            holder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        holder.bind(("127.0.0.1", 0))
        occupied = holder.getsockname()[1]
        holder.listen(1)
        try:
            called = {}

            def fake_run(app, host, port, **kwargs):
                called["port"] = port

            monkeypatch.setattr("uvicorn.run", fake_run)

            class FakeTimer:
                def __init__(self, interval, fn):
                    pass

                def start(self):
                    pass

            monkeypatch.setattr("threading.Timer", FakeTimer)
            monkeypatch.setattr("webbrowser.open", lambda url: None)

            args = types.SimpleNamespace(command="ui", verbose=False, port=occupied)
            code = cli_main._ui_mode(args)
            assert code == 0
            assert called.get("port") == occupied + 1, "被占端口自动顺延 +1"
        finally:
            holder.close()


class TestGradioUiPortProbe:
    """Gradio 兜底入口（--ui）与新前端共用端口顺延探测——CLodop 占 8000 实录。"""

    def test_dev_ui_uses_pick_free_port(self, monkeypatch, tmp_path):
        """--ui 路径调用 _pick_free_port 并把选定端口传给 launch。"""
        import importlib
        import importlib.util
        import sys
        import types
        from types import ModuleType

        cli_main = importlib.import_module("src.aqueduct.cli.main")

        # CI 无 gradio：伪造 find_spec + app 模块，避免导入真实 ui.app（依赖 gradio）
        fake_launch = {}

        def _fake_launch(**kw):
            fake_launch.update(kw)

        fake_app = ModuleType("src.aqueduct.ui.app")
        fake_app.launch = _fake_launch
        real_find_spec = importlib.util.find_spec
        monkeypatch.setattr(
            importlib.util,
            "find_spec",
            lambda name: object() if name == "gradio" else real_find_spec(name),
        )
        monkeypatch.setitem(sys.modules, "src.aqueduct.ui.app", fake_app)
        monkeypatch.setattr(cli_main, "_pick_free_port", lambda p, max_probe=20: 7861)

        args = types.SimpleNamespace(requirement=None, output=None)
        code = cli_main._dev_ui(args)
        assert code == 0
        assert fake_launch.get("server_port") == 7861

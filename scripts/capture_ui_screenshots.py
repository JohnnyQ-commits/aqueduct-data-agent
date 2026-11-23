# -*- coding: utf-8 -*-
"""README 截图脚本：起 aqueduct ui + Playwright 抓 RunDetail / 血缘图两张图。

用法（前置：一次完整 run 已在 output/ 下，frontend/dist 已构建）::

    # 用 aqueduct venv 的 aqueduct.exe 起服务 + 全局 playwright 截图
    # （venv playwright 与已装 chromium 版本可能不匹配，2026-11-23 实录：
    #   venv 1.65.2 vs chromium-1223 属 1.60——脚本默认用全局 python 的
    #   playwright，可用 SCREENSHOT_PYTHON 覆盖）
    python scripts/capture_ui_screenshots.py

产出::

    docs/images/web-run-detail.png   # RunDetail：Stepper + 交付物 Tab
    docs/images/web-lineage.png      # RunDetail 血缘 Tab（表级）

复跑场景：UI 改版后重截，先删 output 下旧 run 或换 RUN_NAME。

2026-11-23 实录坑位：
- RunDetail 页有 3s 轮询，`networkidle` 永不达成 → 必须 domcontentloaded
  + 显式 wait_for_selector；
- 页面 goto 超时通常是脚本自起的服务还没就绪（Windows Start-Process
  冷启动 5s+），就绪判定要轮询 /api/runs 而非固定 sleep；
- 血缘 Tab 切换后 React Flow 渲染需要 .react-flow__node 出现再等 2s；
  字段级视图默认 zoom 下节点超出画布（无 fit-view 控件），README 用表级。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_NAME = os.environ.get("SCREENSHOT_RUN_NAME", "ecommerce_daily_stat")
PORT = os.environ.get("SCREENSHOT_PORT", "8020")
OUT_DIR = ROOT / "docs" / "images"
VIEWPORT = {"width": 1440, "height": 900}


def _find_aqueduct_exe() -> str:
    exe = ROOT / ".venv" / "Scripts" / "aqueduct.exe"
    if exe.exists():
        return str(exe)
    return "aqueduct"


def _wait_ready(base: str, timeout: float = 60.0) -> bool:
    """轮询 /api/runs 直至 200（Windows 冷启动 5s+，固定 sleep 不可靠）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/api/runs", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    exe = _find_aqueduct_exe()
    print(f"[capture] run={RUN_NAME} port={PORT}")

    server = subprocess.Popen(
        [exe, "ui", "--port", PORT],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    base = f"http://127.0.0.1:{PORT}"
    try:
        if not _wait_ready(base):
            print("[capture] UI 服务 60s 内未就绪，退出")
            return 1

        # playwright 用全局 python（venv 版本可能与 chromium 不匹配，见模块 docstring）
        # 默认取机器上的 Python314 安装（路径运行时拼，工号不入库——内容门禁）
        home = Path.home()
        global_python = os.environ.get("SCREENSHOT_PYTHON") or str(
            home / "AppData/Local/Programs/Python/Python314/python.exe"
        )
        if not Path(global_python).exists():
            global_python = "python"  # 兜底走 PATH

        snippet = f"""
from playwright.sync_api import sync_playwright
from pathlib import Path
import time

OUT_DIR = Path({str(OUT_DIR)!r})
base = {base!r}

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={VIEWPORT!r}, device_scale_factor=2)
    # networkidle 永不达成（3s 轮询）——domcontentloaded + 显式 selector
    page.goto(f"{{base}}/run/{RUN_NAME}", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector(".tabs", timeout=20000)
    time.sleep(1.5)
    page.screenshot(path=str(OUT_DIR / "web-run-detail.png"))
    print("saved web-run-detail.png")
    page.click("button.tab:nth-child(2)")
    page.wait_for_selector(".react-flow__node", timeout=20000)
    time.sleep(2)
    page.locator(".react-flow").first.scroll_into_view_if_needed()
    time.sleep(1)
    page.screenshot(path=str(OUT_DIR / "web-lineage.png"))
    print("saved web-lineage.png")
    browser.close()
"""
        proc = subprocess.run([global_python, "-c", snippet], timeout=120)
        return proc.returncode
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()


if __name__ == "__main__":
    sys.exit(main())

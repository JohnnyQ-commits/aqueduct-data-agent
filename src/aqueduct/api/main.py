"""FastAPI 应用工厂 — 托管 API + 已构建的 frontend/dist（SPA 回落）。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .routes import router


def create_app() -> FastAPI:
    app = FastAPI(title="Aqueduct Web UI", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],  # Vite dev server
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)
    _mount_frontend(app)
    return app


def _mount_frontend(app: FastAPI) -> None:
    """托管 frontend/dist；未构建时仅 API 可用（CLI 会回退 Gradio）。"""
    from ..config.settings import get_settings

    dist = get_settings().project_root / "frontend" / "dist"
    if not (dist / "index.html").exists():
        return
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> FileResponse:
        # /api/* 已由 router 先行匹配；其余全部回落 index.html（单页路由）。
        # no-store：index.html 引用带 hash 的 assets，重新构建后浏览器若缓存
        # 旧 index 会一直加载旧 bundle——UI 改版后用户看到的是上一个版本
        # （2026-11-10 实录：列表卡片改版后页面仍是旧表格）。
        # api/ 前缀不得回落 SPA：未匹配的 API 路径回 HTML 200 会把 404 伪装
        # 成 200（2026-11-23 知识库防穿越测试实录：/../ 路径拿到 index.html）。
        if full_path == "api" or full_path.startswith("api/"):
            from fastapi.responses import JSONResponse

            return JSONResponse({"detail": "not found"}, status_code=404)
        return FileResponse(
            dist / "index.html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )

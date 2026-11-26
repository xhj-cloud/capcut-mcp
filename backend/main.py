"""
FastAPI 应用入口
"""
import sys
from pathlib import Path

# 确保项目根目录在 sys.path 中
ROOT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT_DIR))

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from backend.config import config
from backend.routes.videos import router as videos_router
from backend.routes.analysis import router as analysis_router
from backend.routes.clips import router as clips_router

app = FastAPI(
    title="Video AI Analyzer",
    description="基于 LM Studio 的视频内容 AI 自动分析系统",
    version="1.0.0",
)

# CORS - 允许局域网访问
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# API 路由（必须在 mount 之前注册，否则会被静态文件拦截）
app.include_router(videos_router, prefix="/api/videos", tags=["视频管理"])
app.include_router(analysis_router, prefix="/api/analysis", tags=["AI 分析"])
app.include_router(clips_router, prefix="/api/clips", tags=["智能剪辑"])


@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "service": "video-analyzer",
        "version": "1.0.0",
    }


# 前端静态文件（mount 必须在 API 路由之后，否则会拦截 /api/* 请求）
frontend_dir = ROOT_DIR / "frontend"
if frontend_dir.is_dir():
    app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "backend.main:app",
        host=config.server.host,
        port=config.server.port,
        reload=False,
    )

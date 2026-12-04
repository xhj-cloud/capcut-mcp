"""
配置管理模块
从 config.yaml 和环境变量加载配置
"""
import os
import yaml
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"  # 服务无鉴权，默认仅本机；局域网访问需显式改 0.0.0.0
    port: int = 8000


@dataclass
class LMStudioConfig:
    base_url: str = "http://localhost:1234/v1"
    api_key: str = "lm-studio"
    model: str = "auto"
    timeout: int = 120


@dataclass
class AnalysisConfig:
    frame_interval: int = 1
    max_frames: int = 600
    batch_size: int = 1
    resize_frame_to: int = 1024
    max_concurrency: int = 2  # 逐帧分析最大并发 VLM 请求数（1=串行）


@dataclass
class PathsConfig:
    upload_dir: str = "./data/uploads"


@dataclass
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    lm_studio: LMStudioConfig = field(default_factory=LMStudioConfig)
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)


def _find_config_file() -> Optional[Path]:
    """查找配置文件"""
    candidates = [
        Path(os.environ.get("VIDEO_ANALYZER_CONFIG", "")),
        Path.cwd() / "config.yaml",
        Path(__file__).parent.parent / "config.yaml",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def load_config() -> AppConfig:
    """加载配置：config.yaml + 环境变量覆盖"""
    config = AppConfig()

    config_file = _find_config_file()
    if config_file:
        with open(config_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        if "server" in data:
            s = data["server"]
            config.server.host = s.get("host", config.server.host)
            config.server.port = int(s.get("port", config.server.port))

        if "lm_studio" in data:
            lm = data["lm_studio"]
            config.lm_studio.base_url = lm.get("base_url", config.lm_studio.base_url)
            config.lm_studio.api_key = lm.get("api_key", config.lm_studio.api_key)
            config.lm_studio.model = lm.get("model", config.lm_studio.model)
            config.lm_studio.timeout = int(lm.get("timeout", config.lm_studio.timeout))

        if "analysis" in data:
            a = data["analysis"]
            config.analysis.frame_interval = int(a.get("frame_interval", config.analysis.frame_interval))
            config.analysis.max_frames = int(a.get("max_frames", config.analysis.max_frames))
            config.analysis.batch_size = int(a.get("batch_size", config.analysis.batch_size))
            config.analysis.resize_frame_to = int(a.get("resize_frame_to", config.analysis.resize_frame_to))
            config.analysis.max_concurrency = int(a.get("max_concurrency", config.analysis.max_concurrency))

        if "paths" in data:
            p = data["paths"]
            config.paths.upload_dir = p.get("upload_dir", config.paths.upload_dir)

    # 环境变量覆盖
    config.lm_studio.base_url = os.environ.get("LM_STUDIO_URL", config.lm_studio.base_url)
    config.lm_studio.api_key = os.environ.get("LM_STUDIO_API_KEY", config.lm_studio.api_key)
    config.lm_studio.model = os.environ.get("LM_STUDIO_MODEL", config.lm_studio.model)
    config.server.port = int(os.environ.get("PORT", config.server.port))

    return config


# 全局单例
config: AppConfig = load_config()

# 项目根目录 (backend/ 的父目录)
ROOT_DIR = Path(__file__).parent.parent

"""
共享 fixtures：把上传目录指到临时目录，测试不触碰真实数据。

运行方式（项目根目录下）:
    .venv/bin/python -m pytest tests/ -v
"""
import pytest
from fastapi.testclient import TestClient

from backend.config import config
from backend.main import app


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    """临时上传目录（绝对路径），替换配置中的 paths.upload_dir。"""
    d = tmp_path / "uploads"
    d.mkdir()
    monkeypatch.setattr(config.paths, "upload_dir", str(d))
    return d


@pytest.fixture
def client(upload_dir):
    """FastAPI TestClient（依赖 upload_dir，确保先重定向配置）。"""
    with TestClient(app) as c:
        yield c

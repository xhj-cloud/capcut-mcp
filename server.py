"""
video-analyzer MCP 服务器入口（stdio 传输）。

从任意 cwd 启动（推荐，MCP 客户端配置用这个）:
    /Users/xianghaojing/projects/video-analyzer/.venv/bin/python \
        /Users/xianghaojing/projects/video-analyzer/server.py

等价于在项目根目录下:  python -m mcp_server
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.server import mcp  # noqa: E402

if __name__ == "__main__":
    mcp.run()

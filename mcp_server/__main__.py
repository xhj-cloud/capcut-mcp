"""
python -m mcp_server —— 启动 video-analyzer MCP 服务器（stdio 传输）。

DSH / Claude Code 等 MCP 客户端配置示例:
    command: <项目>/.venv/bin/python
    args:    ["-m", "mcp_server"]
    cwd:     <项目根目录>
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_server.server import mcp  # noqa: E402

if __name__ == "__main__":
    mcp.run()

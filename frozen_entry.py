"""
video-analyzer MCP 服务器的打包入口（PyInstaller 冻结 exe 用）。

开发时直接用顶层 server.py。本入口仅在以 PyInstaller 包运行时多做一层
「冻结引导」：
  1. 数据/配置落到 %APPDATA%\\capcut-mcp\\（可写、稳定，不依赖 MCP 客户端
     拉起 exe 时的 cwd）；首次运行自动生成 config.yaml（upload_dir 指向其
     下 uploads/）。
  2. 把随包内置的 ffmpeg/ffprobe 目录加进 PATH——朋友机器无需另装 ffmpeg。
非冻结运行时引导是 no-op，故本文件可与开发入口安全共存。
"""
import os
import sys
from pathlib import Path


def _frozen_bootstrap() -> None:
    if not getattr(sys, "frozen", False):
        return
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    base = Path(appdata) / "capcut-mcp"
    uploads = base / "uploads"
    try:
        uploads.mkdir(parents=True, exist_ok=True)
        cfg = base / "config.yaml"
        if not cfg.is_file():
            cfg.write_text(
                'paths:\n  upload_dir: "%s"\n' % str(uploads).replace("\\", "/"),
                encoding="utf-8",
            )
        os.environ["VIDEO_ANALYZER_CONFIG"] = str(cfg)
    except OSError:
        pass  # APPDATA 不可写时退回默认配置解析
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        ffdir = Path(meipass) / "ffmpeg"
        if ffdir.is_dir():
            os.environ["PATH"] = str(ffdir) + os.pathsep + os.environ.get("PATH", "")


_frozen_bootstrap()

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from mcp_server.server import mcp  # noqa: E402

if __name__ == "__main__":
    mcp.run()
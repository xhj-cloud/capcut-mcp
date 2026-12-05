"""
FCP 实机操作：FCPXML 推送到运行中的 Final Cut Pro + 磁盘验证 + 库扫描。

实测结论（FCP 12.x "Creator Studio", macOS, 2026-11）：
- 写入: `open -b com.apple.FinalCutApp <file.fcpxml>`（Launch Services，
  不需要自动化授权）。FCP 按文档内 <import-options> 的 library location
  导入，路径带 .fcpbundle 后缀时自动建库。
- 读取: AppleScript 脚本字典只读（libraries/events/projects），但本机
  `get name of every library` 报 -10004 权限违例（疑似订阅/许可门控），
  因此库清单一律走磁盘扫描（.fcpbundle 目录结构），不依赖 AppleScript。
- 验证: 导入后轮询 <bundle>/<event>/<project>/CurrentVersion.fcpevent
  出现即成功（FCP 落盘极快，通常 2s 内）。
"""
import re
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

# FCP bundle id（新旧版本一致）
FCP_BUNDLE_ID = "com.apple.FinalCutApp"

_VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".m4a", ".mp3", ".wav", ".aif", ".aiff",
               ".hevc", ".mkv", ".avi", ".wmv", ".flv", ".webm", ".mpg", ".mpeg",
               ".mov", ".prores", ".dv", ".mts", ".m2ts", ".3gp", ".amv"}


def fcp_app_name() -> Optional[str]:
    """本机 FCP 应用显示名（用于 open -a 与提示文案）。"""
    for name in ["Final Cut Pro Creator Studio", "Final Cut Pro"]:
        if (Path("/Applications") / f"{name}.app").is_dir():
            return name
    return None


def fcp_available() -> tuple[bool, str]:
    if fcp_app_name():
        return True, ""
    return False, "未找到 Final Cut Pro（/Applications 下无 FCP 应用）"


def push_fcpxml(
    fcpxml_path: str | Path,
    wait_timeout: float = 90.0,
) -> dict:
    """把 FCPXML 推送给 FCP，并轮询磁盘验证导入落地。

    返回 {sent, method, verified, library, event, project, elapsed}。
    verified=False 时带 reason（FCP 未运行 / 超时未见落盘 / 打开失败）。
    """
    path = Path(fcpxml_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"FCPXML 不存在: {path}")
    xml_text = path.read_text(encoding="utf-8")

    # 从 import-options 里解析目标库（验证用）
    m = re.search(r'key="library location"\s+value="([^"]+)"', xml_text)
    lib_path: Optional[Path] = None
    if m:
        loc = m.group(1)
        if loc.startswith("file://"):
            lib_path = Path(unquote(loc[7:]))
    # 预期事件/项目名
    em = re.search(r'<event[^>]*name="([^"]*)"', xml_text)
    pm = re.search(r'<project[^>]*name="([^"]*)"', xml_text)
    event_name = em.group(1) if em else None
    project_name = pm.group(1) if pm else None

    before = _projects_on_disk(lib_path) if lib_path else set()
    t0 = time.time()
    proc = subprocess.run(
        ["open", "-b", FCP_BUNDLE_ID, str(path)],
        capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    )
    if proc.returncode != 0:
        return {
            "sent": str(path), "method": "launch_services", "verified": False,
            "reason": f"open 失败: {(proc.stderr or proc.stdout).strip()[:300]}",
            "library": None, "event": event_name, "project": project_name,
            "elapsed": round(time.time() - t0, 2),
        }

    # 轮询磁盘
    deadline = t0 + wait_timeout
    last_projects = before
    while time.time() < deadline:
        time.sleep(2)
        if lib_path is None:
            # 没有显式目标库：全盘扫最近的 .fcpbundle 变化（保守：只报 verified 不确定）
            continue
        cur = _projects_on_disk(lib_path)
        new = cur - before
        last_projects = cur
        if project_name and any(project_name in p for p in new):
            return {
                "sent": str(path), "method": "launch_services", "verified": True,
                "library": str(lib_path), "event": event_name,
                "project": project_name, "elapsed": round(time.time() - t0, 2),
            }
    reason = ("导入未在超时前落盘（FCP 可能弹了对话框，或 DTD 校验失败——"
              "请检查 FCP 窗口）" if project_name else "无预期项目名，未能自动验证")
    return {
        "sent": str(path), "method": "launch_services", "verified": False,
        "reason": reason, "library": str(lib_path) if lib_path else None,
        "event": event_name, "project": project_name,
        "elapsed": round(time.time() - t0, 2),
    }


def _projects_on_disk(bundle: Optional[Path]) -> set[str]:
    """库内项目名集合（<event>/<project>/CurrentVersion.fcpevent）。"""
    if bundle is None or not bundle.is_dir():
        return set()
    return {p.parent.name for p in bundle.glob("*/*/CurrentVersion.fcpevent")}


def list_fcp_libraries(roots: Optional[list[str]] = None) -> list[dict]:
    """磁盘扫描 .fcpbundle / .fcplibrary（不依赖 AppleScript）。

    roots 缺省: ~/Movies、~/Desktop、~/Documents。
    返回 [{path, format, events:[{name, projects:[...]}]}]。
    """
    default_roots = [Path.home() / "Movies", Path.home() / "Desktop",
                     Path.home() / "Documents"]
    root_paths = [Path(r).expanduser() for r in (roots or default_roots)]
    out: list[dict] = []
    for root in root_paths:
        if not root.is_dir():
            continue
        for bundle in sorted(root.glob("*.fcpbundle")):
            events = []
            for event_dir in sorted(bundle.iterdir()):
                if not event_dir.is_dir() or event_dir.name.startswith("__"):
                    continue
                projects = [
                    p.name for p in event_dir.glob("*/CurrentVersion.fcpevent")
                ]
                # 事件自身也可能就是 CurrentVersion.fcpevent 直接挂项目
                events.append({"name": event_dir.name, "projects": projects})
            if events:
                out.append({"path": str(bundle), "format": "fcpbundle",
                            "events": events})
    return out

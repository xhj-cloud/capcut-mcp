"""
FCPXML 生成器：产出符合官方 DTD 的 FCPXML 工程文档（FCP 12.x / DTD v1.14）。

要点（全部经 FCP 12.4 实测验证）：
- DTD 在 FCP 应用包内: Contents/Frameworks/Interchange.framework/.../Resources/FCPXMLv*.dtd
- <fcpxml> 子元素顺序: import-options?, resources?, (library | event*)
- <resources> 只接受 asset | effect | format | media | locator
- <asset> 必须含 <media-rep src="file://..."> 子元素（没有 src 属性！）
- <project> 恰好一个 <sequence> 子元素；<sequence> 必须含 <spine>
- <spine> 内是 <asset-clip ref=... offset=... start=... duration=...>
- 时间用精确分数 "50/25s"（帧数/帧率），FCP 原生格式
- import-options 的 library location 带 .fcpbundle 后缀时 FCP 会自动建库
- 推送: open -b com.apple.FinalCutApp <file>（Launch Services，无需自动化授权）
- 验证: 导入后在磁盘上轮询 <event>/<project>/CurrentVersion.fcpevent

参考: DareDev256/fcp-mcp-server（MIT），其 live.py 的 push/verify 策略。
"""
import shutil
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

# FCP 应用候选（新版叫 Creator Studio，老版叫 Final Cut Pro）
_FCP_APP_CANDIDATES = [
    "/Applications/Final Cut Pro Creator Studio.app",
    "/Applications/Final Cut Pro.app",
]


def _dtd_dir() -> Optional[Path]:
    for app in _FCP_APP_CANDIDATES:
        p = Path(app)
        if p.is_dir():
            d = p / "Contents/Frameworks/Interchange.framework/Versions/A/Resources"
            if d.is_dir():
                return d
    return None


def find_fcpxml_dtd(version: str = "1.14") -> Optional[Path]:
    """按版本号找 FCP 应用包内的 FCPXML DTD（FCPXMLv{maj}_{min}.dtd）。

    FCP 按文档 version 属性选用对应 DTD，本地验证必须对齐。
    找不到精确版本时回退到最接近的较低版本。
    """
    d = _dtd_dir()
    if d is None:
        return None
    try:
        maj, minor = (int(x) for x in str(version).split("."))
    except Exception:
        return None
    exact = d / f"FCPXMLv{maj}_{minor}.dtd"
    if exact.is_file():
        return exact
    # 回退: 找不大于目标的最大版本
    best = None
    for f in d.glob("FCPXMLv*.dtd"):
        try:
            v = f.stem[len("FCPXMLv"):].replace(".", "_").split("_")
            key = (int(v[0]), int(v[1]))
        except Exception:
            continue
        if key <= (maj, minor) and (best is None or key > best[0]):
            best = (key, f)
    return best[1] if best else None


def validate_fcpxml(xml_text: str) -> tuple[bool, str]:
    """用 FCP 自带 DTD 本地验证（xmllint），推送前拦截结构错误。

    返回 (是否合规, 错误信息)。xmllint 或 DTD 缺失时返回 (True, "skipped: ...")，
    不阻塞推送（FCP 自己还会验一遍）。
    """
    import re as _re
    vm = _re.search(r'<fcpxml[^>]*version="([^"]+)"', xml_text)
    version = vm.group(1) if vm else "1.14"
    dtd = find_fcpxml_dtd(version)
    if dtd is None:
        return True, f"skipped: FCP DTD v{version} not found"
    if shutil.which("xmllint") is None:
        return True, "skipped: xmllint not found"
    # DTD 路径含空格，复制到无空格位置再引用
    dtd_copy = Path(tempfile.gettempdir()) / "fcpxml_validate.dtd"
    shutil.copy2(dtd, dtd_copy)
    doc = xml_text.replace(
        "<!DOCTYPE fcpxml>",
        f'<!DOCTYPE fcpxml SYSTEM "file://{dtd_copy}">',
        1,
    )
    with tempfile.NamedTemporaryFile("w", suffix=".fcpxml", delete=False, encoding="utf-8") as f:
        f.write(doc)
        tmp = f.name
    try:
        r = subprocess.run(
            ["xmllint", "--noout", "--valid", tmp],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
        )
        if r.returncode == 0:
            return True, "ok"
        return False, (r.stderr or r.stdout).strip()[:800]
    finally:
        Path(tmp).unlink(missing_ok=True)


def _file_url(path: Path) -> str:
    return "file://" + str(path).replace(" ", "%20")


def _fmt_time(seconds: float, fps: float) -> str:
    """秒 → FCP 分数时间 "N/Ds"（帧对齐，避免浮点误差）。"""
    if fps <= 0:
        return f"{seconds:g}s"
    frames = max(1, round(seconds * fps))
    if fps == int(fps):
        return f"{frames}/{int(fps)}s"
    return f"{seconds:g}s"


# ---------------------------------------------------------------- 读取


def _parse_time(s) -> float:
    """FCPXML 时间值 → 秒。支持 "2s" / "50/25s" / "01:00:00:00" / 纯数字。"""
    if s is None:
        return 0.0
    s = str(s).strip()
    if s.endswith("s") and ":" not in s:
        s = s[:-1]
        if "/" in s:
            n, d = s.split("/", 1)
            return float(n) / float(d)
        return float(s)
    if ":" in s:  # 时码 HH:MM:SS:FF（按 25fps 近似；精确值需要 fps 参数）
        parts = [float(x) for x in s.split(":")]
        return parts[0] * 3600 + parts[1] * 60 + parts[2] + (parts[3] / 25 if len(parts) == 4 else 0)
    return float(s)


def parse_fcpxml(xml_path: str | Path) -> dict:
    """解析 FCP 导出的 FCPXML 工程 → 归一化时间线。

    返回 {project, event, fps, duration_s, clips:[{media_path, media_name,
    source_in_s, source_out_s, timeline_start_s, timeline_duration_s,
    track_type, track_index}]}。
    与 jianying.read_draft 的输出结构对齐，方便 AI 统一处理。
    """
    tree = ET.parse(str(xml_path))
    root = tree.getroot()
    # fps / format
    fps = 25.0
    fmt_el = root.find("resources/format")
    if fmt_el is not None and fmt_el.get("frameDuration"):
        fps = 1.0 / _parse_time(fmt_el.get("frameDuration"))
    # 素材: asset → media-rep src
    media: dict[str, dict] = {}
    for a in root.iter("asset"):
        mid = a.get("id")
        mr = a.find("media-rep")
        if mid and mr is not None:
            src = mr.get("src", "")
            path = src[7:] if src.startswith("file://") else src
            from urllib.parse import unquote
            media[mid] = {"media_path": unquote(path),
                          "media_name": a.get("name") or unquote(Path(path).name),
                          "media_duration_s": _parse_time(a.get("duration"))}
    # 时间线: 每个 project 一个 sequence（v1 只取第一个）
    proj = root.find(".//project")
    event = root.find(".//event")
    out: dict = {
        "project": proj.get("name") if proj is not None else "",
        "event": event.get("name") if event is not None else "",
        "fps": fps,
        "duration_s": 0.0,
        "clips": [],
    }
    seq = root.find(".//sequence") if proj is None else proj.find("sequence")
    if seq is not None:
        out["duration_s"] = round(_parse_time(seq.get("duration")), 3)
    for spine in root.iter("spine"):
        for i, clip in enumerate(spine.iter("asset-clip")):
            ref = clip.get("ref", "")
            m = media.get(ref, {})
            out["clips"].append({
                "track_type": "video",
                "track_index": 0,
                "media_path": m.get("media_path", ""),
                "media_name": m.get("media_name", clip.get("name", "")),
                "source_in_s": round(_parse_time(clip.get("start")), 3),
                "source_out_s": round(_parse_time(clip.get("start")) + _parse_time(clip.get("duration")), 3),
                "timeline_start_s": round(_parse_time(clip.get("offset")), 3),
                "timeline_duration_s": round(_parse_time(clip.get("duration")), 3),
            })
    return out


class FcpxmlBuilder:
    """构建 library → event → project → sequence(spine) 的 FCPXML 文档。

    用法:
        b = FcpxmlBuilder(fps=25, width=1920, height=1080)
        aid = b.add_asset("/path/a.mp4", duration=120.0, has_audio=True)
        b.add_clip(aid, offset=0.0, start=10.0, duration=5.0, name="片段1")
        b.add_clip(aid, offset=5.0, start=40.0, duration=8.0, name="片段2")
        xml = b.build(event_name="AI剪辑", project_name="高光合集",
                      library_location="~/Movies/AI剪辑.fcpbundle")
    """

    def __init__(self, fps: float = 25, width: int = 1920, height: int = 1080):
        self.fps = fps
        self.width = width
        self.height = height
        self._format_id = "fmt1"
        self._assets: dict[str, str] = {}    # media path -> asset id
        self._asset_meta: dict[str, dict] = {}
        self._n_assets = 0
        self.clips: list[dict] = []

    def add_asset(
        self,
        media_path,
        duration: float,
        has_video: bool = True,
        has_audio: bool = True,
    ) -> str:
        """登记一个素材（同一路径去重），返回 asset id。"""
        key = str(Path(media_path).expanduser().resolve())
        if key in self._assets:
            return self._assets[key]
        self._n_assets += 1
        aid = f"asset{self._n_assets}"
        self._assets[key] = aid
        self._asset_meta[key] = {
            "id": aid,
            "name": Path(key).name,
            "duration": duration,
            "has_video": has_video,
            "has_audio": has_audio,
        }
        return aid

    def add_clip(
        self,
        asset_id: str,
        offset: float,
        start: float,
        duration: float,
        name: str = "",
    ):
        """spine 上追加一个片段: offset=时间线位置, start=素材内起点。"""
        self.clips.append({
            "ref": asset_id,
            "offset": offset,
            "start": start,
            "duration": duration,
            "name": name,
        })

    def build(
        self,
        event_name: str,
        project_name: str,
        library_location: Optional[str] = None,
        suppress_warnings: bool = True,
        copy_assets: Optional[bool] = None,
        mod_date: str = "",
    ) -> str:
        root = ET.Element("fcpxml", version="1.14")

        # 1) import-options（必须第一个子元素）
        if library_location or suppress_warnings or copy_assets is not None:
            opts = ET.SubElement(root, "import-options")
            if library_location:
                lib = Path(library_location).expanduser()
                if not lib.is_absolute():
                    lib = Path.home() / lib
                if lib.suffix.lower() != ".fcpbundle":
                    lib = lib.with_suffix(".fcpbundle")
                ET.SubElement(opts, "option",
                              **{"key": "library location",
                                 "value": _file_url(lib.resolve())})
            ET.SubElement(opts, "option",
                          **{"key": "suppress warnings",
                             "value": "1" if suppress_warnings else "0"})
            if copy_assets is not None:
                ET.SubElement(opts, "option",
                              **{"key": "copy assets",
                                 "value": "1" if copy_assets else "0"})

        # 2) resources
        res = ET.SubElement(root, "resources")
        ET.SubElement(res, "format", id=self._format_id,
                      name=f"{self.height}p{int(self.fps)}",
                      frameDuration=f"1/{int(self.fps)}s",
                      width=str(self.width), height=str(self.height))
        for key, meta in self._asset_meta.items():
            a = ET.SubElement(res, "asset", id=meta["id"], name=meta["name"],
                              start="0s",
                              duration=_fmt_time(meta["duration"], self.fps),
                              hasVideo="1" if meta["has_video"] else "0",
                              hasAudio="1" if meta["has_audio"] else "0",
                              format=self._format_id)
            ET.SubElement(a, "media-rep", src=_file_url(Path(key)),
                          suggestedFilename=meta["name"])

        # 3) library → event → project → sequence → spine
        lib_el = ET.SubElement(root, "library")
        ev = ET.SubElement(lib_el, "event", name=event_name,
                           uid=str(uuid.uuid4()).upper())
        proj = ET.SubElement(ev, "project", name=project_name,
                             uid=str(uuid.uuid4()).upper(),
                             **({"modDate": mod_date} if mod_date else {}))
        total = max((c["offset"] + c["duration"] for c in self.clips), default=0.0)
        seq = ET.SubElement(proj, "sequence", format=self._format_id,
                            duration=_fmt_time(total, self.fps),
                            tcStart="0s", tcFormat="NDF",
                            audioLayout="stereo", audioRate="48k")
        spine = ET.SubElement(seq, "spine")
        for c in self.clips:
            ET.SubElement(spine, "asset-clip", ref=c["ref"],
                          offset=_fmt_time(c["offset"], self.fps),
                          **({"name": c["name"]} if c["name"] else {}),
                          start=_fmt_time(c["start"], self.fps),
                          duration=_fmt_time(c["duration"], self.fps),
                          format=self._format_id)

        body = ET.tostring(root, encoding="unicode")
        return ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE fcpxml>\n' + body + "\n")

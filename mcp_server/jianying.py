"""
剪映 Pro（VideoFusion-macOS / com.lemon.lvpro）草稿读写。

格式（实测, app 10.8.0, 2026-11）：
- 新格式（当前 app 写入）:
    <draft>/Timelines/project.json          明文，时间线注册表
    <draft>/Timelines/<UUID>/template.tmp   明文，时间线 JSON（真正内容）
    根目录 draft_info.json / draft_meta_info.json / template-2.tmp 均为加密，
    由 app 自己写入；离线新建草稿不需要它们（实测 11月19日 草稿创建时缺失）。
- 老格式（旧版 app）: <draft>/template.tmp 明文时间线 JSON
- 草稿注册表: <root>/root_meta_info.json → all_draft_store[]（明文）
- 时间单位: 微秒

读取: 双格式自动识别 → 归一化时间线（素材路径 + 源 in/out + 时间线位置）。
写入: 新格式新建草稿 + 注册表登记（root_meta_info.json 先备份）。
  写入后需在剪映中打开验证（草稿 JSON 为非官方格式，app 升级可能变）。

参考: wqeqwedq/pyJianYingDraft（MIT）的素材/片段字段定义。
"""
import copy
import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional

_TEMPLATE_PATH = Path(__file__).parent / "jianying_template.json"


def drafts_root() -> Path:
    """草稿根目录。可用环境变量 CAPCUT_DRAFTS_ROOT 覆盖（测试/多用户）。"""
    import os
    env = os.environ.get("CAPCUT_DRAFTS_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


def _timeline_files(draft_dir: Path):
    """返回 [(timeline_id, template_path, registry_path|None)]，双格式识别。"""
    out = []
    tl = draft_dir / "Timelines"
    if tl.is_dir() and (tl / "project.json").is_file():
        try:
            reg = json.loads((tl / "project.json").read_text(encoding="utf-8"))
        except Exception:
            reg = {}
        for t in reg.get("timelines", []):
            tid = t.get("id")
            f = tl / tid / "template.tmp"
            if tid and f.is_file():
                out.append((tid, f, tl / "project.json"))
    if (draft_dir / "template.tmp").is_file():
        out.append(("root", draft_dir / "template.tmp", None))
    return out


def list_drafts(roots: Optional[list] = None) -> list[dict]:
    """扫描草稿根目录，返回每个草稿的摘要（不依赖 app 运行）。"""
    root = drafts_root()
    if not root.is_dir():
        return []
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        entries = _timeline_files(d)
        if not entries:
            continue
        _, tpl, _ = entries[0]
        info = {"name": d.name, "path": str(d),
                "format": "new" if (d / "Timelines").is_dir() else "old",
                "timelines": len(entries)}
        try:
            data = json.loads(tpl.read_text(encoding="utf-8"))
            info["duration_s"] = round(data.get("duration", 0) / 1e6, 3)
            info["fps"] = data.get("fps")
            tracks = data.get("tracks", [])
            info["tracks"] = len(tracks)
            info["clips"] = sum(len(t.get("segments", [])) for t in tracks)
            info["videos"] = len(data.get("materials", {}).get("videos", []))
        except Exception as e:
            info["error"] = f"template.tmp 解析失败: {type(e).__name__}"
        out.append(info)
    return out


def _extract_clips(data: dict) -> list[dict]:
    """从时间线 JSON 提取归一化片段列表。"""
    videos = data.get("materials", {}).get("videos", [])
    # material_id → 素材信息（兼容平铺与包装两种 schema）
    media: dict[str, dict] = {}
    for v in videos:
        inner = v
        if isinstance(v, dict) and isinstance(v.get("materials"), list) and v["materials"]:
            inner = v["materials"][0]
        mid = inner.get("id") or v.get("id") or inner.get("material_id")
        if mid:
            media[mid] = {
                "media_path": inner.get("path", ""),
                "media_name": inner.get("name") or inner.get("material_name")
                              or (Path(inner.get("path", "")).name if inner.get("path") else ""),
                "media_duration_s": (inner.get("duration") or 0) / 1e6,
            }
    clips = []
    for ti, track in enumerate(data.get("tracks", [])):
        for si, seg in enumerate(track.get("segments", [])):
            src = seg.get("source_timerange") or {}
            tgt = seg.get("target_timerange") or {}
            m = media.get(seg.get("material_id"), {})
            clips.append({
                "track_type": track.get("type", "video"),
                "track_index": ti,
                "segment_index": si,
                "media_path": m.get("media_path", ""),
                "media_name": m.get("media_name", ""),
                "source_in_s": src.get("start", 0) / 1e6,
                "source_out_s": src.get("end", 0) / 1e6,
                "timeline_start_s": tgt.get("start", 0) / 1e6,
                "timeline_duration_s": (tgt.get("end", 0) - tgt.get("start", 0)) / 1e6,
            })
    return clips


def read_draft(name_or_path) -> dict:
    """读取一个剪映草稿（按名称或路径），返回归一化时间线。"""
    root = drafts_root()
    d = Path(name_or_path).expanduser()
    if not d.is_absolute():
        d = root / name_or_path
    if not d.is_dir():
        raise FileNotFoundError(f"草稿不存在: {d}")
    entries = _timeline_files(d)
    if not entries:
        raise ValueError(f"草稿内找不到时间线（无 Timelines/project.json 或 template.tmp）: {d}")
    # 主时间线优先
    tid = None
    if entries[0][2] is not None:
        reg = json.loads(entries[0][2].read_text(encoding="utf-8"))
        tid = reg.get("main_timeline_id")
    tpl = next((f for (i, f, _) in entries if i == tid), entries[0][1])
    data = json.loads(tpl.read_text(encoding="utf-8"))
    return {
        "name": d.name,
        "path": str(d),
        "format": "new" if (d / "Timelines").is_dir() else "old",
        "fps": data.get("fps"),
        "duration_s": round(data.get("duration", 0) / 1e6, 3),
        "canvas": data.get("canvas_config", {}),
        "clips": _extract_clips(data),
    }


# ---------------------------------------------------------------- 写入


def _skeleton() -> dict:
    tpl = json.loads(_TEMPLATE_PATH.read_text(encoding="utf-8"))
    tpl = copy.deepcopy(tpl)
    tpl["id"] = str(uuid.uuid4()).upper()
    tpl["create_time"] = int(time.time() * 1e6)
    tpl["update_time"] = tpl["create_time"]
    tpl["duration"] = 0
    tpl["tracks"] = []
    tpl["materials"] = {k: [] for k in tpl.get("materials", {})}
    return tpl


def generate_draft(
    name: str,
    clips: list[dict],
    fps: float = 30,
    width: int = 1920,
    height: int = 1080,
    timeline_name: str = "时间线01",
    cover_image: Optional[str] = None,
    register: bool = True,
) -> dict:
    """新建剪映草稿（新格式），clips 每项:
        {media_path, in_s?, out_s? 或 duration_s?, at_s?}
    at_s = 时间线位置（缺省自动顺序拼接）；in_s/out_s = 素材内截取范围（缺省从头）。

    返回 {draft_path, timeline_id, registered, duration_s, clips_placed}。
    注意: 草稿 JSON 为非官方格式，创建后请在剪映中打开验证；
    app 打开/保存时会重写加密元数据。
    """
    root = drafts_root()
    root.mkdir(parents=True, exist_ok=True)
    d = root / name
    if d.exists():
        raise FileExistsError(f"草稿已存在: {d}")

    timeline_id = str(uuid.uuid4()).upper()
    now_us = int(time.time() * 1e6)

    data = _skeleton()
    data["name"] = name
    data["fps"] = fps
    data["canvas_config"] = {"background": None, "width": width,
                             "height": height, "ratio": "original"}

    # 素材（按 resolve 后路径去重）
    assets: dict[str, str] = {}
    video_mats = []
    for c in clips:
        p = Path(c["media_path"]).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"素材不存在: {p}")
        key = str(p.resolve())
        if key not in assets:
            mid = uuid.uuid4().hex
            assets[key] = mid
            dur_us = int(c.get("media_duration_s", 0) * 1e6)
            video_mats.append({
                "id": mid,
                "category_name": "local",
                "material_name": p.name,
                "media_path": "",
                "path": key,
                "duration": dur_us,
                "width": width,
                "height": height,
                "type": "video",
                "local_material_id": "",
            })
    data["materials"]["videos"] = video_mats

    # 片段与轨道
    cur = 0.0
    segments = []
    for i, c in enumerate(clips):
        mid = assets[str(Path(c["media_path"]).expanduser().resolve())]
        at = c.get("at_s", cur)
        in_s = c.get("in_s", 0.0)
        if "out_s" in c:
            dur = c["out_s"] - in_s
        else:
            dur = c.get("duration_s", 2.0)
        at_us = int(at * 1e6)
        dur_us = int(dur * 1e6)
        in_us = int(in_s * 1e6)
        segments.append({
            "id": uuid.uuid4().hex,
            "material_id": mid,
            "source_timerange": {"start": in_us, "end": in_us + dur_us},
            "target_timerange": {"start": at_us, "end": at_us + dur_us},
            "speed": 1.0,
            "volume": 1.0,
            "extra_material_refs": [],
            "render_index": 0,
            "track_render_index": 0,
            "visible": True,
            "reverse": False,
            "common_keyframes": [],
            "keyframe_refs": [],
            "clip": {
                "alpha": 1.0, "rotation": 0.0, "x": 0.0, "y": 0.0,
                "zoom_x": 1.0, "zoom_y": 1.0,
            },
            "uniform_scale": {"on": False, "value": 1.0},
        })
        cur = at + dur
    if segments:
        data["tracks"] = [{
            "attribute": 0, "flag": 0,
            "id": uuid.uuid4().hex,
            "is_default_name": False,
            "name": "主轨",
            "segments": segments,
            "type": "video",
            "render_index": 0,
        }]
        data["duration"] = int(cur * 1e6)

    # 落盘: 新格式目录结构
    (d / "Timelines").mkdir(parents=True)
    (d / "Timelines" / timeline_id).mkdir()
    (d / "Timelines" / "project.json").write_text(json.dumps({
        "config": {"color_space": -1, "render_index_track_mode_on": False,
                   "use_float_render": False},
        "create_time": now_us,
        "id": str(uuid.uuid4()).upper(),
        "main_timeline_id": timeline_id,
        "timelines": [{"create_time": now_us, "id": timeline_id,
                       "is_marked_delete": False, "name": timeline_name,
                       "update_time": now_us}],
        "update_time": now_us,
        "version": 0,
    }, ensure_ascii=False), encoding="utf-8")
    (d / "Timelines" / timeline_id / "template.tmp").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (d / "timeline_layout.json").write_text(json.dumps({
        "activeTimeline": timeline_id,
        "dockItems": [{"dockIndex": 0, "ratio": 1,
                       "timelineIds": [timeline_id],
                       "timelineNames": [timeline_name]}],
        "layoutOrientation": 1,
    }, ensure_ascii=False), encoding="utf-8")
    if cover_image and Path(cover_image).is_file():
        shutil.copy2(cover_image, d / "draft_cover.jpg")

    registered = False
    if register:
        registered = _register_in_root_meta(d, name, now_us,
                                            int(cur * 1e6),
                                            (d / "draft_cover.jpg").is_file())
    return {
        "draft_path": str(d),
        "timeline_id": timeline_id,
        "registered": registered,
        "duration_s": round(cur, 3),
        "clips_placed": len(segments),
    }


def _register_in_root_meta(draft_dir: Path, name: str, now_us: int,
                           duration_us: int, has_cover: bool) -> bool:
    """把新草稿登记进 root_meta_info.json（先备份）。失败不阻塞（app 可能自动发现）。"""
    meta_file = drafts_root() / "root_meta_info.json"
    if not meta_file.is_file():
        return False
    try:
        shutil.copy2(meta_file, meta_file.with_suffix(".json.bak-mcp"))
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        store = meta.setdefault("all_draft_store", [])
        store.append({
            "cloud_draft_cover": False,
            "cloud_draft_sync": False,
            "draft_cloud_last_action_download": False,
            "draft_cloud_purchase_info": "",
            "draft_cloud_template_id": "",
            "draft_cloud_tutorial_info": "",
            "draft_cloud_videocut_purchase_info": "",
            "draft_cover": str(draft_dir / "draft_cover.jpg") if has_cover else "",
            "draft_fold_path": str(draft_dir),
            "draft_id": str(uuid.uuid4()).upper(),
            "draft_is_ai_shorts": False,
            "draft_is_cloud_temp_draft": False,
            "draft_is_invisible": False,
            "draft_is_pippit_draft": False,
            "draft_is_web_article_video": False,
            "draft_json_file": str(draft_dir / "draft_info.json"),
            "draft_name": name,
            "draft_new_version": "",
            "draft_root_path": str(drafts_root()),
            "draft_timeline_materials_size": 0,
            "draft_type": "",
            "draft_web_article_video_enter_from": "",
            "pippit_avatar_url": "",
            "pippit_extra_info": "",
            "pippit_id": "",
            "pippit_user_name": "",
            "streaming_edit_draft_ready": True,
            "tm_draft_cloud_completed": "",
            "tm_draft_cloud_entry_id": -1,
            "tm_draft_cloud_modified": 0,
            "tm_draft_cloud_parent_entry_id": -1,
            "tm_draft_cloud_space_id": -1,
            "tm_draft_cloud_user_id": -1,
            "tm_draft_create": now_us,
            "tm_draft_modified": now_us,
            "tm_draft_removed": 0,
            "tm_duration": duration_us,
        })
        meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False

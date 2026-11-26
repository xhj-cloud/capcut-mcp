"""
剪映 Pro（VideoFusion-macOS / com.lemon.lvpro）草稿读写。

格式（实测, app 10.8.0, 2026-11）：
- 新格式（当前 app 写入）:
    <draft>/Timelines/project.json           明文，时间线注册表
    <draft>/Timelines/<UUID>/template.tmp    明文，时间线 JSON
    <draft>/draft_info.json                  加密，时间线 JSON（可信源，
                                             app 打开时以此为准重写 template.tmp）
    <draft>/template-2.tmp                   加密，同 draft_info.json
    <draft>/Timelines/<UUID>/draft_info.json 加密，同上
    <draft>/Timelines/<UUID>/template-2.tmp  加密，同上
    <draft>/draft_meta_info.json             加密，草稿元数据
      （draft_name/draft_id/draft_fold_path/tm_* 时间戳等）
- 加密 = AES-GCM（Crypto++），密钥内嵌在 app 的 libvideoeditor.dylib 中。
  本模块通过 jy_crypto_shim.cpp（dlopen 该 dylib 调 lvve::EncryptUtils）
  完成加解密 —— 不自行实现密钥，app 升级换钥后需重新验证。
- 草稿注册表: <root>/root_meta_info.json → all_draft_store[]（明文）
- 时间单位: 微秒

读取: 优先解密 draft_info.json（可信源），失败回退 template.tmp。
写入: 全克隆一个真实 donor 草稿（保留 app 生成的全部结构与附件），
  替换时间线内容 + 用 shim 重新加密 5 处加密文件 + 更新注册表。
  写入后需在剪映中打开验证（草稿 JSON 为非官方格式，app 升级可能变）。

参考: wqeqwedq/pyJianYingDraft（MIT）的素材/片段字段定义。
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

_TEMPLATE_PATH = Path(__file__).parent / "jianying_template.json"
_SHIM_SRC = Path(__file__).parent / "jy_crypto_shim.cpp"

# 加密文件相对草稿目录的位置（时间线 JSON 的 4 份 + 元数据 1 份）
_ENCRYPTED_TIMELINE_FILES = [
    "draft_info.json",
    "template-2.tmp",
]
_ENCRYPTED_TIMELINE_FILES_TL = [
    "draft_info.json",
    "template-2.tmp",
]


def drafts_root() -> Path:
    """草稿根目录。可用环境变量 CAPCUT_DRAFTS_ROOT 覆盖（测试/多用户）。"""
    env = os.environ.get("CAPCUT_DRAFTS_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


# ---------------------------------------------------------------- 加解密

def _shim_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    p = Path(base) / "video-analyzer-mcp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def find_dylib() -> Optional[Path]:
    """定位剪映 app 的 libvideoeditor.dylib。JY_DYLIB 环境变量优先。"""
    env = os.environ.get("JY_DYLIB")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    import glob
    hits = glob.glob("/Applications/*[Vv]ideoFusion*.app/Contents/Frameworks/"
                     "libvideoeditor.dylib")
    hits += glob.glob(os.path.expanduser("~/Applications/*[Vv]ideoFusion*.app/"
                                         "Contents/Frameworks/libvideoeditor.dylib"))
    return Path(hits[0]) if hits else None


def _shim_binary() -> Path:
    """编译（或复用缓存中的）加解密 shim。"""
    dylib = find_dylib()
    if dylib is None:
        raise RuntimeError(
            "未找到剪映 app（libvideoeditor.dylib）。安装剪映 Pro 或设置 JY_DYLIB。")
    cache = _shim_cache_dir()
    bin_path = cache / "jy_crypto_shim"
    if bin_path.is_file():
        if bin_path.stat().st_mtime >= _SHIM_SRC.stat().st_mtime:
            return bin_path
    # 编译
    out = subprocess.run(
        ["clang++", "-std=c++17", "-O1", "-o", str(bin_path.with_suffix(".new")),
         str(_SHIM_SRC)],
        capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"shim 编译失败: {out.stderr[:500]}")
    os.replace(str(bin_path.with_suffix(".new")), str(bin_path))
    return bin_path


def _run_shim(mode: str, text: str) -> str:
    """调用 shim 做 encrypt/decrypt（子进程隔离，崩溃不影响 MCP 服务）。"""
    shim = _shim_binary()
    dylib = find_dylib()
    cache = _shim_cache_dir()
    inp, outp = cache / ".jy_in.tmp", cache / ".jy_out.tmp"
    inp.write_text(text, encoding="utf-8")
    env = dict(os.environ)
    env["JY_DYLIB"] = str(dylib)
    # dylib 的依赖库都在 app 的 Frameworks 目录
    env["DYLD_LIBRARY_PATH"] = str(dylib.parent) + os.pathsep + \
        env.get("DYLD_LIBRARY_PATH", "")
    r = subprocess.run([str(shim), mode, str(inp), str(outp)],
                       capture_output=True, text=True, env=env, timeout=120)
    try:
        if r.returncode != 0:
            raise RuntimeError(f"剪映草稿{'加密' if mode == 'encrypt' else '解密'}失败: "
                               f"{r.stderr.strip()[:300]}")
        return outp.read_text(encoding="utf-8")
    finally:
        for f in (inp, outp):
            try:
                f.unlink()
            except OSError:
                pass


def jy_encrypt(plain: str) -> str:
    """用剪映 app 自身的加密器加密草稿 JSON → base64 密文。"""
    return _run_shim("encrypt", plain)


def jy_decrypt(cipher: str) -> str:
    """解密剪映草稿加密文件 → 明文 JSON 字符串。失败抛 RuntimeError。"""
    return _run_shim("decrypt", cipher)


def _try_decrypt_file(p: Path) -> Optional[str]:
    try:
        return jy_decrypt(p.read_text(encoding="utf-8").strip())
    except Exception:
        return None


# ---------------------------------------------------------------- 读取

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


def _load_timeline_data(draft_dir: Path) -> tuple[dict, str]:
    """加载草稿主时间线 JSON。

    优先解密根 draft_info.json（app 的可信源）；失败回退明文 template.tmp。
    返回 (data, source)，source ∈ {"encrypted", "plaintext"}。
    """
    enc = draft_dir / "draft_info.json"
    if enc.is_file():
        plain = _try_decrypt_file(enc)
        if plain:
            try:
                return json.loads(plain), "encrypted"
            except json.JSONDecodeError:
                pass
    entries = _timeline_files(draft_dir)
    if not entries:
        raise ValueError(f"草稿内找不到时间线（无 Timelines/project.json 或 template.tmp）: {draft_dir}")
    tid = None
    if entries[0][2] is not None:
        reg = json.loads(entries[0][2].read_text(encoding="utf-8"))
        tid = reg.get("main_timeline_id")
    tpl = next((f for (i, f, _) in entries if i == tid), entries[0][1])
    return json.loads(tpl.read_text(encoding="utf-8")), "plaintext"


def media_dir() -> Path:
    """沙盒可访问的素材目录（app 有 ~/Movies 读写权限）。
    可用 CAPCUT_MEDIA_DIR 覆盖。"""
    env = os.environ.get("CAPCUT_MEDIA_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / "Movies/JianYing-AI-素材"


def _sandbox_reachable(p: Path) -> bool:
    """剪映 app 是 macOS 沙盒应用：~/Movies 全可读，其他位置的文件
    只有用户手动挑选过（安全书签）才能读。"""
    try:
        rp = p.resolve()
    except OSError:
        return False
    movies = Path.home() / "Movies"
    return rp == movies or movies in rp.parents


def ensure_media_accessible(p: Path) -> Path:
    """返回 app 沙盒可读的素材路径；不可读时复制到 media_dir()。"""
    p = Path(p).expanduser().resolve()
    if _sandbox_reachable(p):
        return p
    dst_dir = media_dir()
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / p.name
    if not dst.exists() or dst.stat().st_size != p.stat().st_size:
        shutil.copy2(p, dst)
    return dst


def list_drafts(roots: Optional[list] = None) -> list[dict]:
    """扫描草稿根目录，返回每个草稿的摘要（不依赖 app 运行）。"""
    root = drafts_root()
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        info = {"name": d.name, "path": str(d), "clips": [], "error": None}
        try:
            data, src = _load_timeline_data(d)
            info["source"] = src
            info["duration_s"] = round(data.get("duration", 0) / 1e6, 3)
            info["clips"] = _extract_clips(data)
        except Exception as e:
            info["error"] = f"读取失败: {type(e).__name__}: {e}"
        out.append(info)
    return out


def _tr_range(tr: dict) -> tuple[int, int]:
    """timerange → (start, end) 微秒。兼容 {start, end} 与 {start, duration}。"""
    start = tr.get("start", 0)
    if "end" in tr:
        return start, tr["end"]
    return start, start + tr.get("duration", 0)


def _extract_clips(data: dict) -> list[dict]:
    """从时间线 JSON 提取归一化片段列表。"""
    mats = {m.get("id"): m for m in data.get("materials", {}).get("videos", [])}
    clips = []
    for tr in data.get("tracks", []):
        if tr.get("type") not in ("video", "audio"):
            continue
        for seg in tr.get("segments", []):
            mat = mats.get(seg.get("material_id"), {})
            s0, s1 = _tr_range(seg.get("source_timerange", {}))
            t0, t1 = _tr_range(seg.get("target_timerange", {}))
            clips.append({
                "media_path": mat.get("path", ""),
                "media_name": mat.get("material_name", ""),
                "source_in_s": round(s0 / 1e6, 3),
                "source_out_s": round(s1 / 1e6, 3),
                "timeline_start_s": round(t0 / 1e6, 3),
                "timeline_duration_s": round((t1 - t0) / 1e6, 3),
                "track_type": tr.get("type"),
                "track_index": tr.get("render_index"),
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
    data, source = _load_timeline_data(d)
    return {
        "name": d.name,
        "path": str(d),
        "format": "new" if (d / "Timelines").is_dir() else "old",
        "source": source,
        "fps": data.get("fps"),
        "duration_s": round(data.get("duration", 0) / 1e6, 3),
        "canvas": data.get("canvas_config", {}),
        "clips": _extract_clips(data),
    }


# ---------------------------------------------------------------- 写入

def _find_donor(root: Path, exclude: Optional[str] = None) -> Path:
    """找一个结构完整的真实草稿作为克隆源。

    要求: 有 Timelines/ + 可解密的 draft_info.json + 可解密的
    draft_meta_info.json，且主时间线为空（tracks=0，避免带入用户内容）。
    找不到空草稿时退而求其次接受有内容的。
    """
    candidates, fallback = [], []
    if not root.is_dir():
        raise FileNotFoundError(f"草稿根目录不存在: {root}")
    for d in sorted(root.iterdir(),
                    key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir() or d.name.startswith(".") or d.name == exclude:
            continue
        info = d / "draft_info.json"
        meta = d / "draft_meta_info.json"
        tl = d / "Timelines"
        if not (info.is_file() and meta.is_file() and tl.is_dir()):
            continue
        if not _try_decrypt_file(info):
            continue
        # 主时间线是否为空
        empty = None
        try:
            reg = json.loads((tl / "project.json").read_text(encoding="utf-8"))
            mtid = reg.get("main_timeline_id")
            if mtid and (tl / mtid / "template.tmp").is_file():
                t = json.loads((tl / mtid / "template.tmp")
                               .read_text(encoding="utf-8"))
                empty = len(t.get("tracks", [])) == 0
        except Exception:
            pass
        if empty:
            candidates.append(d)
        elif empty is None:
            fallback.append(d)
        else:
            fallback.append(d)
    if candidates:
        return candidates[0]
    if fallback:
        return fallback[0]
    raise FileNotFoundError(
        "找不到可克隆的 donor 草稿（需在剪映中至少创建一个草稿）。"
        f" 根目录: {root}")


def _skeleton(donor: Optional[Path], timeline_id: str, now_us: int) -> dict:
    """时间线骨架。优先用 donor 的 app 最新序列化（字段最全），
    回退 jianying_template.json。清空其素材/片段。"""
    data = None
    if donor is not None:
        try:
            data, _ = _load_timeline_data(donor)
            data = copy.deepcopy(data)
        except Exception:
            data = None
    if data is None:
        data = copy.deepcopy(json.loads(_TEMPLATE_PATH.read_text(encoding="utf-8")))
    data["id"] = timeline_id
    data["name"] = ""
    data["create_time"] = now_us
    data["update_time"] = now_us
    data["duration"] = 0
    data["tracks"] = []
    mats = data.get("materials")
    if isinstance(mats, dict):
        data["materials"] = {k: [] for k in mats}
    else:
        data["materials"] = {}
    data.setdefault("keyframes", {})
    for k in ("path", "static_cover_image_path", "cover", "retouch_cover"):
        if k in data:
            data[k] = "" if isinstance(data[k], str) else None
    return data


def generate_draft(
    name: str,
    clips: list[dict],
    fps: float = 30,
    width: int = 1920,
    height: int = 1080,
    timeline_name: str = "时间线01",
    cover_image: Optional[str] = None,
    register: bool = True,
    donor: Optional[str] = None,
) -> dict:
    """新建剪映草稿（全克隆 donor + 重新加密），clips 每项:
        {media_path, in_s?, out_s? 或 duration_s?, at_s?}
    at_s = 时间线位置（缺省自动顺序拼接）；in_s/out_s = 素材内截取范围（缺省从头）。

    返回 {draft_path, timeline_id, registered, duration_s, clips_placed, donor}。
    注意: 草稿 JSON 为非官方格式，创建后请在剪映中打开验证。
    """
    root = drafts_root()
    root.mkdir(parents=True, exist_ok=True)
    d = root / name
    if d.exists():
        raise FileExistsError(f"草稿已存在: {d}")

    # donor 定位（找不到时降级为最小结构写入，不加密）
    donor_dir = None
    if donor:
        dp = Path(donor).expanduser()
        if not dp.is_absolute():
            dp = root / donor
        if not dp.is_dir():
            raise FileNotFoundError(f"donor 草稿不存在: {dp}")
        donor_dir = dp
    else:
        try:
            donor_dir = _find_donor(root, exclude=name)
        except FileNotFoundError:
            donor_dir = None

    timeline_id = str(uuid.uuid4()).upper()
    draft_id = str(uuid.uuid4()).upper()
    now_us = int(time.time() * 1e6)

    # ---- 构建时间线 JSON ----
    data = _skeleton(donor_dir, timeline_id, now_us)
    data["name"] = timeline_name
    data["fps"] = fps
    data["canvas_config"] = {"background": None, "width": width,
                             "height": height, "ratio": "original"}

    assets: dict[str, str] = {}
    media_copies: dict[str, str] = {}  # 原路径 -> 沙盒内副本路径
    video_mats = []
    for c in clips:
        p = Path(c["media_path"]).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"素材不存在: {p}")
        key = str(p.resolve())
        if key not in assets:
            mid = uuid.uuid4().hex
            assets[key] = mid
            accessible = ensure_media_accessible(p)
            if str(accessible) != key:
                media_copies[key] = str(accessible)
            dur_us = int(c.get("media_duration_s", 0) * 1e6)
            video_mats.append({
                "id": mid,
                "category_name": "local",
                "material_name": p.name,
                "media_path": "",
                "path": str(accessible),
                "duration": dur_us,
                "width": width,
                "height": height,
                "type": "video",
                "local_material_id": uuid.uuid4().hex,
            })
    if "videos" not in data["materials"]:
        data["materials"]["videos"] = []
    data["materials"]["videos"] = video_mats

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
        # 注意: 剪映 10.8 的 timerange 是 {start, duration}，不是 {start, end}
        # （实测: 写 end 会被 app 当成缺 duration 回退成 1 帧）
        segments.append({
            "id": uuid.uuid4().hex,
            "material_id": mid,
            "source_timerange": {"start": in_us, "duration": dur_us},
            "target_timerange": {"start": at_us, "duration": dur_us},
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

    timeline_json = json.dumps(data, ensure_ascii=False)

    # ---- 草稿元数据（解密 donor 的 → 改字段 → 重新加密）----
    meta: dict = {}
    if donor_dir is not None:
        donor_meta_path = donor_dir / "draft_meta_info.json"
        if donor_meta_path.is_file():
            meta_plain = _try_decrypt_file(donor_meta_path)
            if meta_plain:
                meta = json.loads(meta_plain)
    if not meta:
        # 无 donor 或 donor 元数据不可解密：用通用默认值
        meta = {
            "cloud_draft_cover": False,
            "cloud_draft_sync": False,
            "cloud_package_completed_time": "",
            "draft_cloud_capcut_purchase_info": "",
            "draft_cloud_last_action_download": False,
            "draft_cloud_package_type": "",
            "draft_cloud_purchase_info": "",
            "draft_cloud_template_id": "",
            "draft_cloud_tutorial_info": "",
            "draft_cloud_videocut_purchase_info": "",
            "draft_cover": "draft_cover.jpg",
            "draft_deeplink_url": "",
            "draft_enterprise_info": {
                "draft_enterprise_extra": "", "draft_enterprise_id": "",
                "draft_enterprise_name": "", "enterprise_material": []},
            "draft_is_ae_produce": False,
            "draft_is_ai_packaging_used": False,
            "draft_is_ai_shorts": False,
            "draft_is_ai_translate": False,
            "draft_is_article_video_draft": False,
            "draft_is_cloud_temp_draft": False,
            "draft_is_from_deeplink": "false",
            "draft_is_invisible": False,
            "draft_is_pippit_draft": False,
            "draft_is_web_article_video": False,
            "draft_materials": [{"type": t, "value": []}
                                for t in (0, 1, 2, 3, 6, 7, 8)],
            "draft_materials_copied_info": [],
            "draft_need_rename_folder": False,
            "draft_new_version": "",
            "draft_removable_storage_device": "",
            "draft_segment_extra_info": [],
            "draft_type": "",
            "draft_web_article_video_enter_from": "",
            "pippit_avatar_url": "",
            "pippit_extra_info": "",
            "pippit_id": "",
            "pippit_user_name": "",
            "tm_draft_cloud_completed": "",
            "tm_draft_cloud_entry_id": -1,
            "tm_draft_cloud_modified": 0,
            "tm_draft_cloud_parent_entry_id": -1,
            "tm_draft_cloud_space_id": -1,
            "tm_draft_cloud_user_id": -1,
            "tm_draft_removed": 0,
        }
    meta["draft_name"] = name
    meta["draft_id"] = draft_id
    meta["draft_fold_path"] = str(d)
    meta["draft_root_path"] = str(root)
    meta["draft_cover"] = meta.get("draft_cover", "draft_cover.jpg")
    meta["tm_draft_create"] = now_us
    meta["tm_draft_modified"] = now_us
    meta["tm_duration"] = int(cur * 1e6)
    meta["draft_timeline_materials_size_"] = len(timeline_json)
    meta_json = json.dumps(meta, ensure_ascii=False)

    # ---- 克隆 donor 目录（无 donor 时最小结构）----
    if donor_dir is not None:
        shutil.copytree(donor_dir, d)
    else:
        d.mkdir(parents=True)
        (d / "common_attachment").mkdir()
    # 清理历史/备份文件（app 会自己重建）
    for bak in d.rglob("*.bak"):
        try:
            bak.unlink()
        except OSError:
            pass
    for bakdir in list(d.rglob(".backup")) + list(d.rglob("*.load.bak")):
        if bakdir.is_dir():
            shutil.rmtree(bakdir, ignore_errors=True)

    # 删除 donor 的旧时间线目录
    tl = d / "Timelines"
    try:
        reg = json.loads((tl / "project.json").read_text(encoding="utf-8"))
        for t in reg.get("timelines", []):
            old = tl / t.get("id", "")
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
    except Exception:
        pass

    # ---- 新时间线目录（保留 donor 的通用附件）----
    new_tl = tl / timeline_id
    new_tl.mkdir(parents=True)
    donor_tl = None
    if donor_dir is not None and tl.is_dir():
        for sub in tl.iterdir():
            if sub.is_dir():
                donor_tl = donor_dir / "Timelines" / sub.name
                break
    if donor_tl is not None:
        for f in ("attachment_editing.json", "attachment_pc_common.json"):
            src = donor_tl / f
            if src.is_file():
                shutil.copy2(src, new_tl / f)
        ca = donor_tl / "common_attachment"
        if ca.is_dir():
            shutil.copytree(ca, new_tl / "common_attachment")
    (new_tl / "template.tmp").write_text(timeline_json, encoding="utf-8")

    # ---- 加密文件（5 处）----
    cipher_timeline = jy_encrypt(timeline_json)
    cipher_meta = jy_encrypt(meta_json)
    for rel in _ENCRYPTED_TIMELINE_FILES:
        (d / rel).write_text(cipher_timeline, encoding="utf-8")
    for rel in _ENCRYPTED_TIMELINE_FILES_TL:
        (new_tl / rel).write_text(cipher_timeline, encoding="utf-8")
    (d / "draft_meta_info.json").write_text(cipher_meta, encoding="utf-8")

    # ---- Timelines/project.json ----
    (tl / "project.json").write_text(json.dumps({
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

    # ---- timeline_layout.json ----
    (d / "timeline_layout.json").write_text(json.dumps({
        "activeTimeline": timeline_id,
        "dockItems": [{"dockIndex": 0, "ratio": 1,
                       "timelineIds": [timeline_id],
                       "timelineNames": [timeline_name]}],
        "layoutOrientation": 1,
    }, ensure_ascii=False), encoding="utf-8")

    # ---- 封面 ----
    if cover_image and Path(cover_image).is_file():
        shutil.copy2(cover_image, d / "draft_cover.jpg")

    registered = False
    if register:
        registered = _register_in_root_meta(d, name, draft_id, now_us,
                                            int(cur * 1e6),
                                            (d / "draft_cover.jpg").is_file())
    return {
        "draft_path": str(d),
        "timeline_id": timeline_id,
        "draft_id": draft_id,
        "registered": registered,
        "duration_s": round(cur, 3),
        "clips_placed": len(segments),
        "encrypted": donor_dir is not None,
        "donor": str(donor_dir) if donor_dir else None,
        "media_copies": media_copies,
    }


def _register_in_root_meta(draft_dir: Path, name: str, draft_id: str,
                           now_us: int, duration_us: int,
                           has_cover: bool) -> bool:
    """把新草稿登记进 root_meta_info.json（先备份）。失败不阻塞（app 可能自动发现）。"""
    meta_file = drafts_root() / "root_meta_info.json"
    if not meta_file.is_file():
        return False
    try:
        shutil.copy2(meta_file, meta_file.with_name("root_meta_info.json.bak-mcp"))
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
            "draft_id": draft_id,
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

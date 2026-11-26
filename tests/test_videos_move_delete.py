"""
移动 / 删除视频时，关联文件（报告 / frames / _clips 剪辑目录）同步处理，
防止剪辑文件被孤儿化（回归：旧代码 move/delete 都不处理 _clips 目录）。
"""
import json


def _make_video_full(upload_dir, relpath):
    """创建视频及其全套关联文件：报告、frames 目录、clips 目录。"""
    p = upload_dir / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"fake-video")
    stem = p.stem
    (p.parent / f"{stem}_analysis.md").write_text("# 报告", encoding="utf-8")
    (p.parent / f"{stem}_analysis.json").write_text(
        json.dumps({"summary": "x"}), encoding="utf-8")
    frames = p.parent / f"{stem}_frames"
    frames.mkdir()
    (frames / "frame_0001.jpg").write_bytes(b"f")
    clips = p.parent / "_clips" / stem
    clips.mkdir(parents=True)
    (clips / "clip_01_test.mp4").write_bytes(b"clip")
    return p


def test_move_video_moves_clips_with_it(client, upload_dir):
    v = _make_video_full(upload_dir, "a/moveme.mp4")
    r = client.put(f"/api/videos/{v.stem}/move", data={"target_folder": "b"})
    assert r.status_code == 200

    new_parent = upload_dir / "b"
    assert (new_parent / "moveme.mp4").exists()
    assert (new_parent / "moveme_analysis.md").exists()
    assert (new_parent / "moveme_analysis.json").exists()
    assert (new_parent / "moveme_frames").is_dir()
    # 剪辑目录随之移动
    assert (new_parent / "_clips" / "moveme" / "clip_01_test.mp4").exists()
    # 旧位置不留剪辑残留
    assert not (upload_dir / "a" / "_clips" / "moveme").exists()


def test_move_video_to_root(client, upload_dir):
    v = _make_video_full(upload_dir, "d/sub.mp4")
    r = client.put(f"/api/videos/{v.stem}/move", data={"target_folder": ""})
    assert r.status_code == 200

    assert (upload_dir / "sub.mp4").exists()
    assert (upload_dir / "_clips" / "sub" / "clip_01_test.mp4").exists()


def test_move_video_merges_existing_clips_dir(client, upload_dir):
    """目标已有同名剪辑目录时逐文件合并，同名文件加随机后缀而不是覆盖。"""
    v = _make_video_full(upload_dir, "a/dup.mp4")
    existing = upload_dir / "b" / "_clips" / "dup"
    existing.mkdir(parents=True)
    (existing / "clip_01_test.mp4").write_bytes(b"old-clip")
    (existing / "clip_02_other.mp4").write_bytes(b"other")

    r = client.put(f"/api/videos/{v.stem}/move", data={"target_folder": "b"})
    assert r.status_code == 200

    files = {f.name: f.read_bytes() for f in (upload_dir / "b" / "_clips" / "dup").iterdir()}
    # 目标原有同名文件不被覆盖
    assert files["clip_01_test.mp4"] == b"old-clip"
    # 移动来的同名文件改名为新名字
    renamed = [n for n in files if n.startswith("clip_01_test") and n != "clip_01_test.mp4"]
    assert len(renamed) == 1
    assert files[renamed[0]] == b"clip"
    # 源剪辑目录被清理
    assert not (upload_dir / "a" / "_clips" / "dup").exists()


def test_delete_video_deletes_clips(client, upload_dir):
    v = _make_video_full(upload_dir, "c/delme.mp4")
    r = client.delete(f"/api/videos/{v.stem}")
    assert r.status_code == 200

    assert not (upload_dir / "c" / "delme.mp4").exists()
    assert not (upload_dir / "c" / "delme_analysis.md").exists()
    assert not (upload_dir / "c" / "delme_analysis.json").exists()
    assert not (upload_dir / "c" / "delme_frames").exists()
    # 回归点：剪辑目录一并删除
    assert not (upload_dir / "c" / "_clips" / "delme").exists()

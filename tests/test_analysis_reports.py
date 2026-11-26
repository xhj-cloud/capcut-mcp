"""
报告接口（results/status/delete）支持子文件夹视频。

回归背景：报告实际保存在视频同目录，但旧代码只查上传根目录，
导致子文件夹里的视频"显示已分析、结果却取不出来"。
"""
import json

from backend.routes.analysis import find_video_by_id


def _make_video(upload_dir, relpath, with_report=True):
    p = upload_dir / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"fake-video")
    if with_report:
        (p.parent / f"{p.stem}_analysis.md").write_text(
            f"# 报告 {p.stem}", encoding="utf-8")
        (p.parent / f"{p.stem}_analysis.json").write_text(
            json.dumps({"summary": "test-summary"}), encoding="utf-8")
    return p


def test_results_video_in_root(client, upload_dir):
    v = _make_video(upload_dir, "rootvid.mp4")
    r = client.get(f"/api/analysis/results/{v.stem}")
    assert r.status_code == 200
    d = r.json()
    assert "# 报告 rootvid" in d["markdown"]
    assert d["json_data"]["summary"] == "test-summary"


def test_results_video_in_subfolder(client, upload_dir):
    """核心回归：子文件夹（含多层）里视频的报告能取到。"""
    v = _make_video(upload_dir, "sub/deep/subvid.mp4")
    r = client.get(f"/api/analysis/results/{v.stem}")
    assert r.status_code == 200
    d = r.json()
    assert "# 报告 subvid" in d["markdown"]
    assert d["json_data"]["summary"] == "test-summary"


def test_results_not_found(client, upload_dir):
    _make_video(upload_dir, "plainvid.mp4", with_report=False)
    r = client.get("/api/analysis/results/plainvid")
    assert r.status_code == 404


def test_status_completed_for_subfolder_video(client, upload_dir):
    v = _make_video(upload_dir, "sub/statusvid.mp4")
    r = client.get(f"/api/analysis/status/{v.stem}")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "completed"
    assert any(n.endswith("_analysis.md") for n in d["detail"]["reports"])


def test_status_not_started(client, upload_dir):
    _make_video(upload_dir, "plain2.mp4", with_report=False)
    r = client.get("/api/analysis/status/plain2")
    assert r.status_code == 200
    assert r.json()["status"] == "not_started"


def test_delete_results_in_subfolder(client, upload_dir):
    v = _make_video(upload_dir, "sub/delvid.mp4")
    frames = v.parent / f"{v.stem}_frames"
    frames.mkdir()
    (frames / "frame_0001.jpg").write_bytes(b"x")

    r = client.delete(f"/api/analysis/results/{v.stem}")
    assert r.status_code == 200

    assert not (v.parent / f"{v.stem}_analysis.md").exists()
    assert not (v.parent / f"{v.stem}_analysis.json").exists()
    assert not frames.exists()
    # 视频文件本身不受影响
    assert v.exists()


def test_delete_orphaned_report_after_video_removed(client, upload_dir):
    """视频被删后，残留报告也能清理（回退：全库搜索）。"""
    v = _make_video(upload_dir, "sub/orphan.mp4")
    v.unlink()

    r = client.delete(f"/api/analysis/results/{v.stem}")
    assert r.status_code == 200
    assert not (upload_dir / "sub" / f"{v.stem}_analysis.md").exists()
    assert not (upload_dir / "sub" / f"{v.stem}_analysis.json").exists()


def test_find_video_by_id_deterministic(upload_dir):
    """多个子文件夹存在同名 stem 的视频时，始终返回路径字典序最小的那个。"""
    (upload_dir / "b" / "dup.mp4").parent.mkdir(parents=True)
    (upload_dir / "b" / "dup.mp4").write_bytes(b"2")
    (upload_dir / "a" / "dup.mp4").parent.mkdir(parents=True)
    (upload_dir / "a" / "dup.mp4").write_bytes(b"1")

    p = find_video_by_id("dup")
    assert p == upload_dir / "a" / "dup.mp4"

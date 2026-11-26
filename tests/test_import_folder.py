"""
服务器路径导入：同名文件不覆盖（回归：旧代码 shutil.copy2 静默覆盖）、
子目录导入、源路径不存在报错。
"""


def _write(path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_import_no_overwrite_same_name(client, upload_dir, tmp_path):
    src = tmp_path / "src"
    _write(src / "a.mp4", b"source-a")
    _write(src / "b.mp4", b"source-b")
    # 库里已存在同名文件
    _write(upload_dir / "a.mp4", b"existing-a")

    r = client.post("/api/videos/import-folder", data={
        "source_path": str(src), "target_folder": "", "auto_number": "false"})
    assert r.status_code == 200
    d = r.json()
    assert d["success"] is True
    assert d["imported"] == 2

    # 原有同名文件不被覆盖
    assert (upload_dir / "a.mp4").read_bytes() == b"existing-a"
    # 导入的同名文件获得新名字，内容完整
    mp4s = [f for f in upload_dir.iterdir() if f.suffix == ".mp4"]
    assert len(mp4s) == 3
    renamed = [f for f in mp4s if f.name not in ("a.mp4", "b.mp4")]
    assert len(renamed) == 1
    assert renamed[0].read_bytes() == b"source-a"
    # 无冲突的 b.mp4 保留原名
    assert (upload_dir / "b.mp4").read_bytes() == b"source-b"


def test_import_subfolder(client, upload_dir, tmp_path):
    src = tmp_path / "src2"
    _write(src / "top.mp4", b"t")
    _write(src / "sub" / "inner.mp4", b"i")

    r = client.post("/api/videos/import-folder", data={
        "source_path": str(src), "target_folder": "", "auto_number": "false"})
    assert r.status_code == 200
    assert (upload_dir / "top.mp4").exists()
    assert (upload_dir / "sub" / "inner.mp4").exists()


def test_import_missing_source(client, upload_dir, tmp_path):
    r = client.post("/api/videos/import-folder", data={
        "source_path": str(tmp_path / "nope")})
    assert r.status_code == 400

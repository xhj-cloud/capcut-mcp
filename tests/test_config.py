"""配置加载回归：含非 ASCII（中文注释）的 config.yaml 在 GBK 默认编码
locale（Windows 中文系统）下也必须能加载——曾因 open() 未指定 encoding
在 Windows 上 UnicodeDecodeError。"""


def test_load_config_non_ascii(tmp_path, monkeypatch):
    from backend import config as cfgmod

    p = tmp_path / "config.yaml"
    p.write_text(
        "# 中文注释：GBK 默认编码下不能崩\n"
        "paths:\n"
        "  upload_dir: \"./data/uploads\"\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIDEO_ANALYZER_CONFIG", str(p))
    cfg = cfgmod.load_config()
    assert cfg.paths.upload_dir == "./data/uploads"

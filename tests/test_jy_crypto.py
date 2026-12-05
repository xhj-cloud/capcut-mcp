"""
jy_crypto 单元测试：双后端加解密的平台无关部分（MSVC std::string 布局、
后端选择、CLI 约定）+ 需要真实剪映 app 的往返测试（缺失时自动跳过）。

往返测试锚定「调用 app 官方加密器」这一不变量：
- macOS: dylib 后端（本机装剪映 Pro 时执行）
- Windows: dll 后端（本机装剪映专业版时执行，JY_INSTALL_DIR 可选）
"""
import ctypes
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_server import jy_crypto
from mcp_server.jy_crypto import (
    JyCryptoError,
    MsvcStringArg,
    _take_msvc_string,
    crypto_status,
    dll_decrypt_supported,
    find_dylib,
    find_videoeditor_dll,
    jy_decrypt,
    jy_encrypt,
)

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- MSVC string 布局（全平台纯 ctypes）

def test_msvc_string_small():
    """<16 字节走内联小串布局：capacity=15，数据在 union 里。"""
    arg = MsvcStringArg(b"hello")
    assert arg.value.size == 5
    assert arg.value.capacity == 15
    assert _take_msvc_string(arg.value) == b"hello"
    # 内联区剩余必须清零（DLL 按 capacity 判断，脏字节会泄漏进密文）
    raw = ctypes.string_at(ctypes.addressof(arg.value.data), 16)
    assert raw == b"hello\x00" * 1 + b"\x00" * 10


def test_msvc_string_large():
    """>=16 字节走堆 buffer：ptr 指向 MsvcStringArg 持有的 buffer。"""
    data = b"x" * 100 + "剪映草稿".encode("utf-8")
    arg = MsvcStringArg(data)
    assert arg.value.size == len(data)
    assert arg.value.capacity == len(data)
    assert arg._buffer is not None
    assert _take_msvc_string(arg.value) == data


def test_msvc_string_empty():
    arg = MsvcStringArg(b"")
    assert arg.value.size == 0
    assert _take_msvc_string(arg.value) == b""


def test_msvc_string_type_guard():
    with pytest.raises(TypeError):
        MsvcStringArg("not bytes")  # noqa: F841


# ---------------------------------------------------------------- 后端选择与诊断

def test_crypto_status_shape():
    st = crypto_status()
    assert st["platform"] == sys.platform
    assert st["backend"] in ("dylib", "dll", None)
    assert set(st) == {"platform", "backend", "dylib", "videoeditor_dll"}
    # 诊断结果与探测函数一致
    assert st["dylib"] == (str(find_dylib()) if find_dylib() else None)
    assert st["videoeditor_dll"] == (str(find_videoeditor_dll()) if find_videoeditor_dll() else None)


def test_backend_forced_invalid(monkeypatch):
    monkeypatch.setenv("JY_CRYPTO_BACKEND", "nonsense")
    with pytest.raises(JyCryptoError, match="JY_CRYPTO_BACKEND"):
        jy_crypto._get_backend()


def test_backend_missing_actionable(monkeypatch):
    """强制一个本机不存在的后端 → 报错必须含修复指引（不是裸异常）。"""
    if sys.platform == "win32":
        monkeypatch.setenv("JY_CRYPTO_BACKEND", "dylib")
        monkeypatch.delenv("JY_DYLIB", raising=False)
        with pytest.raises(JyCryptoError, match="JY_DYLIB|libvideoeditor.dylib"):
            jy_crypto._get_backend()
    else:
        monkeypatch.setenv("JY_CRYPTO_BACKEND", "dll")
        monkeypatch.delenv("JY_DLL", raising=False)
        monkeypatch.delenv("JY_INSTALL_DIR", raising=False)
        if sys.platform == "win32":
            pytest.skip("Windows 上强制 dll 后端应有探测结果，不适用")
        with pytest.raises(JyCryptoError, match="JY_INSTALL_DIR|videoeditor.dll"):
            jy_crypto._get_backend()


# ---------------------------------------------------------------- dll 路径探测（平台无关）

def test_find_dll_env_override(monkeypatch, tmp_path):
    """JY_DLL 直指 DLL，最高优先。"""
    p = tmp_path / "custom.dll"
    p.write_bytes(b"x")
    monkeypatch.setenv("JY_DLL", str(p))
    assert find_videoeditor_dll() == p


def test_find_dll_install_dir(monkeypatch, tmp_path):
    """JY_INSTALL_DIR 指安装目录（目录 + videoeditor.dll）。"""
    d = tmp_path / "install"
    d.mkdir()
    (d / "videoeditor.dll").write_bytes(b"x")
    monkeypatch.delenv("JY_DLL", raising=False)
    monkeypatch.setenv("JY_INSTALL_DIR", str(d))
    assert find_videoeditor_dll() == d / "videoeditor.dll"


def test_find_dll_per_user_apps(monkeypatch, tmp_path):
    """新版按用户安装位置 %LOCALAPPDATA%\\JianyingPro\\Apps\\<版本>\\
    应被发现；多版本目录取版本号最大者。"""
    fake_lad = tmp_path / "lad"
    for ver in ("10.8.0.0", "11.9.3.14954"):
        d = fake_lad / "JianyingPro" / "Apps" / ver
        d.mkdir(parents=True)
        (d / "videoeditor.dll").write_bytes(b"x")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(fake_lad))
    monkeypatch.delenv("JY_DLL", raising=False)
    monkeypatch.delenv("JY_INSTALL_DIR", raising=False)
    found = find_videoeditor_dll()
    assert found is not None, "应发现 per-user Apps 安装位置的 dll"
    assert found.parent.name == "11.9.3.14954"


# ---------------------------------------------------------------- CLI 约定（隔离子进程入口）

def test_cli_usage_error():
    """缺参数 → 退出码 2（与 dylib shim 的用法错误约定一致）。"""
    r = subprocess.run(
        [sys.executable, "-m", "mcp_server.jy_crypto"],
        capture_output=True, text=True, cwd=str(ROOT), timeout=60)
    assert r.returncode == 2


# ---------------------------------------------------------------- 往返（需真实剪映 app，缺失跳过）

_ROUNDTRIP_TEXT = '{"draft_name":"jy-crypto-test","tracks":[],"materials":{}}' * 3
# 注意: >50 字节（dylib 解密端对 <50 字节明文抛异常，见 jy_crypto_shim.cpp 注释）


@pytest.mark.skipif(
    not (sys.platform == "darwin" and find_dylib() is not None),
    reason="需要 macOS + 剪映 Pro（libvideoeditor.dylib）",
)
def test_dylib_roundtrip():
    cipher = jy_encrypt(_ROUNDTRIP_TEXT)
    assert cipher != _ROUNDTRIP_TEXT  # 确实加密了（base64 密文）
    assert jy_decrypt(cipher) == _ROUNDTRIP_TEXT


@pytest.mark.skipif(
    not (sys.platform == "win32" and find_videoeditor_dll() is not None),
    reason="需要 Windows + 剪映专业版（videoeditor.dll，可设 JY_INSTALL_DIR）",
)
@pytest.mark.skipif(
    not dll_decrypt_supported(),
    reason="剪映 11.7+ 解密需运行时密钥委托，外部进程 decrypt 恒为空"
           "（aoguai/pyJianYingDraft#1）；encrypt 路径见 test_dll_encrypt_smoke",
)
def test_dll_roundtrip():
    cipher = jy_encrypt(_ROUNDTRIP_TEXT)
    assert cipher != _ROUNDTRIP_TEXT
    assert jy_decrypt(cipher) == _ROUNDTRIP_TEXT


@pytest.mark.skipif(
    not (sys.platform == "win32" and find_videoeditor_dll() is not None),
    reason="需要 Windows + 剪映专业版（videoeditor.dll，可设 JY_INSTALL_DIR）",
)
@pytest.mark.skipif(
    not dll_decrypt_supported(),
    reason="剪映 11.7+ 解密需运行时密钥委托，外部进程 decrypt 恒为空"
           "（aoguai/pyJianYingDraft#1）；encrypt 路径见 test_dll_encrypt_smoke",
)
def test_dll_cli_roundtrip(tmp_path):
    """子进程 CLI 入口（--enc/--dec）与 Python API 结果一致。"""
    src = tmp_path / "plain.txt"
    enc = tmp_path / "cipher.txt"
    dec = tmp_path / "back.txt"
    src.write_text(_ROUNDTRIP_TEXT, encoding="utf-8")
    for flag, inp, out in (("--enc", src, enc), ("--dec", enc, dec)):
        r = subprocess.run(
            [sys.executable, "-m", "mcp_server.jy_crypto", flag, str(inp), str(out)],
            capture_output=True, text=True, cwd=str(ROOT), timeout=120)
        assert r.returncode == 0, r.stderr
    assert dec.read_text(encoding="utf-8") == _ROUNDTRIP_TEXT


@pytest.mark.skipif(
    not (sys.platform == "win32" and find_videoeditor_dll() is not None),
    reason="需要 Windows + 剪映专业版（videoeditor.dll，可设 JY_INSTALL_DIR）",
)
def test_dll_encrypt_smoke():
    """encrypt 在各版本可用（11.7+ 只是 decrypt 失效）：
    DLL 加载 + 符号绑定 + 非空 base64 密文的最小冒烟。"""
    cipher = jy_encrypt(_ROUNDTRIP_TEXT)  # 11.7+ 自动跳过回环自检
    assert cipher and cipher != _ROUNDTRIP_TEXT


def test_dll_decrypt_supported_logic(monkeypatch, tmp_path):
    """版本门控逻辑（平台无关）：11.7+ 判不可用，10.x/11.6 判可用，
    版本不可识别时保守放行。"""
    monkeypatch.setattr(sys, "platform", "win32")
    for ver, expected in (("10.8.0.0", True), ("11.6.0.14552", True),
                          ("11.7.0.14652", False), ("11.9.3.14954", False)):
        d = tmp_path / ver
        d.mkdir()
        (d / "videoeditor.dll").write_bytes(b"x")
        monkeypatch.setenv("JY_DLL", str(d / "videoeditor.dll"))
        assert dll_decrypt_supported() is expected, ver
    # JY_DLL 直指非版本目录 → 版本不可识别 → 保守返回 True
    loose = tmp_path / "loose.dll"
    loose.write_bytes(b"x")
    monkeypatch.setenv("JY_DLL", str(loose))
    assert dll_decrypt_supported() is True

"""
剪映 Pro 草稿加解密（双后端，调用 app 自带的官方加密器）。

两个平台同一哲学：不自行实现密钥、不含密钥、不分发 app 二进制 ——
加解密都调剪映 app 自己导出的 lvve::EncryptUtils（AES-GCM，密钥内嵌在
app 二进制中），app 升级换钥后行为自动跟随本机安装版本。

- darwin: dlopen 剪映 app 的 libvideoeditor.dylib（C++ shim，
  jy_crypto_shim.cpp，首次使用时编译缓存到 XDG_CACHE_HOME/video-analyzer-mcp）
- win32:  ctypes 调剪映专业版安装目录的 videoeditor.dll
  （FFI 部分移植自 aoguai/pyJianYingDraft 的 draft_crypto.py，Apache-2.0，
  MSVC 符号名 + MSVC std::string 布局 + 子进程隔离）

对外接口（与旧 jianying.py 的 shim 路径兼容）:
    jy_encrypt(plain_text) -> cipher_text    明文 JSON → base64 密文
    jy_decrypt(cipher_text) -> plain_text    base64 密文 → 明文 JSON
    find_dylib() / find_videoeditor_dll() / crypto_status()

环境变量:
    JY_DYLIB          macOS: 指定 libvideoeditor.dylib 路径（缺省搜 /Applications）
    JY_INSTALL_DIR    Windows: 剪映专业版安装目录（含 videoeditor.dll 的目录）
    JY_DLL            Windows: 直接指定 videoeditor.dll 路径（优先于 JY_INSTALL_DIR）
    JY_CRYPTO_BACKEND 强制后端: dylib | dll | auto（默认 auto，按平台+app 探测）
    JY_NO_ROUNDTRIP   =1 时跳过 dll 后端加密后的回环自检（默认开启自检）

已知限制: 剪映专业版 11.7.0+ 把解密密钥改为运行时注入（VESDKModule::
SetCryptorKeyDelegate / ICryptoKeyStore），外部进程直接调 videoeditor.dll 的
EncryptUtils::decrypt 恒返回 ok=true 但 0 字节（encrypt 不受影响），见
aoguai/pyJianYingDraft issue #1。本模块对 11.7+ 自动跳过回环自检（encrypt 仍可用）、
jy_decrypt 给出明确报错；读取草稿由 jianying.py 回退明文 template.tmp。

dll 后端的实际 DLL 调用在隔离子进程中执行
（sys.executable -m mcp_server.jy_crypto --enc/--dec <in> <out>），
DLL 崩溃（ABI 不匹配等）不会带崩 MCP 服务。
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Sequence

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_SHIM_SRC = Path(__file__).parent / "jy_crypto_shim.cpp"

# ---------------------------------------------------------------- 错误

class JyCryptoError(RuntimeError):
    """剪映草稿加解密失败（后端缺失 / DLL 调用失败 / 解密校验失败）。"""


class JyCryptoProcessError(JyCryptoError):
    """隔离子进程加解密失败。"""

    def __init__(self, command: Sequence[str], returncode: Optional[int],
                 stdout: Optional[str], stderr: Optional[str],
                 message: Optional[str] = None):
        self.command = list(command)
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""
        if message is None:
            message = "隔离子进程加解密失败"
        detail = f"{message}: returncode={returncode}, command={' '.join(self.command)}"
        if self.stderr:
            detail += f", stderr={self.stderr.strip()[:300]}"
        super().__init__(detail)


# ---------------------------------------------------------------- 后端探测

def find_dylib() -> Optional[Path]:
    """定位剪映 app 的 libvideoeditor.dylib（macOS）。JY_DYLIB 环境变量优先。"""
    env = os.environ.get("JY_DYLIB")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    if sys.platform != "darwin":
        return None
    import glob
    hits = glob.glob("/Applications/*[Vv]ideoFusion*.app/Contents/Frameworks/"
                     "libvideoeditor.dylib")
    hits += glob.glob(os.path.expanduser("~/Applications/*[Vv]ideoFusion*.app/"
                                         "Contents/Frameworks/libvideoeditor.dylib"))
    return Path(hits[0]) if hits else None


def _version_key(p: Path):
    """版本目录名（如 11.9.3.14954）→ 可排序的整数元组。"""
    parts = p.parent.name.split(".")
    key = []
    for x in parts:
        key.append(int(x) if x.isdigit() else 0)
    return tuple(key)


def find_videoeditor_dll() -> Optional[Path]:
    """定位剪映专业版的 videoeditor.dll（Windows）。

    顺序: JY_DLL（直接指 DLL）> JY_INSTALL_DIR（安装目录）> 常见安装路径 glob。
    安装位置（按版本装目录）:
    - 经典: C:\\Program Files\\JianyingPro\\<版本>\\
    - 新版按用户安装（剪映 11.x 实测 11.9.3.14954）:
      %LOCALAPPDATA%\\JianyingPro\\Apps\\<版本>\\
    """
    env = os.environ.get("JY_DLL")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    env_dir = os.environ.get("JY_INSTALL_DIR")
    if env_dir:
        p = Path(env_dir).expanduser() / "videoeditor.dll"
        return p if p.is_file() else None
    if sys.platform != "win32":
        return None
    import glob
    roots = [r"C:\Program Files\JianyingPro\*\videoeditor.dll",
             r"C:\Program Files (x86)\JianyingPro\*\videoeditor.dll"]
    lad = os.environ.get("LOCALAPPDATA")
    if lad:
        roots.append(str(Path(lad) / "JianyingPro" / "Apps" / "*" / "videoeditor.dll"))
        roots.append(str(Path(lad) / "JianyingPro" / "*" / "videoeditor.dll"))
    best = None
    for pat in roots:
        for hit in glob.glob(pat):
            p = Path(hit)
            if best is None or _version_key(p) > _version_key(best):
                best = p
    return best


# 剪映专业版 11.7.0 起解密密钥改为运行时注入（VESDKModule::SetCryptorKeyDelegate /
# ICryptoKeyStore），外部进程直接调 EncryptUtils::decrypt 恒返回 ok=true 但 0 字节
# （encrypt 不受影响）。见 aoguai/pyJianYingDraft issue #1。
_JY_DECRYPT_BROKEN_SINCE = (11, 7)


def dll_decrypt_supported() -> bool:
    """当前剪映版本的 dll 后端 decrypt 是否可用（非 win32 / 未装 app 时返回 True）。

    11.7.0+ 返回 False：decrypt 需 app 运行时注入密钥委托，外部进程无法调用。
    版本目录名不可识别（如手工放置的 dll）时保守返回 True，交给回环自检验证。
    """
    if sys.platform != "win32":
        return True
    dll = find_videoeditor_dll()
    if dll is None:
        return True
    key = _version_key(dll)
    if len(key) < 2 or key[0] == 0:
        return True
    return not (key >= _JY_DECRYPT_BROKEN_SINCE)


def crypto_status() -> dict:
    """加解密能力诊断（供工具报错/状态面板用）。"""
    return {
        "platform": sys.platform,
        "backend": _get_backend(quiet=True),
        "dylib": str(find_dylib()) if find_dylib() else None,
        "videoeditor_dll": str(find_videoeditor_dll()) if find_videoeditor_dll() else None,
    }


_BACKEND_CACHE: Optional[str] = None


def _get_backend(quiet: bool = False) -> Optional[str]:
    """选择加解密后端: "dylib" | "dll"；无法选择时 quiet=True 返回 None，
    否则抛 JyCryptoError（错误信息含修复指引）。"""
    global _BACKEND_CACHE
    forced = (os.environ.get("JY_CRYPTO_BACKEND") or "auto").strip().lower()
    if forced not in ("auto", "dylib", "dll"):
        raise JyCryptoError(f"JY_CRYPTO_BACKEND 非法值: {forced}（可选 auto/dylib/dll）")

    if forced == "auto":
        if _BACKEND_CACHE is None:
            if find_dylib() is not None:
                _BACKEND_CACHE = "dylib"
            elif find_videoeditor_dll() is not None:
                _BACKEND_CACHE = "dll"
            else:
                _BACKEND_CACHE = "none"
        chosen = _BACKEND_CACHE
    else:
        # 强制后端：立即探测，配错时快速给出修复指引（而不是等子进程失败）
        if forced == "dylib" and find_dylib() is not None:
            chosen = "dylib"
        elif forced == "dll" and find_videoeditor_dll() is not None:
            chosen = "dll"
        else:
            chosen = "none"

    if chosen == "dylib":
        return "dylib"
    if chosen == "dll":
        return "dll"
    if quiet:
        return None
    if forced == "dylib":
        raise JyCryptoError(
            "JY_CRYPTO_BACKEND=dylib 但未找到 libvideoeditor.dylib。"
            "安装剪映 Pro 或设置 JY_DYLIB 环境变量。")
    if forced == "dll":
        raise JyCryptoError(
            "JY_CRYPTO_BACKEND=dll 但未找到 videoeditor.dll。"
            "安装剪映专业版后设置 JY_INSTALL_DIR"
            "（含 videoeditor.dll 的安装目录，如 C:\\Program Files\\JianyingPro\\10.8.0.0），"
            "或设置 JY_DLL 直接指定 DLL。")
    if sys.platform == "darwin":
        raise JyCryptoError(
            "未找到剪映 Pro（libvideoeditor.dylib）。安装剪映 Pro 或设置 JY_DYLIB 环境变量。")
    if sys.platform == "win32":
        raise JyCryptoError(
            "未找到剪映专业版（videoeditor.dll）。安装剪映专业版后设置 JY_INSTALL_DIR"
            "（含 videoeditor.dll 的安装目录，如 C:\\Program Files\\JianyingPro\\10.8.0.0），"
            "或设置 JY_DLL 直接指定 DLL。")
    raise JyCryptoError(
        f"平台 {sys.platform} 无可用剪映加解密后端（macOS 需剪映 Pro dylib，"
        "Windows 需剪映专业版 videoeditor.dll）。")


# ---------------------------------------------------------------- macOS: C++ dylib shim

def _shim_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    p = Path(base) / "video-analyzer-mcp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _shim_binary() -> Path:
    """编译（或复用缓存中的）加解密 shim。"""
    dylib = find_dylib()
    if dylib is None:
        raise JyCryptoError("未找到剪映 app（libvideoeditor.dylib）。安装剪映 Pro 或设置 JY_DYLIB。")
    cache = _shim_cache_dir()
    bin_path = cache / "jy_crypto_shim"
    if bin_path.is_file():
        if bin_path.stat().st_mtime >= _SHIM_SRC.stat().st_mtime:
            return bin_path
    # 编译
    out = subprocess.run(
        ["clang++", "-std=c++17", "-O1", "-o", str(bin_path.with_suffix(".new")),
         str(_SHIM_SRC)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise JyCryptoError(f"shim 编译失败: {out.stderr[:500]}")
    os.replace(str(bin_path.with_suffix(".new")), str(bin_path))
    return bin_path


def _dylib_run(mode: str, text: str) -> str:
    """调用 shim 做 encrypt/decrypt（子进程隔离，崩溃不影响 MCP 服务）。"""
    dylib = find_dylib()
    if dylib is None:
        raise JyCryptoError("未找到剪映 app（libvideoeditor.dylib）。安装剪映 Pro 或设置 JY_DYLIB。")
    cache = _shim_cache_dir()
    inp, outp = cache / ".jy_in.tmp", cache / ".jy_out.tmp"
    inp.write_text(text, encoding="utf-8")
    env = dict(os.environ)
    env["JY_DYLIB"] = str(dylib)
    # dylib 的依赖库都在 app 的 Frameworks 目录
    env["DYLD_LIBRARY_PATH"] = str(dylib.parent) + os.pathsep + \
        env.get("DYLD_LIBRARY_PATH", "")
    r = subprocess.run([str(_shim_binary()), mode, str(inp), str(outp)],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, timeout=120)
    try:
        if r.returncode != 0:
            raise JyCryptoError(f"剪映草稿{'加密' if mode == 'encrypt' else '解密'}失败: "
                                f"{r.stderr.strip()[:300]}")
        return outp.read_text(encoding="utf-8")
    finally:
        for f in (inp, outp):
            try:
                f.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- Windows: ctypes FFI
#
# 以下 MSVC std::string 布局与符号名移植自 aoguai/pyJianYingDraft 的
# draft_crypto.py（Apache License 2.0，https://github.com/aoguai/pyJianYingDraft）：
# 调用剪映专业版 videoeditor.dll 导出的 lvve::EncryptUtils（MSVC Itanium 之外的
# MSVC mangling），返回 std::string 的函数用 32 字节 MSVC 布局接收。

K_DECRYPT_SYMBOL = (
    "?decrypt@EncryptUtils@lvve@@QEAA?AV?$basic_string@DU?$char_traits@D@std@@"
    "V?$allocator@D@2@@std@@AEBV34@0AEA_N@Z"
)
K_ENCRYPT_SYMBOL = (
    "?encrypt@EncryptUtils@lvve@@QEAA?AV?$basic_string@DU?$char_traits@D@std@@"
    "V?$allocator@D@2@@std@@AEBV34@@Z"
)
K_ENABLE_SYMBOL = "?enable@EncryptUtils@lvve@@QEAAX_N@Z"

_LOAD_FLAGS = 0x00000100 | 0x00000200 | 0x00000400 | 0x00000800  # DLL_LOAD|APP|USER|SYSTEM32

_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class MsvcStringData(ctypes.Union):
    """MSVC std::string 的小串布局数据联合体。"""

    _fields_ = [
        ("small", ctypes.c_char * 16),
        ("ptr", ctypes.c_void_p),
    ]


class MsvcString(ctypes.Structure):
    """与 videoeditor.dll 兼容的最小 MSVC std::string 布局（32 字节）。"""

    _fields_ = [
        ("data", MsvcStringData),
        ("size", ctypes.c_ulonglong),
        ("capacity", ctypes.c_ulonglong),
    ]


class MsvcStringArg:
    """把一个 bytes 值准备成 MSVC std::string 参数。

    长串的底层 buffer 由本对象持有，调用方必须让实例活到 DLL 调用返回。
    """

    def __init__(self, data: bytes):
        if not isinstance(data, bytes):
            raise TypeError("MsvcStringArg data must be bytes")
        self._buffer = None
        self.value = MsvcString()
        self.value.size = len(data)
        if len(data) < 16:
            self.value.capacity = 15
            ctypes.memset(ctypes.addressof(self.value.data), 0, 16)
            if data:
                ctypes.memmove(ctypes.addressof(self.value.data), data, len(data))
            return
        self._buffer = ctypes.create_string_buffer(data)
        self.value.capacity = len(data)
        self.value.data.ptr = ctypes.cast(self._buffer, ctypes.c_void_p).value


def _take_msvc_string(value: MsvcString) -> bytes:
    """从 MSVC-string 形态的返回值读出字节。"""
    size = int(value.size)
    if size > (1 << 32):
        raise JyCryptoError(f"意外的 MsvcString size: {size}")
    if value.capacity < 16:
        return ctypes.string_at(ctypes.addressof(value.data), size)
    if not value.data.ptr:
        raise JyCryptoError("MsvcString 堆指针为空")
    return ctypes.string_at(value.data.ptr, size)


def _dll_load_flags() -> int:
    return _LOAD_FLAGS


class _DllSession:
    """加载 videoeditor.dll 并绑定 EncryptUtils 三个导出（一次性会话）。"""

    def __init__(self):
        dll_path = find_videoeditor_dll()
        if dll_path is None:
            raise JyCryptoError(
                "未找到剪映专业版（videoeditor.dll）。设置 JY_INSTALL_DIR"
                "（含 videoeditor.dll 的安装目录）或 JY_DLL。")
        install_dir = dll_path.parent
        old_path = os.environ.get("PATH", "")
        old_cwd = None
        cookie = None
        os.environ["PATH"] = f"{install_dir}{os.pathsep}{old_path}" if old_path else str(install_dir)
        if hasattr(os, "add_dll_directory"):
            try:
                cookie = os.add_dll_directory(str(install_dir))
            except OSError:
                pass
        self._cookie = cookie
        try:
            old_cwd = os.getcwd()
            os.chdir(install_dir)
            try:
                self._dll = ctypes.WinDLL(str(dll_path), winmode=_LOAD_FLAGS, use_last_error=True)
            except TypeError:
                self._dll = ctypes.WinDLL(str(dll_path), use_last_error=True)
        except OSError as exc:
            raise JyCryptoError(f"LoadLibrary(videoeditor.dll) 失败: {exc}") from exc
        finally:
            os.chdir(old_cwd or ".")
            os.environ["PATH"] = old_path
        self._enable = self._bind(K_ENABLE_SYMBOL,
                                  _WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_bool),
                                  "enable")
        self._encrypt = self._bind(
            K_ENCRYPT_SYMBOL,
            _WINFUNCTYPE(ctypes.POINTER(MsvcString),
                         ctypes.c_void_p,
                         ctypes.POINTER(MsvcString),
                         ctypes.POINTER(MsvcString)),
            "encrypt")
        self._decrypt = self._bind(
            K_DECRYPT_SYMBOL,
            _WINFUNCTYPE(ctypes.POINTER(MsvcString),
                         ctypes.c_void_p,
                         ctypes.POINTER(MsvcString),
                         ctypes.POINTER(MsvcString),
                         ctypes.POINTER(MsvcString),
                         ctypes.POINTER(ctypes.c_bool)),
            "decrypt")

    def _bind(self, symbol: str, prototype, label: str):
        try:
            raw = self._dll[symbol]
        except AttributeError as exc:
            raise JyCryptoError(f"{label} 导出缺失（剪映版本不兼容?）") from exc
        address = ctypes.cast(raw, ctypes.c_void_p).value
        if not address:
            raise JyCryptoError(f"{label} 导出地址为空")
        return prototype(address)

    def encrypt_bytes(self, data: bytes) -> bytes:
        out = MsvcString()
        arg = MsvcStringArg(data)
        self._enable(None, True)
        self._encrypt(None, ctypes.byref(out), ctypes.byref(arg.value))
        return _take_msvc_string(out)

    def decrypt_bytes(self, data: bytes) -> bytes:
        out = MsvcString()
        arg = MsvcStringArg(data)
        param = MsvcStringArg(b"{}")
        ok = ctypes.c_bool(False)
        self._decrypt(None, ctypes.byref(out), ctypes.byref(arg.value),
                      ctypes.byref(param.value), ctypes.byref(ok))
        if not ok.value:
            raise JyCryptoError("videoeditor.dll 解密校验失败（密文损坏或密钥不匹配）")
        return _take_msvc_string(out)


# ---------------------------------------------------------------- 隔离子进程

def _run_isolated(mode: str, data: bytes, timeout: float = 120) -> bytes:
    """在隔离子进程里做 DLL 加解密（崩溃不带走 MCP 服务）。

    子进程: sys.executable -m mcp_server.jy_crypto --enc/--dec <in> <out>
    PYTHONPATH 指向项目根，任意 cwd 可起（与 server.py 入口约定一致）。
    """
    with tempfile.TemporaryDirectory(prefix="jy_crypto_") as td:
        inp, outp = Path(td) / "in.bin", Path(td) / "out.bin"
        inp.write_bytes(data)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        flag = "--enc" if mode == "encrypt" else "--dec"
        cmd = [sys.executable, "-m", "mcp_server.jy_crypto", flag, str(inp), str(outp)]
        try:
            # stdin=DEVNULL: 子进程输入走 in.bin 文件、不读 stdin；显式切断对
            # 父进程 stdin 的继承（MCP 服务进程的 stdin 是协议管道，被 DLL 子
            # 进程继承后其运行时初始化会阻塞，导致加密子进程挂起超时）。
            r = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               stdin=subprocess.DEVNULL,
                               env=env, timeout=timeout, cwd=str(_PROJECT_ROOT))
        except subprocess.TimeoutExpired as exc:
            raise JyCryptoProcessError(cmd, None, exc.stdout, exc.stderr,
                                       "隔离子进程加解密超时") from exc
        if r.returncode != 0:
            raise JyCryptoProcessError(cmd, r.returncode, r.stdout, r.stderr)
        return outp.read_bytes()


# ---------------------------------------------------------------- 对外接口

def jy_encrypt(plain: str) -> str:
    """用剪映 app 自身的加密器加密草稿 JSON → base64 密文。失败抛 JyCryptoError。"""
    backend = _get_backend()
    if backend == "dylib":
        return _dylib_run("encrypt", plain)
    # dll 后端：子进程隔离 + 默认回环自检（JY_NO_ROUNDTRIP=1 关闭）
    if os.environ.get("JY_NO_ROUNDTRIP") == "1":
        return _run_isolated("encrypt", plain.encode("utf-8")).decode("utf-8")
    if not dll_decrypt_supported():
        # 剪映 11.7+ decrypt 需运行时密钥委托，外部进程无法回环自检；
        # encrypt 本身可用，跳过自检直接返回密文。
        return _run_isolated("encrypt", plain.encode("utf-8")).decode("utf-8")
    cipher = _run_isolated("encrypt", plain.encode("utf-8")).decode("utf-8")
    back = _run_isolated("decrypt", cipher.encode("utf-8")).decode("utf-8")
    if back != plain:
        raise JyCryptoError("加密回环自检失败（encrypt→decrypt 结果不一致）")
    return cipher


def jy_decrypt(cipher: str) -> str:
    """解密剪映草稿加密文件 → 明文 JSON 字符串。失败抛 JyCryptoError。"""
    backend = _get_backend()
    if backend == "dylib":
        return _dylib_run("decrypt", cipher)
    if not dll_decrypt_supported():
        raise JyCryptoError(
            "剪映 11.7+ 的解密需 app 运行时注入密钥（SetCryptorKeyDelegate），"
            "外部进程调用 videoeditor.dll 的 decrypt 恒返回空，无法解密草稿。"
            "（见 aoguai/pyJianYingDraft issue #1；读取草稿依赖明文 template.tmp 回退）")
    return _run_isolated("decrypt", cipher.encode("utf-8")).decode("utf-8")


# ---------------------------------------------------------------- CLI（隔离子进程入口）

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="剪映草稿加解密（隔离子进程入口；通常由 jy_encrypt/jy_decrypt 自动调用）。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--enc", "-e", action="store_true", help="加密明文文件")
    mode.add_argument("--dec", "-d", action="store_true", help="解密密文文件")
    parser.add_argument("input_path")
    parser.add_argument("output_path")
    args = parser.parse_args(argv)

    data = Path(args.input_path).read_bytes()
    if args.enc:
        out = _DllSession().encrypt_bytes(data)
    else:
        out = _DllSession().decrypt_bytes(data)
    outp = Path(args.output_path)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_bytes(out)
    print(f"ok output={outp}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except JyCryptoError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

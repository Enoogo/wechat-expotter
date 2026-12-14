# -*- coding: utf-8 -*-
"""wxkey.py — 从正在运行的微信 4.x 进程内存中读取数据库主密钥（只读）。

工作方式（不注入、不调试、不写微信进程）：
  1. 用 ReadProcessMemory 读取 Weixin.exe 里 Weixin.dll 的映像；
  2. 在 ``global_config`` 标记附近按版本兼容的指针链定位 cfg 结构；
  3. 读取 cfg + 0x2B8 的 32 字节密文，与 Weixin.dll 中四个 movabs 立即数
     拼成的 32 字节材料异或，得到主密钥；
  4. 对候选账号的 session.db 第 1 页做 SQLCipher 4 HMAC 校验，只有确实
     能解开数据库的密钥才会返回（保存前还会再校验一次）。

主密钥本身可以离线派生该账号下所有数据库的密钥；本项目沿用 key.txt
保存主密钥（64 位十六进制），与手动导入的 key.txt 完全兼容。

仅支持 64 位 Windows 和微信 4.x。算法与结构偏移参考以下开源项目
（只读内存提取方式与偏移数据）：
  - https://github.com/fanyuantaier/wechatauto-replica （Apache-2.0）
  - https://github.com/NinjaSln-labs/wxlocal （4.1.13 研究文档）
微信版本更新可能改变特征码或结构偏移；失败时会明确报错，不会乱写 key.txt。
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
import threading
from ctypes import wintypes

import wxcore

_IS_WINDOWS = sys.platform == "win32"
_IS_64BIT = ctypes.sizeof(ctypes.c_void_p) == 8
_SCAN_LOCK = threading.Lock()
_API_LOCK = threading.Lock()

# 4.1.x 的 cfg 指针/字段偏移（版本敏感；同版本小更新一般不变）。
CFG_LANDMARK = b"global_config"
CFG_PTR_BACKS = (0x130, 0x138)
CFG_OFFSET = 0x68
CFG_WXID_OFF = 0x48
CFG_CIPHER_OFF = 0x2B8

# Weixin.dll 里读取主密钥的函数前缀。其后紧跟 4 个
# ``48 b8 <imm64> 48 89 44 24 <20|28|30|38>``，立即数拼起来就是 XOR 材料。
MASTER_DLL_PATTERN = bytes.fromhex(
    "83ec404889d64889cb0f57c00f1142100f11024c8bb1c8020000"
    "4883b9d0020000107209488b9bb8020000eb074881c3b8020000"
    "4d85f60f880a0200004983fe10736d4c89761048c746180f0000"
    "000f10030f110648b8"
)
# 4.1.13+ 的解密函数里有多个 movabs 簇；密文槽也可能随版本漂移。
MASTER_XOR_CORE = bytes.fromhex("0fb64c0c2030")
MODULE_READ_CHUNK = 8 * 1024 * 1024


class KeyUnavailable(RuntimeError):
    """当前环境/微信状态下无法自动获取主密钥。"""


class KeyResult:
    """一份通过数据库第 1 页 HMAC 校验的主密钥。"""

    __slots__ = ("master", "account", "wxid", "pid")

    def __init__(self, master: bytes, account: str, wxid: str = "", pid: int = 0):
        self.master = master
        self.account = account
        self.wxid = wxid
        self.pid = pid

    def __repr__(self):
        # 绝不在日志/异常里露出密钥本身。
        return f"<KeyResult account={self.account!r} pid={self.pid}>"


def is_supported() -> bool:
    return _IS_WINDOWS and _IS_64BIT


if _IS_WINDOWS:
    class _MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wintypes.DWORD),
            ("__alignment1", wintypes.DWORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("__alignment2", wintypes.DWORD),
        ]

    class _MODULEENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("th32ModuleID", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("GlblcntUsage", wintypes.DWORD),
            ("ProccntUsage", wintypes.DWORD),
            ("modBaseAddr", ctypes.c_void_p),
            ("modBaseSize", wintypes.DWORD),
            ("hModule", wintypes.HMODULE),
            ("szModule", ctypes.c_wchar * 256),
            ("szExePath", ctypes.c_wchar * 260),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]


_K32 = None
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _kernel32():
    """懒加载 kernel32，避免在非 Windows 环境导入时就失败。"""
    global _K32
    if _K32 is not None:
        return _K32
    if not _IS_WINDOWS:
        raise KeyUnavailable("自动获取密钥仅支持 Windows。")
    if not _IS_64BIT:
        raise KeyUnavailable("自动获取密钥需要 64 位 Python 和 64 位微信。")
    with _API_LOCK:
        if _K32 is None:
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.CloseHandle.restype = wintypes.BOOL
            k.ReadProcessMemory.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
            ]
            k.ReadProcessMemory.restype = wintypes.BOOL
            k.VirtualQueryEx.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p,
                ctypes.POINTER(_MBI), ctypes.c_size_t,
            ]
            k.VirtualQueryEx.restype = ctypes.c_size_t
            k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
            k.Process32FirstW.restype = wintypes.BOOL
            k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
            k.Process32NextW.restype = wintypes.BOOL
            k.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
            k.Module32FirstW.restype = wintypes.BOOL
            k.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
            k.Module32NextW.restype = wintypes.BOOL
            _K32 = k
    return _K32


# --------------------------------------------------------------------------- #
# 进程 / 内存读取
# --------------------------------------------------------------------------- #
def weixin_pids() -> list[int]:
    """返回正在运行的 Weixin.exe 进程号（枚举失败或非 Windows 时为空）。"""
    if not is_supported():
        return []
    k = _kernel32()
    snap = k.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == _INVALID_HANDLE:
        return []
    out = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok = k.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile and pe.szExeFile.lower() == "weixin.exe":
                out.append(int(pe.th32ProcessID))
            ok = k.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k.CloseHandle(snap)
    return out


def weixin_running() -> bool:
    return bool(weixin_pids())


def _find_weixin_module(pid: int):
    """返回 Weixin.exe 里 Weixin.dll 的 (基址, 大小, 路径)。"""
    k = _kernel32()
    snap = k.CreateToolhelp32Snapshot(0x00000008 | 0x00000010, pid)
    if not snap or snap == _INVALID_HANDLE:
        return None
    try:
        me = _MODULEENTRY32W()
        me.dwSize = ctypes.sizeof(me)
        ok = k.Module32FirstW(snap, ctypes.byref(me))
        while ok:
            if me.szModule and me.szModule.lower() == "weixin.dll":
                return (int(me.modBaseAddr or 0), int(me.modBaseSize),
                        str(me.szExePath or ""))
            ok = k.Module32NextW(snap, ctypes.byref(me))
    finally:
        k.CloseHandle(snap)
    return None


def _read_remote(k, handle, address, size):
    """读远程内存；返回实际读到的字节，失败/越界返回 None。"""
    if size <= 0:
        return b""
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    ok = k.ReadProcessMemory(handle, ctypes.c_void_p(address), buf, size,
                             ctypes.byref(got))
    if not ok or not got.value:
        return None
    return buf.raw[:got.value]


def _read_remote_image(k, handle, base, size):
    """分块读取整个模块映像；任一分块失败就保留已经读到的前缀。"""
    chunks = []
    for offset in range(0, size, MODULE_READ_CHUNK):
        want = min(MODULE_READ_CHUNK, size - offset)
        part = _read_remote(k, handle, base + offset, want)
        if not part:
            break
        chunks.append(part)
        if len(part) < want:
            break
    return b"".join(chunks)


def _read_remote_std_string(k, handle, address, limit=0x400) -> str:
    """读取 MSVC x64 std::string（SSO 内联，超长走堆指针）。"""
    size_buf = _read_remote(k, handle, address + 16, 8)
    if not size_buf or len(size_buf) < 8:
        return ""
    size = struct.unpack_from("<Q", size_buf)[0]
    if size <= 0 or size > limit:
        return ""
    if size <= 15:
        data = _read_remote(k, handle, address, size)
    else:
        ptr_buf = _read_remote(k, handle, address, 8)
        if not ptr_buf or len(ptr_buf) < 8:
            return ""
        data = _read_remote(k, handle, struct.unpack_from("<Q", ptr_buf)[0], size)
    if not data or len(data) < size:
        return ""
    return data[:size].decode("utf-8", "replace")


def _read_remote_std_bytes(k, handle, address, limit=0x400):
    """读取 MSVC x64 std::string 的原始字节（用于 cfg 里的密文凭据）。"""
    size_buf = _read_remote(k, handle, address + 16, 8)
    if not size_buf or len(size_buf) < 8:
        return None
    size = struct.unpack_from("<Q", size_buf)[0]
    if size <= 0 or size > limit:
        return None
    cap_buf = _read_remote(k, handle, address + 24, 4)
    cap = struct.unpack_from("<I", cap_buf)[0] if cap_buf and len(cap_buf) >= 4 else 0
    if cap and (cap | 0xF) == 0xF:
        data = _read_remote(k, handle, address, size)  # SSO 内联
    else:
        ptr_buf = _read_remote(k, handle, address, 8)
        if not ptr_buf or len(ptr_buf) < 8:
            return None
        data = _read_remote(k, handle, struct.unpack_from("<Q", ptr_buf)[0], size)
    if not data or len(data) < size:
        return None
    return data[:size]


# --------------------------------------------------------------------------- #
# Weixin.dll 里的 XOR 材料 / cfg 定位（纯函数，便于单测）
# --------------------------------------------------------------------------- #
def _parse_movabs_material(data: bytes, start: int):
    """解析特征码后的 4 个 movabs 立即数，返回 32 字节 XOR 材料。

    ``start`` 指向第一个 movabs 的立即数（特征码本身以 ``48 b8`` 结尾）。
    """
    cursor = start
    key = bytearray()
    for index in range(4):
        if cursor + 8 > len(data):
            return None
        key += data[cursor:cursor + 8]
        cursor += 8
        if index < 3:
            tail = bytes((0x48, 0x89, 0x44, 0x24, 0x20 + index * 8))
            if data[cursor:cursor + 5] != tail:
                return None
            cursor += 5
            if data[cursor:cursor + 2] != b"\x48\xb8":
                return None
            cursor += 2
    return bytes(key)


def _extract_legacy_material(data: bytes):
    hit = data.find(MASTER_DLL_PATTERN)
    if hit < 0:
        return None
    return _parse_movabs_material(data, hit + len(MASTER_DLL_PATTERN))


def _extract_modern_cfg_candidates(data: bytes):
    """提取 4.1.13+ 的 (XOR 材料, 密文槽偏移) 候选。

    在特征码后 0x800 内找 4 连 movabs 簇；从簇前反推密文 std::string
    槽偏移，并用簇后的 XOR 核心循环确认。最终仍由数据库 HMAC 校验。
    """
    hit = data.find(MASTER_DLL_PATTERN)
    if hit < 0:
        return []
    out = []
    seen = set()
    i = hit
    end = min(len(data), hit + 0x800)
    while i + 60 <= end:
        if data[i:i + 2] != b"\x48\xb8":
            i += 1
            continue
        cursor = i
        key = bytearray()
        valid = True
        for slot in (0x20, 0x28, 0x30, 0x38):
            tail = bytes((0x48, 0x89, 0x44, 0x24, slot))
            if (cursor + 15 > len(data)
                    or data[cursor:cursor + 2] != b"\x48\xb8"
                    or data[cursor + 10:cursor + 15] != tail):
                valid = False
                break
            key += data[cursor + 2:cursor + 10]
            cursor += 15
        if not valid or len(key) != 32:
            i += 1
            continue
        cipher_off = -1
        begin = max(0, i - 0x300)
        for j in range(begin, i - 11):
            if data[j:j + 3] != b"\x4c\x8b\xb1":
                continue
            sz_off = struct.unpack_from("<I", data, j + 3)[0]
            for pos in range(j + 7, min(i - 6, j + 21)):
                if data[pos:pos + 3] != b"\x48\x83\xb9":
                    continue
                cap_off = struct.unpack_from("<I", data, pos + 3)[0]
                if cap_off == sz_off + 8:
                    cipher_off = sz_off - 0x10
            if cipher_off >= 0:
                break
        if cipher_off >= 0:
            core_hit = data.find(MASTER_XOR_CORE, cursor)
            if core_hit >= 0 and core_hit - cursor <= 0x500:
                item = (bytes(key), cipher_off)
                if item not in seen:
                    seen.add(item)
                    out.append(item)
        i = cursor
    return out


def _extract_materials(data: bytes):
    candidates = []
    seen = set()
    legacy = _extract_legacy_material(data)
    if legacy:
        item = (legacy, CFG_CIPHER_OFF)
        seen.add(item)
        candidates.append(item)
    for material, offset in _extract_modern_cfg_candidates(data):
        item = (material, offset)
        if item not in seen:
            seen.add(item)
            candidates.append(item)
    return candidates


def _find_global_config_marker(image: bytes) -> int:
    """在 Weixin.dll 映像里找 ``global_config`` 的 SSO 字符串布局。

    返回 size 字段的偏移（相对模块基址）；找不到返回 -1。
    """
    search_end = len(image)
    phase = (len(image) - 8) % 8
    while True:
        idx = image.rfind(CFG_LANDMARK, 0, search_end)
        if idx < 0:
            return -1
        size_off = idx + 16
        if (size_off % 8 == phase and size_off + 12 <= len(image)
                and struct.unpack_from("<I", image, size_off)[0] == len(CFG_LANDMARK)):
            cap = struct.unpack_from("<I", image, size_off + 8)[0]
            if cap and (cap | 0xF) == 0xF:
                return size_off
        search_end = idx


def _locate_cfg(k, handle, base: int, image: bytes) -> int:
    marker = _find_global_config_marker(image)
    if marker < 0:
        return 0
    for back in CFG_PTR_BACKS:
        v18_buf = _read_remote(k, handle, base + marker - back, 8)
        if not v18_buf or len(v18_buf) < 8:
            continue
        v18 = struct.unpack_from("<Q", v18_buf)[0]
        if not v18:
            continue
        cfg_buf = _read_remote(k, handle, v18 + CFG_OFFSET, 8)
        if not cfg_buf or len(cfg_buf) < 8:
            continue
        cfg = struct.unpack_from("<Q", cfg_buf)[0]
        if 0x10000 <= cfg < 0x800000000000:
            return cfg
    return 0


def _is_hex_text(blob: bytes) -> bool:
    """cfg 槽位被当成图片摘要文本时（32 个 ASCII hex）不当主密钥。"""
    return bool(blob) and all(ch in b"0123456789abcdefABCDEF" for ch in blob)


# --------------------------------------------------------------------------- #
# 主密钥提取
# --------------------------------------------------------------------------- #
def _session_page1(account) -> bytes:
    path = os.path.join(account.db_storage, "session", "session.db")
    try:
        with open(path, "rb") as f:
            return f.read(wxcore.CIPHER_PAGE_SIZE)
    except OSError:
        return b""


def _match_account(master: bytes, pages, preferred_wxid: str = ""):
    """候选主密钥逐一校验 session.db 第 1 页；返回匹配到的账号。"""
    ordered = list(pages)
    if preferred_wxid:
        ordered.sort(key=lambda item: not (
            item[0].wxid == preferred_wxid
            or item[0].wxid.startswith(preferred_wxid + "_")
            or preferred_wxid.startswith(item[0].wxid + "_")
        ))
    for account, page1 in ordered:
        if wxcore.verify_master_page(master, page1):
            return account
    return None


def _fetch_master_key_locked(data_root: str) -> KeyResult:
    if not _IS_WINDOWS:
        raise KeyUnavailable("自动获取密钥仅支持 Windows。")
    if not _IS_64BIT:
        raise KeyUnavailable("当前是 32 位 Python，无法读取 64 位微信的进程内存。")
    if not data_root or not os.path.isdir(data_root):
        raise KeyUnavailable("请先选择有效的 xwechat_files 数据目录。")

    accounts = wxcore.discover_accounts(data_root)
    if not accounts:
        raise KeyUnavailable("数据目录下没有找到账号数据库（wxid_*\\db_storage\\session\\session.db）。")
    pages = []
    for account in accounts:
        page1 = _session_page1(account)
        if len(page1) >= wxcore.CIPHER_PAGE_SIZE:
            pages.append((account, page1))
    if not pages:
        raise KeyUnavailable("账号的 session.db 无法读取或内容不完整，未保存密钥。")

    pids = weixin_pids()
    if not pids:
        raise KeyUnavailable("未检测到微信进程（Weixin.exe）。请先启动并登录电脑版微信。")

    k = _kernel32()
    saw_module = False
    access_denied = False
    saw_cfg = False
    saw_candidate = False
    for pid in pids:
        module = _find_weixin_module(pid)
        if not module:
            continue
        saw_module = True
        base, size, _path = module
        if not base or not size or size >= 0x40000000:
            continue
        handle = k.OpenProcess(0x0010 | 0x0400, False, pid)  # VM_READ | QUERY_INFORMATION
        if not handle:
            access_denied = True
            continue
        try:
            image = _read_remote_image(k, handle, base, size)
            if not image:
                continue
            cfg = _locate_cfg(k, handle, base, image)
            if not cfg:
                continue
            saw_cfg = True
            wxid = _read_remote_std_string(k, handle, cfg + CFG_WXID_OFF, 256)
            for material, offset in _extract_materials(image):
                cipher = _read_remote_std_bytes(k, handle, cfg + offset, 64)
                if not cipher or len(cipher) != 32:
                    continue
                master = bytes(a ^ b for a, b in zip(cipher, material))
                if len(master) != 32 or _is_hex_text(master):
                    continue
                saw_candidate = True
                account = _match_account(master, pages, wxid)
                if account is not None:
                    return KeyResult(master, account.wxid, wxid, pid)
        except KeyUnavailable:
            raise
        except Exception:
            # 单个进程/内存页读取失败不影响其它进程；不记录可能含密钥的数据。
            continue
        finally:
            k.CloseHandle(handle)

    if not saw_module:
        raise KeyUnavailable("未找到正在运行的微信主模块（Weixin.dll）。请确认电脑版微信已启动并登录。")
    if access_denied and not saw_cfg:
        raise KeyUnavailable("无法读取微信进程内存（权限不足或进程受保护）。"
                             "请尝试以管理员身份运行本程序，或手动导入 key.txt。")
    if saw_candidate:
        raise KeyUnavailable("已从微信内存读出候选密钥，但无法匹配所选数据目录下的账号。"
                             "请确认数据目录和当前登录的微信账号一致。")
    raise KeyUnavailable("微信已运行，但暂时没有读到数据库密钥。请确认微信已经登录并加载聊天数据；"
                         "若多次失败，可能是微信版本更新导致特征变化，请手动导入 key.txt。")


def fetch_master_key(data_root: str, *, save: bool = False) -> KeyResult:
    """从当前登录的微信进程读取主密钥，并用账号数据库第 1 页 HMAC 校验。

    save=True 时只在校验通过后写入程序目录的 key.txt（不会写入未验证的数据）。
    读取失败抛出 KeyUnavailable。
    """
    with _SCAN_LOCK:
        result = _fetch_master_key_locked(data_root)
        if save:
            wxcore.save_db_key(result.master.hex())
        return result

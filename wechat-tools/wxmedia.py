# -*- coding: utf-8 -*-
"""
wxmedia.py — 微信 4.x 媒体文件（图片 / 视频 / 文件 / 头像）定位与解密

背景（本机实测，微信 4.1.15.13，2026-11）:
    * 图片：``msg\\attach\\<md5(会话username)>\\<YYYY-MM>\\Img\\<hash>.dat``
      加密结构（V1/V2）::

          ┌ 15 字节头 ┐┌ AES-ECB 段 ┐┌ 16 字节标记 ┐┌ 单字节 XOR 段 ┐
          │ <6sLLx    ││ aes_size   ││ 常量        ││ xor_size      │
          └───────────┘└────────────┘└─────────────┘└───────────────┘

      头签名：``\\x07\\x08V1\\x08\\x07`` → AES 密钥是固定常量（离线可解）
              ``\\x07\\x08V2\\x08\\x07`` → AES 密钥是「账号密钥」（由用户提供）
              其它                     → 微信 3.x 的整文件单字节 XOR
      文件名与消息里的 ``md5`` 不一样，必须查 ``hardlink.db`` 的
      ``image_hardlink_info_v4`` 才能定位文件（``dir1``/``dir2`` 指向 ``dir2id``）。
    * 视频：``msg\\video\\<YYYY-MM>\\<hash>.mp4``（**未加密**，直接复制），
      缩略图同名 ``_thumb.jpg``。定位同样查 ``hardlink.db.video_hardlink_info_v4``
      （消息里的 ``md5`` / ``newmd5`` / ``rawmd5`` 任一命中即可）。
    * 文件：``msg\\file\\<YYYY-MM>\\<原始文件名>``（未加密），查 ``file_hardlink_info_v4``。
    * 头像：``db_storage\\head_image\\head_image.db`` 表 ``head_image(username, md5, image_buffer)``
      —— image_buffer 是 132×132 JPEG **缩略图**；原图要从 ``contact.db.big_head_url``
      下载（见 AvatarStore），离线才退回这个缩略图。

本模块只读微信数据；解出来的图片写到导出目录里。
"""
from __future__ import annotations

import os
import io
import re
import json
import time
import shutil
import struct
import ctypes
import datetime
import tempfile
import subprocess
import hashlib
import threading
import binascii
import urllib.request

import wxcore

# --------------------------------------------------------------------------- #
# AES-128-ECB（只做解密：图片头部只有 1KB 左右，纯 Python 也够快）
# --------------------------------------------------------------------------- #
_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76"
    "ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d83115"
    "04c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f84"
    "53d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa8"
    "51a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d1973"
    "60814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479"
    "e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a"
    "703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df"
    "8ca1890dbfe6426841992d0fb054bb16"
)
_INV_SBOX = bytearray(256)
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a):
    a <<= 1
    return (a ^ 0x1B) & 0xFF if a & 0x100 else a


def _mul(a, b):
    """GF(2^8) 乘法。"""
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        b >>= 1
        a = _xtime(a)
    return p & 0xFF


_MUL9 = bytes(_mul(i, 9) for i in range(256))
_MUL11 = bytes(_mul(i, 11) for i in range(256))
_MUL13 = bytes(_mul(i, 13) for i in range(256))
_MUL14 = bytes(_mul(i, 14) for i in range(256))


def _expand_key(key: bytes):
    """AES-128 密钥扩展 → 11 个 16 字节轮密钥。"""
    if len(key) != 16:
        raise ValueError(f"AES-128 需要 16 字节密钥，收到 {len(key)}")
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    rounds = []
    for r in range(11):
        rk = []
        for c in range(4):
            rk.extend(w[r * 4 + c])
        rounds.append(bytes(rk))
    return rounds


def _decrypt_block(rk, block: bytes) -> bytes:
    s = [block[i] ^ rk[10][i] for i in range(16)]
    for rnd in range(9, -1, -1):
        # InvShiftRows（状态按列存放：s[c*4+r]）
        s = [s[((c - r) % 4) * 4 + r] for c in range(4) for r in range(4)]
        s = [_INV_SBOX[b] for b in s]
        s = [s[i] ^ rk[rnd][i] for i in range(16)]
        if rnd:
            out = [0] * 16
            for c in range(4):
                a0, a1, a2, a3 = s[c * 4:c * 4 + 4]
                out[c * 4 + 0] = _MUL14[a0] ^ _MUL11[a1] ^ _MUL13[a2] ^ _MUL9[a3]
                out[c * 4 + 1] = _MUL9[a0] ^ _MUL14[a1] ^ _MUL11[a2] ^ _MUL13[a3]
                out[c * 4 + 2] = _MUL13[a0] ^ _MUL9[a1] ^ _MUL14[a2] ^ _MUL11[a3]
                out[c * 4 + 3] = _MUL11[a0] ^ _MUL13[a1] ^ _MUL9[a2] ^ _MUL14[a3]
            s = out
    return bytes(s)


def aes128_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """AES-128-ECB 解密（有 cryptography / pycryptodome 时优先用它们加速）。"""
    n = len(data) - (len(data) % 16)
    if n <= 0:
        return b""
    data = data[:n]
    try:  # 最快的路子（本机装了）
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        return Cipher(algorithms.AES(key), modes.ECB()).decryptor().update(data)
    except Exception:
        pass
    try:
        from Crypto.Cipher import AES as _AES
        return _AES.new(key, _AES.MODE_ECB).decrypt(data)
    except Exception:
        pass
    rk = _expand_key(key)
    out = bytearray(n)
    for off in range(0, n, 16):
        out[off:off + 16] = _decrypt_block(rk, data[off:off + 16])
    return bytes(out)


# --------------------------------------------------------------------------- #
# 图片 .dat 解析 / 解密
# --------------------------------------------------------------------------- #
DAT_SIG_V1 = b"\x07\x08V1\x08\x07"
DAT_SIG_V2 = b"\x07\x08V2\x08\x07"
# V1 用固定密钥（= md5("0")[:16]），老版本微信 4.x 用它，离线可解
IMAGE_AES_KEY_V1 = b"cfcd208495d565ef"
# AES 段与 XOR 段之间的 16 字节常量（不是图片数据，必须剥掉）
RAW_MARKERS = (
    bytes.fromhex("e8f45b657f6d049de701465372f40b47"),
    bytes.fromhex("9c512ef5eedb63dfb22dc841e23e3536"),
)

IMAGE_MAGICS = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
    (b"RIFF", ".webp"),
)
VIDEO_MAGICS = (
    (b"\x00\x00\x00\x18ftyp", ".mp4"),
    (b"\x00\x00\x00\x20ftyp", ".mp4"),
    (b"\x1aE\xdf\xa3", ".mkv"),
)


class NeedImageKey(RuntimeError):
    """V2 图片需要账号 AES 密钥（微信只在显示过图片后才把它放进内存）。"""


def sniff_ext(data: bytes, table=IMAGE_MAGICS, default=".bin") -> str:
    for magic, ext in table:
        if data.startswith(magic):
            return ext
    return default


def _xor_bytes(data: bytes, key: int) -> bytes:
    """单字节 XOR。用 bytes.translate（C 实现）比 Python 生成器快几十倍，
    图片动辄几 MB，这里不能省。"""
    key &= 0xFF
    if key == 0 or not data:
        return data
    table = bytes(b ^ key for b in range(256))
    return data.translate(table)


def parse_dat_header(blob: bytes):
    """返回 dict(version, aes_size, xor_size) 或 None（不是 V1/V2 容器）。"""
    if len(blob) < 15 or blob[:2] != b"\x07\x08":
        return None
    sig = bytes(blob[:6])
    if sig in (DAT_SIG_V1, DAT_SIG_V2):
        aes_size, xor_size = struct.unpack("<LL", bytes(blob[6:14]))
        return {"version": "V1" if sig == DAT_SIG_V1 else "V2",
                "aes_size": aes_size, "xor_size": xor_size}
    return None


def derive_xor_key_from_tail(blob: bytes):
    """JPEG 以 FF D9 结尾 ⇒ 反推单字节 XOR 密钥（微信会在末尾追加页脚，故多试几个位置）。"""
    for back in range(0, 64):
        i = len(blob) - back - 1
        if i - 1 < 0:
            break
        key = blob[i] ^ 0xD9
        if blob[i - 1] ^ 0xFF == key:
            return key
    return None


def _valid_tail(data: bytes) -> bool:
    """粗略校验明文尾部像不像一个完整的图片（用于挑 XOR 密钥）。"""
    if data.startswith(b"\xff\xd8"):
        return data.rfind(b"\xff\xd9") >= len(data) - 128
    if data.startswith(b"\x89PNG"):
        return data[-8:-4] == b"IEND" or data.rfind(b"IEND") >= len(data) - 64
    if data.startswith((b"GIF8", b"BM", b"RIFF")):
        return len(data) > 64
    return True


def _pil_ok(data: bytes) -> bool:
    try:
        from PIL import Image
    except Exception:
        return False
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return True
    except Exception:
        return False


def image_size(data: bytes):
    """图片字节 → (宽, 高)；拿不到返回 (0, 0)。

    只用来给网页的 ``<img>`` 写 width/height，避免图片懒加载后把页面撑开、
    导致“点引用跳过去又跑偏”。有 PIL 就优先用 PIL，没有就手工读文件头。
    """
    if not data:
        return (0, 0)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        return (int(im.width), int(im.height))
    except Exception:
        pass
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if data.startswith(b"\xff\xd8"):
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return (int(w), int(h))
                i += 2 + seg_len
        if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
            return struct.unpack("<HH", data[6:10])
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8 " and len(data) >= 30:
                w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                return (int(w), int(h))
            if chunk == b"VP8L" and len(data) >= 25:
                b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                w = 1 + (((b1 & 0x3F) << 8) | b0)
                h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
                return (int(w), int(h))
            if chunk == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return (int(w), int(h))
        if data.startswith(b"BM") and len(data) >= 26:
            w = struct.unpack("<i", data[18:22])[0]
            h = struct.unpack("<i", data[22:26])[0]
            return (abs(int(w)), abs(int(h)))
    except Exception:
        pass
    return (0, 0)


def decrypt_dat(blob: bytes, aes_key: bytes | None = None, xor_key: int | None = None,
                verify=True, want_key=False):
    """把 .dat 解成图片字节。返回 (data, ext)；want_key=True 时返回 (data, ext, xor_key)。

    支持：
      * V3 / 无头：整文件单字节 XOR（微信 3.x 及 4.x 早期）
      * V1：固定 AES 密钥
      * V2：账号 AES 密钥（必须提供，否则抛 NeedImageKey）
      * 解出来是 ``wxgf``（微信自己的 HEVC 图片格式）时 ext 为 ``.wxgf``，
        调用方应再用 :func:`wxgf_to_jpeg` 转码。
    """
    header = parse_dat_header(blob)
    if header is None:
        # 微信 3.x：整文件单字节 XOR；也可能本来就是明文
        ext = sniff_ext(blob)
        if ext != ".bin":
            return (blob, ext, None) if want_key else (blob, ext)
        for key in ([xor_key] if xor_key is not None else []) + list(range(256)):
            plain = _xor_bytes(blob, key)
            ext = sniff_ext(plain)
            if ext != ".bin" and (not verify or _valid_tail(plain)):
                return (plain, ext, key) if want_key else (plain, ext)
        raise ValueError("无法识别的 .dat（不是 V1/V2/V3 任何一种）")

    if header["version"] == "V1":
        key = IMAGE_AES_KEY_V1
    else:
        key = aes_key
        if not key:
            raise NeedImageKey("V2 图片需要账号 AES 密钥")

    aes_size, xor_size = header["aes_size"], header["xor_size"]
    if 15 + aes_size > len(blob):
        raise ValueError("dat 头里的 aes_size 超出文件长度")
    aes_part = aes128_ecb_decrypt(key, bytes(blob[15:15 + aes_size]))
    rest = bytes(blob[15 + aes_size:])
    xor_len = min(xor_size, len(rest))
    if xor_len:
        raw = rest[:len(rest) - xor_len]
        xseg = rest[len(rest) - xor_len:]
    else:
        raw, xseg = rest, b""

    # AES 段和 XOR 段之间有 16 字节分隔（4.1.x 里这个常量的值会变，**不能按值匹配**，
    # 按结构跳过）。极少数样本没有这 16 字节，所以两种都试一下。
    variants = []
    if len(raw) >= 16:
        variants.append(raw[16:])
    if raw:
        variants.append(raw)
    if not variants:
        variants.append(b"")

    order = []
    for k in (xor_key, derive_xor_key_from_tail(blob)):
        if k is not None and k not in order:
            order.append(k)

    for raw_try in variants:
        prefixed = aes_part + raw_try
        if prefixed.startswith(b"wxgf"):
            # 微信自研格式：XOR 段用账号 XOR 密钥（= MMKV code & 0xFF）。
            # 先用已知/推导出来的密钥试（正常情况一次就中，DLL 解码很慢，不能 256 次乱试）。
            for k in order:
                data = prefixed + _xor_bytes(xseg, k)
                if wxgf_to_jpeg(data) is not None:
                    return (data, ".wxgf", k) if want_key else (data, ".wxgf")
            if verify and len(prefixed) <= 3 * 1024 * 1024:
                deadline = time.time() + 4.0
                for k in range(256):
                    if k in order:
                        continue
                    if time.time() > deadline:
                        break
                    data = prefixed + _xor_bytes(xseg, k)
                    if wxgf_to_jpeg(data) is not None:
                        return (data, ".wxgf", k) if want_key else (data, ".wxgf")
            k0 = order[0] if order else 0
            data = prefixed + _xor_bytes(xseg, k0)
            return (data, ".wxgf", k0) if want_key else (data, ".wxgf")
        if sniff_ext(prefixed) == ".bin":
            continue
        # 便宜判据先筛：只看 XOR 段的尾部 160 字节像不像完整图片的结尾，
        # 别对每个候选密钥都把整张图 XOR 一遍（2MB 的图 × 256 个密钥会把导出拖死）。
        tail = xseg[-160:] if len(xseg) > 160 else xseg
        cheap = []
        for k in range(256):
            if k in order:
                continue
            if not verify or _valid_tail(prefixed + _xor_bytes(tail, k)):
                cheap.append(k)
        first = None
        for k in list(order) + cheap:
            plain = prefixed + _xor_bytes(xseg, k)
            ext = sniff_ext(plain)
            if ext == ".bin":
                continue
            if not _valid_tail(plain):
                continue
            if first is None:
                first = (plain, ext, k)
            if not verify or _pil_ok(plain):
                out = _jpeg_trim(plain, ext)
                return (out, ext, k) if want_key else (out, ext)
        if first:
            out = _jpeg_trim(first[0], first[1])
            return (out, first[1], first[2]) if want_key else (out, first[1])
    raise ValueError("AES/XOR 解密后不是有效图片（密钥可能不对）")


def _jpeg_trim(data: bytes, ext: str) -> bytes:
    """微信会在 JPEG 后面追加约 24 字节页脚，截到最后一个 FF D9。"""
    if ext == ".jpg" and data.startswith(b"\xff\xd8"):
        idx = data.rfind(b"\xff\xd9")
        if idx > 0:
            return data[:idx + 2]
    return data


# --------------------------------------------------------------------------- #
# 本地保存的媒体密钥
# --------------------------------------------------------------------------- #
KEY_FILE = os.path.join(wxcore.HERE, "image_key.json")
_KEYS_LOCK = threading.Lock()


def _load_keys() -> dict:
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_keys() -> dict:
    with _KEYS_LOCK:
        return _load_keys()


def save_keys(data: dict):
    with _KEYS_LOCK:
        try:
            old = _load_keys()
            old.update(data)
            tmp = KEY_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(old, f, ensure_ascii=False, indent=1)
            os.replace(tmp, KEY_FILE)
        except OSError:
            pass


def get_saved_aes_key(account=None) -> bytes | None:
    d = load_keys()
    val = (d.get("aes") or "")
    if account and isinstance(d.get("accounts"), dict):
        val = d["accounts"].get(account) or val
    try:
        return val.encode("ascii") if len(val) == 16 else None
    except Exception:
        return None


def set_aes_key(key: str, account=None):
    key = (key or "").strip()
    if len(key) != 16:
        raise ValueError("图片 AES 密钥必须是 16 个 ASCII 字符")
    data = {"aes": key}
    if account:
        data["accounts"] = {account: key}
    save_keys(data)


def get_saved_emoticon_key():
    value = load_keys().get("emoticon")
    if not isinstance(value, str) or len(value) != 32:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def get_saved_xor_key() -> int | None:
    v = load_keys().get("xor")
    return int(v) if isinstance(v, int) or (isinstance(v, str) and v.isdigit()) else None


def set_xor_key(key: int):
    save_keys({"xor": int(key) & 0xFF})


# --------------------------------------------------------------------------- #
# wxgf（微信自研 HEVC 图片封装）→ JPEG
#
# 微信 4.x 里有些图片（尤其 `_h.dat` 高清原图）解密后不是 JPEG/PNG，而是
# ``wxgf`` 开头的私有格式。纯 Python 解不了，但微信自带的 ``VoipEngine.dll``
# 导出 ``wxam_dec_wxam2pic_5`` 就是干这个的，直接 ctypes 调它。
# 必须**单例 + 加锁**：浏览器并发加载图片时重复 LoadLibrary 会互相踩崩。
# --------------------------------------------------------------------------- #
_WXGF_LOCK = threading.Lock()
_WXGF_DLL = {"path": None, "fn": None, "tried": False}
_WXGF_ARG5 = bytes(12) + b"\xaa" * 4 + bytes(12) + b"\xaa" * 4 + bytes(32)


def find_voip_engine():
    """定位微信安装目录下的 VoipEngine.dll（按版本号从新到旧）。"""
    import glob
    roots = [r"C:\Program Files\Tencent\Weixin", r"C:\Program Files (x86)\Tencent\Weixin",
             r"D:\Program Files\Tencent\Weixin", r"C:\Program Files\Tencent\WeChat",
             r"D:\Program Files\Tencent\WeChat"]
    cands = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        cands += glob.glob(os.path.join(root, "*", "VoipEngine.dll"))
        cands += glob.glob(os.path.join(root, "VoipEngine.dll"))

    def ver(p):
        m = re.search(r"[/\\](\d+(?:\.\d+)+)[/\\]", p)
        if not m:
            return (0,)
        return tuple(int(x) for x in m.group(1).split("."))

    cands = [p for p in cands if os.path.exists(p)]
    cands.sort(key=ver, reverse=True)
    return cands[0] if cands else None


def _load_voip_engine():
    if _WXGF_DLL["fn"] is not None or _WXGF_DLL["tried"]:
        return _WXGF_DLL["fn"]
    _WXGF_DLL["tried"] = True
    dll_path = find_voip_engine()
    if not dll_path:
        return None
    try:
        try:
            os.add_dll_directory(os.path.dirname(dll_path))
        except (AttributeError, OSError):
            pass
        lib = ctypes.WinDLL(dll_path)
        fn = lib.wxam_dec_wxam2pic_5
        fn.argtypes = [ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint32,
                       ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_uint32),
                       ctypes.POINTER(ctypes.c_ubyte)]
        fn.restype = None
        _WXGF_DLL["fn"] = fn
        _WXGF_DLL["path"] = dll_path
    except Exception:
        _WXGF_DLL["fn"] = None
    return _WXGF_DLL["fn"]


def wxgf_to_jpeg(data: bytes):
    """wxgf → JPEG 字节；没有 DLL / 解码失败时返回 None。"""
    if not data or not data.startswith(b"wxgf"):
        return None
    fn = _load_voip_engine()
    if fn is None:
        return None
    size = max(8 << 20, min(64 << 20, len(data) * 32))
    with _WXGF_LOCK:
        try:
            raw = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
            plain = (ctypes.c_ubyte * size)()
            plain_size = ctypes.c_uint32(size)
            arg5 = (ctypes.c_ubyte * 64).from_buffer_copy(_WXGF_ARG5)
            fn(raw, ctypes.c_uint32(len(data)), plain, ctypes.byref(plain_size), arg5)
            out = bytes(plain[:plain_size.value])
        except Exception:
            return None
    if out[:2] == b"\xff\xd8":
        return out
    if out[:4] == b"\x89PNG":
        return out
    return None


# --------------------------------------------------------------------------- #
# hardlink.db 索引（md5 → 磁盘文件）
# --------------------------------------------------------------------------- #
class HardlinkIndex:
    """hardlink.db 里的三张表：图片 / 视频 / 文件。"""

    def __init__(self, store, logger=None):
        self.store = store
        self.log = logger or store.log
        self.images = {}
        self.videos = {}
        self.files = {}
        self.loaded = False
        self.error = ""

    def load(self):
        if self.loaded:
            return self
        self.loaded = True
        try:
            conn = self.store.db(self.store.rel("hardlink", "hardlink.db"))
            ids = dict(conn.execute("SELECT rowid, username FROM dir2id"))

            def usable(name):
                """图片本体的文件名一定是 <hash>.dat / _h / _t，不会是纯数字。

                实测 ``image_hardlink_info_v4`` 里有 ``type=4`` 的行：``file_name``
                是``"0"``/``"15"`` 这类数字，指向 ``msg\\attach\\<会话>\\<月>\\Rec\\``
                （合并转发卡片的记录索引），不是图片。旧代码直接覆盖同一个 md5 的
                正常行，结果转发聊天记录里的图片一张都导不出来。
                """
                n = str(name or "").strip()
                return bool(n) and not n.isdigit()

            for md5, typ, fname, size, d1, d2 in conn.execute(
                    "SELECT md5, type, file_name, file_size, dir1, dir2 "
                    "FROM image_hardlink_info_v4"):
                if md5 and usable(fname) and str(typ) != "4":
                    self.images[md5] = (ids.get(d1, ""), ids.get(d2, ""), fname, size or 0)
            for md5, fname, size, d1, d2 in conn.execute(
                    "SELECT md5, file_name, file_size, dir1, dir2 FROM video_hardlink_info_v4"):
                if md5 and usable(fname):
                    self.videos[md5] = (ids.get(d1, ""), ids.get(d2, ""), fname, size or 0)
            for md5, fname, size, d1, d2 in conn.execute(
                    "SELECT md5, file_name, file_size, dir1, dir2 FROM file_hardlink_info_v4"):
                if md5 and usable(fname):
                    self.files[md5] = (ids.get(d1, ""), ids.get(d2, ""), fname, size or 0)
            self.log.info(f"媒体索引：图片 {len(self.images)} / 视频 {len(self.videos)} / "
                          f"文件 {len(self.files)}")
        except Exception as exc:
            self.error = str(exc)
            self.log.warn(f"读取 hardlink.db 失败（图片/视频/文件导不出来）：{exc}")
        return self


# --------------------------------------------------------------------------- #
# 表情包（自定义表情 / 动态表情）
#
# 本机实测（微信 4.1.15）：
#   * 表情文件在 ``business\\emoticon\\Persist\\<md5[:2]>\\<md5>``（完整）与
#     ``Thumb`` / ``ThumbStore``（缩略图，``<md5>.thumb``），另外
#     ``cache\\<YYYY-MM>\\Emoticon\\<md5[:2]>\\<md5>`` 也会有一份；
#   * 加密方式：AES-128-CBC + PKCS7，**key = IV**，key 由本机 MMKV code 派生：
#         md5(f"{code}{裸wxid}EMOTICON") 的十六进制前 16 字节
#     （和图片密钥同一个 code，不需要扫内存）；
#   * 明文可能是 png / gif / jpg / webp，也可能是微信自己的 ``wxgf``（动图）。
#     wxgf 用 ffmpeg 抽出 HEVC 码流转成 GIF；没有 ffmpeg 就退回第一帧 JPEG。
# --------------------------------------------------------------------------- #
EMOTICON_DIRS = ("Persist", "PersistStore")
EMOTICON_THUMB_DIRS = ("Thumb", "ThumbStore")


def _aes_cbc_decrypt(key: bytes, data: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        return Cipher(algorithms.AES(key), modes.CBC(key)).decryptor().update(data)
    except Exception:
        pass
    try:
        from Crypto.Cipher import AES as _AES
        return _AES.new(key, _AES.MODE_CBC, key).decrypt(data)
    except Exception:
        pass
    # 纯 Python 只实现了 ECB，CBC 自己拼（表情文件不大，够用）
    rk = _expand_key(key)
    out = bytearray()
    prev = key
    n = len(data) - (len(data) % 16)
    for off in range(0, n, 16):
        block = _decrypt_block(rk, bytes(data[off:off + 16]))
        out += bytes(a ^ b for a, b in zip(block, prev))
        prev = bytes(data[off:off + 16])
    return bytes(out)


def _strip_pkcs7(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and len(data) >= pad and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


def _emoticon_scan_index(account_root: str):
    """把 business\\emoticon 与 cache\\*\\Emoticon 下的文件全局索引一遍。

    目的是解决“资源扫描不充分”：微信有时把表情放在
      * ``business\\emoticon\\Temp\\<xx>\\<md5>``
      * ``cache\\<YYYY-MM>\\Emoticon\\<xx>\\<md5>``
      * ``cache\\<YYYY-MM>\\Emoji\\<xx>\\<md5>``
    等位置，光按固定几种路径拼很容易漏。这里一次性 walk 一遍（几千个文件，
    只在内存里做 basename 索引，不读文件内容），之后按 md5 直接查。
    """
    global _EMO_SCAN_CACHE
    root, cached = _EMO_SCAN_CACHE
    if root == account_root and cached is not None:
        return cached
    bases = [os.path.join(account_root, "business", "emoticon")]
    cache_root = os.path.join(account_root, "cache")
    if os.path.isdir(cache_root):
        try:
            for month in os.listdir(cache_root):
                for sub in ("Emoticon", "Emoji", "emoticon"):
                    p = os.path.join(cache_root, month, sub)
                    if os.path.isdir(p):
                        bases.append(p)
        except OSError:
            pass
    index = {}
    for base in bases:
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for name in files:
                stem = name[:-6] if name.endswith(".thumb") else name
                if len(stem) != 32:
                    continue
                try:
                    int(stem, 16)
                except ValueError:
                    continue
                index.setdefault(stem.lower(), []).append(os.path.join(dirpath, name))
    _EMO_SCAN_CACHE = (account_root, index)
    return index


def _emoticon_candidates(account_root: str, md5: str):
    """md5 → 磁盘候选（完整表情优先，然后缩略图/缓存）。"""
    md5 = (md5 or "").strip().lower()
    if len(md5) != 32:
        return []
    d = md5[:2]
    out = []
    for sub in EMOTICON_DIRS:
        out.append(os.path.join(account_root, "business", "emoticon", sub, d, md5))
        out.append(os.path.join(account_root, "business", "emoticon", sub, d, md5 + ".thumb"))
    for sub in EMOTICON_THUMB_DIRS:
        out.append(os.path.join(account_root, "business", "emoticon", sub, d, md5 + ".thumb"))
        out.append(os.path.join(account_root, "business", "emoticon", sub, d, md5))
    cache_root = os.path.join(account_root, "cache")
    if os.path.isdir(cache_root):
        try:
            months = sorted(os.listdir(cache_root), reverse=True)
        except OSError:
            months = []
        for month in months:
            for sub in ("Emoticon", "Emoji", "emoticon"):
                base = os.path.join(cache_root, month, sub, d)
                out.append(os.path.join(base, md5))
                out.append(os.path.join(base, md5 + ".thumb"))
    seen, res = set(), []
    for p in out:
        if p in seen:
            continue
        seen.add(p)
        if os.path.exists(p):
            res.append(p)
    # 全局扫描兜底（上面拼的路径都没命中时才做，结果有缓存）
    if not res:
        for p in _emoticon_scan_index(account_root).get(md5, []):
            if p not in seen:
                seen.add(p)
                res.append(p)
        # 完整表情优先：Persist 里的排前面
        res.sort(key=lambda p: (0 if ".thumb" not in p else 1))
    return res


def wxgf_frame_count(data: bytes) -> int:
    """wxgf 头里的帧数。

    实测（本机 51 个动态表情，全部命中）：``data[12] + 1`` 就是动画帧数。
    ``data[4]`` 是编码变体（0x11/0x12/0x13/0x14），静态图帧数为 1。
    """
    if not data or len(data) < 16 or not data.startswith(b"wxgf"):
        return 1
    n = data[12] + 1
    return n if 1 <= n <= 2000 else 1


def _emoji_frame_ms() -> int:
    """动态表情每帧时长（毫秒，可配置）。

    微信本机的 wxgf 里**没有**帧时长（原始 HEVC 也没有时间戳），真正的时间轴在
    微信 CDN 上那份原始 GIF 里。ffmpeg 对裸 HEVC 默认按 30fps 处理 ⇒ 比以前快 3~4 倍。
    这里按“微信表情常见帧间隔”取默认 100ms，可在 config.json / GUI 里改。
    """
    try:
        v = int(float(wxcore.load_config().get("emoji_frame_ms") or 100))
    except (TypeError, ValueError):
        return 100
    return max(20, min(2000, v))


def _emoji_quality() -> int:
    """WebP 有损质量（0-100）。"""
    try:
        v = int(float(wxcore.load_config().get("emoji_quality") or 88))
    except (TypeError, ValueError):
        return 88
    return max(40, min(100, v))


def _wxgf_to_gif(data: bytes, ffmpeg=None):
    """wxgf（HEVC 动图）→ GIF（兼容旧调用；内部走 :func:`wxgf_to_animation`）。"""
    out, ext = wxgf_to_animation(data, ffmpeg=ffmpeg, prefer_webp=False)
    return out if ext == ".gif" else None


def wxgf_to_animation(data: bytes, ffmpeg=None, prefer_webp=True):
    """wxgf（HEVC 动 / 静图）→ (字节, 扩展名)。失败返回 (None, "")。

    以前的实现是 ``ffmpeg -i a.hevc a.gif``：
      * 默认只做 256 色调色板 ⇒ 像素点严重抖动（用户说的“画质奇怪”）；
      * 裸 HEVC 没有时间戳，ffmpeg 按 30fps 输出 ⇒ 动画快了 3~4 倍。
    现在：
      * 用 ``-vf palettegen/paletteuse`` 生成高质量 GIF（无 libwebp 时）；
      * 优先输出 **动图 WebP**：同样是 256 色陷阱之外的压缩，体积约为 GIF 的 1/4，
        画质接近源，还保留透明通道；
      * 每帧 100ms（可配 ``emoji_frame_ms``），不再跟着 ffmpeg 猜的 30fps。
    """
    if not data or not data.startswith(b"wxgf"):
        return None, ""
    idx = data.find(b"\x00\x00\x00\x01")
    if idx < 0:
        return None, ""
    ffmpeg = ffmpeg or wxcore.find_ffmpeg()
    if not ffmpeg:
        return None, ""
    frames = wxgf_frame_count(data)
    delay = _emoji_frame_ms()
    quality = _emoji_quality()
    tmpdir = tempfile.mkdtemp(prefix="wrg_emoji_")
    try:
        src = os.path.join(tmpdir, "a.hevc")
        with open(src, "wb") as f:
            f.write(data[idx:])
        webp = os.path.join(tmpdir, "a.webp")
        gif = os.path.join(tmpdir, "a.gif")
        jobs = []
        if prefer_webp:
            if frames > 1:
                jobs.append(([ffmpeg, "-y", "-v", "error", "-f", "hevc", "-i", src,
                              "-vf", f"settb=1/1000,setpts=N*{delay}",
                              "-fps_mode", "passthrough",
                              "-c:v", "libwebp_anim", "-lossless", "0",
                              "-q:v", str(quality), "-loop", "0", "-an", webp], webp, ".webp"))
            else:
                jobs.append(([ffmpeg, "-y", "-v", "error", "-f", "hevc", "-i", src,
                              "-vframes", "1", "-c:v", "libwebp", "-lossless", "0",
                              "-q:v", str(quality), "-an", webp], webp, ".webp"))
        if frames > 1:
            jobs.append(([ffmpeg, "-y", "-v", "error", "-f", "hevc", "-i", src,
                          "-vf", (f"settb=1/1000,setpts=N*{delay},split[a][b];"
                                  f"[a]palettegen=stats_mode=diff:max_colors=256[p];"
                                  f"[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle"),
                          "-fps_mode", "passthrough", "-loop", "0", gif], gif, ".gif"))
        else:
            jobs.append(([ffmpeg, "-y", "-v", "error", "-f", "hevc", "-i", src,
                          "-vframes", "1", "-q:v", "2", gif], gif, ".gif"))
        for cmd, dst, ext in jobs:
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=90)
            except Exception:
                continue
            if not os.path.exists(dst) or os.path.getsize(dst) <= 0:
                continue
            with open(dst, "rb") as f:
                out = f.read()
            if ext == ".webp" and out[:4] != b"RIFF":
                continue
            if ext == ".gif" and not out.startswith(b"GIF8"):
                continue
            return out, ext
        return None, ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def decrypt_emoticon(blob: bytes, key: bytes | None):
    """表情文件 → (明文, 格式)。格式 ∈ png/gif/jpg/webp/wxgf。"""
    if not blob:
        return None, ""
    plain = b""
    if key:
        try:
            plain = _strip_pkcs7(_aes_cbc_decrypt(key, blob))
        except Exception:
            plain = b""
    # 有些缓存已经是明文（或者 key 不对时直接看原文件）
    for data in (plain, blob):
        if not data:
            continue
        if data.startswith(b"wxgf"):
            return data, "wxgf"
        ext = sniff_ext(data)
        if ext != ".bin":
            return data, ext.lstrip(".")
    return None, ""


# --------------------------------------------------------------------------- #
# 头像
# --------------------------------------------------------------------------- #
class AvatarStore:
    """头像：优先取微信 CDN 上的原尺寸头像，失败时退回 head_image.db 的缓存图。

    微信 ``contact.db`` 里每个联系人都有 ``big_head_url``（末尾 /0，实测 1080×1080）
    和 ``small_head_url``（末尾 /132，缩略图）。4.x 的 ``head_image.db`` 只缓存
    132×132 的小图，直接导出会明显糊；WeFlow 导出的是 CDN 大图，所以这里也按同样
    的方式取大图。下载结果按 URL 缓存在 ``wechat-tools/cache/avatars``，离线时
    自动退回本地 ``head_image.db``，不影响导出。
    """

    CACHE_DIR = os.path.join(wxcore.HERE, "cache", "avatars")
    _BARE_RE = re.compile(r"^(wxid_[0-9A-Za-z]+)_([0-9a-fA-F]{4})$")
    _IMG_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a",
                  b"RIFF", b"BM")

    def __init__(self, store, logger=None):
        self.store = store
        self.log = logger or store.log
        self._conn = None
        self._contact_conn = None
        self._cache = {}
        self._urls = {}
        self._net_fail = 0
        self._net_disabled = False
        self.hd_count = 0
        self.fallback_count = 0
        self.error = ""
        try:
            os.makedirs(self.CACHE_DIR, exist_ok=True)
        except OSError:
            pass

    def _db(self):
        if self._conn is None:
            try:
                self._conn = self.store.db(self.store.rel("head_image", "head_image.db"))
            except Exception as exc:
                self.error = str(exc)
                self.log.warn(f"读取头像库失败（头像导不出来）：{exc}")
                self._conn = False
        return self._conn or None

    def _contact_db(self):
        if self._contact_conn is None:
            try:
                self._contact_conn = self.store.db(self.store.rel("contact", "contact.db"))
            except Exception:
                self._contact_conn = False
        return self._contact_conn or None

    @classmethod
    def _names(cls, username):
        """联系人库 / 头像库用裸 wxid；账号目录名可能带 ``_f265`` 后缀。"""
        out = []
        u = (username or "").strip()
        if not u:
            return out
        out.append(u)
        m = cls._BARE_RE.match(u)
        if m and m.group(1) not in out:
            out.append(m.group(1))
        return out

    def _local(self, username):
        conn = self._db()
        if not conn:
            return b""
        for name in self._names(username):
            try:
                row = conn.execute(
                    "SELECT image_buffer FROM head_image WHERE username = ?", (name,)
                ).fetchone()
                if row and row[0]:
                    return bytes(row[0])
            except Exception:
                continue
        return b""

    def _head_url(self, username):
        """contact.db.big_head_url（原尺寸）；没有就由 small_head_url 推出 /0。"""
        cached = self._urls.get(username)
        if cached is not None:
            return cached
        out = ""
        conn = self._contact_db()
        if conn:
            for name in self._names(username):
                try:
                    row = conn.execute(
                        "SELECT big_head_url, small_head_url FROM contact WHERE username = ?",
                        (name,)).fetchone()
                except Exception:
                    row = None
                if not row:
                    continue
                big = (row[0] or "").strip()
                small = (row[1] or "").strip()
                if big:
                    out = big
                elif small:
                    # /132 → /0；有些版本是 /132?xxx 这种，保留 query。
                    out = re.sub(r"/\d{2,4}(?=(\?|$))", "/0", small)
                break
        out = out.replace("&amp;", "&")
        self._urls[username] = out
        return out

    def _cache_path(self, username, url):
        key = hashlib.md5((str(username) + "|" + str(url)).encode("utf-8", "replace")).hexdigest()
        return os.path.join(self.CACHE_DIR, key + ".img")

    def _download(self, username, url):
        if not url:
            return b""
        path = self._cache_path(username, url)
        try:
            if os.path.exists(path):
                with open(path, "rb") as f:
                    data = f.read()
                if len(data) > 1024:
                    return data
        except OSError:
            pass
        if self._net_disabled:
            return b""
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://wx.qq.com/",
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read(24 * 1024 * 1024 + 1)
        except Exception as exc:
            self._net_fail += 1
            if self._net_fail >= 3 and not self._net_disabled:
                self._net_disabled = True
                self.log.warn("头像 CDN 连续下载失败，本次导出改用本地缓存的 132px 头像"
                              "（联网后重新导出即可自动升级为原尺寸）")
            else:
                self.log.debug(f"下载头像失败 {username}: {exc}")
            return b""
        if not data or len(data) > 24 * 1024 * 1024 or not data.startswith(self._IMG_MAGIC):
            self._net_fail += 1
            return b""
        self._net_fail = 0
        tmp = ""
        try:
            os.makedirs(self.CACHE_DIR, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.CACHE_DIR, suffix=".part",
                                             delete=False) as f:
                tmp = f.name
                f.write(data)
            os.replace(tmp, path)
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return data

    def raw(self, username: str) -> bytes:
        if not username:
            return b""
        if username in self._cache:
            return self._cache[username]
        url = self._head_url(username)
        data = self._download(username, url)
        if data:
            self.hd_count += 1
        else:
            data = self._local(username)
            if data:
                self.fallback_count += 1
        self._cache[username] = data
        return data

    def count(self):
        conn = self._db()
        if not conn:
            return 0
        try:
            return conn.execute("SELECT count(*) FROM head_image").fetchone()[0]
        except Exception:
            return 0


# --------------------------------------------------------------------------- #
# 媒体导出器（每个会话复用一个实例）
# --------------------------------------------------------------------------- #


class MediaResolver:
    """把消息里的 md5 变成导出目录里的真实文件。

    目录约定（每个会话一个文件夹，media 下面按类型分清楚）：

        media/images/   图片（.dat 解密）
        media/videos/   视频 + 封面
        media/voices/   语音（wxexport 写）
        media/emojis/   表情包（自定义表情 / 动态表情）
        media/avatars/  头像
        media/files/    聊天附件（勾了“文件”才有）

    ``set_output_dir()`` 在切换会话时调用；hardlink / 头像库只加载一次。
    """

    def __init__(self, store, out_dir, logger=None, progress=None,
                 export_images=True, export_videos=True, export_files=False,
                 export_avatars=True, export_emojis=True,
                 aes_key=None, xor_key=None, hardlink=None):
        self.store = store
        self.out_dir = out_dir
        self.log = logger or store.log
        self.progress = progress or (lambda *a, **k: None)
        self.export_images = export_images
        self.export_videos = export_videos
        self.export_files = export_files
        self.export_avatars = export_avatars
        self.export_emojis = export_emojis
        self.aes_key = aes_key if aes_key is not None else get_saved_aes_key(store.wxid)
        self.xor_key = xor_key if xor_key is not None else get_saved_xor_key()
        self.hardlink = hardlink if hardlink is not None else HardlinkIndex(store, self.log).load()
        self.avatars = AvatarStore(store, self.log)
        self.account_root = os.path.dirname(os.path.abspath(store.db_storage))
        self.files_written = 0
        self.username = ""
        self._img_scan = {}
        self._img_entries = {}
        self._img_rel = {}
        self._img_size = {}
        self._img_missing = set()
        self._sticker_rel = {}
        self._sticker_missing = set()
        self._avatar_written = {}
        self._need_key_logged = False
        self.emoticon_key = get_saved_emoticon_key() if export_emojis else None
        self.last_error = ""
        self.thumb_only = False
        self.last_image_size = (0, 0)
        self.stats = {"images": 0, "videos": 0, "files": 0, "avatars": 0, "emojis": 0,
                      "image_fail": 0, "video_fail": 0, "image_locked": 0,
                      "image_fallback": 0, "image_thumb_only": 0,
                      "emoji_fail": 0, "wxgf": 0, "emoji_wxgf": 0,
                      "avatar_hd": 0, "avatar_fallback": 0}
    # ---------------- 目录 ----------------
    def set_output_dir(self, out_dir):
        """切换会话：换到该会话的文件夹，头像缓存清掉（路径变了）。"""
        self.out_dir = out_dir
        self._avatar_written = {}
        self._img_rel = {}
        self._img_size = {}
        self._img_missing = set()
        self._sticker_rel = {}
        self._sticker_missing = set()
        self.last_error = ""
        self.thumb_only = False

    def media_dir(self, kind):
        name = {"image": "images", "video": "videos", "voice": "voices",
                "emoji": "emojis", "avatar": "avatars", "file": "files"}.get(kind, kind)
        d = os.path.join(self.out_dir, "media", name)
        os.makedirs(d, exist_ok=True)
        return d

    def _write(self, kind, name, data, overwrite=False) -> str:
        d = self.media_dir(kind)
        path = os.path.join(d, name)
        need_write = not os.path.exists(path)
        if not need_write and overwrite == "different":
            try:
                with open(path, "rb") as f:
                    need_write = f.read() != data
            except OSError:
                need_write = True
        if not need_write and overwrite == "if_larger":
            # 旧版本可能已经写过一个低清头像/图片；重新导出时如果新数据更大，
            # 就覆盖它，避免“软件已升级但文件夹里还是旧图”。
            try:
                need_write = len(data) > os.path.getsize(path)
            except OSError:
                need_write = True
        if need_write:
            try:
                tmp = path + ".part"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, path)
                self.files_written += 1
            except OSError as exc:
                self.log.warn(f"  写 {name} 失败：{exc}")
                return ""
        return f"media/{os.path.basename(d)}/{name}"

    # ---------------- 头像 ----------------
    def avatar(self, username, out_sub=None) -> str:
        """返回相对 out_dir 的头像路径（media/avatars/xxx.jpg），没有则空串。"""
        if not self.export_avatars or not username:
            return ""
        if username in self._avatar_written:
            return self._avatar_written[username]
        rel = ""
        data = self.avatars.raw(username)
        if data:
            ext = sniff_ext(data, default=".jpg")
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                ext = ".jpg"
            name = hashlib.md5(username.encode("utf-8", "replace")).hexdigest() + ext
            rel = self._write("avatar", name, data, overwrite="if_larger")
            if rel:
                self.stats["avatars"] += 1
                self.stats["avatar_hd"] = getattr(self.avatars, "hd_count", 0)
                self.stats["avatar_fallback"] = getattr(self.avatars, "fallback_count", 0)
        self._avatar_written[username] = rel
        return rel

    # ---------------- 图片 ----------------
    def set_session(self, username):
        """导出某个会话前调用：记住 username，兜底扫描要用它的 attach 目录。"""
        self.username = username or ""
        self._img_scan = {}
        self._img_entries = {}

    def _chat_attach_dir(self):
        if not getattr(self, "username", ""):
            return ""
        return os.path.join(self.account_root, "msg", "attach",
                            hashlib.md5(self.username.encode("utf-8")).hexdigest())

    def _month_image_dirs(self):
        """会话附件目录下**所有**月份里的 Img 目录（新的在前）。"""
        base = self._chat_attach_dir()
        if not base or not os.path.isdir(base):
            return []
        out = []
        try:
            names = sorted(os.listdir(base), reverse=True)
        except OSError:
            return []
        for name in names:
            if not re.fullmatch(r"\d{4}-\d{2}", name or ""):
                continue
            p = os.path.join(base, name, "Img")
            if os.path.isdir(p):
                out.append(p)
        return out

    def _image_dirs(self, ts, all_months=False):
        """按消息时间猜它可能落在哪个月的 Img 目录（含前后一个月）。

        ``all_months=True`` 时把会话附件目录下的所有月份也带上：图片 / 朋友圈一样，
        微信也可能把“后来才打开”的原图下载到**别的月份**目录里，只查 ±1 个月
        会误判成“本机没有原图”。
        """
        base = self._chat_attach_dir()
        if not base or not os.path.isdir(base):
            return []
        months = []
        if ts:
            try:
                dt = datetime.datetime.fromtimestamp(int(ts))
                for delta in (0, -1, 1):
                    months.append((dt.replace(day=1) + datetime.timedelta(days=32 * delta)).strftime("%Y-%m"))
            except Exception:
                months = []
        if not months:
            try:
                months = sorted(os.listdir(base), reverse=True)[:3]
            except OSError:
                months = []
        out = []
        for m in months:
            p = os.path.join(base, m, "Img")
            if os.path.isdir(p) and p not in out:
                out.append(p)
        if all_months:
            for p in self._month_image_dirs():
                if p not in out:
                    out.append(p)
        return out

    def _dir_entries(self, d):
        """目录里的 .dat 清单（文件名 → 字节数），带内存缓存（目录 mtime 变了就重读）。"""
        cache = getattr(self, "_img_entries", None)
        if cache is None:
            self._img_entries = cache = {}
        try:
            stamp = os.stat(d).st_mtime
        except OSError:
            return []
        hit = cache.get(d)
        if hit and hit[0] == stamp:
            return hit[1]
        files = {}
        try:
            for name in sorted(os.listdir(d)):
                if not name.lower().endswith(".dat"):
                    continue
                p = os.path.join(d, name)
                try:
                    files[p] = os.path.getsize(p)
                except OSError:
                    continue
        except OSError:
            files = {}
        entries = sorted(files.items(), key=lambda x: x[1])
        cache[d] = (stamp, entries)
        return entries

    @staticmethod
    def _dat_plain_size(blob):
        """V1/V2 .dat 解密后的明文字节数（= aes_size + xor_size，和 16 字节分隔无关）。"""
        header = parse_dat_header(blob)
        if header is None:
            return len(blob)
        try:
            return int(header["aes_size"]) + int(header["xor_size"])
        except Exception:
            return len(blob)

    def _dat_md5s(self, blob, want=None):
        """快速算出 .dat 解出来的明文 md5（不落盘、不做 PIL 校验）。

        微信消息里的 ``md5`` 就是原图明文的 md5（实测 397/398 命中），所以可以用它
        反查“hardlink.db 里没有登记、但文件确实在这台电脑上”的图片。

        ``want`` 给了就只判断这一张（命中立刻返回，省掉多余的 XOR/md5）。
        """
        out = set()

        def hit(data):
            if want is not None:
                return hashlib.md5(data).hexdigest() == want
            out.add(hashlib.md5(data).hexdigest())
            return False

        header = parse_dat_header(blob)
        if header is None:
            if sniff_ext(blob) != ".bin":
                hit(blob)
            return out
        if header["version"] == "V1":
            key = IMAGE_AES_KEY_V1
        else:
            key = self.aes_key
            if not key:
                return out
        aes_size, xor_size = header["aes_size"], header["xor_size"]
        if 15 + aes_size > len(blob):
            return out
        try:
            aes_part = aes128_ecb_decrypt(key, bytes(blob[15:15 + aes_size]))
        except Exception:
            return out
        rest = bytes(blob[15 + aes_size:])
        xor_len = min(xor_size, len(rest))
        if xor_len:
            raw = rest[:len(rest) - xor_len]
            xseg = rest[len(rest) - xor_len:]
        else:
            raw, xseg = rest, b""
        # 结构只有两种（有没有 16 字节分隔），正常第一种就对；
        # 先看头部像不像图片，像才做整段 XOR + md5（整目录扫描时这一步差别很大）。
        variants = [raw[16:]] if len(raw) >= 16 else []
        variants.append(raw)
        keys = [self.xor_key] if self.xor_key is not None else []
        for k in (derive_xor_key_from_tail(blob), 0):
            if k is not None and k not in keys:
                keys.append(k)
        for raw_try in variants:
            prefix = aes_part + raw_try
            if sniff_ext(prefix) == ".bin":
                continue
            for k in keys[:2]:
                data = prefix + _xor_bytes(xseg, k)
                ext = sniff_ext(data)
                if ext == ".bin":
                    continue
                data = _jpeg_trim(data, ext)
                if hit(data):
                    return {want}
        return out

    def _scan_image_dir(self, d, md5, max_files=6000):
        """在一个 Img 目录里找明文 md5 == md5 的 .dat（结果缓存到磁盘）。"""
        cache = getattr(self, "_img_scan", None)
        if cache is None:
            self._img_scan = cache = {}
        known = cache.get(d)
        if known is None:
            known = self._load_dir_index(d)
            cache[d] = known
        if known is None:
            known = {}
        hit_path = known.get(md5)
        if hit_path:
            return hit_path
        if known:
            cache[d] = known
            return ""
        # 第一次扫这个目录：整目录算一遍 md5（之后缓存，秒查）
        table = {}
        files = {}
        paths = []
        try:
            names = sorted(os.listdir(d))
        except OSError:
            cache[d] = table
            return ""
        for i, name in enumerate(names):
            if i >= max_files:
                break
            if not name.lower().endswith(".dat"):
                continue
            p = os.path.join(d, name)
            try:
                files[name] = os.path.getsize(p)
            except OSError:
                continue
            paths.append(p)
        # 多线程：md5 在 C 里算（会释放 GIL），4 个线程大约快 2~3 倍
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4) as pool:
                for p, hashes in zip(paths, pool.map(self._hash_dat, paths)):
                    for h in hashes:
                        table.setdefault(h, p)
        except Exception:
            for p in paths:
                for h in self._hash_dat(p):
                    table.setdefault(h, p)
        cache[d] = table
        self._save_dir_index(d, table, files)
        return table.get(md5, "")

    def _hash_dat(self, p):
        try:
            with open(p, "rb") as f:
                blob = f.read()
        except OSError:
            return ()
        return tuple(self._dat_md5s(blob))

    # ---- 目录索引缓存（放在 wechat-tools\\cache\\imgindex，删掉也不影响导出） ----
    def _index_cache_path(self, d):
        try:
            chat = hashlib.md5(self._chat_attach_dir().encode("utf-8", "replace")).hexdigest()[:10]
        except Exception:
            chat = "chat"
        return os.path.join(wxcore.HERE, "cache", "imgindex",
                            f"{chat}_{os.path.basename(d)}.json")

    def _load_dir_index(self, d):
        p = self._index_cache_path(d)
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            files = data.get("files") or {}
            actual = {}
            for n in os.listdir(d):
                if n.lower().endswith(".dat"):
                    actual[n] = os.path.getsize(os.path.join(d, n))
            if files and actual and set(files) == set(actual) and all(
                    int(files[k]) == int(actual[k]) for k in files):
                return {k: os.path.join(d, v) for k, v in (data.get("map") or {}).items()}
        except Exception:
            pass
        return None

    def _save_dir_index(self, d, table, files):
        p = self._index_cache_path(d)
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            payload = {"dir": os.path.basename(d), "files": files,
                       "map": {k: os.path.basename(v) for k, v in table.items()}}
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, p)
        except Exception:
            pass

    def _fallback_image(self, md5, ts, declared_len=0, hevc_size=0):
        """hardlink.db 里查不到（或文件已被清理）时，按 md5 / 大小反查磁盘上的 .dat。

        用户报的“电脑上明明能看到这张图，导出却说没有缓存”有两类：

        1. **JPEG/PNG 存法**：``msg\\attach\\<md5(会话)>\\<YYYY-MM>\\Img\\*.dat``
           还在，只是 hardlink.db 里没登记。明文 md5 == 消息里的 md5，能精确反查。
        2. **HEVC（wxgf）存法**（微信 4.x 后来改成这样）：消息 XML 里
           ``hevc_mid_size`` 是磁盘上那份 wxgf 的**明文字节数**，
           ``length`` 是它转回 JPEG 后的字节数 —— 两个都能当指纹用。

        **2026-11-20 修复（用户报的 2025-11-29 15:57:44 那张图）**：
        以前 wxgf 候选还要额外要求“转出来的 JPEG 字节数 == XML 的 length”，
        但微信自带转码器（VoipEngine）的 JPEG 编码参数和手机端不完全一样：
        实测这张图是 304367 字节，XML 里 ``length`` 是 304556（差 189 字节），
        于是唯一正确的原图被拒掉，退回缩略图。现在只要 **明文字节数** 对得上
        且能正常解出 wxgf / 图片就认；JPEG 存法仍然用 md5 校验。
        """
        dirs = self._image_dirs(ts)
        # ---- 1) 按“明文字节数”精确匹配（hevc_mid_size / length 都能当指纹） ----
        if hevc_size or declared_len:
            want = int(hevc_size or declared_len)
            for use_all in (False, True):
                scan = dirs if not use_all else self._image_dirs(ts, all_months=True)
                cands = []
                for d in scan:
                    for p, size in self._dir_entries(d):
                        # 15 字节头 + 可选 16 字节分隔符：两种都算 0 距离，
                        # 真正的明文长度随后用 _dat_plain_size() 精确校验
                        dist = min(abs(size - (want + 15)), abs(size - (want + 31)))
                        cands.append((dist, p))
                cands.sort()
                for _dist, p in cands[:24]:
                    try:
                        with open(p, "rb") as f:
                            blob = f.read()
                    except OSError:
                        continue
                    if self._dat_plain_size(blob) != want:
                        continue
                    try:
                        data, ext = decrypt_dat(blob, aes_key=self.aes_key,
                                                xor_key=self.xor_key, verify=False)
                    except Exception:
                        continue
                    if not data or len(data) != want:
                        continue
                    if ext == ".wxgf":
                        # 明文字节数和 hevc_mid_size 完全一致，已经足够唯一；不再
                        # 要求转码后的 JPEG 字节数 == length（见上面的说明）。
                        if wxgf_to_jpeg(data):
                            return p
                        continue
                    if sniff_ext(data) == ".bin":
                        continue
                    if md5 and md5 not in self._dat_md5s(blob, want=md5):
                        continue
                    return p
                if use_all:
                    break
        # ---- 2) 普通存法：先按大小接近的试，再整目录扫 md5 ----
        if not md5:
            return ""
        for use_all in (False, True):
            scan = dirs if not use_all else self._image_dirs(ts, all_months=True)
            entries = []
            for d in scan:
                for p, size in self._dir_entries(d):
                    entries.append((size, p))
            cands = sorted(entries, key=lambda x: abs(x[0] - declared_len) if declared_len else 0)
            for _size, p in cands[:24]:
                try:
                    with open(p, "rb") as f:
                        blob = f.read()
                except OSError:
                    continue
                if md5 in self._dat_md5s(blob, want=md5):
                    return p
            for d in scan[:2]:
                hit = self._scan_image_dir(d, md5)
                if hit:
                    return hit
            if use_all:
                break
        return ""

    def _image_candidates(self, md5):
        """md5 → 磁盘上的 .dat 候选（原图优先，其次 _h / _t）。"""
        info = self.hardlink.images.get(md5)
        if not info:
            return []
        d1, d2, fname, _size = info
        base_dir = os.path.join(self.account_root, "msg", "attach", d1, d2, "Img")
        stem, ext = os.path.splitext(fname)
        stem = re.sub(r"_(h|t)$", "", stem)
        # 始终按最高画质优先：_h（原图/高清）→ 无后缀 → _t（缩略图）。
        # 不再提供“普通清晰度”选项；不做重新编码，直接把解密出的原字节写入文件。
        order = [f"{stem}_h.dat", f"{stem}.dat", f"{stem}_t.dat"]
        if ext.lower() != ".dat":
            order.insert(0, fname)
        out = []
        for name in order:
            p = os.path.join(base_dir, name)
            if os.path.exists(p) and p not in out:
                out.append(p)
        return out

    def _fallback_thumb(self, ts, thumb_len):
        """原图不在本机、但聊天里的缩略图（``*_t.dat``）还在 → 用它顶一下。

        只认“明文大小正好等于 ``cdnthumblength`` 的 ``_t.dat``”，而且必须唯一命中
        （有歧义就不用，宁可不显示也不显示错的图）。先在消息所在月份 ±1 里找，
        找不到再扩到会话附件目录的所有月份（图片可能是后来才下载到别的月份的）。
        """
        try:
            want = int(thumb_len or 0)
        except (TypeError, ValueError):
            want = 0
        if want <= 0:
            return ""
        for dirs in (self._image_dirs(ts)[:1],
                     self._image_dirs(ts, all_months=True)):
            hits = []
            seen = set()
            for d in dirs:
                for p, size in self._dir_entries(d):
                    if not p.lower().endswith("_t.dat") or p in seen:
                        continue
                    seen.add(p)
                    if abs((size - 31) - want) <= 2:
                        hits.append(p)
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                return ""
        return ""

    def export_image(self, md5, key=None, out_sub=None, ts=None, declared_len=0,
                     hevc_size=0, thumb_len=0) -> str:
        """解密一张图片写到 media/images/<md5><ext>，返回相对路径。

        * 文件名用 **图片 md5**：同一张图被引用/重发多次只存一份，
          引用块的小图可以直接复用这个文件，不额外产生数据；
        * hardlink 查不到时会 :meth:`_fallback_image` 兜底（见用户报的“没有缓存”）；
        * 原图确实不在本机时，退回聊天里的缩略图（``thumb_only=True``）。

        导出成功后 ``last_image_size`` 是 (宽, 高)，网页用它写 ``<img width height>``，
        避免图片懒加载时把页面高度撑开导致跳转位置跑偏。
        """
        rel = ""
        self.last_error = ""
        self.thumb_only = False
        self.last_image_size = (0, 0)
        if not self.export_images or not (md5 or hevc_size):
            return rel
        if md5 and md5 in self._img_rel:
            self.last_image_size = self._img_size.get(md5, (0, 0))
            return self._img_rel[md5]
        if md5 and md5 in self._img_missing:
            self.last_error = "missing"
            return ""
        cands = self._image_candidates(md5) if md5 else []
        thumb_fallback = False
        if not cands:
            found = self._fallback_image(md5, ts, declared_len, hevc_size)
            if found:
                cands = [found]
                self.stats["image_fallback"] = self.stats.get("image_fallback", 0) + 1
        if not cands:
            found = self._fallback_thumb(ts, thumb_len)
            if found:
                cands = [found]
                thumb_fallback = True
                self.stats["image_thumb_only"] = self.stats.get("image_thumb_only", 0) + 1
        if not cands:
            self.stats["image_fail"] += 1
            self.last_error = "missing"
            if md5:
                self._img_missing.add(md5)
            return rel
        for src in cands:
            try:
                with open(src, "rb") as f:
                    blob = f.read()
            except OSError:
                continue
            data = ext = None
            if parse_dat_header(blob) is None and sniff_ext(blob) != ".bin":
                data, ext = blob, sniff_ext(blob)          # 已经是明文
            else:
                try:
                    data, ext, used = decrypt_dat(blob, aes_key=self.aes_key,
                                                  xor_key=self.xor_key, want_key=True)
                    if used is not None and used != self.xor_key:
                        # 学到正确的 XOR 密钥（同一账号一般就一个），后面直接用
                        self.xor_key = used
                        try:
                            set_xor_key(used)
                        except Exception:
                            pass
                except NeedImageKey:
                    self.stats["image_locked"] += 1
                    self.last_error = "locked"
                    if not self._need_key_logged:
                        self._need_key_logged = True
                        self.log.warn("  图片是新版 V2 加密，需要账号图片密钥才能解开。\n"
                                      "    → 在导出界面保存你已有的图片密钥，\n"
                                      "      拿到密钥后重新导出即可。")
                    return rel
                except Exception as exc:
                    self.log.debug(f"  图片解密失败 {os.path.basename(src)}：{exc}")
                    continue
            if ext == ".wxgf":
                # 微信自研格式：用微信自带的 VoipEngine.dll 转成 JPEG
                jpeg = wxgf_to_jpeg(data or b"")
                if not jpeg:
                    self.log.debug(f"  {os.path.basename(src)} 是 wxgf 且无法转码，换下一个候选")
                    self.last_error = "wxgf"
                    continue
                data, ext = jpeg, (".jpg" if jpeg[:2] == b"\xff\xd8" else ".png")
                self.stats["wxgf"] += 1
            if not data:
                continue
            dims = image_size(data)
            name = (md5 if md5 else key or "img") + ("_t" if thumb_fallback else "") + ext
            rel = self._write("image", name, data, overwrite="if_larger")
            if not rel:
                self.last_error = "missing"
                return ""
            self.stats["images"] += 1
            self.last_error = "thumb" if thumb_fallback else ""
            self.thumb_only = bool(thumb_fallback)
            self.last_image_size = dims
            if not thumb_fallback:
                self._img_rel[md5] = rel
                self._img_size[md5] = dims
            return rel
        self.stats["image_fail"] += 1
        if not self.last_error:
            self.last_error = "missing"
        return rel

    # ---------------- 表情包 ----------------
    def export_sticker(self, md5, key=None, out_sub=None) -> str:
        """自定义表情 → media/emojis/<md5>.<webp|gif|png|jpg>。

        动态表情（wxgf）优先转成动图 WebP（画质好、体积小、帧间隔正确）；
        没有 libwebp 时退回高质量调色板 GIF；都没有就退回第一帧。
        """
        if not self.export_emojis or not md5:
            return ""
        md5 = str(md5).strip().lower()
        if md5 in self._sticker_rel:
            return self._sticker_rel[md5]
        if md5 in self._sticker_missing:
            return ""
        cands = _emoticon_candidates(self.account_root, md5)
        if not cands:
            self._sticker_missing.add(md5)
            self.stats["emoji_fail"] += 1
            return ""
        best = ""
        for src in cands:
            try:
                with open(src, "rb") as f:
                    blob = f.read()
            except OSError:
                continue
            data, fmt = decrypt_emoticon(blob, self.emoticon_key)
            if not data:
                continue
            ext = "." + (fmt or "png")
            if fmt == "wxgf":
                anim, aext = wxgf_to_animation(data)
                if anim:
                    data, ext = anim, aext
                    self.stats["emoji_wxgf"] += 1
                else:
                    jpeg = wxgf_to_jpeg(data)
                    if not jpeg:
                        continue
                    data, ext = jpeg, (".jpg" if jpeg[:2] == b"\xff\xd8" else ".png")
            if not data:
                continue
            rel = self._write("emoji", md5 + ext, data)
            if rel:
                self.stats["emojis"] += 1
                self._sticker_rel[md5] = rel
                return rel
            best = best or ext
        self._sticker_missing.add(md5)
        self.stats["emoji_fail"] += 1
        return ""

    # ---------------- 视频 / 文件 ----------------
    def _copy_media(self, table, md5s, subdir, key, kind):
        rel = ""
        info = None
        for md5 in md5s:
            if md5 and md5 in table:
                info = table[md5]
                break
        if not info:
            self.stats["video_fail"] += 1
            return rel
        d1, _d2, fname, _size = info
        src = os.path.join(self.account_root, "msg", subdir, d1, fname)
        if not os.path.exists(src):
            src = os.path.join(self.account_root, "msg", subdir, fname)
        if not os.path.exists(src):
            self.stats["video_fail"] += 1
            return rel
        ext = os.path.splitext(fname)[1].lower() or ".bin"
        d = self.media_dir("video")
        name = f"{key}{ext}"
        dst = os.path.join(d, name)
        try:
            if not os.path.exists(dst):
                with open(src, "rb") as fi, open(dst, "wb") as fo:
                    while True:
                        chunk = fi.read(1024 * 1024)
                        if not chunk:
                            break
                        fo.write(chunk)
                self.files_written += 1
        except OSError as exc:
            self.log.warn(f"  复制{kind}失败：{exc}")
            self.stats["video_fail"] += 1
            return rel
        return f"media/videos/{name}"

    def export_video(self, md5, newmd5, rawmd5, key, out_sub=None) -> str:
        if not self.export_videos:
            return ""
        rel = self._copy_media(self.hardlink.videos, [md5, newmd5, rawmd5], "video",
                               key, "视频")
        if rel:
            self.stats["videos"] += 1
        return rel

    def video_thumb(self, md5, newmd5, rawmd5, key, out_sub=None) -> str:
        """视频缩略图（同名 _thumb.jpg），用于网页里的封面。"""
        info = None
        for m in (md5, newmd5, rawmd5):
            if m and m in self.hardlink.videos:
                info = self.hardlink.videos[m]
                break
        if not info:
            return ""
        d1, _d2, fname, _size = info
        stem = os.path.splitext(fname)[0]
        d = self.media_dir("video")
        for ext in (".jpg", ".png", ".jpeg"):
            src = os.path.join(self.account_root, "msg", "video", d1, stem + "_thumb" + ext)
            if os.path.exists(src):
                name = f"{key}_thumb{ext}"
                dst = os.path.join(d, name)
                try:
                    if not os.path.exists(dst):
                        with open(src, "rb") as fi, open(dst, "wb") as fo:
                            fo.write(fi.read())
                except OSError:
                    return ""
                return f"media/videos/{name}"
        return ""

    def export_file(self, md5, key, out_sub=None) -> str:
        if not self.export_files:
            return ""
        info = self.hardlink.files.get(md5)
        if not info:
            return ""
        d1, _d2, fname, _size = info
        src = os.path.join(self.account_root, "msg", "file", d1, fname)
        if not os.path.exists(src):
            src = os.path.join(self.account_root, "msg", "file", fname)
        if not os.path.exists(src):
            return ""
        safe_name = re.sub(r'[\\/:*?"<>|]', "_", fname)
        d = self.media_dir("file")
        dst = os.path.join(d, f"{key}_{safe_name}")
        try:
            if not os.path.exists(dst):
                with open(src, "rb") as fi, open(dst, "wb") as fo:
                    while True:
                        chunk = fi.read(1024 * 1024)
                        if not chunk:
                            break
                        fo.write(chunk)
        except OSError:
            return ""
        self.stats["files"] += 1
        return f"media/files/{os.path.basename(dst)}"

# -*- coding: utf-8 -*-
"""
wxcore.py — 微信 4.x 本地数据读取核心（解密 / 解析 / 语音 / 转文字 / 导出渲染）

所有模块（CLI 导出、防撤回、图形界面）共用本文件，避免三份重复逻辑。

要点：
* 微信 4.1.x 的每个 .db 都是 SQLCipher4 加密，key = PBKDF2-HMAC-SHA512(主 key, 文件前16字节 salt, 256000轮)。
* 消息表名 = "Msg_" + md5(会话 username)。
* local_type 低 32 位是消息大类，高 32 位是子类型（49 号消息的子类型即 appmsg 的 <type>）。
* 语音（34）的音频不在消息库里，而在同目录 media_N.db 的 VoiceInfo.voice_data（SILK v3）。
* 语音转文字结果在消息行 packed_info_data 的 protobuf field 5 里。
"""
from __future__ import annotations

import os
import re
import sys
import html
import json
import time
import base64
import wave
import shutil
import struct
import hmac
import hashlib
import tempfile
import datetime
import threading
import subprocess

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
LIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

DEFAULT_DATA_ROOT = os.path.join(os.path.expanduser("~"), "Documents", "xwechat_files")
LOG_DIR = os.path.join(HERE, "logs")
BACKUP_DIR = os.path.join(HERE, "backups")
# 唯一的配置文件：所有导出默认值 + 防撤回 + 界面偏好都在这里。
# 旧版把设置写在 settings.json，首次启动会自动迁移（settings.json 不再写入）。
CONFIG_PATH = os.path.join(HERE, "config.json")
SETTINGS_PATH = CONFIG_PATH
LEGACY_SETTINGS_PATH = os.path.join(HERE, "settings.json")

DEFAULT_CONFIG = {
    "default_sessions": [],
    "default_sessions_by_account": {},
    "incremental": True,
    "auto_clean_backups": True,
    # ---- 数据 ----
    "data_root": DEFAULT_DATA_ROOT,
    "account": "",
    "out_dir": os.path.join(os.path.expanduser("~"), "WeChatExport"),
    # ---- 导出范围 / 内容 ----
    "since": "",
    "until": "",
    "voice_mode": "mp3",          # mp3 | wav | none
    "transcript": True,
    "include_system": True,
    "images": True,
    "videos": True,
    "avatars": True,
    "files": False,
    "emojis": True,               # 导出表情包（media/emojis）并在网页里渲染
    "emoji_frame_ms": 100,        # 动态表情每帧毫秒（微信本地没有时长信息）
    "emoji_quality": 88,          # 动态表情 WebP 质量
    # ---- 朋友圈 ----
    "sns_export": True,           # 导出时顺便导出朋友圈
    "sns_since": "",              # 朋友圈起始日期（空=不限）
    "sns_until": "",              # 朋友圈结束日期（空=不限）
    "sns_limit": 0,               # 最多导出多少条（0=全部）
    "sns_images": True,           # 导出朋友圈图片/视频/实况
    "sns_deleted": True,          # 带上「已删除」的朋友圈/评论/点赞（朋友圈防撤回）
    "sns_download_images": True,   # 本机没有原图时，导出时临时下载原图（CDN 精确原图）
    "sns_download_videos": True,   # 本机没有原视频时，导出时临时下载原视频
    "sns_download_mode": "all",    # all=拉取全部（自动）| ask=人工确认（逐条预览勾选）
    "sns_match_mode": "strict",    # strict=拿不准就标本机没有（绝不串图）| loose=按尺寸猜
    "sns_like_time": True,         # 朋友圈网页默认显示点赞时间（页面左上角还能改）
    "jarkviewer_path": r"",
    # ---- 网页格式 ----
    "format": "continuous",       # continuous（连贯滚动，默认）| single（单文件）
    "html_emoji": True,           # 网页默认渲染微信表情（页面里还能再改）
    "html_transcript": True,      # 网页默认显示语音转文字（页面里还能再改）
    "html_chat_width": 880,       # 聊天区域宽度（左右头像之间的距离，px）
    "html_bubble_width": 68,      # 气泡最大宽度（%，即文字到哪里换行）
    "html_radius": 12,            # 气泡圆角（px）
    "html_bubble_self": "#B9F2B1",    # 自己的气泡颜色
    "html_bubble_other": "#F0F0F2",   # 对方的气泡颜色
    "html_highlight": "#EDF7E8",      # 跳转后闪烁高亮的背景色
    "html_hb_unopened": "#FA9D3B",    # 未开封红包卡片底色
    "html_hb_opened": "#FDCE9D",      # 已开封红包卡片底色
    "html_hover_layout": "v",     # 悬浮菜单排列：v=竖着（默认）| h=横着
    "html_hover_trigger": "click",  # click=点击气泡才显示（默认）| hover=鼠标移上去就显示
    "html_time_mode": "always",   # always=每条都显示时间 | gap=只显示间隔超过 5 分钟
    # 发送时间格式（strftime 编码）。默认 23:57:34 2026-07-08 Wed（带星期），
    # 页面齿轮里也能改；%a 固定输出 Mon/Tue/…，不受系统语言影响。
    "html_time_format": "%H:%M:%S %Y-%m-%d %a",
    "open_after_export": True,
    # ---- 防撤回 ----
    "anti_tip_self": "You tried to recall the above message",
    "anti_tip_other": "The other party tried to recall the above message",
    "anti_tip_style": "plain",    # plain | xml（写进触发器的提示格式）
    "anti_block_recent": 900,     # 多少秒内的删除算撤回（别人：拦下来）
    "anti_restore_window": 600,   # 自己撤回后，等微信写提示行的窗口（秒）
    "anti_self_delay": 10,        # 自己撤回：多少秒后才允许“延迟还原”
    # ---- 其它 ----
    "autostart": False,           # 登录 Windows 后自动跑防撤回守护
    "autostart_gui": False,       # 登录 Windows 后直接打开导出界面
    "auto_fetch_key": True,       # 登录微信后从微信进程内存自动获取数据库主密钥
    "image_key": "",              # 手动填的图片 AES 密钥（也保存在 image_key.json）
}

_SETTINGS_CACHE = {"mtime": None, "data": None}


def _read_json_file(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def config_path():
    return CONFIG_PATH


def load_config(force=False):
    """读 config.json（不存在时从旧 settings.json 迁移并写出来）。

    返回的是 **默认值 + 文件值** 的合并结果，调用方不用自己补默认值。
    文件里未知的键会原样保留（方便以后升级）。
    """
    try:
        mtime = os.path.getmtime(CONFIG_PATH) if os.path.exists(CONFIG_PATH) else None
    except OSError:
        mtime = None
    if not force and _SETTINGS_CACHE["data"] is not None and _SETTINGS_CACHE["mtime"] == mtime:
        return dict(_SETTINGS_CACHE["data"])
    data = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        data.update(_read_json_file(CONFIG_PATH))
        # 旧版本遗留的选项：图片清晰度已经取消（始终按原图导出）；
        # 按天拆分格式也已经取消（统一用连贯连续）；每个会话条数限制已取消。
        data.pop("image_quality", None)
        data.pop("limit", None)
        if str(data.get("format") or "").lower() == "daily":
            data["format"] = "continuous"
        # 发送时间格式的默认值在 2026-11-20 改成“带星期”的
        # 23:57:34 2026-07-08 Wed；旧配置里还是老默认值的自动迁移。
        if str(data.get("html_time_format") or "") in ("", "%H:%M:%S %Y-%m-%d"):
            data["html_time_format"] = DEFAULT_TIME_FORMAT
    else:
        legacy = _read_json_file(LEGACY_SETTINGS_PATH)
        if legacy:
            # 旧版的键名/取值迁移
            if legacy.get("voice_mode") == "不导出":
                legacy["voice_mode"] = "none"
            data.update({k: v for k, v in legacy.items() if k})
            try:
                _write_config(data)
            except Exception:
                pass
    _SETTINGS_CACHE["mtime"] = None if not os.path.exists(CONFIG_PATH) else _mtime(CONFIG_PATH)
    _SETTINGS_CACHE["data"] = dict(data)
    return dict(data)


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _write_config(data):
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)


def save_config(data):
    """合并写入 config.json（不会丢掉别的键），并返回完整配置。"""
    old = load_config(force=True)
    old.update(data or {})
    old.pop("image_quality", None)
    if str(old.get("format") or "").lower() == "daily":
        old["format"] = "continuous"
    try:
        _write_config(old)
    except Exception:
        return old
    _SETTINGS_CACHE["mtime"] = _mtime(CONFIG_PATH)
    _SETTINGS_CACHE["data"] = dict(old)
    return old


# 兼容旧名字（GUI / 测试里之前用的是 load_settings/save_settings）
load_settings = load_config
save_settings = save_config

KDF_ROUNDS = 256000
CIPHER_PAGE_SIZE = 4096

_import_error = None
try:
    import sqlcipher3  # 随包 lib/sqlcipher3
except Exception as exc:  # pragma: no cover
    sqlcipher3 = None
    _import_error = exc

try:
    import zstandard
except Exception as exc:  # pragma: no cover
    zstandard = None
    _import_error = _import_error or exc

try:
    import pilk  # 随包 lib/pilk（SILK 解码）
except Exception:  # pragma: no cover
    pilk = None


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #
class Logger:
    """同时写文件 + 回调（GUI 日志面板）+ 控制台。"""

    def __init__(self, name="wechat", path=None, echo=True, callback=None):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path = path or os.path.join(LOG_DIR, f"{name}-{datetime.date.today():%Y%m%d}.log")
        self.echo = echo
        self.callback = callback
        self._lock = threading.Lock()
        self._fh = None
        try:
            self._fh = open(self.path, "a", encoding="utf-8")
        except Exception:
            self._fh = None

    def _emit(self, level, msg):
        line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {level:<5} {msg}"
        with self._lock:
            if self._fh:
                try:
                    self._fh.write(line + "\n")
                    self._fh.flush()
                except Exception:
                    pass
        if self.echo:
            try:
                print(line)
            except Exception:
                pass  # pythonw 下没有 stdout
        if self.callback:
            try:
                self.callback(line)
            except Exception:
                pass

    def info(self, msg):
        self._emit("INFO", msg)

    def ok(self, msg):
        self._emit("OK", msg)

    def warn(self, msg):
        self._emit("WARN", msg)

    def error(self, msg):
        self._emit("ERROR", msg)

    def debug(self, msg):
        self._emit("DEBUG", msg)

    def __call__(self, msg):
        self.info(msg)

    def close(self):
        with self._lock:
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None


def _nostdout():
    """pythonw.exe 下 sys.stdout 为 None，print 会炸；统一兜底。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


# --------------------------------------------------------------------------- #
# 解密
# --------------------------------------------------------------------------- #
def check_runtime():
    missing = []
    if sqlcipher3 is None:
        missing.append(f"sqlcipher3 ({_import_error})")
    if zstandard is None:
        missing.append(f"zstandard ({_import_error})")
    if missing:
        raise RuntimeError(
            "缺少依赖: " + "; ".join(missing) + f"\n请确认 {LIB_DIR} 存在，或用 run.cmd / gui.cmd 启动。"
        )


DB_KEY_PATH = os.path.join(HERE, "key.txt")


def parse_db_key(value):
    raw = str(value or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise ValueError("数据库密钥应为 64 位十六进制字符。")
    return bytes.fromhex(raw)


def read_key(key_file=None, key_hex=None) -> bytes:
    """显式参数优先，其次 WCKEY 和程序目录的 key.txt。"""
    if key_hex:
        return parse_db_key(key_hex)
    if not key_file and os.environ.get("WCKEY", "").strip():
        return parse_db_key(os.environ["WCKEY"])
    try:
        with open(key_file or DB_KEY_PATH, encoding="utf-8-sig") as f:
            if os.fstat(f.fileno()).st_size > 1024:
                raise ValueError("文件过大，请选择只含 64 位十六进制密钥的文本文件。")
            return parse_db_key(f.read(1025))
    except FileNotFoundError:
        raise RuntimeError("未找到密钥文件。请在设置中导入自己的 key.txt。") from None


def has_db_key() -> bool:
    return bool(os.environ.get("WCKEY", "").strip()) or os.path.isfile(DB_KEY_PATH)


def save_db_key(value) -> str:
    """原子替换，只写入 64 个小写十六进制字符。"""
    raw = parse_db_key(value).hex()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=os.path.dirname(DB_KEY_PATH),
                                         prefix=".key-", suffix=".tmp", delete=False) as f:
            tmp = f.name
            f.write(raw)
        os.replace(tmp, DB_KEY_PATH)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    return DB_KEY_PATH


def import_db_key(account, key):
    """只对所选账号验证用户提供的密钥，验证成功再替换本地文件。"""
    from pathlib import Path
    check_runtime()
    path = Path(account.db_storage, "session", "session.db").resolve(strict=True)
    if path.stat().st_size < CIPHER_PAGE_SIZE:
        raise ValueError("会话数据库为空或不完整，未保存密钥。")
    conn = sqlcipher3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        _connect_apply_key(conn, str(path), key, True)
    except sqlcipher3.DatabaseError:
        raise ValueError("无法验证密钥。请确认账号、密钥及会话数据库是否匹配，原文件未更改。") from None
    finally:
        conn.close()
    return save_db_key(key.hex())


def derive_db_key(master: bytes, db_path: str) -> bytes:
    with open(db_path, "rb") as f:
        salt = f.read(16)
    return hashlib.pbkdf2_hmac("sha512", master, salt, KDF_ROUNDS, dklen=32)


def verify_master_page(master: bytes, page1: bytes) -> bool:
    """用 SQLCipher 4 第 1 页的 HMAC 判断主密钥是否属于该数据库。"""
    if not isinstance(master, (bytes, bytearray)) or len(master) != 32:
        return False
    if not page1 or len(page1) < CIPHER_PAGE_SIZE:
        return False
    salt = bytes(page1[:16])
    enc_key = hashlib.pbkdf2_hmac("sha512", bytes(master), salt, KDF_ROUNDS, dklen=32)
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)
    digest = hmac.new(mac_key, bytes(page1[16:CIPHER_PAGE_SIZE - 64]), hashlib.sha512)
    digest.update(struct.pack("<I", 1))
    return hmac.compare_digest(digest.digest(),
                               bytes(page1[CIPHER_PAGE_SIZE - 64:CIPHER_PAGE_SIZE]))


def verify_master_key(master: bytes, db_path: str) -> bool:
    """校验主密钥能否解开指定数据库（只读第 1 页，不打开 SQLCipher）。"""
    try:
        with open(db_path, "rb") as f:
            page1 = f.read(CIPHER_PAGE_SIZE)
    except OSError:
        return False
    return verify_master_page(master, page1)


def _connect_apply_key(conn, path, master, readonly):
    cur = conn.cursor()
    dk = derive_db_key(master, path)
    cur.execute(f"PRAGMA key = \"x'{dk.hex()}'\"")
    cur.execute(f"PRAGMA cipher_page_size = {CIPHER_PAGE_SIZE}")
    cur.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")
    if readonly:
        cur.execute("PRAGMA query_only = 1")
    cur.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return conn


def open_db(path: str, master: bytes, readonly=True, timeout=20.0):
    """打开加密库。

    readonly=True 时用 query_only 只读（仍走 WAL，不会改原库）。

    两种打开方式：
        1. 常规：`sqlcipher3.connect(path)`。WAL 库里 SQLite 需要能创建/写 `-shm`，
           所以「目录不可写」的环境会报 ``unable to open database file``。
        2. 兜底：``file:<path>?immutable=1``（URI）。**没有 `-wal` 文件时**用这个，
           它完全不碰 `-shm`，只读任意环境都能开。
           （安装触发器后 SQLite 会 checkpoint 并删掉 `-wal`，正好是这种情况。）
    """
    check_runtime()
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    no_wal = not os.path.exists(path + "-wal")
    last_exc = None
    if readonly and no_wal:
        try:
            conn = sqlcipher3.connect(f"file:{path}?immutable=1", timeout=timeout, uri=True)
            return _connect_apply_key(conn, path, master, readonly)
        except Exception as exc:  # URI 不被支持时退回常规方式
            last_exc = exc
    try:
        conn = sqlcipher3.connect(path, timeout=timeout)
        return _connect_apply_key(conn, path, master, readonly)
    except Exception as exc:
        last_exc = exc
        if readonly:
            try:  # 常规方式失败（多半是 -shm 建不了）→ 再用 immutable 试一次
                conn = sqlcipher3.connect(f"file:{path}?immutable=1", timeout=timeout, uri=True)
                return _connect_apply_key(conn, path, master, readonly)
            except Exception:
                pass
        raise last_exc


def copy_db(src: str, dst_dir: str, name: str) -> str:
    """把 db + wal + shm 一起复制（只读分析/自测用）。"""
    dst = os.path.join(dst_dir, name)
    for ext in ("", "-wal", "-shm"):
        s = src + ext
        if os.path.exists(s):
            shutil.copy2(s, dst + ext)
    return dst


# --------------------------------------------------------------------------- #
# 解压 / protobuf / XML 小工具
# --------------------------------------------------------------------------- #
def zdec(value):
    """message_content 等字段可能是 zstd 压缩的 bytes，统一还原成 str。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        b = bytes(value)
        if b[:4] == b"\x28\xb5\x2f\xfd":
            try:
                return zstandard.ZstdDecompressor().decompress(b, max_output_size=64 * 1024 * 1024).decode(
                    "utf-8", "replace"
                )
            except Exception as exc:
                return f"<压缩内容无法解码: {exc}>"
        return b.decode("utf-8", "replace")
    return str(value)


def pb_walk(data, depth=0):
    """极简 protobuf 解析，产出 (field_no, wire, value)。value 为 varint 或 bytes。"""
    out = []
    if not data:
        return out
    i, n = 0, len(data)
    while i < n:
        key = shift = 0
        while True:
            if i >= n:
                return out
            b = data[i]
            i += 1
            key |= (b & 0x7F) << shift
            shift += 7
            if not b & 0x80:
                break
        field, wt = key >> 3, key & 7
        if wt == 0:
            v = shift = 0
            while True:
                if i >= n:
                    return out
                b = data[i]
                i += 1
                v |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            out.append((field, "varint", v))
        elif wt == 2:
            ln = shift = 0
            while True:
                if i >= n:
                    return out
                b = data[i]
                i += 1
                ln |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            if i + ln > n:
                return out
            out.append((field, "bytes", data[i:i + ln]))
            i += ln
        elif wt == 5:
            if i + 4 > n:
                return out
            out.append((field, "i32", struct.unpack("<i", data[i:i + 4])[0]))
            i += 4
        elif wt == 1:
            if i + 8 > n:
                return out
            out.append((field, "i64", struct.unpack("<q", data[i:i + 8])[0]))
            i += 8
        else:
            return out
    return out


def _looks_text(b: bytes) -> str | None:
    try:
        t = b.decode("utf-8")
    except Exception:
        return None
    if not t or len(t) < 1:
        return None
    bad = sum(1 for ch in t if ord(ch) < 32 and ch not in "\n\r\t")
    if bad:
        return None
    return t


def voice_transcript(packed_info_data) -> str:
    """从 packed_info_data 里取微信「语音转文字」结果。

    protobuf 结构（实测 4.1.15）: field5 -> { field1: 2, field2: <转写文本> }
    """
    if not packed_info_data:
        return ""
    data = packed_info_data
    if isinstance(data, str):
        data = data.encode("utf-8", "ignore")
    try:
        for field, wire, val in pb_walk(data):
            if field != 5 or wire != "bytes":
                continue
            best = ""
            for f2, w2, v2 in pb_walk(val):
                if f2 == 2 and w2 == "bytes":
                    txt = _looks_text(v2)
                    if txt and len(txt) > len(best):
                        best = txt
            if best:
                return best.strip()
    except Exception:
        pass
    return ""


def xml_attr(s: str, name: str, default="") -> str:
    m = re.search(rf'\b{re.escape(name)}\s*=\s*"([^"]*)"', s, re.S)
    return html.unescape(m.group(1)) if m else default


def xml_tag(s: str, tag: str, default="") -> str:
    m = re.search(rf"<{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{re.escape(tag)}>", s, re.S)
    if not m:
        return default
    v = m.group(1)
    cd = re.search(r"<!\[CDATA\[(.*?)\]\]>", v, re.S)
    if cd:
        v = cd.group(1)
    v = re.sub(r"<[^>]+>", "", v)
    return html.unescape(v).strip()


def xml_raw_tag(s: str, tag: str, default="") -> str:
    """取标签里的**原始**内容（不解 CDATA、不剥内部标签），用于嵌套 XML。

    ``recorditem`` / ``canvasPageXml`` 这类字段里塞的是另一段 XML（或 CDATA），
    用 :func:`xml_tag` 会把内部标签全剥掉，只能用这个。
    """
    m = re.search(rf"<{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{re.escape(tag)}>", s, re.S)
    if not m:
        return default
    v = m.group(1)
    cd = re.search(r"<!\[CDATA\[(.*?)\]\]>", v, re.S)
    if cd:
        v = cd.group(1)
    return v


def xml_raw_nested(s: str, tag: str, default="") -> str:
    """取**配对的**标签原始内容，支持同名标签嵌套（例如 recordxml 里再套 recordxml）。

    普通 :func:`xml_raw_tag` 是非贪婪的，遇到同名嵌套会停在内层闭合标签，
    把外层提前截断。三层转发时就会丢内容，所以嵌套字段用这个。
    """
    start = re.search(rf"<{re.escape(tag)}(?:\s[^>]*)?>", s or "", re.S)
    if not start:
        return default
    depth = 1
    pos = start.end()
    pattern = re.compile(rf"<{re.escape(tag)}(?:\s[^>]*)?>|</{re.escape(tag)}\s*>", re.S)
    for m in pattern.finditer(s, pos):
        if m.group(0).startswith("</"):
            depth -= 1
            if depth == 0:
                return s[pos:m.start()]
        else:
            depth += 1
    return s[pos:]


def strip_group_prefix(content: str, contacts=None):
    """群聊消息内容常带 "wxid_xxx:\\n" 前缀，剥掉并返回发送者 wxid。"""
    m = re.match(r"^([A-Za-z0-9_\-@\.]{5,64}):\n", content or "")
    if m and ("@" in m.group(1) or "wxid_" in m.group(1) or m.group(1).isdigit()):
        return m.group(1), content[m.end():]
    return "", content or ""


# --------------------------------------------------------------------------- #
# 账号 / 库发现
# --------------------------------------------------------------------------- #
class AccountInfo:
    def __init__(self, wxid, root, db_storage, mtime):
        self.wxid = wxid
        self.root = root
        self.db_storage = db_storage
        self.mtime = mtime

    def __repr__(self):
        return f"<AccountInfo {self.wxid} {self.db_storage}>"


def discover_accounts(data_root=DEFAULT_DATA_ROOT):
    """data_root 下的账号目录（含 db_storage/session/session.db），按最近活动排序。"""
    found = []
    if not data_root or not os.path.isdir(data_root):
        return found
    for name in sorted(os.listdir(data_root)):
        root = os.path.join(data_root, name)
        db_storage = os.path.join(root, "db_storage")
        sess = os.path.join(db_storage, "session", "session.db")
        if os.path.exists(sess):
            found.append(AccountInfo(name, root, db_storage, os.path.getmtime(sess)))
    found.sort(key=lambda a: a.mtime, reverse=True)
    return found


def msg_table_name(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 消息类型渲染
# --------------------------------------------------------------------------- #
TYPE_LABEL = {
    1: "[文本]",
    3: "[图片]",
    34: "[语音]",
    37: "[好友请求]",
    42: "[名片]",
    43: "[视频]",
    47: "[表情]",
    48: "[位置]",
    49: "[链接/文件]",
    50: "[语音通话]",
    51: "[状态]",
    66: "[企业微信名片]",
    10000: "[系统消息]",
    10002: "[撤回]",
}

APPMSG_LABEL = {
    1: "链接",
    3: "音乐",
    4: "视频号/网页",
    5: "公众号文章",
    6: "文件",
    8: "表情包",
    17: "位置共享",
    19: "合并转发的聊天记录",
    24: "笔记",
    33: "小程序",
    36: "文档链接",
    40: "聊天记录",
    44: "客服消息",
    47: "红包封面",
    51: "不支持的内容",
    53: "接龙",
    57: "引用回复",
    62: "拍一拍",
    63: "视频号直播",
    74: "文件",
    87: "群公告",
    2000: "转账",
    2001: "微信红包",
}


def parse_voicemsg(xml: str) -> dict:
    length = xml_attr(xml, "voicelength")
    return {
        "voicelength": int(length) if length.isdecimal() else 0,  # 毫秒
        "raw_voicelength": length,
        "length": int(xml_attr(xml, "length", "0") or 0),
        "voiceformat": xml_attr(xml, "voiceformat"),
        "aeskey": xml_attr(xml, "aeskey"),
    }


def parse_redpacket(pay: str) -> dict:
    """解析 ``<wcpayinfo>``（微信红包）。

    实测微信 4.1.x 的祝福语在 ``<sendertitle>`` / ``<receivertitle>`` 里，
    通用 ``<title>`` 永远只是“微信红包”；自定义红包封面在 ``<coverinfo>``
    （base64 protobuf）里的 4 个 ``*showsourceurl`` 上，是真正的背景图。
    """
    if not pay:
        return {}
    out = {}
    for key, tag in (("receiver_title", "receivertitle"),
                     ("sender_title", "sendertitle"), ("scene_text", "scenetext"),
                     ("templateid", "templateid"), ("innertype", "innertype"),
                     ("corpname", "corpname"), ("senderdes", "senderdes"),
                     ("receiverdes", "receiverdes"), ("paymsgid", "paymsgid"),
                     ("nativeurl", "nativeurl"), ("url", "url"),
                     ("thumburl", "thumburl"), ("iconurl", "iconurl")):
        value = xml_tag(pay, tag)
        if value:
            out[key] = value
    if not out.get("title"):
        out["title"] = out.get("sender_title") or out.get("receiver_title") or ""
    cover_urls = []
    for tag in ("senderc2cshowsourceurl", "receiverc2cshowsourceurl",
                "recshowsourceurl", "detailshowsourceurl"):
        value = xml_tag(pay, tag)
        if value:
            out[tag] = value
            cover_urls.append(value)
    cover = xml_tag(pay, "coverinfo")
    if cover:
        try:
            raw = base64.b64decode(cover)
            fields = [v for _, kind, v in pb_walk(raw) if kind == "bytes"]
            cover_urls.extend(v.decode("ascii") for v in fields
                              if re.fullmatch(rb"https?://[^\s\x00-\x1f]+", v))
        except (ValueError, UnicodeError):
            pass
    out["cover_urls"] = list(dict.fromkeys(cover_urls))
    # 开封判断用 sendid 关联系统消息里的 weixin://weixinhongbao/opendetail?sendid=…
    sendid = ""
    for value in (out.get("nativeurl"), out.get("url")):
        m = re.search(r"[?&]sendid=(\d+)", value or "")
        if m:
            sendid = m.group(1)
            break
    if not sendid:
        sendid = str(out.get("paymsgid") or "")
    if sendid:
        out["sendid"] = sendid
    return out


def parse_appmsg(xml: str) -> dict:
    info = {
        "title": xml_tag(xml, "title"),
        "des": xml_tag(xml, "des"),
        "url": xml_tag(xml, "url"),
        "type": 0,
        "fileext": xml_tag(xml, "fileext"),
        "totallen": 0,
        "md5": xml_tag(xml, "md5") or xml_attr(xml, "md5"),
        "thumburl": xml_tag(xml, "thumburl"),
        "iconurl": xml_tag(xml, "iconurl"),
        "refer": None,
        "hb": None,
    }
    try:
        info["type"] = int(xml_tag(xml, "type") or 0)
    except ValueError:
        info["type"] = 0
    try:
        info["totallen"] = int(xml_tag(xml, "totallen") or 0)
    except ValueError:
        info["totallen"] = 0
    if not info["type"]:
        m = re.search(r"<appmsg[^>]*>.*?<type>\s*(\d+)", xml, re.S)
        if m:
            info["type"] = int(m.group(1))
    if info["type"] == 2001:
        hb = parse_redpacket(xml_raw_nested(xml, "wcpayinfo"))
        info["hb"] = hb or None
    ref = re.search(r"<refermsg>(.*?)</refermsg>", xml, re.S)
    if ref:
        info["refer"] = parse_refermsg(ref.group(1))
    return info


_REFER_LABEL = {
    3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 48: "[位置]",
    42: "[名片]", 49: "[链接/文件]", 50: "[语音通话]", 51: "[状态]",
    66: "[名片]", 37: "[好友请求]", 10000: "[系统消息]", 19: "[聊天记录]",
    53: "[接龙]", 62: "[拍一拍]",
}


def clean_text(raw: str) -> str:
    """XML/HTML 片段 → 纯文本（<br>、</p> 转换行，其余标签剥掉）。"""
    if not raw:
        return ""
    txt = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw, flags=re.S)
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)
    txt = re.sub(r"</(?:p|div|section|li|h\d)>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt)
    txt = txt.replace("\u2005", " ").replace("\u200b", "")
    return txt.strip()


def refer_preview(refer) -> str:
    """引用块里显示的「原文」。

    微信的 ``refermsg`` 对文字消息给的是纯文本；引用图片/语音/视频/文件/链接时
    ``content`` 可能是嵌套 XML 或空，这时用中文标签代替，再退回归属的标题。

    重点：如果被引用的是**一条引用了别人的消息（type 49 / 57）**，以前会显示成
    ``[链接/文件] 标题``；用户要求不要这个标签、当成普通消息处理，所以这里对
    appmsg 只取它自己的正文/标题。
    """
    if not isinstance(refer, dict) or not refer:
        return ""
    typ = refer.get("type") or 0
    raw = refer.get("raw") or refer.get("content") or ""
    if typ in (3, 34, 43, 47, 48, 42, 50, 51, 66, 37):
        label = _REFER_LABEL.get(typ, "[消息]")
        title = ""
        if raw.lstrip().startswith("<"):
            title = xml_tag(raw, "title") or xml_tag(raw, "des")
        return label + (f" {title}" if title else "")
    if typ in (49, 57) or raw.lstrip().startswith(("<msg", "<appmsg")):
        # 引用的是 appmsg（链接 / 文件 / 引用回复 / 合并转发…）：只显示它自己的文字
        title = xml_tag(raw, "title")
        des = xml_tag(raw, "des")
        if title:
            return title
        if des:
            return des
        # 嵌套的引用回复：<refermsg><content> 里才是真正的原文
        nested = re.search(r"<refermsg>(.*?)</refermsg>", raw, re.S)
        if nested:
            sub = parse_refermsg(nested.group(1))
            if sub.get("text"):
                return sub["text"]
        body = clean_text(raw)
        return body or "引用的消息"
    body = clean_text(raw)
    if not body:
        label = _REFER_LABEL.get(typ, "")
        return label or ""
    return body


def parse_refermsg(xml: str) -> dict:
    """解析一条 <refermsg>（引用回复里被引用的那条消息）。

    ``content`` 可能被 HTML 转义 **一到两层**：实测“引用一条引用回复”时，
    里面装的是被引用消息的整段 XML，而且是二次转义的（``&amp;lt;msg&amp;gt;``）。
    以前只 ``html.unescape`` 一次，于是 ``raw`` 还是 ``&lt;msg&gt;…``，
    正则取不到 ``<title>``，最终把整段 XML 当正文显示出来（用户报的
    “Alice: <?xml version="1.0"?>…”就是这个）。这里循环解到稳定为止。
    """
    refer = {
        "displayname": xml_tag(xml, "displayname"),
        "fromusr": xml_tag(xml, "fromusr") or xml_tag(xml, "chatusr"),
        "svrid": xml_tag(xml, "svrid"),
        "createtime": xml_tag(xml, "createtime"),
        "type": 0,
        "content": "",
        "text": "",
    }
    try:
        refer["type"] = int(xml_tag(xml, "type") or 0)
    except ValueError:
        refer["type"] = 0
    m = re.search(r"<content>(.*?)</content>", xml, re.S)
    raw = m.group(1) if m else ""
    refer["raw"] = _deep_unescape_xml(raw)
    refer["content"] = clean_text(refer["raw"] if _looks_like_xml(refer["raw"]) else raw)
    refer["text"] = refer_preview(refer)
    if not refer["text"]:
        refer["text"] = xml_tag(xml, "title")
    return refer


def _deep_unescape_xml(text: str) -> str:
    """把被转义一到多层的 XML 解回原文；普通文字原样返回。

    微信“引用一条引用回复”时，``<content>`` 里装的是被引用消息的整段 XML，
    实测可能是 **二次甚至三次转义**（``&amp;lt;?xml…``）。只 unescape 一次
    取不到 ``<title>``，页面就会把整段 XML 当正文显示（用户报的那条）。
    这里只在内容确实以转义后的标签 / XML 声明开头时反复解，普通文字不动。
    """
    value = text or ""
    marker = re.compile(r"&(?:amp;)*(?:lt|#x0*3c|#0*60);", re.I)
    for _ in range(5):
        if not marker.search(value[:300]):
            break
        try:
            nxt = html.unescape(value)
        except Exception:
            break
        if nxt == value:
            break
        value = nxt
    return value


def _iter_record_dataitems(text):
    """按深度遍历 ``<dataitem>``（嵌套转发里的 dataitem 不算外层）。

    以前的 ``re.finditer(r"<dataitem…>(.*?)</dataitem>")`` 是**非贪婪**的：
    外层 dataitem 里套着 ``<recordxml><recordinfo>…<dataitem>…`` 时，会停在内层
    第一个 ``</dataitem>``，把外层切断、内层条目又当成外层条目，于是卡片里出现
    “Alice: Alice: …” 这种重复。这里数标签深度，保证只取最外层。
    """
    depth = 0
    start = None
    attrs = ""
    for m in re.finditer(r"<dataitem\b([^>]*)>|</dataitem\s*>", text, re.S):
        token = m.group(0)
        if token.startswith("</"):
            if depth <= 0:
                continue
            depth -= 1
            if depth == 0 and start is not None:
                yield attrs, text[start:m.start()]
                start = None
            continue
        if depth == 0:
            start = m.end()
            attrs = m.group(1) or ""
        depth += 1


def _looks_like_xml(text: str) -> bool:
    return bool(re.match(r"\s*<(?:\?xml|msg|appmsg|sysmsg)\b", text or "", re.I))


def parse_sysmsg(xml: str) -> dict:
    info = {"kind": "", "content": "", "revoketime": 0, "newmsgid": 0, "replacemsg": ""}
    m = re.search(r'<sysmsg\s+type="([^"]+)"', xml)
    if m:
        info["kind"] = m.group(1)
    info["content"] = xml_tag(xml, "content") or xml_tag(xml, "replacemsg")
    info["replacemsg"] = xml_tag(xml, "replacemsg")
    try:
        info["revoketime"] = int(xml_tag(xml, "revoketime") or 0)
    except ValueError:
        info["revoketime"] = 0
    try:
        info["newmsgid"] = int(xml_tag(xml, "newmsgid") or 0)
    except ValueError:
        info["newmsgid"] = 0
    return info


# --------------------------------------------------------------------------- #
# 系统消息（红包 / 转账 / 群公告…）：微信存的是 HTML 片段，不是纯文本
#    <img src="SystemMessages_HongbaoIcon.png"/>  你领取了xxx的
#    <_wc_custom_link_ color="#FD9931" href="weixin://weixinhongbao/opendetail?...">红包</_wc_custom_link_>
# 以前直接当纯文本转义输出，页面上就会出现一堆 `<...>` 标签；现在：
#   * 文本用 sys_plain_text() 提取（搜索 / 详细信息 / 数据分析都用它，数据不丢）；
#   * HTML 用 sys_message_html() 正常渲染：图标 → emoji，红包链接 → 橙色文字 + 悬停看原链接。
# --------------------------------------------------------------------------- #
SYS_ICON_EMOJI = {
    "HongbaoIcon": "🧧", "Hongbao": "🧧",
    "TransferIcon": "💸", "Transfer": "💸",
    "VideoIcon": "📹", "VoiceIcon": "🎙️", "Voice": "🎙️",
    "FriendIcon": "👤", "GroupIcon": "👥", "CallIcon": "📞",
    "MoneyIcon": "💰", "RedPacket": "🧧",
}


def _sys_icon_html(attrs: str) -> str:
    m = re.search(r'src="?([^"\s>]+)"?', attrs or "", re.I)
    src = m.group(1) if m else ""
    name = ""
    mm = re.search(r"SystemMessages_([A-Za-z0-9_]+?)(?:Icon)?\.(?:png|jpg|gif)", src, re.I)
    if mm:
        name = mm.group(1)
    emoji = SYS_ICON_EMOJI.get(name + "Icon") or SYS_ICON_EMOJI.get(name) or "🔔"
    title = html.escape(src or name or "系统消息", quote=True)
    return f'<span class="syicon" title="{title}">{emoji}</span>'


def _sys_link_html(attrs: str, inner: str) -> str:
    href = html.unescape(xml_attr(attrs, "href") or "")
    color = xml_attr(attrs, "color") or "#FD9931"
    try:
        color = "#" + re.sub(r"[^0-9a-fA-F]", "", color.lstrip("#"))[:6]
    except Exception:
        color = "#FD9931"
    text = sys_plain_text(inner) or href or "链接"
    esc_href = html.escape(href, quote=True)
    if href.lower().startswith(("http://", "https://")):
        return (f'<a class="syslink" style="color:{color}" href="{esc_href}" '
                f'target="_blank" rel="noreferrer">{html.escape(text)}</a>')
    # weixin:// 这类浏览器打不开的：不假装是链接，只染成微信里的颜色 + 悬停看原始地址
    return (f'<span class="syslink" style="color:{color}" data-href="{esc_href}" '
            f'title="{esc_href}">{html.escape(text)}</span>')


def sys_plain_text(raw: str) -> str:
    """系统消息 HTML 片段 → 纯文本（保留可读内容，标签全部去掉）。"""
    s = raw or ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(?:p|div|section|li|tr|h\d)>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]*>", "", s)
    s = html.unescape(s).replace("\u2005", " ").replace("\u200b", "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    lines = [ln.strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()[:800]


def sys_message_html(raw: str) -> str:
    """系统消息 HTML 片段 → 页面里能正常看的 HTML（不乱码、不露出标签）。"""
    s = str(raw or "")
    if not s.strip():
        return ""
    slots = []

    def _slot(m):
        slots.append(m.group(0))
        return f"\x01{len(slots) - 1}\x01"

    # 1) 先把自己要渲染的标签挖出来占位（避免后面剥标签时被吃掉）
    s = re.sub(r"<_wc_custom_link_\b([^>]*)>(.*?)</_wc_custom_link_>", _slot, s, flags=re.S | re.I)
    s = re.sub(r"<a\b([^>]*)>(.*?)</a>", _slot, s, flags=re.S | re.I)
    s = re.sub(r"<img\b([^>]*)/?>", _slot, s, flags=re.I)
    # 2) 其余标签：换行 / 直接剥掉，再反转义 → 转义（保证不会漏标签）
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]*>", "", s)
    s = html.unescape(s).replace("\u2005", " ").replace("\u200b", "")
    s = html.escape(s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()

    def _restore(m):
        tag = slots[int(m.group(1))]
        low = tag[:24].lower()
        if "wc_custom_link" in low:
            inner = re.search(r">(.*?)</_wc_custom_link_>", tag, re.S)
            attrs = re.search(r"<_wc_custom_link_\b([^>]*)>", tag, re.I)
            return _sys_link_html(attrs.group(1) if attrs else "", inner.group(1) if inner else "")
        if low.startswith("<a"):
            attrs = re.search(r"<a\b([^>]*)>", tag, re.I)
            inner = re.search(r">(.*?)</a>", tag, re.S)
            return _sys_link_html(attrs.group(1) if attrs else "",
                                  inner.group(1) if inner else "")
        attrs = re.search(r"<img\b([^>]*)/?>", tag, re.I)
        return _sys_icon_html(attrs.group(1) if attrs else "")

    return re.sub(r"\x01(\d+)\x01", _restore, s)


def human_size(n):
    try:
        n = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


class Message:
    """归一化后的一条消息，供导出/HTML/GUI 使用。"""

    __slots__ = (
        "local_id", "server_id", "local_type", "base_type", "sub_type", "sort_seq",
        "sender_id", "sender", "sender_user", "timestamp", "time_text", "status",
        "text", "kind", "voice_length_ms", "transcript", "voice_file", "revoked",
        "original_text", "raw_sender_hint", "extra",
        # 媒体相关（由 wxmedia.MediaResolver 填充）
        "avatar", "avatar_user", "image_file", "image_full", "video_file", "video_thumb",
        "file_path", "file_name", "sticker_file", "sticker_md5", "sticker_kind",
    )

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}


def _parse_live(body: str):
    """图片 XML 里的 ``<live>``（实况图片 / 动态照片）。

    返回 ``{md5, dur, size, hdsize, still}``；不是实况图片时返回 None。
    平台（iOS / 安卓）微信并没有在 XML 里直接写，只能靠“实况视频的容器格式”
    （.mov → iOS，.mp4 → 安卓）间接判断，拿不到视频时是 unknown，绝不瞎猜。
    """
    m = re.search(r"<live\b[^>]*>(.*?)</live>", body or "", re.S | re.I)
    if not m:
        return None
    seg = m.group(1)

    def _i(tag):
        try:
            return int(xml_tag(seg, tag) or 0)
        except ValueError:
            return 0

    md5 = (xml_tag(seg, "md5") or "").strip().lower()
    hdmd5 = (xml_tag(seg, "hdmd5") or "").strip().lower()
    dur = _i("duration")
    size = _i("size")
    hdsize = _i("hdsize")
    still = _i("stillimagetimems")
    url = next((value for tag in ("hdurl", "url", "cdnurl", "hdfileid", "fileid")
                if (value := xml_tag(seg, tag)).lower().startswith(("https://", "http://"))), "")
    if not (md5 or hdmd5 or dur or size or hdsize or url):
        return None
    return {"md5": md5, "hdmd5": hdmd5, "dur": dur, "size": size,
            "hdsize": hdsize, "still": still, "plat": "unknown",
            **({"url": url} if url else {})}


def _parse_card(body: str, nickname: str = "") -> dict:
    """名片消息（local_type 42 / 66）的字段。微信把属性全写在 ``<msg ...>`` 上。"""
    def attr(name):
        return xml_attr(body, name) or xml_tag(body, name)

    def num(name):
        try:
            return int(attr(name) or 0)
        except (TypeError, ValueError):
            return 0

    card = {
        "nickname": nickname or attr("nickname"),
        "alias": attr("alias"),
        "username": attr("username"),
        "province": attr("province"),
        "city": attr("city"),
        "sign": attr("sign"),
        "sex": num("sex"),
        "bigheadimgurl": attr("bigheadimgurl"),
        "smallheadimgurl": attr("smallheadimgurl"),
    }
    return {k: v for k, v in card.items() if v not in (None, "", 0)}


def render_message(row, sender_resolver=None, transcript_enabled=True) -> Message:
    """把 Msg_ 表一行渲染成 Message。row 需含定义列。"""
    (local_id, server_id, local_type, sort_seq, real_sender_id, create_time,
     status, content, packed) = (
        row["local_id"], row["server_id"], row["local_type"], row["sort_seq"],
        row["real_sender_id"], row["create_time"], row["status"],
        row["message_content"], row.get("packed_info_data"),
    )
    base = int(local_type) & 0xFFFFFFFF if isinstance(local_type, int) else int(local_type)
    sub = int(local_type) >> 32 if isinstance(local_type, int) else 0
    raw = zdec(content)

    m = Message(
        local_id=local_id, server_id=server_id, local_type=local_type, base_type=base,
        sub_type=sub, sort_seq=sort_seq, sender_id=real_sender_id,
        timestamp=int(create_time or 0), time_text=fmt_time(create_time), status=status,
        text="", kind="other", voice_length_ms=0, transcript="", voice_file="",
        revoked=False, original_text="", raw_sender_hint="", extra={},
        sender="", sender_user="", avatar="", avatar_user="",
        image_file="", image_full="", video_file="", video_thumb="", file_path="", file_name="",
        sticker_file="", sticker_md5="", sticker_kind="",
    )

    # 群聊内容前缀里的发送者，比 real_sender_id 更可靠（real_sender_id 指向 Name2Id）
    hint, body = strip_group_prefix(raw)
    m.raw_sender_hint = hint

    if base == 1:
        m.kind = "text"
        m.text = body
    elif base == 34:
        m.kind = "voice"
        v = parse_voicemsg(body)
        m.voice_length_ms = v["voicelength"]
        m.extra = {"voice_ms_raw": v["raw_voicelength"]}
        secs = (v["voicelength"] or 0) / 1000.0
        m.text = f"[语音 {secs:.1f}\"]" if secs else "[语音]"
        if transcript_enabled:
            m.transcript = voice_transcript(packed)
        # 语音回复：微信把被引用的消息放在 <extcommoninfo><refermsg> 里（只有 svrid）
        ref = re.search(r"<refermsg>(.*?)</refermsg>", body, re.S)
        if ref:
            r = parse_refermsg(ref.group(1))
            r["type"] = r.get("type") or 0
            v["refer"] = r
        m.extra = v
    elif base == 3:
        m.kind = "image"
        md5 = xml_attr(body, "md5")
        def _int_attr(name):
            try:
                return int(xml_attr(body, name, "0") or 0)
            except ValueError:
                return 0
        m.extra = {
            "md5": md5,
            "length": _int_attr("length"),
            "hdlength": _int_attr("hdlength"),
            # 微信 4.x 后来把图片存成 HEVC（wxgf）：hevc_mid_size 是磁盘上那份明文的
            # 字节数，length 是它转回 JPEG 后的字节数 → 找本地缓存文件时当指纹用
            "hevc_mid_size": _int_attr("hevc_mid_size"),
            "cdnthumblength": _int_attr("cdnthumblength"),
            "cdnthumbwidth": _int_attr("cdnthumbwidth"),
            "cdnthumbheight": _int_attr("cdnthumbheight"),
            "originsourcemd5": xml_attr(body, "originsourcemd5"),
        }
        # 实况图片（iPhone / 安卓的“动态照片”）：<live><duration><md5><hdsize>…
        # duration=视频毫秒数、md5=实况视频的 md5；非实况图片这几项都是 0 / 空。
        live = _parse_live(body)
        if live:
            m.extra["live"] = live
        m.text = "[图片]" + ("（实况）" if live else "")
    elif base == 43:
        m.kind = "video"
        play = int(xml_attr(body, "playlength", "0") or 0)
        m.extra = {
            "playlength": play,
            "length": int(xml_attr(body, "length", "0") or 0),
            "md5": xml_attr(body, "md5"),
            "newmd5": xml_attr(body, "newmd5"),
            "rawmd5": xml_attr(body, "rawmd5"),
        }
        m.text = f"[视频 {play}\"]" if play else "[视频]"
    elif base == 47:
        m.kind = "sticker"
        # 自定义表情 / 表情包：XML 里有 md5（磁盘缓存文件名）和 cdnurl。
        # 真正的图片由 wxmedia 从 business/emoticon/Persist 里解密导出。
        md5 = (xml_attr(body, "md5") or xml_attr(body, "androidmd5")
               or xml_attr(body, "externmd5") or xml_attr(body, "s60v3md5"))
        m.sticker_md5 = md5
        try:
            stype = int(xml_attr(body, "type", "0") or 0)
        except ValueError:
            stype = 0
        m.extra = {
            "md5": md5,
            "type": stype,
            "len": int(xml_attr(body, "len", "0") or 0),
            "productid": xml_attr(body, "productid"),
            "thumburl": xml_attr(body, "thumburl"),
            "cdnurl": xml_attr(body, "cdnurl"),
            "externurl": xml_attr(body, "externurl"),
            "aeskey": xml_attr(body, "aeskey"),
        }
        m.sticker_kind = "gif" if stype in (2, 3) else "png"
        m.text = "[表情]"
    elif base == 48:
        m.kind = "location"
        name = xml_attr(body, "poiname") or xml_attr(body, "label")
        x, y = xml_attr(body, "x"), xml_attr(body, "y")
        m.text = f"[位置] {name}" + (f" ({x},{y})" if x and y else "")
    elif base == 50:
        m.kind = "voip"
        msg = xml_tag(body, "msg")
        dur = xml_tag(body, "duration")
        m.text = "[语音通话] " + (msg or "") + (f" {dur}s" if dur and dur != "0" else "")
    elif base == 42:
        m.kind = "card"
        nick = xml_attr(body, "nickname") or xml_tag(body, "nickname")
        alias = xml_attr(body, "alias")
        m.text = f"[名片] {nick}" + (f" ({alias})" if alias else "")
        m.extra = {"card": _parse_card(body, nick)}
    elif base == 66:
        m.kind = "card"
        nick = xml_attr(body, "nickname") or xml_tag(body, "nickname")
        m.text = f"[企业微信名片] {nick}"
        m.extra = {"card": _parse_card(body, nick)}
    elif base == 35:
        m.kind = "mail"
        subj = xml_tag(body, "subject")
        sender = xml_tag(body, "sender")
        m.text = f"[QQ邮箱] {subj}" + (f" — {sender}" if sender else "")
    elif base == 49:
        a = parse_appmsg(body)
        m.kind = "app"
        if a["type"] in (19, 40):
            # 合并转发的聊天记录：正文在 <recorditem>（或 <recordxml>）里
            raw_rec = xml_raw_tag(body, "recorditem") or xml_raw_tag(body, "recordxml")
            rec = parse_recordinfo(raw_rec)
            if rec:
                a["record"] = rec
        m.extra = a
        label = APPMSG_LABEL.get(a["type"], "链接")
        title = a["title"] or a["des"]
        refer = a.get("refer")
        if a["type"] == 2001:
            m.text = "[微信红包]"
        elif refer and a["type"] == 57:
            # 引用回复的纯文本：正文←谁: 原文（不再用“[引用回复] …\n ↳ 引用 …”）
            q = (refer.get("text") or "").strip().replace("\n", " ")
            if len(q) > 500:
                q = q[:500] + "…"
            who = refer.get("displayname") or ""
            m.text = f"{title}←{who + ': ' if who else ''}{q}".strip()
        else:
            parts = [f"[{label}]", title]
            if a["type"] == 6 or a["type"] == 74:
                if a["fileext"]:
                    parts.append(f"({a['fileext']}, {human_size(a['totallen'])})")
            elif (a["des"] and a["des"] != title and not a.get("record")
                  and a["type"] not in (57, 62, 2000, 2001)):
                parts.append(f"— {a['des']}")
            if refer:
                q = (refer.get("text") or "").strip().replace("\n", " ")
                if len(q) > 200:
                    q = q[:200] + "…"
                who = refer.get("displayname") or ""
                parts.append(f"←{who + ': ' if who else ''}{q}")
            if a.get("record"):
                for item in (a["record"].get("items") or [])[:30]:
                    if isinstance(item, dict):
                        if item.get("rec"):
                            parts.append(f"\n  {item.get('n') or ''}: "
                                         f"[{(item['rec'].get('title') or '转发的聊天记录')}]")
                            continue
                        who = item.get("n") or ""
                        what = item.get("x") or ""
                    else:
                        who = (item[0] if len(item) > 0 else "") or ""
                        what = (item[2] if len(item) > 2 else "") or ""
                    parts.append(f"\n  {who + ': ' if who else ''}{what}")
            m.text = " ".join(x for x in parts if x)
    elif base == 10000:
        m.kind = "system"
        s = parse_sysmsg(body)
        if s["kind"] == "revokemsg":
            m.kind = "revoked"
            m.revoked = True
            m.original_text = ""
            cont = s["content"] or s["replacemsg"] or "撤回了一条消息"
            m.text = f"[撤回] {cont}"
            m.extra = s
        elif s["content"] or s["replacemsg"]:
            # 标准 <sysmsg><content>… 形态
            m.text = s["content"] or s["replacemsg"]
            m.extra = dict(s, sys_html="")
        else:
            # 4.1.x 里很多系统消息其实是 **一段 HTML 片段**，例如抢红包：
            #   <img src="SystemMessages_HongbaoIcon.png"/> 你领取了xxx的
            #   <_wc_custom_link_ color="#FD9931" href="weixin://…">红包</_wc_custom_link_>
            # 以前直接把原文当文本 escape 出来，页面上就会看到一串标签。
            # 现在：文本用 sys_plain_text() 提取（数据不丢），HTML 交给 sys_message_html()。
            m.text = sys_plain_text(body)
            m.extra = dict(s, sys_html=body)
    elif base == 11000:
        # 微信里这类消息本地没有可读正文，客户端原文固定是这句英文。
        # 保留成一条普通消息行（有 id / data-sid），页面里仍然可以跳转。
        m.kind = "other"
        m.text = "[Unsupported message. View on your phone.]"
        m.extra = {"unsupported": True, "raw_type": base}
    else:
        m.kind = "other"
        m.text = f"[类型 {base}] " + (body[:300] if body else "")

    if sender_resolver:
        m.sender = sender_resolver(real_sender_id, hint, m)
    else:
        m.sender = hint or ""
    if m.kind == "app" and m.extra.get("type") == 2001:
        wish = _red_packet_title(m, m.extra.get("hb") or {})
        if wish:
            m.text += " " + wish
    return m


def fmt_time(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


# 网页里“发送时间”的默认格式：23:57:34 2026-07-08 Wed（用户选定的默认值，带星期）。
# 另一套常见写法：2026-07-08 23:57:34（%Y-%m-%d %H:%M:%S）。
# 都是 strftime 编码，用户也可以在页面设置里自己写（例如 %m/%d %H:%M）。
# 注意：%a / %A 由我们自己替换成英文缩写/全称，不受 Windows 系统语言影响。
DEFAULT_TIME_FORMAT = "%H:%M:%S %Y-%m-%d %a"
TIME_FORMAT_PRESETS = (
    ("%H:%M:%S %Y-%m-%d %a", "23:57:34 2026-07-08 Wed"),
    ("%H:%M:%S %Y-%m-%d", "12:44:57 2026-05-28"),
    ("%Y-%m-%d %H:%M:%S", "2026-05-28 12:44:57"),
    ("%m-%d %H:%M", "05-28 12:44"),
    ("%H:%M", "12:44"),
)
WEEKDAY_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAY_EN_FULL = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                   "Saturday", "Sunday")


def time_format(cfg=None):
    """当前配置里的发送时间格式（strftime 编码）。"""
    try:
        data = cfg if isinstance(cfg, dict) else load_config()
    except Exception:
        data = {}
    pat = str((data or {}).get("html_time_format") or DEFAULT_TIME_FORMAT)
    return pat or DEFAULT_TIME_FORMAT


def _strftime_stamp(dt, pattern):
    """strftime，但 %a / %A 固定输出英文（Wed / Wednesday），规避系统语言差异。"""
    pat = pattern or DEFAULT_TIME_FORMAT
    values = []

    def repl(m):
        token = m.group(0)
        if token == "%%":
            return "%%"
        if token == "%a":
            values.append(WEEKDAY_EN[dt.weekday()])
        else:
            values.append(WEEKDAY_EN_FULL[dt.weekday()])
        return "\x01%d\x01" % (len(values) - 1)

    pat2 = re.sub(r"%%|%[aA]", repl, pat)
    out = dt.strftime(pat2)
    for i, value in enumerate(values):
        out = out.replace("\x01%d\x01" % i, value)
    return out


def fmt_stamp(ts, pattern=None):
    """按配置的时间格式渲染一条消息的发送时间。

    编码写错 / 空值时退回 DEFAULT_TIME_FORMAT，绝不抛异常（导出不中断）。
    """
    pat = pattern or time_format()
    try:
        dt = datetime.datetime.fromtimestamp(int(ts))
    except Exception:
        return str(ts)
    for candidate in (pat, DEFAULT_TIME_FORMAT):
        try:
            return _strftime_stamp(dt, candidate)
        except Exception:
            continue
    return str(ts)


# --------------------------------------------------------------------------- #
# 数据仓库
# --------------------------------------------------------------------------- #
class Store:
    """封装一个账号下的所有库：会话、联系人、消息、语音。"""

    def __init__(self, data_root=DEFAULT_DATA_ROOT, key=None, account=None, logger=None, key_file=None):
        check_runtime()
        self.log = logger or Logger()
        self.data_root = data_root
        self.master_key = key if isinstance(key, bytes) else read_key(key_file, key)
        self.accounts = discover_accounts(data_root)
        if not self.accounts:
            raise RuntimeError(f"在 {data_root} 下没找到任何微信账号目录（需要 */db_storage/session/session.db）。")
        self.account = self._pick(account)
        self.db_storage = self.account.db_storage
        self.wxid = self.account.wxid
        # 4.x 的账号目录名带后缀（wxid_xxx_f265），但 Name2Id / contact 里存的是
        # 去掉后缀的 wxid。两种都要认成「自己」，否则自己发的消息会显示在左边。
        self.self_ids = {self.wxid}
        m = re.match(r"^(wxid_[0-9A-Za-z]+)_([0-9a-fA-F]{4})$", self.wxid)
        if m:
            self.self_ids.add(m.group(1))
        self._conns = {}
        self._contacts = None
        self._sessions = None
        self.log.info(f"账号 {self.wxid} · 数据库目录 {self.db_storage}")

    def _pick(self, account):
        if not account:
            return self.accounts[0]
        for a in self.accounts:
            if account in (a.wxid, a.root, a.db_storage):
                return a
        # 允许传账号目录名或完整路径
        for a in self.accounts:
            if os.path.normcase(a.root).startswith(os.path.normcase(str(account))):
                return a
        raise RuntimeError(f"找不到账号 {account}，可选：{[a.wxid for a in self.accounts]}")

    # --- 连接管理 ---
    def rel(self, *parts):
        return os.path.join(self.db_storage, *parts)

    @property
    def account_root(self):
        """账号根目录（db_storage 的上一级，msg/ 在里面）。"""
        return os.path.dirname(os.path.abspath(self.db_storage))

    def db(self, rel_path):
        key = os.path.normcase(rel_path)
        if key not in self._conns:
            self._conns[key] = open_db(rel_path, self.master_key, readonly=True)
        return self._conns[key]

    def close(self):
        for c in self._conns.values():
            try:
                c.close()
            except Exception:
                pass
        self._conns.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --- 会话 / 联系人 ---
    @property
    def sessions(self):
        if self._sessions is None:
            conn = self.db(self.rel("session", "session.db"))
            rows = conn.execute(
                "SELECT username, type, unread_count, summary, last_timestamp, sort_timestamp, "
                "last_msg_type, last_msg_sender FROM SessionTable ORDER BY sort_timestamp DESC"
            ).fetchall()
            out = []
            for (u, typ, unread, summary, last_ts, sort_ts, last_type, last_sender) in rows:
                if not u:
                    continue
                out.append({
                    "username": u,
                    "type": typ,
                    "unread": unread,
                    "summary": (zdec(summary) or "").replace("\n", " ")[:160],
                    "last_timestamp": last_ts or 0,
                    "sort_timestamp": sort_ts or 0,
                    "last_msg_type": last_type,
                    "last_msg_sender": last_sender,
                })
            self._sessions = out
        return self._sessions

    @property
    def contacts(self):
        if self._contacts is None:
            table = {}
            try:
                conn = self.db(self.rel("contact", "contact.db"))
                for (u, remark, nick, alias) in conn.execute(
                    "SELECT username, remark, nick_name, alias FROM contact"
                ):
                    if u:
                        table[u] = remark or nick or alias or u
                # 陌生人/企业微信也补上
                try:
                    for (u, remark, nick, alias) in conn.execute(
                        "SELECT username, remark, nick_name, alias FROM stranger"
                    ):
                        if u and u not in table:
                            table[u] = remark or nick or alias or u
                except Exception:
                    pass
            except Exception as exc:
                self.log.warn(f"读取联系人失败（不影响导出）：{exc}")
            for me in self.self_ids:
                table[me] = "我"
            self._contacts = table
        return self._contacts

    def is_self(self, username):
        return username in self.self_ids

    def display_name(self, username):
        if not username:
            return ""
        if self.is_self(username):
            return "我"
        return self.contacts.get(username) or username

    def session_name(self, username):
        """会话显示名：联系人名，群聊加 (n) 后缀信息暂不处理。"""
        if username in ("filehelper",):
            return "文件传输助手"
        if username == "weixin":
            return "微信团队"
        if username.endswith("@chatroom"):
            return self.display_name(username)
        return self.display_name(username)

    def is_group(self, username):
        return username.endswith("@chatroom")

    # --- 消息库 ---
    def message_dbs(self, include_biz=True):
        mdir = self.rel("message")
        if not os.path.isdir(mdir):
            return []
        pattern = r"(message|biz_message)_\d+\.db" if include_biz else r"message_\d+\.db"
        out = []
        for f in sorted(os.listdir(mdir)):
            if f.endswith(".db") and re.fullmatch(pattern, f):
                out.append(os.path.join(mdir, f))
        return out

    def media_dbs(self):
        mdir = self.rel("message")
        if not os.path.isdir(mdir):
            return []
        return [os.path.join(mdir, f) for f in sorted(os.listdir(mdir))
                if re.fullmatch(r"(media|biz_media)_\d+\.db", f)]

    def tables_per_db(self):
        """{(db_path): set(Msg_ 表名)}"""
        result = {}
        for path in self.message_dbs():
            try:
                conn = self.db(path)
                names = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'"
                )}
            except Exception as exc:
                self.log.warn(f"读取 {os.path.basename(path)} 失败：{exc}")
                names = set()
            result[path] = names
        return result

    def table_locations(self, username, tables=None):
        """返回 [(db_path, table), ...] —— **同一会话可能被分片在多个 message_N.db 里**。

        微信 4.x 会按时间把同一个 ``Msg_<md5>`` 表拆到不同的 message_N.db
        （实测本机同一会话同时在 message_1 / message_0 / message_2 里），
        老代码只取第一个命中的库，于是**更早的消息全都导不出来**（用户报的
        “最早时间不对/只导出从某天起”就是这个）。所以这里要返回全部。
        """
        tname = msg_table_name(username)
        tables = tables if tables is not None else self.tables_per_db()
        return [(path, tname) for path, names in tables.items() if tname in names]

    def table_location(self, username, tables=None):
        """返回第一个分片的 (db_path, table) 或 (None, None)（兼容旧调用）。"""
        locs = self.table_locations(username, tables)
        return locs[0] if locs else (None, None)

    # 消息行里用到的列（顺序固定）
    MSG_COLS = ("local_id", "server_id", "local_type", "sort_seq", "real_sender_id",
                "create_time", "status", "message_content", "packed_info_data")

    def shard_sql(self, tname, since=None, until=None):
        """拼一个分片的查询，按时间正序。"""
        where, params = [], []
        if since:
            where.append("create_time >= ?")
            params.append(int(since))
        if until:
            where.append("create_time <= ?")
            params.append(int(until))
        sql = ('SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, '
               'status, message_content, packed_info_data FROM "%s"' % tname)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY create_time ASC, sort_seq ASC, local_id ASC"
        return sql, params

    def sender_resolver(self, conn):
        mapping = {}
        try:
            for rid, user in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                mapping[rid] = user
        except Exception:
            pass

        def resolve(real_sender_id, hint, msg):
            user = hint or mapping.get(real_sender_id, "")
            if msg is not None:
                msg.sender_user = user or ""
            if not user:
                return ""
            return self.display_name(user)

        return resolve

    def read_messages(self, username, since=None, until=None, transcript=True,
                      need_voice=False, tables=None):
        """读某会话的消息（按时间正序，已自动合并所有分片）。

        兼容旧接口（一次性返回 list）。会话很大（十几万条）时请用
        ``iter_messages``，它边读边给，不会把整表塞进内存。
        """
        return list(self.iter_messages(username, since=since, until=until,
                                       transcript=transcript, tables=tables))

    def message_sql(self, username, since=None, until=None, tables=None):
        """返回第一个分片的 (conn, sql, params)（兼容旧调用；导出请用 iter_messages）。"""
        locs = self.table_locations(username, tables)
        if not locs:
            return None, None, None
        path, tname = locs[0]
        sql, params = self.shard_sql(tname, since, until)
        return self.db(path), sql, params

    def _row_message(self, conn, resolver, values, transcript):
        row = dict(zip(self.MSG_COLS, values))
        return render_message(row, resolver, transcript_enabled=transcript)

    def _shard_stream(self, path, tname, since, until, transcript, batch, order):
        """单个分片按时间正序流式产出 ((排序键), Message)。"""
        conn = self.db(path)
        sql, params = self.shard_sql(tname, since, until)
        resolver = self.sender_resolver(conn)
        cur = conn.execute(sql, params)
        try:
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    break
                for values in rows:
                    m = self._row_message(conn, resolver, values, transcript)
                    yield ((m.timestamp or 0), (m.sort_seq or 0), (m.local_id or 0), order), m
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def iter_messages(self, username, since=None, until=None, transcript=True,
                      tables=None, batch=500):
        """流式读消息（按时间正序，**合并该会话的所有分片库**）。

        逐批读取各分片并归并，不预加载消息正文。
        """
        import heapq

        locs = self.table_locations(username, tables)
        if not locs:
            return
        streams = [self._shard_stream(path, tname, since, until, transcript, batch, i)
                   for i, (path, tname) in enumerate(locs)]
        if len(streams) == 1:
            for _key, m in streams[0]:
                yield m
            return
        # 多分片：按 (create_time, sort_seq, local_id, 分片序号) 归并排序
        seen = set()
        for _key, m in heapq.merge(*streams, key=lambda x: x[0]):
            # 分片之间有可能存在迁移时留下的重复行，按 (server_id, 大类, 时间) 去重一次
            if m.server_id:
                dedup = (m.server_id, m.base_type, m.timestamp)
                if dedup in seen:
                    continue
                seen.add(dedup)
            yield m

    def count_messages(self, usernames, tables=None):
        """批量统计每个会话的消息条数（GUI 列表用；**含所有分片**）。"""
        tables = tables if tables is not None else self.tables_per_db()
        counts = {}
        for u in usernames:
            counts[u] = self.count_messages_for(u, tables=tables)
        return counts

    def count_messages_for(self, username, since=None, until=None, include_system=True,
                           tables=None):
        """统计单个会话的条数（合并所有分片）。出错返回 -1。"""
        locs = self.table_locations(username, tables)
        if not locs:
            return 0
        total = 0
        for path, tname in locs:
            where, params = [], []
            if since:
                where.append("create_time >= ?")
                params.append(int(since))
            if until:
                where.append("create_time <= ?")
                params.append(int(until))
            if not include_system:
                where.append("COALESCE(local_type,0) <> 10000")
            sql = f'SELECT count(*) FROM "{tname}"'
            if where:
                sql += " WHERE " + " AND ".join(where)
            try:
                total += self.db(path).execute(sql, params).fetchone()[0]
            except Exception:
                return -1
        return total

    # --- 语音 ---
    def voice_index(self, username):
        """返回 {svr_id: (db, rowid), local_id: (db, rowid)}（只查元数据，不取 blob）。

        注意：同一会话的语音可能分散在多个 media_N.db 里，所以索引必须带库名。
        """
        idx = {"svr": {}, "local": {}, "dbs": []}
        for media_path in self.media_dbs():
            try:
                conn = self.db(media_path)
                row = conn.execute(
                    "SELECT rowid FROM Name2Id WHERE user_name = ?", (username,)
                ).fetchone()
                if not row:
                    continue
                conv_id = row[0]
                rows = conn.execute(
                    "SELECT rowid, svr_id, local_id FROM VoiceInfo WHERE chat_name_id = ?", (conv_id,)
                ).fetchall()
                if rows:
                    if media_path not in idx["dbs"]:
                        idx["dbs"].append(media_path)
                    for rid, svr_id, local_id in rows:
                        if svr_id:
                            idx["svr"][svr_id] = (media_path, rid)
                        if local_id:
                            idx["local"][local_id] = (media_path, rid)
            except Exception as exc:
                self.log.warn(f"读取语音库 {os.path.basename(media_path)} 失败：{exc}")
        return idx

    def voice_blob(self, db_path, rowid):
        conn = self.db(db_path)
        row = conn.execute("SELECT voice_data FROM VoiceInfo WHERE rowid = ?", (rowid,)).fetchone()
        return row[0] if row else None


# --------------------------------------------------------------------------- #
# 语音解码（SILK -> WAV / MP3）
# --------------------------------------------------------------------------- #
def decode_silk_to_wav(silk_bytes: bytes, wav_path: str, rate=24000):
    """pilk 解 SILK 得到 24k 单声道 16bit PCM，然后自己写 WAV（不依赖 ffmpeg）。"""
    if pilk is None:
        raise RuntimeError("缺少 pilk（lib/pilk），无法解码 SILK 语音")
    if not silk_bytes:
        raise ValueError("语音数据为空")
    if not silk_bytes.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        raise ValueError(f"不是 SILK_V3 数据（头部 {silk_bytes[:8]!r}）")
    tmp = tempfile.mkdtemp(prefix="wrg_silk_")
    try:
        silk = os.path.join(tmp, "v.silk")
        pcm = os.path.join(tmp, "v.pcm")
        with open(silk, "wb") as f:
            f.write(silk_bytes)
        pilk.decode(silk, pcm, pcm_rate=rate)
        with open(pcm, "rb") as f:
            raw = f.read()
        if not raw or len(raw) % 2:
            raise ValueError(f"解码出的 PCM 不合法（{len(raw)} 字节）")
        with wave.open(wav_path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(raw)
        return len(raw) / float(rate * 2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_ffmpeg():
    if getattr(sys, "frozen", False):
        bundled = os.path.join(sys._MEIPASS, "ffmpeg.exe")
        if os.path.isfile(bundled):
            return bundled
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    return None


def wav_to_mp3(wav_path, mp3_path, ffmpeg=None):
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("没找到 ffmpeg，无法转 MP3（可在设置里改用 WAV）")
    subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-y", "-i", wav_path,
         "-codec:a", "libmp3lame", "-q:a", "4", "-f", "mp3", mp3_path],
        check=True, capture_output=True,
    )
    return os.path.getsize(mp3_path)

# --------------------------------------------------------------------------- #
# HTML 导出（微信原生风格 + 按天拆分 + 引用跳转 + 表情渲染）
#
# 设计：
#   * 每个会话一个文件夹，文件夹里 index.html 是「日期主界面」，
#     每天的聊天记录是 20261105.html 这样的独立文件 ⇒ 跳转就是打开文件，极快；
#   * 页面仍然是「数据驱动 + 滚到底再渲染」（window.WX_DATA + IntersectionObserver）；
#   * 引用消息可点击：同一天直接滚过去，不同天就跳到对应日期的 html 并定位；
#   * 微信表情 token（[Wilt] 之类）映射成 Unicode，真表情包用 media/emojis 里的图；
#     左上角齿轮可随时开关。
# --------------------------------------------------------------------------- #
CSS = r"""
:root{
  --bg:#FBFBFB; --bubble-self:#B9F2B1; --bubble-other:#F0F0F2;
  --line:#E9E9E9; --fg:#1A1A1A; --dim:#9A9A9A; --link:#576B95; --warn:#C87F1A;
  --maxw:880px; --bubble-max:68%; --bubble-px:598px; --radius:12px;
  --hl:#EDF7E8; --hb-unopened:#FA9D3B; --hb-opened:#FDCE9D;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
/* 关掉浏览器的 scroll anchoring：往上插入旧消息时我们自己补偿滚动位置，
   两边同时调整会让跳转目标“跳过去又跑偏”。 */
html,body{overflow-anchor:none}
img,a{-webkit-user-drag:none}
body{background:var(--bg);color:var(--fg);
 font:15px/1.55 -apple-system,"Segoe UI","Microsoft YaHei","PingFang SC",system-ui,sans-serif;
 -webkit-font-smoothing:antialiased}
a{color:var(--link);text-decoration:none}
header{position:sticky;top:0;z-index:9;background:rgba(251,251,251,.97);
 border-bottom:1px solid var(--line);padding:10px 18px 12px}
.hrow{display:flex;align-items:center;gap:10px;min-width:0}
.htitle{min-width:0;flex:1}
header h1{margin:0;font-size:16px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
header .sub{color:var(--dim);font-size:12px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gear{flex:0 0 auto;width:32px;height:32px;border-radius:9px;border:1px solid var(--line);
 background:#fff;color:#666;font-size:17px;line-height:1;cursor:pointer;padding:0}
.gear:hover{color:#07C160;border-color:#07C160}
.tools{display:flex;gap:8px;margin-top:9px;flex-wrap:wrap;align-items:center}
.tools input{flex:1 1 220px;min-width:140px;border:1px solid var(--line);background:#fff;
 border-radius:16px;padding:7px 14px;font-size:13px;outline:none}
.tools input:focus{border-color:#07C160}
/* 搜索框：只要四五个字宽，日期跳转和它同一行；叉在输入框内部最右边 */
#q{flex:0 0 auto;width:118px;min-width:118px;padding-right:24px;border-radius:14px}
.qwrap{position:relative;display:inline-flex;align-items:center;flex:0 0 auto}
.qwrap .qclear{position:absolute;right:2px;top:50%;transform:translateY(-50%);width:22px;
 height:22px;line-height:20px;border:0;border-radius:50%;background:transparent;color:#9A9A9A;
 font-size:15px;cursor:pointer;padding:0}
.qwrap .qclear:hover{background:#F0F0F0;color:#444}
.tools input[type=date]{flex:0 0 auto;width:140px;border-radius:8px;padding:6px 8px}
.tools input[type=datetime-local]{flex:0 0 auto;width:186px;border-radius:8px}
.tools select{border:1px solid var(--line);background:#fff;border-radius:8px;padding:7px 8px;
 font-size:13px;max-width:210px;outline:none}
.btn{display:inline-block;background:#fff;border:1px solid var(--line);color:var(--fg);
 border-radius:16px;padding:6px 14px;font-size:13px;cursor:pointer;white-space:nowrap}
.btn:hover{border-color:#07C160;color:#07C160}
.btn:disabled{color:#BBB;border-color:var(--line);cursor:default}
.btn.on{border-color:#07C160;color:#07C160;background:#F2FBF5}
main{max-width:var(--maxw);margin:0 auto;padding:6px 14px 80px}
/* ---------- 头像 ---------- */
.ava{width:38px;height:38px;border-radius:5px;flex:0 0 38px;object-fit:cover;background:#DCDCDC;
 display:flex;align-items:center;justify-content:center;color:#fff;font-size:15px;font-weight:600;
 overflow:hidden;user-select:none}
/* ---------- 聊天区 ---------- */
.day{text-align:center;color:#B2B2B2;font-size:12px;margin:18px 0 10px}
.row{display:flex;gap:9px;margin:8px 0;align-items:flex-start;scroll-margin-top:120px;
 transition:background-color .24s ease}
.row.me{flex-direction:row-reverse}
/* 跳转高亮：浅色、直接铺满整行，不要圆角 */
.row.hl{background:var(--hl);border-radius:0}
.body{max-width:var(--bubble-max);min-width:0;display:flex;flex-direction:column;align-items:flex-start}
.row.me .body{align-items:flex-end}
.who{font-size:11.5px;color:#A5A5A5;margin:0 3px 3px;max-width:100%;
 overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 群聊里每条消息都带发送人（切换视角时要用），但“自己的”那条不显示名字 */
.row.me .who{display:none}
.mt{font-size:11px;color:#B4B4B4;margin:0 3px 3px;white-space:nowrap;font-variant-numeric:tabular-nums}
body.tm-gap .mt.gh{display:none}
body.tm-gap .st.gh{display:none}
.bubble{position:relative;background:var(--bubble-other);
 border-radius:var(--radius);padding:9px 12px;
 font-size:15px;line-height:1.5;word-break:break-word;white-space:pre-wrap;
 max-width:100%}
.row.me .bubble{background:var(--bubble-self)}
.bubble a{text-decoration:underline}
/* 图片不套气泡。长图（例如 720×1606）以前只被 max-height 卡住高度、宽度仍是
   max-width 的 236px，浏览器会把图片拉伸填满 236×320 的盒子 → 看起来被压扁。
   这里用 width:auto + height:auto 让浏览器按**原始宽高比**收缩到上限以内，
   object-fit:contain 再兜一层底（即使哪天又写了固定宽高也不会变形）。 */
.pic{display:block;width:auto;height:auto;max-width:236px;max-height:320px;
 object-fit:contain;border-radius:6px;cursor:zoom-in;
 box-shadow:0 0 0 1px rgba(0,0,0,.05);background:#EEE}
.video{display:block;max-width:340px;border-radius:6px;background:#000}
.foot{font-size:12px;color:#B0B0B0;margin-top:4px}
/* 卡片（链接 / 文件 / 小程序） */
.card{background:#fff;border-radius:8px;padding:10px 12px;max-width:300px;
 box-shadow:0 0 0 1px rgba(0,0,0,.035)}
.card.wide{max-width:420px}
.card .t{font-size:14px;color:#111;line-height:1.45;max-height:4.4em;overflow:hidden}
.card .rt{font-size:15px;color:#111;line-height:1.5;white-space:pre-wrap;word-break:break-word}
.card .d{font-size:12.5px;color:#9A9A9A;margin-top:5px;overflow:hidden;
 display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.card .tag{font-size:11px;color:#B2B2B2;margin-top:7px;border-top:1px solid #F1F1F1;padding-top:6px}
.card .dl{font-size:12.5px;color:var(--link);margin-top:6px;display:inline-block}
/* 微信红包卡片：不套气泡，圆角跟气泡同步；背景图半透明铺底，没有图时用橙色 */
.hb{position:relative;display:block;width:264px;max-width:100%;min-height:78px;
 border-radius:var(--radius);padding:11px 13px 9px;overflow:hidden;
 background:var(--hb-unopened,#FA9D3B);color:#fff;
 box-shadow:0 1px 2px rgba(0,0,0,.10)}
.hb.open{background:var(--hb-opened,#FDCE9D)}
.hb .hbbg{position:absolute;inset:0;background-size:cover;background-position:center;
 opacity:.42;pointer-events:none}
.hb .hbrow{position:relative;z-index:1;display:flex;align-items:center;gap:9px;
 min-height:34px}
.hb .hbi{flex:0 0 auto;font-size:30px;line-height:1}
.hb .hbt{font-size:14.5px;font-weight:600;line-height:1.35;word-break:break-word;
 text-shadow:0 1px 2px rgba(0,0,0,.12)}
.hb .hbf{position:relative;z-index:1;margin-top:8px;font-size:10.5px;opacity:.92;
 letter-spacing:.5px}
/* 名片卡片：和红包/转发一样是独立卡片，不套气泡；圆角跟气泡同步 */
.namecard{display:flex;align-items:center;gap:10px;background:#fff;border-radius:var(--radius);
 padding:11px 12px;max-width:310px;box-shadow:0 0 0 1px rgba(0,0,0,.04)}
.namecard .nc-a{flex:0 0 auto;width:42px;height:42px;border-radius:6px;object-fit:cover;
 background:#DCDCDC;display:flex;align-items:center;justify-content:center;color:#fff;
 font-size:17px;font-weight:600;overflow:hidden}
.namecard .nc-main{min-width:0;flex:1}
.namecard .nc-n{font-size:14.5px;font-weight:600;color:#111;line-height:1.35;
 overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.namecard .nc-m{font-size:11.5px;color:#9A9A9A;margin-top:3px;overflow:hidden;
 text-overflow:ellipsis;white-space:nowrap}
.namecard .nc-tag{flex:0 0 auto;font-size:10.5px;color:#B2B2B2}
/* 引用原文：独立气泡，放在被引用消息气泡的下方；只占一行，圆角跟气泡圆角同步 */
.quote{display:block;background:rgba(255,255,255,.78);box-shadow:inset 0 0 0 1px rgba(0,0,0,.035);
 border-radius:var(--radius);padding:6px 10px;margin:5px 0 0;max-width:100%;cursor:pointer;
 transition:background .15s;line-height:1.55;white-space:nowrap;overflow:hidden;
 text-overflow:ellipsis;word-break:normal}
.quote:hover{background:#fff}
.row.me .quote{background:rgba(255,255,255,.58)}
.row.me .quote:hover{background:rgba(255,255,255,.82)}
.quote .qw{font-size:11.5px;color:#6E6E6E}
.quote .qt{font-size:13px;color:#555}
.quote .qi{display:inline-block;vertical-align:middle;max-height:22px;max-width:58px;
 border-radius:3px;margin:0 4px;cursor:zoom-in}
/* 语音（自定义播放器：播放按钮 + 可拖动进度条并排；没有音量条）
   气泡长度不再跟时长绑定，固定宽度包裹进度条；进度条自己撑满剩余空间。 */
.voice{display:flex;align-items:center;gap:8px;height:30px;width:220px;max-width:100%;
 user-select:none;-webkit-user-select:none;-ms-user-select:none;touch-action:none}
.voice .vplay{flex:0 0 auto;width:26px;height:26px;
 border-radius:50%;border:0;padding:0;background:rgba(0,0,0,.08);color:#2F2F2F;font-size:12px;
 line-height:26px;cursor:pointer}
.voice .vplay:hover{background:rgba(0,0,0,.16)}
.voice .vtrack{position:relative;flex:1 1 auto;height:16px;min-width:56px;cursor:pointer;
 display:flex;align-items:center;touch-action:none;user-select:none}
.voice .vtrack:before{content:"";position:absolute;left:0;right:0;height:5px;border-radius:3px;
 background:rgba(0,0,0,.13)}
.voice .vfill{position:absolute;left:0;height:5px;border-radius:3px;width:0;background:#3E3E3E}
.voice .vknob{position:absolute;width:11px;height:11px;border-radius:50%;background:#2F2F2F;
 left:0;margin-left:-5px;opacity:.9}
.voice.drag, .voice.drag .vtrack{cursor:grabbing}
/* 语音时长移到气泡外面：对方 = 气泡右侧，自己 = 气泡左侧（跟微信一致）。
   .voiceline 是横排容器，自己的行 row-reverse 让时长跑到气泡前面。 */
.voiceline{display:flex;align-items:center;gap:6px;max-width:100%}
.row.me .voiceline{flex-direction:row-reverse}
.voiceline .bubble{max-width:none}
.vdur{flex:0 0 auto;font-size:11px;color:#B0B0B0;font-variant-numeric:tabular-nums;
 white-space:nowrap;user-select:none}
/* 「回到引用」：点击引用跳走以后，右下角浮出来的返回按钮 */
.backref{position:fixed;right:18px;bottom:22px;z-index:70;display:none;
 border:1px solid var(--line);background:#fff;color:#3A3A3A;border-radius:18px;
 padding:8px 16px;font-size:13px;cursor:pointer;
 box-shadow:0 8px 24px rgba(0,0,0,.18)}
.backref:hover{border-color:#07C160;color:#07C160}
.backref.on{display:block}
/* 语音转文字（直接显示，不标注；圆角跟气泡同步） */
.tr{font-size:13px;color:#4A6B8A;background:#EEF5FB;border-radius:var(--radius);padding:6px 9px;
 margin-top:6px;max-width:100%;white-space:pre-wrap}
body.hide-tr .tr{display:none}
/* 表情包 */
.sticker-wrap{max-width:220px;max-height:220px}
.sticker-img{display:block;max-width:180px;max-height:180px;border-radius:6px;image-rendering:auto}
.sticker-fallback{display:none}
body.no-wechat-emoji .sticker-img{display:none}
body.no-wechat-emoji .sticker-fallback{display:inline}
.sticker-missing{font-size:12px;color:#A8A8A8}
/* 合并转发的聊天记录（折叠，只显示前 5 行） */
.fwd{background:#fff;border-radius:var(--radius);padding:9px 11px;max-width:330px;cursor:pointer;
 box-shadow:0 0 0 1px rgba(0,0,0,.035)}
.fwd:hover{background:#FAFAFA}
.fwd-t{font-size:13.5px;color:#222;font-weight:600;line-height:1.4;
 white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fwd-lines{margin-top:6px}
.fwd-li{font-size:12.5px;color:#6E6E6E;line-height:1.45;white-space:nowrap;
 overflow:hidden;text-overflow:ellipsis}
.fwd-li b{font-weight:400;color:#8A8A8A}
.fwd-more{font-size:11.5px;color:#A0A0A0;margin-top:7px;border-top:1px solid #F1F1F1;padding-top:6px}
/* 嵌套的转发聊天记录：卡片里再套一个小卡片，只显示标题 + 前 5 行 */
.fwd-sub{margin-top:6px;padding:6px 8px;border-radius:var(--radius);background:#F7F7F7;
 box-shadow:0 0 0 1px rgba(0,0,0,.04);cursor:pointer}
.fwd-sub:hover{background:#F0F0F0}
.fwd-sub .fwd-t{font-size:12.5px;font-weight:600}
.fwd-sub .fwd-li{font-size:12px}
.fwd-sub .fwd-more{margin-top:4px;padding-top:3px;border-top:1px solid #ECECEC}
/* 系统消息 / 撤回 */
.sys{text-align:center;color:#A8A8A8;font-size:12.5px;margin:13px 0;padding:0 12px}
.sys .st{color:#C2C2C2;font-size:11px;margin-right:6px;font-variant-numeric:tabular-nums}
.sys.orig{color:#B08A5A;margin-top:-6px}
.sys .syicon{font-size:14px;margin-right:3px;vertical-align:-1px}
.sys .syslink{font-weight:600}
.sys .syslink[data-href]{cursor:help;border-bottom:1px dotted currentColor}
/* 实况图片角标 */
.livebadge{display:inline-block;font-size:11px;color:#7A5AF8;background:#F1EDFF;border-radius:4px;
 padding:1px 6px;margin:4px 0 0}
/* 转发聊天记录里的图片（点开看大图，和正常图片同一套灯箱） */
.fwd-img{display:inline-block;vertical-align:top;max-width:96px;max-height:96px;border-radius:5px;
 margin:3px 4px 0 0;cursor:zoom-in;background:#EEE;object-fit:cover}
.fwd-imiss{display:inline-block;font-size:11.5px;color:#AAA;margin:3px 4px 0 0}
/* 气泡悬浮菜单（鼠标移到消息上 / 点击消息出现的选项列表） */
.hovertools{position:fixed;z-index:60;display:none;flex-direction:column;gap:2px;padding:4px;
 background:#fff;border:1px solid var(--line);border-radius:9px;
 box-shadow:0 8px 22px rgba(0,0,0,.16);min-width:92px}
.hovertools.on{display:flex}
.hovertools.h{flex-direction:row;min-width:0}
.hovertools button{background:none;border:0;border-radius:6px;padding:4px 9px;font-size:12.5px;
 color:#444;cursor:pointer;white-space:nowrap;text-align:left}
.hovertools.h button{text-align:center}
.hovertools button:hover{background:#F2FBF5;color:#07C160}
/* 详细信息弹窗里的键值表 */
.modal .mwin.wide{width:min(680px,94vw)}
.dtab{width:100%;border-collapse:collapse;font-size:12.5px}
.dtab th{width:34%;text-align:left;color:#7E7E7E;font-weight:400;padding:5px 8px 5px 0;
 vertical-align:top;border-bottom:1px dashed #F2F2F2;word-break:break-all}
.dtab td{color:#2A2A2A;padding:5px 0;border-bottom:1px dashed #F2F2F2;word-break:break-all;
 white-space:pre-wrap}
.dtab tr:last-child th,.dtab tr:last-child td{border-bottom:0}
.dtab td a{color:var(--link)}
.badge{display:inline-block;font-size:11px;color:var(--warn);background:#FFF6E5;border-radius:3px;
 padding:1px 6px;margin-left:6px;vertical-align:middle}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#B4B4B4}
.empty{color:#B2B2B2;text-align:center;margin:40px 0}
.sentinel{height:1px}
.loading-tip{text-align:center;color:#B8B8B8;font-size:12px;padding:10px 0}
footer.tip{text-align:center;color:#C6C6C6;font-size:12px;margin:28px 0 12px}
/* ---------- 搜索结果：悬浮覆盖层（不占聊天流，不抢输入框焦点） ---------- */
.results{display:none;position:fixed;left:50%;transform:translateX(-50%);
 top:var(--results-top,120px);z-index:40;width:min(var(--maxw),calc(100vw - 28px));
 background:#fff;border:1px solid var(--line);border-radius:10px;
 box-shadow:0 16px 42px rgba(0,0,0,.18);max-height:min(62vh,560px);overflow:auto}
.results.on{display:block}
.results .rh{padding:8px 12px;border-bottom:1px solid var(--line);font-size:12.5px;color:#7A7A7A;
 display:flex;gap:8px;align-items:center;position:sticky;top:0;background:#fff;z-index:1}
.results .rh b{color:#3A3A3A}
.results .ri{padding:8px 12px;border-bottom:1px solid #F4F4F4;cursor:pointer;font-size:13px}
.results .ri:hover{background:#F6FBF7}
.results .ri .rm{color:#A6A6A6;font-size:11.5px;margin-bottom:2px;display:flex;gap:8px}
.results .ri .rtx{color:#333;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;
 -webkit-box-orient:vertical;word-break:break-word}
.results .ri em{background:#FFF3B0;font-style:normal}
.results .ri.on{background:#F0FAF3}
/* ---------- 大图预览 / 转发记录弹窗 ---------- */
.lightbox{position:fixed;inset:0;background:rgba(15,23,42,.82);display:none;
 align-items:center;justify-content:center;z-index:99;cursor:zoom-out;overflow:hidden}
.lightbox.on{display:flex}
.lightbox img, .lightbox video{flex-shrink:0}
.lightbox [hidden]{display:none}
.lightbox img{max-width:92vw;max-height:92vh;border-radius:6px;
 box-shadow:0 20px 40px rgba(0,0,0,.45);cursor:zoom-in;user-select:none;
 -webkit-user-drag:none;touch-action:none;transform-origin:center center;
 will-change:transform}
.lightbox video{max-width:92vw;max-height:92vh}
.lightbox img.zoomed{cursor:grab}
.lightbox img.dragging{cursor:grabbing}
.modal{position:fixed;inset:0;background:rgba(15,23,42,.55);display:none;z-index:98;
 align-items:center;justify-content:center;padding:24px}
.modal.on{display:flex}
.modal .mwin{background:#fff;border-radius:12px;width:min(560px,94vw);max-height:80vh;
 display:flex;flex-direction:column;box-shadow:0 20px 50px rgba(0,0,0,.35);overflow:hidden}
.modal .mhead{display:flex;align-items:center;gap:10px;padding:12px 14px;border-bottom:1px solid var(--line)}
.modal .mhead .mt2{flex:1;font-size:14px;font-weight:600;overflow:hidden;
 text-overflow:ellipsis;white-space:nowrap}
.modal .mbar{background:none;border:0;font-size:18px;color:#999;cursor:pointer;padding:0 4px}
.modal .mbody{overflow:auto;padding:10px 14px 16px}
.modal .mi{display:flex;gap:10px;padding:6px 0;border-bottom:1px dashed #F2F2F2;font-size:13.5px}
.modal .mi:last-child{border-bottom:0}
.modal .mi .mn{flex:0 0 auto;max-width:36%;color:#7E7E7E;overflow:hidden;
 text-overflow:ellipsis;white-space:nowrap}
.modal .mi .mx{flex:1;min-width:0;color:#2A2A2A;white-space:pre-wrap;word-break:break-word}
.modal .mi .mtime{flex:0 0 auto;color:#B4B4B4;font-size:11px;font-variant-numeric:tabular-nums}
/* ---------- 设置面板 ---------- */
.settings{position:fixed;left:14px;top:56px;z-index:100;background:#fff;border:1px solid var(--line);
 border-radius:12px;box-shadow:0 16px 40px rgba(0,0,0,.14);padding:14px 16px;width:328px;
 display:none;max-height:calc(100vh - 74px);overflow:auto}
.settings.on{display:block}
.settings h3{margin:0 0 10px;font-size:14px}
.settings h3.h3b{margin:14px 0 4px;padding-top:10px;border-top:1px solid #F1F1F1}
.settings .stip2{font-size:11.5px;color:#9A9A9A;line-height:1.5;margin:0 0 4px}
.settings label{display:flex;align-items:center;gap:8px;font-size:13.5px;margin:9px 0;cursor:pointer}
.settings label select{flex:1;min-width:0}
.settings input[type=text]{border:1px solid var(--line);border-radius:7px;padding:4px 7px;
 font-size:13px;outline:none;font-family:ui-monospace,Consolas,monospace}
.settings input[type=text]:focus{border-color:#07C160}
.settings .hexrow{display:flex;align-items:center;gap:6px;margin:7px 0;font-size:12.5px;color:#5A5A5A}
.settings .hexrow input{width:92px}
.settings .hexrow i{width:18px;height:18px;border-radius:4px;border:1px solid var(--line);
 display:inline-block}
.settings .rng{margin:10px 0 2px}
.settings .rng .rl{display:flex;justify-content:space-between;font-size:12.5px;color:#5A5A5A;margin-bottom:3px}
.settings .rng .rv{color:#9A9A9A;font-variant-numeric:tabular-nums}
.settings .rng input[type=range]{width:100%;accent-color:#07C160}
.settings select{border:1px solid var(--line);border-radius:7px;padding:4px 6px;font-size:13px;
 background:#fff;outline:none}
.settings .sbtns{display:flex;gap:8px;margin-top:12px}
.settings .sbtns .btn{flex:1;text-align:center;padding:6px 8px}
.settings .stip{font-size:11.5px;color:#9A9A9A;line-height:1.5;margin-top:10px;
 border-top:1px solid #F1F1F1;padding-top:8px}
.settings .close{position:absolute;right:9px;top:7px;border:0;background:none;font-size:16px;
 color:#999;cursor:pointer}
@media (max-width:640px){
  .body{max-width:82%} .pic{max-width:170px} main{padding:4px 8px 60px}
  header{padding:8px 12px 10px}
  .tools input[type=datetime-local]{width:150px}
  .results{width:calc(100vw - 16px)}
}
"""


# 微信内置表情 token（英文名 + 常见中文名）→ Unicode emoji。
# 只做“看起来像”的映射；页面里可以关掉（左上角齿轮）。
WECHAT_EMOJI = {
    "[Smile]": "😄", "[Grimace]": "😬", "[Drool]": "🤤", "[Scowl]": "😦",
    "[CoolGuy]": "😎", "[Sob]": "😭", "[Shy]": "😊", "[Silent]": "🤐",
    "[Sleep]": "😴", "[Cry]": "😢", "[Awkward]": "😅", "[Angry]": "😠",
    "[Tongue]": "😜", "[Grin]": "😁", "[Surprise]": "😮", "[Frown]": "😦",
    "[Ruthless]": "😏", "[Blush]": "😊", "[Scream]": "😱", "[Puke]": "🤢",
    "[Chuckle]": "🤭", "[Joyful]": "😂", "[Slight]": "🙂", "[Smug]": "😏",
    "[Hungry]": "😋", "[Drowsy]": "😪", "[Panic]": "😨", "[Sweat]": "😓",
    "[Laugh]": "😆", "[Commando]": "😎", "[Determined]": "😤", "[Scold]": "😠",
    "[Shocked]": "😱", "[Shhh]": "🤫", "[Dizzy]": "😵", "[Tormented]": "😖",
    "[Toasted]": "🥵", "[Skull]": "💀", "[Hammer]": "🔨", "[Wave]": "👋",
    "[Speechless]": "😑", "[NosePick]": "😒", "[Clap]": "👏", "[Shame]": "😳",
    "[Trick]": "😜", "[Bah！L]": "😝", "[Bah！R]": "😝", "[Bah!L]": "😝",
    "[Bah!R]": "😝", "[Lol]": "😂", "[Wow]": "😮", "[Rich]": "🤑",
    "[BrokenHeart]": "💔", "[Broken]": "💔", "[Beer]": "🍺", "[Cake]": "🎂",
    "[Rose]": "🌹", "[Wilt]": "🥀", "[Lip]": "💋", "[Heart]": "❤️",
    "[Sun]": "☀️", "[Moon]": "🌙", "[Coffee]": "☕", "[Gift]": "🎁",
    "[Fireworks]": "🎆", "[Bomb]": "💣", "[Pig]": "🐷", "[Cat]": "🐱",
    "[Dog]": "🐶", "[Shit]": "💩", "[ThumbsUp]": "👍", "[ThumbsDown]": "👎",
    "[Fist]": "👊", "[Palm]": "✋", "[OK]": "👌", "[Peace]": "✌️",
    "[RockOn]": "🤘", "[MoonFace]": "🌝", "[Fight]": "✊", "[Packet]": "🧧",
    "[Chick]": "🐤", "[Blessing]": "🙏", "[Bye]": "👋", "[Yeah!]": "🥳",
    "[Awesome]": "🤩", "[Boring]": "😑", "[Concerned]": "😟", "[Duh]": "🙄",
    "[Emm]": "🤔", "[Facepalm]": "🤦", "[LetMeSee]": "🧐", "[Licking]": "😋",
    "[NoProb]": "👌", "[Party]": "🥳", "[Sigh]": "😮‍💨", "[Smart]": "🧠",
    "[Smirk]": "😏", "[Sweats]": "😅", "[TearingUp]": "🥲", "[Terror]": "😱",
    "[Tremble]": "😨", "[Twirl]": "💃", "[Watermelon]": "🍉", "[Waddle]": "🐧",
    "[Whimper]": "😢", "[Worship]": "🙏", "[Yawn]": "🥱", "[Yummy]": "😋",
    "[Hug]": "🤗", "[Doge]": "🐶", "[GoForIt]": "💪", "[Onlooker]": "👀",
    "[Hurt]": "😣", "[LetDown]": "😞", "[Shake]": "🤝", "[Hey]": "👋",
    "[Happy]": "😊", "[Shrunken]": "🥺", "[Sly]": "😏", "[Pooh-pooh]": "😤",
    "[Basketball]": "🏀", "[PingPong]": "🏓", "[Badminton]": "🏸", "[Soccer]": "⚽",
    "[Tennis]": "🎾", "[Bowling]": "🎳", "[Golf]": "⛳", "[Dice]": "🎲",
    "[Mahjong]": "🀄", "[Chess]": "♟️", "[Alarm]": "⏰", "[Phone]": "📱",
    "[Computer]": "💻", "[TV]": "📺", "[Camera]": "📷", "[Video]": "📹",
    "[Music]": "🎵", "[Headphones]": "🎧", "[Microphone]": "🎤", "[Guitar]": "🎸",
    "[Piano]": "🎹", "[Drum]": "🥁", "[Trumpet]": "🎺", "[Star]": "⭐",
    "[Rainbow]": "🌈", "[Cloud]": "☁️", "[Lightning]": "⚡", "[Snow]": "❄️",
    "[Fire]": "🔥", "[Droplet]": "💧", "[Ocean]": "🌊", "[Mountain]": "⛰️",
    "[House]": "🏠", "[Car]": "🚗", "[Airplane]": "✈️", "[Rocket]": "🚀",
    "[Ship]": "🚢", "[Bicycle]": "🚲", "[Train]": "🚂", "[Bus]": "🚌",
    "[Taxi]": "🚕", "[BirthdayCake]": "🎂", "[Flower]": "🌸", "[FourLeafClover]": "🍀",
    "[MapleLeaf]": "🍁", "[ChristmasTree]": "🎄", "[Snowman]": "☃️", "[Balloon]": "🎈",
    "[Firecracker]": "🧨", "[Wine]": "🍷", "[Rice]": "🍚", "[Noodle]": "🍜",
    "[IceCream]": "🍦", "[Dumpling]": "🥟", "[Candy]": "🍬", "[Cleaver]": "🔪",
    # 中文别名
    "[微笑]": "😄", "[撇嘴]": "😬", "[色]": "🤤", "[发呆]": "😦", "[得意]": "😎",
    "[流泪]": "😭", "[害羞]": "😊", "[闭嘴]": "🤐", "[睡]": "😴", "[大哭]": "😭",
    "[尴尬]": "😅", "[发怒]": "😠", "[调皮]": "😜", "[呲牙]": "😁", "[惊讶]": "😮",
    "[难过]": "😦", "[酷]": "😎", "[冷汗]": "😓", "[抓狂]": "😱", "[吐]": "🤢",
    "[偷笑]": "🤭", "[愉快]": "😄", "[白眼]": "🙄", "[傲慢]": "😏", "[饥饿]": "😋",
    "[困]": "😪", "[惊恐]": "😱", "[流汗]": "😅", "[憨笑]": "😆", "[悠闲]": "😌",
    "[奋斗]": "😤", "[咒骂]": "😠", "[疑问]": "🤔", "[嘘]": "🤫", "[晕]": "😵",
    "[折磨]": "😖", "[衰]": "😩", "[骷髅]": "💀", "[敲打]": "🔨", "[再见]": "👋",
    "[擦汗]": "😓", "[抠鼻]": "😒", "[鼓掌]": "👏", "[糗大了]": "😳", "[坏笑]": "😏",
    "[左哼哼]": "😝", "[右哼哼]": "😝", "[哈欠]": "🥱", "[鄙视]": "😒", "[委屈]": "🥺",
    "[快哭了]": "😢", "[阴险]": "😏", "[亲亲]": "😘", "[吓]": "😱", "[可怜]": "🥺",
    "[菜刀]": "🔪", "[西瓜]": "🍉", "[啤酒]": "🍺", "[篮球]": "🏀", "[乒乓]": "🏓",
    "[咖啡]": "☕", "[饭]": "🍚", "[猪头]": "🐷", "[玫瑰]": "🌹", "[凋谢]": "🥀",
    "[嘴唇]": "💋", "[爱心]": "❤️", "[心碎]": "💔", "[蛋糕]": "🎂", "[闪电]": "⚡",
    "[炸弹]": "💣", "[刀]": "🔪", "[足球]": "⚽", "[瓢虫]": "🐞", "[便便]": "💩",
    "[月亮]": "🌙", "[太阳]": "☀️", "[礼物]": "🎁", "[拥抱]": "🤗", "[强]": "👍",
    "[弱]": "👎", "[握手]": "🤝", "[胜利]": "✌️", "[抱拳]": "🙏", "[勾引]": "💃",
    "[拳头]": "👊", "[差劲]": "👎", "[爱你]": "😘", "[NO]": "🙅", "[OK]": "👌",
    "[爱情]": "💑", "[飞吻]": "😘", "[跳跳]": "💃", "[发抖]": "😨", "[怄火]": "😡",
    "[转圈]": "💫", "[磕头]": "🙇", "[回头]": "🔄", "[跳绳]": "🤸", "[挥手]": "👋",
    "[激动]": "🤩", "[街舞]": "🕺", "[献吻]": "😘", "[左太极]": "☯️", "[右太极]": "☯️",
}

# 微信客户端内置表情的完整对照（英文 token + 常用中文 token）。
# 上面保留旧表的别名；这里用「英文 / 中文 → Unicode」表统一覆盖一遍，避免旧表里
# 个别错位（例如 [色] 以前被映射成 🤤）。微信新旧版本、聊天记录和朋友圈的 token
# 可能是英文也可能是中文，所以两种都要覆盖。
_WECHAT_EMOJI_ROWS = [
    ("Smile", "微笑", "😄"), ("Grimace", "撇嘴", "😬"), ("Drool", "色", "😍"),
    ("Scowl", "发呆", "😳"), ("CoolGuy", "得意", "😎"), ("Sob", "流泪", "😭"),
    ("Shy", "害羞", "😊"), ("Silent", "闭嘴", "🤐"), ("Sleep", "睡", "😴"),
    ("Cry", "大哭", "😢"), ("Awkward", "尴尬", "😅"), ("Angry", "发怒", "😡"),
    ("Tongue", "调皮", "😜"), ("Grin", "呲牙", "😁"), ("Surprise", "惊讶", "😲"),
    ("Frown", "难过", "😦"), ("Ruthless", "酷", "😎"), ("Blush", "冷汗", "😓"),
    ("Scream", "抓狂", "😫"), ("Puke", "吐", "🤢"), ("Chuckle", "偷笑", "🤭"),
    ("Joyful", "愉快", "😊"), ("Slight", "白眼", "🙄"), ("Smug", "傲慢", "😏"),
    ("Hungry", "饥饿", "😋"), ("Drowsy", "困", "😪"), ("Panic", "惊恐", "😱"),
    ("Sweat", "流汗", "😅"), ("Laugh", "憨笑", "😆"), ("Commando", "悠闲", "😌"),
    ("Determined", "奋斗", "💪"), ("Scold", "咒骂", "🤬"), ("Shocked", "疑问", "❓"),
    ("Shhh", "嘘", "🤫"), ("Dizzy", "晕", "😵"), ("Tormented", "疯了", "🤪"),
    ("Toasted", "衰", "😩"), ("Skull", "骷髅", "💀"), ("Hammer", "敲打", "🔨"),
    ("Wave", "再见", "👋"), ("Speechless", "擦汗", "😓"), ("NosePick", "抠鼻", "😒"),
    ("Clap", "鼓掌", "👏"), ("Shame", "糗大了", "😳"), ("Trick", "坏笑", "😏"),
    ("Bah! L", "左哼哼", "😝"), ("Bah! R", "右哼哼", "😝"),
    ("Yawn", "哈欠", "🥱"), ("Pooh-pooh", "鄙视", "😒"),
    ("Shrunken", "委屈", "🥺"), ("TearingUp", "快哭了", "🥲"),
    ("Sly", "阴险", "😏"), ("Kiss", "亲亲", "😘"), ("Wrath", "吓", "😱"),
    ("Whimper", "可怜", "🥺"), ("Cleaver", "菜刀", "🔪"), ("Watermelon", "西瓜", "🍉"),
    ("Beer", "啤酒", "🍺"), ("Basketball", "篮球", "🏀"), ("PingPong", "乒乓", "🏓"),
    ("Coffee", "咖啡", "☕"), ("Rice", "饭", "🍚"), ("Pig", "猪头", "🐷"),
    ("Rose", "玫瑰", "🌹"), ("Wilt", "凋谢", "🥀"), ("Lips", "嘴唇", "👄"),
    ("Heart", "爱心", "❤️"), ("BrokenHeart", "心碎", "💔"), ("Cake", "蛋糕", "🎂"),
    ("Lightning", "闪电", "⚡"), ("Bomb", "炸弹", "💣"), ("Dagger", "刀", "🗡️"),
    ("Soccer", "足球", "⚽"), ("Ladybug", "瓢虫", "🐞"), ("Poop", "便便", "💩"),
    ("Moon", "月亮", "🌙"), ("Sun", "太阳", "☀️"), ("Gift", "礼物", "🎁"),
    ("Hug", "拥抱", "🤗"), ("ThumbsUp", "强", "👍"), ("ThumbsDown", "弱", "👎"),
    ("Shake", "握手", "🤝"), ("Peace", "胜利", "✌️"), ("Fight", "抱拳", "🙏"),
    ("Beckon", "勾引", "💃"), ("Fist", "拳头", "👊"), ("Pinky", "差劲", "👎"),
    ("RockOn", "爱你", "🤘"), ("Nuh-uh", "NO", "🙅"), ("OK", "OK", "👌"),
    ("InLove", "爱情", "💑"), ("Blowkiss", "飞吻", "😘"), ("Waddle", "跳跳", "💃"),
    ("Tremble", "发抖", "😨"), ("Aaagh!", "怄火", "😱"), ("Twirl", "转圈", "💫"),
    ("Kotow", "磕头", "🙇"), ("Dramatic", "回头", "🔄"), ("JumpRope", "跳绳", "🤸"),
    ("Surrender", "投降", "🙌"), ("Hooray", "庆祝", "🎉"),
    ("Meditate", "冥想", "🧘"), ("Smooch", "亲亲", "😘"),
    ("TaiChi L", "左太极", "☯️"), ("TaiChi R", "右太极", "☯️"),
    # 新版微信补充表情 / 常用中文别名
    ("Facepalm", "捂脸", "🤦"), ("Smirk", "奸笑", "😏"), ("Smart", "机智", "🤓"),
    ("Concerned", "皱眉", "😟"), ("Yeah!", "耶", "✌️"), ("Onlooker", "吃瓜", "🍉"),
    ("GoForIt", "加油", "💪"), ("Sweats", "汗", "😅"), ("OMG", "天啊", "😱"),
    ("Emm", "嗯", "🤔"), ("Respect", "尊重", "🫡"), ("Doge", "旺柴", "🐶"),
    ("NoProb", "好的", "👌"), ("MyBad", "打脸", "🤦"), ("Wow", "哇", "🤩"),
    ("Boring", "无聊", "🥱"), ("Awesome", "赞", "🤩"), ("LetMeSee", "让我看看", "🧐"),
    ("Sigh", "叹气", "😮‍💨"), ("Hurt", "受伤", "😣"), ("Broken", "裂开", "💔"),
    ("Happy", "开心", "😊"), ("Sick", "生病", "🤒"), ("Flushed", "脸红", "😳"),
    ("Lol", "哈哈", "😂"), ("Terror", "恐惧", "😱"), ("Let Down", "失望", "😞"),
    ("Duh", "无语", "🙄"), ("Hey", "嗨", "👋"), ("Salute", "敬礼", "🫡"),
    ("Beckon", "勾引", "💃"), ("Worship", "合十", "🙏"), ("Party", "派对", "🥳"),
    ("Packet", "红包", "🧧"), ("Rich", "发财", "🤑"), ("Blessing", "福", "🧧"),
    ("Firecracker", "爆竹", "🧨"), ("Fireworks", "烟花", "🎆"), ("Waddle", "跳跳", "💃"),
]
for _en, _cn, _em in _WECHAT_EMOJI_ROWS:
    if _en:
        WECHAT_EMOJI[f"[{_en}]"] = _em
    if _cn:
        WECHAT_EMOJI[f"[{_cn}]"] = _em

# 常见拼写 / 全角标点 / 历史别名
WECHAT_EMOJI.update({
    "[Grimance]": "😬", "[Bah！L]": "😝", "[Bah！R]": "😝",
    "[Bah!L]": "😝", "[Bah!R]": "😝", "[Bah! L]": "😝", "[Bah! R]": "😝",
    "[Hooray]": "🎉", "[庆祝]": "🎉", "[福]": "🧧", "[發]": "🤑",
    "[裂开]": "💔", "[苦涩]": "😖", "[让我看看]": "🧐", "[叹气]": "😮‍💨",
    "[吃瓜]": "🍉", "[加油]": "💪", "[汗]": "😅", "[天啊]": "😱",
    "[打脸]": "🤦", "[啊]": "😮", "[哇]": "🤩", "[旺柴]": "🐶",
    "[红包]": "🧧", "[烟花]": "🎆", "[爆竹]": "🧨", "[合十]": "🙏",
    "[比心]": "🫰", "[耶]": "✌️", "[无语]": "🙄", "[失望]": "😞",
    "[生病]": "🤒", "[脸红]": "😳", "[恐惧]": "😱", "[开心]": "😊",
    "[破涕为笑]": "😂", "[社会社会]": "😏", "[666]": "6️⃣",
    "[翻白眼]": "🙄", "[你懂的]": "😏", "[我酸了]": "🍋",
    "[酸了]": "🍋", "[柠檬]": "🍋", "[辣眼睛]": "🫣",
    "[看]": "👀", "[吃瓜群众]": "🍉",
})


def emoji_map_json():
    return json.dumps(WECHAT_EMOJI, ensure_ascii=False)


_AVATAR_COLORS = ("#7B9BBF", "#C08A6A", "#8FA86A", "#B07A9E", "#6F9E9B",
                  "#A98A5B", "#8E7BB5", "#6E8EA8")


SETTINGS_GEAR = ('<button class="gear" id="gear" type="button" title="设置">&#9881;</button>')

SETTINGS_PANEL = r"""
<style>.hide-revoked .revoked-row { display: none !important; }</style>
<div class="settings" id="settingsPanel">
  <button class="close" id="settingsClose" type="button" title="关闭">&times;</button>
  <h3>显示设置</h3>
  <label><input type="checkbox" id="emojiToggle"> 渲染微信表情</label>
  <label><input type="checkbox" id="transcriptToggle"> 显示语音转文字</label>
  <label><input type="checkbox" id="revokedToggle"> 显示已撤回的消息</label>
  <label>发送时间
    <select id="timeMode">
      <option value="always">每条都显示</option>
      <option value="gap">仅间隔超过 5 分钟</option>
    </select>
  </label>
  <label>时间格式
    <select id="timeFmt">
      <option value="%H:%M:%S %Y-%m-%d %a">23:57:34 2026-07-08 Wed</option>
      <option value="%H:%M:%S %Y-%m-%d">12:44:57 2026-05-28</option>
      <option value="%Y-%m-%d %H:%M:%S">2026-05-28 12:44:57</option>
      <option value="%m-%d %H:%M">05-28 12:44</option>
      <option value="%H:%M">12:44</option>
      <option value="__custom__">自定义编码…</option>
    </select>
  </label>
  <label id="timeFmtRow" style="display:none">自定义编码
    <input type="text" id="timeFmtCustom" placeholder="%H:%M:%S %Y-%m-%d %a"
           title="strftime 编码：%Y 年 %m 月 %d 日 %H 时 %M 分 %S 秒 %a 星期…">
  </label>
  <div class="rng">
    <div class="rl"><span>聊天区域宽度</span><span class="rv" id="vChat"></span></div>
    <input type="range" id="chatWidth" min="520" max="1500" step="10">
  </div>
  <div class="rng">
    <div class="rl"><span>气泡最大宽度</span><span class="rv" id="vBubble"></span></div>
    <input type="range" id="bubbleWidth" min="28" max="92" step="1">
  </div>
  <div class="rng">
    <div class="rl"><span>气泡圆角</span><span class="rv" id="vRadius"></span></div>
    <input type="range" id="radius" min="0" max="26" step="1">
  </div>
  <h3 class="h3b">颜色</h3>
  <div class="hexrow"><i id="swSelf"></i><span>自己的气泡</span>
    <input type="text" id="colorSelf" placeholder="#B9F2B1" maxlength="7"></div>
  <div class="hexrow"><i id="swOther"></i><span>对方的气泡</span>
    <input type="text" id="colorOther" placeholder="#F0F0F2" maxlength="7"></div>
  <div class="hexrow"><i id="swHl"></i><span>跳转闪烁底色</span>
    <input type="text" id="colorHl" placeholder="#EDF7E8" maxlength="7"></div>
  <div class="hexrow"><i id="swHbu"></i><span>红包（未开封）</span>
    <input type="text" id="colorHbu" placeholder="#FA9D3B" maxlength="7"></div>
  <div class="hexrow"><i id="swHbo"></i><span>红包（已开封）</span>
    <input type="text" id="colorHbo" placeholder="#FDCE9D" maxlength="7"></div>
  <h3 class="h3b">气泡悬浮菜单</h3>
  <div class="stip2">勾选的选项会出现在消息气泡旁边的列表里（以后会增加更多）。</div>
  <label><input type="checkbox" data-act="quote" id="hoverQuote"> 被引（谁引用了这条消息）</label>
  <label><input type="checkbox" data-act="detail" id="hoverDetail"> 详细信息（这条消息的原始导出信息）</label>
  <label>排列方式
    <select id="hoverLayout">
      <option value="v">竖着排列</option>
      <option value="h">横着排列</option>
    </select>
  </label>
  <label>显示方式
    <select id="hoverTrigger">
      <option value="hover">鼠标移上去就显示</option>
      <option value="click">点击气泡才显示</option>
    </select>
  </label>
  <h3 class="h3b">视角</h3>
  <label id="viewAsRow" style="display:none">以谁的视角查看
    <select id="viewAs"></select>
  </label>
  <div class="stip2">切换视角后，这个人的消息显示在右侧（绿色气泡），其他人的显示在左侧；
  单聊就是和对方对调，群聊可以选任何成员。头像、气泡颜色、左右位置都会跟着换。</div>
  <div class="sbtns">
    <button class="btn" id="saveDefault" type="button" title="把这套样式存成以后打开这个聊天记录时的默认值">设为默认值</button>
    <button class="btn" id="resetDefault" type="button">恢复导出默认</button>
  </div>
  <div class="stip">这里的改动只影响当前窗口；点「设为默认值」后，下次打开这些聊天记录还是这套样式
  （存在浏览器的 localStorage 里，不上传任何数据）。</div>
</div>
"""

# 显示设置：表情开关 / 时间显示方式 / 时间格式（编码自定义）/ 聊天区宽度 / 气泡宽度 /
# 圆角 / 气泡悬浮菜单里显示哪些选项。
# 三个滑杆和默认时间格式的“导出默认值”由导出时的 window.WX_DEFAULTS 给出（GUI 设置页可改）；
# 在页面里调完点「设为默认值」就写进 localStorage，下次打开直接生效。
SETTINGS_JS = r"""
(function(){
  var DEF = window.WX_DEFAULTS || {};
  var PKEY = 'wx_html_prefs_v1';
  var EKEY = 'wx_emoji_on';
  var HKEY = 'wx_hover_actions_v1';
  var gear = document.getElementById('gear');
  var panel = document.getElementById('settingsPanel');
  var closeBtn = document.getElementById('settingsClose');
  var toggle = document.getElementById('emojiToggle');
  var timeSel = document.getElementById('timeMode');
  var fmtSel = document.getElementById('timeFmt');
  var fmtRow = document.getElementById('timeFmtRow');
  var fmtCustom = document.getElementById('timeFmtCustom');
  var sChat = document.getElementById('chatWidth');
  var sBubble = document.getElementById('bubbleWidth');
  var sRadius = document.getElementById('radius');
  var vChat = document.getElementById('vChat');
  var vBubble = document.getElementById('vBubble');
  var vRadius = document.getElementById('vRadius');
  var saveBtn = document.getElementById('saveDefault');
  var resetBtn = document.getElementById('resetDefault');
  var transcriptToggle = document.getElementById('transcriptToggle');
  var revokedToggle = document.getElementById('revokedToggle');
  var hoverLayout = document.getElementById('hoverLayout');
  var hoverTrigger = document.getElementById('hoverTrigger');
  var colorSelf = document.getElementById('colorSelf');
  var colorOther = document.getElementById('colorOther');
  var colorHl = document.getElementById('colorHl');
  var colorHbu = document.getElementById('colorHbu');
  var colorHbo = document.getElementById('colorHbo');
  var swSelf = document.getElementById('swSelf');
  var swOther = document.getElementById('swOther');
  var swHl = document.getElementById('swHl');
  var swHbu = document.getElementById('swHbu');
  var swHbo = document.getElementById('swHbo');
  var PRESETS = ['%H:%M:%S %Y-%m-%d %a', '%H:%M:%S %Y-%m-%d', '%Y-%m-%d %H:%M:%S',
                 '%m-%d %H:%M', '%H:%M'];
  var DEF_FMT = '%H:%M:%S %Y-%m-%d %a';

  function num(v, d, lo, hi){
    v = parseFloat(v);
    if (!isFinite(v)) v = d;
    v = Math.round(v);
    if (v < lo) v = lo;
    if (v > hi) v = hi;
    return v;
  }
  function readStored(){
    var p = {};
    try { p = JSON.parse(localStorage.getItem(PKEY) || '{}') || {}; } catch (e) { p = {}; }
    return p || {};
  }
  var stored = readStored();
  function defVal(key, fallback){
    var v = DEF[key];
    return (v === undefined || v === null) ? fallback : v;
  }

  // ---------------- 发送时间格式（strftime 编码 → 浏览器里的格式化） ----------------
  var WEEK_CN = ['日','一','二','三','四','五','六'];
  var WEEK_EN = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  var WEEK_EN_FULL = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
  var MON_CN = ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'];
  function pad2(n){ return (n < 10 ? '0' : '') + n; }
  function pad3(n){ return (n < 10 ? '00' : (n < 100 ? '0' : '')) + n; }
  window.WX_FMT_TIME = function(ts, pat){
    var d = new Date((parseInt(ts, 10) || 0) * 1000);
    if (isNaN(d.getTime())) return '';
    pat = pat || prefs.fmt || DEF_FMT;
    var H = d.getHours(), h12 = H % 12; if (h12 === 0) h12 = 12;
    var map = {
      '%Y': String(d.getFullYear()),
      '%y': pad2(d.getFullYear() % 100),
      '%m': pad2(d.getMonth() + 1),
      '%d': pad2(d.getDate()),
      '%e': String(d.getDate()),
      '%H': pad2(H),
      '%I': pad2(h12),
      '%M': pad2(d.getMinutes()),
      '%S': pad2(d.getSeconds()),
      '%p': H < 12 ? 'AM' : 'PM',
      '%j': pad3(Math.floor((d - new Date(d.getFullYear(), 0, 0)) / 86400000)),
      '%a': WEEK_EN[d.getDay()],
      '%A': WEEK_EN_FULL[d.getDay()],
      '%b': MON_CN[d.getMonth()],
      '%B': MON_CN[d.getMonth()],
      '%F': d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()),
      '%T': pad2(H) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds()),
      '%s': String(Math.floor(d.getTime() / 1000)),
      '%%': '%'
    };
    var out = String(pat || DEF_FMT).replace(/%[A-Za-z%]/g, function(tok){
      return (map[tok] !== undefined) ? map[tok] : tok;
    });
    return out || String(pat);
  };
  function stampNode(el){
    var node = el;
    while (node && node.nodeType === 1){
      if (node.getAttribute && node.getAttribute('data-t') !== null) return node;
      node = node.parentNode;
    }
    return null;
  }
  window.WX_APPLY_TIME_FORMAT = function(){
    var nodes = document.querySelectorAll('.mt, .st');
    for (var i = 0; i < nodes.length; i++){
      var row = stampNode(nodes[i]);
      if (!row) continue;
      var ts = parseInt(row.getAttribute('data-t') || '0', 10) || 0;
      if (!ts) continue;
      nodes[i].textContent = window.WX_FMT_TIME(ts, prefs.fmt);
    }
  };

  // ---------------- 气泡悬浮菜单：显示哪些选项（以后可以加更多） ----------------
  function readHover(){
    var def = ['quote', 'detail'];
    try {
      var raw = localStorage.getItem(HKEY);
      if (!raw) return def.slice();
      var arr = JSON.parse(raw);
      if (arr && arr.length !== undefined) return arr.map(String);
    } catch (e) {}
    return def.slice();
  }
  var hoverActs = readHover();
  window.WX_HOVER_ACTIONS = function(){ return hoverActs.slice(); };
  window.WX_SET_HOVER_ACTIONS = function(list){
    hoverActs = (list || []).map(String);
    try { localStorage.setItem(HKEY, JSON.stringify(hoverActs)); } catch (e) {}
    if (window.WX_REFRESH_HOVER) { try { window.WX_REFRESH_HOVER(); } catch (e) {} }
  };
  function syncHoverBoxes(){
    var boxes = document.querySelectorAll('#settingsPanel input[data-act]');
    for (var i = 0; i < boxes.length; i++){
      boxes[i].checked = hoverActs.indexOf(boxes[i].getAttribute('data-act')) >= 0;
      if (!boxes[i]._wxBound){
        boxes[i]._wxBound = true;
        boxes[i].addEventListener('change', function(){
          var act = this.getAttribute('data-act');
          var idx = hoverActs.indexOf(act);
          if (this.checked){ if (idx < 0) hoverActs.push(act); }
          else if (idx >= 0){ hoverActs.splice(idx, 1); }
          window.WX_SET_HOVER_ACTIONS(hoverActs);
        });
      }
    }
  }

  function normColor(value, fallback){
    var v = String(value || '').trim();
    if (!v) return fallback;
    if (v.charAt(0) !== '#') v = '#' + v;
    if (/^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(v)) return v;
    return fallback;
  }
  var prefs = {
    revoked: stored.revoked === true,
    chat: num(stored.chat !== undefined ? stored.chat : defVal('chat', 880), 880, 520, 1500),
    bubble: num(stored.bubble !== undefined ? stored.bubble : defVal('bubble', 68), 68, 28, 92),
    radius: num(stored.radius !== undefined ? stored.radius : defVal('radius', 12), 12, 0, 26),
    time: (stored.time || defVal('time', 'always')),
    fmt: (stored.fmt || defVal('timefmt', DEF_FMT)),
    transcript: (stored.transcript !== undefined) ? !!stored.transcript
                : (defVal('transcript', true) !== false),
    hlayout: (stored.hlayout || defVal('hlayout', 'v')) === 'h' ? 'h' : 'v',
    htrigger: (stored.htrigger || defVal('htrigger', 'click')) === 'click' ? 'click' : 'hover',
    selfc: normColor(stored.selfc || defVal('selfc', '#B9F2B1'), '#B9F2B1'),
    otherc: normColor(stored.otherc || defVal('otherc', '#F0F0F2'), '#F0F0F2'),
    hlc: normColor(stored.hlc || defVal('hlc', '#EDF7E8'), '#EDF7E8'),
    hbuc: normColor(stored.hbuc || defVal('hbuc', '#FA9D3B'), '#FA9D3B'),
    hboc: normColor(stored.hboc || defVal('hboc', '#FDCE9D'), '#FDCE9D')
  };
  function bubblePx(){
    return Math.max(120, Math.round(prefs.chat * prefs.bubble / 100));
  }
  // 语音气泡长度不再跟时长绑定（固定宽度包裹进度条），这里不再按比例改宽度。
  function applyVoiceWidths(){}
  var emojiOn = (readStored().emoji !== undefined)
      ? !!readStored().emoji
      : (defVal('emoji', true) !== false);
  try {
    var lv = localStorage.getItem(EKEY);
    if (lv === '0') emojiOn = false;
    else if (lv === '1') emojiOn = true;
  } catch (e) {}

  function applyPrefs(){
    var changed = window.WX_SHOW_REVOKED !== prefs.revoked;
    window.WX_SHOW_REVOKED = prefs.revoked;
    document.body.classList.toggle('hide-revoked', !prefs.revoked);
    if (revokedToggle) revokedToggle.checked = prefs.revoked;
    if (changed && window.WX_REVOKED_CHANGED) window.WX_REVOKED_CHANGED();
    var root = document.documentElement;
    if (root && root.style && root.style.setProperty){
      root.style.setProperty('--maxw', prefs.chat + 'px');
      root.style.setProperty('--bubble-max', prefs.bubble + '%');
      root.style.setProperty('--bubble-px', bubblePx() + 'px');
      root.style.setProperty('--radius', prefs.radius + 'px');
      root.style.setProperty('--bubble-self', prefs.selfc);
      root.style.setProperty('--bubble-other', prefs.otherc);
      root.style.setProperty('--hl', prefs.hlc);
      root.style.setProperty('--hb-unopened', prefs.hbuc);
      root.style.setProperty('--hb-opened', prefs.hboc);
    }
    document.body.classList.toggle('tm-gap', prefs.time === 'gap');
    document.body.classList.toggle('hide-tr', !prefs.transcript);
    if (vChat) vChat.textContent = prefs.chat + 'px';
    if (vBubble) vBubble.textContent = prefs.bubble + '%';
    if (vRadius) vRadius.textContent = prefs.radius + 'px';
    if (sChat) sChat.value = prefs.chat;
    if (sBubble) sBubble.value = prefs.bubble;
    if (sRadius) sRadius.value = prefs.radius;
    if (timeSel) timeSel.value = prefs.time;
    if (fmtSel){
      if (PRESETS.indexOf(prefs.fmt) >= 0){ fmtSel.value = prefs.fmt; }
      else { fmtSel.value = '__custom__'; }
    }
    if (fmtRow) fmtRow.style.display = (fmtSel && fmtSel.value === '__custom__') ? '' : 'none';
    if (fmtCustom) fmtCustom.value = prefs.fmt;
    if (transcriptToggle) transcriptToggle.checked = prefs.transcript;
    if (hoverLayout) hoverLayout.value = prefs.hlayout;
    if (hoverTrigger) hoverTrigger.value = prefs.htrigger;
    if (colorSelf) colorSelf.value = prefs.selfc;
    if (colorOther) colorOther.value = prefs.otherc;
    if (colorHl) colorHl.value = prefs.hlc;
    if (colorHbu) colorHbu.value = prefs.hbuc;
    if (colorHbo) colorHbo.value = prefs.hboc;
    if (swSelf && swSelf.style) swSelf.style.background = prefs.selfc;
    if (swOther && swOther.style) swOther.style.background = prefs.otherc;
    if (swHl && swHl.style) swHl.style.background = prefs.hlc;
    if (swHbu && swHbu.style) swHbu.style.background = prefs.hbuc;
    if (swHbo && swHbo.style) swHbo.style.background = prefs.hboc;
    syncHoverBoxes();
    applyVoiceWidths();
    if (window.WX_APPLY_TIME_FORMAT) { try { window.WX_APPLY_TIME_FORMAT(); } catch (e) {} }
    if (window.WX_APPLY_TIMES) { try { window.WX_APPLY_TIMES(); } catch (e) {} }
    if (window.WX_REFRESH_HOVER) { try { window.WX_REFRESH_HOVER(); } catch (e) {} }
  }
  window.WX_HOVER_PREFS = function(){
    return {layout: prefs.hlayout, trigger: prefs.htrigger};
  };

  function writeEmoji(on){
    document.body.classList.toggle('no-wechat-emoji', !on);
  }
  window.WX_EMOJI_ON = emojiOn;
  writeEmoji(emojiOn);
  window.WX_SET_EMOJI = function(on){
    window.WX_EMOJI_ON = !!on;
    emojiOn = !!on;
    try { localStorage.setItem(EKEY, on ? '1' : '0'); } catch (e) {}
    writeEmoji(!!on);
  };

  applyPrefs();
  if (toggle){
    toggle.checked = emojiOn;
    toggle.addEventListener('change', function(){
      window.WX_SET_EMOJI(this.checked);
      if (window.WX_RERENDER) { try { window.WX_RERENDER(); } catch (e) {} }
    });
  }
  if (timeSel){
    timeSel.addEventListener('change', function(){
      prefs.time = this.value === 'gap' ? 'gap' : 'always';
      applyPrefs();
    });
  }
  if (fmtSel){
    fmtSel.addEventListener('change', function(){
      if (this.value === '__custom__'){
        if (fmtRow) fmtRow.style.display = '';
        if (fmtCustom) { fmtCustom.focus(); fmtCustom.select(); }
      } else {
        prefs.fmt = this.value;
        if (fmtRow) fmtRow.style.display = 'none';
      }
      applyPrefs();
    });
  }
  if (fmtCustom){
    fmtCustom.addEventListener('input', function(){
      var v = String(this.value || '').trim();
      if (!v) return;
      prefs.fmt = v;
      if (fmtSel) fmtSel.value = '__custom__';
      if (fmtRow) fmtRow.style.display = '';
      if (window.WX_APPLY_TIME_FORMAT) { try { window.WX_APPLY_TIME_FORMAT(); } catch (e) {} }
    });
  }
  function bindRange(el, key){
    if (!el) return;
    el.addEventListener('input', function(){
      prefs[key] = num(this.value, prefs[key], 0, 9999);
      applyPrefs();
    });
  }
  bindRange(sChat, 'chat');
  bindRange(sBubble, 'bubble');
  bindRange(sRadius, 'radius');

  if (revokedToggle) revokedToggle.addEventListener('change', function(){
    prefs.revoked = this.checked;
    applyPrefs();
  });
  if (transcriptToggle){
    transcriptToggle.checked = prefs.transcript;
    transcriptToggle.addEventListener('change', function(){
      prefs.transcript = !!this.checked;
      applyPrefs();
    });
  }
  if (hoverLayout){
    hoverLayout.addEventListener('change', function(){
      prefs.hlayout = this.value === 'h' ? 'h' : 'v';
      applyPrefs();
    });
  }
  if (hoverTrigger){
    hoverTrigger.addEventListener('change', function(){
      prefs.htrigger = this.value === 'click' ? 'click' : 'hover';
      applyPrefs();
    });
  }
  function bindColor(input, key, fallback){
    if (!input) return;
    input.addEventListener('input', function(){
      var v = String(this.value || '').trim();
      if (!v) return;
      if (v.charAt(0) !== '#') v = '#' + v;
      if (!/^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(v)) return;
      prefs[key] = v;
      applyPrefs();
    });
    input.addEventListener('blur', function(){
      this.value = prefs[key] || fallback;
    });
  }
  bindColor(colorSelf, 'selfc', '#B9F2B1');
  bindColor(colorOther, 'otherc', '#F0F0F2');
  bindColor(colorHl, 'hlc', '#EDF7E8');
  bindColor(colorHbu, 'hbuc', '#FA9D3B');
  bindColor(colorHbo, 'hboc', '#FDCE9D');

  if (saveBtn){
    saveBtn.addEventListener('click', function(){
      var data = {chat: prefs.chat, bubble: prefs.bubble, radius: prefs.radius,
                  time: prefs.time, fmt: prefs.fmt, emoji: emojiOn,
                  transcript: prefs.transcript, revoked: prefs.revoked, hlayout: prefs.hlayout,
                  htrigger: prefs.htrigger, selfc: prefs.selfc,
                  otherc: prefs.otherc, hlc: prefs.hlc,
                  hbuc: prefs.hbuc, hboc: prefs.hboc};
      try { localStorage.setItem(PKEY, JSON.stringify(data)); } catch (e) {}
      saveBtn.textContent = '已设为默认值';
      setTimeout(function(){ saveBtn.textContent = '设为默认值'; }, 1600);
    });
  }
  if (resetBtn){
    resetBtn.addEventListener('click', function(){
      try { localStorage.removeItem(PKEY); } catch (e) {}
      prefs.chat = num(defVal('chat', 880), 880, 520, 1500);
      prefs.bubble = num(defVal('bubble', 68), 68, 28, 92);
      prefs.radius = num(defVal('radius', 12), 12, 0, 26);
      prefs.time = defVal('time', 'always');
      prefs.fmt = defVal('timefmt', DEF_FMT);
      prefs.transcript = defVal('transcript', true) !== false;
      prefs.revoked = false;
      prefs.hlayout = (defVal('hlayout', 'v') === 'h') ? 'h' : 'v';
      prefs.htrigger = (defVal('htrigger', 'click') === 'click') ? 'click' : 'hover';
      prefs.selfc = normColor(defVal('selfc', '#B9F2B1'), '#B9F2B1');
      prefs.otherc = normColor(defVal('otherc', '#F0F0F2'), '#F0F0F2');
      prefs.hlc = normColor(defVal('hlc', '#EDF7E8'), '#EDF7E8');
      prefs.hbuc = normColor(defVal('hbuc', '#FA9D3B'), '#FA9D3B');
      prefs.hboc = normColor(defVal('hboc', '#FDCE9D'), '#FDCE9D');
      applyPrefs();
    });
  }

  if (gear && panel){
    gear.addEventListener('click', function(e){
      e.stopPropagation();
      panel.classList.toggle('on');
    });
    if (closeBtn) closeBtn.addEventListener('click', function(){ panel.classList.remove('on'); });
    document.addEventListener('click', function(e){
      if (!panel.classList.contains('on')) return;
      if (panel.contains(e.target) || gear.contains(e.target)) return;
      panel.classList.remove('on');
    });
  }
})();
"""

# 应用微信表情 token（文字 → Unicode）。只在开启时调用。
EMOJI_JS = r"""
(function(){
  var MAP = __EMOJI_MAP__;
  // 英文 token 大小写不敏感（[smile] / [Smile] 都认）；中文保持原样。
  var LOWER = {};
  for (var k in MAP) {
    if (Object.prototype.hasOwnProperty.call(MAP, k)) {
      LOWER[k.toLowerCase()] = MAP[k];
    }
  }
  var RE = /\[[^\[\]\n]{1,32}\]/g;
  window.WX_APPLY_EMOJI = function(root){
    if (!window.WX_EMOJI_ON || !root) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    var nodes = [], n;
    while ((n = walker.nextNode())) nodes.push(n);
    for (var i = 0; i < nodes.length; i++) {
      var t = nodes[i].nodeValue;
      if (!t || t.indexOf('[') < 0) continue;
      var out = '', last = 0, m;
      RE.lastIndex = 0;
      while ((m = RE.exec(t))) {
        var key = m[0];
        var val = MAP[key] || MAP[key.toLowerCase()] || LOWER[key.toLowerCase()];
        if (!val) continue;
        out += t.slice(last, m.index) + val;
        last = m.index + key.length;
      }
      if (out) nodes[i].nodeValue = out + t.slice(last);
    }
  };
})();
""".replace("__EMOJI_MAP__", emoji_map_json())

LIGHTBOX_JS = r"""
window.WX_LIGHTBOX = function(box, img, video, selector, scopeFor, loadMore){
  if (!box || !img) return;
  var origin, scope, scale = 1, x = 0, y = 0, drag, stepping = false, version = 0;
  function paint(){
    img.style.transform = 'translate(' + x + 'px,' + y + 'px) scale(' + scale + ')';
    img.classList.toggle('zoomed', scale > 1);
  }
  function reset(){
    scale = 1; x = 0; y = 0; drag = null;
    img.classList.remove('dragging');
    paint();
  }
  function stopVideo(){
    if (video && !video.hidden){
      video.pause();
      video.removeAttribute('src');
      video.load();
      video.hidden = true;
    }
  }
  function show(node){
    if (!node) return;
    stopVideo();
    origin = node;
    img.hidden = false;
    img.src = node.getAttribute('data-full') || node.getAttribute('src');
    reset();
    box.classList.add('on');
  }
  function close(){
    version++;
    box.classList.remove('on');
    origin = null;
    img.removeAttribute('src');
    stopVideo();
  }
  function step(dir, stamp){
    if (!origin || stamp !== version) return Promise.resolve();
    var nodes = Array.from(scope.querySelectorAll(selector)).filter(function(n){
      return n.getClientRects().length;
    });
    var index = nodes.indexOf(origin);
    if (index < 0) return Promise.resolve();
    var next = nodes[index + dir];
    if (next){ show(next); return Promise.resolve(); }
    return Promise.resolve(loadMore && loadMore(dir, scope)).then(function(more){
      if (more) return step(dir, stamp);
    });
  }
  document.addEventListener('click', function(e){
    var node = e.target;
    if (node.matches && node.matches(selector)){
      e.preventDefault();
      e.stopPropagation();
      version++;
      scope = scopeFor(node);
      show(node);
    } else if (video && node.getAttribute && node.getAttribute('data-video')){
      e.preventDefault();
      e.stopPropagation();
      version++;
      origin = null;
      img.hidden = true;
      img.removeAttribute('src');
      video.hidden = false;
      video.src = node.getAttribute('data-video');
      box.classList.add('on');
      video.play().catch(function(){});
    }
  }, true);
  box.addEventListener('click', function(e){ if (e.target === box) close(); });
  box.addEventListener('wheel', function(e){
    if (!origin) return;
    e.preventDefault();
    if (!e.deltaY) return;
    var next = Math.min(8, Math.max(1, scale * (e.deltaY < 0 ? 1.18 : 1 / 1.18)));
    if (next === scale) return;
    var r = img.getBoundingClientRect(), ratio = 1 - next / scale;
    x = next === 1 ? 0 : x + ratio * (e.clientX - r.left - r.width / 2);
    y = next === 1 ? 0 : y + ratio * (e.clientY - r.top - r.height / 2);
    scale = next;
    paint();
  }, {passive: false});
  img.addEventListener('pointerdown', function(e){
    if (scale <= 1 || e.button !== 0) return;
    e.preventDefault();
    img.setPointerCapture(e.pointerId);
    drag = [x - e.clientX, y - e.clientY];
    img.classList.add('dragging');
  });
  img.addEventListener('pointermove', function(e){
    if (!drag) return;
    x = drag[0] + e.clientX; y = drag[1] + e.clientY;
    paint();
  });
  img.addEventListener('lostpointercapture', function(){
    drag = null;
    img.classList.remove('dragging');
  });
  img.addEventListener('dragstart', function(e){ e.preventDefault(); });
  document.addEventListener('keydown', function(e){
    if (!box.classList.contains('on')) return;
    if (e.key === 'Escape'){ close(); e.stopImmediatePropagation(); return; }
    if (!origin || (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight')) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (stepping) return;
    stepping = true;
    step(e.key === 'ArrowLeft' ? -1 : 1, version).finally(function(){ stepping = false; });
  }, true);
};
"""

CHAT_JS = LIGHTBOX_JS + r"""
(function(){
  var META = window.WX_META || {};
  var MODE = META.mode || 'single';          // single | continuous（daily 旧页面仅兼容读取）
  var DATA = window.WX_DATA || [];
  var DAYS = window.WX_DAYS || [];
  var list = document.getElementById('list');
  var botSentinel = document.getElementById('sentinel');
  var topSentinel = document.getElementById('topSentinel');
  var q = document.getElementById('q');
  var qFrom = document.getElementById('qFrom');
  var qTo = document.getElementById('qTo');
  var qBtn = document.getElementById('qBtn');
  var qClear = document.getElementById('qClear');
  var results = document.getElementById('results');
  var hit = document.getElementById('hit');
  var tq = document.getElementById('tq');
  var jumpBtn = document.getElementById('jump');
  var box = document.getElementById('lightbox');
  var boxImg = document.getElementById('lightboxImg');
  var fwdBox = document.getElementById('fwdModal');
  var fwdTitle = document.getElementById('fwdTitle');
  var fwdBody = document.getElementById('fwdBody');
  var detailBox = document.getElementById('detailModal');
  var detailTitle = document.getElementById('detailTitle');
  var detailBody = document.getElementById('detailBody');
  var audio = document.getElementById('wxAudio');
  var BATCH = 100;
  var searchDesc = false;
  var hitRows = [], hitShown = 0, hitKw = '', hitBound = false;
  var HIT_CHUNK = 200;

  if (!list) return;

  function fmtCount(n){ return (n || 0).toLocaleString('zh-CN'); }
  function applyEmoji(el){
    if (window.WX_APPLY_EMOJI) { try { window.WX_APPLY_EMOJI(el); } catch (e) {} }
  }
  function el(tag, cls){
    var d = document.createElement(tag || 'div');
    if (cls) d.className = cls;
    return d;
  }
  function nearest(node, cls){
    while (node && node.nodeType === 1){
      if (node.classList && node.classList.contains(cls)) return node;
      node = node.parentNode;
    }
    return null;
  }

  // ======================= 单条消息 → DOM =======================
  function postProcess(el){
    if (!el) return;
    applyEmoji(el);
    var cards = el.querySelectorAll ? el.querySelectorAll('.fwd') : [];
    for (var i = 0; i < cards.length; i++) buildFwd(cards[i]);
  }

  function buildFwd(card){
    if (!card || card.getAttribute('data-ready') === '1') return;
    var holder = card.querySelector('script.fwd-json');
    if (!holder) return;
    var data = null;
    try { data = JSON.parse(holder.textContent || '{}'); } catch (e) { data = null; }
    if (!data) return;
    card.setAttribute('data-ready', '1');
    var lines = card.querySelector('.fwd-lines');
    var more = card.querySelector('.fwd-more');
    var items = data.l || [];
    if (lines){
      var n = Math.min(5, items.length);
      for (var i = 0; i < n; i++){
        var it = fwdItem(items[i]);
        if (it.rec){
          lines.appendChild(buildSubCard(it.rec, it));
          continue;
        }
        var d = el('div', 'fwd-li');
        var who = document.createElement('b');
        who.textContent = (it.n || '') + ': ';
        d.appendChild(who);
        var t = document.createElement('span');
        t.textContent = it.i ? (it.x || '[图片]') : (it.x || '');
        d.appendChild(t);
        lines.appendChild(d);
      }
    }
    // 用户要求：只保留“共 n 条”，不再显示“· 点击查看全部”
    if (more) more.textContent = '共 ' + items.length + ' 条';
    card._wxFwd = data;
  }

  // 嵌套的转发聊天记录：卡片里再显示一个小转发框（标题 + 前 5 行 + 共 n 条）
  function buildSubCard(rec, outer){
    var sub = el('div', 'fwd-sub');
    sub.setAttribute('role', 'button');
    sub.setAttribute('tabindex', '0');
    sub._wxRec = rec;
    var title = el('div', 'fwd-t');
    title.textContent = rec.t || '转发的聊天记录';
    sub.appendChild(title);
    var lines = el('div', 'fwd-lines');
    var items = rec.l || [];
    var n = Math.min(5, items.length);
    for (var i = 0; i < n; i++){
      var it = fwdItem(items[i]);
      if (it.rec){
        lines.appendChild(buildSubCard(it.rec, it));
        continue;
      }
      var d = el('div', 'fwd-li');
      var who = document.createElement('b');
      who.textContent = (it.n || '') + ': ';
      d.appendChild(who);
      var t = document.createElement('span');
      t.textContent = it.i ? (it.x || '[图片]') : (it.x || '');
      d.appendChild(t);
      lines.appendChild(d);
    }
    if (outer && outer.n){
      sub.setAttribute('title', (outer.n || '') + (outer.t ? ' · ' + outer.t : ''));
    }
    sub.appendChild(lines);
    var more = el('div', 'fwd-more');
    more.textContent = '共 ' + (rec.l || []).length + ' 条';
    sub.appendChild(more);
    return sub;
  }

  // 转发记录里的一条：新格式是对象 {n,t,x,i,s,miss,...}，兼容旧格式 [谁, 时间, 内容]
  function fwdItem(it){
    if (!it) return {n: '', t: '', x: ''};
    if (it.n !== undefined || it.x !== undefined || it.i !== undefined) return it;
    if (it.length !== undefined) return {n: it[0] || '', t: it[1] || '', x: it[2] || ''};
    return {n: '', t: '', x: ''};
  }

  function rowsIn(container){
    if (!container || !container.querySelectorAll) return [];
    var out = [], nodes = container.querySelectorAll('.row,.multi');
    for (var i = 0; i < nodes.length; i++) out.push(nodes[i]);
    return out;
  }

  // ======================= 视角切换（单聊对调 / 群聊任选成员） =======================
  // 导出时 META.members = [{id, name, self}]，每条消息记录带 s（是否本人）和
  // u（发送者 wxid）。切换视角只改行的 .me 类（CSS 负责气泡颜色和左右），
  // 不重新渲染、不改变任何尺寸 → 页面不会抖，也不需要重新读 days/*.js。
  var MEMBERS = (META.members && META.members.length) ? META.members.slice() : [];
  var SELF_ID = META.self || '__self__';
  var viewAs = SELF_ID;
  var viewSel = document.getElementById('viewAs');
  var viewRow = document.getElementById('viewAsRow');
  var VIEW_KEY = 'wx_view_as_' + (META.username || '');

  function rowIsMine(row){
    if (!row || !row.getAttribute) return false;
    if (viewAs === SELF_ID || !viewAs) return row.getAttribute('data-me') === '1';
    return (row.getAttribute('data-sender') || '') === viewAs;
  }
  function styleRowPerspective(row){
    if (!row || !row.classList) return;
    row.classList.toggle('me', rowIsMine(row));
    var who = row.querySelector ? row.querySelector('.who') : null;
    if (who){
      var orig = who.getAttribute('data-who') || who.textContent || '';
      who.textContent = (row.getAttribute('data-me') === '1' && viewAs !== SELF_ID)
        ? '我（本账号）' : orig;
    }
  }
  function applyPerspective(){
    var rows = rowsIn(list);
    for (var i = 0; i < rows.length; i++) styleRowPerspective(rows[i]);
    hideHoverBar();
  }
  function initPerspective(){
    if (!MEMBERS.length || !viewSel || !viewRow) return;
    for (var i = 0; i < MEMBERS.length; i++){
      var mem = MEMBERS[i] || {};
      var opt = document.createElement('option');
      opt.value = mem.id || ('m' + i);
      var nm = mem.name || mem.id || '?';
      opt.textContent = mem.self ? (nm === '我' ? '我（本人）' : nm + '（我）') : nm;
      viewSel.appendChild(opt);
    }
    viewRow.style.display = '';
    try {
      var saved = localStorage.getItem(VIEW_KEY);
      if (saved){
        for (var j = 0; j < MEMBERS.length; j++){
          if (MEMBERS[j] && MEMBERS[j].id === saved){ viewAs = saved; break; }
        }
      }
    } catch (e) {}
    viewSel.value = viewAs;
    viewSel.addEventListener('change', function(){
      viewAs = this.value || SELF_ID;
      try { localStorage.setItem(VIEW_KEY, viewAs); } catch (e) {}
      applyPerspective();
    });
  }
  // 供页面/调试直接切换（和下拉框等价）
  window.WX_VIEW_AS = function(id){
    viewAs = id || SELF_ID;
    try { localStorage.setItem(VIEW_KEY, viewAs); } catch (e) {}
    if (viewSel) viewSel.value = viewAs;
    applyPerspective();
  };
  window.WX_GET_VIEW_AS = function(){ return viewAs; };

  // ---------------- 时间显示方式（设置里可切换） ----------------
  function markRow(row, ctx){
    if (!window.WX_SHOW_REVOKED && row.classList.contains('revoked-row')) return;
    var t = parseInt(row.getAttribute('data-t') || '0', 10) || 0;
    var d = row.getAttribute('data-d') || '';
    var hide = false;
    if (ctx.day === d && t >= ctx.t && (t - ctx.t) < 300) hide = true;
    var mt = row.querySelector ? row.querySelector('.mt') : null;
    var st = row.querySelector ? row.querySelector('.st') : null;
    if (mt) mt.classList.toggle('gh', hide);
    if (st) st.classList.toggle('gh', hide);
    if (t) ctx.t = t;
    if (d) ctx.day = d;
  }
  function markRange(nodes, ctx){
    for (var i = 0; i < nodes.length; i++) markRow(nodes[i], ctx);
  }
  var TIME_CTX = {t: 0, day: ''};
  window.WX_APPLY_TIMES = function(){
    var ctx = {t: 0, day: ''};
    var nodes = rowsIn(list);
    for (var i = 0; i < nodes.length; i++) markRow(nodes[i], ctx);
    TIME_CTX = ctx;
  };

  // ---------------- 立即跳转（不要平滑滚动动画），到达后高亮 ----------------
  var jumpAnchor = null;
  function cancelJumpAnchor(){ jumpAnchor = null; }
  function highlight(row){
    if (!row || !row.classList) return;
    row.classList.add('hl');
    setTimeout(function(){ try { row.classList.remove('hl'); } catch (e) {} }, 1500);
  }
  function anchorJump(row){
    // 跳过去以后，上下的图片/前一天的日期数据还会懒加载；如果这时页面高度变化，
    // 目标就会被顶走（用户看到的“跳到了但很快又变掉”）。这里在 1.2 秒内把目标
    // 钉在原来的屏幕位置，用户一旦自己滚动/按键就立刻放手。
    var anchor = {row: row, top: 0, until: Date.now() + 1200};
    var r0 = null;
    try { r0 = row.getBoundingClientRect(); } catch (e) { r0 = null; }
    if (!r0) return;
    anchor.top = r0.top;
    jumpAnchor = anchor;
    function tick(){
      if (jumpAnchor !== anchor) return;
      var r = null;
      try { r = row.getBoundingClientRect(); } catch (e) { r = null; }
      if (r){
        var diff = r.top - anchor.top;
        if (Math.abs(diff) > 2 && window.scrollBy) window.scrollBy(0, diff);
      }
      if (Date.now() < anchor.until){
        if (typeof requestAnimationFrame === 'function') requestAnimationFrame(tick);
        else setTimeout(tick, 30);
      } else if (jumpAnchor === anchor) {
        jumpAnchor = null;
      }
    }
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(tick);
    else setTimeout(tick, 16);
  }
  function scrollThenHighlight(row){
    if (!row) return Promise.resolve(false);
    if (!window.WX_SHOW_REVOKED && row.classList.contains('revoked-row')){
      info('这条消息已撤回，可在显示设置中开启查看');
      return Promise.resolve(false);
    }
    // behavior:auto = 浏览器默认的瞬时跳转；不要再使用 smooth。
    try { row.scrollIntoView({behavior: 'auto', block: 'center'}); }
    catch (e) { try { row.scrollIntoView(); } catch (e2) {} }
    requestAnimationFrame(function(){ highlight(row); anchorJump(row); });
    return Promise.resolve(true);
  }
  if (window.addEventListener){
    window.addEventListener('wheel', cancelJumpAnchor, {passive: true});
    window.addEventListener('touchstart', cancelJumpAnchor, {passive: true});
  }
  document.addEventListener('keydown', function(e){
    var k = e.key;
    if (k === 'ArrowUp' || k === 'ArrowDown' || k === 'PageUp' || k === 'PageDown'
        || k === 'Home' || k === 'End' || k === ' ') cancelJumpAnchor();
  });

  // ======================= 图片大图 / 转发弹窗 / 语音播放器 =======================
  window.WX_LIGHTBOX(box, boxImg, document.getElementById('lightboxVideo'),
    'img.pic, img.sticker-img, img.qi, img.fwd-img',
    function(img){ return (fwdBody && fwdBody.contains(img)) ? fwdBody : list; },
    function(dir, scope){
      if (scope !== list) return false;
      if (MODE === 'continuous'){
        if (loading || firstD < 0) return false;
        loading = true;
        var page = dir < 0 ? prependDay(firstD - 1) : appendDay(lastD + 1);
        return page.finally(function(){ loading = false; });
      }
      if (dir < 0 || rendered >= cur.length) return false;
      renderBatchLocal();
      return true;
    });
  document.addEventListener('keydown', function(e){
    if (e.key !== 'Escape') return;
    if (fwdBox) fwdBox.classList.remove('on');
    if (detailBox) detailBox.classList.remove('on');
    if (hoverBar) hoverBar.classList.remove('on');
  });

  function openFwd(card){
    if (!fwdBox || !card) return;
    buildFwd(card);
    if (card._wxFwd) openFwdData(card._wxFwd);
  }
  function openFwdData(data){
    if (!fwdBox || !data) return;
    if (fwdTitle) fwdTitle.textContent = data.t || '转发的聊天记录';
    if (fwdBody){
      fwdBody.innerHTML = '';
      var items = data.l || [];
      for (var i = 0; i < items.length; i++){
        var it = fwdItem(items[i]);
        if (it.rec){
          // 嵌套转发：也是一个转发框，点开再看里面的全部内容
          fwdBody.appendChild(buildSubCard(it.rec, it));
          continue;
        }
        var row = el('div', 'mi');
        var who = el('div', 'mn'); who.textContent = it.n || '';
        var txt = el('div', 'mx');
        if (it.i){
          // 转发记录里的图片：和小图/大图完全同一套（点开进灯箱）
          var im = document.createElement('img');
          im.className = 'fwd-img';
          im.src = it.i;
          im.setAttribute('data-full', it.i);
          im.alt = '转发的图片';
          im.setAttribute('loading', 'lazy');
          txt.appendChild(im);
          if (it.x && it.x !== '[图片]'){
            var cap = el('div');
            cap.textContent = it.x;
            txt.appendChild(cap);
          }
        } else if (it.miss){
          var miss = el('span', 'fwd-imiss');
          miss.textContent = (it.x || '[图片]') + '（本机没有缓存）';
          txt.appendChild(miss);
        } else {
          txt.textContent = it.x || '';
          if (it.u){
            var a = document.createElement('a');
            a.href = it.u;
            a.target = '_blank';
            a.rel = 'noreferrer';
            a.textContent = '打开链接';
            txt.appendChild(document.createElement('br'));
            txt.appendChild(a);
          }
        }
        var tm = el('div', 'mtime'); tm.textContent = it.t || '';
        row.appendChild(who); row.appendChild(txt); row.appendChild(tm);
        fwdBody.appendChild(row);
      }
    }
    fwdBox.classList.add('on');
  }
  if (fwdBox){
    fwdBox.addEventListener('click', function(e){
      if (e.target === fwdBox) { fwdBox.classList.remove('on'); return; }
      // 弹窗里的嵌套转发卡片：再开一层（用同一个弹窗，显示内层内容）
      var sub = nearest(e.target, 'fwd-sub');
      if (sub && sub._wxRec){
        e.preventDefault();
        e.stopPropagation();
        openFwdData(sub._wxRec);
      }
    });
    var fwdClose = document.getElementById('fwdClose');
    if (fwdClose) fwdClose.addEventListener('click', function(){ fwdBox.classList.remove('on'); });
  }

  // ======================= 气泡悬浮菜单（被引 / 详细信息 …） =======================
  // 鼠标移到任意消息气泡上 → 出现一个选项列表。列表里显示哪些选项由左上角设置
  // 里的勾选决定（localStorage: wx_hover_actions_v1），以后加新选项只要在
  // HOVER_LABELS 里加一条 + 设置面板加一个 checkbox。
  var HOVER_LABELS = {quote: '被引', detail: '详细信息'};
  var hoverBar = null, hoverRow = null, hoverTimer = null;

  function hoverPrefs(){
    if (window.WX_HOVER_PREFS){
      try { return window.WX_HOVER_PREFS() || {}; } catch (e) {}
    }
    return {layout: 'v', trigger: 'hover'};
  }

  function ensureHoverBar(){
    if (hoverBar) return hoverBar;
    hoverBar = el('div', 'hovertools');
    hoverBar.setAttribute('role', 'menu');
    if (document.body) document.body.appendChild(hoverBar);
    hoverBar.addEventListener('mouseenter', function(){ clearTimeout(hoverTimer); });
    hoverBar.addEventListener('mouseleave', function(){
      if (hoverPrefs().trigger === 'click') return;
      clearTimeout(hoverTimer);
      hoverTimer = setTimeout(hideHoverBar, 180);
    });
    hoverBar.addEventListener('click', function(e){
      var b = e.target;
      if (!b || !b.getAttribute) return;
      var act = b.getAttribute('data-act');
      var row = hoverRow;
      if (!act || !row) return;
      e.preventDefault();
      e.stopPropagation();
      hideHoverBar();
      doHoverAction(act, row);
    });
    return hoverBar;
  }
  function hoverActs(){
    if (window.WX_HOVER_ACTIONS){
      try { return window.WX_HOVER_ACTIONS() || []; } catch (e) {}
    }
    return ['quote', 'detail'];
  }
  function hideHoverBar(){
    clearTimeout(hoverTimer);
    if (hoverBar) hoverBar.classList.remove('on');
  }
  function showHoverBar(row, ev){
    var acts = hoverActs();
    if (!row || !acts.length){ hideHoverBar(); return; }
    var bar = ensureHoverBar();
    var hp = hoverPrefs();
    bar.innerHTML = '';
    for (var i = 0; i < acts.length; i++){
      var label = HOVER_LABELS[acts[i]];
      if (!label) continue;
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      b.setAttribute('data-act', acts[i]);
      bar.appendChild(b);
    }
    if (!bar.children || !bar.children.length){ hideHoverBar(); return; }
    hoverRow = row;
    bar.classList.toggle('h', hp.layout === 'h');
    bar.classList.add('on');
    // 关键：用**气泡本身**的矩形，而不是整行的矩形。整行横跨整个聊天区，
    // 所以以前“对方的气泡挂最右端”实际是挂到屏幕右边、离气泡很远。
    var anchorEl = bubbleElOf(row);
    var r = null;
    try { r = (anchorEl || row).getBoundingClientRect(); } catch (e) { r = null; }
    if (!r) return;
    var bw = bar.offsetWidth || 92, bh = bar.offsetHeight || 34;
    var vw = window.innerWidth || 1024, vh = window.innerHeight || 800;
    var left, top;
    if (hp.trigger === 'click' && ev && typeof ev.clientX === 'number'){
      // 点击显示：列表左上角就在鼠标点击的位置
      left = ev.clientX;
      top = ev.clientY;
    } else if (row.classList && row.classList.contains('me')){
      // 悬停显示：自己的气泡挂在最左端（远端）
      left = r.left - bw - 8;
      top = r.top;
    } else {
      // 悬停显示：对方的气泡挂在最右端（远端）
      left = r.right + 8;
      top = r.top;
    }
    if (hp.trigger !== 'click'){
      // 放不下就翻到另一侧，绝不让列表跑出屏幕
      if (left < 8) left = r.right + 8;
      if (left + bw > vw - 8) left = r.left - bw - 8;
      if (top + bh > vh - 8) top = vh - bh - 8;
    }
    left = Math.max(8, Math.min(left, vw - bw - 8));
    top = Math.max(8, Math.min(top, vh - bh - 8));
    bar.style.left = Math.round(left) + 'px';
    bar.style.top = Math.round(top) + 'px';
  }
  function hoverRowOf(target){
    var node = target;
    while (node && node.nodeType === 1){
      if (node.getAttribute && node.getAttribute('data-i') !== null
          && node.getAttribute('data-t') !== null){
        return node;
      }
      node = node.parentNode;
    }
    return null;
  }
  // 一条消息里真正“看得见的气泡/图片/卡片”元素：用来判断鼠标是不是在气泡上，
  // 以及把悬浮列表贴到气泡的远端。只读 getBoundingClientRect，不改布局。
  var BUBBLE_SEL = '.bubble,.pic,.sticker-wrap,.card,.hb,.namecard,.fwd,.video,.voiceline';
  function bubbleElOf(row){
    if (!row || !row.querySelector) return null;
    var node = row.querySelector(BUBBLE_SEL);
    return node || row.querySelector('.body') || row;
  }
  function bubbleAncestor(node){
    while (node && node.nodeType === 1){
      if (node.classList && (node.classList.contains('bubble') || node.classList.contains('pic')
          || node.classList.contains('sticker-wrap') || node.classList.contains('card')
          || node.classList.contains('fwd') || node.classList.contains('video')
          || node.classList.contains('voiceline'))){
        return node;
      }
      node = node.parentNode;
    }
    return null;
  }
  function hitBubble(row, x, y){
    if (!row || !row.querySelectorAll) return false;
    var nodes = row.querySelectorAll(BUBBLE_SEL);
    for (var i = 0; i < nodes.length; i++){
      var r = nodes[i].getBoundingClientRect();
      if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom) return true;
    }
    return false;
  }
  // 引用块 / 转发卡片 / 语音条 / 图片 / 链接这些自己有点击行为，别触发悬浮菜单
  function hoverTarget(target, x, y){
    var node = target;
    while (node && node.nodeType === 1){
      if (node.classList && (node.classList.contains('quote')
          || node.classList.contains('fwd') || node.classList.contains('fwd-sub')
          || node.classList.contains('vplay') || node.classList.contains('vtrack')
          || node.classList.contains('pic') || node.classList.contains('sticker-img')
          || node.classList.contains('qi'))){
        return null;
      }
      if (node.tagName && /^(A|BUTTON|INPUT|SELECT|TEXTAREA)$/.test(node.tagName)) return null;
      node = node.parentNode;
    }
    var row = hoverRowOf(target);
    if (!row) return null;
    // 只有点在/悬停在气泡（图片、卡片、语音条）上才显示；点这一行的空白处不算。
    if (typeof x === 'number' && typeof y === 'number' && !hitBubble(row, x, y)) return null;
    return row;
  }
  document.addEventListener('mouseover', function(e){
    if (hoverPrefs().trigger !== 'hover') return;
    var row = hoverTarget(e.target, e.clientX, e.clientY);
    if (!row) return;
    clearTimeout(hoverTimer);
    if (row === hoverRow && hoverBar && hoverBar.classList.contains('on')) return;
    hoverTimer = setTimeout(function(){ showHoverBar(row); }, 130);
  });
  document.addEventListener('mouseout', function(e){
    if (hoverPrefs().trigger !== 'hover') return;
    var to = e.relatedTarget;
    if (to && hoverBar && hoverBar.contains && hoverBar.contains(to)) return;
    if (to && bubbleAncestor(to)) return;      // 还在同一个气泡内部移动
    clearTimeout(hoverTimer);
    hoverTimer = setTimeout(hideHoverBar, 200);
  });
  document.addEventListener('click', function(e){
    if (hoverPrefs().trigger !== 'click') return;
    if (hoverBar && hoverBar.contains && hoverBar.contains(e.target)) return;
    var row = hoverTarget(e.target, e.clientX, e.clientY);
    if (!row){ hideHoverBar(); return; }
    showHoverBar(row, e);
  });
  if (window.addEventListener){
    window.addEventListener('scroll', function(){ hideHoverBar(); }, {passive: true});
  }
  window.WX_REFRESH_HOVER = function(){ hideHoverBar(); hoverRow = null; };

  function recordOf(row){
    if (!row) return null;
    var dk = row.getAttribute('data-d') || '';
    var ri = parseInt(row.getAttribute('data-i') || '-1', 10);
    if (ri < 0) return null;
    if (MODE === 'continuous'){
      var arr = dayData[dk];
      if (arr && arr[ri]) return arr[ri];
      return null;
    }
    if (cur && cur[ri]) return cur[ri];
    if (DATA && DATA[ri]) return DATA[ri];
    return null;
  }

  function doHoverAction(act, row){
    var rec = recordOf(row);
    if (act === 'quote'){
      showQuotedBy(row.getAttribute('data-sid') || (rec && rec.sid) || '');
      return;
    }
    if (act === 'detail'){
      showDetail(rec, row);
      return;
    }
  }

  // ---------------- 被引：谁引用了这条消息 ----------------
  var quotesPromise = null;
  function ensureQuotes(){
    if (window.WX_QUOTES) return Promise.resolve(window.WX_QUOTES);
    if (quotesPromise) return quotesPromise;
    quotesPromise = new Promise(function(res){
      var s = document.createElement('script');
      s.src = META.quotesfile || 'quotes.js';
      s.async = true;
      s.onload = function(){ res(window.WX_QUOTES || {}); };
      s.onerror = function(){ res(null); };
      (document.head || document.body || document.documentElement).appendChild(s);
    });
    return quotesPromise;
  }
  function jumpToEntry(dk, idx){
    hideBack();
    idx = parseInt(idx, 10);
    if (isNaN(idx)) idx = -1;
    if (MODE === 'continuous'){
      if (dk && dayIndexOf(dk) >= 0 && idx >= 0){ revealDayKey(dk, idx); return; }
      if (idx >= 0 && dayData[dk] && dayData[dk][idx]){ revealDayKey(dk, idx); return; }
      info('这条消息不在导出范围内');
      return;
    }
    if (idx >= 0) revealLocal(idx);
  }
  function renderHitList(title, entries, emptyText){
    if (!results) return;
    results.innerHTML = '';
    var head = el('div', 'rh');
    var b = document.createElement('b');
    b.textContent = title;
    head.appendChild(b);
    var span = document.createElement('span');
    span.textContent = (entries && entries.length)
      ? ('共 ' + fmtCount(entries.length) + ' 条') : (emptyText || '0 条');
    head.appendChild(span);
    var cl = el('button', 'btn');
    cl.textContent = '关闭';
    cl.addEventListener('click', function(){ closeResults(); });
    head.appendChild(cl);
    results.appendChild(head);
    for (var i = 0; i < (entries || []).length; i++){
      (function(en){
        var r = el('div', 'ri');
        var meta = el('div', 'rm');
        var who = en[2] || '（未知）';
        var tm = (typeof window.WX_FMT_TIME === 'function' && en[3])
          ? window.WX_FMT_TIME(en[3]) : '';
        meta.textContent = who + (tm ? ' · ' + tm : '')
          + (en[0] ? ' · ' + dayLabelOf(en[0]) : '');
        var tx = el('div', 'rtx');
        tx.textContent = en[4] || '';
        r.appendChild(meta);
        r.appendChild(tx);
        r.addEventListener('click', function(){
          closeResults();
          jumpToEntry(en[0], en[1]);
        });
        results.appendChild(r);
      })(entries[i]);
    }
    openResults();
  }
  function showQuotedBy(sid){
    sid = String(sid || '');
    if (!sid){ info('这条消息没有服务器消息号，无法查引用'); return; }
    info('正在查引用…');
    ensureQuotes().then(function(map){
      if (!map){ info('没有 quotes.js（这个导出没生成引用索引）'); return; }
      var list = (map[sid] || []).filter(function(entry){
        return window.WX_SHOW_REVOKED || !entry[5];
      });
      info('被引用 ' + list.length + ' 次');
      renderHitList('被引用这条消息的消息', list,
                    '没有消息引用这条（同一条消息被转发出去不算）');
    });
  }

  // ---------------- 详细信息：这条消息的原始导出信息 ----------------
  var DETAIL_ORDER = ['lid', 'sid', 'lt', 'base', 'sub', 'ss', 'ts', 'snd', 'usr', 'k', 'at',
                      'dur', 'sz', 'md5', 'img', 'full', 'vid', 'poster', 'voice', 'stk', 'file',
                      'thumb', 'miss', 'live', 'hbtitle', 'hbopen', 'hblink', 'hbbg', 'hbbgurl',
                      'hbsendid', 'ncname', 'ncalias', 'ncuser', 'ncavatar',
                      'ref', 'fwd', 'rec', 'text', 'tr', 'raw'];
  var DETAIL_LABEL = {
    lid: '本地消息号（local_id）', sid: '服务器消息号（server_id）',
    lt: 'local_type（原始 64 位）', base: '基础类型', sub: '子类型',
    ss: 'sort_seq（毫秒时间戳）', ts: '发送时间（unix 秒）', snd: '发送者', usr: '发送者 wxid',
    k: '消息类别', at: 'appmsg 类型', dur: '时长（毫秒）', sz: '媒体文件字节数',
    md5: '媒体 md5', img: '图片文件', full: '原图文件', vid: '视频文件', poster: '视频封面',
    voice: '语音文件', stk: '表情文件', file: '聊天附件', thumb: '只有缩略图',
    miss: '本机没有', live: '实况信息', ref: '引用的消息', fwd: '转发的聊天记录',
    rec: '撤回后恢复', text: '正文', tr: '语音转文字', raw: '原始内容（数据保留）',
    hbtitle: '红包祝福语', hbopen: '红包已开封', hblink: '红包链接',
    hbbg: '红包背景图片（本地导出）', hbbgurl: '红包背景图片（原始链接）',
    hbsendid: '红包 sendid', ncname: '名片昵称', ncalias: '名片微信号',
    ncuser: '名片原始 username', ncavatar: '名片头像'
  };
  var MEDIA_KEYS = {img: 1, full: 1, vid: 1, poster: 1, voice: 1, stk: 1, file: 1,
                    hbbg: 1, ncavatar: 1, hblink: 1, hbbgurl: 1};
  function fmtBytes(n){
    n = parseInt(n, 10) || 0;
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
    return (n / 1024 / 1024).toFixed(2) + ' MB';
  }
  function detailCell(key, val){
    var td = el('td');
    if (val === undefined || val === null) return td;
    if (key === 'ts' || key === 'ss'){
      var sec = parseInt(val, 10) || 0;
      if (key === 'ss') sec = Math.floor(sec / 1000);
      td.textContent = (window.WX_FMT_TIME ? window.WX_FMT_TIME(sec) : '')
        + '（' + String(val) + '）';
      return td;
    }
    if (key === 'sz'){ td.textContent = fmtBytes(val); return td; }
    if (key === 'hbopen'){ td.textContent = (parseInt(val, 10) ? '是' : '否'); return td; }
    var address = String(val).replace(/[\u0000-\u0020]+/g, '');
    if (MEDIA_KEYS[key] && (!/^[a-z][a-z0-9+.-]*:/i.test(address)
        || /^(?:https?|weixin|wxpay):\/\//i.test(address))){
      var a = document.createElement('a');
      a.href = String(val).trim();
      a.target = '_blank';
      a.rel = 'noreferrer';
      a.textContent = String(val);
      td.appendChild(a);
      return td;
    }
    if (key === 'thumb' || key === 'rec' || key === 'miss'){
      td.textContent = (key === 'miss') ? String(val) : '是';
      return td;
    }
    if (typeof val === 'object'){
      td.textContent = JSON.stringify(val, null, 1);
      return td;
    }
    td.textContent = String(val);
    return td;
  }
  function showDetail(rec, row){
    if (!detailBox) return;
    if (detailTitle) detailTitle.textContent = '详细信息';
    if (!detailBody) { detailBox.classList.add('on'); return; }
    detailBody.innerHTML = '';
    var o = (rec && rec.o && typeof rec.o === 'object') ? rec.o : {};
    var table = el('table', 'dtab');
    var shown = 0;
    function addRow(key, val, label){
      if (val === undefined || val === null || val === '') return;
      var tr = el('tr');
      var th = document.createElement('th');
      th.textContent = label || DETAIL_LABEL[key] || key;
      tr.appendChild(th);
      tr.appendChild(detailCell(key, val));
      table.appendChild(tr);
      shown++;
    }
    // 先补上页面本身就知道的字段（老导出没有 o 时也有内容看）
    var merged = {};
    for (var k in o){ if (Object.prototype.hasOwnProperty.call(o, k)) merged[k] = o[k]; }
    if (merged.ts === undefined && rec) merged.ts = rec.t;
    if (merged.sid === undefined && rec && rec.sid) merged.sid = rec.sid;
    if (merged.k === undefined && rec && rec.k) merged.k = rec.k;
    if (rec && rec.d) addRow('d', rec.d, '日期分隔');
    for (var i = 0; i < DETAIL_ORDER.length; i++){
      var key = DETAIL_ORDER[i];
      addRow(key, merged[key]);
    }
    // o 里还有没列到的键（以后新增字段）也照实显示
    for (var k2 in merged){
      if (DETAIL_ORDER.indexOf(k2) >= 0) continue;
      addRow(k2, merged[k2], k2);
    }
    detailBody.appendChild(table);
    if (!shown){
      var e = el('div', 'empty');
      e.textContent = '这条消息没有可显示的额外信息';
      detailBody.appendChild(e);
    }
    detailBox.classList.add('on');
  }
  if (detailBox){
    detailBox.addEventListener('click', function(e){
      if (e.target === detailBox) detailBox.classList.remove('on');
    });
    var detailClose = document.getElementById('detailClose');
    if (detailClose){
      detailClose.addEventListener('click', function(){ detailBox.classList.remove('on'); });
    }
  } else if (detailBody){ /* 兼容旧页面 */ }

  // ---- 语音：一个共享 audio 元素 + 自己画的进度条 / 最右侧灰色时长 ----
  var nowBox = null, dragBox = null, dragId = null;
  var HAS_POINTER = (typeof window.PointerEvent !== 'undefined')
      || (typeof document !== 'undefined' && 'onpointerdown' in document)
      || (typeof window !== 'undefined' && 'onpointerdown' in window);
  function voiceBox(target){
    return nearest(target, 'voice');
  }
  function paint(boxEl){
    if (!boxEl || !audio) return;
    var fill = boxEl.querySelector('.vfill');
    var knob = boxEl.querySelector('.vknob');
    var dur = audio.duration;
    if (!isFinite(dur) || dur <= 0) dur = parseFloat(boxEl.getAttribute('data-dur') || '0') || 0;
    var pct = dur ? Math.min(1, Math.max(0, (audio.currentTime || 0) / dur)) : 0;
    if (fill) fill.style.width = (pct * 100) + '%';
    if (knob) knob.style.left = (pct * 100) + '%';
  }
  function setPlayIcon(boxEl, playing){
    var b = boxEl && boxEl.querySelector('.vplay');
    if (b) b.innerHTML = playing ? '&#10073;&#10073;' : '&#9654;';
  }
  function stopOthers(exceptBox){
    if (nowBox && nowBox !== exceptBox) setPlayIcon(nowBox, false);
  }
  function playVoice(boxEl){
    if (!audio || !boxEl) return;
    var src = boxEl.getAttribute('data-src');
    if (!src) return;
    if (nowBox === boxEl && !audio.paused){
      audio.pause();
      setPlayIcon(boxEl, false);
      return;
    }
    stopOthers(boxEl);
    if (audio.getAttribute('src') !== src){
      audio.setAttribute('src', src);
      audio.currentTime = 0;
    }
    nowBox = boxEl;
    var p = audio.play();
    if (p && p.catch) p.catch(function(){ setPlayIcon(boxEl, false); });
    setPlayIcon(boxEl, true);
  }
  if (audio){
    audio.addEventListener('timeupdate', function(){ paint(nowBox); });
    audio.addEventListener('ended', function(){ if (nowBox) setPlayIcon(nowBox, false); });
    audio.addEventListener('error', function(){ if (nowBox) setPlayIcon(nowBox, false); });
  }
  function seekVoice(boxEl, clientX){
    if (!audio || !boxEl) return;
    var track = boxEl.querySelector('.vtrack');
    if (!track || !track.getBoundingClientRect) return;
    var r = track.getBoundingClientRect();
    var pct = r.width ? Math.min(1, Math.max(0, (clientX - r.left) / r.width)) : 0;
    var dur = audio.duration;
    if (!isFinite(dur) || dur <= 0) dur = parseFloat(boxEl.getAttribute('data-dur') || '0') || 0;
    if (dur > 0){
      try { audio.currentTime = pct * dur; } catch (e) {}
      paint(boxEl);
    }
  }
  // 拖动进度条：用 Pointer Events + setPointerCapture，指针在哪进度就跟到哪，
  // 不会再出现“禁止拖动”的鼠标指针（以前 mousedown/mousemove 会触发浏览器
  // 原生的文字选择/拖拽，浏览器给的是 not-allowed 光标，进度要等松手才跳）。
  function beginVoiceDrag(e, track){
    var vb = voiceBox(track);
    if (!vb) return;
    e.preventDefault();
    dragBox = vb;
    dragId = (e.pointerId === undefined) ? null : e.pointerId;
    if (vb.classList) vb.classList.add('drag');
    try {
      if (track.setPointerCapture && dragId !== null) track.setPointerCapture(dragId);
    } catch (err) {}
    seekVoice(vb, e.clientX);
  }
  function endVoiceDrag(){
    if (dragBox && dragBox.classList) dragBox.classList.remove('drag');
    dragBox = null;
    dragId = null;
  }
  list.addEventListener('pointerdown', function(e){
    if (e.button !== undefined && e.button !== 0) return;
    var track = nearest(e.target, 'vtrack');
    if (!track) return;
    beginVoiceDrag(e, track);
  });
  if (!HAS_POINTER){
    list.addEventListener('mousedown', function(e){
      if (e.button !== undefined && e.button !== 0) return;
      var track = nearest(e.target, 'vtrack');
      if (!track) return;
      beginVoiceDrag(e, track);
    });
  }
  document.addEventListener('pointermove', function(e){
    if (!dragBox) return;
    if (dragId !== null && e.pointerId !== undefined && e.pointerId !== dragId) return;
    seekVoice(dragBox, e.clientX);
  });
  document.addEventListener('pointerup', function(){ endVoiceDrag(); });
  document.addEventListener('pointercancel', function(){ endVoiceDrag(); });
  document.addEventListener('mousemove', function(e){
    if (dragBox && dragId === null) seekVoice(dragBox, e.clientX);
  });
  document.addEventListener('mouseup', function(){ if (dragId === null) endVoiceDrag(); });
  document.addEventListener('selectstart', function(e){
    if (dragBox) e.preventDefault();
  });
  document.addEventListener('dragstart', function(e){
    if (dragBox) e.preventDefault();
  });

  // ======================= 点击事件（引用 / 语音 / 转发） =======================
  list.addEventListener('click', function(e){
    var t = e.target;
    if (!t || (t.nodeType !== 1)) return;
    var qbox = nearest(t, 'quote');
    if (qbox){
      e.preventDefault();
      jumpToRef(qbox.getAttribute('data-ref'), qbox.getAttribute('data-refday'),
                qbox.getAttribute('data-refi'), hoverRowOf(qbox));
      return;
    }
    var sub = nearest(t, 'fwd-sub');
    if (sub && sub._wxRec){ e.preventDefault(); openFwdData(sub._wxRec); return; }
    var card = nearest(t, 'fwd');
    if (card){ e.preventDefault(); openFwd(card); return; }
    if (t.classList && t.classList.contains('vplay')){ playVoice(voiceBox(t)); return; }
  });
  list.addEventListener('keydown', function(e){
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var qbox = nearest(e.target, 'quote');
    if (!qbox) return;
    e.preventDefault();
    jumpToRef(qbox.getAttribute('data-ref'), qbox.getAttribute('data-refday'),
              qbox.getAttribute('data-refi'), hoverRowOf(qbox));
  });
  document.addEventListener('mousemove', function(e){
    if (dragBox) seekVoice(dragBox, e.clientX);
  });
  document.addEventListener('mouseup', function(){ dragBox = null; });
  document.addEventListener('touchmove', function(e){
    if (dragBox && e.touches && e.touches[0]) seekVoice(dragBox, e.touches[0].clientX);
  }, {passive: true});
  document.addEventListener('touchend', function(){ dragBox = null; });

  // ======================= 连续滚动模式 =======================
  var dayData = {}, dayWait = {}, firstD = -1, lastD = -1, loading = false;

  function dayIndexOf(key){
    for (var i = 0; i < DAYS.length; i++) if (DAYS[i].key === key) return i;
    return -1;
  }
  window.WX_DAY = function(key, recs){
    dayData[key] = recs || [];
    var ws = dayWait[key];
    if (ws){ dayWait[key] = []; for (var i = 0; i < ws.length; i++) ws[i](); }
  };
  function loadDay(key){
    if (dayData[key]) return Promise.resolve(dayData[key]);
    return new Promise(function(res){
      var w = dayWait[key] || (dayWait[key] = []);
      w.push(function(){ res(dayData[key] || []); });
      if (w.length > 1) return;
      var s = document.createElement('script');
      s.src = (META.daydir || 'days/') + key + '.js';
      s.async = true;
      s.onerror = function(){
        if (!dayData[key]){
          dayData[key] = [];
          var ws = dayWait[key] || []; dayWait[key] = [];
          for (var i = 0; i < ws.length; i++) ws[i]();
        }
      };
      (document.head || document.body || document.documentElement).appendChild(s);
    });
  }

  function isRevoked(rec){
    return rec && (rec.r || rec.k === 'revoked' || (rec.o && rec.o.rec));
  }
  function makeRow(rec, i, dayKey){
    var w = document.createElement('div');
    w.innerHTML = rec.h || '';
    var node;
    if (w.children && w.children.length > 1){
      node = el('div', 'multi');
      while (w.firstChild) node.appendChild(w.firstChild);
    } else {
      node = w.firstElementChild || el('div');
    }
    try { if (rec.id) node.id = rec.id; } catch (e) {}
    node.setAttribute('data-t', String(rec.t || 0));
    node.setAttribute('data-d', dayKey || '');
    node.setAttribute('data-i', String(i));
    if (isRevoked(rec)) node.classList.add('revoked-row');
    if (rec.sid) node.setAttribute('data-sid', rec.sid);
    if (rec.s) node.setAttribute('data-me', '1');
    if (rec.u) node.setAttribute('data-sender', rec.u);
    if (rec.sn) node.setAttribute('data-sname', rec.sn);
    styleRowPerspective(node);
    postProcess(node);
    return node;
  }

  function buildDayBlock(di){
    var d = DAYS[di] || {};
    var recs = dayData[d.key] || [];
    var frag = document.createDocumentFragment();
    var head = el('div', 'day');
    head.textContent = d.label || d.key || '';
    frag.appendChild(head);
    for (var i = 0; i < recs.length; i++) frag.appendChild(makeRow(recs[i], i, d.key));
    return frag;
  }

  function resetList(){
    list.innerHTML = '';
    firstD = -1; lastD = -1;
    TIME_CTX = {t: 0, day: ''};
  }

  function appendDay(di){
    if (di < 0 || di >= DAYS.length) return Promise.resolve(false);
    return loadDay(DAYS[di].key).then(function(){
      list.appendChild(buildDayBlock(di));
      var rows = rowsIn(list);
      markRange(rows, TIME_CTX);
      lastD = di;
      if (firstD < 0) firstD = di;
      return true;
    });
  }
  function prependDay(di){
    if (di < 0 || di >= DAYS.length) return Promise.resolve(false);
    return loadDay(DAYS[di].key).then(function(){
      var frag = buildDayBlock(di);
      var h0 = (document.body && document.body.scrollHeight) || 0;
      if (list.firstChild) list.insertBefore(frag, list.firstChild);
      else list.appendChild(frag);
      if (firstD < 0) lastD = di;
      firstD = di;
      var h1 = (document.body && document.body.scrollHeight) || 0;
      if (h1 > h0 && window.scrollBy) window.scrollBy(0, h1 - h0);
      window.WX_APPLY_TIMES();
      return true;
    });
  }

  function fillViewport(){
    if (loading || lastD < 0) return Promise.resolve();
    var h = (document.body && document.body.scrollHeight) || 0;
    var room = h - ((window.scrollY || 0) + (window.innerHeight || 900)) < 700;
    if (!room || lastD + 1 >= DAYS.length) return Promise.resolve();
    loading = true;
    return appendDay(lastD + 1).then(function(){ loading = false; return fillViewport(); });
  }

  function rowAt(di, ri){
    var key = DAYS[di] && DAYS[di].key;
    if (!key) return null;
    var rows = rowsIn(list);
    for (var i = 0; i < rows.length; i++){
      if (rows[i].getAttribute('data-d') === key
          && String(rows[i].getAttribute('data-i')) === String(ri)) return rows[i];
    }
    return null;
  }
  function rowBySid(sid){
    if (!sid) return null;
    var rows = rowsIn(list);
    for (var i = 0; i < rows.length; i++){
      if (rows[i].getAttribute('data-sid') === String(sid)) return rows[i];
    }
    return null;
  }

  function revealDayKey(key, ri, sid){
    var di = dayIndexOf(key);
    if (di < 0) return Promise.resolve(false);
    if (firstD === di && lastD === di && dayData[key]){
      var cur = (ri >= 0) ? rowAt(di, ri) : rowBySid(sid);
      if (cur) return scrollThenHighlight(cur);
    }
    resetList();
    // 先把前一天也铺上：跳转目标经常在当天很靠前的位置，只渲染当天会让目标
    // 落在页面最顶部，顶部哨兵一触发就 prepend 前一天、页面跟着抖。
    var start = di > 0 ? di - 1 : di;
    return appendDay(start).then(function(){
      if (start === di) return true;
      return appendDay(di);
    }).then(function(){
      var node = (ri >= 0) ? rowAt(di, ri) : null;
      if (!node) node = rowBySid(sid);
      if (node) return scrollThenHighlight(node);
      return false;
    });
  }

  var ioTop = null, ioBot = null;
  function startObservers(){
    if (typeof IntersectionObserver !== 'function') return;
    ioTop = new IntersectionObserver(function(entries){
      if (!entries[0] || !entries[0].isIntersecting) return;
      if (firstD > 0 && !loading){ loading = true; prependDay(firstD - 1).then(function(){ loading = false; }); }
    }, {rootMargin: '600px 0px'});
    ioBot = new IntersectionObserver(function(entries){
      if (!entries[0] || !entries[0].isIntersecting) return;
      fillViewport();
    }, {rootMargin: '700px 0px'});
    if (topSentinel) ioTop.observe(topSentinel);
    if (botSentinel) ioBot.observe(botSentinel);
    if (typeof window.addEventListener === 'function'){
      window.addEventListener('scroll', function(){ fillViewport(); }, {passive: true});
    }
  }

  // ======================= 单页 / 按天模式 =======================
  var cur = DATA, els = [], rendered = 0, lastDay = '', gen = 0, seekSeq = 0;

  function renderBatchLocal(){
    if (rendered >= cur.length) return;
    var end = Math.min(rendered + BATCH, cur.length);
    var frag = document.createDocumentFragment();
    for (var i = rendered; i < end; i++){
      var it = cur[i];
      if (it.d && it.d !== lastDay){
        var d = el('div', 'day');
        d.textContent = it.d;
        frag.appendChild(d);
        lastDay = it.d;
      }
      var node = makeRow(it, i, it.dk || '');
      markRow(node, TIME_CTX);
      frag.appendChild(node);
      els[i] = node;
    }
    list.appendChild(frag);
    rendered = end;
  }
  function ensureRenderedLocal(idx, generation, onProgress){
    return new Promise(function(resolve){
      function tick(){
        if (generation !== gen || rendered > idx || rendered >= cur.length){ resolve(); return; }
        for (var n = 0; n < 16 && rendered <= idx && rendered < cur.length; n++) renderBatchLocal();
        if (onProgress) onProgress(rendered, cur.length);
        if (typeof requestAnimationFrame === 'function') requestAnimationFrame(tick);
        else setTimeout(tick, 0);
      }
      tick();
    });
  }
  function revealLocal(idx, onProgress){
    if (idx < 0 || idx >= cur.length) return Promise.resolve(false);
    var generation = gen;
    var seekId = ++seekSeq;
    return ensureRenderedLocal(idx, generation, onProgress).then(function(){
      if (generation !== gen || seekId !== seekSeq) return false;
      return scrollThenHighlight(els[idx]);
    });
  }
  function firstIndexAtOrAfter(ts){
    var lo = 0, hi = cur.length - 1, ans = -1;
    while (lo <= hi){
      var mid = (lo + hi) >> 1;
      if ((cur[mid].t || 0) >= ts){ ans = mid; hi = mid - 1; } else { lo = mid + 1; }
    }
    return ans;
  }
  function findIndexByRef(ref, src){
    src = src || cur;
    ref = String(ref || '');
    if (!ref) return -1;
    for (var i = 0; i < src.length; i++){
      if (String(src[i].sid || '') !== ref) continue;
      var k = src[i].k || '';
      if (k !== 'system' && k !== 'revoked') return i;
    }
    for (var j = 0; j < src.length; j++){
      if (String(src[j].sid || '') === ref) return j;
    }
    return -1;
  }

  var searchTimer = null;
  function applyFilter(kw){
    kw = (kw || '').trim().toLowerCase();
    gen += 1;
    seekSeq += 1;
    els = [];
    rendered = 0;
    lastDay = '';
    TIME_CTX = {t: 0, day: ''};
    list.innerHTML = '';
    if (!kw){
      cur = DATA;
    } else {
      var words = kw.split(/\s+/), out = [];
      for (var i = 0; i < DATA.length; i++){
        var x = DATA[i].x || '';
        var ok = true;
        for (var w = 0; w < words.length; w++){
          if (words[w] && x.indexOf(words[w]) < 0){ ok = false; break; }
        }
        if (ok) out.push(DATA[i]);
      }
      cur = out;
    }
    if (hit){
      hit.textContent = kw ? ('匹配 ' + fmtCount(cur.length) + ' 条')
                           : ('共 ' + fmtCount(cur.length) + ' 条');
    }
    if (!cur.length){
      list.innerHTML = '<div class="empty">没有匹配的消息</div>';
      return;
    }
    renderBatchLocal();
    renderBatchLocal();
    if (window.scrollY > 0) window.scrollTo(0, 0);
  }

  function info(msg){
    if (hit) hit.textContent = msg;
  }

  // ======================= 引用跳转 + 「回到引用」 =======================
  var backBtn = document.getElementById('backref');
  var backState = null;

  function originSnapshot(row){
    var snap = {y: (window.scrollY || 0), day: '', i: '', sid: '', el: row || null};
    if (row && row.getAttribute){
      snap.day = row.getAttribute('data-d') || '';
      snap.i = row.getAttribute('data-i') || '';
      snap.sid = row.getAttribute('data-sid') || '';
    }
    return snap;
  }
  function originRow(snap){
    if (!snap) return null;
    if (snap.el && snap.el.isConnected) return snap.el;   // 原行还在 DOM 里：直接复用
    if (MODE === 'continuous'){
      var di = dayIndexOf(snap.day);
      if (di >= 0){
        var r = rowAt(di, parseInt(snap.i, 10));
        if (r) return r;
      }
      return snap.sid ? rowBySid(snap.sid) : null;
    }
    var idx = parseInt(snap.i, 10);
    if (isFinite(idx) && idx >= 0 && els[idx]) return els[idx];
    if (snap.sid){
      var hit = findIndexByRef(snap.sid, cur);
      if (hit >= 0 && els[hit]) return els[hit];
    }
    return null;
  }
  function hideBack(){
    backState = null;
    if (backBtn) backBtn.classList.remove('on');
  }
  function checkBack(){
    if (!backState || !backBtn) return;
    var row = originRow(backState);
    if (!row) return;              // 原来那天还没渲染出来 → 按钮先留着
    var r = row.getBoundingClientRect();
    var vh = window.innerHeight || 800;
    // 页面自己滚回了原来那一行（或用户手动滚回）：按钮没用了，自动消失
    if (r.bottom > 56 && r.top < vh - 20) hideBack();
  }
  function showBack(snap){
    backState = snap;
    if (backBtn) backBtn.classList.add('on');
    setTimeout(checkBack, 0);
  }
  if (backBtn){
    backBtn.addEventListener('click', function(){
      var snap = backState;
      hideBack();
      if (!snap) return;
      if (MODE === 'continuous'){
        if (snap.day && dayIndexOf(snap.day) >= 0){
          revealDayKey(snap.day, parseInt(snap.i, 10), snap.sid);
          return;
        }
      } else {
        var idx = parseInt(snap.i, 10);
        if (isFinite(idx) && idx >= 0){ revealLocal(idx); return; }
      }
      if (window.scrollTo) window.scrollTo(0, snap.y || 0);
    });
  }
  if (window.addEventListener){
    window.addEventListener('scroll', checkBack, {passive: true});
    window.addEventListener('resize', checkBack, {passive: true});
  }

  function jumpToRef(ref, refday, refi, origin){
    ref = String(ref || '');
    var snap = originSnapshot(origin);
    var i = (refi === null || refi === undefined || refi === '') ? -1 : parseInt(refi, 10);
    if (isNaN(i)) i = -1;
    if (MODE === 'continuous'){
      if (refday && dayIndexOf(refday) >= 0){
        revealDayKey(refday, i, ref).then(function(ok){ if (ok) showBack(snap); });
        return true;
      }
      var row = rowBySid(ref);
      if (row){ scrollThenHighlight(row); showBack(snap); return true; }
      info('引用的消息不在导出范围内');
      return false;
    }
    var idx = findIndexByRef(ref, cur);
    if (idx < 0 && cur !== DATA){
      idx = findIndexByRef(ref, DATA);
      if (idx >= 0 && q){ q.value = ''; applyFilter(''); }
    }
    if (idx >= 0){
      revealLocal(idx).then(function(ok){ if (ok) showBack(snap); });
      return true;
    }
    info('引用的消息不在导出范围内');
    return false;
  }
  window.WX_JUMP_REF = jumpToRef;

  // ======================= 全部记录搜索（连续模式） =======================
  var searchWaiters = [], searchLoading = false, hits = [], searchRequest = 0;

  function fireSearchWaiters(){
    var ws = searchWaiters;
    searchWaiters = [];
    searchLoading = false;
    for (var i = 0; i < ws.length; i++) ws[i]();
  }
  function ensureSearch(){
    if (window.WX_SEARCH) return Promise.resolve(window.WX_SEARCH);
    if (META.search === false) return Promise.resolve(null);
    return new Promise(function(res){
      searchWaiters.push(function(){ res(window.WX_SEARCH || null); });
      if (searchLoading) return;
      searchLoading = true;
      var s = document.createElement('script');
      s.src = META.searchfile || 'search.js';
      s.async = true;
      s.onload = fireSearchWaiters;
      s.onerror = function(){ window.WX_SEARCH = null; fireSearchWaiters(); };
      (document.head || document.body || document.documentElement).appendChild(s);
    });
  }
  function dayLabelOf(key){
    var i = dayIndexOf(key);
    if (i >= 0) return DAYS[i].label || key;
    return key;
  }
  function timeOf(key, idx){
    var d = dayData[key];
    if (!d || !d[idx]) return '';
    var t = d[idx].t || 0;
    var dt = new Date(t * 1000);
    if (isNaN(dt.getTime())) return '';
    return ('0' + dt.getHours()).slice(-2) + ':' + ('0' + dt.getMinutes()).slice(-2)
         + ':' + ('0' + dt.getSeconds()).slice(-2);
  }
  function escHtml(s){
    return String(s || '').replace(/[&<>"]/g, function(c){
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c];
    });
  }
  function markSnippet(text, kw){
    var raw = String(text || '');
    var out = escHtml(raw);
    var words = (kw || '').toLowerCase().split(/\s+/).filter(Boolean);
    for (var i = 0; i < words.length; i++){
      var re = new RegExp('(' + escHtml(words[i]).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'ig');
      out = out.replace(re, '<em>$1</em>');
    }
    return out;
  }
  function positionResults(){
    if (!results) return;
    var header = document.querySelector ? document.querySelector('header') : null;
    var top = 120;
    if (header && header.getBoundingClientRect) {
      var rect = header.getBoundingClientRect();
      if (rect && isFinite(rect.bottom)) top = Math.max(8, rect.bottom + 6);
    }
    if (results.style && results.style.setProperty){
      results.style.setProperty('--results-top', top + 'px');
    } else if (results.style) {
      results.style.top = top + 'px';
    }
  }
  function openResults(){
    if (!results) return;
    positionResults();
    results.classList.add('on');
  }
  function searchPlaceholder(text){
    if (!results) return;
    var existing = results.querySelector ? results.querySelector('.rh') : null;
    if (existing && results.getAttribute && results.getAttribute('data-wait') === '1'){
      var span = existing.querySelector ? existing.querySelector('span') : null;
      if (span) { span.textContent = text || '正在搜索…'; return; }
    }
    results.innerHTML = '';
    var head = el('div', 'rh');
    var b = document.createElement('b');
    b.textContent = '搜索结果';
    head.appendChild(b);
    var span = document.createElement('span');
    span.textContent = text || '正在搜索…';
    head.appendChild(span);
    var cl = el('button', 'btn');
    cl.textContent = '关闭';
    cl.addEventListener('click', function(){ closeResults(); });
    head.appendChild(cl);
    results.appendChild(head);
    results.setAttribute('data-wait', '1');
    openResults();
  }
  function closeResults(){
    if (results) results.classList.remove('on');
  }
  function ensureSearchOpen(){
    if (!results) return;
    if (!results.children || !results.children.length){
      searchPlaceholder((q && (q.value || '').trim()) ? '正在搜索…' : '输入关键词开始搜索');
    }
    openResults();
  }
  function sortedHits(){
    var arr = hits.slice();
    arr.sort(function(a, b){
      var da = String((a && a[0]) || ''), db = String((b && b[0]) || '');
      var d = da < db ? -1 : (da > db ? 1 : 0);
      if (!d) d = (parseInt(a && a[1], 10) || 0) - (parseInt(b && b[1], 10) || 0);
      return searchDesc ? -d : d;
    });
    return arr;
  }
  function makeHitRow(hitItem, kw){
    var r = el('div', 'ri');
    var meta = el('div', 'rm');
    meta.textContent = dayLabelOf(hitItem[0]);
    var tx = el('div', 'rtx');
    tx.innerHTML = markSnippet(hitItem[2], kw);
    r.appendChild(meta);
    r.appendChild(tx);
    r.addEventListener('click', function(){
      var all = results.querySelectorAll ? results.querySelectorAll('.ri') : [];
      for (var k = 0; k < all.length; k++) all[k].classList.remove('on');
      r.classList.add('on');
      closeResults();
      if (MODE === 'continuous') revealDayKey(hitItem[0], hitItem[1]);
      else revealLocal(hitItem[1]);
    });
    return r;
  }
  function appendHits(kw, n){
    if (!results || hitShown >= hitRows.length) return;
    var end = Math.min(hitRows.length, hitShown + (n || HIT_CHUNK));
    var frag = document.createDocumentFragment();
    for (var i = hitShown; i < end; i++) frag.appendChild(makeHitRow(hitRows[i], kw));
    results.appendChild(frag);
    hitShown = end;
  }
  function fillResults(kw){
    // 结果比面板矮时继续填，保证首屏不会只有一两行。
    var guard = 0;
    while (results && hitShown < hitRows.length && guard < 30){
      if (results.scrollHeight > results.clientHeight + 80) break;
      appendHits(kw, HIT_CHUNK);
      guard++;
    }
  }
  function renderResults(kw){
    if (!results) return;
    results.setAttribute('data-wait', '0');
    hitKw = kw || '';
    hitRows = sortedHits();
    hitShown = 0;
    results.innerHTML = '';
    var head = el('div', 'rh');
    var sortBtn = el('button', 'btn');
    sortBtn.type = 'button';
    sortBtn.textContent = searchDesc ? '日期 ↓' : '日期 ↑';
    sortBtn.title = '点击切换搜索结果按日期升序 / 降序（搜索框保持显示）';
    sortBtn.addEventListener('click', function(e){
      e.preventDefault();
      e.stopPropagation();
      searchDesc = !searchDesc;
      var cur = hitKw || (q && (q.value || '').trim()) || '';
      renderResults(cur);
    });
    head.appendChild(sortBtn);
    var b = document.createElement('b');
    b.textContent = '搜索结果';
    head.appendChild(b);
    var span = document.createElement('span');
    span.textContent = '共 ' + fmtCount(hitRows.length) + ' 条'
      + (searchDesc ? ' · 日期降序' : ' · 日期升序') + ' · 滚动加载';
    head.appendChild(span);
    var cl = el('button', 'btn');
    cl.textContent = '关闭';
    cl.addEventListener('click', function(){ closeResults(); });
    head.appendChild(cl);
    results.appendChild(head);
    results.scrollTop = 0;
    if (!hitBound){
      hitBound = true;
      results.addEventListener('scroll', function(){
        if (hitShown >= hitRows.length) return;
        if (results.scrollTop + results.clientHeight >= results.scrollHeight - 240){
          appendHits(hitKw, HIT_CHUNK);
        }
      }, {passive: true});
    }
    appendHits(hitKw, HIT_CHUNK);
    openResults();
    fillResults(hitKw);
  }
  function runSearch(){
    if (!q) return;
    var request = ++searchRequest;
    var kw = (q.value || '').trim().toLowerCase();
    var fromKey = qFrom ? String(qFrom.value || '').replace(/-/g, '') : '';
    var toKey = qTo ? String(qTo.value || '').replace(/-/g, '') : '';
    if (!kw){
      hits = [];
      if (results){ results.innerHTML = ''; results.classList.remove('on'); }
      if (hit) hit.textContent = '共 ' + fmtCount(META.total || DATA.length) + ' 条';
      return;
    }
    var words = kw.split(/\s+/).filter(Boolean);
    info('正在搜索全部聊天记录…');
    searchPlaceholder('正在搜索…');
    var source = MODE === 'continuous' ? ensureSearch() : Promise.resolve(
      [{d: '', t: DATA.map(function(r){ return r.x; }),
        s: DATA.map(function(r){ return r.sx; }), r: DATA.map(isRevoked)}]);
    source.then(function(data){
      if (request !== searchRequest) return;
      if (!data){
        info('没有搜索数据（这个导出没生成 search.js）');
        searchPlaceholder('没有搜索数据（这个导出没生成 search.js）');
        return;
      }
      var out = [];
      for (var i = 0; i < data.length; i++){
        var day = data[i];
        if (fromKey && day.d && String(day.d) < fromKey) continue;
        if (toKey && day.d && String(day.d) > toKey) continue;
        var tx = day.t || [];
        for (var j = 0; j < tx.length; j++){
          if (!window.WX_SHOW_REVOKED && day.r && day.r[j]) continue;
          if (!day.d && ((fromKey && DATA[j].dk < fromKey) || (toKey && DATA[j].dk > toKey))) continue;
          var x = ((day.s && day.s[j]) || tx[j] || '').toLowerCase();
          var ok = true;
          for (var w = 0; w < words.length; w++){
            if (x.indexOf(words[w]) < 0){ ok = false; break; }
          }
          if (ok) out.push([day.d || DATA[j].dk || '', j, tx[j] || '']);
        }
      }
      hits = out;
      info('匹配 ' + fmtCount(out.length) + ' 条');
      renderResults(kw);
    });
  }

  window.WX_REVOKED_CHANGED = function(){
    if (q && q.value.trim() && results && results.classList.contains('on')) runSearch();
    else closeResults();
  };

  // ======================= 时间跳转 =======================
  function firstRowAtOrAfter(ts){
    var rows = rowsIn(list);
    for (var i = 0; i < rows.length; i++){
      if (!window.WX_SHOW_REVOKED && rows[i].classList.contains('revoked-row')) continue;
      var t = parseInt(rows[i].getAttribute('data-t') || '0', 10) || 0;
      if (t >= ts) return rows[i];
    }
    return null;
  }
  function jumpTime(ts){
    hideBack();
    if (MODE === 'continuous'){
      // 不要依赖“左侧日期列表”里有没有这一天：直接在 DAYS 的时间范围里找
      // 第一条 t1 >= 目标时间的日期。这样选中的日期即使没有消息、或者落在
      // 两段消息之间的空档，也会落到它后面最近的一条消息，而不是跳转失败。
      var di = -1;
      for (var i = 0; i < DAYS.length; i++){
        var end = DAYS[i].t1 || DAYS[i].t0 || 0;
        if (end && end >= ts){ di = i; break; }
      }
      if (di < 0){ info('所选时间之后没有消息'); return; }
      var renderTarget = function(i){
        if (i >= DAYS.length){ info('所选时间之后没有消息'); return; }
        return appendDay(i).then(function(){
          var row = firstRowAtOrAfter(ts);
          if (row){ scrollThenHighlight(row); return; }
          return renderTarget(i + 1);
        });
      };
      if (firstD === di && lastD === di){
        var row0 = firstRowAtOrAfter(ts);
        if (row0){ scrollThenHighlight(row0); return; }
      }
      resetList();
      var pre = di > 0 ? appendDay(di - 1) : Promise.resolve(true);
      pre.then(function(){ renderTarget(di); });
      return;
    }
    var idx = firstIndexAtOrAfter(ts);
    if (!window.WX_SHOW_REVOKED){
      while (idx >= 0 && idx < cur.length && isRevoked(cur[idx])) idx++;
    }
    if (idx < 0 || idx >= cur.length){ info('所选时间之后没有消息'); return; }
    revealLocal(idx);
  }
  if (jumpBtn){
    jumpBtn.addEventListener('click', function(){
      if (!tq || !tq.value) return;
      var parsed = new Date(tq.value);
      if (isNaN(parsed.getTime())) return;
      jumpTime(Math.floor(parsed.getTime() / 1000));
    });
  }

  // ======================= 初始化 =======================
  function hashInfo(){
    var h = (location.hash || '').replace(/^#/, '');
    if (!h) return null;
    var m = /^d(\d{8})-(\d+)$/.exec(h);
    if (m) return {day: m[1], idx: parseInt(m[2], 10)};
    var local = /^i(\d+)$/.exec(h);
    if (local) return {idx: Number(local[1])};
    var m2 = /^s(.+)$/.exec(h);
    if (m2) return {sid: m2[1]};
    return null;
  }
  function revealHash(){
    var h = hashInfo();
    if (!h) return false;
    if (MODE === 'continuous'){
      if (h.day){ revealDayKey(h.day, h.idx); return true; }
      if (h.sid){
        var row = rowBySid(h.sid);
        if (row){ scrollThenHighlight(row); return true; }
      }
      return false;
    }
    if (h.idx != null && h.idx < DATA.length){ revealLocal(h.idx); return true; }
    if (h.sid){
      var idx = findIndexByRef(h.sid);
      if (idx >= 0){ revealLocal(idx); return true; }
      info('引用的消息不在这一天的记录里');
    }
    return false;
  }

  window.addEventListener('hashchange', revealHash);
  initPerspective();

  if (MODE === 'continuous'){
    startObservers();
    if (qBtn) qBtn.addEventListener('click', runSearch);
    if (qClear){
      qClear.addEventListener('click', function(){
        if (q) q.value = '';
        if (qFrom) qFrom.value = '';
        if (qTo) qTo.value = '';
        hits = [];
        if (results){ results.innerHTML = ''; results.setAttribute('data-wait', '0');
          results.classList.remove('on'); }
        if (hit) hit.textContent = '共 ' + fmtCount(META.total || 0) + ' 条';
      });
    }
    if (q){
      q.addEventListener('keydown', function(e){
        if (e.key === 'Enter'){ e.preventDefault(); runSearch(); }
        if (e.key === 'Escape'){ closeResults(); }
      });
      // 点一下搜索框就立刻把结果框显示出来（内容可以慢几百毫秒再出来）
      q.addEventListener('focus', ensureSearchOpen);
      q.addEventListener('mousedown', ensureSearchOpen);
      q.addEventListener('click', ensureSearchOpen);
      var liveSearchTimer = null;
      q.addEventListener('input', function(){
        ensureSearchOpen();
        clearTimeout(liveSearchTimer);
        var self = this;
        liveSearchTimer = setTimeout(function(){
          if (String(self.value || '').trim()) runSearch();
          else if (results){ results.innerHTML = ''; results.setAttribute('data-wait', '0');
            results.classList.remove('on'); }
        }, 280);
      });
    }
    if (results){
      document.addEventListener('click', function(e){
        if (!results.classList.contains('on')) return;
        var t = e.target;
        if (!t) return;
        if (results.contains(t) || (q && q.contains && q.contains(t))) return;
        if (qBtn && qBtn.contains && qBtn.contains(t)) return;
        closeResults();
      });
      window.addEventListener('resize', function(){ if (results.classList.contains('on')) positionResults(); });
    }
    window.WX_RERENDER = function(){
      var f = firstD, l = lastD, y = window.scrollY || 0;
      if (f < 0){ return; }
      resetList();
      var p = Promise.resolve();
      for (var i = f; i <= l; i++){
        (function(di){ p = p.then(function(){ return appendDay(di); }); })(i);
      }
      p.then(function(){ if (window.scrollTo) window.scrollTo(0, y); });
    };
    if (hit) hit.textContent = '共 ' + fmtCount(META.total || 0) + ' 条';
    var started = revealHash();
    if (!started){
      var startKey = (META.day && dayIndexOf(META.day) >= 0) ? META.day : (DAYS[0] && DAYS[0].key);
      if (startKey) revealDayKey(startKey, -1).then(function(){ fillViewport(); });
      else list.innerHTML = '<div class="empty">（没有可显示的消息）</div>';
    }
  } else {
    window.WX_RERENDER = function(){ applyFilter(''); };
    if (q){
      q.addEventListener('input', function(){
        clearTimeout(searchTimer);
        ensureSearchOpen();
        searchTimer = setTimeout(runSearch, 260);
      });
      q.addEventListener('keydown', function(e){
        if (e.key === 'Escape') closeResults();
        if (e.key === 'Enter'){ clearTimeout(searchTimer); runSearch(); }
      });
    }
    if (qBtn) qBtn.addEventListener('click', runSearch);
    if (qFrom) qFrom.addEventListener('change', runSearch);
    if (qTo) qTo.addEventListener('change', runSearch);
    if (qClear) qClear.addEventListener('click', function(){
      if (q) q.value = '';
      if (qFrom) qFrom.value = '';
      if (qTo) qTo.value = '';
      clearTimeout(searchTimer);
      runSearch();
    });
    if (results) document.addEventListener('click', function(e){
      if (!results.contains(e.target) && e.target !== q && e.target !== qBtn) closeResults();
    });
    if (hit) hit.textContent = '共 ' + fmtCount(DATA.length) + ' 条';
    if (DATA.length){
      renderBatchLocal();
      renderBatchLocal();
      setTimeout(revealHash, 60);
    } else {
      list.innerHTML = '<div class="empty">（这一天没有消息）</div>';
    }
  }
})();
"""


def html_escape(text, quote=False):
    return html.escape(text or "", quote=quote)


def html_attr(text):
    return html.escape(text or "", quote=True)


def linkify(text):
    def repl(m):
        url = m.group(0)
        return f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noreferrer">{html_escape(url)}</a>'
    return re.sub(r"https?://[^\s<>\"']+", repl, text)


def fmt_day(ts):
    """'2026年11月9日 星期日'（微信的日期分隔线）。"""
    try:
        dt = datetime.datetime.fromtimestamp(int(ts))
    except Exception:
        return str(ts)
    week = "一二三四五六日"[dt.weekday()]
    return f"{dt.year}年{dt.month}月{dt.day}日 星期{week}"


def fmt_day_short(ts):
    try:
        dt = datetime.datetime.fromtimestamp(int(ts))
    except Exception:
        return ""
    today = datetime.date.today()
    if dt.date() == today:
        return f"今天 {dt:%H:%M}"
    if dt.date() == today - datetime.timedelta(days=1):
        return f"昨天 {dt:%H:%M}"
    if dt.year == today.year:
        return f"{dt:%m-%d %H:%M}"
    return f"{dt:%Y-%m-%d %H:%M}"


def day_key(ts):
    """2026-11-05 → '20261105'（按天导出的文件名）。"""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y%m%d")
    except Exception:
        return "00000000"


def _avatar_html(m: Message):
    if getattr(m, "avatar", ""):
        return (f'<img class="ava" src="{html.escape(m.avatar, quote=True)}" '
                f'alt="" loading="lazy">')
    who = (m.sender or m.sender_user or "?")
    ch = who.strip()[:1].upper() or "?"
    color = _AVATAR_COLORS[sum(ord(c) for c in who) % len(_AVATAR_COLORS)]
    return f'<div class="ava" style="background:{color}">{html_escape(ch)}</div>'


def _bubble(inner_html, cls=""):
    c = "bubble" + (f" {cls}" if cls else "")
    return f'<div class="{c}">{inner_html}</div>'


# --------------------------------------------------------------------------- #
# 渲染上下文：把“名字 / 图片 / 表情 / 引用原文”的解析能力喂给 render_message_html
# --------------------------------------------------------------------------- #
class RenderCtx:
    """渲染一条消息时要用到的外部能力（都可以不给，给了就用）。

    * ``resolve_name(name_or_wxid)``  —— 微信 id → 备注 / 昵称（修“引用里显示 wxid”）
    * ``image_url(md5)``              —— 图片 md5 → 已导出的 media/images/xxx 相对路径
    * ``sticker_url(md5)``            —— 表情 md5 → media/emojis/xxx
    * ``ref_lookup(svrid)``           —— 只有 server_id 的引用（语音回复）→ 原消息信息
    * ``ref_index(svrid)``            —— server_id → (日期 key, 当天第几条)
    """

    def __init__(self, resolve_name=None, image_url=None, sticker_url=None,
                 ref_lookup=None, ref_index=None):
        self.resolve_name = resolve_name or (lambda v: v or "")
        self.image_url = image_url or (lambda md5: "")
        self.sticker_url = sticker_url or (lambda md5: "")
        self.ref_lookup = ref_lookup or (lambda svrid: None)
        self.ref_index = ref_index or (lambda svrid: None)


DEFAULT_CTX = RenderCtx()

_WXID_RE = re.compile(r"^(wxid_[0-9A-Za-z_\-]+|[0-9A-Za-z_\-]{6,}@chatroom)$")


def looks_like_wxid(value: str) -> bool:
    """判断一个名字是不是裸 wxid / 群 id（这种不能直接显示给用户）。"""
    v = (value or "").strip()
    if not v:
        return False
    return bool(_WXID_RE.match(v))


def _display_name(value, ctx=None):
    """把可能是 wxid 的名字尽量换成备注 / 昵称；实在换不掉就返回空串。"""
    ctx = ctx or DEFAULT_CTX
    v = (value or "").strip()
    if not v:
        return ""
    if not looks_like_wxid(v):
        return v
    try:
        resolved = ctx.resolve_name(v)
    except Exception:
        resolved = ""
    resolved = (resolved or "").strip()
    if resolved and not looks_like_wxid(resolved):
        return resolved
    return "" if looks_like_wxid(v) else v


def _refer_voice_len(content: str):
    """``wxid_xxx:6518:1:`` 这种语音引用的内容 → 秒数。"""
    m = re.search(r":(\d+):", content or "")
    if not m:
        return 0.0
    try:
        ms = int(m.group(1))
    except ValueError:
        return 0.0
    if ms <= 0:
        return 0.0
    return ms / 1000.0 if ms > 400 else float(ms)


def _refer_sticker_md5(content: str) -> str:
    """``wxid_xxx:1765034732993:0:<md5>::0`` → md5。"""
    for part in (content or "").split(":"):
        p = part.strip().lower()
        if len(p) == 32 and re.fullmatch(r"[0-9a-f]{32}", p):
            return p
    return ""


def refer_to_view(refer, ctx=None):
    """把一条 ``<refermsg>`` 归一化，供引用块渲染。

    返回 ``dict(who, sid, day, idx, text, image, sticker)``；空的返回 None。
    """
    ctx = ctx or DEFAULT_CTX
    if not isinstance(refer, dict) or not refer:
        return None
    sid = str(refer.get("svrid") or "").strip()
    who = _display_name(refer.get("displayname"), ctx)
    fromusr = str(refer.get("fromusr") or "").strip()
    if not who:
        who = _display_name(fromusr, ctx)
    try:
        ct = int(refer.get("createtime") or 0)
    except (TypeError, ValueError):
        ct = 0
    typ = refer.get("type") or 0
    raw = refer.get("raw") or ""
    content = refer.get("content") or ""
    view = {"who": who, "sid": sid, "createtime": ct, "text": "", "image": "", "sticker": "",
            "day": day_key(ct) if ct else "", "idx": -1}

    if typ == 1 or typ == 0:
        view["text"] = (content or refer_preview(refer) or refer.get("text") or "").strip()
    elif typ == 3:
        md5 = xml_attr(raw, "md5") if raw.lstrip().startswith("<") else ""
        view["image"] = md5.lower() if md5 else ""
        if raw.lstrip().startswith("<"):
            try:
                view["image_len"] = int(xml_attr(raw, "length", "0") or 0)
            except ValueError:
                view["image_len"] = 0
            try:
                view["image_hevc"] = int(xml_attr(raw, "hevc_mid_size", "0") or 0)
            except ValueError:
                view["image_hevc"] = 0
            try:
                view["image_thumb"] = int(xml_attr(raw, "cdnthumblength", "0") or 0)
            except ValueError:
                view["image_thumb"] = 0
        if not view["image"]:
            view["text"] = "[图片]"
    elif typ == 34:
        # 用户要求引用里的语音直接显示 [语音]（和微信一致，不带秒数）
        view["text"] = "[语音]"
    elif typ == 43:
        play = 0
        m = re.search(r":(\d+):", content or "")
        if m:
            play = int(m.group(1) or 0)
        view["text"] = f"[视频 {play}\"]" if play else "[视频]"
    elif typ == 47:
        md5 = _refer_sticker_md5(content)
        view["sticker"] = md5
        if not md5:
            view["text"] = "[表情]"
    elif typ in (49, 57) or raw.lstrip().startswith(("<msg", "<appmsg")):
        view["text"] = refer_preview(refer) or ""
    else:
        view["text"] = refer_preview(refer) or content or ""

    if not (view["text"] or view["image"] or view["sticker"]) and sid:
        # 语音回复这类“引用”里只有 svrid：去库里把那一条找出来
        try:
            found = ctx.ref_lookup(sid)
        except Exception:
            found = None
        if isinstance(found, dict):
            view["text"] = found.get("text") or ""
            view["image"] = found.get("image") or ""
            view["sticker"] = found.get("sticker") or ""
            view["who"] = view["who"] or found.get("who") or ""
            if not ct and found.get("ts"):
                view["createtime"] = int(found["ts"])
                view["day"] = day_key(view["createtime"])
    if sid:
        try:
            idx = ctx.ref_index(sid)
        except Exception:
            idx = None
        if idx:
            view["day"] = idx[0] or view["day"]
            view["idx"] = idx[1]
    return view


def _quote_html(refer, ctx=None):
    """引用块：可点击，带目标 server_id / 日期 / 当天序号（跳转要精准）。

    样式要求：**被引用消息的发送人不换行**，直接 ``发送人: 内容`` 同行显示；
    发送人和冒号保持灰色、字号不变。引用图片时直接显示原图的小图（不额外存缩略图）。
    """
    view = refer_to_view(refer, ctx)
    if not view:
        return ""
    sid = view["sid"]
    attrs = []
    if sid:
        attrs.append(f'data-ref="{html_escape(sid, quote=True)}"')
    if view["day"]:
        attrs.append(f'data-refday="{view["day"]}"')
    if view.get("idx", -1) >= 0:
        attrs.append(f'data-refi="{view["idx"]}"')
    clickable = ' role="button" tabindex="0"' if sid else ""
    body = [f'<div class="quote" {" ".join(attrs)}{clickable}>']
    if view["who"]:
        body.append(f'<span class="qw">{html_escape(view["who"])}: </span>')
    if view["image"]:
        src = ""
        try:
            src = _ctx_image_url(ctx_ctx(ctx), view["image"], view.get("createtime") or 0,
                                 view.get("image_len") or 0, view.get("image_hevc") or 0,
                                 view.get("image_thumb") or 0)
        except Exception:
            src = ""
        if src:
            body.append(f'<img class="qi" src="{html_escape(src, quote=True)}" '
                        f'data-full="{html_escape(src, quote=True)}" alt="引用的图片" '
                        f'loading="lazy" decoding="async">')
        else:
            body.append('<span class="qt">[图片]</span>')
    if view["sticker"]:
        src = ""
        try:
            src = ctx_ctx(ctx).sticker_url(view["sticker"])
        except Exception:
            src = ""
        if src:
            body.append(f'<img class="qi" src="{html_escape(src, quote=True)}" '
                        f'data-full="{html_escape(src, quote=True)}" alt="引用的表情" '
                        f'loading="lazy" decoding="async">')
        else:
            body.append('<span class="qt">[表情]</span>')
    text = view["text"] or ""
    if text:
        if len(text) > 200:
            text = text[:200] + "…"
        body.append(f'<span class="qt">{linkify(html_escape(text))}</span>')
    if not (view["text"] or view["image"] or view["sticker"]):
        body.append('<span class="qt">引用的消息</span>')
    body.append("</div>")
    return "".join(body)


def ctx_ctx(ctx):
    return ctx if isinstance(ctx, RenderCtx) else DEFAULT_CTX


def _ctx_image_url(ctx, md5, ts=0, declared_len=0, hevc_size=0, thumb_len=0):
    """调用 ctx.image_url；老的自定义 ctx 只接一个参数，自动退回单参数调用。"""
    if not ctx or not md5:
        return ""
    try:
        return ctx.image_url(md5, ts, declared_len, hevc_size, thumb_len) or ""
    except TypeError:
        try:
            return ctx.image_url(md5) or ""
        except Exception:
            return ""
    except Exception:
        return ""


def _sticker_html(m: Message):
    text = html_escape(m.text or "[表情]")
    if getattr(m, "sticker_file", ""):
        src = html_escape(m.sticker_file, quote=True)
        return (f'<div class="sticker-wrap"><img class="sticker-img" src="{src}" alt="{text}" '
                f'data-full="{src}" loading="lazy" decoding="async">'
                f'<span class="sticker-fallback">{text}</span></div>')
    if getattr(m, "sticker_md5", ""):
        return _bubble('<span class="sticker-missing">[表情] 电脑上没有这个表情的缓存'
                       '（微信只缓存最近用过的）</span>')
    return _bubble(f'<span class="mono">{text}</span>')


def _voice_inner(m: Message):
    """语音播放条本体（放在气泡里；语音回复时前面再拼引用块）。

    气泡长度固定（由 CSS 决定），不再随时长变化；播放按钮和进度条并排，
    进度条自己撑满剩余宽度，不会互相遮挡。
    """
    secs = (m.voice_length_ms or 0) / 1000.0
    src = getattr(m, "voice_file", "") or ""
    parts = [
        f'<div class="voice" data-dur="{secs:.1f}" draggable="false"'
    ]
    if src:
        parts[0] += f' data-src="{html_escape(src, quote=True)}"'
    parts[0] += '>'
    parts.append('<button class="vplay" type="button" title="播放 / 暂停">&#9654;</button>')
    parts.append('<div class="vtrack" title="点击或拖动调整进度" draggable="false">'
                 '<div class="vfill"></div><div class="vknob"></div></div>')
    parts.append('</div>')
    return "".join(parts)


def _voice_html(m: Message):
    """语音消息：气泡里只有播放按钮 + 可拖动进度条，时长在气泡**外面**。

    对方：``[气泡] 6.5″``；自己：``6.5″ [气泡]``（靠 .row.me .voiceline 的方向）。
    这样时长不会盖住进度条最右端，也和微信的观感一致。
    """
    secs = (m.voice_length_ms or 0) / 1000.0
    dur = f'<span class="vdur" title="语音时长">{secs:.1f}&#8243;</span>' if secs else ""
    return f'<div class="voiceline">{_bubble(_voice_inner(m))}{dur}</div>'


def _compact_forward(record, depth=0):
    """转发记录 → 页面用的紧凑 JSON（支持嵌套转发，最多 3 层）。"""
    if not isinstance(record, dict) or depth > 3:
        return None
    items = []
    raw_items = record.get("items") or []
    if len(raw_items) > 2000:
        # 极端长的转发（几百上千条）也要能打开，但别把 days/*.js 撑爆
        raw_items = raw_items[:2000]
    for it in raw_items:
        if isinstance(it, dict):
            compact = {"n": it.get("n") or "", "t": it.get("t") or "", "x": it.get("x") or ""}
            if it.get("i"):
                compact["i"] = it["i"]
            if it.get("s"):
                compact["s"] = it["s"]
            if it.get("miss"):
                compact["miss"] = it["miss"]
            if it.get("url"):
                compact["u"] = it["url"]
            if it.get("ty"):
                compact["ty"] = it["ty"]
            if isinstance(it.get("rec"), dict):
                sub = _compact_forward(it["rec"], depth + 1)
                if sub:
                    compact["rec"] = sub
            items.append(compact)
        elif isinstance(it, (list, tuple)):
            compact = {"n": (it[0] if len(it) > 0 else "") or "",
                       "t": (it[1] if len(it) > 1 else "") or "",
                       "x": (it[2] if len(it) > 2 else "") or ""}
            items.append(compact)
    return {"t": record.get("title") or "转发的聊天记录", "l": items}


def _forward_html(data):
    """合并转发的聊天记录：折叠成卡片（前 5 行由页面脚本从内嵌 JSON 生成）。

    item 里带 ``i``（图片在 media/images 下的相对路径）时，页面上直接渲染成小图，
    点开是大图 —— 和正常聊天记录的图片完全同一套代码。
    """
    if not isinstance(data, dict):
        return ""
    payload_data = _compact_forward(data)
    if not payload_data:
        return ""
    title = payload_data["t"]
    payload = json.dumps(payload_data, ensure_ascii=False).replace("</", "<\\/")
    return (f'<div class="fwd" role="button" tabindex="0" title="点击查看完整的转发内容">'
            f'<div class="fwd-t">{html_escape(title)}</div>'
            f'<div class="fwd-lines"></div>'
            f'<div class="fwd-more">共 {len(payload_data["l"])} 条</div>'
            f'<script type="application/json" class="fwd-json">{payload}</script>'
            f'</div>')


def parse_recordinfo(raw: str, depth=0):
    """解析合并转发消息里的 ``<recordinfo>``。

    结构（实测微信 4.1.x）::

        <recordinfo><title>标题</title><datalist count="18">
          <dataitem datatype="2" dataid="…">
            <datadesc>[图片]</datadesc>
            …
            <fullmd5>d2490d4b…</fullmd5><datasize>645293</datasize>
            <sourcename>谁</sourcename><sourcetime>2026-03-23 17:29:48</sourcetime>
          </dataitem>…
        </datalist></recordinfo>

    **嵌套转发**：转发记录里还可以再有转发的聊天记录（``datatype=17``），
    它带一个 ``<recordxml><recordinfo>…``。以前只取 ``<datadesc>``，
    而 datadesc 是“Alice: 今天跟老师交流 / Bob: 对啊…”这种被拍平的文本，
    于是卡片前 5 行既重复又不是一个转发框。现在递归解析成子记录 ``rec``，
    页面上渲染成嵌套的转发卡片（点开再看里面的全部内容）。

    返回 ``{"title": str, "items": [dict]}``；每个 item::

        {"n": 发送人, "t": 时间文本, "x": 内容摘要, "ty": datatype,
         "md5": 原图 md5, "tmd5": 缩略图 md5, "size": 原图字节数,
         "w": 宽, "h": 高, "url": 链接/文章地址, "i": 导出后的图片相对路径,
         "s": 导出文件字节数, "miss": 本机没有, "rec": 嵌套的转发记录}
    """
    if not raw:
        return None
    text = raw
    if text.lstrip().startswith("&lt;"):
        text = _deep_unescape_xml(text)
    if "<recordinfo" not in text:
        return None

    title = xml_tag(text, "title") or "转发的聊天记录"
    items = []
    for attrs, body in _iter_record_dataitems(text):
        name = xml_tag(body, "sourcename")
        desc = xml_tag(body, "datadesc")
        datatitle = xml_tag(body, "datatitle")
        if not desc:
            desc = datatitle or xml_tag(body, "description")
        when = html.unescape(xml_tag(body, "sourcetime") or "").replace(" ", " ").strip()
        try:
            dt = int(xml_attr(attrs, "datatype") or xml_attr(body, "datatype") or 0)
        except ValueError:
            dt = 0

        def _num(tag):
            try:
                return int(xml_tag(body, tag) or 0)
            except ValueError:
                return 0

        sub = None
        if depth < 3:
            nested_raw = (xml_raw_nested(body, "recordxml")
                          or xml_raw_nested(body, "recorditem"))
            if nested_raw and "<recordinfo" in nested_raw:
                sub = parse_recordinfo(_deep_unescape_xml(nested_raw), depth + 1)
        if sub and sub.get("items"):
            # 嵌套转发：卡片上只显示它自己的标题，里面的内容在下一层弹窗里看
            desc = datatitle or sub.get("title") or "转发的聊天记录"
        elif not desc:
            # 图片 / 视频 / 语音这类没有 datadesc，用类型给个占位（后面会换成小图）
            desc = {2: "[图片]", 3: "[图片]", 4: "[视频]", 8: "[表情]",
                    17: "[转发的聊天记录]", 20: "[文件]", 5: "[链接]"}.get(dt, "[消息]")

        item = {
            "n": name, "t": when, "x": desc, "ty": dt,
            "md5": (xml_tag(body, "fullmd5") or "").strip().lower(),
            "tmd5": (xml_tag(body, "thumbfullmd5") or "").strip().lower(),
            "size": _num("datasize"),
            "w": _num("thumbwidth"),
            "h": _num("thumbheight"),
            "url": html.unescape(xml_tag(body, "streamweburl") or xml_tag(body, "weburl") or ""),
        }
        if sub and sub.get("items"):
            item["rec"] = sub
        if not item["url"]:
            w = re.search(r"<weburlitem>.*?<url>([^<]+)</url>", body, re.S)
            if w:
                item["url"] = html.unescape(w.group(1).strip())
        items.append(item)
    if not items:
        # 老格式：只有 <desc> 里几行文本
        desc = xml_tag(text, "desc")
        for line in (desc or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if ": " in line:
                who, _sep, rest = line.partition(": ")
            elif "：" in line:
                who, _sep, rest = line.partition("：")
            else:
                who, rest = "", line
            items.append({"n": who, "t": "", "x": rest, "ty": 1, "md5": "", "tmd5": "",
                          "size": 0, "w": 0, "h": 0, "url": ""})
    if not items:
        return None
    return {"title": title, "items": items}


def _red_packet_title(m: Message, hb: dict) -> str:
    """自己发的红包看 sendertitle，收到的看 receivertitle；都空才退回通用 title。"""
    key = "sender_title" if (m.sender == "我") else "receiver_title"
    return str(hb.get(key) or hb.get("title") or "").strip()


def _red_packet_html(m: Message):
    """微信红包卡片（不套气泡）。

    用户要求的排版：第一行「🧧 + 祝福语」（祝福语字号略小、白色），左下角是
    很小的「微信红包」；背景优先用导出的红包封面图（半透明），没有图就用
    未开封 / 已开封两种橙色（页面设置里可改）。链接和封面地址只放在“详细信息”。
    """
    extra = m.extra if isinstance(m.extra, dict) else {}
    hb = extra.get("hb") if isinstance(extra.get("hb"), dict) else {}
    title = _red_packet_title(m, hb) or "微信红包"
    bg = extra.get("hb_bg") or ""
    bg_html = ""
    if bg:
        bg_html = (f'<div class="hbbg" style="background-image:url('
                   f'&quot;{html_attr(bg)}&quot;)"></div>')
    opened = " open" if extra.get("hb_opened") else ""
    return (f'<div class="hb{opened}">{bg_html}'
            f'<div class="hbrow"><span class="hbi">&#129511;</span>'
            f'<span class="hbt">{html_escape(title)}</span></div>'
            f'<div class="hbf">微信红包</div></div>')


def _namecard_html(m: Message, ctx=None):
    """微信名片卡片（不套气泡；圆角跟气泡同步）。"""
    extra = m.extra if isinstance(m.extra, dict) else {}
    card = extra.get("card") if isinstance(extra.get("card"), dict) else {}
    nick = card.get("nickname") or ""
    if not nick:
        nick = (m.text or "").replace("[名片]", "").replace("[企业微信名片]", "").strip()
    alias = card.get("alias") or ""
    region = " ".join(x for x in (card.get("province"), card.get("city")) if x)
    meta = " · ".join(x for x in (alias, region) if x)
    avatar = extra.get("card_avatar") or card.get("smallheadimgurl") or card.get("bigheadimgurl") or ""
    if avatar:
        ava = (f'<img class="nc-a" src="{html_attr(avatar)}" alt="" loading="lazy" '
               f'decoding="async">')
    else:
        ch = (nick or "?")[:1].upper()
        ava = f'<div class="nc-a">{html_escape(ch)}</div>'
    return (f'<div class="namecard">{ava}<div class="nc-main">'
            f'<div class="nc-n">{html_escape(nick or "微信名片")}</div>'
            + (f'<div class="nc-m">{html_escape(meta)}</div>' if meta else "")
            + '</div><div class="nc-tag">名片</div></div>')


def render_message_html(m: Message, show_name=False, show_time=True, ctx=None):
    """把一条消息渲染成微信风格的 HTML 片段。

    * 自己的气泡绿色 #B9F2B1、对方的 #F0F0F2，背景 #FBFBFB，**气泡没有描边**；
    * 自己/对方的气泡分别是「右上角直角 / 左上角直角」，不带小凸起，圆角可调；
    * 引用块可点击精准跳转；引用图片直接显示小图；发送人同行显示；
    * 语音用自定义播放器（水平进度条可拖动 + 最右侧灰色时长，没有音量条）；
    * 合并转发折叠成卡片，只显示前 5 行，点开弹窗看全部。
    """
    ctx = ctx_ctx(ctx)
    extra = m.extra if isinstance(m.extra, dict) else {}
    recovered = bool(extra.get("recovered"))
    stamp = fmt_stamp(m.timestamp) if show_time else ""
    anchor = f"m{m.local_id}" if m.local_id is not None else (
        f"m{m.server_id}" if m.server_id else "")

    # 撤回提示 / 系统消息：居中灰色小字
    if m.kind == "revoked":
        st = f'<span class="st">{html_escape(stamp)}</span>' if stamp else ""
        out = f'<div class="sys">{st}{html_escape(m.text or "[已撤回]")}</div>'
        if m.original_text:
            out += f'<div class="sys orig">原消息：{html_escape(m.original_text)}</div>'
        return out
    if m.kind == "system":
        st = f'<span class="st">{html_escape(stamp)}</span>' if stamp else ""
        raw_html = extra.get("sys_html")
        if raw_html:
            # 红包 / 转账 / 群公告这类是真 HTML 片段：合理渲染，原文留在 data-raw 里备查
            body_html = sys_message_html(raw_html)
        else:
            body_html = linkify(html_escape(m.text or ""))
        raw_attr = (f' data-raw="{html_attr(str(raw_html))}"'
                    if raw_html and len(str(raw_html)) < 4000 else "")
        return (f'<div class="sys"{raw_attr}>{st}{body_html}</div>')

    me = (m.sender == "我")
    row_cls = "row me" if me else "row"
    meta = ""
    if show_name and m.sender:
        # 群聊里每条消息都带发送人（自己的那条用 CSS 隐藏）。这样切换视角时不用
        # 重新导出数据：JS 把 .me 换到别的成员身上，名字自然就出现在正确的位置。
        meta = (f'<div class="who" data-who="{html_attr(m.sender)}">'
                f'{html_escape(m.sender)}</div>')
    if stamp:
        meta += f'<div class="mt">{html_escape(stamp)}</div>'
    if recovered or getattr(m, "revoked", False):
        badge = ('<span class="badge">已撤回 · 原文已恢复</span>' if recovered
                 else '<span class="badge">已撤回</span>')
        meta += badge

    body = ""
    kind = m.kind or "other"

    if kind == "image":
        live = extra.get("live") if isinstance(extra.get("live"), dict) else None
        badge = ""
        if live:
            if live.get("src"):
                badge = (f'<a class="livebadge" href="{html_attr(live["src"])}" '
                         f'data-video="{html_attr(live["src"])}">播放实况</a>')
                if live.get("motion"):
                    badge += (f' <a class="livebadge" href="{html_attr(live["motion"])}" '
                              'target="_blank" rel="noreferrer">实况文件</a>')
            else:
                badge = ('<span class="livebadge" title="实况图片：本机没有实况视频，'
                         '只有静态帧">实况·缺视频</span>')
        if getattr(m, "image_file", ""):
            src = html_escape(m.image_file, quote=True)
            full = html_escape(getattr(m, "image_full", "") or m.image_file, quote=True)
            # 写死宽高：图片还没加载时先占住位置，滚动/引用跳转不会因为图片
            # 懒加载而“跳过去又跑偏”。CSS 里 max-width/max-height + height:auto
            # 仍然保证小屏和超大图不变形。
            dim = ""
            try:
                iw, ih = int(extra.get("img_w") or 0), int(extra.get("img_h") or 0)
                if iw > 0 and ih > 0:
                    dim = f' width="{iw}" height="{ih}"'
            except (TypeError, ValueError):
                dim = ""
            body = (f'<a class="piclink" href="{full}" target="_blank" rel="noreferrer">'
                    f'<img class="pic" src="{src}" data-full="{full}" alt="图片"{dim} '
                    f'loading="lazy" decoding="async"></a>{badge}')
            if extra.get("thumb_only"):
                body += '<div class="foot">只有缩略图（原图没同步到这台电脑）</div>'
        elif extra.get("media_error") == "locked":
            body = _bubble('<span class="mono">[图片] 已加密，需要「图片密钥」才能导出'
                           '（请在聊天记录页填写已有的图片密钥）</span>') + badge
        else:
            body = _bubble('<span class="mono">[图片] 电脑上没有这张图的缓存</span>')
            if live:
                body += badge
    elif kind == "video":
        secs = (extra.get("playlength") or 0)
        dur = f"{secs}&#8243;" if secs else ""
        if getattr(m, "video_file", ""):
            poster = ""
            if getattr(m, "video_thumb", ""):
                poster = f' poster="{html_escape(m.video_thumb, quote=True)}"'
            src = html_escape(m.video_file, quote=True)
            body = (f'<video class="video" controls preload="none"{poster} src="{src}"></video>'
                    f'<div class="foot">视频 {dur}</div>')
        else:
            body = _bubble(f'<span class="mono">[视频]</span>'
                           + (f' <span class="mono">{dur}</span>' if dur else ""))
    elif kind == "voice":
        refer = extra.get("refer") if isinstance(extra.get("refer"), dict) else None
        # 语音回复：语音本体一个气泡，语音转文字紧挨着语音气泡下方，
        # 再下面是引用的消息（用户要求转写和语音之间不要隔东西）。
        body = _voice_html(m)
        if m.transcript:
            # 不要加“语音转文字：”标注，直接把文字放在语音下面
            body += f'<div class="tr">{html_escape(m.transcript)}</div>'
        elif not getattr(m, "voice_file", ""):
            body += '<div class="foot">（本地没有这段语音的音频）</div>'
        if refer:
            body += _quote_html(refer, ctx)
    elif kind in ("app", "file"):
        title = extra.get("title") or ""
        des = extra.get("des") or ""
        url = extra.get("url") or ""
        atype = extra.get("type") or 0
        label = APPMSG_LABEL.get(atype, "链接")
        if atype in (6, 74):
            label = "文件"
        record = extra.get("record") if isinstance(extra.get("record"), dict) else None
        refer = extra.get("refer") if isinstance(extra.get("refer"), dict) else None
        if atype == 2001:
            # 微信红包：独立卡片，不显示链接；链接/封面在「详细信息」里
            body = _red_packet_html(m)
        elif record:
            # 合并转发的聊天记录：折叠卡片（内容在弹窗里看）
            body = _forward_html(record)
        elif refer:
            # 引用回复：正文一个气泡，引用消息的单独气泡放在它下面。
            text = title or m.text or ""
            inner = [f'<div class="rt">{linkify(html_escape(text))}</div>']
            if des and des != title:
                inner.append(f'<div class="d">{html_escape(des)}</div>')
            body = _bubble("".join(inner)) + _quote_html(refer, ctx)
        else:
            wide = " wide" if atype in (19, 40) else ""
            inner = [f'<div class="t">{html_escape(title or m.text or "[文件]")}</div>']
            if des and des != title:
                inner.append(f'<div class="d">{html_escape(des)}</div>')
            if extra.get("fileext"):
                inner.append(f'<div class="tag">{html_escape(label)} · '
                             f'{html_escape(extra.get("fileext") or "")} · '
                             f'{html_escape(human_size(extra.get("totallen") or 0))}</div>')
            elif atype not in (57, 62):
                inner.append(f'<div class="tag">{html_escape(label)}</div>')
            if getattr(m, "file_path", ""):
                inner.append(f'<a class="dl" href="{html.escape(m.file_path, quote=True)}" '
                             f'target="_blank" rel="noreferrer">&#128229; 打开文件</a>')
            elif url:
                inner.append(f'<a class="dl" href="{html.escape(url, quote=True)}" '
                             f'target="_blank" rel="noreferrer">打开链接</a>')
            body = f'<div class="card{wide}">{"".join(inner)}</div>'
    elif kind == "sticker":
        body = _sticker_html(m)
    elif kind == "card":
        body = _namecard_html(m, ctx)
    else:
        refer = extra.get("refer") if isinstance(extra.get("refer"), dict) else None
        text = m.text or ""
        body = _bubble(linkify(html_escape(text)))
        if refer:
            body += _quote_html(refer, ctx)

    attrs = f' id="{html_escape(anchor, quote=True)}"' if anchor else ""
    if m.server_id:
        attrs += f' data-sid="{m.server_id}"'
    return (f'<div class="{row_cls}"{attrs}>{_avatar_html(m)}'
            f'<div class="body">{meta}{body}</div></div>')


def message_search_preview(m: Message) -> str:
    parts = dict.fromkeys(p.strip() for p in (m.sender, m.text, m.transcript) if p and p.strip())
    return re.sub(r"\s+", " ", " ".join((*parts, fmt_time(m.timestamp)))
                  .replace("\u2005", " ").replace("\u200b", "")).strip()


def message_search_text(m: Message) -> str:
    """消息的可搜索纯文本（页面里前端搜索用，导出时算好，省得浏览器解析 HTML）。

    关键：微信引用回复的 ``text`` 已经是 ``正文←谁: 原文``，转发记录的 ``text``
    也拼过前 30 条；如果再把 ``extra.title/des/refer/record`` 原样追加一遍，
    搜索结果就会出现“嗯，确实←我觉得不值当 嗯，确实 我觉得不值当”这种重复。
    这里按“已经出现过就不再追加”去重，既保留 URL / 文件扩展名等额外信息，
    又不让同一条正文重复显示。
    """
    parts = [m.sender or "", m.text or "", m.transcript or ""]
    extra = m.extra if isinstance(m.extra, dict) else {}
    seen = " ".join(p for p in parts if p).lower()

    def add(value):
        nonlocal seen
        value = str(value or "").strip()
        if not value:
            return
        low = value.lower()
        if low in seen:
            return
        parts.append(value)
        seen += " " + low

    # 红包的通用 title/des 是“微信红包 / 我给你发了一个红包…”，没有搜索价值；
    # m.text 里已经有真正的祝福语，只保留它。
    is_redpacket = (m.kind == "app" and int(extra.get("type") or 0) == 2001)
    if is_redpacket:
        add(fmt_time(m.timestamp))
        txt = " ".join(p for p in parts if p).replace("\u2005", " ").replace("\u200b", "")
        return re.sub(r"\s+", " ", txt).strip().lower()

    for key in ("title", "des", "url", "fileext", "type_name"):
        add(extra.get(key))
    refer = extra.get("refer")
    if isinstance(refer, dict):
        add(refer.get("displayname"))
        add(refer_preview(refer) or refer.get("text"))
    record = extra.get("record")
    if isinstance(record, dict):
        add(record.get("title"))

        def _walk(items, depth=0):
            for item in (items or [])[:400]:
                if depth > 4:
                    return
                if isinstance(item, dict):
                    add(item.get("n"))
                    add(item.get("x"))
                    add(item.get("url"))
                    if isinstance(item.get("rec"), dict):
                        add(item["rec"].get("title"))
                        _walk(item["rec"].get("items") or [], depth + 1)
                elif isinstance(item, (list, tuple)):
                    add(item[0] if len(item) > 0 else "")
                    add(item[2] if len(item) > 2 else "")

        _walk(record.get("items") or [])
    if getattr(m, "file_name", ""):
        add(m.file_name)
    add(fmt_time(m.timestamp))
    txt = " ".join(p for p in parts if p).replace("\u2005", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", txt).strip().lower()


def message_anchor(m: Message) -> str:
    if m.local_id is not None:
        return f"m{m.local_id}"
    if m.server_id:
        return f"m{m.server_id}"
    return ""


def message_details(m: Message) -> dict:
    """一条消息的“原始导出信息”（页面「详细信息」用的紧凑字典）。

    只放页面上看不到、但排查/存档时想知道的东西：本地号、服务器号、类型、
    排序戳、发送者 wxid、媒体 md5 和导出路径、文件大小、实况、引用、转发清单……
    空值一律不写，尽量不把 days/*.js 撑大。
    """
    extra = m.extra if isinstance(m.extra, dict) else {}
    o = {
        "lid": m.local_id, "sid": m.server_id, "lt": m.local_type,
        "base": m.base_type, "sub": m.sub_type, "ss": m.sort_seq, "ts": m.timestamp,
        "snd": m.sender or "", "usr": m.sender_user or "", "k": m.kind or "",
    }

    def put(key, val):
        if val not in (None, "", 0, [], {}, "0"):
            o[key] = val

    # 正文：纯文本消息正文在页面 DOM 里就有，不用重复存；其它类型（卡片/系统/引用）
    # 的正文是拼出来的，只存在于这里。
    if (m.kind or "") not in ("text", "other"):
        put("text", (m.text or "")[:400])
    if m.transcript:
        put("tr", (m.transcript or "")[:400])
    if "voice_ms_raw" in extra:
        raw_ms = extra["voice_ms_raw"]
        if raw_ms:
            o["dur"] = int(raw_ms) if raw_ms.isdecimal() else raw_ms
    elif m.voice_length_ms:
        put("dur", int(m.voice_length_ms))
    if extra.get("playlength"):
        put("dur", int(extra.get("playlength") or 0) * 1000)
    if extra.get("type") and (m.kind or "") == "app":
        put("at", int(extra.get("type") or 0))
    md5 = str(extra.get("md5") or "").lower()
    if md5:
        put("md5", md5)
    for value, key in ((getattr(m, "image_file", ""), "img"),
                       (getattr(m, "image_full", ""), "full"),
                       (getattr(m, "video_file", ""), "vid"),
                       (getattr(m, "video_thumb", ""), "poster"),
                       (getattr(m, "voice_file", ""), "voice"),
                       (getattr(m, "sticker_file", ""), "stk"),
                       (getattr(m, "file_path", ""), "file")):
        if value:
            put(key, value)
    if extra.get("thumb_only"):
        o["thumb"] = 1
    if extra.get("media_error"):
        o["miss"] = m.kind or "media"
    # 导出的媒体文件字节数（分析工具按大小排序时直接用，不用再去扫磁盘）
    if extra.get("media_size"):
        put("sz", int(extra.get("media_size") or 0))
    live = extra.get("live")
    if isinstance(live, dict):
        o["live"] = {k: live.get(k) for k in ("md5", "hdmd5", "dur", "plat", "still",
                                               "size", "hdsize", "src", "motion")
                     if live.get(k) not in (None, "", 0, "0")}
    # 红包：祝福语 / 链接 / 背景图路径 / 背景图原始链接 / 是否开封
    hb = extra.get("hb")
    if isinstance(hb, dict) and hb:
        put("hbtitle", _red_packet_title(m, hb) or hb.get("title"))
        put("hbsendid", hb.get("sendid"))
        put("hblink", hb.get("url") or hb.get("nativeurl"))
        if extra.get("hb_bg"):
            put("hbbg", extra.get("hb_bg"))
        put("hbbgurl", extra.get("hb_bg_url") or next(iter(hb.get("cover_urls") or []), ""))
        o["hbopen"] = 1 if extra.get("hb_opened") else 0
    # 名片：昵称 / 微信号 / 地区 / 名片头像
    card = extra.get("card")
    if isinstance(card, dict) and card:
        put("ncname", card.get("nickname"))
        put("ncalias", card.get("alias"))
        put("ncuser", card.get("username"))
        put("ncavatar", extra.get("card_avatar") or card.get("smallheadimgurl")
            or card.get("bigheadimgurl"))
    refer = extra.get("refer")
    if isinstance(refer, dict) and refer:
        view = refer_to_view(refer)
        if view:
            o["ref"] = {k: view.get(k) for k in ("who", "sid", "text", "createtime")
                        if view.get(k) not in (None, "", 0)}
    record = extra.get("record")
    if isinstance(record, dict):
        items = record.get("items") or []
        fwd = {"t": record.get("title") or "转发的聊天记录", "n": len(items)}
        files = []
        misses = []

        def _walk_fwd(seq, depth=0):
            if depth > 4:
                return
            for it in seq:
                if not isinstance(it, dict):
                    continue
                if it.get("i"):
                    files.append([it["i"], int(it.get("s") or 0)])
                if it.get("miss"):
                    misses.append(1)
                if isinstance(it.get("rec"), dict):
                    _walk_fwd(it["rec"].get("items") or [], depth + 1)

        _walk_fwd(items)
        if files:
            fwd["i"] = files
        if misses:
            fwd["miss"] = len(misses)
        o["fwd"] = fwd
    if extra.get("sys_html"):
        put("raw", str(extra.get("sys_html"))[:3000])
    if extra.get("recovered"):
        o["rec"] = 1
    return o


def message_record(m: Message, show_name=False, ctx=None) -> dict:
    """一条消息 → 页面用的紧凑 JSON 数据。"""
    record = {
        "t": int(m.timestamp or 0),
        "s": 1 if (m.sender == "我") else 0,
        # 发送者 wxid / 显示名：切换视角时页面按这两个字段决定谁在左边、谁在右边
        "u": m.sender_user or "",
        "sn": m.sender or "",
        "d": fmt_day(m.timestamp),
        "dk": day_key(m.timestamp),
        "h": render_message_html(m, show_name=show_name, ctx=ctx),
        "x": message_search_preview(m),
        "id": message_anchor(m),
        "sid": str(m.server_id or ""),
        "k": m.kind or "",
        "o": message_details(m),
    }
    if m.revoked or m.kind == "revoked" or (m.extra or {}).get("recovered"):
        record["r"] = 1
    search = message_search_text(m)
    if search != record["x"].lower():
        record["sx"] = search
    return record



def _record_json(m: Message, show_name=False, ctx=None) -> str:
    """JSON 化（顺手把 '</' 转义，避免消息里出现 </script> 把页面截断）。"""
    s = json.dumps(message_record(m, show_name, ctx=ctx), ensure_ascii=False)
    return s.replace("</", "<\\/")


class ChatRenderer:
    """按顺序喂消息，产出页面要的 JSON 记录（日期分隔线由页面按 d 字段自己插）。"""

    def __init__(self, group=False, ctx=None):
        self.last_day = None
        self.count = 0
        self.group = bool(group)
        self.ctx = ctx

    def feed(self, m: Message) -> str:
        self.count += 1
        self.last_day = fmt_day(m.timestamp)
        return _record_json(m, show_name=self.group, ctx=self.ctx)

    def day_of(self, m: Message) -> str:
        return fmt_day(m.timestamp)


def html_defaults(cfg=None) -> dict:
    """导出到页面里的“显示默认值”（GUI 设置页 / config.json 可改）。

    页面左上角齿轮里改完之后点「设为默认值」，会把这些值写到浏览器 localStorage，
    下次打开直接用；这里给的仍是导出时的那份默认值（用于「恢复导出默认」）。
    """
    c = dict(DEFAULT_CONFIG)
    if isinstance(cfg, dict):
        c.update(cfg)

    def _int(key, default, lo, hi):
        try:
            v = int(float(c.get(key) if c.get(key) is not None else default))
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    mode = str(c.get("html_time_mode") or "always").strip().lower()
    layout = str(c.get("html_hover_layout") or "v").strip().lower()
    trigger = str(c.get("html_hover_trigger") or "click").strip().lower()

    def _color(key, default):
        value = str(c.get(key) or default).strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{3}([0-9a-fA-F]{3})?", value):
            value = default
        return value

    return {
        "chat": _int("html_chat_width", 880, 520, 1500),
        "bubble": _int("html_bubble_width", 68, 28, 92),
        "radius": _int("html_radius", 12, 0, 26),
        "time": "gap" if mode == "gap" else "always",
        "timefmt": str(c.get("html_time_format") or DEFAULT_TIME_FORMAT),
        "emoji": bool(c.get("html_emoji", True)),
        "transcript": bool(c.get("html_transcript", True)),
        "hlayout": "h" if layout == "h" else "v",
        "htrigger": "click" if trigger == "click" else "hover",
        "selfc": _color("html_bubble_self", "#B9F2B1"),
        "otherc": _color("html_bubble_other", "#F0F0F2"),
        "hlc": _color("html_highlight", "#EDF7E8"),
        "hbuc": _color("html_hb_unopened", "#FA9D3B"),
        "hboc": _color("html_hb_opened", "#FDCE9D"),
        "sns_like_time": bool(c.get("sns_like_time", True)),
    }


def _page_head(title, defaults=None):
    d = html_defaults(defaults)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_escape(title)}</title><style>{CSS}</style></head>
<body>
<script>window.WX_DEFAULTS = {json.dumps(d, ensure_ascii=False)};</script>
"""


# 每个聊天页面都要带的公共“零件”：设置面板 / 大图 / 转发弹窗 / 详细信息弹窗 / 语音播放器
PAGE_PARTS = SETTINGS_PANEL + r"""
<button class="backref" id="backref" type="button" title="回到点击引用之前看的位置">回到引用</button>
<audio id="wxAudio" preload="none" hidden></audio>
<div class="lightbox" id="lightbox"><img id="lightboxImg" alt=""><video id="lightboxVideo" controls hidden></video></div>
<div class="modal" id="fwdModal">
  <div class="mwin">
    <div class="mhead">
      <div class="mt2" id="fwdTitle">转发的聊天记录</div>
      <button class="mbar" id="fwdClose" type="button" title="关闭">&times;</button>
    </div>
    <div class="mbody" id="fwdBody"></div>
  </div>
</div>
<div class="modal" id="detailModal">
  <div class="mwin wide">
    <div class="mhead">
      <div class="mt2" id="detailTitle">详细信息</div>
      <button class="mbar" id="detailClose" type="button" title="关闭">&times;</button>
    </div>
    <div class="mbody" id="detailBody"></div>
  </div>
</div>
"""


def day_html_head(session, day, days, message_count, generated_at, emoji_default=True,
                  single=False, defaults=None, total=None, members=None, self_id=""):
    """一天的聊天页头部。**结尾是 `window.WX_DATA=[`，消息记录由导出流程流式追加。**"""
    name = html_escape(session.get("name") or session.get("username") or "")
    kind = session.get("kind") or ""
    label = session.get("day_label") or (fmt_day(session.get("first")) if session.get("first") else "全部消息")
    if single:
        label = "全部消息"
    n = message_count
    span = ""
    if session.get("first"):
        span = f"{html_escape(session.get('first'))} ~ {html_escape(session.get('last') or '')}"
    mode = "single"
    meta = json.dumps({
        "day": day, "mode": mode, "emoji": bool(emoji_default),
        "total": int(total if total is not None else n), "daydir": "",
        "quotesfile": "quotes.js",
        "username": session.get("username") or "",
        "self": self_id or "",
        "members": members or [],
    }, ensure_ascii=False)
    return _page_head(f"{name} · {label}", defaults) + f"""<header>
  <div class="hrow">
    {SETTINGS_GEAR}
    <div class="htitle">
      <h1>{name}</h1>
      <div class="sub">{html_escape(kind)} · {html_escape(session.get("username") or "")} ·
        {html_escape(label)} · {n} 条{' · ' + span if span else ''} · 导出时间 {html_escape(generated_at)}</div>
    </div>
  </div>
  <div class="tools">
    <span class="qwrap"><input id="q" placeholder="搜索" title="搜索全部消息（空格分隔多个关键词）"><button class="qclear" id="qClear" type="button" title="清空搜索内容">&times;</button></span>
    <input id="tq" type="datetime-local" title="跳到某天里的某个时间">
    <button class="btn" id="jump" type="button">跳转</button>
    <span class="mono" id="hit">共 {n} 条</span>
  </div>
</header>
{PAGE_PARTS}
<div class="results" id="results"></div>
<main><div id="topSentinel" class="sentinel"></div>
<div id="list"></div><div id="sentinel" class="sentinel"></div></main>
<script>window.WX_META = {meta};</script>
<script>window.WX_DATA = [
"""


DAY_HTML_FOOT = """
];
</script>
<script src="days.js"></script>
<script>""" + EMOJI_JS + """</script>
<script>""" + SETTINGS_JS + """</script>
<script>""" + CHAT_JS + """</script>
<footer class="tip">导出自本机微信数据库 · 图片 / 语音 / 表情都在本文件夹的 media 目录里</footer>
</body></html>"""


# --------------------------------------------------------------------------- #
# 连贯连续模式：index.html 只是壳，每天的数据在 days/<YYYYMMDD>.js 里，
# 滚动时按需加载，看上去就是一条从最早到现在连续的聊天流。
# --------------------------------------------------------------------------- #
def continuous_head(session, total, generated_at, first_key="", last_key="",
                    defaults=None, days_count=0, members=None, self_id=""):
    name = html_escape(session.get("name") or session.get("username") or "")
    kind = html_escape(session.get("kind") or "")
    user = html_escape(session.get("username") or "")
    span = f"{html_escape(first_key)} ~ {html_escape(last_key)}" if first_key and last_key else ""
    meta = json.dumps({
        "day": first_key, "mode": "continuous", "total": int(total or 0),
        "daydir": "days/", "searchfile": "search.js", "quotesfile": "quotes.js",
        "username": session.get("username") or "",
        "self": self_id or "",
        "members": members or [],
    }, ensure_ascii=False)
    return _page_head(f"{name} · 聊天记录", defaults) + f"""<header>
  <div class="hrow">
    {SETTINGS_GEAR}
    <div class="htitle">
      <h1>{name}</h1>
      <div class="sub">{kind} · {user} · {days_count} 天 · {int(total or 0)} 条
        {'· ' + span if span else ''} · 导出时间 {html_escape(generated_at)}</div>
    </div>
  </div>
  <div class="tools">
    <span class="qwrap"><input id="q" placeholder="搜索…" title="搜索全部聊天记录（空格分隔多个关键词）"><button class="qclear" id="qClear" type="button" title="清空搜索内容和日期范围">&times;</button></span>
    <input id="qFrom" type="date" title="只搜这个日期之后">
    <input id="qTo" type="date" title="只搜这个日期之前">
    <button class="btn" id="qBtn" type="button">搜索</button>
    <input id="tq" type="datetime-local" title="跳到某天里的某个时间">
    <button class="btn" id="jump" type="button">跳转</button>
    <span class="mono" id="hit">共 {int(total or 0)} 条</span>
  </div>
</header>
{PAGE_PARTS}
<div class="results" id="results"></div>
<main><div id="topSentinel" class="sentinel"></div>
<div id="list"></div><div id="sentinel" class="sentinel"></div></main>
<script>window.WX_META = {meta};</script>
<script src="days.js"></script>
<script>""" + EMOJI_JS + """</script>
<script>""" + SETTINGS_JS + """</script>
<script>""" + CHAT_JS + """</script>
<footer class="tip">连贯模式 · 滚动到底部会自动加载后面那几天（数据在 days 文件夹里）</footer>
</body></html>"""


def day_data_head(key):
    """连续模式每天的数据文件头（流式追加记录）。"""
    return f'window.WX_DAY("{html_escape(key)}", [\n'


DAY_DATA_FOOT = "\n]);\n"


def build_days_js(day_list):
    payload = [{"key": d.get("key"), "file": d.get("file"),
                "label": d.get("label"), "count": d.get("count"),
                "t0": d.get("t0", 0), "t1": d.get("t1", 0)} for d in day_list or []]
    return "window.WX_DAYS = " + json.dumps(payload, ensure_ascii=False) + ";\n"


def build_search_js(day_entries):
    """day_entries: [{'d': '20260617', 't': [搜索文本, ...]}]"""
    return "window.WX_SEARCH = " + json.dumps(day_entries, ensure_ascii=False) + ";\n"


def build_quotes_js(quotes):
    """引用反向索引：``{server_id: [[日期key, 当天第几条, 发送者, 时间, 摘要], …]}``。

    页面上鼠标悬浮消息 → 点「被引」→ 读这个文件，列出所有引用了这条消息的消息。
    用单独文件而不是塞进 days/*.js，是因为引用只可能出现在被引用消息**之后**
    （导出时按时间流式写，早先那天的文件已经写完了）。
    """
    payload = {}
    for sid, rows in (quotes or {}).items():
        sid = str(sid or "")
        if not sid or not rows:
            continue
        payload[sid] = rows[:200]
    return "window.WX_QUOTES = " + json.dumps(payload, ensure_ascii=False) + ";\n"


def build_day_html(session, messages, account_wxid, generated_at, days=None,
                   emoji_default=True, single=True, ctx=None, defaults=None):
    """一次性版本（测试 / 小数据用；导出流水线是流式写）。"""
    msgs = list(messages)
    r = ChatRenderer(group=(session.get("kind") == "群聊"), ctx=ctx)
    body = ",\n".join(r.feed(m) for m in msgs)
    if msgs:
        session = dict(session)
        session.setdefault("first", fmt_time(msgs[0].timestamp))
        session.setdefault("last", fmt_time(msgs[-1].timestamp))
    head = day_html_head(session, day_key(msgs[0].timestamp) if msgs else "",
                         days or [], len(msgs), generated_at, emoji_default, single=single,
                         defaults=defaults)
    return head + body + "\n" + DAY_HTML_FOOT


def build_session_html(session, messages, account_wxid, generated_at, ctx=None, defaults=None):
    """兼容旧测试：单个文件（不按天拆）的完整聊天页。"""
    return build_day_html(session, messages, account_wxid, generated_at, single=True,
                          ctx=ctx, defaults=defaults)

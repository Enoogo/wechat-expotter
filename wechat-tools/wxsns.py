# -*- coding: utf-8 -*-
"""
wxsns.py — 朋友圈（Moments / Sns）读取与导出

数据来源（微信 4.1.x 实测）：

    db_storage/sns/sns.db
      * SnsTimeLine(tid, user_name, content, pack_info_buf)
            content 是一段 XML：<SnsDataItem><TimelineObject>…</TimelineObject>
            <LocalExtraInfo> 里带昵称、点赞、评论（**每条都有 create_time**）。
      * SnsMessage_tmp3(local_id, create_time, type, feed_id, from_username,
            from_nickname, content, comment_id, …)
            type=1 点赞、type=2 评论；feed_id 就是 SnsTimeLine.tid。
            只覆盖“别人给我点赞/评论”的通知，用来补全点赞时间。
      * alpha_moments_deleted_v1(source_table, source_id, user_name, content,
            packed_info, source_type, create_time, captured_at_unix_ms)
            **微信自己留的“已删除朋友圈”副本** —— 朋友圈防撤回的第一层数据源。
      * 我们自己的触发器缓存 _wrg_sns_cache（装防撤回时建）—— 第二层。

媒体文件（实测）：
      * 朋友圈图片在 ``cache/<YYYY-MM>/Sns/Img/<2>/<30位十六进制>``，
        内容和聊天图片一样是 ``\\x07\\x08V2\\x08\\x07`` 的 .dat（AES+XOR，账号密钥）。
      * 朋友圈视频在 ``cache/<YYYY-MM>/Sns/Video/<2>/<hash>.mp4``（明文 MP4）。
      * 图片缓存名是“朋友圈 ID_媒体 ID_档位”的 MD5，评论图片的第一段也用媒体 ID。
        档位 2 是大图，1 是缩略图。另按解码文件的 MD5 匹配保留原始字节的缓存。
      * 实况图 = 一张静态图 + 一个 ``<LivePhoto><liveMedia>`` 视频（md5/duration）。
        原图原样导出（不改格式、不重编码），需要看实况就用 JarkViewer 打开导出的文件。
"""
from __future__ import annotations

import os
import io
import re
import json
import html
from moment_links import LAZY_START, LAZY_JUMP, STATIC_SCRIPT
import time
import shutil
import tempfile
import base64
import binascii
import hashlib
import filecmp
import datetime
import subprocess
import urllib.request
import urllib.error
import urllib.parse

from pathlib import Path

import wxarchive
import wxcore
import wxmedia

SNC_DB = ("sns", "sns.db")

DEFAULT_JARKVIEWER = r""

CACHE_TABLE = "_wrg_sns_cache"
HISTORY_TABLE = "_wrg_sns_history"


# --------------------------------------------------------------------------- #
# 朋友圈 CDN 加密：WxIsaac64 keystream（纯 Python，实测能解开 4.1.15 的 x-Enc 图片/
# 实况视频）。算法和公开分析一致，但有两个容易踩错的点：
#   * 初始化用 8 个 “prescrambled golden ratio” 常量，而且**不做标准 ISAAC64 的
#     4 轮预混**（WeChat 的 WxIsaac64 少了这一步；做了就完全对不上）；
#   * 每个 64 位字按**大端**、并按 randrsl 的**逆序**输出。
# 用 key=17329462160900833759 的图片密文验证过：解出来是 JPEG，尺寸 1440×1920。
# --------------------------------------------------------------------------- #
_ISAAC64_C = (
    0x647C4677A2884B7C, 0xB9F8B322C73AC862, 0x8C0EA5053D4712A0, 0xB29B2E824A595524,
    0x82F053DB8355E0CE, 0x48FE4A0FA5A09315, 0xAE985BF2CBFC89ED, 0x98F5704F6C44C0AB,
)
_MASK64 = (1 << 64) - 1


def _isaac64_mix(v):
    a, b, c, d, e, f, g, h = v
    m = _MASK64
    a = (a - e) & m
    f = (f ^ (h >> 9)) & m
    h = (h + a) & m
    b = (b - f) & m
    g = (g ^ ((a << 9) & m)) & m
    a = (a + b) & m
    c = (c - g) & m
    h = (h ^ (b >> 23)) & m
    b = (b + c) & m
    d = (d - h) & m
    a = (a ^ ((c << 15) & m)) & m
    c = (c + d) & m
    e = (e - a) & m
    b = (b ^ (d >> 14)) & m
    d = (d + e) & m
    f = (f - b) & m
    c = (c ^ ((e << 20) & m)) & m
    e = (e + f) & m
    g = (g - c) & m
    d = (d ^ (f >> 17)) & m
    f = (f + g) & m
    h = (h - d) & m
    e = (e ^ ((g << 14) & m)) & m
    g = (g + h) & m
    return [a, b, c, d, e, f, g, h]


class WxIsaac64:
    """微信 ``WxIsaac64(key)`` 的纯 Python 实现（只用来生成解密密钥流）。"""

    __slots__ = ("mm", "aa", "bb", "cc")

    def __init__(self, seed):
        m = _MASK64
        try:
            seed = int(seed) & m
        except (TypeError, ValueError):
            seed = 0
        rsl = [0] * 256
        rsl[0] = seed
        mm = [0] * 256
        st = list(_ISAAC64_C)
        # 注意：这里**没有**标准 ISAAC64 的 “for 4 次 mix()” 预混
        for d in range(0, 256, 8):
            st = [(st[k] + rsl[d + k]) & m for k in range(8)]
            st = _isaac64_mix(st)
            mm[d:d + 8] = st
        for t in range(0, 256, 8):
            st = [(st[k] + mm[t + k]) & m for k in range(8)]
            st = _isaac64_mix(st)
            mm[t:t + 8] = st
        self.mm = mm
        self.aa = self.bb = self.cc = 0

    def _block(self):
        m = _MASK64
        mm = self.mm
        self.cc = (self.cc + 1) & m
        self.bb = (self.bb + self.cc) & m
        out = [0] * 256
        aa = self.aa
        bb = self.bb
        for t in range(256):
            x = mm[t]
            if t & 3 == 0:
                aa = (aa ^ (((aa << 21) & m) ^ m)) & m
            elif t & 3 == 1:
                aa = (aa ^ (aa >> 5)) & m
            elif t & 3 == 2:
                aa = (aa ^ ((aa << 12) & m)) & m
            else:
                aa = (aa ^ (aa >> 33)) & m
            aa = (mm[(t + 128) & 255] + aa) & m
            r = (mm[(x >> 3) & 255] + aa + bb) & m
            mm[t] = r
            bb = (mm[(r >> 11) & 255] + x) & m
            out[t] = bb
        self.aa = aa
        self.bb = bb
        return out

    def keystream(self, size):
        """生成 ``size`` 字节密钥流：每块按 randrsl 逆序、每个字大端输出。"""
        size = int(size or 0)
        if size <= 0:
            return b""
        out = bytearray()
        while len(out) < size:
            for word in reversed(self._block()):
                out += word.to_bytes(8, "big")
        return bytes(out[:size])



# --------------------------------------------------------------------------- #
# XML 解析
# --------------------------------------------------------------------------- #
def decode_sns_content(value) -> str:
    """SnsTimeLine.content 有 4 种形态：zstd/裸 bytes、明文 XML、hex、base64。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if raw[:4] == b"\x28\xb5\x2f\xfd":
            return wxcore.zdec(raw)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("utf-8", "replace")
    text = str(value)
    s = text.strip()
    if not s:
        return ""
    if s.startswith("<"):
        return s
    if re.fullmatch(r"[0-9a-fA-F]+", s) and len(s) >= 64 and len(s) % 2 == 0:
        try:
            raw = binascii.unhexlify(s)
            if raw[:4] == b"\x28\xb5\x2f\xfd":
                return wxcore.zdec(raw)
            return raw.decode("utf-8", "replace")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            pass
    if re.fullmatch(r"[A-Za-z0-9+/=\s]+", s) and len(s) >= 64:
        try:
            raw = base64.b64decode(s + "=" * (-len(s) % 4))
            if raw[:4] == b"\x28\xb5\x2f\xfd":
                return wxcore.zdec(raw)
            return raw.decode("utf-8", "replace")
        except Exception:
            pass
    return text


def _txt(xml, tag, default=""):
    return wxcore.xml_tag(xml, tag, default)


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _attr_int(raw, name, default=0):
    return _int(wxcore.xml_attr(raw, name, ""), default)


def parse_media(xml: str):
    """<ContentObject> 里的媒体列表 → [dict]"""
    items = []
    for i, m in enumerate(re.finditer(r"<media>(.*?)</media>", xml, re.S)):
        body = m.group(1)
        typ = _txt(body, "type")
        # 后面的 <size>/<url> 只属于这一个 media：把 liveMedia 段排除掉再取
        live_part = ""
        lm = re.search(r"<liveMedia>(.*?)</liveMedia>", body, re.S)
        if lm:
            live_part = lm.group(1)
            body_wo_live = body.replace(lm.group(0), "")
        else:
            body_wo_live = body
        url_m = re.search(r"<url\b([^>]*)>(.*?)</url>", body_wo_live, re.S)
        url_attrs = url_m.group(1) if url_m else ""
        size_m = re.search(r"<size\b([^>]*)/?>", body_wo_live)
        size_attrs = size_m.group(1) if size_m else ""
        item = {
            "idx": i,
            "media_id": _txt(body_wo_live, "id"),
            "type": _int(typ, 0),
            "md5": wxcore.xml_attr(url_attrs, "md5").lower(),
            "url": (url_m.group(2).strip() if url_m else ""),
            "hdmd5": wxcore.xml_attr(url_attrs, "videomd5").lower(),
            "thumb_url": "",
            "w": _attr_int(size_attrs, "width"),
            "h": _attr_int(size_attrs, "height"),
            "total": _attr_int(size_attrs, "totalSize"),
            "duration": _float(_txt(body_wo_live, "videoDuration"), 0.0),
            "desc": _txt(body, "description"),
            "live": None,
            # 下载 / 解密要用：key（seed）+ token（鉴权）；视频的 key 在 <enc key> 里
            "key": wxcore.xml_attr(url_attrs, "key"),
            "token": wxcore.xml_attr(url_attrs, "token"),
            "enc_key": "",
        }
        enc_m = re.search(r'<enc\b[^>]*\bkey="(\d+)"', body_wo_live)
        if enc_m:
            item["enc_key"] = enc_m.group(1)
        tm = re.search(r"<thumb\b[^>]*>([^<]+)</thumb>", body_wo_live)
        if tm:
            item["thumb_url"] = tm.group(1).strip()
        if live_part:
            lurl = re.search(r"<url\b([^>]*)>(.*?)</url>", live_part, re.S)
            lsize = re.search(r"<size\b([^>]*)/?>", live_part)
            lenc = re.search(r'<enc\b[^>]*\bkey="(\d+)"', live_part)
            still_ms = _int(_txt(live_part, "liveStillImageTimeMs"), 0)
            # 微信有两套量纲：1333（毫秒）和 1300000（微秒）；统一成毫秒
            if still_ms > 60000:
                still_ms = int(round(still_ms / 1000.0))
            item["live"] = {
                "md5": (wxcore.xml_attr(lurl.group(1), "md5").lower() if lurl else ""),
                "url": _txt(live_part, "url"),
                "hdmd5": (wxcore.xml_attr(lurl.group(1), "videomd5").lower() if lurl else ""),
                "w": _attr_int(lsize.group(1), "width") if lsize else 0,
                "h": _attr_int(lsize.group(1), "height") if lsize else 0,
                "total": _attr_int(lsize.group(1), "totalSize") if lsize else 0,
                "duration": _float(_txt(live_part, "videoDuration"), 0.0),
                "still_ms": still_ms,
                "key": (wxcore.xml_attr(lurl.group(1), "key") if lurl else ""),
                "token": (wxcore.xml_attr(lurl.group(1), "token") if lurl else ""),
            }
            if lenc:
                item["live"]["enc_key"] = lenc.group(1)
        if item["type"] == 2:
            item["kind"] = "image"
        elif item["type"] == 6:
            item["kind"] = "video"
        else:
            item["kind"] = "other"
        items.append(item)
    return items


def parse_interactions(xml: str, include_deleted=False):
    """解析点赞(type=1) / 评论(type=2)，两种列表都读，且都带 create_time。

    微信 4.x 的 LocalExtraInfo 里，点赞在 ``<like_user_list>``，评论在
    ``<comment_user_list>``。旧代码只按 ``<user_comment>`` 模糊扫描，表面能读到，
    但遇到“当前时间线只有少量互动、旧快照反而更全”时容易漏评论。这里两个列表
    都明确读取，并由 SnsStore 合并所有副本、按用户 + 时间去重。
    """
    likes, comments = [], []
    for m in re.finditer(r"<user_comment>(.*?)</user_comment>", xml, re.S):
        body = m.group(1)
        typ = _int(_txt(body, "type"), 0)
        deleted = bool(_int(_txt(body, "b_deleted"), 0))
        if deleted and not include_deleted:
            continue
        entry = {
            "username": _txt(body, "username"),
            "nickname": _txt(body, "nickname"),
            "display": "",       # 由 SnsStore 用备注/昵称补上
            "time": _int(_txt(body, "create_time")),
            "content": _txt(body, "content"),
            "comment_id": _txt(body, "comment_id"),
            "ref_comment_id": _txt(body, "ref_comment_id"),
            "ref_username": _txt(body, "ref_username"),
            "ref_nickname": _txt(body, "ref_nickname"),
            "type": typ, "deleted": deleted,
        }
        emojis = []
        for emoji in re.findall(r"<emojiinfo\b[^>]*>(.*?)</emojiinfo>", body, re.S):
            md5 = _txt(emoji, "md5").lower()
            if re.fullmatch(r"[0-9a-f]{32}", md5):
                emojis.append({"md5": md5, "desc": _txt(emoji, "desc")})
        if emojis:
            entry["emojis"] = emojis
        images = []
        for image in re.findall(r"<imageinfo\b[^>]*>(.*?)</imageinfo>", body, re.S):
            item = {k: _txt(image, k) for k in ("media_id", "md5", "url", "token", "key")}
            item.update(w=_int(_txt(image, "width")), h=_int(_txt(image, "height")),
                        total=_int(_txt(image, "file_size")))
            if item["media_id"] or item["md5"] or item["url"]:
                images.append(item)
        if images:
            entry["images"] = images
        if typ == 1 and not entry["content"] and not emojis and not images:
            likes.append(entry)          # type=1 且没有正文 ⇒ 点赞
        elif typ == 2 or entry["content"] or emojis or images:
            comments.append(entry)
        else:
            likes.append(entry)
    return likes, comments


def parse_moment(xml: str, include_deleted=False) -> dict | None:
    """一条 SnsDataItem → 归一化的朋友圈记录。"""
    if not xml or "<TimelineObject>" not in xml:
        return None
    m = dict(
        id=_txt(xml, "id"),
        username=_txt(xml, "username"),
        create_time=_int(_txt(xml, "createTime")),
        text=_txt(xml, "contentDesc"),
        private=_int(_txt(xml, "private"), 0),
        is_top=_int(_txt(xml, "isTop"), 0),
        location="",
        content_type=0,
        title="",
        description="",
        content_url="",
        media=[],
        likes=[],
        comments=[],
        nickname="",
        deleted=False,
        source="",
    )
    loc = re.search(r"<location\b([^>]*)>", xml)
    if loc:
        m["location"] = (wxcore.xml_attr(loc.group(1), "poiname")
                         or wxcore.xml_attr(loc.group(1), "label"))
    co = re.search(r"<ContentObject>(.*?)</ContentObject>", xml, re.S)
    if co:
        body = co.group(1)
        m["content_type"] = _int(_txt(body, "type"), 0)
        m["title"] = _txt(body, "title")
        m["description"] = _txt(body, "description")
        url_m = re.search(r"<contentUrl>([^<]*)</contentUrl>", body)
        m["content_url"] = wxcore.xml_tag(url_m.group(0), "contentUrl") if url_m else ""
        m["media"] = parse_media(body)
    nick = re.search(r"<LocalExtraInfo>(.*?)</LocalExtraInfo>", xml, re.S)
    if nick:
        m["nickname"] = _txt(nick.group(1), "nickname")
        m["likes"], m["comments"] = parse_interactions(nick.group(1), include_deleted)
    # ContentObject 里没有 nickname 时，退回 timeline 里的 sourceNickName
    if not m["nickname"]:
        m["nickname"] = _txt(xml, "sourceNickName")
    return m


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
class SnsStore:
    def __init__(self, store, logger=None):
        self.store = store
        self.log = logger or store.log
        self._conn = None
        self._tables = None
        self._names = {}
        self.video_hints = []
        self.known_videos = []

    def db(self):
        if self._conn is None:
            self._conn = self.store.db(self.store.rel(*SNC_DB))
        return self._conn

    def tables(self):
        if self._tables is None:
            names = set()
            try:
                for (name,) in self.db().execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"):
                    names.add(name)
            except Exception:
                pass
            self._tables = names
        return self._tables

    # ---------------- 点赞 / 评论补充 ----------------
    def _display_name(self, username, nickname=""):
        """备注优先；没有备注再退回微信昵称；都没有才退回 wxid。"""
        u = (username or "").strip()
        n = (nickname or "").strip()
        if u:
            if u in self._names:
                return self._names[u]
            name = ""
            try:
                name = self.store.display_name(u) or ""
            except Exception:
                name = ""
            if name and not wxcore.looks_like_wxid(name):
                self._names[u] = name
                return name
        return n or u

    @staticmethod
    def _norm_text(value):
        return re.sub(r"\s+", " ", str(value or "")).strip()

    def _ident(self, entry):
        """同一个人在时间线里可能同时以备注和原昵称出现；用 wxid 做去重锚点。"""
        u = (entry.get("username") or "").strip()
        if u:
            return "u:" + u
        return "n:" + (entry.get("display") or entry.get("nickname") or "").strip()

    def _like_key(self, entry):
        return (self._ident(entry), _int(entry.get("time")))

    def _comment_key(self, entry):
        return (self._ident(entry), _int(entry.get("time")), self._norm_text(entry.get("content")))

    @staticmethod
    def _fill_missing(old, new):
        """合并同一条互动时，保留更完整的一份（例如 comment_id 非 0、时间非 0）。"""
        for k, v in new.items():
            if k in ("deleted", "display"):
                continue
            if v not in (None, "", 0, "0", []) and old.get(k) in (None, "", 0, "0", []):
                old[k] = v
        # 当前时间线的状态优先，旧通知或旧快照仅补充缺失字段。

    def _merge_list(self, target, incoming, kind, deleted=False):
        index = {}
        by_id = {}
        def comment_id(item):
            cid = str(item.get("comment_id") or "0")
            return (self._ident(item), cid) if kind == "comment" and cid != "0" else None
        for e in target:
            if comment_id(e):
                by_id[comment_id(e)] = e
            index[(self._like_key(e) if kind == "like" else self._comment_key(e))] = e
        for raw in incoming or []:
            item = dict(raw)
            item.setdefault("display", self._display_name(item.get("username"),
                                                           item.get("nickname")))
            key = self._like_key(item) if kind == "like" else self._comment_key(item)
            old = by_id.get(comment_id(item)) or index.get(key)
            if old is None:
                if deleted:
                    item["deleted"] = True
                target.append(item)
                index[key] = item
                if comment_id(item):
                    by_id[comment_id(item)] = item
            else:
                self._fill_missing(old, item)

    def _sns_messages(self):
        """SnsMessage_tmp3 → {feed_id: {"likes": [...], "comments": [...]}}"""
        out = {}
        if "SnsMessage_tmp3" not in self.tables():
            return out
        try:
            rows = self.db().execute(
                "SELECT create_time, type, feed_id, from_username, from_nickname, "
                "content, comment_id, serialized_ref_buf FROM SnsMessage_tmp3").fetchall()
        except Exception:
            try:
                rows = self.db().execute(
                    "SELECT create_time, type, feed_id, from_username, from_nickname, "
                    "content, comment_id, NULL FROM SnsMessage_tmp3").fetchall()
            except Exception:
                return out
        for ct, typ, feed_id, user, nick, content, cid, ref_buf in rows:
            slot = out.setdefault(feed_id, {"likes": [], "comments": []})
            entry = {"username": user or "", "nickname": nick or "", "time": _int(ct),
                     "content": content or "", "comment_id": str(cid or 0),
                     "ref_comment_id": "0", "ref_username": "", "ref_nickname": "",
                     "type": _int(typ, 0)}
            if _int(typ, 0) == 1:
                slot["likes"].append(entry)
            else:
                slot["comments"].append(entry)
        return out

    def _merge_interactions(self, moment, extra, deleted=False):
        """合并另一份点赞/评论（SnsMessage_tmp3 或旧快照）。

        关键：去重键用 **wxid + 时间 + 内容**，不能只用昵称。同一个人有备注
        （高梓璇）和原昵称（阿比大王）时，昵称不同的同一条评论会被误当成两条。
        """
        if not extra:
            return moment
        self._merge_list(moment["likes"], extra.get("likes"), "like", deleted=deleted)
        self._merge_list(moment["comments"], extra.get("comments"), "comment", deleted=deleted)
        return moment

    def _merge_deleted_interactions(self, moment, variant):
        """把“旧快照里出现过、现在没了”的点赞/评论留下（朋友圈防撤回）。"""
        return self._merge_interactions(moment, variant, deleted=True)

    def _normalize_moment(self, moment):
        """统一显示名 + 最终去重（防御旧版 moments.json / 脏数据）。

        评论的**回复对象**也在这里落实：微信把“回复的是谁”放在 ``ref_username``
        （部分版本只有 ``ref_comment_id``）。导出时一定要表现出来，否则
        「曲袁博: 6，还能传染」这种回复看起来就像在跟楼主说话。
        """
        for key in ("likes", "comments"):
            merged, seen = [], set()
            for e in moment.get(key) or []:
                e = dict(e)
                e["display"] = self._display_name(e.get("username"), e.get("nickname"))
                e["nickname"] = e.get("nickname") or e["display"]
                k = self._like_key(e) if key == "likes" else self._comment_key(e)
                if k in seen:
                    # 合并重复项里的补充信息
                    for old in merged:
                        if (self._like_key(old) if key == "likes" else self._comment_key(old)) == k:
                            self._fill_missing(old, e)
                            break
                    continue
                seen.add(k)
                merged.append(e)
            moment[key] = merged
        # ---- 评论：解析“回复的是谁” ----
        by_cid = {}
        for e in moment.get("comments") or []:
            cid = str(e.get("comment_id") or "").strip()
            if cid and cid != "0":
                by_cid.setdefault(cid, e)
        for e in moment.get("comments") or []:
            if e.get("ref_display"):
                continue
            ref = ""
            ref_user = (e.get("ref_username") or "").strip()
            if ref_user:
                ref = self._display_name(ref_user, e.get("ref_nickname") or "")
            if not ref:
                rid = str(e.get("ref_comment_id") or "").strip()
                if rid and rid != "0":
                    tgt = by_cid.get(rid)
                    if tgt:
                        ref = (tgt.get("display") or tgt.get("nickname")
                               or self._display_name(tgt.get("username"), ""))
            # 不要出现“我回复我自己”这种（微信里同一个人连发两条也算）
            if ref and ref != (e.get("display") or e.get("nickname")):
                e["ref_display"] = ref
        moment["display"] = self._display_name(moment.get("username"),
                                               moment.get("nickname"))
        moment["nickname"] = moment.get("nickname") or moment["display"]
        return moment

    # ---------------- 主入口 ----------------
    def moments(self, since=None, until=None, include_deleted=True, limit=0, overlap_day=None):
        """读全部朋友圈（含微信自己留的“已删除”副本），按时间倒序。"""
        by_tid = {}
        order = []

        def put(tid, xml, source, deleted):
            mo = parse_moment(xml, include_deleted=True)
            if not mo:
                return
            key = int(tid)
            old = by_tid.get(key)
            if old is None:
                mo["tid"] = key
                mo["deleted"] = bool(deleted)
                mo["source"] = source
                by_tid[key] = mo
                order.append(key)
            else:
                # 同一条朋友圈既有“当前版本”又有“被删除过的快照”：
                # 快照里可能还留着后来被删掉的点赞/评论 ⇒ 稍后合并（朋友圈防撤回）。
                if deleted:
                    old.setdefault("_variants", []).append(mo)

        try:
            # CAST 成 BLOB：有些行是二进制（zstd），直接按 TEXT 取会让整个查询报
            # “Could not decode to UTF-8 column”，一行都拿不到。
            rows = self.db().execute(
                "SELECT tid, user_name, CAST(content AS BLOB) FROM SnsTimeLine").fetchall()
        except Exception as exc:
            self.log.warn(f"读取 SnsTimeLine 失败：{exc}")
            rows = []
        for tid, user, content in rows:
            xml = decode_sns_content(content)
            if "<TimelineObject>" not in xml:
                continue
            put(tid, xml, "SnsTimeLine", False)

        if include_deleted:
            for table, label in ((CACHE_TABLE, "防撤回缓存"), (HISTORY_TABLE, "防撤回历史"),
                                 ("alpha_moments_deleted_v1", "微信已删除副本")):
                if table not in self.tables():
                    continue
                try:
                    if table in (CACHE_TABLE, HISTORY_TABLE):
                        curb = self.db().execute(
                            f"SELECT tid, CAST(content AS BLOB) FROM {table}").fetchall()
                        for tid, content in curb:
                            put(tid, decode_sns_content(content), label, True)
                    else:
                        rows = self.db().execute(
                            f"SELECT source_id, CAST(content AS BLOB) FROM {table}"
                        ).fetchall()
                        for sid, content in rows:
                            try:
                                tid = int(str(sid))
                            except (TypeError, ValueError):
                                continue
                            put(tid, decode_sns_content(content), label, True)
                except Exception as exc:
                    self.log.debug(f"读取 {table} 失败：{exc}")

        extras = self._sns_messages()
        self.video_hints.clear()
        self.known_videos.clear()
        out = []
        for tid in order:
            mo = by_tid[tid]
            variants = mo.pop("_variants", [])
            if variants:
                mo["has_deleted_copy"] = True
                for v in variants:
                    self._merge_deleted_interactions(mo, v)
            # SnsMessage_tmp3 只有“别人给我点赞/评论”的通知；对别人的朋友圈，
            # comment_user_list 才是完整评论来源。这里全部做并集，再统一去重。
            self._merge_interactions(mo, extras.get(tid))
            self._normalize_moment(mo)
            if not include_deleted:
                for field in ("likes", "comments"):
                    mo[field] = [item for item in mo[field] if not item.get("deleted")]
            ct = mo.get("create_time") or 0
            for item in mo.get("media") or []:
                if item["kind"] == "video":
                    self.video_hints.append((item, ct))
                    self.known_videos.append((item, video_hashes(item)))
                if item.get("live"):
                    live = item["live"]
                    self.known_videos.append((live, video_hashes(live)))
            if since and ct and ct < since:
                continue
            if until and ct and ct > until:
                continue
            out.append(mo)
        out.sort(key=lambda m: (m.get("create_time") or 0, m.get("id") or ""), reverse=True)
        if limit and len(out) > limit:
            tail = out[int(limit):]
            out = out[:int(limit)]
            if overlap_day:
                out.extend(m for m in tail if wxcore.day_key(m["create_time"]) == overlap_day)
        for mo in out:
            mo["likes"].sort(key=lambda x: x.get("time") or 0)
            mo["comments"].sort(key=lambda x: x.get("time") or 0)
        return out


# --------------------------------------------------------------------------- #
# 媒体
# --------------------------------------------------------------------------- #
def video_hashes(item):
    values = {str(item.get(k) or "").lower() for k in ("md5", "hdmd5")}
    return {value for value in values if re.fullmatch(r"[0-9a-f]{32}", value)}


def _mp4_boxes(data, start, end):
    boxes = []
    while start + 8 <= end:
        size = int.from_bytes(data[start:start + 4], "big")
        kind = data[start + 4:start + 8]
        head = 8
        if size == 1:
            if start + 16 > end:
                return []
            size = int.from_bytes(data[start + 8:start + 16], "big")
            head = 16
        if size == 0:
            size = end - start
        if size < head or start + size > end:
            return []
        boxes.append((kind, start + head, start + size))
        start += size
    return boxes if start == end else []


def _mp4_video_track(data):
    """Return video-track dimensions and duration, excluding the audio tail."""
    boxes = {kind: (a, b) for kind, a, b in _mp4_boxes(data, 0, len(data))}
    if b"mdat" not in boxes or b"moov" not in boxes:
        return None
    for kind, a, b in _mp4_boxes(data, *boxes[b"moov"]):
        if kind != b"trak":
            continue
        track = {kind: (a, b) for kind, a, b in _mp4_boxes(data, a, b)}
        if b"tkhd" not in track or b"mdia" not in track:
            continue
        media = {kind: data[a:b] for kind, a, b in _mp4_boxes(data, *track[b"mdia"])
                 if kind in (b"hdlr", b"mdhd")}
        if media.get(b"hdlr", b"")[8:12] != b"vide":
            continue
        a, b = track[b"tkhd"]
        if b - a < 84:
            continue
        w = int.from_bytes(data[b-8:b-4], "big") >> 16
        h = int.from_bytes(data[b-4:b], "big") >> 16
        mdhd = media.get(b"mdhd", b"")
        off, length = (20, 8) if mdhd[:1] == b"\x01" else (12, 4)
        if len(mdhd) < off + 4 + length:
            continue
        scale = int.from_bytes(mdhd[off:off+4], "big")
        duration = int.from_bytes(mdhd[off+4:off+4+length], "big")
        if scale and duration and w and h:
            return w, h, duration / scale
    return None


def _matches_transcode(record, item, ts):
    track = record["track"]
    if not track or not ts or not 0 <= record["time"] - ts <= 30 * 60:
        return False
    w, h, duration = track
    iw, ih = item.get("w") or 0, item.get("h") or 0
    return (iw > 0 and ih > 0 and w >= iw and h >= ih and w * ih == h * iw
            and abs(duration - (item.get("duration") or 0)) <= 0.02)


class SnsDownloader:
    """朋友圈原图 / 原视频的**临时下载 + 解密**（只在导出时用）。

    实测（微信 4.1.15.13，2026-11）：

    * XML 里的 ``<url>`` 要补 ``token`` 才能下原图：``<url>?token=…&idx=1``；
      图片把路径末尾的 ``/150``、``/200``、``/480`` 改成 ``/0``；
    * 视频的 token 要放在**最前面**：``?token=…&idx=1&<原来的 query>``；
    * 响应头 ``x-Enc: 1`` 或图片/视频头不对时，用 ``<url key>`` / ``<enc key>``
      走 ``WxIsaac64`` 密钥流 XOR 解密（见上面的纯 Python 实现）；
    * **必须校验**：图片尺寸要和 XML 完全一致，视频要能解析出 ``ftyp``/时长，
      校验不过就按「本机没有」处理，绝不把占位图或错图写进去。
    """

    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/107.0.0.0 Safari/537.36 MicroMessenger/7.0.20.1781(0x6700143B) "
          "WindowsWechat(0x63090719) XWEB/8351")

    def __init__(self, logger=None, timeout=30, cancel_event=None):
        self.log = logger
        self.timeout = timeout
        self.cancel_event = cancel_event
        self.ok = 0
        self.fail = 0
        self.last_error = ""

    # ---------------- URL / 请求 ----------------
    @staticmethod
    def signed_url(url, token="", video=False):
        """把 XML 里的 URL 变成可下载的签名地址（http→https、/0、拼 token）。"""
        url = html.unescape(str(url or "").strip())
        if not url.lower().startswith(("http://", "https://")):
            return ""
        url = url.replace("http://", "https://", 1)
        if not video:
            url = re.sub(r"/(150|200|480)(\?|$)", r"/0\2", url)
        token = html.unescape(str(token or "").strip())
        if not token:
            return url
        token = urllib.parse.quote(token, safe="")
        if video:
            base, _sep, query = url.partition("?")
            return base + "?token=" + token + "&idx=1" + (("&" + query) if query else "")
        sep = "&" if "?" in url else "?"
        return url + sep + "token=" + token + "&idx=1"

    @staticmethod
    def _decrypt(blob, key):
        if not blob or not key:
            return blob
        try:
            ks = WxIsaac64(key).keystream(len(blob))
        except Exception:
            return blob
        return bytes(a ^ b for a, b in zip(blob, ks))

    @staticmethod
    def _decrypt_prefix(blob, key, limit=131072):
        """朋友圈视频的加密只有**前 128KB**：WeFlow 实测也是只 XOR 131072 字节。

        以前这里对整个文件做 XOR，结果就是“前 1 秒能放、后面/下半部分全是花的”。
        图片仍然是整个文件 XOR，只有视频走这个函数。
        """
        if not blob or not key:
            return blob
        n = min(len(blob), int(limit or 0))
        if n <= 0:
            return blob
        try:
            ks = WxIsaac64(key).keystream(n)
        except Exception:
            return blob
        head = bytes(a ^ b for a, b in zip(blob[:n], ks))
        return head + blob[n:]

    @classmethod
    def verified_video(cls, blob, item):
        """Validate original bytes and repair an older full-file XOR export when possible."""
        hashes = video_hashes(item)

        def matches(data):
            return cls._looks_video(data) and (
                not hashes or hashlib.md5(data).hexdigest() in hashes)

        if matches(blob):
            return blob
        for key in dict.fromkeys(filter(None, (item.get("enc_key"), item.get("key")))):
            head = cls._decrypt_prefix(blob, key)
            if matches(head):
                return head
            if hashes and len(blob) > 131072:
                full = cls._decrypt(blob, key)
                if matches(full):
                    return full
                if cls._looks_video(blob):
                    repaired = blob[:131072] + full[131072:]
                    if matches(repaired):
                        return repaired
        return b""

    def _fetch(self, url):
        url = html.unescape(str(url or "").strip())
        if not url.lower().startswith(("http://", "https://")):
            self.last_error = "地址不是 http(s)"
            return b"", {}
        if self.cancel_event is not None and self.cancel_event.is_set():
            return b"", {}
        req = urllib.request.Request(url, headers={
            "User-Agent": self.UA,
            "Accept": "*/*",
            "Connection": "keep-alive",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                chunks = bytearray()
                while len(chunks) <= 512 * 1024 * 1024:
                    if self.cancel_event is not None and self.cancel_event.is_set():
                        return b"", {}
                    data = resp.read(512 * 1024)
                    if not data:
                        return bytes(chunks), dict(resp.headers)
                    chunks.extend(data)
                self.last_error = "媒体超过下载大小上限"
                return b"", {}
        except urllib.error.HTTPError as exc:
            self.last_error = f"HTTP {exc.code}（链接过期或 token 无效）"
            if self.log:
                self.log.debug(f"朋友圈下载失败 {url[:120]}：HTTP {exc.code}")
            return b"", {}
        except Exception as exc:
            self.last_error = f"网络错误：{exc}"
            if self.log:
                self.log.debug(f"朋友圈下载失败 {url[:120]}：{exc}")
            return b"", {}

    # ---------------- 校验 ----------------
    @staticmethod
    def _looks_image(data):
        return (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
                or data[:6] in (b"GIF87a", b"GIF89a") or data[:4] == b"RIFF"
                or data[:4] == b"BM")

    @staticmethod
    def _looks_video(data):
        return len(data) > 2048 and (data[4:8] == b"ftyp"
                                     or data[:4] == b"\x1aE\xdf\xa3"
                                     or (data[:4] == b"RIFF" and data[8:12] == b"AVI "))

    @staticmethod
    def _mp4_duration(data):
        """从 mvhd 读时长（秒）；读不到返回 0。"""
        i = data.find(b"mvhd")
        if i < 0 or i + 32 > len(data):
            return 0.0
        off = i + 4
        try:
            ver = data[off]
            if ver == 0:
                ts = int.from_bytes(data[off + 12:off + 16], "big")
                du = int.from_bytes(data[off + 16:off + 20], "big")
            else:
                ts = int.from_bytes(data[off + 20:off + 24], "big")
                du = int.from_bytes(data[off + 24:off + 32], "big")
        except Exception:
            return 0.0
        return (du / float(ts)) if ts else 0.0

    def image(self, item):
        """下载一张朋友圈原图 → ``(data, ext, why)``；校验不过返回空。"""
        self.last_error = ""
        url = self.signed_url(item.get("url") or item.get("thumb_url"), item.get("token"), False)
        if not url:
            return b"", "", "没有 CDN 地址"
        result = self._fetch(url)
        if isinstance(result, tuple) and len(result) == 2:
            blob, headers = result
        else:                                   # 兼容只返回 bytes 的旧 _fetch
            blob, headers = result, {}
        if not isinstance(headers, dict):
            headers = {}
        if not blob:
            return b"", "", self.last_error or "下载失败"
        key = item.get("key") or ""
        enc = str(headers.get("X-Enc") or headers.get("x-enc") or "").strip()
        if enc == "1" or not self._looks_image(blob):
            if not key:
                return b"", "", "CDN 返回加密数据，但 XML 里没有 key"
            blob = self._decrypt(blob, key)
        if not self._looks_image(blob) or len(blob) < 512:
            return b"", "", "下载到的不是原图（CDN 拒绝或链接已过期）"
        want_w, want_h = int(item.get("w") or 0), int(item.get("h") or 0)
        dims = _image_dims(blob)
        if want_w and want_h and dims:
            # 微信 CDN 原图和 XML 的宽高偶尔差 1px（四舍五入），也允许横竖对调
            ok = (abs(dims[0] - want_w) <= 2 and abs(dims[1] - want_h) <= 2) or \
                 (abs(dims[0] - want_h) <= 2 and abs(dims[1] - want_w) <= 2)
            # 同一媒体的签名大图端点也会返回等比缩小的版本，例如 1920×2560 → 1440×1920。
            if not ok and item.get("token") and urllib.parse.urlsplit(url).path.endswith("/0"):
                w, h = dims
                ok = (max(w, h) == 1920 and 0 < w <= want_w and 0 < h <= want_h and
                      abs(w * want_h - h * want_w) <= max(want_w, want_h))
            if not ok:
                self.last_error = (f"CDN 原图尺寸 {dims[0]}×{dims[1]} 与 XML "
                                   f"{want_w}×{want_h} 不一致")
                return b"", "", self.last_error
        self.ok += 1
        return blob, _ext_of(blob), ""

    def video(self, item):
        """下载一段朋友圈视频 / 实况视频 → ``(data, ext, why)``。"""
        self.last_error = ""
        url = self.signed_url(item.get("url"), item.get("token"), True)
        if not url:
            return b"", "", "没有 CDN 地址"
        result = self._fetch(url)
        if isinstance(result, tuple) and len(result) == 2:
            blob, headers = result
        else:                                   # 兼容只返回 bytes 的旧 _fetch
            blob, headers = result, {}
        if not isinstance(headers, dict):
            headers = {}
        if not blob:
            return b"", "", self.last_error or "下载失败"
        blob = self.verified_video(blob, item)
        if not blob:
            return b"", "", "视频内容校验失败（下载不完整、密钥无效或链接已过期）"
        want_dur = float(item.get("duration") or 0.0)
        got_dur = self._mp4_duration(blob)
        if want_dur > 0 and got_dur > 0 and abs(got_dur - want_dur) > max(0.5, want_dur * 0.2):
            self.last_error = f"视频时长 {got_dur:.2f}s 与 XML {want_dur:.2f}s 不一致"
            return b"", "", self.last_error
        want_total = int(item.get("total") or 0)
        if not video_hashes(item) and want_total and abs(len(blob) - want_total) > max(4096, int(want_total * 0.02)):
            self.last_error = f"视频大小 {len(blob)} 与 XML {want_total} 不一致"
            return b"", "", self.last_error
        self.ok += 1
        return blob, _ext_of(blob, video=True), ""


def _ext_of(data: bytes, video=False):
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"qt  ",):
            return ".mov"
        return ".mp4"
    if data[:4] == b"\x1aE\xdf\xa3":
        return ".webm"
    if data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return ".avi"
    if data[:2] == b"BM":
        return ".bmp"
    return ".mp4" if video else ".jpg"


def build_motion_photo(still: bytes, video: bytes, still_ms=0) -> bytes:
    """把「静态图 + 实况视频」合成一张 Motion Photo JPEG（JarkViewer 能识别）。

    标准做法：JPEG 里插一个 XMP APP1 段，声明
    ``GCamera:MicroVideoOffset`` / ``Item:Semantic=MotionPhoto`` / ``Item:Length``，
    然后把 MP4 原始字节直接追加在 JPEG 的 EOI 后面。JarkViewer 的字符串里明确有
    ``Xmp.GCamera.MicroVideoOffset:`` / ``Item:Semantic: MotionPhoto`` /
    ``Item:Length:``，所以它认这个格式。
    """
    if not still[:3] == b"\xff\xd8\xff" or not video:
        return b""
    vlen = len(video)
    xmp = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about=""'
        ' xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"'
        ' xmlns:Container="http://ns.google.com/photos/1.0/container/"'
        ' xmlns:Item="http://ns.google.com/photos/1.0/container/item/"'
        ' GCamera:MotionPhoto="1" GCamera:MotionPhotoVersion="1"'
        f' GCamera:MotionPhotoPresentationTimestampUs="{int(still_ms or 0) * 1000}">'
        '<GCamera:MicroVideo>1</GCamera:MicroVideo>'
        '<GCamera:MicroVideoVersion>1</GCamera:MicroVideoVersion>'
        f'<GCamera:MicroVideoOffset>{vlen}</GCamera:MicroVideoOffset>'
        '<Container:Directory><rdf:Seq>'
        '<rdf:li rdf:parseType="Resource">'
        '<Container:Item Item:Mime="image/jpeg" Item:Semantic="Primary" Item:Length="0"/>'
        '</rdf:li><rdf:li rdf:parseType="Resource">'
        f'<Container:Item Item:Mime="video/mp4" Item:Semantic="MotionPhoto" '
        f'Item:Length="{vlen}"/>'
        '</rdf:li></rdf:Seq></Container:Directory>'
        '</rdf:Description></rdf:RDF></x:xmpmeta>'
    ).encode("utf-8")
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp
    seg = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return still[:2] + seg + still[2:] + video


class SnsMedia:
    """按内容校验值匹配本机图片，按媒体地址下载缺失的原始文件。"""

    def __init__(self, store, out_dir, logger=None, jarkviewer=None,
                 download_images=False, download_videos=False,
                 download_mode="all", confirm_cb=None, match_mode="strict"):
        self.store = store
        self.log = logger or store.log
        self.out_dir = out_dir
        self.account_root = os.path.dirname(os.path.abspath(store.db_storage))
        self.aes_key = wxmedia.get_saved_aes_key(store.wxid)
        self.xor_key = wxmedia.get_saved_xor_key()
        self.hardlink = wxmedia.HardlinkIndex(store, self.log).load()
        self.avatars = wxmedia.AvatarStore(store, self.log)
        self.jarkviewer = jarkviewer or DEFAULT_JARKVIEWER
        self.download_images = bool(download_images)
        self.download_videos = bool(download_videos)
        self.download_mode = download_mode if download_mode in ("all", "ask") else "all"
        self.confirm_cb = confirm_cb
        self.downloader = SnsDownloader(self.log)
        self._img_index = {}
        self._vid_index = {}
        self._avatar_done = {}
        self._video_hints = []
        self._known_videos = []
        self._stickers = None
        self._claim_log = {}
        self._ask_warned = False
        self.replacements = None
        self.files_written = 0
        self.stats = {"images": 0, "image_fail": 0, "videos": 0, "video_fail": 0,
                      "live": 0, "live_motion": 0, "avatars": 0, "avatar_hd": 0,
                      "avatar_fallback": 0, "fallback_dims": 0, "image_guess": 0,
                      "downloaded": 0, "download_fail": 0, "reused_blocked": 0}

    # ---------------- 目录 / 写入 ----------------
    def media_dir(self, kind):
        d = os.path.join(self.out_dir, "media", kind)
        os.makedirs(d, exist_ok=True)
        return d

    def _write(self, kind, name, data, overwrite=False):
        path = os.path.join(self.media_dir(kind), name)
        exists = os.path.exists(path)
        if exists and overwrite == "different":
            try:
                with open(path, "rb") as f:
                    changed = f.read() != data
            except OSError:
                changed = True
        elif exists and overwrite == "if_larger":
            changed = len(data) > os.path.getsize(path)
        else:
            changed = not exists
        if changed:
            staged = self.replacements is not None and exists
            tmp = path + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            if staged:
                self.replacements[path] = tmp
            else:
                os.replace(tmp, path)
            self.files_written += 1
        return f"media/{kind}/{name}"

    def finalize_replacements(self, commit):
        for path, tmp in (self.replacements or {}).items():
            if commit:
                os.replace(tmp, path)
            else:
                os.unlink(tmp)

    def avatar(self, username):
        if not username:
            return ""
        if username in self._avatar_done:
            return self._avatar_done[username]
        rel = ""
        try:
            data = self.avatars.raw(username)
        except Exception:
            data = b""
        if data:
            ext = wxmedia.sniff_ext(data, default=".jpg")
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                ext = ".jpg"
            name = wxcore_hash(username) + ext
            rel = self._write("avatars", name, data, overwrite="if_larger")
            self.stats["avatars"] += 1
            self.stats["avatar_hd"] = getattr(self.avatars, "hd_count", 0)
            self.stats["avatar_fallback"] = getattr(self.avatars, "fallback_count", 0)
        self._avatar_done[username] = rel
        return rel

    # ---------------- 缓存目录索引 ----------------
    def cache_root(self):
        return os.path.join(self.account_root, "cache")

    def months(self, ts):
        """可用的缓存月份（按“离这条朋友圈的时间最近”排序）。

        注意：微信是按**下载时间**分月的，不是按朋友圈发布时间。用户今天翻到
        2025 年的老朋友圈，图片会落在 ``cache/<今年今月>/Sns/Img``。所以旧版只
        看“发布时间 ±1 个月”是错的（大量图片因此找不到），这里把所有月份都排进
        候选，只是离发布时间近的优先。
        """
        root = self.cache_root()
        avail = []
        if os.path.isdir(root):
            avail = sorted([m for m in os.listdir(root)
                            if re.match(r"\d{4}-\d{2}$", m)], reverse=True)
        if not avail:
            return []
        if not ts:
            return avail
        try:
            dt = datetime.datetime.fromtimestamp(int(ts))
            base = dt.replace(day=1)
        except Exception:
            return avail

        def dist(m):
            try:
                y, mo = int(m[:4]), int(m[5:7])
            except Exception:
                return 999
            return abs((y - base.year) * 12 + (mo - base.month))

        near = [m for m in avail if dist(m) <= 1]
        rest = [m for m in avail if dist(m) > 1]
        return near + rest

    def _decode_file(self, path):
        try:
            with open(path, "rb") as f:
                blob = f.read()
        except OSError:
            return None, ""
        if blob[:6] in (wxmedia.DAT_SIG_V1, wxmedia.DAT_SIG_V2):
            try:
                return wxmedia.decrypt_dat(blob, aes_key=self.aes_key,
                                           xor_key=self.xor_key, verify=False)
            except Exception:
                return None, ""
        ext = wxmedia.sniff_ext(blob)
        return blob, ext

    def index_month(self, month):
        """索引一个月的本地图片，按解密后文件的 MD5 查找。"""
        key = ("img", month)
        if key in self._img_index:
            return self._img_index[key]
        table = {"by_md5": {}}
        base = os.path.join(self.cache_root(), month, "Sns", "Img")
        if os.path.isdir(base):
            for dirpath, _dirs, files in os.walk(base):
                for name in files:
                    p = os.path.join(dirpath, name)
                    data, ext = self._decode_file(p)
                    if not data or ext not in (".jpg", ".png", ".gif", ".bmp", ".webp"):
                        continue
                    md5 = hashlib.md5(data).hexdigest()
                    table["by_md5"].setdefault(md5, {"path": p})
        self._img_index[key] = table
        return table

    def index_video_month(self, month):
        if month in self._vid_index:
            return self._vid_index[month]
        table = {"by_md5": {}, "files": []}
        base = os.path.join(self.cache_root(), month, "Sns", "Video")
        for dirpath, _dirs, files in os.walk(base):
            for name in files:
                ext = os.path.splitext(name)[1].lower()
                if ext not in ("", ".mp4", ".mov", ".m4v", ".tmp"):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                    stat = os.stat(path)
                except OSError:
                    continue
                if len(data) != stat.st_size or not SnsDownloader._looks_video(data):
                    continue
                digest = hashlib.md5(data).hexdigest()
                rec = {"path": path, "md5": digest, "time": min(stat.st_ctime, stat.st_mtime),
                       "track": _mp4_video_track(data) if ext != ".tmp" else None}
                table["files"].append(rec)
                table["by_md5"].setdefault(digest, rec)
        self._vid_index[month] = table
        return table

    def find_image(self, item, ts):
        """微信按帖、媒体、档位命名缓存。跨月优先找大图，再按内容校验值找原件。"""
        months = self.months(ts)
        feed, mid = item.get("cache_feed") or "", item.get("media_id") or ""
        thumb = ""
        if re.fullmatch(r"[0-9]+", feed) and re.fullmatch(r"[0-9]+", mid):
            for variant in (2, 1):
                digest = hashlib.md5(f"{feed}_{mid}_{variant}".encode()).hexdigest()
                for month in months:
                    path = os.path.join(self.cache_root(), month, "Sns", "Img", digest[:2], digest[2:])
                    if os.path.isfile(path):
                        data, ext = self._decode_file(path)
                        if data and ((SnsDownloader._looks_image(data) and wxmedia._valid_tail(data))
                                     or ext == ".wxgf"):
                            if variant == 2:
                                return path, "media_id"
                            thumb = path
                            break
        md5 = (item.get("md5") or "").lower()
        if md5:
            for month in months:
                rec = self.index_month(month)["by_md5"].get(md5)
                if rec:
                    return rec["path"], "md5"
        return (thumb, "thumbnail") if thumb else ("", "")

    def find_video(self, item, ts, allow_transcode=False):
        hashes = video_hashes(item)
        for digest in sorted(hashes):
            info = self.hardlink.videos.get(digest)
            if info:
                d1, _d2, fname, _size = info
                path = os.path.join(self.account_root, "msg", "video", d1, fname)
                if os.path.isfile(path):
                    return path, "hardlink"
        months = self.months(ts)
        for month in months:
            table = self.index_video_month(month)
            for digest in sorted(hashes):
                rec = table["by_md5"].get(digest)
                if rec:
                    return rec["path"], "md5"
        if not allow_transcode:
            return "", ""
        # 普通视频的高清播放缓存有时是另一份转码。只接受整段视频轨道时长、
        # 画幅和写入时间都吻合，而且在时间线和缓存里都没有第二种归属的文件。
        candidates = {}
        for month in months:
            for rec in self.index_video_month(month)["files"]:
                if not _matches_transcode(rec, item, ts):
                    continue
                owners = [entry for entry, published in self._video_hints
                          if _matches_transcode(rec, entry, published)]
                if (any(entry is not item for entry in owners) or
                        any(entry is not item and rec["md5"] in verified
                            for entry, verified in self._known_videos)):
                    continue
                candidates[rec["md5"]] = rec["path"]
        if len(candidates) == 1:
            return next(iter(candidates.values())), "transcode"
        return "", ""

    def export_comment_emojis(self, moment):
        comments = moment.get("comments") or []
        if not any(comment.get("emojis") for comment in comments):
            return
        if self._stickers is None:
            self._stickers = wxmedia.MediaResolver(
                self.store, self.out_dir, logger=self.log, export_images=False,
                export_videos=False, export_files=False, export_avatars=False,
                hardlink=self.hardlink)
        before = self._stickers.files_written
        for comment in comments:
            for emoji in comment.get("emojis") or []:
                emoji["src"] = self._stickers.export_sticker(emoji["md5"])
        self.files_written += self._stickers.files_written - before

    # ---------------- 导出 ----------------
    def export_moment(self, moment):
        """把一条朋友圈的图片 / 视频 / 实况导出，返回媒体 HTML 需要的数据。

        本机没有的媒体：如果开了「自动下载原图 / 原视频」，在这里临时去微信 CDN
        拉一次（拉取全部 = 直接拉；人工确认 = 交给 confirm_cb 逐条预览勾选）。
        下载失败一律按「本机没有」显示，绝不写一张不确定的图。
        """
        out = {"images": [], "videos": [], "lives": []}
        ts = moment.get("create_time") or 0
        media_total = len(moment.get("media") or [])
        pending = []

        def _info(item, kind):
            info = self._download_info(item, kind)
            info["idx"] = item.get("idx")
            info["media_total"] = media_total
            return info

        for item in moment.get("media") or []:
            kind = item.get("kind")
            name = f"{moment.get('id') or 'm'}_{item['idx']}"
            if kind == "image":
                item = dict(item, cache_feed=str(moment.get("id") or ""))
                if re.fullmatch(r"[0-9]+", item.get("media_id") or ""):
                    name += "_m" + item["media_id"]
                entry = self._image_entry(item, ts, name)
                out["images"].append(entry)
                if entry.get("missing") or entry.get("how") == "thumbnail":
                    pending.append({"slot": ("images", len(out["images"]) - 1),
                                    "item": item, "kind": "image", "name": name,
                                    "info": _info(item, "image")})
                live = item.get("live")
                if live:
                    restored = self._live_entry(live, ts, name)
                    if restored:
                        entry["live"].update(restored)
                if live and not (entry.get("live") or {}).get("src"):
                    live = dict(live)
                    live["idx"] = item.get("idx")
                    pending.append({"slot": ("live", len(out["images"]) - 1),
                                    "item": live, "kind": "live", "name": name,
                                    "info": _info(live, "video")})
            elif kind == "video":
                entry = self._video_entry(item, ts, name)
                out["videos"].append(entry)
                if entry.get("missing"):
                    pending.append({"slot": ("videos", len(out["videos"]) - 1),
                                    "item": item, "kind": "video", "name": name,
                                    "info": _info(item, "video")})
        comment_entries = []
        for comment in moment.get("comments") or []:
            for idx, attachment in enumerate(comment.get("images") or []):
                mid = attachment.get("media_id") or ""
                item = dict(attachment, cache_feed=mid)
                identity = mid if re.fullmatch(r"[0-9]+", mid) else wxcore_hash(
                    item.get("md5") or item.get("url") or str(idx))
                name = f"{moment.get('id')}_comment_{identity}"
                entry = self._image_entry(item, ts, name)
                if entry.get("missing") or entry.get("how") == "thumbnail":
                    info = dict(self._download_info(item, "image"), comment=True)
                    pending.append({"slot": ("comments", len(comment_entries)), "item": item,
                                    "kind": "image", "name": name, "info": info})
                comment_entries.append(entry)
                attachment["asset"] = entry
        if pending:
            for p in pending:
                p["ts"] = ts
            self._resolve_pending(moment, dict(out, comments=comment_entries), pending)
        self._finalize_live(out)
        return out

    # ---- 实况：静态图 + 视频都有以后，合成 JarkViewer 能播的 Motion Photo ----
    def _finalize_live(self, out):
        for entry in out.get("images") or []:
            live = entry.get("live") if isinstance(entry.get("live"), dict) else None
            if not live or not entry.get("src") or not live.get("src"):
                continue
            try:
                still = self._read_rel(entry["src"])
                video = self._read_rel(live["src"])
            except OSError:
                continue
            if not still or not video:
                continue
            motion = build_motion_photo(still, video, live.get("still_ms"))
            if not motion:
                continue
            name = os.path.basename(entry["src"]).rsplit(".", 1)[0] + "_live.jpg"
            rel = self._write("images", name, motion, overwrite="different")
            if rel:
                live["motion"] = rel
                entry["live"] = live
                self.stats["live_motion"] = self.stats.get("live_motion", 0) + 1

    def _read_rel(self, rel):
        p = os.path.join(self.out_dir, *str(rel or "").replace("\\", "/").split("/"))
        with open((self.replacements or {}).get(p, p), "rb") as f:
            return f.read()

    # ---- 单条媒体 ----
    def _image_entry(self, item, ts, name):
        live = item.get("live")
        # 实况：即使静态图/视频都不在本机，也把“这是实况”的元信息留下（页面标角标）
        entry = {"w": item.get("w"), "h": item.get("h"),
                 "live": ({"src": "", "dur": (live.get("duration")
                                              or live.get("dur") or 0)}
                          if live else None)}
        src, how = self.find_image(item, ts)
        if not src or how == "thumbnail":
            # 新格式的文件名含媒体 ID；旧档案的槽位名须核对原件 MD5。
            mid = item.get("media_id") or ""
            keyed = bool(re.fullmatch(r"[0-9]+", mid) and item.get("cache_feed"))
            candidates = [(name, keyed, "exported")]
            if keyed and name.endswith("_m" + mid):
                candidates.append((name.removesuffix("_m" + mid), False, "exported"))
            if not src and keyed:
                candidates.append((name + "_thumb", True, "thumbnail"))
            for stem, identified, source in candidates:
                for ext in (".jpg", ".png", ".webp", ".gif", ".bmp"):
                    rel = f"media/images/{stem}{ext}"
                    try:
                        data = self._read_rel(rel)
                    except OSError:
                        continue
                    if SnsDownloader._looks_image(data) and (
                            identified or hashlib.md5(data).hexdigest() == item.get("md5")):
                        self.stats["images"] += 1
                        entry.update(src=rel, how=source)
                        return entry
            if not src:
                self.stats["image_fail"] += 1
                entry["missing"] = True
                return entry
        data, ext = self._decode_file(src)
        if not data or (how == "md5" and hashlib.md5(data).hexdigest() != item.get("md5", "").lower()):
            self.stats["image_fail"] += 1
            entry["missing"] = True
            return entry
        if ext == ".wxgf":
            jpeg = wxmedia.wxgf_to_jpeg(data)
            if jpeg:
                data, ext = jpeg, (".jpg" if jpeg[:2] == b"\xff\xd8" else ".png")
            else:
                self.stats["image_fail"] += 1
                entry["missing"] = True
                return entry
        suffix = "_thumb" if how == "thumbnail" else ""
        rel = self._write("images", name + suffix + (ext or ".jpg"), data, overwrite="different")
        if not rel:
            entry["missing"] = True
            return entry
        self.stats["images"] += 1
        entry.update({"src": rel, "how": how})
        return entry

    def _live_entry(self, item, ts, name):
        # An older export may contain all the original bytes, with the wrong tail XOR.
        # Try it before contacting the CDN, which may no longer serve this moment.
        existing = [os.path.join(self.out_dir, "media", "videos", name + "_live" + ext)
                    for ext in (".mp4", ".mov", ".m4v", ".webm")]

        def read_video(path):
            try:
                with open(path, "rb") as f:
                    return SnsDownloader.verified_video(f.read(), item)
            except OSError:
                return b""

        data = next((data for path in existing if (data := read_video(path))), b"")
        if not data:
            vsrc, _ = self.find_video(item, ts)
            if vsrc:
                data = read_video(vsrc)
        if data:
            return self._save_live(item, name, data, _ext_of(data, video=True))
        return {}

    def _save_live(self, item, name, data, ext):
        rel = self._write("videos", name + "_live" + ext, data, overwrite="different")
        self.stats["live"] += 1
        self.stats["videos"] += 1
        return {"src": rel, "dur": item.get("duration") or item.get("dur") or 0,
                "still_ms": item.get("still_ms") or 0}

    def _video_entry(self, item, ts, name):
        entry = {"dur": item.get("duration"), "w": item.get("w"), "h": item.get("h")}
        src, how = self.find_video(item, ts, allow_transcode=True)
        if not src:
            self.stats["video_fail"] += 1
            entry["missing"] = True
            return entry
        try:
            with open(src, "rb") as f:
                data = f.read()
        except OSError:
            self.stats["video_fail"] += 1
            entry["missing"] = True
            return entry
        if how == "transcode":
            try:
                stat = os.stat(src)
                current = {"track": _mp4_video_track(data), "time": min(stat.st_ctime, stat.st_mtime)}
                if len(data) != stat.st_size or not _matches_transcode(current, item, ts):
                    data = b""
            except OSError:
                data = b""
        else:
            data = SnsDownloader.verified_video(data, item)
        if not data:
            self.stats["video_fail"] += 1
            entry["missing"] = True
            return entry
        ext = _ext_of(data, video=True)
        rel = self._write("videos", name + ext, data, overwrite="different")
        if not rel:
            entry["missing"] = True
            return entry
        self.stats["videos"] += 1
        entry.update({"src": rel, "how": how})
        if how == "transcode":
            entry["note"] = "本机高清转码缓存，按视频轨道与时间匹配"
        return entry

    # ---- 下载 ----
    @staticmethod
    def _download_info(item, kind):
        return {
            "kind": kind,
            "idx": item.get("idx"),
            "w": item.get("w") or 0, "h": item.get("h") or item.get("thumb_w") or 0,
            "total": item.get("total") or item.get("size") or 0,
            "dur": item.get("duration") or item.get("dur") or 0,
            "url": item.get("url") or item.get("thumb_url") or "",
            "md5": item.get("md5") or "",
            "has_key": bool(item.get("key") or item.get("enc_key")),
            "has_token": bool(item.get("token")),
        }

    def _note_download_fail(self, why):
        self.stats["download_fail"] += 1
        key = str(why or "")[:40]
        self._claim_log[key] = self._claim_log.get(key, 0) + 1

    def _resolve_pending(self, moment, out, pending):
        pending = [p for p in pending if
                   (self.download_images if p["kind"] == "image" else self.download_videos)]
        if not pending:
            return
        approved = list(range(len(pending)))
        if self.download_mode == "ask":
            if self.confirm_cb is None:
                if not self._ask_warned:
                    self._ask_warned = True
                    self.log.warn("朋友圈下载模式是「人工确认」，但当前没有可确认的界面 → "
                                  "这次不下载本机没有的图片/视频（命令行可用 --sns-download all）")
                return
            try:
                chosen = self.confirm_cb(moment, [p["info"] for p in pending])
            except Exception as exc:
                self.log.warn(f"人工确认对话框出错，跳过下载：{exc}")
                return
            if chosen is None or chosen is False:
                return
            approved = [i for i in chosen if 0 <= int(i) < len(pending)]
        for i in approved:
            p = pending[i]
            if p["kind"] == "image" and not self.download_images:
                continue
            if p["kind"] in ("video", "live") and not self.download_videos:
                continue
            self._download_slot(out, p)

    def _download_slot(self, out, p):
        item, slot, kind = p["item"], p["slot"], p["kind"]
        url = (item.get("url") or "").strip()
        name = p.get("name") or "m_0"
        if not url:
            self._note_download_fail("没有 CDN 地址")
            return
        if kind == "image":
            data, ext, why = self.downloader.image(item)
            if not data:
                self._note_download_fail(why)
                return
            rel = self._write("images", name + (ext or ".jpg"), data, overwrite="different")
            if not rel:
                return
            entry = out[slot[0]][slot[1]]
            was_missing = entry.pop("missing", False)
            entry.update({"src": rel, "how": "download"})
            self.stats["images"] += int(was_missing)
            self.stats["downloaded"] += 1
            if was_missing and self.stats["image_fail"] > 0:
                self.stats["image_fail"] -= 1
            return
        data, ext, why = self.downloader.video(item)
        if not data:
            self._note_download_fail(why)
            return
        self.stats["downloaded"] += 1
        if kind == "live":
            entry = out["images"][slot[1]]
            entry["live"] = self._save_live(item, name, data, ext or ".mp4")
        else:
            rel = self._write("videos", name + (ext or ".mp4"), data, overwrite="different")
            if not rel:
                return
            entry = out[slot[0]][slot[1]]
            entry.pop("missing", None)
            entry.update({"src": rel, "how": "download"})
            self.stats["videos"] += 1
            if self.stats["video_fail"] > 0:
                self.stats["video_fail"] -= 1


def _image_dims(data):
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        return (im.width, im.height)
    except Exception:
        pass
    # 没装 PIL 时自己读 JPEG/PNG 头
    try:
        if data[:2] == b"\xff\xd8":
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                    h = int.from_bytes(data[i + 5:i + 7], "big")
                    w = int.from_bytes(data[i + 7:i + 9], "big")
                    return (w, h)
                seg = int.from_bytes(data[i + 2:i + 4], "big")
                i += 2 + seg
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            return (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    except Exception:
        pass
    return (0, 0)


def wxcore_hash(text):
    return hashlib.md5(str(text).encode("utf-8", "replace")).hexdigest()


# --------------------------------------------------------------------------- #
# 防撤回：触发器
# --------------------------------------------------------------------------- #
SNS_CACHE_DDL = f"""
CREATE TABLE IF NOT EXISTS {CACHE_TABLE}(
    tid INTEGER PRIMARY KEY,
    user_name TEXT,
    content TEXT,
    captured_at INTEGER,
    source TEXT
);
"""

# Preserve the displaced snapshot before the original per-post cache is updated.
# Both writes belong to the same SQLite statement as the timeline change.
SNS_HISTORY_DDL = f"""CREATE TABLE IF NOT EXISTS {HISTORY_TABLE}(
    tid INTEGER, user_name TEXT, content BLOB, captured_at INTEGER, source TEXT)"""
SAVE_PREVIOUS = f"""INSERT INTO {HISTORY_TABLE}(tid,user_name,content,captured_at,source)
    SELECT tid,user_name,content,captured_at,source FROM {CACHE_TABLE}
    WHERE tid=OLD.tid AND content IS NOT OLD.content;
"""

SNS_TRIGGERS = {
    "wrg_sns_del": (
        "BEFORE DELETE ON SnsTimeLine",
        SAVE_PREVIOUS + f"""INSERT OR REPLACE INTO {CACHE_TABLE}(tid, user_name, content, captured_at, source)
            VALUES(OLD.tid, OLD.user_name, OLD.content, CAST(strftime('%s','now') AS INTEGER),
                   'trigger-delete');""",
    ),
    "wrg_sns_upd": (
        "BEFORE UPDATE OF content ON SnsTimeLine WHEN OLD.content IS NOT NEW.content",
        SAVE_PREVIOUS + f"""INSERT OR REPLACE INTO {CACHE_TABLE}(tid, user_name, content, captured_at, source)
            VALUES(OLD.tid, OLD.user_name, OLD.content, CAST(strftime('%s','now') AS INTEGER),
                   'trigger-update');""",
    ),
}


def install_triggers(store, logger=None):
    """给 SnsTimeLine 装删除/修改触发器（朋友圈防撤回）。

    和消息防撤回一样：微信运行期间库是只读的，安装前必须退出微信。
    """
    log = logger or store.log
    path = store.rel(*SNC_DB)
    if not os.path.exists(path):
        return {"ok": False, "error": "没有 sns.db", "triggers": 0}
    try:
        import antirevoke
        conn = antirevoke.rw_open(path, store.master_key, log)
    except Exception as exc:
        log.warn(f"朋友圈防撤回：打不开 sns.db（{exc}）")
        return {"ok": False, "error": str(exc), "triggers": 0}
    n = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(SNS_CACHE_DDL)
        conn.execute(SNS_HISTORY_DDL)
        for name, (when, body) in SNS_TRIGGERS.items():
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(f"CREATE TRIGGER {name} {when} BEGIN {body} END")
            n += 1
        conn.commit()
        log.ok(f"朋友圈防撤回：已为 SnsTimeLine 安装 {n} 个触发器")
        return {"ok": True, "error": "", "triggers": n}
    except Exception as exc:
        log.warn(f"朋友圈防撤回触发器安装失败：{exc}")
        return {"ok": False, "error": str(exc), "triggers": 0}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _moment_revision(moment):
    media = tuple((item.get("kind"), item.get("md5"), item.get("hdmd5"),
                   (item.get("live") or {}).get("md5"), item.get("desc"))
                  for item in moment.get("media") or [])
    return (moment.get("text"), moment.get("content_type"), moment.get("title"),
            moment.get("location"), media)


def read_captured(store):
    """Read the Moments snapshots written by the existing protection triggers."""
    try:
        conn = store.db(store.rel(*SNC_DB))
        cache = CACHE_TABLE
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (HISTORY_TABLE,)).fetchone():
            cols = "tid,user_name,content,captured_at,source"
            cache = f"(SELECT {cols} FROM {CACHE_TABLE} UNION ALL SELECT {cols} FROM {HISTORY_TABLE})"
        rows = conn.execute(
            f"SELECT c.user_name, CAST(c.content AS BLOB), c.captured_at, c.source, "
            f"CAST(t.content AS BLOB), t.tid IS NOT NULL FROM {cache} AS c "
            "LEFT JOIN SnsTimeLine AS t ON t.tid=c.tid ORDER BY c.captured_at DESC")
    except Exception:
        return []
    sns = SnsStore(store)
    out = []
    for user, content, captured_at, source, current_content, still_present in rows:
        raw = decode_sns_content(content)
        moment = parse_moment(raw, include_deleted=True) or {}
        removed = []
        if still_present:
            current_xml = decode_sns_content(current_content)
            current = parse_moment(current_xml, include_deleted=True) or {}
            if current:
                sns._merge_deleted_interactions(current, moment)
                removed = [c for c in current["comments"] if c.get("deleted")]
            event = ("朋友圈历史版本" if _moment_revision(moment) != _moment_revision(current)
                     else "朋友圈互动快照")
            if raw == current_xml:
                event = "朋友圈同步快照"
        else:
            event = "朋友圈已离开本机时间线"
        author = store.display_name(user) or user or "朋友圈"
        for comment in removed:
            who = sns._display_name(comment.get("username"), comment.get("nickname"))
            out.append({"session": author, "event": "朋友圈评论留存",
                        "time": wxcore.fmt_time(comment["time"]) if comment.get("time") else "",
                        "captured_at": wxcore.fmt_time(captured_at),
                        "text": f"{who}：{comment.get('content') or '[图片/表情评论]'}"})
        out.append({"session": author, "event": event,
                    "time": wxcore.fmt_time(moment["create_time"]) if moment.get("create_time") else "",
                    "captured_at": wxcore.fmt_time(captured_at),
                    "text": moment.get("text") or moment.get("title") or wxcore.clean_text(raw)})
    return out


def status(store):
    """朋友圈防撤回状态（只读）。"""
    item = {"triggers": [], "cached": 0, "alpha": 0, "error": ""}
    try:
        conn = store.db(store.rel(*SNC_DB))
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wrg\\_sns\\_%' ESCAPE '\\'")]
        item["triggers"] = sorted(names)
        try:
            item["cached"] = conn.execute(f"SELECT count(*) FROM {CACHE_TABLE}").fetchone()[0]
        except Exception:
            item["cached"] = 0
        try:
            item["alpha"] = conn.execute(
                "SELECT count(*) FROM alpha_moments_deleted_v1").fetchone()[0]
        except Exception:
            item["alpha"] = 0
    except Exception as exc:
        item["error"] = str(exc)
    return item


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
SNS_CSS = r"""
:root{--bg:#FBFBFB;--card:#fff;--line:#E9E9E9;--fg:#1A1A1A;--dim:#9A9A9A;
 --like:#D24B4B;--link:#576B95;--hl:#464646}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",
 "PingFang SC",system-ui,sans-serif}
a{color:var(--link);text-decoration:none}
header{position:sticky;top:0;z-index:9;background:rgba(251,251,251,.97);
 border-bottom:1px solid var(--line);padding:10px 18px 12px}
header .hrow{display:flex;align-items:center;gap:10px;min-width:0}
header .htitle{flex:1;min-width:0}
.gear{flex:0 0 auto;width:32px;height:32px;border-radius:9px;border:1px solid var(--line);
 background:#fff;color:#666;font-size:17px;line-height:1;cursor:pointer;padding:0}
.gear:hover{color:#07C160;border-color:#07C160}
.settings{position:fixed;left:14px;top:56px;z-index:100;background:#fff;border:1px solid var(--line);
 border-radius:12px;box-shadow:0 16px 40px rgba(0,0,0,.14);padding:14px 16px;width:300px;
 display:none;max-height:calc(100vh - 74px);overflow:auto}
.settings.on{display:block}
.settings h3{margin:0 0 10px;font-size:14px}
.settings label{display:flex;align-items:center;gap:8px;font-size:13.5px;margin:9px 0;cursor:pointer}
.settings .stip{font-size:11.5px;color:#9A9A9A;line-height:1.5;margin-top:10px;
 border-top:1px solid #F1F1F1;padding-top:8px}
.settings .close{position:absolute;right:9px;top:7px;border:0;background:none;font-size:16px;
 color:#999;cursor:pointer}
/* 设置里取消勾选后，只隐藏点赞时间（点赞人还在） */
body:not(.show-revoked) [data-revoked="1"],
body:not(.show-revoked) .likes:not(:has(.lk:not([data-revoked]))),
body:not(.show-revoked) .meta:not(:has(:is(.lk,.cmt):not([data-revoked]))){display:none}
body.hide-liketime .likes .lt{display:none}
header h1{margin:0;font-size:16px;font-weight:600}
header .sub{color:var(--dim);font-size:12px;margin-top:3px}
.tools{display:flex;gap:8px;margin-top:9px;flex-wrap:wrap;align-items:center}
.tools input,.tools select{border:1px solid var(--line);background:#fff;border-radius:8px;
 padding:7px 10px;font-size:13px;outline:none}
.tools input[type=date]{width:140px}
.tools input#q{flex:0 0 auto;width:160px;min-width:120px;border-radius:16px;padding-right:24px}
.qwrap{position:relative;display:inline-flex;align-items:center;flex:0 0 auto}
.qwrap .qclear{position:absolute;right:2px;top:50%;transform:translateY(-50%);width:22px;
 height:22px;line-height:20px;border:0;border-radius:50%;background:transparent;color:#9A9A9A;
 font-size:15px;cursor:pointer;padding:0}
.qwrap .qclear:hover{background:#F0F0F0;color:#444}
.tools input#jumpDate{width:132px}
.btn{background:#fff;border:1px solid var(--line);border-radius:16px;padding:6px 14px;
 font-size:13px;cursor:pointer}
.btn:hover{border-color:#07C160;color:#07C160}
/* 发送者筛选：按钮 + 悬浮的多选面板（只看某些人的朋友圈） */
.whofilter{position:relative;display:inline-block}
.whopanel{display:none;position:absolute;left:0;top:calc(100% + 4px);z-index:60;
 background:#fff;border:1px solid var(--line);border-radius:10px;padding:8px;
 box-shadow:0 12px 30px rgba(0,0,0,.16);width:260px;max-height:min(60vh,380px);
 overflow:auto;font-size:13px}
.whopanel.on{display:block}
.whopanel .whoh{display:flex;gap:6px;align-items:center;margin-bottom:6px;color:#7A7A7A;
 font-size:12px}
.whopanel .whoh b{color:#3A3A3A;font-size:12.5px;flex:1}
.whopanel .whoh button{border:1px solid var(--line);background:#fff;border-radius:7px;
 font-size:11.5px;padding:2px 7px;cursor:pointer;color:#555}
.whopanel .whoh button:hover{border-color:#07C160;color:#07C160}
.whopanel .whoh label{display:inline-flex;align-items:center;gap:4px;margin:0;font-size:12px;
 color:#3A3A3A;cursor:pointer;flex:0 0 auto}
.whopanel .whoh label input{margin:0}
.whopanel input[type=text]{width:100%;box-sizing:border-box;border:1px solid var(--line);
 border-radius:8px;padding:5px 8px;font-size:12.5px;outline:none;margin-bottom:5px}
.whopanel input[type=text]:focus{border-color:#07C160}
.whopanel label{display:flex;align-items:center;gap:6px;margin:3px 0;cursor:pointer;
 white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.whopanel label span{overflow:hidden;text-overflow:ellipsis}
.whopanel .whocount{color:#B0B0B0;font-size:11px;margin-left:auto;flex:0 0 auto}
/* 每日分块：和聊天记录一样，按天懒加载，页面打开只画最近几天 */
.day{text-align:center;color:#B2B2B2;font-size:12px;margin:18px 0 8px}
.sentinel{height:1px}
.loading-tip{text-align:center;color:#B8B8B8;font-size:12px;padding:8px 0}
main{max-width:720px;margin:0 auto;padding:14px 14px 80px}
.card{background:var(--card);border-radius:12px;padding:14px;margin:12px 0;
 box-shadow:0 0 0 1px rgba(0,0,0,.04)}
.head{display:flex;gap:10px;align-items:flex-start}
.head img.ava{width:42px;height:42px;border-radius:6px;object-fit:cover;background:#DDD}
.head .who{font-size:14.5px;font-weight:600;color:#576B95}
.head .when{font-size:11.5px;color:var(--dim);margin-top:2px}
.txt{white-space:pre-wrap;word-break:break-word;margin:10px 0 2px;font-size:15px}
.loc{font-size:12.5px;color:#7C9BB5;margin-top:6px}
/* 图片统一小图：每行 3 张，单张也占一个 3 列格子的宽度 */
.grid{display:grid;gap:4px;margin-top:9px;grid-template-columns:repeat(3,minmax(0,1fr));
 max-width:552px}
.grid.g1,.grid.g2,.grid.g3,.grid.g4{grid-template-columns:repeat(3,minmax(0,1fr));max-width:552px}
.cell{position:relative;background:#EEE;border-radius:6px;overflow:hidden;cursor:zoom-in;
 aspect-ratio:1/1;max-width:180px}
.cell img{width:100%;height:100%;object-fit:cover;display:block}
.cell.miss{display:flex;align-items:center;justify-content:center;color:#AAA;font-size:12px;
 background:#F4F4F4;cursor:default}
.cell .live{position:absolute;left:5px;top:5px;background:rgba(0,0,0,.55);color:#fff;
 font-size:10.5px;padding:1px 6px;border-radius:8px;letter-spacing:.5px}
.cell .liveplay{position:absolute;right:5px;bottom:5px;background:rgba(0,0,0,.55);
 color:#fff;font-size:11px;padding:1px 7px;border-radius:9px}
.cell .livefile{position:absolute;left:5px;bottom:5px;background:rgba(255,255,255,.86);
 color:#3A3A3A;font-size:10.5px;padding:1px 6px;border-radius:9px;text-decoration:none}
.video{width:100%;max-height:420px;border-radius:8px;background:#000;margin-top:9px}
.vidmiss{font-size:12.5px;color:#AAA;margin-top:8px}
.meta{margin-top:10px;border-top:1px solid #F2F2F2;padding-top:8px}
.likes{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;font-size:12.5px;
 color:#576B95}
.likes .lk{display:inline-flex;align-items:baseline;gap:3px}
.likes .lk b{font-weight:400;color:#D24B4B}
.likes .lt{color:#B4B4B4;font-size:10.5px}
.cmts{margin-top:6px}
.comment-emoji{width:48px;height:48px;object-fit:contain;vertical-align:middle;cursor:zoom-in}
.comment-photo{max-width:130px;max-height:130px;vertical-align:middle;cursor:zoom-in}
.cmt{font-size:13.5px;line-height:1.5;margin:3px 0;word-break:break-word}
.cmt .cn{color:#576B95}
.cmt .cref{color:#576B95}
.cmt .ct{color:#B4B4B4;font-size:10.5px;margin-left:6px}
.badge{display:inline-block;font-size:11px;color:#C0392B;background:#FDECEA;
 border-radius:3px;padding:1px 6px;margin-left:6px;vertical-align:middle}
.empty{color:#B2B2B2;text-align:center;margin:40px 0}
.lightbox{position:fixed;inset:0;background:rgba(15,23,42,.86);display:none;
 align-items:center;justify-content:center;z-index:99;cursor:zoom-out;overflow:hidden}
.lightbox.on{display:flex}
.lightbox [hidden]{display:none}
.dayblock{scroll-margin-top:115px}
.lightbox img,.lightbox video{flex-shrink:0}
.lightbox img,.lightbox video{max-width:92vw;max-height:92vh;border-radius:6px}
.lightbox img{cursor:zoom-in;user-select:none;-webkit-user-drag:none;touch-action:none;
 transform-origin:center center;will-change:transform}
.lightbox img.zoomed{cursor:grab}
.lightbox img.dragging{cursor:grabbing}
footer.tip{text-align:center;color:#C6C6C6;font-size:12px;margin:26px 0 10px}
"""

SNS_JS = wxcore.LIGHTBOX_JS + r"""
(function(){
  window.WX_LIGHTBOX(document.getElementById('lb'), document.getElementById('lbImg'),
    document.getElementById('lbVid'), '.cellimg,.comment-emoji,.comment-photo',
    function(){ return document; },
    function(dir){ return window.WX_SNS_MORE ? window.WX_SNS_MORE(dir) : false; });
  // 筛选：日期范围 + 关键词
  var q = document.getElementById('q');
  var from = document.getElementById('from');
  var to = document.getElementById('to');
  var cnt = document.getElementById('hit');
  var revokedToggle = document.getElementById('showRevoked');
  if (revokedToggle){
    revokedToggle.checked = false;
    revokedToggle.addEventListener('change', function(){
      document.body.classList.toggle('show-revoked', this.checked);
      apply();
    });
  }
  var cards = document.querySelectorAll('.card');
  function apply(){
    if (window.WX_SNS_LAZY) return;      // 按天懒加载模式由下面那段脚本自己筛选
    var kw = (q && q.value || '').trim().toLowerCase();
    var a = (from && from.value || '').replace(/-/g,'');
    var b = (to && to.value || '').replace(/-/g,'');
    var n = 0;
    for (var i = 0; i < cards.length; i++){
      var c = cards[i];
      var key = c.getAttribute('data-d') || '';
      var ok = (!a || key >= a) && (!b || key <= b);
      var show = revokedToggle && revokedToggle.checked;
      if (!show && c.getAttribute('data-revoked')) ok = false;
      if (ok && kw) ok = (c.getAttribute(show ? 'data-x' : 'data-visible') || '').indexOf(kw) >= 0;
      c.style.display = ok ? '' : 'none';
      if (ok) n++;
    }
    if (cnt) cnt.textContent = '显示 ' + n + ' / ' + cards.length + ' 条';
  }
  if (q) q.addEventListener('input', apply);
  if (from) from.addEventListener('change', apply);
  if (to) to.addEventListener('change', apply);
  apply();
  // 朋友圈里的 [色] [哇] 等中文 token 和英文 token 都渲染成 Unicode 表情。
  // 只处理正文/评论节点，不要碰 <script> 和筛选控件。
  if (window.WX_APPLY_EMOJI){
    var texts = document.querySelectorAll ? document.querySelectorAll('.txt,.cmt') : [];
    for (var ti = 0; ti < texts.length; ti++){
      try { window.WX_APPLY_EMOJI(texts[ti]); } catch (e) {}
    }
  }
  // 左上角设置：是否显示点赞者的点赞时间（用户要求）
  var SKEY = 'wx_sns_show_like_time';
  var gear = document.getElementById('snsGear');
  var panel = document.getElementById('snsSettings');
  var closeBtn = document.getElementById('snsSettingsClose');
  var likeToggle = document.getElementById('likeTimeToggle');
  function readLikeTime(){
    try {
      var raw = localStorage.getItem(SKEY);
      if (raw === '0') return false;
      if (raw === '1') return true;
    } catch (e) {}
    return window.WX_SNS_LIKE_TIME !== false;
  }
  function applyLikeTime(on){
    document.body.classList.toggle('hide-liketime', !on);
    if (likeToggle) likeToggle.checked = !!on;
  }
  var likeTimeOn = readLikeTime();
  applyLikeTime(likeTimeOn);
  if (likeToggle){
    likeToggle.addEventListener('change', function(){
      likeTimeOn = !!this.checked;
      try { localStorage.setItem(SKEY, likeTimeOn ? '1' : '0'); } catch (e) {}
      applyLikeTime(likeTimeOn);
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

# 按天懒加载 + 发送者筛选（只在 index.html 壳子里启用；老的单文件页面没有
# WX_SNS_DAYS，这段脚本会立刻退出，交给上面的老逻辑处理）。
SNS_LAZY_JS = r"""
(function(){
  var DAYS = window.WX_SNS_DAYS || [];
  if (!DAYS.length) return;                  // 单文件 / 老页面
  var INDEX = window.WX_SNS_INDEX || [];
  var list = document.getElementById('snsList');
  if (!list) return;
  var hit = document.getElementById('hit');
  var q = document.getElementById('q');
  var qClear = document.getElementById('qClear');
  var from = document.getElementById('from');
  var to = document.getElementById('to');
  var jumpDate = document.getElementById('jumpDate');
  var jumpBtn = document.getElementById('jumpBtn');
  var whoBtn = document.getElementById('whoBtn');
  var whoPanel = document.getElementById('whoPanel');
  var whoList = document.getElementById('whoList');
  var whoSearch = document.getElementById('whoSearch');
  var whoClose = document.getElementById('whoClose');
  var whoAll = document.getElementById('whoAll');

  var byDay = Object.create(null);
  var authors = Object.create(null);
  for (var i = 0; i < INDEX.length; i++){
    var en = INDEX[i] || {};
    var key = en.d || '';
    (byDay[key] || (byDay[key] = [])).push(en);
    // 用 wxid 做筛选键（同名的两个人不会混在一起），显示名只用于界面
    var akey = en.u || ('n:' + String(en.w || ''));
    var slot = authors[akey];
    if (!slot){ slot = authors[akey] = {name: String(en.w || ''), count: 0}; }
    slot.count++;
  }

  var dayData = {}, dayWait = {}, loading = false;
  var firstD = -1, lastD = -1, generation = 0;
  var kw = '', fromKey = '', toKey = '';
  var selected = null;                        // null = 全部；否则 {作者: true}
  var totalMatch = 0, loadedCount = 0;

  window.WX_SNS_DAY = function(key, cards){
    dayData[key] = cards || [];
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
      s.src = 'days/' + key + '.js';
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
  var showRevoked = document.getElementById('showRevoked');
  if (showRevoked) showRevoked.addEventListener('change', function(){ rebuild(); });
  function match(en){
    var show = showRevoked && showRevoked.checked;
    if (!show && en.deleted) return false;
    if (selected && !selected[en.u || ('n:' + String(en.w || ''))]) return false;
    if (fromKey && String(en.d || '') < fromKey) return false;
    if (toKey && String(en.d || '') > toKey) return false;
    if (kw && String((show || en.visible == null ? en.x : en.visible) || '').indexOf(kw) < 0) return false;
    return true;
  }
  function dayEntries(di){
    var d = DAYS[di] || {};
    return byDay[d.key] || [];
  }
  function dayMatchCount(di){
    var es = dayEntries(di), n = 0;
    for (var i = 0; i < es.length; i++) if (match(es[i])) n++;
    return n;
  }
  function nextMatch(start, dir){
    for (var i = start; i >= 0 && i < DAYS.length; i += dir){
      if (dayMatchCount(i) > 0) return i;
    }
    return -1;
  }
  function buildBlock(di, stamp, prepend){
    var d = DAYS[di] || {};
    var entries = dayEntries(di);
    return loadDay(d.key).then(function(cards){
      if (stamp !== generation) return 0;
      var box = document.createElement('section');
      box.className = 'dayblock';
      box.setAttribute('data-sns-day', d.key);
      var head = document.createElement('div');
      head.className = 'day';
      head.textContent = d.label || d.key || '';
      box.appendChild(head);
      var shown = 0;
      for (var i = 0; i < cards.length; i++){
        var en = entries[i] || {d: d.key, w: '', x: ''};
        if (!match(en)) continue;
        var holder = document.createElement('div');
        holder.innerHTML = cards[i];
        var card = holder.firstElementChild || null;
        if (!card) continue;
        box.appendChild(card);
        shown++;
      }
      if (prepend){
        var height = list.offsetHeight;
        list.insertBefore(box, list.firstChild);
        window.scrollBy(0, list.offsetHeight - height);
      } else list.appendChild(box);
      if (window.WX_APPLY_EMOJI){
        try { window.WX_APPLY_EMOJI(box); } catch (e) {}
      }
      return shown;
    });
  }
  function updateHit(){
    if (!hit) return;
    var text = '共 ' + totalMatch + ' 条';
    if (loadedCount < totalMatch) text = '已加载 ' + loadedCount + ' / ' + totalMatch + ' 条';
    if (selected){
      var n = 0;
      for (var k in selected){ if (Object.prototype.hasOwnProperty.call(selected, k)) n++; }
      if (n) text += ' · 只看 ' + n + ' 人';
    }
    hit.textContent = text;
  }
  function emptyTip(text){
    var old = document.getElementById('snsEmpty');
    if (old) old.parentNode.removeChild(old);
    if (!text) return;
    var e = document.createElement('div');
    e.id = 'snsEmpty'; e.className = 'empty'; e.textContent = text;
    list.appendChild(e);
  }
  var pending = null;
  function fill(dir){
    if (pending) return pending;
    var prepend = dir < 0;
    var di = nextMatch(prepend ? firstD - 1 : lastD + 1, prepend ? -1 : 1);
    if (di < 0){ updateHit(); return Promise.resolve(false); }
    var stamp = generation;
    loading = true;
    pending = buildBlock(di, stamp, prepend).then(function(shown){
      if (stamp !== generation) return false;
      pending = null;
      loading = false;
      if (!prepend) lastD = di;
      if (prepend || firstD < 0) firstD = di;
      loadedCount += shown;
      emptyTip('');
      updateHit();
      if (!prepend && (document.body.scrollHeight || 0) - ((window.scrollY || 0)
          + (window.innerHeight || 800)) < 900) fill();
      return true;
    });
    return pending;
  }
  function rebuild(start){
    generation++;
    pending = null;
    loading = false;
    kw = (q && q.value || '').trim().toLowerCase();
    fromKey = from ? String(from.value || '').replace(/-/g, '') : '';
    toKey = to ? String(to.value || '').replace(/-/g, '') : '';
    totalMatch = 0;
    for (var i = 0; i < DAYS.length; i++) totalMatch += dayMatchCount(i);
    list.innerHTML = '';
    firstD = -1; lastD = (typeof start === 'number' ? start : 0) - 1; loadedCount = 0;
    updateHit();
    if (!totalMatch){
      emptyTip('没有匹配的朋友圈');
      return;
    }
    return fill();
  }

  // ---------------- 发送者筛选面板 ----------------
  var authorNames = [];
  (function(){
    for (var akey in authors){
      if (Object.prototype.hasOwnProperty.call(authors, akey)) authorNames.push(akey);
    }
    authorNames.sort(function(a, b){
      var ca = authors[a] ? authors[a].count : 0;
      var cb = authors[b] ? authors[b].count : 0;
      var na = authors[a] ? authors[a].name : a;
      var nb = authors[b] ? authors[b].name : b;
      return (cb - ca) || na.localeCompare(nb);
    });
  })();
  function syncWhoAll(){
    if (!whoAll) return;
    var n = 0;
    if (selected){
      for (var k in selected){ if (Object.prototype.hasOwnProperty.call(selected, k)) n++; }
    }
    // 全选 = selected 为 null；一个都没选 = 空对象
    whoAll.checked = (selected === null);
    whoAll.indeterminate = !!(selected && n > 0);
  }
  function renderAuthorList(filter){
    if (!whoList) return;
    filter = String(filter || '').trim().toLowerCase();
    whoList.innerHTML = '';
    var shown = 0;
    for (var i = 0; i < authorNames.length; i++){
      var akey = authorNames[i];
      var info = authors[akey] || {name: akey, count: 0};
      var name = String(info.name || akey);
      if (filter && name.toLowerCase().indexOf(filter) < 0) continue;
      var label = document.createElement('label');
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.value = akey;
      cb.checked = !selected || !!selected[akey];
      cb.addEventListener('change', syncAuthors);
      var span = document.createElement('span');
      span.textContent = name || akey;
      var cnt = document.createElement('span');
      cnt.className = 'whocount';
      cnt.textContent = info.count;
      label.appendChild(cb); label.appendChild(span); label.appendChild(cnt);
      whoList.appendChild(label);
      shown++;
    }
    if (!shown){
      var e = document.createElement('div');
      e.className = 'loading-tip';
      e.textContent = '没有这个人';
      whoList.appendChild(e);
    }
  }
  function syncAuthors(e){
    var cb = e.target;
    if (selected === null){
      selected = Object.create(null);
      authorNames.forEach(function(key){ selected[key] = true; });
    }
    if (cb.checked) selected[cb.value] = true;
    else delete selected[cb.value];
    if (Object.keys(selected).length === authorNames.length) selected = null;
    syncWhoAll();
    updateWhoBtn();
    rebuild();
  }
  function updateWhoBtn(){
    if (!whoBtn) return;
    var n = 0;
    if (selected){
      for (var k in selected){ if (Object.prototype.hasOwnProperty.call(selected, k)) n++; }
    }
    whoBtn.textContent = (selected === null) ? '发送者：全部人'
      : (n ? ('发送者：' + n + ' 人') : '发送者：未选');
  }
  if (whoBtn && whoPanel){
    whoBtn.addEventListener('click', function(e){
      e.stopPropagation();
      whoPanel.classList.toggle('on');
      if (whoPanel.classList.contains('on')) renderAuthorList(whoSearch ? whoSearch.value : '');
    });
    if (whoClose) whoClose.addEventListener('click', function(){ whoPanel.classList.remove('on'); });
    if (whoSearch) whoSearch.addEventListener('input', function(){ renderAuthorList(this.value); });
    if (whoAll){
      whoAll.addEventListener('change', function(){
        selected = this.checked ? null : Object.create(null);
        renderAuthorList(whoSearch ? whoSearch.value : '');
        syncWhoAll();
        updateWhoBtn();
        rebuild();
      });
    }
    document.addEventListener('click', function(e){
      if (!whoPanel.classList.contains('on')) return;
      if (whoPanel.contains(e.target) || whoBtn.contains(e.target)) return;
      whoPanel.classList.remove('on');
    });
  }
  updateWhoBtn();
  renderAuthorList('');
  syncWhoAll();

  // ---------------- 搜索 / 日期 / 滚动 ----------------
  var timer = null;
  if (q){
    q.addEventListener('input', function(){
      clearTimeout(timer);
      timer = setTimeout(rebuild, 220);
    });
    q.addEventListener('keydown', function(e){
      if (e.key === 'Enter'){ clearTimeout(timer); rebuild(); }
    });
  }
  if (from) from.addEventListener('change', rebuild);
  if (to) to.addEventListener('change', rebuild);
  if (qClear){
    qClear.addEventListener('click', function(e){
      e.preventDefault();
      if (q) q.value = '';
      if (from) from.value = '';
      if (to) to.value = '';
      if (jumpDate) jumpDate.value = '';
      clearTimeout(timer);
      rebuild();
      if (q) { try { q.focus(); } catch (err) {} }
    });
  }
  function jumpToDate(){
    if (!jumpDate || !jumpDate.value) return;
    var key = jumpDate.value.replace(/-/g, '');
    var di = DAYS.findIndex(function(day, i){ return day.key <= key && dayMatchCount(i); });
    if (di < 0) return;
    clearTimeout(timer);
    var targetSelector = '[data-sns-day="' + DAYS[di].key + '"]';
    var target = list.querySelector(targetSelector);
    if (target){ target.scrollIntoView({block: 'start'}); return; }
    rebuild(di).then(function(){
      var block = list.querySelector(targetSelector);
      if (block) block.scrollIntoView({block: 'start'});
    });
  }
  if (jumpBtn) jumpBtn.addEventListener('click', jumpToDate);
  if (window.addEventListener){
    window.addEventListener('scroll', function(){
      if (loading || lastD < 0) return;
      var room = (document.body.scrollHeight || 0) - ((window.scrollY || 0)
                 + (window.innerHeight || 800));
      if ((window.scrollY || 0) < 100 && firstD > 0) fill(-1);
      else if (room < 900) fill();
    }, {passive: true});
  }
  rebuild();
  // 给页面/调试用：强制加载下一天（正常情况下滚动自动触发）
  window.WX_SNS_MORE = fill;
})();
"""

SNS_SETTINGS_GEAR = ('<button class="gear" id="snsGear" type="button" '
                     'title="设置">&#9881;</button>')

SNS_SETTINGS_PANEL = r"""
<div class="settings" id="snsSettings">
  <button class="close" id="snsSettingsClose" type="button" title="关闭">&times;</button>
  <h3>朋友圈显示设置</h3>
  <label><input type="checkbox" id="showRevoked"> 显示已撤回</label>
  <label><input type="checkbox" id="likeTimeToggle"> 显示点赞者的点赞时间</label>
  <div class="stip">取消勾选后只显示点赞人，不显示时间；只影响当前窗口，
  默认值在导出程序的「设置 → 朋友圈」里改。</div>
</div>
"""


def _e(text):
    return html.escape(text or "")


def _fmt_time(ts, full=False):
    try:
        dt = datetime.datetime.fromtimestamp(int(ts))
    except Exception:
        return ""
    if full:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return dt.strftime("%Y-%m-%d %H:%M")


def moment_author(moment):
    """一条朋友圈的显示名（备注优先）。"""
    return (moment.get("display") or moment.get("nickname")
            or moment.get("username") or "")


def moment_search_text(moment, include_deleted=True):
    """朋友圈页面筛选用的可搜索文本（作者 + 正文 + 点赞/评论/回复 + 地点）。"""
    if not include_deleted:
        moment = dict(moment, **{k: [v for v in moment.get(k, []) if not v.get('deleted')]
                                 for k in ('comments', 'likes')})
    who = moment_author(moment)
    search = " ".join(filter(None, [
        who, moment.get("text") or "",
        " ".join(c.get("content") or "" for c in moment.get("comments") or []),
        " ".join((c.get("display") or c.get("nickname") or "")
                 for c in moment.get("comments") or []),
        " ".join((c.get("ref_display") or "") for c in moment.get("comments") or []),
        " ".join((l.get("display") or l.get("nickname") or "")
                 for l in moment.get("likes") or []),
        moment.get("location") or ""]))
    return re.sub(r"\s+", " ", search).lower()


def render_comment_html(moment):
    likes = moment.get("likes") or []
    comments = moment.get("comments") or []
    if not likes and not comments:
        return ""
    parts = ['<div class="meta">']
    if likes:
        parts.append('<div class="likes"><span>❤</span>')
        for lk in likes:
            who = _e(lk.get("display") or lk.get("nickname") or lk.get("username") or "")
            when = _fmt_time(lk.get("time"))
            dead = ' <span class="lt">(已删)</span>' if lk.get("deleted") else ""
            revoked = ' data-revoked="1"' if lk.get("deleted") else ""
            parts.append(f'<span class="lk"{revoked} title="{_e(when)} 点赞"><b>{who}</b>'
                         f'<span class="lt">{_e(when)}</span>{dead}</span>')
        parts.append("</div>")
    if comments:
        parts.append('<div class="cmts">')
        for cm in comments:
            who = _e(cm.get("display") or cm.get("nickname") or cm.get("username") or "")
            when = _fmt_time(cm.get("time"))
            raw_text = cm.get("content") or ""
            emojis = cm.get("emojis") or []
            text = _e(raw_text)
            for emoji in emojis:
                desc = _e(emoji.get("desc") or "评论表情")
                src = _e(emoji.get("src") or "")
                if src:
                    text += (f' <img class="comment-emoji" src="{src}" data-full="{src}" '
                             f'alt="{desc}" loading="lazy" decoding="async">')
                else:
                    text += ' <span class="ct">[表情包本机没有]</span>'
            if not text and not cm.get("images"):
                text = '<span class="ct">[图片/表情评论]</span>'
            for attachment in cm.get("images") or []:
                asset = attachment.get("asset") or {}
                src = _e(asset.get("src") or "")
                if src:
                    label = "评论图片（缩略图）" if asset.get("how") == "thumbnail" else "评论图片"
                    text += (f' <img class="comment-photo" src="{src}" data-full="{src}" '
                             f'alt="{label}" title="{label}" loading="lazy">')
                else:
                    text += ' <span class="ct">[评论图片未导出]</span>'
            dead = ' <span class="ct">(已删除)</span>' if cm.get("deleted") else ""
            # 回复对象：微信里显示成「A 回复 B：内容」，导出必须一样，否则看不出在回谁
            ref = cm.get("ref_display") or ""
            reply = (f' <span class="cref">回复 {_e(ref)}</span>：' if ref else "：")
            revoked = ' data-revoked="1"' if cm.get("deleted") else ""
            parts.append(f'<div class="cmt"{revoked}><span class="cn">{who}</span>{reply}{text}'
                         f'<span class="ct">{_e(when)}</span>{dead}</div>')
        parts.append("</div>")
    parts.append("</div>")
    return "".join(parts)


def render_media_html(moment, media):
    """图片九宫格 / 视频 / 实况。"""
    images = media.get("images") or []
    videos = media.get("videos") or []
    parts = []
    if images:
        n = len(images)
        cls = "g1" if n == 1 else ("g2" if n == 2 else ("g3" if n == 3 else "g4"))
        parts.append(f'<div class="grid {cls}">')
        for im in images:
            if im.get("missing"):
                parts.append('<div class="cell miss" title="这条朋友圈的图片不在本机缓存里">'
                             '[图片] 本机没有</div>')
                continue
            src = _e(im.get("src"))
            live = im.get("live") or {}
            badge = '<span class="live">实况</span>' if im.get("live") else ""
            if im.get("how") == "thumbnail":
                badge = '<span class="live">缩略图</span>'
            play = ""
            if live.get("src"):
                dur = live.get("dur") or 0
                play = (f'<span class="liveplay" data-video="{_e(live["src"])}" '
                        f'title="播放实况视频（{dur:.1f}s）">▶ 实况</span>')
            if live.get("motion"):
                play += (f'<a class="livefile" href="{_e(live["motion"])}" target="_blank" '
                         f'rel="noreferrer" title="静态图 + 实况视频合成的 Motion Photo，'
                         f'JarkViewer 可以直接播放">实况图</a>')
            parts.append(
                f'<div class="cell">{badge}'
                f'<img class="cellimg" src="{src}" data-full="{src}" alt="朋友圈图片" '
                f'loading="lazy" decoding="async">{play}</div>')
        parts.append("</div>")
    for v in videos:
        if v.get("missing"):
            parts.append(f'<div class="vidmiss" title="这条朋友圈的视频不在本机缓存里">'
                         f'[视频] 本机没有'
                         f'{" · " + format(v.get("dur") or 0, ".1f") + "s" if v.get("dur") else ""}'
                         f'</div>')
            continue
        src = _e(v.get("src"))
        note = f' title="{_e(v["note"])}"' if v.get("note") else ""
        parts.append(f'<video class="video" controls preload="none" src="{src}"{note}></video>')
    return "".join(parts)


def render_moment_html(moment, media, avatar_url, jark_hint="", archived_media=""):
    day = _fmt_time(moment.get("create_time"))[:10]
    badge = ('<span class="badge">已删除 · 防撤回留存</span>'
             if moment.get("deleted") else "")
    who_raw = moment_author(moment)
    who = _e(who_raw)
    ava = ""
    if avatar_url:
        ava = f'<img class="ava" src="{_e(avatar_url)}" alt="" loading="lazy">'
    else:
        ava = '<div class="ava" style="width:42px;height:42px;border-radius:6px;background:#CFCFCF"></div>'
    text = _e(moment.get("text") or "")
    loc = ""
    if moment.get("location"):
        loc = f'<div class="loc">📍 {_e(moment["location"])}</div>'
    link = ""
    ctype = moment.get("content_type") or 0
    if ctype in (3, 4, 5) and moment.get("content_url"):
        title = moment.get("title") or moment.get("description") or "链接"
        link = (f'<div class="loc">🔗 <a href="{_e(moment["content_url"])}" target="_blank" '
                f'rel="noreferrer">{_e(title)}</a></div>')
    elif ctype in (28, 34):
        title = moment.get("title") or "视频号内容（本机没有缓存，微信里才能播放）"
        link = f'<div class="loc">🎬 {_e(title)}</div>'
    search = moment_search_text(moment)
    revoked = ' data-revoked="1"' if moment.get("deleted") else ""
    return (
        f'<article class="card"{revoked} data-d="{day.replace("-", "")}" data-w="{_e(who_raw)}" '
        f'data-x="{_e(search)}" data-visible="{_e(moment_search_text(moment, False))}">'
        f'<div class="head">{ava}<div><div class="who">{who}{badge}</div>'
        f'<div class="when">{_e(_fmt_time(moment.get("create_time"), True))}</div></div></div>'
        f'<div class="txt">{text}</div>{loc}{link}'
        f'{archived_media or render_media_html(moment, media)}{render_comment_html(moment)}'
        f'</article>')


def build_html(moments, media_map, avatar_map, generated_at, account, jarkviewer,
               media_stats=None, show_like_time=True):
    total_likes = sum(len(m.get("likes") or []) for m in moments)
    total_cmts = sum(len(m.get("comments") or []) for m in moments)
    replies = sum(1 for m in moments for c in (m.get("comments") or [])
                  if c.get("ref_display"))
    deleted = sum(1 for m in moments if m.get("deleted"))
    ms = media_stats or {}
    extra = ""
    if ms:
        extra = (f" · 图片 {ms.get('images', 0)}（本机没有 {ms.get('image_fail', 0)}）"
                 f" · 视频 {ms.get('videos', 0)}（本机没有 {ms.get('video_fail', 0)}）")
        if ms.get("live"):
            extra += f" · 实况 {ms.get('live', 0)}"
        if ms.get("downloaded"):
            extra += f" · 临时下载 {ms['downloaded']}"
    cards = []
    for mo in moments:
        cards.append(render_moment_html(mo, media_map.get(mo.get("tid")) or {},
                                        avatar_map.get(mo.get("username")) or ""))
    first_day = _fmt_time(moments[0].get("create_time")) if moments else ""
    last_day = _fmt_time(moments[-1].get("create_time")) if moments else ""
    jark = _e(jarkviewer or "")
    like_time_default = "true" if show_like_time else "false"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>朋友圈 · {_e(account)}</title><style>{SNS_CSS}</style></head>
<body class="{'hide-liketime' if not show_like_time else ''}">
<header>
  <div class="hrow">
    {SNS_SETTINGS_GEAR}
    <div class="htitle">
      <h1>朋友圈 · {_e(account)}</h1>
      <div class="sub">{len(moments)} 条动态 · 点赞 {total_likes} · 评论 {total_cmts}
        {'（其中 ' + str(replies) + ' 条是回复别人的）' if replies else ''}{extra}
        {'· 其中 ' + str(deleted) + ' 条是删除后留存的' if deleted else ''}
        {'· ' + _e(last_day) + ' ~ ' + _e(first_day) if first_day else ''}
        · 导出时间 {_e(generated_at)}</div>
    </div>
  </div>
  <div class="tools">
    <input id="q" placeholder="搜索文字 / 评论 / 点赞人 / 地点…">
    <input id="from" type="date" title="起始日期">
    <input id="to" type="date" title="结束日期">
    <span class="mono" id="hit" style="color:#9A9A9A;font-size:12px"></span>
  </div>
  <div class="sub" style="margin-top:6px">标「本机没有」的是微信没有缓存在这台电脑上的内容：
    可以在重新导出时勾选「缺少媒体时下载原图 / 原视频」。</div>
</header>
{SNS_SETTINGS_PANEL}
<main>
{''.join(cards) or '<div class="empty">这个账号下没有可导出的朋友圈（电脑上只缓存你浏览过的）</div>'}
</main>
<footer class="tip">图片 / 视频 / 实况都原样导出到本文件夹的 media 目录 ·
  标「本机没有」的是微信没有缓存在这台电脑上的（可以在导出时勾选自动下载） ·
  实况图可以用 JarkViewer 查看：<code>{jark}</code></footer>
<div class="lightbox" id="lb"><img id="lbImg" alt=""><video id="lbVid" controls hidden></video></div>
<script>window.WX_EMOJI_ON = true; window.WX_SNS_LIKE_TIME = {like_time_default};</script>
<script>{wxcore.EMOJI_JS}</script>
<script>{SNS_JS}</script>
{STATIC_SCRIPT}
</body></html>"""


# --------------------------------------------------------------------------- #
# 按天分文件：index.html 只是壳，每天的内容在 days/<YYYYMMDD>.js 里按需加载。
# 朋友圈动辄几千条，一次性画完会卡；和聊天记录同一套思路。
# --------------------------------------------------------------------------- #
def build_sns_days_js(days):
    payload = [{"key": d.get("key"), "label": d.get("label"),
                "count": d.get("count"), "t0": d.get("t0", 0), "t1": d.get("t1", 0)}
               for d in days or []]
    return "window.WX_SNS_DAYS = " + json.dumps(payload, ensure_ascii=False) + ";\n"


def build_sns_index_js(entries):
    return "window.WX_SNS_INDEX = " + json.dumps(entries or [], ensure_ascii=False) + ";\n"


def build_sns_day_js(key, cards):
    payload = json.dumps(list(cards or []), ensure_ascii=False).replace("</", "<\\/")
    return ("window.WX_SNS_DAY(" + json.dumps(str(key), ensure_ascii=False) + ", "
            + payload + ");\n")


def build_shell(moments, days, generated_at, account, jarkviewer,
                media_stats=None, show_like_time=True):
    """朋友圈首页壳子（日报数据在 days/*.js，筛选索引在 sns_index.js）。"""
    total_likes = sum(len(m.get("likes") or []) for m in moments)
    total_cmts = sum(len(m.get("comments") or []) for m in moments)
    replies = sum(1 for m in moments for c in (m.get("comments") or [])
                  if c.get("ref_display"))
    deleted = sum(1 for m in moments if m.get("deleted"))
    ms = media_stats or {}
    extra = ""
    if ms:
        extra = (f" · 图片 {ms.get('images', 0)}（本机没有 {ms.get('image_fail', 0)}）"
                 f" · 视频 {ms.get('videos', 0)}（本机没有 {ms.get('video_fail', 0)}）")
        if ms.get("live"):
            extra += f" · 实况 {ms.get('live', 0)}"
        if ms.get("downloaded"):
            extra += f" · 临时下载 {ms['downloaded']}"
    first_day = _fmt_time(moments[0].get("create_time")) if moments else ""
    last_day = _fmt_time(moments[-1].get("create_time")) if moments else ""
    jark = _e(jarkviewer or "")
    like_time_default = "true" if show_like_time else "false"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>朋友圈 · {_e(account)}</title><style>{SNS_CSS}</style></head>
<body class="{'hide-liketime' if not show_like_time else ''}">
<header>
  <div class="hrow">
    {SNS_SETTINGS_GEAR}
    <div class="htitle">
      <h1>朋友圈 · {_e(account)}</h1>
      <div class="sub">{len(moments)} 条动态 · 点赞 {total_likes} · 评论 {total_cmts}
        {'（其中 ' + str(replies) + ' 条是回复别人的）' if replies else ''}{extra}
        {'· 其中 ' + str(deleted) + ' 条是删除后留存的' if deleted else ''}
        {'· ' + _e(last_day) + ' ~ ' + _e(first_day) if first_day else ''}
        · 导出时间 {_e(generated_at)} · 按天分文件，滚动自动加载</div>
    </div>
  </div>
  <div class="tools">
    <span class="qwrap"><input id="q" placeholder="搜索文字 / 评论 / 点赞人 / 地点…">
      <button class="qclear" id="qClear" type="button" title="清空搜索和日期范围">&times;</button></span>
    <input id="from" type="date" title="起始日期">
    <input id="to" type="date" title="结束日期">
    <input id="jumpDate" type="date" title="跳到指定日期">
    <button class="btn" id="jumpBtn" type="button" title="跳到指定日期">跳转</button>
    <div class="whofilter">
      <button class="btn" id="whoBtn" type="button">发送者：全部人</button>
      <div class="whopanel" id="whoPanel">
        <div class="whoh"><b>只看这些人的朋友圈</b>
          <label title="勾选=全选，取消=全不选"><input type="checkbox" id="whoAll"> 全选</label>
          <button type="button" id="whoClose" title="关闭">×</button></div>
        <input type="text" id="whoSearch" placeholder="搜索发送者…">
        <div id="whoList" class="wholist"></div>
      </div>
    </div>
    <span class="mono" id="hit" style="color:#9A9A9A;font-size:12px"></span>
  </div>
  <div class="sub" style="margin-top:6px">标「本机没有」的是微信没有缓存在这台电脑上的内容：
    可以在重新导出时勾选「缺少媒体时下载原图 / 原视频」。</div>
</header>
{SNS_SETTINGS_PANEL}
<main><div id="snsList"></div><div id="snsSentinel" class="sentinel"></div></main>
<footer class="tip">图片 / 视频 / 实况都原样导出到本文件夹的 media 目录 ·
  标「本机没有」的是微信没有缓存在这台电脑上的（可以在导出时勾选自动下载） ·
  实况图可以用 JarkViewer 查看：<code>{jark}</code></footer>
<div class="lightbox" id="lb"><img id="lbImg" alt=""><video id="lbVid" controls hidden></video></div>
<script>window.WX_EMOJI_ON = true; window.WX_SNS_LIKE_TIME = {like_time_default};
  window.WX_SNS_LAZY = true;</script>
<script src="days.js"></script>
<script src="sns_index.js"></script>
<script>{wxcore.EMOJI_JS}</script>
<script>{SNS_JS}</script>
<script>{SNS_LAZY_JS.replace(LAZY_START, LAZY_JUMP, 1)}</script>
</body></html>"""


# --------------------------------------------------------------------------- #
# 导出入口
# --------------------------------------------------------------------------- #
def _archived_cards(folder, moments):
    """Recover media links from legacy offline cards, including Live Photos."""
    by_day = {}
    for moment in moments:
        by_day.setdefault(wxcore.day_key(moment["create_time"]), []).append(moment)
    result = {}
    for key, group in by_day.items():
        script = (folder / "days" / (key + ".js")).read_text(encoding="utf-8")
        cards, _ = json.JSONDecoder().raw_decode(script, script.index("["))
        if len(group) != len(cards):
            raise ValueError("朋友圈日期数据与 moments.json 不一致")
        for moment, card in zip(group, cards):
            avatar = re.search(r'<img class="ava" src="([^"]*)"', card)
            body = card.partition('<div class="meta">')[0].removesuffix('</article>')
            start = re.search(r'<div class="(?:grid |vidmiss")|<video class="video"', body)
            if not start:
                start = re.search(r'<details class="archive-media">', body)
                extra = _ARCHIVE_EXTRA.search(body)
                if extra and (not start or extra.start() < start.start()):
                    start = extra
            result[moment["tid"]] = (html.unescape(avatar[1]) if avatar else "",
                                     body[start.start():] if start else "")
    return result


_ARCHIVE_EXTRA = re.compile(
    r'<img class="comment-photo" src="(media/[^"]+)" data-full="\1" alt="归档保留的图片">'
    r'|<a href="(media/[^"]+)">归档保留的媒体</a>')
_MEDIA_SLOT = re.compile(
    r'media/(images|videos)/(\d+)_(\d+)(?:_m(\d+))?(?:_thumb)?(_live)?\.[A-Za-z0-9]+')


def reconcile_archive_previews(card, folder, stage=None, renamed=None):
    """Show each named Moments slot once. Keep nonidentical older files accessible."""
    if not _ARCHIVE_EXTRA.search(card):
        return card
    renamed_from = {v: k for k, v in (renamed or {}).items()}
    main = _ARCHIVE_EXTRA.sub("", card)
    references = set(re.findall(r'(?:src|href|data-video|data-full)="(media/[^"]+)"', main))

    def slot(path):
        return _MEDIA_SLOT.fullmatch(renamed_from.get(path, path))

    def local_file(path):
        # Only compare generated numeric filenames and content-addressed versions.
        if not (_MEDIA_SLOT.fullmatch(path) or re.fullmatch(r'media/versions/[a-f0-9]{64}\.\w+', path)):
            return None
        if stage and (stage / path).is_file():
            return stage / path
        return folder / path

    slots = {}
    for path in references:
        match = slot(path)
        if match:
            kind, post, index, mid, live = match.groups()
            slots.setdefault((kind, post, index, live), []).append((mid, path))

    alternatives = []
    handled = set()

    def replace(match):
        path = match[1] or match[2]
        if path in references or path in handled:
            return ""
        handled.add(path)
        info = slot(path)
        if info:
            kind, post, index, mid, live = info.groups()
            candidates = [p for other_id, p in slots.get((kind, post, index, live), [])
                          if not mid or not other_id or mid == other_id]
            # A Motion Photo is a separate file with the same still at its front.
            # Keep it as an openable file even if the grid has only the still.
            if not candidates and not (kind == "images" and live and (kind, post, index, None) in slots):
                return match[0]
            for candidate in candidates:
                a, b = local_file(path), local_file(candidate)
                if a and b and a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False):
                    return ""
            role = "实况视频" if kind == "videos" and live else (
                "实况图" if live else ("图片" if kind == "images" else "视频"))
            label = f"第 {int(index) + 1} 项 · {role}"
        elif path.startswith("media/avatars/"):
            label = "旧头像"
        elif re.fullmatch(r'media/versions/[a-f0-9]{64}\.\w+', path):
            label = "旧版媒体文件"
        else:
            return match[0]
        alternatives.append(f'<li><a href="{path}">{label}</a></li>')
        return ""

    result = _ARCHIVE_EXTRA.sub(replace, card)
    if alternatives:
        panel = ('<details class="archive-media"><summary>查看归档中的其他版本</summary><ul>'
                 + "".join(alternatives) + '</ul></details>')
        pos = result.find('<div class="meta">')
        if pos < 0:
            pos = result.rindex('</article>')
        result = result[:pos] + panel + result[pos:]
    return result


def _range_interactions(old, fresh, field, note):
    """Merge by the comment/attachment identity, keeping previously exported assets."""
    def identity(row):
        if field == "media":
            return row.get("md5") or row.get("media_id") or row.get("idx")
        if field in ("images", "emojis"):
            return row.get("md5") or row.get("media_id") or row.get("url")
        cid = row.get("comment_id")
        return (row.get("username") or row.get("nickname"),
                cid if field == "comments" and cid not in ("0", 0, "", None)
                else (row.get("time"), row.get("content")))

    def keyed(rows):
        counts = {}
        for row in rows:
            ident = identity(row)
            ordinal = counts.get(ident, 0)
            counts[ident] = ordinal + 1
            yield (ident, ordinal), row

    result = {key: dict(row) for key, row in keyed(old)}
    labels = {"comments": "评论", "likes": "点赞", "images": "评论图片",
              "emojis": "评论表情", "media": "正文媒体"}
    seen = set()
    for key, row in keyed(fresh):
        seen.add(key)
        if key not in result:
            result[key] = row
            note(f"新增{labels[field]} {key}")
            continue
        saved = result[key]
        for k, v in row.items():
            if k in ("images", "emojis"):
                saved[k] = _range_interactions(saved.get(k, []), v, k, note)
            elif k == "asset":
                prior = saved.get(k) or {}
                if v.get("src") and (not prior.get("src") or v.get("how") != "thumbnail"):
                    saved[k] = v
                elif prior.get("src") and prior != v:
                    note(f"保留归档{labels[field]} {key} {prior['src']}")
            elif not saved.get(k) or k in ("url", "token", "key"):
                if v:
                    saved[k] = v
            elif k == "content" and saved[k] != v:
                note(f"保留旧评论 {key}，本次读取文本为 {v!r}")
        for k in ("images", "emojis"):
            if saved.get(k) and k not in row:
                note(f"保留旧{labels[k]} {key}")
    for key in result.keys() - seen:
        note(f"仅见于旧档，保留{labels[field]} {key}")
    return list(result.values())


def _merge_range_moments(store, folder, stage, archive, stats, options):
    """Rebuild selected day cards and global indexes. Reuse other days byte-for-byte."""
    since, until = options["since"], options["until"]
    log = options.get("logger") or store.log
    fresh = wxarchive.read_json(stage / "moments.json")["moments"] if stats["moments"] else []
    old = archive["moments"]
    affected = {wxcore.day_key(m["create_time"]) for m in fresh}
    target = [m for m in old if since <= m["create_time"] <= until]
    old_by_id = {m["tid"]: m for m in old}
    fresh_ids = {m["tid"] for m in fresh}
    for m in target:
        if m["tid"] not in fresh_ids:
            log.info(f"覆盖导出 · 仅见于旧档，保留朋友圈 {wxcore.fmt_time(m['create_time'])}，ID {m['tid']}")
    if not fresh:
        return False
    old_cards = {}
    by_day = {}
    for m in old:
        by_day.setdefault(wxcore.day_key(m["create_time"]), []).append(m)
    for day in affected:
        group = by_day.get(day)
        if group:
            script = (folder / "days" / (day + ".js")).read_text(encoding="utf-8")
            cards, _ = json.JSONDecoder().raw_decode(script, script.index("["))
            old_cards.update((m["tid"], card) for m, card in zip(group, cards, strict=True))
    new_parts = _archived_cards(stage, fresh)
    renamed = wxarchive.separate_media(folder, stage)
    cards = dict(old_cards)
    for mo in fresh:
        tid = mo["tid"]
        mo = wxarchive.remap_export(mo, renamed)
        def note(detail):
            log.info(f"覆盖导出 · {wxcore.fmt_time(mo['create_time'])} 朋友圈 {tid} · {detail}")
        avatar, body = new_parts[tid]
        avatar, body = wxarchive.remap_export([avatar, body], renamed)
        if tid in old_by_id:
            saved = old_by_id[tid]
            if wxcore.day_key(saved["create_time"]) != wxcore.day_key(mo["create_time"]):
                note("发布日期与旧档冲突，保留旧档日期及记录")
                continue
            merged = dict(mo)
            for key, value in saved.items():
                if key in ("comments", "likes", "media"):
                    merged[key] = _range_interactions(value, mo.get(key, []), key, note)
                elif value and (not mo.get(key) or key in ("text", "create_time")):
                    merged[key] = value
                    if key == "text" and mo.get(key) != value:
                        note(f"保留旧正文，本次读取文本为 {mo.get(key)!r}")
            new_images = iter(item for item in mo.get("media", []) if item.get("kind") == "image")
            mo = merged
            prior = old_cards[tid]
            # Replace an unavailable still at its original grid position only when
            # the old and new slots identify the same media.
            cell = re.compile(r'<div class="cell(?: miss)?"[^>]*>.*?</div>', re.S)
            old_images = [item for item in saved.get("media", []) if item.get("kind") == "image"]
            old_slots = {}
            for item, match in zip(old_images, cell.finditer(prior)):
                identity = item.get("md5") or item.get("media_id")
                if identity and 'class="cell miss"' not in match[0]:
                    old_slots[identity] = match[0]
            def restore_slot(match):
                item = next(new_images, {})
                old_cell = old_slots.get(item.get("md5") or item.get("media_id"))
                if old_cell and ('class="cell miss"' in match[0] or
                                 ("缩略图</span>" in match[0] and "缩略图</span>" not in old_cell)):
                    note(f"保留归档中的第 {item.get('idx', 0) + 1} 张图片")
                    return old_cell
                return match[0]
            body = cell.sub(restore_slot, body)
            if not avatar:
                match = re.search(r'<img class="ava" src="([^"]+)"', prior)
                avatar = html.unescape(match[1]) if match else ""
            # Legacy archives keep their media links in HTML only. Carry forward
            # each missing resource, including a Live Photo's video and motion file.
            def paths(card):
                return set(re.findall(r'(?:src|href|data-video|data-full)="(media/[^"]+)"', card))
            missing = paths(prior) - paths(body + render_comment_html(mo)) - {_e(avatar)}
            for path in sorted(paths(body + render_comment_html(mo)) - paths(prior)):
                note(f"补入媒体 {html.unescape(path)}")
            for path in sorted(missing):
                url = _e(html.unescape(path))
                if Path(path).suffix.lower() in (".jpg", ".jpeg", ".gif", ".png", ".webp", ".bmp"):
                    body += f'<img class="comment-photo" src="{url}" data-full="{url}" alt="归档保留的图片">'
                else:
                    body += f'<a href="{url}">归档保留的媒体</a>'
                note(f"保留旧媒体 {html.unescape(path)}")
        else:
            note("新增朋友圈")
        cards[tid] = reconcile_archive_previews(
            render_moment_html(mo, {}, avatar, archived_media=body), folder, stage, renamed)
        old_by_id[tid] = mo
    moments = sorted(old_by_id.values(), key=lambda m: m["create_time"], reverse=True)
    # Preserve prior order for ties (the positions are used by search and jumps).
    days = {}
    entries = []
    updated_days = {}
    for m in moments:
        stamp = m["create_time"]
        day = wxcore.day_key(stamp)
        meta = days.setdefault(day, dict(key=day, label=wxcore.fmt_day(stamp), count=0, t0=stamp, t1=stamp))
        entries.append(dict(d=day, i=meta["count"], w=moment_author(m), u=m.get("username") or "",
                            x=moment_search_text(m), visible=moment_search_text(m, False),
                            deleted=bool(m.get("deleted"))))
        meta["count"] += 1
        meta["t0"] = stamp
        if day in affected:
            updated_days.setdefault(day, []).append(cards[m["tid"]])
    for day in affected:
        group = updated_days.get(day, [])
        (stage / "days" / (day + ".js")).write_text(build_sns_day_js(day, group), encoding="utf-8")
    generated = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    day_list = list(days.values())
    (stage / "days.js").write_text(build_sns_days_js(day_list), encoding="utf-8")
    (stage / "sns_index.js").write_text(build_sns_index_js(entries), encoding="utf-8")
    page = build_shell(moments, day_list, generated, store.display_name(store.wxid) or store.wxid,
                       options.get("jarkviewer"), show_like_time=wxcore.load_config().get("sns_like_time", True))
    (stage / "index.html").write_text(page, encoding="utf-8")
    dated = [m for m in moments if m["create_time"]]
    stats["date_range"] = wxcore.day_key(dated[-1]["create_time"]) + "-" + wxcore.day_key(dated[0]["create_time"])
    totals = dict(moments=len(moments), likes=sum(len(m["likes"]) for m in moments),
                  comments=sum(len(m["comments"]) for m in moments),
                  deleted=sum(bool(m.get("deleted")) for m in moments), date_range=stats["date_range"])
    archive.update(moments=moments, generated_at=generated, stats=dict(archive.get("stats", {}), **totals),
                   last_range_export=dict(stats, since=since, until=until))
    (stage / "moments.json").write_text(json.dumps(archive, ensure_ascii=False, indent=1), encoding="utf-8")
    return True


def export_dated_moments(store, base_dir, incremental=False, overwrite=False, archive_chooser=None, **options):
    """把朋友圈写入独立目录，目录后缀取实际导出的首末日期。"""
    os.makedirs(base_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".sns-", dir=base_dir) as stage:
        if overwrite:
            wxarchive.require_overwrite_dates(options.get("since"), options.get("until"))
            options["limit"] = 0
        if incremental or overwrite:
            matches = []
            for version, folder in wxarchive.candidates(base_dir, "moments.json"):
                archive = wxarchive.read_json(folder / "moments.json")
                if not store.wxid or archive.get("account") != store.wxid:
                    continue
                old = archive["moments"]
                if not old:
                    continue
                matches.append((version, folder, archive))
                if not overwrite:
                    break
            if matches:
                version, folder, archive = (wxarchive.select_existing(matches, archive_chooser)
                                            if overwrite else matches[0])
                old = archive["moments"]
                if overwrite:
                    (options.get("logger") or store.log).info(
                        f"覆盖导出 · {folder} · {wxcore.fmt_time(options['since'])} 至 {wxcore.fmt_time(options['until'])}")
                    stats = export_moments(store, stage, **options)
                    cancel = options.get("cancel_event")
                    if stats["errors"]:
                        raise RuntimeError("日期范围内有朋友圈导出失败，原归档已保留。")
                    if not (cancel and cancel.is_set()) and _merge_range_moments(
                            store, folder, Path(stage), archive, stats, options):
                        if wxarchive.complete_stage(folder, stage, cancel) and not (cancel and cancel.is_set()):
                            dest = wxarchive.dated_destination(folder, stats["date_range"])
                            wxarchive.publish(stage, folder, "moments.json", version, dest)
                            folder = dest
                    return dict(stats, output=str(folder))
                wxarchive.snapshot(folder, stage)
                timestamps = [m["create_time"] for m in old]
                options["since"] = wxarchive.incremental_start(
                    min(timestamps), max(timestamps), options.get("since"), options.get("until"))
                stats = export_moments(store, stage, previous=old, **options)
                cancel = options.get("cancel_event")
                if not (cancel and cancel.is_set()) and stats["moments"] and not stats["errors"]:
                    destination = wxarchive.dated_destination(folder, stats["date_range"])
                    wxarchive.publish(stage, folder, "moments.json", version, destination)
                    folder = destination
                stats["output"] = str(folder)
                return stats
        if overwrite:
            raise ValueError("输出目录里没有当前账号的朋友圈归档，请选择已有归档的上级目录。")
        stats = export_moments(store, stage, **options)
        if not stats["moments"]:
            return stats
        date_range = stats["date_range"]
        serial = 1
        while True:
            name = "朋友圈" if serial == 1 else f"朋友圈_{serial}"
            dest = os.path.join(base_dir, f"{name}_{date_range}")
            try:
                if os.path.lexists(dest):
                    raise FileExistsError(dest)
                os.rename(stage, dest)
            except FileExistsError:
                serial += 1
            else:
                stats["output"] = dest
                (options.get("logger") or store.log).info(f"朋友圈输出目录：{dest}")
                return stats


def export_moments(store, out_dir, logger=None, progress=None, since=None, until=None,
                   limit=0, with_images=True, with_videos=True, include_deleted=True,
                   jarkviewer=None, cancel_event=None,
                   download_images=False, download_videos=False, download_mode="all",
                   confirm_cb=None, match_mode="strict", file_progress=None, previous=None):
    """把一个账号的朋友圈导出成 <out_dir>/index.html。

    ``download_images`` / ``download_videos``：本机没有原图 / 原视频时，导出时临时
    去微信 CDN 下载（需要联网）。``download_mode``：``all``=拉取全部（自动），
    ``ask``=人工确认（每遇到本机没有的，调用 ``confirm_cb(moment, items)`` 让界面
    弹预览勾选，返回允许下载的下标集合；返回 None 表示这次都不拉）。
    match_mode 为旧调用保留，图片按媒体标识或内容校验值匹配。
    """
    log = logger or store.log
    progress = progress or (lambda *a, **k: None)
    os.makedirs(out_dir, exist_ok=True)

    sns = SnsStore(store, log)
    log.info("读取朋友圈 …")
    moments = sns.moments(since=since, until=until, include_deleted=include_deleted,
                          limit=limit, overlap_day=wxcore.day_key(max(m["create_time"] for m in previous))
                          if previous else None)
    archived_cards = {}
    cached_only = set()
    if previous:
        archived_cards = _archived_cards(Path(out_dir), previous)
        current = {mo["tid"]: mo for mo in moments}
        for old in previous:
            tid = old["tid"]
            if tid in current:
                if include_deleted:
                    sns._merge_deleted_interactions(current[tid], old)
                    sns._normalize_moment(current[tid])
            else:
                cached_only.add(tid)
                moments.append(old)
        moments.sort(key=lambda mo: (mo.get("create_time") or 0, mo.get("id") or ""), reverse=True)
    log.info(f"朋友圈 {len(moments)} 条"
             + ("（含删除留存）" if include_deleted else ""))
    if since or until:
        # 用户报“导不出很老的朋友圈”：本机 sns.db 里其实有，只是被导出的日期范围
        # 过滤掉了。这里如实说明，并告诉用户怎么一键导出全部（GUI 有「不限日期」）。
        try:
            total_rows = int(sns.db().execute(
                "SELECT COUNT(*) FROM SnsTimeLine").fetchone()[0] or 0)
        except Exception:
            total_rows = 0
        if total_rows > len(moments):
            log.info(f"  日期范围只导出 {len(moments)} / {total_rows} 条；本机更早的"
                     "朋友圈仍在 sns.db 里，把「起始/结束日期」清空（GUI 点"
                     "「不限日期（导出全部）」）就能导出来。")
    if not moments:
        return {"moments": 0, "images": 0, "videos": 0, "live": 0, "errors": 0,
                "downloaded": 0, "download_fail": 0}

    stats = {"moments": 0, "images": 0, "image_fail": 0, "videos": 0, "video_fail": 0,
             "likes": 0, "comments": 0, "deleted": 0, "errors": 0, "live": 0,
             "downloaded": 0, "download_fail": 0}
    media = SnsMedia(store, out_dir, logger=log, jarkviewer=jarkviewer,
                     download_images=download_images, download_videos=download_videos,
                     download_mode=download_mode, confirm_cb=confirm_cb,
                     match_mode=match_mode)
    if download_images or download_videos:
        log.info("朋友圈下载：本机没有的原图 " + ("开" if download_images else "关")
                 + " · 原视频 " + ("开" if download_videos else "关")
                 + (" · 拉取全部（自动）" if download_mode == "all" else " · 人工确认"))
    media._video_hints = sns.video_hints
    media._known_videos = sns.known_videos
    existing_export = os.path.exists(os.path.join(out_dir, "index.html"))
    if cancel_event is not None:
        media.replacements = {}
        media.downloader.cancel_event = cancel_event
        media.downloader.timeout = 8
    exported_moments = []
    cards_by_day = {}          # key -> [card html]
    day_meta = {}              # key -> {key,label,count,t0,t1}
    index_entries = []         # 筛选索引用（每天的第几条、作者、搜索文本）
    total = len(moments)
    def report(cur, note):
        if file_progress:
            file_progress(cur, total, note, "朋友圈", media.files_written)
        else:
            progress(cur, total, note, "朋友圈")
    report(0, "读取朋友圈媒体")
    last_progress = time.monotonic()
    for i, mo in enumerate(moments, 1):
        if cancel_event is not None and cancel_event.is_set():
            log.warn("朋友圈导出被取消")
            break
        try:
            author = moment_author(mo)
            tid = mo["tid"]
            saved_avatar, saved_media = archived_cards.get(tid, ("", ""))
            if tid in cached_only:
                card = render_moment_html(mo, {}, saved_avatar, archived_media=saved_media)
            else:
                avatar = media.avatar(mo.get("username")) or saved_avatar
                assets = media.export_moment(mo) if with_images else {}
                media.export_comment_emojis(mo)
                card = render_moment_html(mo, assets, avatar)
            ct = int(mo.get("create_time") or 0)
            key = wxcore.day_key(ct)
            cards = cards_by_day.setdefault(key, [])
            day_index = len(cards)
            cards.append(card)
            meta = day_meta.get(key)
            if meta is None:
                meta = day_meta[key] = {"key": key, "label": wxcore.fmt_day(ct),
                                        "count": 0, "t0": ct, "t1": ct}
            meta["count"] += 1
            if ct:
                meta["t0"] = min(meta["t0"] or ct, ct)
                meta["t1"] = max(meta["t1"] or ct, ct)
            index_entries.append({"d": key, "i": day_index, "w": author,
                                  "u": mo.get("username") or "",
                                  "x": moment_search_text(mo), "visible": moment_search_text(mo, False),
                                  "deleted": bool(mo.get("deleted"))})
            stats["likes"] += len(mo.get("likes") or [])
            stats["comments"] += len(mo.get("comments") or [])
            stats["deleted"] += 1 if mo.get("deleted") else 0
            stats["moments"] += 1
            exported_moments.append(mo)
        except Exception as exc:
            if previous:
                raise
            stats["errors"] += 1
            log.debug(f"朋友圈 {mo.get('id')} 导出失败：{exc}")
        now = time.monotonic()
        if now - last_progress >= 0.25 or i == total:
            report(i, f"朋友圈 {i}/{total}")
            last_progress = now

    cancelled = cancel_event is not None and cancel_event.is_set()
    media.finalize_replacements(commit=not cancelled)
    stats.update({"images": media.stats["images"], "image_fail": media.stats["image_fail"],
                  "videos": media.stats["videos"], "video_fail": media.stats["video_fail"],
                  "live": media.stats["live"], "fallback_dims": media.stats["fallback_dims"],
                  "live_motion": media.stats.get("live_motion", 0),
                  "image_guess": media.stats.get("image_guess", 0),
                  "downloaded": media.stats.get("downloaded", 0),
                  "download_fail": media.stats.get("download_fail", 0)})
    if cancelled and (existing_export or not exported_moments):
        return stats
    moments = exported_moments

    generated_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    days = sorted(day_meta.values(), key=lambda d: d.get("key") or "", reverse=True)
    dated_days = [day["key"] for day in days if day["t0"] and day["key"] != "00000000"]
    stats["date_range"] = f"{dated_days[-1]}-{dated_days[0]}" if dated_days else "日期未知"
    # 按天写数据文件（页面滚动时按需加载；一天一个文件，打开不会卡）
    days_dir = os.path.join(out_dir, "days")
    try:
        os.makedirs(days_dir, exist_ok=True)
        for meta in days:
            with open(os.path.join(days_dir, meta["key"] + ".js"), "w",
                      encoding="utf-8", newline="\n") as f:
                f.write(build_sns_day_js(meta["key"], cards_by_day.get(meta["key"]) or []))
            media.files_written += 1
        with open(os.path.join(out_dir, "days.js"), "w", encoding="utf-8",
                  newline="\n") as f:
            f.write(build_sns_days_js(days))
        media.files_written += 1
        with open(os.path.join(out_dir, "sns_index.js"), "w", encoding="utf-8",
                  newline="\n") as f:
            f.write(build_sns_index_js(index_entries))
        media.files_written += 1
    except OSError as exc:
        if previous:
            raise
        log.warn(f"写朋友圈按天数据失败：{exc}")
    page = build_shell(moments, days, generated_at,
                       store.display_name(store.wxid) or store.wxid, jarkviewer,
                       media_stats=media.stats,
                       show_like_time=bool((wxcore.load_config() or {}).get(
                           "sns_like_time", True)))
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(page)
    media.files_written += 1
    try:
        with open(os.path.join(out_dir, "moments.json"), "w", encoding="utf-8",
                  newline="\n") as f:
            json.dump({"schema_version": 2, "generated_at": generated_at,
                       "account": store.wxid, "stats": stats,
                       "stats_media": media.stats,
                       "moments": _json_safe(moments)},
                      f, ensure_ascii=False, indent=1)
        media.files_written += 1
    except OSError:
        if previous:
            raise
    # JarkViewer 快捷方式（拖文件上去 / 命令行传路径都能打开）
    media.files_written += int(_write_jarkviewer_helper(out_dir, jarkviewer))
    if file_progress and not cancelled:
        report(total, "朋友圈导出完成")
    log.ok(f"朋友圈完成：{stats['moments']} 条 · 图片 {stats['images']}"
           f"（缺 {stats['image_fail']}）· 视频 {stats['videos']}"
           f"（缺 {stats['video_fail']}）· 实况 {stats['live']}"
           f"（动图 {stats['live_motion']}）· "
           f"点赞 {stats['likes']} · 评论 {stats['comments']}"
           + (f" · 临时下载 {stats['downloaded']}" if stats.get("downloaded") else ""))
    for why, n in list(media._claim_log.items())[:4]:
        log.info(f"  下载失败 {n} 次：{why}")
    return stats



def _json_safe(obj):
    """把 bytes / 其它不可 JSON 化的东西换成字符串。"""
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj).decode("utf-8", "replace")
    return obj


def _write_jarkviewer_helper(out_dir, jarkviewer):
    """生成一个用 JarkViewer 打开实况 / 原图的 .cmd（拖文件上去就行）。"""
    path = jarkviewer or DEFAULT_JARKVIEWER
    cmd = os.path.join(out_dir, "用JarkViewer查看实况.cmd")
    text = ("@echo off\r\n"
            "rem 把 media\\images 里的 *_live.jpg（Motion Photo，静态图+实况视频）拖到"
            "这个 .cmd 上，就会用 JarkViewer 打开；\r\n"
            "rem 也可以拖 media\\videos 里的 *_live.mp4（只有视频，没有实况语义）。\r\n"
            f'if "%~1"=="" (\r\n'
            f'  echo 把 *_live.jpg（实况）或 *_live.mp4 拖到本文件上，即可用 JarkViewer 打开。\r\n'
            f'  echo JarkViewer: {path}\r\n'
            f'  pause\r\n'
            f'  exit /b 0\r\n'
            f')\r\n'
            f'if exist "{path}" (\r\n'
            f'  start "" "{path}" %*\r\n'
            f') else (\r\n'
            f'  echo 没找到 JarkViewer：{path}\r\n'
            f'  echo 请先安装，或在 config.json 里改 jarkviewer_path。\r\n'
            f'  pause\r\n'
            f')\r\n')
    try:
        with open(cmd, "w", encoding="gbk", newline="", errors="replace") as f:
            f.write(text)
    except OSError:
        return False
    return True

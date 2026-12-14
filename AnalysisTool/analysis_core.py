#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信导出数据分析 —— 核心解析 / 统计 / 过滤（纯 stdlib，不依赖 tkinter）。

数据来源（由微信导出器写入，本工具只读）：

    <导出目录>/
      export_report.json          导出汇总（可选）
      <会话名>/
        session.json              {"username","name","kind","count","days","first","last",...}
        days.js                   window.WX_DAYS = [{key,label,count,t0,t1}, ...]（可选）
        search.js                 14MB 搜索索引，本工具不读
        days/20260101.js          window.WX_DAY("20260101", [rec, ...]);
        media/images|videos|voices|emojis|files|avatars/...
      朋友圈/
        moments.json              朋友圈、点赞、评论（可选）
        index.html                旧版朋友圈页面

一条聊天记录 rec 的字段：

    t    发送时间（unix 秒）
    s    1 = 我发的，0 = 对方
    dk   日期键 YYYYMMDD
    h    渲染好的消息 HTML（里面用 media/… 相对路径引用导出的媒体）
    x    小写搜索文本（发送者 + 正文 + 时间 …）
    k    原始类型：text/image/voice/video/sticker/app/location/card/system/
         revoked/voip/mail/file/other
    o    原始明细（**新导出才有**）：
         lid/sid/lt/ss/ts/snd/usr/text/tr/dur/md5/img/vid/voice/stk/sz/
         miss/thumb/live/ref/fwd

“本机没有”的真实语义
----------------------
导出器只有在磁盘上真的找到媒体文件时才写 img/vid/voice/stk 和 sz，否则写 miss
（或什么都不写，只在 HTML 里留一句“电脑上没有这张图的缓存”）。所以：

    已导出     文件路径存在，且本机现在确实有该文件
    仅缩略图   只有 _t 缩略图（原图没同步到这台电脑）
    本机没有   导出器/HTML 明确说没有，或路径在磁盘上已经找不到

旧版导出的 graceful degradation：没有 o 字段时，状态全部按 h 里的 HTML 特征推断
（<img class="pic">、data-src="media/voices/…"、data-dur="6.5"、“只有缩略图”等），
没有实况信息的导出会在界面上明确说明“这个导出没有实况信息（旧版导出）”。
"""

from __future__ import annotations

import csv
import datetime as _dt
import html as _html
import json
import os
import re
import unicodedata
import urllib.parse

# ---------------------------------------------------------------------------
# 类别
# ---------------------------------------------------------------------------

# 固定顺序，界面和 CSV 都按这个顺序输出
CATEGORY_ORDER = [
    "text", "image", "voice", "video", "sticker", "app", "fwd",
    "location", "card", "system", "revoked", "other",
]

CATEGORY_LABELS = {
    "text": "文本",
    "image": "图片",
    "voice": "语音",
    "video": "视频",
    "sticker": "表情包",
    "app": "链接与文件",
    "fwd": "转发聊天记录",
    "location": "位置",
    "card": "名片",
    "system": "系统消息",
    "revoked": "撤回",
    "other": "其他",
}

# 原始 k → 类别（fwd 会按 o.fwd / HTML 再纠正一次）
KIND_TO_CATEGORY = {
    "text": "text",
    "image": "image",
    "voice": "voice",
    "video": "video",
    "sticker": "sticker",
    "app": "app",
    "file": "app",
    "location": "location",
    "card": "card",
    "system": "system",
    "revoked": "revoked",
    "voip": "other",
    "mail": "other",
    "other": "other",
}

# 这些类别本身就应该带媒体文件（用于“有没有媒体”的判定与说明文案）
MEDIA_CATEGORIES = ("image", "voice", "video", "sticker")

STATUS_EXPORTED = "已导出"
STATUS_THUMB = "仅缩略图"
STATUS_MISSING = "本机没有"
STATUS_NONE = ""          # 没有媒体（文本/链接/位置…）

LIVE_LABELS = {
    "ios": "iOS",
    "android": "安卓",
    "unknown": "平台未知",
}

WEEKDAY_LABELS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def read_text(path):
    """读文本文件（容忍 BOM / 少量坏字节，绝不抛异常）。"""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


def to_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def fmt_num(n):
    try:
        return "{:,}".format(int(n))
    except (TypeError, ValueError):
        return "0"


def fmt_bytes(n):
    n = to_float(n, 0.0)
    if n <= 0:
        return ""
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    if n < 1024 * 1024 * 1024:
        return "%.1f MB" % (n / 1024.0 / 1024.0)
    return "%.2f GB" % (n / 1024.0 / 1024.0 / 1024.0)


def fmt_dur(seconds):
    """时长文本：语音/视频统一显示成 7.9″ 这种（搜索就是对这个文本做子串匹配）。"""
    s = to_float(seconds, 0.0)
    if s <= 0:
        return ""
    if abs(s - round(s)) < 0.05:
        return "%d\u2033" % int(round(s))
    return "%.1f\u2033" % s


def fmt_total_dur(seconds):
    """合计时长：12:34 / 1:02:03。"""
    s = int(round(to_float(seconds, 0.0)))
    if s <= 0:
        return ""
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return "%d:%02d:%02d" % (h, m, sec)
    return "%d:%02d" % (m, sec)


def pad(n):
    return "%02d" % to_int(n)


def fmt_datetime(ts, seconds=True):
    ts = to_int(ts)
    if ts <= 0:
        return ""
    try:
        d = _dt.datetime.fromtimestamp(ts)
    except (OverflowError, OSError, ValueError):
        return ""
    text = "%04d-%s-%s %s:%s" % (d.year, pad(d.month), pad(d.day), pad(d.hour), pad(d.minute))
    return text + (":" + pad(d.second) if seconds else "")


def fmt_date(ts):
    ts = to_int(ts)
    if ts <= 0:
        return ""
    try:
        d = _dt.datetime.fromtimestamp(ts)
    except (OverflowError, OSError, ValueError):
        return ""
    return "%04d-%s-%s" % (d.year, pad(d.month), pad(d.day))


def fmt_day_label(key):
    """YYYYMMDD → YYYY-MM-DD"""
    key = str(key or "")
    if len(key) == 8:
        return key[:4] + "-" + key[4:6] + "-" + key[6:]
    return key


def fmt_span(first, last):
    a, b = fmt_date(first), fmt_date(last)
    if not a and not b:
        return ""
    if a == b:
        return a
    return (a or "?") + " ~ " + (b or "?")


def daykey_of(ts):
    ts = to_int(ts)
    if ts <= 0:
        return ""
    try:
        return _dt.datetime.fromtimestamp(ts).strftime("%Y%m%d")
    except (OverflowError, OSError, ValueError):
        return ""


def normalize_daykey(text):
    """把 2026-01-02 / 2026/1/2 / 20260102 统一成 8 位日期键；无效返回 ""。"""
    digits = re.sub(r"\D", "", str(text or ""))
    if len(digits) == 8:
        return digits
    return ""


def clip(text, limit=120):
    text = str(text or "").replace("\u2005", " ").replace("\u200b", "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def decode_entities(text):
    return _html.unescape(str(text or ""))


def display_width(text):
    """用于终端/自检表格对齐：中文按 2 列算。"""
    width = 0
    for ch in str(text):
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_display(text, width, align="left"):
    text = str(text)
    gap = max(0, width - display_width(text))
    return text + " " * gap if align == "left" else " " * gap + text


# ---------------------------------------------------------------------------
# 导出文件解析：window.WX_DAY("20250921", [ ... ]);
# ---------------------------------------------------------------------------

_WXDAY_RE = re.compile(r"""window\.WX_DAY\(\s*(["'])(.*?)\1\s*,\s*""", re.S)


def json_array_at(text, start=0):
    """从 start 之后第一个 "[" 起，按 JSON 规则取出数组（不用 eval）。"""
    idx = text.find("[", start)
    if idx < 0:
        raise ValueError("找不到 JSON 数组")
    decoder = json.JSONDecoder()
    try:
        value, _end = decoder.raw_decode(text, idx)
    except Exception as exc:  # 坏文件
        raise ValueError("JSON 解析失败：%s" % exc)
    if not isinstance(value, list):
        raise ValueError("不是数组")
    return value


def extract_array_after(text, marker):
    idx = text.find(marker)
    if idx < 0:
        return None
    try:
        return json_array_at(text, idx + len(marker))
    except ValueError:
        return None


def extract_wx_day(text, expected_key=""):
    """返回 (daykey, records)；找不到返回 None。"""
    for match in _WXDAY_RE.finditer(text):
        key = match.group(2)
        if expected_key and key != expected_key:
            continue
        try:
            return key, json_array_at(text, match.end())
        except ValueError:
            return key, []
    return None


def extract_wx_data(text):
    """旧版单文件 / 每天一个 HTML：window.WX_DATA = [ ... ];"""
    return extract_array_after(text, "window.WX_DATA")


# ---------------------------------------------------------------------------
# HTML → 文本 / 媒体路径 推断
# ---------------------------------------------------------------------------

RE_SCRIPT = re.compile(r"<script\b[^>]*>.*?</script>", re.S | re.I)
RE_STYLE = re.compile(r"<style\b[^>]*>.*?</style>", re.S | re.I)
RE_MT = re.compile(r'<div class="mt">.*?</div>', re.S)
RE_ST = re.compile(r'<span class="st">.*?</span>', re.S)
RE_TAG = re.compile(r"<[^>]+>")
RE_WHO = re.compile(r'<div class="who">(.*?)</div>', re.S)
RE_BUBBLE = re.compile(r'<div class="bubble">(.*?)</div>', re.S)
RE_HREF = re.compile(r"""<a\b[^>]*\bhref="([^"]*)"[^>]*>""", re.S | re.I)
RE_IMG_TAG = re.compile(r"<img\b[^>]*>", re.S | re.I)
RE_VIDEO_TAG = re.compile(r"<video\b[^>]*>", re.S | re.I)
RE_A_TAG = re.compile(r"<a\b[^>]*>", re.S | re.I)
RE_ATTR_SRC = re.compile(r'\bsrc="([^"]*)"')
RE_ATTR_HREF = re.compile(r'\bhref="([^"]*)"')
RE_ATTR_DATA_FULL = re.compile(r'\bdata-full="([^"]*)"')
RE_ATTR_DATA_SRC = re.compile(r'\bdata-src="([^"]*)"')
RE_ATTR_CLASS = re.compile(r'\bclass="([^"]*)"')
RE_VOICE_BOX = re.compile(r'<div class="voice"([^>]*)>')
RE_DATA_DUR = re.compile(r'\bdata-dur="([0-9.]+)"')
RE_SECONDS = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*\u2033")
RE_FWD_JSON = re.compile(
    r'<script[^>]*class="fwd-json"[^>]*>(.*?)</script>', re.S)
RE_FWD_TITLE = re.compile(r'<div class="fwd-t">(.*?)</div>', re.S)
RE_FWD_MORE = re.compile(r'<div class="fwd-more">(.*?)</div>', re.S)
RE_TRANSCRIPT = re.compile(r'<div class="tr">(.*?)</div>', re.S)
RE_ORIG = re.compile(r'<div class="sys orig">(.*?)</div>', re.S)


def html_to_text(fragment):
    """把消息 HTML 变成一行可见文本（去掉脚本、时间戳、标签）。"""
    text = RE_SCRIPT.sub(" ", str(fragment or ""))
    text = RE_STYLE.sub(" ", text)
    text = RE_MT.sub(" ", text)
    text = RE_TAG.sub(" ", text)
    text = decode_entities(text)
    text = text.replace("\u2005", " ").replace("\u200b", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _tag_with_class(fragment, tag_re, class_name):
    """在 fragment 里找第一个 class 含 class_name 的标签。"""
    for tag in tag_re.finditer(str(fragment or "")):
        found = RE_ATTR_CLASS.search(tag.group(0))
        if found and class_name in found.group(1).split():
            return tag.group(0)
    return ""


def _tag_value(tag, attr_re):
    found = attr_re.search(tag or "")
    return found.group(1) if found else ""


def media_abs_path(folder, rel):
    """相对媒体路径 → 本机绝对路径；外链 / data URI 返回 ""。"""
    rel = str(rel or "").strip()
    if not rel:
        return ""
    lowered = rel.lower()
    if lowered.startswith(("http://", "https://", "data:", "javascript:", "mailto:", "#")):
        return ""
    rel = urllib.parse.unquote(rel.split("#")[0].split("?")[0])
    rel = rel.replace("\\", "/")
    return os.path.normpath(os.path.join(folder, rel.replace("/", os.sep)))


def file_size(path, cache=None):
    """返回文件字节数；不存在返回 -1（结果缓存，避免重复 stat）。"""
    if not path:
        return -1
    if cache is not None and path in cache:
        return cache[path]
    try:
        size = os.path.getsize(path) if os.path.isfile(path) else -1
    except OSError:
        size = -1
    if cache is not None:
        cache[path] = size
    return size


# ---------------------------------------------------------------------------
# 一条记录 → Message
# ---------------------------------------------------------------------------

class Message(object):
    """一条聊天消息（精简过的：不保留 HTML，省内存）。"""

    __slots__ = (
        "t", "dk", "sent", "who", "kind", "cat", "summary", "status",
        "size", "dur", "rel", "live", "live_dur", "fwd_n", "fwd_media",
        "fwd_size", "search", "chat", "folder", "page", "fragment", "username",
    )

    def __init__(self, **kwargs):
        for name in self.__slots__:
            setattr(self, name, kwargs.get(name))

    # -- 界面用的小工具 ---------------------------------------------------
    @property
    def dur_text(self):
        return fmt_dur(self.dur)

    @property
    def size_text(self):
        return fmt_bytes(self.size)

    @property
    def status_text(self):
        return self.status or "—"

    @property
    def cat_label(self):
        return CATEGORY_LABELS.get(self.cat, self.cat or "其他")

    @property
    def file_name(self):
        if not self.rel:
            return ""
        return os.path.basename(self.rel.replace("\\", "/"))

    def __repr__(self):
        return "<Message %s %s %s>" % (fmt_datetime(self.t), self.cat, self.summary[:20])


def message_abs_path(message):
    """一条消息的媒体文件在本机的绝对路径（没有媒体 / 外链 → ""）。"""
    if message is None or not getattr(message, "rel", ""):
        return ""
    folder = getattr(message, "folder", "") or ""
    return media_abs_path(folder, message.rel) if folder else ""


def _summary_for(cat, h, o, extra):
    """内容摘要：优先 o.text / o.tr（新导出），否则从 HTML 里抠文字。"""
    text = str(o.get("text") or "").strip()
    if text:
        return clip(text, 160)

    transcript = str(o.get("tr") or "").strip()
    if transcript and cat == "voice":
        return clip("语音 %s：%s" % (fmt_dur(extra["dur"]) or "", transcript), 160)

    if cat == "image":
        note = "图片"
        if extra["live"]:
            note += "（实况 %s）" % LIVE_LABELS.get(extra["live"], extra["live"])
        if extra["status"] == STATUS_THUMB:
            note += "（仅缩略图）"
        return note
    if cat == "voice":
        dur = fmt_dur(extra["dur"])
        return ("语音 " + dur) if dur else "语音"
    if cat == "video":
        dur = fmt_dur(extra["dur"])
        return ("视频 " + dur) if dur else "视频"
    if cat == "sticker":
        return "表情包"
    if cat == "fwd":
        title = extra.get("fwd_title") or "转发的聊天记录"
        if extra["fwd_n"]:
            return clip("%s（共 %d 条）" % (title, extra["fwd_n"]), 160)
        return clip(title, 160)

    text = html_to_text(h)
    if cat == "system" or cat == "revoked":
        orig = RE_ORIG.search(h or "")
        if orig:
            text = text + " 原消息：" + html_to_text(orig.group(1))
    if not text:
        text = extra.get("fallback") or ""
    prefix = ""
    if cat == "app":
        prefix = "[文件] " if extra["status"] == STATUS_EXPORTED else "[链接] "
    elif cat == "location":
        prefix = ""
    elif cat == "card":
        prefix = ""
    elif cat == "other":
        prefix = "[%s] " % (extra.get("kind_label") or "其他")
    return clip(prefix + text, 160)


def record_to_message(rec, folder, session_name, size_cache=None):
    """把 days/*.js 里的一条记录解析成 Message（任何字段缺失都不抛异常）。"""
    t = to_int(rec.get("t"))
    dk = str(rec.get("dk") or "") or daykey_of(t)
    sent = to_int(rec.get("s")) == 1
    kind = str(rec.get("k") or "other").strip().lower()
    raw_h = rec.get("h")
    h = raw_h if isinstance(raw_h, str) else ""
    raw_o = rec.get("o")
    o = raw_o if isinstance(raw_o, dict) else {}

    # ---- 类别 ----------------------------------------------------------
    cat = KIND_TO_CATEGORY.get(kind, "other")
    if o.get("fwd") or 'class="fwd"' in h:
        cat = "fwd"

    # ---- 发送者 --------------------------------------------------------
    if sent:
        who = "我"
    else:
        who = clip(o.get("snd") or "", 40)
        if not who:
            found = RE_WHO.search(h)
            if found:
                who = clip(html_to_text(found.group(1)), 40)
        if not who:
            who = session_name or "对方"
    if cat in ("system", "revoked"):
        who = "系统"   # 系统提示/撤回提示不算“某个人发的”，也不进发送者排行

    # ---- 媒体 / 状态 / 时长 / 大小 --------------------------------------
    status = STATUS_NONE
    rel = ""
    size = 0
    dur = 0.0
    live = ""
    live_dur = 0.0
    fwd_n = 0
    fwd_media = 0
    fwd_size = 0
    fwd_title = ""
    fallback_label = ""
    o_size = to_int(o.get("sz"))
    miss = str(o.get("miss") or "").lower()
    thumb_flag = bool(o.get("thumb"))

    if cat == "image":
        rel = str(o.get("img") or "")
        if not rel:
            # 旧导出：<img class="pic" src="media/images/….jpg">
            tag = _tag_with_class(h, RE_IMG_TAG, "pic")
            if tag:
                rel = _tag_value(tag, RE_ATTR_DATA_FULL) or _tag_value(tag, RE_ATTR_SRC)
        if not rel and "只有缩略图" in h:
            for a_tag in RE_A_TAG.finditer(h):
                href = _tag_value(a_tag.group(0), RE_ATTR_HREF)
                if href and "media/" in href:
                    rel = href
                    break
        thumb_only = thumb_flag or ("只有缩略图" in h)
        if rel:
            status = STATUS_THUMB if thumb_only else STATUS_EXPORTED
        else:
            status = STATUS_MISSING
        live_info = o.get("live") if isinstance(o.get("live"), dict) else None
        if live_info:
            plat = str(live_info.get("plat") or "").strip().lower()
            if "ios" in plat:
                live = "ios"
            elif "android" in plat:
                live = "android"
            else:
                live = "unknown"
            live_dur = to_float(live_info.get("dur")) / 1000.0

    elif cat == "voice":
        rel = str(o.get("voice") or "")
        if not rel:
            box = RE_VOICE_BOX.search(h)
            if box:
                rel = _tag_value(box.group(1), RE_ATTR_DATA_SRC)
        dur = to_float(o.get("dur")) / 1000.0
        if dur <= 0:
            found = RE_DATA_DUR.search(h)
            if found:
                dur = to_float(found.group(1))
        if rel:
            status = STATUS_EXPORTED
        elif miss == "voice" or "本地没有这段语音" in h:
            status = STATUS_MISSING
        else:
            status = STATUS_MISSING       # 语音条没有 data-src 就是没音频
        if not o.get("tr"):
            found = RE_TRANSCRIPT.search(h)
            if found:
                tr_text = clip(html_to_text(found.group(1)), 400)
                if tr_text:
                    o = dict(o)
                    o["tr"] = tr_text

    elif cat == "video":
        rel = str(o.get("vid") or "")
        if not rel:
            tag = _tag_with_class(h, RE_VIDEO_TAG, "video")
            if tag:
                rel = _tag_value(tag, RE_ATTR_SRC)
        dur = to_float(o.get("dur")) / 1000.0
        if dur <= 0:
            # 缺媒体时渲染成 “[视频] 40″” / 有媒体时 “视频 40″”
            found = RE_SECONDS.search(html_to_text(h))
            if found:
                dur = to_float(found.group(1))
        if rel:
            status = STATUS_EXPORTED
        elif miss == "video" or "[视频]" in h:
            status = STATUS_MISSING
        else:
            status = STATUS_MISSING

    elif cat == "sticker":
        rel = str(o.get("stk") or "")
        if not rel:
            tag = _tag_with_class(h, RE_IMG_TAG, "sticker-img")
            if tag:
                rel = _tag_value(tag, RE_ATTR_DATA_FULL) or _tag_value(tag, RE_ATTR_SRC)
        if rel:
            status = STATUS_EXPORTED
        else:
            status = STATUS_MISSING if (miss == "sticker" or "sticker-missing" in h) else STATUS_NONE
        fb = re.search(r'<span class="sticker-fallback">(.*?)</span>', h, re.S)
        if fb:
            fallback_label = html_to_text(fb.group(1))

    elif cat == "app":
        # 本地文件附件：<a class="dl" href="media/files/…">
        rel = str(o.get("file") or "")
        if not rel:
            for a_tag in RE_A_TAG.finditer(h):
                href = _tag_value(a_tag.group(0), RE_ATTR_HREF)
                if href and "media/files/" in href:
                    rel = href
                    break
        if not rel:
            for href in RE_HREF.findall(h):
                if "media/files/" in href:
                    rel = href
                    break
        if rel:
            status = STATUS_EXPORTED
        elif miss == "file":
            status = STATUS_MISSING

    elif cat == "fwd":
        fwd = o.get("fwd") if isinstance(o.get("fwd"), dict) else None
        if fwd:
            fwd_n = to_int(fwd.get("n")) or len(fwd.get("i") or [])
            fwd_title = str(fwd.get("t") or "")
            for item in fwd.get("i") or []:
                if not (isinstance(item, (list, tuple)) and item):
                    continue
                item_rel = str(item[0] or "")
                if not item_rel:
                    continue
                fwd_media += 1
                item_size = to_int(item[1]) if len(item) > 1 else 0
                if item_size > 0:
                    fwd_size += item_size
                else:
                    probe = file_size(media_abs_path(folder, item_rel), size_cache)
                    if probe > 0:
                        fwd_size += probe
        else:
            payload_tag = RE_FWD_JSON.search(h)
            if payload_tag:
                try:
                    payload = json.loads(decode_entities(payload_tag.group(1)))
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    fwd_title = str(payload.get("t") or "")
                    items = payload.get("l") or []
                    fwd_n = len(items) if isinstance(items, list) else 0
            if not fwd_title:
                found = RE_FWD_TITLE.search(h)
                if found:
                    fwd_title = html_to_text(found.group(1))
            if not fwd_n:
                found = RE_FWD_MORE.search(h)
                if found:
                    more = re.search(r"(\d+)", html_to_text(found.group(1)))
                    if more:
                        fwd_n = to_int(more.group(1))
            # 旧版导出的转发卡片里没有内嵌媒体清单 → 明细未知（不是“0 个”）
            fwd_media = -1
        size = fwd_size

    # ---- 路径 → 本机是否真的存在 ---------------------------------------
    if rel:
        abs_path = media_abs_path(folder, rel)
        disk = file_size(abs_path, size_cache) if abs_path else -1
        if disk >= 0:
            size = disk if not o_size else o_size
            if status == STATUS_NONE:
                status = STATUS_EXPORTED
        else:
            # 导出记录里有路径，但这台电脑上已经找不到该文件
            status = STATUS_MISSING
            size = 0
    elif o_size:
        size = o_size          # 没有路径但有大小（罕见），保留数量但不谎称已导出

    if cat != "fwd" and status == STATUS_NONE and cat in MEDIA_CATEGORIES:
        status = STATUS_MISSING

    # ---- 内容摘要 / 搜索文本 --------------------------------------------
    extra = {
        "dur": dur,
        "live": live,
        "status": status,
        "fwd_n": fwd_n,
        "fwd_title": fwd_title,
        "kind_label": kind,
    }
    summary = _summary_for(cat, h, o, extra)
    if not summary:
        summary = "(%s)" % (kind or "消息")

    search = str(rec.get("sx") or rec.get("x") or "")
    if search:
        search = search.lower()
    else:
        search = ("%s %s" % (who, summary)).lower()
    # 摘要里有、但 x 里没有的文字（少见）补进搜索串，保证关键词能搜到
    if summary and summary.lower() not in search:
        search = search + " " + summary.lower()

    return Message(
        t=t,
        dk=dk,
        sent=sent,
        who=who,
        kind=kind,
        cat=cat,
        summary=summary,
        status=status,
        size=to_int(size),
        dur=round(dur, 1),
        rel=str(rel or ""),
        live=live,
        live_dur=round(live_dur, 1),
        fwd_n=fwd_n,
        fwd_media=fwd_media,
        fwd_size=fwd_size,
        search=search,
        chat=session_name,
        folder=folder,
    )


# ---------------------------------------------------------------------------
# 导出目录扫描
# ---------------------------------------------------------------------------

# 这些目录里不会再有会话，走进去只会浪费时间
SKIP_DIR_NAMES = {
    "media", "days", "node_modules", "__pycache__", ".git", ".svn",
    "vendor", "backups", "cache", "logs", "lib", "tests", "css", "js",
}

MOMENTS_DIR_NAME = "朋友圈"


def _normkey(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _has_day_data(path):
    """目录里有没有真正的消息数据（days.js，或 days/ 下至少一个 js）。"""
    if os.path.isfile(os.path.join(path, "days.js")):
        return True
    days_dir = os.path.join(path, "days")
    try:
        return os.path.isdir(days_dir) and any(
            name.lower().endswith(".js") for name in os.listdir(days_dir))
    except OSError:
        return False


def _looks_like_chat_dir(path):
    """会话目录：有 session.json，或是旧版那种只有 days.js / days/ 的目录。"""
    if os.path.isfile(os.path.join(path, "session.json")):
        return True
    return _has_day_data(path)


def _moments_json(path):
    candidate = os.path.join(path, "moments.json")
    return candidate if os.path.isfile(candidate) else None


def discovers_export_dir(path):
    """一个目录是否像导出目录（供拖放时快速判断，不递归）。"""
    if not os.path.isdir(path):
        return False
    if _moments_json(path) or _looks_like_chat_dir(path):
        return True
    if os.path.isfile(os.path.join(path, "export_report.json")):
        return True
    try:
        with os.scandir(path) as entries:
            return any(entry.name.startswith(MOMENTS_DIR_NAME) and _moments_json(entry.path)
                       for entry in entries)
    except OSError:
        return False


def discover_exports(path, max_depth=4):
    """扫描一个目录，返回 (chat_dirs, moments_json_paths)。

    - 目录里有 session.json → 会话目录；
    - 目录里有 moments.json → 朋友圈数据，兼容旧目录和带日期范围的新目录。
    """
    base = os.path.abspath(path)
    chats = []
    moments = []
    seen = set()

    def add_chat(directory, key=None):
        key = key or _normkey(directory)
        if key in seen:
            return
        seen.add(key)
        chats.append(directory)

    def add_moments(json_path):
        key = "m:" + _normkey(json_path)
        if key in seen:
            return
        seen.add(key)
        moments.append(json_path)

    if not os.path.isdir(base):
        return chats, moments

    # 用户直接拖进来一个会话目录 / 朋友圈目录
    if json_path := _moments_json(base):
        add_moments(json_path)
    elif _looks_like_chat_dir(base):
        add_chat(base)

    def walk(directory, depth):
        if depth > max_depth:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            name = entry.name
            if name in SKIP_DIR_NAMES or name.startswith("."):
                continue
            child = entry.path
            if json_path := _moments_json(child):
                add_moments(json_path)
                continue
            if _looks_like_chat_dir(child):
                add_chat(child)
                continue          # 会话目录内部不用再找
            walk(child, depth + 1)

    walk(base, 0)
    return chats, moments


class ChatSource(object):
    """一个会话目录（session.json + days/*.js）。"""

    def __init__(self, folder, session=None):
        self.folder = os.path.abspath(folder)
        self.session = session if isinstance(session, dict) else {}
        self.name = str(self.session.get("name") or os.path.basename(self.folder) or "未命名会话")
        self.username = str(self.session.get("username") or "")
        self.kind = str(self.session.get("kind") or "")
        self.meta_count = to_int(self.session.get("count"))
        self.meta_days = to_int(self.session.get("days"))
        self.format = str(self.session.get("format") or "").lower()
        self.days_meta = [
            d for d in (self.session.get("days_meta") or []) if isinstance(d, dict) and d.get("key")
        ]
        self.selected = True
        self.loaded = False
        self.loading = False
        self.error = ""
        self.bad_files = 0
        self.bad_records = 0
        self.parsed_files = 0
        self.has_raw_extra = False
        self.messages = []
        self._summary = None

    # -- 目录/文件层面 ----------------------------------------------------
    @property
    def is_group(self):
        return self.kind == "群聊" or self.session.get("group") or self.username.endswith("@chatroom")

    @property
    def days_dir(self):
        return os.path.join(self.folder, "days")

    def _plan(self):
        """要读哪些文件：[(绝对路径, 日期键, "js"/"html")]"""
        plan = []
        fmt = self.format
        has_days_dir = os.path.isdir(self.days_dir)
        if fmt != "single" and (has_days_dir or fmt == "daily"):
            meta_list = self.days_meta
            if not meta_list and fmt == "daily":
                meta_list = []
            for item in meta_list:
                key = str(item.get("key") or "")
                if not key:
                    continue
                if fmt == "daily" and item.get("file"):
                    plan.append((os.path.join(self.folder, str(item["file"])), key, "html"))
                else:
                    plan.append((os.path.join(self.days_dir, key + ".js"), key, "js"))
            if not plan and has_days_dir:
                try:
                    names = sorted(os.listdir(self.days_dir))
                except OSError:
                    names = []
                for name in names:
                    if not name.lower().endswith(".js"):
                        continue
                    plan.append((os.path.join(self.days_dir, name), name[:-3], "js"))
            # days.js 兜底（session.json 没有 days_meta 时）
            if not plan:
                days_js = os.path.join(self.folder, "days.js")
                if os.path.isfile(days_js):
                    try:
                        entries = extract_array_after(read_text(days_js), "window.WX_DAYS") or []
                    except (OSError, ValueError):
                        entries = []
                    for item in entries:
                        if isinstance(item, dict) and item.get("key"):
                            plan.append((os.path.join(self.days_dir, str(item["key"]) + ".js"),
                                         str(item["key"]), "js"))
        else:
            plan.append((os.path.join(self.folder, "index.html"), "", "html"))
        return plan

    # -- 读取全部消息 -----------------------------------------------------
    def load(self, progress=None, should_stop=None):
        """解析全部消息（按日期文件顺序，最后按时间排序）。"""
        if self.loaded:
            return self.messages
        plan = self._plan()
        messages = []
        size_cache = {}
        self.bad_files = 0
        self.bad_records = 0
        self.parsed_files = 0
        total = max(1, len(plan))
        for index, (path, key, kind) in enumerate(plan):
            if should_stop is not None and should_stop():
                return self.messages
            try:
                text = read_text(path)
                if kind == "js":
                    parsed = extract_wx_day(text, key)
                    records = parsed[1] if parsed else (extract_wx_data(text) or [])
                else:
                    records = extract_wx_data(text) or []
                if records:
                    self.parsed_files += 1
                page = os.path.join(self.folder, "index.html") if kind == "js" else path
                for offset, rec in enumerate(records):
                    if not isinstance(rec, dict):
                        continue
                    try:
                        message = record_to_message(rec, self.folder, self.name, size_cache)
                    except Exception:
                        self.bad_records += 1   # 单条坏数据不影响整体，但要能被发现
                        continue
                    if message.t <= 0 and not message.summary:
                        continue
                    if isinstance(rec.get("o"), dict):
                        self.has_raw_extra = True
                    message.page = page
                    message.fragment = ("d%s-%d" % (key, offset) if kind == "js" else
                                        "s" + str(rec["sid"]) if rec.get("sid") else "i%d" % offset)
                    raw = rec.get("o") or {}
                    message.username = raw.get("usr", "") if isinstance(raw, dict) else ""
                    if not message.sent and not message.username and not self.is_group:
                        message.username = self.username
                    messages.append(message)
            except (OSError, ValueError):
                self.bad_files += 1
            if progress is not None:
                progress(index + 1, total, self.name)
        messages.sort(key=lambda m: (m.t, m.summary))
        self.messages = messages
        self.loaded = True
        self._summary = None
        return messages

    def load_meta_only(self):
        """不读明细时至少读一下 days.js，让每日条数可用。"""
        if self.days_meta:
            return
        path = os.path.join(self.folder, "days.js")
        if not os.path.isfile(path):
            return
        try:
            entries = extract_array_after(read_text(path), "window.WX_DAYS") or []
        except (OSError, ValueError):
            return
        self.days_meta = [d for d in entries if isinstance(d, dict) and d.get("key")]

    # -- 聚合 -------------------------------------------------------------
    def summary(self):
        if self._summary is None:
            self._summary = summarize_messages(self.messages, [self])
        return self._summary

    def match_ratio(self):
        """解析到的条数 / session.json 声明的条数（用来提示导出是否完整）。"""
        if not self.meta_count:
            return None
        return len(self.messages) / float(self.meta_count)


def load_session(folder):
    """读 session.json；坏了返回 (None, 错误说明)。"""
    path = os.path.join(folder, "session.json")
    if not os.path.isfile(path):
        return None, "没有 session.json"
    try:
        data = json.loads(read_text(path))
    except (OSError, ValueError) as exc:
        return None, "session.json 解析失败：%s" % exc
    if not isinstance(data, dict):
        return None, "session.json 不是对象"
    return data, ""


class MomentsSource(object):
    """一份 朋友圈/moments.json。"""

    def __init__(self, json_path):
        self.path = os.path.abspath(json_path)
        self.folder = os.path.dirname(self.path)
        self.name = os.path.basename(self.folder) or "朋友圈"
        self.selected = True
        self.loaded = False
        self.error = ""
        self.data = None

    @property
    def html_path(self):
        candidate = os.path.join(self.folder, "index.html")
        return candidate if os.path.isfile(candidate) else ""

    def load(self):
        if self.loaded:
            return self.data
        try:
            raw = read_text(self.path)
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            self.error = "moments.json 解析失败：%s" % exc
            self.loaded = True
            self.data = empty_moments()
            return self.data
        self.data = build_moments(data, self.folder)
        self.loaded = True
        return self.data


def empty_moments():
    return {
        "moments": [], "likes": [], "comments": [], "events": [],
        "people": [], "authors": [],
        "stats": {"moments": 0, "likes": 0, "comments": 0, "people": 0,
                  "authors": 0, "days": 0, "first": 0, "last": 0},
        "account": "", "generated_at": "", "count": 0,
    }


def build_moments(data, folder=""):
    """把 moments.json 摊平成互动事件并按 wxid 去重（与旧网页版算法一致）。"""
    result = empty_moments()
    if isinstance(data, list):
        moments = data
        account = ""
        generated_at = ""
    elif isinstance(data, dict):
        moments = data.get("moments") or []
        account = str(data.get("account") or "")
        generated_at = str(data.get("generated_at") or "")
    else:
        moments = []
        account = ""
        generated_at = ""

    seen_moments = set()
    normalized = []
    for item in moments:
        if not isinstance(item, dict):
            continue
        key = str(item.get("id") or item.get("tid") or
                  "%s|%s" % (item.get("username") or "", item.get("create_time") or ""))
        if key in seen_moments:
            continue
        seen_moments.add(key)
        display = str(item.get("display") or item.get("nickname") or
                      item.get("username") or "(未知)")
        normalized.append({
            "key": key,
            "id": str(item.get("id") or ""),
            "username": str(item.get("username") or ""),
            "display": display,
            "text": str(item.get("text") or ""),
            "time": to_int(item.get("create_time")),
            "deleted": bool(item.get("deleted")),
            "location": str(item.get("location") or ""),
            "content_type": to_int(item.get("content_type")),
            "likes": item.get("likes") or [],
            "comments": item.get("comments") or [],
            "folder": folder,
        })

    likes = []
    comments = []
    seen_events = set()

    def person_key(username, display):
        username = str(username or "").strip()
        return ("u:" + username) if username else ("n:" + str(display or "").strip())

    def user_display(entry):
        return str(entry.get("display") or entry.get("nickname") or
                   entry.get("username") or "(未知)")

    day_counts = {}
    for moment in normalized:
        day = daykey_of(moment["time"]) or "00000000"
        position = day_counts.get(day, 0)
        day_counts[day] = position + 1
        def destination(entry, kind, offset):
            return entry.get("_source") if not folder else (
                folder, "sns-%s-%d-%s%d" % (day, position, kind, offset))
        for offset, entry in enumerate(moment["likes"]):
            if not isinstance(entry, dict):
                continue
            display = user_display(entry)
            username = str(entry.get("username") or "")
            when = to_int(entry.get("time"))
            key = ("L", moment["key"], username or display, when)
            if key in seen_events:
                continue
            seen_events.add(key)
            likes.append({
                "target": destination(entry, "l", offset),
                "kind": "like", "time": when, "username": username, "display": display,
                "person_key": person_key(username, display), "moment": moment,
                "content": "", "ref": "", "deleted": bool(entry.get("deleted")),
            })
        for offset, entry in enumerate(moment["comments"]):
            if not isinstance(entry, dict):
                continue
            display = user_display(entry)
            username = str(entry.get("username") or "")
            when = to_int(entry.get("time"))
            content = str(entry.get("content") or "")
            key = ("C", moment["key"], username or display, when, content)
            if key in seen_events:
                continue
            seen_events.add(key)
            comments.append({
                "target": destination(entry, "c", offset),
                "kind": "comment", "time": when, "username": username, "display": display,
                "person_key": person_key(username, display), "moment": moment,
                "content": content,
                "ref": str(entry.get("ref_username") or entry.get("ref_nickname") or ""),
                "ref_username": str(entry.get("ref_username") or ""),
                "ref_display": str(entry.get("ref_display") or entry.get("ref_nickname") or ""),
                "ref_comment_id": str(entry.get("ref_comment_id") or ""),
                "comment_id": str(entry.get("comment_id") or ""),
                "deleted": bool(entry.get("deleted")),
            })

    likes.sort(key=lambda e: (e["time"], e["display"]))
    comments.sort(key=lambda e: (e["time"], e["display"]))

    people = {}
    for event in likes + comments:
        item = people.get(event["person_key"])
        if item is None:
            item = people[event["person_key"]] = {
                "key": event["person_key"], "display": event["display"],
                "username": event["username"], "likes": 0, "comments": 0,
                "first": 0, "last": 0,
            }
        if not item["display"] and event["display"]:
            item["display"] = event["display"]
        if event["time"]:
            if not item["first"] or event["time"] < item["first"]:
                item["first"] = event["time"]
            if event["time"] > item["last"]:
                item["last"] = event["time"]
        if event["kind"] == "like":
            item["likes"] += 1
        else:
            item["comments"] += 1
    people_list = sorted(people.values(), key=lambda p: (-(p["likes"] + p["comments"]), p["display"]))

    authors = {}
    for moment in normalized:
        key = moment["username"] or ("n:" + moment["display"])
        item = authors.get(key)
        if item is None:
            item = authors[key] = {"key": key, "display": moment["display"], "count": 0}
        item["count"] += 1
    authors_list = sorted(authors.values(), key=lambda a: (-a["count"], a["display"]))

    times = [m["time"] for m in normalized if m["time"]]
    days = len({daykey_of(t) for t in times})
    result.update({
        "moments": normalized,
        "likes": likes,
        "comments": comments,
        "events": sorted(likes + comments, key=lambda e: (e["time"], e["display"])),
        "people": people_list,
        "authors": authors_list,
        "account": account,
        "generated_at": generated_at,
        "count": len(normalized),
        "stats": {
            "moments": len(normalized),
            "likes": len(likes),
            "comments": len(comments),
            "people": len(people_list),
            "authors": len(authors_list),
            "days": days,
            "first": min(times) if times else 0,
            "last": max(times) if times else 0,
        },
    })
    return result


def filter_moments_events(events, person_key="", keyword=""):
    """朋友圈互动事件按人物 + 关键词筛选。

    ``keyword`` 会在「互动人 / 内容 / 动态正文 / 动态发布者 / 类型 / 时间」里做
    空格分词的 AND 匹配（任务列表和互动记录列表都要能搜）。
    """
    events = events or []
    tokens = [t for t in re.split(r"\s+", str(keyword or "").strip().lower()) if t]
    out = []
    for event in events:
        if person_key and event.get("person_key") != person_key:
            continue
        if tokens:
            moment = event.get("moment") or {}
            hay = " ".join([
                str(event.get("display") or ""),
                "点赞" if event.get("kind") == "like" else "评论",
                str(event.get("content") or ""),
                str(moment.get("text") or ""),
                str(moment.get("display") or ""),
                fmt_datetime(event.get("time")),
            ]).lower()
            if not all(token in hay for token in tokens):
                continue
        out.append(event)
    return out


def moment_event_rows(events, limit=0):
    """朋友圈互动列表显示用的行。"""
    rows = []
    for event in events or []:
        moment = event.get("moment") or {}
        rows.append({
            "target": event.get("target"),
            "time": fmt_datetime(event.get("time")),
            "ts": to_int(event.get("time")),
            "kind": "点赞" if event.get("kind") == "like" else "评论",
            "who": event.get("display") or "",
            "content": event.get("content") or "",
            "moment": moment.get("text") or ("动态 #%s" % (moment.get("key") or "")),
            "author": moment.get("display") or moment.get("nickname") or "",
            "deleted": bool(event.get("deleted")),
        })
        if limit and len(rows) >= limit:
            break
    return rows


# ---------------------------------------------------------------------------
# 发送者互动：消息间隔 / 间隔直方图 / 对话发起轮次
# ---------------------------------------------------------------------------

def sender_messages(messages, sender):
    """某个发送者的消息（按时间排序）。"""
    sender = str(sender or "")
    if not sender:
        return []
    return sorted([m for m in messages if (m.who or "") == sender],
                  key=lambda m: (m.t or 0, m.dk or ""))


def sender_interval_rows(messages, sender):
    """选中发送者后，每条消息和「上一条消息（任何人）」的间隔。

    返回 (rows, gaps, stats)；rows 里：
      time / ts / gap（秒，可能 None）/ gap_text / prev_time / prev_who /
      chat / summary / msg
    """
    target = sender_messages(messages, sender)
    target_ids = {id(m) for m in target}
    ordered = sorted(messages, key=lambda m: (m.t or 0, m.dk or ""))
    rows = []
    prev = None
    for message in ordered:
        if id(message) in target_ids:
            gap = None
            if prev is not None and prev.t and message.t:
                gap = max(0, int(message.t) - int(prev.t))
            rows.append({
                "msg": message,
                "time": fmt_datetime(message.t),
                "ts": to_int(message.t),
                "gap": gap,
                "gap_text": fmt_dur(gap) if gap is not None else "—",
                "prev_time": fmt_datetime(prev.t) if prev is not None and prev.t else "—",
                "prev_who": (prev.who if prev is not None else "") or "",
                "chat": message.chat or "",
                "summary": clip(message.summary, 120),
            })
        prev = message
    gaps = [row["gap"] for row in rows if row["gap"] is not None]
    stats = {
        "count": len(rows),
        "gaps": len(gaps),
        "avg": (sum(gaps) / float(len(gaps))) if gaps else 0.0,
        "median": _median(gaps),
        "min": min(gaps) if gaps else 0,
        "max": max(gaps) if gaps else 0,
    }
    return rows, gaps, stats


def _median(values):
    values = sorted(values or [])
    if not values:
        return 0
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def interval_histogram(gaps, bin_value=5, unit="分钟", max_buckets=60):
    """间隔频数分布直方图。bin_value 可自由输入，unit 支持 分钟 / 秒。"""
    try:
        bin_value = float(bin_value)
    except (TypeError, ValueError):
        bin_value = 5.0
    if bin_value <= 0:
        bin_value = 5.0
    unit = "秒" if str(unit or "").startswith("秒") else "分钟"
    width = bin_value * (60.0 if unit == "分钟" else 1.0)
    gaps = [int(g) for g in (gaps or []) if g is not None and g >= 0]
    total = len(gaps)
    rows = []
    if not total:
        return rows
    biggest = max(gaps)
    count = int(biggest / width) + 1
    count = max(1, min(int(max_buckets or 60), count))
    buckets = [0] * count
    overflow = 0
    for gap in gaps:
        index = int(gap / width)
        if index >= count:
            overflow += 1
        else:
            buckets[index] += 1

    def label_of(value):
        if abs(value - round(value)) < 1e-6:
            return "%d" % int(round(value))
        return "%.2f" % value

    maximum = max(buckets + [0])
    for index, hit in enumerate(buckets):
        start = index * width
        end = start + width
        if unit == "分钟":
            text = "%s ~ %s 分钟" % (label_of(start / 60.0), label_of(end / 60.0))
        else:
            text = "%s ~ %s 秒" % (label_of(start), label_of(end))
        rows.append({
            "label": text, "order": index, "count": hit,
            "share": (hit / float(total) * 100.0) if total else 0.0,
            "bar": _bar(hit, maximum, width=24),
        })
    if overflow:
        rows.append({
            "label": "≥ %s %s" % (label_of(count * width / (60.0 if unit == "分钟" else 1.0)),
                                  unit),
            "order": count,
            "count": overflow,
            "share": (overflow / float(total) * 100.0) if total else 0.0,
            "bar": _bar(overflow, maximum, width=24),
        })
    return rows


def conversation_sessions(messages, gap_value=5, unit="分钟"):
    """把消息按“间隔小于 m 的算同一段对话”切段。

    返回 (sessions, gap_seconds)。每段：start / end / count / initiator / chat /
    first_summary；第一段的发起者 = 该段第一条消息的发送者。
    """
    try:
        gap_value = float(gap_value)
    except (TypeError, ValueError):
        gap_value = 5.0
    if gap_value <= 0:
        gap_value = 5.0
    unit = "秒" if str(unit or "").startswith("秒") else "分钟"
    gap_seconds = gap_value * (60.0 if unit == "分钟" else 1.0)
    groups = {}
    for message in (messages or []):
        if not to_int(message.t):
            continue
        groups.setdefault(message.chat or "", []).append(message)
    sessions = []
    for chat_name in sorted(groups):
        ordered = sorted(groups[chat_name], key=lambda m: (m.t, m.dk or ""))
        current = None
        for message in ordered:
            when = to_int(message.t)
            if current is None or (when - current["end_ts"]) >= gap_seconds:
                current = {
                    "start_ts": when, "end_ts": when, "count": 1,
                    "initiator": message.who or "(未知)",
                    "ender": message.who or "(未知)",
                    "chat": chat_name or message.chat or "",
                    "first_summary": clip(message.summary, 100),
                    "last_summary": clip(message.summary, 100),
                }
                sessions.append(current)
            else:
                current["end_ts"] = when
                current["count"] += 1
                # 每段对话的**最后一条消息**的发送者 = 结束者
                current["ender"] = message.who or "(未知)"
                current["last_summary"] = clip(message.summary, 100)
    sessions.sort(key=lambda session: (session["start_ts"], session["chat"]))
    for session in sessions:
        session["start"] = fmt_datetime(session["start_ts"])
        session["end"] = fmt_datetime(session["end_ts"])
        session["duration"] = max(0, session["end_ts"] - session["start_ts"])
        session["duration_text"] = fmt_dur(session["duration"])
        tail = session["end"][11:] if len(session["end"]) > 11 else session["end"]
        session["span"] = "%s ~ %s" % (session["start"], tail)
    return sessions, gap_seconds


def _party_rows(sessions, key, gap_seconds=0):
    """按“发起者”或“结束者”统计次数 / 占比 / 平均每段消息数。"""
    total = len(sessions)
    buckets = {}
    for session in sessions:
        name = session.get(key) or "(未知)"
        item = buckets.get(name)
        if item is None:
            item = buckets[name] = {"name": name, "count": 0, "messages": 0}
        item["count"] += 1
        item["messages"] += session["count"]
    maximum = max([item["count"] for item in buckets.values()] or [1])
    rows = []
    for item in sorted(buckets.values(), key=lambda i: (-i["count"], i["name"])):
        rows.append({
            "name": item["name"], "count": item["count"],
            "share": (item["count"] / float(total) * 100.0) if total else 0.0,
            "messages": item["messages"],
            "avg": (item["messages"] / float(item["count"])) if item["count"] else 0.0,
            "bar": _bar(item["count"], maximum, width=18),
        })
    stats = {
        "sessions": total, "gap_seconds": gap_seconds,
        "avg_messages": (sum(s["count"] for s in sessions) / float(total)) if total else 0.0,
        "span": fmt_span(sessions[0]["start_ts"], sessions[-1]["end_ts"]) if sessions else "",
        "rows": rows,
        "sessions_detail": sessions,
    }
    return rows, stats


def initiator_rows(messages, gap_value=5, unit="分钟"):
    """统计对话发起者：发起次数 / 占比 / 平均每段消息数。"""
    sessions, gap_seconds = conversation_sessions(messages, gap_value, unit)
    return _party_rows(sessions, "initiator", gap_seconds)


def ender_rows(messages, gap_value=5, unit="分钟"):
    """统计对话结束者：每段对话最后一条消息的发送者。

    和 ``initiator_rows`` 结构完全一样，只是把“发起”换成“结束”。
    """
    sessions, gap_seconds = conversation_sessions(messages, gap_value, unit)
    return _party_rows(sessions, "ender", gap_seconds)


def session_detail_rows(sessions, party="initiator"):
    """每段对话的明细（表格用）：时间段 / 条数 / 发起者（或结束者）/ 消息内容。"""
    rows = []
    for session in sessions or []:
        is_init = str(party) != "ender"
        rows.append({
            "span": session.get("span") or "",
            "start": session.get("start") or "",
            "end": session.get("end") or "",
            "start_ts": session.get("start_ts") or 0,
            "count": session.get("count") or 0,
            "initiator": session.get("initiator") or "(未知)",
            "ender": session.get("ender") or "(未知)",
            "party": (session.get("initiator") if is_init else session.get("ender"))
                     or "(未知)",
            "summary": (session.get("first_summary") if is_init
                        else session.get("last_summary")) or "",
            "chat": session.get("chat") or "",
        })
    return rows


def merge_moments(datasets):
    """合并多份朋友圈导出，保留同一条动态在不同副本中的互动。"""
    datasets = [d for d in (datasets or []) if d]
    if not datasets:
        return empty_moments()
    if len(datasets) == 1:
        return datasets[0]
    moments = {}
    interactions = {}
    for data in datasets:
        positions = {}
        for event in data.get("events", ()):
            identity = event["username"] or event["display"]
            positions[(event["moment"]["key"], event["kind"], identity, event["time"],
                       event["content"])] = event.get("target")
        for moment in data.get("moments") or []:
            key = moment["key"]
            current = moments.setdefault(key, dict(moment, id=key, create_time=moment["time"],
                                                   likes=[], comments=[]))
            current["deleted"] = current["deleted"] and moment["deleted"]
            for kind in ("likes", "comments"):
                entries = interactions.setdefault((key, kind), {})
                for entry in moment.get(kind) or []:
                    if not isinstance(entry, dict):
                        continue
                    identity = entry.get("username") or entry.get("display") or entry.get("nickname")
                    event_key = (identity, to_int(entry.get("time")), entry.get("content") or "")
                    if event_key not in entries:
                        copy = entries[event_key] = dict(entry)
                        copy["_source"] = positions.get((key, "like" if kind == "likes" else "comment",
                                                         *event_key))
                        current[kind].append(copy)
                        continue
                    old = entries[event_key]
                    for field, value in entry.items():
                        if value and old.get(field) in (None, "", [], 0, "0"):
                            old[field] = value
                    old["deleted"] = bool(old.get("deleted") and entry.get("deleted"))
    return build_moments({"moments": list(moments.values()),
                          "account": datasets[0].get("account") or ""})


def contact_activity(chats, data):
    """Index observed actions by sender; only resolve a name to an unambiguous account."""
    aliases = {}
    people = {}
    history = {}

    def register(user, name):
        if user and name:
            aliases.setdefault(name, set()).add(user)

    for chat in chats:
        if not chat.is_group:
            register(chat.username, chat.name)
        for msg in chat.messages:
            register(msg.username, msg.who)
    for e in data["comments"]:
        register(e["ref_username"], e["ref_display"])
    for item in data["moments"] + data["people"]:
        register(item["username"], item["display"])

    def person(user, name):
        matches = aliases.get(name, ())
        if not user and len(matches) == 1:
            user = next(iter(matches))
        key = "u:" + user if user else "n:" + name
        if key not in people:
            people[key] = dict(key=key, name=name or user, username=user, chat=0, moments=0)
            history[key] = []
        return people[key]

    def append(user, name, counter, ts, kind, source, detail):
        row = person(user or "", name or "(未知)")
        row[counter] += 1
        history[row["key"]].append(dict(ts=ts, kind=kind, source=source, detail=detail))

    for chat in chats:
        if not chat.is_group:
            person(chat.username, chat.name)
        for msg in chat.messages:
            if msg.who != "系统":
                append(msg.username, msg.who, "chat", msg.t, msg.cat_label, chat.name, msg.summary)
    for post in data["moments"]:
        append(post["username"], post["display"], "moments", post["time"],
               "发布朋友圈", post["display"], post["text"])
    for e in data["events"]:
        if e.get("ref_username") or e.get("ref_display"):
            person(e.get("ref_username"), e.get("ref_display"))
        post = e["moment"]
        append(e["username"], e["display"], "moments", e["time"],
               "点赞" if e["kind"] == "like" else "评论", post["display"], e["content"] or post["text"])
    for rows in history.values():
        rows.sort(key=lambda row: row["ts"], reverse=True)
    return list(people.values()), history


def moment_relationships(data):
    """按直接点赞、评论和回复汇总可观察到的双向关系。"""
    people = {}
    friends = {}
    names = {}

    def register(username, display):
        username = str(username or "").strip()
        display = str(display or "").strip()
        if not username and display in ("", "(未知)"):
            return ""
        key = "u:" + username if username else "n:" + display
        person = people.setdefault(key, {"key": key, "username": username,
                                         "display": display or username})
        if display and display != username:
            if person["display"] == username:
                person["display"] = display
            if username:
                names.setdefault(display, set()).add(key)
        return key

    moments = data.get("moments") or []
    events = data.get("events") or []
    for moment in moments:
        register(moment.get("username"), moment.get("display"))
    for event in events:
        register(event.get("username"), event.get("display"))
        if event.get("ref_username"):
            register(event["ref_username"], event.get("ref_display"))

    def resolve(username, display):
        if not username:
            choices = names.get(display, ())
            if len(choices) == 1:
                return next(iter(choices))
        return register(username, display)

    comment_authors = {}
    for event in events:
        cid = event.get("comment_id")
        if cid and cid != "0":
            comment_authors[(event["moment"]["key"], cid)] = (
                event.get("username"), event.get("display"))

    edges = {}

    def connect(actor, target, field, event):
        if actor and target and actor != target:
            edge = edges.setdefault(tuple(sorted((actor, target))),
                                    {"likes": 0, "comments": 0, "replies": 0, "last": 0})
            edge[field] += 1
            when = event.get("time") or 0
            if when >= edge["last"]:
                edge["last"] = when
                edge["target"] = event.get("target")

    for event in events:
        moment = event["moment"]
        actor = resolve(event.get("username"), event.get("display"))
        author = resolve(moment.get("username"), moment.get("display"))
        connect(actor, author, "likes" if event["kind"] == "like" else "comments", event)
        if event["kind"] == "comment":
            reply_user, reply_name = comment_authors.get(
                (moment["key"], event.get("ref_comment_id")), ("", ""))
            target = resolve(event.get("ref_username") or reply_user,
                             event.get("ref_display") or reply_name)
            connect(actor, target, "replies", event)

    for (a, b), edge in edges.items():
        friends.setdefault(a, []).append(dict(people[b], **edge))
        friends.setdefault(b, []).append(dict(people[a], **edge))
    rows = []
    for key, person in people.items():
        if not person["username"] and len(names.get(person["display"], ())) == 1:
            continue  # 没有 wxid 的旧记录已归入唯一的同名账号
        rows.append(dict(person, friend_count=len(friends.get(key, ()))))
    return rows, friends


# ---------------------------------------------------------------------------
# 导出目录 → 数据源
# ---------------------------------------------------------------------------

class ExportRoot(object):
    """用户添加的一个导出文件夹。"""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.name = os.path.basename(self.path.rstrip("\\/")) or self.path
        self.chats = []
        self.moments_sources = []
        self.errors = []
        self.warnings = []
        self.report = None

    def scan(self):
        """扫描目录，收集会话与朋友圈；坏目录只记 errors，不抛异常。"""
        chat_dirs, moments_paths = discover_exports(self.path)
        for folder in chat_dirs:
            session, error = load_session(folder)
            if error:
                if not _has_day_data(folder):
                    # session.json 坏了、又没有日文件 → 真的没法分析，记下来跳过
                    self.errors.append("%s：%s" % (os.path.basename(folder), error))
                    continue
                # 旧版导出没有 session.json，但 days.js / days/ 还在 → 照样能分析
                session = {"name": os.path.basename(folder) or folder, "format": ""}
                self.warnings.append(
                    "%s：%s，按旧版目录解析" % (os.path.basename(folder), error))
            try:
                chat = ChatSource(folder, session)
                chat.load_meta_only()
            except Exception as exc:                       # 极端情况也不崩
                self.errors.append("%s：%s" % (os.path.basename(folder), exc))
                continue
            self.chats.append(chat)
        for json_path in moments_paths:
            try:
                self.moments_sources.append(MomentsSource(json_path))
            except Exception as exc:
                self.errors.append("朋友圈：%s" % exc)

        report_path = os.path.join(self.path, "export_report.json")
        if os.path.isfile(report_path):
            try:
                self.report = json.loads(read_text(report_path))
            except (OSError, ValueError):
                self.report = None

        self.chats.sort(key=lambda c: c.name)
        return self

    @property
    def empty(self):
        return not self.chats and not self.moments_sources


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def summarize_messages(messages, chats=None):
    """把一堆 Message 聚合成各种分布（一次遍历）。"""
    chats = chats or []
    total = 0
    first = 0
    last = 0
    by_day = {}
    by_hour = [0] * 24
    by_weekday = [0] * 7
    by_sender = {}
    by_cat = {}
    by_kind = {}
    live = {"available": False, "ios": 0, "android": 0, "unknown": 0, "none": 0}
    bad_files = 0
    has_raw_extra = False

    for chat in chats:
        bad_files += getattr(chat, "bad_files", 0)
        if getattr(chat, "has_raw_extra", False):
            has_raw_extra = True

    for message in messages:
        total += 1
        if message.t:
            if not first or message.t < first:
                first = message.t
            if message.t > last:
                last = message.t
        day_key = message.dk or daykey_of(message.t)
        if day_key:
            row = by_day.get(day_key)
            if row is None:
                row = by_day[day_key] = {"key": day_key, "count": 0, "first": 0, "last": 0}
            row["count"] += 1
            if message.t:
                if not row["first"] or message.t < row["first"]:
                    row["first"] = message.t
                if message.t > row["last"]:
                    row["last"] = message.t
        if message.t:
            try:
                local = _dt.datetime.fromtimestamp(message.t)
            except (OverflowError, OSError, ValueError):
                local = None
            if local is not None:
                by_hour[local.hour] += 1
                # Python: 周一=0 … 周日=6；界面按 周一…周日 显示
                by_weekday[local.weekday()] += 1
        if message.cat not in ("system", "revoked") and message.who:
            by_sender[message.who] = by_sender.get(message.who, 0) + 1
        by_cat[message.cat] = by_cat.get(message.cat, 0) + 1
        by_kind[message.kind] = by_kind.get(message.kind, 0) + 1
        if message.cat == "image":
            if has_raw_extra or message.live:
                live["available"] = True
            if message.live in ("ios", "android", "unknown"):
                live[message.live] += 1
            else:
                live["none"] += 1

    if not has_raw_extra:
        # 旧版导出没有任何 o 字段 → 实况信息不存在（要如实告诉用户）
        live = {"available": False, "ios": 0, "android": 0, "unknown": 0,
                "none": live["none"]}

    days = sorted(by_day)
    return {
        "total": total,
        "first": first,
        "last": last,
        "active_days": len(days),
        "by_day": [by_day[k] for k in days],
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "by_sender": [{"name": k, "count": v} for k, v in
                      sorted(by_sender.items(), key=lambda kv: (-kv[1], kv[0]))],
        "by_cat": [{"cat": c, "label": CATEGORY_LABELS.get(c, c),
                    "count": by_cat.get(c, 0)} for c in CATEGORY_ORDER],
        "by_kind": [{"kind": k, "count": v} for k, v in
                    sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))],
        "live": live,
        "bad_files": bad_files,
        "has_raw_extra": has_raw_extra or any(getattr(c, "has_raw_extra", False) for c in chats),
    }


def sender_rows(summary):
    total = float(summary.get("total") or 0)
    rows = []
    for item in summary.get("by_sender") or []:
        share = (item["count"] / total * 100.0) if total else 0.0
        rows.append({"name": item["name"], "count": item["count"], "share": share})
    return rows


def hour_rows(summary):
    total = float(summary.get("total") or 0)
    rows = []
    for hour, count in enumerate(summary.get("by_hour") or []):
        rows.append({
            "hour": hour, "label": "%02d:00-%02d:59" % (hour, hour),
            "count": count, "share": (count / total * 100.0) if total else 0.0,
        })
    return rows


def weekday_rows(summary):
    total = float(summary.get("total") or 0)
    rows = []
    for index, count in enumerate(summary.get("by_weekday") or []):
        rows.append({
            "index": index, "label": WEEKDAY_LABELS[index], "count": count,
            "share": (count / total * 100.0) if total else 0.0,
        })
    return rows


def category_stats(messages, has_raw_extra=None):
    """按类别统计：总条数 / 已导出 / 本机没有 / 仅缩略图 / 大小 / 时长。"""
    buckets = {}
    for cat in CATEGORY_ORDER:
        buckets[cat] = {
            "total": 0, "exported": 0, "missing": 0, "thumb": 0,
            "size": 0, "dur": 0.0, "fwd_media": 0, "fwd_items": 0,
            "fwd_unknown": 0,
            "live": {"ios": 0, "android": 0, "unknown": 0, "none": 0},
        }
    for message in messages:
        bucket = buckets.get(message.cat)
        if bucket is None:
            bucket = buckets.setdefault(message.cat, {
                "total": 0, "exported": 0, "missing": 0, "thumb": 0, "size": 0,
                "dur": 0.0, "fwd_media": 0, "fwd_items": 0, "fwd_unknown": 0,
                "live": {"ios": 0, "android": 0, "unknown": 0, "none": 0},
            })
        bucket["total"] += 1
        if message.status == STATUS_EXPORTED:
            bucket["exported"] += 1
        elif message.status == STATUS_THUMB:
            bucket["thumb"] += 1
        elif message.status == STATUS_MISSING:
            bucket["missing"] += 1
        bucket["size"] += message.size or 0
        if message.cat in ("voice", "video"):
            bucket["dur"] += message.dur or 0
        if message.cat == "fwd":
            if (message.fwd_media or 0) < 0:
                bucket["fwd_unknown"] += 1     # 旧版导出：明细未知
            else:
                bucket["fwd_media"] += message.fwd_media or 0
            bucket["fwd_items"] += message.fwd_n or 0
        if message.cat == "image":
            bucket["live"][message.live or "none"] += 1

    if has_raw_extra is None:
        has_raw_extra = any(bool(getattr(m, "live", "")) for m in messages)

    rows = []
    for cat in CATEGORY_ORDER:
        bucket = buckets.get(cat) or {}
        total = bucket.get("total", 0)
        exported = bucket.get("exported", 0)
        missing = bucket.get("missing", 0)
        thumb = bucket.get("thumb", 0)
        size = bucket.get("size", 0)
        dur = bucket.get("dur", 0.0)
        avg = (size / float(exported)) if exported else 0.0
        # 说明文案：把“到底有多少没导出”说清楚
        if cat == "image":
            live_part = ""
            if not has_raw_extra:
                live_part = " · 这个导出没有实况信息（旧版导出）"
            else:
                live_counts = bucket.get("live") or {}
                live_total = sum(live_counts.get(k, 0) for k in ("ios", "android", "unknown"))
                if live_total:
                    live_part = " · 实况 %d（iOS %d / 安卓 %d / 平台未知 %d）" % (
                        live_total, live_counts.get("ios", 0),
                        live_counts.get("android", 0), live_counts.get("unknown", 0))
                else:
                    live_part = " · 没有实况图片"
            remark = "图片 %d 条 · 已导出 %d · 本机没有 %d · 仅缩略图 %d%s" % (
                total, exported, missing, thumb, live_part)
        elif cat == "voice":
            remark = "语音 %d 条 · 已导出 %d 条语音 / 本机无音频 %d 条" % (total, exported, missing)
            if dur:
                remark += " · 时长合计 %s" % fmt_total_dur(dur)
        elif cat == "video":
            remark = "视频 %d 条 · 已导出 %d 条视频 / 本机无视频 %d 条" % (total, exported, missing)
            if dur:
                remark += " · 时长合计 %s" % fmt_total_dur(dur)
        elif cat == "sticker":
            remark = "表情包 %d 条 · 已导出 %d · 本机没有 %d" % (total, exported, missing)
        elif cat == "app":
            no_media = max(0, total - exported - missing)
            remark = "链接与文件 %d 条 · 本地文件已导出 %d · 纯链接/卡片 %d" % (
                total, exported, no_media)
            if missing:
                remark += " · 本机缺失 %d" % missing
        elif cat == "fwd":
            if bucket.get("fwd_unknown"):
                remark = ("转发聊天记录 %d 条 · 内含媒体明细未知"
                          "（旧版导出没有记录，不代表没有）" % total)
            else:
                remark = "转发聊天记录 %d 条 · 内含媒体文件 %d 个（合计 %s）" % (
                    total, bucket.get("fwd_media", 0), fmt_bytes(size) or "0 B")
        elif cat == "text":
            remark = "文本 %d 条 · 无媒体文件" % total
        else:
            remark = "%s %d 条 · 无媒体文件" % (CATEGORY_LABELS.get(cat, cat), total)
        rows.append({
            "cat": cat,
            "label": CATEGORY_LABELS.get(cat, cat),
            "total": total,
            "exported": exported,
            "missing": missing,
            "thumb": thumb,
            "size": size,
            "avg": avg,
            "dur": dur,
            "fwd_media": bucket.get("fwd_media", 0),
            "remark": remark,
        })
    return rows


def daily_rows(chats):
    """把选中会话按天合并；days_meta 的条数用于兜底（某天文件坏了也能看到）。"""
    merged = {}
    order = []
    for chat in chats:
        summary = chat.summary() if chat.loaded else None
        parsed = {}
        if summary:
            for row in summary.get("by_day") or []:
                parsed[row["key"]] = row
        meta = {}
        for item in getattr(chat, "days_meta", []) or []:
            key = str(item.get("key") or "")
            if not key:
                continue
            meta[key] = {
                "count": to_int(item.get("count")),
                "t0": to_int(item.get("t0")),
                "t1": to_int(item.get("t1")),
            }
        for key in set(parsed) | set(meta):
            row = merged.get(key)
            if row is None:
                row = merged[key] = {
                    "key": key, "count": 0, "first": 0, "last": 0,
                    "from_meta": False, "chats": {},
                }
                order.append(key)
            p = parsed.get(key)
            m = meta.get(key) or {}
            count = p["count"] if p else 0
            from_meta = False
            if m.get("count", 0) > count:
                count = m["count"]
                from_meta = True
            row["count"] += count
            row["from_meta"] = row["from_meta"] or from_meta
            row["chats"][chat.name] = row["chats"].get(chat.name, 0) + count
            first = (p["first"] if p else 0) or m.get("t0", 0)
            last = (p["last"] if p else 0) or m.get("t1", 0)
            if first and (not row["first"] or first < row["first"]):
                row["first"] = first
            if last > row["last"]:
                row["last"] = last
    rows = [merged[k] for k in sorted(merged)]
    max_count = max([r["count"] for r in rows] or [1])
    for row in rows:
        row["bar"] = _bar(row["count"], max_count)
        row["label"] = fmt_day_label(row["key"])
    return rows


def _bar(value, max_value, width=22):
    if not max_value:
        return ""
    cells = int(round(to_float(value) / max_value * width))
    return "█" * max(1, cells) if value else ""


def overview_rows(roots, scope_chats=None):
    """概览表：每个会话一行（含所属导出目录）。"""
    rows = []
    for root in roots:
        for chat in root.chats:
            summary = chat.summary() if chat.loaded else None
            senders = len(summary["by_sender"]) if summary else None
            count = len(chat.messages) if chat.loaded else chat.meta_count
            days = summary["active_days"] if summary else (len(chat.days_meta) or chat.meta_days)
            if summary and summary["first"]:
                span = fmt_span(summary["first"], summary["last"])
            else:
                span = ""
                if chat.session.get("first") and chat.session.get("last"):
                    span = "%s ~ %s" % (str(chat.session.get("first"))[:10],
                                        str(chat.session.get("last"))[:10])
            if not chat.loaded:
                state = "未加载明细"
            elif chat.bad_files:
                state = "已解析（%d 个文件失败）" % chat.bad_files
            else:
                state = "已解析"
            rows.append({
                "name": chat.name,
                "kind": chat.kind or ("群聊" if chat.session.get("group") else "单聊"),
                "root": root.name,
                "folder": chat.folder,
                "count": count,
                "meta_count": chat.meta_count,
                "days": days or 0,
                "span": span,
                "first": (summary["first"] if summary else 0),
                "last": (summary["last"] if summary else 0),
                "senders": senders,
                "state": state,
                "loaded": chat.loaded,
                "bad_files": chat.bad_files,
            })
    rows.sort(key=lambda r: (-r["count"], r["name"]))
    return rows


def build_analysis(chats):
    """当前分析范围（一个或多个会话）的完整统计。"""
    chats = [c for c in (chats or []) if c is not None]
    messages = []
    meta_total = 0
    for chat in chats:
        meta_total += chat.meta_count
        messages.extend(chat.messages)
    messages.sort(key=lambda m: (m.t, m.summary))
    summary = summarize_messages(messages, chats)
    summary["meta_total"] = meta_total
    summary["chats"] = chats
    summary["categories"] = category_stats(messages, summary.get("has_raw_extra"))
    summary["messages"] = messages
    total = float(summary["total"] or 0)
    summary["sender_rows"] = sender_rows(summary)
    summary["hour_rows"] = hour_rows(summary)
    summary["weekday_rows"] = weekday_rows(summary)
    for row in summary["sender_rows"]:
        row["bar"] = _bar(row["count"], max([r["count"] for r in summary["sender_rows"]] or [1]))
    for row in summary["hour_rows"]:
        row["bar"] = _bar(row["count"], max(summary["by_hour"] or [1]))
    for row in summary["weekday_rows"]:
        row["bar"] = _bar(row["count"], max(summary["by_weekday"] or [1]))
    for row in summary["by_cat"]:
        row["share"] = (row["count"] / total * 100.0) if total else 0.0
        row["bar"] = _bar(row["count"], max([c["count"] for c in summary["by_cat"]] or [1]))
    return summary


# ---------------------------------------------------------------------------
# 过滤 / 排序
# ---------------------------------------------------------------------------

def parse_length_filter(text):
    """解析时长搜索框。

    普通文本 → 对“时长文本”做子串匹配（用户要的直接匹配，例如 "2" 能命中
    1.2″ / 2.0″ / 20.3″）；支持 >5 / <3 / >=2 / <=2.5 这样的比较。
    返回 ("sub", needle) / ("cmp", op, value) / None。
    """
    text = str(text or "").strip().replace("\u2033", "").replace('"', "").replace("秒", "")
    if not text:
        return None
    match = re.match(r"^(>=|<=|>|<|=)\s*([0-9]+(?:\.[0-9]+)?)$", text)
    if match:
        return ("cmp", match.group(1), to_float(match.group(2)))
    return ("sub", text)


def match_length(duration, spec):
    if spec is None:
        return True
    seconds = to_float(duration, 0.0)
    if seconds <= 0:
        return False
    if spec[0] == "sub":
        return spec[1] in fmt_dur(seconds) or spec[1] in ("%.1f" % seconds)
    op, value = spec[1], spec[2]
    if op == ">":
        return seconds > value
    if op == "<":
        return seconds < value
    if op == ">=":
        return seconds >= value
    if op == "<=":
        return seconds <= value
    return abs(seconds - value) < 1e-6


def filter_messages(messages, opts=None):
    """按类别 / 关键词(空格分词 AND) / 日期范围 / 语音·视频时长 / 实况 / 状态过滤。"""
    opts = opts or {}
    cat = str(opts.get("cat") or "")
    tokens = [t for t in re.split(r"\s+", str(opts.get("keyword") or "").strip().lower()) if t]
    date_from = normalize_daykey(opts.get("date_from"))
    date_to = normalize_daykey(opts.get("date_to"))
    voice_len = parse_length_filter(opts.get("voice_len"))
    video_len = parse_length_filter(opts.get("video_len"))
    live = str(opts.get("live") or "")
    status = str(opts.get("status") or "")
    length_active = bool(voice_len or video_len)

    result = []
    for message in messages:
        if cat and message.cat != cat:
            continue
        if date_from or date_to:
            key = message.dk or daykey_of(message.t)
            if not key:
                continue
            if date_from and key < date_from:
                continue
            if date_to and key > date_to:
                continue
        if tokens:
            haystack = message.search or ""
            if not all(token in haystack for token in tokens):
                continue
        if length_active:
            matched = False
            if voice_len and message.cat == "voice" and match_length(message.dur, voice_len):
                matched = True
            if video_len and message.cat == "video" and match_length(message.dur, video_len):
                matched = True
            if not matched:
                continue
        if live and live != "全部":
            if message.cat != "image":
                continue
            if live == "有实况" and not message.live:
                continue
            if live == "无实况" and message.live:
                continue
            if live == "实况=iOS" and message.live != "ios":
                continue
            if live == "实况=安卓" and message.live != "android":
                continue
            if live == "实况平台未知" and message.live != "unknown":
                continue
        if status and status != "全部" and (message.status or "") != status:
            continue
        result.append(message)
    return result


SORT_KEYS = {
    "t": lambda m: m.t,
    "who": lambda m: m.who or "",
    "cat": lambda m: CATEGORY_LABELS.get(m.cat, m.cat or ""),
    "summary": lambda m: m.summary or "",
    "size": lambda m: m.size or 0,
    "dur": lambda m: m.dur or 0.0,
    "status": lambda m: m.status or "",
    "rel": lambda m: m.file_name or "",
    "chat": lambda m: m.chat or "",
}


def sort_messages(messages, key="t", desc=False):
    getter = SORT_KEYS.get(key) or SORT_KEYS["t"]
    return sorted(messages, key=getter, reverse=bool(desc))


def message_rows(messages, folder_by_chat=None):
    """消息列表显示用的一行（同时也是 CSV 导出的行）。"""
    rows = []
    for message in messages:
        rows.append({
            "msg": message,
            "time": fmt_datetime(message.t),
            "chat": message.chat or "",
            "who": message.who or "",
            "cat": message.cat_label,
            "summary": message.summary,
            "size": message.size_text,
            "dur": message.dur_text,
            "status": message.status_text,
            "file": message.file_name,
        })
    return rows


MESSAGE_CSV_HEADERS = ["时间", "会话", "发送者", "类别", "内容摘要", "时长", "大小", "状态", "文件"]


def message_csv_rows(messages):
    out = []
    for message in messages:
        out.append([
            fmt_datetime(message.t), message.chat or "", message.who or "",
            message.cat_label, message.summary, message.dur_text,
            message.size_text, message.status or "", message.rel or "",
        ])
    return out


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

def write_csv(path, headers, rows):
    """写 UTF-8 BOM 的 CSV（Excel 打开中文不乱码）。"""
    folder = os.path.dirname(os.path.abspath(path))
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(list(headers))
        for row in rows:
            writer.writerow(["" if cell is None else cell for cell in row])
    return path


def daily_csv_rows(rows):
    return [[r["label"], r["count"],
             fmt_datetime(r["first"], False), fmt_datetime(r["last"], False),
             "元数据" if r["from_meta"] else "已解析"] for r in rows]


def category_csv_rows(rows):
    return [[r["label"], r["total"], r["exported"], r["missing"], r["thumb"],
             fmt_bytes(r["size"]) or "0 B", fmt_bytes(r["avg"]) or "0 B",
             fmt_total_dur(r["dur"]), r["remark"]] for r in rows]


def open_with_os(path):
    """用系统默认程序打开文件/文件夹。"""
    if not path or not os.path.exists(path):
        raise FileNotFoundError(path or "(空路径)")
    os.startfile(path)  # noqa: S606  (Windows 专用，仓库只在 Windows 跑)

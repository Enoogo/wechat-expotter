#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信导出数据分析 —— tkinter 桌面版（纯 Python 标准库，不需要 PIL / 网络 / 浏览器）。

用法：

    python wechat_analysis.py                 打开窗口
    python wechat_analysis.py <导出目录> ...   启动时直接载入这些目录（.cmd 拖放也走这里）
    python wechat_analysis.py --selftest      无窗口自检：在 %TEMP% 造一份合成导出，跑完全部
                                              解析 / 统计 / 过滤 / 排序，最后打印 SELFTEST OK
    python wechat_analysis.py --probe <目录>   无窗口加载真实导出，打印条数

界面结构：

    顶部工具栏  选择文件夹 / 移除选中 / 清空列表 / 重新分析 / 导出当前列表 CSV
    左侧        数据源树：导出文件夹 → 会话、朋友圈；点“选”列勾选是否参与分析
    右侧        概览 / 每日与时段 / 发送者与类型 / 消息类别统计 / 消息列表 / 朋友圈
    底部        状态栏（解析进度、筛选结果、错误提示都在这里说清楚）

关于“本机没有”的口径（不要在界面上骗人）：

    已导出     导出记录里的媒体文件，本机现在确实能找到（大小按磁盘上的真实字节数）
    仅缩略图   只导出了缩略图，原图没同步到这台电脑
    本机没有   导出器 / HTML 明确说没有，或导出的路径在本机已经找不到

    图片、语音、视频的类别统计同时给出“已导出 / 本机没有 / 仅缩略图”三个数；
    旧版导出没有 `o` 字段时全部靠 HTML 特征推断，界面上会注明“没有实况信息”。
"""

from __future__ import annotations

from pathlib import Path
import webbrowser
import html
import datetime as _dt
import json
import math
import os
import re
import queue
import shutil
import sys
import tempfile
import threading
import time
import traceback

# 允许从任意工作目录启动（cmd 里双击 / 拖放时工作目录可能是别处）
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import analysis_core as core
sys.path.append(os.path.join(os.path.dirname(_HERE), "wechat-tools"))
from expandable_tree import ExpandableTree
from moment_links import enable_moments_links
from app_version import APP_VERSION

try:                                    # 拖放用；非 Windows 或没有 ctypes 时静默降级
    import ctypes
    import ctypes.wintypes as wintypes
    CTYPES_OK = os.name == "nt"
except Exception:                       # pragma: no cover
    ctypes = None
    wintypes = None
    CTYPES_OK = False

try:                                    # tkinter 只在 GUI 模式需要
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk
    TK_AVAILABLE = True
    TK_ERROR = ""
except Exception as _tk_exc:            # pragma: no cover - 只会在缺 Tk 的机器上发生
    tk = None
    filedialog = None
    messagebox = None
    ttk = None
    tkfont = None
    TK_AVAILABLE = False
    TK_ERROR = "%s: %s" % (type(_tk_exc).__name__, _tk_exc)


APP_TITLE = f"微信导出数据分析 v{APP_VERSION}"
APP_GEOMETRY = "1440x880"
APP_MIN_SIZE = (1100, 660)
LIST_MAX_ROWS = 0            # 0 = 全部绘制；为了流畅按块追加（见 SortTable）
MOMENT_MAX_ROWS = 0
NO_LIVE_HINT = "这个导出没有实况信息（旧版导出）"
TABLE_CHUNK = 400            # 每次往 Treeview 里塞多少行；滚到底再塞下一块

# 实况过滤（只对“图片”生效）
LIVE_FILTERS = ["全部", "有实况", "无实况", "实况=iOS", "实况=安卓", "实况平台未知"]
STATUS_FILTERS = ["全部", core.STATUS_EXPORTED, core.STATUS_THUMB, core.STATUS_MISSING]
CATEGORY_CHOICES = ["全部"] + [core.CATEGORY_LABELS[c] for c in core.CATEGORY_ORDER]
CATEGORY_BY_LABEL = {core.CATEGORY_LABELS[c]: c for c in core.CATEGORY_ORDER}

USAGE = """微信导出数据分析（tkinter 桌面版）

  python wechat_analysis.py [导出目录 ...]    打开窗口；给了目录就先载入
  python wechat_analysis.py --selftest        无窗口自检（合成数据，打印 SELFTEST OK）
  python wechat_analysis.py --probe <目录>     无窗口加载真实导出并打印统计
  python wechat_analysis.py --help            显示这段帮助
"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def normkey(path):
    """路径比较用的规范键（Windows 大小写不敏感）。"""
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def fail_text(prefix, exc):
    return "%s：%s: %s" % (prefix, type(exc).__name__, exc)


def weekday_of_daykey(key):
    """YYYYMMDD → 周一/周二…（解析不出来就返回空串）。"""
    try:
        return core.WEEKDAY_LABELS[_dt.datetime.strptime(str(key), "%Y%m%d").weekday()]
    except (TypeError, ValueError):
        return ""


def pct(part, total):
    if not total:
        return 0.0
    return float(part) / float(total) * 100.0


def item_join(parts, sep=" · ", limit=0):
    """把 "a 1"、"b 2" 拼成一行；limit>0 时最多保留这么多段。"""
    items = [str(p) for p in (parts or []) if p not in (None, "")]
    if limit and len(items) > limit:
        items = items[:limit] + ["…"]
    return sep.join(items)


# ---------------------------------------------------------------------------
# 表格列定义（id / 标题 / 宽度 / 取值函数 → 排序用的原始值；fmt → 显示文本）
# ---------------------------------------------------------------------------

OVERVIEW_COLUMNS = [
    {"id": "name", "title": "会话", "width": 150, "key": lambda r: r.get("name", ""),
     "fmt": lambda r: r.get("name", "")},
    {"id": "kind", "title": "类型", "width": 70, "anchor": "center",
     "key": lambda r: r.get("kind", ""), "fmt": lambda r: r.get("kind", "") or "—"},
    {"id": "root", "title": "所属文件夹", "width": 150,
     "key": lambda r: r.get("root", ""), "fmt": lambda r: r.get("root", "")},
    {"id": "count", "title": "条数", "width": 90, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "days", "title": "天数", "width": 60, "anchor": "e",
     "key": lambda r: r.get("days", 0), "fmt": lambda r: core.fmt_num(r.get("days", 0))},
    {"id": "span", "title": "时间范围", "width": 210,
     "key": lambda r: r.get("first", 0), "fmt": lambda r: r.get("span", "") or "—"},
    {"id": "senders", "title": "发送者数", "width": 80, "anchor": "e",
     "key": lambda r: (r.get("senders") if r.get("senders") is not None else -1),
     "fmt": lambda r: ("%d" % r["senders"]) if r.get("senders") is not None else "—"},
    {"id": "state", "title": "解析状态", "width": 190,
     "key": lambda r: r.get("state", ""), "fmt": lambda r: r.get("state", "")},
]

DAILY_COLUMNS = [
    {"id": "date", "title": "日期", "width": 100, "key": lambda r: r.get("key", ""),
     "fmt": lambda r: r.get("label", "")},
    {"id": "weekday", "title": "星期", "width": 56, "anchor": "center",
     "key": lambda r: r.get("weekday", ""), "fmt": lambda r: r.get("weekday", "")},
    {"id": "count", "title": "条数", "width": 80, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 70, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
    {"id": "first", "title": "首条时间", "width": 90, "anchor": "center",
     "key": lambda r: r.get("first", 0),
     "fmt": lambda r: core.fmt_datetime(r.get("first", 0))[11:] or "—"},
    {"id": "last", "title": "末条时间", "width": 90, "anchor": "center",
     "key": lambda r: r.get("last", 0),
     "fmt": lambda r: core.fmt_datetime(r.get("last", 0))[11:] or "—"},
    {"id": "source", "title": "来源", "width": 76, "anchor": "center",
     "key": lambda r: "元数据" if r.get("from_meta") else "已解析",
     "fmt": lambda r: "元数据" if r.get("from_meta") else "已解析"},
]

SENDER_COLUMNS = [
    {"id": "name", "title": "发送者", "width": 150, "key": lambda r: r.get("name", ""),
     "fmt": lambda r: r.get("name", "")},
    {"id": "count", "title": "条数", "width": 90, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 70, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
    {"id": "bar", "title": "分布", "width": 240, "stretch": True,
     "key": lambda r: r.get("count", 0), "fmt": lambda r: r.get("bar", "")},
]

KIND_COLUMNS = [
    {"id": "kind", "title": "原始类型（k）", "width": 130, "key": lambda r: r.get("kind", ""),
     "fmt": lambda r: r.get("kind", "")},
    {"id": "count", "title": "条数", "width": 90, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 70, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
]

CATEGORY_COLUMNS = [
    {"id": "label", "title": "类别", "width": 92, "key": lambda r: r.get("label", ""),
     "fmt": lambda r: r.get("label", "")},
    {"id": "total", "title": "总条数", "width": 78, "anchor": "e",
     "key": lambda r: r.get("total", 0), "fmt": lambda r: core.fmt_num(r.get("total", 0))},
    {"id": "exported", "title": "已导出", "width": 74, "anchor": "e",
     "key": lambda r: r.get("exported", 0), "fmt": lambda r: core.fmt_num(r.get("exported", 0))},
    {"id": "missing", "title": "本机缺失", "width": 78, "anchor": "e",
     "key": lambda r: r.get("missing", 0), "fmt": lambda r: core.fmt_num(r.get("missing", 0))},
    {"id": "thumb", "title": "仅缩略图", "width": 78, "anchor": "e",
     "key": lambda r: r.get("thumb", 0), "fmt": lambda r: core.fmt_num(r.get("thumb", 0))},
    {"id": "size", "title": "文件大小", "width": 96, "anchor": "e",
     "key": lambda r: r.get("size", 0),
     "fmt": lambda r: core.fmt_bytes(r.get("size", 0)) or "—"},
    {"id": "avg", "title": "平均大小", "width": 88, "anchor": "e",
     "key": lambda r: r.get("avg", 0.0),
     "fmt": lambda r: core.fmt_bytes(r.get("avg", 0.0)) or "—"},
    {"id": "dur", "title": "时长合计", "width": 84, "anchor": "e",
     "key": lambda r: r.get("dur", 0.0),
     "fmt": lambda r: core.fmt_total_dur(r.get("dur", 0.0)) or ""},
    {"id": "remark", "title": "说明（已导出 / 本机没有 / 仅缩略图）", "width": 420,
     "stretch": True, "key": lambda r: r.get("remark", ""), "fmt": lambda r: r.get("remark", "")},
]

MESSAGE_COLUMNS = [
    {"id": "t", "title": "时间", "width": 132, "key": lambda m: m.t,
     "fmt": lambda m: core.fmt_datetime(m.t)},
    {"id": "chat", "title": "会话", "width": 96, "key": lambda m: m.chat or "",
     "fmt": lambda m: m.chat or ""},
    {"id": "who", "title": "发送者", "width": 80, "key": lambda m: m.who or "",
     "fmt": lambda m: m.who or ""},
    {"id": "cat", "title": "类别", "width": 76, "key": lambda m: m.cat_label,
     "fmt": lambda m: m.cat_label},
    {"id": "summary", "title": "内容摘要", "width": 320, "stretch": True,
     "key": lambda m: m.summary or "", "fmt": lambda m: m.summary or ""},
    {"id": "size", "title": "大小", "width": 84, "anchor": "e",
     "key": lambda m: m.size or 0, "fmt": lambda m: m.size_text or "—"},
    {"id": "dur", "title": "时长", "width": 60, "anchor": "e",
     "key": lambda m: m.dur or 0.0, "fmt": lambda m: m.dur_text or "—"},
    {"id": "status", "title": "状态", "width": 84, "anchor": "center",
     "key": lambda m: m.status or "", "fmt": lambda m: m.status_text},
    {"id": "file", "title": "文件", "width": 168, "key": lambda m: m.file_name,
     "fmt": lambda m: m.file_name},
]

PERSON_COLUMNS = [
    {"id": "display", "title": "人物", "width": 150, "key": lambda r: r.get("display", ""),
     "fmt": lambda r: r.get("display", "")},
    {"id": "likes", "title": "点赞", "width": 70, "anchor": "e",
     "key": lambda r: r.get("likes", 0), "fmt": lambda r: core.fmt_num(r.get("likes", 0))},
    {"id": "comments", "title": "评论", "width": 70, "anchor": "e",
     "key": lambda r: r.get("comments", 0), "fmt": lambda r: core.fmt_num(r.get("comments", 0))},
    {"id": "total", "title": "合计", "width": 70, "anchor": "e",
     "key": lambda r: r.get("total", 0), "fmt": lambda r: core.fmt_num(r.get("total", 0))},
    {"id": "last", "title": "最近互动", "width": 140, "key": lambda r: r.get("last", 0),
     "fmt": lambda r: core.fmt_datetime(r.get("last", 0), False) or "—"},
]

RELATION_PERSON_COLUMNS = [
    {"id": "display", "title": "人物", "width": 140, "stretch": True,
     "key": lambda r: r["display"], "fmt": lambda r: r["display"]},
    {"id": "username", "title": "微信 ID", "width": 155,
     "key": lambda r: r["username"], "fmt": lambda r: r["username"]},
]
RELATION_PEOPLE_COLUMNS = RELATION_PERSON_COLUMNS + [
    {"id": "friend_count", "title": "推断好友数", "width": 95, "anchor": "e",
     "key": lambda r: r["friend_count"], "fmt": lambda r: core.fmt_num(r["friend_count"])},
]
RELATION_FRIEND_COLUMNS = RELATION_PERSON_COLUMNS + [
    dict(col) for col in PERSON_COLUMNS if col["id"] in ("likes", "comments")
] + [
    {"id": "replies", "title": "直接回复", "width": 85, "anchor": "e",
     "key": lambda r: r["replies"], "fmt": lambda r: core.fmt_num(r["replies"])},
    dict(PERSON_COLUMNS[-1]),
]

MOMENT_EVENT_COLUMNS = [
    {"id": "time", "title": "时间", "width": 140, "key": lambda r: r.get("ts", 0),
     "fmt": lambda r: r.get("time", "")},
    {"id": "kind", "title": "类型", "width": 60, "anchor": "center",
     "key": lambda r: r.get("kind", ""), "fmt": lambda r: r.get("kind", "")},
    {"id": "who", "title": "人物", "width": 110, "key": lambda r: r.get("who", ""),
     "fmt": lambda r: r.get("who", "")},
    {"id": "content", "title": "内容", "width": 280, "stretch": True,
     "key": lambda r: r.get("content", ""), "fmt": lambda r: r.get("content", "") or "（点赞）"},
    {"id": "moment", "title": "动态", "width": 240, "key": lambda r: r.get("moment", ""),
     "fmt": lambda r: r.get("moment", "")},
    {"id": "author", "title": "动态的发布者", "width": 110,
     "key": lambda r: r.get("author", ""), "fmt": lambda r: r.get("author", "")},
]

INTERVAL_COLUMNS = [
    {"id": "time", "title": "时间", "width": 140, "key": lambda r: r.get("ts", 0),
     "fmt": lambda r: r.get("time", "")},
    {"id": "gap", "title": "间隔", "width": 90, "anchor": "e",
     "key": lambda r: r.get("gap") if r.get("gap") is not None else -1,
     "fmt": lambda r: r.get("gap_text", "")},
    {"id": "prev", "title": "上一条时间", "width": 140, "key": lambda r: r.get("prev_time", ""),
     "fmt": lambda r: r.get("prev_time", "")},
    {"id": "prevwho", "title": "上一条来自", "width": 100,
     "key": lambda r: r.get("prev_who", ""), "fmt": lambda r: r.get("prev_who", "")},
    {"id": "summary", "title": "内容摘要", "width": 320, "stretch": True,
     "key": lambda r: r.get("summary", ""), "fmt": lambda r: r.get("summary", "")},
    {"id": "chat", "title": "会话", "width": 110, "key": lambda r: r.get("chat", ""),
     "fmt": lambda r: r.get("chat", "")},
]

HIST_COLUMNS = [
    {"id": "label", "title": "间隔区间", "width": 200, "key": lambda r: r.get("order", 0),
     "fmt": lambda r: r.get("label", "")},
    {"id": "count", "title": "条数", "width": 70, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 64, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
    {"id": "bar", "title": "分布", "width": 220, "stretch": True,
     "key": lambda r: r.get("count", 0), "fmt": lambda r: r.get("bar", "")},
]

INITIATOR_COLUMNS = [
    {"id": "name", "title": "发起者", "width": 150, "key": lambda r: r.get("name", ""),
     "fmt": lambda r: r.get("name", "")},
    {"id": "count", "title": "发起次数", "width": 90, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 70, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
    {"id": "avg", "title": "平均每段消息", "width": 110, "anchor": "e",
     "key": lambda r: r.get("avg", 0.0), "fmt": lambda r: "%.1f" % r.get("avg", 0.0)},
    {"id": "bar", "title": "分布", "width": 220, "stretch": True,
     "key": lambda r: r.get("count", 0), "fmt": lambda r: r.get("bar", "")},
]

ENDER_COLUMNS = [
    {"id": "name", "title": "结束者", "width": 150, "key": lambda r: r.get("name", ""),
     "fmt": lambda r: r.get("name", "")},
    {"id": "count", "title": "结束次数", "width": 90, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "share", "title": "占比", "width": 70, "anchor": "e",
     "key": lambda r: r.get("share", 0.0), "fmt": lambda r: "%.1f%%" % r.get("share", 0.0)},
    {"id": "avg", "title": "平均每段消息", "width": 110, "anchor": "e",
     "key": lambda r: r.get("avg", 0.0), "fmt": lambda r: "%.1f" % r.get("avg", 0.0)},
    {"id": "bar", "title": "分布", "width": 220, "stretch": True,
     "key": lambda r: r.get("count", 0), "fmt": lambda r: r.get("bar", "")},
]

# “对话明细”表：每段对话一行，全部显示（不再只显示最近 40 段）
INITIATOR_SESSION_COLUMNS = [
    {"id": "span", "title": "时间段", "width": 300, "key": lambda r: r.get("start_ts", 0),
     "fmt": lambda r: r.get("span", "")},
    {"id": "count", "title": "条数", "width": 80, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "initiator", "title": "发起者", "width": 150,
     "key": lambda r: r.get("initiator", ""), "fmt": lambda r: r.get("initiator", "")},
    {"id": "summary", "title": "消息内容", "width": 420, "stretch": True,
     "key": lambda r: r.get("summary", ""), "fmt": lambda r: r.get("summary", "")},
]

ENDER_SESSION_COLUMNS = [
    {"id": "span", "title": "时间段", "width": 300, "key": lambda r: r.get("start_ts", 0),
     "fmt": lambda r: r.get("span", "")},
    {"id": "count", "title": "条数", "width": 80, "anchor": "e",
     "key": lambda r: r.get("count", 0), "fmt": lambda r: core.fmt_num(r.get("count", 0))},
    {"id": "ender", "title": "结束者", "width": 150,
     "key": lambda r: r.get("ender", ""), "fmt": lambda r: r.get("ender", "")},
    {"id": "summary", "title": "消息内容", "width": 420, "stretch": True,
     "key": lambda r: r.get("summary", ""), "fmt": lambda r: r.get("summary", "")},
]


# ---------------------------------------------------------------------------
# 可选中的标签（和主程序 gui.py 同一个思路）：
# 用只读 Text 冒充 Label —— 文字能选中 / Ctrl+C / 右键复制，但内容改不了。
# ---------------------------------------------------------------------------
class SelectableLabel(tk.Text):
    _JUSTIFY = {"w": "left", "e": "right", "center": "center",
                "n": "left", "s": "left", "nw": "left", "ne": "right",
                "sw": "left", "se": "right"}

    def __init__(self, master=None, cnf=None, **kw):
        opts = dict(cnf or {})
        opts.update(kw)
        self._style_name = opts.pop("style", None) or "TLabel"
        self._text = str(opts.pop("text", "") or "")
        self._var = opts.pop("textvariable", None)
        try:
            self._wraplength = int(opts.pop("wraplength", 0) or 0)
        except (TypeError, ValueError):
            self._wraplength = 0
        self._justify = str(opts.pop("justify", "left") or "left")
        self._width = opts.pop("width", None)
        self._font_opt = opts.pop("font", None)
        self._fg_opt = opts.pop("foreground", None)
        self._bg_opt = opts.pop("background", None)
        cursor = opts.pop("cursor", "xterm")
        padding = opts.pop("padding", None)
        for key in ("class_", "name", "image", "compound", "takefocus",
                    "underline", "state", "anchor"):
            opts.pop(key, None)
        padx = pady = 0
        if isinstance(padding, (tuple, list)):
            if len(padding) >= 2:
                padx, pady = int(padding[0] or 0), int(padding[1] or 0)
        elif padding not in (None, ""):
            try:
                padx = pady = int(padding)
            except (TypeError, ValueError):
                padx = pady = 0
        font, fg, bg = self._resolve_style(master)
        selbg, selfg = self._selection_colors(master)
        super().__init__(master, height=1, width=1, wrap="none",
                         borderwidth=0, highlightthickness=0, relief="flat",
                         font=font, foreground=fg, background=bg, cursor=cursor,
                         padx=padx, pady=pady, insertwidth=0,
                         selectbackground=selbg, selectforeground=selfg,
                         inactiveselectbackground=selbg,
                         exportselection=True, takefocus=0, undo=False)
        self._tag = "lbl"
        self.tag_configure(self._tag, justify=self._JUSTIFY.get(self._justify, "left"))
        self._font_cache = None
        self._proxy = None
        if self._var is not None:
            try:
                self._proxy = self._var.trace_add("write", lambda *a: self._refresh())
            except Exception:
                self._proxy = None
        self._refresh()
        self.bind("<Button-3>", self._popup_menu)
        self.bind("<Control-a>", self._select_all)
        self.bind("<Control-A>", self._select_all)

    def _resolve_style(self, master):
        st = None
        try:
            st = ttk.Style(master)
        except Exception:
            st = None
        font, fg, bg = self._font_opt, self._fg_opt, self._bg_opt
        if st is not None:
            try:
                font = font or st.lookup(self._style_name, "font") or None
                fg = fg or st.lookup(self._style_name, "foreground") or None
                bg = bg or st.lookup(self._style_name, "background") or None
            except Exception:
                pass
            if not bg:
                for name in ("TFrame", ".", "TLabel"):
                    try:
                        bg = st.lookup(name, "background") or None
                    except Exception:
                        bg = None
                    if bg:
                        break
        if not bg:
            try:
                bg = master.cget("background")
            except Exception:
                bg = None
        if not bg:
            try:
                bg = master.winfo_toplevel().cget("background")
            except Exception:
                bg = "SystemButtonFace"
        return font or "TkDefaultFont", fg or "#000000", bg

    def _selection_colors(self, master):
        st = None
        try:
            st = ttk.Style(master)
        except Exception:
            st = None
        selbg = selfg = ""
        if st is not None:
            for name in ("TEntry", "Treeview", "TCombobox", "."):
                try:
                    selbg = selbg or st.lookup(name, "selectbackground") or ""
                    selfg = selfg or st.lookup(name, "selectforeground") or ""
                except Exception:
                    pass
                if selbg and selfg:
                    break
        return selbg or "#1d3a5c", selfg or "#ffffff"

    def _tkfont(self):
        if self._font_cache is None:
            try:
                self._font_cache = tkfont.Font(font=self.cget("font"))
            except Exception:
                self._font_cache = tkfont.nametofont("TkDefaultFont")
        return self._font_cache

    def _lines(self, text):
        if not self._wraplength or self._wraplength <= 0:
            return (text or "").split("\n") or [""]
        font = self._tkfont()
        out = []
        for para in (text or "").split("\n"):
            if not para:
                out.append("")
                continue
            line = ""
            for ch in para:
                cand = line + ch
                if line and font.measure(cand) > self._wraplength:
                    cut = line.rfind(" ")
                    if cut > 0 and len(line) - cut <= 16:
                        out.append(line[:cut])
                        line = line[cut + 1:] + ch
                    else:
                        out.append(line)
                        line = ch
                else:
                    line = cand
            out.append(line)
        return out or [""]

    def _refresh(self):
        if self._var is not None:
            try:
                self._text = str(self._var.get() or "")
            except Exception:
                pass
        lines = self._lines(self._text)
        super().configure(state="normal")
        self.delete("1.0", "end")
        if lines:
            self.insert("1.0", "\n".join(lines), (self._tag,))
        font = self._tkfont()
        if self._width not in (None, ""):
            try:
                width = max(1, int(self._width))
            except (TypeError, ValueError):
                width = 1
        else:
            try:
                maxpx = max([font.measure(line) for line in lines] or [0])
            except Exception:
                maxpx = 0
            unit = max(1, font.measure("0") or 8)
            width = max(1, int(math.ceil(maxpx / float(unit))) + 1)
        super().configure(width=width, height=max(1, len(lines)), wrap="none")
        super().configure(state="disabled")

    def configure(self, cnf=None, **kw):
        opts = dict(cnf or {})
        opts.update(kw)
        need = False
        if "text" in opts:
            self._text = str(opts.pop("text") or "")
            need = True
        if "textvariable" in opts:
            var = opts.pop("textvariable")
            if self._proxy is not None:
                try:
                    self._var.trace_remove("write", self._proxy)
                except Exception:
                    pass
                self._proxy = None
            self._var = var
            if var is not None:
                try:
                    self._proxy = var.trace_add("write", lambda *a: self._refresh())
                except Exception:
                    self._proxy = None
            need = True
        if "style" in opts:
            self._style_name = opts.pop("style") or "TLabel"
            font, fg, bg = self._resolve_style(self.master)
            super().configure(font=font, foreground=fg, background=bg)
            self._font_cache = None
            need = True
        if "wraplength" in opts:
            try:
                self._wraplength = int(opts.pop("wraplength") or 0)
            except (TypeError, ValueError):
                self._wraplength = 0
            need = True
        if "justify" in opts:
            self._justify = str(opts.pop("justify") or "left")
            self.tag_configure(self._tag, justify=self._JUSTIFY.get(self._justify, "left"))
            need = True
        if "width" in opts:
            self._width = opts.pop("width")
            need = True
        opts.pop("state", None)
        if opts:
            try:
                super().configure(opts)
            except Exception:
                pass
        if need:
            self._refresh()

    config = configure

    def cget(self, key):
        if key == "text":
            return self._text
        if key == "textvariable":
            return self._var
        if key == "style":
            return self._style_name
        return super().cget(key)

    def _select_all(self, _event=None):
        self.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _popup_menu(self, event):
        menu = tk.Menu(self, tearoff=0)
        try:
            has_sel = bool(self.tag_ranges("sel"))
        except Exception:
            has_sel = False
        menu.add_command(label="复制选中", state="normal" if has_sel else "disabled",
                         command=self._copy_sel)
        menu.add_command(label="全选", command=self._select_all)
        menu.add_command(label="复制整段文字", command=self._copy_all)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass
        return "break"

    def _copy_sel(self):
        try:
            text = self.get("sel.first", "sel.last")
        except Exception:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
        except Exception:
            pass

    def _copy_all(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(self._text)
            self.update_idletasks()
        except Exception:
            pass


ttk.Label = SelectableLabel


# ---------------------------------------------------------------------------
# 可排序表格
# ---------------------------------------------------------------------------

class SortTable(object):
    """Treeview + 行数据 + 点表头排序（升/降序切换）。

    * 不再限制“只画前 N 行”：所有行都在 ``self.shown`` 里，Treeview 按
      ``TABLE_CHUNK`` 一块一块追加，滚动到底自动加载下一块（大导出也不卡）；
    * 列标题右键可以隐藏/显示列；
    * 每张表都能导出 CSV（当前排序、全部行、当前可见列）。

    columns 里每列：{id, title, width, anchor, stretch, sortable, key(row), fmt(row)}
    key 返回用来排序的原始值（数字按数字排，文字按文字排），fmt 返回显示文本。
    """

    def __init__(self, tree, columns, max_rows=0, sort_column=None, sort_desc=False,
                 chunk=None):
        self.tree = tree
        self.columns = list(columns)
        self.max_rows = max_rows or 0
        self.chunk = int(chunk or TABLE_CHUNK)
        self._by_id = {col["id"]: col for col in self.columns}
        self.sort_column = sort_column or self.columns[0]["id"]
        self.sort_desc = bool(sort_desc)
        self.rows = []
        self.shown = []
        self.query = ""
        self._rendered = 0
        self._filling = False
        self.visible = [col["id"] for col in self.columns]
        self._drag = None
        self._drop_target = ""
        for col in self.columns:
            tree.heading(col["id"], text=col["title"],
                         command=lambda cid=col["id"]: self.sort_by(cid))
            tree.column(col["id"], width=col.get("width", 100),
                        anchor=col.get("anchor", "w"),
                        stretch=bool(col.get("stretch", False)))
        self._apply_displaycolumns()
        self._paint_headings()
        # 拖动列标题改变左右顺序（只改 displaycolumns，不重画数据，代价极小）
        try:
            tree.bind("<ButtonPress-1>", self._head_press, add="+")
            tree.bind("<B1-Motion>", self._head_motion, add="+")
            tree.bind("<ButtonRelease-1>", self._head_release, add="+")
            tree.bind("<Control-c>", self._copy_selection, add="+")
        except tk.TclError:
            pass

    # -- 表头箭头 ---------------------------------------------------------
    def _paint_headings(self):
        for col in self.columns:
            mark = ""
            if col["id"] == self.sort_column and col.get("sortable", True):
                mark = " ▼" if self.sort_desc else " ▲"
            prefix = "⇢ " if col["id"] == self._drop_target else ""
            self.tree.heading(col["id"], text=prefix + col["title"] + mark)

    # -- 拖动列标题换顺序 --------------------------------------------------
    def _col_id_at(self, column_tag):
        """Treeview 的 identify_column → 当前显示顺序里的列 id。"""
        if not column_tag:
            return ""
        try:
            index = int(str(column_tag).lstrip("#")) - 1
        except (TypeError, ValueError):
            return ""
        if 0 <= index < len(self.visible):
            return self.visible[index]
        return ""

    def _head_press(self, event):
        self._drag = None
        try:
            if self.tree.identify_region(event.x, event.y) != "heading":
                return
        except tk.TclError:
            return
        self._drag = {"tag": self.tree.identify_column(event.x),
                      "x": event.x, "moved": False}

    def _head_motion(self, event):
        drag = getattr(self, "_drag", None)
        if not drag:
            return
        if abs(event.x - drag["x"]) > 6:
            drag["moved"] = True
        if not drag["moved"]:
            return
        try:
            self.tree.configure(cursor="sb_h_double_arrow")
        except tk.TclError:
            pass
        target = self._col_id_at(self.tree.identify_column(event.x))
        src = self._col_id_at(drag.get("tag"))
        if target and target != src and target != self._drop_target:
            self._drop_target = target
            self._paint_headings()

    def _head_release(self, event):
        drag = getattr(self, "_drag", None)
        self._drag = None
        self._drop_target = ""
        try:
            self.tree.configure(cursor="")
        except tk.TclError:
            pass
        self._paint_headings()
        if not drag or not drag.get("moved"):
            return None                 # 没拖动 → 交给原来的点击排序
        src = self._col_id_at(drag.get("tag"))
        dst = self._col_id_at(self.tree.identify_column(event.x))
        if src and dst and src != dst:
            self.move_column(src, dst)
        return "break"                  # 拖动后不要再触发排序

    def move_column(self, src_id, dst_id):
        """把 src 列挪到 dst 列的位置（只改显示顺序，不碰数据/排序）。"""
        try:
            order = [cid for cid in self.visible if cid in self._by_id]
            i = order.index(src_id)
            j = order.index(dst_id)
        except ValueError:
            return False
        if i == j:
            return False
        item = order.pop(i)
        order.insert(j, item)
        self.visible = order
        self._apply_displaycolumns()
        return True

    # -- 列显示 / 隐藏 -----------------------------------------------------
    def _apply_displaycolumns(self):
        ids = [cid for cid in self.visible if cid in self._by_id]
        if not ids:
            ids = [self.columns[0]["id"]]
        try:
            self.tree.configure(displaycolumns=tuple(ids))
        except tk.TclError:
            pass

    def toggle_column(self, column_id):
        if column_id not in self._by_id:
            return False
        if column_id in self.visible:
            if len(self.visible) <= 1:
                return False
            self.visible.remove(column_id)
        else:
            self.visible.append(column_id)
            order = [col["id"] for col in self.columns]
            self.visible.sort(key=lambda cid: order.index(cid))
        self._apply_displaycolumns()
        return True

    def set_visible(self, ids):
        wanted = [cid for cid in (ids or []) if cid in self._by_id]
        if not wanted:
            wanted = [self.columns[0]["id"]]
        self.visible = wanted
        self._apply_displaycolumns()

    # -- 数据 -------------------------------------------------------------
    def set_rows(self, rows, ordered=None):
        self.rows = list(rows or [])
        return self.refresh(ordered)

    def set_query(self, query):
        self.query = query
        self.refresh()

    def sorted_rows(self, rows):
        col = self._by_id.get(self.sort_column) or {}
        return self.order_rows(rows, col.get("key"), self.sort_desc)

    @staticmethod
    def order_rows(rows, field, desc):
        result = list(rows)
        if field is not None:
            result.sort(key=SortTable._sort_key(field), reverse=desc)
        return result

    def sort_by(self, column_id):
        col = self._by_id.get(column_id)
        if col is None or not col.get("sortable", True):
            return
        if column_id == self.sort_column:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_column = column_id
            self.sort_desc = False
        self.refresh()

    @staticmethod
    def _sort_key(key):
        def sort_key(row):
            try:
                value = key(row)
            except Exception:               # 单行坏数据不能把整张表弄崩
                value = None
            # 统一成可比较元组，避免 None / 数字 / 字符串混排时抛 TypeError
            if value is None:
                return (1, 0.0, "")
            if isinstance(value, (int, float)):
                return (0, float(value), "")
            return (0, 0.0, str(value))

        return sort_key

    def _cell_values(self, row):
        values = []
        for col in self.columns:
            fmt = col.get("fmt")
            try:
                values.append("" if fmt is None else str(fmt(row)))
            except Exception:
                values.append("")
        return values

    def _append_chunk(self):
        if self._rendered >= len(self.shown):
            return False
        end = min(len(self.shown), self._rendered + self.chunk)
        for index in range(self._rendered, end):
            row = self.shown[index]
            self.tree.insert("", "end", iid=str(index), values=self._cell_values(row),
                             tags=("odd" if index % 2 else "even",))
        self._rendered = end
        return True

    def refresh(self, ordered=None):
        tree = self.tree
        selection = tree.selection()
        selected = self.shown[int(selection[0])] if selection else None
        children = tree.get_children()
        if children:
            tree.delete(*children)
        rows = ordered if ordered is not None else self.sorted_rows(self.rows)
        words = self.query.casefold().split()
        if words:
            def matches(row):
                text = " ".join(self._cell_values(row)).casefold()
                return all(word in text for word in words)
            rows = [row for row in rows if matches(row)]
        if self.max_rows:
            rows = rows[: self.max_rows]
        self.shown = rows
        self._rendered = 0
        self._append_chunk()
        if selected is not None:
            for i, row in enumerate(self.shown[:self._rendered]):
                if row is selected:
                    tree.selection_set(str(i))
                    break
        self._paint_headings()
        self.tree.after(20, self._fill_viewport)
        return len(self.shown), len(self.shown)

    # -- 滚动到底继续渲染（只缓存少量行，用户滚多少画多少） ------------------
    def _at_bottom(self):
        try:
            first, last = self.tree.yview()
        except Exception:
            return False
        if last >= 0.999:
            return True
        try:
            height = self.tree.winfo_height()
            bbox = self.tree.bbox(str(max(0, self._rendered - 1)))
            if bbox and height and bbox[1] + bbox[3] <= height + 4:
                return True
        except Exception:
            pass
        return False

    def _fill_viewport(self):
        if self._rendered >= len(self.shown):
            return
        if self._at_bottom() and self._append_chunk():
            self.tree.after(16, self._fill_viewport)

    def maybe_more(self, _event=None):
        if self._filling:
            return
        if self._rendered >= len(self.shown):
            return
        self._filling = True
        try:
            if self._at_bottom():
                self._append_chunk()
        finally:
            self._filling = False

    # -- 复制（Ctrl+C） ---------------------------------------------------
    def _copy_selection(self, _event=None):
        """把当前选中的行按制表符复制到剪贴板（不改表格内容）。"""
        try:
            selection = self.tree.selection()
        except Exception:
            return "break"
        if not selection:
            return "break"
        lines = []
        for iid in selection:
            try:
                lines.append("\t".join(str(v) for v in self.tree.item(iid, "values")))
            except Exception:
                continue
        if not lines:
            return "break"
        try:
            self.tree.clipboard_clear()
            self.tree.clipboard_append("\n".join(lines))
        except Exception:
            pass
        return "break"

    # -- CSV --------------------------------------------------------------
    def visible_columns(self):
        # 按用户拖动后的显示顺序（self.visible）输出，CSV 和界面上看到的列顺序一致
        return [self._by_id[cid] for cid in self.visible if cid in self._by_id]

    def csv_headers(self, visible_only=True):
        cols = self.visible_columns() if visible_only else self.columns
        return [col["title"] for col in cols]

    def csv_rows(self, visible_only=True):
        cols = self.visible_columns() if visible_only else self.columns
        out = []
        for row in self.shown:
            values = []
            for col in cols:
                fmt = col.get("fmt")
                try:
                    values.append("" if fmt is None else str(fmt(row)))
                except Exception:
                    values.append("")
            out.append(values)
        return out

    def export_csv(self, path):
        core.write_csv(path, self.csv_headers(), self.csv_rows())
        return len(self.shown)


# ---------------------------------------------------------------------------
# Windows 拖放（WM_DROPFILES）
# ---------------------------------------------------------------------------

WM_DROPFILES = 0x0233
GWL_WNDPROC = -4
GWLP_WNDPROC = -4


def _hdrop_paths(shell32, handle):
    """从一个 HDROP 里取出所有路径。"""
    paths = []
    count = int(shell32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0) or 0)
    for index in range(count):
        length = int(shell32.DragQueryFileW(handle, index, None, 0) or 0)
        if length <= 0:
            continue
        buffer = ctypes.create_unicode_buffer(length + 2)
        got = int(shell32.DragQueryFileW(handle, index, buffer, length + 1) or 0)
        if got and buffer.value:
            paths.append(buffer.value)
    try:
        shell32.DragFinish(handle)
    except Exception:
        pass
    return paths


class DropHook(object):
    """把顶层窗口注册成拖放目标，并把 WM_DROPFILES 转成回调。

    做法（标准 Win32 套路）：
      1. shell32.DragAcceptFiles(hwnd, True)  让窗口接受拖放；
      2. 用 SetWindowLongPtrW(GWLP_WNDPROC) 子类化窗口过程，拦到 WM_DROPFILES；
      3. 取 HDROP 里的路径，用 root.after 排队回 Tk 线程处理；
      4. 其它消息一律 CallWindowProcW 交给原来的窗口过程。

    全程失败也只是一句 reason，“选择文件夹”按钮永远可用。
    """

    def __init__(self, root, on_drop):
        self.ok = False
        self.reason = ""
        self._callback = None           # 必须一直引用，否则窗口过程被 GC 掉直接崩
        self._state = {}
        self._hwnd = 0
        if not CTYPES_OK:
            self.reason = "不是 Windows 或 ctypes 不可用"
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            LR = ctypes.c_ssize_t
            UINT = ctypes.c_uint
            WPARAM = ctypes.c_size_t
            LPARAM = ctypes.c_ssize_t

            # 顶层窗口句柄：Tk 的 winfo_id() 是内容窗口，父窗口才是真正的 Toplevel
            user32.GetParent.argtypes = [LR]
            user32.GetParent.restype = LR
            hwnd = user32.GetParent(int(root.winfo_id())) or int(root.winfo_id())
            if not hwnd:
                self.reason = "拿不到窗口句柄"
                return

            shell32.DragAcceptFiles.argtypes = [LR, ctypes.c_int]
            shell32.DragAcceptFiles.restype = None
            shell32.DragAcceptFiles(hwnd, 1)

            shell32.DragQueryFileW.argtypes = [LR, UINT, ctypes.c_wchar_p, UINT]
            shell32.DragQueryFileW.restype = UINT
            shell32.DragFinish.argtypes = [LR]
            shell32.DragFinish.restype = None

            user32.CallWindowProcW.argtypes = [LR, LR, UINT, WPARAM, LPARAM]
            user32.CallWindowProcW.restype = LR

            state = {"old": 0, "proc": None}
            self._state = state

            def _window_proc(hwnd_, msg, wparam, lparam):
                if msg == WM_DROPFILES:
                    try:
                        paths = _hdrop_paths(shell32, wparam)
                    except Exception:
                        paths = []
                    if paths:
                        try:
                            # 不要在窗口过程里直接跑 tkinter，排队到事件循环
                            root.after(0, lambda: on_drop(paths))
                        except Exception:
                            pass
                    return 0
                old = state.get("old") or 0
                if old:
                    return user32.CallWindowProcW(old, hwnd_, msg, wparam, lparam)
                return 0

            window_proc = ctypes.WINFUNCTYPE(LR, LR, UINT, WPARAM, LPARAM)(_window_proc)
            proc_ptr = ctypes.cast(window_proc, ctypes.c_void_p).value
            if hasattr(user32, "SetWindowLongPtrW"):
                user32.SetWindowLongPtrW.argtypes = [LR, ctypes.c_int, LR]
                user32.SetWindowLongPtrW.restype = LR
                old_proc = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, proc_ptr)
            else:                                   # 32 位 Python 的回退
                user32.SetWindowLongW.argtypes = [LR, ctypes.c_int, LR]
                user32.SetWindowLongW.restype = LR
                old_proc = user32.SetWindowLongW(hwnd, GWL_WNDPROC, proc_ptr)

            state["old"] = int(old_proc or 0)
            state["proc"] = window_proc
            self._callback = window_proc
            self._hwnd = hwnd
            if not state["old"]:
                self.reason = "SetWindowLongPtrW 没有返回旧过程"
                return
            self.ok = True
        except Exception as exc:                    # 任何一步失败都静默降级
            self.ok = False
            self.reason = "%s: %s" % (type(exc).__name__, exc)

    def info(self):
        return "拖放可用" if self.ok else ("拖放不可用（%s）" % (self.reason or "未知原因"))


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

class AnalysisApp(object):
    """主窗口。root 由调用方创建（这样就可以只构建、不进 mainloop 地测试）。"""

    def __init__(self, root, initial_paths=None, enable_drop=True):
        self.root = root
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(_HERE)
        self.settings_path = base / "analysis_settings.json"
        self.settings_stamp = None
        self.jump_text = tk.BooleanVar(root, value=True)
        self._compatible_pages = {}
        self._page_temp = None
        self.roots = []                 # [core.ExportRoot]
        self.chat_enabled = {}          # normkey(chat.folder) -> bool
        self.moments_enabled = {}       # normkey(moments.json) -> bool
        self.iid_state = {}             # Treeview iid -> ("chat"|"moments", 对象)
        self.summary = None             # core.build_analysis() 的结果
        self.messages = []
        self.filtered = []
        self.moments = core.empty_moments()
        self.person_filter = ""
        self.cat_scope_chats = []
        self.scope_labels = []
        self.busy = False
        self.drop_hook = None
        self._task_queue = queue.Queue()
        self._analysis_gen = 0
        self._queue_after = None

        root.title(APP_TITLE)
        root.geometry(APP_GEOMETRY)
        root.minsize(*APP_MIN_SIZE)
        self._init_style()
        self._build_ui()
        self._install_copy_menus()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if enable_drop:
            try:
                root.update_idletasks()         # 先把 HWND 建出来，拖放钩子才有窗口可挂
            except Exception:
                pass
            self.drop_hook = DropHook(root, self.on_drop_paths)
        self._set_status("拖入导出文件夹，或点“选择文件夹…”。" + self._drop_hint())
        self._poll_tasks()
        if initial_paths:
            self.add_paths(initial_paths)

    # -- 复制界面文字 ------------------------------------------------------
    def _copy_to_clipboard(self, text):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(text or ""))
            self.root.update_idletasks()
            self._set_status("已复制到剪贴板")
        except Exception:
            pass

    def _install_copy_menus(self):
        """按钮 / 勾选框 / 分组标题也支持右键复制（标签本身已可选中）。"""
        def on_menu(event):
            widget = event.widget
            if isinstance(widget, (tk.Text, ttk.Entry, ttk.Combobox, ttk.Treeview,
                                   ttk.Spinbox, tk.Menu)):
                return
            try:
                text = str(widget.cget("text") or "")
            except Exception:
                return
            if not text:
                return
            menu = tk.Menu(self.root, tearoff=0)
            menu.add_command(label="复制这段文字", command=lambda t=text:
                             self._copy_to_clipboard(t))
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    menu.grab_release()
                except Exception:
                    pass
        try:
            self.root.bind_all("<Button-3>", on_menu, add="+")
        except Exception:
            pass

    # -- 外观 -------------------------------------------------------------
    def _init_style(self):
        style = ttk.Style(self.root)
        for theme in ("vista", "winnative", "clam", "default"):
            try:
                style.theme_use(theme)
                break
            except tk.TclError:
                continue
        families = set()
        try:
            families = set(tkfont.families(self.root))
        except Exception:
            pass
        family = "Microsoft YaHei UI"
        if family not in families:
            family = "Microsoft YaHei"
        if family not in families:
            family = "TkDefaultFont"
        base = (family, 9)
        style.configure(".", font=base)
        style.configure("Treeview", font=base, rowheight=22)
        style.configure("Treeview.Heading", font=(family, 9, "bold"))
        style.configure("Head.TLabel", font=(family, 10, "bold"))
        style.configure("Hint.TLabel", foreground="#666666")
        style.configure("Warn.TLabel", foreground="#b45309")
        self.root.option_add("*Font", base)

    # -- 布局 -------------------------------------------------------------
    def _build_ui(self):
        root = self.root

        bar = ttk.Frame(root, padding=(8, 6, 8, 4))
        bar.pack(side="top", fill="x")
        ttk.Button(bar, text="选择文件夹…", command=self.choose_folder).pack(side="left")
        ttk.Button(bar, text="移除选中", command=self.remove_selected).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="清空列表", command=self.clear_all).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="重新分析", command=self.analyse).pack(side="left")
        ttk.Button(bar, text="导出当前列表 CSV",
                   command=self.export_messages_csv).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="（文件夹也可以直接拖进窗口）",
                  style="Hint.TLabel").pack(side="left", padx=12)

        self.status_var = tk.StringVar(value="")
        self.status_bar = ttk.Frame(root)
        self.status_bar.pack(side="bottom", fill="x")
        self.import_progress = ttk.Progressbar(self.status_bar, length=130)
        ttk.Label(self.status_bar, textvariable=self.status_var, anchor="w", relief="sunken",
                  padding=(8, 3)).pack(side="left", fill="x", expand=True)

        paned = ttk.Panedwindow(root, orient="horizontal")
        paned.pack(side="top", fill="both", expand=True, padx=8, pady=(0, 6))

        left = ttk.Frame(paned)
        self.nb = right = ttk.Notebook(paned)
        paned.add(left, weight=1)
        paned.add(right, weight=4)
        self._build_source_panel(left)

        self.chat_nb = ttk.Notebook(right)
        self.moments_nb = ttk.Notebook(right)
        right.add(self.chat_nb, text="聊天记录")
        right.add(self.moments_nb, text="朋友圈")
        self.tab_overview = ttk.Frame(self.chat_nb, padding=6)
        self.tab_daily = ttk.Frame(self.chat_nb, padding=6)
        self.tab_sender = ttk.Frame(self.chat_nb, padding=6)
        self.tab_category = ttk.Frame(self.chat_nb, padding=6)
        self.tab_messages = ttk.Frame(self.chat_nb, padding=6)
        self.tab_moments = ttk.Frame(self.moments_nb, padding=6)
        self.tab_relations = ttk.Frame(self.moments_nb, padding=6)
        self.chat_nb.add(self.tab_overview, text="概览")
        self.chat_nb.add(self.tab_messages, text="消息列表")
        self.chat_nb.add(self.tab_daily, text="每日与时段")
        self.chat_nb.add(self.tab_sender, text="发送者与互动")
        self.chat_nb.add(self.tab_category, text="消息类别统计")
        self.moments_nb.add(self.tab_moments, text="数据列表")
        self.moments_nb.add(self.tab_relations, text="关系")

        self._build_overview_tab()
        self._build_daily_tab()
        self._build_sender_tab()
        self._build_category_tab()
        self._build_messages_tab()
        self._build_moments_tab()
        self._build_relations_tab()
        self._build_activity(right)
        settings = ttk.Frame(right, padding=12)
        right.add(settings, text="设置")
        ttk.Checkbutton(settings, text="跳转文本消息时打开导出的 HTML 并定位",
                        variable=self.jump_text, command=self._save_settings).pack(anchor="w")
        ttk.Label(settings, text=str(self.settings_path)).pack(anchor="w", pady=6)
        self._watch_settings()

        self.root.bind("<Control-o>", lambda _e: self.choose_folder())

    def _save_settings(self):
        try:
            settings = self._read_settings() if self.settings_path.exists() else {}
            settings["open_text_html"] = self.jump_text.get()
            with tempfile.NamedTemporaryFile("w", dir=self.settings_path.parent, delete=False,
                                             encoding="utf-8") as out:
                json.dump(settings, out, ensure_ascii=False, indent=2)
                out.write("\n")
            os.replace(out.name, self.settings_path)
            self.settings_stamp = None
        except (ValueError, OSError) as exc:
            self._set_status(fail_text("设置保存失败", exc))
            self.settings_stamp = None

    def _read_settings(self):
        config = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict) or not isinstance(config.get("open_text_html", True), bool):
            raise ValueError("open_text_html 必须是 true 或 false")
        return config

    def _watch_settings(self):
        try:
            if not self.settings_path.exists():
                self._save_settings()
            stamp = self.settings_path.stat().st_mtime_ns
            if stamp != self.settings_stamp:
                self.settings_stamp = stamp
                self.jump_text.set(self._read_settings().get("open_text_html", True))
        except (ValueError, OSError) as exc:
            self._set_status(fail_text("无法读取设置", exc))
        self._settings_after = self.root.after(800, self._watch_settings)

    def _build_activity(self, notebook):
        panes = ttk.Panedwindow(notebook, orient="horizontal")
        notebook.add(panes, text="活跃")
        def columns(spec):
            return [dict(id=key, title=title, width=width,
                         key=lambda row, k=key: row[k],
                         fmt=lambda row, k=key: core.fmt_datetime(row[k]) if k == "ts" else row[k])
                    for key, title, width in spec]
        contacts = columns([("name","联系人",130), ("username","账号",140),
                            ("chat","聊天记录",80), ("moments","朋友圈记录",95)])
        events = columns([("ts","时间",155), ("kind","行为",100),
                          ("source","会话或动态作者",150), ("detail","内容",360)])
        left, tree, self.active_people = self._make_table(panes, contacts, title="联系人")
        right, _, self.active_events = self._make_table(panes, events, sort_column="ts",
                                                        desc=True, title="最近活动")
        panes.add(left, weight=2)
        panes.add(right, weight=3)
        self._history = {}
        tree.bind("<<TreeviewSelect>>", self._select_active)

    def _select_active(self, _event=None):
        selected = self.active_people.tree.selection()
        key = self.active_people.shown[int(selected[0])]["key"] if selected else None
        rows = self._history.get(key, [])
        ordered = rows if (self.active_events.sort_column == "ts" and self.active_events.sort_desc) else None
        self.active_events.set_rows(rows, ordered=ordered)

    def _open_html(self, page, fragment, moments=False):
        path = Path(page)
        if not path.is_file() or path.suffix.lower() != ".html":
            self._set_status("找不到导出页面：" + str(path))
            return
        try:
            if moments or fragment.startswith("i"):
                stamp = path.stat().st_mtime_ns
                cached = self._compatible_pages.get(path)
                if not cached or cached[0] != stamp:
                    source = path.read_text(encoding="utf-8-sig")
                    if moments:
                        updated = enable_moments_links(source)
                    else:
                        marker = "function revealHash(){"
                        jump = "var m=/^#i(\\d+)$/.exec(location.hash); if(m){ revealLocal(+m[1]); return true; }"
                        updated = source if "h.idx != null" in source else source.replace(
                            marker, marker + jump, 1)
                    dest = path
                    if updated != source:
                        if self._page_temp is None:
                            self._page_temp = tempfile.TemporaryDirectory(prefix="wechat-analysis-")
                        base = '<base href="' + html.escape(path.parent.as_uri() + "/", quote=True) + '">'
                        with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8",
                                                         dir=self._page_temp.name, delete=False) as out:
                            out.write(updated.replace("<head>", "<head>" + base, 1))
                            dest = Path(out.name)
                    cached = self._compatible_pages[path] = (stamp, dest)
                path = cached[1]
            if not webbrowser.open(path.resolve().as_uri() + "#" + fragment):
                self._set_status("无法启动默认浏览器")
        except (ValueError, OSError) as exc:
            self._set_status(fail_text("打开导出页面失败", exc))

    def _open_interaction(self, table):
        selected = table.tree.selection()
        if selected:
            target = table.shown[int(selected[0])].get("target")
            if target:
                self._open_html(Path(target[0]) / "index.html", target[1], moments=True)

    def _build_source_panel(self, parent):
        box = ttk.LabelFrame(parent, text="数据源", padding=6)
        box.pack(fill="both", expand=True)

        buttons = ttk.Frame(box)
        buttons.pack(side="bottom", fill="x", pady=(6, 0))
        ttk.Button(buttons, text="移除", command=self.remove_selected).pack(side="left")
        ttk.Button(buttons, text="清空", command=self.clear_all).pack(side="left", padx=6)
        ttk.Label(box, text="点“选”列勾选参与分析", style="Hint.TLabel").pack(
            side="bottom", anchor="w")

        search = ttk.Frame(box)
        search.pack(side="top", fill="x", pady=(0, 4))
        ttk.Label(search, text="搜索").pack(side="left")
        self.var_source_search = tk.StringVar()
        source_entry = ttk.Entry(search, textvariable=self.var_source_search)
        source_entry.pack(side="left", fill="x", expand=True, padx=(4, 0))
        self.var_source_search.trace_add("write", lambda *_: self._refresh_folder_tree())
        ttk.Button(search, text="×", width=3,
                   command=lambda: self.var_source_search.set("")).pack(side="left", padx=(4, 0))

        holder = ttk.Frame(box)
        holder.pack(side="top", fill="both", expand=True)
        self.folder_tree = ExpandableTree(
            holder, columns=("sel", "name", "info"), show="headings",
            selectmode="browse", height=18)
        self._source_sort = ("", False)
        source_columns = [dict(id=cid, title=title, width=width, fmt=lambda iid, c=cid:
                               self.folder_tree.set(iid, c)) for cid, title, width in
                          (("sel", "选", 34), ("name", "名称", 120), ("info", "内容", 140))]
        self.source_table = SortTable(self.folder_tree, source_columns)
        self.folder_tree.bind("<Button-3>", lambda event: self._table_context(self.source_table, event))
        for cid, label in (("sel", "选"), ("name", "名称"), ("info", "内容")):
            self.folder_tree.heading(cid, text=label, command=lambda c=cid: self._sort_sources(c))
        self.folder_tree.column("sel", width=34, anchor="center", stretch=False)
        self.folder_tree.column("name", width=120, anchor="w")
        self.folder_tree.column("info", width=140, anchor="w")
        vsb = ttk.Scrollbar(holder, orient="vertical", command=self.folder_tree.yview)
        self.folder_tree.configure(yscrollcommand=vsb.set)
        hsb = ttk.Scrollbar(holder, orient="horizontal", command=self.folder_tree.xview)
        self.folder_tree.configure(xscrollcommand=hsb.set)
        hsb.pack(side="bottom", fill="x")
        self.folder_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.folder_tree.tag_configure("root", font=("Microsoft YaHei UI", 9, "bold"))
        self.folder_tree.bind("<Button-1>", self._on_folder_click, add="+")
        self.folder_tree.bind("<Delete>", lambda _e: self.remove_selected())

    # -- 表格/文本框工厂 ---------------------------------------------------
    def _make_table(self, parent, columns, max_rows=0, sort_column=None, desc=False,
                    height=12, title=""):
        frame = ttk.Frame(parent)
        ids = [col["id"] for col in columns]
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew")
        if title:
            ttk.Label(toolbar, text=title, style="Head.TLabel").pack(side="left")
        tree = ExpandableTree(frame, columns=ids, show="headings",
                            selectmode="browse", height=height)
        table = SortTable(tree, columns, max_rows=max_rows,
                          sort_column=sort_column, sort_desc=desc)
        ttk.Label(toolbar, text="搜索").pack(side="left", padx=(4, 0))
        search = tk.StringVar(toolbar)
        ttk.Entry(toolbar, textvariable=search, width=17).pack(side="left", padx=4)
        ttk.Button(toolbar, text="×", width=3, command=lambda: search.set("")).pack(side="left")
        search.trace_add("write", lambda *_: table.set_query(search.get()))
        vsb = ttk.Scrollbar(frame, orient="vertical",
                            command=lambda *a: (tree.yview(*a), table.maybe_more()))
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)
        tree.tag_configure("odd", background="#f6f8fb")
        tree.tag_configure("even", background="#ffffff")
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>", "<KeyRelease>"):
            try:
                tree.bind(event, lambda _e, t=table: t.tree.after_idle(t.maybe_more), add="+")
            except tk.TclError:
                pass
        tree.bind("<Button-3>", lambda event, t=table: self._table_context(t, event))
        return frame, tree, table

    def _export_table_csv(self, table, default="表格"):
        if not table or not table.shown:
            try:
                messagebox.showinfo(APP_TITLE, "这张表还没有数据。")
            except Exception:
                self._set_status("这张表还没有数据。")
            return
        try:
            path = filedialog.asksaveasfilename(
                title="导出这张表",
                defaultextension=".csv",
                filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
                initialfile="%s_%s.csv" % (default,
                                           _dt.datetime.now().strftime("%Y%m%d_%H%M%S")))
        except Exception as exc:
            self._set_status(fail_text("保存对话框失败", exc))
            return
        if not path:
            return
        try:
            count = table.export_csv(path)
        except Exception as exc:
            try:
                messagebox.showerror(APP_TITLE, fail_text("导出失败", exc))
            except Exception:
                self._set_status(fail_text("导出失败", exc))
            return
        self._set_status("已导出 %s 行到 %s（UTF-8 BOM）" % (core.fmt_num(count), path))

    def _table_context(self, table, event):
        """列标题右键：显示/隐藏列；表格任意位置右键：导出 CSV。"""
        tree = table.tree
        region = ""
        try:
            region = tree.identify_region(event.x, event.y)
        except Exception:
            region = ""
        menu = getattr(table, "_context_menu", None)
        if menu is None:
            menu = table._context_menu = tk.Menu(tree, tearoff=0)
            table._context_vars = {c["id"]: tk.BooleanVar(tree) for c in table.columns}
        menu.delete(0, "end")
        if region == "heading":
            for col in table.columns:
                var = table._context_vars[col["id"]]
                var.set(col["id"] in table.visible)
                menu.add_checkbutton(
                    label=col["title"], variable=var,
                    command=lambda cid=col["id"], v=var: self._toggle_table_column(table, cid, v))
            menu.add_separator()
            menu.add_command(label="全部显示", command=lambda: self._show_all_columns(table))
            menu.add_separator()
        tree.add_row_action(menu, event)
        menu.add_command(label="导出 CSV…",
                         command=lambda: self._export_table_csv(table, "表格"))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _toggle_table_column(self, table, column_id, var):
        if var.get():
            table.set_visible(table.visible + [column_id])
        elif len(table.visible) > 1:
            table.set_visible([cid for cid in table.visible if cid != column_id])
        var.set(column_id in table.visible)

    def _show_all_columns(self, table):
        table.set_visible([col["id"] for col in table.columns])

    def _make_text(self, parent, height=10):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        text = tk.Text(frame, height=height, wrap="none", relief="flat",
                       font=("Consolas", 9), background="#ffffff",
                       borderwidth=1, highlightthickness=0)
        vsb = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=vsb.set, state="disabled")
        text.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        return text

    @staticmethod
    def _set_text(widget, content):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        if content:
            widget.insert("1.0", content)
        widget.configure(state="disabled")

    # -- 各标签页 ----------------------------------------------------------
    def _build_overview_tab(self):
        frm = self.tab_overview
        self.overview_head = ttk.Label(
            frm, text="还没有数据源。点“选择文件夹…”，或把导出文件夹拖进窗口。",
            style="Head.TLabel", wraplength=1180, justify="left")
        self.overview_head.pack(anchor="w", pady=(0, 6))
        frame, self.overview_tree, self.overview_table = self._make_table(
            frm, OVERVIEW_COLUMNS, sort_column="count", desc=True, height=16)
        frame.pack(fill="both", expand=True)

    def _build_daily_tab(self):
        frm = self.tab_daily
        frm.rowconfigure(0, weight=1)
        frm.columnconfigure(0, weight=3)
        frm.columnconfigure(1, weight=2)
        left = ttk.LabelFrame(frm, text="每日条数", padding=4)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        frame, self.daily_tree, self.daily_table = self._make_table(
            left, DAILY_COLUMNS, sort_column="date", height=20)
        frame.pack(fill="both", expand=True)
        right = ttk.Frame(frm)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(0, weight=3)
        right.rowconfigure(1, weight=2)
        right.columnconfigure(0, weight=1)
        hour_box = ttk.LabelFrame(right, text="24 小时分布", padding=4)
        hour_box.grid(row=0, column=0, sticky="nsew", pady=(0, 6))
        self.hour_text = self._make_text(hour_box, height=12)
        week_box = ttk.LabelFrame(right, text="星期分布", padding=4)
        week_box.grid(row=1, column=0, sticky="nsew")
        self.week_text = self._make_text(week_box, height=8)

    def _build_sender_tab(self):
        frm = self.tab_sender
        frm.rowconfigure(0, weight=1)
        frm.columnconfigure(0, weight=2)
        frm.columnconfigure(1, weight=3)
        left = ttk.LabelFrame(frm, text="发送者排行（点一行，右侧看这个人的互动）", padding=4)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        frame, self.sender_tree, self.sender_table = self._make_table(
            left, SENDER_COLUMNS, sort_column="count", desc=True, height=18)
        frame.pack(fill="both", expand=True)

        right = ttk.Notebook(frm)
        self.sender_nb = right
        right.grid(row=0, column=1, sticky="nsew")
        self.tab_interval = ttk.Frame(right, padding=4)
        self.tab_initiator = ttk.Frame(right, padding=4)
        self.tab_ender = ttk.Frame(right, padding=4)
        right.add(self.tab_interval, text="消息间隔")
        right.add(self.tab_initiator, text="对话发起轮次")
        right.add(self.tab_ender, text="对话结束轮次")

        # ---------------- 消息间隔 ----------------
        box = self.tab_interval
        box.rowconfigure(2, weight=3)
        box.rowconfigure(3, weight=2)
        box.columnconfigure(0, weight=1)
        top = ttk.Frame(box)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(top, text="选中发送者：").pack(side="left")
        self.interval_sender = tk.StringVar(value="（还没选）")
        ttk.Label(top, textvariable=self.interval_sender, style="Head.TLabel").pack(side="left")
        ttk.Label(top, text="　组距").pack(side="left")
        self.var_bin = tk.StringVar(value="5")
        ttk.Entry(top, textvariable=self.var_bin, width=8).pack(side="left", padx=4)
        self.var_bin_unit = tk.StringVar(value="分钟")
        bin_unit = ttk.Combobox(top, textvariable=self.var_bin_unit, values=("分钟", "秒"),
                                state="readonly", width=6)
        bin_unit.pack(side="left")
        bin_unit.bind("<<ComboboxSelected>>", lambda _e: self.refresh_sender_interval())
        ttk.Button(top, text="刷新", command=self.refresh_sender_interval).pack(
            side="left", padx=6)
        ttk.Label(top, text="　间隔 = 每条消息与上一条消息（任何人）的时间差，"
                            "直方图按组距分桶", style="Hint.TLabel").pack(side="left")

        self.interval_info = ttk.Label(box, text="在上面选一个发送者。", style="Hint.TLabel")
        self.interval_info.grid(row=1, column=0, sticky="w", pady=(0, 4))
        frm1, self.interval_tree, self.interval_table = self._make_table(
            box, INTERVAL_COLUMNS, sort_column="time", desc=False, height=12)
        frm1.grid(row=2, column=0, sticky="nsew")
        hist_box = ttk.LabelFrame(box, text="间隔频数分布（直方图）", padding=4)
        hist_box.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        frm2, self.hist_tree, self.hist_table = self._make_table(
            hist_box, HIST_COLUMNS, sort_column="label", desc=False, height=8)
        frm2.pack(fill="both", expand=True)

        # ---------------- 对话发起轮次 ----------------
        box2 = self.tab_initiator
        box2.rowconfigure(2, weight=1)
        box2.rowconfigure(3, weight=1)
        box2.columnconfigure(0, weight=1)
        top2 = ttk.Frame(box2)
        top2.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(top2, text="消息间隔小于").pack(side="left")
        self.var_gap_m = tk.StringVar(value="5")
        ttk.Entry(top2, textvariable=self.var_gap_m, width=8).pack(side="left", padx=4)
        self.var_gap_unit = tk.StringVar(value="分钟")
        gap_unit = ttk.Combobox(top2, textvariable=self.var_gap_unit,
                                values=("分钟", "秒"), state="readonly", width=6)
        gap_unit.pack(side="left")
        ttk.Label(top2, text="算同一段对话").pack(side="left", padx=(4, 0))
        ttk.Button(top2, text="重新统计", command=self.refresh_initiators).pack(
            side="left", padx=8)
        ttk.Label(top2, text="每段对话的第一条消息的发送者 = 发起者",
                  style="Hint.TLabel").pack(side="left")
        self.initiator_info = ttk.Label(box2, text="", style="Hint.TLabel")
        self.initiator_info.grid(row=1, column=0, sticky="w", pady=(0, 4))
        frm3, self.initiator_tree, self.initiator_table = self._make_table(
            box2, INITIATOR_COLUMNS, sort_column="count", desc=True, height=12,
            title="轮次统计")
        frm3.grid(row=2, column=0, sticky="nsew")
        # 对话明细：和上面的发起者统计表同形式、同高度；全部段落都在表里（分块绘制）
        frm4, self.initiator_sessions_tree, self.initiator_sessions_table = self._make_table(
            box2, INITIATOR_SESSION_COLUMNS, sort_column="span", desc=True, height=12,
            title="对话明细")
        frm4.grid(row=3, column=0, sticky="nsew", pady=(6, 0))

        self.sender_tree.bind("<<TreeviewSelect>>",
                              lambda _e: self.refresh_sender_interval())
        gap_unit.bind("<<ComboboxSelected>>", lambda _e: self.refresh_initiators())

        # ---------------- 对话结束轮次 ----------------
        box3 = self.tab_ender
        box3.rowconfigure(2, weight=1)
        box3.rowconfigure(3, weight=1)
        box3.columnconfigure(0, weight=1)
        top3 = ttk.Frame(box3)
        top3.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(top3, text="消息间隔小于").pack(side="left")
        self.var_gap_m_end = tk.StringVar(value="5")
        ttk.Entry(top3, textvariable=self.var_gap_m_end, width=8).pack(side="left", padx=4)
        self.var_gap_unit_end = tk.StringVar(value="分钟")
        gap_unit_end = ttk.Combobox(top3, textvariable=self.var_gap_unit_end,
                                    values=("分钟", "秒"), state="readonly", width=6)
        gap_unit_end.pack(side="left")
        ttk.Label(top3, text="算同一段对话").pack(side="left", padx=(4, 0))
        ttk.Button(top3, text="重新统计", command=self.refresh_enders).pack(
            side="left", padx=8)
        ttk.Label(top3, text="每段对话的最后一条消息的发送者 = 结束者",
                  style="Hint.TLabel").pack(side="left")
        self.ender_info = ttk.Label(box3, text="", style="Hint.TLabel")
        self.ender_info.grid(row=1, column=0, sticky="w", pady=(0, 4))
        frm5, self.ender_tree, self.ender_table = self._make_table(
            box3, ENDER_COLUMNS, sort_column="count", desc=True, height=12,
            title="轮次统计")
        frm5.grid(row=2, column=0, sticky="nsew")
        frm6, self.ender_sessions_tree, self.ender_sessions_table = self._make_table(
            box3, ENDER_SESSION_COLUMNS, sort_column="span", desc=True, height=12,
            title="对话明细")
        frm6.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        gap_unit_end.bind("<<ComboboxSelected>>", lambda _e: self.refresh_enders())

    @staticmethod
    def _dur_text(value):
        try:
            text = core.fmt_dur(value)
        except Exception:
            text = ""
        return text or "0.0″"

    def refresh_sender_interval(self, event=None):
        """发送者排行里选中的发送者 → 每条消息间隔 + 直方图。"""
        sender = ""
        selection = self.sender_tree.selection()
        if selection:
            try:
                index = int(selection[0])
            except (TypeError, ValueError):
                index = -1
            shown = self.sender_table.shown
            if 0 <= index < len(shown):
                sender = shown[index].get("name") or ""
        if not sender:
            self.interval_sender.set("（还没选）")
            self.interval_info.configure(text="在上面选一个发送者。")
            self.interval_table.set_rows([])
            self.hist_table.set_rows([])
            return
        try:
            rows, gaps, stats = core.sender_interval_rows(self.messages, sender)
        except Exception as exc:
            rows, gaps, stats = [], [], {}
            self._set_status(fail_text("间隔统计失败", exc))
        self.interval_sender.set(sender)
        self.interval_table.set_rows(rows)
        try:
            hist = core.interval_histogram(gaps, self.var_bin.get(), self.var_bin_unit.get())
        except Exception:
            hist = []
        self.hist_table.set_rows(hist)
        if not rows:
            self.interval_info.configure(text="这个发送者没有可统计的消息。")
            return
        self.interval_info.configure(text=(
            "消息 %s 条 · 可算间隔 %s 个 · 平均 %s · 中位数 %s · 最短 %s · 最长 %s"
            % (core.fmt_num(stats.get("count", 0)), core.fmt_num(stats.get("gaps", 0)),
               self._dur_text(stats.get("avg", 0)),
               self._dur_text(stats.get("median", 0)),
               self._dur_text(stats.get("min", 0)),
               self._dur_text(stats.get("max", 0)))))

    def refresh_initiators(self, event=None, prepared=None):
        """按 m 分钟（或秒）切段，统计谁先发起对话；明细也进表格（全部段落）。"""
        try:
            if prepared is None:
                rows, stats = core.initiator_rows(self.messages, self.var_gap_m.get(),
                                                  self.var_gap_unit.get())
                detail = core.session_detail_rows(stats.get("sessions_detail"), "initiator")
            else:
                rows, stats, detail = prepared
        except Exception as exc:
            rows, stats, detail = [], {}, []
            self._set_status(fail_text("发起轮次统计失败", exc))
        self.initiator_table.set_rows(rows)
        sessions = stats.get("sessions_detail") or []
        self.initiator_sessions_table.set_rows(detail)
        if not sessions:
            self.initiator_info.configure(text="没有可统计的消息。")
            return
        self.initiator_info.configure(text=(
            "共 %s 段对话 · 阈值 %s 秒 · 平均每段 %s 条（明细表显示全部 %s 段）"
            % (core.fmt_num(stats.get("sessions", 0)),
               core.fmt_num(int(stats.get("gap_seconds", 0))),
               core.fmt_num(round(stats.get("avg_messages", 0.0), 1)),
               core.fmt_num(len(sessions)))))

    def refresh_enders(self, event=None, prepared=None):
        """按同样的间隔切段，统计每段对话最后一条消息的发送者（结束者）。"""
        try:
            if prepared is None:
                rows, stats = core.ender_rows(self.messages, self.var_gap_m_end.get(),
                                              self.var_gap_unit_end.get())
                detail = core.session_detail_rows(stats.get("sessions_detail"), "ender")
            else:
                rows, stats, detail = prepared
        except Exception as exc:
            rows, stats, detail = [], {}, []
            self._set_status(fail_text("结束轮次统计失败", exc))
        self.ender_table.set_rows(rows)
        sessions = stats.get("sessions_detail") or []
        self.ender_sessions_table.set_rows(detail)
        if not sessions:
            self.ender_info.configure(text="没有可统计的消息。")
            return
        self.ender_info.configure(text=(
            "共 %s 段对话 · 阈值 %s 秒 · 平均每段 %s 条（明细表显示全部 %s 段）"
            % (core.fmt_num(stats.get("sessions", 0)),
               core.fmt_num(int(stats.get("gap_seconds", 0))),
               core.fmt_num(round(stats.get("avg_messages", 0.0), 1)),
               core.fmt_num(len(sessions)))))

    def _build_category_tab(self):
        frm = self.tab_category
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(2, weight=1)
        top = ttk.Frame(frm)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(top, text="分析范围：").pack(side="left")
        self.var_cat_scope = tk.StringVar(value="全部会话（合并）")
        self.cmb_cat_scope = ttk.Combobox(
            top, textvariable=self.var_cat_scope, state="readonly", width=26,
            values=["全部会话（合并）"])
        self.cmb_cat_scope.pack(side="left")
        self.cmb_cat_scope.bind("<<ComboboxSelected>>", lambda _e: self.refresh_categories())
        ttk.Label(top, text="“本机没有 / 仅缩略图”是真实缺失，不是没统计",
                  style="Hint.TLabel").pack(side="left", padx=10)
        self.cat_head = ttk.Label(frm, text="", style="Head.TLabel",
                                  wraplength=1180, justify="left")
        self.cat_head.grid(row=1, column=0, sticky="w", pady=(0, 4))

        paned = ttk.Panedwindow(frm, orient="vertical")
        paned.grid(row=2, column=0, sticky="nsew")
        cat_box = ttk.LabelFrame(paned, text="消息类别", padding=4)
        frame, self.cat_tree, self.cat_table = self._make_table(
            cat_box, CATEGORY_COLUMNS, sort_column="total", desc=True, height=14)
        frame.pack(fill="both", expand=True)
        kind_box = ttk.LabelFrame(paned, text="原始类型分布（记录里的 k 字段）", padding=4)
        frame2, self.kind_tree, self.kind_table = self._make_table(
            kind_box, KIND_COLUMNS, sort_column="count", desc=True, height=8)
        frame2.pack(fill="both", expand=True)
        paned.add(cat_box, weight=3)
        paned.add(kind_box, weight=2)

        self.cat_note = ttk.Label(frm, text="", style="Hint.TLabel",
                                  wraplength=1180, justify="left")
        self.cat_note.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self._cat_default_note = ""
        self.cat_tree.bind("<<TreeviewSelect>>",
                           lambda _e: self.show_category_remark())

    def _build_messages_tab(self):
        frm = self.tab_messages
        box = ttk.LabelFrame(frm, text="筛选", padding=6)
        box.pack(fill="x")
        box.columnconfigure(3, weight=1)

        # 第一行：类别 / 关键词 / 状态 / 实况
        ttk.Label(box, text="类别").grid(row=0, column=0, sticky="w")
        self.var_cat = tk.StringVar(value=CATEGORY_CHOICES[0])
        combo_cat = ttk.Combobox(box, textvariable=self.var_cat, values=CATEGORY_CHOICES,
                                 state="readonly", width=11)
        combo_cat.grid(row=0, column=1, sticky="w", padx=(4, 12))
        ttk.Label(box, text="关键词").grid(row=0, column=2, sticky="w")
        self.var_keyword = tk.StringVar()
        keyword = ttk.Entry(box, textvariable=self.var_keyword, width=30)
        keyword.grid(row=0, column=3, sticky="we", padx=(4, 12))
        ttk.Label(box, text="状态").grid(row=0, column=4, sticky="w")
        self.var_status = tk.StringVar(value=STATUS_FILTERS[0])
        combo_status = ttk.Combobox(box, textvariable=self.var_status, values=STATUS_FILTERS,
                                    state="readonly", width=10)
        combo_status.grid(row=0, column=5, sticky="w", padx=(4, 12))
        ttk.Label(box, text="实况（图片）").grid(row=0, column=6, sticky="w")
        self.var_live = tk.StringVar(value=LIVE_FILTERS[0])
        combo_live = ttk.Combobox(box, textvariable=self.var_live, values=LIVE_FILTERS,
                                  state="readonly", width=12)
        combo_live.grid(row=0, column=7, sticky="w", padx=(4, 0))

        # 第二行：日期范围 / 语音时长 / 视频时长
        ttk.Label(box, text="日期").grid(row=1, column=0, sticky="w", pady=(6, 0))
        date_box = ttk.Frame(box)
        date_box.grid(row=1, column=1, columnspan=3, sticky="w", pady=(6, 0))
        self.var_date_from = tk.StringVar()
        self.var_date_to = tk.StringVar()
        date_from = ttk.Entry(date_box, textvariable=self.var_date_from, width=11)
        date_from.pack(side="left")
        ttk.Label(date_box, text=" ~ ").pack(side="left")
        date_to = ttk.Entry(date_box, textvariable=self.var_date_to, width=11)
        date_to.pack(side="left")
        ttk.Label(date_box, text="（2026-01-02 或 20260102）",
                  style="Hint.TLabel").pack(side="left", padx=6)
        ttk.Label(box, text="语音时长").grid(row=1, column=4, sticky="w", pady=(6, 0))
        self.var_voice_len = tk.StringVar()
        voice_len = ttk.Entry(box, textvariable=self.var_voice_len, width=10)
        voice_len.grid(row=1, column=5, sticky="w", padx=(4, 12), pady=(6, 0))
        ttk.Label(box, text="视频时长").grid(row=1, column=6, sticky="w", pady=(6, 0))
        self.var_video_len = tk.StringVar()
        video_len = ttk.Entry(box, textvariable=self.var_video_len, width=10)
        video_len.grid(row=1, column=7, sticky="w", padx=(4, 0), pady=(6, 0))

        # 第三行：按钮 + 提示
        actions = ttk.Frame(box)
        actions.grid(row=2, column=0, columnspan=8, sticky="we", pady=(8, 0))
        ttk.Button(actions, text="应用筛选", command=self.apply_filters).pack(side="left")
        ttk.Button(actions, text="重置", command=self.reset_filters).pack(side="left", padx=6)
        ttk.Button(actions, text="导出当前列表 CSV",
                   command=self.export_messages_csv).pack(side="left")
        ttk.Label(actions, text=" 时长填 2 即按文本包含匹配，也可 >5 / <3",
                  style="Hint.TLabel").pack(side="left", padx=10)
        self.live_note = ttk.Label(actions, text="", style="Warn.TLabel")
        self.live_note.pack(side="left", padx=6)

        # 下拉框一变就重新筛选；输入框回车也重新筛选
        for combo in (combo_cat, combo_status, combo_live):
            combo.bind("<<ComboboxSelected>>", lambda _e: self.apply_filters())
        for entry in (keyword, date_from, date_to, voice_len, video_len):
            entry.bind("<Return>", lambda _e: self.apply_filters())

        frame, self.msg_tree, self.msg_table = self._make_table(
            frm, MESSAGE_COLUMNS, max_rows=LIST_MAX_ROWS,
            sort_column="t", desc=True, height=18)
        frame.pack(fill="both", expand=True, pady=(8, 4))
        self.msg_info = ttk.Label(
            frm, text="还没有消息。添加导出文件夹后会自动解析。", style="Hint.TLabel")
        self.msg_info.pack(anchor="w")
        self.msg_tree.row_action = self.open_message
        self.msg_tree.bind("<Return>", self.open_message)

    def _build_moments_tab(self):
        frm = self.tab_moments
        top = ttk.Frame(frm)
        top.pack(fill="x", pady=(0, 4))
        ttk.Button(top, text="打开朋友圈页面", command=self.open_moments_page).pack(side="left")
        ttk.Button(top, text="显示全部人物",
                   command=self.clear_person_filter).pack(side="left", padx=6)
        ttk.Label(top, text="搜索互动").pack(side="left", padx=(10, 4))
        self.var_moment_search = tk.StringVar()
        moment_search = ttk.Entry(top, textvariable=self.var_moment_search, width=24)
        moment_search.pack(side="left")
        moment_search.bind("<KeyRelease>", lambda _e: self.refresh_moment_events())
        ttk.Button(top, text="×", width=3,
                   command=lambda: (self.var_moment_search.set(""),
                                    self.refresh_moment_events())).pack(side="left", padx=(3, 0))
        self.moments_head = ttk.Label(top, text="还没有朋友圈数据。", style="Head.TLabel")
        self.moments_head.pack(side="left", padx=12)

        paned = ttk.Panedwindow(frm, orient="horizontal")
        paned.pack(fill="both", expand=True)

        left = ttk.Frame(paned)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        left_box = ttk.LabelFrame(left, text="人物（点赞 / 评论）", padding=4)
        left_box.grid(row=0, column=0, sticky="nsew")
        frame, self.person_tree, self.person_table = self._make_table(
            left_box, PERSON_COLUMNS, sort_column="total", desc=True, height=18)
        frame.pack(fill="both", expand=True)

        right = ttk.Frame(paned)
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        right_box = ttk.LabelFrame(right, text="互动记录", padding=4)
        right_box.grid(row=0, column=0, sticky="nsew")
        frame2, self.event_tree, self.event_table = self._make_table(
            right_box, MOMENT_EVENT_COLUMNS, max_rows=MOMENT_MAX_ROWS,
            sort_column="time", desc=True, height=18)
        self.event_tree.row_action = lambda: self._open_interaction(self.event_table)
        frame2.pack(fill="both", expand=True)
        self.moment_info = ttk.Label(right_box, text="", style="Hint.TLabel")
        self.moment_info.pack(anchor="w", pady=(4, 0))

        paned.add(left, weight=2)
        paned.add(right, weight=3)
        self.person_tree.bind("<<TreeviewSelect>>", lambda _e: self.refresh_moment_events())

    def _build_relations_tab(self):
        ttk.Label(self.tab_relations,
                  text="根据直接点赞、评论或回复推断关系。仅共同参与同一条动态不计入。",
                  style="Hint.TLabel").pack(anchor="w", pady=(0, 6))
        paned = ttk.Panedwindow(self.tab_relations, orient="horizontal")
        paned.pack(fill="both", expand=True)
        left = ttk.LabelFrame(paned, text="朋友圈人物", padding=4)
        right = ttk.LabelFrame(paned, text="推断好友", padding=4)
        paned.add(left, weight=2)
        paned.add(right, weight=3)
        frame, self.relation_tree, self.relation_people = self._make_table(
            left, RELATION_PEOPLE_COLUMNS, sort_column="friend_count", desc=True, height=18)
        frame.pack(fill="both", expand=True)
        frame, _, self.relation_friends = self._make_table(
            right, RELATION_FRIEND_COLUMNS, sort_column="last", desc=True, height=18)
        frame.pack(fill="both", expand=True)
        self.relation_friends.tree.row_action = lambda: self._open_interaction(self.relation_friends)
        self._friends = {}
        self.relation_tree.bind("<<TreeviewSelect>>", self._refresh_relation_friends)

    def _refresh_relations(self):
        people, self._friends = core.moment_relationships(self.moments)
        self.relation_people.set_rows(people)
        self._refresh_relation_friends()

    def _refresh_relation_friends(self, _event=None):
        selection = self.relation_tree.selection()
        rows = self.relation_people.shown
        key = rows[int(selection[0])]["key"] if selection else ""
        self.relation_friends.set_rows(self._friends.get(key, []))

    # -- 状态栏 -----------------------------------------------------------
    def _set_status(self, text):
        self.status_var.set(text or "")

    def _drop_hint(self):
        if self.drop_hook is None or not self.drop_hook.ok:
            return ""       # 钩不上就静默，按钮永远可用
        return "（也可以直接把文件夹拖进窗口）"

    # -- 添加 / 移除数据源 -------------------------------------------------
    def choose_folder(self):
        try:
            path = filedialog.askdirectory(
                title="选择导出文件夹（整个导出根目录，或单个会话目录都可以）",
                mustexist=True)
        except Exception as exc:
            self._set_status(fail_text("打开文件夹对话框失败", exc))
            return
        if path:
            self.add_paths([path])

    def on_drop_paths(self, paths):
        """拖放回调（可能一次拖进来多个文件夹 / 文件）。"""
        try:
            self.add_paths(paths)
        except Exception as exc:              # 拖放永远不能把程序拖崩
            self._set_status(fail_text("拖放处理失败", exc))

    def add_paths(self, paths):
        if self.busy:
            self._set_status("正在解析数据，请等这次解析完成后再添加数据源。")
            return
        added = 0
        problems = []       # 只放“这次添加”的一次性提示；会话自身的问题由 analyse() 汇总
        for raw in paths or []:
            text = str(raw or "").strip().strip('"')
            if not text:
                continue
            path = text
            if os.path.isfile(path):
                path = os.path.dirname(path)
            if not os.path.isdir(path):
                problems.append("找不到文件夹：%s" % text)
                continue
            key = normkey(path)
            if any(normkey(root.path) == key for root in self.roots):
                problems.append("已经在列表里：%s" % text)
                continue
            try:
                root = core.ExportRoot(path).scan()
            except Exception as exc:
                problems.append(fail_text("扫描失败 %s" % text, exc))
                continue
            if root.empty:
                problems.append("这里没有会话或朋友圈：%s" % text)
                continue
            self.roots.append(root)
            for chat in root.chats:
                self.chat_enabled.setdefault(normkey(chat.folder), True)
            for source in root.moments_sources:
                self.moments_enabled.setdefault(normkey(source.path), True)
            added += 1
        self._refresh_folder_tree()
        if added:
            self.analyse()
        if problems:
            note = "；".join(problems[:3]) + ("…" if len(problems) > 3 else "")
            current = self.status_var.get()
            self._set_status(("%s ｜ %s" % (current, note)) if current else note)
        elif not added:
            self._set_status("没有添加任何数据源。")

    def remove_selected(self):
        if self.busy:
            self._set_status("正在解析数据，请等这次解析完成后再移除。")
            return
        selection = self.folder_tree.selection()
        if not selection:
            self._set_status("先在左侧选一个文件夹或会话，再点“移除”。")
            return
        for iid in selection:
            self._remove_iid(iid)
        self._refresh_folder_tree()
        if self.roots:
            self.analyse()
        else:
            self._reset_views()
            self._set_status("列表已清空。")

    def _remove_iid(self, iid):
        entry = self.iid_state.get(iid)
        if entry is None:                        # 整份导出目录
            for index, root in enumerate(self.roots):
                if iid == "root:%d" % index:
                    self.roots.pop(index)
                    return
            return
        kind, obj = entry
        for root in list(self.roots):
            if kind == "chat" and obj in root.chats:
                root.chats.remove(obj)
                self.chat_enabled.pop(normkey(obj.folder), None)
            elif kind == "moments" and obj in root.moments_sources:
                root.moments_sources.remove(obj)
                self.moments_enabled.pop(normkey(obj.path), None)
            if root.empty:
                self.roots.remove(root)

    def clear_all(self):
        if self.busy:
            self._set_status("正在解析数据，请等这次解析完成后再清空。")
            return
        if not self.roots:
            return
        try:
            ok = messagebox.askyesno(APP_TITLE, "确定清空列表里所有数据源吗？")
        except Exception:
            ok = True
        if not ok:
            return
        self.roots = []
        self.chat_enabled = {}
        self.moments_enabled = {}
        self._refresh_folder_tree()
        self._reset_views()
        self._set_status("列表已清空。")

    def _reset_views(self):
        self.summary = None
        self.messages = []
        self.filtered = []
        self.moments = core.empty_moments()
        self.cat_scope_chats = []
        self.scope_labels = []
        self.person_filter = ""
        self.overview_head.configure(
            text="还没有数据源。点“选择文件夹…”，或把导出文件夹拖进窗口。")
        self._history = {}
        self.active_people.set_rows([])
        self.active_events.set_rows([])
        self.overview_table.set_rows([])
        self.daily_table.set_rows([])
        self.sender_table.set_rows([])
        self.kind_table.set_rows([])
        self.cat_table.set_rows([])
        self.cat_head.configure(text="")
        self._cat_default_note = ""
        self.cat_note.configure(text="")
        self.cmb_cat_scope.configure(values=["全部会话（合并）"])
        self.var_cat_scope.set("全部会话（合并）")
        self._set_text(self.hour_text, "")
        self._set_text(self.week_text, "")
        self.person_table.set_rows([])
        self.event_table.set_rows([])
        self.interval_table.set_rows([])
        self.hist_table.set_rows([])
        self.initiator_table.set_rows([])
        self.initiator_sessions_table.set_rows([])
        self.ender_table.set_rows([])
        self.ender_sessions_table.set_rows([])
        self.initiator_info.configure(text="")
        self.ender_info.configure(text="")
        self.moments_head.configure(text="还没有朋友圈数据。")
        self.moment_info.configure(text="")
        self._refresh_relations()
        self.apply_filters()
        self._refresh_live_note()

    # -- 数据源树 ---------------------------------------------------------
    def _refresh_folder_tree(self):
        tree = self.folder_tree
        children = tree.get_children()
        if children:
            tree.delete(*children)
        self.iid_state = {}
        keyword = ""
        try:
            keyword = (self.var_source_search.get() or "").strip().lower()
        except Exception:
            keyword = ""
        for root_index, root in enumerate(self.roots):
            root_match = bool(keyword) and keyword in (root.name or "").lower()
            visible_chats = []
            for chat in root.chats:
                if not keyword or root_match or keyword in (chat.name or "").lower():
                    visible_chats.append(chat)
            visible_sources = []
            for source in root.moments_sources:
                if not keyword or root_match or keyword in (source.name or "").lower():
                    visible_sources.append(source)
            if keyword and not (root_match or visible_chats or visible_sources):
                continue
            rid = "root:%d" % root_index
            marks = []
            for chat in root.chats:
                marks.append(self.chat_enabled.get(normkey(chat.folder), True))
            for source in root.moments_sources:
                marks.append(self.moments_enabled.get(normkey(source.path), True))
            if marks and all(marks):
                root_mark = "☑"
            elif any(marks):
                root_mark = "▣"
            else:
                root_mark = "☐"
            total = sum(chat.meta_count or len(chat.messages) for chat in root.chats)
            info = "%d 项" % (len(root.chats) + len(root.moments_sources))
            if total:
                info = "%d 条 · %s" % (total, info)
            tree.insert("", "end", iid=rid, values=(root_mark, root.name, info),
                        open=True, tags=("root",))
            for chat_index, chat in enumerate(visible_chats):
                cid = "chat:%d:%d" % (root_index, chat_index)
                self.iid_state[cid] = ("chat", chat)
                mark = "☑" if self.chat_enabled.get(normkey(chat.folder), True) else "☐"
                count = chat.meta_count or len(chat.messages)
                info = "%s · %s 条" % (chat.kind or "会话", core.fmt_num(count))
                tree.insert(rid, "end", iid=cid, values=(mark, chat.name, info))
            for source_index, source in enumerate(visible_sources):
                mid = "moments:%d:%d" % (root_index, source_index)
                self.iid_state[mid] = ("moments", source)
                mark = "☑" if self.moments_enabled.get(normkey(source.path), True) else "☐"
                tree.insert(rid, "end", iid=mid,
                            values=(mark, source.name, "朋友圈"))

        self._sort_sources()

    def _sort_sources(self, column=None):
        old, desc = self._source_sort
        if column:
            self._source_sort = (column, not desc if column == old else False)
        column, desc = self._source_sort
        tree = self.folder_tree

        def key(iid):
            value = tree.set(iid, column)
            if column == "info":
                count = re.search(r"([\d,]+)\s*条", value)
                return (int(count[1].replace(",", "")) if count else 0, value)
            return value.casefold()

        def sort(parent):
            children = sorted(tree.get_children(parent), key=key, reverse=desc)
            for index, iid in enumerate(children):
                tree.move(iid, parent, index)
                sort(iid)
        if column:
            sort("")
        self.source_table.sort_column = column
        self.source_table.sort_desc = desc
        self.source_table._paint_headings()
        self.source_table.shown = [iid for top in tree.get_children()
                                   for iid in (top, *tree.get_children(top))]

    def _on_folder_click(self, event):
        tree = self.folder_tree
        try:
            if tree.identify("region", event.x, event.y) != "cell":
                return None
            if self.source_table._col_id_at(tree.identify_column(event.x)) != "sel":
                return None
            iid = tree.identify_row(event.y)
        except Exception:
            return None
        if not iid:
            return None
        self._toggle_iid(iid)
        return "break"

    def _toggle_iid(self, iid):
        if self.busy:
            self._set_status("正在解析数据，请等这次解析完成后再改勾选。")
            return
        entry = self.iid_state.get(iid)
        if entry is None:                       # 整份导出目录：全部反选
            flags = [self._child_enabled(self.iid_state[child])
                     for child in self.folder_tree.get_children(iid)
                     if child in self.iid_state]
            if not flags:
                return
            turn_on = not all(flags)
            for child in self.folder_tree.get_children(iid):
                state = self.iid_state.get(child)
                if state is None:
                    continue
                kind, obj = state
                if kind == "chat":
                    self.chat_enabled[normkey(obj.folder)] = turn_on
                else:
                    self.moments_enabled[normkey(obj.path)] = turn_on
        else:
            kind, obj = entry
            if kind == "chat":
                key = normkey(obj.folder)
                self.chat_enabled[key] = not self.chat_enabled.get(key, True)
            else:
                key = normkey(obj.path)
                self.moments_enabled[key] = not self.moments_enabled.get(key, True)
        self._refresh_folder_tree()
        self.analyse()

    def _child_enabled(self, state):
        if state is None:
            return False
        kind, obj = state
        if kind == "chat":
            return self.chat_enabled.get(normkey(obj.folder), True)
        return self.moments_enabled.get(normkey(obj.path), True)

    def _enabled_chats(self):
        chats = []
        for root in self.roots:
            for chat in root.chats:
                if self.chat_enabled.get(normkey(chat.folder), True):
                    chats.append(chat)
        return chats

    def _enabled_moments(self):
        sources = []
        for root in self.roots:
            for source in root.moments_sources:
                if self.moments_enabled.get(normkey(source.path), True):
                    sources.append(source)
        return sources

    # -- 分析 -------------------------------------------------------------
    def analyse(self, event=None):
        """后台加载 + 统计：主线程只收进度和结果，窗口不会“未响应”。

        旧版在 Tk 主线程里同步读几千个 days/*.js，读完之前 Windows 会把窗口
        标成“未响应”（大约 130 个文件时就会触发 5 秒无响应）。现在解析放到
        工作线程，进度用 queue 回到主线程刷状态栏。
        """
        if self.busy:
            return
        chats = self._enabled_chats()
        sources = self._enabled_moments()
        if not chats and not sources:
            self._reset_views()
            self._set_status("没有勾选任何数据源。在左侧“选”列里勾选要分析的内容。")
            return
        self.busy = True
        self._analysis_gen += 1
        gen = self._analysis_gen
        try:
            self.root.config(cursor="watch")
        except Exception:
            pass
        self._set_status("正在读取 %d 个会话…" % len(chats))
        self.import_progress.pack(side="right", padx=6)
        self.import_progress.configure(mode="indeterminate")
        self.import_progress.start(45)
        options = self._analysis_options()
        th = threading.Thread(target=self._analyse_worker, args=(gen, chats, sources, options),
                              daemon=True)
        th.start()

    def _analysis_options(self):
        return (self._filter_options(), (self.var_gap_m.get(), self.var_gap_unit.get()),
                (self.var_gap_m_end.get(), self.var_gap_unit_end.get()),
                self.msg_table.sort_column, self.msg_table.sort_desc)

    def _analyse_worker(self, gen, chats, sources, options):
        failed = []
        try:
            for chat in chats:
                if gen != self._analysis_gen:
                    return
                if chat.loaded:
                    continue
                try:
                    chat.load(progress=lambda done, total, name: self._task_queue.put(
                        ("progress", gen, done, total, name)),
                        should_stop=lambda: gen != self._analysis_gen)
                except Exception as exc:            # 单个会话坏掉不影响其它会话
                    chat.error = fail_text("解析失败", exc)
                    failed.append("%s：%s" % (chat.name, chat.error))
            if gen != self._analysis_gen:
                return
            self._task_queue.put(("phase", gen, "正在汇总聊天统计…"))
            summary = None
            if chats:
                try:
                    summary = core.build_analysis(chats)
                except Exception as exc:
                    failed.append(fail_text("统计失败", exc))
            prepared = None
            if summary:
                msgs = summary["messages"]
                filters, start_gap, end_gap, sort_col, desc = options
                filtered = core.filter_messages(msgs, filters)
                column = next(c for c in MESSAGE_COLUMNS if c["id"] == sort_col)
                ordered = SortTable.order_rows(filtered, column.get("key"), desc)
                self._task_queue.put(("phase", gen, "正在统计对话轮次…"))
                start_sessions, start_seconds = core.conversation_sessions(msgs, *start_gap)
                if start_gap == end_gap:
                    end_sessions, end_seconds = start_sessions, start_seconds
                else:
                    end_sessions, end_seconds = core.conversation_sessions(msgs, *end_gap)
                starts = core._party_rows(start_sessions, "initiator", start_seconds)
                ends = core._party_rows(end_sessions, "ender", end_seconds)
                prepared = (options, filtered, ordered,
                            (*starts, core.session_detail_rows(start_sessions, "initiator")),
                            (*ends, core.session_detail_rows(end_sessions, "ender")))
            if gen != self._analysis_gen:
                return
            if sources:
                self._task_queue.put(("phase", gen, "正在汇总朋友圈…"))
            moments = self._load_moments(sources)
            self._task_queue.put(("done", gen, summary, moments, failed, prepared,
                                  core.contact_activity(chats, moments)))
        except Exception as exc:
            self._task_queue.put(("failed", gen, fail_text("分析失败", exc)))

    def _poll_tasks(self):
        """主线程轮询后台结果；任何异常都不能让轮询停掉。"""
        try:
            for _ in range(40):
                item = self._task_queue.get_nowait()
                try:
                    kind = item[0]
                    gen = item[1]
                    if gen != self._analysis_gen:
                        continue
                    if kind == "progress":
                        done, total, name = item[2], item[3], item[4]
                        if str(self.import_progress.cget("mode")) != "determinate":
                            self.import_progress.stop()
                        self.import_progress.configure(mode="determinate", maximum=total, value=done)
                        self._set_status("正在解析 %s：%d / %d 个文件…"
                                         % (name, done, total))
                    elif kind == "phase":
                        if str(self.import_progress.cget("mode")) != "indeterminate":
                            self.import_progress.configure(mode="indeterminate")
                            self.import_progress.start(45)
                        self._set_status(item[2])
                    elif kind == "done":
                        self._apply_analysis(*item[2:])
                    elif kind == "failed":
                        self._set_status(str(item[2]))
                        self._finish_import()
                except Exception:
                    pass
        except queue.Empty:
            pass
        except Exception:
            pass
        finally:
            try:
                self._queue_after = self.root.after(100, self._poll_tasks)
            except Exception:
                pass

    def _apply_analysis(self, summary, moments, failed, prepared=None, activity=None):
        people, self._history = activity or ([], {})
        self.active_people.set_rows(people)
        self._select_active()
        self.summary = summary
        self.messages = summary["messages"] if summary else []
        self.moments = moments
        self._refresh_cat_scope(self._enabled_chats())
        gen = self._analysis_gen
        self._set_status("正在更新分析结果…")
        options = self._analysis_options()
        start = prepared[3] if prepared and prepared[0][1] == options[1] else None
        end = prepared[4] if prepared and prepared[0][2] == options[2] else None
        filtered = ((prepared[1], prepared[2])
                    if prepared and prepared[0][0] == options[0] and
                    prepared[0][3:] == options[3:] else None)
        tasks = iter((self._refresh_overview, self._refresh_daily, self._refresh_sender,
                      lambda: self.refresh_initiators(prepared=start),
                      lambda: self.refresh_enders(prepared=end), self.refresh_categories,
                      self._refresh_moments, self._refresh_relations, lambda: self.apply_filters(prepared=filtered),
                      self._refresh_live_note))

        def update_view():
            if gen != self._analysis_gen:
                return
            try:
                next(tasks)()
            except StopIteration:
                self._report_analysis(failed)
                self._finish_import()
                return
            except Exception as exc:
                failed.append(fail_text("更新分析视图失败", exc))
            self.root.after(1, update_view)

        self.root.after(1, update_view)

    def _finish_import(self):
        self.busy = False
        self.import_progress.stop()
        self.import_progress.pack_forget()
        self.root.config(cursor="")

    def _report_analysis(self, failed=None):
        parts = []
        summary = self.summary or {}
        if summary:
            parts.append("%s 个会话 · %s 条消息 · %s 天" % (
                len(summary.get("chats") or []), core.fmt_num(summary.get("total", 0)),
                core.fmt_num(summary.get("active_days", 0))))
            span = core.fmt_span(summary.get("first", 0), summary.get("last", 0))
            if span:
                parts.append(span)
            if summary.get("bad_files"):
                parts.append("%d 个日文件解析失败（已跳过）" % summary["bad_files"])
        stats = (self.moments or {}).get("stats") or {}
        if stats.get("moments"):
            parts.append("朋友圈 %s 条动态" % core.fmt_num(stats["moments"]))
        problems = list(failed or [])
        for root in self.roots:
            problems.extend(root.errors or [])
            problems.extend(root.warnings or [])
        if problems:
            parts.append("提示：" + "；".join(problems[:3]))
        if parts:
            self._set_status("分析完成 — " + item_join(parts))
        else:
            self._set_status("没有可分析的数据。")

    # -- 概览 -------------------------------------------------------------
    def _refresh_overview(self):
        chats = self._enabled_chats()
        if not chats:
            self.overview_head.configure(text="没有勾选任何会话。")
            self.overview_table.set_rows([])
            return
        try:
            rows = core.overview_rows(self.roots, chats)
        except Exception as exc:
            rows = []
            self._set_status(fail_text("概览统计失败", exc))
        enabled = {normkey(chat.folder) for chat in chats}
        rows = [row for row in rows if normkey(row.get("folder", "")) in enabled]
        self.overview_table.set_rows(rows)
        summary = self.summary or {}
        head = "会话 %d 个 · 消息 %s 条 · 活跃 %s 天 · 时间范围 %s · 发送者 %d 位" % (
            len(chats), core.fmt_num(summary.get("total", 0)),
            core.fmt_num(summary.get("active_days", 0)),
            core.fmt_span(summary.get("first", 0), summary.get("last", 0)) or "—",
            len(summary.get("sender_rows") or []))
        self.overview_head.configure(text=head)

    # -- 每日与时段 -------------------------------------------------------
    @staticmethod
    def _bar_line(label, count, maximum, share, width=22):
        cells = int(round(float(count) / maximum * width)) if maximum else 0
        bar = "█" * cells if count and cells else ""
        return "%-6s %-22s %8s %6.1f%%" % (label, bar, core.fmt_num(count), share)

    def _refresh_daily(self):
        chats = self._enabled_chats()
        rows = core.daily_rows(chats) if chats else []
        total = sum(row["count"] for row in rows)
        for row in rows:
            row["weekday"] = weekday_of_daykey(row["key"])
            row["share"] = pct(row["count"], total)
        self.daily_table.set_rows(rows)
        summary = self.summary or {}
        self._set_text(self.hour_text, self._hour_report(summary))
        self._set_text(self.week_text, self._weekday_report(summary))

    def _hour_report(self, summary):
        counts = list(summary.get("by_hour") or [])
        if len(counts) != 24:
            counts = [0] * 24
        total = sum(counts)
        maximum = max(counts) if counts else 0
        lines = ["时段   分布                          条数      占比"]
        for hour, count in enumerate(counts):
            lines.append(self._bar_line("%02d:00" % hour, count, maximum,
                                        pct(count, total)))
        if total:
            peak = max(range(24), key=lambda index: counts[index])
            lines.append("")
            lines.append("最活跃时段：%02d:00-%02d:59（%s 条）" % (
                peak, peak, core.fmt_num(counts[peak])))
        else:
            lines.append("（没有数据）")
        return "\n".join(lines)

    def _weekday_report(self, summary):
        counts = list(summary.get("by_weekday") or [])
        if len(counts) != 7:
            counts = [0] * 7
        total = sum(counts)
        maximum = max(counts) if counts else 0
        lines = ["星期   分布                          条数      占比"]
        for index, count in enumerate(counts):
            lines.append(self._bar_line(core.WEEKDAY_LABELS[index], count, maximum,
                                        pct(count, total)))
        return "\n".join(lines)

    # -- 发送者与类型 -----------------------------------------------------
    def _refresh_sender(self):
        summary = self.summary or {}
        senders = [dict(row) for row in (summary.get("sender_rows") or [])]
        kinds = [dict(row) for row in (summary.get("by_kind") or [])]
        total = summary.get("total") or 0
        for row in kinds:
            row["share"] = pct(row.get("count", 0), total)
        self.sender_table.set_rows(senders)
        self.kind_table.set_rows(kinds)
        self.refresh_sender_interval()

    # -- 消息类别统计 -----------------------------------------------------
    def _refresh_cat_scope(self, chats):
        self.cat_scope_chats = list(chats or [])
        seen = {}
        labels = []
        for chat in self.cat_scope_chats:
            base = chat.name or "会话"
            seen[base] = seen.get(base, 0) + 1
            labels.append(base if seen[base] == 1 else "%s（%d）" % (base, seen[base]))
        self.scope_labels = labels
        values = ["全部会话（合并）"] + labels
        self.cmb_cat_scope.configure(values=values)
        if self.var_cat_scope.get() not in values:
            self.var_cat_scope.set(values[0])

    def refresh_categories(self):
        scope = self.var_cat_scope.get() if hasattr(self, "var_cat_scope") else ""
        target = None
        if scope and scope != "全部会话（合并）" and scope in self.scope_labels:
            index = self.scope_labels.index(scope)
            if 0 <= index < len(self.cat_scope_chats):
                target = self.cat_scope_chats[index]
        if target is not None:
            rows = core.category_stats(target.messages, target.has_raw_extra)
            has_raw = bool(target.has_raw_extra)
            scope_text = "会话「%s」" % target.name
        else:
            summary = self.summary or {}
            rows = [dict(row) for row in (summary.get("categories") or [])]
            has_raw = bool(summary.get("has_raw_extra"))
            scope_text = "全部会话（合并）"
        total = sum(row.get("total", 0) for row in rows)
        media_size = sum(row.get("size", 0) for row in rows)
        self.cat_head.configure(text="%s：%s 条消息 · 已导出媒体合计 %s" % (
            scope_text, core.fmt_num(total), core.fmt_bytes(media_size) or "0 B"))
        notes = []
        for cat in ("image", "voice", "video"):
            row = next((item for item in rows if item.get("cat") == cat), None)
            if row and row.get("total"):
                notes.append(row.get("remark", ""))
        if not has_raw:
            notes.insert(0, NO_LIVE_HINT)
        self._cat_default_note = " ｜ ".join(part for part in notes if part)
        self.cat_table.set_rows(rows)
        self.show_category_remark()

    def show_category_remark(self, event=None):
        """选中某一行时，把完整“说明”显示在表格下面（表格里容易被截断）。"""
        text = ""
        selection = self.cat_tree.selection()
        if selection:
            try:
                index = int(selection[0])
            except (TypeError, ValueError):
                index = -1
            shown = self.cat_table.shown
            if 0 <= index < len(shown):
                row = shown[index]
                text = "%s：%s" % (row.get("label"), row.get("remark"))
        if not text:
            text = getattr(self, "_cat_default_note", "")
        self.cat_note.configure(text=text)

    # -- 消息列表 ---------------------------------------------------------
    def _has_live(self):
        return bool((self.summary or {}).get("has_raw_extra"))

    def _filter_options(self):
        return {
            "cat": CATEGORY_BY_LABEL.get(self.var_cat.get(), ""),
            "keyword": self.var_keyword.get(),
            "date_from": self.var_date_from.get(),
            "date_to": self.var_date_to.get(),
            "voice_len": self.var_voice_len.get(),
            "video_len": self.var_video_len.get(),
            "live": self.var_live.get(),
            "status": self.var_status.get(),
        }

    def apply_filters(self, event=None, prepared=None):
        if not self.messages:
            self.filtered = []
            self.msg_table.set_rows([])
            self.msg_info.configure(text="没有可显示的消息。先添加导出文件夹并分析。")
            self._refresh_live_note()
            return
        ordered = None
        try:
            if prepared is None:
                self.filtered = core.filter_messages(self.messages, self._filter_options())
            else:
                self.filtered, ordered = prepared
        except Exception as exc:
            self.filtered = []
            self._set_status(fail_text("筛选失败", exc))
        shown, total = self.msg_table.set_rows(self.filtered, ordered)
        notes = ["筛选结果 %s 条 / 共 %s 条（滚动到底自动加载更多行）" % (
            core.fmt_num(total), core.fmt_num(len(self.messages)))]
        if self.var_live.get() != "全部" and not self._has_live():
            notes.append(NO_LIVE_HINT)
            # 状态栏也明说一句，免得用户以为“筛选坏了”
            self._set_status("%s，实况过滤不会有结果。" % NO_LIVE_HINT)
        self.msg_info.configure(text=" · ".join(notes))

    def reset_filters(self):
        self.var_cat.set(CATEGORY_CHOICES[0])
        self.var_keyword.set("")
        self.var_date_from.set("")
        self.var_date_to.set("")
        self.var_voice_len.set("")
        self.var_video_len.set("")
        self.var_live.set(LIVE_FILTERS[0])
        self.var_status.set(STATUS_FILTERS[0])
        self.apply_filters()

    def _refresh_live_note(self):
        if not hasattr(self, "live_note"):
            return
        if not self.messages:
            self.live_note.configure(text="")
        elif self._has_live():
            self.live_note.configure(text="本导出有实况信息")
        else:
            self.live_note.configure(text="⚠ " + NO_LIVE_HINT)

    def open_message(self, event=None):
        selection = self.msg_tree.selection()
        if not selection:
            return
        try:
            index = int(selection[0])
        except (TypeError, ValueError):
            return
        if not (0 <= index < len(self.msg_table.shown)):
            return
        message = self.msg_table.shown[index]
        if message.cat == "text":
            if self.jump_text.get() and message.page:
                self._open_html(message.page, message.fragment)
            return
        if not message.rel:
            if message.status == core.STATUS_MISSING:
                self._set_status("本机没有这个文件（类别：%s · 状态：本机没有，导出时就没找到）"
                                 % message.cat_label)
            else:
                self._set_status("这条消息没有媒体文件（类别：%s）。" % message.cat_label)
            return
        path = core.message_abs_path(message)
        if not path or not os.path.isfile(path):
            self._set_status("本机没有这个文件：%s（类别：%s）" % (
                message.rel, message.cat_label))
            return
        try:
            core.open_with_os(path)
            self._set_status("已用系统默认程序打开：%s" % path)
        except Exception as exc:
            self._set_status(fail_text("打开失败", exc))

    def export_messages_csv(self):
        if not self.filtered:
            try:
                messagebox.showinfo(APP_TITLE, "当前筛选结果是空的，没有可导出的内容。")
            except Exception:
                self._set_status("当前筛选结果是空的。")
            return
        try:
            path = filedialog.asksaveasfilename(
                title="导出当前筛选结果",
                defaultextension=".csv",
                filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
                initialfile="消息列表_%s.csv" % _dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
        except Exception as exc:
            self._set_status(fail_text("保存对话框失败", exc))
            return
        if not path:
            return
        try:
            core.write_csv(path, core.MESSAGE_CSV_HEADERS,
                           core.message_csv_rows(self.filtered))
        except Exception as exc:
            try:
                messagebox.showerror(APP_TITLE, fail_text("导出失败", exc))
            except Exception:
                self._set_status(fail_text("导出失败", exc))
            return
        self._set_status("已导出 %s 条到 %s（UTF-8 BOM，Excel 打开不乱码）" % (
            core.fmt_num(len(self.filtered)), path))

    # -- 朋友圈 -----------------------------------------------------------
    def _load_moments(self, sources):
        datasets = []
        for source in sources:
            try:
                data = source.load()
            except Exception as exc:
                source.error = fail_text("朋友圈读取失败", exc)
                continue
            if data:
                datasets.append(data)
        if not datasets:
            return core.empty_moments()
        try:
            return core.merge_moments(datasets)
        except Exception:
            return datasets[0]

    def _refresh_moments(self):
        data = self.moments or core.empty_moments()
        stats = data.get("stats") or {}
        if not stats.get("moments"):
            self.moments_head.configure(text="还没有朋友圈数据。")
            self.person_table.set_rows([])
            self.event_table.set_rows([])
            self.moment_info.configure(text="")
            return
        head = "朋友圈：动态 %s · 点赞 %s · 评论 %s · 人物 %s · 作者 %s" % (
            core.fmt_num(stats.get("moments", 0)), core.fmt_num(stats.get("likes", 0)),
            core.fmt_num(stats.get("comments", 0)), core.fmt_num(stats.get("people", 0)),
            core.fmt_num(stats.get("authors", 0)))
        span = core.fmt_span(stats.get("first", 0), stats.get("last", 0))
        if span:
            head += " · " + span
        self.moments_head.configure(text=head)
        people = []
        for item in data.get("people") or []:
            row = dict(item)
            row["total"] = (row.get("likes") or 0) + (row.get("comments") or 0)
            people.append(row)
        self.person_table.set_rows(people)
        self.refresh_moment_events()

    def refresh_moment_events(self, event=None):
        selection = self.person_tree.selection()
        if selection:
            try:
                index = int(selection[0])
            except (TypeError, ValueError):
                index = -1
            shown = self.person_table.shown
            if 0 <= index < len(shown):
                self.person_filter = shown[index].get("key") or ""
        data = self.moments or {}
        keyword = ""
        try:
            keyword = (self.var_moment_search.get() or "").strip()
        except Exception:
            keyword = ""
        events = core.filter_moments_events(data.get("events") or [], self.person_filter,
                                            keyword)
        rows = core.moment_event_rows(events)
        self.event_table.set_rows(rows)
        info = "共 %s 条互动" % core.fmt_num(len(events))
        if keyword:
            info += " · 搜索“%s”" % keyword
        if self.person_filter:
            for item in data.get("people") or []:
                if item.get("key") == self.person_filter:
                    info = "已按人物筛选：%s · %s" % (
                        item.get("display") or self.person_filter, info)
                    break
        self.moment_info.configure(text=info)

    def clear_person_filter(self):
        self.person_filter = ""
        try:
            self.person_tree.selection_remove(*self.person_tree.selection())
        except Exception:
            pass
        self.refresh_moment_events()

    def open_moments_page(self):
        for source in self._enabled_moments():
            page = source.html_path
            if page:
                try:
                    core.open_with_os(page)
                    self._set_status("已打开：%s" % page)
                except Exception as exc:
                    self._set_status(fail_text("打开失败", exc))
                return
        try:
            messagebox.showinfo(APP_TITLE, "没有找到朋友圈的 index.html。")
        except Exception:
            self._set_status("没有找到朋友圈的 index.html。")

    # -- 关闭 -------------------------------------------------------------
    def on_close(self):
        self._analysis_gen += 1
        try:
            if self._queue_after:
                self.root.after_cancel(self._queue_after)
        except Exception:
            pass
        try:
            self.root.after_cancel(self._settings_after)
            self.root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# --selftest：在 %TEMP% 造一份合成导出，无窗口跑完解析 / 统计 / 过滤 / 排序
# ---------------------------------------------------------------------------

def _escape(text):
    """最小 HTML 转义（自检里拼消息 HTML 用）。"""
    return (str(text or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _write_text_file(path, text):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_size_file(path, size):
    """写一个指定字节数的假媒体文件（只需要让“本机有没有”判断成立）。"""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"\0" * int(size))


def _write_json_file(path, data):
    _write_text_file(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _make_selftest_export(base):
    """造一份合成导出，返回期望值。

        <base>/export_report.json
        <base>/测试会话/     新版格式（有 o 明细：实况 / 缩略图 / 缺失 / 转发 / 大小）
        <base>/旧版会话/     旧版格式（只有 HTML，没有 o；还带一个坏掉的日文件）
        <base>/朋友圈_20261105-20261106/  moments.json + index.html

    发送者只用 Alice / Bob，正文只用 Hello world 这类占位文本。
    """
    day1 = int(_dt.datetime(2026, 1, 5, 9, 0, 0).timestamp())
    day2 = int(_dt.datetime(2026, 1, 6, 10, 0, 0).timestamp())

    # ---- 新版会话：媒体文件真的写盘，才能验证“已导出”与真实大小 -------
    new_folder = os.path.join(base, "测试会话")
    for rel, size in (
            ("media/images/live.jpg", 4096),
            ("media/images/pic.jpg", 2048),
            ("media/images/thumb.jpg", 512),
            ("media/images/fwd1.jpg", 12345),
            ("media/voices/v2000.mp3", 8192),
            ("media/voices/v12000.mp3", 16384),
            ("media/videos/v12300.mp4", 65536),
            ("media/emojis/s1.gif", 1024),
            ("media/files/doc.pdf", 4096)):
        _write_size_file(os.path.join(new_folder, rel), size)

    new_records = []

    def add(sender, kind, text="", o_extra=None, h="", day=1, offset=0):
        ts = (day1 if day == 1 else day2) + offset
        detail = {"snd": sender,
                  "usr": "wxid_" + "".join(c for c in sender.lower() if c.isalnum())}
        if text:
            detail["text"] = text
        if o_extra:
            detail.update(o_extra)
        if not h:
            h = ('<div class="row"><div class="who">%s</div>'
                 '<div class="bubble">%s</div></div>'
                 % (_escape(sender), _escape(text or kind)))
        new_records.append({
            "t": ts,
            "s": 1 if sender == "我" else 0,
            "d": core.fmt_datetime(ts),
            "dk": core.daykey_of(ts),
            "h": h,
            "x": ("%s %s" % (sender, text or kind)).lower(),
            "id": "m%d" % (len(new_records) + 1),
            "sid": str(1700000000 + len(new_records)),
            "k": kind,
            "o": detail,
        })

    # 文本（发送者 Alice / Bob / 我）
    add("Alice", "text", "Hello world")
    add("Bob", "text", "Hello world 收到")
    add("我", "text", "Hello world again")
    # 图片：实况 iOS / 普通 / 仅缩略图 / 本机没有
    add("Bob", "image", "", {"img": "media/images/live.jpg", "sz": 4096,
                               "live": {"md5": "live0001", "dur": 1875, "plat": "ios"}},
        '<div class="row"><img class="pic" src="media/images/live.jpg"></div>')
    add("Alice", "image", "", {"img": "media/images/pic.jpg", "sz": 2048},
        '<div class="row"><img class="pic" src="media/images/pic.jpg"></div>')
    add("Alice", "image", "", {"img": "media/images/thumb.jpg", "thumb": 1, "sz": 512},
        '<div class="row"><img class="pic" src="media/images/thumb.jpg"></div>')
    add("Bob", "image", "", {"miss": "image"},
        '<div class="row"><div class="bubble">电脑上没有这张图的缓存</div></div>')
    # 语音：2.0″ / 12″（都有音频） / 5.0″ 无音频
    add("Bob", "voice", "",
        {"voice": "media/voices/v2000.mp3", "dur": 2000, "tr": "好的收到", "sz": 8192},
        '<div class="row"><div class="voice" data-src="media/voices/v2000.mp3" '
        'data-dur="2.0">2.0\u2033</div></div>')
    add("Alice", "voice", "",
        {"voice": "media/voices/v12000.mp3", "dur": 12000, "sz": 16384},
        '<div class="row"><div class="voice" data-src="media/voices/v12000.mp3" '
        'data-dur="12.0">12\u2033</div></div>')
    add("Alice", "voice", "", {"miss": "voice", "dur": 5000},
        '<div class="row"><div class="voice" data-dur="5.0">5.0\u2033</div>'
        '<div class="bubble">本机没有这段语音</div></div>')
    # 视频：12.3″ 有文件 / 4″ 本机没有
    add("Bob", "video", "",
        {"vid": "media/videos/v12300.mp4", "dur": 12300, "sz": 65536},
        '<div class="row"><video class="video" src="media/videos/v12300.mp4"></video></div>')
    add("Alice", "video", "", {"miss": "video", "dur": 4000},
        '<div class="row"><div class="bubble">[视频] 4\u2033</div></div>')
    # 表情包 / 文件附件 / 纯链接
    add("Bob", "sticker", "", {"stk": "media/emojis/s1.gif", "sz": 1024},
        '<div class="row"><img class="sticker-img" src="media/emojis/s1.gif"></div>')
    add("Bob", "app", "会议纪要.pdf",
        {"file": "media/files/doc.pdf", "sz": 4096},
        '<div class="row"><a class="dl" href="media/files/doc.pdf">会议纪要.pdf</a></div>')
    add("Alice", "app", "https://example.com/hello",
        {},
        '<div class="row"><a class="link" href="https://example.com/hello">链接</a></div>')
    # 转发聊天记录（里面带一张图）
    add("Bob", "fwd", "",
        {"fwd": {"t": "群聊的聊天记录", "n": 2,
                 "i": [["media/images/fwd1.jpg", 12345]]}},
        '<div class="row"><div class="fwd">'
        '<div class="fwd-t">群聊的聊天记录</div></div></div>')
    # 第二天：位置 / 名片 / 系统（红包）/ 撤回 / 其他（通话）
    add("Alice", "location", "北京市海淀区", {}, day=2, offset=0)
    add("Bob", "card", "Alice 的名片", {}, day=2, offset=60)
    add("Alice", "system", "收到红包", {"rec": 1}, day=2, offset=120)
    add("Bob", "revoked", "撤回了一条消息", {}, day=2, offset=180)
    add("Alice", "voip", "通话时长 01:23", {}, day=2, offset=240)

    groups = {}
    for record in new_records:
        groups.setdefault(record["dk"], []).append(record)
    days_meta = []
    for key in sorted(groups):
        records = groups[key]
        times = [item["t"] for item in records]
        days_meta.append({"key": key, "label": core.fmt_day_label(key),
                          "count": len(records), "t0": min(times), "t1": max(times)})
        _write_text_file(os.path.join(new_folder, "days", "%s.js" % key),
                         "window.WX_DAY(%s, %s);\n" % (
                             json.dumps(key),
                             json.dumps(records, ensure_ascii=False)))
    _write_text_file(os.path.join(new_folder, "days.js"),
                     "window.WX_DAYS = %s;\n" % json.dumps(days_meta, ensure_ascii=False))
    _write_json_file(os.path.join(new_folder, "session.json"), {
        "username": "wxid_selftest_chat",
        "name": "测试会话",
        "folder": "测试会话",
        "kind": "单聊",
        "format": "continuous",
        "count": len(new_records),
        "days": len(days_meta),
        "first": core.fmt_datetime(min(r["t"] for r in new_records)),
        "last": core.fmt_datetime(max(r["t"] for r in new_records)),
        "days_meta": days_meta,
    })
    _write_text_file(os.path.join(new_folder, "index.html"),
                     "<!doctype html><title>测试会话</title>\n")

    # ---- 旧版会话：没有 session.json，只有 HTML；还带一个坏掉的日文件 --
    old_folder = os.path.join(base, "旧版会话")
    _write_size_file(os.path.join(old_folder, "media/images/old.jpg"), 3000)
    _write_size_file(os.path.join(old_folder, "media/voices/old.mp3"), 6000)
    _write_size_file(os.path.join(old_folder, "media/emojis/old.gif"), 800)
    old_records = [
        {"t": day1 + 0, "s": 0, "d": core.fmt_datetime(day1), "dk": core.daykey_of(day1),
         "h": '<div class="row"><div class="who">Bob</div>'
              '<div class="bubble">Hello world 旧版</div></div>',
         "x": "Bob hello world 旧版", "k": "text"},
        {"t": day1 + 60, "s": 0, "d": core.fmt_datetime(day1 + 60), "dk": core.daykey_of(day1),
         "h": '<div class="row"><img class="pic" src="media/images/old.jpg"></div>',
         "x": "Bob image", "k": "image"},
        {"t": day1 + 120, "s": 0, "d": core.fmt_datetime(day1 + 120), "dk": core.daykey_of(day1),
         "h": '<div class="row"><div class="voice" data-src="media/voices/old.mp3" '
              'data-dur="6.5">6.5\u2033</div></div>',
         "x": "Bob voice", "k": "voice"},
        {"t": day1 + 180, "s": 0, "d": core.fmt_datetime(day1 + 180), "dk": core.daykey_of(day1),
         "h": '<div class="row"><div class="bubble">[视频] 40\u2033</div></div>',
         "x": "Bob video", "k": "video"},
        {"t": day1 + 240, "s": 0, "d": core.fmt_datetime(day1 + 240), "dk": core.daykey_of(day1),
         "h": '<div class="row"><img class="sticker-img" src="media/emojis/old.gif"></div>',
         "x": "Bob sticker", "k": "sticker"},
        {"t": day1 + 300, "s": 0, "d": core.fmt_datetime(day1 + 300), "dk": core.daykey_of(day1),
         "h": '<div class="row"><div class="bubble sys">系统消息</div></div>',
         "x": "系统消息", "k": "system"},
    ]
    _write_text_file(os.path.join(old_folder, "days.js"),
                     "window.WX_DAYS = %s;\n" % json.dumps([
                         {"key": core.daykey_of(day1), "label": core.fmt_day_label(core.daykey_of(day1)),
                          "count": len(old_records)},
                         {"key": core.daykey_of(day1 + 86400),
                          "label": core.fmt_day_label(core.daykey_of(day1 + 86400)),
                          "count": 3},
                     ], ensure_ascii=False))
    _write_text_file(os.path.join(old_folder, "days", "%s.js" % core.daykey_of(day1)),
                     "window.WX_DAY(%s, %s);\n" % (
                         json.dumps(core.daykey_of(day1)),
                         json.dumps(old_records, ensure_ascii=False)))
    # 故意写坏：解析器必须跳过它，而不是把整份导出弄崩
    _write_text_file(os.path.join(old_folder, "days", "%s.js" % core.daykey_of(day1 + 86400)),
                     'window.WX_DAY("%s", [ {"t": 0, oops );\n' % core.daykey_of(day1 + 86400))

    # ---- 朋友圈 ---------------------------------------------------------
    moments_folder = os.path.join(base, "朋友圈_20261105-20261106")
    _write_json_file(os.path.join(moments_folder, "moments.json"), {
        "account": "wxid_selftest_owner",
        "generated_at": core.fmt_datetime(day2),
        "moments": [
            {"id": "sns1", "tid": "sns1", "username": "wxid_alice",
             "nickname": "Alice", "display": "Alice", "create_time": day1,
             "text": "Hello world 朋友圈",
             "likes": [{"username": "wxid_Bob", "nickname": "Bob",
                        "display": "Bob", "time": day1 + 30}],
             "comments": [{"username": "wxid_Bob", "nickname": "Bob",
                           "display": "Bob", "time": day1 + 60,
                           "content": "Hello world 评论"}]},
            {"id": "sns2", "tid": "sns2", "username": "wxid_Bob",
             "nickname": "Bob", "display": "Bob", "create_time": day2,
             "text": "今天的天气", "likes": [
                 {"username": "wxid_alice", "nickname": "Alice",
                  "display": "Alice", "time": day2 + 30}],
             "comments": []},
        ],
    })
    _write_text_file(os.path.join(moments_folder, "index.html"),
                     "<!doctype html><title>朋友圈</title>\n")
    _write_json_file(os.path.join(base, "export_report.json"),
                     {"chats": 2, "moments": 1, "generated_at": core.fmt_datetime(day2)})
    return {
        "new_name": "测试会话",
        "old_name": "旧版会话",
        "new_count": len(new_records),
        "old_count": len(old_records),
        "old_meta_count": len(old_records) + 3,   # 第二天只有 days.js 元数据
        "day1": core.daykey_of(day1),
        "day2": core.daykey_of(day2),
    }


def run_selftest():
    """无窗口自检。返回进程退出码（0 = 全部通过）。"""
    temp_dir = tempfile.mkdtemp(prefix="wxanalysis_selftest_")
    checks = []
    failures = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))
        if not ok:
            failures.append("%s%s" % (name, ("（%s）" % detail) if detail else ""))

    try:
        print("自检临时目录：%s" % temp_dir)
        base = os.path.join(temp_dir, "selftest_export")
        expect = _make_selftest_export(base)

        # ---- 1. 目录识别 -------------------------------------------------
        chat_dirs, moments_paths = core.discover_exports(base)
        check("识别到 2 个会话目录", len(chat_dirs) == 2, chat_dirs)
        check("识别到朋友圈 moments.json", len(moments_paths) == 1, moments_paths)
        moments_dir = os.path.join(base, "朋友圈_20261105-20261106")
        check("拖放包含带日期朋友圈的目录", core.discovers_export_dir(base))
        legacy_dir = os.path.join(temp_dir, "legacy", "朋友圈")
        shutil.copytree(moments_dir, legacy_dir)
        legacy_chats, legacy_moments = core.discover_exports(os.path.dirname(legacy_dir))
        check("继续识别旧朋友圈目录", not legacy_chats and len(legacy_moments) == 1)

        export_root = core.ExportRoot(base).scan()
        check("ExportRoot 扫描没有致命错误", not export_root.errors, export_root.errors)
        check("扫描到 2 个会话", len(export_root.chats) == 2, len(export_root.chats))
        check("旧版目录（无 session.json）只给告警",
              any("session.json" in warn for warn in export_root.warnings),
              export_root.warnings)

        for chat in export_root.chats:
            chat.load()
        by_name = {chat.name: chat for chat in export_root.chats}
        new_chat = by_name.get(expect["new_name"])
        old_chat = by_name.get(expect["old_name"])
        check("找到新版会话", new_chat is not None, sorted(by_name))
        check("找到旧版会话", old_chat is not None, sorted(by_name))
        if new_chat is None or old_chat is None:
            raise RuntimeError("自检数据没有生成出两个会话")

        check("新版会话条数", len(new_chat.messages) == expect["new_count"],
              len(new_chat.messages))
        check("旧版会话条数", len(old_chat.messages) == expect["old_count"],
              len(old_chat.messages))

        # ---- 2. 统计 / 类别 ----------------------------------------------
        summary = core.build_analysis([new_chat])
        cats = {row["cat"]: row for row in summary["categories"]}
        check("类别：文本 3 条", cats["text"]["total"] == 3, cats["text"]["total"])
        check("类别：图片 4 条", cats["image"]["total"] == 4, cats["image"]["total"])
        check("图片 已导出 2 / 本机没有 1 / 仅缩略图 1",
              (cats["image"]["exported"], cats["image"]["missing"], cats["image"]["thumb"]) == (2, 1, 1),
              (cats["image"]["exported"], cats["image"]["missing"], cats["image"]["thumb"]))
        check("图片文件大小合计 6656 B", cats["image"]["size"] == 6656, cats["image"]["size"])
        check("语音 已导出 2 / 本机无音频 1",
              (cats["voice"]["exported"], cats["voice"]["missing"]) == (2, 1),
              (cats["voice"]["exported"], cats["voice"]["missing"]))
        check("语音时长合计 19.0 秒", abs(cats["voice"]["dur"] - 19.0) < 0.01,
              cats["voice"]["dur"])
        check("视频 已导出 1 / 本机无视频 1",
              (cats["video"]["exported"], cats["video"]["missing"]) == (1, 1),
              (cats["video"]["exported"], cats["video"]["missing"]))
        check("转发聊天记录内嵌媒体 1 个",
              cats["fwd"]["fwd_media"] == 1, cats["fwd"].get("fwd_media"))
        check("12 个类别都有统计", len(summary["categories"]) == 12,
              len(summary["categories"]))
        check("实况信息可用（新版导出）", summary["has_raw_extra"])
        check("实况 iOS 1 张 / 无实况 3 张",
              (summary["live"].get("ios"), summary["live"].get("none")) == (1, 3),
              summary["live"])
        check("发送者 Alice / Bob / 我",
              {row["name"] for row in summary["sender_rows"]} == {"Alice", "Bob", "我"},
              [row["name"] for row in summary["sender_rows"]])
        check("每日条数 2 天", len(summary["by_day"]) == 2, len(summary["by_day"]))
        check("24 小时分布有 24 格", len(summary["by_hour"]) == 24)
        check("星期分布有 7 格", len(summary["by_weekday"]) == 7)

        # ---- 3. 过滤 ------------------------------------------------------
        messages = summary["messages"]
        keyword = core.filter_messages(messages, {"keyword": "hello world"})
        check("关键词 hello world（空格 = AND）→ 3 条", len(keyword) == 3, len(keyword))
        only_image = core.filter_messages(messages, {"cat": "image"})
        check("类别过滤 图片 → 4 条", len(only_image) == 4, len(only_image))
        same_day = core.filter_messages(messages, {"date_from": expect["day1"],
                                                   "date_to": expect["day1"]})
        check("日期过滤第一天 → 16 条", len(same_day) == 16, len(same_day))
        voice_two = core.filter_messages(messages, {"cat": "voice", "voice_len": "2"})
        check("语音时长文本 2（子串命中 2.0″ 和 12″）→ 2 条",
              len(voice_two) == 2, [m.dur_text for m in voice_two])
        voice_gt = core.filter_messages(messages, {"cat": "voice", "voice_len": ">5"})
        check("语音时长 >5 → 1 条", len(voice_gt) == 1, [m.dur_text for m in voice_gt])
        voice_lt = core.filter_messages(messages, {"cat": "voice", "voice_len": "<3"})
        check("语音时长 <3 → 1 条", len(voice_lt) == 1, [m.dur_text for m in voice_lt])
        video_one = core.filter_messages(messages, {"cat": "video", "video_len": "1"})
        check("视频时长文本 1 → 1 条", len(video_one) == 1, [m.dur_text for m in video_one])
        check("实况=有实况 → 1 张",
              len(core.filter_messages(messages, {"live": "有实况"})) == 1)
        check("实况=iOS → 1 张",
              len(core.filter_messages(messages, {"live": "实况=iOS"})) == 1)
        check("实况=安卓 → 0 张",
              len(core.filter_messages(messages, {"live": "实况=安卓"})) == 0)
        check("实况=无实况 → 3 张",
              len(core.filter_messages(messages, {"live": "无实况"})) == 3)
        thumbnail = core.filter_messages(messages, {"status": core.STATUS_THUMB})
        check("状态 仅缩略图 → 1 条", len(thumbnail) == 1, len(thumbnail))
        exported = core.filter_messages(messages, {"status": core.STATUS_EXPORTED})
        check("状态 已导出 → 7 条", len(exported) == 7, len(exported))

        # ---- 4. 排序 ------------------------------------------------------
        by_size = core.sort_messages(messages, "size", True)
        check("按文件大小降序，第一条 65536 B", by_size[0].size == 65536, by_size[0].size)
        by_dur = core.sort_messages(messages, "dur", True)
        check("按时长降序，第一条 12.3″", abs(by_dur[0].dur - 12.3) < 0.01, by_dur[0].dur)
        by_time = core.sort_messages(messages, "t", True)
        check("按发送时间降序，第一条是最晚的",
              by_time[0].t == max(m.t for m in messages), by_time[0].t)
        by_size_asc = core.sort_messages(messages, "size", False)
        check("按文件大小升序，第一条 0 B", by_size_asc[0].size == 0, by_size_asc[0].size)

        # ---- 5. CSV -------------------------------------------------------
        csv_path = os.path.join(temp_dir, "messages.csv")
        core.write_csv(csv_path, core.MESSAGE_CSV_HEADERS,
                       core.message_csv_rows(keyword))
        with open(csv_path, "rb") as handle:
            raw = handle.read()
        check("CSV 带 UTF-8 BOM", raw.startswith(b"\xef\xbb\xbf"))
        lines = [line for line in raw.decode("utf-8-sig").splitlines() if line]
        check("CSV 行数 = 表头 + 3", len(lines) == 4, len(lines))
        check("CSV 里有 Hello world", "Hello world" in raw.decode("utf-8-sig"))

        # ---- 6. 旧版导出降级 ---------------------------------------------
        old_summary = core.build_analysis([old_chat])
        old_cats = {row["cat"]: row for row in old_summary["categories"]}
        check("旧版：图片按 HTML 推断为已导出",
              old_cats["image"]["exported"] == 1, old_cats["image"])
        old_voice = next(m for m in old_chat.messages if m.cat == "voice")
        check("旧版：语音时长来自 data-dur=6.5",
              abs((old_voice.dur or 0) - 6.5) < 0.01, old_voice.dur)
        old_video = next(m for m in old_chat.messages if m.cat == "video")
        check("旧版：视频时长来自 [视频] 40″",
              abs((old_video.dur or 0) - 40.0) < 0.01, old_video.dur)
        check("旧版：没有 o 字段 → 没有实况信息", not old_summary["has_raw_extra"])
        check("旧版：实况过滤 0 条（界面会如实说明，不是错误）",
              len(core.filter_messages(old_chat.messages, {"live": "有实况"})) == 0)
        old_daily = core.daily_rows([old_chat])
        check("旧版：坏日文件由 days.js 元数据兜底",
              sum(row["count"] for row in old_daily) == expect["old_meta_count"],
              sum(row["count"] for row in old_daily))
        check("旧版：坏日文件没有拖垮解析", len(old_chat.messages) == expect["old_count"],
              len(old_chat.messages))

        # ---- 7. 朋友圈 ----------------------------------------------------
        source = core.MomentsSource(moments_paths[0])
        moments = source.load()
        stats = moments["stats"]
        check("朋友圈 动态 2 / 点赞 2 / 评论 1",
              (stats["moments"], stats["likes"], stats["comments"]) == (2, 2, 1), stats)
        people = {item["display"]: item for item in moments["people"]}
        check("朋友圈按人物统计（Bob 1 赞 1 评）",
              people.get("Bob", {}).get("likes") == 1
              and people.get("Bob", {}).get("comments") == 1,
              people.get("Bob"))
        person_key = (people.get("Bob") or {}).get("key", "")
        events = core.filter_moments_events(moments["events"], person_key)
        check("朋友圈按人物过滤 → 2 条互动", len(events) == 2, len(events))
        check("朋友圈页面 index.html 存在", bool(source.html_path))
        merged_moments = core.merge_moments([moments])
        check("朋友圈合并去重后仍是 2 条动态",
              merged_moments["stats"]["moments"] == 2)

        # ---- 8. 合并分析 --------------------------------------------------
        merged = core.build_analysis([new_chat, old_chat])
        check("合并消息数 = 新版 + 旧版",
              merged["total"] == expect["new_count"] + expect["old_count"], merged["total"])
        merged_cats = {row["cat"]: row for row in merged["categories"]}
        check("合并后 图片 5 条", merged_cats["image"]["total"] == 5,
              merged_cats["image"]["total"])

        # ---- 9. 发送者互动：间隔 / 直方图 / 对话发起轮次 --------------------
        senders = merged.get("sender_rows") or []
        sender_name = senders[0]["name"] if senders else ""
        interval_rows, gaps, istats = core.sender_interval_rows(messages, sender_name)
        check("发送者间隔：能列出该发送者的每条消息",
              len(interval_rows) == istats["count"] and len(interval_rows) > 0,
              (sender_name, len(interval_rows)))
        hist = core.interval_histogram(gaps, 1, "分钟")
        check("发送者间隔：直方图条数求和 = 可算间隔数",
              sum(row["count"] for row in hist) == len(gaps),
              (sum(row["count"] for row in hist), len(gaps)))
        sessions, gap_seconds = core.conversation_sessions(messages, 5, "分钟")
        init_rows, init_stats = core.initiator_rows(messages, 5, "分钟")
        check("对话发起轮次：分段 + 发起者占比合计 100%",
              bool(sessions) and init_stats["sessions"] == len(sessions)
              and abs(sum(row["share"] for row in init_rows) - 100.0) < 1e-6,
              (len(sessions), [row["share"] for row in init_rows]))
        check("对话发起轮次：阈值能精确到秒",
              core.conversation_sessions(messages, 30, "秒")[1] == 30.0)
        # 新增：对话结束轮次 / 对话明细（全部段落，不再只取最近 40 段）
        end_rows, end_stats = core.ender_rows(messages, 5, "分钟")
        check("对话结束轮次：段数一致 + 结束者占比合计 100%",
              end_stats["sessions"] == len(sessions)
              and abs(sum(row["share"] for row in end_rows) - 100.0) < 1e-6,
              (len(sessions), [row["share"] for row in end_rows]))
        details = core.session_detail_rows(sessions, "initiator")
        check("对话明细：每段一行，时间段/条数/发起者/消息内容齐全",
              len(details) == len(sessions) and all(
                  row.get("span") and row.get("count") is not None
                  and row.get("initiator") and row.get("summary") is not None
                  for row in details), len(details))
        end_details = core.session_detail_rows(sessions, "ender")
        check("结束明细：用每段最后一条消息的发送者/内容",
              len(end_details) == len(sessions) and all(
                  row.get("ender") == session.get("ender")
                  and row.get("summary") == session.get("last_summary")
                  for row, session in zip(end_details, sessions)), len(end_details))
        mini = [core.Message(t=1794000000, who="A", chat="mini", summary="第一句", cat="text"),
                core.Message(t=1794000060, who="B", chat="mini", summary="最后一句", cat="text")]
        mini_sessions, _ = core.conversation_sessions(mini, 5, "分钟")
        check("结束者可以和发起者不同（分段边界正确）",
              bool(mini_sessions) and mini_sessions[0].get("initiator") == "A"
              and mini_sessions[0].get("ender") == "B"
              and mini_sessions[0].get("last_summary") == "最后一句",
              mini_sessions[:1])
        event_rows = core.moment_event_rows(moments["events"])
        check("朋友圈互动行带“动态的发布者”",
              bool(event_rows) and all(row.get("author") is not None for row in event_rows),
              event_rows[:1])
        searched = core.filter_moments_events(moments["events"], "", "点赞")
        check("朋友圈互动支持搜索", len(searched) == 2, len(searched))

        # ---- 10. 坏目录不崩 -----------------------------------------------
        bad_dir = os.path.join(temp_dir, "坏目录")
        _write_text_file(os.path.join(bad_dir, "session.json"), "{ not json")
        bad_root = core.ExportRoot(bad_dir).scan()
        check("坏 session.json 不崩、只记错误",
              bad_root.empty and bool(bad_root.errors), bad_root.errors)
        empty_root = core.ExportRoot(os.path.join(temp_dir, "不存在")).scan()
        check("不存在的目录不崩", empty_root.empty)

        # ---- 输出摘要 -----------------------------------------------------
        print("")
        print("会话 %d 个（新版 1 + 旧版 1）· 消息 %d 条（新版 %d / 旧版 %d）" % (
            len(export_root.chats), merged["total"],
            expect["new_count"], expect["old_count"]))
        print("类别：" + " · ".join(
            "%s %d" % (row["label"], row["total"])
            for row in merged["categories"] if row["total"]))
        image_row = merged_cats["image"]
        print("图片：%d 条 · 已导出 %d · 本机没有 %d · 仅缩略图 %d · 合计 %s" % (
            image_row["total"], image_row["exported"], image_row["missing"],
            image_row["thumb"], core.fmt_bytes(image_row["size"]) or "0 B"))
        print("语音：%d 条 · 已导出 %d · 本机无音频 %d · 时长合计 %s" % (
            merged_cats["voice"]["total"], merged_cats["voice"]["exported"],
            merged_cats["voice"]["missing"], core.fmt_total_dur(merged_cats["voice"]["dur"])))
        print("视频：%d 条 · 已导出 %d · 本机无视频 %d" % (
            merged_cats["video"]["total"], merged_cats["video"]["exported"],
            merged_cats["video"]["missing"]))
        print("过滤：关键词 hello world %d 条 · 语音时长 2 → %d 条（2.0″ + 12″）"
              " · <3 → %d 条 · >5 → %d 条 · 实况=iOS %d 条" % (
                  len(keyword), len(voice_two), len(voice_lt), len(voice_gt),
                  len(core.filter_messages(messages, {"live": "实况=iOS"}))))
        print("排序：大小↓ 首条 %s · 时长↓ 首条 %s · 时间↓ 首条 %s" % (
            core.fmt_bytes(by_size[0].size), by_dur[0].dur_text,
            core.fmt_datetime(by_time[0].t)))
        print("旧版降级：语音 6.5″ / 视频 40″ 来自 HTML，坏日文件被跳过，"
              "没有实况信息（界面会注明）")
        print("朋友圈：动态 %d · 点赞 %d · 评论 %d · 人物 %d（Bob 过滤 %d 条）" % (
            stats["moments"], stats["likes"], stats["comments"],
            stats["people"], len(events)))
        print("CSV：表头 + %d 行，UTF-8 BOM 正常" % (len(lines) - 1))
        print("检查项 %d 个，失败 %d 个" % (len(checks), len(failures)))
        if failures:
            print("")
            print("SELFTEST FAILED")
            for item in failures:
                print("  ✗ %s" % item)
            return 1
        print("")
        print("SELFTEST OK")
        return 0
    except Exception:
        print("")
        print("SELFTEST FAILED（自检自己抛异常）")
        traceback.print_exc()
        return 1
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# --probe：无窗口加载真实导出，打印条数
# ---------------------------------------------------------------------------

def probe_folder(target):
    """加载一个真实导出目录并打印统计。返回错误数（0 = 正常）。"""
    print("=" * 72)
    print("导出目录：%s" % target)
    if not os.path.isdir(target):
        print("  ! 不是文件夹，跳过")
        return 1
    started = time.time()
    try:
        export_root = core.ExportRoot(target).scan()
    except Exception as exc:
        print("  ! 扫描失败：%s" % exc)
        return 1
    print("  扫描完成：会话 %d 个 · 朋友圈 %d 个 · 错误 %d 条（%.2fs）" % (
        len(export_root.chats), len(export_root.moments_sources),
        len(export_root.errors), time.time() - started))
    for message in (export_root.errors or [])[:6]:
        print("  ! %s" % message)
    for message in (export_root.warnings or [])[:6]:
        print("  ~ %s" % message)
    if export_root.report and isinstance(export_root.report, dict):
        report = export_root.report
        parts = []
        for key in ("generated_at", "chats", "moments", "accounts"):
            if key not in report:
                continue
            value = report[key]
            if isinstance(value, (list, dict)):
                parts.append("%s=%d 项" % (key, len(value)))
            else:
                parts.append("%s=%s" % (key, value))
        if parts:
            print("  export_report：%s" % " · ".join(parts))

    chats = []
    for chat in export_root.chats:
        begin = time.time()
        try:
            chat.load()
        except Exception as exc:
            print("  ! 会话「%s」解析失败：%s" % (chat.name, exc))
            continue
        chats.append(chat)
        info = chat.summary() or {}
        span = core.fmt_span(info.get("first", 0), info.get("last", 0)) or "未知"
        files = chat.parsed_files
        print("  · %s%s 条 · %s 天 · %s · %s 个日文件 · %.1fs" % (
            core.pad_display("「%s」" % chat.name, 16),
            core.fmt_num(len(chat.messages)), core.fmt_num(info.get("active_days", 0)),
            span, core.fmt_num(files), time.time() - begin))
        if chat.bad_files:
            print("      ! 有 %d 个日文件解析失败（已跳过）" % chat.bad_files)
        if chat.bad_records:
            print("      ! 有 %d 条坏记录被跳过" % chat.bad_records)

    if chats:
        summary = core.build_analysis(chats)
        print("  合并：%s 条消息 · %s 天 · %s ~ %s · 发送者 %d 人" % (
            core.fmt_num(summary["total"]), core.fmt_num(summary["active_days"]),
            core.fmt_date(summary["first"]) or "?", core.fmt_date(summary["last"]) or "?",
            len(summary["sender_rows"])))
        print("  发送者：" + " · ".join(
            "%s %s" % (row["name"], core.fmt_num(row["count"]))
            for row in summary["sender_rows"][:8]))
        print("  消息类别统计：")
        for row in summary["categories"]:
            if not row["total"]:
                continue
            print("    %s %s" % (core.pad_display(row["label"], 12), row["remark"]))
        live = summary.get("live") or {}
        if summary.get("has_raw_extra"):
            print("  实况信息：有（iOS %d / 安卓 %d / 平台未知 %d）" % (
                live.get("ios", 0), live.get("android", 0), live.get("unknown", 0)))
        else:
            print("  实况信息：没有（旧版导出，没有 o.live 字段）")
        print("  日文件失败 %d 个 · 坏记录 %d 条" % (
            summary.get("bad_files", 0),
            sum(getattr(chat, "bad_records", 0) for chat in chats)))

    for source in export_root.moments_sources:
        try:
            data = source.load()
        except Exception as exc:
            print("  ! 朋友圈读取失败：%s" % exc)
            continue
        stats = data.get("stats") or {}
        print("  朋友圈「%s」：动态 %s · 点赞 %s · 评论 %s · 人物 %s · 作者 %s · %s" % (
            source.name, core.fmt_num(stats.get("moments", 0)),
            core.fmt_num(stats.get("likes", 0)), core.fmt_num(stats.get("comments", 0)),
            core.fmt_num(stats.get("people", 0)), core.fmt_num(stats.get("authors", 0)),
            core.fmt_span(stats.get("first", 0), stats.get("last", 0)) or "无时间"))
        people = data.get("people") or []
        if people:
            print("    互动最多：" + " · ".join(
                "%s（赞 %d / 评 %d）" % (item.get("display") or "?", item.get("likes", 0),
                                        item.get("comments", 0))
                for item in people[:5]))

    print("  总耗时 %.2fs" % (time.time() - started))
    return 1 if export_root.errors else 0


def run_probe(targets):
    failed = 0
    for target in targets:
        failed += probe_folder(target)
    print("=" * 72)
    if failed:
        print("PROBE 完成，但有 %d 个目录报告了问题（见上面的 ! 行）" % failed)
    else:
        print("PROBE OK")
    return 0


# ---------------------------------------------------------------------------
# GUI 启动 / 命令行入口
# ---------------------------------------------------------------------------

def _ensure_std_streams():
    """pythonw.exe 没有控制台，sys.stdout/stderr 会是 None；补成 devnull，print 才不会炸。"""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except Exception:
                pass


def _show_error_box(root, message):
    """GUI 起不来时尽量让用户看到原因（pythonw 下没有控制台可看）。"""
    try:
        if root is not None:
            messagebox.showerror(APP_TITLE, message)
            return
        box = tk.Tk()
        box.withdraw()
        messagebox.showerror(APP_TITLE, message)
        box.destroy()
    except Exception:
        pass


def run_gui(paths):
    _ensure_std_streams()
    if not TK_AVAILABLE:
        print("tkinter 不可用：%s" % TK_ERROR)
        print("可以先用 --selftest / --probe 验证解析功能。")
        return 3
    try:
        root = tk.Tk()
    except Exception as exc:
        print("无法创建窗口（没有可用的显示环境？）：%s: %s" % (type(exc).__name__, exc))
        _show_error_box(None, "无法创建窗口：%s: %s" % (type(exc).__name__, exc))
        return 4
    app = None
    try:
        app = AnalysisApp(root, initial_paths=paths)
    except Exception as exc:
        print("构建界面失败：")
        traceback.print_exc()
        try:
            root.destroy()
        except Exception:
            pass
        _show_error_box(None, "构建界面失败：%s: %s" % (type(exc).__name__, exc))
        return 5
    try:
        root.mainloop()
    finally:
        del app
        try:
            root.destroy()
        except Exception:
            pass
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    _ensure_std_streams()
    for stream in (sys.stdout, sys.stderr):
        try:                                   # 控制台/重定向都按 UTF-8 输出，中文不乱码
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if any(arg in ("-h", "--help", "/?") for arg in args):
        print(USAGE)
        return 0
    if "--selftest" in args:
        return run_selftest()
    if "--probe" in args:
        index = args.index("--probe")
        targets = [arg for arg in args[index + 1:] if not arg.startswith("-")]
        if not targets:
            print("用法：python wechat_analysis.py --probe <导出目录> [更多目录…]")
            return 2
        return run_probe(targets)
    paths = [arg for arg in args if not arg.startswith("-")]
    return run_gui(paths)


if __name__ == "__main__":
    sys.exit(main())

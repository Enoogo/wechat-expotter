# -*- coding: utf-8 -*-
"""
gui.py — 微信聊天记录导出 + 防撤回 图形界面（tkinter，纯标准库）

启动：双击 gui.cmd（用 pythonw.exe，无控制台窗口）

界面约定：
    * 所有耗时任务都在后台线程里跑，进度/日志通过 queue 回到主线程；
    * ``_pump`` 是主线程的"泵"，任何一条消息解析出错都不能把泵弄死
      （旧版本就是这里一个 IndexError 让整个界面再也不刷新、进度条卡住、
      看起来像"导出到一半不动了"）。
"""
from __future__ import annotations

import os
import re
import csv
import math
import time
import queue
import threading
from types import SimpleNamespace
import datetime
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog, font as tkfont

import wxcore
import wxmedia
import wxexport
import antirevoke
import wxsns
import wxkey

from expandable_tree import ExpandableTree
from app_version import APP_VERSION

APP_TITLE = f"WeChat Expotter v{APP_VERSION}"
BG = "#f0f0f0"
PANEL2 = "#ffffff"
FG = "#222222"
DIM = "#666666"
ACCENT = "#005a9e"
GREEN = "#176433"

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = wxcore.CONFIG_PATH

# 网页格式：界面文字 ↔ config.json 里的值。按天拆分已删除（默认且推荐连贯连续）。
FORMAT_CHOICES = (("连贯连续（推荐）", "continuous"),
                  ("单文件", "single"))
FORMAT_LABELS = [c[0] for c in FORMAT_CHOICES]

# 发送时间格式：界面文字 ↔ strftime 编码。默认 23:57:34 2026-07-08 Wed（带星期）。
TIME_CHOICES = (("23:57:34 2026-07-08 Wed", "%H:%M:%S %Y-%m-%d %a"),
                ("12:44:57 2026-05-28", "%H:%M:%S %Y-%m-%d"),
                ("2026-05-28 12:44:57", "%Y-%m-%d %H:%M:%S"),
                ("05-28 12:44", "%m-%d %H:%M"),
                ("12:44", "%H:%M"),
                ("自定义", ""))
TIME_LABELS = [c[0] for c in TIME_CHOICES]
DEFAULT_TIME_PATTERN = "%H:%M:%S %Y-%m-%d %a"


def time_preset_of(pattern):
    """当前编码 → 界面上的预设名字（自定义编码返回“自定义”）。"""
    p = (pattern or "").strip()
    for label, pat in TIME_CHOICES:
        if pat and pat == p:
            return label
    return "自定义"


def time_pattern_of(label):
    for lab, pat in TIME_CHOICES:
        if lab == label:
            return pat
    return ""


def format_label(value):
    for label, val in FORMAT_CHOICES:
        if val == value:
            return label
    return FORMAT_CHOICES[0][0]


def format_value(label):
    for lab, val in FORMAT_CHOICES:
        if lab == label:
            return val
    return "continuous"

load_settings = wxcore.load_config
save_settings = wxcore.save_config
CFG = wxcore.DEFAULT_CONFIG


# --------------------------------------------------------------------------- #
# 通用表格：列标题右键显示/隐藏列、导出 CSV；表头左右拖动换列序。
# 轻量：只用 ttk.Treeview 自带的 displaycolumns，不存第二份数据、不重画整表。
# --------------------------------------------------------------------------- #
class SmartTree(ExpandableTree):
    """带“列菜单 + 拖动换列 + 导出 CSV”的 Treeview。"""

    def __init__(self, master, columns, **kw):
        self._all_columns = list(columns)
        self._order = list(columns)
        kw.setdefault("show", "headings")
        super().__init__(master, columns=tuple(columns), **kw)
        self._drag_col = ""
        self._drag_x = 0
        self._dragged = False
        self._row_ids = []
        self._query = ""
        self._extra_search = {}
        self._sort_col = ""
        self._descending = False
        self.sort_values = {}
        for cid in columns:
            self.heading(cid, command=lambda c=cid: self._sort_by(c))
        self._menu = tk.Menu(self, tearoff=0)
        self._menu_vars = {cid: tk.BooleanVar(self) for cid in self._all_columns}
        self.bind("<Button-3>", self._column_menu, add="+")
        self.bind("<ButtonPress-1>", self._head_press, add="+")
        self.bind("<B1-Motion>", self._head_motion, add="+")
        self.bind("<ButtonRelease-1>", self._head_release, add="+")

    def insert(self, parent, index, iid=None, **kw):
        row = super().insert(parent, index, iid=iid, **kw)
        self._row_ids.append(row)
        return row

    def clear_rows(self):
        self.delete(*self._row_ids)
        self._row_ids.clear()
        self._extra_search.clear()
        self.sort_values.clear()

    def add_search(self, parent, before=None):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(3, 4), before=before)
        ttk.Label(row, text="搜索表格").pack(side="left")
        search = tk.StringVar(row)
        ttk.Entry(row, textvariable=search, width=20).pack(side="left", padx=4)
        ttk.Button(row, text="清空", command=lambda: search.set("")).pack(side="left")
        search.trace_add("write", lambda *_: self.filter_rows(search.get()))

    def filter_rows(self, query=None, extra=None):
        if query is not None:
            self._query = query
        if extra is not None:
            self._extra_search = extra
        words = self._query.casefold().split()
        rows = self._row_ids
        selection = set(self.selection())
        if words:
            rows = []
            for iid in self._row_ids:
                text = " ".join((*map(str, self.item(iid, "values")),
                                 self._extra_search.get(iid, ""))).casefold()
                if all(word in text for word in words):
                    rows.append(iid)
        if self._sort_col:
            def key(iid):
                val = self.sort_values.get((iid, self._sort_col), self.set(iid, self._sort_col))
                try:
                    return (0, float(str(val).replace(",", "")), "")
                except ValueError:
                    return (1, 0, str(val).casefold())
            rows = sorted(rows, key=key, reverse=self._descending)
        self.set_children("", *rows)
        kept = [iid for iid in rows if iid in selection]
        if len(kept) != len(selection):
            self.selection_set(kept)

    def _sort_by(self, cid):
        if not self._dragged:
            self._descending = cid == self._sort_col and not self._descending
            self._sort_col = cid
            self.filter_rows()
        self._dragged = False

    # ---------------- 列显隐 / 顺序 ----------------
    def visible_columns(self):
        return list(self._order)

    def set_visible_columns(self, order):
        wanted = [c for c in order if c in self._all_columns]
        self._order = wanted or list(self._all_columns)
        self.configure(displaycolumns=tuple(self._order))

    def _column_menu(self, event):
        menu = self._menu
        menu.delete(0, "end")
        if self.identify_region(event.x, event.y) == "heading":
            for cid in self._all_columns:
                var = self._menu_vars[cid]
                var.set(cid in self._order)
                label = ""
                try:
                    label = str(self.heading(cid, "text") or cid)
                except Exception:
                    label = cid
                menu.add_checkbutton(
                    label=label, variable=var,
                    command=lambda c=cid, v=var: self._toggle_column(c, v.get()))
            menu.add_separator()
            menu.add_command(label="全部显示", command=lambda: self.set_visible_columns(
                list(self._all_columns)))
            menu.add_separator()
        self.add_row_action(menu, event)
        menu.add_command(label="导出 CSV…", command=self.export_csv)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _toggle_column(self, cid, show):
        order = list(self._order)
        if show and cid not in order:
            # 按原始列顺序插回去，避免忽左忽右
            idx = self._all_columns.index(cid)
            pos = len(order)
            for i, other in enumerate(order):
                if self._all_columns.index(other) > idx:
                    pos = i
                    break
            order.insert(pos, cid)
        elif not show and len(order) > 1:
            order.remove(cid)
        self.set_visible_columns(order)
        self._menu_vars[cid].set(cid in self._order)

    # ---------------- 拖动表头换列 ----------------
    def _head_press(self, event):
        try:
            if self.identify_region(event.x, event.y) != "heading":
                return
            self._drag_col = self.identify_column(event.x)
            self._dragged = False
            self._drag_x = event.x
        except Exception:
            self._drag_col = ""

    def _head_motion(self, event):
        if not self._drag_col:
            return
        try:
            if abs(event.x - self._drag_x) < 14:
                return
            target = self.identify_column(event.x)
            if not target or target == self._drag_col:
                return
            if not self._order:
                return
            src = int(self._drag_col.replace("#", "")) - 1
            dst = int(target.replace("#", "")) - 1
            if not (0 <= src < len(self._order) and 0 <= dst < len(self._order)):
                return
            order = list(self._order)
            order.insert(dst, order.pop(src))
            self.set_visible_columns(order)
            self._drag_col = target
            self._dragged = True
        except Exception:
            pass

    def _head_release(self, _event):
        self._drag_col = ""

    # ---------------- 导出 CSV ----------------
    def export_csv(self, path=None):
        rows = self.get_children()
        if not rows:
            messagebox.showinfo(APP_TITLE, "这张表还没有数据。", parent=self.winfo_toplevel())
            return 0
        if not path:
            path = filedialog.asksaveasfilename(
                parent=self.winfo_toplevel(), title="导出这张表",
                defaultextension=".csv",
                filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
                initialfile="表格_%s.csv" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        if not path:
            return 0
        cols = [c for c in self._order if c in self._all_columns]
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow([str(self.heading(c, "text") or c) for c in cols])
            for iid in rows:
                vals = self.item(iid, "values")
                w.writerow([vals[self._all_columns.index(c)]
                            if self._all_columns.index(c) < len(vals) else ""
                            for c in cols])
        return len(rows)



# --------------------------------------------------------------------------- #
# 可选中的标签
# --------------------------------------------------------------------------- #
# tkinter / ttk 的 Label 天生不能选中文字；用户要“所有界面文字都能选中复制”。
# 这里用**只读的 Text** 冒充 Label：
#   * 外观按原来的 ttk 样式（字体/颜色/背景）走，看起来还是普通标签；
#   * state="disabled" ⇒ 不能输入、不能删除、不能粘贴（内容不可更改）；
#   * 但 Text 的鼠标选择 / Ctrl+C / 双击选词 / 右键复制都可用。
# 然后把 ttk.Label 指到这个类上，界面代码一行都不用改。
class SelectableLabel(tk.Text):
    """只读、可选中复制的 Label 替身（兼容 ttk.Label 的常用参数）。"""

    _MISS = object()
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
        self._anchor = str(opts.pop("anchor", "w") or "w")
        self._explicit_width = opts.pop("width", None)
        self._font_opt = opts.pop("font", None)
        self._fg_opt = opts.pop("foreground", None)
        self._bg_opt = opts.pop("background", None)
        cursor = opts.pop("cursor", "xterm")
        padding = opts.pop("padding", None)
        # ttk 专属 / 我们不支持的选项，直接丢掉
        for key in ("class_", "name", "image", "compound", "takefocus",
                    "underline", "state", "row", "column", "sticky", "padx", "pady"):
            opts.pop(key, None)
        padx = pady = 0
        if isinstance(padding, (tuple, list)):
            if len(padding) == 2:
                padx, pady = int(padding[0] or 0), int(padding[1] or 0)
            elif len(padding) == 4:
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
        self._proxy = None
        self._font_cache = None
        if self._var is not None:
            try:
                self._proxy = self._var.trace_add("write", lambda *a: self._refresh())
            except Exception:
                self._proxy = None
        self._refresh(resize=True)
        # 右键菜单：复制 / 全选 / 复制整段
        self.bind("<Button-3>", self._popup_menu)
        self.bind("<Control-a>", self._select_all)
        self.bind("<Control-A>", self._select_all)

    # -- 样式 --------------------------------------------------------------
    def _resolve_style(self, master):
        font = self._font_opt
        fg = self._fg_opt
        bg = self._bg_opt
        st = None
        try:
            st = ttk.Style(master)
        except Exception:
            st = None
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
        if not fg:
            fg = "#000000"
        if not font:
            font = "TkDefaultFont"
        return font, fg, bg

    def _selection_colors(self, master):
        st = None
        try:
            st = ttk.Style(master)
        except Exception:
            st = None
        selbg, selfg = "", ""
        if st is not None:
            for name in ("TEntry", "Treeview", "TCombobox", "."):
                try:
                    selbg = selbg or st.lookup(name, "selectbackground") or ""
                    selfg = selfg or st.lookup(name, "selectforeground") or ""
                except Exception:
                    pass
                if selbg and selfg:
                    break
        return selbg or "#cce4f7", selfg or FG

    def _tkfont(self):
        if self._font_cache is None:
            try:
                self._font_cache = tkfont.Font(font=self.cget("font"))
            except Exception:
                self._font_cache = tkfont.nametofont("TkDefaultFont")
        return self._font_cache

    # -- 文本 / 尺寸 -------------------------------------------------------
    def _display_lines(self, text):
        """按 wraplength（像素）预折行；Text 自己不再二次折行。"""
        text = text if text is not None else ""
        if not self._wraplength or self._wraplength <= 0:
            return text.split("\n") or [""]
        font = self._tkfont()
        try:
            limit = int(self._wraplength)
        except (TypeError, ValueError):
            limit = 0
        out = []
        for para in text.split("\n"):
            if not para:
                out.append("")
                continue
            line = ""
            for ch in para:
                cand = line + ch
                if line and limit and font.measure(cand) > limit:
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

    def _refresh(self, resize=False):
        if self._var is not None:
            try:
                self._text = str(self._var.get() or "")
            except Exception:
                pass
        lines = self._display_lines(self._text)
        display = "\n".join(lines)
        # 写入时临时 normal，写完立刻 disabled：用户永远改不了内容
        super().configure(state="normal")
        self.delete("1.0", "end")
        if display:
            self.insert("1.0", display, (self._tag,))
        if resize or True:
            font = self._tkfont()
            if self._explicit_width not in (None, ""):
                try:
                    width = max(1, int(self._explicit_width))
                except (TypeError, ValueError):
                    width = 1
            else:
                try:
                    maxpx = max([font.measure(line) for line in lines] or [0])
                except Exception:
                    maxpx = 0
                unit = max(1, font.measure("0") or font.measure("m") or 8)
                width = max(1, int(math.ceil(maxpx / float(unit))) + 1)
            super().configure(width=width, height=max(1, len(lines)), wrap="none")
        super().configure(state="disabled")

    def set_text(self, text):
        self._text = str(text or "")
        self._refresh()

    def get_text(self):
        return self._text

    # -- 兼容 ttk.Label 的接口 --------------------------------------------
    def configure(self, cnf=None, **kw):
        opts = dict(cnf or {})
        opts.update(kw)
        need = False
        if "text" in opts:
            self._text = str(opts.pop("text") or "")
            need = True
        if "textvariable" in opts:
            self._set_var(opts.pop("textvariable"))
            need = True
        if "style" in opts:
            self._style_name = opts.pop("style") or "TLabel"
            font, fg, bg = self._resolve_style(self.master)
            super().configure(font=font, foreground=fg, background=bg)
            self._font_cache = None
            need = True
        for key, attr in (("font", "_font_opt"), ("foreground", "_fg_opt"),
                          ("background", "_bg_opt")):
            if key in opts:
                setattr(self, attr, opts.pop(key))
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
            self._explicit_width = opts.pop("width")
            need = True
        # 不允许把 state 改回 normal（否则就“可编辑”了）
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

    def _set_var(self, var):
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

    # -- 复制 --------------------------------------------------------------
    def _select_all(self, _event=None):
        self.tag_add("sel", "1.0", "end-1c")
        self.mark_set("insert", "1.0")
        self.see("1.0")
        return "break"

    def _copy_selection(self):
        try:
            text = self.get("sel.first", "sel.last")
        except Exception:
            text = ""
        if not text:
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

    def _popup_menu(self, event):
        menu = tk.Menu(self, tearoff=0)
        try:
            has_sel = bool(self.tag_ranges("sel"))
        except Exception:
            has_sel = False
        menu.add_command(label="复制选中", command=self._copy_selection,
                         state="normal" if has_sel else "disabled")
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


# 全局替换：gui.py 里所有 ttk.Label(...) 都变成“可选中标签”
ttk.Label = SelectableLabel


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.queue = queue.Queue()
        self.busy = False
        self._jobs = set()
        self.cancel_flags = {name: threading.Event() for name in ("chat", "sns")}
        self.sessions = []
        self.session_counts = {}
        self.iid_to_user = {}
        self.anti_status = []
        self._key_watch_stop = threading.Event()
        self._key_watch_lock = threading.Lock()
        self._key_watch_state = {"data_root": "", "account": "",
                                 "enabled": False, "busy": False}
        self._key_watch_thread = None
        self._key_fetch_deferred_refresh = False
        self._key_need_cache_sig = None
        self._key_need_cache_value = False

        self.export_log = wxcore.Logger("export", echo=False,
                                        callback=lambda l: self.queue.put(("log_export", l)))
        self.anti_log = wxcore.Logger("antirevoke", echo=False,
                                      callback=lambda l: self.queue.put(("log_anti", l)))
        self.sns_logger = wxcore.Logger("sns", echo=False,
                                        callback=lambda l: self.queue.put(("log_sns", l)))
        self.logger = self.export_log

        self.data_root = tk.StringVar(value=self.settings.get("data_root", wxcore.DEFAULT_DATA_ROOT))
        self.account = tk.StringVar(value=self.settings.get("account", ""))
        self.out_dir = tk.StringVar(
            value=self.settings.get("out_dir", os.path.join(os.path.expanduser("~"), "WeChatExport")))
        self.since = tk.StringVar(value=self.settings.get("since", "") or "")
        self.until = tk.StringVar(value=self.settings.get("until", "") or "")
        self.voice_mode = tk.StringVar(value=self.settings.get("voice_mode", "mp3"))
        self.transcript = tk.BooleanVar(value=self.settings.get("transcript", True))
        self.incremental = tk.BooleanVar(value=self.settings.get("incremental", True))
        self.overwrite = tk.BooleanVar(value=False)
        self.include_system = tk.BooleanVar(value=self.settings.get("include_system", True))
        self.images = tk.BooleanVar(value=self.settings.get("images", True))
        self.videos = tk.BooleanVar(value=self.settings.get("videos", True))
        self.avatars = tk.BooleanVar(value=self.settings.get("avatars", True))
        self.files = tk.BooleanVar(value=self.settings.get("files", False))
        self.emojis = tk.BooleanVar(value=self.settings.get("emojis", True))
        self.export_format = tk.StringVar(
            value=format_label(self.settings.get("format", "continuous")))
        self.html_chat_width = tk.StringVar(value=str(self.settings.get("html_chat_width", 880)))
        self.html_bubble_width = tk.StringVar(value=str(self.settings.get("html_bubble_width", 68)))
        self.html_radius = tk.StringVar(value=str(self.settings.get("html_radius", 12)))
        self.html_time_mode = tk.StringVar(value=self.settings.get("html_time_mode", "always"))
        self.emoji_frame_ms = tk.StringVar(value=str(self.settings.get("emoji_frame_ms", 100)))
        self.html_emoji = tk.BooleanVar(value=self.settings.get("html_emoji", True))
        self.html_transcript = tk.BooleanVar(
            value=self.settings.get("html_transcript", True))
        self.html_self_color = tk.StringVar(
            value=self.settings.get("html_bubble_self", "#B9F2B1"))
        self.html_other_color = tk.StringVar(
            value=self.settings.get("html_bubble_other", "#F0F0F2"))
        self.html_highlight = tk.StringVar(
            value=self.settings.get("html_highlight", "#EDF7E8"))
        self.html_hb_unopened = tk.StringVar(
            value=self.settings.get("html_hb_unopened", "#FA9D3B"))
        self.html_hb_opened = tk.StringVar(
            value=self.settings.get("html_hb_opened", "#FDCE9D"))
        self.html_hover_layout = tk.StringVar(
            value="横着排列" if self.settings.get("html_hover_layout") == "h" else "竖着排列")
        self.html_hover_trigger = tk.StringVar(
            value="点击气泡才显示" if self.settings.get("html_hover_trigger") == "click"
            else "鼠标移上去就显示")
        self.open_after = tk.BooleanVar(value=self.settings.get("open_after_export", True))
        self.auto_fetch_key = tk.BooleanVar(
            value=self.settings.get("auto_fetch_key", True))
        self.key_fetch_state = tk.StringVar(value="")
        self.image_key = tk.StringVar(value=self.settings.get("image_key", ""))
        self.sns = tk.BooleanVar(value=self.settings.get("sns_export", True))
        self.sns_images = tk.BooleanVar(value=self.settings.get("sns_images", True))
        self.sns_incremental = tk.BooleanVar(value=False)
        self.sns_overwrite = tk.BooleanVar(value=False)
        self.sns_deleted = tk.BooleanVar(value=self.settings.get("sns_deleted", True))
        self.sns_like_time = tk.BooleanVar(value=self.settings.get("sns_like_time", True))
        self.sns_dl_images = tk.BooleanVar(
            value=self.settings.get("sns_download_images", False))
        self.sns_dl_videos = tk.BooleanVar(
            value=self.settings.get("sns_download_videos", True))
        self.sns_dl_mode = tk.StringVar(
            value="拉取全部" if (self.settings.get("sns_download_mode") or "all") != "ask"
            else "人工确认")
        self.html_time_format = tk.StringVar(
            value=self.settings.get("html_time_format") or DEFAULT_TIME_PATTERN)
        self.html_time_preset = tk.StringVar(value="23:57:34 2026-07-08 Wed")
        self.sns_limit = tk.StringVar(value=str(self.settings.get("sns_limit", 0)))
        self.sns_since = tk.StringVar(value=self.settings.get("sns_since", "") or "")
        self.sns_until = tk.StringVar(value=self.settings.get("sns_until", "") or "")
        self.jarkviewer = tk.StringVar(
            value=self.settings.get("jarkviewer_path", wxsns.DEFAULT_JARKVIEWER))
        self.image_key_state = tk.StringVar(value="未设置")
        self.db_key = tk.StringVar(value="")
        self.db_key_state = tk.StringVar(
            value="已设置" if wxcore.has_db_key() else "还没设置（缺 key.txt）")
        self.tip_self = tk.StringVar(
            value=self.settings.get("anti_tip_self", antirevoke.DEFAULT_TIP_SELF))
        self.tip_other = tk.StringVar(
            value=self.settings.get("anti_tip_other", antirevoke.DEFAULT_TIP_OTHER))
        self.tip_style = tk.StringVar(value=self.settings.get("anti_tip_style", "plain"))
        self.block_recent = tk.StringVar(value=str(self.settings.get("anti_block_recent", 900)))
        self.restore_window = tk.StringVar(value=str(self.settings.get("anti_restore_window", 600)))
        self.self_delay = tk.StringVar(value=str(self.settings.get("anti_self_delay", 10)))
        self.autostart = tk.BooleanVar(value=False)
        self.autostart_gui = tk.BooleanVar(value=False)
        self.autostart_text = tk.StringVar(value="开机自启动：未知")
        self.search_text = tk.StringVar()
        self.status_text = tk.StringVar(value="就绪")
        self.auto_clean_backups = tk.BooleanVar(value=self.settings.get("auto_clean_backups", True))
        self.backup_info = tk.StringVar(value="备份：计算中…")
        self._build_style()
        self._build_ui()
        self._pump()
        self._refresh_image_key_state()
        self._refresh_autostart()
        self.root.after_idle(self._startup_backups)
        self.root.after(800, self._start_key_watcher)
        if os.path.isdir(self.data_root.get()):
            self.root.after(260, self.refresh_sessions)
        else:
            self.status_text.set("请选择微信的 xwechat_files 目录，然后扫描账号。")

    # ------------------------------------------------------------------ #
    def _build_style(self):
        st = ttk.Style(self.root)
        for theme in ("vista", "winnative", "clam", "default"):
            try:
                st.theme_use(theme)
                break
            except tk.TclError:
                continue
        families = set(tkfont.families(self.root))
        family = next((name for name in ("Microsoft YaHei UI", "Microsoft YaHei")
                       if name in families), "TkDefaultFont")
        base = (family, 9)
        self.root.configure(bg=BG)
        st.configure(".", font=base)
        st.configure("Treeview", font=base, rowheight=22)
        st.configure("Treeview.Heading", font=(family, 9, "bold"))
        st.configure("Head.TLabel", font=(family, 10, "bold"))
        st.configure("Dim.TLabel", foreground=DIM)
        st.configure("Stage.TLabel", foreground=ACCENT, font=(family, 9, "bold"))
        st.configure("Ok.TLabel", foreground=GREEN)
        st.map("Accent.TButton", foreground=[("!disabled", ACCENT)])
        st.map("Danger.TButton", foreground=[("!disabled", "#a12620")])
        self.root.option_add("*Font", base)

    # ------------------------------------------------------------------ #
    def _build_ui(self):
        self.root.title(APP_TITLE)
        self.root.geometry("1240x840")
        self.root.minsize(1020, 680)

        footer = ttk.Frame(self.root, padding=(16, 2, 16, 6))
        footer.pack(side="bottom", fill="x")
        ttk.Label(footer, textvariable=self.status_text, style="Dim.TLabel").pack(side="left")

        # 先放底部的进度区，再放 Notebook —— pack 是按顺序分配空间的，
        # 顺序反了的话最后 pack 的控件会被挤成 0 高度。
        self.progress = {kind: self._build_progress_bar() for kind in ("chat", "sns")}
        chat = self.progress["chat"]
        self.pbar, self.stage_text, self.count_text = chat.bar, chat.stage, chat.count

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(8, 6))

        self.tab_export = ttk.Frame(self.nb, padding=10)
        self.tab_sns = ttk.Frame(self.nb, padding=10)
        self.tab_anti = ttk.Frame(self.nb, padding=10)
        self.tab_settings = ttk.Frame(self.nb, padding=10)
        self.tab_help = ttk.Frame(self.nb, padding=10)
        self.nb.add(self.tab_export, text="  聊天记录  ")
        self.nb.add(self.tab_sns, text="  朋友圈  ")
        self.nb.add(self.tab_anti, text="  防撤回  ")
        self.nb.add(self.tab_settings, text="  设置  ")
        self.nb.add(self.tab_help, text="  使用说明  ")
        self.nb.bind("<<NotebookTabChanged>>", self._show_progress_bar)
        self._show_progress_bar()

        self._build_export_tab()
        self._build_sns_tab()
        self._build_anti_tab()
        self._build_settings_tab()
        self._build_help_tab()
        self._install_copy_menus()
        self.root.bind("<Control-o>", lambda _e: self.choose_folder())

    # ------------------------------------------------------------------ #
    # 不是 Label 的文字（按钮 / 勾选框 / 分组标题）→ 右键复制
    # ------------------------------------------------------------------ #
    def _copy_to_clipboard(self, text):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(text or ""))
            self.root.update_idletasks()
            self._set_status("已复制到剪贴板")
        except Exception:
            pass

    def _copy_tree_selection(self, _event=None):
        """会话列表里 Ctrl+C：把选中的行按制表符复制出来。"""
        try:
            selection = self.tree.selection()
        except Exception:
            return "break"
        lines = []
        for iid in selection:
            try:
                lines.append("\t".join(str(v) for v in self.tree.item(iid, "values")))
            except Exception:
                continue
        if lines:
            self._copy_to_clipboard("\n".join(lines))
        return "break"

    def _install_copy_menus(self):
        """给按钮/勾选框/分组框这类“不是标签”的文字加右键复制。

        标签本身已经是可选中的只读 Text；这里只是保证“界面上每一处能看到的字”
        都能用鼠标取下来，不用 OCR。
        """
        def on_menu(event):
            widget = event.widget
            if isinstance(widget, (tk.Text, ttk.Entry, ttk.Combobox, ttk.Treeview,
                                   ttk.Spinbox, tk.Menu)):
                return
            text = ""
            try:
                text = str(widget.cget("text") or "")
            except Exception:
                text = ""
            if not text:
                return
            menu = tk.Menu(self.root, tearoff=0)
            preview = text if len(text) <= 40 else text[:40] + "…"
            menu.add_command(label="复制这段文字：" + preview,
                             command=lambda t=text: self._copy_to_clipboard(t))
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

    # ------------------------------------------------------------------ #
    def _build_progress_bar(self):
        status = SimpleNamespace(stage=tk.StringVar(value="等待开始"), detail=tk.StringVar(),
                                 count=tk.StringVar(), speed=tk.StringVar(),
                                 started=0.0, samples=[])
        frame = status.frame = ttk.Frame(self.root, padding=(16, 4, 16, 10))
        top = ttk.Frame(frame)
        top.pack(fill="x")
        ttk.Label(top, textvariable=status.stage, style="Stage.TLabel").pack(side="left")
        ttk.Label(top, textvariable=status.detail, style="Dim.TLabel").pack(side="left", padx=(10, 0))
        ttk.Label(top, textvariable=status.count, style="Dim.TLabel").pack(side="right")
        status.bar = ttk.Progressbar(frame, mode="determinate", maximum=100, value=0)
        status.bar.pack(fill="x", pady=(4, 4))
        bottom = ttk.Frame(frame)
        bottom.pack(fill="x")
        ttk.Button(bottom, text="打开输出目录", command=self.open_output).pack(side="right")
        ttk.Button(bottom, text="打开日志文件夹", command=self.open_logs).pack(side="right", padx=8)
        ttk.Label(bottom, textvariable=status.speed, style="Dim.TLabel").pack(side="left")
        return status

    def _show_progress_bar(self, _event=None):
        selected = self.nb.select()
        for kind, tab in (("chat", self.tab_export), ("sns", self.tab_sns)):
            frame = self.progress[kind].frame
            if selected == str(tab):
                frame.pack(fill="x", side="bottom", before=self.nb)
            else:
                frame.pack_forget()

    # ------------------------------------------------------------------ #
    def _build_export_tab(self):
        f = self.tab_export
        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="数据目录").pack(side="left")
        ttk.Entry(top, textvariable=self.data_root, width=46).pack(side="left", padx=6)
        ttk.Button(top, text="浏览", command=self.pick_data_root).pack(side="left")
        ttk.Label(top, text="   账号").pack(side="left")
        self.cmb_account = ttk.Combobox(top, textvariable=self.account, width=26, state="readonly")
        self.cmb_account.pack(side="left", padx=6)
        self.cmb_account.bind("<<ComboboxSelected>>", lambda e: self.refresh_sessions())
        ttk.Button(top, text="扫描账号 / 刷新会话", command=self.refresh_sessions).pack(side="left")

        self.key_hint = ttk.Frame(f)
        if not wxcore.has_db_key():
            self.key_hint.pack(fill="x", pady=(6, 0))
            ttk.Label(self.key_hint, text="首次使用请先选择 xwechat_files。登录微信后会自动从内存获取密钥，也可导入 key.txt 或在设置中填写。").pack(side="left")
            ttk.Button(self.key_hint, text="导入 key.txt", command=self.pick_db_key).pack(side="left", padx=6)
            ttk.Button(self.key_hint, text="从微信获取", command=self.fetch_key_manual).pack(side="left")

        body = ttk.Panedwindow(f, orient="horizontal")
        body.pack(fill="both", expand=True, pady=8)

        # 左：会话列表
        left = ttk.Frame(body)
        body.add(left, weight=3)
        srow = ttk.Frame(left)
        srow.pack(fill="x")
        ttk.Label(srow, text="搜索会话").pack(side="left")
        ent = ttk.Entry(srow, textvariable=self.search_text, width=18)
        ent.pack(side="left", padx=6)
        self.search_text.trace_add("write", lambda *_: self.tree.filter_rows(self.search_text.get()))
        ttk.Button(srow, text="全选", command=lambda: self.select_all(True)).pack(side="right", padx=2)
        ttk.Button(srow, text="清空", command=lambda: self.select_all(False)).pack(side="right", padx=2)
        ttk.Button(srow, text="将当前选择设为默认", command=self.save_default_sessions).pack(side="right")
        ttk.Label(srow, text="（不选 = 导出全部）", style="Dim.TLabel").pack(side="left", padx=6)

        cols = ("name", "kind", "count", "last")
        self.tree = SmartTree(left, cols, selectmode="extended")
        self.tree.heading("name", text="会话")
        self.tree.heading("kind", text="类型")
        self.tree.heading("count", text="条数")
        self.tree.heading("last", text="最后消息")
        self.tree.column("name", width=280)
        self.tree.column("kind", width=60, anchor="center")
        self.tree.column("count", width=90, anchor="e")
        self.tree.column("last", width=150)
        ysb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self._pack_status_tree(left, self.tree, ysb)
        self.tree.bind("<Control-c>", self._copy_tree_selection)

        # 右：选项
        right = ttk.Frame(body, padding=(12, 0, 0, 0))
        body.add(right, weight=2)
        opt = ttk.Frame(right)
        opt.pack(fill="x")

        r2 = ttk.Frame(opt)
        r2.pack(fill="x", pady=3)
        ttk.Label(r2, text="时间范围").pack(side="left")
        ttk.Entry(r2, textvariable=self.since, width=11).pack(side="left", padx=4)
        ttk.Label(r2, text="~").pack(side="left")
        ttk.Entry(r2, textvariable=self.until, width=11).pack(side="left", padx=4)

        r3 = ttk.Frame(opt)
        r3.pack(fill="x", pady=2)
        for label, days in (("全部", 0), ("最近7天", 7), ("最近30天", 30), ("最近1年", 365)):
            ttk.Button(r3, text=label, width=8,
                       command=lambda d=days: self.quick_range(d)).pack(side="left", padx=2)

        sep = ttk.Frame(opt)
        sep.pack(fill="x", pady=(8, 2))
        ttk.Label(sep, text="导出内容", style="Head.TLabel").pack(side="left")

        r4 = ttk.Frame(opt)
        r4.pack(fill="x", pady=2)
        ttk.Label(r4, text="语音").pack(side="left")
        ttk.Combobox(r4, textvariable=self.voice_mode, width=8, state="readonly",
                     values=("mp3", "wav", "不导出")).pack(side="left", padx=6)
        self._export_modes(r4, self.incremental, self.overwrite)
        ttk.Checkbutton(r4, text="语音转文字", variable=self.transcript).pack(side="left")

        r5 = ttk.Frame(opt)
        r5.pack(fill="x", pady=2)
        ttk.Checkbutton(r5, text="图片", variable=self.images).pack(side="left")
        ttk.Checkbutton(r5, text="视频", variable=self.videos).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(r5, text="头像", variable=self.avatars).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(r5, text="文件", variable=self.files).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(r5, text="表情包", variable=self.emojis).pack(side="left", padx=(10, 0))

        r5b = ttk.Frame(opt)
        r5b.pack(fill="x", pady=2)
        ttk.Label(r5b, text="图片始终按原图/最高画质导出（不做重编码）",
                  style="Dim.TLabel").pack(side="left")
        ttk.Checkbutton(r5b, text="包含系统消息", variable=self.include_system).pack(side="left", padx=(8, 0))

        r5c = ttk.Frame(opt)
        r5c.pack(fill="x", pady=2)
        ttk.Label(r5c, text="网页格式").pack(side="left")
        ttk.Combobox(r5c, textvariable=self.export_format, width=18, state="readonly",
                     values=FORMAT_LABELS).pack(side="left", padx=6)
        ttk.Checkbutton(r5c, text="网页渲染微信表情", variable=self.html_emoji).pack(
            side="left", padx=(6, 0))
        ttk.Checkbutton(r5c, text="完成后打开目录", variable=self.open_after).pack(
            side="left", padx=(6, 0))

        r5d = ttk.Frame(opt)
        r5d.pack(fill="x", pady=2)
        ttk.Label(r5d, text="图片密钥").pack(side="left")
        ttk.Entry(r5d, textvariable=self.image_key, show="*", width=18).pack(side="left", padx=4)
        ttk.Button(r5d, text="保存", width=6, command=self.save_image_key).pack(side="left")
        ttk.Label(r5d, textvariable=self.image_key_state, style="Dim.TLabel").pack(side="left", padx=6)

        r6 = ttk.Frame(opt)
        r6.pack(fill="x", pady=(8, 2))
        ttk.Label(r6, text="输出目录").pack(anchor="w")
        r6b = ttk.Frame(opt)
        r6b.pack(fill="x")
        ttk.Entry(r6b, textvariable=self.out_dir).pack(side="left", fill="x", expand=True)
        ttk.Button(r6b, text="浏览", width=6, command=self.pick_out_dir).pack(side="left", padx=4)

        r6c = ttk.Frame(opt)
        r6c.pack(fill="x", pady=(6, 2))
        ttk.Label(r6c, text="朋友圈导出已经移到顶部「朋友圈」标签页。",
                  style="Dim.TLabel").pack(side="left")

        r7 = ttk.Frame(opt)
        r7.pack(fill="x", pady=(10, 4))
        self.btn_export = ttk.Button(r7, text="开始导出", style="Accent.TButton",
                                     command=self.start_export)
        self.btn_export.pack(side="left")
        self.btn_cancel = ttk.Button(r7, text="取消", command=self.cancel_export, state="disabled")
        self.btn_cancel.pack(side="left", padx=6)

        ttk.Label(right, text="提示：只导这台电脑上已同步的数据。会话的消息若分散在多个\n"
                              "message_N.db 里会自动合并（最早能导到 2025 年以前）。\n"
                              "部分加密图片需要在这里填写图片密钥。",
                  style="Dim.TLabel").pack(anchor="w", pady=(8, 4))

        self.log_export = self._make_log(right, height=9)
        self.log_export.pack(fill="both", expand=True, pady=(4, 0))

    # ------------------------------------------------------------------ #
    def _export_modes(self, row, incremental, overwrite):
        ttk.Checkbutton(row, text="增量导出", variable=incremental,
                        command=lambda: overwrite.set(False) if incremental.get() else None).pack(side="left", padx=6)
        ttk.Checkbutton(row, text="覆盖导出", variable=overwrite,
                        command=lambda: incremental.set(False) if overwrite.get() else None).pack(side="left", padx=6)

    def _build_sns_tab(self):
        """朋友圈独立标签页：只读写本地导出，不碰聊天记录。"""
        f = self.tab_sns
        info = ttk.Frame(f)
        info.pack(fill="x")
        ttk.Label(info, text="朋友圈导出", style="Head.TLabel").pack(side="left")
        ttk.Label(info, text="  图片 / 视频 / 实况 / 点赞 / 评论时间", style="Dim.TLabel").pack(side="left")
        ttk.Label(info, textvariable=self.status_text, style="Dim.TLabel").pack(side="right")

        src = ttk.Frame(f)
        src.pack(fill="x", pady=(10, 4))
        ttk.Label(src, text="数据目录", width=12).pack(side="left")
        ttk.Entry(src, textvariable=self.data_root, width=52).pack(side="left", padx=(0, 6))
        ttk.Button(src, text="浏览", command=self.pick_data_root).pack(side="left")
        ttk.Label(src, text="账号", width=6).pack(side="left", padx=(12, 0))
        self.cmb_account_sns = ttk.Combobox(
            src, textvariable=self.account, width=26, state="readonly",
            values=self.cmb_account.cget("values") if hasattr(self, "cmb_account") else ())
        self.cmb_account_sns.pack(side="left", padx=6)
        self.cmb_account_sns.bind("<<ComboboxSelected>>", lambda e: self.refresh_sessions())

        dst = ttk.Frame(f)
        dst.pack(fill="x", pady=4)
        ttk.Label(dst, text="输出目录", width=12).pack(side="left")
        ttk.Entry(dst, textvariable=self.out_dir, width=52).pack(side="left", padx=(0, 6))
        ttk.Button(dst, text="浏览", command=self.pick_out_dir).pack(side="left")
        ttk.Label(dst, text="导出到 <输出目录>\\朋友圈_起始日-结束日\\index.html",
                  style="Dim.TLabel").pack(side="left", padx=8)

        options = ttk.LabelFrame(f, text="导出选项", padding=(10, 6))
        options.pack(fill="x", pady=(8, 4))
        row = ttk.Frame(options)
        row.pack(fill="x", pady=2)
        self._export_modes(row, self.sns_incremental, self.sns_overwrite)
        ttk.Checkbutton(row, text="图片 / 视频 / 实况原图", variable=self.sns_images).pack(
            side="left", padx=(0, 12))
        ttk.Checkbutton(row, text="保留已删除（朋友圈防撤回）", variable=self.sns_deleted).pack(
            side="left", padx=(0, 12))
        ttk.Checkbutton(row, text="网页显示点赞时间", variable=self.sns_like_time).pack(
            side="left", padx=(0, 12))
        ttk.Checkbutton(row, text="导出聊天记录时顺便导出朋友圈", variable=self.sns).pack(side="left")

        rng = ttk.Frame(options)
        rng.pack(fill="x", pady=2)
        ttk.Label(rng, text="日期范围").pack(side="left")
        ttk.Entry(rng, textvariable=self.sns_since, width=12).pack(side="left", padx=4)
        ttk.Label(rng, text="~").pack(side="left")
        ttk.Entry(rng, textvariable=self.sns_until, width=12).pack(side="left", padx=4)
        ttk.Label(rng, text="最多").pack(side="left", padx=(10, 0))
        ttk.Spinbox(rng, from_=0, to=100000, width=8,
                    textvariable=self.sns_limit).pack(side="left", padx=4)
        ttk.Label(rng, text="条（0=全部，空日期=不限）", style="Dim.TLabel").pack(side="left")
        ttk.Button(rng, text="不限日期（导出全部）",
                   command=self.sns_clear_range).pack(side="left", padx=(10, 0))
        ttk.Label(rng, text="本机缓存里更早的朋友圈都在 sns.db，清空日期就能导出来",
                  style="Dim.TLabel").pack(side="left", padx=8)

        # ---- 本机没有的原图 / 原视频：导出时临时下载 ----
        dl = ttk.LabelFrame(options, text="本机没有的原图 / 原视频", padding=(8, 4))
        dl.pack(fill="x", pady=(6, 2))
        dl1 = ttk.Frame(dl)
        dl1.pack(fill="x", pady=2)
        ttk.Checkbutton(dl1, text="自动下载原图", variable=self.sns_dl_images).pack(
            side="left", padx=(0, 14))
        ttk.Checkbutton(dl1, text="自动下载原视频", variable=self.sns_dl_videos).pack(
            side="left", padx=(0, 14))
        ttk.Label(dl1, text="下载方式", style="Dim.TLabel").pack(side="left", padx=(6, 4))
        ttk.Combobox(dl1, textvariable=self.sns_dl_mode, width=10, state="readonly",
                     values=("拉取全部", "人工确认")).pack(side="left")
        jark = ttk.Frame(options)
        jark.pack(fill="x", pady=2)
        ttk.Label(jark, text="JarkViewer").pack(side="left")
        ttk.Entry(jark, textvariable=self.jarkviewer, width=58).pack(side="left", padx=6)
        ttk.Button(jark, text="选择", width=6, command=self.pick_jarkviewer).pack(side="left")
        ttk.Label(jark, text="（看实况图用，可选）", style="Dim.TLabel").pack(side="left", padx=6)

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=(10, 4))
        self.btn_sns_export = ttk.Button(btns, text="开始导出朋友圈", style="Accent.TButton",
                                         command=self.start_sns_export)
        self.btn_sns_export.pack(side="left")
        self.btn_sns_cancel = ttk.Button(btns, text="取消", command=lambda: self.cancel_export("sns"),
                                         state="disabled")
        self.btn_sns_cancel.pack(side="left", padx=6)
        ttk.Button(btns, text="打开输出目录", command=self.open_sns_output).pack(side="left", padx=6)
        ttk.Button(btns, text="刷新账号", command=self.refresh_sessions).pack(side="left", padx=6)

        ttk.Label(f, text="说明：朋友圈只能导出这台电脑上看过的内容；点赞/评论来自微信本地时间线，"
                          "\n导出时会合并微信的旧快照，因此被删除的点赞/评论也可以保留（标“已删”）。"
                          "\n朋友圈头像同样优先下载微信 CDN 原尺寸头像，离线时自动退回本地缓存。",
                  style="Dim.TLabel", justify="left").pack(anchor="w", pady=(6, 4))

        self.log_sns = self._make_log(f, height=10)
        self.log_sns.pack(fill="both", expand=True, pady=(4, 0))

    # ------------------------------------------------------------------ #
    def _build_anti_tab(self):
        f = self.tab_anti
        info = ttk.Frame(f)
        info.pack(fill="x")
        ttk.Label(info, text="防撤回状态",
                  style="Head.TLabel").pack(side="left")
        ttk.Button(info, text="刷新状态", command=self.refresh_anti).pack(side="right")
        self.anti_missing = tk.StringVar(value="正在统计未安装防撤回的聊天…")
        ttk.Label(f, textvariable=self.anti_missing, style="Dim.TLabel").pack(anchor="w", pady=(2, 0))

        # 左右两块：安装状态表 + 已捕获条目
        body = ttk.Panedwindow(f, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(6, 4))

        left = ttk.Frame(body)
        body.add(left, weight=3)
        lhead = ttk.Frame(left)
        lhead.pack(fill="x")
        ttk.Label(lhead, text="安装状态", style="Head.TLabel").pack(side="left")
        ttk.Label(lhead, text="（聊天按会话的每张 Msg_ 表；朋友圈两个触发器）",
                  style="Dim.TLabel").pack(side="left", padx=6)
        cols = ("session", "db", "table", "trig", "status", "cache", "note")
        self.anti_tree = SmartTree(left, cols, height=10)
        for c, t, w in (("session", "会话", 140), ("db", "数据库", 110),
                        ("table", "数据表", 150), ("trig", "触发器", 60),
                        ("status", "状态", 65), ("cache", "已捕获", 60),
                        ("note", "备注", 130)):
            self.anti_tree.heading(c, text=t)
            self.anti_tree.column(c, width=w, anchor="w" if c in ("session", "table", "note")
                                  else "center")
        asb = ttk.Scrollbar(left, orient="vertical", command=self.anti_tree.yview)
        self.anti_tree.configure(yscrollcommand=asb.set)
        self.anti_tree.add_search(left)
        self._pack_status_tree(left, self.anti_tree, asb)

        right = ttk.Frame(body, padding=(8, 0, 0, 0))
        body.add(right, weight=4)
        rhead = ttk.Frame(right)
        rhead.pack(fill="x")
        ttk.Label(rhead, text="已捕获的条目", style="Head.TLabel").pack(side="left")
        self.cache_count = tk.StringVar(value="0 条")
        ttk.Label(rhead, textvariable=self.cache_count, style="Dim.TLabel").pack(
            side="right")
        ccols = ("session", "time", "event", "text", "captured")
        self.cache_tree = SmartTree(right, ccols, height=10)
        for c, t, w in (("session", "会话", 130), ("time", "消息时间", 135),
                        ("event", "事件", 100), ("text", "内容", 300),
                        ("captured", "捕获时间", 135)):
            self.cache_tree.heading(c, text=t)
            self.cache_tree.column(c, width=w, anchor="w")
        csb = ttk.Scrollbar(right, orient="vertical", command=self.cache_tree.yview)
        self.cache_tree.configure(yscrollcommand=csb.set)
        self.cache_tree.add_search(right)
        self._pack_status_tree(right, self.cache_tree, csb)

        btns = ttk.Frame(f)
        btns.pack(fill="x", pady=4)
        self.btn_install = ttk.Button(btns, text="安装 / 修复触发器", style="Accent.TButton",
                                      command=self.do_install)
        self.btn_install.pack(side="left")
        ttk.Button(btns, text="运行自测", command=self.do_selftest).pack(side="left", padx=6)
        ttk.Button(btns, text="回填已撤回消息", command=self.do_repair).pack(side="left", padx=6)
        ttk.Button(btns, text="导出撤回记录", command=self.do_export_cache).pack(side="left", padx=6)
        self.alpha_btn = ttk.Button(btns, text="已删除的副本（0）…",
                                    command=self.open_alpha_dialog)
        self.alpha_btn.pack(side="left", padx=6)
        ttk.Button(btns, text="卸载防撤回", style="Danger.TButton",
                   command=self.do_uninstall).pack(side="left", padx=6)

        sns_row = ttk.Frame(f)
        sns_row.pack(fill="x", pady=(4, 2))
        self.sns_anti_text = tk.StringVar(value="朋友圈防撤回：读取中…")
        ttk.Label(sns_row, textvariable=self.sns_anti_text, style="Dim.TLabel").pack(side="left")
        self.btn_install_sns = ttk.Button(sns_row, text="安装朋友圈防撤回", command=self.do_install_sns)
        self.btn_install_sns.pack(side="left", padx=8)
        meter = ttk.Frame(f)
        meter.pack(fill="x", pady=(4, 0))
        self.install_stage = tk.StringVar(value="等待安装")
        self.install_count = tk.StringVar()
        ttk.Label(meter, textvariable=self.install_stage, style="Stage.TLabel").pack(side="left")
        ttk.Label(meter, textvariable=self.install_count, style="Dim.TLabel").pack(side="right")
        self.install_bar = ttk.Progressbar(f, mode="determinate", maximum=100)
        self.install_bar.pack(fill="x", pady=(2, 6))
        self.install_started = None
        self.install_done = self.install_total = 0
        btns2 = ttk.Frame(f)
        btns2.pack(fill="x", pady=(2, 4))
        self.btn_autostart = ttk.Button(btns2, text="开机自启动守护：安装", command=self.toggle_autostart)
        self.btn_autostart.pack(side="left")
        ttk.Label(btns2, textvariable=self.autostart_text, style="Dim.TLabel").pack(side="left", padx=8)

        tips = ttk.Frame(f)
        tips.pack(fill="x", pady=(6, 2))
        ttk.Label(tips, text="撤回提示（自己）").pack(side="left")
        ttk.Entry(tips, textvariable=self.tip_self, width=34).pack(side="left", padx=4)
        ttk.Label(tips, text="（对方）").pack(side="left")
        ttk.Entry(tips, textvariable=self.tip_other, width=40).pack(side="left", padx=4)
        ttk.Button(tips, text="保存文案", command=self.save_tips).pack(side="left", padx=4)
        ttk.Label(tips, text="改完需重新「安装 / 修复触发器」才生效。", style="Dim.TLabel").pack(
            side="left", padx=6)

        self.log_anti = self._make_log(f, height=9)
        self.log_anti.pack(fill="both", expand=True, pady=(4, 0))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _pack_status_tree(parent, tree, vertical):
        horizontal = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
        tree.configure(xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
        vertical.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)

    def _build_settings_tab(self):
        """设置页：config.json 里的所有项都能在这里改。"""
        f = self.tab_settings
        head = ttk.Frame(f)
        head.pack(fill="x")
        ttk.Label(head, text="设置（保存到 config.json，导出与防撤回都从这里取默认值）",
                  style="Head.TLabel").pack(side="left")
        ttk.Label(head, textvariable=self.status_text, style="Dim.TLabel").pack(side="right")

        outer = ttk.Frame(f)
        outer.pack(fill="both", expand=True, pady=(8, 0))
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        vsb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas, padding=(2, 2, 12, 12))
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))

        def section(text):
            ttk.Label(inner, text=text, style="Head.TLabel").pack(anchor="w", pady=(10, 4))

        def row(label, maker, hint=""):
            """maker(parent) 在行框架里创建控件，保证横向/纵向布局正确。"""
            r = ttk.Frame(inner)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label, width=16).pack(side="left")
            widget = maker(r)
            widget.pack(side="left", padx=(2, 6))
            if hint:
                ttk.Label(r, text=hint, style="Dim.TLabel").pack(side="left")
            return widget

        def pick_row(label, var, width, button_text, command):
            r = ttk.Frame(inner)
            r.pack(fill="x", pady=2)
            ttk.Label(r, text=label, width=16).pack(side="left")
            ttk.Entry(r, textvariable=var, width=width).pack(side="left", padx=(2, 6))
            ttk.Button(r, text=button_text, width=6, command=command).pack(side="left")
            return r

        section("数据与输出")
        pick_row("数据目录", self.data_root, 52, "浏览", self.pick_data_root)
        row("默认账号", lambda p: ttk.Entry(p, textvariable=self.account, width=36),
            "留空=自动选最近活跃的")
        pick_row("默认输出目录", self.out_dir, 52, "浏览", self.pick_out_dir)
        krow = ttk.Frame(inner)
        krow.pack(fill="x", pady=2)
        ttk.Label(krow, text="数据库 key", width=16).pack(side="left")
        ttk.Entry(krow, textvariable=self.db_key, show="*", width=32).pack(side="left", padx=(2, 6))
        ttk.Button(krow, text="验证并保存", width=11,
                   command=self.save_db_key_ui).pack(side="left")
        ttk.Button(krow, text="导入 key.txt", command=self.pick_db_key).pack(side="left", padx=4)
        ttk.Label(krow, textvariable=self.db_key_state, style="Dim.TLabel").pack(
            side="left", padx=6)
        fetchrow = ttk.Frame(inner)
        fetchrow.pack(fill="x", pady=2)
        ttk.Label(fetchrow, text="自动获取密钥", width=16).pack(side="left")
        ttk.Checkbutton(fetchrow, text="登录微信后自动从内存获取",
                        variable=self.auto_fetch_key).pack(side="left")
        ttk.Button(fetchrow, text="立即从微信获取",
                   command=self.fetch_key_manual).pack(side="left", padx=6)
        ttk.Label(fetchrow, textvariable=self.key_fetch_state,
                  style="Dim.TLabel").pack(side="left", padx=6)
        ttk.Label(inner, text="只读取当前登录微信的进程内存，不注入、不修改微信；"
                              "校验通过后把数据库主密钥保存到程序目录的 key.txt。",
                  style="Dim.TLabel").pack(anchor="w", pady=(0, 2))
        row("默认起始日期", lambda p: ttk.Entry(p, textvariable=self.since, width=14),
            "如 2026-01-01，空=不限")
        row("默认结束日期", lambda p: ttk.Entry(p, textvariable=self.until, width=14), "空=不限")

        section("导出内容")
        row("语音格式", lambda p: ttk.Combobox(p, textvariable=self.voice_mode, width=8,
                                            state="readonly", values=("mp3", "wav", "不导出")))
        ttk.Label(inner, text="图片始终按原图/最高画质导出（不做重编码，不再提供清晰度选项）。",
                  style="Dim.TLabel").pack(anchor="w", pady=(2, 0))
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="包含内容", width=16).pack(side="left")
        for text, var in (("语音转文字", self.transcript), ("系统消息", self.include_system),
                          ("图片", self.images), ("视频", self.videos), ("头像", self.avatars),
                          ("文件", self.files), ("表情包", self.emojis)):
            ttk.Checkbutton(r, text=text, variable=var).pack(side="left", padx=(0, 8))

        section("网页格式")
        row("导出格式", lambda p: ttk.Combobox(p, textvariable=self.export_format, width=18,
                                            state="readonly", values=FORMAT_LABELS),
            "连贯 = 一个 index.html 滚完全部（推荐）；单文件 = 全部塞一个 html")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="网页选项", width=16).pack(side="left")
        ttk.Checkbutton(r, text="默认渲染微信表情", variable=self.html_emoji).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="默认显示语音转文字", variable=self.html_transcript).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="完成后打开输出目录", variable=self.open_after).pack(side="left")

        section("网页显示默认值（页面右上角齿轮里也能改，改完点「设为默认值」）")
        row("聊天区域宽度", lambda p: ttk.Spinbox(p, from_=520, to=1500, width=10,
                                               textvariable=self.html_chat_width),
            "px，左右头像之间的距离")
        row("气泡最大宽度", lambda p: ttk.Spinbox(p, from_=28, to=92, width=10,
                                               textvariable=self.html_bubble_width),
            "%，字到哪里换行（左右气泡同步）")
        row("气泡圆角", lambda p: ttk.Spinbox(p, from_=0, to=26, width=10,
                                           textvariable=self.html_radius), "px")
        row("时间显示", lambda p: ttk.Combobox(p, textvariable=self.html_time_mode, width=18,
                                            state="readonly",
                                            values=("每条都显示", "仅间隔超过 5 分钟")),
            "默认每条都显示")
        fmt_cb = row("发送时间格式", lambda p: ttk.Combobox(
            p, textvariable=self.html_time_preset, width=24, state="readonly",
            values=TIME_LABELS), "默认 23:57:34 2026-07-08 Wed")
        if fmt_cb is not None:
            fmt_cb.bind("<<ComboboxSelected>>", self._on_time_preset)
        fmtrow = ttk.Frame(inner)
        fmtrow.pack(fill="x", pady=2)
        ttk.Label(fmtrow, text="自定义编码", width=16).pack(side="left")
        ttk.Entry(fmtrow, textvariable=self.html_time_format, width=26).pack(
            side="left", padx=(2, 6))
        ttk.Label(fmtrow, text="strftime 编码：%Y 年 %m 月 %d 日 %H 时 %M 分 %S 秒 %a 星期"
                               "（例：%H:%M:%S %Y-%m-%d %a = 23:57:34 2026-07-08 Wed）",
                  style="Dim.TLabel").pack(side="left")
        row("动态表情帧时长", lambda p: ttk.Spinbox(p, from_=20, to=2000, width=10,
                                               textvariable=self.emoji_frame_ms),
            "毫秒/帧（微信本地没存时长，默认 100）")

        # ---- 颜色 / 悬浮菜单：和网页左上角齿轮里的选项一一对应 ----
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="气泡颜色", width=16).pack(side="left")
        ttk.Label(r, text="自己").pack(side="left")
        ttk.Entry(r, textvariable=self.html_self_color, width=9).pack(side="left", padx=(2, 8))
        ttk.Label(r, text="对方").pack(side="left")
        ttk.Entry(r, textvariable=self.html_other_color, width=9).pack(side="left", padx=(2, 8))
        ttk.Label(r, text="跳转闪烁").pack(side="left")
        ttk.Entry(r, textvariable=self.html_highlight, width=9).pack(side="left", padx=(2, 8))
        ttk.Label(r, text="十六进制，如 #B9F2B1", style="Dim.TLabel").pack(side="left")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="红包颜色", width=16).pack(side="left")
        ttk.Label(r, text="未开封").pack(side="left")
        ttk.Entry(r, textvariable=self.html_hb_unopened, width=9).pack(side="left", padx=(2, 8))
        ttk.Label(r, text="已开封").pack(side="left")
        ttk.Entry(r, textvariable=self.html_hb_opened, width=9).pack(side="left", padx=(2, 8))
        ttk.Label(r, text="有背景图时只作为半透明底图；没有图才显示这两种橙色",
                  style="Dim.TLabel").pack(side="left")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="悬浮菜单", width=16).pack(side="left")
        ttk.Label(r, text="排列").pack(side="left")
        ttk.Combobox(r, textvariable=self.html_hover_layout, width=10, state="readonly",
                     values=("竖着排列", "横着排列")).pack(side="left", padx=(2, 10))
        ttk.Label(r, text="显示").pack(side="left")
        ttk.Combobox(r, textvariable=self.html_hover_trigger, width=16, state="readonly",
                     values=("鼠标移上去就显示", "点击气泡才显示")).pack(side="left", padx=(2, 0))

        section("朋友圈")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="导出选项", width=16).pack(side="left")
        ttk.Checkbutton(r, text="导出时一起导朋友圈", variable=self.sns).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="图片/视频/实况原图", variable=self.sns_images).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="保留已删除（防撤回）", variable=self.sns_deleted).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="网页显示点赞时间", variable=self.sns_like_time).pack(side="left")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="缺媒体时下载", width=16).pack(side="left")
        ttk.Checkbutton(r, text="原图", variable=self.sns_dl_images).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(r, text="原视频", variable=self.sns_dl_videos).pack(side="left", padx=(0, 10))
        ttk.Label(r, text="方式", style="Dim.TLabel").pack(side="left", padx=(6, 4))
        ttk.Combobox(r, textvariable=self.sns_dl_mode, width=10, state="readonly",
                     values=("拉取全部", "人工确认")).pack(side="left")
        row("朋友圈起始日期", lambda p: ttk.Entry(p, textvariable=self.sns_since, width=14),
            "如 2026-01-01，空=不限")
        row("朋友圈结束日期", lambda p: ttk.Entry(p, textvariable=self.sns_until, width=14), "空=不限")
        row("朋友圈最多", lambda p: ttk.Spinbox(p, from_=0, to=100000, width=10,
                                            textvariable=self.sns_limit), "条（0=全部）")
        pick = ttk.Frame(inner)
        pick.pack(fill="x", pady=2)
        ttk.Label(pick, text="JarkViewer 路径", width=16).pack(side="left")
        ttk.Entry(pick, textvariable=self.jarkviewer, width=52).pack(side="left", padx=(2, 6))
        ttk.Button(pick, text="选择", width=6,
                   command=self.pick_jarkviewer).pack(side="left")
        ttk.Label(pick, text="看实况图用", style="Dim.TLabel").pack(side="left", padx=6)

        section("防撤回")
        row("自己撤回提示", lambda p: ttk.Entry(p, textvariable=self.tip_self, width=46))
        row("对方撤回提示", lambda p: ttk.Entry(p, textvariable=self.tip_other, width=46))
        row("提示格式", lambda p: ttk.Combobox(p, textvariable=self.tip_style, width=8,
                                            state="readonly", values=("plain", "xml")),
            "一般用 plain")
        row("撤回判定窗口", lambda p: ttk.Spinbox(p, from_=0, to=86400, width=10,
                                               textvariable=self.block_recent), "秒（别人撤回直接拦的窗口）")
        row("等提示行窗口", lambda p: ttk.Spinbox(p, from_=30, to=86400, width=10,
                                               textvariable=self.restore_window), "秒")
        row("自己撤回延迟", lambda p: ttk.Spinbox(p, from_=0, to=3600, width=10,
                                               textvariable=self.self_delay),
            "秒；期间保留微信「重新编辑」，下一次写库（发/收消息）才还原")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=(2, 0))
        ttk.Label(r, text="改了提示文案/窗口后，需要重新点「安装 / 修复触发器」才生效。",
                  style="Dim.TLabel").pack(side="left")

        section("开机自启动")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="登录 Windows 时", width=16).pack(side="left")
        ttk.Checkbutton(r, text="后台运行防撤回守护", variable=self.autostart).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(r, text="打开导出界面", variable=self.autostart_gui).pack(side="left", padx=(0, 12))
        ttk.Button(r, text="立即应用", command=self.apply_autostart).pack(side="left")
        ttk.Label(r, textvariable=self.autostart_text, style="Dim.TLabel").pack(side="left", padx=8)

        section("本地数据与清理（backups 数据库备份）")
        r = ttk.Frame(inner)
        r.pack(fill="x", pady=3)
        ttk.Label(r, text="数据库备份", width=16).pack(side="left")
        ttk.Label(r, textvariable=self.backup_info, style="Dim.TLabel").pack(side="left")
        ttk.Button(r, text="查看 / 清理备份…", command=self.open_backup_dialog).pack(
            side="left", padx=(10, 0))
        ttk.Button(r, text="打开 backups 文件夹", command=self.open_backups_folder).pack(
            side="left", padx=(6, 0))
        ttk.Checkbutton(inner, text="自动清理旧备份", variable=self.auto_clean_backups).pack(anchor="w")
        ttk.Label(inner, text="备份是安装防撤回触发器前复制出来的数据库，日常导出/防撤回都不需要它；"
                              "清理时默认保留最新一组（当前触发器状态的还原点），只会删除 "
                              "backups/antirevoke_数字 目录，不会碰任何微信原始数据。",
                  style="Dim.TLabel", wraplength=1100, justify="left").pack(anchor="w", pady=(2, 0))

        btns = ttk.Frame(inner)
        btns.pack(fill="x", pady=(14, 4))
        ttk.Button(btns, text="保存设置", style="Accent.TButton",
                   command=self.save_settings_ui).pack(side="left")
        ttk.Button(btns, text="重新载入", command=self.reload_settings_ui).pack(side="left", padx=6)
        ttk.Button(btns, text="恢复默认", command=self.reset_settings_ui).pack(side="left", padx=6)
        ttk.Button(btns, text="打开配置文件", command=self.open_config).pack(side="left", padx=6)
        ttk.Label(inner, text=f"配置文件：{wxcore.CONFIG_PATH}", style="Dim.TLabel").pack(
            anchor="w", pady=(6, 0))

        def settings_wheel(event):
            if self.nb.select() != str(f):
                return
            widget = self.root.winfo_containing(event.x_root, event.y_root)
            while widget is not None:
                if widget is outer:
                    if event.delta:
                        steps = max(1, abs(event.delta) // 120)
                        canvas.yview_scroll(-steps if event.delta > 0 else steps, "units")
                    return "break"
                widget = widget.master

        # On Windows a wheel event may go to the focused widget rather than the hovered widget.
        tag = f"SettingsWheel{id(self)}"
        self.root.bind_class(tag, "<MouseWheel>", settings_wheel)
        def bind_wheel(widget):
            widget.bindtags((tag,) + widget.bindtags())
            for child in widget.winfo_children():
                bind_wheel(child)
        self.root.after_idle(lambda: bind_wheel(self.root))

    def _on_time_preset(self, _event=None):
        """界面上的“发送时间格式”预设 → 写进编码输入框。"""
        pat = time_pattern_of(self.html_time_preset.get())
        if pat:
            self.html_time_format.set(pat)

    # ------------------------------------------------------------------ #
    # 备份清理（只删 backups/antirevoke_数字，默认保留最新一组）
    # ------------------------------------------------------------------ #
    def _startup_backups(self):
        if self.auto_clean_backups.get():
            try:
                groups = antirevoke.backup_groups()
                paths = [path for group in groups[:-1] for path in group["dirs"]]
                if paths:
                    _, _, errors = antirevoke.delete_backup_dirs(paths, self.anti_log)
                    for error in errors:
                        self.anti_log.warn(error)
            except OSError as exc:
                self.anti_log.warn(f"自动清理旧备份失败：{exc}")
        self.refresh_backup_info()

    def refresh_backup_info(self):
        try:
            info = antirevoke.backup_summary()
        except Exception as exc:
            self.backup_info.set("读取失败：%s" % exc)
            return
        if not info.get("count"):
            self.backup_info.set("没有备份（backups 是空的）")
            return
        self.backup_info.set(
            "共 %d 组 / %d 个目录 / %s"
            % (info["count"], info["dirs"], self._human_size(info["size"])))

    def open_backups_folder(self):
        try:
            os.makedirs(wxcore.BACKUP_DIR, exist_ok=True)
            os.startfile(wxcore.BACKUP_DIR)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))

    def open_backup_dialog(self):
        try:
            info = antirevoke.backup_summary()
        except Exception as exc:
            messagebox.showerror("读取备份失败", str(exc))
            return
        groups = info.get("groups") or []
        if not groups:
            messagebox.showinfo("没有备份", "backups 文件夹里没有可清理的备份。")
            self.refresh_backup_info()
            return

        top = tk.Toplevel(self.root)
        top.title("清理数据库备份")
        top.geometry("900x560")
        top.transient(self.root)
        top.grab_set()

        head = ttk.Frame(top, padding=(12, 10, 12, 4))
        head.pack(fill="x")
        ttk.Label(head, text="数据库备份", style="Head.TLabel").pack(anchor="w")
        ttk.Label(head, text=(
            "这些是安装防撤回触发器前复制出来的数据库，日常导出、浏览、防撤回都不需要它们。\n"
            "最新一组是当前触发器状态的还原点，这里会强制保留（不能勾选）；其余旧组可以放心删除。\n"
            "只会删除 backups 下名字是 antirevoke_日期_时间 的目录，绝不碰微信原始数据。"),
            style="Dim.TLabel", justify="left").pack(anchor="w", pady=(4, 0))

        box = ttk.Frame(top, padding=(12, 4))
        box.pack(fill="both", expand=True)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        tree = SmartTree(box, ("sel", "time", "size", "dbs", "dirs"),
                         selectmode="none")
        for cid, title, width in (("sel", "删除", 56), ("time", "备份时间", 220),
                                  ("size", "大小", 100), ("dbs", "包含数据库", 300),
                                  ("dirs", "目录数", 60)):
            tree.heading(cid, text=title)
            tree.column(cid, width=width, anchor="center" if cid in ("sel", "size", "dirs") else "w")
        vsb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.add_search(top, before=box)
        hsb = ttk.Scrollbar(box, orient="horizontal", command=tree.xview)
        tree.configure(xscrollcommand=hsb.set)
        hsb.grid(row=1, column=0, sticky="ew")
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        tree.tag_configure("new", foreground=DIM)

        selected = set()
        for i, group in enumerate(groups):
            is_newest = (i == len(groups) - 1)
            if not is_newest:
                selected.add(i)
            tree.insert("", "end", iid=str(i), tags=("new",) if is_newest else (),
                        values=("🔒 最新" if is_newest else "☑",
                                group.get("label") or "",
                                self._human_size(group.get("size") or 0),
                                "、".join(group.get("dbs") or []) or "（未知）",
                                len(group.get("dirs") or [])))
            tree.sort_values[(str(i), "size")] = group.get("size") or 0

        def paint():
            for i, group in enumerate(groups):
                is_newest = (i == len(groups) - 1)
                tree.item(str(i), values=(
                    "🔒 最新" if is_newest else ("☑" if i in selected else "☐"),
                    group.get("label") or "",
                    self._human_size(group.get("size") or 0),
                    "、".join(group.get("dbs") or []) or "（未知）",
                    len(group.get("dirs") or [])))

        def total_selected():
            return sum(groups[i].get("size") or 0 for i in selected)

        def toggle(event=None):
            iid = tree.identify_row(event.y) if event is not None else ""
            if not iid:
                return
            i = int(iid)
            if i == len(groups) - 1:
                messagebox.showinfo("保留最新一组",
                                    "最新一组是当前触发器状态的还原点，界面里不删除它。\n"
                                    "确实不再需要时，可以手动删除 backups 下对应目录。",
                                    parent=top)
                return "break"
            if i in selected:
                selected.discard(i)
            else:
                selected.add(i)
            paint()
            return "break"

        tree.bind("<Button-1>", toggle, add="+")

        bottom = ttk.Frame(top, padding=(12, 4, 12, 10))
        bottom.pack(fill="x")
        summary = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=summary, style="Dim.TLabel").pack(side="left")

        def refresh_summary():
            summary.set("已选 %d 组 · 可释放 %s" % (len(selected),
                                                  self._human_size(total_selected())))

        def select_old():
            selected.clear()
            selected.update(range(len(groups) - 1))
            paint()
            refresh_summary()

        def select_none():
            selected.clear()
            paint()
            refresh_summary()

        def do_delete():
            if not selected:
                messagebox.showinfo("没有选择", "先勾选要删除的旧备份。", parent=top)
                return
            size = total_selected()
            if not messagebox.askyesno(
                    "确认删除备份",
                    "确定删除选中的 %d 组备份（共 %s）？\n\n"
                    "· 最新一组会保留；\n"
                    "· 每个目录里的 .db / -wal / -shm 都会删除；\n"
                    "· 删除后不能恢复。\n\n继续？"
                    % (len(selected), self._human_size(size)),
                    icon="warning", parent=top):
                return
            paths = []
            for i in sorted(selected):
                paths.extend(groups[i].get("dirs") or [])
            deleted, freed, errors = antirevoke.delete_backup_dirs(paths, self.anti_log)
            self.refresh_backup_info()
            if errors:
                messagebox.showwarning(
                    "部分备份没删掉",
                    "已删除 %d 个目录（%s）。\n\n以下删除失败：\n%s\n\n"
                    "这些通常是旧版本用管理员权限创建的；用管理员权限的 PowerShell "
                    "删除对应目录即可。"
                    % (deleted, self._human_size(freed), "\n".join(errors[:8])),
                    parent=top)
            else:
                messagebox.showinfo(
                    "清理完成",
                    "已删除 %d 个目录，释放 %s。" % (deleted, self._human_size(freed)),
                    parent=top)
            top.destroy()

        ttk.Button(bottom, text="全选旧备份（保留最新）", command=select_old).pack(side="right")
        ttk.Button(bottom, text="全不选", command=select_none).pack(side="right", padx=(6, 0))
        ttk.Button(bottom, text="删除选中…", style="Danger.TButton",
                   command=do_delete).pack(side="right", padx=(6, 10))
        ttk.Button(bottom, text="关闭", command=top.destroy).pack(side="right", padx=(6, 0))
        refresh_summary()

    def pick_db_key(self):
        path = filedialog.askopenfilename(parent=self.root, title="选择自己的数据库密钥",
                                          filetypes=[("密钥文本", "*.txt"), ("全部文件", "*.*")])
        if path:
            self.refresh_sessions(key_file=path)

    def save_db_key_ui(self):
        value = self.db_key.get().strip()
        if not value:
            messagebox.showwarning("没有填写", "请粘贴 64 位十六进制的数据库密钥。")
            return
        self.refresh_sessions(key_hex=value)

    def _collect_settings(self):
        def _int(var, default=0):
            try:
                return int(str(var.get()).strip() or default)
            except (TypeError, ValueError):
                return default

        def _hex(var, default):
            value = str(var.get() or "").strip()
            if not value:
                return default
            if not value.startswith("#"):
                value = "#" + value
            return value if re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value) else default

        return {
            "data_root": self.data_root.get().strip(),
            "account": self.account.get().strip(),
            "out_dir": self.out_dir.get().strip(),
            "auto_fetch_key": self.auto_fetch_key.get(),
            "since": self.since.get().strip(),
            "until": self.until.get().strip(),
            "voice_mode": self.voice_mode.get(),
            "incremental": self.settings.get("incremental", True) if self.overwrite.get() else self.incremental.get(),
            "transcript": self.transcript.get(),
            "include_system": self.include_system.get(),
            "images": self.images.get(),
            "videos": self.videos.get(),
            "avatars": self.avatars.get(),
            "files": self.files.get(),
            "emojis": self.emojis.get(),
            "emoji_frame_ms": _int(self.emoji_frame_ms, 100),
            "format": format_value(self.export_format.get()),
            "html_emoji": self.html_emoji.get(),
            "html_transcript": self.html_transcript.get(),
            "html_chat_width": _int(self.html_chat_width, 880),
            "html_bubble_width": _int(self.html_bubble_width, 68),
            "html_radius": _int(self.html_radius, 12),
            "html_bubble_self": _hex(self.html_self_color, "#B9F2B1"),
            "html_bubble_other": _hex(self.html_other_color, "#F0F0F2"),
            "html_highlight": _hex(self.html_highlight, "#EDF7E8"),
            "html_hb_unopened": _hex(self.html_hb_unopened, "#FA9D3B"),
            "html_hb_opened": _hex(self.html_hb_opened, "#FDCE9D"),
            "html_hover_layout": "h" if self.html_hover_layout.get().startswith("横") else "v",
            "html_hover_trigger": ("click" if self.html_hover_trigger.get().startswith("点击")
                                   else "hover"),
            "html_time_mode": ("gap" if self.html_time_mode.get().startswith("仅")
                               else "always"),
            "html_time_format": (self.html_time_format.get().strip()
                                 or DEFAULT_TIME_PATTERN),
            "auto_clean_backups": self.auto_clean_backups.get(),
            "open_after_export": self.open_after.get(),
            "sns_export": self.sns.get(),
            "sns_images": self.sns_images.get(),
            "sns_deleted": self.sns_deleted.get(),
            "sns_like_time": self.sns_like_time.get(),
            "sns_download_images": self.sns_dl_images.get(),
            "sns_download_videos": self.sns_dl_videos.get(),
            "sns_download_mode": "ask" if self.sns_dl_mode.get() == "人工确认" else "all",
            "sns_match_mode": "strict",
            "sns_limit": _int(self.sns_limit, 0),
            "sns_since": self.sns_since.get().strip(),
            "sns_until": self.sns_until.get().strip(),
            "jarkviewer_path": self.jarkviewer.get().strip(),
            "anti_tip_self": self.tip_self.get().strip(),
            "anti_tip_other": self.tip_other.get().strip(),
            "anti_tip_style": self.tip_style.get(),
            "anti_block_recent": _int(self.block_recent, 900),
            "anti_restore_window": _int(self.restore_window, 600),
            "anti_self_delay": _int(self.self_delay, 10),
            "autostart": self.autostart.get(),
            "autostart_gui": self.autostart_gui.get(),
        }

    def save_settings_ui(self, silent=False):
        data = self._collect_settings()
        if len(data.get("anti_tip_self", "")) < 1 or len(data.get("anti_tip_other", "")) < 1:
            messagebox.showwarning("文案不能为空", "两条撤回提示都要填。")
            return False
        old = dict(self.settings)
        self.settings.update(save_settings(data) or data)
        self.anti_log.ok(f"设置已保存到 {wxcore.CONFIG_PATH}")
        if (old.get("anti_tip_self") != data["anti_tip_self"]
                or old.get("anti_tip_other") != data["anti_tip_other"]
                or old.get("anti_tip_style") != data["anti_tip_style"]
                or str(old.get("anti_block_recent")) != str(data["anti_block_recent"])
                or str(old.get("anti_restore_window")) != str(data["anti_restore_window"])
                or str(old.get("anti_self_delay")) != str(data["anti_self_delay"])):
            self.anti_log.info("撤回相关设置变了：要让新文案/窗口生效，请到「防撤回」页重新点「安装 / 修复触发器」。")
        self.apply_autostart(silent=True)
        if not silent:
            messagebox.showinfo("设置已保存", f"已写入：\n{wxcore.CONFIG_PATH}\n\n"
                                           "导出页会立即使用这些默认值。")
        return True

    def reload_settings_ui(self):
        self.settings = wxcore.load_config(force=True)
        self._load_settings_into_vars()
        self._refresh_autostart()
        self._refresh_image_key_state()
        self.refresh_backup_info()
        self.status_text.set("设置已重新载入")

    def _load_settings_into_vars(self):
        s = self.settings
        mapping = {
            "data_root": self.data_root, "account": self.account, "out_dir": self.out_dir,
            "auto_fetch_key": self.auto_fetch_key,
            "auto_clean_backups": self.auto_clean_backups,
            "incremental": self.incremental,
            "since": self.since, "until": self.until,
            "voice_mode": self.voice_mode, "transcript": self.transcript,
            "include_system": self.include_system, "images": self.images,
            "videos": self.videos, "avatars": self.avatars, "files": self.files,
            "emojis": self.emojis,
            "html_emoji": self.html_emoji, "open_after_export": self.open_after,
            "html_transcript": self.html_transcript,
            "html_chat_width": self.html_chat_width,
            "html_bubble_width": self.html_bubble_width,
            "html_radius": self.html_radius, "emoji_frame_ms": self.emoji_frame_ms,
            "html_bubble_self": self.html_self_color,
            "html_bubble_other": self.html_other_color,
            "html_highlight": self.html_highlight,
            "html_hb_unopened": self.html_hb_unopened,
            "html_hb_opened": self.html_hb_opened,
            "sns_export": self.sns, "sns_images": self.sns_images,
            "sns_deleted": self.sns_deleted, "sns_limit": self.sns_limit,
            "sns_like_time": self.sns_like_time,
            "sns_since": self.sns_since, "sns_until": self.sns_until,
            "html_time_format": self.html_time_format,
            "jarkviewer_path": self.jarkviewer,
            "anti_tip_self": self.tip_self, "anti_tip_other": self.tip_other,
            "anti_tip_style": self.tip_style, "anti_block_recent": self.block_recent,
            "anti_restore_window": self.restore_window, "anti_self_delay": self.self_delay,
        }
        for key, var in mapping.items():
            if key in s:
                var.set(s[key])
        self.export_format.set(format_label(s.get("format", "continuous")))
        self.html_time_mode.set("仅间隔超过 5 分钟"
                                if s.get("html_time_mode") == "gap" else "每条都显示")
        self.html_time_format.set(s.get("html_time_format") or DEFAULT_TIME_PATTERN)
        self.html_time_preset.set(time_preset_of(self.html_time_format.get()))
        self.html_hover_layout.set("横着排列"
                                   if s.get("html_hover_layout") == "h" else "竖着排列")
        self.html_hover_trigger.set("点击气泡才显示"
                                    if s.get("html_hover_trigger") == "click"
                                    else "鼠标移上去就显示")
        self.html_self_color.set(s.get("html_bubble_self") or "#B9F2B1")
        self.html_other_color.set(s.get("html_bubble_other") or "#F0F0F2")
        self.html_highlight.set(s.get("html_highlight") or "#EDF7E8")
        self.html_hb_unopened.set(s.get("html_hb_unopened") or "#FA9D3B")
        self.html_hb_opened.set(s.get("html_hb_opened") or "#FDCE9D")
        self.sns_dl_images.set(bool(s.get("sns_download_images", False)))
        self.sns_dl_videos.set(bool(s.get("sns_download_videos", True)))
        self.sns_dl_mode.set("人工确认" if s.get("sns_download_mode") == "ask" else "拉取全部")

    def reset_settings_ui(self):
        if not messagebox.askyesno("恢复默认设置", "把所有设置恢复成默认值并保存到 config.json？"):
            return
        self.settings = dict(CFG)
        save_settings(self.settings)
        self._load_settings_into_vars()
        self._refresh_autostart()
        self.anti_log.ok("已恢复默认设置")

    def open_config(self):
        try:
            if not os.path.exists(wxcore.CONFIG_PATH):
                save_settings(self._collect_settings())
            os.startfile(wxcore.CONFIG_PATH)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))

    def apply_autostart(self, silent=False):
        def job():
            for kind, var in (("watch", self.autostart), ("gui", self.autostart_gui)):
                want = bool(var.get())
                installed = antirevoke.autostart_installed(kind)
                if want and not installed:
                    antirevoke.install_autostart(self.anti_log, kind=kind)
                elif not want and installed:
                    antirevoke.remove_autostart(self.anti_log, kind=kind)
            self.queue.put(("autostart_state",))
            if not silent:
                self.queue.put(("msgbox", "开机自启动", "已按当前勾选应用开机自启动设置（详情见防撤回页日志）。"))
        self._run(job, "开机自启动")

    # ------------------------------------------------------------------ #
    def _build_help_tab(self):
        text = tk.Text(self.tab_help, bg=PANEL2, fg=FG, insertbackground=FG, relief="flat",
                       wrap="word", padx=16, pady=14, font=("Microsoft YaHei UI", 9))
        ysb = ttk.Scrollbar(self.tab_help, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=ysb.set)
        ysb.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        content = """怎么用

1) 导出聊天记录
   · 「数据目录」填微信的 xwechat_files 目录（默认 %USERPROFILE%\\Documents\\xwechat_files）。
   · 登录电脑版微信后，程序会在后台只读扫描微信进程内存，自动读取并校验数据库密钥，
     校验通过后保存为程序目录的 key.txt（不注入、不修改微信）。可在「设置」中关闭。
   · 也可以导入 key.txt 或在「设置」中填写密钥；自动获取失败时仍可手动导入。
   · 点「扫描账号 / 刷新会话」，左边会列出所有会话；按住 Ctrl / Shift 可以多选，不选就是全部。
   · 默认「连贯连续」：每个会话一个文件夹，index.html 打开就是聊天界面，
     滚动时按需加载 days\ 里每天的数据，从最早一天一直滑到最新一天；
     搜索默认搜全部记录，也可以只搜一段日期，搜索结果是悬浮面板，不占聊天区。
   · 也可以改成「单文件」。不再提供「按天拆分」的日期列表页，但底层 days\ 按天
     数据文件的结构保留不变；日期/时间跳转只使用顶部输入框。
   · 图片 / 视频 / 头像 / 表情包默认都导出；勾「文件」还会把聊天里的附件复制出来。
   · 图片始终按原图/最高画质导出，不重新编码，也没有清晰度选项。
   · 一个会话的消息如果分散在多个 message_N.db 里，会自动合并，能导到最早的那条。

2) 图片 / 语音 / 表情
   · 有些原图解密出来是微信自研的 wxgf 格式，会自动用微信自带的 VoipEngine.dll 转成 JPEG。
   · 表情包（local_type=47）会从 business\\emoticon 缓存里解密到 media/emojis：
     静态的是 png/jpg/webp，动态的（wxgf）用 ffmpeg 转成 GIF，网页里直接显示。
     文字里的 [Wilt] 这类表情会在网页里映射成 Unicode（可在网页左上角齿轮关掉）。
   · 语音默认 mp3（需要 ffmpeg）；没有 ffmpeg 自动退回 wav。语音转文字直接显示在语音下面。
   · 语音播放条没有音量滑杆；每条的时长以灰色字显示在最右侧。
   · 头像优先下载微信 CDN 上的原尺寸图，离线时使用本地缓存的小图。

3) 防撤回
   · 点「安装 / 修复触发器」。安装时需要先退出微信，释放数据库写锁。
     界面会先尝试自动关闭；关不掉时（多半是以管理员身份运行的）会自动申请管理员权限，
     系统会弹一次 UAC，请点「是」。装完会自动帮你重新打开微信。
   · 别人撤回（最近 15 分钟内）：原消息留在聊天里，下面多一条灰色系统提示
     “The other party tried to recall the above message”（文案可改）。
   · 别人撤回（窗口外 / 电脑休眠后重新登录、从服务器同步回来的）：先把原消息备份，
     等微信插入提示行时自动还原原文，并把提示放到原文下面 ⇒ 休眠期间别人的撤回也能看到。
   · 自己撤回时：故意不拦，微信原生的「你撤回了一条消息 / 重新编辑」照常出现；
     微信写提示行时什么都不写，当前界面完全不变（edit 不会被半秒替换）。
     至少延迟 N 秒后的下一次写库（发/收消息）时才还原原文，
     并把我们的提示放在原文下面。
   · 微信以后新建 message_N.db 时不会自带触发器：在「设置」页勾「后台运行防撤回守护」，
     登录 Windows 后自动巡检、补装；退出微信时也会自动把待还原的撤回写回去。
   · 「回填已撤回消息」：把缓存里记着、但库里仍是撤回状态（或原消息已被删掉）的记录恢复回来。
   · 「运行自测」：在数据库副本上模拟窗口内/窗口外/同步/自己撤回/删老消息，不会动真实数据。
   · 触发器保存在微信本地数据库里，平时由微信写库时执行，关闭导出器后仍会生效。

3.5) 朋友圈（独立标签页）
   · 顶部「朋友圈」标签页可以单独导出；目录名带实际导出的首末日期。
   · 聊天记录导出页仍可勾选「导出聊天记录时顺便导出朋友圈」（默认开）。
   · 只有你在这台电脑上看过的朋友圈才会被导出（微信本地只缓存浏览过的）。
   · 图片、视频、实况都原样导出到 media 目录；图片每行 3 张显示；实况在页面上点「▶ 实况」播放；
     也可以用文件夹里的「用JarkViewer查看实况.cmd」把文件拖上去，用 JarkViewer 打开。
   · 点赞、评论都带时间；同一个人有备注和原昵称时会按 wxid 去重，只显示备注名。
     导出时会合并微信旧快照，评论更完整。
   · 朋友圈网页左上角也有齿轮：可以勾选/取消“显示点赞者的点赞时间”
     （导出默认值在「设置 → 朋友圈」里改）。
   · 评论会写成「A 回复 B：内容」——谁回复谁看得出来（微信把这信息放在 ref_username / ref_comment_id）。
   · 本机图片按内容校验值匹配。找不到对应图片时会显示「本机没有」。
   · 评论附带的表情包会一起导出，找不到原文件时尝试使用本机缩略图。
   · 「本机没有的原图/原视频」可以勾选自动下载（拉取全部 / 人工确认）。原视频一般能下，
     原图常常被 CDN 拒绝，下载结果都会校验，不通过就如实标缺失。
   · 朋友圈文字里的中文表情（[色] [哇] 等）和英文 token 都会渲染。
   · 装了「朋友圈防撤回」之后，被删掉的点赞/评论会标「(已删)」，
     被删掉的朋友圈也会留着（标「已删除 · 防撤回留存」）。
   · 装朋友圈防撤回：防撤回页点「安装朋友圈防撤回」（同样需要先退出微信）。

4) 导出的网页怎么用
   · 会话文件夹里的 index.html 打开就是聊天界面，按天数据在 days\ 下；
     不再有按日期列出的列表页，跳转直接用顶部的日期时间输入框。
   · 顶部搜索默认搜全部记录，也可以只搜一段日期；搜索框很窄（四五个字宽），
     点一下立刻弹出结果框（内容慢几百毫秒加载）；日期跳转和搜索在同一行；
     搜索框最右边有「×」，同时清空关键词和日期范围。
   · 跳转不做平滑滚动，直接瞬间到达；高亮是浅色、不带圆角。
   · 引用回复：被引用的消息不再塞进正文气泡，而是用单独的气泡显示在正文气泡下面，
     只显示一行；点击引用气泡即可跳转，不显示“跳转”字样（README 里有说明）。
     引用的文字记录格式是“正文←发送人: 原文”，不再有“[引用回复] / ↳ 引用”这类冗余前缀。
   · 自己的气泡、对方气泡、跳转高亮底色都可以在左上角齿轮里直接填十六进制颜色。
   · 鼠标移到消息气泡上会出现悬浮菜单（选项在左上角齿轮里勾选）：
     「被引」= 找出所有引用了这条消息的消息，点一下跳过去；
     「详细信息」= 看这条消息的原始导出信息（local_id / server_id / 类型 / 媒体 md5 / 文件大小…）。
     菜单默认竖着排列、鼠标移上去就显示；可以改成横着，或改成“点击气泡才显示”
     （点击显示时列表出现在鼠标点击的位置，点空白/滚动滚轮关闭）。
   · 左上角齿轮：开关“渲染微信表情”、开关“显示语音转文字”、选择时间显示方式、
     **选择发送时间格式**（默认 23:57:34 2026-07-08 Wed（带星期），也支持自定义 strftime 编码）、
     勾选悬浮菜单选项、排列/显示方式、调聊天区域宽度 / 气泡宽度 / 气泡圆角 /
     气泡颜色 / 高亮颜色；改完点「设为默认值」，下次打开还是这套样式。
     图片/表情点一下看大图；点搜索结果或引用块会精准跳过去（瞬时到位后高亮）。
   · 语音没有音量条，最右侧用灰色显示时长；进度条可以按住拖动，指针在哪进度就到哪，
     长度会跟着气泡宽度设置一起缩短。语音转文字紧挨在语音下面；如果还有引用，
     引用放在转写下面。
   · 合并转发的聊天记录是折叠卡片（圆角和气泡同步），点开弹窗看全部；
     转发里再套转发的记录也会显示成一个小转发框（前 5 行 + 共 n 条），点开再进一层。
     转发记录里的图片会显示成小图，点开看大图。
   · 红包/转账这类系统消息是 HTML 片段，网页里会正常渲染成 🧧 + 橙色链接，不再露出标签；
     原始内容保留在「详细信息」里，一个字节都不丢。

5) 设置 / 文件位置
   · 「设置」页可以改 config.json 里的每一项：数据目录、输出目录、**数据库 key**、
     登录微信后自动获取密钥、默认条数/日期、语音、图片/视频/头像/文件/表情、
     网页格式与时间格式、气泡颜色 / 悬浮菜单排列与显示方式 / 语音转文字默认开关、
     朋友圈下载与匹配 / 点赞时间、撤回提示与窗口、开机自启动。
   · key.txt        微信数据库解密密钥（可自动获取，也可手动导入），绝对不要外传。
   · image_key.json 图片 / 表情 AES 密钥缓存（也是保密的）。
   · config.json    全部设置。
   · logs           每次操作的详细日志，排错先看这里。
   · backups        安装触发器前的数据库备份；日常导出完全不需要它。
     「设置 → 本地数据与清理」里可以查看每一组备份占多大、并删除旧备份；
     界面默认只选旧备份，最新一组（当前触发器状态的还原点）强制保留。

6) 已知限制
   · 只导这台电脑上已同步的数据；手机里有、电脑没同步的图片/语音导不出来。
   · 朋友圈只导电脑上看过的；收藏、小程序内容不在导出范围。
   · 朋友圈图片严格模式下覆盖率受限于微信本地缓存（对不上就标「本机没有」，绝不串图）；
     朋友圈原图 CDN 常常需要加密 token，自动下载可能失败。
   · 聊天记录分析工具在 AnalysisTool\ 里（tkinter 桌面版，双击「启动分析工具.cmd」）。
   · 自动获取密钥依赖当前微信版本的进程内存特征；微信更新后若失效会提示，仍可手动导入 key.txt。
   · 已经被撤回、且当时没装防撤回的消息，原文通常无法恢复
     （微信自己的 alpha_message_recall_v1 偶尔留了副本，导出时会自动用上）。
   · 电脑休眠期间别人发了又撤回、而本地从来没收到过原消息的，抓不到原文（服务器没下发）；
     只要原消息曾经到过本机，就能还原。
   · 「刚发出 15 分钟内的消息被删除」别人发的会被当作撤回拦下来；
     自己发的会正常删除，但原文会留在缓存里（下一次写库/退出微信后还原）。
   · 自己撤回后如果一直没有任何写库事件、也不退出微信，原文会先留在缓存里，
     等你下次发/收消息或关掉微信后自动还原——这是为了不立刻顶掉「重新编辑」。
"""
        text.insert("1.0", content)
        text.configure(state="disabled")

    # ------------------------------------------------------------------ #
    def _make_log(self, parent, height=10):
        frame = ttk.Frame(parent)
        inner = tk.Text(frame, height=height, bg=PANEL2, fg=FG, insertbackground=FG,
                        relief="flat", wrap="none", font=("Consolas", 9), padx=8, pady=6)
        ysb = ttk.Scrollbar(frame, orient="vertical", command=inner.yview)
        inner.configure(yscrollcommand=ysb.set)
        inner.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        inner.configure(state="disabled")
        frame.text = inner
        return frame

    def _log_to(self, widget, line):
        try:
            widget.configure(state="normal")
            widget.insert("end", line + "\n")
            if int(widget.index("end-1c").split(".")[0]) > 2500:
                widget.delete("1.0", "500.0")
            widget.see("end")
            widget.configure(state="disabled")
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    @staticmethod
    def _fmt_eta(seconds):
        try:
            seconds = max(0, int(seconds))
        except Exception:
            return "—"
        if seconds >= 3600:
            return "%d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)
        return "%02d:%02d" % (seconds // 60, seconds % 60)

    def _update_speed(self, state, files, cur, total):
        now = time.monotonic()
        samples = state.samples
        samples.append((now, files))
        while len(samples) > 2 and now - samples[0][0] > 4:
            samples.pop(0)
        t0, count = samples[0]
        rate = max(0, files - count) / max(0.01, now - t0)
        avg = files / max(0.01, now - state.started)
        eta = "—"
        if avg and cur > 0:
            projected_files = files * max(total, cur) / cur
            eta = self._fmt_eta((projected_files - files) / avg)
        state.speed.set(
            "当前 %.1f 个文件/秒 · 平均 %.1f 个文件/秒 · ETA %s" % (rate, avg, eta))

    def _set_progress(self, cur=0, total=0, note="", stage="", files=None, kind="chat"):
        state = self.progress[kind]
        try:
            cur, total = int(cur or 0), int(total or 0)
        except (TypeError, ValueError):
            cur, total = 0, 0
        if total > 0:
            state.bar.configure(maximum=total, value=max(0, min(cur, total)))
            pct = 100.0 * max(0, min(cur, total)) / total
            state.count.set(f"{cur}/{total}   {pct:5.1f}%")
        if stage:
            state.stage.set(stage)
        state.detail.set(note or "")
        if files is not None:
            self._update_speed(state, files, cur, total)

    def _begin_install_progress(self):
        self.install_started = None
        self.install_done = self.install_total = 0
        self.install_stage.set("正在读取数据库并检查占用…")
        self.install_count.set("正在估算剩余时间")
        self.install_bar.configure(mode="indeterminate", maximum=100, value=0)
        self.install_bar.start(40)

    def _set_install_progress(self, done, total, note):
        self.install_stage.set(note)
        if total:
            if self.install_started is None:
                self.install_started = time.monotonic()
                self.install_bar.stop()
            self.install_done, self.install_total = done, total
            self.install_bar.configure(mode="determinate", maximum=total + 1, value=done)
        if self.install_total:
            count = f"已处理 {self.install_done}/{self.install_total} 个数据库"
            if 0 < self.install_done < self.install_total:
                elapsed = time.monotonic() - self.install_started
                remaining = elapsed / self.install_done * (self.install_total - self.install_done)
                count += f" · 剩余数据库预计 {self._fmt_eta(remaining)}"
            elif not self.install_done:
                count += " · 正在估算剩余时间"
            self.install_count.set(count)

    def _finish_install_progress(self, note, success):
        self.install_bar.stop()
        self.install_bar.configure(mode="determinate", maximum=self.install_total + 1,
                                   value=self.install_total + 1 if success else self.install_done)
        self.install_stage.set(note)
        count = (f"已处理 {self.install_done}/{self.install_total} 个数据库"
                 if self.install_total else "")
        self.install_count.set(count)

    def _pump(self):
        """主线程队列泵。**绝对不能因为一条消息出错就停掉自己**。"""
        try:
            while True:
                item = self.queue.get_nowait()
                try:
                    kind = item[0]
                    payload = item[1:]
                    if kind == "log_export":
                        self._log_to(self.log_export, str(payload[0]))
                    elif kind == "log_anti":
                        self._log_to(self.log_anti, str(payload[0]))
                    elif kind == "log_sns":
                        self._log_to(self.log_sns, str(payload[0]))
                    elif kind == "status":
                        self.status_text.set(str(payload[0]))
                    elif kind in ("progress", "chat_progress", "sns_progress"):
                        cur = total = 0
                        note = stage = ""
                        if len(payload) >= 3:
                            cur, total, note = payload[0], payload[1], payload[2]
                            stage = payload[3] if len(payload) >= 4 else ""
                        elif payload and isinstance(payload[0], (tuple, list)):
                            tup = list(payload[0]) + [None, None, None, None]
                            cur, total, note, stage = tup[0], tup[1], tup[2], tup[3]
                        elif len(payload) == 1:
                            note = payload[0]
                        files = payload[4] if len(payload) >= 5 else None
                        target = "sns" if kind == "sns_progress" else "chat"
                        if kind == "progress" and self._jobs:
                            self.status_text.set(str(note or stage))
                        elif not self.cancel_flags[target].is_set() or stage == "取消中":
                            self._set_progress(cur, total, str(note or ""), str(stage or ""), files,
                                               kind=target)
                    elif kind == "install_progress":
                        self._set_install_progress(*payload)
                    elif kind == "install_finished":
                        self._finish_install_progress(*payload)
                    elif kind == "sessions":
                        self.sessions = payload[0]
                        self.fill_sessions(restore_defaults=True)
                    elif kind == "counts":
                        self.session_counts = payload[0]
                        self.fill_sessions()
                        if not self.anti_status:
                            self.root.after(400, self.refresh_anti)
                    elif kind == "db_key_saved":
                        self.db_key.set("")
                        self.db_key_state.set("已验证并保存")
                        self.key_hint.pack_forget()
                        self.logger.ok("数据库密钥已验证，已保存到程序目录的 key.txt")
                    elif kind == "key_fetch_state":
                        self.key_fetch_state.set(str(payload[0]))
                    elif kind == "key_fetch_log":
                        self.logger.warn(str(payload[0]))
                    elif kind == "key_fetched":
                        account = str(payload[0] or "")
                        source = str(payload[1] or "auto") if len(payload) > 1 else "auto"
                        self.db_key.set("")
                        self.db_key_state.set("已验证并保存")
                        self.key_hint.pack_forget()
                        self.key_fetch_state.set("已获取")
                        if account:
                            self.account.set(account)
                        self._save_settings()
                        how = ("自动从微信内存获取" if source == "auto"
                               else "从微信内存获取")
                        self.logger.ok(
                            f"数据库密钥已{how}并通过账号数据库校验，"
                            "已保存到程序目录的 key.txt"
                            + (f"（账号 {account}）" if account else ""))
                        if self._jobs:
                            self._key_fetch_deferred_refresh = True
                        else:
                            self.root.after(100, self.refresh_sessions)
                        if source == "manual":
                            messagebox.showinfo(
                                "已获取数据库密钥",
                                "已从微信内存读取并验证密钥，保存到程序目录的 key.txt。"
                                + (f"\n已切换到账号：{account}" if account else ""))
                    elif kind == "accounts":
                        self.cmb_account.configure(values=payload[0])
                        if getattr(self, "cmb_account_sns", None) is not None:
                            self.cmb_account_sns.configure(values=payload[0])
                        cur = self.account.get().strip()
                        if payload[0] and (not cur or cur not in payload[0]):
                            self.account.set(payload[0][0])
                    elif kind == "account":
                        if payload[0]:
                            self.account.set(payload[0])
                    elif kind == "anti_status":
                        self._fill_anti(payload[0])
                    elif kind == "anti_cache":
                        self._fill_cache(payload[0])
                    elif kind == "anti_alpha":
                        self._fill_alpha(payload[0])
                    elif kind == "image_key":
                        self._refresh_image_key_state()
                    elif kind == "sns_anti_text":
                        self._set_sns_anti_text(payload[0])
                    elif kind == "sns_anti_state":
                        self._refresh_sns_anti()
                    elif kind == "autostart_state":
                        self._refresh_autostart()
                    elif kind == "stage":
                        self.status_text.set(str(payload[0]))
                    elif kind == "done":
                        self._finish_job(*payload)
                    elif kind == "msgbox":
                        messagebox.showinfo(payload[0], payload[1])
                    elif kind == "error":
                        messagebox.showerror(payload[0], payload[1])
                    elif kind == "sns_confirm":
                        self._sns_confirm_dialog(*payload)
                    elif kind == "choose_archive":
                        folders, result, ready = payload
                        try:
                            choices = "\n".join(f"{i}. {p.name}" for i, p in enumerate(folders, 1))
                            number = simpledialog.askinteger("选择要补档的目录", "请输入目标目录的序号：\n" + choices,
                                                             minvalue=1, maxvalue=len(folders), parent=self.root)
                            if number:
                                result.append(folders[number - 1])
                        finally:
                            ready.set()
                except Exception:
                    # 单条消息处理出错只记日志，泵继续跑
                    try:
                        self.export_log.error(
                            f"界面处理消息 {item!r} 出错：{traceback.format_exc(limit=2)}")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        except Exception:
            pass
        finally:
            try:
                self._sync_key_watch_state()
            except Exception:
                pass
            try:
                self.root.after(120, self._pump)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    def _update_job_buttons(self):
        self.busy = bool(self._jobs)
        for kind, start, cancel in (("chat", self.btn_export, self.btn_cancel),
                                    ("sns", self.btn_sns_export, self.btn_sns_cancel)):
            active = kind in self._jobs
            start.configure(state="disabled" if active or "other" in self._jobs else "normal")
            cancel.configure(state="normal" if active and not self.cancel_flags[kind].is_set()
                             else "disabled")
        self.btn_install.configure(state="disabled" if self.busy else "normal")
        self.btn_install_sns.configure(state="disabled" if self.busy else "normal")

    def _finish_job(self, kind="other", failed=False):
        self._jobs.discard(kind)
        if kind in self.progress:
            state = self.progress[kind]
            cancelled = self.cancel_flags[kind].is_set()
            state.stage.set("失败" if failed else "已取消" if cancelled else "完成")
            state.detail.set("")
        self._update_job_buttons()
        if not self.busy:
            self.status_text.set("就绪")
            if getattr(self, "_key_fetch_deferred_refresh", False):
                self._key_fetch_deferred_refresh = False
                self.root.after(150, self.refresh_sessions)

    def _run(self, fn, name="任务", logger=None, kind="other"):
        if (kind in self._jobs or "other" in self._jobs or
                (kind == "other" and self._jobs)):
            self.status_text.set("请等待当前任务完成")
            return False
        log = logger or self.logger
        self._jobs.add(kind)
        if kind in self.progress:
            state = self.progress[kind]
            self.cancel_flags[kind].clear()
            state.started = time.monotonic()
            state.samples = [(state.started, 0)]
            state.bar.configure(maximum=100, value=0)
            state.stage.set(f"{name}启动中…")
            state.detail.set("")
            state.count.set("")
            state.speed.set("当前 — · 平均 — · ETA —")
        self._update_job_buttons()
        self.status_text.set(f"{name}进行中…")

        def wrapper():
            failed = False
            try:
                fn()
            except antirevoke.WeChatRunning as exc:
                failed = True
                self.queue.put(("error", "需要先退出微信", str(exc)))
            except Exception as exc:
                failed = True
                log.error(f"{name}失败：{exc}")
                log.error(traceback.format_exc())
                self.queue.put(("error", f"{name}失败", str(exc)))
            finally:
                self.queue.put(("done", kind, failed))

        threading.Thread(target=wrapper, daemon=True).start()
        return True

    # ------------------------------------------------------------------ #
    def pick_data_root(self):
        d = filedialog.askdirectory(initialdir=self.data_root.get() or wxcore.DEFAULT_DATA_ROOT)
        if d:
            self.account.set("")
            self.data_root.set(d)
            self.refresh_sessions()

    def pick_jarkviewer(self):
        f = filedialog.askopenfilename(
            title="选择 JarkViewer.exe",
            initialdir=os.path.dirname(self.jarkviewer.get() or "") or None,
            filetypes=[("程序", "*.exe"), ("全部", "*.*")])
        if f:
            self.jarkviewer.set(f)

    def sns_clear_range(self):
        """朋友圈日期范围清空 → 导出本机 sns.db 里的全部朋友圈（包括很老的）。"""
        self.sns_since.set("")
        self.sns_until.set("")
        self._set_status("朋友圈日期范围已清空：下次导出会包含本机缓存里的全部朋友圈。")

    def pick_out_dir(self):
        d = filedialog.askdirectory(initialdir=self.out_dir.get())
        if d:
            self.out_dir.set(d)

    def quick_range(self, days):
        if days <= 0:
            self.since.set("")
            self.until.set("")
            return
        today = datetime.date.today()
        self.since.set((today - datetime.timedelta(days=days)).strftime("%Y-%m-%d"))
        self.until.set(today.strftime("%Y-%m-%d"))

    def _refresh_image_key_state(self):
        key = wxcore.load_settings().get("image_key") or ""
        saved = wxmedia.get_saved_aes_key()
        if key:
            self.image_key.set(key)
        if saved:
            self.image_key_state.set("状态：已就绪（V2 图片可解）")
            if not key:
                self.image_key.set(saved.decode("ascii", "replace"))
        else:
            self.image_key_state.set("状态：未设置")

    def save_image_key(self):
        key = (self.image_key.get() or "").strip()
        if len(key) != 16 or not key.isascii():
            messagebox.showwarning("密钥长度不对", "图片 AES 密钥是 16 个 ASCII 字符。")
            return
        wxmedia.set_aes_key(key, self.account.get() or None)
        save_settings({"image_key": ""})
        self._refresh_image_key_state()
        self.logger.ok("图片密钥已保存")

    # ------------------------------------------------------------------ #
    # 数据库密钥：登录微信后自动从进程内存读取（只读，不注入）
    # ------------------------------------------------------------------ #
    def _sync_key_watch_state(self):
        data_root = self.data_root.get().strip().strip('"')
        with self._key_watch_lock:
            self._key_watch_state.update({
                "data_root": data_root,
                "account": self.account.get().strip(),
                "enabled": bool(self.auto_fetch_key.get()),
                "busy": bool(self._jobs),
            })

    def _start_key_watcher(self):
        if not wxkey.is_supported():
            return
        if self._key_watch_thread and self._key_watch_thread.is_alive():
            return
        self._key_watch_thread = threading.Thread(
            target=self._key_watch_loop, name="wxkey-watch", daemon=True)
        self._key_watch_thread.start()

    def _key_watch_needs_key(self, data_root, account):
        """当前 key.txt 是否缺失/与所选账号不匹配。结果按密钥文件变化缓存。"""
        try:
            accounts = wxcore.discover_accounts(data_root)
        except Exception:
            return False
        if not accounts:
            return False
        if not wxcore.has_db_key():
            return True
        try:
            stat = os.stat(wxcore.DB_KEY_PATH)
            key_sig = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            key_sig = None
        cache_sig = (data_root, account, key_sig)
        if cache_sig == getattr(self, "_key_need_cache_sig", None):
            return self._key_need_cache_value
        try:
            master = wxcore.read_key()
        except Exception:
            result = True
        else:
            target = next((a for a in accounts if a.wxid == account), None)
            if target is not None:
                result = not wxcore.verify_master_key(
                    master, os.path.join(target.db_storage, "session", "session.db"))
            else:
                result = not any(
                    wxcore.verify_master_key(
                        master, os.path.join(a.db_storage, "session", "session.db"))
                    for a in accounts)
        self._key_need_cache_sig = cache_sig
        self._key_need_cache_value = result
        return result

    def _key_watch_loop(self):
        last_error = None
        last_sig = None
        next_try = 0.0
        while not self._key_watch_stop.wait(3.0):
            with self._key_watch_lock:
                state = dict(self._key_watch_state)
            if not state.get("enabled") or state.get("busy"):
                continue
            data_root = state.get("data_root") or ""
            account = state.get("account") or ""
            if not data_root or not os.path.isdir(data_root):
                continue
            if os.environ.get("WCKEY", "").strip():
                continue
            try:
                pids = wxkey.weixin_pids()
            except Exception:
                continue
            if not pids:
                last_error = None
                last_sig = None
                next_try = 0.0
                continue
            sig = (data_root, account, tuple(sorted(pids)))
            if sig != last_sig:
                last_sig = sig
                last_error = None
                next_try = 0.0
            if not self._key_watch_needs_key(data_root, account):
                continue
            now = time.monotonic()
            if now < next_try:
                continue
            next_try = now + 8.0
            try:
                result = wxkey.fetch_master_key(data_root, save=True)
            except wxkey.KeyUnavailable as exc:
                message = str(exc)
                if message != last_error:
                    last_error = message
                    self.queue.put(("key_fetch_state", "未获取（详见日志）"))
                    self.queue.put(("key_fetch_log", "自动获取数据库密钥未成功：" + message))
                continue
            except Exception as exc:
                message = f"读取微信进程内存出错：{exc}"
                if message != last_error:
                    last_error = message
                    self.queue.put(("key_fetch_state", "未获取（详见日志）"))
                    self.queue.put(("key_fetch_log", message))
                continue
            last_error = None
            next_try = time.monotonic() + 8.0
            self.queue.put(("key_fetched", result.account, "auto"))

    def fetch_key_manual(self):
        if os.environ.get("WCKEY", "").strip():
            messagebox.showwarning(
                "正在使用环境变量", "请先取消 WCKEY 并重启程序，再自动获取密钥。")
            return
        if not wxkey.is_supported():
            messagebox.showwarning(
                "无法自动获取", "自动获取密钥仅支持 64 位 Windows 和 64 位微信。\n"
                               "仍可在设置中粘贴密钥或导入 key.txt。")
            return
        data_root = self.data_root.get().strip().strip('"')
        if not data_root or not os.path.isdir(data_root):
            messagebox.showwarning("缺少数据目录", "请先选择微信的 xwechat_files 目录。")
            return

        def job():
            self.queue.put(("key_fetch_state", "正在读取微信内存…"))
            try:
                result = wxkey.fetch_master_key(data_root, save=True)
            except wxkey.KeyUnavailable as exc:
                self.queue.put(("key_fetch_state", "未获取"))
                self.queue.put(("error", "未能自动获取密钥",
                                str(exc) + "\n\n仍可在设置中粘贴密钥或导入 key.txt。"))
                return
            self.queue.put(("key_fetched", result.account, "manual"))

        self._run(job, "获取微信密钥", logger=self.logger)

    def refresh_sessions(self, *, key_file=None, key_hex=None):
        if self._jobs:
            self.status_text.set("请等待当前任务完成")
            return
        data_root = self.data_root.get().strip().strip('"')
        self.data_root.set(data_root)
        self._save_settings()
        self.sessions = []
        self.session_counts = {}
        self.fill_sessions()
        wanted = self.account.get().strip()
        auto_fetch = bool(self.auto_fetch_key.get())
        if key_file or key_hex:
            if os.environ.get("WCKEY", "").strip():
                messagebox.showwarning("正在使用环境变量", "请先取消 WCKEY 并重启程序，再导入文件。")
                return
        elif not wxcore.has_db_key():
            candidate = os.path.join(data_root, "key.txt")
            if data_root and os.path.isfile(candidate):
                key_file = candidate

        def job():
            self.queue.put(("status", "正在读取账号…"))
            accounts = wxcore.discover_accounts(data_root)
            if not accounts:
                self.queue.put(("error", "没找到微信数据",
                                f"在 {data_root} 下没有找到账号目录。\n"
                                "请确认这个路径下有 wxid_xxx\\db_storage\\session\\session.db。"))
                return
            self.queue.put(("accounts", [a.wxid for a in accounts]))
            selected = next((a for a in accounts if a.wxid == wanted), accounts[0])
            if key_file or key_hex:
                wxcore.import_db_key(selected, wxcore.read_key(key_file, key_hex))
                self.queue.put(("db_key_saved",))
            elif not wxcore.has_db_key():
                if auto_fetch:
                    self.queue.put(("status", "已找到账号，正在等待微信登录后自动获取密钥…"))
                    self.logger.info("尚未设置数据库密钥，程序会在微信登录后自动从进程内存获取。")
                else:
                    self.queue.put(("status", "已找到账号，请前往「设置」导入自己的 key.txt 或填写密钥。"))
                    self.logger.warn("尚未设置数据库密钥。请确认账号后，在「设置」中导入 key.txt。")
                return
            store = wxcore.Store(data_root, account=selected.wxid, logger=self.logger)
            try:
                self.queue.put(("account", store.wxid))
                self.queue.put(("status", "正在读取会话列表…"))
                rows = []
                for s in store.sessions:
                    u = s["username"]
                    rows.append({
                        "username": u,
                        "name": store.session_name(u),
                        "kind": "群聊" if store.is_group(u) else "单聊",
                        "last": wxcore.fmt_time(s.get("last_timestamp") or 0),
                        "count": -1,
                    })
                self.queue.put(("sessions", rows))
                self.queue.put(("status", f"共 {len(rows)} 个会话，正在统计条数…"))
                counts = store.count_messages([r["username"] for r in rows])
                self.queue.put(("counts", counts))
                self.queue.put(("status", f"{store.wxid} · {len(rows)} 个会话"))
            finally:
                store.close()

        self._run(job, "读取会话列表")

    def default_session_users(self):
        by_account = self.settings.get("default_sessions_by_account") or {}
        if self.account.get() in by_account:
            return set(by_account[self.account.get()])
        selected = set()
        for name in self.settings.get("default_sessions", []):
            matches = [row["username"] for row in self.sessions
                       if name in (row["name"], row["username"])]
            if len(matches) == 1:
                selected.add(matches[0])
        return selected

    def save_default_sessions(self):
        if not self.sessions or "other" in self._jobs:
            return
        users = [self.iid_to_user[i] for i in self.tree.selection() if i in self.iid_to_user]
        by_account = dict(self.settings.get("default_sessions_by_account") or {})
        by_account[self.account.get()] = users
        self.settings = save_settings({"default_sessions_by_account": by_account,
                                       "incremental": self._collect_settings()["incremental"]})
        self.status_text.set(f"已保存当前账号的默认选择（{len(users)} 个会话）")

    def fill_sessions(self, restore_defaults=False):
        selected = (self.default_session_users() if restore_defaults else
                    {self.iid_to_user[i] for i in self.tree.selection() if i in self.iid_to_user})
        self.tree.clear_rows()
        self.iid_to_user = {}
        for i, r in enumerate(self.sessions):
            cnt = self.session_counts.get(r["username"], r["count"])
            iid = f"i{i}"
            self.iid_to_user[iid] = r["username"]
            self.tree.insert("", "end", iid=iid,
                             values=(r["name"], r["kind"], "…" if cnt == -1 else cnt, r["last"]))
        self.tree.filter_rows(self.search_text.get(), self.iid_to_user)
        self.tree.selection_set([iid for iid in self.tree.get_children()
                                 if self.iid_to_user[iid] in selected])

    def select_all(self, on):
        try:
            self.tree.selection_set(self.tree.get_children() if on else ())
        except Exception:
            pass

    def cancel_export(self, kind="chat"):
        if kind not in self._jobs:
            return
        self.cancel_flags[kind].set()
        self._update_job_buttons()
        self.queue.put((kind + "_progress", 0, 0, "正在保存已完成的部分…", "取消中"))

    def _save_settings(self):
        data = self._collect_settings()
        self.settings = save_settings(data) or dict(self.settings, **data)

    def start_export(self):
        if "chat" in self._jobs or "other" in self._jobs:
            return
        self._save_settings()
        data_root = self.data_root.get().strip()
        out = self.out_dir.get().strip()
        if not wxcore.has_db_key():
            messagebox.showwarning("缺数据库 key",
                                   "还没有数据库密钥。请确认已登录电脑版微信，"
                                   "程序会在登录后自动从内存获取；也可以到「设置」页"
                                   "导入 key.txt 或填写密钥。")
            return
        if not out:
            messagebox.showwarning("缺少输出目录", "请先选一个输出目录")
            return
        selected = [self.iid_to_user[i] for i in self.tree.selection() if i in self.iid_to_user]
        defaults = (self.settings.get("default_sessions_by_account") or {}).get(
            self.account.get(), self.settings.get("default_sessions"))
        if not selected and defaults and not messagebox.askyesno(
                "导出全部会话？", "当前未选中会话。要导出此账号的全部聊天记录吗？"):
            return
        try:
            since = wxexport.parse_date(self.since.get())
            until = wxexport.parse_date(self.until.get(), end=True)
        except ValueError as exc:
            messagebox.showwarning("日期格式不对", str(exc))
            return
        if since and until and since > until:
            messagebox.showwarning("日期不对", "起始日期晚于结束日期")
            return
        voice = self.voice_mode.get()
        if voice == "不导出":
            voice = "none"
        if voice == "mp3" and not wxcore.find_ffmpeg():
            voice = "wav"
            self.logger.warn("没找到 ffmpeg，语音改用 WAV 格式")
        if not selected:
            if not messagebox.askyesno(
                    "导出全部会话",
                    f"没有选择会话，将导出全部 {len(self.sessions)} 个会话。继续吗？"):
                return
            selected = None

        self._log_to(self.log_export, "")
        self.logger.info("=" * 60)
        self.logger.info(f"开始导出 → {out}")
        # 后台线程不要读 Tk 变量，全部在主线程取快照
        account = self.account.get().strip()
        transcript = self.transcript.get()
        incremental = self.incremental.get()
        overwrite = self.overwrite.get()
        if overwrite and (since is None or until is None):
            messagebox.showwarning("覆盖导出", "请填写起始日期和结束日期，范围内的旧记录会保留。")
            return
        include_system = self.include_system.get()
        export_images = self.images.get()
        export_videos = self.videos.get()
        export_files = self.files.get()
        export_avatars = self.avatars.get()
        export_emojis = self.emojis.get()
        export_format = format_value(self.export_format.get())
        sns_export = self.sns.get()
        cancel = self.cancel_flags["chat"]
        emoji_html = self.html_emoji.get()
        open_after = self.open_after.get()

        def job():
            store = wxcore.Store(data_root, account=account or None, logger=self.logger)
            try:
                opt = wxexport.ExportOptions(
                    out_dir=out, since=since, until=until,
                    voice=voice, transcript=transcript,
                    include_system=include_system, selected=selected, incremental=incremental, overwrite=overwrite,
                    archive_chooser=lambda folders: self._choose_archive(folders, cancel),
                    images=export_images, videos=export_videos,
                    files=export_files, avatars=export_avatars,
                    emojis=export_emojis,
                    format=export_format,
                    emoji_html=emoji_html,
                    sns=False,  # 朋友圈由独立后台任务处理，只运行一次。
                )
                ex = wxexport.Exporter(
                    store, opt, logger=self.logger,
                    progress=lambda *values: self.queue.put(("chat_progress", *values)),
                    cancel_event=cancel,
                    file_progress=lambda *values: self.queue.put(("chat_progress", *values)))
                stats = ex.run()
                txt = (f"会话 {stats['sessions']} 个\n消息 {stats['messages']} 条\n"
                       f"语音 {stats['voices']} 个（失败 {stats['voice_fail']}）\n"
                       f"图片 {stats['images']} 张（wxgf 转码 {stats.get('wxgf', 0)}，"
                       f"跳过 {stats['image_fail']}）\n"
                       f"视频 {stats['videos']} 个 · 表情 {stats.get('emojis', 0)} 个 · "
                       f"头像 {stats['avatars']} 个\n"
                       f"语音转文字 {stats['transcripts']} 条\n"
                       f"网页数据文件 {stats.get('day_files', 0)} 个\n"
                       f"撤回 {stats['revoked']} 条（恢复原文 {stats['revoked_recovered']}）\n\n"
                       f"输出目录：{out}\n\n"
                       "每个会话一个文件夹，打开里面的 index.html 就是聊天界面。\n"
                       "（默认连贯模式：滚动加载全部日期，日期/时间跳转在顶部）")
                if stats["image_locked"]:
                    txt += ("\n\n注意：有图片因为缺「图片密钥」没解开。\n"
                            "在「图片密钥」中输入已知密钥，保存后重新导出。")
                title = "导出已取消" if cancel.is_set() else "导出完成"
                self.queue.put(("msgbox", title, txt))
                if open_after:
                    try:
                        os.startfile(out)
                    except Exception:
                        pass
            finally:
                store.close()

        if self._run(job, "导出聊天记录", kind="chat") and sns_export:
            self.start_sns_export((since, until) if overwrite else None)

    def _choose_archive(self, folders, cancel):
        result, ready = [], threading.Event()
        self.queue.put(("choose_archive", folders, result, ready))
        while not ready.wait(0.2):
            if cancel.is_set():
                return None
        return result[0] if result else None

    def start_sns_export(self, overwrite_range=None):
        """导出朋友圈。"""
        if "sns" in self._jobs or "other" in self._jobs:
            return
        cancel = self.cancel_flags["sns"]
        self._save_settings()
        data_root = self.data_root.get().strip()
        if not wxcore.has_db_key():
            messagebox.showwarning("缺数据库 key",
                                   "还没有数据库密钥。请确认已登录电脑版微信，"
                                   "程序会在登录后自动从内存获取；也可以到「设置」页"
                                   "导入 key.txt 或填写密钥。")
            return
        if not data_root:
            messagebox.showwarning("缺少数据目录", "请先选择微信数据目录（xwechat_files）")
            return
        base = (self.out_dir.get().strip() or os.path.expanduser("~"))
        limit = 0
        try:
            limit = int(self.sns_limit.get() or 0)
        except ValueError:
            limit = 0
        since = until = None
        try:
            if overwrite_range:
                since, until = overwrite_range
            elif self.sns_since.get().strip():
                since = wxexport.parse_date(self.sns_since.get().strip())
            if not overwrite_range and self.sns_until.get().strip():
                until = wxexport.parse_date(self.sns_until.get().strip(), end=True)
        except ValueError as exc:
            messagebox.showwarning("日期格式不对", str(exc))
            return
        if since and until and since > until:
            messagebox.showwarning("日期不对", "起始日期晚于结束日期")
            return
        account = self.account.get().strip()
        sns_images = self.sns_images.get()
        sns_incremental = self.sns_incremental.get()
        overwrite = self.sns_overwrite.get() or overwrite_range is not None
        if overwrite and (since is None or until is None):
            messagebox.showwarning("覆盖导出", "请填写起始日期和结束日期，范围内的旧记录会保留。")
            return
        sns_deleted = self.sns_deleted.get()
        jark = self.jarkviewer.get().strip()
        sns_dl_images = self.sns_dl_images.get()
        sns_dl_videos = self.sns_dl_videos.get()
        sns_dl_mode = "ask" if self.sns_dl_mode.get() == "人工确认" else "all"

        def job():
            store = wxcore.Store(data_root, account=account or None,
                                 logger=self.sns_logger)
            try:
                self.queue.put(("status", "正在导出朋友圈…"))
                stats = wxsns.export_dated_moments(
                    store, base, logger=self.sns_logger,
                    progress=lambda *values: self.queue.put(("sns_progress", *values)),
                    since=since, until=until, limit=limit,
                    with_images=sns_images,
                    with_videos=sns_images,
                    include_deleted=sns_deleted, incremental=sns_incremental, overwrite=overwrite,
                    archive_chooser=lambda folders: self._choose_archive(folders, cancel),
                    jarkviewer=jark,
                    cancel_event=cancel,
                    file_progress=lambda *values: self.queue.put(("sns_progress", *values)),
                    download_images=sns_dl_images,
                    download_videos=sns_dl_videos,
                    download_mode=sns_dl_mode,
                    confirm_cb=self._make_sns_confirm(self.sns_logger))
                txt = (f"朋友圈 {stats.get('moments', 0)} 条\n"
                       f"图片 {stats.get('images', 0)} 张（本机没有 {stats.get('image_fail', 0)}）\n"
                       f"视频 {stats.get('videos', 0)} 个（本机没有 {stats.get('video_fail', 0)}）"
                       f" · 实况 {stats.get('live', 0)} 个"
                       f"（JarkViewer 可播放的动图 {stats.get('live_motion', 0)} 张）\n"
                       f"点赞 {stats.get('likes', 0)} · 评论 {stats.get('comments', 0)}\n"
                       f"其中删除留存 {stats.get('deleted', 0)} 条\n"
                       + (f"临时下载 {stats.get('downloaded', 0)} 个（失败 "
                          f"{stats.get('download_fail', 0)}）\n"
                          if stats.get("downloaded") or stats.get("download_fail") else "")
                       )
                out = stats.get("output")
                if out:
                    txt += (f"\n输出：{out}\n\n"
                            "打开里面的 index.html 就能看；实况图用 JarkViewer 打开\n"
                            "media\\images\\*_live.jpg（静态图 + 实况视频合成的 Motion Photo）。")
                else:
                    txt += "\n没有生成新的导出目录。"
                if cancel.is_set():
                    txt = "已取消。\n\n" + txt
                    self.queue.put(("msgbox", "朋友圈导出已取消", txt))
                else:
                    self.queue.put(("msgbox", "朋友圈导出完成", txt))
                if out:
                    try:
                        os.startfile(out)
                    except OSError:
                        pass
            finally:
                store.close()

        self._run(job, "导出朋友圈", logger=self.sns_logger, kind="sns")

    # ------------------------------------------------------------------ #
    # 朋友圈：本机没有的媒体 → 人工确认对话框
    # ------------------------------------------------------------------ #
    def _make_sns_confirm(self, logger=None):
        """返回给 wxsns 的 confirm_cb：在导出线程里被调用，切到界面线程弹窗。"""
        cancel = self.cancel_flags["sns"]
        def confirm(moment, items):
            if cancel.is_set():
                return None
            result = {}
            ev = threading.Event()
            self.queue.put(("sns_confirm", moment, items, result, ev))
            deadline = time.monotonic() + 1800
            while not ev.wait(timeout=0.2):
                if cancel.is_set():
                    return None
                if time.monotonic() >= deadline:
                    break
            if not ev.is_set():
                try:
                    (logger or self.sns_logger).warn("朋友圈人工确认超时，跳过下载")
                except Exception:
                    pass
                return None
            return result.get("chosen")
        return confirm

    def _sns_confirm_dialog(self, moment, items, result, ev):
        """把「含这张图/视频的那条朋友圈」预览出来，人工勾选要下载的。"""
        try:
            win = tk.Toplevel(self.root)
            win.title("预览这条朋友圈 · 选择要临时下载的原图 / 原视频")
            win.transient(self.root)
            win.configure(bg=BG)
            try:
                screen_h = int(self.root.winfo_screenheight())
            except Exception:
                screen_h = 800
            win.geometry(f"760x{max(420, min(680, screen_h - 120))}")
            win.minsize(560, 360)
            win.resizable(True, True)
            try:
                win.grab_set()
            except Exception:
                pass

            head = ttk.Frame(win, padding=(14, 12, 14, 6))
            head.pack(fill="x")
            who = (moment.get("display") or moment.get("nickname")
                   or moment.get("username") or "")
            when = wxsns._fmt_time(moment.get("create_time"), True)
            ttk.Label(head, text=f"{who} · {when}", style="Head.TLabel").pack(anchor="w")
            media_items = moment.get("media") or []
            live_total = sum(1 for m in media_items if m.get("live"))
            counts = {}
            for it in items:
                counts[it.get("kind") or "image"] = counts.get(it.get("kind") or "image", 0) + 1
            pieces = []
            if counts.get("image"):
                pieces.append(f"原图 {counts['image']} 张")
            if counts.get("live"):
                pieces.append(f"实况视频 {counts['live']} 段")
            if counts.get("video"):
                pieces.append(f"视频 {counts['video']} 个")
            detail = " + ".join(pieces) or "0 个"
            summary = (f"这条朋友圈共 {len(media_items)} 个媒体"
                       + (f"（其中 {live_total} 个是实况）" if live_total else "")
                       + f"；本机缺少 {len(items)} 个文件：{detail}。\n"
                       "勾选后才会去微信 CDN 临时下载；不勾选就保持「本机没有」。")
            ttk.Label(head, text=summary, style="Dim.TLabel", wraplength=680,
                      justify="left").pack(anchor="w", pady=(4, 0))

            text = tk.Text(win, height=4, bg=PANEL2, fg=FG, relief="flat", wrap="word",
                           padx=12, pady=8, font=("Microsoft YaHei UI", 9))
            text.pack(fill="x", padx=14)
            body = (moment.get("text") or "").strip()
            text.insert("1.0", body or "（这条朋友圈没有文字）")
            text.configure(state="disabled")

            listwrap = ttk.LabelFrame(win, text=f"本机没有的内容（共 {len(items)} 个，可滚动）",
                                      padding=(10, 6))
            listwrap.pack(fill="both", expand=True, padx=14, pady=(10, 6))
            # 列表放进带滚动条的 Canvas：条目多时（例如一条朋友圈缺 14 个媒体）
            # 只在这个固定高度的区域里滚动，不需要把窗口拉高，也永远不会把下面的
            # 按钮挤出屏幕。
            canvas = tk.Canvas(listwrap, bg=BG, highlightthickness=0, borderwidth=0,
                               height=min(330, max(110, 30 * max(1, len(items)))))
            vsb = ttk.Scrollbar(listwrap, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=vsb.set)
            vsb.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            inner = ttk.Frame(canvas)
            inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
            inner.bind("<Configure>",
                       lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>",
                        lambda e: canvas.itemconfigure(inner_id, width=e.width))

            def _wheel(event):
                try:
                    delta = int(-1 * (event.delta / 120)) if event.delta else 0
                except Exception:
                    delta = 0
                if delta:
                    canvas.yview_scroll(delta, "units")
                return "break"

            scrollables = [canvas, inner]
            vars_ = []
            for i, it in enumerate(items):
                kind = it.get("kind") or "image"
                label = "原图" if kind == "image" else ("实况视频" if kind == "live" else "视频")
                if it.get("comment"):
                    label = "评论图片"
                idx = it.get("idx")
                try:
                    idx_txt = f" {int(idx) + 1}/{len(media_items)}" if idx is not None else ""
                except (TypeError, ValueError):
                    idx_txt = ""
                w, h = it.get("w") or 0, it.get("h") or 0
                size = self._human_size(it.get("total") or 0)
                dur = it.get("dur") or 0
                extra = (f"{w}×{h} · {size}" if w and h else (size or ""))
                if dur:
                    extra = (extra + f" · {dur / 1000.0:.1f}s").strip(" ·")
                var = tk.BooleanVar(value=True)
                vars_.append(var)
                cb = ttk.Checkbutton(inner, text=f"{label}{idx_txt}：{extra}", variable=var)
                cb.pack(anchor="w", pady=1, padx=2)
                scrollables.append(cb)
            for widget in scrollables:
                try:
                    widget.bind("<MouseWheel>", _wheel, add="+")
                except Exception:
                    pass

            btns = ttk.Frame(win, padding=(14, 6, 14, 12))
            # side=bottom + before=listwrap：先给按钮区留好位置，
            # 媒体列表再长也只会收缩自己的可滚动区域，不会把按钮挤出窗口。
            btns.pack(side="bottom", fill="x", before=listwrap)

            def finish(chosen):
                result["chosen"] = chosen
                ev.set()
                try:
                    win.destroy()
                except Exception:
                    pass

            def all_on():
                for v in vars_:
                    v.set(True)

            def all_off():
                for v in vars_:
                    v.set(False)

            ttk.Button(btns, text="全部勾选", command=all_on).pack(side="left")
            ttk.Button(btns, text="全部取消", command=all_off).pack(side="left", padx=6)
            def cancel():
                self.cancel_export("sns")
                finish(None)
            ttk.Button(btns, text="取消导出", command=cancel).pack(side="left")
            ttk.Button(btns, text="跳过（不下载这条）", command=lambda: finish(None)).pack(
                side="right")
            ttk.Button(btns, text="下载勾选的", style="Accent.TButton",
                       command=lambda: finish({i for i, v in enumerate(vars_) if v.get()})
                       ).pack(side="right", padx=6)

            # 直接关窗口 = 跳过这一条（不能让导出线程一直等）
            win.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        except Exception as exc:
            try:
                self.sns_logger.warn(f"人工确认窗口创建失败：{exc}")
            except Exception:
                pass
            result["chosen"] = None
            ev.set()

    @staticmethod
    def _human_size(n):
        try:
            n = float(n)
        except (TypeError, ValueError):
            return ""
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
            n /= 1024
        return ""

    def open_sns_output(self):
        base = self.out_dir.get().strip() or os.path.expanduser("~")
        try:
            pages = []
            for name in os.listdir(base):
                if name == "朋友圈" or name.startswith("朋友圈_"):
                    page = os.path.join(base, name, "index.html")
                    if os.path.isfile(page):
                        pages.append((os.path.getmtime(page), os.path.dirname(page)))
            os.startfile(max(pages)[1] if pages else base)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))

    # ------------------------------------------------------------------ #
    # 防撤回
    # ------------------------------------------------------------------ #
    def _anti_store(self, data_root=None, account=None):
        return wxcore.Store(data_root or self.data_root.get().strip(),
                            account=(account if account is not None
                                     else self.account.get()) or None,
                            logger=self.anti_log)

    def _anti_target(self):
        """在主线程取一份快照，后台线程不要再读 Tk 变量。"""
        return self.data_root.get().strip(), self.account.get().strip()

    def refresh_anti(self):
        data_root, account = self._anti_target()

        def job():
            store = self._anti_store(data_root, account)
            try:
                self.queue.put(("anti_status",
                                antirevoke.install_status(store, logger=None)))
                try:
                    rows = antirevoke.read_cache(store, None) + wxsns.read_captured(store)
                    rows.sort(key=lambda r: r.get("captured_at") or "", reverse=True)
                    self.queue.put(("anti_cache", rows))
                except Exception:
                    self.queue.put(("anti_cache", []))
                try:
                    self.queue.put(("anti_alpha", antirevoke.read_alpha(store, None)))
                except Exception:
                    self.queue.put(("anti_alpha", []))
                try:
                    st = wxsns.status(store)
                    self.queue.put(("sns_anti_text", st))
                except Exception:
                    pass
            finally:
                store.close()
        self._run(job, "刷新防撤回状态")

    def _set_sns_anti_text(self, st):
        try:
            trig = len(st.get("triggers") or [])
            self.sns_anti_text.set(
                f"朋友圈防撤回：触发器 {trig}/2 个 · 已捕获 {st.get('cached', 0)} 条 · "
                f"微信已删除副本 {st.get('alpha', 0)} 条"
                + (f" · 错误 {st.get('error')}" if st.get("error") else ""))
        except Exception:
            pass

    def _refresh_sns_anti(self):
        data_root, account = self._anti_target()

        def job():
            store = self._anti_store(data_root, account)
            try:
                self.queue.put(("sns_anti_text", wxsns.status(store)))
            finally:
                store.close()
        self._run(job, "刷新朋友圈状态")

    def _fill_anti(self, rows):
        self.anti_status = rows
        missing = {r.get("username") or r.get("table") for r in rows
                   if str(r.get("table") or "").startswith("Msg_") and
                   r.get("status") in ("未安装", "不完整")}
        unread = sum(r.get("status") == "读取失败" and not r.get("table") for r in rows)
        summary = f"{len(missing)} 个聊天尚未完整安装防撤回"
        if unread:
            summary += f" · {unread} 个消息库读取失败"
        self.anti_missing.set(summary)
        self.anti_tree.clear_rows()
        for r in rows:
            try:
                self.anti_tree.insert("", "end", values=(
                    r.get("session") or r.get("username") or r.get("db") or "",
                    r.get("db") or "", r.get("table") or "",
                    r.get("triggers", 0), r.get("status") or "",
                    r.get("cached", 0), r.get("note") or ""))
            except Exception:
                pass

        self.anti_tree.filter_rows()

    def _fill_cache(self, rows):
        self.cache_tree.clear_rows()
        event_label = {
            "self_recall_pending": "自己撤回（待还原）",
            "self_recall_ready": "自己撤回（可还原）",
            "self_recall_restored": "自己撤回（已还原）",
            "delete_captured": "删除已备份",
            "recall_observed": "撤回已备份",
            "restored_other": "别人撤回（已还原）",
            "recall_blocked": "别人撤回（已拦下）",
        }
        for r in rows or []:
            try:
                self.cache_tree.insert("", "end", values=(
                    r.get("session") or r.get("table") or "",
                    r.get("time") or "", event_label.get(r.get("event"), r.get("event") or ""),
                    r.get("text") or "", r.get("captured_at") or ""))
            except Exception:
                pass
        self.cache_tree.filter_rows()
        try:
            self.cache_count.set("%d 条" % len(rows or []))
        except Exception:
            pass

    def _fill_alpha(self, rows):
        self.alpha_rows = rows or []
        try:
            self.alpha_btn.configure(text="已删除的副本（%d）…" % len(self.alpha_rows))
        except Exception:
            pass

    def open_alpha_dialog(self):
        """微信自己留下的“已删除副本”表格（能看原文）。"""
        rows = getattr(self, "alpha_rows", None)
        if rows is None:
            messagebox.showinfo("已删除的副本",
                                "正在后台读取微信的 alpha_message_recall_v1 / "
                                "alpha_moments_deleted_v1，请稍等再点一次。")
            self.refresh_anti()
            return
        win = tk.Toplevel(self.root)
        win.title("微信已删除的副本（alpha_message_recall_v1 / alpha_moments_deleted_v1）")
        win.configure(bg=BG)
        win.geometry("1040x600")
        win.transient(self.root)
        head = ttk.Frame(win, padding=(12, 10, 12, 4))
        head.pack(fill="x")
        ttk.Label(head, text="微信已删除的副本", style="Head.TLabel").pack(side="left")
        ttk.Label(head, text="这是微信自己在删除/撤回消息、删除朋友圈时留下的副本（不是本程序抓的），"
                            "能读出原文；只读，不会改动微信数据。",
                  style="Dim.TLabel").pack(side="left", padx=10)
        cols = ("source", "session", "sender", "time", "text", "captured", "db", "table")
        tree = SmartTree(win, cols, height=18)
        for c, t, w in (("source", "来源", 60), ("session", "会话 / 作者", 150),
                        ("sender", "发送者", 120), ("time", "时间", 140), ("text", "内容", 390),
                        ("captured", "捕获时间", 140), ("db", "数据库", 110),
                        ("table", "来源表", 150)):
            tree.heading(c, text=t)
            tree.column(c, width=w, anchor="w")
        ysb = ttk.Scrollbar(win, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.add_search(win)
        self._pack_status_tree(win, tree, ysb)
        for r in rows:
            tree.insert("", "end", values=tuple(r.get(c) or "" for c in cols))
        tree.action_label = "查看全文"
        tree.row_action = lambda: self._show_alpha_text(tree)

    def _show_alpha_text(self, tree):
        iid = tree.focus()
        if not iid:
            return
        win = tk.Toplevel(tree.winfo_toplevel())
        win.title("已删除的内容")
        text = tk.Text(win, wrap="word", width=88, height=18)
        text.pack(fill="both", expand=True)
        text.insert("1.0", str(tree.set(iid, "text")))
        text.configure(state="disabled")

    def _ensure_writable(self, store, log, paths=None):
        """尝试关闭微信，数据库仍被占用时交给管理员权限流程。"""
        if paths is None:
            paths = store.message_dbs()
        if not any(antirevoke.is_db_locked(path) for path in paths):
            return "ok"
        antirevoke.close_wechat(log)
        if not any(antirevoke.is_db_locked(path) for path in paths):
            return "ok"
        log.info("数据库仍被占用，将尝试使用管理员权限…")
        return "elevated"

    def save_tips(self):
        a, b = self.tip_self.get().strip(), self.tip_other.get().strip()
        if not a or not b:
            messagebox.showwarning("文案不能为空", "两条撤回提示都要填。")
            return
        save_settings({"anti_tip_self": a, "anti_tip_other": b})
        self.anti_log.ok(f"撤回提示已保存：自己 =「{a}」／对方 =「{b}」")
        self.anti_log.info("提示：要让新文案生效，需要再点一次「安装 / 修复触发器」。")

    def do_install(self):
        if not messagebox.askokcancel(
                "安装防撤回触发器",
                "安装会备份消息数据库，并尝试暂时退出微信。如果数据库仍被占用，"
                "会请求管理员权限。安装结束后会尝试重新打开原先运行的微信。\n\n"
                "触发器会保存在微信本地数据库里，关闭本工具后仍然生效。"
                "安装会设置开机巡检，以便在微信退出后为新建的消息库补装触发器。"):
            return
        self._save_settings()
        self._log_to(self.log_anti, "")
        log = self.anti_log
        log.info("=" * 60)
        log.info("开始安装防撤回触发器")
        data_root, account = self._anti_target()

        def progress(done, total, note):
            self.queue.put(("install_progress", done, total, note))

        def job():
            final = "安装未完成"
            success = installed = False
            try:
                was_running = bool(antirevoke.wechat_processes())
                state = ""
                store = self._anti_store(data_root, account)
                try:
                    progress(None, None, "正在检查数据库占用…")
                    state = self._ensure_writable(store, log)
                    if state == "elevated":
                        progress(None, None, "正在等待管理员授权…")
                        result = antirevoke.install_elevated(store, mode="block", make_backup=True,
                                                            restart=was_running, logger=log,
                                                            progress=progress)
                        installed = success = result["ok"]
                        if success:
                            notice = ("msgbox", "安装完成（管理员权限）", "触发器已安装，自测通过。")
                        else:
                            notice = ("error", "安装未完成",
                                      "请查看防撤回日志，完全退出微信后再点「安装 / 修复触发器」。")
                    else:
                        stats = antirevoke.install(store, mode="block", make_backup=True,
                                                   logger=log, progress=progress)
                        installed = not stats["errors"]
                        if installed:
                            progress(None, None, "正在数据库副本上自测…")
                            success = antirevoke.selftest(store, log)["ok"]
                            installed_text = (f"已为 {stats['tables']} 张消息表安装 "
                                              f"{stats['triggers']} 个触发器。")
                            if success:
                                notice = ("msgbox", "安装完成", installed_text + "\n自测通过。")
                            else:
                                final = "触发器已安装，自测未通过"
                                notice = ("error", final, installed_text + "\n请查看防撤回日志。")
                        else:
                            notice = ("error", "安装未完成", "\n".join(stats["errors"][:5]))
                    progress(None, None, "正在刷新安装状态…")
                    self.queue.put(("anti_status", antirevoke.install_status(store, logger=None)))
                    try:
                        self.queue.put(("sns_anti_text", wxsns.status(store)))
                    except Exception:
                        pass
                finally:
                    store.close()
                    if was_running and state != "elevated":
                        progress(None, None, "正在重新打开微信…")
                        antirevoke.restart_wechat(logger=log)
                if installed:
                    progress(None, None, "正在设置开机巡检…")
                    try:
                        if not antirevoke.autostart_installed("watch"):
                            antirevoke.install_autostart(log, kind="watch")
                        watch_enabled = antirevoke.autostart_installed("watch")
                        save_settings({"autostart": watch_enabled})
                        self.queue.put(("autostart_state",))
                        if not watch_enabled:
                            notice = (*notice[:2], notice[2] + "\n开机巡检设置失败，详情见日志。")
                    except Exception as exc:
                        log.warn(f"设置开机巡检失败：{exc}")
                if success:
                    final = "安装完成"
            finally:
                self.queue.put(("install_finished", final, final == "安装完成"))
            self.queue.put(notice)

        if self._run(job, "安装防撤回", logger=log):
            self._begin_install_progress()

    def do_install_sns(self):
        if not messagebox.askokcancel(
                "安装朋友圈防撤回",
                "给 SnsTimeLine 装删除/修改触发器：朋友圈被删除或改过之后，\n"
                "原文会留在我们的缓存里，导出时标记为「已删除 · 防撤回留存」。\n\n"
                "需要先退出微信（数据库独占），本界面会自动处理。继续吗？"):
            return
        log = self.anti_log
        self._log_to(self.log_anti, "")
        data_root, account = self._anti_target()

        def job():
            success = False
            try:
                was_running = bool(antirevoke.wechat_processes())
                state = ""
                store = self._anti_store(data_root, account)
                try:
                    sns_path = store.rel("sns", "sns.db")
                    state = self._ensure_writable(store, log, [sns_path] if os.path.isfile(sns_path) else [])
                    if state == "elevated":
                        notice = ("error", "数据库仍被占用",
                                  "请完全退出微信，再点一次「安装朋友圈防撤回」。")
                    else:
                        self.queue.put(("install_progress", 0, 1, "正在安装朋友圈触发器…"))
                        r = wxsns.install_triggers(store, log)
                        self.queue.put(("install_progress", 1, 1, "正在刷新安装状态…"))
                        self.queue.put(("anti_status", antirevoke.install_status(store, logger=None)))
                        self.queue.put(("sns_anti_text", wxsns.status(store)))
                        success = r["ok"]
                        if success:
                            notice = ("msgbox", "朋友圈防撤回已安装",
                                      f"已安装 {r['triggers']} 个触发器。\n"
                                      "以后朋友圈被删或被改，导出时会看到原文。")
                        else:
                            notice = ("error", "安装失败", r["error"])
                finally:
                    store.close()
                    if was_running and state != "elevated":
                        self.queue.put(("install_progress", None, None, "正在重新打开微信…"))
                        antirevoke.restart_wechat(logger=log)
            finally:
                self.queue.put(("install_finished",
                                "朋友圈防撤回已安装" if success else "朋友圈防撤回安装未完成",
                                success))
            self.queue.put(notice)

        if self._run(job, "安装朋友圈防撤回", logger=log):
            self._begin_install_progress()

    def do_selftest(self):
        log = self.anti_log
        data_root, account = self._anti_target()

        def job():
            store = self._anti_store(data_root, account)
            try:
                self.queue.put(("progress", 0, 1, "在副本上模拟撤回…", "自测"))
                r = antirevoke.selftest(store, log)
                if r["ok"]:
                    self.queue.put(("msgbox", "自测通过",
                                    "在数据库副本上模拟了这些情况：\n"
                                    "· 别人撤回（窗口内）→ 删除被拦下，原消息还在 + 写入我们的提示\n"
                                    "· 别人撤回（窗口外/登录同步）→ 删除先放行，微信提示到达时原文还原、提示在下面\n"
                                    "· 自己撤回 → 不拦（保留微信「重新编辑」）；提示行插入时当前界面不变，\n"
                                    "  下一次写库后才还原原文，提示在原文下面\n"
                                    "· 老消息的正常删除 → 照常删除，只备份\n\n"
                                    "说明触发器逻辑是好的。"))
                else:
                    self.queue.put(("error", "自测未通过", "请查看防撤回页日志里的失败步骤。"))
            finally:
                store.close()
        self._run(job, "自测")

    def do_repair(self):
        log = self.anti_log
        self._log_to(self.log_anti, "")
        data_root, account = self._anti_target()

        def job():
            store = self._anti_store(data_root, account)
            try:
                found = antirevoke.find_restorable(store, log)
                if not found:
                    self.queue.put(("msgbox", "没有需要回填的消息",
                                    "缓存里没有“仍是撤回状态 / 原消息缺失”的记录。\n"
                                    "（说明触发器拦得很干净，原消息都还在。）"))
                    return
                self.queue.put(("msgbox", "找到可回填记录",
                                f"有 {len(found)} 条消息需要恢复（库里还是撤回提示，或原消息已被删掉）。\n"
                                "点确定后会退出微信再写回数据库。"))
                state = self._ensure_writable(store, log)
                if state == "elevated":
                    r = antirevoke.repair_elevated(store, logger=log)
                    if r.get("ok"):
                        self.queue.put(("msgbox", "回填完成（管理员权限）",
                                        f"共处理 {len(found)} 条。重新打开对应会话即可看到原文。"))
                    else:
                        self.queue.put(("error", "回填未完成", "管理员权限执行失败，详情见日志。"))
                    return
                stats = antirevoke.repair(store, dry_run=False, logger=log)
                self.queue.put(("msgbox", "回填完成",
                                f"已恢复 {stats['restored']} 条消息。\n"
                                "重新打开对应会话即可看到原文。"))
            finally:
                store.close()
        self._run(job, "回填撤回消息")

    def do_export_cache(self):
        data_root, account = self._anti_target()
        out_dir = self.out_dir.get().strip()

        def job():
            store = self._anti_store(data_root, account)
            try:
                out = os.path.join(out_dir or os.path.expanduser("~"), "antirevoke")
                d, n = antirevoke.export_cache(store, out, self.anti_log)
                self.queue.put(("msgbox", "导出完成", f"共 {n} 条记录\n{d}"))
                try:
                    os.startfile(d)
                except Exception:
                    pass
            finally:
                store.close()
        self._run(job, "导出撤回记录")

    def do_uninstall(self):
        if not messagebox.askyesno(
                "卸载防撤回",
                "确定要删除所有防撤回触发器和缓存表吗？\n"
                "（已捕获的撤回记录会被一起删掉，建议先「导出撤回记录」）"):
            return
        log = self.anti_log
        data_root, account = self._anti_target()

        def job():
            store = self._anti_store(data_root, account)
            try:
                state = self._ensure_writable(store, log)
                if state == "elevated":
                    r = antirevoke.uninstall_elevated(store, logger=log)
                    if r.get("ok"):
                        self.queue.put(("anti_status", antirevoke.install_status(store, logger=None)))
                        self.queue.put(("msgbox", "卸载完成（管理员权限）", "触发器与缓存表已删除。"))
                    else:
                        self.queue.put(("error", "卸载未完成", "管理员权限执行失败，详情见日志。"))
                    return
                s = antirevoke.uninstall(store, log)
                self.queue.put(("anti_status", antirevoke.install_status(store, logger=None)))
                self.queue.put(("msgbox", "卸载完成", f"已删除 {s['dropped']} 个触发器。"))
            finally:
                store.close()
        self._run(job, "卸载防撤回")

    # ------------------------------------------------------------------ #
    def _refresh_autostart(self):
        watch_on, path = antirevoke.autostart_summary("watch")
        gui_on, _gpath = antirevoke.autostart_summary("gui")
        self.autostart.set(watch_on)
        self.autostart_gui.set(gui_on)
        self.autostart_text.set(
            f"守护 {'已启用' if watch_on else '未启用'} · 界面 {'已启用' if gui_on else '未启用'}")
        try:
            self.btn_autostart.configure(
                text="开机自启动守护：关闭" if watch_on else "开机自启动守护：安装")
        except Exception:
            pass

    def toggle_autostart(self):
        def job():
            if antirevoke.autostart_installed("watch"):
                antirevoke.remove_autostart(self.anti_log, kind="watch")
            else:
                antirevoke.install_autostart(self.anti_log, kind="watch")
            save_settings({"autostart": antirevoke.autostart_installed("watch")})
            self.queue.put(("autostart_state",))
        self._run(job, "开机自启动")

    # ------------------------------------------------------------------ #
    def open_output(self):
        out = self.out_dir.get().strip() or os.path.expanduser("~")
        try:
            os.makedirs(out, exist_ok=True)
            os.startfile(out)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))

    def open_logs(self):
        try:
            os.makedirs(wxcore.LOG_DIR, exist_ok=True)
            os.startfile(wxcore.LOG_DIR)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))


def main():
    wxcore._nostdout()
    try:
        wxcore.check_runtime()
    except Exception as exc:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("缺少依赖", str(exc))
        return 2
    try:
        root = tk.Tk()
        app = App(root)

        def close():
            app._key_watch_stop.set()
            for event in app.cancel_flags.values():
                event.set()
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", close)
        root.mainloop()
    except Exception:
        detail = traceback.format_exc()
        try:
            os.makedirs(wxcore.LOG_DIR, exist_ok=True)
            with open(os.path.join(wxcore.LOG_DIR, "gui_crash.log"), "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} =====\n{detail}")
        except Exception:
            pass
        try:
            messagebox.showerror("界面崩溃",
                                 "程序出错了，详细信息已写入 logs\\gui_crash.log\n\n" + detail[-1500:])
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

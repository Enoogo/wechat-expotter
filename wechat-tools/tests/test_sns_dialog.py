# -*- coding: utf-8 -*-
"""朋友圈「人工确认」对话框：能弹出来、勾选/取消/跳过都返回正确的选择。

只验证界面逻辑，不联网、不碰数据库。
"""
from __future__ import annotations

import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

import tkinter as tk                     # noqa: E402
from tkinter import ttk                  # noqa: E402

import wxcore                            # noqa: E402
import gui                               # noqa: E402

MOMENT = {"id": "1", "username": "wxid_demo", "display": "Alice",
          "create_time": 1700000000, "text": "Hello world"}
ITEMS = [
    {"kind": "image", "w": 1080, "h": 1440, "total": 123456, "dur": 0},
    {"kind": "video", "w": 720, "h": 1280, "total": 999999, "dur": 8000},
    {"kind": "live", "w": 0, "h": 0, "total": 0, "dur": 2500},
]


def find_dialog(root):
    for w in root.winfo_children():
        if isinstance(w, tk.Toplevel):
            return w
    return None


def find_button(win, text):
    found = []

    def walk(w):
        for child in w.winfo_children():
            if isinstance(child, ttk.Button) and child.cget("text") == text:
                found.append(child)
            walk(child)

    walk(win)
    return found[0] if found else None


def run_case(app, root, clicks, expected):
    result, ev = {}, threading.Event()
    app._sns_confirm_dialog(MOMENT, ITEMS, result, ev)
    root.update()
    win = find_dialog(root)
    assert win is not None, "对话框没弹出来"
    for text in clicks:
        btn = find_button(win, text)
        assert btn is not None, f"找不到按钮：{text}"
        btn.invoke()
        root.update()
    assert ev.is_set(), f"确认后事件没有 set：{clicks}"
    assert result.get("chosen") == expected, (result.get("chosen"), expected)
    try:
        win.destroy()
    except tk.TclError:
        pass
    root.update()


def main():
    root = tk.Tk()
    root.withdraw()
    try:
        app = object.__new__(gui.App)
        app.root = root
        app.sns_logger = wxcore.Logger("test_sns_dialog", echo=False)

        run_case(app, root, ["全部勾选", "下载勾选的"], {0, 1, 2})
        run_case(app, root, ["全部取消", "下载勾选的"], set())
        run_case(app, root, ["跳过（不下载这条）"], None)

        # 关窗口 = 跳过（回调要注册，否则导出线程会一直等）
        result, ev = {}, threading.Event()
        app._sns_confirm_dialog(MOMENT, ITEMS, result, ev)
        root.update()
        win = find_dialog(root)
        assert win is not None
        assert win.protocol("WM_DELETE_WINDOW"), "关窗回调没注册"
        find_button(win, "跳过（不下载这条）").invoke()
        root.update()
        assert ev.is_set() and result.get("chosen") is None, result
        try:
            win.destroy()
        except tk.TclError:
            pass
    finally:
        root.destroy()
    print("SNS DIALOG OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

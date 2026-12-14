# -*- coding: utf-8 -*-
"""GUI 冒烟测试：能建界面、队列泵不会因为奇怪的消息而死掉。"""
import os, sys, tkinter as tk
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import gui
from tkinter import messagebox

# 别弹窗、别真的去扫库
for name in ("showinfo", "showerror", "showwarning", "askyesno", "askokcancel"):
    setattr(messagebox, name, lambda *a, **k: True)
gui.antirevoke.backup_groups = lambda: []  # 启动测试只使用空备份列表
gui.App.refresh_sessions = lambda self: None
# 冒烟测试不要真的去扫描本机微信进程内存并写 key.txt
gui.App._start_key_watcher = lambda self: None

root = tk.Tk()
app = gui.App(root)
root.geometry("1000x700")
root.update_idletasks()

# 条数异步刷新不应覆盖用户手动改过的选择，顺序变化时按会话 ID 保留。
app.settings["default_sessions_by_account"] = {app.account.get(): ["id-b"]}
app.sessions = [dict(username=u, name="同名", kind="单聊", count=0, last="")
                for u in ("id-a", "id-b")]
app.fill_sessions(restore_defaults=True)
assert [app.iid_to_user[i] for i in app.tree.selection()] == ["id-b"]
app.tree.selection_set("i0")
app.sessions.reverse()
app.fill_sessions()
assert [app.iid_to_user[i] for i in app.tree.selection()] == ["id-a"]

# 1) 旧格式（一个 tuple 塞在 item[1]）—— 就是线上报 IndexError 的那种
app.queue.put(("progress", (5, 10, "旧格式-tuple")))
# 2) 新格式
app.queue.put(("progress", 7, 20, "新格式五元组", "导出会话"))
# 3) 参数不足
app.queue.put(("progress", 3))
app.queue.put(("progress",))
# 4) 未知类型 + 坏负载
app.queue.put(("weird_kind", object()))
app.queue.put(("log_export", "[test] 日志一行"))
app.queue.put(("status", "测试状态"))
app.queue.put(("counts", {}))
app.queue.put(("autostart_state",))
app.queue.put(("done",))

state = {}


def check():
    state["count"] = app.count_text.get()
    state["stage"] = app.stage_text.get()
    state["busy"] = app.busy
    state["pbar_h"] = app.pbar.winfo_height()
    state["nb_h"] = app.nb.winfo_height()
    state["tree_rows"] = len(app.tree.get_children())
    state["tabs"] = [app.nb.tab(i, "text").strip() for i in range(app.nb.index("end"))]
    # 泵还活着吗？再塞一条测试
    app.queue.put(("status", "第二次测试"))
    root.after(300, check2)


def check2():
    state["status2"] = app.status_text.get()
    root.destroy()


root.after(500, check)
root.mainloop()
print("count_text =", state.get("count"))
print("stage_text =", state.get("stage"))
print("busy       =", state.get("busy"))
print("pbar height=", state.get("pbar_h"), " notebook height =", state.get("nb_h"))
print("status2    =", state.get("status2"))
print("tabs       =", state.get("tabs"))
print("pump survived:", state.get("status2") == "第二次测试")
assert "朋友圈" in state.get("tabs", []), "GUI 应该有独立的朋友圈标签页"
assert "聊天记录" in state["tabs"]
assert state.get("status2") == "第二次测试", "队列泵停止工作了！"
assert (state.get("pbar_h") or 0) >= 10, f"进度条被挤没了: {state.get('pbar_h')}"
assert (state.get("nb_h") or 0) >= 200, f"Notebook 高度异常: {state.get('nb_h')}"
print("GUI SMOKE OK")

"""Integration checks for logical rows, activity indexing and HTML destinations."""
import json
from pathlib import Path
import sys
import tempfile
import time
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "AnalysisTool"))
import wechat_analysis as ui
import analysis_core as core


def run():
    with tempfile.TemporaryDirectory() as directory, patch.object(ui, "_HERE", directory):
        root = tk.Tk()
        app = ui.AnalysisApp(root, enable_drop=False)
        try:
            assert [app.nb.tab(t, "text") for t in app.nb.tabs()] == [
                "聊天记录", "朋友圈", "活跃", "设置"]
            cfg = Path(directory, "analysis_settings.json")
            app.jump_text.set(False)
            app._save_settings()
            assert json.loads(cfg.read_text())["open_text_html"] is False
            cfg.write_text('{"open_text_html": true}', encoding="utf-8")
            until = time.monotonic() + 2
            while not app.jump_text.get() and time.monotonic() < until:
                root.update()
                time.sleep(0.02)
            assert app.jump_text.get()
            ui._make_selftest_export(directory)
            app.add_paths([directory])
            until = time.monotonic() + 15
            while (app.busy or not app.active_people.shown) and time.monotonic() < until:
                root.update()
                time.sleep(0.02)
            assert app.messages and app.active_people.shown, app.status_var.get()
            assert sum(p["moments"] for p in app.active_people.shown) == 5
            app.nb.select(2)
            app.active_people.tree.selection_set("0")
            root.update()
            assert app.active_events.shown
            times = [r["ts"] for r in app.active_events.shown]
            assert times == sorted(times, reverse=True)

            tree = app.active_events.tree
            original = "多行内容" * 25 + "\n第二段"
            app.active_events.set_rows([dict(ts=1, kind="文本", source="test", detail=original)])
            root.update()
            x, y, _, h = tree.bbox("0", "detail")
            tree._toggle_row(SimpleNamespace(x=x+3, y=y+h//2))
            root.update()
            assert tree._owner and tree.set("0", "detail") == original
            assert tree.get_children() == ("0",)
            assert app.active_events.csv_rows()[0][-1] == original
            child = next(iter(tree._owner))
            x, y, _, h = tree.bbox(child, "detail")
            tree._toggle_row(SimpleNamespace(x=x+3, y=y+h//2))
            assert not tree._owner

            msg = next(m for m in app.messages if m.cat == "text")
            app.msg_table.set_rows([msg])
            app.msg_tree.selection_set("0")
            with patch.object(app, "_open_html") as opened:
                app.open_message()
                opened.assert_called_once_with(msg.page, msg.fragment)
                app.jump_text.set(False)
                app.open_message()
                assert opened.call_count == 1
            first = core.build_moments([dict(id="1", username="a", create_time=123,
                                             likes=[dict(username="b", time=10)])], "first")
            second = core.build_moments([dict(id="1", username="a", create_time=123,
                                              comments=[dict(username="b", time=20, content="hi")])], "second")
            merged = core.merge_moments([first, second])
            assert [e["target"][0] for e in merged["events"]] == ["first", "second"]
            _, friends = core.moment_relationships(merged)
            target = friends["u:a"][0]["target"]
            assert target == second["events"][0]["target"] and target[1].endswith("-c0")
        finally:
            app.on_close()
    print("ANALYSIS UI OK")


if __name__ == "__main__":
    run()

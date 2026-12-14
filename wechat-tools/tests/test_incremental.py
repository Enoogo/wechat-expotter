"""Exercise incremental exports against synthetic data without opening WeChat."""
import json
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from test_shards import FakeStore, TBL, make_shard
from test_sns import MOMENT_XML
import wxarchive
import wxexport
import wxsns


class IncrementalExportTest(unittest.TestCase):
    def test_duplicate_previews_keep_old_versions_and_comment(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "media/images").mkdir(parents=True)
            old = "media/images/100_0.jpg"
            current = "media/images/100_0_m200.jpg"
            motion = "media/images/100_0_live.jpg"
            for name in (old, current):
                (root / name).write_bytes(b"same image")
            def preview(path):
                return f'<img class="comment-photo" src="{path}" data-full="{path}" alt="归档保留的图片">'
            grid = f'<img class="cellimg" src="{current}">'
            comment = '<div class="meta"><img class="comment-photo" src="media/images/comment.jpg"></div>'
            orphan = preview("media/images/100_1.jpg")
            card = "<article>" + grid + preview(old) + preview(motion) + orphan + comment + "</article>"
            repaired = wxsns.reconcile_archive_previews(card, root)
            self.assertIn(grid, repaired)
            self.assertIn(comment, repaired)
            self.assertIn(orphan, repaired)
            self.assertNotIn(old, repaired)
            self.assertIn(f'<a href="{motion}">', repaired)
            (root / old).write_bytes(b"different older version")
            repaired = wxsns.reconcile_archive_previews(card, root)
            self.assertIn(f'<a href="{old}">', repaired)
            self.assertNotIn(preview(old), repaired)
            self.assertEqual(repaired, wxsns.reconcile_archive_previews(repaired, root))

    def test_media_collision_cancel_and_publish_rollback(self):
        with tempfile.TemporaryDirectory() as work:
            old = Path(work, "old")
            stage = Path(work, ".stage")
            for folder, payload in ((old, b"old photo"), (stage, b"new photo")):
                (folder / "media").mkdir(parents=True)
                (folder / "media/photo.jpg").write_bytes(payload)
                (folder / "session.json").write_bytes(payload)
            renamed = wxarchive.separate_media(old, stage)
            new_path = renamed["media/photo.jpg"]
            self.assertEqual((stage / new_path).read_bytes(), b"new photo")
            cancel = threading.Event()
            cancel.set()
            self.assertFalse(wxarchive.complete_stage(old, stage, cancel))
            self.assertTrue(wxarchive.complete_stage(old, stage))
            self.assertEqual((stage / "media/photo.jpg").read_bytes(), b"old photo")
            with self.assertRaises(RuntimeError):
                wxarchive.publish(stage, old, "session.json", -1, old)
            self.assertEqual((old / "session.json").read_bytes(), b"old photo")
            self.assertFalse((old / new_path).exists())

    def test_overwrite_chat_keeps_conflicts_and_only_reads_range(self):
        with tempfile.TemporaryDirectory() as work, patch("wxcore.Logger"):
            ts = wxexport.parse_date("2026-11-07")
            db = make_shard(":memory:", [(1, 11, ts - 1, "outside", 2),
                                        (2, 12, ts, "previous", 2), (3, 13, ts + 1, "old only", 2)])
            self.addCleanup(db.close)
            store = FakeStore({str(Path(work, "message_0.db")): db})
            store._sessions = [{"username": "wxid_target"}]
            resolver = Mock(stats=Counter(), files_written=0)
            resolver.avatar.return_value = ""
            with patch("wxmedia.MediaResolver", return_value=resolver):
                def run(**kw):
                    opts = wxexport.ExportOptions(work, sns=False, voice="none", **kw)
                    result = wxexport.Exporter(store, opts).run()
                    self.assertEqual(result["errors"], 0, store.log.error.call_args)
                run()
                _, folder = wxarchive.candidates(work, "session.json")[0]
                outside = folder / "days/20261106.js"
                saved = outside.read_bytes()
                db.execute(f'DELETE FROM "{TBL}" WHERE local_id=3')
                db.execute(f'UPDATE "{TBL}" SET message_content="changed"')
                for _ in range(2):
                    run(overwrite=True, since=ts, until=ts + 86399)
                    meta = wxarchive.read_json(folder / "session.json")
                    records = list(wxarchive.archive_records(folder, meta))
                    self.assertEqual(outside.read_bytes(), saved)
                    self.assertEqual(len(records), 3)
                    self.assertIn("old only", records[2]["h"])
                    self.assertIn("previous", records[1]["h"])
                    self.assertIn("changed", records[1]["h"])
                    self.assertEqual(len(records[1]["archive_versions"]), 1)
                self.assertIn("仅见于旧档", str(store.log.info.call_args_list))

    def test_comment_survives_later_updates(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work, "sns.db")
            store = Mock(master_key=b"", log=Mock())
            store.rel.return_value = str(path)
            store.display_name.side_effect = lambda user: user
            with sqlite3.connect(path) as setup:
                setup.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT)")
                setup.execute(wxsns.SNS_CACHE_DDL)
                setup.execute("INSERT INTO SnsTimeLine VALUES (1,'author',?)", (MOMENT_XML,))
            setup.close()
            with patch("antirevoke.rw_open", side_effect=lambda *args: sqlite3.connect(path)):
                self.assertTrue(wxsns.install_triggers(store)["ok"])
            db = sqlite3.connect(":memory:")
            try:
                with sqlite3.connect(path) as installed:
                    installed.backup(db)
                installed.close()
                store.db.return_value = db
                removed = MOMENT_XML.replace("<type>2</type>", "<type>1</type>").replace(
                    "<content>拍得真好看</content>", "")
                for xml in (removed, removed.replace("今天天气不错", "更新动态")):
                    db.execute("UPDATE SnsTimeLine SET content=?", (xml,))
                moment, = wxsns.SnsStore(store).moments()
                retained, = [c for c in moment["comments"] if c["content"] == "拍得真好看"]
                self.assertTrue(retained["deleted"])
                self.assertTrue(any("拍得真好看" in r["text"] for r in wxsns.read_captured(store)
                                    if r["event"] == "朋友圈评论留存"))
            finally:
                db.close()

    def test_chat(self):
        with tempfile.TemporaryDirectory() as work:
            path = str(Path(work, "message_0.db"))
            out = Path(work, "export")
            ts = wxexport.parse_date("2026-11-07")
            db = make_shard(":memory:", [(1, 11, ts - 86400, "archive", 2),
                                   (2, 12, ts + 60, "before", 2)])
            self.addCleanup(db.close)
            with patch("wxcore.Logger"):
                store = FakeStore({path: db})
            store._sessions = [{"username": "wxid_target"}]
            media = Mock(stats=Counter(), files_written=0)
            media.avatar.return_value = ""
            media.set_output_dir.side_effect = lambda dest: setattr(media, "out_dir", dest)
            with patch("wxmedia.MediaResolver", return_value=media):
                def run(fmt, incremental):
                    opt = wxexport.ExportOptions(out, format=fmt, sns=False, voice="none",
                                                 since=ts + 86400 if incremental else None,
                                                 incremental=incremental)
                    stats = wxexport.Exporter(store, opt).run()
                    self.assertEqual(stats["errors"], 0, store.log.error.call_args)
                run("continuous", False)
                folder, = [p for p in out.iterdir() if p.is_dir()]
                (folder / "kept.txt").write_text("keep")
                db.execute(f'DELETE FROM "{TBL}" WHERE local_id=1')
                db.execute(f'UPDATE "{TBL}" SET message_content=? WHERE local_id=2', ("updated",))
                for lid, offset in ((3, 0), (4, 86400)):
                    db.execute(f'INSERT INTO "{TBL}" (local_id,server_id,local_type,sort_seq,'
                               'real_sender_id,create_time,status,message_content) VALUES (?,?,1,?,2,?,2,?)',
                               (lid, lid + 10, ts + offset, ts + offset, "new"))
                db.commit()
                for fmt in ("single", "continuous", "continuous"):
                    run(fmt, True)
                    folder, = [p for p in out.iterdir() if p.is_dir()]
                    self.assertTrue(folder.name.endswith("_20261106-20261108"))
                    meta = wxarchive.read_json(folder / "session.json")
                    self.assertEqual(meta["entry"], folder.name + "/index.html")
                    records = list(wxarchive.archive_records(folder, meta))
                    self.assertEqual([r["sid"] for r in records], ["11", "13", "12", "14"])
                    self.assertIn("updated", records[2]["h"])
                    self.assertEqual(meta["folder"], folder.name)
                    self.assertEqual((folder / "kept.txt").read_text(), "keep")
            db.close()

    def test_moments(self):
        with tempfile.TemporaryDirectory() as work:
            store = Mock(wxid="account", log=Mock())
            store.display_name.side_effect = lambda user: user
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.execute("CREATE TABLE SnsTimeLine(tid INTEGER, user_name TEXT, content TEXT)")
            store.db.return_value = db
            ts = 1795003059
            for tid, stamp in ((1, ts - 86400), (2, ts)):
                db.execute("INSERT INTO SnsTimeLine VALUES (?, 'author', ?)",
                           (tid, MOMENT_XML.replace(str(ts), str(stamp))))
            media = Mock(files_written=0, _claim_log={}, stats=dict.fromkeys(
                ("images", "videos", "live", "image_fail", "video_fail", "fallback_dims",
                 "downloaded", "download_fail"), 0))
            media.avatar.return_value = ""
            media.export_moment.return_value = {"images": [{"src": "media/a.jpg"}]}
            with patch("wxsns.SnsMedia", return_value=media):
                def run(**options):
                    return wxsns.export_dated_moments(store, work, **options)
                folder = Path(run()["output"])
                db.execute("DELETE FROM SnsTimeLine WHERE tid=1")
                db.execute("UPDATE SnsTimeLine SET content=?", (MOMENT_XML.replace(
                    "<content>拍得真好看</content><b_deleted>0", "<content></content><b_deleted>1"),))
                db.execute("INSERT INTO SnsTimeLine VALUES (3,'author',?)",
                           (MOMENT_XML.replace(str(ts), str(ts + 86400)),))
                stats = run(incremental=True, since=ts + 86400)
                self.assertFalse(folder.exists())
                folder = Path(stats["output"])
                self.assertTrue(folder.name.endswith(stats["date_range"]))
                data = wxarchive.read_json(folder / "moments.json")
                self.assertEqual([m["tid"] for m in data["moments"]], [3, 2, 1])
                cm, = [c for c in data["moments"][1]["comments"] if c["comment_id"] == "7"]
                self.assertTrue(cm["deleted"])
                self.assertEqual(cm["content"], "拍得真好看")
                old_card = wxsns._archived_cards(folder, data["moments"])[1][1]
                self.assertIn("media/a.jpg", old_card)
                index = (folder / "sns_index.js").read_text("utf8")
                entry = json.loads(index.split(" = ", 1)[1].strip().removesuffix(";"))[1]
                self.assertIn("拍得真好看", entry["x"])
                self.assertNotIn("拍得真好看", entry["visible"])
                cancel = threading.Event()
                cancel.set()
                before = (folder / "moments.json").read_bytes()
                run(incremental=True, cancel_event=cancel)
                self.assertEqual((folder / "moments.json").read_bytes(), before)
                # Revisit the middle day, retaining the old post, attachments and interaction.
                first_day = folder / "days" / (wxsns.wxcore.day_key(ts - 86400) + ".js")
                outside = first_day.read_bytes()
                media.export_moment.return_value = {"images": [{"src": "media/new.jpg"}]}
                for _ in range(2):
                    run(overwrite=True, since=wxarchive.midnight(ts), until=wxarchive.midnight(ts) + 86399)
                    self.assertEqual(first_day.read_bytes(), outside)
                    merged = wxarchive.read_json(folder / "moments.json")["moments"]
                    self.assertEqual([m["tid"] for m in merged], [3, 2, 1])
                    card = (folder / "days" / (wxsns.wxcore.day_key(ts) + ".js")).read_text("utf8")
                    self.assertIn("media/a.jpg", card)
                    self.assertIn("media/new.jpg", card)
                    self.assertIn("拍得真好看", card)
                saved = (folder / "moments.json").read_bytes()
                run(overwrite=True, since=ts, until=ts, cancel_event=cancel)
                self.assertEqual((folder / "moments.json").read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()


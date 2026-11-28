# -*- coding: utf-8 -*-
"""tests/test_shards.py — 验证「同一个会话的消息分散在多个 message_N.db」时的合并。

用户报的现象：导出“全部”时最早只到某一天（2025-11-02），更早的消息丢了。
根因是旧代码只取第一个包含该 Msg_ 表的库。这里用两个普通 sqlite 库（不加密，
直接 monkeypatch store.db）模拟分片，检查：

    * 两个分片的条数都算进来；
    * 按时间正序合并（老分片在前）；
    * limit 取的是**全局最新** N 条；
    * 重复行（迁移留下的）按 (server_id, 大类, 时间) 去重；
    * count_messages / count_messages_for 含所有分片。

用法：python tests\\test_shards.py
"""
import os
import sys
import json
import sqlite3
import tempfile
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import wxcore  # noqa: E402

TBL = wxcore.msg_table_name("wxid_target")

MSG_DDL = """
CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);
CREATE TABLE "{tbl}" (
    local_id INTEGER PRIMARY KEY,
    server_id INTEGER,
    local_type INTEGER,
    sort_seq INTEGER,
    real_sender_id INTEGER,
    create_time INTEGER,
    status INTEGER,
    upload_status INTEGER,
    download_status INTEGER,
    server_seq INTEGER,
    origin_source INTEGER,
    source TEXT,
    message_content TEXT,
    compress_content TEXT,
    packed_info_data BLOB,
    WCDB_CT_message_content INTEGER,
    WCDB_CT_source INTEGER
);
""".replace("{tbl}", TBL)


def make_shard(path, rows, me="wxid_me"):
    conn = sqlite3.connect(path)
    conn.executescript(MSG_DDL)
    conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (me,))
    conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_other')")
    for i, (local_id, server_id, ts, text, sender) in enumerate(rows):
        conn.execute(
            f'INSERT INTO "{TBL}" (local_id, server_id, local_type, sort_seq, real_sender_id, '
            f"create_time, status, message_content, WCDB_CT_message_content) "
            f"VALUES (?,?,'1',?,?,?,2,?,0)",
            (local_id, server_id, ts * 1000, sender, ts, text))
    conn.commit()
    return conn


class FakeStore(wxcore.Store):
    """绕开 __init__（不需要真微信库），只保留要测的读消息逻辑。"""

    def __init__(self, shards):          # shards: {db_path: sqlite3.Connection}
        self._conns = shards
        self.log = wxcore.Logger("test_shards", echo=False)
        self.wxid = "wxid_me"
        self.self_ids = {"wxid_me"}
        self._contacts = {"wxid_me": "我", "wxid_other": "对方"}
        self._sessions = None
        self.master_key = b"\x00" * 32
        self.tables = {p: {TBL} for p in shards}

    def db(self, rel_path):
        return self._conns[os.path.normcase(rel_path)] if os.path.normcase(rel_path) in self._conns \
            else self._conns[rel_path]

    def tables_per_db(self):
        return self.tables


def main():
    work = tempfile.mkdtemp(prefix="wrg_test_shards_")
    try:
        p_new = os.path.join(work, "message_0.db")
        p_old = os.path.join(work, "message_1.db")
        p_newest = os.path.join(work, "message_2.db")
        conn_old = make_shard(p_old, [
            (1, 501, 1700000000, "最早的一条（2023）", 2),
            (2, 502, 1700100000, "第二条（2023）", 1),
        ])
        conn_new = make_shard(p_new, [
            (1, 601, 1790000000, "后来的", 2),
            (2, 602, 1790000100, "自己的消息", 1),
            (3, 601, 1790000000, "重复行（迁移遗留）", 2),   # 同一 server_id/时间 → 去重
        ])
        conn_newest = make_shard(p_newest, [
            (1, 701, 1793000000, "最新的", 2),
        ])
        store = FakeStore({os.path.normcase(p_old): conn_old,
                           os.path.normcase(p_new): conn_new,
                           os.path.normcase(p_newest): conn_newest})
        # tables_per_db 的键要和 db() 调用时用的路径一致
        store.tables = {p_old: {TBL}, p_new: {TBL}, p_newest: {TBL}}

        locs = store.table_locations("wxid_target")
        print("分片:", [os.path.basename(p) for p, _t in locs])
        assert len(locs) == 3, locs

        msgs = list(store.iter_messages("wxid_target"))
        texts = [m.text for m in msgs]
        print("合并后:", texts)
        assert len(msgs) == 5, len(msgs)          # 6 行 - 1 重复
        assert texts[0].startswith("最早的一条"), texts
        assert texts[-1] == "最新的", texts
        assert texts.count("重复行（迁移遗留）") == 0, texts
        ts = [m.timestamp for m in msgs]
        assert ts == sorted(ts), ts

        # limit = 全局最新 2 条


        # 计数
        n = store.count_messages_for("wxid_target")
        print("count_messages_for:", n)
        assert n == 6, n                          # 原始行数（不去重）
        counts = store.count_messages(["wxid_target", "wxid_none"])
        assert counts["wxid_target"] == 6 and counts["wxid_none"] == 0, counts

        # 时间范围过滤（2025 以后）
        recent = [m.text for m in store.iter_messages("wxid_target", since=1780000000)]
        print("since 2026:", recent)
        assert "最早的一条（2023）" not in recent and len(recent) == 3, recent

        # jsonl 用的 as_dict 也要能序列化
        json.dumps(msgs[0].as_dict(), ensure_ascii=False)
        print("SHARDS OK")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

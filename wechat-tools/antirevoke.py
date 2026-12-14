# -*- coding: utf-8 -*-
"""
antirevoke.py — 微信 4.1.x 防撤回（数据库触发器方案，无注入、不封号）

背景（2026-11 实测 微信 4.1.15.13）：
    * 旧版 WeFlow 的防撤回触发器只监听 AFTER DELETE，但 4.1.x 的撤回是
      **把原消息行原地 UPDATE 成 local_type=10000 的 revokemsg XML**，从不 DELETE，
      所以那套触发器永远不触发，缓存表一直是 0 条 —— 这就是"抓不到撤回"的原因。
    * 微信自己的 alpha_recall_replace_* 触发器也证实了"UPDATE 型撤回"这一机制。

本模块的做法：
    * BEFORE UPDATE（真实消息 → 系统消息）时，先把旧行整行存进 _wrg_anti_revoke_cache，
      再 RAISE(IGNORE) 取消这次 UPDATE ⇒ 原消息留在库里，微信界面重开该会话仍是原消息。
    * BEFORE INSERT 时，若插入的是"撤回提示"文本，同样拦下（兼容旧版 INSERT 型撤回）。
    * BEFORE DELETE 时（用户主动删除消息）只备份不拦截，方便导出时恢复。
    * 另外提供：状态检查 / 自测（在库副本上模拟撤回）/ 已撤回消息回填 / 记录导出 / 卸载。

所有操作都会写入 logs/antirevoke-YYYYMMDD.log，并在 GUI 里实时显示。
触发器及缓存表以普通 SQL 对象保存于微信数据库，由微信写库时触发。
"""
from __future__ import annotations

import os
import re
import sys
import csv
import json
import time
import shutil
import sqlite3
import datetime
import tempfile
import subprocess

import wxcore
from wxcore import (
    Store, Logger, open_db, derive_db_key, copy_db, msg_table_name,
    zdec, render_message, fmt_time, BACKUP_DIR,
)

CACHE_TABLE = "_wrg_anti_revoke_cache"
STATE_TABLE = "_wrg_anti_revoke_state"
TRIGGER_PREFIX = "wrg_ar_"
from app_version import APP_VERSION as VERSION

# 触发器名里的「种类」。顺序无所谓，只是给 status / 清理旧版本用。
TRIGGER_KINDS = (
    "block_delete", "capture_self", "capture_old",
    "block_update", "capture_update", "tip_insert",
    "tip_restore_other", "self_restore", "self_restore_update",
)

# 每张 Msg_ 表必须有的触发器（旧版本留下的会按这个补/删）
REQUIRE_BLOCK = frozenset(TRIGGER_KINDS)

# 默认的「撤回提示」文案。用户可在设置里改（config.json 的 anti_tip_self/anti_tip_other）。
DEFAULT_TIP_SELF = "You tried to recall the above message"
DEFAULT_TIP_OTHER = "The other party tried to recall the above message"
# 「多久以内的删除算撤回」。微信的撤回窗口只有几分钟，留足余量。
DEFAULT_BLOCK_RECENT = 900
# 「自己撤回」：等微信写提示行的窗口（秒）
DEFAULT_RESTORE_WINDOW = 600
# 「自己撤回」：延迟多久才允许还原（秒）。期间保持微信原生的“重新编辑”。
DEFAULT_SELF_DELAY = 10

CACHE_COLS = [
    "local_id", "server_id", "local_type", "sort_seq", "real_sender_id", "create_time",
    "status", "upload_status", "download_status", "server_seq", "origin_source", "source",
    "message_content", "compress_content", "packed_info_data",
    "WCDB_CT_message_content", "WCDB_CT_source",
]

# ready_*：自己撤回的「延迟还原」状态。ready_at=可以还原的最早时间，
# ready_local_id / ready_sort 是微信那条提示行（还原时把提示放到原文下面）。
CACHE_DDL = f"""
CREATE TABLE IF NOT EXISTS {CACHE_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tbl TEXT NOT NULL,
    local_id INTEGER,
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
    WCDB_CT_source INTEGER,
    event TEXT,
    captured_at INTEGER,
    extra TEXT,
    ready_at INTEGER,
    ready_local_id INTEGER,
    ready_sort INTEGER
);
CREATE INDEX IF NOT EXISTS idx_wrg_ar_tbl_local ON {CACHE_TABLE} (tbl, local_id);
CREATE INDEX IF NOT EXISTS idx_wrg_ar_tbl_svr ON {CACHE_TABLE} (tbl, server_id);
CREATE INDEX IF NOT EXISTS idx_wrg_ar_event ON {CACHE_TABLE} (tbl, event);
CREATE TABLE IF NOT EXISTS {STATE_TABLE} (key TEXT PRIMARY KEY, value TEXT);
"""


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _log(logger):
    return logger or Logger("antirevoke")


def rw_open(path, master, logger=None, timeout=20.0):
    """读写方式打开（安装触发器用）。WeChat 可能正在用这个库，SQLite 允许多进程。"""
    conn = wxcore.sqlcipher3.connect(path, timeout=timeout)
    cur = conn.cursor()
    dk = derive_db_key(master, path)
    cur.execute(f"PRAGMA key = \"x'{dk.hex()}'\"")
    cur.execute(f"PRAGMA cipher_page_size = {wxcore.CIPHER_PAGE_SIZE}")
    cur.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")
    cur.execute("PRAGMA busy_timeout = 20000")
    cur.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return conn


def migrate_cache(conn):
    """老版本的缓存表没有 ready_* 列，安装时补上。"""
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({CACHE_TABLE})")]
    except Exception:
        return
    for col in ("ready_at", "ready_local_id", "ready_sort"):
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE {CACHE_TABLE} ADD COLUMN {col} INTEGER")
            except Exception:
                pass


def list_msg_tables(conn):
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\' ORDER BY name"
    )]


def table_columns(conn, table):
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _trigger_insert_sql(tname, event, available_cols, extra=""):
    cols = ["tbl"] + [c for c in CACHE_COLS if c in available_cols] + ["event", "captured_at", "extra"]
    vals = [f"'{tname}'"] + [f"OLD.{c}" for c in CACHE_COLS if c in available_cols]
    vals += [f"'{event}'", "CAST(strftime('%s','now') AS INTEGER)", f"'{extra}'"]
    return (
        f"INSERT INTO {CACHE_TABLE} (" + ", ".join(cols) + ")\n  VALUES (" + ", ".join(vals) + ");\n"
    )


def _insert_new_values_sql(tname, event, available_cols, extra=""):
    """INSERT 触发器里用 NEW.*（保留给旧版兼容）"""
    cols = ["tbl"] + [c for c in CACHE_COLS if c in available_cols] + ["event", "captured_at", "extra"]
    vals = [f"'{tname}'"] + [f"NEW.{c}" for c in CACHE_COLS if c in available_cols]
    vals += [f"'{event}'", "CAST(strftime('%s','now') AS INTEGER)", f"'{extra}'"]
    return (
        f"INSERT INTO {CACHE_TABLE} (" + ", ".join(cols) + ")\n  VALUES (" + ", ".join(vals) + ");\n"
    )


def build_triggers(tname, available_cols, self_users=(), self_tip=DEFAULT_TIP_SELF,
                   other_tip=DEFAULT_TIP_OTHER, tip_style="plain", block_recent=DEFAULT_BLOCK_RECENT,
                   restore_window=DEFAULT_RESTORE_WINDOW, self_delay=DEFAULT_SELF_DELAY,
                   mode="block"):
    """生成某张 Msg_ 表的全部触发器（v5）。

    微信 4.1.x 撤回的处理链是 ``CoReplace → 删除原消息 → 插入一条 local_type=10000 的提示``。

    **别人撤回**
      * 最近窗口内：``block_delete`` 备份 + 写我们的提示 + 取消删除（原消息立刻还在）；
      * 窗口外 / 登录后从服务器同步回来的撤回：``capture_old`` 只备份，等微信插入提示行时
        ``tip_restore_other`` 按 server_id 把原文还原、并把提示换成我们的
        ⇒ 这就是“休眠/刚登录时别人撤回也能抓到”的关键。

    **自己撤回**（保住微信的「重新编辑」）
      * ``capture_self`` 只备份，删除照常；
      * 微信写提示行时**什么都不写**（Msg 表和缓存都不动）⇒ 当前界面完全不变，
        “重新编辑”不会被数据库变更通知顶掉；
      * ``self_restore`` 在之后的下一次写库事件（≥ self_delay 秒）才发现提示行并还原，
        把提示放到原文**下面**并换成我们的文案。
        如果一直没有任何写库事件，关闭微信后由 ``restore_pending()`` 补做。

    其它删除（删聊天记录 / 很早以前的消息）：只备份（``capture_old``），照常删除。
    ``block_update`` / ``capture_update`` 兼容少数版本「原地 UPDATE 成 10000」的撤回路径。
    """
    stmts = []
    now = "CAST(strftime('%s','now') AS INTEGER)"
    window = int(block_recent or 0)
    delay = max(0, int(self_delay or 0))
    rwindow = max(30, int(restore_window or DEFAULT_RESTORE_WINDOW))

    def esc(text):
        return str(text).replace("'", "''")

    names = ",".join("'" + esc(u) + "'" for u in (self_users or ())) or "''"
    self_sub = f"(SELECT rowid FROM Name2Id WHERE user_name IN ({names}))"
    is_self_old = f"COALESCE(OLD.real_sender_id,-1) IN {self_sub}"
    is_tip_old = "(COALESCE(OLD.local_type,0) & 4294967295) = 10000"
    is_tip_new = "(COALESCE(NEW.local_type,0) & 4294967295) = 10000"
    if window > 0:
        recent = (f"(COALESCE(OLD.create_time,0) > 0\n"
                  f"    AND ({now} - COALESCE(OLD.create_time,0)) <= {window}\n"
                  f"    AND ({now} - COALESCE(OLD.create_time,0)) >= -60)")
    else:
        recent = "(COALESCE(OLD.create_time,0) > 0)"

    cache_blocked = _trigger_insert_sql(tname, "recall_blocked", available_cols, "delete-revoke")
    cache_self = _trigger_insert_sql(tname, "self_recall_pending", available_cols, "self delete")
    cache_old = _trigger_insert_sql(tname, "delete_captured", available_cols, "before delete")
    cache_update = _trigger_insert_sql(tname, "recall_observed", available_cols, "update-revoke")

    # 提示行：跟微信一样，用纯文本 local_type=10000（微信会当系统小字显示）
    plain = (tip_style != "xml")

    def tip_text(text):
        if plain:
            return text
        return ('<sysmsg type="revokemsg"><revokemsg><content>%s</content>'
                '</revokemsg></sysmsg>' % text)

    tip_self = esc(tip_text(self_tip))
    tip_other = esc(tip_text(other_tip))
    tip_expr = f"CASE WHEN {is_self_old} THEN '{tip_self}' ELSE '{tip_other}' END"
    tip_insert_old = (
        f'INSERT INTO "{tname}" (server_id, local_type, sort_seq, real_sender_id, create_time, '
        f'status, message_content, WCDB_CT_message_content)\n'
        f'  SELECT COALESCE(OLD.server_id,0)+1, 10000, COALESCE(OLD.sort_seq,0)+1, '
        f'COALESCE(OLD.real_sender_id,0), {now}, 4,\n'
        f'         {tip_expr}, 0\n'
        f'  WHERE NOT EXISTS (SELECT 1 FROM "{tname}" WHERE local_type = 10000 '
        f'AND server_id = COALESCE(OLD.server_id,0)+1);\n'
    )

    # ---- 还原整行（别人撤回；提示行在 NEW 里）----
    restore_col_list = [c for c in CACHE_COLS if c in available_cols]
    restore_cols = ", ".join(f'"{c}"' for c in restore_col_list)
    select_other = []
    for c in restore_col_list:
        if c == "local_id":
            select_other.append(
                f'CASE WHEN EXISTS (SELECT 1 FROM "{tname}" AS x WHERE x.local_id = c.local_id)\n'
                f'       THEN (SELECT COALESCE(MAX(local_id),0)+1 FROM "{tname}")\n'
                f'       ELSE c.local_id END AS local_id')
        elif c == "server_id":
            select_other.append(
                "CASE WHEN COALESCE(c.server_id,0) <> 0 THEN c.server_id "
                "ELSE COALESCE(NEW.server_id,0) END AS server_id")
        elif c == "sort_seq":
            # 提示行的 sort_seq 常常等于原文（同一秒），甚至 local_id 更小；
            # 把原文放进「提示行前 1ms」，刷新后提示就在原文下面。
            select_other.append(
                "CASE WHEN COALESCE(NEW.sort_seq,0) > 0\n"
                "          AND COALESCE(c.sort_seq,0) >= COALESCE(NEW.sort_seq,0)\n"
                "     THEN COALESCE(NEW.sort_seq,0) - 1\n"
                "     ELSE c.sort_seq END AS sort_seq")
        else:
            select_other.append(f'c."{c}"')
    select_self = []
    for c in restore_col_list:
        if c == "local_id":
            select_self.append(
                f'CASE WHEN EXISTS (SELECT 1 FROM "{tname}" AS x WHERE x.local_id = c.local_id)\n'
                f'       THEN (SELECT COALESCE(MAX(local_id),0)+1 FROM "{tname}")\n'
                f'       ELSE c.local_id END AS local_id')
        elif c == "sort_seq":
            select_self.append(
                "CASE WHEN COALESCE(c.ready_sort,0) > 0\n"
                "          AND COALESCE(c.sort_seq,0) >= COALESCE(c.ready_sort,0)\n"
                "     THEN COALESCE(c.ready_sort,0) - 1\n"
                "     ELSE c.sort_seq END AS sort_seq")
        else:
            select_self.append(f'c."{c}"')

    # 匹配：优先 server_id（提示行会复制原文的 server_id），退回归 local_id
    match_other = (
        f"((COALESCE(NEW.server_id,0) <> 0 AND c.server_id = NEW.server_id)\n"
        f"     OR (COALESCE(NEW.server_id,0) = 0 AND COALESCE(NEW.local_id,0) <> 0\n"
        f"         AND c.local_id = NEW.local_id))")
    match_other_not_self = (f"COALESCE(c.real_sender_id,-1) NOT IN {self_sub}")
    pick_other = (
        f"SELECT c.id FROM {CACHE_TABLE} AS c WHERE c.tbl = '{esc(tname)}' "
        f"AND c.event = 'delete_captured'\n"
        f"    AND {match_other} AND {match_other_not_self} ORDER BY c.id DESC LIMIT 1")
    restore_other = (
        f"UPDATE {CACHE_TABLE} SET event = 'restoring_other'\n"
        f"  WHERE id = ({pick_other});\n"
        f'INSERT OR IGNORE INTO "{tname}" ({restore_cols})\n'
        f"  SELECT " + ", ".join(select_other) + "\n"
        f"  FROM {CACHE_TABLE} AS c\n"
        f"  WHERE c.id = (SELECT id FROM {CACHE_TABLE}\n"
        f"    WHERE tbl = '{esc(tname)}' AND event = 'restoring_other' ORDER BY id DESC LIMIT 1);\n"
        f'UPDATE "{tname}" SET message_content = \'{tip_other}\', WCDB_CT_message_content = 0\n'
        f"  WHERE local_id = NEW.local_id;\n"
        f"UPDATE {CACHE_TABLE} SET event = 'restored_other', extra = 'restored on recall tip'\n"
        f"  WHERE id = (SELECT id FROM {CACHE_TABLE}\n"
        f"    WHERE tbl = '{esc(tname)}' AND event = 'restoring_other' ORDER BY id DESC LIMIT 1);\n"
    )

    # ---- 自己撤回：**提示行到达时什么都不写**；下一次写库时才发现提示行 → 还原 ----
    # 这样微信插入提示行的那一瞬间，Msg_* 表和我们的缓存都完全不动，
    # 当前聊天界面（以及「重新编辑」）不会被数据库变更通知顶掉。
    def _tip_match(c_alias="c", t_alias="t"):
        return (f"((COALESCE({c_alias}.server_id,0) <> 0 AND {t_alias}.server_id = {c_alias}.server_id)\n"
                f"      OR (COALESCE({c_alias}.server_id,0) = 0 AND COALESCE({c_alias}.local_id,0) <> 0\n"
                f"          AND {t_alias}.local_id = {c_alias}.local_id))")

    pending_with_tip = (
        f"EXISTS (SELECT 1 FROM {CACHE_TABLE} AS c\n"
        f"    WHERE c.tbl = '{esc(tname)}' AND c.event = 'self_recall_pending'\n"
        f"      AND c.captured_at <= {now} - {delay}\n"
        f"      AND EXISTS (SELECT 1 FROM \"{tname}\" AS t\n"
        f"        WHERE (COALESCE(t.local_type,0) & 4294967295) = 10000\n"
        f"          AND {_tip_match('c', 't')}\n"
        f"          AND COALESCE(t.create_time,0) BETWEEN COALESCE(c.captured_at,0) - 60\n"
        f"              AND COALESCE(c.captured_at,0) + {rwindow}))")
    mark_self_ready = (
        f"UPDATE {CACHE_TABLE} SET event = 'self_recall_ready', ready_at = {now},\n"
        f"  ready_local_id = (SELECT t.local_id FROM \"{tname}\" AS t\n"
        f"    WHERE (COALESCE(t.local_type,0) & 4294967295) = 10000\n"
        f"      AND ((COALESCE({CACHE_TABLE}.server_id,0) <> 0\n"
        f"            AND t.server_id = {CACHE_TABLE}.server_id)\n"
        f"        OR (COALESCE({CACHE_TABLE}.server_id,0) = 0\n"
        f"            AND COALESCE({CACHE_TABLE}.local_id,0) <> 0\n"
        f"            AND t.local_id = {CACHE_TABLE}.local_id))\n"
        f"    ORDER BY t.local_id DESC LIMIT 1),\n"
        f"  ready_sort = (SELECT t.sort_seq FROM \"{tname}\" AS t\n"
        f"    WHERE (COALESCE(t.local_type,0) & 4294967295) = 10000\n"
        f"      AND ((COALESCE({CACHE_TABLE}.server_id,0) <> 0\n"
        f"            AND t.server_id = {CACHE_TABLE}.server_id)\n"
        f"        OR (COALESCE({CACHE_TABLE}.server_id,0) = 0\n"
        f"            AND COALESCE({CACHE_TABLE}.local_id,0) <> 0\n"
        f"            AND t.local_id = {CACHE_TABLE}.local_id))\n"
        f"    ORDER BY t.local_id DESC LIMIT 1),\n"
        f"  extra = 'waiting for next write'\n"
        f"  WHERE id = (SELECT c.id FROM {CACHE_TABLE} AS c\n"
        f"    WHERE c.tbl = '{esc(tname)}' AND c.event = 'self_recall_pending'\n"
        f"      AND c.captured_at <= {now} - {delay}\n"
        f"      AND EXISTS (SELECT 1 FROM \"{tname}\" AS t\n"
        f"        WHERE (COALESCE(t.local_type,0) & 4294967295) = 10000\n"
        f"          AND {_tip_match('c', 't')})\n"
        f"    ORDER BY c.id DESC LIMIT 1);\n"
    )

    # ---- 延迟还原（下一次非提示行的写库事件）----
    ready_exists = (
        f"EXISTS (SELECT 1 FROM {CACHE_TABLE} AS c\n"
        f"    WHERE c.tbl = '{esc(tname)}' AND c.event = 'self_recall_ready'\n"
        f"      AND COALESCE(c.ready_at,0) <= {now} - {delay})")
    pick_ready = (
        f"SELECT id FROM {CACHE_TABLE} WHERE tbl = '{esc(tname)}' AND event = 'self_recall_ready'\n"
        f"    ORDER BY id DESC LIMIT 1")
    restore_self = (
        f"UPDATE {CACHE_TABLE} SET event = 'restoring_self'\n"
        f"  WHERE id = ({pick_ready});\n"
        f'INSERT OR IGNORE INTO "{tname}" ({restore_cols})\n'
        f"  SELECT " + ", ".join(select_self) + "\n"
        f"  FROM {CACHE_TABLE} AS c\n"
        f"  WHERE c.id = (SELECT id FROM {CACHE_TABLE}\n"
        f"    WHERE tbl = '{esc(tname)}' AND event = 'restoring_self' ORDER BY id DESC LIMIT 1);\n"
        f'UPDATE "{tname}" SET message_content = \'{tip_self}\', WCDB_CT_message_content = 0\n'
        f"  WHERE local_id = (SELECT ready_local_id FROM {CACHE_TABLE}\n"
        f"    WHERE tbl = '{esc(tname)}' AND event = 'restoring_self' ORDER BY id DESC LIMIT 1)\n"
        f"    AND (COALESCE(local_type,0) & 4294967295) = 10000;\n"
        f"UPDATE {CACHE_TABLE} SET event = 'self_recall_restored',\n"
        f"  extra = 'restored after refresh / next write'\n"
        f"  WHERE id = (SELECT id FROM {CACHE_TABLE}\n"
        f"    WHERE tbl = '{esc(tname)}' AND event = 'restoring_self' ORDER BY id DESC LIMIT 1);\n"
    )

    # 1) 别人撤回（最近窗口）：备份 + 自己写提示 + 取消删除
    stmts.append((f"{TRIGGER_PREFIX}block_delete_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}block_delete_{tname}"\n'
                  f'BEFORE DELETE ON "{tname}" FOR EACH ROW\n'
                  f"WHEN NOT ({is_tip_old}) AND {recent}\n"
                  f"  AND NOT ({is_self_old})\n"
                  f'BEGIN\n{cache_blocked}{tip_insert_old}  SELECT RAISE(IGNORE);\nEND;'))

    # 2) 自己撤回：只备份，删除照常（保住微信自带的「重新编辑」）
    stmts.append((f"{TRIGGER_PREFIX}capture_self_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}capture_self_{tname}"\n'
                  f'BEFORE DELETE ON "{tname}" FOR EACH ROW\n'
                  f"WHEN NOT ({is_tip_old}) AND {recent}\n"
                  f"  AND {is_self_old}\n"
                  f'BEGIN\n{cache_self}END;'))

    # 3) 其它删除（删聊天记录 / 很久以前的消息 / 登录同步时补删）：只备份
    stmts.append((f"{TRIGGER_PREFIX}capture_old_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}capture_old_{tname}"\n'
                  f'BEFORE DELETE ON "{tname}" FOR EACH ROW\n'
                  f"WHEN NOT ({is_tip_old}) AND NOT {recent}\n"
                  f'BEGIN\n{cache_old}END;'))

    # 4) 别人/同步撤回：微信插入提示行时，把原文还原到提示行上面
    stmts.append((f"{TRIGGER_PREFIX}tip_restore_other_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}tip_restore_other_{tname}"\n'
                  f'AFTER INSERT ON "{tname}" FOR EACH ROW\n'
                  f"WHEN {is_tip_new}\n"
                  f"  AND EXISTS (SELECT 1 FROM {CACHE_TABLE} AS c\n"
                  f"    WHERE c.tbl = '{esc(tname)}' AND c.event = 'delete_captured'\n"
                  f"      AND {match_other} AND {match_other_not_self})\n"
                  f'BEGIN\n{restore_other}END;'))

    # 5) 自己撤回：微信插入提示行时**什么都不做**（当前界面/「重新编辑」完全不被打扰）
    #    下一次写库（发送/收到消息/UPDATE）才检查提示行、延迟还原。

    # 6) 延迟还原：下一次写库（发送 / 收到新消息 / 任何非提示行的 INSERT/UPDATE）时才做
    stmts.append((f"{TRIGGER_PREFIX}self_restore_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}self_restore_{tname}"\n'
                  f'AFTER INSERT ON "{tname}" FOR EACH ROW\n'
                  f"WHEN NOT ({is_tip_new}) AND ({pending_with_tip} OR {ready_exists})\n"
                  f'BEGIN\n{mark_self_ready}{restore_self}END;'))
    stmts.append((f"{TRIGGER_PREFIX}self_restore_update_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}self_restore_update_{tname}"\n'
                  f'AFTER UPDATE ON "{tname}" FOR EACH ROW\n'
                  f"WHEN NOT ({is_tip_new}) AND ({pending_with_tip} OR {ready_exists})\n"
                  f'BEGIN\n{mark_self_ready}{restore_self}END;'))

    # 7) 微信自己那条 "recalled a message" 提示：我们写过提示了就拦掉，避免两条
    stmts.append((f"{TRIGGER_PREFIX}tip_insert_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}tip_insert_{tname}"\n'
                  f'BEFORE INSERT ON "{tname}" FOR EACH ROW\n'
                  f"WHEN COALESCE(NEW.local_type,0) = 10000\n"
                  f"  AND (instr(CAST(COALESCE(NEW.message_content,'') AS TEXT), 'revokemsg') > 0\n"
                  f"       OR instr(CAST(COALESCE(NEW.message_content,'') AS TEXT), '撤回') > 0\n"
                  f"       OR instr(CAST(COALESCE(NEW.message_content,'') AS TEXT), 'recalled') > 0\n"
                  f"       OR instr(CAST(COALESCE(NEW.message_content,'') AS TEXT), 'recall') > 0)\n"
                  f'BEGIN\n'
                  f'  SELECT RAISE(IGNORE) WHERE EXISTS (SELECT 1 FROM "{tname}"\n'
                  f'    WHERE local_type = 10000 AND server_id = COALESCE(NEW.server_id,0)+1);\n'
                  f'END;'))

    # 8) 兼容「原地 UPDATE 成 10000」的撤回方式（少数版本 / 路径）
    stmts.append((f"{TRIGGER_PREFIX}block_update_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}block_update_{tname}"\n'
                  f'BEFORE UPDATE ON "{tname}" FOR EACH ROW\n'
                  f'WHEN COALESCE(OLD.local_type,0) <> 10000 AND COALESCE(NEW.local_type,0) = 10000\n'
                  f'  AND NOT ({is_self_old})\n'
                  f'BEGIN\n{cache_blocked}{tip_insert_old}  SELECT RAISE(IGNORE);\nEND;'))
    stmts.append((f"{TRIGGER_PREFIX}capture_update_{tname}",
                  f'CREATE TRIGGER "{TRIGGER_PREFIX}capture_update_{tname}"\n'
                  f'BEFORE UPDATE ON "{tname}" FOR EACH ROW\n'
                  f'WHEN COALESCE(OLD.local_type,0) <> 10000 AND COALESCE(NEW.local_type,0) = 10000\n'
                  f"  AND {is_self_old}\n"
                  f'BEGIN\n{cache_update}END;'))
    return stmts


# --------------------------------------------------------------------------- #
# 微信进程控制（安装触发器必须让微信先退出，见下面的说明）
# --------------------------------------------------------------------------- #
WECHAT_EXES = ("Weixin.exe", "WeChat.exe", "WeChatAppEx.exe")
WECHAT_PATHS = (
    r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
    r"D:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files\Tencent\WeChat\WeChat.exe",
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
)


def is_db_locked(path):
    """微信用 FILE_SHARE_READ 独占打开数据库，别人只能读不能写。"""
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return True


def wechat_processes():
    """列出微信本体和小程序宿主进程。

    优先用 PowerShell：tasklist 对高权限进程会直接 Access denied。
    """
    names = ",".join(n[:-4] for n in WECHAT_EXES)  # 去掉 .exe 交给 Get-Process
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-Process {names} -ErrorAction SilentlyContinue | "
             "ForEach-Object { \"$($_.ProcessName),$($_.Id)\" }"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
        ).stdout
        found = []
        for line in out.splitlines():
            line = line.strip()
            if not line or "," not in line:
                continue
            name, pid = line.rsplit(",", 1)
            if name and pid.strip().isdigit():
                found.append((name.strip(), pid.strip()))
        if found:
            return found
    except Exception:
        pass
    # 兜底：tasklist
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="replace", timeout=20,
        ).stdout
    except Exception:
        return []
    found = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() in (e.lower() for e in WECHAT_EXES):
            found.append((parts[0], parts[1]))
    return found


def find_wechat_exe():
    for p in WECHAT_PATHS:
        if os.path.exists(p):
            return p
    for name in WECHAT_EXES:
        p = shutil.which(name)
        if p:
            return p
    return None


def close_wechat(logger=None, wait=20, force=True):
    """关闭微信和小程序宿主。

    微信若以管理员身份运行，普通权限结束不了，会提示手动退出。
    返回 (是否成功, 之前运行中的进程列表)。
    """
    log = _log(logger)
    procs = wechat_processes()
    if not procs:
        log.info("微信没有在运行，无需关闭")
        return True, []
    log.info(f"检测到占用数据库的进程：{procs}")
    for exe in WECHAT_EXES:
        try:
            subprocess.run(["taskkill", "/IM", exe], capture_output=True, timeout=30)
        except Exception as exc:
            log.warn(f"优雅关闭 {exe} 失败：{exc}")
    deadline = time.time() + wait
    while time.time() < deadline:
        if not wechat_processes():
            log.ok("相关程序已全部退出")
            return True, procs
        time.sleep(1)
    if force:
        log.warn("还有进程在跑，尝试强制结束（SQLite 有 WAL 保护，一般不会丢数据）")
        denied = []
        for exe in {f"{name}.exe" for name, _pid in wechat_processes()}:
            try:
                r = subprocess.run(["taskkill", "/F", "/IM", exe], capture_output=True, text=True,
                                   encoding="gbk", errors="replace", timeout=30)
                if r.returncode != 0:
                    denied.append(exe)
            except Exception:
                denied.append(exe)
        time.sleep(2)
        if denied:
            log.warn(f"这些程序结束不了（多半是管理员权限）：{denied}")
    remaining = wechat_processes()
    ok = not remaining
    if ok:
        log.ok("相关程序已全部退出")
    else:
        log.error("仍在运行：" + ", ".join(f"{n}({p})" for n, p in remaining)
                  + " —— 请手动退出微信（微信以管理员身份启动时，本工具无权结束它）")
    return ok, procs


def wait_for_unlock(store, timeout=900, logger=None, interval=2):
    """等用户手动退出微信，直到数据库解锁。返回 True/False。"""
    log = _log(logger)
    deadline = time.time() + timeout
    log.info(f"等待微信退出（最多 {timeout} 秒）… 数据库解锁后会自动继续")
    last = None
    while time.time() < deadline:
        locked = locked_dbs(store)
        if not locked:
            log.ok("数据库已解锁，继续安装")
            return True
        procs = wechat_processes()
        who = "、".join(sorted({p[0] for p in procs})) or "未知进程"
        tip = f"{os.path.basename(locked[0])}… ({who})"
        if tip != last:
            log.info(f"  仍被占用：{len(locked)} 个库，例如 {tip}；占用的程序：{who}")
            log.info("  → 请在托盘图标右键退出微信，或直接结束这些进程")
            last = tip
        time.sleep(interval)
    log.error("等待超时：数据库仍被占用。请手动退出微信或关闭其他占用数据库的程序")
    return False


def restart_wechat(exe=None, logger=None):
    log = _log(logger)
    exe = exe or find_wechat_exe()
    if not exe:
        log.warn("没找到微信安装路径，请手动打开微信")
        return False
    try:
        subprocess.Popen([exe], close_fds=True)
        log.ok(f"已重新启动微信：{exe}")
        return True
    except Exception as exc:
        log.warn(f"启动微信失败：{exc}")
        return False


def _ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def _entry_command(gui=False, windowless=False):
    if getattr(sys, "frozen", False):
        program = "WeChatExpotter.exe" if gui else (
            "WeChatAntiRevokeWatch.exe" if windowless else "WeChatAntiRevoke.exe")
        return [os.path.join(wxcore.HERE, program)]
    python = sys.executable
    if windowless or os.path.basename(python).lower() == "pythonw.exe":
        executable = "pythonw.exe" if windowless else "python.exe"
        candidate = os.path.join(os.path.dirname(python), executable)
        if os.path.isfile(candidate):
            python = candidate
    return [python, os.path.join(wxcore.HERE, "gui.py" if gui else "antirevoke.py")]


_INSTALL_PROGRESS_PREFIX = "WRG_INSTALL_PROGRESS "


def _emit_install_progress(done, total, note):
    print(_INSTALL_PROGRESS_PREFIX + json.dumps([done, total, note]), flush=True)


def elevated_run(action_args, restart=False, logger=None, timeout=600, selftest_args=None,
                 tag="action", progress=None):
    """以管理员权限退出微信并执行命令，实时转发子进程的安装进度。"""
    log = _log(logger)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    os.makedirs(wxcore.LOG_DIR, exist_ok=True)
    logfile = os.path.join(wxcore.LOG_DIR, f"elevated_{tag}_{stamp}.log")
    ps1 = os.path.join(tempfile.gettempdir(), f"wrg_elevated_{tag}_{stamp}.ps1")
    entry = _entry_command()
    command = "& " + " ".join(map(_ps_quote, entry))

    lines = [
        "$ErrorActionPreference = 'Continue'",
        # 让 PowerShell 用 UTF-8 解码 python 的输出，再用 UTF-8 写日志，
        # 否则中文在日志里会变成乱码（这个坑记在 HANDOVER.md）
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
        f"$log = {_ps_quote(logfile)}",
        "function L($m) { $m | Out-File -FilePath $log -Encoding utf8 -Append }",
        "L '=== elevated start ==='",
        f"L ('program=' + {_ps_quote(entry[0])})",
    ]
    for exe in WECHAT_EXES:
        lines.append(f"taskkill /F /IM {exe} 2>&1 | ForEach-Object {{ L $_ }}")
    lines += [
        "Start-Sleep -Seconds 3",
        "$env:PYTHONIOENCODING = 'utf-8'",
        command + " " + " ".join(map(_ps_quote, action_args))
        + " 2>&1 | ForEach-Object { L $_ }",
        f"L ('{tag} exit=' + $LASTEXITCODE)",
    ]
    if selftest_args is not None:
        lines += [
            "if ($LASTEXITCODE -eq 0) {",
            f"  {command} selftest " + " ".join(map(_ps_quote, selftest_args))
            + " 2>&1 | ForEach-Object { L $_ }",
            "  L ('selftest exit=' + $LASTEXITCODE)",
            "}",
        ]
    if restart:
        exe = find_wechat_exe()
        if exe:
            lines += [f"Start-Process {_ps_quote(exe)}", "L 'restarted wechat'"]
    end_mark = "=== elevated end ==="
    lines.append(f"L '{end_mark}'")

    with open(ps1, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")
    log.info(f"申请管理员权限（会弹一次 UAC，请点“是”）：{os.path.basename(ps1)}")
    try:
        # 绝对不能用 Start-Process -Wait：它会连脚本里启动的微信一起等，永远不返回
        script_arg = _ps_quote(f'"{ps1}"')
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
             "Start-Process -FilePath powershell.exe -Verb RunAs -WindowStyle Hidden -ErrorAction Stop "
             f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File',{script_arg}"],
            capture_output=True, text=True, encoding="gbk", errors="replace", timeout=90,
        )
        if result.returncode != 0:
            log.error("管理员授权未完成")
            return {"ok": False, "log": "", "error": "管理员授权未完成"}
    except Exception as exc:
        log.error(f"发起提权失败：{exc}")
        return {"ok": False, "log": "", "error": str(exc)}

    text = ""
    seen = 0
    deadline = time.time() + timeout
    started = time.time()
    while time.time() < deadline:
        if os.path.exists(logfile):
            try:
                with open(logfile, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                pass
            complete = text[:text.rfind("\n") + 1]
            for line in complete[seen:].splitlines():
                if line.startswith(_INSTALL_PROGRESS_PREFIX):
                    if progress:
                        progress(*json.loads(line[len(_INSTALL_PROGRESS_PREFIX):]))
                elif line.strip():
                    log.info(line)
            seen = len(complete)
            if end_mark in text:
                break
        if time.time() - started > 90 and not text:
            log.warn("90 秒了还没开始写日志 —— UAC 弹窗可能被取消了")
            break
        time.sleep(1)

    ok = (end_mark in text and f"{tag} exit=0" in text
          and (selftest_args is None or "selftest exit=0" in text))
    if ok:
        log.ok("提权操作成功" + ("，自测通过" if selftest_args is not None else ""))
    elif end_mark not in text:
        log.warn("提权操作没有正常结束（可能取消了 UAC）")
    else:
        log.warn("提权操作结束，但结果不理想（看上面的日志）")
    return {"ok": ok, "log": text, "error": ""}


def install_elevated(store, mode="block", make_backup=True, restart=True, logger=None, timeout=600,
                     progress=None, key_file=None):
    """提权安装触发器，在同一账号的数据库副本上自测。"""
    target = ["--data-root", store.data_root, "--account", store.wxid]
    if key_file:
        target += ["--key-file", key_file]
    args = ["install", *target, "--mode", mode]
    if not make_backup:
        args.append("--no-backup")
    if progress:
        args.append("--report-install-progress")
    return elevated_run(args, restart=restart, logger=logger, timeout=timeout,
                        selftest_args=target + (["--report-install-progress"] if progress else []),
                        tag="install", progress=progress)


def repair_elevated(store, logger=None, timeout=600):
    return elevated_run(["repair", "--apply"], logger=logger, timeout=timeout, tag="repair")


def uninstall_elevated(store, logger=None, timeout=600):
    return elevated_run(["uninstall"], logger=logger, timeout=timeout, tag="uninstall")


# --------------------------------------------------------------------------- #
# 提示文案配置（用户可在 config.json / GUI 里改）
# --------------------------------------------------------------------------- #
def tip_config():
    s = wxcore.load_config()
    style = (s.get("anti_tip_style") or "plain").strip().lower()
    if style not in ("plain", "xml"):
        style = "plain"

    def _int(key, default, minimum=0):
        try:
            return max(minimum, int(s.get(key) if s.get(key) is not None else default))
        except (TypeError, ValueError):
            return default

    return {
        "self_tip": (s.get("anti_tip_self") or DEFAULT_TIP_SELF).strip() or DEFAULT_TIP_SELF,
        "other_tip": (s.get("anti_tip_other") or DEFAULT_TIP_OTHER).strip() or DEFAULT_TIP_OTHER,
        "style": style,
        "block_recent": _int("anti_block_recent", DEFAULT_BLOCK_RECENT),
        "restore_window": _int("anti_restore_window", DEFAULT_RESTORE_WINDOW, 30),
        "self_delay": _int("anti_self_delay", DEFAULT_SELF_DELAY),
    }


_TRIG_RE = re.compile(r"^wrg_ar_([a-z_]+?)_(Msg_.+)$")


def split_trigger_name(name):
    m = _TRIG_RE.match(name or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def _our_triggers(conn):
    """{表名: set(触发器种类)}（连 v2 遗留的 unknown 种类也收进来，方便安装时清理）"""
    out = {}
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wrg\\_ar\\_%' ESCAPE '\\'"):
        kind, tbl = split_trigger_name(name)
        if tbl:
            out.setdefault(tbl, set()).add(kind or name)
    return out


def table_complete(kinds, mode=None):
    """这张表的触发器齐不齐（v5：每张表 10 个触发器）。"""
    return REQUIRE_BLOCK <= set(kinds or ())


def missing_kinds(kinds, mode="block"):
    return sorted(REQUIRE_BLOCK - set(kinds or ()))


# --------------------------------------------------------------------------- #
# 安装 / 卸载 / 状态
# --------------------------------------------------------------------------- #
def _grant_backup_access(dst_dir, logger=None):
    """给当前用户显式授予备份目录的修改权限。

    安装触发器通常以管理员身份运行，创建出来的 ``backups\antirevoke_*`` 目录
    归 Administrators 所有；普通权限的导出器/资源管理器随后无法删除它们
    （目录上只有 inherit-only ACE），这就是“backups 删不掉”的根因。
    这里在新备份上补一条当前用户的 Modify ACE，以后可以直接清理。
    """
    if os.name != "nt":
        return
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    try:
        # 只设置在目录上，之后复制进去的文件会继承这条 ACE。
        subprocess.run(
            ["icacls", dst_dir, "/grant", f"{user}:(OI)(CI)M", "/C", "/Q"],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        if logger:
            logger.debug(f"  给备份目录补当前用户权限失败（不影响备份本身）：{exc}")


def backup_db(path, logger, tag="antirevoke"):
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dst_dir = os.path.join(BACKUP_DIR, f"{tag}_{stamp}")
    os.makedirs(dst_dir, exist_ok=True)
    # 先补当前用户权限，再复制——复制出来的 -wal/-shm 也会继承，不会“删不掉”。
    _grant_backup_access(dst_dir, logger)
    base = os.path.basename(path)
    total = 0
    for ext in ("", "-wal", "-shm"):
        src = path + ext
        if os.path.exists(src):
            dst = os.path.join(dst_dir, base + ext)
            shutil.copy2(src, dst)
            total += os.path.getsize(dst)
    logger.info(f"  备份 {base} → {dst_dir}（{wxcore.human_size(total)}）")
    return dst_dir


# --------------------------------------------------------------------------- #
# 备份清理（GUI 用）：只认 backups/antirevoke_YYYYMMDD_HHMMSS，绝不碰别的文件
# --------------------------------------------------------------------------- #
_BACKUP_RE = re.compile(r"^antirevoke_(\d{8})_(\d{6})$")


def _dir_stats(path):
    total, files = 0, 0
    try:
        for root, _dirs, names in os.walk(path):
            for name in names:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                    files += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total, files


def backup_groups():
    """把 ``backups/antirevoke_*`` 按“一次安装”分组。

    安装触发器时每个 message_N.db 各建一个目录，名字里的时间只差几秒；
    所以相邻目录时间差 <= 180 秒就并成一组。返回按时间升序的组：

        {"label": "2026-11-20 13:18:39 ~ 13:19:02", "dirs": [路径…],
         "size": 字节数, "files": 文件数, "dbs": ["message_0.db", …],
         "times": [datetime…], "names": [目录名…]}
    """
    items = []
    try:
        names = os.listdir(BACKUP_DIR)
    except OSError:
        return []
    for name in names:
        m = _BACKUP_RE.match(name or "")
        if not m:
            continue
        path = os.path.join(BACKUP_DIR, name)
        if not os.path.isdir(path):
            continue
        try:
            when = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            continue
        size, files = _dir_stats(path)
        items.append({"name": name, "path": path, "time": when,
                      "size": size, "files": files})
    items.sort(key=lambda it: it["time"])
    groups = []
    for item in items:
        if groups and (item["time"] - groups[-1]["end"]).total_seconds() <= 180:
            group = groups[-1]
            group["items"].append(item)
            group["end"] = item["time"]
        else:
            groups.append({"items": [item], "start": item["time"], "end": item["time"]})
    out = []
    for group in groups:
        dirs = [it["path"] for it in group["items"]]
        size = sum(it["size"] for it in group["items"])
        files = sum(it["files"] for it in group["items"])
        dbs = set()
        for it in group["items"]:
            try:
                for f in os.listdir(it["path"]):
                    dbs.add(re.sub(r"-(wal|shm)$", "", f, flags=re.I))
            except OSError:
                pass
        out.append({
            "label": (group["start"].strftime("%Y-%m-%d %H:%M:%S")
                      + " ~ " + group["end"].strftime("%H:%M:%S")),
            "start": group["start"], "end": group["end"],
            "dirs": dirs, "names": [it["name"] for it in group["items"]],
            "size": size, "files": files, "dbs": sorted(d for d in dbs if d),
        })
    return out


def backup_summary():
    """备份占用汇总：多少组 / 多少目录 / 多少字节。"""
    groups = backup_groups()
    return {
        "groups": groups,
        "count": len(groups),
        "dirs": sum(len(g["dirs"]) for g in groups),
        "size": sum(g["size"] for g in groups),
        "files": sum(g["files"] for g in groups),
    }


def _safe_backup_dir(path):
    """只允许直接删除 BACKUP_DIR 下、名字符合规范的目录。"""
    path = os.path.abspath(str(path or ""))
    parent = os.path.abspath(BACKUP_DIR)
    if os.path.dirname(path) != parent:
        return False
    return bool(_BACKUP_RE.match(os.path.basename(path))) and os.path.isdir(path)


def delete_backup_dirs(paths, logger=None):
    """删除指定的备份目录（只删白名单路径）。返回 (删除个数, 删除字节, 错误列表)。"""
    log = _log(logger)
    deleted, freed, errors = 0, 0, []
    for path in paths or []:
        if not _safe_backup_dir(path):
            errors.append(f"跳过不认识的路径：{path}")
            continue
        size, _files = _dir_stats(path)
        try:
            shutil.rmtree(path)
        except PermissionError:
            # 旧备份是管理员创建的：先补当前用户权限再删一次
            _grant_backup_access(path, log)
            try:
                shutil.rmtree(path)
            except OSError as exc:
                errors.append(f"{os.path.basename(path)}：{exc}")
                continue
        except OSError as exc:
            errors.append(f"{os.path.basename(path)}：{exc}")
            continue
        deleted += 1
        freed += size
        log.info(f"  已删除备份 {os.path.basename(path)}（{wxcore.human_size(size)}）")
    return deleted, freed, errors


class WeChatRunning(RuntimeError):
    """微信占着库文件，必须退出微信才能安装触发器。"""
    pass


def locked_dbs(store):
    return [p for p in store.message_dbs() if is_db_locked(p)]


def require_unlocked(store, logger=None):
    locked = locked_dbs(store)
    if locked:
        msg = ("微信正在运行并独占数据库文件，无法写入。\n"
               "请先完全退出微信（任务栏右下角托盘图标 → 退出微信），再重试。\n"
               f"被占用的库：{[os.path.basename(p) for p in locked]}")
        _log(logger).error(msg.replace("\n", " "))
        raise WeChatRunning(msg)


def install(store: Store, mode="block", make_backup=True, logger=None, progress=None):
    """给所有 message_N.db 的所有 Msg_ 表装触发器。返回统计 dict。

    注意：微信用 FILE_SHARE_READ 打开数据库，别的进程只能读不能写，
    所以必须让微信退出后才能安装（否则报 "attempt to write a readonly database"）。
    """
    log = _log(logger)
    progress = progress or (lambda *a, **k: None)
    cfg = tip_config()
    self_users = sorted(getattr(store, "self_ids", {store.wxid}))
    log.info("=" * 70)
    log.info(f"开始安装防撤回触发器（v{VERSION}，模式={mode}，备份={'是' if make_backup else '否'}）")
    log.info(f"数据库目录：{store.db_storage}")
    log.info(f"撤回提示（自己）：{cfg['self_tip']}")
    log.info(f"撤回提示（对方）：{cfg['other_tip']}")
    log.info(f"判定为撤回的时间窗口：{cfg['block_recent']} 秒内的删除（0=不按时间判断）")
    log.info(f"自己撤回：不拦截微信提示（保住「重新编辑」）；"
             f"{cfg['restore_window']} 秒内等微信写入提示，"
             f"至少 {cfg['self_delay']} 秒后的下一次写库/刷新时才还原")
    log.info("别人撤回（含休眠/刚登录时从服务器同步回来的）：窗口内直接拦，")
    log.info("  窗口外则等微信写提示行时按 server_id 还原原文，提示放在原文下面")

    locked = locked_dbs(store)
    if locked:
        msg = ("微信正在运行并独占数据库文件，无法写入。\n"
               "请先完全退出微信（任务栏右下角托盘图标 → 退出微信），再重新点击安装。\n"
               f"被占用的库：{[os.path.basename(p) for p in locked]}")
        log.error(msg.replace("\n", " "))
        raise WeChatRunning(msg)
    stats = {"databases": 0, "tables": 0, "triggers": 0, "errors": [], "backups": []}
    dbs = store.message_dbs()
    if not dbs:
        stats["errors"].append("没有找到消息数据库")
        log.error(stats["errors"][0])
        return stats
    log.info(f"发现 {len(dbs)} 个消息库：{[os.path.basename(p) for p in dbs]}")
    for i, path in enumerate(dbs, 1):
        base = os.path.basename(path)
        progress(i - 1, len(dbs), f"正在{'备份' if make_backup else '安装'} {base}…")
        log.info(f"[{i}/{len(dbs)}] {base}")
        try:
            if make_backup:
                stats["backups"].append(backup_db(path, log))
                progress(i - 1, len(dbs), f"正在安装 {base}…")
            conn = rw_open(path, store.master_key, log)
            try:
                conn.executescript("BEGIN IMMEDIATE;\n" + CACHE_DDL)
                migrate_cache(conn)
                tables = list_msg_tables(conn)
                log.info(f"  消息表 {len(tables)} 张")
                existing = _our_triggers(conn)
                created = 0
                dropped = 0
                for t in tables:
                    cols = table_columns(conn, t)
                    built = build_triggers(
                        t, cols, self_users=self_users, self_tip=cfg["self_tip"],
                        other_tip=cfg["other_tip"], tip_style=cfg["style"],
                        block_recent=cfg["block_recent"],
                        restore_window=cfg["restore_window"],
                        self_delay=cfg["self_delay"], mode=mode)
                    want = {name for name, _sql in built}
                    for kind in sorted(existing.get(t, set())):
                        old = f"{TRIGGER_PREFIX}{kind}_{t}"
                        if old not in want:
                            try:
                                conn.execute(f'DROP TRIGGER IF EXISTS "{old}"')
                                dropped += 1
                            except Exception as exc:
                                log.warn(f"  清理旧触发器 {old} 失败：{exc}")
                    for name, sql in built:
                        conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
                        conn.execute(sql)
                        created += 1
                if dropped:
                    log.info(f"  顺带清理了 {dropped} 个旧版本触发器")
                stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for key, value in (
                        ("installed_at", stamp), ("mode", mode), ("version", VERSION),
                        ("self_tip", cfg["self_tip"]), ("other_tip", cfg["other_tip"]),
                        ("tip_style", cfg["style"]), ("block_recent", str(cfg["block_recent"])),
                        ("restore_window", str(cfg["restore_window"])),
                        ("self_delay", str(cfg["self_delay"])),
                        ("tables", str(len(tables))), ("triggers", str(created))):
                    conn.execute(
                        f"INSERT OR REPLACE INTO {STATE_TABLE}(key, value) VALUES (?, ?)",
                        (key, value))
                # 回读校验
                kinds = _our_triggers(conn)
                complete = sum(1 for t in tables if table_complete(kinds.get(t, set()), mode))
                total = sum(len(v) for v in kinds.values())
                log.info(f"  触发器 {total} 个，完整的表 {complete}/{len(tables)}")
                if complete < len(tables):
                    bad = [t for t in tables if not table_complete(kinds.get(t, set()), mode)][0]
                    raise RuntimeError(f"{len(tables) - complete} 张表触发器不全"
                                       f"（例如 {bad} 缺 {missing_kinds(kinds.get(bad, set()), mode)}）")
                conn.commit()
                stats["databases"] += 1
                stats["tables"] += len(tables)
                stats["triggers"] += total
            finally:
                conn.close()
        except Exception as exc:
            stats["errors"].append(f"{base}: {exc}")
            log.error(f"  {base} 安装失败：{exc}")
    if stats["errors"]:
        progress(len(dbs), len(dbs), "消息库处理结束，部分安装失败")
        log.warn(f"安装结束，但有 {len(stats['errors'])} 个库失败：{stats['errors']}")
    else:
        log.ok(f"安装完成：{stats['databases']} 个库 / {stats['tables']} 张表 / "
               f"{stats['triggers']} 个触发器")
        log.info("已生效：微信里有人撤回消息时，原消息会留在聊天里，")
        log.info(f"并显示一条系统提示「{cfg['other_tip']}」。")
        log.info("提示：微信以后新建 message_N.db 时没有触发器，请在本页再点一次「安装/修复」，")
        log.info("      或者打开「开机自启动」（登录后会自动补齐）。")
        # 朋友圈防撤回：SnsTimeLine 的删除/修改触发器（同一个 sns.db）
        progress(len(dbs), len(dbs), "正在检查朋友圈触发器…")
        try:
            import wxsns
            r = wxsns.install_triggers(store, log)
            if r.get("ok"):
                log.info(f"朋友圈防撤回：{r.get('triggers', 0)} 个触发器已就绪")
        except Exception as exc:
            log.debug(f"朋友圈触发器安装失败（不影响消息防撤回）：{exc}")
        # 顺手把上一次会话里「等待写库」的自己撤回补做掉（现在微信是退出的，可以写）
        progress(len(dbs), len(dbs), "正在回填待还原消息…")
        try:
            restore_pending(store, log)
        except Exception as exc:
            log.warn(f"安装后回填待还原记录失败（不影响触发器）：{exc}")
    return stats


def uninstall(store: Store, logger=None):
    log = _log(logger)
    log.info("开始卸载防撤回触发器与缓存表")
    require_unlocked(store, log)
    stats = {"databases": 0, "dropped": 0, "errors": []}
    for path in store.message_dbs():
        base = os.path.basename(path)
        try:
            conn = rw_open(path, store.master_key, log)
            try:
                names = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wrg\\_ar\\_%' ESCAPE '\\'"
                )]
                for n in names:
                    conn.execute(f'DROP TRIGGER IF EXISTS "{n}"')
                conn.execute(f"DROP TABLE IF EXISTS {CACHE_TABLE}")
                conn.execute(f"DROP TABLE IF EXISTS {STATE_TABLE}")
                for n in [x[0] for x in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger' "
                        "AND name LIKE 'wrg\\_sns\\_%' ESCAPE '\\'")]:
                    conn.execute(f'DROP TRIGGER IF EXISTS "{n}"')
                conn.commit()
                stats["databases"] += 1
                stats["dropped"] += len(names)
                log.info(f"  {base}: 删除 {len(names)} 个触发器 + 缓存表")
            finally:
                conn.close()
        except Exception as exc:
            stats["errors"].append(f"{base}: {exc}")
            log.error(f"  {base} 卸载失败：{exc}")
    log.ok(f"卸载完成：{stats['databases']} 个库 / {stats['dropped']} 个触发器")
    return stats


def status(store: Store, logger=None):
    """检查每个库的触发器 / 缓存情况。返回可直接展示的 dict 列表。"""
    rows = []
    for path in store.message_dbs():
        base = os.path.basename(path)
        item = {"db": base, "tables": 0, "triggers": 0, "expected": 0, "complete": 0,
                "cached": 0, "pending_self": 0, "mode": "", "installed_at": "",
                "missing_tables": [],
                "missing_kinds": [], "alpha_triggers": 0, "error": "",
                "version": "", "self_tip": "", "other_tip": ""}
        try:
            conn = open_db(path, store.master_key, readonly=True)
            try:
                tables = list_msg_tables(conn)
                item["tables"] = len(tables)
                kinds = _our_triggers(conn)
                item["triggers"] = sum(len(v) for v in kinds.values())
                complete = [t for t in tables if table_complete(kinds.get(t, set()))]
                item["complete"] = len(complete)
                item["missing_tables"] = sorted(set(tables) - set(complete))
                try:
                    kv = dict(conn.execute(f"SELECT key, value FROM {STATE_TABLE}"))
                    item["mode"] = kv.get("mode", "")
                    item["installed_at"] = kv.get("installed_at", "")
                    item["version"] = kv.get("version", "")
                    item["self_tip"] = kv.get("self_tip", "")
                    item["other_tip"] = kv.get("other_tip", "")
                except Exception:
                    pass
                want = REQUIRE_BLOCK
                item["expected"] = len(tables) * len(want)
                item["missing_kinds"] = sorted(set().union(
                    *[missing_kinds(kinds.get(t, set()), "block")
                      for t in tables]) if tables else set())
                try:
                    item["cached"] = conn.execute(f"SELECT count(*) FROM {CACHE_TABLE}").fetchone()[0]
                    item["pending_self"] = conn.execute(
                        f"SELECT count(*) FROM {CACHE_TABLE} "
                        f"WHERE event IN ('self_recall_pending','self_recall_ready')").fetchone()[0]
                except Exception:
                    item["cached"] = 0
                    item["pending_self"] = 0
                item["alpha_triggers"] = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'alpha_recall_%'"
                ).fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            item["error"] = str(exc)
        rows.append(item)
        if logger:
            _log(logger).info(
                f"{base}: 表 {item['tables']} / 触发器 {item['triggers']} / "
                f"完整 {item['complete']}/{item['tables']} / 缓存 {item['cached']} 条 / "
                f"模式 {item['mode'] or '-'} / 版本 {item['version'] or '-'}"
                + (f" / 缺 {len(item['missing_tables'])} 张表" if item["missing_tables"] else "")
                + (f" / 错误 {item['error']}" if item["error"] else ""))
    return rows


def install_status(store: Store, logger=None):
    """逐会话/逐表列出防撤回安装状态（给 GUI 的“安装状态表”）。

    返回行：会话、数据库、消息表、触发器数、状态、已捕获、备注。
    另外把朋友圈防撤回的两个触发器 ``wrg_sns_del`` / ``wrg_sns_upd`` 也列出来
    （安装在 ``sns.db`` 的 ``SnsTimeLine`` 上）。
    """
    name_by_table = {}
    for s in store.sessions:
        try:
            name_by_table[msg_table_name(s["username"])] = (
                store.session_name(s["username"]), s["username"])
        except Exception:
            pass
    rows = []
    mapped_tables = set()
    for path in store.message_dbs():
        base = os.path.basename(path)
        try:
            conn = open_db(path, store.master_key, readonly=True)
        except Exception as exc:
            rows.append({"session": base, "username": "", "db": base, "table": "",
                         "triggers": 0, "expected": 0, "cached": 0, "status": "读取失败",
                         "note": str(exc)})
            continue
        try:
            tables = list_msg_tables(conn)
            kinds = _our_triggers(conn)
            mapped_tables.update(tables)
            try:
                cache_counts = dict(conn.execute(
                    f"SELECT tbl, count(*) FROM {CACHE_TABLE} GROUP BY tbl"))
            except Exception:
                cache_counts = {}
            try:
                version = dict(conn.execute(f"SELECT key, value FROM {STATE_TABLE}")).get("version", "?")
            except Exception:
                version = "?"
            for tname in tables:
                tkinds = kinds.get(tname, set())
                triggers = len(tkinds)
                complete = table_complete(tkinds)
                cached = cache_counts.get(tname, 0)
                session = name_by_table.get(tname, ("", ""))[0] or tname
                username = name_by_table.get(tname, ("", ""))[1]
                if complete:
                    status = "已安装"
                    note = f"v{version}"
                elif triggers:
                    status = "不完整"
                    note = "缺 " + (",".join(sorted(missing_kinds(tkinds))) or "触发器")
                else:
                    status = "未安装"
                    note = ""
                rows.append({"session": session, "username": username, "db": base,
                             "table": tname, "triggers": triggers,
                             "expected": len(REQUIRE_BLOCK), "cached": cached,
                             "status": status, "note": note})
        except Exception as exc:
            rows.append({"session": base, "username": "", "db": base, "table": "",
                         "triggers": 0, "expected": 0, "cached": 0, "status": "读取失败",
                         "note": str(exc)})
        finally:
            try:
                conn.close()
            except Exception:
                pass
    for tname, (name, username) in name_by_table.items():
        if tname not in mapped_tables:
            rows.append({"session": name, "username": username, "db": "", "table": tname,
                         "triggers": 0, "cached": 0, "status": "还没消息"})
    # 朋友圈防撤回：两个触发器，装在 sns.db 的 SnsTimeLine 上
    sns_path = store.rel("sns", "sns.db")
    sns_names = []
    sns_cached = 0
    sns_err = ""
    try:
        if os.path.exists(sns_path):
            conn = open_db(sns_path, store.master_key, readonly=True)
            try:
                sns_names = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' "
                    "AND name LIKE 'wrg\\_sns\\_%' ESCAPE '\\'")]
                for cache_table in ("_wrg_sns_cache",):
                    try:
                        sns_cached = conn.execute(
                            f"SELECT count(*) FROM {cache_table}").fetchone()[0]
                    except Exception:
                        pass
            finally:
                conn.close()
    except Exception as exc:
        sns_err = str(exc)
    for trig in ("wrg_sns_del", "wrg_sns_upd"):
        rows.append({"session": "朋友圈", "username": "", "db": "sns.db",
                     "table": "SnsTimeLine", "triggers": 1 if trig in sns_names else 0,
                     "expected": 1, "cached": sns_cached if trig == "wrg_sns_del" else 0,
                     "status": ("读取失败" if sns_err else
                                "已安装" if trig in sns_names else "未安装"),
                     "note": f"{trig} · {sns_err}" if sns_err else trig})
    rows.sort(key=lambda r: (r["status"] != "已安装", r["db"], r["table"]))
    return rows


def read_alpha(store: Store, logger=None):
    """读出微信自己留下的“已删除副本”。

    * 聊天：``alpha_message_recall_v1``（微信在删/撤消息时自己备份的整行）
    * 朋友圈：``alpha_moments_deleted_v1``（被删除/改写的朋友圈原文）

    这不是我们程序抓的，而是微信自己的“回收站”；能显示原文预览。
    """
    out = []
    name_by_user = {}
    try:
        for s in store.sessions:
            name_by_user[s["username"]] = store.session_name(s["username"])
    except Exception:
        name_by_user = {}
    for path in store.message_dbs():
        base = os.path.basename(path)
        try:
            conn = open_db(path, store.master_key, readonly=True)
        except Exception:
            continue
        try:
            cols = [c[1] for c in conn.execute("PRAGMA table_info(alpha_message_recall_v1)")]
            if not cols:
                continue
            rows = conn.execute(
                "SELECT conversation_id, source_table, local_id, server_id, source_type, "
                "sent_at, sender, message_content, packed_info_data, captured_at "
                "FROM alpha_message_recall_v1 ORDER BY sent_at DESC").fetchall()
            for r in rows:
                try:
                    sender = str(r[6] or "")
                    if sender.isdigit():
                        try:
                            row2 = conn.execute(
                                "SELECT user_name FROM Name2Id WHERE rowid = ?",
                                (int(sender),)).fetchone()
                            if row2 and row2[0]:
                                sender = store.display_name(row2[0]) or row2[0]
                        except Exception:
                            pass
                    m = render_message({
                        "local_id": r[2], "server_id": r[3], "local_type": r[4],
                        "sort_seq": 0, "real_sender_id": 0, "create_time": r[5],
                        "status": 0, "message_content": r[7], "packed_info_data": r[8],
                    }, None, transcript_enabled=True)
                    text = m.text or ""
                    if m.transcript:
                        text += "（转文字：%s）" % m.transcript
                except Exception:
                    sender = str(r[6] or "")
                    text = zdec(r[7])
                try:
                    cap = int(r[9] or 0)
                    if cap > 10 ** 12:
                        cap //= 1000
                except Exception:
                    cap = 0
                out.append({"source": "聊天",
                            "session": name_by_user.get(str(r[0] or ""), str(r[0] or "")),
                            "db": base, "table": str(r[1] or ""),
                            "time": fmt_time(r[5]), "sender": sender,
                            "text": (text or ""),
                            "captured": fmt_time(cap)})
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
    # 朋友圈删除副本
    try:
        sns_path = store.rel("sns", "sns.db")
        if os.path.exists(sns_path):
            conn = open_db(sns_path, store.master_key, readonly=True)
            try:
                rows = conn.execute(
                    "SELECT source_table, source_id, user_name, content, source_type, "
                    "create_time, captured_at_unix_ms FROM alpha_moments_deleted_v1 "
                    "ORDER BY create_time DESC").fetchall()
                for r in rows:
                    text = ""
                    try:
                        import wxsns
                        from wxsns import decode_sns_content, parse_moment
                        raw = decode_sns_content(r[3])
                        mo = parse_moment(raw) or {}
                        text = (mo.get("text") or "").strip()
                        if not text:
                            text = wxcore.clean_text(raw)
                    except Exception:
                        try:
                            text = zdec(r[3])
                        except Exception:
                            text = ""
                    try:
                        ts = int(r[5] or 0)
                        if ts > 10 ** 12:
                            ts //= 1000
                    except Exception:
                        ts = 0
                    out.append({"source": "朋友圈", "session": str(r[2] or ""),
                                "db": "sns.db", "table": str(r[0] or ""),
                                "time": fmt_time(ts),
                                "sender": str(r[2] or ""),
                                "text": (text or ""),
                                "captured": fmt_time(int((r[6] or 0) / 1000))})
            finally:
                conn.close()
    except Exception:
        pass
    out.sort(key=lambda r: r.get("time") or "", reverse=True)
    return out


# --------------------------------------------------------------------------- #
# 自测：在库副本上模拟一次撤回，验证触发器真的能拦住
# --------------------------------------------------------------------------- #
def selftest(store: Store, logger=None):
    """在数据库副本上模拟撤回，验证 v5：

    1. **别人撤回（窗口内）**：删除被拦下 ⇒ 原消息还在 + 多一条我们写的提示；
    2. **别人撤回（窗口外 / 登录后同步回来）**：删除先放行、整行进缓存；
       微信随后插提示行时，原文被还原到提示行**上面**、提示换成我们的文案；
    3. **自己撤回**：删除不拦；微信写提示行时只改缓存（当前界面不动、edit 还在）；
       下一次写库（self_delay 之后）才还原原文，并把提示放到原文**下面**；
    4. **老消息的正常删除**：照常删掉，只做备份。
    """
    log = _log(logger)
    log.info("=" * 70)
    log.info("开始自测（在数据库副本上模拟撤回，不会动原库）")
    cfg = tip_config()
    self_users = sorted(getattr(store, "self_ids", {store.wxid}))
    self_list = "','".join(u.replace("'", "''") for u in self_users) or "''"
    result = {"ok": False, "db": "", "table": "", "steps": [], "error": ""}

    def step(msg, ok=True):
        result["steps"].append((ok, msg))
        (log.ok if ok else log.error)(f"  {'✔' if ok else '✘'} {msg}")

    def zval(text):
        try:
            return wxcore.zstandard.ZstdCompressor().compress(text.encode("utf-8"))
        except Exception:
            return text

    candidates = []
    for path in store.message_dbs():
        try:
            candidates.append((os.path.getsize(path), path))
        except OSError:
            continue
    candidates.sort()
    if not candidates:
        step("没有找到 message_N.db", False)
        result["error"] = "no db"
        return result

    work = tempfile.mkdtemp(prefix="wrg_selftest_")
    try:
        for size, path in candidates:
            base = os.path.basename(path)
            try:
                dst = copy_db(path, work, "test_" + base)
                conn = rw_open(dst, store.master_key, log)
            except Exception as exc:
                log.warn(f"  跳过 {base}：{exc}")
                continue
            try:
                tables = list_msg_tables(conn)
                # 找两条别人发的 + 一条我发的文字消息（都要求有 server_id），
                # 这样窗口内和窗口外/同步两条路径都能测到。
                other_msg = other_svr = other_sort = other_content = None
                other2 = None
                self_msg = self_svr = self_sort = self_content = None
                target_tbl = None
                fallback = None
                for t in tables:
                    try:
                        others = conn.execute(
                            f'SELECT local_id, server_id, sort_seq, message_content FROM "{t}" '
                            f"WHERE (local_type & 4294967295)=1 AND message_content IS NOT NULL "
                            f"AND COALESCE(server_id,0) <> 0 "
                            f"AND COALESCE(real_sender_id,-1) NOT IN "
                            f"(SELECT rowid FROM Name2Id WHERE user_name IN ('{self_list}')) "
                            f"AND real_sender_id IS NOT NULL ORDER BY local_id LIMIT 2").fetchall()
                        s = conn.execute(
                            f'SELECT local_id, server_id, sort_seq, message_content FROM "{t}" '
                            f"WHERE (local_type & 4294967295)=1 AND message_content IS NOT NULL "
                            f"AND COALESCE(server_id,0) <> 0 "
                            f"AND COALESCE(real_sender_id,-1) IN "
                            f"(SELECT rowid FROM Name2Id WHERE user_name IN ('{self_list}')) "
                            f"LIMIT 1").fetchone()
                    except Exception:
                        continue
                    if len(others) >= 2 and s:
                        target_tbl = t
                        other_msg, other_svr, other_sort, other_content = others[0]
                        other2 = others[1]
                        self_msg, self_svr, self_sort, self_content = s
                        break
                    if len(others) >= 2 and fallback is None:
                        fallback = (t, others, s)
                if target_tbl is None and fallback is not None:
                    # 副本的账号名和真实账号不同（Name2Id 里找不到“自己”）：
                    # 至少把“别人撤回”两条路径测完，自己撤回部分会跳过。
                    target_tbl, others, s = fallback
                    other_msg, other_svr, other_sort, other_content = others[0]
                    other2 = others[1]
                    if s:
                        self_msg, self_svr, self_sort, self_content = s
                if target_tbl is None:
                    conn.close()
                    continue
                tname = target_tbl
                result["db"], result["table"] = base, tname
                step(f"使用副本 {base}，表 {tname}，别人消息={other_msg} 自己消息={self_msg}")

                # 副本账号名和真实账号不同时，Name2Id 里没有“自己”：
                # 造一条自己的消息，保证「自己撤回」路径也能测到。
                if self_msg is None:
                    cols0 = table_columns(conn, tname)
                    need = {"local_id", "server_id", "local_type", "sort_seq", "real_sender_id",
                            "create_time", "status", "message_content", "WCDB_CT_message_content"}
                    if need <= set(cols0):
                        cur = conn.execute("INSERT INTO Name2Id(user_name) VALUES (?)",
                                           (self_users[0],))
                        fake_sender = cur.lastrowid
                        new_lid = conn.execute(
                            f'SELECT COALESCE(MAX(local_id),0)+1 FROM "{tname}"').fetchone()[0]
                        fake_svr = 990000000000000000 + int(new_lid)
                        conn.execute(
                            f'INSERT INTO "{tname}" (local_id, server_id, local_type, sort_seq, '
                            f'real_sender_id, create_time, status, message_content, '
                            f'WCDB_CT_message_content) VALUES (?,?,1,?,?,?,3,?,0)',
                            (new_lid, fake_svr, int(time.time()) * 1000, fake_sender,
                             int(time.time()), "selftest self message"))
                        conn.commit()
                        self_msg, self_svr, self_sort, self_content = (
                            new_lid, fake_svr, int(time.time()) * 1000, "selftest self message")
                        step(f"副本里没有“自己”的消息：已造一条（local_id={self_msg}）用于自测")

                conn.executescript(CACHE_DDL)
                migrate_cache(conn)
                # 清掉副本里上一版留下的触发器，避免干扰
                for (name,) in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'wrg\\_ar\\_%' ESCAPE '\\'"):
                    conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
                cols = table_columns(conn, tname)
                built = build_triggers(
                    tname, cols, self_users=self_users, self_tip=cfg["self_tip"],
                    other_tip=cfg["other_tip"], tip_style="plain",
                    block_recent=86400, restore_window=86400, self_delay=0)
                for name, sql in built:
                    conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
                    conn.execute(sql)
                conn.commit()
                step(f"在副本上安装 {len(built)} 个触发器")

                now = int(time.time())
                sys_row = conn.execute(
                    "SELECT COALESCE(rowid,1) FROM Name2Id WHERE user_name=''").fetchone()
                sys_id = sys_row[0] if sys_row else 1

                # ---------- ① 别人撤回（窗口内）：应当被拦下 ----------
                conn.execute(f'UPDATE "{tname}" SET create_time=? WHERE local_id=?',
                             (now, other_msg))
                conn.commit()
                before = conn.execute(
                    f'SELECT local_type, message_content FROM "{tname}" WHERE local_id=?',
                    (other_msg,)).fetchone()
                tip_before = conn.execute(
                    f'SELECT count(*) FROM "{tname}" WHERE local_type=10000').fetchone()[0]
                conn.execute(f'DELETE FROM "{tname}" WHERE local_id=?', (other_msg,))
                conn.commit()
                after = conn.execute(
                    f'SELECT local_type, message_content FROM "{tname}" WHERE local_id=?',
                    (other_msg,)).fetchone()
                step("别人撤回（窗口内）：删除被拦住，原消息还在", after == before)
                tip_after = conn.execute(
                    f'SELECT count(*) FROM "{tname}" WHERE local_type=10000').fetchone()[0]
                step(f"别人撤回（窗口内）：写入了我们的提示行（{tip_before} → {tip_after}）",
                     tip_after == tip_before + 1)
                cached = conn.execute(
                    f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                    f"AND event='recall_blocked'", (tname, other_msg)).fetchone()[0]
                step("别人撤回（窗口内）：整行已备份进缓存", cached >= 1)

                # ---------- ② 别人撤回（窗口外 / 登录同步）：删除放行，提示到达时还原 ----------
                sync_ok = False
                if other2:
                    sync_id, sync_svr, sync_sort, sync_content = other2
                    old_create = now - 86400 * 3
                    conn.execute(f'UPDATE "{tname}" SET create_time=? WHERE local_id=?',
                                 (old_create, sync_id))
                    conn.commit()
                    conn.execute(f'DELETE FROM "{tname}" WHERE local_id=?', (sync_id,))
                    conn.commit()
                    gone = conn.execute(
                        f'SELECT count(*) FROM "{tname}" WHERE local_id=?', (sync_id,)).fetchone()[0]
                    step("别人撤回（窗口外/同步）：删除放行（不拦），原消息进缓存", gone == 0)
                    cap = conn.execute(
                        f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                        f"AND event='delete_captured'", (tname, sync_id)).fetchone()[0]
                    step("别人撤回（窗口外/同步）：整行已备份", cap >= 1)
                    # 微信的提示行：复制原 server_id、sort_seq 与原文相同（最坏情况）
                    fake_xml = ('<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
                                '<content>X recalled a message.</content>'
                                f'<revoketime>{now}</revoketime></revokemsg></sysmsg>')
                    conn.execute(
                        f'INSERT INTO "{tname}" (server_id, local_type, sort_seq, real_sender_id, '
                        f'create_time, status, message_content, WCDB_CT_message_content) '
                        f'VALUES (?, 10000, ?, ?, ?, 4, ?, 4)',
                        (sync_svr, sync_sort, sys_id, now, zval(fake_xml)))
                    conn.commit()
                    back = conn.execute(
                        f'SELECT local_id, sort_seq, message_content FROM "{tname}" '
                        f'WHERE server_id=? AND (local_type & 4294967295)=1 '
                        f'AND message_content=? ORDER BY local_id DESC LIMIT 1',
                        (sync_svr, sync_content)).fetchone()
                    tip_row = conn.execute(
                        f'SELECT local_id, sort_seq, message_content FROM "{tname}" '
                        f'WHERE local_type=10000 AND server_id=? '
                        f'ORDER BY local_id DESC LIMIT 1', (sync_svr,)).fetchone()
                    step("别人撤回（窗口外/同步）：原文已还原", bool(back))
                    step("别人撤回（窗口外/同步）：原文排在提示行上面",
                         bool(back) and bool(tip_row) and int(back[1] or 0) < int(tip_row[1] or 0))
                    step("别人撤回（窗口外/同步）：提示文案换成我们的",
                         bool(tip_row) and str(tip_row[2]) == cfg["other_tip"])
                    sync_ok = True

                # ---------- ③ 自己撤回：先不动，下一次写库才还原 ----------
                conn.execute(f'UPDATE "{tname}" SET create_time=? WHERE local_id=?',
                             (now, self_msg))
                conn.commit()
                conn.execute(f'DELETE FROM "{tname}" WHERE local_id=?', (self_msg,))
                conn.commit()
                gone = conn.execute(
                    f'SELECT count(*) FROM "{tname}" WHERE local_id=?', (self_msg,)).fetchone()[0]
                step("自己撤回：删除**没有**被拦（微信原生的「重新编辑」保住了）", gone == 0)
                pend = conn.execute(
                    f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                    f"AND event='self_recall_pending'", (tname, self_msg)).fetchone()[0]
                step("自己撤回：原消息已备份", pend >= 1)
                # 模拟微信提示行：故意复用原 local_id（最容易翻车的情况）
                fake_xml = ('<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
                            '<content>You recalled a message.</content>'
                            f'<revoketime>{now}</revoketime></revokemsg></sysmsg>')
                conn.execute(
                    f'INSERT OR REPLACE INTO "{tname}" (local_id, server_id, local_type, sort_seq, '
                    f'real_sender_id, create_time, status, message_content, WCDB_CT_message_content) '
                    f'VALUES (?, ?, 10000, ?, ?, ?, 4, ?, 4)',
                    (self_msg, self_svr, self_sort, sys_id, now, zval(fake_xml)))
                conn.commit()
                still_gone = conn.execute(
                    f'SELECT count(*) FROM "{tname}" WHERE (local_type & 4294967295)=1 '
                    f'AND COALESCE(server_id,0)=? AND message_content=?',
                    (self_svr, self_content)).fetchone()[0]
                step("自己撤回：提示行插入后暂时**没有**还原（当前界面不变、edit 还在）",
                     still_gone == 0)
                tip_now = conn.execute(
                    f'SELECT message_content, WCDB_CT_message_content FROM "{tname}" '
                    f'WHERE local_id=?', (self_msg,)).fetchone()
                step("自己撤回：提示行还是微信原生文案（没有立刻被替换）",
                     bool(tip_now) and int(tip_now[1] or 0) == 4 and str(tip_now[0]) != cfg["self_tip"])
                ready = conn.execute(
                    f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                    f"AND event='self_recall_ready'", (tname, self_msg)).fetchone()[0]
                pend_after = conn.execute(
                    f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                    f"AND event='self_recall_pending'", (tname, self_msg)).fetchone()[0]
                step("自己撤回：提示行到达后没有改 Msg 表/缓存（当前界面完全不变）",
                     ready == 0 and pend_after >= 1)

                # 下一次写库事件（发/收一条新消息）→ 触发延迟还原
                trig_id = (conn.execute(
                    f'SELECT COALESCE(MAX(local_id),0)+1 FROM "{tname}"').fetchone()[0])
                conn.execute(
                    f'INSERT INTO "{tname}" (local_id, server_id, local_type, sort_seq, '
                    f'real_sender_id, create_time, status, message_content, WCDB_CT_message_content) '
                    f'VALUES (?, ?, 1, ?, ?, ?, 3, ?, 0)',
                    (trig_id, now * 1000 + 7, now * 1000 + 7, int(self_msg) + 999,
                     now + 1, "selftest trigger"))
                conn.commit()
                back = conn.execute(
                    f'SELECT local_id, sort_seq FROM "{tname}" WHERE (local_type & 4294967295)=1 '
                    f'AND COALESCE(server_id,0)=? AND message_content=? '
                    f'ORDER BY local_id DESC LIMIT 1',
                    (self_svr, self_content)).fetchone()
                tip_final = conn.execute(
                    f'SELECT sort_seq, message_content FROM "{tname}" WHERE local_id=? '
                    f'AND local_type=10000', (self_msg,)).fetchone()
                step("自己撤回：下一次写库后原文已还原", bool(back))
                step("自己撤回：原文排在提示行**下面**（提示在原文之后）",
                     bool(back) and bool(tip_final) and int(back[1] or 0) < int(tip_final[0] or 0))
                step("自己撤回：提示文案已换成我们的",
                     bool(tip_final) and str(tip_final[1]) == cfg["self_tip"])
                done = conn.execute(
                    f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                    f"AND event='self_recall_restored'", (tname, self_msg)).fetchone()[0]
                step("自己撤回：缓存状态标记为已还原", done >= 1)

                # ---------- ④ 老消息的正常删除 ----------
                row2 = conn.execute(
                    f'SELECT local_id FROM "{tname}" WHERE (local_type & 4294967295)=1 '
                    f"AND local_id NOT IN (?, ?, ?) LIMIT 1",
                    (other_msg or -1, self_msg or -2, trig_id or -3)).fetchone()
                if row2:
                    conn.execute(f'UPDATE "{tname}" SET create_time=? WHERE local_id=?',
                                 (now - 86400 * 30, row2[0]))
                    conn.commit()
                    conn.execute(f'DELETE FROM "{tname}" WHERE local_id=?', (row2[0],))
                    conn.commit()
                    gone2 = conn.execute(
                        f'SELECT count(*) FROM "{tname}" WHERE local_id=?', (row2[0],)).fetchone()[0]
                    step(f"老消息的正常删除放行（local_id={row2[0]}）", gone2 == 0)
                    bk = conn.execute(
                        f"SELECT count(*) FROM {CACHE_TABLE} WHERE tbl=? AND local_id=? "
                        f"AND event='delete_captured'", (tname, row2[0])).fetchone()[0]
                    step("被删的消息仍然备份进缓存", bk >= 1)

                if not sync_ok:
                    step("没有找到可用于「窗口外/同步」测试的第二条别人消息", True)

                result["ok"] = all(ok for ok, _ in result["steps"])
                conn.close()
                break
            except Exception as exc:
                result["error"] = str(exc)
                step(f"自测异常：{exc}", False)
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        shutil.rmtree(work, ignore_errors=True)

    if result["ok"]:
        log.ok("自测通过：窗口内别人撤回被拦下；窗口外/登录同步的别人撤回在提示到达时还原；"
               "自己的撤回先保留 edit、下一次写库后才还原，且提示在原文下面")
    else:
        log.warn("自测未通过，详见上面的步骤")
    return result


# --------------------------------------------------------------------------- #
# 回填 / 记录导出
# --------------------------------------------------------------------------- #
def _tip_for_cache(conn, tname, crow):
    """给一条缓存记录找微信插入的撤回提示行（10000）。"""
    sid = crow["server_id"] or 0
    lid = crow["local_id"] or 0
    try:
        rows = conn.execute(
            f'SELECT local_id, server_id, sort_seq, message_content FROM "{tname}" '
            f'WHERE (COALESCE(local_type,0) & 4294967295) = 10000 '
            f'AND ((? <> 0 AND server_id = ?) OR (? = 0 AND ? <> 0 AND local_id = ?)) '
            f'ORDER BY local_id DESC LIMIT 1',
            (sid, sid, sid, lid, lid)).fetchone()
        return rows
    except Exception:
        return None


def find_restorable(store: Store, logger=None):
    """找出缓存里可以回填的记录。

    返回列表，mode：
      * ``self_ready``   自己撤回，微信提示行已写入（只等下一次刷新/写库）；
      * ``self_insert``  自己撤回，但微信提示行没写进来（只能手动回填）；
      * ``other_restore``别人撤回（窗口外/登录同步），库里已有提示行、原文被删；
      * ``update``       老路径：原行被原地改成 10000，按缓存改回来。
    """
    log = _log(logger)
    found = []
    for path in store.message_dbs():
        try:
            conn = open_db(path, store.master_key, readonly=True)
        except Exception:
            continue
        try:
            try:
                rows = conn.execute(
                    f"SELECT id, tbl, local_id, server_id, real_sender_id, event FROM {CACHE_TABLE} "
                    f"WHERE event IN ('self_recall_ready','self_recall_pending',"
                    f"'delete_captured','recall_blocked','recall_observed')"
                ).fetchall()
            except Exception:
                conn.close()
                continue
            cols_cache = table_columns(conn, CACHE_TABLE)
            for cid, tbl, local_id, server_id, sender_id, event in rows:
                try:
                    crow = dict(zip(cols_cache, conn.execute(
                        f"SELECT * FROM {CACHE_TABLE} WHERE id=?", (cid,)).fetchone()))
                except Exception:
                    continue
                if not crow:
                    continue
                try:
                    hit = conn.execute(
                        f'SELECT local_type FROM "{tbl}" WHERE local_id=?', (local_id,)
                    ).fetchone()
                except Exception:
                    hit = None
                tip = _tip_for_cache(conn, tbl, crow)

                def already_original():
                    """库里是否已经有一条非提示行（已经还原过 / 原消息还在）。"""
                    try:
                        if server_id:
                            return conn.execute(
                                f'SELECT 1 FROM "{tbl}" WHERE server_id=? '
                                f'AND (COALESCE(local_type,0) & 4294967295) <> 10000 LIMIT 1',
                                (server_id,)).fetchone() is not None
                        return conn.execute(
                            f'SELECT 1 FROM "{tbl}" WHERE local_id=? '
                            f'AND (COALESCE(local_type,0) & 4294967295) <> 10000 LIMIT 1',
                            (local_id,)).fetchone() is not None
                    except Exception:
                        return False

                if event == "self_recall_ready":
                    if not already_original():
                        found.append({"db": path, "tbl": tbl, "local_id": local_id,
                                      "server_id": server_id, "cid": cid, "mode": "self_ready"})
                elif event == "self_recall_pending":
                    if tip and not already_original():
                        found.append({"db": path, "tbl": tbl, "local_id": local_id,
                                      "server_id": server_id, "cid": cid, "mode": "self_ready"})
                    elif not hit and not tip and not already_original():
                        found.append({"db": path, "tbl": tbl, "local_id": local_id,
                                      "server_id": server_id, "cid": cid, "mode": "self_insert"})
                elif event == "delete_captured":
                    if tip and not already_original():
                        found.append({"db": path, "tbl": tbl, "local_id": local_id,
                                      "server_id": server_id, "cid": cid, "mode": "other_restore"})
                elif event in ("recall_blocked", "recall_observed"):
                    if hit and (int(hit[0] or 0) & 0xFFFFFFFF) == 10000:
                        found.append({"db": path, "tbl": tbl, "local_id": local_id,
                                      "server_id": server_id, "cid": cid, "mode": "update"})
            conn.close()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
    # 同一个原文可能同时有 recall_blocked / delete_captured / pending 多条缓存：
    # 按优先级只保留一条，避免重复插入。
    prio = {"update": 0, "self_ready": 1, "other_restore": 2, "self_insert": 3}
    best = {}
    for it in found:
        key = (it["tbl"], it["server_id"] or f"l{it['local_id']}")
        old = best.get(key)
        if old is None or prio.get(it["mode"], 9) < prio.get(old["mode"], 9):
            best[key] = it
    found = list(best.values())
    log.info(f"可回填的撤回消息：{len(found)} 条")
    return found


def _cache_full(conn, cid):
    try:
        cols = table_columns(conn, CACHE_TABLE)
        row = conn.execute(f"SELECT * FROM {CACHE_TABLE} WHERE id=?", (cid,)).fetchone()
        return dict(zip(cols, row)) if row else None
    except Exception:
        return None


def _system_sender(conn):
    try:
        row = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=''").fetchone()
        if row:
            return row[0]
    except Exception:
        pass
    return None


def _insert_own_tip(conn, tname, cols, original, tip_text, sort_seq):
    """提示行没写进来时，自己补一条，保证原文下面有提示。"""
    sys_id = _system_sender(conn)
    if sys_id is None:
        return False
    available = set(cols)
    if not {"server_id", "local_type", "sort_seq", "real_sender_id", "create_time",
            "status", "message_content", "WCDB_CT_message_content"} <= available:
        return False
    sid = int(original.get("server_id") or 0) + 1
    try:
        exists = conn.execute(
            f'SELECT 1 FROM "{tname}" WHERE local_type=10000 AND server_id=?', (sid,)).fetchone()
        if exists:
            return True
        conn.execute(
            f'INSERT INTO "{tname}" (server_id, local_type, sort_seq, real_sender_id, create_time, '
            f'status, message_content, WCDB_CT_message_content) VALUES (?,10000,?,?,?,4,?,0)',
            (sid, int(sort_seq or 0) + 1, sys_id, int(time.time()), tip_text))
        return True
    except Exception:
        return False


def _apply_one(conn, item, self_tip, other_tip):
    """按 find_restorable() 的一条记录真正写库。返回 True/False。"""
    tname, cid, mode = item["tbl"], item["cid"], item["mode"]
    try:
        cols = table_columns(conn, tname)
        crow = _cache_full(conn, cid)
        if not crow:
            return False
        if mode == "update":
            c = conn.execute(
                f"SELECT local_type, message_content, compress_content, packed_info_data, "
                f"WCDB_CT_message_content, WCDB_CT_source, source "
                f"FROM {CACHE_TABLE} WHERE id=?", (cid,)).fetchone()
            if not c:
                return False
            conn.execute(
                f'UPDATE "{tname}" SET local_type=?, message_content=?, compress_content=?, '
                f"packed_info_data=?, WCDB_CT_message_content=?, WCDB_CT_source=?, source=? "
                f"WHERE local_id=? AND local_type=10000",
                (c[0], c[1], c[2], c[3], c[4], c[5], c[6], item["local_id"]))
            conn.execute(f"UPDATE {CACHE_TABLE} SET event='restored', extra=? WHERE id=?",
                         ("restored by repair", cid))
            return True

        tip = None
        if mode in ("self_ready", "other_restore"):
            tip = _tip_for_cache(conn, tname, crow)
        tip_sort = int((tip[2] if tip else 0) or 0)
        orig_sort = int(crow.get("sort_seq") or 0)
        sort_seq = orig_sort
        if tip_sort and orig_sort >= tip_sort:
            sort_seq = tip_sort - 1
        local_id = crow.get("local_id")
        try:
            used = conn.execute(f'SELECT 1 FROM "{tname}" WHERE local_id=?', (local_id,)).fetchone()
        except Exception:
            used = None
        if used:
            try:
                local_id = conn.execute(
                    f'SELECT COALESCE(MAX(local_id),0)+1 FROM "{tname}"').fetchone()[0]
            except Exception:
                return False
        values = {c: crow.get(c) for c in cols}
        values["local_id"] = local_id
        values["sort_seq"] = sort_seq
        names = ", ".join(f'"{c}"' for c in cols)
        marks = ", ".join("?" for _ in cols)
        conn.execute(f'INSERT OR IGNORE INTO "{tname}" ({names}) VALUES ({marks})',
                     [values.get(c) for c in cols])
        text = other_tip if mode == "other_restore" else self_tip
        if tip:
            conn.execute(
                f'UPDATE "{tname}" SET message_content=?, WCDB_CT_message_content=0 '
                f'WHERE local_id=? AND local_type=10000',
                (text, tip[0]))
        else:
            _insert_own_tip(conn, tname, cols, crow, text, sort_seq)
        event = "restored_other" if mode == "other_restore" else "self_recall_restored"
        conn.execute(f"UPDATE {CACHE_TABLE} SET event=?, extra=? WHERE id=?",
                     (event, "restored by repair", cid))
        return True
    except Exception as exc:
        _log(None).debug(f"回填 {tname}/{item.get('local_id')} 失败：{exc}")
        return False


def restore_pending(store: Store, logger=None, dry_run=False, include_missing_pending=False):
    """把「自己撤回待还原 / 登录同步时被删的别人消息」真正写回数据库。

    必须微信退出（数据库被独占时写不了）。GUI 的「回填已撤回消息」、
    开机守护、安装完成后都会调用它。

    ``include_missing_pending=False``（默认）只处理确认过的撤回：
    有微信提示行 / 有 ready 标记的；显式「回填」时传 True 才会把
    “只有 pending、连提示行都没有”的旧记录也插回去。
    """
    log = _log(logger)
    cfg = tip_config()
    todo = find_restorable(store, log)
    if not include_missing_pending:
        todo = [x for x in todo if x.get("mode") != "self_insert"]
    stats = {"found": len(todo), "restored": 0, "errors": []}
    if dry_run or not todo:
        return stats
    require_unlocked(store, log)
    by_db = {}
    for item in todo:
        by_db.setdefault(item["db"], []).append(item)
    for path, items in by_db.items():
        base = os.path.basename(path)
        try:
            conn = rw_open(path, store.master_key, log)
        except Exception as exc:
            stats["errors"].append(f"{base}: {exc}")
            continue
        try:
            conn.executescript(CACHE_DDL)
            migrate_cache(conn)
            done = 0
            for item in items:
                if _apply_one(conn, item, cfg["self_tip"], cfg["other_tip"]):
                    done += 1
            conn.commit()
            stats["restored"] += done
            if done:
                log.info(f"  {base}: 回填 {done}/{len(items)} 条")
        except Exception as exc:
            stats["errors"].append(f"{base}: {exc}")
            log.error(f"  {base} 回填失败：{exc}")
        finally:
            conn.close()
    log.ok(f"回填完成：恢复 {stats['restored']} 条"
           + (f"（失败 {len(stats['errors'])}）" if stats["errors"] else ""))
    return stats


def repair(store: Store, dry_run=True, logger=None):
    """兼容旧入口：回填缓存里的撤回记录。"""
    log = _log(logger)
    if dry_run:
        todo = find_restorable(store, log)
        log.info(f"repair（dry-run）：找到 {len(todo)} 条可回填记录")
        return {"found": len(todo), "restored": 0, "errors": []}
    return restore_pending(store, log, dry_run=False, include_missing_pending=True)


def read_cache(store: Store, logger=None):
    """读出所有缓存的撤回/删除记录，附带会话名与可读预览。"""
    log = _log(logger)
    name_by_table = {}
    for s in store.sessions:
        try:
            name_by_table[msg_table_name(s["username"])] = store.session_name(s["username"])
        except Exception:
            pass
    out = []
    for path in store.message_dbs():
        try:
            conn = open_db(path, store.master_key, readonly=True)
        except Exception:
            continue
        try:
            try:
                rows = conn.execute(
                    f"SELECT id, tbl, local_id, server_id, local_type, create_time, real_sender_id, "
                    f"message_content, packed_info_data, event, captured_at, extra FROM {CACHE_TABLE} "
                    f"ORDER BY captured_at DESC"
                ).fetchall()
            except Exception:
                continue
            for r in rows:
                preview = ""
                try:
                    m = render_message({
                        "local_id": r[2], "server_id": r[3], "local_type": r[4], "sort_seq": 0,
                        "real_sender_id": r[6], "create_time": r[5], "status": 0,
                        "message_content": r[7], "packed_info_data": r[8],
                    }, None, transcript_enabled=True)
                    preview = m.text
                    if m.transcript:
                        preview += f"（转文字：{m.transcript}）"
                except Exception:
                    preview = zdec(r[7])
                out.append({
                    "db": os.path.basename(path), "table": r[1],
                    "session": name_by_table.get(r[1], ""),
                    "local_id": r[2], "server_id": r[3], "local_type": r[4],
                    "time": fmt_time(r[5]), "sender_id": r[6],
                    "event": r[9], "captured_at": fmt_time(r[10]), "extra": r[11],
                    "text": preview,
                })
        finally:
            conn.close()
    log.info(f"防撤回缓存共 {len(out)} 条记录")
    return out


def export_cache(store: Store, out_dir=None, logger=None):
    """把防撤回记录导出成 json / csv / html。"""
    log = _log(logger)
    out_dir = out_dir or os.path.join(store.db_storage, "..", "..", "antirevoke_export")
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    rows = read_cache(store, log)
    with open(os.path.join(out_dir, "antirevoke_records.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    if rows:
        with open(os.path.join(out_dir, "antirevoke_records.csv"), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    trs = "".join(
        f"<tr><td>{wxcore.html_escape(r['event'])}</td>"
        f"<td>{wxcore.html_escape(r['session'] or r['table'])}</td>"
        f"<td>{wxcore.html_escape(r['time'])}</td>"
        f"<td>{wxcore.html_escape(r['captured_at'])}</td>"
        f"<td class='txt'>{wxcore.html_escape(r['text'])}</td></tr>"
        for r in rows
    )
    html_doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>防撤回记录</title><style>{wxcore.CSS}
td.txt{{white-space:pre-wrap;max-width:640px}}</style></head><body>
<header><h1>防撤回记录</h1><div class="sub">共 {len(rows)} 条 · 导出于 {datetime.datetime.now():%Y-%m-%d %H:%M:%S}</div></header>
<main><table><thead><tr><th>事件</th><th>会话</th><th>消息时间</th><th>捕获时间</th><th>内容</th></tr></thead>
<tbody>{trs or '<tr><td colspan="5" style="color:#8b93a7">还没有捕获到任何记录</td></tr>'}</tbody>
</table></main></body></html>"""
    with open(os.path.join(out_dir, "antirevoke_records.html"), "w", encoding="utf-8") as f:
        f.write(html_doc)
    log.ok(f"记录已导出到 {out_dir}")
    return out_dir, len(rows)


# --------------------------------------------------------------------------- #
# 开机自启动 + 常驻守护
#
# 防撤回本身是「数据库里的触发器」，微信一写库就生效，不需要常驻进程。
# 但微信会新建 message_N.db / 新会话表（新库不自带触发器），而且自己撤回的
# 延迟还原需要等微信退出后补做，所以还需要一个轻量守护：
# 登录后自动检查一遍，缺触发器就在微信没运行时补上。
#
# 两种自启动：
#   watch —— 后台守护（pythonw，无窗口）：补触发器 + 回填延迟还原
#   gui   —— 直接打开导出工具界面
# --------------------------------------------------------------------------- #
AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WATCH_LOCK = os.path.join(wxcore.LOG_DIR, "antirevoke_watch.pid")

_AUTOSTART = {
    "watch": {
        "lnk": "WeChatAntiRevoke.lnk",
        "run": "WeChatAntiRevoke",
        "task": "WeChatAntiRevoke",
        "desc": "WeChat anti-revoke guard",
        "args": "watch --interval 300",
        "window": 7,
    },
    "gui": {
        "lnk": "WeChatExporter.lnk",
        "run": "WeChatExporter",
        "task": "",
        "desc": "WeChat chat exporter",
        "args": "",
        "window": 1,
    },
}


def autostart_dir():
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def _autostart_meta(kind=None):
    if isinstance(kind, bool):
        kind = "watch" if kind else "gui"
    return _AUTOSTART.get(str(kind or "watch"), _AUTOSTART["watch"])


def autostart_path(kind="watch"):
    return os.path.join(autostart_dir(), _autostart_meta(kind)["lnk"])


def _autostart_registry_value(kind="watch"):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY) as k:
            try:
                val, _typ = winreg.QueryValueEx(k, _autostart_meta(kind)["run"])
                return str(val or "")
            except FileNotFoundError:
                return ""
    except Exception:
        return ""


def _set_autostart_registry(kind, command):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY) as k:
        winreg.SetValueEx(k, _autostart_meta(kind)["run"], 0, winreg.REG_SZ, command)


def _del_autostart_registry(kind):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, _autostart_meta(kind)["run"])
        return True
    except Exception:
        return False


def autostart_installed(kind="watch"):
    if os.path.exists(autostart_path(kind)):
        return True
    if _autostart_registry_value(kind):
        return True
    task = _autostart_meta(kind).get("task")
    if task:
        try:
            r = subprocess.run(["schtasks", "/Query", "/TN", task],
                               capture_output=True, text=True, timeout=20)
            return r.returncode == 0
        except Exception:
            return False
    return False


def _autostart_command(kind="watch"):
    meta = _autostart_meta(kind)
    program, *args = _entry_command(gui=meta is _AUTOSTART["gui"], windowless=True)
    arg_line = " ".join(f'"{arg}"' for arg in args)
    arg_line = " ".join(filter(None, (arg_line, meta["args"])))
    command = f'"{program}"' + (f" {arg_line}" if arg_line else "")
    return program, arg_line, command


def install_autostart(logger=None, kind="watch"):
    """装开机自启动：先放「启动」文件夹的快捷方式，不行就写 HKCU 的 Run 键。

    两种方式都不需要管理员权限。``kind='watch'`` 静默跑防撤回守护，
    ``kind='gui'`` 直接打开界面。
    """
    log = _log(logger)
    meta = _autostart_meta(kind)
    k = "gui" if meta is _AUTOSTART["gui"] else "watch"
    program, arg_line, command = _autostart_command(k)
    lnk = autostart_path(k)
    errors = []
    # 方式一：启动文件夹快捷方式
    try:
        os.makedirs(autostart_dir(), exist_ok=True)
        ps = (
            "$ErrorActionPreference='Stop'\n"
            "$ws = New-Object -ComObject WScript.Shell\n"
            f"$s = $ws.CreateShortcut({_ps_quote(lnk)})\n"
            f"$s.TargetPath = {_ps_quote(program)}\n"
            f"$s.Arguments = {_ps_quote(arg_line)}\n"
            f"$s.WorkingDirectory = {_ps_quote(wxcore.HERE)}\n"
            f"$s.Description = '{meta['desc']}'\n"
            f"$s.WindowStyle = {int(meta['window'])}\n"
            "$s.Save()\n"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode == 0 and os.path.exists(lnk):
            log.ok(f"已设置开机自启动（{'导出界面' if k == 'gui' else '防撤回守护'}）：{lnk}")
            log.info(f"  → 命令：{command}")
            return True
        errors.append((r.stderr or r.stdout or "").strip()[:200])
    except Exception as exc:
        errors.append(str(exc))

    # 方式二：注册表 Run 键
    try:
        _set_autostart_registry(k, command)
        if _autostart_registry_value(k):
            log.ok(f"已设置开机自启动（注册表 HKCU\\...\\Run 键 {meta['run']}）")
            log.info(f"  → 命令：{command}")
            return True
    except Exception as exc:
        errors.append(str(exc))

    log.error("设置开机自启动失败：" + "；".join(e for e in errors if e))
    log.info("可以手动设置：Win+R → shell:startup → 把 gui.cmd 的快捷方式放进去，")
    log.info(f"或者新建一个指向「{command}」的快捷方式。")
    log.info("（在受限环境 / 沙箱里运行本工具时会出现这种情况；正常双击 gui.cmd 运行不会。）")
    return False


def remove_autostart(logger=None, kind="watch"):
    log = _log(logger)
    ok = False
    k = "gui" if _autostart_meta(kind) is _AUTOSTART["gui"] else "watch"
    p = autostart_path(k)
    if os.path.exists(p):
        try:
            os.remove(p)
            log.ok(f"已删除开机启动项快捷方式：{p}")
            ok = True
        except Exception as exc:
            log.error(f"删除快捷方式失败：{exc}")
    if _autostart_registry_value(k):
        if _del_autostart_registry(k):
            log.ok("已删除注册表里的开机自启动项")
            ok = True
        else:
            log.error("删除注册表开机自启动项失败")
    task = _autostart_meta(k).get("task")
    if task:
        try:
            r = subprocess.run(["schtasks", "/Delete", "/TN", task, "/F"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                log.ok(f"已删除计划任务 {task}")
                ok = True
        except Exception:
            pass
    if not ok:
        log.info("没有找到开机自启动项（可能本来就没装）")
    return ok


def autostart_summary(kind="watch"):
    """给 GUI 用：返回 (是否已启用, 快捷方式路径)。"""
    return autostart_installed(kind), autostart_path(kind)


def autostart_summary_all():
    return {
        "watch": autostart_installed("watch"),
        "gui": autostart_installed("gui"),
    }


def _pid_alive(pid):
    if not pid:
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            k32.CloseHandle(h)
            return True
    except Exception:
        return True
    return False


def _acquire_watch_lock():
    try:
        os.makedirs(wxcore.LOG_DIR, exist_ok=True)
        if os.path.exists(WATCH_LOCK):
            try:
                old = int(open(WATCH_LOCK, encoding="utf-8").read().strip() or 0)
            except Exception:
                old = 0
            if old and _pid_alive(old) and old != os.getpid():
                return False
        with open(WATCH_LOCK, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True


def _release_watch_lock():
    try:
        os.remove(WATCH_LOCK)
    except OSError:
        pass


def watch(store_factory=None, logger=None, interval=300, once=False, iterations=None):
    """守护：定期检查触发器、补装缺失的、并在微信没运行时把延迟还原的撤回写回去。

    不会弹窗、不需要管理员（微信运行时只是记一条日志，等下次再来）。
    """
    log = _log(logger)
    if not once and not _acquire_watch_lock():
        log.info("已经有一个防撤回守护在运行，本次退出")
        return 0
    log.info("=" * 70)
    log.info(f"防撤回守护启动 · 每 {interval} 秒巡检一次 · 进程 {os.getpid()}")
    settings = wxcore.load_config()
    data_root = settings.get("data_root") or wxcore.DEFAULT_DATA_ROOT
    account = settings.get("account") or None
    rounds = 0
    try:
        while True:
            rounds += 1
            try:
                store = (store_factory() if store_factory
                         else Store(data_root, account=account,
                                    logger=wxcore.Logger("antirevoke", echo=False)))
                try:
                    rows = status(store)
                    bad = [r for r in rows if not r["error"] and
                           (r["complete"] == 0 or r["missing_tables"] or r["mode"] != "block")]
                    if bad:
                        names = ", ".join(r["db"] for r in bad)
                        if locked_dbs(store):
                            log.info(f"需要补装触发器的库：{names}；但微信正在运行（数据库被独占），"
                                     f"下次再试（退出微信后会自动补上）")
                        else:
                            log.ok(f"检出 {len(bad)} 个库需要安装/修复触发器：{names}，自动安装中…")
                            install(store, mode="block", make_backup=False, logger=log)
                            selftest(store, log)
                    elif rounds == 1:
                        log.ok("巡检通过：所有消息库的触发器都在")

                    # 自己撤回的「延迟还原」：微信没运行（数据库没被独占）时补做
                    pending = sum(int(r.get("pending_self") or 0) for r in rows)
                    if pending:
                        if locked_dbs(store):
                            log.info(f"有 {pending} 条自己撤回等待还原；微信正在运行，"
                                     f"等它退出后自动写回")
                        else:
                            log.ok(f"发现 {pending} 条自己撤回等待还原，开始写回…")
                            restore_pending(store, log)
                finally:
                    store.close()
            except Exception as exc:
                log.warn(f"巡检失败（下次继续）：{exc}")
            if once or (iterations and rounds >= iterations):
                break
            time.sleep(max(30, int(interval)))
    finally:
        if not once:
            _release_watch_lock()
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    import argparse
    wxcore._nostdout()
    ap = argparse.ArgumentParser(description="微信防撤回（数据库触发器方案）")
    ap.add_argument("action", nargs="?", default="status",
                    choices=["install", "status", "selftest", "repair", "export", "uninstall",
                             "all", "autostart", "watch"])
    ap.add_argument("--data-root", default=wxcore.DEFAULT_DATA_ROOT)
    ap.add_argument("--key-file", default=None)
    ap.add_argument("--account", default=None)
    ap.add_argument("--mode", default="block", choices=["block"])
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument("--apply", action="store_true", help="repair 时真正写库")
    ap.add_argument("--close-wechat", action="store_true",
                    help="安装/回填前自动关闭微信（安装完可用 --restart-wechat 再打开）")
    ap.add_argument("--restart-wechat", action="store_true", help="操作结束后自动重新打开微信")
    ap.add_argument("--wait", type=int, default=0,
                    help="等你手动退出微信，最多等多少秒（配合 --restart-wechat 自动装完再打开）")
    ap.add_argument("--elevate", action="store_true",
                    help="请求管理员权限安装（会弹出 UAC 确认窗口）")
    ap.add_argument("--report-install-progress", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--remove", action="store_true", help="autostart：删除开机自启动")
    ap.add_argument("--interval", type=int, default=300, help="watch：巡检间隔秒数")
    ap.add_argument("--once", action="store_true", help="watch：只跑一轮就退出（开机自检用）")
    args = ap.parse_args(argv)

    # 这两个动作不需要打开数据库
    if args.action == "autostart":
        log = Logger("antirevoke")
        if args.remove:
            remove_autostart(log)
        else:
            install_autostart(log)
            log.info(f"当前状态：{'已启用' if autostart_installed() else '未启用'} → {autostart_path()}")
        log.close()
        return 0
    if args.action == "watch":
        log = Logger("antirevoke")
        try:
            return watch(logger=log, interval=args.interval, once=args.once)
        finally:
            log.close()

    log = Logger("antirevoke")
    log.info(f"antirevoke v{VERSION} · action={args.action}")
    try:
        store = Store(args.data_root, key_file=args.key_file, account=args.account, logger=log)
    except Exception as exc:
        log.error(f"初始化失败：{exc}")
        return 2

    procs = wechat_processes()
    was_running = bool(procs)
    try:
        if (args.close_wechat or args.wait) and args.action in ("install", "uninstall", "repair", "all"):
            ok, _ = close_wechat(log)
            if not ok and args.wait:
                ok = wait_for_unlock(store, args.wait, log)
            if not ok:
                log.error("请手动退出微信后重试，或者用 --wait 300 让我等你自己关")
                return 3

        if args.action in ("status",):
            rows = status(store, log)
            return 0 if rows and not any(r["error"] for r in rows) else 1
        if args.action == "install":
            if args.elevate:
                r = install_elevated(store, mode=args.mode, make_backup=not args.no_backup,
                                     restart=args.restart_wechat, logger=log, key_file=args.key_file)
                return 0 if r.get("ok") else 1
            s = install(store, mode=args.mode, make_backup=not args.no_backup, logger=log,
                        progress=_emit_install_progress if args.report_install_progress else None)
            return 0 if not s["errors"] else 1
        if args.action == "selftest":
            if args.report_install_progress:
                _emit_install_progress(None, None, "正在数据库副本上自测…")
            r = selftest(store, log)
            return 0 if r["ok"] else 1
        if args.action == "repair":
            s = repair(store, dry_run=not args.apply, logger=log)
            log.info(f"repair: 找到 {s['found']} 条，恢复 {s['restored']} 条")
            return 0
        if args.action == "export":
            d, n = export_cache(store, args.out, log)
            print(d)
            return 0
        if args.action == "uninstall":
            s = uninstall(store, log)
            return 0 if not s["errors"] else 1
        if args.action == "all":
            install(store, mode=args.mode, make_backup=not args.no_backup, logger=log)
            selftest(store, log)
            status(store, log)
            return 0
    except WeChatRunning as exc:
        log.error("已中止：微信正在运行，请先退出微信（或加 --close-wechat 让脚本代劳）")
        return 3
    finally:
        store.close()
        if args.restart_wechat and was_running:
            restart_wechat(logger=log)
        log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

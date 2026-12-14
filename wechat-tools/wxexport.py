# -*- coding: utf-8 -*-
"""
wxexport.py — 导出引擎（CLI 与 GUI 共用）

输出结构（**每个会话一个文件夹**）::

    <out_dir>/
      export_report.json
      <会话名>/
        index.html            ← 打开就是聊天界面
        days.js               ← 每天的日期 / 条数 / 时间范围（日期时间跳转用）
        search.js             ← 全部消息的搜索文本（连续模式用来搜全部记录）
        days/20261105.js      ← 这一天的消息数据（连续模式按需加载）
        session.json
        media/
          images/  videos/  voices/  emojis/  avatars/  files/

两种网页格式：

* ``continuous``（默认，也是唯一的分天网页格式）：一个 index.html + ``days/*.js``
  按天存数据，滚动时加载前后几天，看上去就是一条从最早到最新的连续聊天流；
  搜索默认搜**全部**聊天记录，也可以只搜指定日期范围。
  **不再生成“按天拆分”的日期列表页**；日期/时间跳转直接使用顶部输入框，
  底层 ``days/*.js`` 的按天结构保持不变。
* ``single``：一个会话一个 index.html，所有消息都在里面。

共同点：消息**流式**读、流式写，十几万条的会话内存占用与条数无关；
媒体按类型分目录，图片始终按最高质量（原图优先）导出；表情包解密导出；
装了防撤回时把缓存里的原文补回页面。
"""
from __future__ import annotations

import os
import re
import json
import hashlib
import datetime
import threading
import tempfile
import time

from pathlib import Path

import wxarchive
import wxcore
import wxmedia
from wxcore import (
    Store, Message, render_message, fmt_time, fmt_day, day_key, html_escape,
    decode_silk_to_wav, wav_to_mp3, find_ffmpeg, ChatRenderer, RenderCtx,
    day_html_head, DAY_HTML_FOOT, msg_table_name,
    continuous_head, build_days_js, build_search_js, build_quotes_js,
    day_data_head, DAY_DATA_FOOT,
)


def _cfg():
    try:
        return wxcore.load_config()
    except Exception:
        return dict(wxcore.DEFAULT_CONFIG)


def _sanitize_folder(name, fallback="chat"):
    name = (name or "").strip()
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    name = name.strip(" .")
    if not name:
        name = fallback
    return name[:64]


def unique_folder(name, username, used, date_range=""):
    base = _sanitize_folder(name, username or "chat")
    dates = "_" + date_range if date_range else ""
    suffix = hashlib.md5((username or name).encode("utf-8", "replace")).hexdigest()[:6]
    candidate = base + dates
    index = 1
    while candidate.casefold() in used:
        serial = f"_{index}" if index > 1 else ""
        candidate = f"{base}_{suffix}{serial}{dates}"
        index += 1
    used.add(candidate.casefold())
    return candidate


def _media_key(m: Message) -> str:
    lid = m.local_id if m.local_id is not None else 0
    sid = m.server_id or 0
    return f"{lid}_{sid}" if sid else str(lid)


class ExportOptions:
    #: 网页格式：连贯连续（默认）或单文件；不再支持“按天拆分”的日期列表页。
    FORMATS = ("continuous", "single")

    def __init__(self, out_dir, since=None, until=None, voice=None,
                 transcript=None, include_system=None, selected=None,
                 images=None, videos=None, files=None, avatars=None, emojis=None,
                 aes_key=None, xor_key=None, format=None,
                 emoji_html=None, sns=None, sns_since=None, sns_until=None,
                 sns_limit=None, sns_images=None, sns_deleted=None,
                 sns_download_images=None, sns_download_videos=None,
                 sns_download_mode=None, sns_confirm=None, sns_match_mode=None,
                 incremental=False, sns_incremental=False, overwrite=False, archive_chooser=None):
        cfg = _cfg()
        self.out_dir = os.fspath(out_dir)
        self.incremental = incremental
        self.overwrite = overwrite
        self.archive_chooser = archive_chooser
        if overwrite:
            wxarchive.require_overwrite_dates(since, until)
        self.sns_incremental = sns_incremental
        self.since = since
        self.until = until
        self.voice = voice if voice is not None else (cfg.get("voice_mode") or "mp3")
        if self.voice == "不导出":
            self.voice = "none"
        if self.voice not in ("none", "wav", "mp3"):
            self.voice = "wav"
        self.transcript = bool(cfg.get("transcript", True) if transcript is None else transcript)
        self.include_system = bool(cfg.get("include_system", True)
                                   if include_system is None else include_system)
        self.selected = selected
        self.images = bool(cfg.get("images", True) if images is None else images)
        self.videos = bool(cfg.get("videos", True) if videos is None else videos)
        self.files = bool(cfg.get("files", False) if files is None else files)
        self.avatars = bool(cfg.get("avatars", True) if avatars is None else avatars)
        self.emojis = bool(cfg.get("emojis", True) if emojis is None else emojis)
        self.aes_key = aes_key
        self.xor_key = xor_key
        self.format = str(format or cfg.get("format", "continuous")).lower()
        if self.format not in self.FORMATS:
            self.format = "continuous"
        self.emoji_html = bool(cfg.get("html_emoji", True)
                               if emoji_html is None else emoji_html)
        self.open_after_export = bool(cfg.get("open_after_export", True))
        self.defaults = wxcore.html_defaults(cfg)
        # ---- 朋友圈 ----
        self.sns = bool(cfg.get("sns_export", True) if sns is None else sns)
        self.sns_since = sns_since if sns_since is not None else cfg.get("sns_since", "")
        self.sns_until = sns_until if sns_until is not None else cfg.get("sns_until", "")
        self.sns_limit = int(sns_limit if sns_limit is not None
                             else (cfg.get("sns_limit", 0) or 0))
        self.sns_images = bool(cfg.get("sns_images", True)
                               if sns_images is None else sns_images)
        self.sns_deleted = bool(cfg.get("sns_deleted", True)
                                if sns_deleted is None else sns_deleted)
        # 朋友圈：本机没有原图 / 原视频时，导出时临时去 CDN 拉
        self.sns_download_images = bool(cfg.get("sns_download_images", False)
                                        if sns_download_images is None
                                        else sns_download_images)
        self.sns_download_videos = bool(cfg.get("sns_download_videos", True)
                                        if sns_download_videos is None
                                        else sns_download_videos)
        mode = str(sns_download_mode or cfg.get("sns_download_mode") or "all").lower()
        self.sns_download_mode = mode if mode in ("all", "ask") else "all"
        # 人工确认（ask）时由 GUI 提供：confirm(moment, items) → set(允许下载的 idx)
        self.sns_confirm = sns_confirm
        mm = str(sns_match_mode or cfg.get("sns_match_mode") or "strict").lower()
        self.sns_match_mode = "loose" if mm == "loose" else "strict"
        self.jarkviewer = cfg.get("jarkviewer_path") or ""


class _RefCtx:
    """引用块 / 语音引用要用到的解析器（导出某个会话期间有效）。

    * 名字：``displayname`` 有时直接是 wxid（用户报的那个 bug）→ 换成备注/昵称；
    * 图片 / 表情：被引用的是图片/表情时，把对应文件导出后给小图用（同一张图只存一份）；
    * 只有 server_id 的引用（语音回复）→ 回库里捞那一条；
    * ``(日期, 当天第几条)`` 索引 → 页面里精准跳转。
    """

    def __init__(self, exporter, username, tables):
        self.exporter = exporter
        self.store = exporter.store
        self.media = exporter.media
        self.username = username
        self.tables = tables
        self.locs = self.store.table_locations(username, tables)
        self.index = {}
        self._names = {}
        self._looked = {}

    # --- 名字 ---
    def resolve_name(self, value):
        v = (value or "").strip()
        if not v:
            return ""
        if v in self._names:
            return self._names[v]
        out = ""
        if wxcore.looks_like_wxid(v):
            try:
                out = self.store.display_name(v) or ""
            except Exception:
                out = ""
            if wxcore.looks_like_wxid(out):
                out = ""
        else:
            out = v
        self._names[v] = out
        return out

    # --- 图片 / 表情 ---
    def image_url(self, md5, ts=None, declared_len=0, hevc_size=0, thumb_len=0):
        if not self.media or not md5:
            return ""
        try:
            return self.media.export_image(md5, ts=ts, declared_len=declared_len,
                                           hevc_size=hevc_size, thumb_len=thumb_len)
        except Exception:
            return ""

    def sticker_url(self, md5):
        if not self.media or not md5:
            return ""
        try:
            return self.media.export_sticker(md5)
        except Exception:
            return ""

    # --- 只有 svrid 的引用（语音回复） ---
    def ref_lookup(self, svrid):
        svrid = str(svrid or "").strip()
        if not svrid or not svrid.isdigit():
            return None
        if svrid in self._looked:
            return self._looked[svrid]
        out = None
        for path, tname in self.locs:
            conn = self.store.db(path)
            try:
                row = conn.execute(
                    'SELECT local_id, server_id, local_type, sort_seq, real_sender_id, '
                    'create_time, status, message_content, packed_info_data '
                    f'FROM "{tname}" WHERE server_id = ? LIMIT 1', (int(svrid),)).fetchone()
            except Exception:
                row = None
            if not row:
                continue
            try:
                m = render_message(dict(zip(Store.MSG_COLS, row)),
                                   self.store.sender_resolver(conn),
                                   transcript_enabled=False)
            except Exception:
                m = None
            if m is None:
                continue
            info = {"text": "", "image": "", "sticker": "", "who": m.sender or "",
                    "ts": m.timestamp}
            if m.kind == "image":
                info["image"] = (m.extra or {}).get("md5") or ""
                if not info["image"]:
                    info["text"] = "[图片]"
            elif m.kind == "sticker":
                info["sticker"] = m.sticker_md5 or ""
                if not info["sticker"]:
                    info["text"] = "[表情]"
            elif m.kind == "voice":
                info["text"] = m.text or "[语音]"
            elif m.kind == "video":
                info["text"] = m.text or "[视频]"
            else:
                info["text"] = (m.text or "")[:200]
            out = info
            break
        self._looked[svrid] = out
        return out

    # --- 精准跳转索引 ---
    def add(self, sid, key, i, kind=""):
        """登记 server_id → (日期, 当天第几条)。

        同一条消息可能因为“撤回提示行复制了 server_id”而出现两次：优先保留
        真正的消息行，别让引用跳转落到灰色撤回提示上（用户看到的“跳过去又变掉”
        有一部分就是这个）。
        """
        if not sid:
            return
        sid = str(sid)
        old = self.index.get(sid)
        if old is None:
            self.index[sid] = (key, i, kind)
            return
        old_kind = old[2] if len(old) > 2 else ""
        if kind not in ("system", "revoked") and old_kind in ("system", "revoked"):
            self.index[sid] = (key, i, kind)

    def ref_index(self, svrid):
        hit = self.index.get(str(svrid or ""))
        return (hit[0], hit[1]) if hit else None

    def render_ctx(self):
        return RenderCtx(resolve_name=self.resolve_name, image_url=self.image_url,
                         sticker_url=self.sticker_url, ref_lookup=self.ref_lookup,
                         ref_index=self.ref_index)


class Exporter:
    def __init__(self, store: Store, options: ExportOptions, logger=None, progress=None,
                 cancel_event: threading.Event | None = None, file_progress=None):
        self.store = store
        self.opt = options
        self.log = logger or store.log
        self.progress_cb = progress or (lambda *a, **k: None)
        self.file_progress = file_progress
        self.files_written = 0
        self._message_offset = 0
        self._message_total = 0
        self.cancel = cancel_event or threading.Event()
        self.stats = {
            "sessions": 0, "messages": 0, "voices": 0, "voice_fail": 0,
            "transcripts": 0, "revoked": 0, "revoked_recovered": 0, "errors": 0,
            "images": 0, "image_fail": 0, "image_locked": 0, "image_fallback": 0,
            "image_thumb_only": 0,
            "videos": 0, "video_fail": 0, "files": 0, "avatars": 0,
            "avatar_hd": 0, "avatar_fallback": 0,
            "emojis": 0, "emoji_fail": 0, "wxgf": 0, "emoji_wxgf": 0,
            "days": 0, "day_files": 0, "shard_reads": 0,
            "sns_moments": 0, "sns_images": 0, "sns_likes": 0, "sns_comments": 0,
            "sns_live": 0,
        }
        self.media = None
        self._ffmpeg = None
        self._voice_idx = {}
        self._live_sizes = None
        self._hb_covers = {}
        self._fwd_total = 0
        self.chats = []

    # ------------------------------------------------------------------ #
    def _report(self, cur, total, note, stage=""):
        if self.file_progress and stage == "导出会话":
            done = self._message_offset + cur
            total = max(done, self._message_total)
            files = self.files_written + getattr(self.media, "files_written", 0)
            self.file_progress(done, total, note, stage, files)
            return
        try:
            self.progress_cb(cur, total, note, stage)
        except TypeError:
            try:
                self.progress_cb(cur, total, note)
            except Exception:
                pass
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    def run(self):
        opt = self.opt
        os.makedirs(opt.out_dir, exist_ok=True)
        generated_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self._report(0, 1, "扫描消息库", "准备")
        tables = self.store.tables_per_db()
        sessions = [s for s in self.store.sessions if s["username"]]
        if opt.selected:
            wanted = set(opt.selected)
            sessions = [s for s in sessions if s["username"] in wanted]
        todo = []
        for s in sessions:
            path, _tname = self.store.table_location(s["username"], tables)
            if path:
                todo.append(s)
        self.log.info(f"发现 {len(tables)} 个消息库、{len(sessions)} 个会话，"
                      f"可导出 {len(todo)} 个")
        if not todo:
            self.log.warn("没有可导出的会话")
            if opt.sns:
                try:
                    self._export_sns()
                except Exception as exc:
                    self.log.error(f"导出朋友圈失败：{exc}")
            return self.stats

        self.media = wxmedia.MediaResolver(
            self.store, opt.out_dir, logger=self.log,
            export_images=opt.images, export_videos=opt.videos,
            export_files=opt.files, export_avatars=opt.avatars,
            export_emojis=opt.emojis,
            aes_key=opt.aes_key, xor_key=opt.xor_key)
        if opt.voice == "mp3":
            self._ffmpeg = find_ffmpeg()
            if not self._ffmpeg:
                self.log.warn("没找到 ffmpeg，MP3 模式自动退回 WAV")

        self._report(0, 1, "读取撤回记录", "准备")
        recovery = self._load_recovery(tables)
        if recovery:
            self.log.info(f"载入防撤回 / 撤回记录 {len(recovery)} 张表，导出时自动回填原文")

        fmt_label = {"continuous": "连贯连续（一个页面滚动全部）",
                     "single": "单文件"}.get(opt.format, opt.format)
        self.log.info(f"开始导出 {len(todo)} 个会话 → {opt.out_dir}")
        self.log.info(
            f"格式 {fmt_label} · "
            f"语音 {opt.voice} · 转文字 {'开' if opt.transcript else '关'} · "
            f"图片 {'开' if opt.images else '关'} · 视频 {'开' if opt.videos else '关'} · "
            f"表情 {'开' if opt.emojis else '关'} · 头像 {'开' if opt.avatars else '关'}")

        previous = {}
        if opt.incremental or opt.overwrite:
            owner = re.sub(r"^(wxid_[0-9A-Za-z]+)_[0-9a-fA-F]{4}$", r"\1", self.store.wxid or "")
            for version, folder in wxarchive.candidates(opt.out_dir, "session.json"):
                meta = wxarchive.read_json(folder / "session.json")
                if owner and meta.get("self") == owner:
                    previous.setdefault(meta["username"], []).append((version, folder, meta))
        def start_for(username):
            if not opt.overwrite and username in previous:
                meta = previous[username][0][2]
                first = datetime.datetime.fromisoformat(meta["first"]).timestamp()
                last = datetime.datetime.fromisoformat(meta["last"]).timestamp()
                return wxarchive.incremental_start(first, last, opt.since, opt.until)
            return opt.since

        counts = {}
        if self.file_progress:
            for session in todo:
                if self.cancel.is_set():
                    break
                username = session["username"]
                counts[username] = self._count_for(username, tables, start_for(username))
            self._message_total = sum(counts.values())
        used = {entry.casefold() for entry in os.listdir(opt.out_dir)}
        for i, session in enumerate(todo, 1):
            if self.cancel.is_set():
                self.log.warn("导出被用户取消")
                break
            username = session["username"]
            name = self.store.session_name(username)
            self.log.info(f"[{i}/{len(todo)}] {name}")
            try:
                with tempfile.TemporaryDirectory(prefix=".chat-", dir=opt.out_dir) as stage:
                    prior = previous.get(username)
                    if opt.overwrite and not prior:
                        self.log.warn(f"覆盖导出 · {name}：输出目录没有当前账号的此会话归档，跳过")
                        continue
                    if prior:
                        version, folder, old = (wxarchive.select_existing(prior, opt.archive_chooser)
                                                if opt.overwrite else prior[0])
                        if not opt.overwrite:
                            wxarchive.snapshot(folder, stage)
                        else:
                            self.log.info(f"覆盖导出 · {folder} · {fmt_time(opt.since)} 至 {fmt_time(opt.until)}")
                    meta = self._export_chat(session, tables, recovery, generated_at,
                                             stage, name, i, len(todo),
                                             expected=counts.get(username), used=used, since=start_for(username),
                                             archive_format=old["format"] if prior and opt.overwrite else None)
                    if prior and opt.overwrite and not meta and not self.cancel.is_set():
                        for row in wxarchive.archive_records(folder, old):
                            if opt.since <= row["t"] <= opt.until:
                                self.log.info(f"覆盖导出 · 仅见于旧档，已保留：{name} {fmt_time(row['t'])} 消息 {row['sid'] or row['id']}")
                    if meta and not ((opt.incremental or opt.overwrite) and self.cancel.is_set()):
                        if prior:
                            if self.cancel.is_set():
                                break
                            fresh = wxarchive.read_json(Path(stage, "session.json"))
                            meta = wxarchive.merge_chat(folder, Path(stage), old, fresh, opt, generated_at, self.log)
                            if opt.overwrite and not wxarchive.complete_stage(folder, stage, self.cancel):
                                break
                            if self.cancel.is_set():
                                break
                            destination = folder.with_name(meta["folder"])
                            wxarchive.publish(stage, folder, "session.json", version, destination)
                            used.add(destination.name.casefold())
                            self.stats["messages"] += meta["count"] - fresh["count"]
                        else:
                            os.rename(stage, os.path.join(opt.out_dir, meta["folder"]))
                        self.chats.append(meta)
            except Exception as exc:
                self.stats["errors"] += 1
                self.log.error(f"导出 {username} 失败：{exc}")
                import traceback
                self.log.debug(traceback.format_exc())
            self._message_offset += counts.get(username, 0)

        if self.opt.sns and not self.cancel.is_set():
            try:
                self._export_sns()
            except Exception as exc:
                self.stats["errors"] += 1
                self.log.error(f"导出朋友圈失败：{exc}")
                import traceback
                self.log.debug(traceback.format_exc())

        if not self.cancel.is_set():
            self._report(len(todo), len(todo), "写汇总", "收尾")
        report = dict(self.stats, output=opt.out_dir, generated_at=generated_at,
                      format=opt.format, chats=self.chats,
                      media=(self.media.stats if self.media else {}))
        try:
            report_path = "range_export_report.json" if opt.overwrite else "export_report.json"
            with open(os.path.join(opt.out_dir, report_path), "w",
                      encoding="utf-8", newline="\n") as f:
                json.dump(report, f, ensure_ascii=False, indent=1)
        except OSError as exc:
            self.log.warn(f"写 export_report.json 失败：{exc}")

        self.log.ok(
            f"完成：{self.stats['sessions']} 个会话 / {self.stats['messages']} 条消息 / "
            f"{self.stats['day_files']} 个数据文件 / "
            f"语音 {self.stats['voices']} 个（失败 {self.stats['voice_fail']}）/ "
            f"图片 {self.stats['images']} 张 / 视频 {self.stats['videos']} 个 / "
            f"表情 {self.stats['emojis']} 个 / 头像 {self.stats['avatars']} 个 / "
            f"转文字 {self.stats['transcripts']} 条 / "
            f"撤回 {self.stats['revoked']} 条（恢复原文 {self.stats['revoked_recovered']}）")
        if self.stats["image_locked"]:
            self.log.warn(f"有 {self.stats['image_locked']} 张图片因为缺「账号图片密钥」没解开。"
                          "在「聊天记录」页保存已有的图片密钥后重新导出即可。")
        if self.stats["image_fallback"]:
            self.log.info(f"有 {self.stats['image_fallback']} 张图片是从附件目录里按 md5 反查到的"
                          "（hardlink.db 里没登记，但文件确实在本机）。")
        if self.stats["emoji_fail"]:
            self.log.warn(f"有 {self.stats['emoji_fail']} 个表情包在本机缓存里找不到（会显示 [表情]）")
        if not self.cancel.is_set():
            self._report(1, 1, "完成", "收尾")
        return self.stats

    # ------------------------------------------------------------------ #
    def _export_sns(self):
        """导出朋友圈（含点赞 / 评论时间、实况、已删除留存）。"""
        import wxsns
        opt = self.opt
        since = parse_date(opt.sns_since) if opt.sns_since else None
        until = parse_date(opt.sns_until, end=True) if opt.sns_until else None
        self.log.info("开始导出朋友圈")
        self._report(0, 1, "读取朋友圈", "朋友圈")
        stats = wxsns.export_dated_moments(
            self.store, opt.out_dir, logger=self.log,
            progress=self._report, since=since, until=until,
            incremental=opt.sns_incremental, limit=opt.sns_limit, with_images=opt.sns_images,
            with_videos=opt.sns_images, include_deleted=opt.sns_deleted,
            jarkviewer=opt.jarkviewer, cancel_event=self.cancel, file_progress=self.file_progress,
            download_images=opt.sns_download_images,
            download_videos=opt.sns_download_videos,
            download_mode=opt.sns_download_mode,
            confirm_cb=opt.sns_confirm,
            match_mode=opt.sns_match_mode)
        self.stats["sns_moments"] = stats.get("moments", 0)
        self.stats["sns_images"] = stats.get("images", 0)
        self.stats["sns_likes"] = stats.get("likes", 0)
        self.stats["sns_comments"] = stats.get("comments", 0)
        self.stats["sns_live"] = stats.get("live", 0)
        self.stats["sns_downloaded"] = stats.get("downloaded", 0)
        self.log.info(f"朋友圈：{stats.get('moments', 0)} 条 / 图片 {stats.get('images', 0)}"
                      f"（缺 {stats.get('image_fail', 0)}）/ 实况 {stats.get('live', 0)}"
                      f" / 点赞 {stats.get('likes', 0)} / 评论 {stats.get('comments', 0)}"
                      + (f" / 临时下载 {stats.get('downloaded', 0)}"
                         if stats.get("downloaded") else ""))
        if stats.get("download_fail"):
            self.log.warn(f"朋友圈有 {stats['download_fail']} 个原图/原视频下载失败"
                          "（CDN 拒绝或已过期），这些会在页面上标「本机没有」")
        return stats

    # ------------------------------------------------------------------ #
    def _count_for(self, username, tables, since=None):
        """该会话在时间范围内的总条数（合并**所有分片库**，进度条用）。"""
        n = self.store.count_messages_for(
            username, since=since if since is not None else self.opt.since, until=self.opt.until,
            include_system=self.opt.include_system, tables=tables)
        return max(0, n)

    # ------------------------------------------------------------------ #
    def _export_chat(self, session, tables, recovery, generated_at, chat_dir, folder,
                     idx=1, total_sessions=1, expected=None, used=None, since=None, archive_format=None):
        opt = self.opt
        username = session["username"]
        name = self.store.session_name(username)
        group = self.store.is_group(username)
        kind = "群聊" if group else "单聊"

        shards = self.store.table_locations(username, tables)
        approx = self._count_for(username, tables, since) if expected is None else expected
        self._report(0, max(approx, 1), f"{name} · 读取消息", "导出会话")
        if len(shards) > 1:
            self.log.info(f"  {name}：消息分片在 {len(shards)} 个库里（"
                          + "、".join(os.path.basename(p) for p, _t in shards)
                          + f"），合计 {approx} 条")

        tname = msg_table_name(username)
        rec = recovery.get(tname) or {}

        self.media.set_output_dir(chat_dir)
        self.media.set_session(username)
        os.makedirs(os.path.join(chat_dir, "media", "voices"), exist_ok=True)
        avatar = self.media.avatar(username) if self.media else ""
        # 自己发的消息用「自己的头像」，不能拿会话对方的头像顶替。
        # 账号目录名可能带 _f265 后缀，头像/联系人库用的是裸 wxid，优先用裸 id，
        # 避免同一张头像在 media/avatars 里写两份。
        self_bare = re.sub(r"^(wxid_[0-9A-Za-z]+)_[0-9a-fA-F]{4}$",
                           r"\1", self.store.wxid or "")
        self_id = self_bare or (self.store.wxid or "")
        self_avatar = self.media.avatar(self_bare or self.store.wxid) if self.media else ""
        if not self_avatar and self.media:
            for sid in sorted(getattr(self.store, "self_ids", ()) or (), key=len):
                self_avatar = self.media.avatar(sid)
                if self_avatar:
                    break

        # 视角切换要用的成员表：wxid、显示名、头像、是不是本人。
        # 群聊收集所有发过言的成员；单聊再加一个“对方”。导出网页里只用这份数据
        # 切换左右/颜色，不重新读任何消息文件。
        members = {}

        def note_member(m):
            uid = (getattr(m, "sender_user", "") or "").strip()
            if not uid:
                return
            mine = self.store.is_self(uid) or uid == self_id
            key = self_id if mine else uid
            rec = members.get(key)
            if rec is None:
                rec = members[key] = {
                    "id": key,
                    "name": "我" if mine else (m.sender or uid),
                    "self": bool(mine),
                    "avatar": "",
                }
            if not rec.get("avatar"):
                rec["avatar"] = self_avatar if mine else (m.avatar or "")

        fmt = archive_format or opt.format
        continuous = (fmt == "continuous")
        single = (fmt == "single")
        days_dir = os.path.join(chat_dir, "days")
        if continuous:
            os.makedirs(days_dir, exist_ok=True)

        refctx = _RefCtx(self, username, tables)
        renderer = ChatRenderer(group=group, ctx=refctx.render_ctx())
        # 红包“已开封”状态：微信不会改红包消息本身，而是在收到/打开红包时
        # 插一条 local_type=10000 的系统消息，里面的 opendetail 链接带 sendid。
        # 导出前扫一遍系统消息，拿到已开封的 sendid 集合。
        opened_hb = self._opened_hb_ids(username, tables)

        days = {}           # key -> meta（按天 / 单文件）
        day_order = []      # 连续模式：按时间排序的 key
        search_days = []    # 连续模式：每天的搜索文本
        quotes = {}         # server_id -> [[日期, 当天第几条, 发送者, 时间, 摘要], …]
        exported = 0
        last_progress = time.monotonic()
        revoked = 0
        first_ts = last_ts = 0
        transcripts = 0
        sticker_cache = {}

        state = {
            "key": None, "tmp": None, "fh": None, "count": 0,
            "first": 0, "last": 0, "preview": "", "first_record": True, "texts": [], "search": {},
            "revoked": {},
        }

        def part_path(key):
            if continuous:
                return os.path.join(days_dir, key + ".js")
            return os.path.join(chat_dir, ".all.body.tmp")

        def open_part(key):
            state["key"] = key
            state["count"] = 0
            state["first"] = 0
            state["last"] = 0
            state["preview"] = ""
            state["first_record"] = True
            state["texts"] = []
            state["search"] = {}
            state["revoked"] = {}
            state["tmp"] = part_path(key) + ".tmp"
            state["fh"] = open(state["tmp"], "w", encoding="utf-8", newline="\n")
            if continuous:
                state["fh"].write(day_data_head(key))

        def day_meta(key):
            return {
                "key": key, "file": (key + ".html") if not single else "index.html",
                "label": "全部消息" if single else fmt_day(state["first"]),
                "count": state["count"], "first_time": fmt_time(state["first"]),
                "last_time": fmt_time(state["last"]), "preview": state["preview"],
                "t0": int(state["first"] or 0), "t1": int(state["last"] or 0),
            }

        def close_part():
            if state["fh"] is None:
                return
            fh = state["fh"]
            try:
                if continuous:
                    fh.write(DAY_DATA_FOOT)
                fh.close()
            except Exception:
                pass
            state["fh"] = None
            if not state["count"]:
                try:
                    os.remove(state["tmp"])
                except OSError:
                    pass
                return
            key = state["key"]
            meta = day_meta(key)
            if continuous:
                final = part_path(key)
                try:
                    os.replace(state["tmp"], final)
                    self.files_written += 1
                except OSError as exc:
                    if opt.incremental or opt.overwrite:
                        raise
                    self.log.warn(f"  写 {key}.js 失败：{exc}")
                    return
                day_order.append(key)
                search_days.append({"d": key, "t": state["texts"],
                                    **({"s": state["search"]} if state["search"] else {}),
                                    **({"r": state["revoked"]} if state["revoked"] else {})})
                days[key] = meta
                return
            # 单文件：拼 head + body + foot
            final = os.path.join(chat_dir, meta["file"])
            head = day_html_head(
                {"username": username, "name": name, "kind": kind,
                 "day_label": meta["label"], "first": fmt_time(state["first"]),
                 "last": fmt_time(state["last"])},
                key, [], state["count"], generated_at, opt.emoji_html, single=True,
                defaults=opt.defaults,
                members=sorted(members.values(),
                               key=lambda r: (not r.get("self"),
                                              r.get("name") or r.get("id") or "")),
                self_id=self_id)
            try:
                with open(final, "w", encoding="utf-8", newline="\n") as out:
                    out.write(head)
                    with open(state["tmp"], "r", encoding="utf-8") as bf:
                        while True:
                            chunk = bf.read(512 * 1024)
                            if not chunk:
                                break
                            out.write(chunk)
                    out.write("\n" + DAY_HTML_FOOT)
                self.files_written += 1
            finally:
                try:
                    os.remove(state["tmp"])
                except OSError:
                    pass

        if single:
            open_part("all")

        try:
            for m in self.store.iter_messages(
                    username, since=since if since is not None else opt.since, until=opt.until,
                    transcript=opt.transcript, tables=tables):
                if self.cancel.is_set():
                    break
                if not opt.include_system and m.kind == "system":
                    continue
                if m.kind == "revoked":
                    revoked += 1
                    src = rec.get(("local", m.local_id)) or rec.get(("svr", m.server_id))
                    if src:
                        self._apply_recovery(m, src)
                else:
                    src = rec.get(("svr", m.server_id))
                    if m.kind == "system":
                        prior = rec.get(("svr", (m.server_id or 0) - 1)) or {}
                        if (src and src.get("event") in ("restored_other", "self_recall_restored")
                                or prior.get("event") == "recall_blocked"
                                and m.sort_seq == (prior.get("sort_seq") or 0) + 1):
                            m.revoked = True
                    else:
                        if not m.server_id:
                            src = rec.get(("local", m.local_id))
                        if src and src.get("restored"):
                            m.revoked = True
                            m.extra = dict(m.extra or {}, recovered=True,
                                           recovery_source=src["source"])
                            revoked += 1
                if m.transcript:
                    transcripts += 1
                if self.media:
                    self._attach_media(m, sticker_cache)
                ex_now = m.extra if isinstance(m.extra, dict) else {}
                if ex_now.get("type") == 2001 and opened_hb:
                    hb = ex_now.get("hb") if isinstance(ex_now.get("hb"), dict) else {}
                    if str(hb.get("sendid") or "") in opened_hb:
                        m.extra = dict(ex_now, hb_opened=True)
                m.avatar = self.media.avatar(m.sender_user) if self.media else ""
                if not m.avatar and m.sender_user and m.sender_user in self.store.self_ids:
                    m.avatar = self_avatar
                note_member(m)
                if opt.voice != "none" and m.kind == "voice":
                    self._export_voice(username, chat_dir, m)
                    if not getattr(m, "voice_file", ""):
                        # 语音没导出来（本机语音库里也没有这段音频）→ 页面/分析工具
                        # 都能如实标“本机没有”，而不是当成 0 秒语音。
                        m.extra = dict(m.extra if isinstance(m.extra, dict) else {},
                                       media_error="voice")

                if m.timestamp:
                    first_ts = min(first_ts or m.timestamp, m.timestamp)
                    last_ts = max(last_ts, m.timestamp)
                key = day_key(m.timestamp)
                if continuous and key != state["key"]:
                    close_part()
                    open_part(key)
                if state["fh"] is None:
                    open_part(state["key"] or key)
                if state["first_record"]:
                    state["first"] = m.timestamp
                    state["preview"] = (m.text or "").replace("\n", " ").strip()[:80]
                    state["first_record"] = False

                record = wxcore.message_record(m, show_name=group, ctx=refctx.render_ctx())
                piece = json.dumps(record, ensure_ascii=False).replace("</", "<\\/")
                # 反向引用索引：这条消息引用了谁 → quotes[被引用消息的 server_id]
                extra = m.extra if isinstance(m.extra, dict) else {}
                refer = extra.get("refer") if isinstance(extra.get("refer"), dict) else None
                if refer:
                    target = str(refer.get("svrid") or "").strip()
                    if target:
                        snippet = (refer.get("text") or refer.get("content") or "")
                        snippet = wxcore.clean_text(str(snippet)).replace("\n", " ")[:160]
                        quotes.setdefault(target, []).append([
                            state["key"] or key, state["count"], m.sender or "",
                            int(m.timestamp or 0), snippet, record.get("r", 0)])
                refctx.add(m.server_id, state["key"] or key, state["count"], m.kind or "")
                if continuous:
                    state["texts"].append(record.get("x") or "")
                    if record.get("r"):
                        state["revoked"][state["count"]] = 1
                    if "sx" in record:
                        state["search"][state["count"]] = record["sx"]
                if state["count"]:
                    state["fh"].write(",\n")
                state["fh"].write(piece)
                state["count"] += 1
                state["last"] = m.timestamp
                exported += 1
                now = time.monotonic()
                if now - last_progress >= 0.25:
                    self._report(exported, max(approx, exported), f"{name} · {exported} 条",
                                 "导出会话")
                    last_progress = now
        finally:
            close_part()

        # 视角切换的成员表：自己 + 单聊对方（即使一句话没说也要能切过去）
        if not members.get(self_id):
            members[self_id] = {"id": self_id, "name": "我", "self": True,
                                "avatar": self_avatar}
        if not group and username not in members:
            members[username] = {"id": username, "name": name, "self": False,
                                 "avatar": avatar}
        member_list = sorted(
            members.values(),
            key=lambda r: (not r.get("self"), r.get("name") or r.get("id") or ""))

        if not exported:
            self.log.warn(f"  {name}：没有符合条件的消息，跳过")
            return None

        if used is not None:
            date_range = f"{day_key(first_ts)}-{day_key(last_ts)}" if first_ts else ""
            folder = unique_folder(name, username, used, date_range)
        day_list = sorted(days.values(), key=lambda d: d.get("key") or "")
        session_meta = {
            "username": username, "name": name, "folder": folder, "kind": kind,
            "count": exported, "format": fmt,
            "days": len(day_list) if not single else 1,
            "first": fmt_time(first_ts), "last": fmt_time(last_ts),
            "last_short": wxcore.fmt_day_short(last_ts or session.get("last_timestamp") or 0),
            "preview": session.get("summary") or "",
            "avatar": avatar, "shards": len(shards),
            "self": self_id, "members": member_list,
        }

        if continuous:
            with open(os.path.join(chat_dir, "days.js"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write(build_days_js(day_list))
            with open(os.path.join(chat_dir, "search.js"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write(build_search_js(search_days))
            with open(os.path.join(chat_dir, "quotes.js"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write(build_quotes_js(quotes))
            with open(os.path.join(chat_dir, "index.html"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write(continuous_head(
                    {"username": username, "name": name, "kind": kind}, exported,
                    generated_at, day_list[0]["key"] if day_list else "",
                    day_list[-1]["key"] if day_list else "",
                    defaults=opt.defaults, days_count=len(day_list),
                    members=member_list, self_id=self_id))
            session_meta["entry"] = folder + "/index.html"
            self.stats["day_files"] += len(day_list)
            self.stats["days"] += len(day_list)
        else:
            with open(os.path.join(chat_dir, "days.js"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write("window.WX_DAYS = [];\n")
            with open(os.path.join(chat_dir, "quotes.js"), "w", encoding="utf-8",
                      newline="\n") as f:
                f.write(build_quotes_js(quotes))
            session_meta["entry"] = folder + "/index.html"
        self.files_written += 4 if continuous else 2
        self.stats["quote_refs"] = self.stats.get("quote_refs", 0) + sum(
            len(v) for v in quotes.values())

        try:
            with open(os.path.join(chat_dir, "session.json"), "w", encoding="utf-8",
                      newline="\n") as f:
                json.dump(dict(session_meta, days_meta=day_list), f, ensure_ascii=False, indent=1)
            self.files_written += 1
        except OSError:
            if opt.incremental or opt.overwrite:
                raise

        self._report(exported, max(approx, exported), f"{name} · {exported} 条", "导出会话")
        self.stats["sessions"] += 1
        self.stats["messages"] += exported
        self.stats["revoked"] += revoked
        self.stats["transcripts"] += transcripts
        self.stats["shard_reads"] += len(shards)
        detail = {"continuous": f"（连贯模式 · {len(day_order)} 天数据）",
                  "single": "（单文件）"}.get(fmt, "")
        self.log.info(f"  → {folder}{os.sep}index.html{detail}"
                      + f"  {exported} 条"
                      + (f"，撤回 {revoked}" if revoked else "")
                      + (f"，分片 {len(shards)}" if len(shards) > 1 else "")
                      + f"，时间范围 {fmt_time(first_ts)} ~ {fmt_time(last_ts)}")
        return session_meta

    # ------------------------------------------------------------------ #
    def _rel_size(self, rel):
        """导出目录里的相对路径 → 文件字节数（给页面「详细信息」和分析工具用）。"""
        if not rel:
            return 0
        try:
            return os.path.getsize(os.path.join(self.media.out_dir, rel))
        except OSError:
            return 0

    def _opened_hb_ids(self, username, tables):
        """扫描系统消息，收集已开封红包的 sendid。"""
        ids = set()
        try:
            locs = self.store.table_locations(username, tables)
        except Exception:
            return ids
        for path, tname in locs:
            try:
                conn = self.store.db(path)
                rows = conn.execute(
                    f'SELECT message_content FROM "{tname}" '
                    f"WHERE (local_type & 4294967295) = 10000").fetchall()
            except Exception:
                continue
            for (content,) in rows:
                try:
                    raw = wxcore.zdec(content)
                except Exception:
                    continue
                if "opendetail" not in raw:
                    continue
                for m in re.finditer(r"[?&]sendid=(\d+)", raw):
                    ids.add(m.group(1))
        if ids:
            self.log.info(f"  识别到 {len(ids)} 个已开封红包")
        return ids

    def _download_hb_cover(self, url):
        """下载红包封面图（尽量；失败就保持橙色底）。"""
        import urllib.request
        url = wxcore.html.unescape(str(url or "").strip())
        if not url.lower().startswith(("http://", "https://")):
            return b"", ""
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 Chrome/120 Safari/537.36",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read(12 * 1024 * 1024 + 1)
        except Exception as exc:
            self.log.debug(f"  红包封面下载失败：{exc}")
            return b"", ""
        if not data or len(data) > 12 * 1024 * 1024:
            return b"", ""
        if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
                or data[:6] in (b"GIF87a", b"GIF89a") or data[:4] == b"RIFF"):
            return b"", ""
        return data, url

    def _attach_live(self, m, live, key):
        """Recover verified local live video, or use a direct media URL if present."""
        out = dict(live)
        if not self.opt.videos:
            return out
        from wxsns import SnsDownloader, build_motion_photo, _ext_of
        hashes = (live.get("hdmd5"), live.get("md5"))
        base = os.path.join(self.media.account_root, "msg", "video")
        paths = []
        for md5 in filter(None, hashes):
            info = self.media.hardlink.videos.get(md5)
            if info:
                month, _, filename, _ = info
                paths.extend((os.path.join(base, month, filename), os.path.join(base, filename)))
        video_dir = self.media.media_dir("video")
        paths.extend(os.path.join(video_dir, f"{key}_live{ext}")
                     for ext in (".mov", ".mp4", ".m4v"))

        def check(files):
            for path in dict.fromkeys(files):
                try:
                    with open(path, "rb") as f:
                        data = SnsDownloader.verified_video(f.read(), live)
                except OSError:
                    continue
                if data:
                    return data
            return b""

        data = check(paths)
        if not data and any(hashes) and (live.get("hdsize") or live.get("size")):
            if self._live_sizes is None:
                self._live_sizes = {}
                for root, _, files in os.walk(base):
                    for name in files:
                        if not name.lower().endswith((".mp4", ".mov", ".m4v", ".dat")):
                            continue
                        path = os.path.join(root, name)
                        try:
                            self._live_sizes.setdefault(os.path.getsize(path), []).append(path)
                        except OSError:
                            pass
            data = check(path for n in (live.get("hdsize"), live.get("size"))
                         for path in self._live_sizes.get(n, ()))
        if not data and live.get("url") and not self.cancel.is_set():
            data, _, _ = SnsDownloader(self.log, timeout=8).video(
                dict(live, duration=(live.get("dur") or 0) / 1000))
        if not data:
            return out

        ext = _ext_of(data, video=True)
        rel = self.media._write("video", f"{key}_live{ext}", data, overwrite="different")
        if rel:
            out.update(src=rel, plat={"mov": "ios", "mp4": "android"}.get(ext.lstrip("."), "unknown"))
            self.media.stats["videos"] += 1
            if m.image_file and not self.media.thumb_only:
                with open(os.path.join(self.media.out_dir, m.image_file), "rb") as f:
                    motion = build_motion_photo(f.read(), data, live.get("still"))
                if motion:
                    out["motion"] = self.media._write("image", f"{key}_live.jpg", motion,
                                                      overwrite="different")
        return out

    def _attach_record_media(self, m, record):
        """合并转发的聊天记录里的图片：按 fullmd5 / thumbfullmd5 找本机原图。

        用户看到的问题：转发记录里的图片只显示一个 ``[Photo]``。微信把这些图
        的 md5 放在 ``<dataitem>`` 里，所以能像普通图片一样导出 → 网页里显示小图，
        点开是大图（和正常聊天记录的图片是同一套灯箱代码）。
        """
        cache = getattr(self, "_fwd_cache", None)
        if cache is None:
            self._fwd_cache = cache = {}
        total = [0]

        def attach(items, depth=0):
            out = []
            for it in items or []:
                if not isinstance(it, dict):
                    out.append(it)
                    continue
                item = dict(it)
                if int(item.get("ty") or 0) in (2, 3) and not item.get("i"):
                    rel = ""
                    for md5 in (item.get("md5"), item.get("tmd5")):
                        md5 = str(md5 or "").lower()
                        if not md5:
                            continue
                        if md5 in cache:
                            rel = cache[md5]
                        else:
                            try:
                                rel = self.media.export_image(
                                    md5, ts=m.timestamp,
                                    declared_len=int(item.get("size") or 0))
                            except Exception:
                                rel = ""
                            cache[md5] = rel
                        if rel:
                            break
                    if rel:
                        item["i"] = rel
                        item["s"] = self._rel_size(rel)
                        total[0] += item["s"]
                    else:
                        item["miss"] = 1
                if isinstance(item.get("rec"), dict) and depth < 3:
                    sub = dict(item["rec"])
                    sub["items"] = attach(sub.get("items") or [], depth + 1)
                    item["rec"] = sub
                out.append(item)
            return out

        items = attach(record.get("items") or [])
        out = dict(record)
        out["items"] = items
        self._fwd_total = total[0]
        return out

    def _attach_media(self, m: Message, sticker_cache=None):
        extra = m.extra if isinstance(m.extra, dict) else {}
        key = _media_key(m)
        patch = {}
        self._fwd_total = 0
        try:
            if m.kind == "image":
                md5 = (extra.get("md5") or "").lower()
                def _num(v):
                    try:
                        return int(v or 0)
                    except (TypeError, ValueError):
                        return 0
                m.image_file = self.media.export_image(
                    md5, ts=m.timestamp, declared_len=_num(extra.get("length")),
                    hevc_size=_num(extra.get("hevc_mid_size")),
                    thumb_len=_num(extra.get("cdnthumblength")))
                m.image_full = m.image_file
                if m.image_file:
                    patch["media_size"] = self._rel_size(m.image_file)
                    # 图片宽高写进网页：懒加载时先占位，不会把跳转目标顶跑
                    try:
                        iw, ih = getattr(self.media, "last_image_size", (0, 0))
                    except Exception:
                        iw, ih = 0, 0
                    if iw > 0 and ih > 0:
                        patch["img_w"], patch["img_h"] = int(iw), int(ih)
                    if getattr(self.media, "thumb_only", False):
                        patch["thumb_only"] = True
                elif self.media.last_error:
                    patch["media_error"] = self.media.last_error
                live = extra.get("live")
                if isinstance(live, dict):
                    patch["live"] = self._attach_live(m, live, key)
            elif m.kind == "app" and int(extra.get("type") or 0) == 2001:
                hb = extra.get("hb") if isinstance(extra.get("hb"), dict) else {}
                side = "sender" if m.sender == "我" else "receiver"
                urls = list(dict.fromkeys(filter(None, [
                    hb.get(side + "c2cshowsourceurl"), *(hb.get("cover_urls") or [])])))
                if urls:
                    patch["hb_bg_url"] = urls[0]
                for url in urls:
                    if self.cancel.is_set():
                        break
                    if url not in self._hb_covers:
                        if len(self._hb_covers) >= 8:
                            self._hb_covers.pop(next(iter(self._hb_covers)))
                        self._hb_covers[url] = self._download_hb_cover(url)
                    data, used_url = self._hb_covers[url]
                    if not data:
                        continue
                    ext = wxmedia.sniff_ext(data, default=".jpg")
                    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                        ext = ".jpg"
                    rel = self.media._write("image", f"hb_{key}{ext}", data)
                    if rel:
                        patch["hb_bg"] = rel
                        patch["hb_bg_url"] = used_url
                        self.stats["hb_covers"] = self.stats.get("hb_covers", 0) + 1
                    break
            elif m.kind == "card":
                card = extra.get("card") if isinstance(extra.get("card"), dict) else {}
                user = str(card.get("username") or "").strip()
                rel = ""
                if user:
                    rel = self.media.avatar(user)
                if not rel:
                    url = str(card.get("bigheadimgurl") or card.get("smallheadimgurl") or "")
                    if url:
                        try:
                            data = self.media.avatars._download(user or url, url)
                            if data:
                                ext = wxmedia.sniff_ext(data, default=".jpg")
                                if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                                    ext = ".jpg"
                                name = hashlib.md5((user or url).encode(
                                    "utf-8", "replace")).hexdigest() + ext
                                rel = self.media._write("avatar", name, data,
                                                        overwrite="if_larger")
                        except Exception:
                            rel = ""
                if rel:
                    patch["card_avatar"] = rel
            elif m.kind == "video":
                m.video_file = self.media.export_video(
                    extra.get("md5"), extra.get("newmd5"), extra.get("rawmd5"), key)
                if m.video_file:
                    m.video_thumb = self.media.video_thumb(
                        extra.get("md5"), extra.get("newmd5"), extra.get("rawmd5"), key)
                    patch["media_size"] = self._rel_size(m.video_file)
                else:
                    patch["media_error"] = "video"
            elif m.kind == "sticker":
                md5 = (m.sticker_md5 or extra.get("md5") or "").lower()
                if md5 and sticker_cache is not None and md5 in sticker_cache:
                    m.sticker_file = sticker_cache[md5]
                elif md5:
                    m.sticker_file = self.media.export_sticker(md5)
                    if sticker_cache is not None:
                        sticker_cache[md5] = m.sticker_file
                if m.sticker_file:
                    patch["media_size"] = self._rel_size(m.sticker_file)
                else:
                    patch["media_error"] = "sticker"
            elif m.kind == "app" and extra.get("md5") and extra.get("type") in (6, 74):
                m.file_path = self.media.export_file(extra["md5"], key)
                m.file_name = extra.get("title") or ""
                if m.file_path:
                    patch["media_size"] = self._rel_size(m.file_path)
            record = extra.get("record")
            if m.kind == "app" and isinstance(record, dict) and record.get("items"):
                patch["record"] = self._attach_record_media(m, record)
                if self._fwd_total:
                    patch["media_size"] = self._fwd_total
        except Exception as exc:
            self.log.debug(f"  媒体导出失败 local_id={m.local_id}: {exc}")
        if patch:
            m.extra = dict(extra, **patch)
        if self.media:
            st = self.media.stats
            self.stats["images"] = st["images"]
            self.stats["image_fail"] = st["image_fail"]
            self.stats["image_locked"] = st["image_locked"]
            self.stats["image_fallback"] = st.get("image_fallback", 0)
            self.stats["image_thumb_only"] = st.get("image_thumb_only", 0)
            self.stats["videos"] = st["videos"]
            self.stats["video_fail"] = st["video_fail"]
            self.stats["files"] = st["files"]
            self.stats["avatars"] = st["avatars"]
            self.stats["avatar_hd"] = st.get("avatar_hd", 0)
            self.stats["avatar_fallback"] = st.get("avatar_fallback", 0)
            self.stats["emojis"] = st.get("emojis", 0)
            self.stats["emoji_fail"] = st.get("emoji_fail", 0)
            self.stats["wxgf"] = st.get("wxgf", 0)
            self.stats["emoji_wxgf"] = st.get("emoji_wxgf", 0)

    # ------------------------------------------------------------------ #
    def _apply_recovery(self, m: Message, src):
        """把缓存的原始消息回填到这条撤回消息上。"""
        row = {
            "local_id": src.get("local_id"), "server_id": src.get("server_id"),
            "local_type": src.get("local_type"), "sort_seq": src.get("sort_seq"),
            "real_sender_id": src.get("real_sender_id"), "create_time": src.get("create_time"),
            "status": src.get("status"), "message_content": src.get("message_content"),
            "packed_info_data": src.get("packed_info_data"),
        }
        try:
            orig = render_message(row, None, transcript_enabled=self.opt.transcript)
        except Exception:
            return
        if not orig.text:
            return
        m.kind = orig.kind if orig.kind not in ("revoked", "system") else "text"
        m.text = orig.text
        m.base_type = orig.base_type
        m.voice_length_ms = orig.voice_length_ms
        m.transcript = orig.transcript
        m.sticker_md5 = getattr(orig, "sticker_md5", "")
        m.sticker_kind = getattr(orig, "sticker_kind", "")
        m.original_text = ""
        m.extra = dict(orig.extra or {}, recovered=True,
                       recovery_source=src.get("source", ""))
        self.stats["revoked_recovered"] += 1

    # ------------------------------------------------------------------ #
    def _voice_ctx(self, username, chat_dir):
        idx = self._voice_idx.get(username)
        if idx is None:
            idx = self.store.voice_index(username)
            self._voice_idx[username] = idx
            if not idx.get("dbs"):
                self.log.warn(f"  语音库中没有 {username} 的音频（语音会留空）")
        d = os.path.join(chat_dir, "media", "voices")
        os.makedirs(d, exist_ok=True)
        return {"idx": idx, "dir": d}

    def _export_voice(self, username, chat_dir, m: Message):
        ctx = self._voice_ctx(username, chat_dir)
        idx = ctx["idx"]
        pair = idx["svr"].get(m.server_id) or idx["local"].get(m.local_id)
        if not pair:
            self.stats["voice_fail"] += 1
            return
        db_path, rowid = pair
        try:
            blob = self.store.voice_blob(db_path, rowid)
        except Exception as exc:
            self.stats["voice_fail"] += 1
            self.log.debug(f"  读语音失败 local_id={m.local_id}: {exc}")
            return
        if not blob:
            self.stats["voice_fail"] += 1
            return
        stamp = datetime.datetime.fromtimestamp(m.timestamp or 0).strftime("%Y%m%d_%H%M%S")
        base = f"v_{stamp}_{_media_key(m)}"
        wav_path = os.path.join(ctx["dir"], base + ".wav")
        tmp = wav_path + ".part"
        wrote_wav = wrote_mp3 = False
        try:
            if not os.path.exists(wav_path):
                seconds = wxcore.decode_silk_to_wav(blob, tmp)
                os.replace(tmp, wav_path)
                wrote_wav = True
                # 少数消息 XML 没给 voicelength：用解码出的 WAV 时长补上，
                # 这样网页里每条语音最右侧都能显示灰色秒数。
                if not m.voice_length_ms and seconds:
                    m.voice_length_ms = int(round(float(seconds) * 1000))
        except Exception as exc:
            self.stats["voice_fail"] += 1
            self.log.debug(f"  语音解码失败 local_id={m.local_id}: {exc}")
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return
        if not m.voice_length_ms and os.path.exists(wav_path):
            # 老导出目录里 WAV 已存在、消息 XML 又没 voicelength 时，从 WAV 头补时长。
            try:
                import wave
                with wave.open(wav_path, "rb") as w:
                    rate = w.getframerate() or 1
                    m.voice_length_ms = int(round(w.getnframes() * 1000.0 / rate))
            except Exception:
                pass
        final = wav_path
        if self.opt.voice == "mp3":
            if not self._ffmpeg:
                self._ffmpeg = find_ffmpeg()
            if self._ffmpeg:
                mp3_path = os.path.join(ctx["dir"], base + ".mp3")
                try:
                    if not os.path.exists(mp3_path):
                        tmp_mp3 = mp3_path + ".part"
                        wav_to_mp3(wav_path, tmp_mp3, self._ffmpeg)
                        os.replace(tmp_mp3, mp3_path)
                        wrote_mp3 = True
                    try:
                        os.remove(wav_path)
                    except OSError:
                        pass
                    final = mp3_path
                except Exception as exc:
                    self.log.debug(f"  转 MP3 失败，保留 WAV：{exc}")
        m.voice_file = f"media/voices/{os.path.basename(final)}"
        self.files_written += int(wrote_mp3 or (final == wav_path and wrote_wav))
        self.stats["voices"] += 1
    # ------------------------------------------------------------------ #
    def _load_recovery(self, tables):
        """
        收集可回填的原始消息：
        1) 我们自己的防撤回缓存 _wrg_anti_revoke_cache（最可靠）
        2) 微信自己的 alpha_message_recall_v1（删/撤时微信自己留的副本）
        """
        out = {}
        for path in tables:
            try:
                conn = self.store.db(path)
            except Exception:
                continue
            try:
                rows = conn.execute(
                    "SELECT tbl, local_id, server_id, local_type, sort_seq, real_sender_id, "
                    "create_time, status, CAST(message_content AS BLOB), packed_info_data, event "
                    "FROM _wrg_anti_revoke_cache"
                ).fetchall()
                for r in rows:
                    tbl, local_id, server_id = r[0], r[1], r[2]
                    d = out.setdefault(tbl, {})
                    src = {
                        "local_id": local_id, "server_id": server_id, "local_type": r[3],
                        "sort_seq": r[4], "real_sender_id": r[5], "create_time": r[6],
                        "status": r[7], "message_content": r[8], "packed_info_data": r[9],
                        "source": "防撤回缓存",
                        "event": r[10],
                        "restored": r[10] in ("recall_blocked", "restored_other",
                                               "self_recall_restored", "restored"),
                    }
                    local_key = ("local", local_id)
                    if src["restored"] or local_key not in d:
                        d[local_key] = src
                    if server_id:
                        key = ("svr", server_id)
                        if src["restored"] or key not in d:
                            d[key] = src
            except Exception:
                pass  # 没装防撤回就没有这张表，正常
            try:
                cols = [c[1] for c in conn.execute("PRAGMA table_info(alpha_message_recall_v1)")]
                if cols:
                    rows = conn.execute(
                        "SELECT source_table, local_id, server_id, source_type, sent_at, sender, "
                        "message_content, packed_info_data, confirmation FROM alpha_message_recall_v1"
                    ).fetchall()
                    for r in rows:
                        tbl = r[0]
                        if not tbl:
                            continue
                        d = out.setdefault(tbl, {})
                        src = {
                            "local_id": r[1], "server_id": r[2], "local_type": r[3],
                            "sort_seq": 0, "real_sender_id": r[5], "create_time": r[4],
                            "status": 2, "message_content": r[6], "packed_info_data": r[7],
                            "source": "微信本地撤回记录",
                        }
                        d.setdefault(("local", r[1]), src)
                        if r[2]:
                            d.setdefault(("svr", r[2]), src)
            except Exception:
                pass
        return out


def parse_date(text: str, end=False):
    """'2026-08-01' → unix 秒；end=True 时取当天 23:59:59。"""
    if not text:
        return None
    text = str(text).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            dt = datetime.datetime.strptime(text, fmt)
            if "%H" not in fmt and end:
                dt = dt.replace(hour=23, minute=59, second=59)
            return int(dt.timestamp())
        except ValueError:
            continue
    raise ValueError(f"看不懂的日期：{text}（用 2026-08-01 这种格式）")

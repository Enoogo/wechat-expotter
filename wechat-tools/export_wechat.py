# -*- coding: utf-8 -*-
"""
export_wechat.py — 微信聊天记录导出（命令行入口）

用法示例：
    .\\run.ps1                                        # 用默认设置导出
    .\\run.ps1 -Voice mp3                            # 语音转 mp3（不限制每个会话条数）
    python export_wechat.py --list                    # 只列会话
    python export_wechat.py --since 2026-01-01 --until 2026-03-01 --voice none
    python export_wechat.py --session wxid_xxx --out D:\\out
    python export_wechat.py --find-image-key          # 提取图片 AES 密钥（需微信在跑）
    python export_wechat.py --no-images --no-videos   # 只导文字/语音/头像
    python export_wechat.py --files                   # 连聊天里的附件一起导出

图形界面：双击 gui.cmd
"""
from __future__ import annotations

import os
import sys
import argparse
import datetime

import wxcore
import wxmedia
import wxexport


def build_parser():
    cfg = wxcore.load_config()
    ap = argparse.ArgumentParser(
        description="导出微信 4.x 本地聊天记录（文本 / 语音 / 图片 / 视频 / 表情 / 头像 / 防撤回）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--data-root", default=cfg.get("data_root") or wxcore.DEFAULT_DATA_ROOT,
                    help="微信数据根目录（xwechat_files）")
    ap.add_argument("--account", default=cfg.get("account") or None,
                    help="账号 wxid（默认取最近活跃的账号）")
    ap.add_argument("--out", default=cfg.get("out_dir") or os.path.join(os.path.expanduser("~"), "WeChatExport"),
                    help="输出目录（每个会话一个子文件夹）")
    ap.add_argument("--format", default=cfg.get("format", "continuous"),
                    choices=["continuous", "single"],
                    help="网页格式：continuous=连贯滚动（默认，一个 index.html 滚完全部）；"
                         "single=一个会话一个 html。按天拆分已取消（底层 days/*.js 结构保留）")
    ap.add_argument("--since", default=None, help="起始日期，如 2026-01-01")
    ap.add_argument("--until", default=None, help="结束日期，如 2026-03-01")
    ap.add_argument("--voice", default="wav", choices=["none", "wav", "mp3"],
                    help="语音导出方式：none 不导 / wav / mp3（需要 ffmpeg）")
    ap.add_argument("--no-transcript", action="store_true", help="不导出微信自带的语音转文字")
    ap.add_argument("--no-images", action="store_true", help="不导出图片")
    ap.add_argument("--no-videos", action="store_true", help="不导出视频")
    ap.add_argument("--no-avatars", action="store_true", help="不导出头像")
    ap.add_argument("--no-emojis", action="store_true", help="不导出表情包/自定义表情")
    ap.add_argument("--files", action="store_true", help="同时导出聊天里的文件（默认不导）")
    ap.add_argument("--image-key", default=None,
                    help="图片 V2 加密的 16 位 AES 密钥（使用你已有的图片密钥）")
    ap.add_argument("--session", action="append", default=None,
                    help="只导出指定会话 username（可重复）")
    ap.add_argument("--list", action="store_true", help="只列出会话，不导出")
    ap.add_argument("--key-file", default=None, help="key.txt 路径")
    ap.add_argument("--no-moments", action="store_true", help="不导出朋友圈")
    ap.add_argument("--moments-only", action="store_true",
                    help="只导出朋友圈（不动聊天记录）")
    ap.add_argument("--sns-since", default=None, help="朋友圈起始日期，如 2026-01-01")
    ap.add_argument("--sns-until", default=None, help="朋友圈结束日期")
    ap.add_argument("--sns-limit", type=int, default=None, help="朋友圈最多导出多少条")
    ap.add_argument("--sns-download", default=None, choices=["none", "images", "videos", "all"],
                    help="本机没有的朋友圈媒体要不要临时去 CDN 下载："
                         "none 都不下 / images 只下原图 / videos 只下原视频 / all 都下（默认按 config）")
    ap.add_argument("--sns-download-mode", default=None, choices=["all", "ask"],
                    help="下载方式：all=拉取全部（命令行没有界面，ask 等同 none）")
    ap.add_argument("--sns-match", default=None, choices=["strict", "loose"],
                    help=argparse.SUPPRESS)
    ap.add_argument("--time-format", default=None,
                    help="网页里发送时间的格式（strftime 编码），默认 "
                         "'%%H:%%M:%%S %%Y-%%m-%%d %%a' = 23:57:34 2026-07-08 Wed")
    ap.add_argument("--quiet", action="store_true", help="少打印")
    return ap


def _sns_download_flags(args):
    """--sns-download → (下原图, 下原视频)。没给就按 config.json。"""
    cfg = wxcore.load_config()
    want = args.sns_download
    if not want:
        return bool(cfg.get("sns_download_images", False)), bool(
            cfg.get("sns_download_videos", True))
    return ("images" in (want, "all"), "videos" in (want, "all"))


def main(argv=None):
    wxcore._nostdout()
    args = build_parser().parse_args(argv)
    log = wxcore.Logger("export", echo=not args.quiet)
    log.info("=" * 68)
    log.info("微信聊天记录导出 v4.0（文本 / 语音 / 图片 / 视频 / 头像；自动合并分片库）")
    try:
        since = wxexport.parse_date(args.since)
        until = wxexport.parse_date(args.until, end=True)
    except ValueError as exc:
        log.error(str(exc))
        return 2
    if since and until and since > until:
        log.error("--since 比 --until 还晚，检查一下日期")
        return 2
    try:
        sns_since = wxexport.parse_date(args.sns_since)
        sns_until = wxexport.parse_date(args.sns_until, end=True)
    except ValueError as exc:
        log.error(str(exc))
        return 2
    if sns_since and sns_until and sns_since > sns_until:
        log.error("--sns-since 比 --sns-until 还晚，检查一下日期")
        return 2

    try:
        store = wxcore.Store(args.data_root, key_file=args.key_file, account=args.account, logger=log)
    except Exception as exc:
        log.error(f"打开微信数据库失败：{exc}")
        return 2

    try:
        if args.list:
            counts = store.count_messages([s["username"] for s in store.sessions])
            print(f"{'条数':>8}  {'最后消息':<19}  {'类型':<4}  会话")
            for s in store.sessions:
                kind = "群聊" if store.is_group(s["username"]) else "单聊"
                last = wxcore.fmt_time(s.get("last_timestamp") or 0)
                print(f"{counts.get(s['username'], 0):>8}  {last:<19}  {kind:<4}  "
                      f"{store.session_name(s['username'])}  <{s['username']}>")
            return 0

        if args.image_key:
            try:
                wxmedia.set_aes_key(args.image_key, store.wxid)
                log.info("已保存手动填写的图片 AES 密钥")
            except ValueError as exc:
                log.error(str(exc))
                return 2

        def progress(cur, total, note, stage=""):
            if total and not args.quiet:
                print(f"\r[{stage or '导出'}] {cur}/{total}  {note[:44]:<44}", end="", flush=True)

        if args.moments_only:
            import wxsns
            dl_images, dl_videos = _sns_download_flags(args)
            log.info("只导出朋友圈 …")
            stats = wxsns.export_dated_moments(
                store, args.out, logger=log,
                progress=progress,
                since=sns_since, until=sns_until,
                limit=args.sns_limit or 0,
                download_images=dl_images, download_videos=dl_videos,
                download_mode="all",
                match_mode=args.sns_match or None)
            log.ok(f"朋友圈 {stats.get('moments', 0)} 条 · 图片 {stats.get('images', 0)}"
                   f"（本机没有 {stats.get('image_fail', 0)}）· 视频 {stats.get('videos', 0)}"
                   f"（本机没有 {stats.get('video_fail', 0)}）"
                   + (f" · 临时下载 {stats.get('downloaded', 0)}"
                      if stats.get("downloaded") else "")
                   + f" · 点赞 {stats.get('likes', 0)} · 评论 {stats.get('comments', 0)}")
            return 0

        if args.time_format:
            wxcore.save_config({"html_time_format": args.time_format})
        else:
            args.time_format = wxcore.time_format()

        dl_images, dl_videos = _sns_download_flags(args)
        opt = wxexport.ExportOptions(
            out_dir=args.out,
            since=since,
            until=until,
            voice=args.voice,
            transcript=not args.no_transcript,
            selected=args.session,
            images=not args.no_images,
            videos=not args.no_videos,
            avatars=not args.no_avatars,
            emojis=not args.no_emojis,
            files=args.files,
            format=args.format,
            sns=not args.no_moments,
            sns_since=args.sns_since, sns_until=args.sns_until,
            sns_limit=args.sns_limit,
            sns_download_images=dl_images,
            sns_download_videos=dl_videos,
            sns_download_mode="all",
            sns_match_mode=args.sns_match,
        )
        log.info(f"输出目录：{os.path.abspath(opt.out_dir)}")
        log.info(f"网页格式：{'连贯连续' if opt.format == 'continuous' else '单文件'}")
        if since or until:
            log.info(f"时间范围：{wxcore.fmt_time(since) if since else '不限'} ~ "
                     f"{wxcore.fmt_time(until) if until else '不限'}")

        exporter = wxexport.Exporter(store, opt, logger=log, progress=progress)
        stats = exporter.run()
        if not args.quiet:
            print()
        return 0 if not stats["errors"] else 1
    finally:
        store.close()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())

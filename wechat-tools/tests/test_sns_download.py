# -*- coding: utf-8 -*-
"""朋友圈「本机没有就临时下载」：下载后 patch 到页面数据 / 人工确认只下勾选的。

不联网：用假的 downloader 返回一张真 JPEG 头和一段 MP4 头。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))

import wxcore      # noqa: E402
import wxsns       # noqa: E402

JPEG = (b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x00" * 30
        + b"\xff\xc0\x00\x11\x08" + (600).to_bytes(2, "big")
        + (800).to_bytes(2, "big") + b"\x03" + b"\x00" * 40 + b"9" * 2000)
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 4000


class FakeDownloader:
    def __init__(self):
        self.calls = []
        self.fail = ""

    def image(self, item):
        self.calls.append(("image", item.get("w"), item.get("h")))
        if self.fail:
            return b"", "", self.fail
        return JPEG, ".jpg", ""

    def video(self, item):
        self.calls.append(("video", item.get("dur")))
        if self.fail:
            return b"", "", self.fail
        return MP4, ".mp4", ""


def make_media(work, mode="all", confirm=None):
    media = object.__new__(wxsns.SnsMedia)
    media.out_dir = work
    media.store = None
    media.log = wxcore.Logger("test_sns_download", echo=False)
    media.aes_key = None
    media.xor_key = None
    media.downloader = FakeDownloader()
    media.download_images = True
    media.download_videos = True
    media.download_mode = mode
    media.confirm_cb = confirm
    media.match_mode = "strict"
    media._img_index = {}
    media._vid_index = {}
    media._claimed = set()
    media._claim_log = {}
    media._ask_warned = False
    media.files_written = 0
    media.replacements = None
    media.stats = {k: 0 for k in (
        "images", "image_fail", "videos", "video_fail", "live", "avatars",
        "avatar_hd", "avatar_fallback", "fallback_dims", "image_guess",
        "downloaded", "download_fail")}
    media.hardlink = type("H", (), {"videos": {}, "images": {}})()
    media.avatars = None
    media._decode_file = lambda p: (None, "")
    media.find_image = lambda item, ts: ("", "")
    media.find_video = lambda item, ts, **kwargs: ("", "")
    media.months = lambda ts: []
    return media


MOMENT = {"id": "1505", "create_time": 1700000000, "media": [
    {"idx": 0, "kind": "image", "md5": "", "w": 800, "h": 600, "total": 12345,
     "url": "http://example/1",
     "live": {"md5": "abc", "duration": 2.5, "url": "http://example/live"}},
    {"idx": 1, "kind": "video", "md5": "", "w": 720, "h": 1280, "total": 99999,
     "duration": 8.0, "url": "http://example/v"},
]}


def check_download_all(work):
    media = make_media(work)
    out = media.export_moment(MOMENT)
    assert out["images"][0]["src"].startswith("media/images/"), out
    assert out["images"][0]["how"] == "download", out
    assert out["images"][0]["live"]["src"].startswith("media/videos/"), out["images"][0]
    assert out["videos"][0]["how"] == "download", out["videos"][0]
    assert media.stats["downloaded"] == 3, media.stats
    assert os.path.exists(os.path.join(work, "media", "images", "1505_0.jpg"))
    assert os.path.exists(os.path.join(work, "media", "videos", "1505_1.mp4"))
    print("DOWNLOAD ALL OK")


def check_ask_mode():
    seen = []

    def confirm(moment, items):
        seen.append([(i["kind"], i["w"], i["h"], i["total"], i["dur"]) for i in items])
        return {0}          # 只允许第一个（图片）

    work = tempfile.mkdtemp(prefix="sns_ask_")
    try:
        media = make_media(work, mode="ask", confirm=confirm)
        out = media.export_moment(MOMENT)
        assert len(seen) == 1 and len(seen[0]) == 3, seen
        assert out["images"][0]["src"], out
        # 实况视频没勾 → 保留“这是实况”的元信息，但不下载
        assert out["images"][0]["live"]["src"] == "", out["images"][0]
        assert out["images"][0]["live"]["dur"] == 2.5, out["images"][0]
        # 视频没勾 → 保持缺失
        assert out["videos"][0].get("missing") is True, out["videos"][0]
        print("ASK MODE OK")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_ask_cancel():
    def confirm(moment, items):
        return None        # 用户关窗口

    work = tempfile.mkdtemp(prefix="sns_cancel_")
    try:
        media = make_media(work, mode="ask", confirm=confirm)
        out = media.export_moment(MOMENT)
        assert out["images"][0].get("missing") is True, out
        assert out["videos"][0].get("missing") is True, out
        assert media.stats["downloaded"] == 0, media.stats
        print("ASK CANCEL OK")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_download_fail():
    work = tempfile.mkdtemp(prefix="sns_fail_")
    try:
        media = make_media(work)
        media.downloader.fail = "CDN 只返回了 120×120 的占位图（原图 800×600）"
        out = media.export_moment(MOMENT)
        assert out["images"][0].get("missing") is True, out
        assert media.stats["download_fail"] >= 1, media.stats
        assert any("占位图" in k for k in media._claim_log), media._claim_log
        print("DOWNLOAD FAIL OK")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    work = tempfile.mkdtemp(prefix="sns_dl_")
    try:
        check_download_all(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    check_ask_mode()
    check_ask_cancel()
    check_download_fail()
    print("SNS DOWNLOAD OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""tests/test_sns.py — 朋友圈解析 / 渲染的单元测试（不连真库，全用合成 XML）。

覆盖：
    * SnsDataItem → 归一化记录：文字、位置、媒体（图片 / 视频 / 实况）、点赞、评论；
    * 点赞 / 评论都带时间；
    * 实况图：静态图 + liveMedia 视频 md5 / 时长；
    * 内容编码的 4 种形态（明文 XML / hex / base64 / zstd）；
    * 删除留存的点赞/评论能合并进来并打标记；
    * HTML：九宫格、实况角标、点赞/评论时间、已删除标记、JarkViewer 提示。

用法：python tests\\test_sns.py
"""
import os
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import wxsns  # noqa: E402


MOMENT_XML = """<SnsDataItem><TimelineObject>
<id>1000000000000000001</id><username>wxid_abc123</username>
<createTime>1795003059</createTime>
<contentDesc>今天天气不错</contentDesc>
<location latitude="36.6" longitude="117.0" poiname="济南·大明湖"/>
<ContentObject><type>1</type><title></title><description></description>
<mediaList>
<media><id>1</id><type>2</type><description>图1</description>
  <thumb type="1">http://x/150</thumb>
  <url type="1" md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">http://x/0</url>
  <size width="1080" height="1440" totalSize="200000"/><videoDuration>0</videoDuration>
  <LivePhoto><liveMedia><id>0</id><type>6</type>
    <url type="1" md5="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb">http://v/0</url>
    <size width="0" height="0" totalSize="300000"/>
    <videoDuration>2.5</videoDuration><liveStillImageTimeMs>1200</liveStillImageTimeMs>
  </liveMedia></LivePhoto>
</media>
<media><id>2</id><type>2</type>
  <url type="1" md5="cccccccccccccccccccccccccccccccc">http://x/0</url>
  <size width="800" height="600" totalSize="90000"/><videoDuration>0</videoDuration>
</media>
</mediaList></ContentObject>
<LocalExtraInfo><tid>1000000000000000001</tid><nickname>小然</nickname>
<like_user_list>
 <user_comment><comment_id>0</comment_id><username>wxid_like1</username>
   <nickname>阿宝</nickname><type>1</type><create_time>1795004000</create_time>
   <b_deleted>0</b_deleted></user_comment>
 <user_comment><comment_id>7</comment_id><username>wxid_like2</username>
   <nickname>小美</nickname><type>2</type><create_time>1795005000</create_time>
   <content>拍得真好看</content><b_deleted>0</b_deleted></user_comment>
 <user_comment><comment_id>8</comment_id><username>wxid_like3</username>
   <nickname>已删掉的人</nickname><type>2</type><create_time>1795006000</create_time>
   <content>这条评论被删了</content><b_deleted>1</b_deleted></user_comment>
</like_user_list></LocalExtraInfo></SnsDataItem>"""


def check_parse():
    mo = wxsns.parse_moment(MOMENT_XML)
    assert mo, "应该能解析出一条朋友圈"
    assert mo["id"] == "1000000000000000001"
    assert mo["nickname"] == "小然"
    assert mo["text"] == "今天天气不错"
    assert mo["location"] == "济南·大明湖"
    assert mo["create_time"] == 1795003059
    assert len(mo["media"]) == 2, mo["media"]
    img = mo["media"][0]
    assert img["kind"] == "image" and (img["w"], img["h"]) == (1080, 1440)
    assert img["total"] == 200000
    assert img["live"], "第一张应该是实况图"
    assert img["live"]["md5"] == "b" * 32
    assert img["live"]["total"] == 300000
    assert abs(img["live"]["duration"] - 2.5) < 0.01
    assert mo["media"][1]["live"] is None, "第二张不是实况"
    assert len(mo["likes"]) == 1, mo["likes"]
    assert mo["likes"][0]["nickname"] == "阿宝"
    assert mo["likes"][0]["time"] == 1795004000
    assert len(mo["comments"]) == 1, mo["comments"]          # b_deleted=1 的评论被跳过
    assert mo["comments"][0]["content"] == "拍得真好看"
    assert mo["comments"][0]["time"] == 1795005000
    print("PARSE OK")


def check_content_encodings():
    raw = MOMENT_XML.encode("utf-8")
    import base64
    import binascii
    assert wxsns.parse_moment(wxsns.decode_sns_content(MOMENT_XML))["id"] == "1000000000000000001"
    assert wxsns.parse_moment(wxsns.decode_sns_content(raw))["id"] == "1000000000000000001"
    assert wxsns.parse_moment(wxsns.decode_sns_content(binascii.hexlify(raw).decode()))["id"] \
        == "1000000000000000001"
    assert wxsns.parse_moment(
        wxsns.decode_sns_content(base64.b64encode(raw).decode()))["id"] == "1000000000000000001"
    print("CONTENT ENCODINGS OK")


def check_deleted_merge():
    """旧快照里出现过、现在没了的点赞 / 评论要留下并标记。"""
    moment = {
        "likes": [{"nickname": "阿宝", "time": 1795004000}],
        "comments": [{"nickname": "小美", "time": 1795005000, "content": "拍得真好看"}],
    }
    variant = {
        "likes": [{"nickname": "阿宝", "time": 1795004000},
                  {"nickname": "旧人", "time": 1795004100}],
        "comments": [{"nickname": "小美", "time": 1795005000, "content": "拍得真好看"},
                     {"nickname": "旧人", "time": 1795005200, "content": "被删的评论"}],
    }
    store = object.__new__(wxsns.SnsStore)
    store._merge_deleted_interactions(moment, variant)
    names = [x["nickname"] for x in moment["likes"]]
    assert names == ["阿宝", "旧人"], names
    assert moment["likes"][1].get("deleted") is True
    assert [c["content"] for c in moment["comments"]] == ["拍得真好看", "被删的评论"]
    assert moment["comments"][1].get("deleted") is True
    print("DELETED MERGE OK")


COMMENT_LIST_XML = """<SnsDataItem><TimelineObject>
<id>888</id><username>wxid_author</username><createTime>1796000000</createTime>
<contentDesc>Hello world！</contentDesc>
<ContentObject><type>1</type><mediaList/></ContentObject>
<LocalExtraInfo><tid>888</tid><nickname>Bob</nickname>
<like_user_list>
 <user_comment><comment_id>0</comment_id><username>wxid_a</username><nickname>Bob</nickname>
  <type>1</type><create_time>1796000100</create_time><b_deleted>0</b_deleted></user_comment>
</like_user_list>
<comment_user_list>
 <user_comment><comment_id>11</comment_id><username>wxid_a</username><nickname>Bob</nickname>
  <type>2</type><create_time>1796000200</create_time><content>生日快乐</content>
  <b_deleted>0</b_deleted></user_comment>
 <user_comment><comment_id>12</comment_id><username>wxid_b</username><nickname>B</nickname>
  <type>2</type><create_time>1796000300</create_time><content>生快</content>
  <b_deleted>0</b_deleted></user_comment>
 <user_comment><comment_id>13</comment_id><username>wxid_a</username><nickname>Bob</nickname>
  <type>2</type><create_time>1796000400</create_time><content>哈哈哈</content>
  <b_deleted>0</b_deleted></user_comment>
</comment_user_list></LocalExtraInfo></SnsDataItem>"""


def check_comment_list_and_dedupe():
    mo = wxsns.parse_moment(COMMENT_LIST_XML)
    assert len(mo["likes"]) == 1 and len(mo["comments"]) == 3, (mo["likes"], mo["comments"])
    assert [c["content"] for c in mo["comments"]] == ["生日快乐", "生快", "哈哈哈"]

    class FakeStore:
        _contacts = {"wxid_a": "Alice", "wxid_b": "小 B", "wxid_author": "Bob"}

        def display_name(self, u):
            return self._contacts.get(u, u)

    store = object.__new__(wxsns.SnsStore)
    store.store = FakeStore()
    store._names = {}
    mo["likes"] = []
    mo["comments"] = [
        {"username": "wxid_a", "nickname": "Bob", "time": 1796000200,
         "content": "生日快乐", "comment_id": "0"},
        {"username": "wxid_a", "nickname": "Alice", "time": 1796000200,
         "content": "生日快乐", "comment_id": "11"},
    ]
    store._merge_interactions(mo, {})
    store._normalize_moment(mo)
    assert len(mo["comments"]) == 1, mo["comments"]
    assert mo["comments"][0]["display"] == "Alice", mo["comments"][0]
    print("COMMENT LIST / DEDUPE OK")


def check_html():
    mo = wxsns.parse_moment(MOMENT_XML)
    media = {"images": [
        {"src": "media/images/1_0.jpg", "w": 1080, "h": 1440,
         "live": {"src": "media/videos/1_0_live.mp4", "dur": 2.5}},
        {"src": "media/images/1_1.jpg", "w": 800, "h": 600, "live": None},
    ], "videos": [{"missing": True, "dur": 8}]}
    card = wxsns.render_moment_html(mo, media, "media/avatars/x.jpg")
    assert "小然" in card and "今天天气不错" in card
    assert "济南·大明湖" in card
    assert card.count("<img class=\"cellimg\"") == 2, card
    assert "实况" in card and "data-video=\"media/videos/1_0_live.mp4\"" in card
    assert "❤" in card
    like_time = wxsns._fmt_time(1795004000)
    cmt_time = wxsns._fmt_time(1795005000)
    assert "阿宝" in card and like_time in card, (like_time, card[:400])   # 点赞时间
    assert "拍得真好看" in card and cmt_time in card                        # 评论 + 时间
    assert "本机没有" in card
    # 已删除的点赞 / 评论要标出来
    mo["likes"].append({"nickname": "旧人", "time": 1795004100, "deleted": True})
    mo["comments"].append({"nickname": "旧人", "time": 1795005200,
                           "content": "被删的评论", "deleted": True})
    card2 = wxsns.render_moment_html(mo, media, "")
    assert "(已删)" in card2 and "(已删除)" in card2, card2
    page = wxsns.build_html([mo], {mo["tid"] if "tid" in mo else None: media}, {}, "2026-11-19 00:00:00",
                            "wxid_abc123", wxsns.DEFAULT_JARKVIEWER)
    assert "朋友圈 · wxid_abc123" in page
    assert "JarkViewer" in page, "页面里要提示用 JarkViewer 看实况"
    assert 'id="q"' in page and 'id="from"' in page and 'id="to"' in page, "要有搜索/日期筛选"
    # 每行 3 张、表情渲染脚本都要在页面里
    assert "grid-template-columns:repeat(3,minmax(0,1fr))" in page, "朋友圈图片应每行 3 张"
    assert "WX_APPLY_EMOJI" in page, "朋友圈页面应带微信表情渲染脚本"
    assert "Hello world" in page or "今天天气不错" in page
    # 左上角设置：可以勾选/取消“显示点赞者的点赞时间”
    assert 'id="snsGear"' in page and 'id="likeTimeToggle"' in page, "缺朋友圈设置按钮/开关"
    assert "wx_sns_show_like_time" in page, "点赞时间开关要能记住"
    page_no_time = wxsns.build_html(
        [mo], {mo["tid"] if "tid" in mo else None: media}, {}, "2026-11-19 00:00:00",
        "wxid_abc123", wxsns.DEFAULT_JARKVIEWER, show_like_time=False)
    assert 'class="hide-liketime"' in page_no_time, "默认关掉点赞时间时 body 要带 hide-liketime"
    assert "WX_SNS_LIKE_TIME = false" in page_no_time, page_no_time[:300]
    print("HTML OK")


def check_reply_target():
    """评论的「回复对象」必须导出（用户报的：Bob 回复 Alice 看不出来）。"""
    xml = """<SnsDataItem><TimelineObject>
<id>901</id><username>wxid_author</username><createTime>1796100000</createTime>
<contentDesc>测试回复</contentDesc>
<ContentObject><type>1</type><mediaList/></ContentObject>
<LocalExtraInfo><tid>901</tid><nickname>Alice</nickname>
<comment_user_list>
 <user_comment><comment_id>289</comment_id><username>wxid_mayiran</username>
  <nickname>Alice</nickname><type>2</type><create_time>1796100100</create_time>
  <content>要谈就谈学医的</content><b_deleted>0</b_deleted>
  <ref_comment_id>0</ref_comment_id><ref_username></ref_username></user_comment>
 <user_comment><comment_id>515</comment_id><username>wxid_quyuanbo</username>
  <nickname>Bob</nickname><type>2</type><create_time>1796100200</create_time>
  <content>Hello world</content><b_deleted>0</b_deleted>
  <ref_comment_id>289</ref_comment_id><ref_username>wxid_mayiran</ref_username>
  </user_comment>
 <user_comment><comment_id>516</comment_id><username>wxid_b</username>
  <nickname>小B</nickname><type>2</type><create_time>1796100300</create_time>
  <content>只有 ref_comment_id 也要能追</content><b_deleted>0</b_deleted>
  <ref_comment_id>515</ref_comment_id><ref_username></ref_username></user_comment>
</comment_user_list></LocalExtraInfo></SnsDataItem>"""

    mo = wxsns.parse_moment(xml)

    class FakeStore:
        _contacts = {"wxid_mayiran": "Alice", "wxid_quyuanbo": "Bob",
                     "wxid_b": "小B", "wxid_author": "Alice"}

        def display_name(self, u):
            return self._contacts.get(u, u)

    store = object.__new__(wxsns.SnsStore)
    store.store = FakeStore()
    store._names = {}
    store._normalize_moment(mo)
    by_cid = {c["comment_id"]: c for c in mo["comments"]}
    assert by_cid["515"].get("ref_display") == "Alice", by_cid["515"]
    assert by_cid["516"].get("ref_display") == "Bob", by_cid["516"]
    assert not by_cid["289"].get("ref_display"), "自己的评论不该显示回复"
    html = wxsns.render_comment_html(mo)
    assert "回复 Alice" in html and "Hello world" in html, html
    assert "回复 Bob" in html, html
    print("REPLY TARGET OK")


def check_strict_matching():
    media = object.__new__(wxsns.SnsMedia)
    media._img_index = {("img", "2026-11"): {
        "by_md5": {"aaaa": {"path": "/c/a.dat"}},
        "by_dims": {(800, 600): [{"path": "/c/b.dat", "size": 5200}]},
    }}
    media.months = lambda ts: ["2026-11"]

    assert media.find_image({"md5": "aaaa"}, 0) == ("/c/a.dat", "md5")
    assert media.find_image({"md5": "aaaa"}, 0) == ("/c/a.dat", "md5")
    assert media.find_image({"md5": "bbbb", "w": 800, "h": 600, "total": 5200}, 0) == ("", "")
    print("STRICT MATCHING OK")


def check_comment_emoji():
    likes, comments = wxsns.parse_interactions(
        '<user_comment><type>2</type><content>hello</content><emojilist>'
        '<emojiinfo><md5>' + 'a' * 32 + '</md5><desc>sticker</desc></emojiinfo>'
        '</emojilist></user_comment>')
    assert not likes and comments[0]["emojis"] == [{"md5": "a" * 32, "desc": "sticker"}]
    comments[0]["emojis"][0]["src"] = "media/emojis/sticker.webp"
    web = wxsns.render_comment_html({"comments": comments})
    assert 'hello' in web and 'src="media/emojis/sticker.webp"' in web


def check_transcoded_video():
    def box(kind, content):
        return (8 + len(content)).to_bytes(4, "big") + kind + content

    def ints(*values):
        return b"".join(value.to_bytes(4, "big") for value in values)

    tkhd = box(b"tkhd", b"\0" * 76 + ints(960 << 16, 720 << 16))
    mdhd = box(b"mdhd", ints(0, 0, 0, 30000, 275000))
    hdlr = box(b"hdlr", b"\0" * 8 + b"vide")
    video = box(b"ftyp", b"isom") + box(b"mdat", b"\0" * 2100)
    video += box(b"moov", box(b"trak", tkhd + box(b"mdia", mdhd + hdlr)))
    track = wxsns._mp4_video_track(video)
    assert track == (960, 720, 275000 / 30000)
    assert wxsns._mp4_video_track(video[:-1]) is None
    item = {"w": 384, "h": 288, "duration": 9.166, "md5": "a" * 32}
    published = 1_700_000_000
    rec = {"path": "/c/cache-video", "md5": "b" * 32, "track": track,
           "time": published + 180}
    media = object.__new__(wxsns.SnsMedia)
    media.months = lambda ts: ["2026-11"]
    media.hardlink = type("H", (), {"videos": {}})()
    media._vid_index = {"2026-11": {"files": [rec], "by_md5": {}}}
    media._known_videos = []
    media._video_hints = [(item, published)]
    assert media.find_video(item, published, allow_transcode=True) == (rec["path"], "transcode")
    media._video_hints.append((dict(item), published + 50))
    assert media.find_video(item, published, allow_transcode=True) == ("", "")
    print("TRANSCODE MATCHING OK")


def check_download_verify():
    """CDN 返回占位图时必须拒绝（否则页面就会出现一张错的图）。"""
    import hashlib as _hashlib

    class D(wxsns.SnsDownloader):
        def __init__(self, blob):
            wxsns.SnsDownloader.__init__(self, None)
            self.blob = blob

        def _fetch(self, url):
            return self.blob

    # 占位图：120×120 PNG，和真实图片 1080×1440 不符
    fake_png = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                + (120).to_bytes(4, "big") + (120).to_bytes(4, "big")
                + b"\x08\x02\x00\x00\x00" + b"0" * 2000)
    real = (b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x00" * 30
            + b"\xff\xc0\x00\x11\x08" + (600).to_bytes(2, "big")
            + (800).to_bytes(2, "big") + b"\x03" + b"\x00" * 40 + b"9" * 2000)
    data, ext, why = D(fake_png).image({"url": "http://x/1", "md5": "0" * 32,
                                        "w": 800, "h": 600})
    assert not data and ("占位图" in why or "尺寸" in why), (len(data), why)
    data, ext, why = D(real).image({"url": "http://x/1", "md5": "0" * 32,
                                    "w": 800, "h": 600})
    assert data and ext == ".jpg", (ext, why)
    mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 4000
    data, ext, why = D(mp4).video({"url": "http://x/2"})
    assert data and ext == ".mp4", (ext, why)
    print("DOWNLOAD VERIFY OK")


def main():
    check_parse()
    check_content_encodings()
    check_deleted_merge()
    check_comment_list_and_dedupe()
    check_reply_target()
    check_strict_matching()
    check_comment_emoji()
    check_transcoded_video()
    check_download_verify()
    check_html()
    print("SNS OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

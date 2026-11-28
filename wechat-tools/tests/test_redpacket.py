# -*- coding: utf-8 -*-
"""tests/test_redpacket.py — 红包 / 名片 / 11000 / 搜索文本去重 / 视频前缀解密。

这些是用户明确报过的回归点，用内存里的 XML 直接验证，不依赖微信数据库。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import wxcore
import wxsns


HB_XML = """<msg><appmsg><title><![CDATA[微信红包]]></title>
<des><![CDATA[我给你发了一个红包，赶紧去拆!]]></des>
<type><![CDATA[2001]]></type>
<url><![CDATA[https://wxapp.tenpay.com/mmpayhb/wxhb_personalreceive?sendid=123456789]]></url>
<thumburl><![CDATA[https://wx.gtimg.com/hongbao/1800/hb.png]]></thumburl>
<wcpayinfo>
<sendertitle><![CDATA[版权费]]></sendertitle>
<receivertitle><![CDATA[版权费]]></receivertitle>
<nativeurl><![CDATA[wxpay://c2cbizmessagehandler/hongbao/receivehongbao?sendid=123456789]]></nativeurl>
<paymsgid><![CDATA[123456789]]></paymsgid>
<coverinfo><![CDATA[%s]]></coverinfo>
</wcpayinfo></appmsg></msg>""" % __import__("base64").b64encode(
    b"\x12\x1dhttps://example.com/cover.jpg").decode()


CARD_XML = ('<msg bigheadimgurl="http://example.com/a.jpg" '
            'smallheadimgurl="http://example.com/a132.jpg" username="wxid_card" '
            'nickname="张三" alias="zhangsan" province="山东" city="济南" sex="1" />')


def _row(content, local_type=49, ts=1790000000):
    return {
        "local_id": 1, "server_id": 2, "local_type": local_type, "sort_seq": ts * 1000,
        "real_sender_id": 0, "create_time": ts, "status": 3,
        "message_content": content, "packed_info_data": None,
    }


def check_hongbao():
    a = wxcore.parse_appmsg(HB_XML)
    assert a["type"] == 2001, a
    assert a["hb"]["title"] == "版权费", a["hb"]
    assert a["hb"].get("cover_urls") == ["https://example.com/cover.jpg"], a["hb"]
    m = wxcore.render_message(_row(HB_XML))
    assert "版权费" in m.text and "我给你发了一个红包" not in m.text, m.text
    h = wxcore.render_message_html(m)
    assert 'class="hb"' in h and "&#129511;" in h and "版权费" in h, h
    assert "打开链接" not in h, "红包卡片里不要显示链接"
    d = wxcore.message_details(m)
    assert d.get("hbtitle") == "版权费", d
    assert "123456789" in str(d.get("hblink")), d
    assert d.get("hbopen") == 0, d
    # 已开封 + 背景图
    m.extra = dict(m.extra, hb_opened=True, hb_bg="media/images/hb_1.jpg",
                   hb_bg_url="https://example.com/cover.jpg")
    h2 = wxcore.render_message_html(m)
    assert 'class="hb open"' in h2 and "hbbg" in h2 and "media/images/hb_1.jpg" in h2, h2
    d2 = wxcore.message_details(m)
    assert d2.get("hbopen") == 1 and d2.get("hbbg") and d2.get("hbbgurl"), d2
    # 搜索文本不要把通用“我给你发了一个红包”带进来
    s = wxcore.message_search_text(m)
    assert "版权费" in s and "我给你发了一个红包" not in s, s


def check_card():
    m = wxcore.render_message(_row(CARD_XML, local_type=42))
    assert m.kind == "card" and m.extra["card"]["nickname"] == "张三", m.extra
    h = wxcore.render_message_html(m)
    assert 'class="namecard"' in h and 'class="bubble"' not in h, h
    assert "张三" in h and "zhangsan" in h, h
    d = wxcore.message_details(m)
    assert d.get("ncname") == "张三" and d.get("ncalias") == "zhangsan", d


def check_unsupported():
    m = wxcore.render_message(_row("", local_type=11000, ts=1758446617))
    assert m.text == "[Unsupported message. View on your phone.]", m.text
    h = wxcore.render_message_html(m)
    assert "Unsupported message" in h and "[类型 11000]" not in h, h
    assert 'id="m1"' in h and 'data-sid="2"' in h, "11000 仍要能跳转"


def check_search_dedupe():
    m = wxcore.Message(kind="app", text="嗯，确实←我觉得不值当", sender="我",
                       timestamp=1790000000, local_type=244813135921, base_type=49,
                       sub_type=57, extra={"type": 57, "title": "嗯，确实",
                                           "refer": {"displayname": "我觉得不值当",
                                                     "type": 1, "content": "我觉得不值当"}})
    s = wxcore.message_search_text(m)
    assert s.count("我觉得不值当") == 1, s
    assert s.count("嗯，确实") == 1, s


def check_voice_duration():
    m = wxcore.Message(kind="voice", text="[语音 2.2\"]", sender="我",
                       timestamp=1790000000, local_type=34, base_type=34,
                       voice_length_ms=2200, extra={})
    d = wxcore.message_details(m)
    assert d.get("dur") == 2200, d


def check_video_prefix_decrypt():
    import hashlib
    key = 3687928044
    blob = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 1200
    out = wxsns.SnsDownloader._decrypt_prefix(blob, key)
    assert len(out) == len(blob)
    assert out[131072:] == blob[131072:], "视频只应解前 128KB，后半段必须保持原样"
    assert out[:128] != blob[:128], "前 128KB 应该真的被 XOR 了"
    downloader = wxsns.SnsDownloader
    metadata = {"md5": hashlib.md5(blob).hexdigest(), "enc_key": key}
    wrong_tail = blob[:131072] + downloader._decrypt(blob, key)[131072:]
    assert downloader.verified_video(out, metadata) == blob
    assert downloader.verified_video(wrong_tail, metadata) == blob
    assert not downloader.verified_video(blob[:-1], metadata)


def main():
    check_hongbao()
    check_card()
    check_unsupported()
    check_search_dedupe()
    check_voice_duration()
    check_video_prefix_decrypt()
    print("REDPACKET / CARD / 11000 / SEARCH / VOICE / LIVE PREFIX OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""验证 wxmedia 的 AES 与 .dat 解密（合成样本，不需要真密钥）。"""
import os, sys, io, struct, binascii
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import wxmedia


def aes_encrypt_block(key, block):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return Cipher(algorithms.AES(key), modes.ECB()).encryptor().update(block)


def test_aes():
    # FIPS-197 C.1 测试向量
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    ct = bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    # 强制走纯 Python 实现
    rk = wxmedia._expand_key(key)
    got = wxmedia._decrypt_block(rk, ct)
    print("FIPS-197:", got.hex(), "OK" if got == pt else "FAIL")
    assert got == pt
    # 通过 cryptography 加密 → 纯 python 解密
    enc = aes_encrypt_block(key, pt)
    print("aes128_ecb_decrypt:", wxmedia.aes128_ecb_decrypt(key, enc).hex() == pt.hex())


PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + bytes(range(256)) * 12 +
       b"\x00\x00\x00\x00IEND\xaeB`\x82")
JPG = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" +
       bytes(range(256)) * 12 + b"\xff\xd9")


def build_dat(plain, aes_key, sig, aes_size=1024, xor_key=0xAB, marker=wxmedia.RAW_MARKERS[0],
              footer=b""):
    plain = plain + footer
    head = plain[:aes_size]
    head = head + b"\x00" * (aes_size - len(head))
    aes_enc = aes_encrypt_block(aes_key, head[: len(head) // 16 * 16])
    rest = plain[aes_enc and len(aes_enc):]
    xor_seg = bytes(b ^ xor_key for b in rest)
    hdr = sig + struct.pack("<LL", len(aes_enc), len(xor_seg)) + b"\x00"
    return hdr + aes_enc + marker + xor_seg


def test_dat():
    key = b"0123456789abcdef"
    for name, plain, sig in (("png-v1", PNG, wxmedia.DAT_SIG_V1), ("jpg-v2", JPG, wxmedia.DAT_SIG_V2)):
        blob = build_dat(plain, wxmedia.IMAGE_AES_KEY_V1 if sig == wxmedia.DAT_SIG_V1 else key,
                         sig, aes_size=1024)
        hdr = wxmedia.parse_dat_header(blob)
        out, ext = wxmedia.decrypt_dat(blob, aes_key=key)
        ok = out.startswith(plain[:3]) and len(out) >= len(plain) - 1
        print(f"{name}: hdr={hdr} ext={ext} len={len(out)}/{len(plain)} ok={ok}")
        assert hdr["version"] == ("V1" if sig == wxmedia.DAT_SIG_V1 else "V2")
        assert out[:3] == plain[:3], (out[:8], plain[:8])
    # 缺密钥要报 NeedImageKey
    blob = build_dat(PNG, key, wxmedia.DAT_SIG_V2, aes_size=1024)
    try:
        wxmedia.decrypt_dat(blob)
        print("NeedImageKey: FAIL（没抛异常）")
    except wxmedia.NeedImageKey:
        print("NeedImageKey: OK")
    # V3（无头单字节 XOR）
    for k in (0x00, 0x5A, 0xFF):
        v3 = bytes(b ^ k for b in JPG)
        out, ext = wxmedia.decrypt_dat(v3)
        print(f"V3 xor {k:#04x}: ext={ext} ok={out == JPG}")
    # 尾部推导
    blob = build_dat(JPG, key, wxmedia.DAT_SIG_V2, aes_size=1024, xor_key=0xAB)
    print("tail xor:", wxmedia.derive_xor_key_from_tail(blob))
    blob2 = build_dat(JPG, key, wxmedia.DAT_SIG_V2, aes_size=1024, xor_key=0xAB,
                      footer=b"\xa9\x9c\xc4\x2c" + os.urandom(20))
    print("tail xor (with footer):", wxmedia.derive_xor_key_from_tail(blob2))
    out, ext = wxmedia.decrypt_dat(blob2, aes_key=key)
    print("with footer decrypt ok:", out[:3] == JPG[:3])


test_aes()
test_dat()


# --------------------------------------------------------------------------- #
# MediaResolver 端到端（假 store + 合成的 .dat，不需要微信）
# --------------------------------------------------------------------------- #
def test_resolver():
    import shutil
    import tempfile
    import wxcore

    class DummyStore:
        wxid = "wxid_test_1234"
        log = wxcore.Logger("test_media", echo=False)

        def __init__(self, root):
            self.db_storage = os.path.join(root, "db_storage")
            os.makedirs(self.db_storage, exist_ok=True)

        def rel(self, *p):
            return os.path.join(self.db_storage, *p)

        def db(self, path):
            raise FileNotFoundError(path)   # 没有 hardlink/head_image 库，走降级分支

    work = tempfile.mkdtemp(prefix="wrg_media_test_")
    # 测试不要往工具目录写 image_key.json，也不要用本机已经派生的密钥
    orig_set_xor = wxmedia.set_xor_key
    wxmedia.set_xor_key = lambda k: None
    orig_saved = (wxmedia.get_saved_aes_key, wxmedia.get_saved_xor_key)
    wxmedia.get_saved_aes_key = lambda *a, **k: None
    wxmedia.get_saved_xor_key = lambda *a, **k: None
    try:
        store = DummyStore(work)
        acc = os.path.dirname(store.db_storage)
        md5dir, month = "deadbeefdeadbeefdeadbeefdeadbeef", "2026-11"
        img_dir = os.path.join(acc, "msg", "attach", md5dir, month, "Img")
        os.makedirs(img_dir, exist_ok=True)
        aes_key = b"0123456789abcdef"
        md5 = "a" * 32
        blob = build_dat(JPG, aes_key, wxmedia.DAT_SIG_V2, aes_size=1024, xor_key=0x7E)
        with open(os.path.join(img_dir, "somehash.dat"), "wb") as f:
            f.write(blob)
        # 原图/缩略图兄弟文件
        with open(os.path.join(img_dir, "somehash_h.dat"), "wb") as f:
            f.write(blob)

        out = os.path.join(work, "out")
        os.makedirs(out, exist_ok=True)
        r = wxmedia.MediaResolver(store, out, logger=store.log, export_images=True,
                                  export_videos=False, export_avatars=False,
                                  aes_key=aes_key)
        r.hardlink.images[md5] = (md5dir, month, "somehash.dat", len(blob))
        rel = r.export_image(md5, "42", "sess")
        print("resolver image ->", rel, "stats:", r.stats)
        # 图片文件名现在用图片 md5（同一张图只存一份，引用块可以直接复用）
        assert rel.startswith("media/images/" + md5), rel
        path = os.path.join(out, rel.replace("/", os.sep))
        assert os.path.exists(path), path
        data = open(path, "rb").read()
        assert data.startswith(b"\xff\xd8\xff"), data[:8]
        assert r.stats["images"] == 1
        assert r.xor_key == 0x7E, f"应该学到 XOR 密钥 0x7e，实际 {r.xor_key}"
        # 缺密钥时必须优雅降级，不抛异常
        r2 = wxmedia.MediaResolver(store, out, logger=store.log, export_images=True,
                                   aes_key=None)
        r2.hardlink.images[md5] = (md5dir, month, "somehash.dat", len(blob))
        rel2 = r2.export_image(md5, "43", "sess")
        print("resolver no-key ->", repr(rel2), "last_error:", r2.last_error,
              "locked:", r2.stats["image_locked"])
        assert rel2 == "" and r2.last_error == "locked"
        print("RESOLVER OK")
    finally:
        wxmedia.set_xor_key = orig_set_xor
        (wxmedia.get_saved_aes_key, wxmedia.get_saved_xor_key) = orig_saved
        shutil.rmtree(work, ignore_errors=True)


test_resolver()


# --------------------------------------------------------------------------- #
# 用户报的“点了图片也抓不到密钥”就是这一段要保证的：不依赖微信在跑、也不依赖点开图片。
# --------------------------------------------------------------------------- #



# --------------------------------------------------------------------------- #
# 引用回复：必须能解析、显示被引用的原文（各类型都要有像样的文字）
# --------------------------------------------------------------------------- #
def test_refer():
    import wxcore
    xml = ('<msg><appmsg><title>这是一条示例回复</title><type>57</type><refermsg>'
           '<type>1</type><svrid>123</svrid><fromusr>wxid_o</fromusr>'
           '<displayname>Alice</displayname><content>Hello world</content>'
           '<createtime>1793939834</createtime></refermsg></appmsg></msg>')
    a = wxcore.parse_appmsg(xml)
    print("refer:", a["refer"])
    assert a["type"] == 57 and a["refer"]["text"] == "Hello world", a["refer"]
    assert a["refer"]["displayname"] == "Alice"
    # 引用图片：content 是嵌套 XML → 给中文标签
    img_xml = ('<msg><appmsg><title>看图</title><type>57</type><refermsg>'
               '<type>3</type><fromusr>wxid_o</fromusr>'
               '<content>&lt;msg&gt;&lt;img md5="aa"/&gt;&lt;/msg&gt;</content>'
               '</refermsg></appmsg></msg>')
    b = wxcore.parse_appmsg(img_xml)
    print("refer image:", b["refer"]["text"])
    assert "[图片]" in b["refer"]["text"], b["refer"]
    # 引用文件：从被引用内容的 title 里取文件名
    file_xml = ('<msg><appmsg><title>好的</title><type>57</type><refermsg>'
                '<type>49</type><fromusr>wxid_o</fromusr>'
                '<content>&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;报告.pdf&lt;/title&gt;'
                '&lt;/appmsg&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>')
    c = wxcore.parse_appmsg(file_xml)
    print("refer file:", c["refer"]["text"])
    assert "报告.pdf" in c["refer"]["text"], c["refer"]
    assert "[链接/文件]" not in c["refer"]["text"], c["refer"]
    # 渲染进网页
    row = {"local_id": 1, "server_id": 9, "local_type": 49, "sort_seq": 1,
           "real_sender_id": 1, "create_time": 1700000000, "status": 2,
           "message_content": xml, "packed_info_data": None}
    m = wxcore.render_message(row, None)
    html = wxcore.render_message_html(m)
    print("quote html:", html[:220])
    assert 'class="quote"' in html and "Hello world" in html, html[:300]
    print("REFER OK")


test_refer()


# --------------------------------------------------------------------------- #
# 表情包：用合成密钥测试 AES-CBC 解码。
# --------------------------------------------------------------------------- #
def test_emoticon():
    import hashlib
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    seed, wxid = 545412058, "wxid_test"
    key = bytes(range(16))
    pad = 16 - (len(JPG) % 16)
    plain = JPG + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor().update(plain)
    data, fmt = wxmedia.decrypt_emoticon(enc, key)
    print("emoticon:", fmt, len(data))
    assert fmt == "jpg" and data.startswith(b"\xff\xd8\xff"), (fmt, data[:8])
    # key 不对 / 已经是明文时，退回原文件也能 sniff 出来
    data2, fmt2 = wxmedia.decrypt_emoticon(JPG, None)
    assert fmt2 == "jpg"
    print("EMOTICON OK")


test_emoticon()

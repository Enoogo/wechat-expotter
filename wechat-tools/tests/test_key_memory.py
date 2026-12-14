# -*- coding: utf-8 -*-
"""tests/test_key_memory.py — 验证内存密钥提取的纯函数与 HMAC 校验。

不依赖正在运行的微信；设置环境变量 WXKEY_TEST_DATA_ROOT 时，
会额外对真实微信进程做一次只读提取校验（不会保存 key.txt）。

用法：python tests\\test_key_memory.py
"""
import os
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import wxcore  # noqa: E402
import wxkey  # noqa: E402
from test_key_import import create_db  # noqa: E402


def test_movabs_parser():
    material = bytes(range(32))
    data = bytearray(wxkey.MASTER_DLL_PATTERN)
    for index, slot in enumerate((0x20, 0x28, 0x30)):
        data += material[index * 8:index * 8 + 8]
        data += bytes((0x48, 0x89, 0x44, 0x24, slot))
        data += b"\x48\xb8"
    data += material[24:32]
    assert wxkey._parse_movabs_material(bytes(data), len(wxkey.MASTER_DLL_PATTERN)) == material
    assert wxkey._extract_legacy_material(bytes(data)) == material


def test_global_config_marker():
    image = bytearray(64)
    image[8:8 + len(wxkey.CFG_LANDMARK)] = wxkey.CFG_LANDMARK
    image[24:28] = len(wxkey.CFG_LANDMARK).to_bytes(4, "little")
    image[32:36] = (15).to_bytes(4, "little")
    assert wxkey._find_global_config_marker(bytes(image)) == 24


def test_hmac_verification():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "account" / "session.db"
        key = os.urandom(32)
        create_db(path, key, "CREATE TABLE T(x); INSERT INTO T VALUES(1);")
        page1 = path.read_bytes()[:wxcore.CIPHER_PAGE_SIZE]
        assert wxcore.verify_master_page(key, page1)
        assert not wxcore.verify_master_page(os.urandom(32), page1)
        assert wxcore.verify_master_key(key, str(path))
        assert not wxcore.verify_master_key(os.urandom(32), str(path))
        # 修改 HMAC 末尾一个字节必须校验失败
        broken = bytearray(page1)
        broken[-1] ^= 1
        assert not wxcore.verify_master_page(key, bytes(broken))


def test_live_scan_if_requested():
    data_root = os.environ.get("WXKEY_TEST_DATA_ROOT", "").strip()
    if not data_root:
        return
    if not wxkey.weixin_pids():
        print("SKIP live scan: Weixin.exe is not running")
        return
    result = wxkey.fetch_master_key(data_root, save=False)
    assert len(result.master) == 32 and result.account
    page = os.path.join(data_root, result.account, "db_storage", "session", "session.db")
    assert wxcore.verify_master_key(result.master, page)
    print("LIVE KEY FETCH OK:", result.account)


def main():
    test_movabs_parser()
    test_global_config_marker()
    test_hmac_verification()
    test_live_scan_if_requested()
    print("KEY MEMORY OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

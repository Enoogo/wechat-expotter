"""Exercise key import and export with disposable, synthetic SQLCipher data."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from test_shards import MSG_DDL, TBL
import wxcore


def create_db(path, key, schema):
    path.parent.mkdir(parents=True)
    salt = os.urandom(16)
    derived = hashlib.pbkdf2_hmac("sha512", key, salt, wxcore.KDF_ROUNDS, dklen=32)
    db = wxcore.sqlcipher3.connect(str(path))
    try:
        db.execute(f"""PRAGMA key = "x'{(derived + salt).hex()}'" """)
        db.executescript(schema)
        db.commit()
    finally:
        db.close()


def run(executable=None):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"WCKEY": ""}):
        work = Path(tmp)
        key = os.urandom(32)
        root = work / "测试 空格" / "xwechat_files"
        db = root / "wxid_me" / "db_storage"
        create_db(db / "session/session.db", key, """
            CREATE TABLE SessionTable(username,type,unread_count,summary,last_timestamp,
                                      sort_timestamp,last_msg_type,last_msg_sender);
            INSERT INTO SessionTable VALUES('wxid_target',1,0,'Demo',1700000000,1700000000,1,'wxid_target');
        """)
        create_db(db / "message/message_0.db", key, MSG_DDL + f"""
            INSERT INTO Name2Id VALUES(1, 'wxid_target');
            INSERT INTO "{TBL}" (local_id,server_id,local_type,sort_seq,real_sender_id,create_time,
            status,message_content,WCDB_CT_message_content)
            VALUES(1,2,1,1700000000000,1,1700000000,2,'Synthetic message',0);
        """)
        source = root / "key.txt"
        source.write_text(key.hex().upper() + "\n", encoding="utf-8-sig")
        dest = work / "key.txt"
        account, = wxcore.discover_accounts(str(root))
        with patch.object(wxcore, "DB_KEY_PATH", str(dest)):
            wxcore.import_db_key(account, wxcore.read_key(source))
            assert dest.read_bytes() == key.hex().encode()
            assert wxcore.read_key() == key
            try:
                wxcore.import_db_key(account, os.urandom(32))
            except ValueError:
                pass
            else:
                raise AssertionError("Invalid key accepted")
            assert wxcore.read_key() == key
            assert not list(work.glob(".key-*.tmp"))
        cli = ([str(Path(executable).resolve())] if executable else
               [sys.executable, str(Path(__file__).resolve().parents[1] / "export_wechat.py")])
        out = work / "out"
        subprocess.run(cli + ["--key-file", str(dest), "--data-root", str(root), "--out", str(out),
                              "--no-moments", "--no-avatars", "--voice", "none"],
                       cwd=work, check=True, timeout=45)
        assert list(out.rglob("index.html"))
        assert any(b"Synthetic message" in p.read_bytes() for p in out.rglob("*.js"))
        assert all(key.hex().encode() not in p.read_bytes() for p in out.rglob("*") if p.is_file())
        print("KEY IMPORT AND EXPORT OK")


if __name__ == "__main__":
    run(*sys.argv[1:])

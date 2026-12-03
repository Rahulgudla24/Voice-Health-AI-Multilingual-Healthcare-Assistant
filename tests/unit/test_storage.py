import time

import pytest

from modules.security import Crypto
from modules.storage import Storage


def test_session_roundtrip_and_isolation(storage):
    sid = storage.create_session("userA", "ta", {"symptoms": ["காய்ச்சல்"]})
    got = storage.load_session(sid, "userA")
    assert got["state"] == {"symptoms": ["காய்ச்சல்"]} and got["language"] == "ta"
    assert storage.load_session(sid, "userB") is None            # IDOR guard
    assert not storage.save_session(sid, "userB", {"x": 1})
    assert storage.save_session(sid, "userA", {"x": 2}, language="hi", summary={"level": "Low"})
    again = storage.load_session(sid, "userA")
    assert again["state"] == {"x": 2} and again["language"] == "hi" and again["summary"] == {"level": "Low"}


def test_sensitive_fields_are_encrypted_at_rest(storage, tmp_path):
    sid = storage.create_session("u", "en", {"transcript": "I have crushing chest pain"})
    storage.add_message(sid, "user", {"text": "unique-phi-marker-ZXQ chest pain"})
    doc_id = storage.add_document(sid, "u", filename="my_hiv_report.pdf", mime="application/pdf", size=3,
                                  path=storage.store_file(b"%PDF- patient John Doe glucose 250"))
    storage.update_document(doc_id, "u", status="done", findings={"dx": "diabetes-marker-QQ"})
    raw_db = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    raw_files = b"".join(p.read_bytes() for p in (tmp_path / "uploads").iterdir())
    for needle in (b"chest pain", b"unique-phi-marker-ZXQ", b"my_hiv_report", b"diabetes-marker-QQ"):
        assert needle not in raw_db
    assert b"John Doe" not in raw_files and b"%PDF-" not in raw_files


def test_messages_and_documents_ownership(storage):
    sid = storage.create_session("u1", "en", {})
    storage.add_message(sid, "user", {"text": "hi"})
    storage.add_message(sid, "assistant", {"text": "hello"})
    assert [m["role"] for m in storage.list_messages(sid, "u1")] == ["user", "assistant"]
    assert storage.list_messages(sid, "other") == []
    d = storage.add_document(sid, "u1", filename="a.png", mime="image/png", size=1, path=storage.store_file(b"x"))
    assert storage.get_document(d, sid, "other") is None
    assert not storage.update_document(d, "other", status="done")
    assert storage.get_document(d, sid, "u1")["filename"] == "a.png"
    assert len(storage.list_documents(sid, "u1")) == 1 and storage.list_documents(sid, "other") == []


def test_file_encryption_roundtrip_and_path_traversal(storage):
    name = storage.store_file(b"hello bytes")
    assert storage.read_file(name) == b"hello bytes"
    assert storage.read_file("../../" + name) == b"hello bytes"   # only basename is ever used
    with pytest.raises(FileNotFoundError):
        storage.read_file("../../etc/passwd")


def test_delete_session_removes_files(storage):
    sid = storage.create_session("u", "en", {})
    name = storage.store_file(b"data")
    storage.add_document(sid, "u", filename="f", mime="m", size=4, path=name)
    storage.add_message(sid, "user", {"text": "t"})
    assert not storage.delete_session(sid, "intruder")
    assert (storage.upload_dir / name).exists()
    assert storage.delete_session(sid, "u")
    assert not (storage.upload_dir / name).exists()
    assert storage.load_session(sid, "u") is None and storage.list_messages(sid, "u") == []


def test_delete_document_only_that_one(storage):
    sid = storage.create_session("u", "en", {})
    n1, n2 = storage.store_file(b"1"), storage.store_file(b"2")
    d1 = storage.add_document(sid, "u", filename="1", mime="m", size=1, path=n1)
    storage.add_document(sid, "u", filename="2", mime="m", size=1, path=n2)
    assert storage.delete_document(d1, sid, "u") and not storage.delete_document(d1, sid, "u")
    assert not (storage.upload_dir / n1).exists() and (storage.upload_dir / n2).exists()


def test_delete_user_data_wipes_everything(storage):
    for _ in range(3):
        sid = storage.create_session("me", "en", {})
        storage.add_document(sid, "me", filename="f", mime="m", size=1, path=storage.store_file(b"z"))
    keep = storage.create_session("someone-else", "en", {})
    res = storage.delete_user_data("me")
    assert res == {"sessions": 3, "files": 3}
    assert storage.list_sessions("me") == []
    assert storage.load_session(keep, "someone-else") is not None
    assert len(list(storage.upload_dir.iterdir())) == 0


def test_retention_expiry_and_purge(tmp_path, crypto):
    st = Storage(str(tmp_path / "r.db"), str(tmp_path / "up"), crypto, retention_days=1)
    sid = st.create_session("u", "en", {})
    st.add_document(sid, "u", filename="f", mime="m", size=1, path=st.store_file(b"z"))
    assert st.purge_expired() == {"sessions": 0, "files": 0}
    assert st.purge_expired(now=time.time() + 2 * 86400) == {"sessions": 1, "files": 1}
    assert st.load_session(sid, "u") is None


def test_expired_session_not_loadable_before_purge(tmp_path, crypto, monkeypatch):
    st = Storage(str(tmp_path / "e.db"), str(tmp_path / "up"), crypto, retention_days=1)
    sid = st.create_session("u", "en", {})
    real = time.time
    monkeypatch.setattr("modules.storage.time.time", lambda: real() + 3 * 86400)
    assert st.load_session(sid, "u") is None and st.list_sessions("u") == []


def test_history_listing_only_own(storage):
    a = storage.create_session("a", "en", {})
    storage.save_session(a, "a", {}, summary={"level": "High"})
    storage.create_session("b", "en", {})
    items = storage.list_sessions("a")
    assert [i["id"] for i in items] == [a] and items[0]["summary"]["level"] == "High"


def test_ping(storage):
    assert storage.ping() is True

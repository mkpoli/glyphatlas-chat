from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest

DAY = 86400


@pytest.fixture
def prune(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("chat_media_prune", str(Path(__file__).with_name("chat-media-prune")))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    media = tmp_path / "media"
    media.mkdir()
    token = tmp_path / "token"
    token.write_text("secret\n")
    monkeypatch.setattr(module, "MEDIA", media)
    monkeypatch.setattr(module, "ARCHIVED_UNTIL", tmp_path / "archived-until")
    monkeypatch.setattr(module, "INDEX_DB", tmp_path / "index.sqlite3")
    monkeypatch.setattr(module, "FISH_DB", tmp_path / "missing-fish.sqlite3")
    monkeypatch.setattr(module, "B2_ENV", tmp_path / "missing-b2.env")
    monkeypatch.setattr(module, "TOKEN", token)
    monkeypatch.setattr(module, "state_media", lambda token: {"avatar"})
    monkeypatch.setattr(module, "read_media", lambda ids, token: 0)

    class _NoopB2:
        def exists(self, rel: str) -> bool:
            return True

        def put_file(self, rel: str, src: Path) -> None:
            pass

    monkeypatch.setattr(module.b2_s3, "load_b2_env", lambda path: object())
    monkeypatch.setattr(module.b2_s3, "B2Client", lambda cfg: _NoopB2())
    return module


def put(module, name: str, *, age_days: float, read_days: float) -> Path:
    path = module.MEDIA / name
    path.write_bytes(b"x" * 10)
    now = time.time()
    os.utime(path, (now - read_days * DAY, now - age_days * DAY))
    return path


def run(module, monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["chat-media-prune", *args])
    return module.main()


def test_removes_only_archived_old_unread_uploads(prune, monkeypatch, capsys):
    now = time.time()
    prune.ARCHIVED_UNTIL.write_text(str(int(now - 2 * DAY)))
    old = put(prune, "old", age_days=40, read_days=35)
    read_lately = put(prune, "read-lately", age_days=40, read_days=3)
    recent = put(prune, "recent", age_days=10, read_days=10)
    assert run(prune, monkeypatch) == 0
    assert not old.exists()
    assert read_lately.exists() and recent.exists()
    assert "removed 1 upload(s)" in capsys.readouterr().out


def test_keeps_an_old_upload_that_no_archive_holds(prune, monkeypatch):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time() - 60 * DAY)))
    unarchived = put(prune, "unarchived", age_days=40, read_days=35)
    assert run(prune, monkeypatch) == 0
    assert unarchived.exists()


def test_removes_nothing_without_an_archive_record_or_on_a_dry_run(prune, monkeypatch, capsys):
    old = put(prune, "old", age_days=40, read_days=35)
    assert run(prune, monkeypatch) == 0
    assert old.exists()
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    assert run(prune, monkeypatch, "--dry-run") == 0
    assert old.exists()
    assert "would remove 1 upload(s)" in capsys.readouterr().out


def test_removes_nothing_when_uploads_in_use_cannot_be_read(prune, monkeypatch):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    old = put(prune, "old", age_days=40, read_days=35)
    def unread(ids, token):
        raise OSError("timed out")

    monkeypatch.setattr(prune, "read_media", unread)
    with pytest.raises(OSError):
        run(prune, monkeypatch)
    assert old.exists()

    def unreachable(token):
        raise OSError("homeserver down")

    monkeypatch.setattr(prune, "state_media", unreachable)
    with pytest.raises(OSError):
        run(prune, monkeypatch)
    assert old.exists()


def test_seeding_gives_old_uploads_a_grace_period_and_keeps_their_age(prune, monkeypatch):
    now = time.time()
    old = put(prune, "old", age_days=60, read_days=0)
    young = put(prune, "young", age_days=5, read_days=0)
    assert run(prune, monkeypatch, "--seed-last-read", "7") == 0
    assert abs(old.stat().st_mtime - (now - 60 * DAY)) < 5
    assert abs(old.stat().st_atime - (now - 23 * DAY)) < 5
    assert abs(young.stat().st_atime - (now - 5 * DAY)) < 5
    prune.ARCHIVED_UNTIL.write_text(str(int(now)))
    assert run(prune, monkeypatch) == 0
    assert old.exists() and young.exists()


def test_reading_in_use_uploads_tolerates_only_a_gone_upload_and_a_refused_thumbnail(prune, monkeypatch):
    import io
    import urllib.error

    monkeypatch.undo()
    asked: list[str] = []

    def answer(status_by_fragment):
        def request(path, token, **kwargs):
            asked.append(path)
            for fragment, status in status_by_fragment.items():
                if fragment in path:
                    raise urllib.error.HTTPError(path, status, "refused", {}, io.BytesIO())
            return io.BytesIO(b"bytes")
        return request

    monkeypatch.setattr(prune, "request", answer({}))
    assert prune.read_media({"pic"}, "t") == 0
    assert len(asked) == 1 + len(prune.THUMBNAILS)

    monkeypatch.setattr(prune, "request", answer({"/download/": 404}))
    assert prune.read_media({"gone"}, "t") == 1

    monkeypatch.setattr(prune, "request", answer({"/thumbnail/": 400}))
    assert prune.read_media({"pdf"}, "t") == 0

    for fragment, status in (("/download/", 500), ("/thumbnail/", 502), ("/download/", 403)):
        monkeypatch.setattr(prune, "request", answer({fragment: status}))
        with pytest.raises(urllib.error.HTTPError):
            prune.read_media({"x"}, "t")


def test_spares_stickers_issue_pictures_and_active_threads(prune, tmp_path):
    import sqlite3

    db = tmp_path / "fish.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE stickers(name TEXT, sha256 TEXT, mxc TEXT, size INT)")
    con.execute("CREATE TABLE events(event_id TEXT, room_id TEXT, sender TEXT, ts INT, body TEXT, msgtype TEXT, backfilled INT, media TEXT, reply_to TEXT)")
    con.execute("CREATE TABLE issues(repo TEXT, number INT, title TEXT, url TEXT, room_id TEXT, event_id TEXT, created_at INT)")
    con.execute("CREATE TABLE picture_places(event_id TEXT, room_id TEXT, ts INT, media TEXT, items TEXT)")

    now_ms = int(time.time() * 1000)
    old_ms = now_ms - 45 * DAY * 1000
    cutoff_ms = now_ms - 30 * DAY * 1000

    con.execute("INSERT INTO stickers VALUES('yay', 'h', 'mxc://glyphatlas.org/StickerPack1', 10)")
    con.execute("INSERT INTO events VALUES('$stk', '!r', '@u', ?, 's', 'm.sticker', 0, 'mxc://glyphatlas.org/StickerEv1', NULL)", (old_ms,))
    con.execute("INSERT INTO events VALUES('$iss_pic', '!r', '@u', ?, 'p', 'm.image', 0, 'mxc://glyphatlas.org/IssuePic1', NULL)", (old_ms,))
    con.execute("INSERT INTO events VALUES('$iss_txt', '!r', '@u', ?, 'file issue', 'm.text', 0, NULL, NULL)", (old_ms + 60_000,))
    con.execute("INSERT INTO issues VALUES('mkpoli/fish-bot', 1, 't', 'u', '!r', '$iss_txt', ?)", (old_ms + 60_000,))
    con.execute("INSERT INTO events VALUES('$thr_pic', '!r', '@u', ?, 'p', 'm.image', 0, 'mxc://glyphatlas.org/ActiveThread1', NULL)", (old_ms,))
    con.execute("INSERT INTO events VALUES('$thr_rep', '!r', '@v', ?, 'bump', 'm.text', 0, NULL, '$thr_pic')", (now_ms - 2 * DAY * 1000,))
    con.execute("INSERT INTO events VALUES('$cold_pic', '!r', '@u', ?, 'p', 'm.image', 0, 'mxc://glyphatlas.org/ColdPic1', NULL)", (old_ms - 3600_000,))
    con.execute("INSERT INTO picture_places VALUES('$pp', '!r', ?, 'mxc://glyphatlas.org/PicPlace1', '[]')", (old_ms,))
    con.commit()
    con.close()

    spared = prune.fish_bot_spared_media(db, cutoff_ms)
    assert spared == {"StickerPack1", "StickerEv1", "IssuePic1", "ActiveThread1", "PicPlace1"}
    assert "ColdPic1" not in spared


def test_offloads_to_b2_before_unlinking_and_keeps_on_b2_error(prune, monkeypatch):
    now = time.time()
    prune.ARCHIVED_UNTIL.write_text(str(int(now)))
    ok_file = put(prune, "blob_ok", age_days=40, read_days=35)
    fail_file = put(prune, "blob_fail", age_days=40, read_days=35)

    uploaded: list[str] = []

    class FakeClient:
        def exists(self, rel: str) -> bool:
            return False

        def put_file(self, rel: str, src: Path) -> None:
            if "blob_fail" in rel:
                raise RuntimeError("b2 timeout")
            uploaded.append(rel)

    monkeypatch.setattr(prune.b2_s3, "load_b2_env", lambda path: object())
    monkeypatch.setattr(prune.b2_s3, "B2Client", lambda cfg: FakeClient())
    assert run(prune, monkeypatch) == 0
    assert uploaded == ["blobs/blob_ok"]
    assert not ok_file.exists()
    assert fail_file.exists()


def test_fails_closed_without_b2_credentials(prune, monkeypatch):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    old = put(prune, "old", age_days=40, read_days=35)
    monkeypatch.setattr(prune.b2_s3, "load_b2_env", lambda path: None)
    assert run(prune, monkeypatch) == 1
    assert old.exists()

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

DAY = 86400


TABLES = ("issues", "elsewhere", "drafts", "issue_questions", "job_lists", "jobs", "deferred", "compendium_writes", "facts",
          "lessons", "stickers")


def bot_db(path: Path) -> Path:
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE events(event_id TEXT, room_id TEXT, sender TEXT, ts INTEGER, media TEXT, reply_to TEXT)")
        for table in TABLES:
            db.execute(f"CREATE TABLE {table}(id INTEGER, text TEXT)")
        db.commit()
    return path


def ev(name: str) -> str:
    return "$" + name.ljust(43, "x")


def post(module, name: str, *, days: float, media: str = "", reply_to: str = "", sender: str = "@a:x", minutes: float = 0) -> None:
    ts = int((time.time() - days * DAY + minutes * 60) * 1000)
    with contextlib.closing(sqlite3.connect(module.BOT_DB)) as db:
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (ev(name), "!r:x", sender, ts,
                   f"mxc://glyphatlas.org/{media}" if media else "", ev(reply_to) if reply_to else ""))
        db.commit()


def listed(module, table: str, text: str) -> None:
    with contextlib.closing(sqlite3.connect(module.BOT_DB)) as db:
        db.execute(f"INSERT INTO {table} VALUES(1, ?)", (text,))
        db.commit()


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
    monkeypatch.setattr(module, "TOKEN", token)
    monkeypatch.setattr(module, "state_media", lambda token: {"avatar"})
    monkeypatch.setattr(module, "read_media", lambda ids, token, thumbnails=None: 0)
    monkeypatch.setattr(module, "POINTED_AT", tmp_path / "pointed-at.json")
    monkeypatch.setattr(module, "BOT_DB", bot_db(tmp_path / "chat.sqlite3"))
    monkeypatch.setattr(module, "GITHUB_TOKEN", token)
    module.real_issue_points = module.issue_points
    monkeypatch.setattr(module, "issue_points", lambda state, token: (set(), set()))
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
    def unread(ids, token, thumbnails=None):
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


def test_a_message_in_a_list_of_the_bot_keeps_its_pictures(prune):
    post(prune, "other", days=40, media="somebody-else", sender="@b:x")
    post(prune, "early", days=40, media="too-early", minutes=-30)
    post(prune, "picture", days=40, media="just-before", minutes=-2)
    post(prune, "asked", days=40, media="own", reply_to="origin")
    post(prune, "origin", days=45, media="answered", sender="@b:x")
    post(prune, "later", days=40, media="after", minutes=3)
    listed(prune, "issues", ev("asked"))
    listed(prune, "stickers", "mxc://glyphatlas.org/yay")
    listed(prune, "compendium_writes", '{"url": "mxc://glyphatlas.org/evidence"}')
    assert prune.pointed_at({}, time.time()) == {"own", "just-before", "answered", "yay", "evidence"}


def test_an_old_picture_answered_lately_belongs_to_an_open_conversation(prune):
    post(prune, "old", days=60, media="open")
    post(prune, "reply", days=2, reply_to="old", sender="@b:x")
    post(prune, "older", days=60, media="closed", sender="@c:x")
    post(prune, "old-reply", days=50, reply_to="older", sender="@b:x")
    assert prune.pointed_at({}, time.time()) == {"open"}


def test_issues_are_read_page_by_page_and_then_only_the_news(prune, monkeypatch):
    event = ev("event")
    asked: list[str] = []

    class Answer(io.BytesIO):
        headers: dict = {}

    def urlopen(req, timeout=None):
        asked.append(req.full_url)
        rows = []
        answer = Answer()
        if "/glyph-atlas/issues?" in req.full_url and "since" not in req.full_url:
            rows = [{"title": "t", "body": f"https://matrix.to/#/!r:x/{event.replace('$', '%24')}", "updated_at": "2026-12-01T00:00:00Z"}]
            answer.headers = {"Link": '<https://api.github.com/next>; rel="next"'}
        elif req.full_url.endswith("/next"):
            rows = [{"title": "t", "body": "https://h/_matrix/client/v1/media/download/glyphatlas.org/pic", "updated_at": "2026-12-02T00:00:00Z"}]
        answer.write(json.dumps(rows).encode())
        answer.seek(0)
        return answer

    monkeypatch.setattr(prune.urllib.request, "urlopen", urlopen)
    state: dict = {}
    assert prune.real_issue_points(state, "t") == ({"pic"}, {event})
    asked.clear()
    assert prune.real_issue_points(json.loads(json.dumps(state)), "t") == ({"pic"}, {event})
    assert any("/glyph-atlas/issues?" in one and "since=2026-12-02" in one for one in asked)


def test_kept_uploads_are_read_again_only_after_some_days(prune, monkeypatch):
    read: list[str] = []

    def read_media(ids, token, thumbnails=None):
        read.extend(ids)
        return int(ids == {"gone"})

    monkeypatch.setattr(prune, "read_media", read_media)
    state: dict = {}
    now = time.time()
    assert prune.read_pointed_at({"a", "gone"}, state, "t", now) == 1
    assert prune.read_pointed_at({"a", "gone"}, state, "t", now + DAY) == 1
    assert read == ["a", "gone", "gone"], "one that was gone is asked for again, since it may be back"
    assert prune.read_pointed_at({"a"}, state, "t", now + 21 * DAY) == 0
    assert read == ["a", "gone", "gone", "a"]


def test_one_unreadable_upload_stops_the_removal_and_loses_no_progress(prune, monkeypatch):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    old = put(prune, "old", age_days=40, read_days=35)
    listed(prune, "stickers", "mxc://glyphatlas.org/a mxc://glyphatlas.org/broken mxc://glyphatlas.org/c")

    def read_media(ids, token, thumbnails=None):
        if "broken" in ids:
            raise OSError("502")
        return 0

    monkeypatch.setattr(prune, "read_media", read_media)
    with pytest.raises(RuntimeError, match="broken"):
        run(prune, monkeypatch)
    assert old.exists() and set(json.loads(prune.POINTED_AT.read_text())["read"]) == {"a", "c"}


def test_seeding_forgets_when_uploads_were_read(prune, monkeypatch):
    prune.save_state({"read": {"a": 1}, "media": ["a"]})
    assert run(prune, monkeypatch, "--seed-last-read", "5") == 0
    assert prune.load_state() == {"media": ["a"]}


def test_the_database_of_another_account_is_read_by_that_account(prune, monkeypatch):
    asked = {}

    def child(command, **options):
        asked.update(options, command=command)
        return subprocess.CompletedProcess(command, 0, stdout='["pic"]')

    monkeypatch.setattr(prune.os, "getuid", lambda: 0 if os.stat(prune.BOT_DB).st_uid else 1)
    monkeypatch.setattr(prune.subprocess, "run", child)
    assert prune.bot_media_as_owner({ev("a")}, 5.0) == {"pic"}
    assert asked["user"] == os.stat(prune.BOT_DB).st_uid and asked["umask"] == 0o077
    assert json.loads(asked["env"]["CHAT_MEDIA_PRUNE"]) == [[ev("a")], 5.0]


def test_the_child_prints_the_uploads(prune, monkeypatch, capsys):
    post(prune, "a", days=40, media="pic")
    monkeypatch.setenv("CHAT_MEDIA_PRUNE", json.dumps([[ev("a")], time.time()]))
    assert run(prune, monkeypatch, "--bot-media") == 0
    assert json.loads(capsys.readouterr().out) == ["pic"]


def test_removes_nothing_when_what_is_pointed_at_cannot_be_read(prune, monkeypatch):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    old = put(prune, "old", age_days=40, read_days=35)

    def unreachable(state, token):
        raise OSError("GitHub is down")

    monkeypatch.setattr(prune, "issue_points", unreachable)
    with pytest.raises(OSError):
        run(prune, monkeypatch)
    assert old.exists()


def test_a_dry_run_leaves_no_state_and_a_run_does(prune, monkeypatch, capsys):
    prune.ARCHIVED_UNTIL.write_text(str(int(time.time())))
    listed(prune, "stickers", "mxc://glyphatlas.org/yay")
    assert run(prune, monkeypatch, "--dry-run") == 0
    assert not prune.POINTED_AT.exists() and "1 pointed at" in capsys.readouterr().out
    assert run(prune, monkeypatch) == 0
    assert list(json.loads(prune.POINTED_AT.read_text())["read"]) == ["yay"]

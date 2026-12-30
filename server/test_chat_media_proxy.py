from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest


def load_proxy():
    path = Path(__file__).with_name("chat-media-proxy")
    loader = importlib.machinery.SourceFileLoader("chat_media_proxy", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeB2:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs
        self.gets: list[str] = []

    def get_to_file(self, rel_path: str, dest: Path) -> int | None:
        self.gets.append(rel_path)
        data = self.blobs.get(rel_path)
        if data is None:
            return None
        dest.write_bytes(data)
        return len(data)


def test_b2_config_forbids_r2_and_non_b2_or_http():
    proxy = load_proxy()
    for bad in (
        "https://abc.r2.cloudflarestorage.com",
        "http://s3.us-west-004.backblazeb2.com",
        "https://evil.example.com",
    ):
        with pytest.raises(ValueError):
            proxy.b2_s3.B2Config(
                endpoint=bad,
                region="us-west-004",
                bucket="glyph-atlas",
                prefix="matrix-media",
                access_key_id="k",
                secret_access_key="s",
            )


def test_parse_media_target():
    proxy = load_proxy()
    assert proxy.parse_media_target("/_matrix/client/v1/media/download/glyphatlas.org/AbCdEf123456") == (
        "glyphatlas.org", "AbCdEf123456"
    )
    assert proxy.parse_media_target("/_matrix/media/v3/thumbnail/glyphatlas.org/AbCdEf123456?width=320&height=240") == (
        "glyphatlas.org", "AbCdEf123456"
    )
    assert proxy.parse_media_target("/_matrix/federation/v1/media/download/AbCdEf123456") == (
        "glyphatlas.org", "AbCdEf123456"
    )
    assert proxy.parse_media_target("/_matrix/client/v3/sync") is None


def test_proxy_restores_evicted_media_from_b2_and_preserves_auth(tmp_path):
    proxy = load_proxy()
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    index_db = tmp_path / "index.sqlite3"
    con = sqlite3.connect(index_db)
    con.execute("CREATE TABLE media_index(media_id TEXT, sha TEXT, width INT, height INT)")
    valid_sha = "S0rubsKrl8WkuYbcAQ901SVFGr2xUoxk4NcdPfaZGKM"
    con.execute("INSERT INTO media_index VALUES('EvictedMedia123', ?, 0, 0)", (valid_sha,))
    con.execute("INSERT INTO media_index VALUES('EvictedMedia123', '../etc/passwd', 0, 0)")
    con.commit()
    con.close()

    # Fake Continuwuity upstream: requires Bearer ok; serves media_dir/valid_sha if present, else 404.
    class UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer ok":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"unauthorized")
                return
            blob = media_dir / valid_sha
            if "EvictedMedia123" in self.path and blob.exists():
                data = blob.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"not found")

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    up_port = upstream.server_address[1]
    t_up = threading.Thread(target=upstream.serve_forever, daemon=True)
    t_up.start()

    fake_b2 = FakeB2({f"blobs/{valid_sha}": b"\x89PNG-restored-from-b2"})
    srv = proxy.MediaFallbackServer(
        ("127.0.0.1", 0),
        b2_client=fake_b2,
        media_dir=media_dir,
        index_db=index_db,
        upstream_host="127.0.0.1",
        upstream_port=up_port,
    )
    proxy_port = srv.server_address[1]
    t_px = threading.Thread(target=srv.serve_forever, daemon=True)
    t_px.start()

    try:
        # 1. Unauthenticated request returns 401 and NEVER touches B2.
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"http://127.0.0.1:{proxy_port}/_matrix/client/v1/media/download/glyphatlas.org/EvictedMedia123")
        assert err.value.code == 401
        assert fake_b2.gets == []

        # 2. Authenticated 404 triggers B2 restore -> writes blob -> retries -> 200 OK.
        req = urllib.request.Request(
            f"http://127.0.0.1:{proxy_port}/_matrix/client/v1/media/download/glyphatlas.org/EvictedMedia123",
            headers={"Authorization": "Bearer ok"},
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
            assert resp.read() == b"\x89PNG-restored-from-b2"
        assert (media_dir / valid_sha).read_bytes() == b"\x89PNG-restored-from-b2"
        assert fake_b2.gets == [f"blobs/{valid_sha}"]

        # 3. Second request is a fast local cache HIT (no second B2 fetch).
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 200
        assert fake_b2.gets == [f"blobs/{valid_sha}"]

        # 4. Unknown media stays 404 without crashing.
        req_missing = urllib.request.Request(
            f"http://127.0.0.1:{proxy_port}/_matrix/client/v1/media/download/glyphatlas.org/UnknownMedia999",
            headers={"Authorization": "Bearer ok"},
        )
        with pytest.raises(urllib.error.HTTPError) as err2:
            urllib.request.urlopen(req_missing)
        assert err2.value.code == 404
    finally:
        srv.shutdown()
        upstream.shutdown()

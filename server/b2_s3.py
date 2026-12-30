"""Minimal stdlib-only streaming AWS SigV4 client for Backblaze B2 S3-compatible storage."""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import hmac
import http.client
import os
import ssl
import urllib.parse
from pathlib import Path

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
CHUNK_SIZE = 256 * 1024


@dataclasses.dataclass(frozen=True)
class B2Config:
    endpoint: str
    region: str
    bucket: str
    prefix: str
    access_key_id: str
    secret_access_key: str

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlparse(self.endpoint)
        host = (parsed.hostname or "").lower()
        if "r2.cloudflarestorage.com" in host:
            raise ValueError("Cloudflare R2 endpoints are forbidden; use Backblaze B2 only")
        if parsed.scheme != "https" or not host.endswith(".backblazeb2.com"):
            raise ValueError(f"endpoint must be an https://*.backblazeb2.com URL, got {self.endpoint!r}")
        if not self.bucket or not self.access_key_id or not self.secret_access_key:
            raise ValueError("incomplete Backblaze B2 configuration")

    def object_key(self, rel_path: str) -> str:
        prefix = self.prefix.strip("/")
        rel = rel_path.lstrip("/")
        return f"{prefix}/{rel}" if prefix else rel


def load_b2_env(env_path: Path | None = None) -> B2Config | None:
    """Load Backblaze B2 credentials from process environment first, then env_path if readable."""
    keys = ("B2_ENDPOINT", "B2_REGION", "B2_BUCKET", "B2_PREFIX", "B2_ACCESS_KEY_ID", "B2_SECRET_ACCESS_KEY")
    values: dict[str, str] = {k: os.environ[k] for k in keys if os.environ.get(k)}
    if not values.get("B2_ACCESS_KEY_ID") and env_path is not None:
        try:
            text = env_path.read_text(encoding="utf-8")
        except (FileNotFoundError, PermissionError, OSError):
            text = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key not in values:
                values[key] = val.strip().strip('"').strip("'")
    if not values.get("B2_ACCESS_KEY_ID"):
        return None
    return B2Config(
        endpoint=values.get("B2_ENDPOINT", "https://s3.us-west-004.backblazeb2.com"),
        region=values.get("B2_REGION", "us-west-004"),
        bucket=values.get("B2_BUCKET", "glyph-atlas"),
        prefix=values.get("B2_PREFIX", "matrix-media"),
        access_key_id=values["B2_ACCESS_KEY_ID"],
        secret_access_key=values["B2_SECRET_ACCESS_KEY"],
    )


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _sign(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    return _sign(k_service, "aws4_request")


def _file_sha256(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK_SIZE):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


class B2Client:
    """Thin streaming path-style S3 SigV4 client for Backblaze B2."""

    def __init__(self, cfg: B2Config, *, timeout: float = 60.0) -> None:
        self.cfg = cfg
        self.timeout = timeout
        parsed = urllib.parse.urlparse(cfg.endpoint)
        self.host = parsed.netloc
        self._ssl_ctx = ssl.create_default_context()

    def _signed_headers(self, method: str, canonical_uri: str, payload_hash: str,
                        content_type: str = "", content_length: int | None = None) -> dict[str, str]:
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        headers = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            headers["content-type"] = content_type
        signed_keys = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
        signed_headers = ";".join(signed_keys)
        canonical_request = "\n".join((method, canonical_uri, "", canonical_headers, signed_headers, payload_hash))
        credential_scope = f"{date_stamp}/{self.cfg.region}/s3/aws4_request"
        string_to_sign = "\n".join((
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ))
        signature = hmac.new(
            _signing_key(self.cfg.secret_access_key, date_stamp, self.cfg.region),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        req_headers = {
            "Host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.cfg.access_key_id}/{credential_scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }
        if content_type:
            req_headers["Content-Type"] = content_type
        if content_length is not None:
            req_headers["Content-Length"] = str(content_length)
        return req_headers

    def _uri(self, rel_path: str) -> str:
        key = self.cfg.object_key(rel_path)
        return "/" + urllib.parse.quote(f"{self.cfg.bucket}/{key.lstrip('/')}", safe="/-_.~")

    def exists(self, rel_path: str) -> bool:
        uri = self._uri(rel_path)
        headers = self._signed_headers("HEAD", uri, EMPTY_SHA256)
        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.request("HEAD", uri, headers=headers)
            resp = conn.getresponse()
            resp.read()
            if resp.status == 200:
                return True
            if resp.status == 404:
                return False
            raise RuntimeError(f"B2 HEAD {rel_path} returned HTTP {resp.status}")
        finally:
            conn.close()

    def get_to_file(self, rel_path: str, dest: Path) -> int | None:
        """Stream object from B2 directly into dest. Returns byte count, or None on 404."""
        uri = self._uri(rel_path)
        headers = self._signed_headers("GET", uri, EMPTY_SHA256)
        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.request("GET", uri, headers=headers)
            resp = conn.getresponse()
            if resp.status == 404:
                resp.read()
                return None
            if resp.status != 200:
                err = resp.read(256)
                raise RuntimeError(f"B2 GET {rel_path} returned HTTP {resp.status}: {err!r}")
            written = 0
            with dest.open("wb") as fh:
                while chunk := resp.read(CHUNK_SIZE):
                    fh.write(chunk)
                    written += len(chunk)
            return written
        finally:
            conn.close()

    def put_file(self, rel_path: str, src: Path) -> None:
        """Stream local file src to B2 without loading it into memory."""
        payload_hash, size = _file_sha256(src)
        uri = self._uri(rel_path)
        headers = self._signed_headers("PUT", uri, payload_hash, content_type="application/octet-stream", content_length=size)
        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.putrequest("PUT", uri, skip_host=True)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.endheaders()
            with src.open("rb") as fh:
                while chunk := fh.read(CHUNK_SIZE):
                    conn.send(chunk)
            resp = conn.getresponse()
            body = resp.read(256)
            if resp.status not in (200, 201):
                raise RuntimeError(f"B2 PUT {rel_path} returned HTTP {resp.status}: {body!r}")
        finally:
            conn.close()

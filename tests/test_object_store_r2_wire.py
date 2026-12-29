"""The real SDK against a local server with R2's documented and observed S3 behavior."""
import base64
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import obstore.store
import pytest

from treg.config import Settings
from treg.infra.object_store import ObjectStoreError, build_r2

MB = 1024 * 1024
NAME = "hosted-media/call-v1/" + "a" * 64


class _R2(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.objects: dict[str, bytes] = {}
        self.parts: dict[int, bytes] = {}
        self.checksums: list[str | None] = []
        self.fail_complete = False


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _answer(self, status=200, body=b""):
        self.send_response(status)
        self.send_header("ETag", '"etag"')
        self.send_header("Last-Modified", "Thu, 01 Jan 2026 00:00:00 GMT")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _request(self):
        url = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return url.path, parse_qs(url.query, keep_blank_values=True), body

    def do_POST(self):
        path, query, _ = self._request()
        if "uploads" in query:
            return self._answer(body=b"<InitiateMultipartUploadResult><Bucket>b</Bucket><Key>k</Key>"
                                     b"<UploadId>u</UploadId></InitiateMultipartUploadResult>")
        if self.server.fail_complete:
            return self._answer(503)
        self.server.objects[path] = b"".join(part for _, part in sorted(self.server.parts.items()))
        self._answer(body=b"<CompleteMultipartUploadResult><ETag>etag</ETag></CompleteMultipartUploadResult>")

    def do_PUT(self):
        path, query, body = self._request()
        checksum = self.headers.get("x-amz-checksum-sha256")
        if self.headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
            return self._answer(400)
        if "partNumber" not in query:
            self.server.checksums.append(checksum)
            self.server.objects[path] = body
        elif checksum:
            return self._answer(501, b"<Error><Code>NotImplemented</Code></Error>")
        else:
            self.server.parts[int(query["partNumber"][0])] = body
        self._answer()

    def do_DELETE(self):
        self._request()
        self._answer(204)


@pytest.fixture
def r2(monkeypatch):
    server = _R2()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = obstore.store.S3Store

    def plain_http(bucket, *, client_options, **kwargs):
        return real(bucket, client_options={**client_options, "allow_http": True}, **kwargs)

    monkeypatch.setattr(obstore.store, "S3Store", plain_http)
    settings = Settings(_env_file=None, archive_object_store_bucket="b",
                        archive_object_store_endpoint=f"http://127.0.0.1:{server.server_port}",
                        archive_object_store_access_key_id="fake", archive_object_store_secret_access_key="fake")
    yield server, build_r2(settings, max_body_bytes=64 * MB, timeout_s=20)
    server.shutdown()
    server.server_close()


async def _chunks(body):
    for start in range(0, len(body), MB):
        yield body[start:start + MB]


async def test_an_object_above_one_part_is_stored_whole(r2):
    server, store = r2
    body = b"a" * (8 * MB) + b"b" * (8 * MB) + b"tail"
    await store.put_named_stream(NAME, _chunks(body), len(body))
    assert list(server.objects.values()) == [body]


async def test_a_single_request_object_keeps_its_sha256_checksum(r2):
    server, store = r2
    await store.put_named_stream(NAME, _chunks(b"small"), 5)
    assert list(server.objects.values()) == [b"small"]
    assert server.checksums == [base64.b64encode(hashlib.sha256(b"small").digest()).decode()]


async def test_a_failed_completion_names_its_status_and_publishes_nothing(r2):
    server, store = r2
    server.fail_complete = True
    body = b"a" * (8 * MB + 1)
    with pytest.raises(ObjectStoreError) as failed:
        await store.put_named_stream(NAME, _chunks(body), len(body))
    assert (failed.value.reason, failed.value.status) == ("upstream_error", 503)
    assert server.objects == {}

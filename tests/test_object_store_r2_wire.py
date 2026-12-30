"""The real SDK against a local server with R2's documented and observed S3 behavior."""
import base64
import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import obstore.store
import pytest

from treg.config import Settings
from treg.infra.object_store import ObjectStoreError, build_r2, call_name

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
        self.lose_answer_of_next_put = False
        self.list_status = self.delete_status = 200
        self.listed: list[str] = []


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
        return unquote(url.path), parse_qs(url.query, keep_blank_values=True), body

    def do_POST(self):
        path, query, body = self._request()
        if "delete" in query:
            if self.server.delete_status != 200:
                return self._answer(self.server.delete_status)
            key = re.search(rb"<Key>([^<]+)</Key>", body)[1].decode()
            self.server.objects.pop(f"{path}/{key}", None)
            return self._answer(body=f"<DeleteResult><Deleted><Key>{key}</Key></Deleted></DeleteResult>".encode())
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
        if self.headers.get("If-None-Match") == "*" and path in self.server.objects:
            return self._answer(412, b"<Error><Code>PreconditionFailed</Code></Error>")
        if "partNumber" not in query:
            self.server.checksums.append(checksum)
            self.server.objects[path] = body
            if self.server.lose_answer_of_next_put:
                self.server.lose_answer_of_next_put = False
                return self._answer(503)
        elif checksum:
            return self._answer(501, b"<Error><Code>NotImplemented</Code></Error>")
        else:
            self.server.parts[int(query["partNumber"][0])] = body
        self._answer()

    def do_GET(self):
        path, query, _ = self._request()
        if "list-type" in query:
            return self._list(query)
        if path not in self.server.objects:
            return self._answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
        self._answer(body=self.server.objects[path])

    def _list(self, query):
        if self.server.list_status != 200:
            return self._answer(self.server.list_status)
        prefix, after = query["prefix"][0], query.get("continuation-token", query.get("start-after", [""]))[0]
        self.server.listed.append(after)
        keys = sorted(key for path in self.server.objects
                      if (key := path.removeprefix("/b/")).startswith(prefix) and key > after)
        page = keys[:2]
        rows = "".join(f"<Contents><Key>{key}</Key><Size>{len(self.server.objects['/b/' + key])}</Size>"
                       "<LastModified>2026-01-01T00:00:00.000Z</LastModified><ETag>e</ETag></Contents>"
                       for key in page)
        more = f"<NextContinuationToken>{page[-1]}</NextContinuationToken>" if len(keys) > 2 else ""
        self._answer(body=f"<ListBucketResult>{rows}{more}</ListBucketResult>".encode())

    def do_DELETE(self):
        self._request()
        self._answer(204)


@pytest.fixture
def r2(monkeypatch):
    server = _R2()
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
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


REF = "0123456789abcdef" * 2


@pytest.mark.parametrize("suffix", ["", ":r1", ":r1:p2", ":v", ":v2", ":n", ":u", ":fallback", ":s2.0", ":s2.0:r1:p3"])
async def test_a_call_object_is_read_and_deleted_by_its_name(r2, suffix):
    server, store = r2
    name = call_name(7, REF + suffix)
    await store.create_call(name, b"frame")
    assert server.objects == {f"/b/calls/7/{REF}{suffix}": b"frame"}
    assert await store.get_call(name) == b"frame"
    await store.delete_call(name)
    await store.delete_call(name)
    assert await store.get_call(name) is None


@pytest.mark.parametrize("org_id, ref", [
    (7, ""), (7, REF[:-1]), (7, REF.upper()), (7, "sf1_" + REF), (7, REF + ":"), (7, REF + "/x"), (7, REF + "/../8"),
    (7, REF + ":r1\n"), (7, REF + ":r1" * 7), (0, REF), (-1, REF), ("7/8", REF)])
async def test_a_name_that_is_not_one_call_is_refused(r2, org_id, ref):
    server, store = r2
    with pytest.raises(ValueError):
        call_name(org_id, ref)
    for use in (store.get_call, store.delete_call, lambda name: store.create_call(name, b"x")):
        with pytest.raises(ValueError):
            await use(f"calls/{org_id}/{ref}")
    assert server.objects == {}


async def test_a_stored_call_is_never_overwritten(r2):
    server, store = r2
    name = call_name(7, REF)
    await store.create_call(name, b"first")
    with pytest.raises(ObjectStoreError) as refused:
        await store.create_call(name, b"other")
    assert refused.value.reason == "conflict"
    assert await store.get_call(name) == b"first"


async def test_an_upload_whose_answer_was_lost_succeeds_when_sent_again(r2):
    server, store = r2
    name = call_name(7, REF)
    server.lose_answer_of_next_put = True
    with pytest.raises(ObjectStoreError):
        await store.create_call(name, b"frame")
    await store.create_call(name, b"frame")
    assert await store.get_call(name) == b"frame"


async def test_listing_a_team_reads_every_page_and_no_other_team(r2):
    server, store = r2
    refs = [REF + suffix for suffix in ("", ":fallback", ":r1", ":r1:p1", ":r2")]
    for ref in refs:
        await store.create_call(call_name(7, ref), b"frame")
    await store.create_call(call_name(70, REF), b"other team")
    found = [item async for item in store.list_calls(7)]
    assert sorted(item.name for item in found) == sorted(call_name(7, ref) for ref in refs)
    assert {(item.size, item.modified_at.year) for item in found} == {(5, 2026)}
    assert len(server.listed) == 3
    rest = [item.name async for item in store.list_calls(7, after=call_name(7, refs[1]))]
    assert rest == [call_name(7, ref) for ref in refs[2:]]


async def test_a_listing_that_fails_raises_instead_of_ending_early(r2):
    server, store = r2
    await store.create_call(call_name(7, REF), b"frame")
    server.list_status = 503
    with pytest.raises(ObjectStoreError) as failed:
        [item async for item in store.list_calls(7)]
    assert failed.value.reason == "upstream_error"
    assert REF not in str(failed.value)


async def test_a_delete_that_fails_names_its_status(r2):
    server, store = r2
    await store.create_call(call_name(7, REF), b"frame")
    server.delete_status = 503
    with pytest.raises(ObjectStoreError) as failed:
        await store.delete_call(call_name(7, REF))
    assert (failed.value.reason, failed.value.status) == ("upstream_error", 503)
    assert await store.get_call(call_name(7, REF)) == b"frame"

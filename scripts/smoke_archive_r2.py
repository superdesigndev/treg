#!/usr/bin/env python3
"""Opt-in dev-bucket smoke: PUT, HEAD, GET. Leaves two tiny content-addressed objects.

TREG_ARCHIVE_OBJECT_STORE_* credentials must refer to the explicitly named dev/test bucket.
Run with: uv run --extra server python scripts/smoke_archive_r2.py
This is never part of CI and never creates buckets or changes cloud configuration.
"""
import asyncio
import hashlib
import os


async def run():
    from treg.config import Settings
    from treg.infra.object_store import open_r2, R2_ENDPOINT_RE

    settings = Settings(_env_file=None)
    required = ("endpoint", "bucket", "access_key_id", "secret_access_key")
    missing = ["TREG_ARCHIVE_OBJECT_STORE_" + name.upper() for name in required
               if not getattr(settings, "archive_object_store_" + name)]
    if missing:
        print("SKIP: missing dev object-store configuration: " + ", ".join(missing))
        return
    if os.environ.get('CI') or settings.archive_object_store_bucket != 'treg-archive-dev':
        raise SystemExit('Refusing: requires a matching explicit dev/test bucket outside CI')
    if not R2_ENDPOINT_RE.fullmatch(settings.archive_object_store_endpoint):
        raise SystemExit('Invalid R2 endpoint')
    body = b'treg archive R2 dev smoke v1\n'
    digest = hashlib.sha256(body).hexdigest()
    async with open_r2(settings) as store:
        uploaded = await store.put(body)
        assert uploaded.content_hash == digest
        assert await store.head(digest) == uploaded
        assert await store.get(digest) == body
    # The compressed form over the real wire: what is stored is smaller, what is read is the same.
    body = b'treg archive R2 dev smoke, compressed v1\n' * 1000
    async with open_r2(settings.model_copy(update={'archive_body_compress': True})) as store:
        uploaded = await store.put(body)
        assert uploaded.stored_size < len(body)
        assert (await store.head(uploaded.content_hash)).size == uploaded.stored_size
    async with open_r2(settings) as store:
        assert await store.get(uploaded.content_hash) == body
    print('PASS: upload checksum, HEAD, and exact GET verified, plain and compressed, in dev bucket')


if __name__ == '__main__':
    try:
        asyncio.run(run())
    except Exception:  # noqa: BLE001 - the smoke run hides config detail behind one message
        raise SystemExit('R2 smoke failed; check the dev configuration and bucket access') from None

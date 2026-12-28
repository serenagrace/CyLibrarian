import asyncio
import base64
import socket
import subprocess
from unittest.mock import AsyncMock

import pytest
from test_canalave import daemon

from cylibrarian.web_ingest import (
    IngestError,
    PublicResolver,
    describe,
    pixiv_headers,
    source_url,
    valid_target,
)

BOARD_NAME = base64.b64decode("aHlwbm9odWI=").decode()
BOARD_HOST = base64.b64decode("aHlwbm9odWIubmV0").decode()


def test_pixiv_credentials_must_be_private_and_ignored(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "canalave-web-credentials.json"
    path.write_text('{"pixiv_session":"synthetic_session"}')
    path.chmod(0o600)
    with pytest.raises(IngestError, match="ignored"):
        pixiv_headers()
    (tmp_path / ".gitignore").write_text("canalave-web-credentials.json\n")
    assert pixiv_headers()["Cookie"] == "PHPSESSID=synthetic_session"
    path.chmod(0o644)
    with pytest.raises(IngestError, match="private"):
        pixiv_headers()


def test_source_scope_and_private_addresses(monkeypatch):
    assert source_url("https://www.phixiv.net/en/artworks/123") == ("pixiv", "123")
    assert source_url(f"https://{BOARD_HOST}/index.php?page=post&s=view&id=123") == (
        BOARD_NAME,
        "123",
    )
    assert source_url("https://bsky.app/profile/a.example/post/123") == (
        "bluesky",
        ("a.example", "123"),
    )
    assert source_url("https://x.com/user/status/123") is None
    assert source_url("https://pixiv.net@localhost/artworks/123") is None
    with pytest.raises(IngestError):
        valid_target("https://127.0.0.1/test", {"127.0.0.1"})
    with pytest.raises(IngestError):
        valid_target("https://2130706433/test", {"2130706433"})

    async def run():
        loop = asyncio.get_running_loop()

        async def resolve(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        with pytest.raises(IngestError, match="non-public"):
            await PublicResolver().resolve("example.org", 443)

    asyncio.run(run())


def test_pixiv_pages_and_board_original(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    class Pixiv:
        async def json(self, url, hosts, headers=None):
            if url.endswith("/pages"):
                return {
                    "body": [
                        {"urls": {"original": f"https://i.pximg.net/{i}.png"}}
                        for i in range(3)
                    ]
                }
            return {
                "body": {
                    "userName": "artist",
                    "uploadDate": "2020",
                    "illustType": 0,
                    "tags": {"tags": [{"tag": "Blue Sky"}]},
                }
            }

    class Board:
        async def json(self, url, hosts):
            return [
                {
                    "file_url": f"https://{BOARD_HOST}/preview.jpg",
                    "owner": "uploader",
                    "tags": "one two",
                }
            ]

        async def read(self, url, hosts, limit):
            return (
                f'<a href="https://{BOARD_HOST}/original.jpg">Original Image</a> Posted: 2020-01-02 12:34:56'.encode(),
                "text/html",
            )

    async def run():
        pixiv = await describe(Pixiv(), "https://www.phixiv.net/en/artworks/123")
        assert len(pixiv["media"]) == 3
        assert pixiv["metadata"]["author"] == "artist"
        assert pixiv["tags"] == ["Blue Sky"]
        board = await describe(
            Board(), f"https://{BOARD_HOST}/index.php?page=post&s=view&id=123"
        )
        assert board["media"][0][0] == f"https://{BOARD_HOST}/original.jpg"
        assert board["metadata"]["uploader"] == "uploader"
        assert board["metadata"]["upload_date"] == "2020-01-02 12:34:56"
        assert "author" not in board["metadata"]

    asyncio.run(run())


def test_bluesky_original_blobs():
    did = "did:plc:" + "a" * 24
    cid = "b" * 40

    class Bluesky:
        async def json(self, url, hosts):
            if "resolveHandle" in url:
                return {"did": did}
            if "getPosts" in url:
                return {
                    "posts": [
                        {
                            "uri": f"at://{did}/app.bsky.feed.post/123",
                            "author": {"handle": "a.example"},
                            "labels": [{"val": "porn"}],
                            "record": {
                                "text": "post",
                                "tags": ["#Blue Sky"],
                                "embed": {
                                    "$type": "app.bsky.embed.video",
                                    "video": {"ref": {"$link": cid}},
                                },
                            },
                        }
                    ]
                }
            return {
                "id": did,
                "service": [
                    {
                        "id": "#atproto_pds",
                        "serviceEndpoint": "https://pds.host.bsky.network",
                    }
                ],
            }

    async def run():
        post = await describe(Bluesky(), "https://bsky.app/profile/a.example/post/123")
        assert post["nsfw"] is True
        assert post["tags"] == ["#Blue Sky"]
        assert "com.atproto.sync.getBlob" in post["media"][0][0]
        assert post["media"][0][1] == {"pds.host.bsky.network"}

    asyncio.run(run())


def test_bluesky_rejects_unvetted_media_server():
    did = "did:plc:" + "a" * 24

    class Bluesky:
        async def json(self, url, hosts):
            if "resolveHandle" in url:
                return {"did": did}
            if "getPosts" in url:
                return {
                    "posts": [
                        {"uri": f"at://{did}/app.bsky.feed.post/123", "record": {}}
                    ]
                }
            return {
                "id": did,
                "service": [
                    {"id": "#atproto_pds", "serviceEndpoint": "https://example.com"}
                ],
            }

    async def run():
        with pytest.raises(IngestError, match="not supported"):
            await describe(Bluesky(), "https://bsky.app/profile/a.example/post/123")

    asyncio.run(run())


def test_web_jobs_retry_atomically_and_deduplicate(daemon, monkeypatch):
    post = {
        "site": "pixiv",
        "url": "https://www.pixiv.net/artworks/123",
        "nsfw": True,
        "tags": ["#BlueSky"],
        "metadata": {"author": "artist"},
        "media": [
            ("https://i.pximg.net/a.png", {"i.pximg.net"}, {}),
            ("https://i.pximg.net/b.png", {"i.pximg.net"}, {}),
        ],
    }

    class FakeClient:
        fail = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def read(self, url, hosts, limit, headers=None, media=False):
            if self.fail and url.endswith("b.png"):
                raise IngestError("Test failure.")
            return url.encode(), "image/png"

    monkeypatch.setattr("cylibrarian.store.Client", FakeClient)
    monkeypatch.setattr("cylibrarian.store.describe", AsyncMock(return_value=post))

    async def run():
        await daemon.initialize()
        try:
            async with await daemon.store.connect() as conn:
                await conn.execute("INSERT INTO tags (name) VALUES ('blue_sky')")
            job = await daemon.submit("url", post["url"], "test", False, {})
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "failed"
            async with await daemon.store.connect() as conn:
                result = await conn.execute(
                    "SELECT count(*) AS n FROM web_ingest_entries"
                )
                assert (await result.fetchone())["n"] == 0
            assert (await daemon.ingest_retry(job["job_id"]))["found"]
            FakeClient.fail = False
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
            assert not (await daemon.store.portal_item(job["item_id"], True))["found"]
            assert not [
                item
                for item in (await daemon.store.portal_list())["items"]
                if item["kind"] == "file"
            ]
            items = (
                await daemon.store.portal_list(
                    include_nsfw=True, nsfw_only=True, query="Serena"
                )
            )["items"]
            assert len(items) == 2
            detail = await daemon.store.portal_item(items[0]["id"], True, True)
            assert detail["tags"] == ["blue_sky"]
            assert detail["source_links"] == [post["url"]]
            assert (await daemon.review_remove_tag(items[0]["id"], "blue_sky", True))[
                "found"
            ]
            post["tags"].append("new_site_tag")
            repeat = await daemon.submit("url", post["url"], "again", False, {})
            await daemon.store.process_next()
            assert (await daemon.job_status(repeat["job_id"]))["status"] == "complete"
            assert not (await daemon.store.portal_item(repeat["item_id"], True))[
                "found"
            ]
            updated = await daemon.store.portal_item(items[0]["id"], True, True)
            assert "blue_sky" not in updated["tags"]
            assert "new_site_tag" in updated["tags"]
            assert (
                len(
                    (
                        await daemon.store.portal_list(
                            include_nsfw=True, nsfw_only=True, query="Serena"
                        )
                    )["items"]
                )
                == 2
            )
            failing = await daemon.submit(
                "url", "https://www.pixiv.net/artworks/456", "failing", False, {}
            )
            original_add = daemon.store._add_tags
            calls = 0

            async def fail_second(*args):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise ValueError("synthetic transaction failure")
                return await original_add(*args)

            monkeypatch.setattr(daemon.store, "_add_tags", fail_second)
            post["url"] = "https://www.pixiv.net/artworks/456"
            await daemon.store.process_next()
            assert (await daemon.job_status(failing["job_id"]))["status"] == "failed"
            async with await daemon.store.connect() as conn:
                result = await conn.execute(
                    "SELECT count(*) AS n FROM web_ingest_entries WHERE job_id=%s",
                    (failing["job_id"],),
                )
                assert (await result.fetchone())["n"] == 0
            monkeypatch.setattr(daemon.store, "_add_tags", original_add)
            assert (await daemon.ingest_retry(failing["job_id"]))["found"]
            await daemon.store.process_next()
            assert (await daemon.job_status(failing["job_id"]))["status"] == "complete"
            assert {
                item["id"]
                for item in (
                    await daemon.store.portal_list(include_nsfw=True, query="Serena")
                )["items"]
            } == {item["id"] for item in items}
            updated = await daemon.store.portal_item(items[0]["id"], True)
            assert set(updated["source_links"]) == {
                "https://www.pixiv.net/artworks/123",
                "https://www.pixiv.net/artworks/456",
            }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_imported_url_annotations_migrate_to_each_item(daemon, monkeypatch):
    post = {
        "site": "pixiv",
        "url": "https://www.pixiv.net/artworks/123",
        "nsfw": False,
        "tags": [],
        "metadata": {},
        "media": [
            ("https://i.pximg.net/a.png", {"i.pximg.net"}, {}),
            ("https://i.pximg.net/b.png", {"i.pximg.net"}, {}),
        ],
    }

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def read(self, url, hosts, limit, headers=None, media=False):
            return url.encode(), "image/png"

    monkeypatch.setattr("cylibrarian.store.Client", FakeClient)
    monkeypatch.setattr("cylibrarian.store.describe", AsyncMock(return_value=post))

    async def run():
        await daemon.initialize()
        try:
            job = await daemon.submit("url", post["url"], "test", False, {"id": 123})
            item_id = job["item_id"]
            collection = await daemon.store.portal_collection_create("Links")
            await daemon.store.portal_collection_change(collection["id"], item_id, True)
            await daemon.review_add_tag(item_id, "manual")
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'web','note','"keep"'::jsonb,'user')""",
                    (item_id,),
                )
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','reviewed','test','accepted')""",
                    (item_id,),
                )

            retire = daemon.store._retire_web_item
            monkeypatch.setattr(daemon.store, "_retire_web_item", AsyncMock())
            await daemon.store.process_next()
            monkeypatch.setattr(daemon.store, "_retire_web_item", retire)
            assert (await daemon.store.portal_item(item_id))["found"]

            class FailAfterSources:
                def __init__(self, conn):
                    self.conn = conn

                async def execute(self, query, *args):
                    if query.lstrip().startswith("INSERT INTO metadata"):
                        raise RuntimeError("synthetic migration failure")
                    return await self.conn.execute(query, *args)

            with pytest.raises(RuntimeError, match="synthetic migration failure"):
                async with await daemon.store.connect() as conn:
                    await retire(FailAfterSources(conn), job["job_id"])
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS count FROM web_ingest_backups WHERE item_id=%s",
                    (item_id,),
                )
                assert (await cursor.fetchone())["count"] == 0
                cursor = await conn.execute(
                    """SELECT count(*) AS count FROM sources s
                       JOIN web_ingest_entries e ON e.item_id=s.item_id
                       WHERE e.job_id=%s AND s.reference=%s""",
                    (job["job_id"], post["url"]),
                )
                before_migration = (await cursor.fetchone())["count"]
            assert (await daemon.store.portal_item(item_id))["found"]
            await daemon.store.initialize()
            await daemon.store.initialize()
            assert not (await daemon.store.portal_item(item_id))["found"]
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT item_id FROM web_ingest_entries WHERE job_id=%s ORDER BY ordinal",
                    (job["job_id"],),
                )
                targets = [row["item_id"] for row in await cursor.fetchall()]
                assert len(targets) == 2
                cursor = await conn.execute(
                    """SELECT count(*) AS count FROM sources s
                       JOIN web_ingest_entries e ON e.item_id=s.item_id
                       WHERE e.job_id=%s AND s.reference=%s""",
                    (job["job_id"], post["url"]),
                )
                assert (await cursor.fetchone())["count"] == before_migration + 2
                cursor = await conn.execute(
                    "SELECT snapshot FROM web_ingest_backups WHERE item_id=%s",
                    (item_id,),
                )
                snapshot = (await cursor.fetchone())["snapshot"]
                assert snapshot["item"]["id"] == item_id
                assert snapshot["sources"][0]["metadata"] == {"id": 123}
                for target in targets:
                    detail = await daemon.store.portal_item(str(target))
                    assert "manual" in detail["tags"]
                    assert detail["source_links"] == [post["url"]]
                    assert any(
                        entry["key"] == "note" and entry["value"] == '"keep"'
                        for entry in detail["metadata"]
                    )
                    cursor = await conn.execute(
                        """SELECT EXISTS (
                             SELECT 1 FROM review_queue WHERE item_id=%s
                               AND suggestion='reviewed' AND status='accepted'
                           ) AS review,
                           EXISTS (SELECT 1 FROM collection_items
                                   WHERE item_id=%s AND collection_id=%s) AS member""",
                        (target, target, collection["id"]),
                    )
                    assert await cursor.fetchone() == {"review": True, "member": True}

            conflict = await daemon.submit("url", post["url"], "conflict", False, {})
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','reviewed','test','rejected')""",
                    (conflict["item_id"],),
                )
            await daemon.store.process_next()
            assert (await daemon.job_status(conflict["job_id"]))["status"] == "complete"
            assert (await daemon.store.portal_item(conflict["item_id"]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())

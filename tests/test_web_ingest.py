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
        "tags": ["#Blue Sky"],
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
            assert not [
                item
                for item in (await daemon.store.portal_list())["items"]
                if item["kind"] == "file"
            ]
            items = (await daemon.store.portal_list(include_nsfw=True, nsfw_only=True))[
                "items"
            ]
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
            updated = await daemon.store.portal_item(items[0]["id"], True, True)
            assert "blue_sky" not in updated["tags"]
            assert "new_site_tag" in updated["tags"]
            assert (
                len(
                    (await daemon.store.portal_list(include_nsfw=True, nsfw_only=True))[
                        "items"
                    ]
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
        finally:
            await daemon.shutdown()

    asyncio.run(run())

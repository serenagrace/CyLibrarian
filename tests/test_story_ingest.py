import asyncio
from pathlib import Path

import pytest
from test_canalave import daemon

from cylibrarian.story_ingest import (
    _ARCHIVE_HOST,
    _ARCHIVE_SITE,
    _LEGACY_HOST,
    archive_directory,
    describe_archive_story,
    describe_legacy_story,
    legacy_url,
)
from cylibrarian.web_ingest import IngestError

HOST = _ARCHIVE_HOST
BASE = f"https://{HOST}/example/"


class Source:
    def __init__(self):
        self.pages = {
            BASE: (
                '<h3 class="title">Example title</h3>'
                '<meta name="dcterms.creator" content="Example author">'
                '<meta name="dcterms.date" content="2020-01-02">'
                '<meta name="dcterms.description" content="Example description">'
                '<meta name="dcterms.subject" content="ab cd">'
                '<div class="chapter"><a href="part1.html">One</a>'
                '<a href="part2.html">Two</a><a href="part1.html">One</a></div>'
            ),
            f"https://{HOST}/Tags/ab.html": '<h3 class="title">Category: ab - first category</h3>',
            f"https://{HOST}/Tags/cd.html": '<h3 class="title">Category: cd - second category</h3>',
            BASE
            + "part1.html": (
                f'<nav>Outside</nav><article id="{_ARCHIVE_SITE}">'
                "<header>Header</header><section><p>First paragraph.</p>"
                "<p>Second paragraph.</p><hr><p>End.</p></section>"
                "<script>Ignored</script></article><footer>Outside</footer>"
            ),
            BASE
            + "part2.html": (
                f'<article id="{_ARCHIVE_SITE}"><section><p>Another page.</p>'
                "</section></article>"
            ),
        }

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self, url, hosts, limit):
        assert hosts == {HOST}
        assert len(self.pages[url].encode()) <= limit
        return self.pages[url].encode(), "text/html"


def test_archive_url_scope():
    assert archive_directory(BASE + "part1.html") == BASE
    assert archive_directory(BASE.rstrip("/")) == BASE
    assert archive_directory(f"https://{HOST}@localhost/example/") is None
    assert archive_directory(BASE + "../other/part.html") is None
    assert archive_directory(BASE + "part1.html?x=1") is None
    assert archive_directory(f"https://{HOST}/Tags/ab.html") is None


def test_story_metadata_categories_and_ordered_pages():
    async def run():
        story = await describe_archive_story(Source(), BASE + "part2.html")
        assert story["url"] == BASE
        assert story["title"] == "Example title"
        assert story["author"] == "Example author"
        assert story["date"] == "2020-01-02"
        assert story["description"] == "Example description"
        assert story["tags"] == ["first category", "second category"]
        assert [page["url"] for page in story["pages"]] == [
            BASE + "part1.html",
            BASE + "part2.html",
        ]
        assert story["pages"][0]["content"] == (
            "First paragraph.\n\nSecond paragraph.\n\n* * *\n\nEnd."
        )
        assert story["pages"][1]["content"] == "Another page."

    asyncio.run(run())


def test_legacy_story_sanitizes_page_and_metadata():
    url = f"https://www.{_LEGACY_HOST}/files/Authors/writer/story.html"

    class LegacySource:
        async def read(self, address, hosts, limit):
            assert address == url
            assert hosts == {f"www.{_LEGACY_HOST}"}
            return (
                b"<html><head><title>Example</title>"
                b'<meta name="keywords" content="one, two"></head>'
                b"<body><script>hidden</script><p>First line.</p>"
                b"<form>form text</form><p>Second line.</p>"
                b"<footer>navigation</footer></body></html>",
                "text/html",
            )

    async def run():
        story = await describe_legacy_story(LegacySource(), url)
        assert story["title"] == "Example"
        assert story["author"] == "writer"
        assert story["tags"] == ["one", "two"]
        assert story["pages"][0]["content"] == "First line.\n\nSecond line."
        assert legacy_url(url) == url
        assert legacy_url(url.replace("/story.html", "/../story.html")) is None
        assert legacy_url(url.replace("https://", "https://user@")) is None

    asyncio.run(run())


def test_legacy_plain_text_is_readable_without_html():
    url = f"https://{_LEGACY_HOST}/Authors/writer/story.txt"

    class Source:
        async def read(self, address, hosts, limit):
            return b"First paragraph.\r\n\r\n\r\nSecond paragraph.", "text/plain"

    async def run():
        story = await describe_legacy_story(Source(), url)
        assert story["author"] == "writer"
        assert story["pages"][0]["content"] == "First paragraph.\n\nSecond paragraph."

    asyncio.run(run())


def test_story_rejects_external_pages_and_missing_article():
    async def run():
        source = Source()
        source.pages[BASE] = source.pages[BASE].replace(
            "part2.html", "https://example.net/other.html"
        )
        with pytest.raises(IngestError, match="unsupported page"):
            await describe_archive_story(source, BASE)
        source = Source()
        source.pages[BASE + "part1.html"] = "<p>Not a story page.</p>"
        with pytest.raises(IngestError, match="content is unavailable"):
            await describe_archive_story(source, BASE)

    asyncio.run(run())


def test_story_submission_persists_pages_metadata_and_tags(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.store.Client", Source)

    async def run():
        await daemon.initialize()
        try:
            job = await daemon.submit("text", BASE, "example", True, {})
            assert job["status"] == "queued"
            assert not (await daemon.store.portal_item(job["item_id"]))["found"]
            assert [
                row["id"]
                for row in (
                    await daemon.store.portal_list(include_nsfw=True, item_kind="text")
                )["items"]
            ] == [job["item_id"]]
            assert not (
                await daemon.store.portal_list(include_nsfw=True, item_kind="media")
            )["items"]
            assert not (
                await daemon.store.portal_text_read(job["item_id"], include_nsfw=True)
            )["found"]
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
            assert not (await daemon.store.portal_item(job["item_id"]))["found"]
            detail = await daemon.store.portal_item(job["item_id"], True)
            assert detail["kind"] == "text"
            assert detail["name"] == "Example title"
            assert {
                "first_category",
                "second_category",
                "author_example_author",
                "erotica",
            } <= set(detail["tags"])
            assert BASE in detail["source_links"]
            assert [
                item["id"] for item in (await daemon.search("paragraph", True))["items"]
            ] == [job["item_id"]]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT ordinal,content FROM text_pages WHERE item_id=%s ORDER BY ordinal""",
                    (job["item_id"],),
                )
                pages = await cursor.fetchall()
                assert [row["ordinal"] for row in pages] == [0, 1]
                assert pages[1]["content"] == "Another page."
            blob = await daemon.store.portal_blob(job["item_id"], True)
            path = daemon.root / "blobs" / blob["sha256"][:2] / blob["sha256"]
            assert path.read_text() == "\n\n* * *\n\n".join(
                row["content"] for row in pages
            )
            assert not (await daemon.store.portal_text_read(job["item_id"]))["found"]
            reading = await daemon.store.portal_text_read(job["item_id"], 1, 0, True)
            assert reading["content"] == "Another page."
            assert reading["pages"] == 2
            assert (
                await daemon.store.portal_text_update(
                    job["item_id"],
                    item_title="Edited title",
                    author_name="New author",
                    page=1,
                    text="Corrected page.",
                    include_nsfw=True,
                )
            )["found"]
            updated = await daemon.store.portal_text_read(job["item_id"], None, 0, True)
            assert updated["title"] == "Edited title"
            assert updated["author"] == "New author"
            assert updated["content"].endswith("Corrected page.")
            new_blob = await daemon.store.portal_blob(job["item_id"], True)
            new_path = (
                daemon.root / "blobs" / new_blob["sha256"][:2] / new_blob["sha256"]
            )
            assert new_path.read_text() == updated["content"]
            assert [
                item["id"] for item in (await daemon.search("corrected", True))["items"]
            ] == [job["item_id"]]
            assert [
                item["id"]
                for item in (
                    await daemon.store.portal_list(
                        query="new author", include_nsfw=True, item_kind="text"
                    )
                )["items"]
            ] == [job["item_id"]]
            assert not (
                await daemon.store.portal_list(include_nsfw=True, item_kind="media")
            )["items"]
            collection = await daemon.store.portal_collection_create(
                "Writing", item_kind="text"
            )
            assert (
                await daemon.store.portal_collection_change(
                    collection["id"], job["item_id"], True, True, item_kind="text"
                )
            )["found"]
            assert all(
                entry["system_role"] in {"archive", "favorites"}
                for entry in (await daemon.store.portal_collections(include_nsfw=True))[
                    "collections"
                ]
            )
            assert (
                await daemon.store.portal_collections(
                    include_nsfw=True, item_kind="text"
                )
            )["collections"][0]["item_count"] == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_android_url_story_keeps_source_and_processes(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.store.Client", Source)

    async def run():
        await daemon.initialize()
        try:
            job = await daemon.submit(
                "url", BASE, BASE, False, {"source": "android"}, "Tester", "android"
            )
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT kind, reference FROM sources WHERE item_id=%s",
                    (job["item_id"],),
                )
                source = await cursor.fetchone()
                assert source["kind"] == "android"
                assert source["reference"] == BASE
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_story_failure_is_transactional_and_retryable(daemon, monkeypatch):
    source = Source()
    source.pages[BASE + "part2.html"] = "<p>No story.</p>"
    monkeypatch.setattr("cylibrarian.store.Client", lambda: source)

    async def run():
        await daemon.initialize()
        try:
            job = await daemon.submit("url", BASE, "Pending", False, {})
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "failed"
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM text_pages WHERE item_id=%s",
                    (job["item_id"],),
                )
                assert (await cursor.fetchone())["n"] == 0
            source.pages[BASE + "part2.html"] = Source().pages[BASE + "part2.html"]
            assert (await daemon.ingest_retry(job["job_id"]))["found"]
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_story_beyond_search_limit_fails_cleanly(daemon, monkeypatch):
    source = Source()
    words = " ".join(f"word{i:06}" for i in range(120000))
    source.pages[BASE + "part1.html"] = (
        f'<article id="{_ARCHIVE_SITE}"><p>{words}</p></article>'
    )
    monkeypatch.setattr("cylibrarian.store.Client", lambda: source)

    async def run():
        await daemon.initialize()
        try:
            job = await daemon.submit("url", BASE, "Pending", False, {})
            await daemon.store.process_next()
            status = await daemon.job_status(job["job_id"])
            assert status["status"] == "failed"
            assert "full-text search limit" in status["error"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM text_pages WHERE item_id=%s",
                    (job["item_id"],),
                )
                assert (await cursor.fetchone())["n"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_text_read_and_edit_over_real_ipc(daemon, tmp_path):
    from cynthia.utils.ipc import Client, Server

    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "text.sock"), daemon.operations)
        await server.start()
        try:
            client = Client({"LibrarianDaemon": str(tmp_path / "text.sock")})
            item = await daemon.submit("text", "Original.", "Original", True, {})
            await daemon.store.process_next()
            result = await client.request(
                "LibrarianDaemon",
                "portal_text_read",
                item_id=item["item_id"],
                page=0,
                include_nsfw=False,
            )
            assert not result["found"]
            result = await client.request(
                "LibrarianDaemon",
                "portal_text_update",
                item_id=item["item_id"],
                item_title="Edited",
                author_name="Writer",
                page=0,
                text="x" * 10000,
                include_nsfw=True,
            )
            assert result["found"]
            result = await client.request(
                "LibrarianDaemon",
                "portal_text_read",
                item_id=item["item_id"],
                page=0,
                include_nsfw=True,
            )
            assert result["title"] == "Edited"
            assert result["author"] == "Writer"
            assert result["content"] == "x" * 10000
            result = await client.request(
                "LibrarianDaemon",
                "portal_text_update",
                item_id=item["item_id"],
                page=0,
                text="corrected",
                edit_start=5000,
                edit_delete=1,
                revision=result["revision"],
                include_nsfw=True,
            )
            assert result["found"] and not result.get("conflict")
            result = await client.request(
                "LibrarianDaemon",
                "portal_text_read",
                item_id=item["item_id"],
                page=0,
                include_nsfw=True,
            )
            assert result["content"] == "x" * 5000 + "corrected" + "x" * 4999
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_text_uploads_preserve_bytes_and_are_searchable(daemon):
    examples = [
        ("one.TXT", b"\xef\xbb\xbfFirst\r\n\r\nparagraph.", "First\n\nparagraph."),
        ("two.txt", "Second\r\nparagraph.".encode("utf-16"), "Second\nparagraph."),
        ("three.txt", b"Third caf\xe9.", "Third caf\u00e9."),
    ]

    async def run():
        await daemon.initialize()
        try:
            ids = []
            for name, raw, expected in examples:
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(raw)
                job = await daemon.submit("file", stage["token"], name, True, {})
                assert [
                    row["id"]
                    for row in (
                        await daemon.store.portal_list(
                            include_nsfw=True, item_kind="text"
                        )
                    )["items"]
                    if row["id"] == job["item_id"]
                ]
                await daemon.store.process_next()
                assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
                item = await daemon.store.portal_text_read(job["item_id"], 0, 0, True)
                assert item["content"] == expected
                assert not (
                    await daemon.store.portal_text_read(job["item_id"], 0, 0, False)
                )["found"]
                blob = await daemon.store.portal_blob(job["item_id"], True)
                path = daemon.root / "blobs" / blob["sha256"][:2] / blob["sha256"]
                assert path.read_bytes() == raw
                ids.append(job["item_id"])
            text = await daemon.store.portal_list(include_nsfw=True, item_kind="text")
            assert {row["id"] for row in text["items"]} == set(ids)
            assert not (
                await daemon.store.portal_list(include_nsfw=True, item_kind="media")
            )["items"]
            assert (
                await daemon.store.portal_list(
                    query="paragraph", include_nsfw=True, item_kind="text"
                )
            )["total"] == 2
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_large_text_page_edits_check_revision_and_preserve_unicode(daemon):
    async def run():
        await daemon.initialize()
        try:
            original = "word " * 54000 + "😀 typo ending"
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_text(original, encoding="utf-8")
            job = await daemon.submit("file", stage["token"], "large.txt", False, {})
            await daemon.store.process_next()
            assert (await daemon.job_status(job["job_id"]))["status"] == "complete"
            item_id = job["item_id"]
            first = await daemon.store.portal_text_read(item_id, page=0)
            assert first["next_offset"] is not None
            start = original.index("typo")
            assert (
                await daemon.store.portal_text_update(
                    item_id,
                    page=0,
                    text="fixed",
                    edit_start=start,
                    edit_delete=4,
                    revision=first["revision"],
                )
            )["found"]
            changed = await daemon.store.portal_text_read(item_id, page=0, offset=start)
            assert changed["content"] == "fixed ending"
            assert changed["revision"] == first["revision"] + 1
            stale = await daemon.store.portal_text_update(
                item_id,
                page=0,
                text="lost",
                edit_start=start,
                edit_delete=5,
                revision=first["revision"],
            )
            assert stale["conflict"]
            with pytest.raises(ValueError, match="range"):
                await daemon.store.portal_text_update(
                    item_id,
                    page=0,
                    text="x",
                    edit_start=len(original) + 10,
                    edit_delete=0,
                    revision=changed["revision"],
                )
            aggregate = await daemon.store.portal_blob(item_id)
            blob = daemon.root / "blobs" / aggregate["sha256"][:2] / aggregate["sha256"]
            assert blob.read_text(encoding="utf-8") == original.replace("typo", "fixed")
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_invalid_text_upload_retains_staged_original(daemon):
    async def run():
        await daemon.initialize()
        try:
            stage = await daemon.prepare_upload()
            path = Path(stage["path"])
            path.write_bytes(b"binary\x00content")
            job = await daemon.submit("file", stage["token"], "invalid.txt", False, {})
            await daemon.store.process_next()
            status = await daemon.job_status(job["job_id"])
            assert status["status"] == "failed"
            assert "retained" in status["error"]
            assert path.read_bytes() == b"binary\x00content"
            assert not (await daemon.store.portal_text_read(job["item_id"]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())

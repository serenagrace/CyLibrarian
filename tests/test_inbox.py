import asyncio
import io
import json
import os
import tarfile
import time
import uuid

from test_canalave import daemon

from cylibrarian.inbox import Inbox


def archive(path, files):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))


async def discover(inbox):
    await inbox.scan()
    inbox.seen = {
        name: (identity, time.monotonic() - 61)
        for name, (identity, _) in inbox.seen.items()
    }
    await inbox.scan()


def test_split_takeout_metadata_and_restart(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            prefix = "Takeout/Google Photos/Photos from 2020/"
            image = b"synthetic-image-bytes"
            sidecar = {
                "title": "photo.jpg",
                "photoTakenTime": {"timestamp": "100000"},
                "geoData": {"latitude": 12.5, "longitude": 23.5},
                "description": "synthetic holiday",
                "people": [{"name": "example"}],
            }
            archive(folder / "first.tgz", [(prefix + "photo.jpg", image)])
            archive(
                folder / "second.tgz",
                [
                    (
                        prefix + "photo.jpg.supplemental-metadata.json",
                        json.dumps(sidecar).encode(),
                    )
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            await daemon.inbox.set_state("stopped")
            await daemon.inbox.process_next()
            status = await daemon.inbox.status()
            assert status["state"] == "stopped"
            assert status["files_processed"] == 1
            assert status["jobs"] == {"stored": 1, "queued": 1}
        finally:
            await daemon.shutdown()
        await daemon.initialize()
        try:
            assert (await daemon.inbox.status())["state"] == "stopped"
            await daemon.inbox.set_state("running")
            await daemon.inbox.process_next()
            status = await daemon.inbox.status()
            assert status["files_processed"] == 2
            assert status["jobs"] == {"stored": 2}
            assert not list((daemon.root / "ingest-inbox").iterdir())
            assert len(list((daemon.root / "ingest-sources").iterdir())) == 2
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT value FROM metadata WHERE namespace='google_photos'"
                )
                assert (await cur.fetchone())["value"] == sidecar
                cur = await conn.execute(
                    "SELECT count(*) AS count FROM analysis_jobs WHERE status='queued'"
                )
                assert (await cur.fetchone())["count"] == 1
            assert len((await daemon.search("synthetic holiday"))["items"]) == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_restart_cleans_committed_inbox_link_without_reimport(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "photo.jpg"
            path.write_bytes(b"synthetic-image")
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            source = next((daemon.root / "ingest-sources").iterdir())
            os.link(source, path)
        finally:
            await daemon.shutdown()
        await daemon.initialize()
        try:
            await discover(daemon.inbox)
            assert not path.exists()
            assert source.exists()
            assert (await daemon.inbox.status())["files_processed"] == 1
            assert (await daemon.inbox.status())["jobs"] == {"stored": 1}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_sidecar_filename_handles_renamed_media_without_guessing_duplicates(
    daemon, monkeypatch
):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "photos.tgz"
            renamed = {"title": "photo.jpg", "creationTime": {"timestamp": "1000"}}
            duplicate = {
                "title": "duplicate.jpg",
                "photoTakenTime": {"timestamp": "1000"},
            }
            archive(
                path,
                [
                    ("album/photo.jpg", b"original"),
                    ("album/photo(1).jpg", b"renamed"),
                    (
                        "album/photo(1).jpg.supplemental-metadata.json",
                        json.dumps(renamed).encode(),
                    ),
                    ("album/duplicate.jpg", b"first"),
                    ("album/duplicate.jpg", b"second"),
                    ("album/duplicate.jpg.json", json.dumps(duplicate).encode()),
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    """SELECT i.name, m.value FROM metadata m
                       JOIN items i ON i.id=m.item_id WHERE m.namespace='google_photos'"""
                )
                rows = await cur.fetchall()
            assert rows == [{"name": "photo(1).jpg", "value": renamed}]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_interrupted_and_corrupt_archives_keep_sources(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            path = folder / "first.tgz"
            archive(path, [("photo.jpg", b"one"), ("second.jpg", b"two")])
            await discover(daemon.inbox)
            calls = iter([True, False])
            await daemon.inbox.process_next(lambda: next(calls))
            assert path.exists()
            assert (await daemon.inbox.status())["files_processed"] == 1
            await daemon.inbox.process_next()
            assert (await daemon.inbox.status())["files_processed"] == 2
            assert not path.exists()

            bad = folder / "bad.tgz"
            bad.write_bytes(b"not an archive")
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            assert bad.exists()
            assert (await daemon.inbox.status())["jobs"]["failed"] == 1
            failed = next(
                job
                for job in (await daemon.inbox.status())["recent_jobs"]
                if job["name"] == "bad.tgz"
            )
            assert (await daemon.inbox.retry(failed["id"]))["found"]
            await daemon.inbox.process_next()
            assert bad.exists()
            assert (await daemon.inbox.status())["jobs"]["failed"] == 1
            assert not (await daemon.inbox.retry(str(uuid.uuid4())))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_truncated_and_special_member_archives_keep_sources(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            truncated = folder / "truncated.tgz"
            archive(truncated, [("photo.jpg", b"synthetic")])
            truncated.write_bytes(truncated.read_bytes()[:-12])
            special = folder / "special.tgz"
            with tarfile.open(special, "w:gz") as tar:
                member = tarfile.TarInfo("link")
                member.type = tarfile.SYMTYPE
                member.linkname = "elsewhere"
                tar.addfile(member)
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            await daemon.inbox.process_next()
            assert truncated.exists() and special.exists()
            assert (await daemon.inbox.status())["jobs"] == {"failed": 2}
            assert not list((daemon.root / "ingest-sources").iterdir())
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_collections_are_additive_and_retain_items(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "kept", "note", False, {})
            collection = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO collections (id, name) VALUES (%s, %s)",
                    (collection, "synthetic"),
                )
                await conn.execute(
                    "INSERT INTO collection_items (collection_id, item_id) VALUES (%s,%s)",
                    (collection, item["item_id"]),
                )
                await conn.execute("DELETE FROM collections WHERE id=%s", (collection,))
                cur = await conn.execute(
                    "SELECT id FROM items WHERE id=%s", (item["item_id"],)
                )
                assert await cur.fetchone()
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_retention_only_removes_verified_unchanged_sources(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            for name in ("first.jpg", "second.jpg"):
                (folder / name).write_bytes(b"synthetic-image")
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE inbox_jobs SET completed_at=now() - interval '31 days'"
                )
                cur = await conn.execute("SELECT id, name FROM inbox_jobs")
                jobs = {row["name"]: row["id"] for row in await cur.fetchall()}
            first = daemon.root / "ingest-sources" / str(jobs["first.jpg"])
            second = daemon.root / "ingest-sources" / str(jobs["second.jpg"])
            second.write_bytes(b"changed")
            old = time.time() - 31 * 86400
            os.utime(first, (old, old))
            os.utime(second, (old, old))
            await daemon.inbox.expire_sources()
            assert not first.exists()
            assert second.read_bytes() == b"changed"
            status = await daemon.inbox.status()
            assert status["jobs"] == {"expired": 1, "stored": 1}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_retention_preserves_replaced_busy_and_changed_sources(daemon, monkeypatch):
    busy = set()
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: path.name in busy)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            for name in ("replace.jpg", "busy.jpg", "race.jpg"):
                (folder / name).write_bytes(b"synthetic-image")
            await discover(daemon.inbox)
            for _ in range(3):
                await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE inbox_jobs SET completed_at=now() - interval '31 days'"
                )
                cur = await conn.execute("SELECT id, name FROM inbox_jobs")
                jobs = {row["name"]: row["id"] for row in await cur.fetchall()}
            sources = daemon.root / "ingest-sources"
            paths = {name: sources / str(job) for name, job in jobs.items()}
            old = time.time() - 31 * 86400
            for path in paths.values():
                os.utime(path, (old, old))
            replacement = daemon.root / "replacement"
            replacement.write_bytes(b"do not delete")
            paths["replace.jpg"].unlink()
            paths["replace.jpg"].symlink_to(replacement)
            busy.add(paths["busy.jpg"].name)
            original_hash = daemon.inbox._hash

            def change_after_hash(path):
                result = original_hash(path)
                if path == paths["race.jpg"]:
                    os.utime(path, (old + 1, old + 1))
                return result

            monkeypatch.setattr(daemon.inbox, "_hash", change_after_hash)
            await daemon.inbox.expire_sources()
            assert replacement.read_bytes() == b"do not delete"
            assert paths["replace.jpg"].is_symlink()
            assert paths["busy.jpg"].exists()
            assert paths["race.jpg"].exists()
            assert (await daemon.inbox.status())["jobs"] == {"stored": 3}
        finally:
            await daemon.shutdown()

    asyncio.run(run())

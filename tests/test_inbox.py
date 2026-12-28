import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image
from test_canalave import daemon

from cylibrarian.daemon import parallel_analysis_eta
from cylibrarian.inbox import Inbox


def archive(path, files):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))


async def discover(inbox, approve=True):
    await inbox.scan()
    inbox.seen = {
        name: (identity, time.monotonic() - 61)
        for name, (identity, _) in inbox.seen.items()
    }
    await inbox.scan()
    if approve:
        for job in (await inbox.pending())["jobs"]:
            assert (await inbox.approve(job["id"]))["approved"]


def test_analysis_prioritizes_smaller_jobs_and_backfills_counts(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            archive(
                daemon.inbox.inbox / "large.tgz",
                [("one.jpg", b"one"), ("two.jpg", b"two"), ("three.jpg", b"three")],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_bytes(b"single")
            small = await daemon.submit("file", stage["token"], "small.jpg", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute("UPDATE inbox_jobs SET item_count=NULL")
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute("SELECT item_count FROM inbox_jobs")
                assert (await cursor.fetchone())["item_count"] == 3
            assert (await daemon.store.analysis_batch_items())[0] == uuid.UUID(
                small["item_id"]
            )
            chosen = []

            async def no_media(conn, item, vision):
                chosen.append(item["item_id"])
                return None

            monkeypatch.setattr(daemon.store, "_analysis_media", no_media)
            await daemon.store.analyze_next(None)
            assert chosen == [uuid.UUID(small["item_id"])]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_small_inbox_job_preempts_large_archive(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            archive(
                daemon.inbox.inbox / "large.tgz",
                [("one.jpg", os.urandom(2048)), ("two.jpg", os.urandom(2048))],
            )
            await discover(daemon.inbox)
            original = daemon.inbox._record
            added = False

            async def record(*args):
                nonlocal added
                await original(*args)
                if not added:
                    added = True
                    (daemon.inbox.inbox / "small.jpg").write_bytes(b"small")
                    await discover(daemon.inbox)

            monkeypatch.setattr(daemon.inbox, "_record", record)
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT name,status FROM inbox_jobs ORDER BY name"
                )
                assert await cur.fetchall() == [
                    {"name": "large.tgz", "status": "processing"},
                    {"name": "small.jpg", "status": "queued"},
                ]
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT name,status FROM inbox_jobs ORDER BY name"
                )
                assert await cur.fetchall() == [
                    {"name": "large.tgz", "status": "processing"},
                    {"name": "small.jpg", "status": "stored"},
                ]
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT status FROM inbox_jobs WHERE name='large.tgz'"
                )
                assert (await cur.fetchone())["status"] == "stored"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_inbox_discovers_regular_mobile_named_files(daemon):
    async def run():
        await daemon.initialize()
        try:
            (daemon.root / "ingest-inbox" / ".mobile-holiday.jpg").write_bytes(b"photo")
            await discover(daemon.inbox, approve=False)
            jobs = (await daemon.inbox.pending())["jobs"]
            assert [job["name"] for job in jobs] == [".mobile-holiday.jpg"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_mobile_status_recognizes_processed_archive_before_analysis(
    daemon, monkeypatch
):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            data = b"photo in archive"
            digest = hashlib.sha256(data).hexdigest()
            archive(daemon.inbox.inbox / "photos.tgz", [("photo.jpg", data)])
            await discover(daemon.inbox, approve=False)
            assert not (await daemon.inbox.mobile_status(digest, "Mobile"))["found"]
            job = (await daemon.inbox.pending())["jobs"][0]
            assert (await daemon.inbox.approve(job["id"], "Archive"))["approved"]
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute("SELECT item_id,status FROM analysis_jobs")
                pending = await cursor.fetchone()
                assert pending["status"] == "queued"
            assert (await daemon.inbox.mobile_status(digest, "Mobile"))["found"]
            assert not (await daemon.store.portal_list(item_kind="media"))["items"]
            assert set(
                (await daemon.store.portal_item(str(pending["item_id"])))[
                    "contributors"
                ]
            ) == {
                "Archive",
                "Mobile",
            }
            assert (await daemon.inbox.status())["duplicate_files"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_inbox_imports_text_as_text_and_retains_source(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "mixed.tgz"
            archive(path, [("note.TXT", b"Archive\r\nnote."), ("image.jpg", b"image")])
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            text = await daemon.store.portal_list(item_kind="text")
            media = await daemon.store.portal_list(item_kind="media")
            assert [row["name"] for row in text["items"]] == ["note.TXT"]
            assert not media["items"]
            item_id = text["items"][0]["id"]
            assert (await daemon.store.portal_text_read(item_id, 0))["content"] == (
                "Archive\nnote."
            )
            blob = await daemon.store.portal_blob(item_id)
            stored = daemon.root / "blobs" / blob["sha256"][:2] / blob["sha256"]
            assert stored.read_bytes() == b"Archive\r\nnote."
            assert len(list(daemon.inbox.sources.iterdir())) == 1
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT status FROM analysis_jobs WHERE item_id=%s", (item_id,)
                )
                assert (await cursor.fetchone())["status"] == "queued"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_inbox_invalid_text_retains_original_archive(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "invalid.tgz"
            archive(path, [("bad.txt", b"binary\x00data")])
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            assert path.exists()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute("SELECT status FROM inbox_jobs")
                assert (await cursor.fetchone())["status"] == "failed"
            assert not (await daemon.store.portal_list(item_kind="text"))["items"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Video tools are required",
)
def test_new_formats_are_imported_analyzed_and_requeued(daemon, tmp_path, monkeypatch):
    import rawpy

    class Raw:
        sizes = SimpleNamespace(raw_width=16, raw_height=16)
        other = SimpleNamespace(timestamp=None)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def postprocess(self, **kwargs):
            return np.zeros((8, 8, 3), dtype=np.uint8)

    monkeypatch.setattr(rawpy, "imread", lambda file: Raw())
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)
    video = tmp_path / "sample.wmv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=32x32:r=2:d=1",
            "-c:v",
            "wmv2",
            "-threads",
            "1",
            str(video),
        ],
        check=True,
    )
    jpeg = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(jpeg, format="JPEG")

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "formats.tgz"
            archive(
                path,
                [
                    ("photo.jfif", jpeg.getvalue()),
                    ("photo.crw", b"synthetic raw"),
                    (
                        "graphic.svg",
                        b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>',
                    ),
                    ("clip.wmv", video.read_bytes()),
                    ("other.xyz", b"unsupported"),
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT i.id, i.name, a.status FROM items i JOIN analysis_jobs a ON a.item_id=i.id"
                )
                rows = {row["name"]: row for row in await cursor.fetchall()}
                assert {name: row["status"] for name, row in rows.items()} == {
                    "photo.jfif": "queued",
                    "photo.crw": "queued",
                    "graphic.svg": "queued",
                    "clip.wmv": "queued",
                    "other.xyz": "skipped",
                }
                await conn.execute("UPDATE analysis_jobs SET status='skipped'")
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT i.name, a.status FROM items i JOIN analysis_jobs a ON a.item_id=i.id"
                )
                statuses = {
                    row["name"]: row["status"] for row in await cursor.fetchall()
                }
                assert statuses["other.xyz"] == "skipped"
                assert all(
                    statuses[name] == "queued" for name in rows if name != "other.xyz"
                )
            tagger = SimpleNamespace(
                analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
            )
            for name in rows:
                if name != "other.xyz":
                    await daemon.store.analyze_next(tagger, item_id=rows[name]["id"])
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT i.name, a.status FROM items i JOIN analysis_jobs a ON a.item_id=i.id"
                )
                statuses = {
                    row["name"]: row["status"] for row in await cursor.fetchall()
                }
                assert statuses == {
                    **{name: "complete" for name in rows if name != "other.xyz"},
                    "other.xyz": "skipped",
                }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_inbox_requires_approval_and_rechecks_changed_files(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "photo.jpg"
            path.write_bytes(b"first")
            await discover(daemon.inbox, approve=False)
            job = (await daemon.inbox.pending())["jobs"][0]
            await daemon.inbox.process_next()
            assert not (await daemon.store.portal_list())["items"]
            path.write_bytes(b"changed")
            assert not (await daemon.inbox.approve(job["id"], "Mom"))["approved"]
            await discover(daemon.inbox, approve=False)
            pending = (await daemon.inbox.pending())["jobs"]
            assert len(pending) == 1 and pending[0]["id"] != job["id"]
            assert (await daemon.inbox.approve(pending[0]["id"], "Mom"))["approved"]
            await daemon.inbox.process_next()
            assert (
                len(
                    (await daemon.store.portal_list(contributors=["Mom"], query="Mom"))[
                        "items"
                    ]
                )
                == 1
            )
            assert not (await daemon.store.portal_list(contributors=["Serena"]))[
                "items"
            ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_contributors_survive_duplicate_archives(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            for name, contributor in (
                ("one.tgz", "Serena"),
                ("two.tgz", "Mom"),
                ("three.tgz", "Serena"),
            ):
                archive(folder / name, [("photo.jpg", b"same photo")])
                await discover(daemon.inbox, approve=False)
                job = (await daemon.inbox.pending())["jobs"][0]
                assert (await daemon.inbox.approve(job["id"], contributor))["approved"]
                await daemon.inbox.process_next()
                assert (await daemon.inbox.status())["duplicate_files"] == {
                    "one.tgz": 0,
                    "two.tgz": 1,
                    "three.tgz": 2,
                }[name]
            serena = (
                await daemon.store.portal_list(contributors=["Serena"], query="Serena")
            )["items"]
            mom = (await daemon.store.portal_list(contributors=["Mom"], query="Mom"))[
                "items"
            ]
            both = (
                await daemon.store.portal_list(
                    contributors=["Serena", "Mom"], query="Serena"
                )
            )["items"]
            assert len(serena) == len(mom) == len(both) == 1
            assert serena[0]["id"] == mom[0]["id"] == both[0]["id"]
            assert set(
                (await daemon.store.portal_item(serena[0]["id"]))["contributors"]
            ) == {"Serena", "Mom"}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_duplicate_counter_upgrade_and_retention(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            archive(
                daemon.root / "ingest-inbox" / "duplicates.tgz",
                [
                    ("photo.jpg", b"same photo"),
                    ("copy.jpg", b"same photo"),
                    ("third.jpg", b"same photo"),
                    ("unique.jpg", b"unique photo"),
                    ("photo.jpg.json", b'{"title":"photo.jpg"}'),
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            assert (await daemon.inbox.status())["duplicate_files"] == 2
            await daemon.store.initialize()
            await daemon.store.initialize()
            assert (await daemon.inbox.status())["duplicate_files"] == 2
            async with await daemon.store.connect() as conn:
                await conn.execute("DELETE FROM ingest_statistics")
            await daemon.store.initialize()
            assert (await daemon.inbox.status())["duplicate_files"] == 0
            archive(
                daemon.root / "ingest-inbox" / "new-duplicate.tgz",
                [("copy.jpg", b"same photo")],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            assert (await daemon.inbox.status())["duplicate_files"] == 1
            items = (await daemon.store.portal_list(query="Serena"))["items"]
            for item in items:
                assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.store.trash_empty(confirmed=True))["deleted"] == 2
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM item_cleanup_backups"
                )
                assert (await cursor.fetchone())["n"] == 0
            await daemon.store.initialize()
            assert (await daemon.inbox.status())["duplicate_files"] == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_deleted_image_checkpoint_survives_resume(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            path = daemon.root / "ingest-inbox" / "photos.tgz"
            archive(
                path, [("photo.jpg", b"first image"), ("other.jpg", b"second image")]
            )
            original = path.read_bytes()
            await discover(daemon.inbox)
            record = daemon.inbox._record

            async def pause_after_first(*args):
                await record(*args)
                await daemon.inbox.set_state("paused")

            monkeypatch.setattr(daemon.inbox, "_record", pause_after_first)
            await daemon.inbox.process_next()
            item = (await daemon.store.portal_list(query="Serena"))["items"][0]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.store.trash_empty(True))["deleted"] == 1
            monkeypatch.setattr(daemon.inbox, "_record", record)
            await daemon.store.initialize()
            await daemon.inbox.set_state("running")
            await daemon.inbox.process_next()
            items = (await daemon.store.portal_list(query="Serena"))["items"]
            assert [item["name"] for item in items] == ["other.jpg"]
            retained = list((daemon.root / "ingest-sources").iterdir())
            assert len(retained) == 1
            assert retained[0].read_bytes() == original
        finally:
            await daemon.shutdown()

    asyncio.run(run())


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
            assert not (await daemon.search("synthetic holiday"))["items"]
            assert [
                item["name"]
                for item in (await daemon.store.portal_list(query="Serena"))["items"]
            ] == ["photo.jpg"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_status_hides_old_completed_jobs_and_obscures_nsfw_urls(daemon):
    async def run():
        await daemon.initialize()
        try:
            adult = await daemon.submit(
                "url", "https://example.com/private", "Sensitive title", True, {}
            )
            safe = await daemon.submit(
                "url", "https://example.com/public", "Public title", False, {}
            )
            old = await daemon.submit("text", "old", "Old submission", False, {})
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """UPDATE ingest_jobs SET status='complete',
                       updated_at=now() - interval '25 hours' WHERE id=%s""",
                    (uuid.UUID(old["job_id"]),),
                )
                await conn.execute(
                    """INSERT INTO inbox_jobs
                       (id,name,device,inode,size_bytes,mtime_ns,status,completed_at)
                       VALUES (%s,'old archive',1,1,1,1,'stored',now() - interval '25 hours'),
                              (%s,'recent archive',1,2,1,1,'stored',now())""",
                    (uuid.uuid4(), uuid.uuid4()),
                )
            status = await daemon.inbox.status()
            submissions = {
                job["id"]: job["name"] for job in status["recent_submissions"]
            }
            assert submissions[str(adult["job_id"])] == "NSFW URL submission"
            assert submissions[str(safe["job_id"])] == "Public title"
            assert str(old["job_id"]) not in submissions
            assert [job["name"] for job in status["recent_jobs"]] == ["recent archive"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_status_counts_files_and_estimates_current_analysis_queue(daemon):
    async def run():
        await daemon.initialize()
        try:
            assert (await daemon.ingest_status())[
                "average_ingest_uptime_seconds"
            ] is None
            ids = []
            for content in (b"one", b"two", b"three"):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(content)
                result = await daemon.submit(
                    "file", stage["token"], "photo.jpg", False, {}
                )
                ids.append(result["item_id"])
                await daemon.store.process_next()
            await daemon.submit("text", "note", "note", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='complete' WHERE item_id=%s",
                    (uuid.UUID(ids[0]),),
                )
                await conn.execute(
                    """INSERT INTO analysis_metrics (item_id,kind,duration_seconds,processing_seconds)
                       VALUES (%s,'image',10,10)""",
                    (uuid.UUID(ids[0]),),
                )
                await conn.execute(
                    """INSERT INTO analysis_metrics (item_id,kind,duration_seconds,completed_at)
                       VALUES (%s,'image',100,%s - interval '1 second')""",
                    (uuid.UUID(ids[2]), daemon.started_at),
                )
            assert (await daemon.ingest_status())["average_analysis_seconds"] == 10
            await daemon.store.review_trash(ids[2])
            if daemon.disk_usage_task is not None:
                await daemon.disk_usage_task
            daemon.work_seconds = 1000
            status = await daemon.ingest_status()
            assert status["archived_files"] == 3
            assert status["queued_files"] == 1
            assert status["processed_files"] == 1
            assert status["queued_analysis"] == 2
            assert status["average_analysis_seconds"] == 10
            assert status["average_ingest_uptime_seconds"] == 10
            assert status["analysis_eta_seconds"] == 20
            assert status["disk_usage_bytes"] > 0
            assert status["submission_jobs"] == {"complete": 4}
            assert len(status["recent_submissions"]) == 4
            daemon.remote_worker.enabled = True
            client = daemon.remote_worker._client(str(uuid.uuid4()))
            waiting = await daemon.ingest_status()
            assert waiting["analysis_eta_seconds"] is None
            assert "timing samples" in waiting["analysis_eta_reason"]
            daemon.remote_worker.statistics[client].update(
                completed=1, timed=1, seconds=5
            )
            parallel = await daemon.ingest_status()
            assert parallel["analysis_eta_seconds"] == pytest.approx(10)
            daemon.local_batch.add(uuid.UUID(ids[1]))
            reserved = await daemon.ingest_status()
            assert reserved["analysis_eta_seconds"] == pytest.approx(20)
            daemon.local_batch.clear()
            daemon.remote_worker.clients.clear()
            await daemon.inbox.set_state("paused")
            paused = await daemon.ingest_status()
            assert paused["analysis_eta_seconds"] is None
            assert paused["analysis_eta_reason"] == "Ingest is not running"
            await daemon.inbox.set_state("running")
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """UPDATE analysis_jobs SET next_attempt_at=now()+interval '5 minutes'
                       WHERE item_id=%s""",
                    (uuid.UUID(ids[1]),),
                )
            delayed = await daemon.ingest_status()
            assert 300 <= delayed["analysis_eta_seconds"] <= 310
            assert delayed["analysis_eta_reason"] is None
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("queued", "local_only", "local_reserved", "reserved_local_only", "workers", "eta"),
    [
        (1, 0, 0, 0, [(10, 0), (5, 0)], 5),
        (7, 0, 0, 0, [(10, 0), (20, 0), (5, 0)], 20),
        (3, 1, 0, 0, [(10, 0), (5, 0)], 10),
        (5, 0, 3, 0, [(10, 0), (5, 2)], 30),
        (4, 1, 2, 1, [(10, 0), (5, 1)], 20),
    ],
)
def test_parallel_analysis_eta_respects_worker_speeds_and_reservations(
    queued, local_only, local_reserved, reserved_local_only, workers, eta
):
    assert parallel_analysis_eta(
        queued, local_only, local_reserved, reserved_local_only, workers
    ) == pytest.approx(eta)


def test_inbox_json_stays_internal_while_sidecars_wait_for_media(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            sidecar = {
                "title": "photo.jpg",
                "description": "synthetic holiday",
                "photoTakenTime": {"timestamp": "100000"},
            }
            archive(
                folder / "metadata.tgz",
                [
                    ("album/photo.jpg.json", json.dumps(sidecar).encode()),
                    ("album/metadata.JSON", b'{"title": "album"}'),
                    ("album/broken.json", b"invalid json"),
                    *[(f"album/metadata-{number}.json", b"{}") for number in range(32)],
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT id,sha256 FROM inbox_metadata ORDER BY ordinal"
                )
                internal = await cursor.fetchall()
                cursor = await conn.execute("SELECT count(*) AS count FROM items")
                assert (await cursor.fetchone())["count"] == 0
            assert len(internal) == 35
            for item in internal:
                digest = item["sha256"]
                assert (daemon.root / "blobs" / digest[:2] / digest).is_file()
            item_id = str(internal[0]["id"])
            collection = (await daemon.store.portal_collection_create("Synthetic"))[
                "id"
            ]
            assert await daemon.store.portal_list() == {
                "items": [],
                "more": False,
                "total": 0,
            }
            assert (await daemon.search("photo"))["items"] == []
            assert (await daemon.store.portal_item(item_id)) == {"found": False}
            assert (await daemon.store.portal_blob(item_id)) == {"found": False}
            assert (await daemon.store.review_item(item_id)) == {"found": False}
            assert (await daemon.store.review_queue())["items"] == []
            assert (await daemon.store.portal_tags())["tags"] == []
            assert (
                next(
                    entry
                    for entry in (await daemon.store.portal_collections())[
                        "collections"
                    ]
                    if entry["id"] == collection
                )["item_count"]
                == 0
            )

            archive(folder / "media.tgz", [("album/photo.jpg", b"synthetic-image")])
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            page = await daemon.store.portal_list(query="Serena")
            assert [item["name"] for item in page["items"]] == ["photo.jpg"]
            image_id = page["items"][0]["id"]
            detail = await daemon.store.portal_item(image_id)
            assert detail["found"]
            assert any(
                entry["namespace"] == "google_photos" for entry in detail["metadata"]
            )
            assert not (await daemon.search("synthetic holiday"))["items"]
            assert (await daemon.inbox.status())["files_processed"] == 36

            note = await daemon.submit("text", "manual note", "manual.json", False, {})
            await daemon.store.process_next()
            assert (await daemon.store.portal_item(note["item_id"]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_existing_json_items_migrate_atomically_without_losing_metadata(
    daemon, monkeypatch
):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            sidecar = {"title": "photo.jpg", "description": "retained metadata"}
            archive(
                daemon.root / "ingest-inbox" / "legacy.tgz",
                [
                    ("album/photo.jpg", b"synthetic-image"),
                    ("album/photo.jpg.json", json.dumps(sidecar).encode()),
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,sha256,size_bytes,classification,archived_at)
                       SELECT id,'file',basename,sha256,%s,'unknown',now() FROM inbox_metadata""",
                    (len(json.dumps(sidecar).encode()),),
                )
                await conn.execute(
                    """INSERT INTO inbox_entries (job_id,ordinal,item_id,path,parent,basename,sidecar)
                       SELECT job_id,ordinal,id,path,parent,basename,sidecar FROM inbox_metadata"""
                )
                await conn.execute("DELETE FROM inbox_metadata")
                cursor = await conn.execute(
                    "SELECT id FROM items WHERE name='photo.jpg.json'"
                )
                json_id = (await cursor.fetchone())["id"]
            original_delete = daemon.store._delete_item

            async def fail_after_delete(conn, item_id):
                await original_delete(conn, item_id)
                raise RuntimeError("synthetic cleanup failure")

            monkeypatch.setattr(daemon.store, "_delete_item", fail_after_delete)
            with pytest.raises(RuntimeError, match="synthetic cleanup failure"):
                await daemon.store.initialize()
            assert (await daemon.store.portal_item(str(json_id)))["found"]
            monkeypatch.setattr(daemon.store, "_delete_item", original_delete)
            await daemon.store.initialize()
            await daemon.store.initialize()
            assert not (await daemon.store.portal_item(str(json_id)))["found"]
            assert (await daemon.inbox.status())["files_processed"] == 2
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute("SELECT id,sidecar FROM inbox_metadata")
                assert await cursor.fetchone() == {"id": json_id, "sidecar": sidecar}
                cursor = await conn.execute(
                    "SELECT snapshot FROM item_cleanup_backups WHERE item_id=%s",
                    (json_id,),
                )
                assert (await cursor.fetchone())["snapshot"]["item"][
                    "name"
                ] == "photo.jpg.json"
                cursor = await conn.execute(
                    "SELECT value FROM metadata WHERE namespace='google_photos'"
                )
                assert [row["value"] for row in await cursor.fetchall()] == [sidecar]
            assert not (await daemon.search("retained metadata"))["items"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_exact_duplicates_share_item_across_archives_and_uploads(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            for number in range(2):
                archive(
                    folder / f"part-{number}.tgz",
                    [
                        (f"album-{number}/photo.jpg", b"same bytes"),
                        (
                            f"album-{number}/photo.jpg.json",
                            json.dumps(
                                {"title": "photo.jpg", "description": f"album {number}"}
                            ).encode(),
                        ),
                    ],
                )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            await daemon.inbox.process_next()
            page = await daemon.store.portal_list(query="Serena")
            assert len(page["items"]) == 1
            item_id = page["items"][0]["id"]
            detail = await daemon.store.portal_item(item_id)
            assert (
                len(
                    [m for m in detail["metadata"] if m["namespace"] == "google_photos"]
                )
                == 2
            )
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_bytes(b"same bytes")
            await daemon.submit("file", stage["token"], "uploaded.jpg", False, {})
            await daemon.store.process_next()
            assert [
                item["id"]
                for item in (await daemon.store.portal_list(query="Serena"))["items"]
            ] == [item_id]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS count FROM sources WHERE item_id=%s", (item_id,)
                )
                assert (await cursor.fetchone())["count"] == 3
                cursor = await conn.execute(
                    "SELECT count(*) AS count FROM analysis_jobs"
                )
                assert (await cursor.fetchone())["count"] == 1
            assert (await daemon.inbox.status())["files_processed"] == 4
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_legacy_duplicates_merge_sources_metadata_and_review_state(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            archive(
                daemon.root / "ingest-inbox" / "legacy.tgz", [("photo.jpg", b"image")]
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            original = (await daemon.store.portal_list(query="Serena"))["items"][0][
                "id"
            ]
            duplicate = uuid.uuid4()
            collection = (await daemon.store.portal_collection_create("Synthetic"))[
                "id"
            ]
            await daemon.store.review_add_tag(original, "keep")
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,sha256,size_bytes,classification,archived_at)
                       SELECT %s,kind,'copy.jpg',sha256,size_bytes,'nsfw',archived_at
                       FROM items WHERE id=%s""",
                    (duplicate, original),
                )
                await conn.execute(
                    """INSERT INTO sources (id,item_id,kind,reference)
                       VALUES (%s,%s,'inbox','copy.jpg')""",
                    (uuid.uuid4(), duplicate),
                )
                await conn.execute(
                    """INSERT INTO item_contributors(item_id,contributor,contributor_key)
                       VALUES (%s,'Serena','serena')""",
                    (duplicate,),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'google_photos','sidecar','{"description":"retained duplicate"}','test')""",
                    (duplicate,),
                )
                await conn.execute(
                    """INSERT INTO analysis_jobs (item_id,status,safety,reviewed_nsfw)
                       VALUES (%s,'complete','nsfw',true)""",
                    (duplicate,),
                )
                await conn.execute(
                    """INSERT INTO collection_items (collection_id,item_id)
                       VALUES (%s,%s)""",
                    (collection, duplicate),
                )
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','keep','user','rejected')""",
                    (duplicate,),
                )
                await conn.execute(
                    """INSERT INTO faces (id,item_id,ordinal,box,embedding,status)
                       VALUES (%s,%s,0,'{0.1,0.1,0.2,0.2}','{1}','pending'),
                              (%s,%s,0,'{0.2,0.2,0.2,0.2}','{1}','pending')""",
                    (uuid.uuid4(), original, uuid.uuid4(), duplicate),
                )
            delete_item = daemon.store._delete_item

            async def fail_after_merge(conn, item_id):
                await delete_item(conn, item_id)
                raise RuntimeError("synthetic merge failure")

            monkeypatch.setattr(daemon.store, "_delete_item", fail_after_merge)
            with pytest.raises(RuntimeError, match="synthetic merge failure"):
                await daemon.store.initialize()
            assert (await daemon.inbox.status())["duplicate_files"] == 0
            assert (
                len(
                    (await daemon.store.portal_list(include_nsfw=True, query="Serena"))[
                        "items"
                    ]
                )
                == 2
            )
            monkeypatch.setattr(daemon.store, "_delete_item", delete_item)
            await daemon.store.initialize()
            await daemon.store.initialize()
            assert (await daemon.inbox.status())["duplicate_files"] == 0
            assert [
                item["id"]
                for item in (
                    await daemon.store.portal_list(include_nsfw=True, query="Serena")
                )["items"]
            ] == [original]
            assert not (await daemon.store.portal_item(str(duplicate), True))["found"]
            detail = await daemon.store.portal_item(original, True)
            assert detail["classification"] == "nsfw" and "keep" not in detail["tags"]
            collections = (await daemon.store.portal_collections(include_nsfw=True))[
                "collections"
            ]
            assert (
                next(entry for entry in collections if entry["id"] == collection)[
                    "item_count"
                ]
                == 1
            )
            assert not (await daemon.search("retained duplicate", True))["items"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM sources WHERE item_id=%s", (original,)
                )
                assert (await cursor.fetchone())["n"] == 2
                cursor = await conn.execute(
                    "SELECT status,safety,reviewed_nsfw FROM analysis_jobs WHERE item_id=%s",
                    (original,),
                )
                assert await cursor.fetchone() == {
                    "status": "complete",
                    "safety": "nsfw",
                    "reviewed_nsfw": True,
                }
                cursor = await conn.execute(
                    "SELECT ordinal FROM faces WHERE item_id=%s ORDER BY ordinal",
                    (original,),
                )
                assert [row["ordinal"] for row in await cursor.fetchall()] == [0, 1]
                cursor = await conn.execute(
                    "SELECT snapshot FROM item_cleanup_backups WHERE item_id=%s",
                    (duplicate,),
                )
                assert (await cursor.fetchone())["snapshot"]["item"][
                    "name"
                ] == "copy.jpg"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_concurrent_uploads_cannot_create_duplicate_file_items(daemon):
    async def run():
        await daemon.initialize()
        try:
            for name in ("first.jpg", "second.jpg"):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(b"identical payload")
                await daemon.submit("file", stage["token"], name, False, {})
            await asyncio.wait_for(
                asyncio.gather(
                    daemon.store.process_next(), daemon.store.process_next()
                ),
                10,
            )
            assert len((await daemon.store.portal_list(query="Serena"))["items"]) == 1
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(DISTINCT item_id) AS n FROM ingest_jobs WHERE status='complete'"
                )
                assert (await cursor.fetchone())["n"] == 1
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
            await daemon.inbox.restore_missing_sidecars()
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


def test_later_same_named_archive_preserves_existing_takeout_metadata(
    daemon, monkeypatch
):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            folder = daemon.root / "ingest-inbox"
            sidecar = {
                "title": "photo.jpg",
                "photoTakenTime": {"timestamp": "1000000000"},
            }
            archive(
                folder / "first.tgz",
                [
                    ("photo.jpg", b"original"),
                    ("photo.jpg.json", json.dumps(sidecar).encode()),
                ],
            )
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            original = (
                await daemon.store.portal_list(item_kind="media", query="Serena")
            )["items"][0]
            assert original["date"] == "2001-09-09"
            await daemon.store.review_add_tag(original["id"], "nsfw")

            archive(folder / "second.tgz", [("photo.jpg", b"different contents")])
            await discover(daemon.inbox)
            await daemon.inbox.process_next()
            detail = await daemon.store.portal_item(original["id"], include_nsfw=True)
            assert detail["classification"] == "nsfw"
            assert any(
                entry["namespace"] == "google_photos"
                and json.loads(entry["value"]) == sidecar
                for entry in detail["metadata"]
            )
            listed = (
                await daemon.store.portal_list(
                    include_nsfw=True, item_kind="media", query="Serena"
                )
            )["items"]
            assert (
                next(item for item in listed if item["id"] == original["id"])["date"]
                == "2001-09-09"
            )
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "DELETE FROM metadata WHERE item_id=%s AND namespace='google_photos'",
                    (original["id"],),
                )
            _, done = await daemon.inbox.restore_missing_sidecars()
            assert done
            await daemon.inbox.restore_missing_sidecars()
            detail = await daemon.store.portal_item(original["id"], include_nsfw=True)
            assert detail["classification"] == "nsfw"
            assert (
                sum(
                    entry["namespace"] == "google_photos"
                    and json.loads(entry["value"]) == sidecar
                    for entry in detail["metadata"]
                )
                == 1
            )
            listed = (
                await daemon.store.portal_list(
                    include_nsfw=True, item_kind="media", query="Serena"
                )
            )["items"]
            assert (
                next(item for item in listed if item["id"] == original["id"])["date"]
                == "2001-09-09"
            )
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
            assert (await daemon.inbox.approve(failed["id"]))["approved"]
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

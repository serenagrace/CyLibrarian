import asyncio
import base64
import hashlib
import io
import tarfile
from types import SimpleNamespace

import httpx
import pytest
from cyapi.web import WebHost
from cynthia.utils.config import Config
from cynthia.utils.ipc import Client, Server
from PIL import Image
from test_canalave import daemon

from cylibrarian.inbox import Inbox
from cylibrarian.portal_auth import create_credentials, load_credentials


async def queue_mobile(daemon, content, name):
    staged = await daemon.prepare_upload()
    with open(staged["path"], "wb") as file:
        file.write(content)
    return await daemon.inbox.mobile_queue(
        staged["token"], hashlib.sha256(content).hexdigest(), name, "Mobile"
    )


def photo(color):
    image = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(image, format="PNG")
    return image.getvalue()


def test_permanently_deleted_media_stays_suppressed_for_mobile(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            data = photo("blue")
            digest = hashlib.sha256(data).hexdigest()
            assert (await queue_mobile(daemon, data, "photo.png"))["queued"]
            await daemon.inbox.process_next()
            item = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ][0]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.inbox.mobile_status(digest, "Mobile"))["found"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT 1 FROM mobile_deleted_files WHERE sha256=%s", (digest,)
                )
                assert await cursor.fetchone() is None
            assert (await daemon.store.trash_restore(item["id"]))["found"]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.store.review_delete(item["id"], True))["found"]
            assert (await daemon.inbox.mobile_status(digest, "Another device"))["found"]
            assert not (await queue_mobile(daemon, data, "renamed.png"))["queued"]
            assert (await daemon.store.portal_list(item_kind="media"))["total"] == 0
            await daemon.store.initialize()
            assert (await daemon.inbox.mobile_status(digest, "Mobile"))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_deletion_suppresses_existing_queued_batch_member(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            deleted = photo("blue")
            fresh = photo("red")
            assert (await queue_mobile(daemon, deleted, "photo.png"))["queued"]
            await daemon.inbox.process_next()
            item = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ][0]
            batch = io.BytesIO()
            with tarfile.open(fileobj=batch, mode="w:gz") as archive:
                for name, data in (("deleted.png", deleted), ("fresh.png", fresh)):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            assert (await queue_mobile(daemon, batch.getvalue(), "batch.tgz"))["queued"]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.store.review_delete(item["id"], True))["found"]
            await daemon.inbox.process_next()
            items = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ]
            assert [entry["name"] for entry in items] == ["fresh.png"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT j.status,r.ordinal FROM inbox_jobs j
                       JOIN inbox_removed_entries r ON r.job_id=j.id
                       WHERE j.name LIKE %s""",
                    ("%.mobile-%-batch.tgz",),
                )
                assert await cursor.fetchone() == {"status": "stored", "ordinal": 0}
            await daemon.inbox.process_next()
            assert (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "total"
            ] == 1
            other = photo("green")
            batch = io.BytesIO()
            with tarfile.open(fileobj=batch, mode="w:gz") as archive:
                for name, data in (("deleted.png", deleted), ("other.png", other)):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            assert (await queue_mobile(daemon, batch.getvalue(), "later.tgz"))["queued"]
            await daemon.inbox.process_next()
            items = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ]
            assert {entry["name"] for entry in items} == {"fresh.png", "other.png"}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_suppresses_deleted_non_mobile_media(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            data = photo("blue")
            staged = await daemon.prepare_upload()
            with open(staged["path"], "wb") as file:
                file.write(data)
            item = await daemon.submit("file", staged["token"], "photo.png", False, {})
            await daemon.store.process_next()
            assert (await daemon.store.review_trash(item["item_id"]))["found"]
            assert (await daemon.store.review_delete(item["item_id"], True))["found"]
            assert (await daemon.inbox.mobile_status(hashlib.sha256(data).hexdigest()))[
                "found"
            ]
            assert not (await queue_mobile(daemon, data, "photo.png"))["queued"]
            staged = await daemon.prepare_upload()
            with open(staged["path"], "wb") as file:
                file.write(data)
            await daemon.submit("file", staged["token"], "manual.png", False, {})
            await daemon.store.process_next()
            assert (await daemon.store.portal_list(item_kind="media", query="Serena"))[
                "total"
            ] == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_migrates_known_previously_deleted_mobile_media(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        try:
            data = photo("blue")
            digest = hashlib.sha256(data).hexdigest()
            assert (await queue_mobile(daemon, data, "photo.png"))["queued"]
            await daemon.inbox.process_next()
            item = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ][0]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            assert (await daemon.store.review_delete(item["id"], True))["found"]
            async with await daemon.store.connect() as conn:
                await conn.execute("DROP TABLE mobile_deleted_files")
            await daemon.store.initialize()
            assert (await daemon.inbox.mobile_status(digest))["found"]
            assert not (await queue_mobile(daemon, data, "photo.png"))["queued"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "DELETE FROM mobile_deleted_files WHERE sha256=%s", (digest,)
                )
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS count FROM mobile_deleted_files WHERE sha256=%s",
                    (digest,),
                )
                assert (await cursor.fetchone())["count"] == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_mobile_status_waits_for_permanent_deletion(daemon, monkeypatch):
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)

    async def run():
        await daemon.initialize()
        release = asyncio.Event()
        entered = asyncio.Event()
        deletion = status = None
        try:
            data = photo("blue")
            digest = hashlib.sha256(data).hexdigest()
            assert (await queue_mobile(daemon, data, "photo.png"))["queued"]
            await daemon.inbox.process_next()
            item = (await daemon.store.portal_list(item_kind="media", query="Mobile"))[
                "items"
            ][0]
            assert (await daemon.store.review_trash(item["id"]))["found"]
            delete_item = daemon.store._delete_item

            async def paused_delete(conn, item_id):
                entered.set()
                await release.wait()
                await delete_item(conn, item_id)

            monkeypatch.setattr(daemon.store, "_delete_item", paused_delete)
            deletion = asyncio.create_task(daemon.store.review_delete(item["id"], True))
            await asyncio.wait_for(entered.wait(), 5)
            status = asyncio.create_task(daemon.inbox.mobile_status(digest))
            done, _ = await asyncio.wait({status}, timeout=0.1)
            assert not done
            release.set()
            assert (await asyncio.wait_for(deletion, 5))["found"]
            assert (await asyncio.wait_for(status, 5))["found"]
            assert (await daemon.store.portal_list(item_kind="media"))["total"] == 0
        finally:
            release.set()
            await asyncio.gather(
                *(task for task in (deletion, status) if task), return_exceptions=True
            )
            await daemon.shutdown()

    asyncio.run(run())


def test_mobile_exact_duplicate_preserves_classification_and_analysis(daemon):
    async def run():
        await daemon.initialize()
        try:
            await daemon.inbox.set_state("running")
            image = io.BytesIO()
            Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
            payload = image.getvalue()
            digest = hashlib.sha256(payload).hexdigest()
            staged = await daemon.prepare_upload()
            with open(staged["path"], "wb") as file:
                file.write(payload)
            assert (
                await daemon.inbox.mobile_queue(
                    staged["token"], digest, "original.png", "First"
                )
            )["queued"]
            await daemon.inbox.process_next()
            original = (
                await daemon.store.portal_list(item_kind="media", query="First")
            )["items"][0]
            assert (await daemon.store.review_add_tag(original["id"], "nsfw"))["found"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """UPDATE analysis_jobs SET status='complete',safety='nsfw'
                       WHERE item_id=%s""",
                    (original["id"],),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'image','capture_date','"2001-09-09"'::jsonb,'test')""",
                    (original["id"],),
                )
            assert (await daemon.inbox.mobile_status(digest, "Second"))["found"]

            other = io.BytesIO()
            Image.new("RGB", (8, 8), "red").save(other, format="PNG")
            batch = io.BytesIO()
            with tarfile.open(fileobj=batch, mode="w:gz") as archive:
                for name, data in (
                    ("duplicate.png", payload),
                    ("new.png", other.getvalue()),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            content = batch.getvalue()
            staged = await daemon.prepare_upload()
            with open(staged["path"], "wb") as file:
                file.write(content)
            assert (
                await daemon.inbox.mobile_queue(
                    staged["token"],
                    hashlib.sha256(content).hexdigest(),
                    "batch.tgz",
                    "Second",
                )
            )["queued"]
            await daemon.inbox.process_next()
            detail = await daemon.store.portal_item(original["id"], include_nsfw=True)
            assert detail["classification"] == "nsfw"
            assert set(detail["contributors"]) == {"First", "Second"}
            items = (
                await daemon.store.portal_list(include_nsfw=True, item_kind="media")
            )["items"]
            assert (
                next(item for item in items if item["id"] == original["id"])["date"]
                == "2001-09-09"
            )
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT status,safety,reviewed_nsfw FROM analysis_jobs WHERE item_id=%s",
                    (original["id"],),
                )
                assert await cursor.fetchone() == {
                    "status": "complete",
                    "safety": "nsfw",
                    "reviewed_nsfw": True,
                }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["empty", "nested", "link", "non_image", "truncated"])
def test_mobile_archive_rejects_invalid_entries(tmp_path, kind):
    path = tmp_path / "input.tgz"
    if kind == "truncated":
        path.write_bytes(b"not a gzip archive")
    else:
        with tarfile.open(path, "w:gz") as archive:
            if kind != "empty":
                member = tarfile.TarInfo(
                    "../photo.png"
                    if kind == "nested"
                    else "photo.txt" if kind == "non_image" else "photo.png"
                )
                if kind == "link":
                    member.type = tarfile.SYMTYPE
                    member.linkname = "other"
                    archive.addfile(member)
                else:
                    member.size = 1
                    archive.addfile(member, io.BytesIO(b"x"))
    with pytest.raises((ValueError, OSError, tarfile.TarError, EOFError)):
        Inbox._mobile_archive_files(path)


@pytest.mark.parametrize("ingest_state", ["paused", "stopped"])
def test_mobile_backup(daemon, tmp_path, monkeypatch, ingest_state):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("cylibrarian.inbox.in_use", lambda path: False)
    create_credentials(tmp_path, "synthetic-password-for-test")
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        ipc_server = Server(str(tmp_path / "ipc.sock"), daemon.operations)
        await ipc_server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "ipc.sock")})
        context = SimpleNamespace(
            config=Config(
                {
                    "canalave": {
                        "path": str(daemon.root),
                        "portal_enabled": True,
                        "portal_origin": "https://canalave.test",
                        "portal_networks": ["192.168.20.0/24"],
                    }
                }
            ),
            request=ipc.request,
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.5", 5000)
        )
        image = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
        payload = image.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        encode = lambda value: base64.b64encode(value.encode()).decode()
        headers = {
            "x-canalave-proxy-key": key,
            "origin": "https://canalave.test",
            "x-content-sha256": digest,
            "x-filename": encode("photo.png"),
            "x-contributor": encode("Test Contributor"),
        }
        try:
            await daemon.inbox.set_state(ingest_state)
            async with httpx.AsyncClient(
                transport=transport, base_url="https://canalave.test", headers=headers
            ) as client:
                status = "/canalave/mobile/status"
                upload = "/canalave/mobile/upload"
                assert (
                    await client.post(status, json={"sha256": digest})
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/api/login",
                        json={"password": "synthetic-password-for-test"},
                    )
                ).status_code == 204
                assert (
                    await client.post(
                        status, json={"sha256": digest, "contributor": ""}
                    )
                ).status_code == 400
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (
                    await client.post(upload, content=b"incorrect")
                ).status_code == 400
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (await client.post(upload, content=payload)).json()["queued"]
                assert (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                for contributor in ("Another Contributor", "another contributor"):
                    assert (
                        await client.post(
                            status, json={"sha256": digest, "contributor": contributor}
                        )
                    ).json()["found"]
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                assert not (await client.post(upload, content=payload)).json()["queued"]
                assert (await daemon.inbox.pending())["jobs"] == []
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute(
                        "SELECT id,name,approved,contributor FROM inbox_jobs WHERE source_sha256=%s",
                        (digest,),
                    )
                    job = await cur.fetchone()
                    assert job["approved"] and job["contributor"] == "Test Contributor"
                await daemon.inbox.process_next()
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute(
                        "SELECT status FROM inbox_jobs WHERE id=%s", (job["id"],)
                    )
                    assert (await cur.fetchone())["status"] == "queued"
                (daemon.inbox.inbox / job["name"]).unlink()
                assert not (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                assert (await client.post(upload, content=payload)).json()["queued"]
                assert (await daemon.inbox.pending())["jobs"] == []
                await daemon.inbox.set_state("running")
                await daemon.inbox.process_next()
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute("SELECT status FROM analysis_jobs")
                    assert (await cur.fetchone())["status"] == "queued"
                assert (await client.post(status, json={"sha256": digest})).json()[
                    "found"
                ]
                results = await daemon.store.portal_list(
                    item_kind="media", query="Test"
                )
                assert results["items"][0]["name"] == "photo.png"
                photo_id = results["items"][0]["id"]
                detail = await daemon.store.portal_item(photo_id)
                assert set(detail["contributors"]) == {
                    "Test Contributor",
                    "Another Contributor",
                }
                for contributor in ("Third Contributor", "third contributor"):
                    assert (
                        await client.post(
                            status, json={"sha256": digest, "contributor": contributor}
                        )
                    ).json()["found"]
                assert set(
                    (await daemon.store.portal_item(photo_id))["contributors"]
                ) == {"Test Contributor", "Another Contributor", "Third Contributor"}
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                red = io.BytesIO()
                Image.new("RGB", (8, 8), "red").save(red, format="PNG")
                red_payload = red.getvalue()
                red_digest = hashlib.sha256(red_payload).hexdigest()
                batch = io.BytesIO()
                with tarfile.open(fileobj=batch, mode="w:gz") as archive:
                    for name, data in (
                        ("blue.png", payload),
                        ("red.png", red_payload),
                        ("red-copy.png", red_payload),
                    ):
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        archive.addfile(info, io.BytesIO(data))
                batch_payload = batch.getvalue()
                batch_digest = hashlib.sha256(batch_payload).hexdigest()
                batch_headers = {
                    "x-content-sha256": batch_digest,
                    "x-filename": encode("photos.tgz"),
                }
                await daemon.inbox.set_state(ingest_state)
                assert (
                    await client.post(
                        upload, content=batch_payload, headers=batch_headers
                    )
                ).json()["queued"]
                await daemon.store.initialize()
                assert (await client.post(status, json={"sha256": red_digest})).json()[
                    "found"
                ]
                assert not (
                    await client.post(
                        upload, content=batch_payload, headers=batch_headers
                    )
                ).json()["queued"]
                assert (await daemon.inbox.pending())["jobs"] == []
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute(
                        "SELECT id,approved,status FROM inbox_jobs WHERE source_sha256=%s",
                        (batch_digest,),
                    )
                    job = await cur.fetchone()
                    assert job["approved"] and job["status"] == "queued"
                    cur = await conn.execute(
                        "SELECT sha256 FROM mobile_job_files WHERE job_id=%s ORDER BY ordinal",
                        (job["id"],),
                    )
                    assert [row["sha256"] for row in await cur.fetchall()] == [
                        digest,
                        red_digest,
                        red_digest,
                    ]
                    await conn.execute(
                        "UPDATE inbox_jobs SET status='failed' WHERE id=%s",
                        (job["id"],),
                    )
                assert await daemon.inbox.retry(str(job["id"])) == {
                    "found": True,
                    "approval_required": False,
                }
                await daemon.inbox.process_next()
                async with await daemon.store.connect() as conn:
                    cur = await conn.execute(
                        "SELECT status FROM inbox_jobs WHERE id=%s", (job["id"],)
                    )
                    assert (await cur.fetchone())["status"] == "queued"
                await daemon.inbox.set_state("running")
                await daemon.inbox.process_next()
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                results = await daemon.store.portal_list(
                    item_kind="media", query="Test"
                )
                assert {item["name"] for item in results["items"]} == {
                    "photo.png",
                    "red.png",
                }
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        """INSERT INTO mobile_pending_contributors
                           (sha256,contributor,contributor_key)
                           VALUES (%s,'Recovered Contributor','recovered contributor')""",
                        (digest,),
                    )
                await daemon.store.initialize()
                await daemon.store.initialize()
                assert (
                    "Recovered Contributor"
                    in (await daemon.store.portal_item(photo_id))["contributors"]
                )
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                green = io.BytesIO()
                orange = io.BytesIO()
                Image.new("RGB", (8, 8), "green").save(green, format="PNG")
                Image.new("RGB", (8, 8), "orange").save(orange, format="PNG")
                green_payload, orange_payload = green.getvalue(), orange.getvalue()
                green_digest = hashlib.sha256(green_payload).hexdigest()
                await daemon.inbox.set_state("paused")
                assert (
                    await client.post(
                        upload,
                        content=green_payload,
                        headers={"x-content-sha256": green_digest},
                    )
                ).json()["queued"]
                batch = io.BytesIO()
                with tarfile.open(fileobj=batch, mode="w:gz") as archive:
                    for name, data in (
                        ("green.png", green_payload),
                        ("orange.png", orange_payload),
                    ):
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        archive.addfile(info, io.BytesIO(data))
                batch_payload = batch.getvalue()
                assert (
                    await client.post(
                        upload,
                        content=batch_payload,
                        headers={
                            "x-content-sha256": hashlib.sha256(
                                batch_payload
                            ).hexdigest(),
                            "x-filename": encode("fallback.tgz"),
                        },
                    )
                ).json()["queued"]
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        "UPDATE inbox_jobs SET status='failed' WHERE source_sha256=%s",
                        (green_digest,),
                    )
                await daemon.inbox.set_state("running")
                await daemon.inbox.process_next()
                results = await daemon.store.portal_list(
                    item_kind="media", query="Test"
                )
                assert {"green.png", "orange.png"} <= {
                    item["name"] for item in results["items"]
                }
                assert (await daemon.inbox.status())["duplicate_files"] == 0
                await daemon.inbox.set_state("paused")
                video = b"synthetic-video-for-queue"
                video_digest = hashlib.sha256(video).hexdigest()
                video_headers = {
                    "x-content-sha256": video_digest,
                    "x-filename": encode("clip.mp4"),
                }
                assert (
                    await client.post(upload, content=video, headers=video_headers)
                ).json()["queued"]
                assert (
                    await client.post(status, json={"sha256": video_digest})
                ).json()["found"]
                assert not (
                    await client.post(upload, content=video, headers=video_headers)
                ).json()["queued"]
                assert (
                    await client.post(
                        upload,
                        content=video,
                        headers={
                            "x-content-sha256": video_digest,
                            "x-filename": encode("clip.txt"),
                        },
                    )
                ).status_code == 400
                mixed = io.BytesIO()
                second_video = b"synthetic-second-video"
                with tarfile.open(fileobj=mixed, mode="w:gz") as archive:
                    for name, data in (
                        ("image.png", payload),
                        ("clip.webm", second_video),
                    ):
                        entry = tarfile.TarInfo(name)
                        entry.size = len(data)
                        archive.addfile(entry, io.BytesIO(data))
                mixed_payload = mixed.getvalue()
                mixed_headers = {
                    "x-content-sha256": hashlib.sha256(mixed_payload).hexdigest(),
                    "x-filename": encode("mixed.tgz"),
                }
                assert (
                    await client.post(
                        upload, content=mixed_payload, headers=mixed_headers
                    )
                ).json()["queued"]
                assert (
                    await client.post(
                        status,
                        json={"sha256": hashlib.sha256(second_video).hexdigest()},
                    )
                ).json()["found"]
                assert not (
                    await client.post(
                        upload, content=mixed_payload, headers=mixed_headers
                    )
                ).json()["queued"]
        finally:
            await ipc_server.close()
            await daemon.shutdown()

    asyncio.run(run())

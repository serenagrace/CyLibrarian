import asyncio
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import uuid
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import httpx
import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from cyapi.web import WebHost
from cynthia.utils.config import Config
from cynthia.utils.ipc import Client, Server
from PIL import Image
from PIL.TiffImagePlugin import IFDRational
from test_canalave import daemon

import cylibrarian.web as portal_web
from cylibrarian.media import ImagePreviewCache
from cylibrarian.portal_auth import create_credentials, load_credentials
from cylibrarian.store import image_location
from cylibrarian.web import create_router

ORIGIN = "https://canalave.test"
PASSWORD = "synthetic-password-for-test"


def test_image_preview_cache_coalesces_and_evicts():
    async def run():
        cache = ImagePreviewCache(max_bytes=4, max_entries=2)
        calls = []

        async def generate(key, value):
            calls.append(key)
            await asyncio.sleep(0.01)
            return value

        results = await asyncio.gather(
            *(cache.get("a", lambda: generate("a", b"aa")) for _ in range(5))
        )
        assert results == [b"aa"] * 5
        assert calls == ["a"]
        await cache.get("b", lambda: generate("b", b"bb"))
        await cache.get("a", lambda: generate("a", b"other"))
        await cache.get("c", lambda: generate("c", b"cc"))
        await cache.get("b", lambda: generate("b", b"bb"))
        assert calls == ["a", "b", "c", "b"]
        await cache.get("large", lambda: generate("large", b"12345"))
        await cache.get("large", lambda: generate("large", b"12345"))
        assert calls[-2:] == ["large", "large"]
        assert cache.size <= 4 and len(cache.entries) <= 2 and not cache.locks

    asyncio.run(run())


def test_sidebar_contains_session_and_ingest_controls():
    class PortalHTML(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parents = []
            self.controls = []

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            self.controls.append((tag, attributes, list(self.parents)))
            if tag not in {"input", "meta", "link", "img", "br"}:
                self.parents.append((tag, attributes))

        def handle_endtag(self, tag):
            for index in range(len(self.parents) - 1, -1, -1):
                if self.parents[index][0] == tag:
                    del self.parents[index:]
                    break

    portal = PortalHTML()
    portal.feed(
        (Path(__file__).parents[1] / "cylibrarian/portal/index.html").read_text()
    )
    controls = [
        (tag, attrs, parents)
        for tag, attrs, parents in portal.controls
        if attrs.get("id") == "logout" or attrs.get("data-side") == "ingest"
    ]
    assert len(controls) == 2
    for _, _, parents in controls:
        assert any(
            tag == "aside" and attrs.get("id") == "sidebar" for tag, attrs in parents
        )
        assert not any(tag == "nav" for tag, _ in parents)


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is required")
def test_portal_navigation_selection_and_polling():
    root = Path(__file__).parents[1]
    subprocess.run(
        [
            "node",
            str(root / "tests" / "portal_navigation.js"),
            str(root / "cylibrarian" / "portal" / "portal.js"),
        ],
        check=True,
        timeout=10,
    )


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is required")
def test_portal_login_toggle_history_and_status_requests():
    script = Path(__file__).parents[1] / "cylibrarian" / "portal" / "portal.js"
    subprocess.run(
        [
            "node",
            "-e",
            r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const deadline = setTimeout(() => { console.error("Portal test did not finish"); process.exitCode = 1; }, 5000);
const elements = new Map();
const events = {};
const preferences = new Map([["canalave-appearance", "light"], ["canalave-accent", "system"]]);
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    checked: false, hidden: true, value: "", options: [],
    listeners: {}, replaceChildren() {}, append() {}, removeAttribute() {},
    setAttribute() {}, addEventListener(name, callback) { this.listeners[name] = callback; }
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: {getElementById: element, querySelectorAll: () => [], documentElement: {dataset: {}}},
  window: {addEventListener: (name, callback) => { events[name] = callback; },
    localStorage: {getItem: key => preferences.get(key), setItem: (key, value) => preferences.set(key, value)}},
  location: new URL("https://canalave.test/canalave/?nsfw=1&keep=yes"),
  history: {replaceState: (_, __, path) => {
    context.location = new URL(path, context.location);
  }, pushState() {}},
  URL, URLSearchParams, AbortController, console, process,
  fetch: () => new Promise(() => {}),
  setInterval: () => 1, clearInterval() {}, setTimeout: () => 1, clearTimeout() {}
});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
assert.equal(context.document.documentElement.dataset.appearance, "light");
assert.equal(context.document.documentElement.dataset.accent, "system");
assert.equal(element("accent-colors").value, "system");
context.element = element;
context.events = events;
context.assert = assert;
context.done = () => clearTimeout(deadline);
vm.runInContext(`
(async () => {
  run = (action) => action();
  browseCount = pendingCount = () => {};
  openCurrentPath = async () => {};
  let releaseBrowse;
  browse = () => new Promise(resolve => { releaseBrowse = resolve; });
  let calls = 0, releaseStatus;
  updateStatus = () => { calls++; return new Promise(resolve => { releaseStatus = resolve; }); };
  element("nsfw").checked = true;
  const starting = startApp(true);
  assert.equal(element("nsfw").checked, false);
  assert.equal(location.search, "?keep=yes");
  assert.equal(calls, 1, "status must not wait for browse");
  assert.equal(status(), status(), "polls must share the in-flight request");
  assert.equal(calls, 1);
  releaseStatus();
  releaseBrowse();
  await starting;
  browse = async () => {};
  location.search = "?nsfw=1";
  await events.popstate({state: null});
  assert.equal(element("nsfw").checked, false, "history must not enable NSFW");
  element("nsfw").checked = true;
  await element("nsfw").listeners.change();
  assert.equal(includeNsfw(), true, "explicit toggle must still work");
  location.search = "";
  await events.popstate({state: null});
  assert.equal(includeNsfw(), true, "history must not override explicit choice");
  showLogin();
  assert.equal(includeNsfw(), false, "logout or session expiry must reset NSFW");
  updateStatus = async () => { throw new Error("synthetic timeout"); };
  await assert.rejects(status(), /synthetic timeout/);
  updateStatus = async () => { calls++; };
  await status();
  assert.equal(calls, 2, "failed polls must allow retry");
  element("nsfw").checked = true;
  location.search = "?nsfw=1";
  await startApp(false);
  assert.equal(includeNsfw(), false, "password-bypass login must also reset NSFW");
  done();
})().catch(error => { done(); console.error(error); process.exitCode = 1; });
`, context);
""",
            str(script),
        ],
        check=True,
        timeout=10,
    )


def test_browse_dates_follow_metadata_changes_and_rebuild_on_upgrade(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4(), uuid.uuid4()]
            async with await daemon.store.connect() as conn:
                for item_id in ids:
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,archived_at)
                           VALUES (%s,'file','photo.jpg','unknown',now())""",
                        (item_id,),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs(item_id,status,safety) VALUES (%s,'complete','safe')",
                        (item_id,),
                    )
                await conn.execute(
                    """INSERT INTO metadata(item_id,namespace,key,value,source)
                       VALUES (%s,'image','capture_date','"2020-01-02"'::jsonb,'test')""",
                    (ids[0],),
                )
            listed = await daemon.store.portal_list(
                item_kind="media", chronological=True
            )
            assert listed["items"][0]["date"] == "2020-01-02"
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE metadata SET item_id=%s,value='\"2021-02-03\"'::jsonb WHERE item_id=%s",
                    (ids[1], ids[0]),
                )
                await conn.execute(
                    "UPDATE items SET browse_dates_indexed=false,browse_capture_date=NULL"
                )
            await daemon.store.initialize()
            listed = await daemon.store.portal_list(
                item_kind="media", chronological=True
            )
            assert listed["items"][0]["id"] == str(ids[1])
            assert listed["items"][0]["date"] == "2021-02-03"
            async with await daemon.store.connect() as conn:
                await conn.execute("DELETE FROM metadata WHERE item_id=%s", (ids[1],))
            assert all(
                item["date_source"] == "ingest"
                for item in (await daemon.store.portal_list())["items"]
            )
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_browse_date_queries_do_not_probe_every_item(daemon, monkeypatch):
    async def run():
        await daemon.initialize()
        try:
            async with await daemon.store.connect() as conn:
                await conn.execute("""INSERT INTO items(id,kind,name,classification)
                       SELECT md5(n::text)::uuid,'file','photo.jpg','unknown'
                       FROM generate_series(1,10000) n""")
                await conn.execute("""INSERT INTO analysis_jobs(item_id,status,safety)
                       SELECT id,'complete','safe' FROM items""")
                await conn.execute(
                    """INSERT INTO metadata(item_id,namespace,key,value,source)
                       SELECT id,'image','capture_date','"2020-01-01"'::jsonb,'test'
                       FROM items"""
                )
                await conn.execute("""INSERT INTO sources(id,item_id,kind,metadata)
                       SELECT id,id,'inbox','{"member":{"mtime":1577836800}}'::jsonb
                       FROM items""")
                await conn.execute(
                    """INSERT INTO collection_items(collection_id,item_id)
                       SELECT c.id,i.id FROM collections c CROSS JOIN
                         (SELECT id FROM items ORDER BY id LIMIT 500) i
                       WHERE c.system_role='archive'"""
                )
                cursor = await conn.execute(
                    "INSERT INTO tags(name) VALUES ('beach') RETURNING id"
                )
                tag_id = (await cursor.fetchone())["id"]
                await conn.execute(
                    """INSERT INTO item_tags(item_id,tag_id,source)
                       SELECT id,%s,'test' FROM items""",
                    (tag_id,),
                )
                await conn.execute("ANALYZE")
            plans = []
            execute = psycopg.AsyncConnection.execute

            async def inspect(conn, query, params=None, **kwargs):
                result = await execute(conn, query, params, **kwargs)
                if isinstance(query, str) and "AS date_source" in query:
                    plan = await execute(
                        conn, "EXPLAIN (ANALYZE,FORMAT JSON) " + query, params
                    )
                    explained = (await plan.fetchone())["QUERY PLAN"][0]
                    assert "JIT" not in explained
                    plans.append(explained["Plan"])
                return result

            monkeypatch.setattr(psycopg.AsyncConnection, "execute", inspect)
            listing = await daemon.store.portal_list(
                item_kind="media", chronological=True, timeline=True
            )
            assert listing["total"] == 9500
            assert len(listing["items"]) == 30
            assert all(item["date"] == "2020-01-01" for item in listing["items"])

            def scans(plan):
                if plan.get("Relation Name") in {
                    "metadata",
                    "sources",
                    "collection_items",
                    "item_tags",
                    "tags",
                }:
                    yield plan["Actual Loops"]
                for child in plan.get("Plans", []):
                    yield from scans(child)

            assert plans
            assert max(scans(plans[0]), default=0) <= 31
            async with await daemon.store.connect() as conn:
                await conn.execute("""UPDATE items SET classification='nsfw'
                       WHERE id IN (SELECT id FROM items i WHERE NOT EXISTS (
                         SELECT 1 FROM collection_items ci WHERE ci.item_id=i.id)
                         ORDER BY id LIMIT 8)""")
                await conn.execute("ANALYZE")
            flagged = await daemon.store.portal_list(
                include_nsfw=True, nsfw_only=True, item_kind="media"
            )
            assert flagged["total"] == 8
            assert len(flagged["items"]) == 8

            def date_sorts(plan):
                if plan["Node Type"] == "Sort":
                    if any(scans(plan)):
                        yield plan["Actual Rows"]
                for child in plan.get("Plans", []):
                    yield from date_sorts(child)

            assert max(date_sorts(plans[-1]), default=0) <= flagged["total"] + 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_ingest_status_shares_reads_and_recovers(daemon, monkeypatch):
    async def run():
        await daemon.initialize()
        try:
            original = daemon.inbox.status
            started = asyncio.Event()
            release = asyncio.Event()

            async def delayed(*args, **kwargs):
                started.set()
                await release.wait()
                return await original(*args, **kwargs)

            status = AsyncMock(side_effect=delayed)
            monkeypatch.setattr(daemon.inbox, "status", status)
            cancelled = asyncio.create_task(daemon.ingest_status())
            await started.wait()
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            waiting = [asyncio.create_task(daemon.ingest_status()) for _ in range(5)]
            release.set()
            results = await asyncio.gather(*waiting)
            assert status.await_count == 1
            assert all(result == results[0] for result in results)
            assert (await daemon.ingest_status())["state"] == results[0]["state"]
            assert status.await_count == 2
            await daemon.ingest_state("paused")
            assert (await daemon.ingest_status())["state"] == "paused"
            assert status.await_count == 3
            await daemon.ingest_state("running")
            status.side_effect = RuntimeError("synthetic database failure")
            with pytest.raises(RuntimeError, match="synthetic database failure"):
                await daemon.ingest_status()
            status.side_effect = original
            assert (await daemon.ingest_status())["state"] == "running"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_exif_geolocation(tmp_path):
    image = Image.new("RGB", (10, 10), "white")
    exif = Image.Exif()
    exif[0x8825] = {
        1: "N",
        2: (IFDRational(12), IFDRational(30), IFDRational(0)),
        3: "W",
        4: (IFDRational(23), IFDRational(30), IFDRational(0)),
    }
    path = tmp_path / "synthetic.jpg"
    image.save(path, exif=exif)
    assert image_location(path) == {"latitude": 12.5, "longitude": -23.5}


def test_capture_date_backfill_skips_unreadable_images(daemon):
    async def run():
        await daemon.initialize()
        try:
            for name, data in (("bad.jpg", b"not an image"), ("good.png", None)):
                stage = await daemon.prepare_upload()
                if data is None:
                    image = io.BytesIO()
                    Image.new("RGB", (10, 10), "white").save(image, format="PNG")
                    data = image.getvalue()
                Path(stage["path"]).write_bytes(data)
                await daemon.submit("file", stage["token"], name, False, {})
                await daemon.store.process_next()
            assert await daemon.store.backfill_capture_date()
            assert await daemon.store.backfill_capture_date()
            assert not await daemon.store.backfill_capture_date()
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="Video tools are required",
)
def test_video_capture_dates_override_archive_timestamp(daemon, tmp_path, monkeypatch):
    from cylibrarian.tagger import AnalysisUnavailable

    video = tmp_path / "dated.mp4"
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
            "mpeg4",
            "-metadata",
            "creation_time=2020-06-07T12:34:56Z",
            str(video),
        ],
        check=True,
    )

    async def run():
        await daemon.initialize()
        try:
            stage = await daemon.prepare_upload()
            shutil.copyfile(video, stage["path"])
            item = await daemon.submit("file", stage["token"], "dated.mp4", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO sources (id,item_id,kind,metadata) VALUES (%s,%s,'inbox',%s::jsonb)",
                    (
                        uuid.uuid4(),
                        item["item_id"],
                        json.dumps({"member": {"mtime": 1514764800}}),
                    ),
                )
            assert (await daemon.store.portal_item(item["item_id"]))[
                "date"
            ] == "2018-01-01"
            with monkeypatch.context() as patch:
                patch.setattr("cylibrarian.video.shutil.which", lambda name: None)
                with pytest.raises(AnalysisUnavailable):
                    await daemon.store.backfill_capture_date()
            assert await daemon.store.backfill_capture_date()
            assert not await daemon.store.backfill_capture_date()
            listing = (await daemon.store.portal_list(query="Serena"))["items"][0]
            assert (listing["date"], listing["date_source"]) == (
                "2020-06-07",
                "capture",
            )
            assert (await daemon.store.portal_item(item["item_id"]))[
                "date"
            ] == "2020-06-07"
            tagger = SimpleNamespace(
                analyze=lambda *args: asyncio.sleep(
                    0, result=("test", {"tags": [], "safety": "safe"})
                )
            )
            await daemon.store.analyze_next(tagger)
            assert (await daemon.store.portal_item(item["item_id"]))[
                "date"
            ] == "2020-06-07"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_normal_browse_hides_unprocessed_and_unclassified_media(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(6)]
            async with await daemon.store.connect() as conn:
                for item_id in ids:
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,archived_at)
                           VALUES (%s,'file','photo.jpg','unknown',now())""",
                        (item_id,),
                    )
                    await daemon.store._add_tags(conn, item_id, ["photo"], "user")
                for item_id, status, safety, reviewed in zip(
                    ids,
                    ["queued", "complete", "complete", "complete", "skipped"],
                    [None, "safe", "uncertain", "uncertain", None],
                    [None, None, None, False, None],
                ):
                    await conn.execute(
                        """INSERT INTO analysis_jobs(item_id,status,safety,reviewed_nsfw)
                           VALUES (%s,%s,%s,%s)""",
                        (item_id, status, safety, reviewed),
                    )
            browse = await daemon.store.portal_list(
                item_kind="media", timeline=True, chronological=True
            )
            assert {item["id"] for item in browse["items"]} == {
                str(ids[1]),
                str(ids[3]),
            }
            assert browse["total"] == 2
            assert sum(year["count"] for year in browse["timeline"]) == 2
            search = await daemon.store.portal_list(item_kind="media", query="photo")
            assert {item["id"] for item in search["items"]} == {
                str(item_id) for item_id in ids
            }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_browse_page_totals(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(65)]
            async with await daemon.store.connect() as conn:
                async with conn.cursor() as cursor:
                    await cursor.executemany(
                        """INSERT INTO items(id,kind,name,content,classification)
                           VALUES (%s,'text','page record','page record','unknown')""",
                        [(item_id,) for item_id in ids],
                    )
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s", (ids[0],)
                )
                await conn.execute(
                    "UPDATE items SET trashed_at=now() WHERE id=%s", (ids[1],)
                )
                await daemon.store._add_tags(conn, ids[2], ["special"], "user")
            first = await daemon.store.portal_list()
            last = await daemon.store.portal_list(offset=60)
            assert first["total"] == last["total"] == 63
            assert len(first["items"]) == 30 and first["more"]
            assert len(last["items"]) == 3 and not last["more"]
            assert (await daemon.store.portal_list(offset=90))["total"] == 63
            assert (await daemon.store.portal_list(include_nsfw=True))["total"] == 64
            assert (await daemon.store.portal_list(tag="special"))["total"] == 1
            assert (await daemon.store.portal_list(query="nonexistent"))["total"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_media_timeline_matches_filtered_page_offsets(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(65)]
            async with await daemon.store.connect() as conn:
                for index, item_id in enumerate(ids):
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,created_at)
                           VALUES (%s,'file','photo','unknown','2021-01-01')""",
                        (item_id,),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs(item_id,status,safety) VALUES (%s,'complete','safe')",
                        (item_id,),
                    )
                    if index < 60:
                        await conn.execute(
                            """INSERT INTO metadata(item_id,namespace,key,value,source)
                               VALUES (%s,'image','capture_date',%s::jsonb,'test')""",
                            (
                                item_id,
                                json.dumps(
                                    "2020-06-01" if index < 35 else "2019-01-01"
                                ),
                            ),
                        )
                    if index % 2 == 0:
                        await daemon.store._add_tags(
                            conn, item_id, ["selected"], "test"
                        )
                await conn.execute(
                    """INSERT INTO sources(id,item_id,kind,metadata)
                       VALUES (%s,%s,'inbox',%s::jsonb)""",
                    (
                        uuid.uuid4(),
                        ids[60],
                        json.dumps({"member": {"mtime": 1893456000}}),
                    ),
                )
            options = {
                "item_kind": "media",
                "chronological": True,
                "include_tags": ["selected"],
            }
            first = await daemon.store.portal_list(**options, timeline=True)
            assert first["timeline"] == [
                {"year": "2020", "count": 18},
                {"year": "2019", "count": 12},
                {"year": "No Date", "count": 3},
            ]
            assert first["total"] == 33
            second = await daemon.store.portal_list(**options, offset=30)
            combined = first["items"] + second["items"]
            assert len({item["id"] for item in combined}) == 33
            assert [item["date"] for item in combined[:30]] == sorted(
                (item["date"] for item in combined[:30]), reverse=True
            )
            assert {item["date_source"] for item in combined[30:]} == {"file", "ingest"}
            assert [item["id"] for item in combined[30:]] == sorted(
                (str(ids[index]) for index in (60, 62, 64)), reverse=True
            )
            assert (
                next(item for item in combined if item["id"] == str(ids[60]))["date"]
                == "2030-01-01"
            )
            filtered = await daemon.store.portal_list(
                **options, timeline=True, date_to="2020-12-31"
            )
            assert filtered["total"] == 30
            assert [year["year"] for year in filtered["timeline"]] == ["2020", "2019"]
            assert (
                await daemon.store.portal_list(
                    item_kind="media",
                    chronological=True,
                    timeline=True,
                    query="missing",
                )
            )["timeline"] == []
            with pytest.raises(ValueError):
                await daemon.store.portal_list(item_kind="text", timeline=True)
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_system_collections_hide_archive_and_preserve_favorites(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(2)]
            async with await daemon.store.connect() as conn:
                for item_id in ids:
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,classification,archived_at)
                           VALUES (%s,'file','photo','unknown',now())""",
                        (item_id,),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs(item_id,status,safety) VALUES (%s,'complete','safe')",
                        (item_id,),
                    )
            listed = await daemon.store.portal_collections()
            roles = {
                entry["system_role"]: entry["id"] for entry in listed["collections"]
            }
            archive, favorites = roles["archive"], roles["favorites"]
            for role in (archive, favorites):
                assert (
                    await daemon.store.portal_collection_change(
                        role, str(ids[0]), True, item_kind="media"
                    )
                )["found"]
                assert not (
                    await daemon.store.portal_collection_dissolve(role, confirmed=True)
                )["found"]
            browse = await daemon.store.portal_list(
                item_kind="media", chronological=True, timeline=True
            )
            assert [item["id"] for item in browse["items"]] == [str(ids[1])]
            assert (
                browse["total"]
                == sum(year["count"] for year in browse["timeline"])
                == 1
            )
            archive_page = await daemon.store.portal_list(
                item_kind="media", collection_id=archive
            )
            assert [item["id"] for item in archive_page["items"]] == [str(ids[0])]
            assert archive_page["items"][0]["favorite"]
            assert archive_page["items"][0]["in_archive"]
            favorite_page = await daemon.store.portal_list(
                item_kind="media", collection_id=favorites
            )
            assert favorite_page["items"][0]["id"] == str(ids[0])
            assert (await daemon.store.review_trash(str(ids[0])))["found"]
            assert (await daemon.store.trash_restore(str(ids[0])))["found"]
            assert (
                await daemon.store.portal_list(
                    item_kind="media", collection_id=favorites
                )
            )["total"] == 1
            assert (
                await daemon.store.portal_collection_change(
                    archive, str(ids[0]), False, item_kind="media"
                )
            )["found"]
            assert (await daemon.store.portal_list(item_kind="media"))["total"] == 2
            await daemon.store.initialize()
            roles = [
                entry["system_role"]
                for entry in (await daemon.store.portal_collections())["collections"]
            ]
            assert roles.count("archive") == roles.count("favorites") == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_search_matches_tag_components_without_close_spelling(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(3)]
            async with await daemon.store.connect() as conn:
                for item_id, tag in zip(ids, ("red_shirt", "blue_shirt", "shorts")):
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,classification)
                           VALUES (%s,'text','sample','unknown')""",
                        (item_id,),
                    )
                    await daemon.store._add_tags(conn, item_id, [tag], "user")
            result = await daemon.store.portal_list(query="shirt")
            assert {item["id"] for item in result["items"]} == {
                str(ids[0]),
                str(ids[1]),
            }
            assert [
                item["id"]
                for item in (await daemon.store.portal_list(query="red_shirt"))["items"]
            ] == [str(ids[0])]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_search_requires_first_term_and_ranks_tag_matches(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(7)]
            tag_sets = [
                ["beach", "pool", "towel"],
                ["beach", "pool", "beach_towel"],
                ["beach", "pool"],
                ["beach", "swimming_pool"],
                ["beach"],
                ["pool", "towel"],
                ["foot", "ball"],
            ]
            async with await daemon.store.connect() as conn:
                for item_id, tags in zip(ids, tag_sets):
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification)
                           VALUES (%s,'file','unrelated.jpg','unknown')""",
                        (item_id,),
                    )
                    await daemon.store._add_tags(conn, item_id, tags, "user")
            result = await daemon.store.portal_list(
                item_kind="media", query="beach, pool, towel"
            )
            assert [item["id"] for item in result["items"]] == [
                str(item_id) for item_id in ids[:5]
            ]
            assert not (await daemon.store.portal_list(query="football"))["items"]
            assert [
                item["id"]
                for item in (await daemon.store.portal_list(query="shirt"))["items"]
            ] == []
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(conn, ids[4], ["pool"], "user")
                await daemon.store._add_tags(
                    conn, ids[6], ["beach", "towel", "beach_sand"], "user"
                )
            ranked = (await daemon.store.portal_list(query="beach pool towel sand"))[
                "items"
            ]
            positions = {item["id"]: index for index, item in enumerate(ranked)}
            assert positions[str(ids[4])] < positions[str(ids[6])]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_strict_search_across_fields_and_views(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(9)]
            person = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                for index, item_id in enumerate(ids):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,content,classification,trashed_at)
                           VALUES (%s,'text',%s,%s,%s,
                                   CASE WHEN %s THEN now() END)""",
                        (
                            item_id,
                            "VacationSunset.jpg" if index in (0, 7, 8) else "record",
                            (
                                "waterfall memories"
                                if index == 1
                                else "https://example.com/album" if index == 5 else None
                            ),
                            "nsfw" if index == 7 else "unknown",
                            index == 8,
                        ),
                    )
                await daemon.store._add_tags(conn, ids[1], ["red_shirt"], "user")
                await daemon.store._add_tags(conn, ids[2], ["red_shirt"], "user")
                for item_id, namespace, value in (
                    (ids[3], "ocr", "butterfly"),
                    (ids[4], "google_photos", {"description": "evergreen"}),
                    (ids[5], "web", {"title": "lighthouse"}),
                ):
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           VALUES (%s,%s,'text',%s::jsonb,'test')""",
                        (item_id, namespace, json.dumps(value)),
                    )
                await conn.execute(
                    "INSERT INTO people (id,name) VALUES (%s,'Penelope')", (person,)
                )
                await conn.execute(
                    """INSERT INTO faces (id,item_id,ordinal,box,embedding,person_id,status)
                       VALUES (%s,%s,0,'{0,0,1,1}','{1}',%s,'confirmed')""",
                    (uuid.uuid4(), ids[6], person),
                )
            for query, expected in (
                ("tionsun", {ids[0]}),
                ("tionsut", set()),
                ("vacationsunset.jgp", {ids[0]}),
                ("waterfll", set()),
                ("RED_SHIRT", {ids[1], ids[2]}),
                ("shrit", set()),
                ("butterfly", {ids[3]}),
                ("evergreen", set()),
                ("lighthouse", set()),
                ("example.cmo", {ids[5]}),
                ("penelope", {ids[6]}),
                ("waterfll shrit", set()),
            ):
                expected = {str(item_id) for item_id in expected}
                assert {
                    item["id"]
                    for item in (await daemon.store.portal_list(query=query))["items"]
                } == expected
                assert {
                    item["id"] for item in (await daemon.store.search(query))["items"]
                } == expected
            assert (await daemon.store.portal_list(query="wat"))["total"] == 1
            assert (await daemon.store.portal_list(query="wxt"))["total"] == 0
            assert (await daemon.store.portal_list(query="!!!"))["total"] == 0
            assert not (await daemon.store.search("z" * 200))["items"]
            assert not (await daemon.store.search("z" * 255))["items"]
            assert not (await daemon.store.search("z" * 256))["items"]
            assert (await daemon.store.portal_list(query="tionsun", include_nsfw=True))[
                "total"
            ] == 2
            assert {
                item["id"]
                for item in (await daemon.store.trash_list(query="tionsun"))["items"]
            } == {str(ids[8])}
            assert (await daemon.store.portal_list(tag="red_shirt"))["total"] == 2
            assert (await daemon.store.portal_list(tag="red_shrit"))["total"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_existing_contributor_migration_preserves_existing_labels(daemon):
    async def run():
        await daemon.initialize()
        try:
            older, newer = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO items (id,kind,name,classification) VALUES (%s,'text','old','unknown')",
                    (older,),
                )
            await daemon.store.initialize()
            assert (await daemon.store.portal_item(str(older)))["contributors"] == [
                "Serena"
            ]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO items (id,kind,name,classification) VALUES (%s,'text','new','unknown')",
                    (newer,),
                )
                await conn.execute(
                    "INSERT INTO item_contributors VALUES (%s,'Mom','mom')", (newer,)
                )
            await daemon.store.initialize()
            assert (await daemon.store.portal_item(str(newer)))["contributors"] == [
                "Mom"
            ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_trash_queue_search_and_recovery(daemon, monkeypatch):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(4)]
            async with await daemon.store.connect() as conn:
                for index, item_id in enumerate(ids):
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,classification,trashed_at)
                           VALUES (%s,'text',%s,%s,now() + %s * interval '1 second')""",
                        (
                            item_id,
                            f"sample {index}",
                            "nsfw" if index == 2 else "unknown",
                            index,
                        ),
                    )
                await daemon.store._add_tags(conn, ids[1], ["red_shirt"], "user")
                await daemon.store._add_tags(conn, ids[0], ["shirt", "blue"], "user")
                await daemon.store._add_tags(conn, ids[3], ["red_shirt"], "user")
            listing = await daemon.store.trash_list()
            assert [item["id"] for item in listing["items"]] == [
                str(ids[3]),
                str(ids[1]),
                str(ids[0]),
            ]
            assert [
                item["id"]
                for item in (await daemon.store.trash_list(query="shirt"))["items"]
            ] == [str(ids[0]), str(ids[3]), str(ids[1])]
            assert [
                item["id"]
                for item in (await daemon.store.trash_list(query="shirt blue"))["items"]
            ] == [str(ids[0]), str(ids[3]), str(ids[1])]
            assert not (await daemon.store.trash_list(query="football shirt"))["items"]
            assert (await daemon.store.trash_queue_purge(True))["queued"] == 3
            assert not (await daemon.store.trash_list())["items"]
            assert (await daemon.store.trash_purge_status())["pending"] == 3
            assert (await daemon.store.trash_restore(str(ids[1])))["found"]
            later = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,classification,trashed_at)
                       VALUES (%s,'text','later','unknown',now())""",
                    (later,),
                )
            delete = daemon.store.review_delete

            async def fail(*args):
                raise OSError("synthetic deletion failure")

            monkeypatch.setattr(daemon.store, "review_delete", fail)
            with pytest.raises(OSError, match="synthetic"):
                await daemon.store.trash_purge_next()
            assert (await daemon.store.trash_purge_status())["failed"] == 1
            monkeypatch.setattr(daemon.store, "review_delete", delete)
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                await conn.execute("UPDATE trash_purge_items SET retry_at=NULL")
            while await daemon.store.trash_purge_next():
                pass
            assert (await daemon.store.portal_item(str(ids[1])))["found"]
            assert not (await daemon.store.portal_item(str(ids[0])))["found"]
            assert {
                item["id"] for item in (await daemon.store.trash_list(True))["items"]
            } == {str(ids[2]), str(later)}
            assert (await daemon.store.trash_purge_status())["pending"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_nsfw_only_trash_and_purge_leave_other_items_untouched(daemon):
    async def run():
        await daemon.initialize()
        try:
            safe, nsfw = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                for item_id, classification in ((safe, "unknown"), (nsfw, "nsfw")):
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,classification,trashed_at)
                           VALUES (%s,'text','item',%s,now())""",
                        (item_id, classification),
                    )
            assert {
                item["id"] for item in (await daemon.store.trash_list(True))["items"]
            } == {
                str(safe),
                str(nsfw),
            }
            assert [
                item["id"]
                for item in (await daemon.store.trash_list(True, nsfw_only=True))[
                    "items"
                ]
            ] == [str(nsfw)]
            with pytest.raises(ValueError):
                await daemon.store.trash_list(nsfw_only=True)
            with pytest.raises(ValueError):
                await daemon.store.trash_queue_purge(True, nsfw_only=True)
            assert (await daemon.store.trash_queue_purge(True, True, nsfw_only=True))[
                "queued"
            ] == 1
            assert await daemon.store.trash_purge_next()
            assert {
                item["id"] for item in (await daemon.store.trash_list(True))["items"]
            } == {str(safe)}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_trash_purge_resumes_after_daemon_restart(daemon):
    async def run():
        daemon.ns = SimpleNamespace(run=True)
        await daemon.initialize()
        item = await daemon.submit("text", "queued", "queued", False, {})
        await daemon.store.process_next()
        await daemon.store.review_trash(item["item_id"])
        await daemon.store.trash_queue_purge(True)
        await daemon.shutdown()
        await daemon.initialize()
        worker = asyncio.create_task(daemon._trash_purge_loop())
        try:
            for _ in range(100):
                if not (await daemon.store.trash_purge_status())["pending"]:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("Queued deletion did not resume")
            assert not (await daemon.store.portal_item(item["item_id"]))["found"]
        finally:
            daemon.ns.run = False
            await worker
            await daemon.shutdown()

    asyncio.run(run())


def test_pending_images_trash_only_eligible_unlocked_images(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = []
            for name, explicit in (
                ("one.png", False),
                ("two.JPG", False),
                ("private.png", True),
                ("movie.mp4", False),
                ("done.png", False),
            ):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(name.encode())
                item = await daemon.submit("file", stage["token"], name, explicit, {})
                ids.append(item["item_id"])
                await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='complete' WHERE item_id=%s",
                    (uuid.UUID(ids[4]),),
                )
            listed = await daemon.store.pending_images()
            assert {item["id"] for item in listed["items"]} == set(ids[:2])
            assert [
                item["id"]
                for item in (await daemon.store.pending_images(0, True, True))["items"]
            ] == [ids[2]]
            async with await daemon.store.connect() as lock:
                await lock.execute(
                    "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                    (uuid.UUID(ids[0]),),
                )
                result = await daemon.store.pending_trash(ids)
                assert result == {"moved": 1, "skipped": 4}
            result = await daemon.store.pending_trash([ids[0], ids[2]], True, True)
            assert result == {"moved": 1, "skipped": 1}
            result = await daemon.store.pending_trash([ids[0], ids[4]])
            assert result == {"moved": 1, "skipped": 1}
            assert (await daemon.store.pending_images())["items"] == []
            assert (await daemon.store.trash_restore(ids[0]))["found"]
            assert [
                item["id"] for item in (await daemon.store.pending_images())["items"]
            ] == [ids[0]]
            assert (await daemon.store.portal_item(ids[4]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_collections_block_trash_until_dissolved(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = []
            for name in ("first.png", "second.png"):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(name.encode())
                item = await daemon.submit("file", stage["token"], name, False, {})
                await daemon.store.process_next()
                ids.append(item["item_id"])
            collection = (await daemon.store.portal_collection_create("Keep"))["id"]
            assert (
                await daemon.store.portal_collection_change(collection, ids[0], True)
            )["found"]
            assert (await daemon.store.review_trash(ids[0]))["blocked_by_collection"]
            assert await daemon.store.pending_trash(ids) == {
                "moved": 1,
                "skipped": 1,
                "blocked_by_collection": 1,
            }
            assert (await daemon.store.portal_item(ids[0]))["found"]
            with pytest.raises(ValueError, match="Confirm"):
                await daemon.store.portal_collection_dissolve(collection, False)
            assert not (
                await daemon.store.portal_collection_dissolve(collection, True, "text")
            )["found"]
            assert (await daemon.store.portal_collection_dissolve(collection, True))[
                "found"
            ]
            assert (await daemon.store.portal_item(ids[0]))["found"]
            assert (await daemon.store.review_trash(ids[0]))["found"]
            assert not (await daemon.store.portal_item(ids[0]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_collection_add_and_trash_are_serialized(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "content", "document", False, {})
            await daemon.store.process_next()
            collection = (
                await daemon.store.portal_collection_create("Keep", item_kind="text")
            )["id"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "SELECT id FROM items WHERE id=%s FOR UPDATE", (item["item_id"],)
                )
                await conn.execute(
                    "INSERT INTO collection_items (collection_id,item_id) VALUES (%s,%s)",
                    (collection, item["item_id"]),
                )
                pending = asyncio.create_task(
                    daemon.store.review_trash(item["item_id"])
                )
                await asyncio.sleep(0.05)
                assert not pending.done()
            assert (await pending)["blocked_by_collection"]
            assert (await daemon.store.portal_item(item["item_id"]))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_pending_images_pagination_and_batch_limit(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(31)]
            async with await daemon.store.connect() as conn:
                for item_id in ids:
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,classification,archived_at)
                           VALUES (%s,'file','sample.png','unknown',now())""",
                        (item_id,),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs (item_id,status) VALUES (%s,'queued')",
                        (item_id,),
                    )
            first = await daemon.store.pending_images()
            second = await daemon.store.pending_images(30)
            assert len(first["items"]) == 30 and first["more"]
            assert len(second["items"]) == 1 and not second["more"]
            assert {item["id"] for item in first["items"] + second["items"]} == {
                str(item_id) for item_id in ids
            }
            with pytest.raises(ValueError):
                await daemon.store.pending_trash([str(item_id) for item_id in ids])
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_review_confirm_all_and_trash_lifecycle(daemon):
    async def run():
        await daemon.initialize()
        try:
            data = io.BytesIO()
            Image.new("RGB", (40, 40), "blue").save(data, format="PNG")
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_bytes(data.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()
            item_id = item["item_id"]
            collection = (await daemon.store.portal_collection_create("Keep"))["id"]
            await daemon.store.portal_collection_change(collection, item_id, True)
            detail = await daemon.store.portal_blob(item_id)
            blob = daemon.root / "blobs" / detail["sha256"][:2] / detail["sha256"]
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(
                    conn, item_id, ["garden", "flower"], "model"
                )
                for tag in ("garden", "flower"):
                    await daemon.store._add_review(conn, item_id, "tag", tag, "model")
                await daemon.store._add_review(conn, item_id, "safety", "", "model")
            assert (await daemon.store.review_confirm_all(item_id))["found"]
            review = await daemon.store.review_item(item_id)
            assert review["suggestions"] == []
            assert review["safety_pending"]
            assert review["tags"] == ["flower", "garden"]
            assert (await daemon.review_remove_tag(item_id, "flower"))["found"]
            assert (await daemon.store.review_item(item_id))["tags"] == ["garden"]
            with pytest.raises(ValueError, match="Confirm"):
                await daemon.store.review_delete(item_id)
            assert (await daemon.store.review_trash(item_id))["blocked_by_collection"]
            assert (await daemon.store.portal_collection_dissolve(collection, True))[
                "found"
            ]
            assert (await daemon.store.review_trash(item_id))["found"]
            assert blob.exists()
            assert not (await daemon.store.portal_item(item_id))["found"]
            assert not (await daemon.store.portal_blob(item_id))["found"]
            assert not (await daemon.store.review_item(item_id))["found"]
            assert not (await daemon.store.portal_list())["items"]
            assert {
                entry["system_role"]
                for entry in (await daemon.store.portal_collections())["collections"]
            } == {"archive", "favorites"}
            duplicate_stage = await daemon.prepare_upload()
            Path(duplicate_stage["path"]).write_bytes(data.getvalue())
            await daemon.submit("file", duplicate_stage["token"], "copy.png", False, {})
            await daemon.store.process_next()
            assert not (await daemon.store.portal_list())["items"]
            assert len((await daemon.store.trash_list())["items"]) == 1
            assert (await daemon.store.trash_list())["items"][0]["id"] == item_id
            await daemon.store.initialize()
            assert (await daemon.store.trash_restore(item_id))["found"]
            assert (await daemon.store.portal_item(item_id))["tags"] == ["garden"]
            assert not (await daemon.store.portal_list(collection_id=collection))[
                "items"
            ]
            assert not (await daemon.store.trash_list())["items"]
            assert not (await daemon.store.review_delete(item_id, True))["found"]
            await daemon.review_classify(item_id, True)
            assert not (await daemon.store.review_trash(item_id))["found"]
            assert (await daemon.store.review_trash(item_id, True))["found"]
            assert not (await daemon.store.trash_list())["items"]
            assert not (await daemon.store.trash_restore(item_id))["found"]
            with pytest.raises(ValueError, match="Confirm"):
                await daemon.store.trash_empty()
            assert (await daemon.store.trash_empty(True))["deleted"] == 0
            assert (await daemon.store.trash_empty(True, True))["deleted"] == 1
            assert not blob.exists()
            assert not (await daemon.store.portal_item(item_id))["found"]
            await daemon.store.initialize()
            assert not (await daemon.store.review_item(item_id))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_trash_shared_blob_and_interrupted_empty(daemon, monkeypatch):
    async def run():
        await daemon.initialize()
        try:
            items = [
                await daemon.submit("text", "shared content", name, False, {})
                for name in ("first", "second")
            ]
            for _ in items:
                await daemon.store.process_next()
            detail = await daemon.store.portal_blob(items[0]["item_id"])
            blob = daemon.root / "blobs" / detail["sha256"][:2] / detail["sha256"]
            previews = daemon.root / "previews"
            previews.mkdir()
            cached = [
                previews / (detail["sha256"] + suffix) for suffix in (".mp4", ".jpg")
            ]
            for path in cached:
                path.write_bytes(b"synthetic preview")
            await daemon.store.review_trash(items[0]["item_id"])
            assert (await daemon.store.trash_empty(True))["deleted"] == 1
            assert blob.exists()
            assert all(path.exists() for path in cached)
            assert (await daemon.store.portal_item(items[1]["item_id"]))["found"]
            await daemon.store.review_trash(items[1]["item_id"])
            cleanup = daemon.store._delete_pending_blobs

            async def fail():
                raise OSError("synthetic filesystem failure")

            monkeypatch.setattr(daemon.store, "_delete_pending_blobs", fail)
            with pytest.raises(OSError, match="synthetic"):
                await daemon.store.trash_empty(True)
            assert blob.exists()
            monkeypatch.setattr(daemon.store, "_delete_pending_blobs", cleanup)
            await daemon.store.initialize()
            assert not blob.exists()
            assert not any(path.exists() for path in cached)
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_empty_trash_batches_preserve_items_trashed_after_confirmation(daemon):
    async def run():
        await daemon.initialize()
        try:
            items = [
                await daemon.submit("text", name, name, False, {})
                for name in ("first", "second", "later")
            ]
            for _ in items:
                await daemon.store.process_next()
            for item in items[:2]:
                await daemon.store.review_trash(item["item_id"])
            first = await daemon.store.trash_empty(True, max_items=1)
            assert first["deleted"] == 1 and first["remaining"]
            await daemon.store.review_trash(items[2]["item_id"])
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE items SET trashed_at=%s::timestamptz + interval '1 second' WHERE id=%s",
                    (first["before"], items[2]["item_id"]),
                )
            second = await daemon.store.trash_empty(
                True, max_items=1, before=first["before"]
            )
            assert second["deleted"] == 1 and not second["remaining"]
            assert [
                item["id"] for item in (await daemon.store.trash_list())["items"]
            ] == [items[2]["item_id"]]
            with pytest.raises(ValueError, match="cutoff"):
                await daemon.store.trash_empty(True, max_items=1, before="invalid")
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_comma_delimited_manual_tags(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "sample", "sample", False, {})
            await daemon.store.process_next()
            item_id = item["item_id"]
            assert (
                await daemon.review_add_tag(item_id, " #Garden, blue sky, ,garden, ")
            )["found"]
            assert (await daemon.store.portal_item(item_id))["tags"] == [
                "blue_sky",
                "garden",
            ]
            for invalid in (", ,", "valid, #", "valid, bad\x00tag"):
                with pytest.raises(ValueError):
                    await daemon.review_add_tag(item_id, invalid)
            assert "valid" not in (await daemon.store.portal_item(item_id))["tags"]
            assert (await daemon.review_remove_tag(item_id, "garden"))["found"]
            assert (await daemon.review_add_tag(item_id, "garden, NSFW, flowers"))[
                "found"
            ]
            assert not (await daemon.store.portal_item(item_id))["found"]
            detail = await daemon.store.portal_item(item_id, True)
            assert detail["classification"] == "nsfw"
            assert detail["tags"] == ["blue_sky", "flowers", "garden"]
            assert not (await daemon.review_add_tag(item_id, "hidden, tags"))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_review_nsfw_classification_round_trip(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "Example", "Example", False, {})
            await daemon.store.process_next()
            item_id = item["item_id"]
            async with await daemon.store.connect() as conn:
                await daemon.store._add_review(conn, item_id, "safety", "", "model")
            assert (await daemon.review_classify(item_id, True))["found"]
            assert not (await daemon.store.review_item(item_id))["found"]
            flagged = await daemon.store.review_item(item_id, include_nsfw=True)
            assert flagged["classification"] == "nsfw"
            assert not flagged["safety_pending"]
            assert "nsfw" not in flagged["tags"]
            assert not (await daemon.review_classify(item_id, False))["found"]
            assert (await daemon.review_classify(item_id, False, True))["found"]
            cleared = await daemon.store.review_item(item_id)
            assert cleared["classification"] == "unknown"
            assert "nsfw" not in cleared["tags"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT reviewed_nsfw FROM analysis_jobs WHERE item_id=%s",
                    (uuid.UUID(item_id),),
                )
                assert (await cursor.fetchone())["reviewed_nsfw"] is False
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_separate_browse_collections_and_nsfw_tag(daemon):
    async def run():
        await daemon.initialize()
        try:
            safe = await daemon.submit("text", "safe", "safe", False, {})
            adult = await daemon.submit("text", "adult", "adult", True, {})
            await daemon.store.process_next()
            await daemon.store.process_next()
            collection = (
                await daemon.store.portal_collection_create(
                    "Favorites", item_kind="text"
                )
            )["id"]
            for item in (safe, adult):
                assert (
                    await daemon.store.portal_collection_change(
                        collection, item["item_id"], True, True
                    )
                )["found"]
            sfw = await daemon.store.portal_list(collection_id=collection)
            nsfw = await daemon.store.portal_list(
                include_nsfw=True, nsfw_only=True, collection_id=collection
            )
            assert [x["id"] for x in sfw["items"]] == [safe["item_id"]]
            assert [x["id"] for x in nsfw["items"]] == [adult["item_id"]]
            assert (
                await daemon.store.portal_collections(
                    item_id=safe["item_id"], item_kind="text"
                )
            )["collections"][0]["item_count"] == 1
            await daemon.review_add_tag(safe["item_id"], "#Common Tag")
            await daemon.review_add_tag(adult["item_id"], "common tag", True)
            await daemon.review_add_tag(safe["item_id"], "safe only")
            await daemon.review_add_tag(adult["item_id"], "adult only", True)
            assert {
                row["name"] for row in (await daemon.store.portal_tags())["tags"]
            } == {"common_tag", "safe_only"}
            assert {
                row["name"]
                for row in (
                    await daemon.store.portal_tags(include_nsfw=True, nsfw_only=True)
                )["tags"]
            } == {"common_tag", "adult_only"}
            assert (await daemon.store.portal_tags(include_nsfw=True))["tags"][0] == {
                "name": "common_tag",
                "item_count": 2,
            }
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(
                    conn, safe["item_id"], [f"tag_{n:03}" for n in range(101)], "test"
                )
            alphabetic = await daemon.store.portal_tags(sort="alphabetical")
            assert alphabetic["more"]
            assert alphabetic["tags"][0]["name"] == "common_tag"
            second_page = await daemon.store.portal_tags(
                offset=100, sort="alphabetical"
            )
            assert [row["name"] for row in second_page["tags"]] == [
                "tag_098",
                "tag_099",
                "tag_100",
            ]
            assert [
                row["name"]
                for row in (
                    await daemon.store.portal_tags(
                        include_nsfw=True, nsfw_only=True, sort="alphabetical"
                    )
                )["tags"]
            ] == ["adult_only", "common_tag"]
            with pytest.raises(ValueError):
                await daemon.store.portal_tags(sort="invalid")
            assert not (await daemon.store.portal_item(safe["item_id"], True, True))[
                "found"
            ]
            assert (await daemon.review_add_tag(safe["item_id"], "#NSFW"))["found"]
            detail = await daemon.store.portal_item(safe["item_id"], True, True)
            assert detail["classification"] == "nsfw"
            assert "nsfw" not in detail["tags"]
            assert (await daemon.review_remove_tag(safe["item_id"], "NSFW", True))[
                "found"
            ]
            assert (await daemon.store.portal_item(safe["item_id"]))[
                "classification"
            ] == "unknown"
            assert (
                await daemon.store.portal_collection_change(
                    collection, safe["item_id"], False
                )
            )["found"]
            assert not (await daemon.store.portal_list(collection_id=collection))[
                "items"
            ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_portal_source_link_and_google_location(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "test", "test", False, {})
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO sources (id,item_id,kind,reference) VALUES (%s,%s,'web',%s)",
                    (uuid.uuid4(), item["item_id"], "https://example.org/post"),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'google_photos','sidecar',%s::jsonb,'test')""",
                    (
                        item["item_id"],
                        json.dumps({"geoData": {"latitude": 12.5, "longitude": 23.5}}),
                    ),
                )
            detail = await daemon.store.portal_item(item["item_id"])
            assert detail["source_links"] == ["https://example.org/post"]
            assert detail["location"] == {"latitude": 12.5, "longitude": 23.5}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def portal_config(root, networks=None):
    return Config(
        {
            "canalave": {
                "path": str(root),
                "portal_enabled": True,
                "portal_origin": ORIGIN,
                "portal_networks": networks or ["192.168.20.0/24"],
            }
        }
    )


def test_portal_disabled_or_misconfigured_is_fail_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not create_router(SimpleNamespace(config=Config({}))).routes
    with pytest.raises(ValueError, match="configuration"):
        create_router(SimpleNamespace(config=portal_config(tmp_path)))
    create_credentials(tmp_path, PASSWORD)
    with pytest.raises(FileExistsError):
        create_credentials(tmp_path, "another-synthetic-password")
    with pytest.raises(ValueError, match="configuration"):
        create_router(SimpleNamespace(config=portal_config(tmp_path, ["0.0.0.0/0"])))
    (tmp_path / "canalave-portal-auth.json").chmod(0o644)
    with pytest.raises(ValueError, match="configuration"):
        create_router(SimpleNamespace(config=portal_config(tmp_path)))


def test_credential_setup_refuses_unignored_git_files(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with pytest.raises(RuntimeError, match="ignored and untracked"):
        create_credentials(tmp_path, PASSWORD)
    assert not (tmp_path / "canalave-portal-auth.json").exists()
    (tmp_path / ".git" / "info" / "exclude").write_text(
        "/canalave-portal-auth.json\n/canalave-portal-proxy.conf\n"
    )
    create_credentials(tmp_path, PASSWORD)
    assert (tmp_path / "canalave-portal-auth.json").stat().st_mode & 0o777 == 0o600


def test_portal_login_limits_failed_attempts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        host = WebHost([8123])
        context = SimpleNamespace(config=portal_config(tmp_path))
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        app = host._servers[8123].config.app
        transport = httpx.ASGITransport(app=app, client=("192.168.20.8", 5000))
        async with httpx.AsyncClient(
            transport=transport,
            base_url=ORIGIN,
            headers={"x-canalave-proxy-key": key, "origin": ORIGIN},
        ) as client:
            for _ in range(5):
                assert (
                    await client.post("/canalave/api/login", json={"password": "wrong"})
                ).status_code == 401
            assert (
                await client.post("/canalave/api/login", json={"password": PASSWORD})
            ).status_code == 429

    asyncio.run(run())


def test_password_bypass_keeps_proxy_session_and_origin_checks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        config = portal_config(tmp_path)
        config["canalave.portal_password_bypass"] = True

        async def request(*args, **kwargs):
            return {"items": [], "more": False}

        host = WebHost([8123])
        host.register_exports(
            "cylibrarian",
            ["cylibrarian.web:create_router"],
            SimpleNamespace(config=config, request=request),
        )
        app = host._servers[8123].config.app
        transport = httpx.ASGITransport(app=app, client=("192.168.20.8", 5000))
        headers = {"x-canalave-proxy-key": key, "origin": ORIGIN}
        async with httpx.AsyncClient(
            transport=transport, base_url=ORIGIN, headers=headers
        ) as client:
            assert (await client.get("/canalave/api/session-mode")).json()[
                "password_bypass"
            ]
            assert (
                await client.post("/canalave/api/browse", json={})
            ).status_code == 401
            assert (
                await client.post(
                    "/canalave/api/login",
                    json={},
                    headers={"origin": "https://evil.test"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/canalave/api/login",
                    json={},
                    headers={"x-canalave-proxy-key": "wrong"},
                )
            ).status_code == 404
            assert (
                await client.post("/canalave/api/login", json={})
            ).status_code == 204
            assert (
                await client.post("/canalave/api/browse", json={})
            ).status_code == 200
            assert (
                await client.post(
                    "/canalave/api/browse",
                    json={},
                    headers={"origin": "https://evil.test"},
                )
            ).status_code == 403
            assert (
                await client.get(
                    "/canalave/media/00000000-0000-0000-0000-000000000001",
                    headers={"x-canalave-proxy-key": "wrong"},
                )
            ).status_code == 404
        public = httpx.ASGITransport(app=app, client=("8.8.8.8", 5000))
        async with httpx.AsyncClient(
            transport=public, base_url=ORIGIN, headers=headers
        ) as client:
            assert (
                await client.post("/canalave/api/login", json={})
            ).status_code == 404

    asyncio.run(run())


def test_certificate_bootstrap_exposes_only_public_ca_and_fails_closed(
    tmp_path, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)
    config = portal_config(tmp_path)
    path = tmp_path / "ca.pem"

    def certificate(ca):
        private_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
        now = datetime.now(timezone.utc)
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=ca, path_length=None), critical=True
            )
            .sign(private_key, hashes.SHA256())
        )

    async def run():
        host = WebHost([8123])
        host.register_exports(
            "cylibrarian",
            ["cylibrarian.web:create_router"],
            SimpleNamespace(config=config),
        )
        app = host._servers[8123].config.app
        private = httpx.ASGITransport(app=app, client=("192.168.20.8", 5000))
        public = httpx.ASGITransport(app=app, client=("8.8.8.8", 5000))
        headers = {"x-canalave-proxy-key": key}
        async with (
            httpx.AsyncClient(
                transport=private, base_url=ORIGIN, headers=headers
            ) as client,
            httpx.AsyncClient(
                transport=public, base_url=ORIGIN, headers=headers
            ) as external,
        ):
            assert (
                await external.get("/api/canalave-ca-fingerprint")
            ).status_code == 503
            config["canalave.portal_ca_certificate"] = str(path)
            assert (
                await client.get("/canalave/bootstrap/ca-certificate")
            ).status_code == 503
            path.write_bytes(b"not a certificate")
            assert (
                await external.get("/api/canalave-ca-fingerprint")
            ).status_code == 503
            path.write_bytes(
                certificate(False).public_bytes(serialization.Encoding.PEM)
            )
            assert (
                await external.get("/api/canalave-ca-fingerprint")
            ).status_code == 503
            first = certificate(True)
            der = first.public_bytes(serialization.Encoding.DER)
            path.write_bytes(
                first.public_bytes(serialization.Encoding.PEM) + b"PRIVATE-SENTINEL"
            )
            assert (await external.get("/api/canalave-ca-fingerprint")).json() == {
                "sha256": hashlib.sha256(der).hexdigest()
            }
            response = await client.get("/canalave/bootstrap/ca-certificate")
            assert response.content == der
            assert b"PRIVATE-SENTINEL" not in response.content
            assert (
                await external.get("/canalave/bootstrap/ca-certificate")
            ).status_code == 404
            assert (
                await client.get(
                    "/canalave/bootstrap/ca-certificate",
                    headers={"x-canalave-proxy-key": "wrong"},
                )
            ).status_code == 404
            replacement = certificate(True)
            path.write_bytes(replacement.public_bytes(serialization.Encoding.PEM))
            assert (await external.get("/api/canalave-ca-fingerprint")).json()[
                "sha256"
            ] == (
                hashlib.sha256(
                    replacement.public_bytes(serialization.Encoding.DER)
                ).hexdigest()
            )

    asyncio.run(run())


def test_android_url_submission_uses_authenticated_existing_ingest(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)
    config = portal_config(tmp_path)
    config["canalave.portal_password_bypass"] = True
    request = AsyncMock(return_value={"status": "waiting_capture", "job_id": "test"})

    async def run():
        host = WebHost([8123])
        host.register_exports(
            "cylibrarian",
            ["cylibrarian.web:create_router"],
            SimpleNamespace(config=config, request=request),
        )
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.8", 5000)
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=ORIGIN,
            headers={"x-canalave-proxy-key": key, "origin": ORIGIN},
        ) as client:
            data = {"url": "https://example.com/post", "contributor": "Tester"}
            assert (
                await client.post("/canalave/api/submit-url", json=data)
            ).status_code == 401
            assert (
                await client.post("/canalave/api/login", json={})
            ).status_code == 204
            assert (
                await client.post(
                    "/canalave/api/submit-url",
                    json=data,
                    headers={"origin": "https://evil.test"},
                )
            ).status_code == 403
            for url in (
                "file:///etc/passwd",
                "https://user:pass@example.com/",
                "https://bad host/",
            ):
                assert (
                    await client.post(
                        "/canalave/api/submit-url", json={**data, "url": url}
                    )
                ).status_code == 400
            response = await client.post("/canalave/api/submit-url", json=data)
            assert response.json()["status"] == "waiting_capture"
            request.assert_awaited_once_with(
                "LibrarianDaemon",
                "submit",
                timeout=15,
                kind="url",
                value=data["url"],
                item_name=data["url"],
                nsfw=False,
                provenance={"source": "android"},
                contributor="Tester",
                source_kind="android",
            )

    asyncio.run(run())


def test_browse_dates_and_existing_image_backfill(daemon):
    async def run():
        await daemon.initialize()
        try:
            exif = Image.Exif()
            exif[36867] = "2020:06:07 12:34:56"
            image = io.BytesIO()
            Image.new("RGB", (20, 20), "blue").save(image, format="JPEG", exif=exif)
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            photo = await daemon.submit("file", stage["token"], "photo.jpg", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=lambda *args: asyncio.sleep(
                    0, result=("test", {"tags": [], "safety": "safe"})
                )
            )
            await daemon.store.analyze_next(tagger)
            fallback = await daemon.submit("text", "file date", "file", False, {})
            taken = await daemon.submit("text", "capture date", "taken", False, {})
            unknown = await daemon.submit("text", "no date", "unknown", False, {})
            await daemon.store.process_next()
            await daemon.store.process_next()
            await daemon.store.process_next()
            queued = await daemon.submit("text", "queued", "queued", False, {})
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """UPDATE items SET created_at='2019-01-01 00:00:00+00',
                       archived_at='2023-02-03 00:00:00+00' WHERE id=%s""",
                    (unknown["item_id"],),
                )
                await conn.execute(
                    "UPDATE items SET created_at='2024-03-04 00:00:00+00' WHERE id=%s",
                    (queued["item_id"],),
                )
                await conn.execute(
                    "DELETE FROM metadata WHERE item_id=%s AND namespace='image' AND key='capture_date'",
                    (photo["item_id"],),
                )
                await conn.execute(
                    "INSERT INTO sources (id,item_id,kind,metadata) VALUES (%s,%s,'inbox',%s::jsonb)",
                    (
                        uuid.uuid4(),
                        fallback["item_id"],
                        json.dumps({"member": {"mtime": 1640995200}}),
                    ),
                )
                await conn.execute(
                    "INSERT INTO metadata (item_id,namespace,key,value,source) VALUES (%s,'google_photos','sidecar',%s::jsonb,'test')",
                    (
                        taken["item_id"],
                        json.dumps({"photoTakenTime": {"timestamp": "1609459200"}}),
                    ),
                )
                await conn.execute(
                    "INSERT INTO metadata (item_id,namespace,key,value,source) VALUES (%s,'image','capture_date',%s::jsonb,'pillow')",
                    (taken["item_id"], json.dumps("2010-01-01")),
                )
                await conn.execute(
                    "INSERT INTO metadata (item_id,namespace,key,value,source) VALUES (%s,'google_photos','sidecar',%s::jsonb,'test')",
                    (
                        unknown["item_id"],
                        json.dumps(
                            {"photoTakenTime": {"timestamp": "99999999999999999999"}}
                        ),
                    ),
                )
            assert await daemon.store.backfill_capture_date()
            assert not await daemon.store.backfill_capture_date()
            result = (await daemon.store.portal_list())["items"]
            assert [item["id"] for item in result] == [
                fallback["item_id"],
                taken["item_id"],
                photo["item_id"],
                queued["item_id"],
                unknown["item_id"],
            ]
            assert [(item["date"], item["date_source"]) for item in result] == [
                ("2022-01-01", "file"),
                ("2021-01-01", "capture"),
                ("2020-06-07", "capture"),
                ("2024-03-04", "ingest"),
                ("2023-02-03", "ingest"),
            ]
            for item in result:
                detail = await daemon.store.portal_item(item["id"])
                assert detail["date"] == item["date"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_face_gallery_over_authenticated_portal_ipc(daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "faces.sock"), daemon.operations)
        await server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "faces.sock")})
        context = SimpleNamespace(
            config=portal_config(daemon.root), request=ipc.request
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.5", 5000)
        )
        try:

            async def submit(color, nsfw=False):
                image = io.BytesIO()
                Image.new("RGB", (40, 40), color).save(image, format="PNG")
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(image.getvalue())
                item = await daemon.submit("file", stage["token"], color, nsfw, {})
                await daemon.store.process_next()
                return item["item_id"]

            first = await submit("blue")
            second = await submit("green")
            hidden = await submit("red", True)
            face1 = (await daemon.face_add(first, [0.1, 0.1, 0.5, 0.5]))["face_id"]
            face2 = (await daemon.face_add(second, [0.1, 0.1, 0.5, 0.5]))["face_id"]
            face3 = (await daemon.face_add(hidden, [0.1, 0.1, 0.5, 0.5], True))[
                "face_id"
            ]
            await daemon.face_assign(face1, person_name="Alice")
            await daemon.face_assign(face3, person_name="Alice", include_nsfw=True)

            headers = {"x-canalave-proxy-key": key, "origin": ORIGIN}
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, headers=headers
            ) as client:
                assert (
                    await client.post("/canalave/api/face-gallery", json={})
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/api/face-remove", json={"face_id": face1}
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/api/login", json={"password": PASSWORD}
                    )
                ).status_code == 204
                assert (
                    await client.post(
                        "/canalave/api/face-remove",
                        json={"face_id": face1},
                        headers={"origin": "https://other.invalid"},
                    )
                ).status_code == 403

                async def post(path, **body):
                    response = await client.post("/canalave/api/" + path, json=body)
                    assert response.status_code == 200
                    return response.json()

                initial = await post("face-gallery")
                assert {face["face_id"] for face in initial["faces"]} == {face1, face2}
                assert all(face["preview"] for face in initial["faces"])
                assert all("embedding" not in face for face in initial["faces"])
                assert [
                    face["face_id"]
                    for face in (
                        await post("face-gallery", query="ali", status="confirmed")
                    )["faces"]
                ] == [face1]
                assert [
                    face["face_id"]
                    for face in (await post("face-gallery", status="pending"))["faces"]
                ] == [face2]
                assert [
                    face["face_id"]
                    for face in (
                        await post("face-gallery", include_nsfw=True, nsfw_only=True)
                    )["faces"]
                ] == [face3]
                assert (await post("face-assign", face_id=face2, person_name="Bob"))[
                    "found"
                ]
                alice = next(
                    face for face in initial["faces"] if face["face_id"] == face1
                )
                assert (
                    await post(
                        "face-rename", person_id=alice["person_id"], person_name="Carol"
                    )
                ) == {"found": True, "conflict": False}
                assert (
                    await post(
                        "face-rename", person_id=alice["person_id"], person_name="Bob"
                    )
                ) == {"found": True, "conflict": True}
                hidden_faces = await post(
                    "face-gallery", include_nsfw=True, nsfw_only=True, query="Carol"
                )
                assert hidden_faces["faces"][0]["face_id"] == face3
                assert not (await post("face-remove", face_id=face3))["found"]
                assert (await post("face-remove", face_id=face1))["found"]
                assert (await post("item", item_id=first))["found"]
                assert (await post("face-gallery", query="Carol"))["faces"] == []

                for _ in range(21):
                    assert (await daemon.face_add(second, [0.1, 0.1, 0.5, 0.5]))[
                        "found"
                    ]
                page1 = await post("face-gallery", status="pending")
                page2 = await post("face-gallery", status="pending", offset=20)
                assert len(page1["faces"]) == 20 and page1["more"]
                assert len(page2["faces"]) == 1 and not page2["more"]
                assert {face["face_id"] for face in page1["faces"]}.isdisjoint(
                    face["face_id"] for face in page2["faces"]
                )
                bob = (await post("face-groups", query="Bob"))["faces"][0]
                carol = (await post("face-groups", query="Carol", include_nsfw=True))[
                    "faces"
                ][0]
                assert not (
                    await post(
                        "face-merge",
                        source_id=carol["person_id"],
                        target_id=bob["person_id"],
                    )
                )["found"]
                assert (
                    await post(
                        "face-merge",
                        source_id=carol["person_id"],
                        target_id=bob["person_id"],
                        include_nsfw=True,
                    )
                )["found"]
                grouped = await post(
                    "face-gallery", person_id=bob["person_id"], include_nsfw=True
                )
                assert {face["face_id"] for face in grouped["faces"]} == {face2, face3}
                with pytest.raises(ValueError):
                    await daemon.faces.gallery(nsfw_only=True)
                with pytest.raises(ValueError):
                    await daemon.faces.gallery(status="invalid")
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_browse_date_and_tag_filters(daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "filters.sock"), daemon.operations)
        await server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "filters.sock")})
        context = SimpleNamespace(
            config=portal_config(daemon.root), request=ipc.request
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.5", 5000)
        )
        try:
            ids = []
            for name in ("first", "second", "third"):
                item = await daemon.submit("text", name, name, False, {})
                await daemon.store.process_next()
                ids.append(item["item_id"])
            async with await daemon.store.connect() as conn:
                for item_id, taken in zip(
                    ids, ("2020-01-01", "2020-01-02", "2020-01-03")
                ):
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           VALUES (%s,'image','capture_date',%s::jsonb,'test')""",
                        (item_id, json.dumps(taken)),
                    )
                await daemon.store._add_tags(conn, ids[0], ["garden", "flower"], "test")
                await daemon.store._add_tags(
                    conn, ids[1], ["garden", "flower", "indoor"], "test"
                )
                await daemon.store._add_tags(conn, ids[2], ["garden"], "test")
            headers = {"x-canalave-proxy-key": key, "origin": ORIGIN}
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, headers=headers
            ) as client:
                assert (
                    await client.post(
                        "/canalave/api/login", json={"password": PASSWORD}
                    )
                ).status_code == 204
                response = await client.post(
                    "/canalave/api/browse",
                    json={
                        "item_kind": "text",
                        "date_from": "2020-01-01",
                        "date_to": "2020-01-02",
                        "include_tags": ["garden", "flower"],
                        "exclude_tags": ["indoor"],
                    },
                )
                assert response.status_code == 200
                assert response.json()["total"] == 1
                assert [item["id"] for item in response.json()["items"]] == ids[:1]
                response = await client.post("/canalave/api/browse", json={})
                assert response.status_code == 200 and response.json()["total"] == 3
            for arguments in (
                {"date_from": "2020-02-30"},
                {"date_from": "2020-01-03", "date_to": "2020-01-01"},
                {"include_tags": [" "]},
                {"exclude_tags": [1]},
            ):
                with pytest.raises(ValueError):
                    await daemon.store.portal_list(**arguments)
            await daemon.store.review_trash(ids[0])
            await daemon.store.review_trash(ids[1])
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE items SET kind='file' WHERE id=%s", (ids[1],)
                )
            assert [
                item["id"]
                for item in (await daemon.store.trash_list(item_kind="text"))["items"]
            ] == [ids[0]]
            assert [
                item["id"]
                for item in (await daemon.store.trash_list(item_kind="media"))["items"]
            ] == [ids[1]]
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_item_tag_controls_and_manual_face(daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "controls.sock"), daemon.operations)
        await server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "controls.sock")})
        context = SimpleNamespace(
            config=portal_config(daemon.root), request=ipc.request
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        transport = httpx.ASGITransport(
            app=host._servers[8123].config.app, client=("192.168.20.5", 5000)
        )
        try:

            async def submit(name, nsfw=False):
                data = io.BytesIO()
                color = {
                    "first.png": "blue",
                    "second.png": "green",
                    "hidden.png": "red",
                }[name]
                Image.new("RGB", (40, 40), color).save(data, format="PNG")
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(data.getvalue())
                item = await daemon.submit("file", stage["token"], name, nsfw, {})
                await daemon.store.process_next()
                return item["item_id"]

            first = await submit("first.png")
            second = await submit("second.png")
            hidden = await submit("hidden.png", True)
            async with await daemon.store.connect() as conn:
                for item_id in (first, second, hidden):
                    await daemon.store._add_tags(conn, item_id, ["garden"], "model")
                await daemon.store._add_tags(conn, first, ["garden"], "other-model")
                await daemon.store._add_review(conn, first, "tag", "garden", "model")
                await daemon.store._add_review(
                    conn, first, "tag", "garden", "other-model"
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'analysis','model_results',%s::jsonb,'test')""",
                    (
                        first,
                        json.dumps(
                            {
                                "model": {
                                    "tags": [
                                        {"name": "orchid", "confidence": "low"},
                                        {"name": "garden", "confidence": "low"},
                                    ]
                                }
                            }
                        ),
                    ),
                )
            headers = {"x-canalave-proxy-key": key, "origin": ORIGIN}
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, headers=headers
            ) as client:
                assert (
                    await client.post(
                        "/canalave/api/login", json={"password": PASSWORD}
                    )
                ).status_code == 204

                async def post(path, **body):
                    response = await client.post("/canalave/api/" + path, json=body)
                    assert response.status_code == 200
                    return response.json()

                detail = await post("item", item_id=first)
                assert detail["tag_counts"]["garden"] == 1
                assert detail["pending_tags"] == ["garden"]
                assert detail["suggested_tags"] == ["orchid"]
                assert (await post("item", item_id=first, include_nsfw=True))[
                    "tag_counts"
                ]["garden"] == 2
                assert {
                    row["id"] for row in (await post("browse", tag="garden"))["items"]
                } == {first, second}
                assert not (await post("browse", tag="gard"))["items"]
                assert [
                    row["id"]
                    for row in (await post("browse", tag="garden", exclude_item=first))[
                        "items"
                    ]
                ] == [second]
                assert (await post("tag-accept", item_id=first, tag_name="garden"))[
                    "found"
                ]
                assert not (await post("item", item_id=first))["pending_tags"]
                assert (await post("tag-remove", item_id=first, tag_name="orchid"))[
                    "found"
                ]
                assert not (await post("item", item_id=first))["suggested_tags"]
                async with await daemon.store.connect() as conn:
                    await daemon.store._add_tags(conn, first, ["orchid"], "new-model")
                    assert not await daemon.store._add_review(
                        conn, first, "tag", "orchid", "new-model"
                    )
                assert "orchid" not in (await post("item", item_id=first))["tags"]
                assert (await post("tag", item_id=first, tag_name="orchid"))["found"]
                assert (
                    "orchid"
                    not in (await post("item", item_id=first))["suggested_tags"]
                )
                assert (await post("tag-remove", item_id=first, tag_name="orchid"))[
                    "found"
                ]
                assert (
                    "orchid"
                    not in (await post("item", item_id=first))["suggested_tags"]
                )
                assert (await post("tag-remove", item_id=first, tag_name="garden"))[
                    "found"
                ]
                assert not (
                    await post("tag-remove", item_id=hidden, tag_name="garden")
                )["found"]
                async with await daemon.store.connect() as conn:
                    await daemon.store._add_tags(conn, first, ["garden"], "new-model")
                    assert not await daemon.store._add_review(
                        conn, first, "tag", "garden", "new-model"
                    )
                assert "garden" not in (await post("item", item_id=first))["tags"]
                assert (await post("tag", item_id=first, tag_name="garden"))["found"]
                assert "garden" in (await post("item", item_id=first))["tags"]

                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        "INSERT INTO tags (name) VALUES ('blue_bird'),('bluebird')"
                    )
                ambiguous = await post("tag", item_id=first, tag_name="blue__bird")
                assert ambiguous["ambiguous"] == ["blue__bird"]
                review = await post("review", item_id=first, excluded=[])
                conflict = review["tag_conflicts"][0]
                assert conflict["candidates"] == ["blue_bird", "bluebird"]
                assert (
                    await post(
                        "tag-resolve",
                        item_id=first,
                        conflict_id=conflict["id"],
                        candidate_name="blue_bird",
                    )
                )["found"]
                assert "blue_bird" in (await post("item", item_id=first))["tags"]

                assert not (
                    await post("face-add", item_id=hidden, box=[0.1, 0.1, 0.5, 0.5])
                )["found"]
                added = await post("face-add", item_id=first, box=[0.1, 0.2, 0.4, 0.5])
                assert added["found"]
                face = await post("face", excluded=[])
                assert face["face_id"] == added["face_id"] and face["preview"]
                assert (
                    await post("face-assign", face_id=added["face_id"], name="Example")
                )["found"]
                assert (await post("browse", query="Example"))["items"][0][
                    "id"
                ] == first
                async with await daemon.store.connect() as conn:
                    await daemon.faces.record(
                        conn,
                        first,
                        [{"box": [0.2, 0.2, 0.3, 0.3], "embedding": [1.0, 0.0]}],
                    )
                    cur = await conn.execute(
                        "SELECT ordinal, embedding FROM faces WHERE item_id=%s ORDER BY ordinal",
                        (first,),
                    )
                    rows = await cur.fetchall()
                    assert [row["ordinal"] for row in rows] == [-1, 0]
                    assert rows[0]["embedding"] == []
                with pytest.raises(ValueError):
                    await daemon.face_add(first, [0.9, 0.9, 0.5, 0.5])
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_cyapi_private_portal_auth_and_browsing(daemon, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)
    _, _, key = load_credentials(tmp_path)

    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "portal.sock"), daemon.operations)
        await server.start()
        ipc = Client({"LibrarianDaemon": str(tmp_path / "portal.sock")})
        context = SimpleNamespace(
            config=portal_config(daemon.root), request=ipc.request
        )
        host = WebHost([8123])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        app = host._servers[8123].config.app
        transport = httpx.ASGITransport(app=app, client=("192.168.20.5", 5000))
        headers = {"x-canalave-proxy-key": key, "origin": ORIGIN}
        try:
            data = io.BytesIO()
            Image.new("RGB", (20, 20), "blue").save(data, format="PNG")
            heif = io.BytesIO()
            Image.new("RGB", (20, 20), "blue").save(heif, format="HEIF")

            async def submit(name, nsfw, payload=None):
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(payload if payload is not None else data.getvalue())
                item = await daemon.submit("file", stage["token"], name, nsfw, {})
                await daemon.store.process_next()
                return item

            visible = await submit("visible.png", False)
            pending = await submit("pending.heic", False, heif.getvalue())
            hidden_data = io.BytesIO()
            Image.new("RGB", (20, 20), "red").save(hidden_data, format="PNG")
            hidden = await submit("hidden.png", True, hidden_data.getvalue())
            tagger = SimpleNamespace(
                analyze=lambda *args: asyncio.sleep(
                    0,
                    result=(
                        "test",
                        {
                            "tags": [{"name": "garden", "confidence": "medium"}],
                            "safety": "uncertain",
                        },
                    ),
                )
            )
            await daemon.store.analyze_next(tagger)
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'ocr','text',%s::jsonb,'test')""",
                    (
                        visible["item_id"],
                        json.dumps("synthetic\n archive   words\n\n mid\n\n\n end"),
                    ),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'google_photos','sidecar',%s::jsonb,'test')""",
                    (visible["item_id"], json.dumps({"description": "x" * 5000})),
                )
                await daemon.faces.record(
                    conn,
                    visible["item_id"],
                    [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": [1.0, 0.0]}],
                )
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN, headers=headers
            ) as client:
                assert (
                    await client.get(
                        "/canalave/", headers={"x-canalave-proxy-key": "wrong"}
                    )
                ).status_code == 404
                assert (
                    await client.post("/canalave/api/browse", json={})
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/api/login",
                        json={"password": PASSWORD},
                        headers={"origin": "https://evil.test"},
                    )
                ).status_code == 403
                assert (
                    await client.post("/canalave/api/login", json={"password": "wrong"})
                ).status_code == 401
                login = await client.post(
                    "/canalave/api/login", json={"password": PASSWORD}
                )
                assert login.status_code == 204
                cookie = login.headers["set-cookie"]
                assert (
                    "Secure" in cookie
                    and "HttpOnly" in cookie
                    and "SameSite=strict" in cookie
                )
                page = await client.get("/canalave/")
                assert (
                    page.status_code == 200
                    and "frame-ancestors 'none'"
                    in page.headers["content-security-policy"]
                )
                assert (await client.get("/canalave/portal.js")).status_code == 200
                collection = (
                    await client.post(
                        "/canalave/api/collection-create", json={"name": "Temporary"}
                    )
                ).json()["id"]
                result = await client.post(
                    "/canalave/api/collection-dissolve",
                    json={"collection_id": collection, "confirmed": True},
                )
                assert result.status_code == 200 and result.json()["found"]
                result = await client.post(
                    "/canalave/api/browse", json={"query": "synthetic archive"}
                )
                assert [row["id"] for row in result.json()["items"]] == [
                    visible["item_id"]
                ]
                for query in ("archive garden", "words garden"):
                    assert [
                        row["id"]
                        for row in (
                            await client.post(
                                "/canalave/api/browse", json={"query": query}
                            )
                        ).json()["items"]
                    ] == [visible["item_id"]]
                    assert (await daemon.search(query))["items"][0]["id"] == visible[
                        "item_id"
                    ]
                assert not (await client.post("/canalave/api/browse", json={})).json()[
                    "items"
                ]
                all_items = (
                    await client.post("/canalave/api/browse", json={"query": "Serena"})
                ).json()["items"]
                by_id = {row["id"]: row for row in all_items}
                assert set(by_id) == {visible["item_id"], pending["item_id"]}
                assert by_id[visible["item_id"]]["analysis_status"] == "complete"
                assert "garden" in by_id[visible["item_id"]]["tags"]
                assert any(
                    entry["namespace"] == "ocr"
                    and entry["value"]
                    == '"synthetic\\n archive   words\\n\\n mid\\n\\n\\n end"'
                    for entry in by_id[visible["item_id"]]["metadata"]
                )
                assert by_id[pending["item_id"]]["analysis_status"] == "queued"
                assert not by_id[pending["item_id"]]["tags"]
                assert not by_id[pending["item_id"]]["metadata"]
                detail = (
                    await client.post(
                        "/canalave/api/item", json={"item_id": visible["item_id"]}
                    )
                ).json()
                assert detail["found"] and "sha256" not in detail
                assert any(
                    entry["namespace"] == "ocr"
                    and entry["value"] == "synthetic\narchive words\nmid\nend"
                    for entry in detail["metadata"]
                )
                assert any(
                    entry["namespace"] == "google_photos" and entry["truncated"]
                    for entry in detail["metadata"]
                )
                assert (
                    await client.get(f"/canalave/media/{hidden['item_id']}")
                ).status_code == 404
                image = await client.get(f"/canalave/media/{visible['item_id']}")
                assert image.content == data.getvalue()
                assert image.headers["cache-control"] == "no-store"
                original_preview = portal_web.image_preview
                preview_calls = []

                def counted_preview(*args):
                    preview_calls.append(args[1])
                    return original_preview(*args)

                monkeypatch.setattr(portal_web, "image_preview", counted_preview)
                previews = await asyncio.gather(
                    *(
                        client.get(f"/canalave/media/{visible['item_id']}?preview=true")
                        for _ in range(5)
                    )
                )
                assert all(preview.status_code == 200 for preview in previews)
                assert len(preview_calls) == 1
                etag = previews[0].headers["etag"]
                assert (
                    previews[0].headers["cache-control"]
                    == "private, max-age=0, must-revalidate"
                )
                cached = await client.get(
                    f"/canalave/media/{visible['item_id']}?preview=true",
                    headers={"if-none-match": etag},
                )
                assert cached.status_code == 304
                assert len(preview_calls) == 1
                assert (
                    await client.get(
                        f"/canalave/media/{visible['item_id']}?preview=true",
                        headers={"if-none-match": etag, "cookie": ""},
                    )
                ).status_code == 401
                for item in (visible, pending):
                    thumbnail = await client.get(
                        f"/canalave/media/{item['item_id']}?preview=true"
                    )
                    assert thumbnail.status_code == 200
                    assert thumbnail.headers["content-type"] == "image/jpeg"
                    with Image.open(io.BytesIO(thumbnail.content)) as preview:
                        assert preview.format == "JPEG"
                assert (
                    await client.get(
                        f"/canalave/media/{hidden['item_id']}?preview=true"
                    )
                ).status_code == 404
                part = await client.get(
                    f"/canalave/media/{visible['item_id']}",
                    headers={"range": "bytes=0-9"},
                )
                assert part.status_code == 206 and part.content == data.getvalue()[:10]
                assert (
                    await client.get(
                        f"/canalave/media/{hidden['item_id']}?include_nsfw=true"
                    )
                ).content == hidden_data.getvalue()
                review = (
                    await client.post("/canalave/api/review", json={"excluded": []})
                ).json()
                assert review["item_id"] == visible["item_id"] and review["preview"]
                assert (
                    await client.post(
                        "/canalave/api/accept",
                        json={
                            "item_id": review["item_id"],
                            "review_id": review["suggestions"][0]["id"],
                        },
                    )
                ).json()["found"]
                face = (
                    await client.post("/canalave/api/face", json={"excluded": []})
                ).json()
                assert face["item_id"] == visible["item_id"] and face["preview"]
                assert (
                    await client.post(
                        "/canalave/api/face-assign",
                        json={"face_id": face["face_id"], "name": "Example Person"},
                    )
                ).json()["found"]
                assert (
                    await client.post(
                        "/canalave/api/browse", json={"query": "Example Person"}
                    )
                ).json()["items"][0]["id"] == visible["item_id"]
                await daemon.store.review_trash(visible["item_id"])
                await daemon.store.review_trash(hidden["item_id"], True)
                assert (
                    await client.get(
                        f"/canalave/media/{visible['item_id']}?preview=true",
                        headers={"if-none-match": etag},
                    )
                ).status_code == 404
                assert (
                    await client.get(
                        f"/canalave/media/{visible['item_id']}?preview=true"
                    )
                ).status_code == 404
                assert (
                    await client.get(f"/canalave/media/{visible['item_id']}?trash=true")
                ).status_code == 404
                assert (
                    await client.get(
                        f"/canalave/media/{visible['item_id']}?trash=true&preview=true"
                    )
                ).status_code == 200
                assert (
                    await client.get(
                        f"/canalave/media/{hidden['item_id']}?trash=true&preview=true"
                    )
                ).status_code == 404
                assert (
                    await client.get(
                        f"/canalave/media/{hidden['item_id']}?trash=true&preview=true&include_nsfw=true"
                    )
                ).status_code == 200
                assert (
                    await client.post(
                        "/canalave/api/trash-queue-purge", json={"confirmed": True}
                    )
                ).json()["queued"] == 1
                assert (
                    await client.get(
                        f"/canalave/media/{visible['item_id']}?trash=true&preview=true"
                    )
                ).status_code == 404
                assert (
                    await client.post(
                        "/canalave/api/ingest",
                        json={"state": "paused"},
                        headers={"origin": "https://evil.test"},
                    )
                ).status_code == 403
                assert (await daemon.inbox.state()) == "running"
                assert (
                    await client.post("/canalave/api/ingest", json={"state": "paused"})
                ).status_code == 200
                assert (await daemon.inbox.state()) == "paused"
                text = await daemon.submit("text", "Original.", "Original", True, {})
                await daemon.store.process_next()
                update = await client.post(
                    "/canalave/api/text-update",
                    json={
                        "item_id": text["item_id"],
                        "item_title": "Edited",
                        "author_name": "Writer",
                        "page": 0,
                        "text": "x" * 10000,
                        "include_nsfw": True,
                    },
                )
                assert update.status_code == 200 and update.json()["found"]
                hidden_text = await client.post(
                    "/canalave/api/text-read",
                    json={"item_id": text["item_id"], "page": 0},
                )
                assert not hidden_text.json()["found"]
                visible_text = await client.post(
                    "/canalave/api/text-read",
                    json={"item_id": text["item_id"], "page": 0, "include_nsfw": True},
                )
                assert visible_text.json()["content"] == "x" * 10000
                assert visible_text.json()["title"] == "Edited"
                created = (
                    await client.post(
                        "/canalave/api/series-create",
                        json={"item_id": text["item_id"], "include_nsfw": True},
                    )
                ).json()
                assert created["found"]
                parent = created["series_id"]
                assert (
                    await client.post(
                        "/canalave/api/series-get",
                        json={"series_id": parent},
                    )
                ).json() == {"found": False}
                listing = (
                    await client.post(
                        "/canalave/api/series-list",
                        json={"include_nsfw": True, "item_kind": "text"},
                    )
                ).json()
                assert [entry["id"] for entry in listing["items"]] == [parent]
                assert (
                    await client.post(
                        "/canalave/api/text-read",
                        json={"item_id": parent, "page": 0, "include_nsfw": True},
                    )
                ).json()["content"] == "x" * 10000
                assert (
                    await client.post(
                        "/canalave/api/series-dissolve",
                        json={
                            "series_id": parent,
                            "confirmed": True,
                            "include_nsfw": True,
                        },
                    )
                ).json()["found"]
                assert (
                    await client.post(
                        "/canalave/api/text-read",
                        json={
                            "item_id": text["item_id"],
                            "page": 0,
                            "include_nsfw": True,
                        },
                    )
                ).json()["found"]
                assert (await client.post("/canalave/api/logout")).status_code == 204
                assert (
                    await client.get(f"/canalave/media/{visible['item_id']}")
                ).status_code == 401
            public = httpx.ASGITransport(app=app, client=("8.8.8.8", 5000))
            async with httpx.AsyncClient(
                transport=public, base_url=ORIGIN, headers=headers
            ) as client:
                assert (await client.get("/canalave/")).status_code == 404
            async with httpx.AsyncClient(
                transport=transport, base_url="http://canalave.test", headers=headers
            ) as client:
                assert (await client.get("/canalave/")).status_code == 404
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("bypass", [False, True])
def test_real_cyapi_and_nginx_https_proxy(tmp_path, monkeypatch, bypass):
    if not shutil.which("nginx") or not shutil.which("openssl"):
        pytest.skip("nginx and openssl are required")
    monkeypatch.chdir(tmp_path)
    create_credentials(tmp_path, PASSWORD)

    def unused_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    upstream, tls_port = unused_port(), unused_port()
    while upstream == tls_port:
        tls_port = unused_port()
    cert, key = tmp_path / "test-cert.pem", tmp_path / "test-key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    config = tmp_path / "nginx.conf"
    config.write_text(f"""
        daemon off;
        pid {tmp_path / 'nginx.pid'};
        error_log {tmp_path / 'nginx-error.log'} warn;
        events {{ worker_connections 32; }}
        http {{
            access_log off;
            server {{
                listen 127.0.0.1:{tls_port} ssl;
                ssl_certificate {cert};
                ssl_certificate_key {key};
                location ^~ /canalave/ {{
                    include {tmp_path / 'canalave-portal-proxy.conf'};
                    proxy_set_header Host $http_host;
                    proxy_set_header X-Forwarded-Proto https;
                    proxy_set_header X-Forwarded-For $remote_addr;
                    proxy_pass http://127.0.0.1:{upstream};
                }}
            }}
        }}
        """)

    async def run():
        origin = f"https://localhost:{tls_port}"
        image_data = io.BytesIO()
        Image.new("RGB", (200, 200), "blue").save(image_data, format="PNG")
        payload = image_data.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        blob = tmp_path / "blobs" / digest[:2] / digest
        blob.parent.mkdir(parents=True)
        blob.write_bytes(payload)
        item = {
            "id": "00000000-0000-0000-0000-000000000001",
            "name": "sample.png",
            "kind": "file",
            "classification": "nsfw",
            "archived_at": True,
            "analysis_status": "queued",
            "retry_pending": False,
            "date": "2024-03-04",
            "date_source": "capture",
            "tags": ["garden"],
            "tag_counts": {"garden": 2},
            "tag_scores": {"garden": 0.73, "orchid": 0.35},
            "pending_tags": ["garden"],
            "suggested_tags": ["orchid", "lily"],
            "metadata": [
                {
                    "namespace": "image",
                    "key": "width",
                    "value": "20",
                    "truncated": False,
                }
            ],
        }
        progress = {
            "state": "running",
            "jobs": {},
            "files_processed": 1,
            "analysis": {"queued": 1},
            "archived_files": 12,
            "queued_files": 1,
            "processed_files": 11,
            "disk_usage_bytes": 2048,
            "active_seconds": 65,
            "connected_workers": 2,
            "average_analysis_seconds": 10,
            "average_ingest_uptime_seconds": 13,
            "analysis_eta_seconds": 10,
        }
        pagination = {"enabled": False, "total": 60}
        review_suggestions = [{"id": 101, "suggestion": "garden"}]
        review_deleted = False
        review_classification = "unknown"
        item_trashed = False
        capture_page_trash = False
        pending_removed = False
        trash_items = []
        pending_inbox = []
        restore_missing = {"value": False}
        calls = []
        bulk = {
            "enabled": False,
            "trashed": set(),
            "skip": None,
            "block": False,
            "dissolved": False,
        }
        bulk_gate = asyncio.Event()
        second = {
            **item,
            "id": "00000000-0000-0000-0000-000000000003",
            "name": "second.png",
        }
        text_item = {
            **item,
            "id": "00000000-0000-0000-0000-000000000007",
            "kind": "text",
            "name": "Synthetic story",
            "author": "Writer",
            "publish_date": "2020-01-02",
        }
        text_pages = ["First synthetic page.", "Second synthetic page."]
        text_revision = {"value": 0}
        series_id = "00000000-0000-0000-0000-000000000008"
        series_state = {"active": False, "complete": False, "pages": []}
        collection_id = "00000000-0000-0000-0000-000000000004"
        gallery_faces = [
            {
                "face_id": "00000000-0000-0000-0000-000000000005",
                "item_id": item["id"],
                "name": item["name"],
                "person_id": "00000000-0000-0000-0000-000000000006",
                "person_name": "Alice",
                "suggested": "Alice",
                "status": "confirmed",
                "preview": None,
            },
            {
                "face_id": "00000000-0000-0000-0000-000000000007",
                "item_id": item["id"],
                "name": item["name"],
                "person_id": "00000000-0000-0000-0000-000000000008",
                "person_name": "Second",
                "suggested": "Second",
                "status": "confirmed",
                "preview": None,
            },
        ]

        async def request(daemon, operation, **kwargs):
            nonlocal review_deleted, review_classification, item_trashed, capture_page_trash, pending_removed
            calls.append((operation, kwargs))
            if operation == "portal_list":
                if pagination["enabled"]:
                    offset = kwargs.get("offset", 0)
                    total = pagination["total"]
                    return {
                        "items": [
                            {
                                **item,
                                "id": f"00000000-0000-0000-0000-{n + 1:012x}",
                                "date": "2020-01-01",
                                "date_source": "capture",
                            }
                            for n in range(offset, min(offset + 30, total))
                        ],
                        "more": offset + 30 < total,
                        "total": total,
                        "timeline": [{"year": "2020", "count": total}],
                    }
                if kwargs.get("item_kind") == "text":
                    return {"items": [text_item], "more": False, "total": 1}
                if series_state["active"]:
                    cover = series_state["pages"][0]
                    return {
                        "items": [
                            {
                                **item,
                                "id": series_id,
                                "name": cover["name"],
                                "is_series": True,
                            }
                        ],
                        "more": False,
                        "total": 1,
                    }
                if bulk["enabled"]:
                    items = [
                        entry
                        for entry in (item, {**second, "name": "second.mp4"})
                        if entry["id"] not in bulk["trashed"]
                    ]
                    return {"items": items, "more": False, "total": len(items)}
                return {
                    "items": [] if item_trashed else [item],
                    "more": pagination["enabled"]
                    and kwargs.get("offset", 0) + 30 < pagination["total"],
                    "total": (
                        pagination["total"]
                        if pagination["enabled"]
                        else (0 if item_trashed else 1)
                    ),
                }
            if operation == "portal_collections":
                return {
                    "collections": (
                        [{"id": collection_id, "name": "Favorites", "item_count": 0}]
                        if bulk["enabled"] and not bulk["dissolved"]
                        else []
                    )
                }
            if operation == "portal_contributors":
                return {"contributors": ["Serena", "Mom"]}
            if operation == "inbox_pending":
                return {"jobs": list(pending_inbox), "more": False}
            if operation == "inbox_approve":
                pending_inbox.clear()
                return {"approved": True}
            if operation == "portal_collection_change":
                return {"found": kwargs["item_id"] != bulk["skip"]}
            if operation == "portal_collection_create":
                return {"id": "00000000-0000-0000-0000-000000000002"}
            if operation == "portal_collection_dissolve":
                bulk["dissolved"] = True
                return {"found": True}
            if operation == "portal_tags":
                return {"tags": [{"name": "garden", "item_count": 1}], "more": False}
            if operation == "portal_item":
                if kwargs.get("item_id") == series_id and series_state["active"]:
                    return {
                        "found": True,
                        **item,
                        "id": series_id,
                        "name": series_state["pages"][0]["name"],
                        "is_series": True,
                        "has_text": any(
                            page["kind"] == "text" for page in series_state["pages"]
                        ),
                        "has_media": any(
                            page["kind"] == "file" for page in series_state["pages"]
                        ),
                        "archived": True,
                        "content": "",
                        "content_truncated": False,
                        "metadata_more": False,
                        "tags": ["meta_series"],
                    }
                return {
                    "found": True,
                    **(
                        text_item
                        if kwargs.get("item_id") == text_item["id"]
                        else second if kwargs.get("item_id") == second["id"] else item
                    ),
                    "archived": True,
                    "content": "",
                    "content_truncated": False,
                    "metadata_more": False,
                }
            if operation == "series_create":
                series_state.update(
                    active=True,
                    complete=False,
                    pages=[{"id": item["id"], "name": item["name"], "kind": "file"}],
                )
                return {"found": True, "series_id": series_id}
            if operation == "series_get":
                return {
                    "found": series_state["active"],
                    "complete": series_state["complete"],
                    "pages": list(series_state["pages"]),
                }
            if operation == "series_list":
                return {
                    "items": (
                        [
                            {
                                "id": series_id,
                                "name": series_state["pages"][0]["name"],
                                "cover_name": series_state["pages"][0]["name"],
                                "cover_kind": series_state["pages"][0]["kind"],
                            }
                        ]
                        if series_state["active"] and not series_state["complete"]
                        else []
                    ),
                    "more": False,
                }
            if operation == "series_add":
                selected = text_item if kwargs["item_id"] == text_item["id"] else second
                series_state["pages"].append(
                    {
                        "id": selected["id"],
                        "name": selected["name"],
                        "kind": selected["kind"],
                    }
                )
                return {"found": True}
            if operation == "series_complete":
                series_state["complete"] = kwargs["complete"]
                return {"found": True}
            if operation == "series_reorder":
                pages = {entry["id"]: entry for entry in series_state["pages"]}
                series_state["pages"] = [pages[entry] for entry in kwargs["item_ids"]]
                return {"found": True}
            if operation == "series_remove":
                series_state["pages"] = [
                    entry
                    for entry in series_state["pages"]
                    if entry["id"] != kwargs["item_id"]
                ]
                series_state["active"] = bool(series_state["pages"])
                return {"found": True, "dissolved": not series_state["active"]}
            if operation == "series_dissolve":
                series_state["active"] = False
                return {"found": True}
            if operation == "portal_text_read":
                page = kwargs.get("page")
                content = (
                    "\n\n* * *\n\n".join(text_pages)
                    if page is None
                    else text_pages[page]
                )
                offset = kwargs.get("offset", 0)
                return {
                    "found": True,
                    "title": text_item["name"],
                    "author": text_item["author"],
                    "publish_date": text_item["publish_date"],
                    "description": "",
                    "revision": text_revision["value"],
                    "pages": len(text_pages),
                    "content": content[offset : offset + 131072],
                    "next_offset": None,
                }
            if operation == "portal_text_update":
                if "text" in kwargs:
                    if kwargs.get("revision") != text_revision["value"]:
                        return {"found": True, "conflict": True}
                    page = kwargs["page"]
                    start = kwargs["edit_start"]
                    end = start + kwargs["edit_delete"]
                    text_pages[page] = (
                        text_pages[page][:start]
                        + kwargs["text"]
                        + text_pages[page][end:]
                    )
                    text_revision["value"] += 1
                if "item_title" in kwargs:
                    text_item["name"] = kwargs["item_title"]
                return {"found": True}
            if operation == "ingest_status":
                return progress
            if operation == "pending_images":
                return {
                    "items": (
                        []
                        if pending_removed
                        else [{"id": item["id"], "name": item["name"]}]
                    ),
                    "more": False,
                }
            if operation == "pending_trash":
                pending_removed = True
                assert kwargs["item_ids"] == [item["id"]]
                return {"moved": 1, "skipped": 0}
            if operation == "review_item":
                if (
                    review_deleted
                    or (
                        review_classification == "nsfw"
                        and not kwargs.get("include_nsfw")
                    )
                    or (
                        kwargs.get("item_id") is None
                        and item["id"] in kwargs.get("excluded", [])
                    )
                ):
                    return {"found": False}
                return {
                    "found": True,
                    "name": item["name"],
                    "kind": item["kind"],
                    "item_id": item["id"],
                    "classification": review_classification,
                    "preview": b"synthetic",
                    "tags": list(item["tags"]),
                    "suggestions": list(review_suggestions),
                    "safety_pending": False,
                }
            if operation == "review_confirm_all":
                review_suggestions.clear()
                return {"found": True}
            if operation == "review_trash":
                if bulk["enabled"]:
                    if kwargs["item_id"] == bulk["skip"]:
                        return {"found": False}
                    bulk["trashed"].add(kwargs["item_id"])
                    return {"found": True}
                review_deleted = True
                if capture_page_trash:
                    item_trashed = True
                trash_items.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "kind": "file",
                        "archived": True,
                    }
                )
                return {"found": True}
            if operation == "trash_list":
                return {"items": list(trash_items)}
            if operation == "trash_purge_status":
                return {"pending": 0, "failed": 0, "pending_blobs": 0}
            if operation == "trash_queue_purge":
                count = len(trash_items)
                trash_items.clear()
                return {"queued": count}
            if operation == "trash_restore":
                if restore_missing["value"]:
                    return {"found": False}
                review_deleted = False
                trash_items.clear()
                return {"found": True}
            if operation == "trash_empty":
                if trash_items:
                    trash_items.pop(0)
                    return {
                        "deleted": 1,
                        "remaining": bool(trash_items),
                        "before": "2026-01-01T00:00:00+00:00",
                    }
                return {
                    "deleted": 0,
                    "remaining": False,
                    "before": "2026-01-01T00:00:00+00:00",
                }
            if operation == "portal_blob":
                return {
                    "found": True,
                    "archived": True,
                    "kind": "file",
                    "name": item["name"],
                    "sha256": digest,
                }
            if operation == "similar":
                return {"items": [{"id": second["id"], "name": second["name"]}]}
            if operation == "review_accept_tag":
                item["pending_tags"].remove(kwargs["tag_name"])
                return {"found": True}
            if operation == "review_add_tag":
                if bulk["enabled"]:
                    if bulk["block"]:
                        await bulk_gate.wait()
                    return {"found": kwargs["item_id"] != bulk["skip"]}
                for tag in kwargs["tag_name"].split(","):
                    tag = tag.strip()
                    if tag.lower() == "nsfw":
                        review_classification = "nsfw"
                        continue
                    item["tags"].append(tag)
                    if tag in item["suggested_tags"]:
                        item["suggested_tags"].remove(tag)
                return {"found": True}
            if operation == "review_classify":
                review_classification = "nsfw" if kwargs["nsfw"] else "unknown"
                return {"found": True}
            if operation == "review_remove_tag":
                for names in (item["tags"], item["suggested_tags"]):
                    if kwargs["tag_name"] in names:
                        names.remove(kwargs["tag_name"])
                return {"found": True}
            if operation == "face_add":
                return {
                    "found": True,
                    "face_id": "00000000-0000-0000-0000-000000000002",
                }
            if operation in {"face_gallery", "face_groups"}:
                query = kwargs.get("query", "").lower()
                status = kwargs.get("status", "")
                person_id = kwargs.get("person_id")
                filtered = [
                    face.copy()
                    for face in gallery_faces
                    if query in face["person_name"].lower()
                    and (not status or face["status"] == status)
                    and (not person_id or face["person_id"] == person_id)
                ]
                if operation == "face_groups":
                    grouped = {}
                    for face in filtered:
                        group = grouped.setdefault(face["person_id"], face.copy())
                        group["group_count"] = group.get("group_count", 0) + 1
                    filtered = list(grouped.values())
                return {
                    "faces": filtered,
                    "more": False,
                }
            if operation == "face_assign":
                gallery_faces[0]["person_name"] = kwargs["person_name"]
                return {"found": True}
            if operation == "face_rename":
                gallery_faces[0]["person_name"] = kwargs["person_name"]
                return {"found": True, "conflict": False}
            if operation == "face_merge":
                target = next(
                    face
                    for face in gallery_faces
                    if face["person_id"] == kwargs["target_id"]
                )
                for face in gallery_faces:
                    if face["person_id"] == kwargs["source_id"]:
                        face["person_id"] = target["person_id"]
                        face["person_name"] = target["person_name"]
                return {"found": True}
            if operation == "face_remove":
                gallery_faces.clear()
                return {"found": True}
            raise AssertionError(f"Unexpected operation: {operation}")

        context = SimpleNamespace(
            config=Config(
                {
                    "canalave": {
                        "path": str(tmp_path),
                        "portal_enabled": True,
                        "portal_password_bypass": bypass,
                        "portal_origin": origin,
                        "portal_networks": ["127.0.0.0/8"],
                    }
                }
            ),
            request=request,
        )
        host = WebHost([upstream])
        host.register_exports("cylibrarian", ["cylibrarian.web:create_router"], context)
        await host.start()
        nginx = subprocess.Popen(
            ["nginx", "-c", str(config), "-p", str(tmp_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            async with httpx.AsyncClient(
                base_url=origin, verify=False, trust_env=False
            ) as client:
                for _ in range(50):
                    try:
                        page = await client.get("/canalave/")
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.1)
                assert page.status_code == 200
                assert (
                    await client.get(f"/canalave/item/{item['id']}")
                ).status_code == 200
                assert (await client.get("/canalave/item/not-an-id")).status_code == 404
                assert (
                    await client.post(
                        "/canalave/api/login",
                        json={} if bypass else {"password": PASSWORD},
                        headers={"Origin": origin},
                    )
                ).status_code == 204
                result = await client.post(
                    "/canalave/api/browse", json={}, headers={"Origin": origin}
                )
                assert (
                    result.status_code == 200
                    and result.json()["items"][0]["id"] == item["id"]
                )
            chromium = (
                shutil.which("google-chrome")
                or shutil.which("chromium")
                or shutil.which("chromium-browser")
            )
            if chromium:
                browser = subprocess.Popen(
                    [
                        chromium,
                        "--headless",
                        "--disable-gpu",
                        "--ignore-certificate-errors",
                        "--no-first-run",
                        "--proxy-server=direct://",
                        "--proxy-bypass-list=*",
                        "--remote-debugging-port=0",
                        f"--user-data-dir={tmp_path / 'browser-profile'}",
                        "about:blank",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    port_file = tmp_path / "browser-profile" / "DevToolsActivePort"
                    for _ in range(200):
                        if port_file.exists():
                            break
                        if browser.poll() is not None:
                            raise AssertionError(
                                "Synthetic browser exited before startup"
                            )
                        await asyncio.sleep(0.1)
                    else:
                        raise AssertionError("Synthetic browser did not start in 20s")
                    port = int(port_file.read_text().splitlines()[0])
                    async with aiohttp.ClientSession(trust_env=False) as session:
                        async with session.get(
                            f"http://127.0.0.1:{port}/json/list"
                        ) as response:
                            pages = await response.json()
                        async with session.ws_connect(
                            pages[0]["webSocketDebuggerUrl"]
                        ) as ws:
                            sequence = 0

                            async def command(method, **params):
                                nonlocal sequence
                                sequence += 1
                                ident = sequence
                                await ws.send_json(
                                    {"id": ident, "method": method, "params": params}
                                )
                                while True:
                                    reply = await ws.receive_json(timeout=10)
                                    if reply.get("id") == ident:
                                        assert "error" not in reply
                                        return reply.get("result", {})

                            async def evaluate(expression):
                                result = await command(
                                    "Runtime.evaluate",
                                    expression=expression,
                                    returnByValue=True,
                                )
                                assert "exceptionDetails" not in result
                                return result["result"].get("value")

                            await command("Page.navigate", url=origin + "/canalave/")
                            for _ in range(100):
                                if await evaluate(
                                    "document.readyState === 'complete' && "
                                    "Boolean(document.querySelector('#login-form'))"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            if not bypass:
                                await evaluate(
                                    "document.querySelector('#password').value = "
                                    + json.dumps(PASSWORD)
                                    + "; document.querySelector('#login-form').requestSubmit();"
                                )
                            for _ in range(100):
                                if await evaluate(
                                    "!document.querySelector('#app').hidden && "
                                    "document.querySelector('#results img') !== null && "
                                    "!document.querySelector('#results').textContent.includes('garden') && "
                                    "!document.querySelector('#results').textContent.includes('image / width: 20') && "
                                    "document.querySelector('#results').textContent.includes('Pending') && "
                                    "document.querySelector('#results h3') === null && "
                                    "document.querySelector('[aria-label=\"Browse pages\"]') === null && "
                                    "document.querySelector('#archive-stats').textContent.includes('12') && "
                                    "document.querySelector('#archive-stats').textContent.includes('2.0 KiB') && "
                                    "document.querySelector('#analysis-eta').textContent.includes('10s') && "
                                    "document.querySelector('#status').textContent.includes('Average local processing time this uptime: 13s') && "
                                    "document.querySelector('#status').textContent.includes('Connected desktop workers: 2') && "
                                    "document.querySelector('#progress-label').textContent.includes('0/1')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                state = await evaluate(
                                    "document.querySelector('#message').textContent"
                                )
                                raise AssertionError(
                                    f"Browser did not render archive: {state}"
                                )
                            assert await evaluate(
                                "document.querySelector('.progress-panel').closest('#ingest') !== null && "
                                "document.querySelector('.progress-panel').getClientRects().length === 0"
                            )
                            await evaluate(
                                "document.querySelector('[data-side=\"ingest\"]').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('.progress-panel').getClientRects().length > 0 && "
                                "document.querySelector('#analysis-eta').textContent.includes('10s') && "
                                "document.querySelector('#progress-label').textContent.includes('0/1')"
                            )
                            await evaluate(
                                "document.querySelector('[data-side=\"photos-browse\"]').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('.progress-panel').getClientRects().length === 0"
                            )
                            for appearance in ("light", "dark"):
                                await evaluate(
                                    "document.documentElement.dataset.appearance = "
                                    + json.dumps(appearance)
                                )
                                assert await evaluate(
                                    "(() => {"
                                    "const header = document.querySelector('.site-header');"
                                    "return getComputedStyle(header).backgroundColor === 'rgb(29, 44, 64)' && "
                                    "['sidebar-toggle', 'filter-toggle', 'search-toggle'].every(id => {"
                                    "const button = document.getElementById(id);"
                                    "const style = getComputedStyle(button);"
                                    "const b = button.getBoundingClientRect();"
                                    "const i = button.querySelector('svg').getBoundingClientRect();"
                                    "return style.color === 'rgb(255, 255, 255)' && "
                                    "style.backgroundColor === 'rgba(0, 0, 0, 0)' && "
                                    "style.borderWidth === '0px' && "
                                    "Math.abs((b.left + b.right) - (i.left + i.right)) < 1 && "
                                    "Math.abs((b.top + b.bottom) - (i.top + i.bottom)) < 1;"
                                    "});"
                                    "})()"
                                )
                            await evaluate(
                                "delete document.documentElement.dataset.appearance"
                            )
                            assert await evaluate(
                                "document.querySelector('#accent-colors').value === 'canalave'"
                            )
                            await evaluate(
                                "document.querySelector('#appearance').value = 'dark';"
                                "document.querySelector('#appearance').dispatchEvent(new Event('change'));"
                                "document.querySelector('#accent-colors').value = 'system';"
                                "document.querySelector('#accent-colors').dispatchEvent(new Event('change'))"
                            )
                            assert await evaluate(
                                "document.documentElement.dataset.accent === 'system' && "
                                "document.documentElement.dataset.appearance === 'dark' && "
                                "localStorage.getItem('canalave-accent') === 'system' && "
                                "(!CSS.supports('color', 'AccentColor') || "
                                "getComputedStyle(document.documentElement).getPropertyValue('--system-accent').trim() === 'AccentColor')"
                            )
                            await evaluate(
                                "document.querySelector('#accent-colors').value = 'canalave';"
                                "document.querySelector('#accent-colors').dispatchEvent(new Event('change'));"
                                "document.querySelector('#appearance').value = 'system';"
                                "document.querySelector('#appearance').dispatchEvent(new Event('change'))"
                            )
                            await command(
                                "Emulation.setDeviceMetricsOverride",
                                width=430,
                                height=360,
                                deviceScaleFactor=1,
                                mobile=True,
                            )
                            await evaluate(
                                "document.querySelector('#sidebar-toggle').click();"
                                "document.querySelectorAll('.sidebar-sections details')"
                                ".forEach(section => section.open = true)"
                            )
                            await asyncio.sleep(0.1)
                            assert await evaluate(
                                "(() => {"
                                "const sidebar = document.querySelector('#sidebar');"
                                "const top = sidebar.querySelector('.sidebar-sections');"
                                "const bottom = sidebar.querySelector('.sidebar-bottom');"
                                "const ingest = bottom.querySelector('[data-side=ingest]');"
                                "const settings = bottom.querySelector('[data-side=settings]');"
                                "const review = Array.from(top.querySelectorAll('summary'))"
                                ".find(item => item.textContent === 'Review');"
                                "return top.scrollHeight > 0 && "
                                "top.getBoundingClientRect().bottom <= bottom.getBoundingClientRect().top && "
                                "bottom.getBoundingClientRect().bottom <= sidebar.getBoundingClientRect().bottom && "
                                "ingest.nextElementSibling === settings && "
                                "ingest.querySelector('svg') && settings.querySelector('svg') && "
                                "Array.from(top.querySelectorAll('summary svg')).length === 3 && "
                                "top.querySelectorAll('details[open]').length === 1 && "
                                "getComputedStyle(ingest).fontWeight === getComputedStyle(review).fontWeight;"
                                "})()"
                            )
                            await evaluate(
                                "document.querySelectorAll('.sidebar-sections details')"
                                ".forEach((section, index) => section.open = index === 0);"
                                "document.querySelector('#sidebar-toggle').click()"
                            )
                            await command("Emulation.clearDeviceMetricsOverride")
                            await evaluate(
                                "document.querySelector('#sidebar-toggle').click()"
                            )
                            assert await evaluate(
                                "!document.querySelector('#nsfw-control').hidden && "
                                "document.querySelector('#nsfw').getAttribute('role') === 'switch' && "
                                "document.querySelector('[data-side=settings]').nextElementSibling === "
                                "document.querySelector('#logout') && "
                                "document.querySelector('#logout').nextElementSibling === document.querySelector('#nsfw-control') && "
                                "document.querySelector('#sidebar').contains(document.querySelector('#nsfw'))"
                            )
                            assert await evaluate(
                                "document.querySelector('#portal-menu') === null && "
                                "document.querySelector('#sidebar').contains(document.querySelector('[data-side=\"ingest\"]')) && "
                                "document.querySelector('#sidebar').contains(document.querySelector('#logout'))"
                            )
                            assert await evaluate(
                                "document.querySelector('#nsfw').getClientRects().length > 0"
                            )
                            await command(
                                "Emulation.setDeviceMetricsOverride",
                                width=375,
                                height=812,
                                deviceScaleFactor=1,
                                mobile=True,
                            )
                            assert await evaluate(
                                "document.documentElement.scrollWidth <= window.innerWidth && "
                                "document.querySelector('.switch-track').getBoundingClientRect().width > 30"
                            )
                            await command("Emulation.clearDeviceMetricsOverride")
                            await evaluate(
                                "document.querySelector('[data-panel=\"face-gallery\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#face-results .face-card') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face gallery did not render")
                            await evaluate(
                                "document.querySelector('#face-query').value='Ali'; "
                                "document.querySelector('#face-status').value='confirmed'; "
                                "document.querySelector('#face-filter').requestSubmit()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "face_groups"
                                    and args.get("query") == "Ali"
                                    and args.get("status") == "confirmed"
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face filters were not sent")
                            await evaluate(
                                "document.querySelector('#nsfw-control').click(); "
                                "document.querySelector('#sidebar-toggle').click()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "face_groups"
                                    and args.get("include_nsfw") is True
                                    and args.get("nsfw_only") is True
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("NSFW switch did not update faces")
                            await evaluate(
                                "document.querySelector('#nsfw').click(); "
                                "document.querySelector('#face-query').value=''; "
                                "document.querySelector('#face-filter').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#face-results .face-card') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face gallery did not reload")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#face-results button')).find(e => e.textContent === 'View faces').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#face-results button')).some(e => e.textContent === 'Assign person')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Grouped faces did not open")
                            await evaluate(
                                "window.prompt = () => 'Bob'; window.confirm = () => true; "
                                "Array.from(document.querySelectorAll('#face-results button')).find(e => e.textContent === 'Assign person').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#face-results strong')?.textContent === 'Bob'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face reassignment did not render")
                            assert any(
                                op == "face_assign" and args.get("person_name") == "Bob"
                                for op, args in calls
                            )
                            await evaluate(
                                "window.prompt = () => 'Carol'; "
                                "Array.from(document.querySelectorAll('#face-results button')).find(e => e.textContent === 'Name or rename person').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#face-results strong')?.textContent === 'Carol'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Person rename did not render")
                            assert any(
                                op == "face_rename"
                                and args.get("person_name") == "Carol"
                                for op, args in calls
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#face-results .face-card'))"
                                ".find(e => e.querySelector('strong').textContent === 'Second')"
                                ".querySelectorAll('button')[1].click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#face-results button')).some(e => e.textContent === 'Merge into this person')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Face merge targets did not render"
                                )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#face-results button'))"
                                ".find(e => e.textContent === 'Merge into this person').click()"
                            )
                            for _ in range(100):
                                if any(op == "face_merge" for op, _ in calls):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face merge was not submitted")
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#face-results button')).some(e => e.textContent === 'View faces')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face groups did not reload")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#face-results button')).find(e => e.textContent === 'View faces').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#face-results button')).some(e => e.textContent === 'Remove face')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Grouped faces did not reopen")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#face-results button')).find(e => e.textContent === 'Remove face').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#face-results').textContent.includes('No matching faces')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Face removal did not render")
                            assert any(op == "face_remove" for op, _ in calls)
                            await evaluate(
                                "document.querySelector('[data-panel=\"browse\"]').click()"
                            )
                            assert any(
                                op == "portal_list"
                                and args.get("contributors") == ["Serena"]
                                for op, args in calls
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#contributors label')).find(e => e.textContent.trim() === 'Mom').querySelector('input').click()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "portal_list"
                                    and args.get("contributors") == ["Serena", "Mom"]
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Multiple contributor selection was not applied"
                                )
                            await evaluate(
                                "document.querySelector('#contributors-all').click()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "portal_list"
                                    and args.get("contributors") == []
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Show everyone was not applied")
                            bulk["enabled"] = True
                            await evaluate(
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelectorAll('#results input[type=checkbox]').length === 2"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Browse selection did not load")
                            await evaluate(
                                "document.querySelector('#browse-select-all').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('#browse-count').textContent.includes('2 media items selected') && "
                                "document.querySelectorAll('#results .selected').length === 2 && "
                                "!document.querySelector('#browse-trash-selected').disabled"
                            )
                            bulk["block"] = True
                            await evaluate(
                                "document.querySelector('#browse-tag-input').value = 'cancel_me'; "
                                "document.querySelector('#browse-tag-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "review_add_tag"
                                    and args["tag_name"] == "cancel_me"
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Bulk tagging did not start")
                            await evaluate(
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#browse-count').textContent.includes('0 media items selected') && "
                                    "document.querySelectorAll('#results input[type=checkbox]').length === 2"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Selection did not clear on browse refresh"
                                )
                            bulk_gate.set()
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('Tagged 1 media item. 1 not confirmed') && "
                                    "!document.querySelector('#browse-select-all').disabled"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Interrupted bulk action did not stop"
                                )
                            assert (
                                sum(
                                    op == "review_add_tag"
                                    and args["tag_name"] == "cancel_me"
                                    for op, args in calls
                                )
                                == 1
                            )
                            bulk["block"] = False
                            await evaluate(
                                "document.querySelector('#browse-select-all').click()"
                            )
                            await evaluate(
                                "document.querySelector('#browse-tag-input').value = 'batch one, batch two'; "
                                "document.querySelector('#browse-tag-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('Tagged 2 media items')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Bulk tagging did not complete")
                            assert {
                                args["item_id"]
                                for op, args in calls
                                if op == "review_add_tag"
                                and args["tag_name"] == "batch one, batch two"
                            } == {item["id"], second["id"]}
                            assert await evaluate(
                                "document.querySelector('#browse-count').textContent.includes('2 media items selected')"
                            )
                            bulk["skip"] = second["id"]
                            await evaluate(
                                "document.querySelector('#browse-collection').value = "
                                + json.dumps(collection_id)
                                + "; "
                                "document.querySelector('#browse-collection').dispatchEvent(new Event('change')); "
                                "document.querySelector('#browse-collection-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('Added 1 media item. 1 not confirmed')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Partial collection result was not reported"
                                )
                            assert {
                                args["item_id"]
                                for op, args in calls
                                if op == "portal_collection_change"
                                and args["collection_id"] == collection_id
                            } == {item["id"], second["id"]}
                            await evaluate(
                                "window.confirm = () => false; document.querySelector('#browse-trash-selected').click()"
                            )
                            assert not bulk["trashed"]
                            await evaluate(
                                "window.confirm = () => true; document.querySelector('#browse-trash-selected').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('Moved to Trash: 1 media item. 1 not confirmed') && "
                                    "document.querySelector('#browse-count').textContent.includes('1 media item selected')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Partial Trash result was not reported"
                                )
                            assert bulk["trashed"] == {item["id"]}
                            status_calls = len(
                                [op for op, _ in calls if op == "ingest_status"]
                            )
                            progress["files_processed"] += 1
                            await evaluate(
                                "document.querySelector('#refresh-status').click()"
                            )
                            for _ in range(100):
                                if (
                                    len(
                                        [op for op, _ in calls if op == "ingest_status"]
                                    )
                                    > status_calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            await asyncio.sleep(0.2)
                            assert await evaluate(
                                "document.querySelector('#browse-count').textContent.includes('1 media item selected') && "
                                "document.querySelector('#results input[type=checkbox]').checked"
                            )
                            await evaluate(
                                "document.querySelector('#browse-clear').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('#browse-count').textContent.includes('0 media items selected') && "
                                "document.querySelector('#browse-trash-selected').disabled"
                            )
                            await evaluate(
                                "window.savedResults = document.querySelector('#results').firstChild"
                            )
                            browse_calls = sum(op == "portal_list" for op, _ in calls)
                            progress["files_processed"] += 1
                            refreshed = await command(
                                "Runtime.evaluate",
                                expression="status()",
                                awaitPromise=True,
                                returnByValue=True,
                            )
                            assert "exceptionDetails" not in refreshed
                            assert await evaluate(
                                "document.querySelector('#results').firstChild === window.savedResults"
                            )
                            assert (
                                sum(op == "portal_list" for op, _ in calls)
                                == browse_calls
                            )
                            await evaluate(
                                "document.querySelector('#collection-filter').value = "
                                + json.dumps(collection_id)
                                + "; document.querySelector('#collection-filter').dispatchEvent(new Event('change'))"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "!document.querySelector('#collection-dissolve').disabled"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Collection controls did not load")
                            await evaluate(
                                "window.confirm = () => false; document.querySelector('#collection-dissolve').click()"
                            )
                            assert not bulk["dissolved"]
                            await evaluate(
                                "window.confirm = () => true; document.querySelector('#collection-dissolve').click()"
                            )
                            for _ in range(100):
                                if bulk["dissolved"] and await evaluate(
                                    "document.querySelector('#collection-dissolve').disabled"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Collection did not dissolve")
                            assert any(
                                op == "portal_collection_dissolve"
                                and args["collection_id"] == collection_id
                                and args["confirmed"]
                                for op, args in calls
                            )
                            bulk["enabled"] = False
                            await evaluate(
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelectorAll('#results input[type=checkbox]').length === 1"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Browse did not refresh after selection"
                                )
                            await evaluate(
                                "run(async () => { throw new Error('Synthetic error'); })"
                            )
                            assert await evaluate(
                                "!document.querySelector('#message').hidden && "
                                "document.querySelector('#message').textContent === 'Synthetic error' && "
                                "getComputedStyle(document.querySelector('#message')).position === 'fixed'"
                            )
                            await evaluate(
                                "document.querySelector('[data-panel=\"pending-review\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#pending-images input') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Pending images did not load")
                            await evaluate(
                                "document.querySelector('#pending-select-all').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('#pending-count').textContent.includes('1 selected') && "
                                "!document.querySelector('#pending-trash-selected').disabled"
                            )
                            await evaluate(
                                "window.confirm = () => true; "
                                "document.querySelector('#pending-trash-selected').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('Moved 1 to Trash')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Pending Trash submission failed")
                            assert await evaluate(
                                "document.querySelector('#pending-images').textContent.includes('No pending images')"
                            )
                            await evaluate(
                                "document.querySelector('[data-panel=\"tag-page\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#tag-list').textContent.includes('garden (1)')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Ranked tag page did not load")
                            await evaluate(
                                "document.querySelector('#tag-order').value = 'alphabetical'; "
                                "document.querySelector('#tag-order').dispatchEvent(new Event('change'))"
                            )
                            for _ in range(100):
                                if any(
                                    op == "portal_tags"
                                    and args.get("sort") == "alphabetical"
                                    and args.get("offset") == 0
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Tag ordering was not requested")
                            await evaluate(
                                "document.querySelector('[data-panel=\"browse\"]').click()"
                            )
                            pagination["enabled"] = True
                            pagination["total"] = 300
                            calls.clear()
                            await evaluate(
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "timelineTotal === 300 && timelineEnd >= 30"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Infinite-scroll fixture did not load"
                                )
                            await evaluate(
                                "window.scrollTo(0, document.documentElement.scrollHeight)"
                            )
                            for _ in range(100):
                                if any(
                                    op == "portal_list" and args.get("offset", 0) > 0
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Infinite scroll did not load more media"
                                )
                            assert await evaluate(
                                "document.querySelector('[aria-label=\"Browse pages\"]') === null"
                            )
                            await evaluate(
                                "moveDateRail({clientY: document.querySelector('#date-rail').getBoundingClientRect().bottom - 2})"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "timelineStart >= 210 && !moreLoading"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Timeline jump did not load earlier media"
                                )
                            await asyncio.sleep(0.2)
                            await evaluate("window.scrollTo(0, 0)")
                            for _ in range(100):
                                if await evaluate(
                                    "timelineStart <= 210 && !moreLoading"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Scrolling upward did not load earlier media"
                                )
                            pagination["enabled"] = False
                            await evaluate(
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            calls.clear()
                            await evaluate(
                                "document.querySelector('#collection-name').value = 'Favorites'; "
                                "document.querySelector('#collection-create').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#collection-name').value === ''"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Collection creation did not finish"
                                )
                            assert (
                                sum(op == "portal_collection_create" for op, _ in calls)
                                == 1
                            )
                            await evaluate(
                                "document.querySelector('#results button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#detail img') !== null && "
                                    "document.querySelector('#detail').textContent.includes('garden') && "
                                    "document.querySelector('#detail').textContent.includes('image / width: 20')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Original image was not displayed automatically"
                                )
                            assert await evaluate(
                                "document.querySelector('#detail a[target=\"_blank\"]') !== null && "
                                "document.querySelector('#detail .similar-results') !== null && "
                                "document.querySelector('#message').hidden"
                            ), await evaluate(
                                "document.querySelector('#message').textContent"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#detail .similar-results .grid img') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Similar image grid was not displayed"
                                )
                            assert await evaluate(
                                "location.pathname.endsWith('/item/' + "
                                + json.dumps(item["id"])
                                + ") && "
                                "document.querySelector('#browse').hidden && "
                                "document.querySelector('#detail').textContent.includes('garden (3)') && "
                                "!document.querySelector('#detail').textContent.includes('estimate') && "
                                "!document.querySelector('#detail').textContent.includes('score unavailable') && "
                                "document.querySelector('[aria-label=\"Remove NSFW classification\"]') !== null && "
                                "document.querySelector('.tag.nsfw') !== null && "
                                "getComputedStyle(document.querySelector('.tag.nsfw > span')).backgroundColor === 'rgb(118, 47, 56)' && "
                                "getComputedStyle(document.querySelector('.tag > span')).paddingLeft === '8px' && "
                                "document.querySelector('[aria-label=\"Accept garden\"]') !== null && "
                                "document.querySelector('#detail').textContent.includes('orchid')"
                            )
                            await evaluate(
                                "window.copyWrites = []; "
                                "Object.defineProperty(navigator, 'clipboard', {configurable: true, "
                                "value: {write: async items => { copyWrites.push(items[0].types); "
                                "if (copyWrites.length === 1) throw Error('unsupported type'); }}}); "
                                "Array.from(document.querySelectorAll('.viewer-actions button'))"
                                ".find(button => button.textContent === 'Copy').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "copyWrites.length === 2 && copyWrites[1].includes('image/png')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Image copy did not fall back to PNG"
                                )
                            assert await evaluate(
                                "document.querySelector('#detail .tag-section').open && "
                                "document.querySelector('#detail .tag-section').contains(document.querySelector('[aria-label=\"New tag\"]')) && "
                                "!document.querySelector('#detail .tag-section').contains(document.querySelector('.metadata')) && "
                                "!document.querySelector('#detail .viewer-details details').open && "
                                "document.querySelector('#detail .viewer-details details summary').textContent === 'Metadata' && "
                                "document.querySelector('#detail .viewer-details details').textContent.includes('sample.png') && "
                                "document.querySelector('#detail .viewer-details details').textContent.includes('Date: 2024-03-04') && "
                                "document.querySelector('#detail .viewer-details details').contains(document.querySelector('.metadata')) && "
                                "document.querySelector('#detail h3') === null"
                            )
                            await evaluate(
                                "document.querySelector('#detail .tag-section summary').click()"
                            )
                            assert await evaluate(
                                "!document.querySelector('#detail .tag-section').open"
                            )
                            await evaluate(
                                "document.querySelector('#detail .tag-section summary').click()"
                            )
                            await evaluate(
                                "document.querySelector('[aria-label=\"Accept garden\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('[aria-label=\"Accept garden\"]') === null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Pending tag was not accepted")
                            await evaluate(
                                "document.querySelector('[aria-label=\"Reject lily\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('[aria-label=\"Reject lily\"]') === null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Low-confidence suggestion was not rejected"
                                )
                            assert any(
                                op == "review_remove_tag" and args["tag_name"] == "lily"
                                for op, args in calls
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent.startsWith('✓ orchid')).click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('[aria-label=\"Remove orchid\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Suggested tag was not added")
                            await evaluate(
                                "document.querySelector('[aria-label=\"Remove orchid\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('[aria-label=\"Remove orchid\"]') === null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Tag was not removed")
                            await evaluate(
                                "document.querySelector('[aria-label=\"New tag\"]').value = 'custom, extra'; "
                                "document.querySelector('#detail form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('[aria-label=\"Remove custom\"]') !== null && "
                                    "document.querySelector('[aria-label=\"Remove extra\"]') !== null && "
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Add face')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Custom tag was not added")
                            await evaluate(
                                "window.prompt = () => ''; "
                                "document.querySelector('#detail .viewer-details').showModal(); "
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Add face').click(); "
                                "document.querySelector('.face-image').scrollIntoView()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.face-image img').naturalWidth > 0"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Face selection image did not load"
                                )
                            rect = await evaluate(
                                "(() => { const r = document.querySelector('.face-image img').getBoundingClientRect(); "
                                "return {x:r.x,y:r.y,w:r.width,h:r.height}; })()"
                            )
                            x, y = (
                                rect["x"] + rect["w"] * 0.2,
                                rect["y"] + rect["h"] * 0.2,
                            )
                            await command(
                                "Input.dispatchMouseEvent",
                                type="mousePressed",
                                x=x,
                                y=y,
                                button="left",
                                clickCount=1,
                            )
                            await command(
                                "Input.dispatchMouseEvent",
                                type="mouseMoved",
                                x=x + rect["w"] * 0.4,
                                y=y + rect["h"] * 0.4,
                                button="left",
                            )
                            await command(
                                "Input.dispatchMouseEvent",
                                type="mouseReleased",
                                x=x + rect["w"] * 0.4,
                                y=y + rect["h"] * 0.4,
                                button="left",
                                clickCount=1,
                            )
                            for _ in range(100):
                                if any(op == "face_add" for op, _ in calls):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Drawn face was not submitted")
                            box = next(
                                args["box"] for op, args in calls if op == "face_add"
                            )
                            assert box == pytest.approx([0.2, 0.2, 0.4, 0.4], abs=0.02)
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail .tag button')).find(b => b.textContent.includes('garden (')).click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#tag-filter').textContent.includes('garden')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Exact tag browse did not activate"
                                )
                            assert any(
                                op == "portal_list"
                                and args.get("tag") == "garden"
                                and args.get("exclude_item") == item["id"]
                                for op, args in calls
                            )
                            await evaluate(
                                "document.querySelector('[data-side=\"reviews\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review img') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Review preview was not displayed automatically"
                                )
                            await evaluate(
                                "document.querySelector('#nsfw').checked = true; "
                                "document.querySelector('#review [aria-label=\"Add NSFW classification\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review .tag.nsfw [aria-label=\"Remove NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("NSFW pseudo-tag was not added")
                            assert any(
                                op == "review_classify"
                                and args["nsfw"] is True
                                and args["include_nsfw"] is True
                                for op, args in calls
                            )
                            await evaluate(
                                "document.querySelector('#review [aria-label=\"Remove NSFW classification\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Add NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("NSFW pseudo-tag was not removed")
                            assert any(
                                op == "review_classify"
                                and args["nsfw"] is False
                                and args["include_nsfw"] is True
                                for op, args in calls
                            )
                            await evaluate(
                                "window.prompt = () => 'nsfw'; "
                                "Array.from(document.querySelectorAll('#review button')).find(b => b.textContent === 'Add tag').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Remove NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Adding the NSFW tag did not update review"
                                )
                            await evaluate(
                                "document.querySelector('#review [aria-label=\"Remove NSFW classification\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Add NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("NSFW pseudo-tag was not removed")
                            await evaluate(
                                "document.querySelector('#nsfw').checked = false; "
                                "document.querySelector('#review [aria-label=\"Add NSFW classification\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review').textContent.includes('No more items') && "
                                    "document.querySelector('#message').textContent.includes('hidden in this view')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "NSFW item stayed visible in SFW review: "
                                    + str(
                                        await evaluate(
                                            "({review: document.querySelector('#review').textContent, "
                                            "message: document.querySelector('#message').textContent})"
                                        )
                                    )
                                )
                            review_classification = "unknown"
                            await evaluate(
                                "reviewSeen = []; document.querySelector('#load-review').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Add NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Review did not resume")
                            await evaluate(
                                "window.prompt = () => 'nsfw'; "
                                "Array.from(document.querySelectorAll('#review button')).find(b => b.textContent === 'Add tag').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review').textContent.includes('No more items') && "
                                    "document.querySelector('#message').textContent.includes('no longer visible in this view')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "NSFW tag did not leave SFW review"
                                )
                            review_classification = "unknown"
                            await evaluate(
                                "reviewSeen = []; document.querySelector('#load-review').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Add NSFW classification\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Review did not resume")
                            assert await evaluate(
                                "Array.from(document.querySelectorAll('#review button')).some(b => b.textContent === 'Reject displayed suggestions and next')"
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#review button')).find(b => b.textContent === 'Confirm all tags').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#review button')).some(b => b.textContent === 'Mark review complete')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Confirm all did not update review controls"
                                )
                            assert await evaluate(
                                "!document.querySelector('#review').textContent.includes('Reject displayed')"
                            )
                            await evaluate(
                                "document.querySelector('#review [aria-label=\"Remove custom\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#review [aria-label=\"Remove custom\"]') === null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Review tag was not removed")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#review button')).find(b => b.textContent === 'Move to trash').click()"
                            )
                            for _ in range(100):
                                if any(op == "review_trash" for op, _ in calls):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Move to trash was not requested")
                            await evaluate(
                                "document.querySelector('[data-panel=\"trash\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#trash-items button')).some(b => b.textContent === 'Restore')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Trashed image was not listed")
                            assert await evaluate(
                                "document.querySelector('#trash-items img').src.includes('trash=true')"
                            )
                            restore_missing["value"] = True
                            await evaluate(
                                "document.querySelector('#trash-items button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#message').textContent.includes('could not be restored')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "A failed restore was not reported"
                                )
                            restore_missing["value"] = False
                            await evaluate(
                                "document.querySelector('#trash-items button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#trash-items').textContent.includes('Trash is empty.')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Image restore did not refresh trash"
                                )
                            await evaluate(
                                "document.querySelector('#load-review').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#review button')).some(b => b.textContent === 'Move to trash')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Restored image was not reviewable"
                                )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#review button')).find(b => b.textContent === 'Move to trash').click()"
                            )
                            for _ in range(100):
                                if trash_items:
                                    break
                                await asyncio.sleep(0.1)
                            await evaluate(
                                "window.confirm = () => false; document.querySelector('#empty-trash').click()"
                            )
                            assert not any(op == "trash_queue_purge" for op, _ in calls)
                            trash_items.append({"id": "second", "name": "another.png"})
                            await evaluate(
                                "window.confirm = () => true; document.querySelector('#empty-trash').click()"
                            )
                            for _ in range(100):
                                if any(op == "trash_queue_purge" for op, _ in calls):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Confirmed empty trash was not requested"
                                )
                            empty_calls = [
                                args for op, args in calls if op == "trash_queue_purge"
                            ]
                            assert len(empty_calls) == 1
                            assert empty_calls[0]["confirmed"] is True
                            progress["jobs"] = {"processing": 1}
                            progress["recent_jobs"] = [
                                {"status": "processing", "processed": 3}
                            ]
                            await evaluate(
                                "document.querySelector('#refresh-status').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "!document.querySelector('#progress').hasAttribute('value') && "
                                    "document.querySelector('#progress-label').textContent.includes('3 files imported')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Unknown import total was not shown as indeterminate"
                                )
                            pending_inbox.append(
                                {
                                    "id": collection_id,
                                    "name": "takeout.tgz",
                                    "size_bytes": 123,
                                }
                            )
                            await evaluate(
                                "document.querySelector('[data-side=\"ingest\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#inbox-pending input') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Inbox approval form was not shown"
                                )
                            assert await evaluate(
                                "document.querySelector('#inbox-pending input').value === 'Serena'"
                            )
                            await evaluate(
                                "document.querySelector('#inbox-pending input').value = 'Mom'; document.querySelector('#inbox-pending form').requestSubmit()"
                            )
                            for _ in range(100):
                                if any(
                                    op == "inbox_approve"
                                    and args.get("contributor") == "Mom"
                                    for op, args in calls
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Inbox approval did not submit the contributor"
                                )
                            if shutil.which("ffmpeg"):
                                video = tmp_path / "sample.mkv"
                                subprocess.run(
                                    [
                                        "ffmpeg",
                                        "-nostdin",
                                        "-v",
                                        "error",
                                        "-f",
                                        "lavfi",
                                        "-i",
                                        "color=c=blue:s=64x64:d=0.2",
                                        "-c:v",
                                        "mpeg4",
                                        "-threads",
                                        "1",
                                        str(video),
                                    ],
                                    check=True,
                                )
                                video_bytes = video.read_bytes()
                                digest = hashlib.sha256(video_bytes).hexdigest()
                                video_blob = tmp_path / "blobs" / digest[:2] / digest
                                video_blob.parent.mkdir(parents=True, exist_ok=True)
                                video_blob.write_bytes(video_bytes)
                                item["name"] = "sample.mkv"
                                await evaluate(
                                    "document.querySelector('[data-panel=\"browse\"]').click(); "
                                    "document.querySelector('#search-form').requestSubmit()"
                                )
                                for _ in range(100):
                                    if await evaluate(
                                        "document.querySelector('#results .video-thumbnail img')?.naturalWidth > 0"
                                    ):
                                        break
                                    await asyncio.sleep(0.1)
                                else:
                                    raise AssertionError("Video thumbnail did not load")
                                assert await evaluate(
                                    "document.querySelector('#results .play-icon').getAttribute('aria-hidden') === 'true' && "
                                    "getComputedStyle(document.querySelector('#results .play-icon')).position === 'absolute'"
                                )
                                await evaluate(
                                    "document.querySelector('#results .video-thumbnail').click()"
                                )
                                for _ in range(100):
                                    if await evaluate(
                                        "document.querySelector('#detail video')?.getAttribute('src').includes('playback=true')"
                                    ):
                                        break
                                    await asyncio.sleep(0.1)
                                else:
                                    raise AssertionError(
                                        "Video player did not request compatible playback"
                                    )
                                review_deleted = False
                                await evaluate(
                                    "reviewSeen = []; "
                                    "document.querySelector('[data-panel=\"reviews\"]').click(); "
                                    "document.querySelector('#load-review').click()"
                                )
                                for _ in range(100):
                                    if await evaluate(
                                        "document.querySelector('#review video')?.getAttribute('src').includes('playback=true')"
                                    ):
                                        break
                                    await asyncio.sleep(0.1)
                                else:
                                    raise AssertionError(
                                        "Review did not request video playback"
                                    )
                            item["name"] = "sample.png"
                            await evaluate(
                                "document.querySelector('[data-panel=\"browse\"]').click(); "
                                "document.querySelector('#search-form').requestSubmit()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#results button') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Browse image did not reload")
                            await evaluate(
                                "document.querySelector('#results button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#detail img') !== null && "
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Move to trash')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Individual image page lacks Trash action"
                                )
                            calls.clear()
                            capture_page_trash = True
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Move to trash').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#browse').hidden === false && document.querySelector('#results').textContent.includes('No items found.')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Image page did not move item to Trash"
                                )
                            assert any(op == "review_trash" for op, _ in calls)
                            await evaluate(
                                "document.querySelector('#mode-text').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.text-row')?.textContent.includes('Synthetic story')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text list did not load")
                            assert await evaluate(
                                "Array.from(document.querySelectorAll('nav[aria-label=\"Portal sections\"] button')).filter(b => !b.hidden).map(b => b.dataset.panel).join(',') === 'browse,trash'"
                            )
                            await evaluate(
                                "document.querySelector('.text-row button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Page 1')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text page options did not load")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Read whole text').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent.includes('Second synthetic page.')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Aggregate reader did not load")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Back to text').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Page 1')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text page did not reopen")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Page 1').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent === 'First synthetic page.'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text reader did not load")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Toggle light/dark').click()"
                            )
                            assert await evaluate(
                                "document.querySelector('.reader').classList.contains('reader-light')"
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Edit page').click()"
                            )
                            await evaluate(
                                "document.querySelector('.reader-editor').value = 'Corrected synthetic page.'; Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Save page').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent === 'Corrected synthetic page.'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text edit did not save")
                            assert text_pages[0] == "Corrected synthetic page."
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Edit page').click()"
                            )
                            await evaluate(
                                "document.querySelector('.reader-editor').value = '😀 Corrected synthetic page.'; Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Save page').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent === '😀 Corrected synthetic page.'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Unicode insertion did not save")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Edit page').click()"
                            )
                            await evaluate(
                                "document.querySelector('.reader-editor').value = '😀 Updated synthetic page.'; Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Save page').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent === '😀 Updated synthetic page.'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Unicode-offset edit did not save")
                            assert text_pages[0] == "😀 Updated synthetic page."
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Next page').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.reader-body')?.textContent === 'Second synthetic page.'"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Next page did not load")
                            item_trashed = False
                            pagination["enabled"] = False
                            await evaluate(
                                "document.querySelector('#mode-media').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('#results button') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Media browse did not reload")
                            await evaluate(
                                "document.querySelector('#results button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Create series')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Series creation control did not load"
                                )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Create series').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 1 of 1')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("New series did not load")
                            assert await evaluate(
                                "document.querySelector('[aria-label=\"Remove meta_series\"]') === null"
                            )
                            await evaluate(
                                "document.querySelector('[data-side=\"photos-browse\"]').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-badge') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series badge was not displayed")
                            await evaluate("openItem(" + json.dumps(second["id"]) + ")")
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Add to series')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Series picker control did not load"
                                )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Add to series').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('dialog[open] .grid button') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series picker did not load")
                            await evaluate(
                                "document.querySelector('dialog[open] .grid button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 1 of 2')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Page was not added to series")
                            await command(
                                "Emulation.setDeviceMetricsOverride",
                                width=375,
                                height=812,
                                deviceScaleFactor=1,
                                mobile=True,
                            )
                            await evaluate("""(() => {
                                const image = document.querySelector('.face-image img');
                                const start = new Touch({identifier: 1, target: image, clientX: 250, clientY: 100});
                                const end = new Touch({identifier: 1, target: image, clientX: 80, clientY: 102});
                                image.dispatchEvent(new TouchEvent('touchstart', {touches: [start]}));
                                image.dispatchEvent(new TouchEvent('touchend', {changedTouches: [end]}));
                            })()""")
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 2 of 2')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Mobile swipe did not advance the series"
                                )
                            assert await evaluate(
                                "document.querySelector('.face-image img').src.includes("
                                + json.dumps(second["id"])
                                + ")"
                            )
                            await command("Emulation.clearDeviceMetricsOverride")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Mark complete').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Edit series')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Completed series did not hide editing"
                                )
                            assert await evaluate(
                                "!Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Remove page')"
                            )
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Edit series').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Move earlier')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series editing did not reopen")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Move earlier').click()"
                            )
                            for _ in range(100):
                                if series_state["pages"][0]["id"] == second["id"]:
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series order did not change")
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 1 of 2')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Remove page').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 1 of 1')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series page was not removed")
                            await evaluate(
                                "openItem(" + json.dumps(text_item["id"]) + ")"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "Array.from(document.querySelectorAll('#detail button')).some(b => b.textContent === 'Add to series')"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Text series picker did not load")
                            await evaluate(
                                "Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Add to series').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('dialog[open] .grid button') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Mixed series picker did not load")
                            await evaluate(
                                "document.querySelector('dialog[open] .grid button').click()"
                            )
                            for _ in range(100):
                                if await evaluate(
                                    "document.querySelector('.series-controls')?.textContent.includes('Page 1 of 2') && document.querySelector('[aria-label=\"Reading options\"]') !== null"
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(
                                    "Mixed series text options did not load"
                                )
                            assert series_state["pages"][1]["kind"] == "text"
                            await evaluate(
                                "window.confirm = () => true; Array.from(document.querySelectorAll('#detail button')).find(b => b.textContent === 'Dissolve series').click()"
                            )
                            for _ in range(100):
                                if not series_state["active"]:
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError("Series did not dissolve")
                finally:
                    browser.terminate()
                    try:
                        await asyncio.to_thread(browser.wait, 10)
                    except subprocess.TimeoutExpired:
                        browser.kill()
                        await asyncio.to_thread(browser.wait, 10)
        finally:
            nginx.terminate()
            await asyncio.to_thread(nginx.wait, 10)
            await host.close()

    asyncio.run(run())

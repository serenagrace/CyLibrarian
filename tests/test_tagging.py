import asyncio
import base64
import io
import json
import shutil
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from aiohttp import web
from host_support import cynthia_host
from PIL import Image
from test_canalave import daemon, interaction

from cylibrarian.cog import LibrarianCog
from cylibrarian.tagger import (
    AnalysisUnavailable,
    EnsembleTagger,
    LocalRuntime,
    Tagger,
    image_preview,
    parse_response,
    read_image_capture_date,
)
from cylibrarian.vision import VisualAnalyzer


def test_raw_image_preview_and_capture_date(monkeypatch, tmp_path):
    import rawpy

    class Raw:
        sizes = SimpleNamespace(raw_width=16, raw_height=12)
        other = SimpleNamespace(
            timestamp=datetime.fromtimestamp(
                datetime(2002, 12, 2, 1, 0, tzinfo=timezone.utc).timestamp()
            )
        )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def postprocess(self, **kwargs):
            assert kwargs["half_size"] is True
            return np.zeros((6, 8, 3), dtype=np.uint8)

    monkeypatch.setattr(rawpy, "imread", lambda file: Raw())
    path = tmp_path / "photo.crw"
    path.write_bytes(b"synthetic raw")
    details, preview = image_preview(path, path.name)
    assert details["capture_date"] == "2002-12-02"
    with Image.open(io.BytesIO(base64.b64decode(preview))) as image:
        assert image.size == (8, 6)
    with path.open("rb") as file:
        assert read_image_capture_date(file, path.name) == "2002-12-02"


def test_svg_preview_does_not_fetch_external_resources(monkeypatch, tmp_path):
    import cairosvg.parser

    def forbidden(*args, **kwargs):
        raise AssertionError("SVG must not fetch external resources")

    monkeypatch.setattr(cairosvg.parser, "fetch", forbidden)
    path = tmp_path / "graphic.svg"
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        '<rect width="10" height="10" fill="blue"/>'
        '<image href="file:///not-allowed" width="5" height="5"/></svg>'
    )
    details, preview = image_preview(path, path.name)
    assert details["format"] == "SVG"
    assert (details["width"], details["height"]) == (10, 10)
    with Image.open(io.BytesIO(base64.b64decode(preview))) as image:
        assert image.size == (1024, 1024)


def test_response_validation_and_confidence():
    result = parse_response(
        '{"safety":"uncertain","tags":['
        '{"name":" Blue Sky ","confidence":"medium"},'
        '{"name":"blue sky","confidence":"high"},'
        '{"name":"bad!","confidence":"high"}]}'
    )
    assert result == {
        "safety": "uncertain",
        "tags": [{"name": "blue_sky", "confidence": "high"}],
    }
    filtered = parse_response(
        '{"safety":"safe","tags":['
        '{"name":"Contact Sheet","confidence":"high"},'
        '{"name":"contact-sheet","confidence":"medium"},'
        '{"name":"portrait","confidence":"high"}]}'
    )
    assert filtered["tags"] == [{"name": "portrait", "confidence": "high"}]
    with pytest.raises(AnalysisUnavailable):
        parse_response('{"safety":"safe","tags":[{"name":"x","confidence":"99%"}]}')
    scored = parse_response(
        '{"safety":"safe","tags":[{"name":"#Blue Sky","confidence":"medium","score":0.73},'
        '{"name":"unknown","confidence":"medium","score":2}]}'
    )
    assert scored["tags"] == [
        {"name": "blue_sky", "confidence": "medium"},
        {"name": "unknown", "confidence": "medium"},
    ]


def test_whitespace_tags_preserve_word_boundaries():
    from cylibrarian.tagger import tag_whitespace_key

    assert tag_whitespace_key("race_car") == tag_whitespace_key("racecar")
    assert tag_whitespace_key("water_fall") == tag_whitespace_key("waterfall")
    assert tag_whitespace_key("grade_d") != tag_whitespace_key("graded")
    assert tag_whitespace_key("level_3_1") != tag_whitespace_key("level_31")
    assert tag_whitespace_key("blue-sky") != tag_whitespace_key("blue_sky")


def test_tag_variants_aliases_blocks_and_review_conflicts(daemon, tmp_path):
    from cynthia.utils.ipc import Client, Server

    async def run():
        await daemon.initialize()
        try:
            items = []
            for name in ("first", "second", "third"):
                item = await daemon.submit("text", name, name, False, {})
                await daemon.store.process_next()
                items.append(item["item_id"])
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO tags (name)
                       SELECT unnest(%s::text[])""",
                    (
                        [
                            "race_car",
                            "waterfall",
                            "graded",
                            "blue_bird",
                            "bluebird",
                            "rain",
                        ],
                    ),
                )
                await conn.execute(
                    "INSERT INTO tag_blocks (whitespace_key) VALUES ('blockedtag')"
                )
                await conn.execute(
                    "INSERT INTO tag_aliases (alias,target) VALUES ('rain_drops','rain')"
                )
            result = await daemon.review_add_tag(
                items[0], "racecar, water_fall, grade_d, rain_drops, blocked_tag"
            )
            assert result == {
                "found": True,
                "blocked": ["blocked_tag"],
                "applied_tags": ["grade_d", "race_car", "rain", "waterfall"],
                "marked_nsfw": False,
            }
            detail = await daemon.store.portal_item(items[0])
            assert set(detail["tags"]) == {"race_car", "waterfall", "grade_d", "rain"}
            await daemon.store.review_remove_tag(items[0], "water_fall")
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(conn, items[0], ["water_fall"], "scraper")
            assert "waterfall" not in (await daemon.store.portal_item(items[0]))["tags"]

            result = await daemon.review_add_tag(items[1], "blue__bird")
            assert result == {
                "found": True,
                "ambiguous": ["blue__bird"],
                "applied_tags": [],
                "marked_nsfw": False,
            }
            review = await daemon.store.review_item(item_id=items[1])
            assert review["tag_conflicts"][0]["candidates"] == ["blue_bird", "bluebird"]
            conflict_id = review["tag_conflicts"][0]["id"]
            endpoint = str(tmp_path / "tag-conflict.sock")
            server = Server(endpoint, daemon.operations)
            client = Client({"LibrarianDaemon": endpoint})
            await server.start()
            try:
                assert await client.request(
                    "LibrarianDaemon",
                    "resolve_tag_conflict",
                    item_id=items[1],
                    conflict_id=conflict_id,
                    candidate_name="blue_bird",
                    include_nsfw=False,
                ) == {"found": True}
            finally:
                await server.close()
            assert (await daemon.store.review_item(item_id=items[1]))[
                "tag_conflicts"
            ] == []
            await daemon.review_add_tag(items[2], "blue__bird")
            assert (await daemon.store.portal_item(items[2]))["tags"] == ["blue_bird"]
            await daemon.review_add_tag(items[2], "bluebird")
            assert (await daemon.store.portal_item(items[2]))["tags"] == [
                "blue_bird",
                "bluebird",
            ]
            await daemon.review_add_tag(items[2], "rain__drops")
            assert "rain" in (await daemon.store.portal_item(items[2]))["tags"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_concurrent_new_whitespace_variants_choose_one_tag(daemon):
    async def run():
        await daemon.initialize()
        try:
            first = await daemon.submit("text", "first", "first", False, {})
            second = await daemon.submit("text", "second", "second", False, {})
            await asyncio.gather(
                daemon.review_add_tag(first["item_id"], "fuzzy_racecar"),
                daemon.review_add_tag(second["item_id"], "fuzzyracecar"),
            )
            async with await daemon.store.connect() as conn:
                cur = await conn.execute("""SELECT name FROM tags
                       WHERE replace(name,'_','')='fuzzyracecar'""")
                assert len(await cur.fetchall()) == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_analysis_uses_canonical_name_for_review_and_rejection(daemon):
    async def run():
        await daemon.initialize()
        try:
            original = await daemon.submit("text", "seed", "seed", False, {})
            await daemon.store.process_next()
            await daemon.review_add_tag(original["item_id"], "race_car")
            item = await daemon.submit("text", "test", "test", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test",
                        {
                            "safety": "safe",
                            "tags": [{"name": "racecar", "confidence": "medium"}],
                        },
                    )
                )
            )
            await daemon.store.analyze_next(tagger, item_id=item["item_id"])
            review = await daemon.store.review_item(item_id=item["item_id"])
            assert [entry["suggestion"] for entry in review["suggestions"]] == [
                "race_car"
            ]
            await daemon.store.review_remove_tag(item["item_id"], "racecar")
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='queued' WHERE item_id=%s",
                    (item["item_id"],),
                )
            await daemon.store.analyze_next(tagger, item_id=item["item_id"])
            review = await daemon.store.review_item(item_id=item["item_id"])
            assert "race_car" not in review["tags"]
            assert review["suggestions"] == []
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_tag_migration_preserves_data_and_rolls_back(daemon):
    import uuid

    from cylibrarian.tag_migration import (
        _snapshot,
        apply_tag_migration,
        rollback_tag_migration,
    )

    async def run():
        await daemon.initialize()
        try:
            item_id = uuid.uuid4()
            image_id = uuid.uuid4()
            names = [
                "racecar",
                "race_car",
                "badtag",
                "bad_tag",
                "trash_tag",
                "trashtag",
            ]
            groups = [
                {
                    "key": "racecar",
                    "action": "merge",
                    "target": "race_car",
                    "variants": ["racecar", "race_car"],
                },
                {
                    "key": "badtag",
                    "action": "block",
                    "target": None,
                    "variants": ["badtag", "bad_tag"],
                },
                {
                    "key": "trashtag",
                    "action": "trash_and_block",
                    "target": None,
                    "variants": ["trash_tag", "trashtag"],
                },
            ]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,classification) VALUES
                       (%s,'text','note','unknown'),(%s,'file','photo.jpg','unknown')""",
                    (item_id, image_id),
                )
                await conn.execute(
                    "INSERT INTO tags (name) SELECT unnest(%s::text[])", (names,)
                )
                await conn.execute(
                    """INSERT INTO item_tags (item_id,tag_id,source,confidence)
                       SELECT %s,id,'model',CASE WHEN name='race_car' THEN 0.3 ELSE 0.8 END
                       FROM tags WHERE name IN ('racecar','race_car','bad_tag')
                       UNION ALL
                       SELECT %s,id,'scraper',0.6 FROM tags WHERE name='trash_tag'""",
                    (item_id, image_id),
                )
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','racecar','model','accepted'),
                              (%s,'tag','race_car','model','pending'),
                              (%s,'tag','bad_tag','model','rejected')""",
                    (item_id, item_id, item_id),
                )
                before = await _snapshot(
                    conn, names, ["badtag", "trashtag"], [image_id]
                )
            collection = (await daemon.store.portal_collection_create("Keep"))["id"]
            await daemon.store.portal_collection_change(collection, str(image_id), True)
            with pytest.raises(ValueError, match="Dissolve collections"):
                async with await daemon.store.connect() as conn:
                    await apply_tag_migration(conn, groups)
            await daemon.store.portal_collection_dissolve(collection, True)
            async with await daemon.store.connect() as conn:
                result = await apply_tag_migration(conn, groups)
                assert result["trashed"] == 1
                assert (await apply_tag_migration(conn, groups))["already_applied"]
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    """SELECT t.name,it.source,it.confidence FROM item_tags it
                       JOIN tags t ON t.id=it.tag_id WHERE it.item_id=%s""",
                    (item_id,),
                )
                rows = await cur.fetchall()
                assert len(rows) == 1
                assert rows[0]["name"] == "race_car"
                assert rows[0]["source"] == "model"
                assert rows[0]["confidence"] == pytest.approx(0.8)
                cur = await conn.execute(
                    "SELECT suggestion,status FROM review_queue WHERE item_id=%s",
                    (item_id,),
                )
                assert await cur.fetchall() == [
                    {"suggestion": "race_car", "status": "accepted"}
                ]
                cur = await conn.execute(
                    "SELECT trashed_at FROM items WHERE id=%s", (image_id,)
                )
                assert (await cur.fetchone())["trashed_at"] is not None
                assert await rollback_tag_migration(conn, result["id"]) == {
                    "already_rolled_back": False
                }
                assert (
                    await _snapshot(conn, names, ["badtag", "trashtag"], [image_id])
                    == before
                )
                assert (await rollback_tag_migration(conn, result["id"]))[
                    "already_rolled_back"
                ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_tag_migration_refuses_changed_inventory_and_rollback_drift(daemon):
    import uuid

    from cylibrarian.tag_migration import apply_tag_migration, rollback_tag_migration

    async def run():
        await daemon.initialize()
        try:
            item_id = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO items (id,kind,name,classification) VALUES (%s,'text','note','unknown')",
                    (item_id,),
                )
                await conn.execute(
                    "INSERT INTO tags (name) VALUES ('racecar'),('race_car')"
                )
            group = {
                "key": "racecar",
                "action": "merge",
                "target": "race_car",
                "variants": ["racecar"],
            }
            with pytest.raises(ValueError, match="inventory changed"):
                async with await daemon.store.connect() as conn:
                    await apply_tag_migration(conn, [group])
            group["variants"].append("race_car")
            async with await daemon.store.connect() as conn:
                result = await apply_tag_migration(conn, [group])
            await daemon.review_add_tag(str(item_id), "race_car")
            with pytest.raises(ValueError, match="Affected records changed"):
                async with await daemon.store.connect() as conn:
                    await rollback_tag_migration(conn, result["id"])
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_tag_migration_refuses_conflicting_review_decisions(daemon):
    import uuid

    from cylibrarian.tag_migration import apply_tag_migration

    async def run():
        await daemon.initialize()
        try:
            item_id = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO items (id,kind,name,classification) VALUES (%s,'text','note','unknown')",
                    (item_id,),
                )
                await conn.execute(
                    "INSERT INTO tags (name) VALUES ('racecar'),('race_car')"
                )
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','racecar','model','accepted'),
                              (%s,'tag','race_car','model','rejected')""",
                    (item_id, item_id),
                )
            group = {
                "key": "racecar",
                "action": "merge",
                "target": "race_car",
                "variants": ["racecar", "race_car"],
            }
            with pytest.raises(ValueError, match="Conflicting review decisions"):
                async with await daemon.store.connect() as conn:
                    await apply_tag_migration(conn, [group])
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT count(*) AS count FROM review_queue WHERE item_id=%s",
                    (item_id,),
                )
                assert (await cur.fetchone())["count"] == 2
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_duplicate_file_merge_preserves_tag_conflicts(daemon):
    import uuid

    async def run():
        await daemon.initialize()
        try:
            target, duplicate = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,size_bytes,classification,created_at)
                       VALUES (%s,'file','one.png',%s,10,'unknown',now()),
                              (%s,'file','two.png',%s,10,'unknown',now()+interval '1 second')""",
                    (target, "a" * 64, duplicate, "a" * 64),
                )
                await conn.execute(
                    """INSERT INTO tag_conflicts (item_id,incoming,source,candidates,review_needed)
                       VALUES (%s,'blue__bird','model',%s,true)""",
                    (duplicate, ["blue_bird", "bluebird"]),
                )
                assert await daemon.store._deduplicate_file(conn, duplicate) == target
                cur = await conn.execute(
                    "SELECT incoming,review_needed FROM tag_conflicts WHERE item_id=%s",
                    (target,),
                )
                assert await cur.fetchall() == [
                    {"incoming": "blue__bird", "review_needed": True}
                ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_normalized_existing_and_manual_tags(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "Example", "Example", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO tags (name) VALUES ('#Blue Sky'), ('blue_sky')"
                )
                await conn.execute(
                    """INSERT INTO item_tags (item_id,tag_id,source)
                       SELECT %s,id,'user' FROM tags WHERE name='#Blue Sky'""",
                    (item["item_id"],),
                )
                for name, status in (
                    ("#Blue Sky", "accepted"),
                    ("blue_sky", "rejected"),
                ):
                    await conn.execute(
                        """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                           VALUES (%s,'tag',%s,'user',%s)""",
                        (item["item_id"], name, status),
                    )
            await daemon.store.initialize()
            await daemon.store.initialize()
            detail = await daemon.store.portal_item(item["item_id"])
            assert detail["tags"] == ["blue_sky"]
            async with await daemon.store.connect() as conn:
                result = await conn.execute(
                    "SELECT suggestion,status FROM review_queue WHERE item_id=%s AND kind='tag'",
                    (item["item_id"],),
                )
                assert await result.fetchall() == [
                    {"suggestion": "blue_sky", "status": "accepted"}
                ]
            assert (await daemon.review_add_tag(item["item_id"], " ##New Tag "))[
                "found"
            ]
            assert (
                "new_tag" in (await daemon.store.portal_item(item["item_id"]))["tags"]
            )
            assert (await daemon.store.portal_list(tag="#NeW TaG"))["items"][0][
                "id"
            ] == item["item_id"]
            assert (await daemon.search("BLUE SKY"))["items"][0]["id"] == item[
                "item_id"
            ]
            with pytest.raises(ValueError):
                await daemon.review_add_tag(item["item_id"], "###")
            async with await daemon.store.connect() as conn:
                await conn.execute("INSERT INTO tags (name) VALUES ('#NSFW')")
                await conn.execute(
                    """INSERT INTO item_tags (item_id,tag_id,source)
                       SELECT %s,id,'user' FROM tags WHERE name='#NSFW'""",
                    (item["item_id"],),
                )
            await daemon.store.initialize()
            detail = await daemon.store.portal_item(item["item_id"], True)
            assert detail["classification"] == "nsfw"
            assert "nsfw" not in detail["tags"]
            async with await daemon.store.connect() as conn:
                result = await conn.execute(
                    "SELECT count(*) AS n FROM tags WHERE name='nsfw'"
                )
                assert (await result.fetchone())["n"] == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_dash_separator_normalization_merges_existing_tags(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "Example", "Example", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "INSERT INTO tags (name) VALUES ('blue_-_sky'), ('blue-sky')"
                )
                await conn.execute(
                    """INSERT INTO item_tags (item_id,tag_id,source)
                       SELECT %s,id,CASE name WHEN 'blue_-_sky' THEN 'user'
                             ELSE 'model' END FROM tags
                       WHERE name IN ('blue_-_sky','blue-sky')""",
                    (item["item_id"],),
                )
                await conn.execute(
                    """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                       VALUES (%s,'tag','blue_-_sky','model','rejected'),
                              (%s,'tag','blue-sky','model','accepted')""",
                    (item["item_id"], item["item_id"]),
                )
            await daemon.store.initialize()
            await daemon.store.initialize()
            assert (await daemon.store.portal_item(item["item_id"]))["tags"] == [
                "blue-sky"
            ]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT t.name,it.source FROM item_tags it JOIN tags t ON t.id=it.tag_id
                       WHERE it.item_id=%s ORDER BY it.source""",
                    (item["item_id"],),
                )
                assert await cursor.fetchall() == [
                    {"name": "blue-sky", "source": "model"},
                    {"name": "blue-sky", "source": "user"},
                ]
                cursor = await conn.execute(
                    """SELECT suggestion,status FROM review_queue WHERE item_id=%s
                       AND kind='tag' AND source='model'""",
                    (item["item_id"],),
                )
                assert await cursor.fetchall() == [
                    {"suggestion": "blue-sky", "status": "accepted"}
                ]
            assert (await daemon.review_add_tag(item["item_id"], "red - flower"))[
                "found"
            ]
            assert (
                "red-flower"
                in (await daemon.store.portal_item(item["item_id"]))["tags"]
            )
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_existing_unscored_and_high_confidence_reviews_are_cleared(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "example", "example", False, {})
            async with await daemon.store.connect() as conn:
                for tag, source, status in (
                    ("high_tag", "ollama:combined", "pending"),
                    ("medium_tag", "ollama:combined", "pending"),
                    ("visual_tag", "opencv:mobilenetv2", "pending"),
                    ("old_choice", "opencv:mobilenetv2", "accepted"),
                ):
                    await conn.execute(
                        """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                           VALUES (%s,'tag',%s,%s,%s)""",
                        (item["item_id"], tag, source, status),
                    )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'analysis','model_results',%s::jsonb,'ollama:combined')""",
                    (
                        item["item_id"],
                        json.dumps(
                            {
                                "model": {
                                    "tags": [
                                        {"name": "High Tag", "confidence": "high"},
                                        {"name": "medium_tag", "confidence": "medium"},
                                    ]
                                }
                            }
                        ),
                    ),
                )
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT suggestion,status FROM review_queue WHERE item_id=%s ORDER BY suggestion",
                    (item["item_id"],),
                )
                assert await cur.fetchall() == [
                    {"suggestion": "medium_tag", "status": "pending"},
                    {"suggestion": "old_choice", "status": "accepted"},
                ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_ocr_upscales_small_images_and_preserves_output(monkeypatch):
    source = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(source, format="PNG")
    original = source.getvalue()
    monkeypatch.setattr("cylibrarian.vision.shutil.which", lambda name: "/tesseract")

    def run(command, *, input, **kwargs):
        with Image.open(io.BytesIO(input)) as image:
            assert image.size == (400, 200)
        return SimpleNamespace(stdout=b"synthetic  text\n\nline\n")

    monkeypatch.setattr("cylibrarian.vision.subprocess.run", run)
    assert VisualAnalyzer(None).ocr(io.BytesIO(original)) == "synthetic  text\n\nline\n"
    assert source.getvalue() == original


def test_local_runtime_respects_gpu_opt_in(tmp_path, monkeypatch):
    async def run():
        envs = []
        process = SimpleNamespace(returncode=None)
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
        monkeypatch.setattr(
            "cylibrarian.tagger.shutil.which", lambda name: "/bin/" + name
        )

        async def create(*args, **kwargs):
            envs.append(kwargs["env"])
            return process

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        class Session:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url):
                return Response()

        monkeypatch.setattr("cylibrarian.tagger.asyncio.create_subprocess_exec", create)
        monkeypatch.setattr("cylibrarian.tagger.aiohttp.ClientSession", Session)
        await LocalRuntime(tmp_path).start()
        await LocalRuntime(tmp_path, gpu=True).start()
        private_runtime = LocalRuntime(tmp_path, gpu=True)
        private_runtime.gpu_reserve_mib = 10240
        private_runtime.no_prune = True
        private_runtime.max_loaded_models = 2
        await private_runtime.start()
        assert envs[0]["CUDA_VISIBLE_DEVICES"] == "-1"
        assert "CUDA_VISIBLE_DEVICES" not in envs[1]
        assert all(env["OLLAMA_NO_CLOUD"] == "1" for env in envs)
        assert envs[1]["OLLAMA_GPU_OVERHEAD"] == str(4096 * 1024 * 1024)
        assert envs[1]["OLLAMA_KEEP_ALIVE"] == "5m"
        assert envs[2]["OLLAMA_GPU_OVERHEAD"] == str(10240 * 1024 * 1024)
        assert envs[2]["OLLAMA_NOPRUNE"] == "1"
        assert envs[0]["OLLAMA_MAX_LOADED_MODELS"] == "1"
        assert envs[2]["OLLAMA_MAX_LOADED_MODELS"] == "2"

    asyncio.run(run())


def test_runtime_close_waits_for_start(tmp_path, monkeypatch):
    async def run():
        starting = asyncio.Event()
        proceed = asyncio.Event()
        process = SimpleNamespace(returncode=None, terminate=Mock(), wait=AsyncMock())
        monkeypatch.setattr(
            "cylibrarian.tagger.shutil.which", lambda name: "/bin/" + name
        )

        async def create(*args, **kwargs):
            starting.set()
            await proceed.wait()
            return process

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        class Session:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url):
                return Response()

        monkeypatch.setattr("cylibrarian.tagger.asyncio.create_subprocess_exec", create)
        monkeypatch.setattr("cylibrarian.tagger.aiohttp.ClientSession", Session)
        runtime = LocalRuntime(tmp_path, gpu=True)
        start = asyncio.create_task(runtime.start())
        await starting.wait()
        close = asyncio.create_task(runtime.close())
        await asyncio.sleep(0)
        assert not close.done()
        proceed.set()
        await asyncio.gather(start, close)
        process.terminate.assert_called_once()
        assert runtime.process is None

    asyncio.run(run())


def test_video_sampling_queues_tags_and_uncertain_safety(daemon, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Video tools are not installed")
    video = tmp_path / "synthetic.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=320x240:r=10:d=2",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            str(video),
        ],
        check=True,
    )

    async def run():
        await daemon.initialize()
        try:
            stage = await daemon.prepare_upload()
            shutil.copyfile(video, stage["path"])
            item = await daemon.submit(
                "file", stage["token"], "synthetic.mp4", False, {}
            )
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test",
                        {
                            "tags": [{"name": "blue scene", "confidence": "high"}],
                            "safety": "safe",
                        },
                    )
                )
            )
            vision = SimpleNamespace(
                threads=2,
                analyze=Mock(
                    return_value={"tags": [], "ocr": "synthetic words", "faces": []}
                ),
            )
            await daemon.store.analyze_next(tagger, vision, daemon.faces)
            assert tagger.analyze.await_args.args[0] == "video"
            assert vision.analyze.call_args.args[0] is None
            assert (await daemon.search("blue scene"))["items"][0]["id"] == item[
                "item_id"
            ]
            assert (await daemon.search("synthetic words"))["items"][0]["id"] == item[
                "item_id"
            ]
            assert any(
                row["kind"] == "safety"
                for row in (await daemon.review_queue())["items"]
            )
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT value FROM metadata WHERE item_id=%s AND namespace='video' AND key='sample_fractions'",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["value"] == [0.15, 0.5, 0.85]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_heic_image_is_analyzed(daemon):
    async def run():
        await daemon.initialize()
        try:
            data = io.BytesIO()
            Image.new("RGB", (40, 40), "blue").save(data, format="HEIF")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as target:
                target.write(data.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.heic", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
            )
            await daemon.store.analyze_next(tagger)
            assert tagger.analyze.await_args.args[0] == "image"
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT status FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cur.fetchone())["status"] == "complete"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_similar_suggestions_use_capture_time_and_nsfw_filter(daemon):
    async def run():
        await daemon.initialize()
        try:
            items = [
                await daemon.submit("text", "synthetic", name, nsfw, {})
                for name, nsfw in (
                    ("source", False),
                    ("burst", False),
                    ("different", False),
                    ("hidden", True),
                    ("hidden sibling", True),
                )
            ]
            hashes = [
                "0" * 64,
                "11111" + "0" * 59,
                "111111111" + "0" * 55,
                "0" * 64,
                "0" * 64,
            ]
            async with await daemon.store.connect() as conn:
                for item, digest in zip(items, hashes):
                    await conn.execute(
                        "INSERT INTO image_fingerprints (item_id,dhash) VALUES (%s,%s)",
                        (item["item_id"], digest),
                    )
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           VALUES (%s,'google_photos','sidecar',%s::jsonb,'test')""",
                        (
                            item["item_id"],
                            json.dumps({"photoTakenTime": {"timestamp": "1000"}}),
                        ),
                    )
            result = await daemon.similar(items[0]["item_id"])
            assert [row["id"] for row in result["items"]] == [items[1]["item_id"]]
            assert result["items"][0]["near_time"]
            visible = await daemon.similar(items[0]["item_id"], True)
            assert {row["id"] for row in visible["items"]} == {
                items[1]["item_id"],
                items[3]["item_id"],
                items[4]["item_id"],
            }
            assert not (await daemon.similar(items[3]["item_id"]))["found"]
            only = await daemon.similar(items[3]["item_id"], True, True)
            assert [row["id"] for row in only["items"]] == [items[4]["item_id"]]
            assert not (await daemon.similar(items[0]["item_id"], True, True))["found"]
            with pytest.raises(ValueError):
                await daemon.similar(items[3]["item_id"], nsfw_only=True)
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_tagger_uses_only_installed_local_model():
    async def run():
        requests = []

        async def list_models(request):
            return web.json_response({"models": [{"name": "local:1"}]})

        async def generate(request):
            requests.append(await request.json())
            return web.json_response(
                {
                    "response": '{"tags":[{"name":"garden","confidence":"high"}],"safety":"safe"}'
                }
            )

        app = web.Application()
        app.router.add_get("/api/tags", list_models)
        app.router.add_post("/api/generate", generate)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            tagger = Tagger("local:1", "missing:1", endpoint=f"http://127.0.0.1:{port}")
            model, result = await tagger.analyze("text", "synthetic garden", None)
            assert model == "local:1"
            assert result["tags"][0]["name"] == "garden"
            assert requests[0]["stream"] is False
            assert (
                "nsfw only for clearly sexually explicit content"
                in requests[0]["prompt"]
            )
            assert "Violence, gore" in requests[0]["prompt"]
            assert "non-sexual nudity alone are not nsfw" in requests[0]["prompt"]
            assert (
                "score"
                not in requests[0]["format"]["properties"]["tags"]["items"][
                    "properties"
                ]
            )
            assert requests[0]["options"]["num_gpu"] == 0
            assert requests[0]["options"]["num_thread"] == 2
            gpu_tagger = Tagger(
                "local:1", "local:1", endpoint=f"http://127.0.0.1:{port}", gpu=True
            )
            await gpu_tagger.analyze("text", "synthetic", None)
            assert "num_gpu" not in requests[-1]["options"]
            with pytest.raises(AnalysisUnavailable):
                await tagger.analyze("image", None, "image")
            tagger.image_model = "local:1"
            feedback = [
                {
                    "accepted_tags": ["garden"],
                    "rejected_tags": ["orchid"],
                    "reviewed_nsfw": False,
                }
            ]
            await tagger.analyze("image", None, "image", feedback=feedback)
            assert requests[-1]["images"] == ["image"]
            assert json.dumps(feedback) in requests[-1]["prompt"]
            assert (
                "Judge this item's content and safety independently"
                in requests[-1]["prompt"]
            )
            await tagger.analyze(
                "image", None, "image", existing_tags=["gardens", "flowers"]
            )
            assert json.dumps(["gardens", "flowers"]) in requests[-1]["prompt"]
            assert "Use new tags when needed" in requests[-1]["prompt"]
            tagger.text_model = "remote-cloud"
            with pytest.raises(AnalysisUnavailable):
                await tagger.analyze("text", "private", None)
            assert len(requests) == 4
        finally:
            await runner.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 500])
def test_gpu_out_of_memory_warns_and_retries_without_cpu_fallback(status):
    async def run():
        async def list_models(request):
            return web.json_response({"models": [{"name": "local:1"}]})

        async def generate(request):
            return web.json_response({"error": "CUDA out of memory"}, status=status)

        app = web.Application()
        app.router.add_get("/api/tags", list_models)
        app.router.add_post("/api/generate", generate)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        runtime = SimpleNamespace(
            gpu=True,
            start=AsyncMock(return_value=f"http://127.0.0.1:{port}"),
            on_gpu_oom=AsyncMock(),
        )
        try:
            tagger = Tagger("local:1", "local:1", runtime=runtime, gpu=True)
            with pytest.raises(AnalysisUnavailable):
                await tagger.analyze("text", "synthetic", None)
            runtime.on_gpu_oom.assert_awaited_once()
            assert runtime.gpu and tagger.gpu
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_ensemble_retains_single_model_tags_and_conservative_safety():
    async def run():
        first = SimpleNamespace(
            analyze=AsyncMock(
                return_value=(
                    "one",
                    {
                        "safety": "safe",
                        "tags": [
                            {"name": "garden", "confidence": "high"},
                            {"name": "rose", "confidence": "high"},
                        ],
                    },
                )
            )
        )
        second = SimpleNamespace(
            analyze=AsyncMock(
                return_value=(
                    "two",
                    {
                        "safety": "nsfw",
                        "tags": [
                            {"name": "garden", "confidence": "medium"},
                            {"name": "orchid", "confidence": "high"},
                            {"name": "tulip", "confidence": "medium"},
                        ],
                    },
                )
            )
        )
        model, result = await EnsembleTagger(first, second).analyze(
            "image", None, "image"
        )
        assert model == "one+two"
        assert result["safety"] == "nsfw"
        assert result["tags"] == [
            {"name": "garden", "confidence": "high"},
            {"name": "rose", "confidence": "high"},
            {"name": "orchid", "confidence": "high"},
            {"name": "tulip", "confidence": "medium"},
        ]
        assert set(result["model_results"]) == {"one", "two"}
        first.analyze.return_value[1]["tags"].append(
            {"name": "contact_sheet", "confidence": "high"}
        )
        _, result = await EnsembleTagger(first, second).analyze("video", None, "image")
        assert all(tag["name"] != "contact_sheet" for tag in result["tags"])
        second.analyze.side_effect = AnalysisUnavailable()
        with pytest.raises(AnalysisUnavailable):
            await EnsembleTagger(first, second).analyze("image", None, "image")

    asyncio.run(run())


def test_analysis_batch_selects_up_to_64_ready_items(daemon):
    async def run():
        await daemon.initialize()
        try:
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,classification,archived_at,created_at)
                       SELECT md5(n::text)::uuid,'file',n::text,'unknown',now(),
                              now() + n * interval '1 second'
                       FROM generate_series(1,65) AS n"""
                )
                await conn.execute("""INSERT INTO analysis_jobs (item_id,status)
                       SELECT id,'queued' FROM items""")
            items = await daemon.store.analysis_batch_items()
            assert len(items) == 64
            assert await daemon.store.analysis_batch_items(limit=3) == items[:3]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_vision_updates_cpu_threads_for_each_analysis(monkeypatch, tmp_path):
    set_threads = Mock()
    monkeypatch.setattr("cylibrarian.vision.cv2.setNumThreads", set_threads)
    vision = VisualAnalyzer(tmp_path, threads=4)
    vision.classifier = Mock()
    for threads in (4, 2):
        vision.threads = threads
        with pytest.raises(AnalysisUnavailable):
            vision.analyze(None, "invalid")
    assert [call.args for call in set_threads.call_args_list] == [(4,), (2,)]


def test_model_batch_resumes_checkpoints_and_groups_model_calls(daemon):
    async def run():
        await daemon.initialize()
        calls = []
        daemon.ns = SimpleNamespace(run=True)

        async def first(kind, content, preview):
            calls.append("first")
            if len(calls) == 2:
                daemon.ns.run = False
            return "one", {
                "safety": "safe",
                "tags": [{"name": "cat", "confidence": "high"}],
            }

        async def second(kind, content, preview):
            calls.append("second")
            return "two", {
                "safety": "uncertain",
                "tags": [{"name": "pet", "confidence": "high"}],
            }

        first_model = SimpleNamespace(
            image_model="one", analyze=AsyncMock(side_effect=first)
        )
        second_model = SimpleNamespace(
            image_model="two", analyze=AsyncMock(side_effect=second)
        )
        daemon.tagger = EnsembleTagger(first_model, second_model)
        daemon.vision = None
        daemon.faces = None
        try:
            ids = []
            for color in ("blue", "red"):
                image = io.BytesIO()
                Image.new("RGB", (10, 10), color).save(image, format="PNG")
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(image.getvalue())
                item = await daemon.submit(
                    "file", stage["token"], "photo.png", False, {}
                )
                ids.append(item["item_id"])
                await daemon.store.process_next()
            await daemon._analyze_batch()
            assert calls == ["first", "first"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM analysis_jobs WHERE batch_checkpoint IS NOT NULL AND status='queued'"
                )
                assert (await cursor.fetchone())["n"] == 2
        finally:
            await daemon.shutdown()
        await daemon.initialize()
        daemon.ns.run = True
        daemon.tagger = EnsembleTagger(first_model, second_model)
        daemon.vision = None
        daemon.faces = None
        try:
            await daemon._analyze_batch()
            assert calls == ["first", "first", "second", "second"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT status, safety, batch_checkpoint FROM analysis_jobs ORDER BY item_id"
                )
                rows = await cursor.fetchall()
            assert all(
                row["status"] == "complete"
                and row["safety"] == "uncertain"
                and row["batch_checkpoint"] is None
                for row in rows
            )
            for item_id in ids:
                assert set((await daemon.store.portal_item(item_id))["tags"]) >= {
                    "cat",
                    "pet",
                }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("measured_checkpoint", [True, False])
def test_analysis_processing_time_excludes_queue_and_batch_waits(
    daemon, monkeypatch, measured_checkpoint
):
    async def run():
        await daemon.initialize()
        try:
            image = io.BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()
            await daemon.submit("text", "queued note", "note", False, {})
            await daemon.store.process_next()
            await daemon.inbox.set_state("running")
            clock = [0]
            monkeypatch.setattr(
                "cylibrarian.store.time", SimpleNamespace(monotonic=lambda: clock[0])
            )
            connect = daemon.store.connect

            async def buffered_connect():
                clock[0] += 100
                return await connect()

            monkeypatch.setattr(daemon.store, "connect", buffered_connect)

            async def first(*args, **kwargs):
                clock[0] += 3
                return "first", {"safety": "safe", "tags": []}

            async def second(*args, **kwargs):
                clock[0] += 5
                return "second", {"safety": "safe", "tags": []}

            tagger = EnsembleTagger(
                SimpleNamespace(image_model="first", analyze=first),
                SimpleNamespace(image_model="second", analyze=second),
            )
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "first"
            )
            if not measured_checkpoint:
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        """UPDATE analysis_jobs
                           SET batch_checkpoint=batch_checkpoint-'processing_timing'
                           WHERE item_id=%s""",
                        (item["item_id"],),
                    )
            clock[0] += 1000
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "second"
            )
            clock[0] += 1000
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "refine_first"
            )
            await daemon.store.analyze_next(tagger, item_id=item["item_id"])
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT processing_seconds,remote FROM analysis_metrics
                       WHERE item_id=%s""",
                    (item["item_id"],),
                )
                metric = await cursor.fetchone()
                if measured_checkpoint:
                    assert metric == {"processing_seconds": 8, "remote": False}
                else:
                    assert metric is None
                cursor = await conn.execute(
                    "SELECT status FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["status"] == "complete"
            status = await daemon.ingest_status()
            assert status["queued_analysis"] == 1
            if measured_checkpoint:
                assert status["average_ingest_uptime_seconds"] == 8
                assert status["average_analysis_seconds"] == 8
                assert status["analysis_eta_seconds"] == 8
            else:
                assert status["average_ingest_uptime_seconds"] is None
                assert status["analysis_eta_seconds"] is None
                assert status["analysis_eta_reason"] == "No timed analysis samples"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_nsfw_classification_does_not_wait_for_local_model(daemon):
    async def run():
        await daemon.initialize()
        release = asyncio.Event()
        entered = asyncio.Event()
        task = None
        try:
            image = io.BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()

            async def first(*args, **kwargs):
                entered.set()
                await release.wait()
                return "first", {"safety": "safe", "tags": []}

            tagger = EnsembleTagger(
                SimpleNamespace(image_model="first", analyze=first),
                SimpleNamespace(
                    image_model="second",
                    analyze=AsyncMock(
                        return_value=("second", {"safety": "safe", "tags": []})
                    ),
                ),
            )
            task = asyncio.create_task(
                daemon.store.prepare_analysis_pass(
                    item["item_id"], tagger, None, "first"
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            result = await asyncio.wait_for(
                daemon.store.review_add_tag(item["item_id"], "nsfw"), 1
            )
            assert result["found"]
            release.set()
            await task
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT batch_checkpoint FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["batch_checkpoint"] is None
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "first"
            )
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "second"
            )
            await daemon.store.prepare_analysis_pass(
                item["item_id"], tagger, None, "refine_first"
            )
            await daemon.store.analyze_next(tagger, item_id=item["item_id"])
            detail = await daemon.store.portal_item(item["item_id"], include_nsfw=True)
            assert detail["classification"] == "nsfw"
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT reviewed_nsfw FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["reviewed_nsfw"] is True
        finally:
            release.set()
            if task:
                await asyncio.gather(task, return_exceptions=True)
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["trash", "model"])
def test_model_result_is_discarded_when_inputs_change_during_inference(daemon, change):
    async def run():
        await daemon.initialize()
        release = asyncio.Event()
        entered = asyncio.Event()
        task = None
        try:
            image = io.BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()

            async def first(*args, **kwargs):
                entered.set()
                await release.wait()
                return "first", {"safety": "safe", "tags": []}

            tagger = EnsembleTagger(
                SimpleNamespace(image_model="first", analyze=first),
                SimpleNamespace(image_model="second", analyze=AsyncMock()),
            )
            task = asyncio.create_task(
                daemon.store.prepare_analysis_pass(
                    item["item_id"], tagger, None, "first"
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            if change == "trash":
                assert (
                    await asyncio.wait_for(
                        daemon.store.review_trash(item["item_id"]), 1
                    )
                )["found"]
            else:
                tagger.first.image_model = "new-model"
            release.set()
            await task
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT batch_checkpoint FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["batch_checkpoint"] is None
        finally:
            release.set()
            if task:
                await asyncio.gather(task, return_exceptions=True)
            await daemon.shutdown()

    asyncio.run(run())


def test_model_batch_checkpoint_respects_trash_and_model_changes(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = io.BytesIO()
            Image.new("RGB", (10, 10), "blue").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()
            result = {"safety": "safe", "tags": []}
            first = SimpleNamespace(
                image_model="first:1",
                analyze=AsyncMock(return_value=("first:1", result)),
            )
            second = SimpleNamespace(
                image_model="second:1",
                analyze=AsyncMock(return_value=("second:1", result)),
            )
            tagger = EnsembleTagger(first, second)
            item_id = item["item_id"]
            await daemon.store.prepare_analysis_pass(item_id, tagger, None, "first")
            await daemon.store.review_trash(item_id)
            await daemon.store.prepare_analysis_pass(item_id, tagger, None, "second")
            second.analyze.assert_not_awaited()
            await daemon.store.trash_restore(item_id)
            first.image_model = "first:2"
            first.analyze.return_value = ("first:2", result)
            await daemon.store.prepare_analysis_pass(item_id, tagger, None, "first")
            assert first.analyze.await_count == 2
            await daemon.store.prepare_analysis_pass(item_id, tagger, None, "second")
            second.analyze.assert_awaited_once()
            await daemon.store.prepare_analysis_pass(
                item_id, tagger, None, "refine_first"
            )
            await daemon.store.analyze_next(tagger, item_id=item_id)
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT model, batch_checkpoint FROM analysis_jobs WHERE item_id=%s",
                    (item_id,),
                )
                row = await cursor.fetchone()
            assert row == {"model": "first:2+second:1", "batch_checkpoint": None}
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_similar_existing_tags_guide_refinement_without_forcing_replacement(daemon):
    async def run():
        await daemon.initialize()
        try:
            previous = await daemon.submit("text", "older", "old", False, {})
            await daemon.store.process_next()
            await daemon.review_add_tag(previous["item_id"], "gardens")
            item = await daemon.submit("text", "new", "new", False, {})
            await daemon.store.process_next()
            baseline = {
                "safety": "uncertain",
                "tags": [
                    {"name": "garden", "confidence": "high"},
                    {"name": "quasar", "confidence": "high"},
                ],
            }
            refined = {
                "safety": "safe",
                "tags": [
                    {"name": "gardens", "confidence": "high"},
                    {"name": "quasar", "confidence": "high"},
                ],
            }
            tagger = SimpleNamespace(
                analyze=AsyncMock(side_effect=[("test", baseline), ("test", refined)])
            )
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='skipped' WHERE item_id=%s",
                    (previous["item_id"],),
                )
            await daemon.store.analyze_next(tagger)
            assert tagger.analyze.await_args.kwargs["existing_tags"] == ["gardens"]
            detail = await daemon.store.portal_item(item["item_id"])
            assert "gardens" in detail["tags"] and "quasar" in detail["tags"]
            assert (await daemon.review_item(item_id=item["item_id"]))["safety_pending"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT safety FROM analysis_jobs WHERE item_id=%s",
                    (item["item_id"],),
                )
                assert (await cursor.fetchone())["safety"] == "uncertain"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("fail_refinement", [None, "one", "two"])
def test_model_batch_groups_refinement_and_preserves_baseline(daemon, fail_refinement):
    async def run():
        await daemon.initialize()
        daemon.ns = SimpleNamespace(run=True)
        daemon.vision = None
        daemon.faces = None
        calls = []

        async def analyze(model, kind, content, preview, **kwargs):
            refining = bool(kwargs)
            calls.append((model, refining))
            if refining:
                assert kwargs["existing_tags"] == ["gardens"]
                if fail_refinement == model:
                    raise AnalysisUnavailable()
            return model, {
                "safety": "safe" if refining else "uncertain",
                "tags": [
                    {
                        "name": "gardens" if refining else "garden",
                        "confidence": "high",
                    }
                ],
            }

        async def first_call(*args, **kwargs):
            return await analyze("one", *args, **kwargs)

        async def second_call(*args, **kwargs):
            return await analyze("two", *args, **kwargs)

        first = SimpleNamespace(
            image_model="one", analyze=AsyncMock(side_effect=first_call)
        )
        second = SimpleNamespace(
            image_model="two", analyze=AsyncMock(side_effect=second_call)
        )
        daemon.tagger = EnsembleTagger(first, second)
        try:
            previous = await daemon.submit("text", "older", "old", False, {})
            await daemon.store.process_next()
            await daemon.review_add_tag(previous["item_id"], "gardens")
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='skipped' WHERE item_id=%s",
                    (previous["item_id"],),
                )
            ids = []
            for color in ("blue", "red"):
                image = io.BytesIO()
                Image.new("RGB", (10, 10), color).save(image, format="PNG")
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(image.getvalue())
                item = await daemon.submit(
                    "file", stage["token"], "photo.png", False, {}
                )
                ids.append(item["item_id"])
                await daemon.store.process_next()
            await daemon._analyze_batch()
            assert calls[:4] == [
                ("one", False),
                ("one", False),
                ("two", False),
                ("two", False),
            ]
            assert calls[4:] == (
                [("one", True), ("one", True)]
                if fail_refinement == "one"
                else [
                    ("one", True),
                    ("one", True),
                    ("two", True),
                    ("two", True),
                ]
            )
            for item_id in ids:
                detail = await daemon.store.portal_item(item_id)
                assert ("garden" if fail_refinement else "gardens") in detail["tags"]
                assert (await daemon.review_item(item_id=item_id))["safety_pending"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["text", "image"])
def test_review_feedback_guides_related_new_items(daemon, kind):
    async def submit(name):
        if kind == "text":
            result = await daemon.submit("text", "synthetic note", name, False, {})
        else:
            image = io.BytesIO()
            color = {"first": "blue", "second": "green", "third": "red"}[name]
            Image.new("RGB", (10, 10), color).save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            result = await daemon.submit("file", stage["token"], name, False, {})
        await daemon.store.process_next()
        return result

    async def run():
        await daemon.initialize()
        try:
            first = await submit("first")
            first_result = {
                "safety": "uncertain",
                "tags": [
                    {"name": name, "confidence": "medium"}
                    for name in ("garden", "rose", "orchid")
                ],
            }
            first_tagger = SimpleNamespace(
                analyze=AsyncMock(return_value=("test:1", first_result))
            )
            await daemon.store.analyze_next(first_tagger)
            assert first_tagger.analyze.await_count == 1
            reviews = (await daemon.review_item(item_id=first["item_id"]))[
                "suggestions"
            ]
            ids = {review["suggestion"]: review["id"] for review in reviews}
            await daemon.review_accept(first["item_id"], ids["garden"])
            await daemon.review_finish(first["item_id"], [ids["rose"]])
            await daemon.review_add_tag(first["item_id"], "flower bed")
            await daemon.review_classify(first["item_id"], True)
            async with await daemon.store.connect() as conn:
                await conn.execute("DROP INDEX review_queue_feedback_idx")
            await daemon.store.initialize()
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT to_regclass('review_queue_feedback_idx') AS index"
                )
                assert (await cursor.fetchone())["index"]

            second = await submit("second")
            baseline = {
                "safety": "uncertain",
                "tags": [
                    {"name": "garden", "confidence": "high"},
                    {"name": "rose", "confidence": "medium"},
                ],
            }
            refined = {
                "safety": "safe",
                "tags": [
                    {"name": "flower bed", "confidence": "high"},
                    {"name": "rose", "confidence": "high"},
                ],
            }
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    side_effect=[("test:1", baseline), ("test:1", refined)]
                )
            )
            await daemon.store.analyze_next(tagger)
            assert tagger.analyze.await_count == 2
            assert tagger.analyze.await_args.kwargs["feedback"] == [
                {
                    "accepted_tags": ["flower_bed", "garden"],
                    "rejected_tags": ["rose"],
                    "reviewed_nsfw": True,
                }
            ]
            assert (await daemon.search("flower bed"))["items"][0]["id"] == second[
                "item_id"
            ]
            assert (await daemon.search("rose"))["items"][0]["id"] == second["item_id"]
            assert any(
                review["kind"] == "safety"
                for review in (await daemon.review_queue())["items"]
                if review["item_id"] == second["item_id"]
            )
            assert (
                len(
                    (
                        await daemon.review_item(
                            item_id=first["item_id"], include_nsfw=True
                        )
                    )["suggestions"]
                )
                == 1
            )

            third = await submit("third")
            failed_tagger = SimpleNamespace(
                analyze=AsyncMock(
                    side_effect=[("test:1", baseline), AnalysisUnavailable()]
                )
            )
            await daemon.store.analyze_next(failed_tagger)
            assert failed_tagger.analyze.await_count == 2
            assert third["item_id"] in {
                row["id"] for row in (await daemon.search("garden"))["items"]
            }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_feedback_ignores_pending_unrelated_and_same_item(daemon):
    async def run():
        await daemon.initialize()
        try:
            first = await daemon.submit("text", "first note", "first", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test:1",
                        {
                            "safety": "safe",
                            "tags": [{"name": "garden", "confidence": "medium"}],
                        },
                    )
                )
            )
            await daemon.store.analyze_next(tagger)
            second = await daemon.submit("text", "second note", "second", False, {})
            await daemon.store.process_next()
            await daemon.store.analyze_next(tagger)
            assert tagger.analyze.await_count == 2
            review = (await daemon.review_item(item_id=first["item_id"]))[
                "suggestions"
            ][0]
            await daemon.review_accept(first["item_id"], review["id"])
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT id AS item_id, kind FROM items WHERE id=%s",
                    (first["item_id"],),
                )
                item = await cursor.fetchone()
                assert (
                    await daemon.store._related_feedback(conn, item, ["garden"]) == []
                )
                item["item_id"] = second["item_id"]
                assert (
                    await daemon.store._related_feedback(conn, item, ["unrelated"])
                    == []
                )
                item["kind"] = "file"
                assert (
                    await daemon.store._related_feedback(conn, item, ["garden"]) == []
                )
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_tag_review_search_and_nsfw(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "garden note", "note", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test:1",
                        {
                            "safety": "uncertain",
                            "tags": [
                                {"name": "sunflower", "confidence": "high"},
                                {
                                    "name": "orchid",
                                    "confidence": "medium",
                                    "score": 0.73,
                                },
                                {"name": "cactus", "confidence": "low"},
                            ],
                        },
                    )
                )
            )
            assert await daemon.store.analyze_next(tagger) is True
            assert (await daemon.search("orchid"))["items"][0]["id"] == item["item_id"]
            assert (await daemon.search("cactus"))["items"] == []
            reviews = (await daemon.review_queue())["items"]
            assert {review["kind"] for review in reviews} == {"tag", "safety"}
            tag_review = next(review for review in reviews if review["kind"] == "tag")
            assert "confidence" not in tag_review
            assert "tag_scores" not in await daemon.store.portal_item(item["item_id"])
            assert (await daemon.resolve_tag(tag_review["id"], False))["found"]
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT confidence FROM review_queue WHERE id=%s",
                    (tag_review["id"],),
                )
                assert (await cur.fetchone())["confidence"] is None
            assert (await daemon.search("orchid"))["items"] == []
            assert (await daemon.classify(item["item_id"], True))["found"]
            assert (await daemon.search("sunflower"))["items"] == []
            assert (await daemon.search("sunflower", True))["items"][0]["id"] == item[
                "item_id"
            ]
            assert (await daemon.item_tags(item["item_id"]))["found"] is False
            assert (await daemon.item_tags(item["item_id"], True))["found"] is True
            assert (await daemon.review_queue())["items"] == []
            assert (await daemon.classify(item["item_id"], False))["found"]
            assert (await daemon.search("sunflower"))["items"][0]["id"] == item[
                "item_id"
            ]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='queued', next_attempt_at=now() WHERE item_id=%s",
                    (item["item_id"],),
                )
            tagger.analyze.return_value[1]["safety"] = "nsfw"
            assert await daemon.store.analyze_next(tagger) is False
            assert (await daemon.search("sunflower"))["items"][0]["id"] == item[
                "item_id"
            ]
            assert (await daemon.search("orchid"))["items"] == []
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_photo_metadata_and_unavailable_model(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = io.BytesIO()
            Image.new("RGB", (30, 20), "red").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            photo = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(side_effect=AnalysisUnavailable())
            )
            assert await daemon.store.analyze_next(tagger) is False
            assert tagger.analyze.await_args.args[0] == "image"
            assert tagger.analyze.await_args.args[2]
            tags = await daemon.item_tags(photo["item_id"])
            assert tags["status"] == "queued"
            assert tags["error"]
            assert any(tag["name"] == "image" for tag in tags["tags"])
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT key, value FROM metadata WHERE item_id=%s AND namespace='image'",
                    (photo["item_id"],),
                )
                metadata = {row["key"]: row["value"] for row in await cursor.fetchall()}
            assert metadata == {
                "width": 30,
                "height": 20,
                "format": "PNG",
                "capture_date": None,
            }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_ocr_text_and_corroborated_speaker_names_are_searchable(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = io.BytesIO()
            Image.new("RGB", (30, 20), "red").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            photo = await daemon.submit("file", stage["token"], "photo.png", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test",
                        {
                            "safety": "safe",
                            "tags": [
                                {"name": "discord screenshot", "confidence": "high"}
                            ],
                            "speakers": ["Alice", "Invented", "Al"],
                        },
                    )
                )
            )
            vision = SimpleNamespace(
                analyze=Mock(
                    return_value={
                        "tags": ["monitor"],
                        "ocr": "Alice: hello\r\n\r\n \t\r\nworld",
                    }
                )
            )
            await daemon.store.analyze_next(tagger, vision)
            assert (await daemon.search("hello world"))["items"][0]["id"] == photo[
                "item_id"
            ]
            assert (await daemon.search("discord screenshot"))["items"][0][
                "id"
            ] == photo["item_id"]
            assert (await daemon.search("monitor"))["items"][0]["id"] == photo[
                "item_id"
            ]
            assert (await daemon.review_queue())["items"] == []
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT value FROM metadata WHERE item_id=%s AND namespace='ocr' AND key='text'",
                    (photo["item_id"],),
                )
                assert (await cur.fetchone())["value"] == "Alice: hello\nworld"
                cur = await conn.execute(
                    "SELECT value FROM metadata WHERE item_id=%s AND key='possible_speakers'",
                    (photo["item_id"],),
                )
                assert (await cur.fetchone())["value"] == ["Alice"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_existing_ocr_blank_lines_are_removed_on_startup(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "synthetic note", "note", False, {})
            async with await daemon.store.connect() as conn:
                for namespace, value in (
                    ("ocr", "first\r\n\r\n \t\r\nsecond\nthird"),
                    ("google_photos", "first\n\nsecond"),
                ):
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           VALUES (%s,%s,'text',%s::jsonb,'test')""",
                        (item["item_id"], namespace, json.dumps(value)),
                    )
            await daemon.store.initialize()
            await daemon.store.initialize()
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT namespace,value FROM metadata WHERE item_id=%s ORDER BY namespace",
                    (item["item_id"],),
                )
                assert await cur.fetchall() == [
                    {"namespace": "google_photos", "value": "first\n\nsecond"},
                    {"namespace": "ocr", "value": "first\nsecond\nthird"},
                ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_ai_nsfw_hides_item_and_review_by_default(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "synthetic note", "note", False, {})
            await daemon.store.process_next()
            tagger = SimpleNamespace(
                analyze=AsyncMock(
                    return_value=(
                        "test:1",
                        {
                            "safety": "nsfw",
                            "tags": [{"name": "portrait", "confidence": "medium"}],
                        },
                    )
                )
            )
            assert await daemon.store.analyze_next(tagger) is True
            assert (await daemon.search("portrait"))["items"] == []
            assert len((await daemon.search("portrait", True))["items"]) == 1
            assert (await daemon.review_queue())["items"] == []
            assert len((await daemon.review_queue(True))["items"]) == 1
            assert (await daemon.classify(item["item_id"], False))["found"]
            assert len((await daemon.search("portrait"))["items"]) == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_existing_archive_is_backfilled_on_upgrade(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await daemon.submit("text", "older record", "note", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute("DROP TABLE review_queue, analysis_jobs")
        finally:
            await daemon.shutdown()
        await daemon.initialize()
        try:
            tags = await daemon.item_tags(item["item_id"])
            assert tags["found"] and tags["status"] == "queued"
            assert len((await daemon.search("older"))["items"]) == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_review_command_delegates():
    request = AsyncMock(return_value={"found": False})
    event = interaction(request)
    event.guild_id = None
    asyncio.run(LibrarianCog.review.callback(LibrarianCog(), event, True))
    request.assert_awaited_once_with(
        "LibrarianDaemon",
        "review_item",
        timeout=15,
        item_id=None,
        excluded=[],
        include_nsfw=True,
    )
    assert not event.followup.send.await_args.kwargs.get("ephemeral", False)


def test_library_group_registered_with_cynthia(cynthia_host):
    async def run():
        async with cynthia_host({"bot": {"owner": "1"}}) as bot:
            await bot.add_cog(LibrarianCog())
            group = bot.tree.get_command("library")
            assert {command.name for command in group.commands} == {
                "review",
                "resolve",
                "classify",
                "tags",
                "faces",
                "similar",
            }
            ingest = bot.tree.get_command("ingest")
            assert {command.name for command in ingest.commands} == {
                "status",
                "pause",
                "stop",
                "resume",
                "retry",
                "gpu",
                "mode",
                "recover",
            }
            canalave = bot.tree.get_command("canalave")
            assert {command.name for command in canalave.commands} == {
                "text",
                "url",
                "file",
                "search",
                "status",
            }

    asyncio.run(run())

import asyncio
import io
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cynthia.utils.ipc import Client, Server
from discord import app_commands
from host_support import cynthia_host, cynthia_ipc
from PIL import Image
from test_canalave import daemon, interaction

from cylibrarian.cog import LibrarianCog, request
from cylibrarian.daemon import LibrarianDaemon
from cylibrarian.review import AddTagModal, FaceNameModal, FaceReviewView, ReviewView


async def add_suggestions(daemon, name, kind="text", nsfw=False):
    if kind == "text":
        item = await daemon.submit("text", "A short synthetic excerpt", name, nsfw, {})
    else:
        image = io.BytesIO()
        Image.new("RGB", (20, 10), "blue").save(image, format="PNG")
        stage = await daemon.prepare_upload()
        with open(stage["path"], "wb") as file:
            file.write(image.getvalue())
        item = await daemon.submit("file", stage["token"], name, nsfw, {})
    await daemon.store.process_next()
    tagger = SimpleNamespace(
        analyze=AsyncMock(
            return_value=(
                "test:1",
                {
                    "safety": "uncertain",
                    "tags": [
                        {"name": "flowers", "confidence": "medium"},
                        {"name": "garden", "confidence": "medium"},
                    ],
                },
            )
        )
    )
    await daemon.store.analyze_next(tagger)
    return item


def event_for(client):
    event = interaction(client.request)
    event.guild_id = None
    event.edit_original_response = AsyncMock()
    event.response.send_message = AsyncMock()
    event.response.send_modal = AsyncMock()
    event.response.is_done = lambda: True
    return event


def button(view, label):
    return next(child for child in view.children if child.label == label)


def test_review_does_not_display_legacy_numeric_scores():
    async def run():
        item = {
            "suggestions": [{"id": 1, "suggestion": "garden", "confidence": 0.73}],
            "safety_pending": False,
        }
        view = ReviewView(AsyncMock(), item, False)
        assert button(view, "Apply: garden")
        view.stop()

    asyncio.run(run())


def test_suggested_deletion_backfill_and_decisions(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = []
            analyzer = SimpleNamespace(
                analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
            )
            for index, color in enumerate(("red", "green", "blue", "yellow")):
                data = io.BytesIO()
                Image.new("RGB", (20, 10), color).save(data, format="PNG")
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(data.getvalue())
                item = await daemon.submit(
                    "file", stage["token"], f"{index}.png", False, {}
                )
                await daemon.store.process_next()
                await daemon.store.analyze_next(analyzer)
                ids.append(item["item_id"])
            async with await daemon.store.connect() as conn:
                await conn.execute("DELETE FROM deletion_checks")
            await daemon.store.initialize()
            check = SimpleNamespace(
                deletion_candidate=AsyncMock(
                    return_value=("model", {"suggest": True, "reason": "Screenshot"})
                )
            )
            for _ in ids:
                assert await daemon.store.deletion_check_next(check)
            assert not await daemon.store.deletion_check_next(check)
            assert check.deletion_candidate.await_count == 4
            listing = await daemon.store.deletion_list()
            assert {row["id"] for row in listing["items"]} == set(ids)
            assert (
                await daemon.store.portal_list(
                    item_kind="media", deletion_suggested=True
                )
            )["total"] == 4
            collection = await daemon.store.portal_collection_create("Test")
            assert (
                await daemon.store.portal_collection_change(
                    collection["id"], ids[2], True
                )
            )["found"]
            for item_id, decision in zip(ids, ("keep", "archive", "delete")):
                assert (await daemon.store.deletion_decide(item_id, decision))["found"]
                assert not (await daemon.store.deletion_decide(item_id, decision))[
                    "found"
                ]
            await daemon.store.initialize()
            assert [
                row["id"] for row in (await daemon.store.deletion_list())["items"]
            ] == ids[3:]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT item_id,status FROM deletion_checks WHERE item_id=ANY(%s::uuid[])",
                    (ids,),
                )
                states = {
                    str(row["item_id"]): row["status"]
                    for row in await cursor.fetchall()
                }
            assert [states[item_id] for item_id in ids] == [
                "kept",
                "archived",
                "deleted",
                "suggested",
            ]
            assert (await daemon.store.portal_list(item_kind="media"))["total"] == 2
            assert (await daemon.store.trash_restore(ids[2]))["found"]
            restored = await daemon.store.portal_collections(item_id=ids[2])
            assert next(
                entry
                for entry in restored["collections"]
                if entry["id"] == collection["id"]
            )["contains_item"]
            assert not (await daemon.store.deletion_decide(ids[2], "keep"))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_suggested_deletions_exclude_series_and_requeue_removed_pages(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = []
            analyzer = SimpleNamespace(
                analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
            )
            for index, color in enumerate(("red", "green", "blue", "yellow", "purple")):
                data = io.BytesIO()
                Image.new("RGB", (20, 10), color).save(data, format="PNG")
                stage = await daemon.prepare_upload()
                with open(stage["path"], "wb") as file:
                    file.write(data.getvalue())
                item = await daemon.submit(
                    "file", stage["token"], f"{index}.png", False, {}
                )
                await daemon.store.process_next()
                await daemon.store.analyze_next(analyzer)
                ids.append(item["item_id"])
            checker = SimpleNamespace(
                deletion_candidate=AsyncMock(
                    return_value=("model", {"suggest": True, "reason": "Screenshot"})
                )
            )
            for _ in ids:
                assert await daemon.store.deletion_check_next(checker)
            assert (await daemon.store.deletion_decide(ids[0], "keep"))["found"]
            series = daemon.store.series
            parent = (await series.create(ids[0]))["series_id"]
            for item_id in ids[1:]:
                assert (await series.add(parent, item_id))["found"]

            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE deletion_checks SET status='queued' WHERE item_id=%s",
                    (ids[2],),
                )
                await conn.execute(
                    "UPDATE deletion_checks SET status='clear' WHERE item_id=%s",
                    (ids[3],),
                )
                await conn.execute(
                    "DELETE FROM deletion_checks WHERE item_id=%s", (ids[4],)
                )
            await daemon.store.initialize()
            assert not (await daemon.store.deletion_list())["items"]
            assert (await daemon.store.portal_list(deletion_suggested=True))[
                "total"
            ] == 0
            assert not await daemon.store.deletion_check_next(checker)
            assert not await daemon._has_deletion_work()
            assert not (await daemon.store.deletion_decide(ids[1], "delete"))["found"]

            assert (await series.remove(parent, ids[1]))["found"]
            assert await daemon._has_deletion_work()
            assert await daemon.store.deletion_check_next(checker)
            assert [
                entry["id"] for entry in (await daemon.store.deletion_list())["items"]
            ] == [ids[1]]
            assert (await series.remove(parent, ids[0]))["found"]
            assert (await series.dissolve(parent, confirmed=True))["found"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT item_id,status FROM deletion_checks WHERE item_id=ANY(%s::uuid[])",
                    (ids,),
                )
                states = {
                    str(row["item_id"]): row["status"]
                    for row in await cursor.fetchall()
                }
            assert [states[item_id] for item_id in ids] == [
                "kept",
                "suggested",
                "queued",
                "queued",
                "queued",
            ]
            parent = (await series.create(ids[2]))["series_id"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "SELECT id FROM items WHERE id=%s FOR UPDATE", (ids[1],)
                )
                await conn.execute(
                    "INSERT INTO series_members (series_id,item_id,position) VALUES (%s,%s,1)",
                    (parent, ids[1]),
                )
                decision = asyncio.create_task(
                    daemon.store.deletion_decide(ids[1], "delete")
                )
                await asyncio.sleep(0.1)
                assert not decision.done()
            assert not (await asyncio.wait_for(decision, 5))["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("legacy", [False, True])
def test_face_naming_through_real_host_ipc(cynthia_host, cynthia_ipc, legacy):
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.faces = SimpleNamespace(assign=AsyncMock(return_value={"found": True}))

    async def run():
        async with cynthia_host() as bot:
            async with cynthia_ipc(
                bot, {"LibrarianDaemon": {"face_assign": daemon.face_assign}}
            ) as manager:
                if legacy:
                    await manager._client.request(
                        "LibrarianDaemon",
                        "face_assign",
                        face_id=1,
                        name="Person",
                        include_nsfw=True,
                    )
                else:
                    view = FaceReviewView(
                        request, {"face_id": 1, "suggested": ""}, True, False
                    )
                    view.show_next = AsyncMock()
                    await view.assign(SimpleNamespace(client=bot), "Person")
                    view.show_next.assert_awaited_once()
                    view.stop()
                daemon.faces.assign.assert_awaited_once_with(1, "Person", True)

    asyncio.run(run())


def test_manual_face_does_not_wait_for_analysis(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = io.BytesIO()
            Image.new("RGB", (20, 20), "blue").save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], "test.png", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                    (item["item_id"],),
                )
                await conn.execute(
                    "INSERT INTO tags (name) VALUES ('analysis_lock') ON CONFLICT DO NOTHING"
                )
                await conn.execute(
                    """INSERT INTO item_tags (item_id,tag_id,source)
                       SELECT %s,id,'test' FROM tags WHERE name='analysis_lock'""",
                    (item["item_id"],),
                )
                added = await asyncio.wait_for(
                    daemon.face_add(item["item_id"], [0.1, 0.1, 0.5, 0.5]), timeout=1
                )
                assert added["found"]
                assigned = await asyncio.wait_for(
                    daemon.face_assign(added["face_id"], "Person"), timeout=1
                )
                assert assigned["found"]
                concurrent = await asyncio.gather(
                    daemon.face_add(item["item_id"], [0.1, 0.1, 0.5, 0.5]),
                    daemon.face_add(item["item_id"], [0.2, 0.2, 0.5, 0.5]),
                )
                assert all(face["found"] for face in concurrent)
                assert len({face["face_id"] for face in concurrent}) == 2
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_review_rejects_guild_before_fetching_private_content():
    request = AsyncMock()
    event = interaction(request)
    with pytest.raises(app_commands.CheckFailure, match="direct message"):
        asyncio.run(LibrarianCog.review.callback(LibrarianCog(), event, True))
    request.assert_not_awaited()


def test_review_view_preview_apply_add_next_and_safety(daemon, tmp_path):
    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "review.sock"), daemon.operations)
        await server.start()
        try:
            first = await add_suggestions(daemon, "note")
            second = await add_suggestions(daemon, "photo.png", kind="file")
            client = Client({"LibrarianDaemon": str(tmp_path / "review.sock")})
            event = event_for(client)
            await LibrarianCog.review.callback(LibrarianCog(), event, False)
            sent = event.followup.send.await_args.kwargs
            assert not sent.get("ephemeral", False)
            assert "A short synthetic excerpt" in sent["embed"].description
            view = sent["view"]

            unauthorized = event_for(client)
            unauthorized.user.id = 2
            assert not await view.interaction_check(unauthorized)
            assert unauthorized.response.send_message.await_args.kwargs["ephemeral"]
            assert not await AddTagModal(view).interaction_check(unauthorized)
            guild_event = event_for(client)
            guild_event.guild_id = 3
            assert not await view.interaction_check(guild_event)

            apply = event_for(client)
            await button(view, "Apply: flowers").callback(apply)
            view = apply.edit_original_response.await_args.kwargs["view"]
            assert "Apply: flowers" not in [entry.label for entry in view.children]

            open_modal = event_for(client)
            await button(view, "Add tag").callback(open_modal)
            modal = open_modal.response.send_modal.await_args.args[0]
            modal.tag._value = "My flower"
            add = event_for(client)
            await modal.on_submit(add)
            view = add.edit_original_response.await_args.kwargs["view"]
            assert (await daemon.search("my flower"))["items"][0]["id"] == first[
                "item_id"
            ]

            next_event = event_for(client)
            await button(view, "Next").callback(next_event)
            updated = next_event.edit_original_response.await_args.kwargs
            photo_view = updated["view"]
            assert photo_view.item["item_id"] == second["item_id"]
            assert updated["attachments"][0].filename == "SPOILER_preview.jpg"
            assert updated["embed"].image.url is None
            assert (await daemon.search("garden"))["items"][0]["id"] == second[
                "item_id"
            ]
            assert (await daemon.search("flowers"))["items"][0]["id"] == second[
                "item_id"
            ]
            assert first["item_id"] in {
                row["id"] for row in (await daemon.search("flowers"))["items"]
            }
            reviews = (await daemon.review_queue())["items"]
            assert any(
                r["item_id"] == first["item_id"] and r["kind"] == "safety"
                for r in reviews
            )
            assert not any(
                r["item_id"] == first["item_id"] and r["kind"] == "tag" for r in reviews
            )

            classify = event_for(client)
            await button(photo_view, "NSFW").callback(classify)
            updated = classify.edit_original_response.await_args.kwargs
            assert updated["attachments"] == []
            assert updated["view"] is None
            assert (await daemon.search("garden"))["items"] == []
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_skip_preserves_suggestions_and_nsfw_requires_opt_in(daemon, tmp_path):
    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "skip.sock"), daemon.operations)
        await server.start()
        try:
            first = await add_suggestions(daemon, "first")
            second = await add_suggestions(
                daemon, "hidden photo", kind="file", nsfw=True
            )
            first_detail = await daemon.review_item()
            assert first_detail["item_id"] == first["item_id"]
            assert (await daemon.review_item(excluded=[first["item_id"]]))[
                "found"
            ] is False
            hidden = await daemon.review_item(
                excluded=[first["item_id"]], include_nsfw=True
            )
            assert hidden["item_id"] == second["item_id"]
            assert hidden["preview"].startswith(b"\xff\xd8")
            assert not (await daemon.review_add_tag(second["item_id"], "secret"))[
                "found"
            ]
            assert (await daemon.review_add_tag(second["item_id"], "secret", True))[
                "found"
            ]
            assert len(first_detail["suggestions"]) == 2
            client = Client({"LibrarianDaemon": str(tmp_path / "skip.sock")})
            event = event_for(client)
            await LibrarianCog.review.callback(LibrarianCog(), event, True)
            view = event.followup.send.await_args.kwargs["view"]
            skip = event_for(client)
            await button(view, "Skip").callback(skip)
            assert (
                skip.edit_original_response.await_args.kwargs["view"].item["item_id"]
                == second["item_id"]
            )
            assert (
                len((await daemon.review_item(item_id=first["item_id"]))["suggestions"])
                == 2
            )
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_next_only_rejects_suggestions_shown(daemon):
    async def run():
        await daemon.initialize()
        try:
            item = await add_suggestions(daemon, "many tags")
            async with await daemon.store.connect() as conn:
                for index in range(25):
                    tag = f"tag {index:02}"
                    await daemon.store._add_tags(
                        conn, item["item_id"], [tag], "ollama:test:1"
                    )
                    await daemon.store._add_review(
                        conn, item["item_id"], "tag", tag, "ollama:test:1"
                    )
            detail = await daemon.review_item()
            assert len(detail["suggestions"]) == 20
            result = await daemon.review_finish(
                item["item_id"],
                [suggestion["id"] for suggestion in detail["suggestions"]],
            )
            assert result["remaining_tags"]
            remaining = await daemon.review_item(item_id=item["item_id"])
            assert len(remaining["suggestions"]) == 7
            assert (
                len(
                    (await daemon.search(remaining["suggestions"][0]["suggestion"]))[
                        "items"
                    ]
                )
                == 1
            )
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_face_review_rejects_guild_before_fetching():
    request = AsyncMock()
    event = interaction(request)
    with pytest.raises(app_commands.CheckFailure, match="direct message"):
        asyncio.run(LibrarianCog.faces.callback(LibrarianCog(), event, True, True))
    request.assert_not_awaited()


def test_unnamed_face_groups_naming_merge_and_backfill(daemon):
    async def run():
        await daemon.initialize()
        try:

            async def add_face(embedding):
                item_id = uuid.uuid4()
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,archived_at,sha256)
                           VALUES (%s,'file','photo.jpg','unknown',now(),%s)""",
                        (item_id, item_id.hex * 2),
                    )
                    await daemon.faces.record(
                        conn,
                        item_id,
                        [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": embedding}],
                    )
                    cur = await conn.execute(
                        "SELECT id,item_id,person_id,status FROM faces WHERE item_id=%s",
                        (item_id,),
                    )
                    return await cur.fetchone()

            first = await add_face([1.0, 0.0])
            same = await add_face([1.0, 0.0])
            assert first["person_id"] == same["person_id"]
            assert first["status"] == "pending"
            assert same["status"] == "automatic"
            groups = await daemon.faces.groups()
            assert len(groups["faces"]) == 1
            assert groups["faces"][0]["person_name"] is None
            assert groups["faces"][0]["group_count"] == 2
            assert (await daemon.faces.assign(str(first["id"]), "Tester"))["found"]
            groups = await daemon.faces.groups()
            target = groups["faces"][0]["person_id"]
            assert groups["faces"][0]["person_name"] == "Tester"
            assert groups["faces"][0]["group_count"] == 2

            uncertain = await add_face([0.5, 0.8660254])
            review = await daemon.face_review_item()
            assert review["suggested"] == "Tester"
            assert uncertain["status"] == "pending"

            other = await add_face([0.0, 1.0])
            other_match = await add_face([0.0, 1.0])
            assert other["person_id"] == other_match["person_id"]
            assert (await daemon.faces.merge_people(str(other["person_id"]), target))[
                "found"
            ]
            later = await add_face([0.0, 1.0])
            assert str(later["person_id"]) == target
            assert later["status"] == "automatic"

            legacy_item = uuid.uuid4()
            legacy_face = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items(id,kind,name,classification,archived_at,sha256)
                       VALUES (%s,'file','old.jpg','unknown',now(),%s)""",
                    (legacy_item, legacy_item.hex * 2),
                )
                await conn.execute(
                    """INSERT INTO faces(id,item_id,ordinal,box,embedding,status)
                       VALUES (%s,%s,0,%s,%s,'pending')""",
                    (legacy_face, legacy_item, [0.1, 0.1, 0.5, 0.5], [1.0, 0.0]),
                )
            daemon.faces.rematch()
            while await daemon.faces.reconcile_batch(limit=2):
                pass
            async with await daemon.store.connect() as conn:
                cur = await conn.execute(
                    "SELECT person_id,status FROM faces WHERE id=%s", (legacy_face,)
                )
                result = await cur.fetchone()
                assert str(result["person_id"]) == target
                assert result["status"] == "automatic"
                cur = await conn.execute(
                    "SELECT status FROM faces WHERE id=%s", (first["id"],)
                )
                assert (await cur.fetchone())["status"] == "confirmed"

            unnamed = await add_face([-1.0, 0.0])
            assert (await daemon.faces.merge_people(target, str(unnamed["person_id"])))[
                "found"
            ]
            target = str(unnamed["person_id"])
            groups = await daemon.faces.groups()
            assert (
                next(
                    group for group in groups["faces"] if group["person_id"] == target
                )["person_name"]
                == "Tester"
            )
            assert str((await add_face([0.0, 1.0]))["person_id"]) == target

            hidden = await add_face([0.0, -1.0])
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s",
                    (hidden["item_id"],),
                )
            assert not (
                await daemon.faces.merge_people(str(hidden["person_id"]), target)
            )["found"]
            assert not (
                await daemon.faces.merge_people(target, str(hidden["person_id"]))
            )["found"]
            assert (
                await daemon.faces.merge_people(str(hidden["person_id"]), target, True)
            )["found"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_face_mutations_serialize_and_reread_groups(daemon):
    async def run():
        await daemon.initialize()
        try:
            ids = [uuid.uuid4() for _ in range(3)]
            async with await daemon.store.connect() as conn:
                for item_id in ids:
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,archived_at,sha256)
                           VALUES (%s,'file','photo.jpg','unknown',now(),%s)""",
                        (item_id, item_id.hex * 2),
                    )

            def detection(embedding):
                return [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": embedding}]

            async with await daemon.store.connect() as first:
                async with await daemon.store.connect() as second:
                    await daemon.faces.record(first, ids[0], detection([1.0, 0.0]))
                    pending = asyncio.create_task(
                        daemon.faces.record(second, ids[1], detection([1.0, 0.0]))
                    )
                    await asyncio.sleep(0.1)
                    assert not pending.done()
                    await first.commit()
                    await asyncio.wait_for(pending, 5)
            async with await daemon.store.connect() as conn:
                await daemon.faces.record(conn, ids[2], detection([0.0, 1.0]))
                cur = await conn.execute(
                    "SELECT id,item_id,person_id FROM faces ORDER BY item_id"
                )
                faces = {row["item_id"]: row for row in await cur.fetchall()}
            assert faces[ids[0]]["person_id"] == faces[ids[1]]["person_id"]
            assert faces[ids[0]]["person_id"] != faces[ids[2]]["person_id"]

            async with await daemon.store.connect() as conn:
                await daemon.faces.lock(conn)
                pending = asyncio.create_task(
                    daemon.faces.assign(str(faces[ids[0]]["id"]), "Tester")
                )
                await asyncio.sleep(0.1)
                assert not pending.done()
                await daemon.faces._merge(
                    conn, faces[ids[0]]["person_id"], faces[ids[2]]["person_id"]
                )
            assert (await asyncio.wait_for(pending, 5))["found"]
            async with await daemon.store.connect() as conn:
                cur = await conn.execute("""SELECT DISTINCT p.name FROM faces f
                       JOIN people p ON p.id=f.person_id""")
                assert [row["name"] for row in await cur.fetchall()] == ["Tester"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_face_review_matching_correction_and_restart(daemon, tmp_path):
    async def run():
        await daemon.initialize()
        server = Server(str(tmp_path / "faces.sock"), daemon.operations)
        await server.start()
        client = Client({"LibrarianDaemon": str(tmp_path / "faces.sock")})
        tagger = SimpleNamespace(
            analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
        )
        vision = SimpleNamespace(
            analyze=lambda path, preview: {
                "tags": [],
                "ocr": "",
                "faces": [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": [1.0, 0.0]}],
            }
        )

        async def submit_image(name, nsfw=False):
            image = io.BytesIO()
            color = {"first": "blue", "uncertain": "green", "second": "red"}[name]
            Image.new("RGB", (50, 50), color).save(image, format="PNG")
            stage = await daemon.prepare_upload()
            with open(stage["path"], "wb") as file:
                file.write(image.getvalue())
            item = await daemon.submit("file", stage["token"], name, nsfw, {})
            await daemon.store.process_next()
            await daemon.store.analyze_next(tagger, vision, daemon.faces)
            return item

        try:
            first = await submit_image("first")
            event = event_for(client)
            await LibrarianCog.faces.callback(LibrarianCog(), event, False, False)
            sent = event.followup.send.await_args.kwargs
            assert not sent.get("ephemeral", False)
            assert sent["files"][0].filename == "SPOILER_face.jpg"
            view = sent["view"]
            unauthorized = event_for(client)
            unauthorized.user.id = 2
            assert not await view.interaction_check(unauthorized)
            assert not await FaceNameModal(view).interaction_check(unauthorized)
            open_modal = event_for(client)
            await button(view, "Name or correct").callback(open_modal)
            modal = open_modal.response.send_modal.await_args.args[0]
            modal.name._value = "Example Person"
            await modal.on_submit(event_for(client))
            assert (await daemon.search("Example Person"))["items"][0]["id"] == first[
                "item_id"
            ]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='queued', next_attempt_at=now() WHERE item_id=%s",
                    (first["item_id"],),
                )
            await daemon.store.analyze_next(tagger, vision, daemon.faces)
            preserved = await daemon.face_review_item(include_assigned=True)
            assert preserved["face_id"] == view.item["face_id"]
            assert preserved["status"] == "confirmed"
            assert preserved["suggested"] == "Example Person"

            vision.analyze = lambda path, preview: {
                "tags": [],
                "ocr": "",
                "faces": [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": [0.5, 0.8660254]}],
            }
            uncertain = await submit_image("uncertain")
            event = event_for(client)
            await LibrarianCog.faces.callback(LibrarianCog(), event, False, False)
            uncertain_view = event.followup.send.await_args.kwargs["view"]
            assert uncertain_view.item["item_id"] == uncertain["item_id"]
            assert uncertain_view.item["suggested"] == "Example Person"
            await button(uncertain_view, "Confirm suggestion").callback(
                event_for(client)
            )
            assert uncertain["item_id"] in {
                row["id"] for row in (await daemon.search("Example Person"))["items"]
            }

            vision.analyze = lambda path, preview: {
                "tags": [],
                "ocr": "",
                "faces": [{"box": [0.1, 0.1, 0.5, 0.5], "embedding": [1.0, 0.0]}],
            }
            second = await submit_image("second", nsfw=True)
            assert (
                not (await daemon.face_review_item(include_assigned=True))["item_id"]
                == second["item_id"]
            )
            hidden = await daemon.face_review_item(
                excluded=[view.item["face_id"], uncertain_view.item["face_id"]],
                include_nsfw=True,
                include_assigned=True,
            )
            assert hidden["item_id"] == second["item_id"]
            assert hidden["status"] == "automatic"
            assert hidden["suggested"] == "Example Person"
            assert not (await daemon.face_assign(hidden["face_id"], "Other Person"))[
                "found"
            ]
            assert (await daemon.face_assign(hidden["face_id"], "Other Person", True))[
                "found"
            ]
            assert (await daemon.search("Other Person"))["items"] == []
            assert (await daemon.search("Other Person", True))["items"][0][
                "id"
            ] == second["item_id"]
        finally:
            await server.close()
            await daemon.shutdown()
        await daemon.initialize()
        try:
            assert first["item_id"] in {
                row["id"] for row in (await daemon.search("Example Person"))["items"]
            }
            assert (await daemon.search("Other Person", True))["items"][0][
                "id"
            ] == second["item_id"]
        finally:
            await daemon.shutdown()

    asyncio.run(run())

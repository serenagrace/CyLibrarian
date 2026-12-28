import asyncio
import uuid

import pytest
from test_canalave import daemon

from cylibrarian.series import SERIES_SCHEMA, Series


def test_browse_excludes_series_with_unclassified_media(daemon):
    async def run():
        await daemon.initialize()
        try:
            pages = [uuid.uuid4(), uuid.uuid4()]
            async with await daemon.store.connect() as conn:
                for page in pages:
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,classification,archived_at)
                           VALUES (%s,'file','photo.jpg','unknown',now())""",
                        (page,),
                    )
                await conn.execute(
                    """INSERT INTO analysis_jobs(item_id,status,safety)
                       VALUES (%s,'complete','safe'),(%s,'queued',NULL)""",
                    pages,
                )
            parent = (await daemon.store.series.create(str(pages[0])))["series_id"]
            await daemon.store.series.add(parent, str(pages[1]))
            assert not (await daemon.store.portal_list(item_kind="media"))["items"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='complete',safety='safe' WHERE item_id=%s",
                    (pages[1],),
                )
            assert [
                item["id"]
                for item in (await daemon.store.portal_list(item_kind="media"))["items"]
            ] == [parent]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_series_preserves_pages_and_shared_tags(daemon):
    async def run():
        await daemon.initialize()
        try:
            pages = [uuid.uuid4() for _ in range(2)]
            async with await daemon.store.connect() as conn:
                await conn.execute(SERIES_SCHEMA)
                for index, item in enumerate(pages):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,1,'unknown',now())""",
                        (item, f"{index}.png", str(index) * 64),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs(item_id,status,safety) VALUES (%s,'complete','safe')",
                        (item,),
                    )
                    await daemon.store._add_tags(conn, item, [f"page_{index}"], "user")
            series = Series(daemon.store)
            parent = (await series.create(str(pages[0])))["series_id"]
            assert (await series.add(parent, str(pages[1])))["found"]
            detail = await daemon.store.portal_item(parent)
            assert set(detail["tags"]) == {"meta_series", "page_0", "page_1"}
            assert detail["is_series"]
            assert [
                item["id"] for item in (await daemon.store.portal_list())["items"]
            ] == [parent]
            assert not (await daemon.store.portal_item(str(pages[0])))["found"]
            assert (await daemon.store.portal_blob(parent))["name"] == "0.png"
            assert (await daemon.store.portal_blob(str(pages[0])))["found"]
            assert (await daemon.store.review_trash(parent))["blocked_by_series"]
            assert (await daemon.store.review_trash(str(pages[0])))["blocked_by_series"]
            assert (await daemon.store.review_add_tag(str(pages[0]), "meta series"))[
                "found"
            ] is False
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(conn, pages[1], ["later"], "model")
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s", (pages[1],)
                )
            assert not (await daemon.store.portal_item(parent))["found"]
            assert not (await daemon.store.portal_blob(str(pages[0])))["found"]
            assert "later" in (await daemon.store.portal_item(parent, True))["tags"]
            assert (await daemon.store.review_classify(parent, False, True))[
                "blocked_by_series"
            ]
            with pytest.raises(Exception, match="must remain NSFW"):
                async with await daemon.store.connect() as conn:
                    await conn.execute(
                        "UPDATE items SET classification='unknown' WHERE id=%s",
                        (parent,),
                    )
            assert (await series.reorder(parent, [str(pages[1]), str(pages[0])], True))[
                "found"
            ]
            assert (await daemon.store.portal_item(parent, True))["name"] == "1.png"
            assert (await series.set_complete(parent, True, True))["found"]
            with pytest.raises(ValueError, match="Reopen"):
                await series.remove(parent, str(pages[0]), True)
            await series.set_complete(parent, False, True)
            await daemon.store.review_add_tag(parent, "later", True)
            assert not (await series.remove(parent, str(pages[1]), True))["dissolved"]
            assert (await daemon.store.portal_item(parent, True))["name"] == "0.png"
            assert set((await daemon.store.portal_item(parent, True))["tags"]) == {
                "meta_series",
                "page_0",
                "later",
            }
            assert (await series.remove(parent, str(pages[0]), True))["dissolved"]
            assert not (await daemon.store.portal_item(parent, True))["found"]
            assert set((await daemon.store.portal_item(str(pages[0])))["tags"]) == {
                "page_0"
            }
            assert set(
                (await daemon.store.portal_item(str(pages[1]), True))["tags"]
            ) == {
                "page_1",
                "later",
            }
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_series_inherits_collection_without_changing_original_membership(daemon):
    async def run():
        await daemon.initialize()
        try:
            page = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,size_bytes,classification,archived_at)
                       VALUES (%s,'file','page.png',%s,1,'unknown',now())""",
                    (page, "a" * 64),
                )
            collection = (await daemon.store.portal_collection_create("Original"))["id"]
            await daemon.store.portal_collection_change(collection, str(page), True)
            series = daemon.store.series
            parent = (await series.create(str(page)))["series_id"]
            listing = await daemon.store.portal_list(collection_id=collection)
            assert [item["id"] for item in listing["items"]] == [parent]
            collections = await daemon.store.portal_collections(item_id=parent)
            assert next(
                entry
                for entry in collections["collections"]
                if entry["id"] == collection
            )["contains_item"]
            await daemon.store.portal_collection_change(collection, parent, False)
            assert not (await daemon.store.portal_list(collection_id=collection))[
                "items"
            ]
            await daemon.store.portal_collection_change(collection, parent, True)
            assert (
                len((await daemon.store.portal_list(collection_id=collection))["items"])
                == 1
            )
            await series.remove(parent, str(page))
            listing = await daemon.store.portal_list(collection_id=collection)
            assert [item["id"] for item in listing["items"]] == [str(page)]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_series_privacy_applies_to_face_review_and_tag_counts(daemon):
    async def run():
        await daemon.initialize()
        try:
            pages = [uuid.uuid4(), uuid.uuid4()]
            face = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                for index, page in enumerate(pages):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,1,%s,now())""",
                        (
                            page,
                            f"face-{index}.png",
                            str(index) * 64,
                            "nsfw" if index else "unknown",
                        ),
                    )
                await daemon.store._add_tags(conn, pages[0], ["hidden_face"], "user")
                await conn.execute(
                    """INSERT INTO faces(id,item_id,ordinal,box,embedding,status)
                       VALUES (%s,%s,0,ARRAY[0.0,0.0,1.0,1.0],ARRAY[]::real[],'pending')""",
                    (face, pages[0]),
                )
            parent = (await daemon.store.series.create(str(pages[0])))["series_id"]
            await daemon.store.series.add(parent, str(pages[1]), True)
            assert not (await daemon.faces.gallery())["faces"]
            assert not (await daemon.faces.review_item())["found"]
            assert not (await daemon.faces.assign(str(face), "Hidden"))["found"]
            assert not (await daemon.faces.remove(str(face)))["found"]
            assert not (await daemon.store.portal_tags())["tags"]
            gallery = (await daemon.faces.gallery(include_nsfw=True))["faces"]
            assert gallery[0]["item_id"] == parent
            review = await daemon.faces.review_item(include_nsfw=True)
            assert review["item_id"] == parent
            assert (await daemon.faces.assign(str(face), "Hidden", True))["found"]
            assert (await daemon.store.search("Hidden", True))["items"][0][
                "id"
            ] == parent
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_deduplication_preserves_existing_series_page(daemon):
    async def run():
        await daemon.initialize()
        try:
            original, page = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,size_bytes,classification,archived_at,created_at)
                       VALUES (%s,'file','older.png',%s,1,'nsfw',now(),now()-interval '1 day'),
                              (%s,'file','page.png',%s,1,'unknown',now(),now())""",
                    (original, "a" * 64, page, "a" * 64),
                )
                await daemon.store._add_tags(conn, original, ["inherited"], "user")
            parent = (await daemon.store.series.create(str(page)))["series_id"]
            async with await daemon.store.connect() as conn:
                assert await daemon.store._deduplicate_file(conn, original) == page
            assert not (await daemon.store.portal_item(parent))["found"]
            detail = await daemon.store.portal_item(parent, True)
            assert "inherited" in detail["tags"]
            assert (await daemon.store.series.get(parent, True))["pages"][0][
                "id"
            ] == str(page)
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_series_preserves_pending_page_reviews_and_conflicts(daemon):
    async def run():
        await daemon.initialize()
        try:
            page = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,size_bytes,classification,archived_at)
                       VALUES (%s,'file','page.png',%s,1,'unknown',now())""",
                    (page, "a" * 64),
                )
                await daemon.store._add_tags(conn, page, ["proposed"], "model")
                await daemon.store._add_review(conn, page, "tag", "proposed", "model")
                await conn.execute(
                    """INSERT INTO tag_conflicts
                       (item_id,incoming,source,candidates,review_needed)
                       VALUES (%s,'racecar','model',ARRAY['race_car','racecar'],true)""",
                    (page,),
                )
            parent = (await daemon.store.series.create(str(page)))["series_id"]
            review = await daemon.store.review_item(parent)
            assert [entry["suggestion"] for entry in review["suggestions"]] == [
                "proposed"
            ]
            assert [entry["incoming"] for entry in review["tag_conflicts"]] == [
                "racecar"
            ]
            await daemon.store.review_finish(parent, [review["suggestions"][0]["id"]])
            assert "proposed" not in (await daemon.store.portal_item(parent))["tags"]
            async with await daemon.store.connect() as conn:
                await daemon.store._add_tags(conn, page, ["later_review"], "model")
                await daemon.store._add_review(
                    conn, page, "tag", "later_review", "model"
                )
                await conn.execute(
                    """INSERT INTO tag_conflicts
                       (item_id,incoming,source,candidates)
                       VALUES (%s,'newtag','model',ARRAY['new_tag','n_ewtag'])""",
                    (page,),
                )
            review = await daemon.store.review_item(parent)
            assert [entry["suggestion"] for entry in review["suggestions"]] == [
                "later_review"
            ]
            assert {entry["incoming"] for entry in review["tag_conflicts"]} == {
                "racecar",
                "newtag",
            }
            assert (await daemon.store.series.dissolve(parent, True))["found"]
            original = await daemon.store.review_item(str(page))
            assert {entry["suggestion"] for entry in original["suggestions"]} == {
                "proposed",
                "later_review",
            }
            assert len(original["tag_conflicts"]) == 2
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_concurrent_series_creation_does_not_duplicate_a_page(daemon):
    async def run():
        await daemon.initialize()
        try:
            page = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,size_bytes,classification,archived_at)
                       VALUES (%s,'file','page.png',%s,1,'unknown',now())""",
                    (page, "a" * 64),
                )
            results = await asyncio.gather(
                daemon.store.series.create(str(page)),
                daemon.store.series.create(str(page)),
            )
            assert sorted(result["found"] for result in results) == [False, True]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_concurrent_series_additions_cannot_share_a_page(daemon):
    async def run():
        await daemon.initialize()
        try:
            pages = [uuid.uuid4() for _ in range(3)]
            async with await daemon.store.connect() as conn:
                for index, page in enumerate(pages):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,1,'unknown',now())""",
                        (page, f"{index}.png", str(index) * 64),
                    )
            parents = [
                (await daemon.store.series.create(str(page)))["series_id"]
                for page in pages[:2]
            ]
            results = await asyncio.gather(
                *(daemon.store.series.add(parent, str(pages[2])) for parent in parents)
            )
            assert sorted(result["found"] for result in results) == [False, True]
            counts = [
                len((await daemon.store.series.get(parent))["pages"])
                for parent in parents
            ]
            assert sum(counts) == 3
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_series_creation_serializes_with_trash_and_tagging(daemon):
    async def run():
        await daemon.initialize()
        try:
            pages = [uuid.uuid4() for _ in range(2)]
            async with await daemon.store.connect() as conn:
                for index, page in enumerate(pages):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,1,'unknown',now())""",
                        (page, f"{index}.png", str(index) * 64),
                    )
            created, trashed = await asyncio.gather(
                daemon.store.series.create(str(pages[0])),
                daemon.store.review_trash(str(pages[0])),
            )
            assert created["found"] != trashed["found"]
            if created["found"]:
                assert trashed["blocked_by_series"]
                assert (await daemon.store.series.get(created["series_id"]))["found"]
            else:
                assert (await daemon.store.trash_list())["items"][0]["id"] == str(
                    pages[0]
                )
            created, tagged = await asyncio.gather(
                daemon.store.series.create(str(pages[1])),
                daemon.store.review_add_tag(str(pages[1]), "concurrent_tag"),
            )
            assert created["found"]
            if tagged["found"]:
                assert (
                    "concurrent_tag"
                    in (await daemon.store.portal_item(created["series_id"]))["tags"]
                )
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_similar_results_show_only_visible_series_parent(daemon):
    async def run():
        await daemon.initialize()
        try:
            target, page, adult_page = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                for index, item in enumerate((target, page, adult_page)):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,1,%s,now())""",
                        (
                            item,
                            f"{index}.png",
                            str(index) * 64,
                            "nsfw" if index == 2 else "unknown",
                        ),
                    )
                    await conn.execute(
                        "INSERT INTO image_fingerprints(item_id,dhash) VALUES (%s,%s)",
                        (item, "0" * 64),
                    )
            parent = (await daemon.store.series.create(str(page)))["series_id"]
            assert [
                item["id"]
                for item in (await daemon.store.similar(str(target)))["items"]
            ] == [parent]
            assert (await daemon.store.similar(parent))["found"]
            assert not (await daemon.store.similar(str(page)))["found"]
            await daemon.store.series.add(parent, str(adult_page), True)
            assert not (await daemon.store.similar(str(target)))["items"]
            assert [
                item["id"]
                for item in (await daemon.store.similar(str(target), True))["items"]
            ] == [parent]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_text_series_reads_edits_and_restores_members(daemon):
    async def run():
        await daemon.initialize()
        try:
            first, second = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                for item, name, content in (
                    (first, "First story", "first words"),
                    (second, "Second story", "second uniquephrase"),
                ):
                    await conn.execute(
                        """INSERT INTO items
                           (id,kind,name,content,classification,archived_at)
                           VALUES (%s,'text',%s,%s,'unknown',now())""",
                        (item, name, content),
                    )
                    await conn.execute(
                        "INSERT INTO text_documents(item_id,author) VALUES (%s,%s)",
                        (item, f"{name} author"),
                    )
                    await conn.execute(
                        "INSERT INTO text_pages(item_id,ordinal,content) VALUES (%s,0,%s)",
                        (item, content),
                    )
            text_collection = (
                await daemon.store.portal_collection_create("Reading", "text")
            )["id"]
            await daemon.store.portal_collection_change(
                text_collection, str(second), True, item_kind="text"
            )
            parent = (await daemon.store.series.create(str(first)))["series_id"]
            assert (await daemon.store.series.add(parent, str(second)))["found"]
            assert [
                item["id"]
                for item in (await daemon.store.portal_list(item_kind="text"))["items"]
            ] == [parent]
            assert not (await daemon.store.portal_list(item_kind="media"))["items"]
            assert (
                await daemon.store.portal_list(query="uniquephrase", item_kind="text")
            )["total"] == 1
            assert (
                await daemon.store.portal_list(
                    query="Second story author", item_kind="text"
                )
            )["total"] == 1
            assert (
                await daemon.store.portal_list(
                    collection_id=text_collection, item_kind="text"
                )
            )["items"][0]["id"] == parent
            assert not (await daemon.store.portal_text_read(str(second)))["found"]
            aggregate = await daemon.store.portal_text_read(parent)
            assert aggregate["pages"] == 2
            assert (
                "first words" in aggregate["content"]
                and "second uniquephrase" in aggregate["content"]
            )
            read = await daemon.store.portal_text_read(parent, page=1)
            assert read["content"] == "second uniquephrase"
            assert (
                await daemon.store.portal_text_update(
                    parent,
                    page=1,
                    text="fixed",
                    edit_start=7,
                    edit_delete=12,
                    revision=read["revision"],
                )
            )["found"]
            assert (await daemon.store.portal_text_read(parent, page=1))[
                "content"
            ] == "second fixed"
            assert (
                await daemon.store.portal_text_update(
                    parent,
                    page=1,
                    text="stale",
                    edit_start=0,
                    edit_delete=1,
                    revision=read["revision"],
                )
            )["conflict"]
            await daemon.store.portal_text_update(parent, item_title="Edited title")
            await daemon.store.series.reorder(parent, [str(second), str(first)])
            assert (await daemon.store.portal_item(parent))["name"] == "Edited title"
            assert (await daemon.store.portal_text_read(parent, page=0))[
                "content"
            ] == "second fixed"
            await daemon.store.series.remove(parent, str(second))
            assert (await daemon.store.portal_item(parent))["name"] == "Edited title"
            assert (await daemon.store.series.dissolve(parent, True))["found"]
            assert (await daemon.store.portal_text_read(str(second), page=0))[
                "content"
            ] == "second fixed"
            assert (
                await daemon.store.portal_list(
                    collection_id=text_collection, item_kind="text"
                )
            )["items"][0]["id"] == str(second)
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_text_series_review_accepts_empty_cover_content(daemon):
    async def run():
        await daemon.initialize()
        try:
            page = uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,classification,archived_at)
                       VALUES (%s,'text','Empty','unknown',now())""",
                    (page,),
                )
                await daemon.store._add_review(conn, page, "tag", "example", "model")
            parent = (await daemon.store.series.create(str(page)))["series_id"]
            assert (await daemon.store.review_item(parent))["excerpt"] == ""
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("first_kind", ["file", "text"])
def test_mixed_series_preserves_both_libraries_and_collections(daemon, first_kind):
    async def run():
        await daemon.initialize()
        try:
            image, text = uuid.uuid4(), uuid.uuid4()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,sha256,classification,archived_at)
                       VALUES (%s,'file','cover.png',%s,'unknown',now())""",
                    (image, "a" * 64),
                )
                await conn.execute(
                    """INSERT INTO items
                       (id,kind,name,content,classification,archived_at)
                       VALUES (%s,'text','Story','secret words','unknown',now())""",
                    (text,),
                )
                await conn.execute(
                    "INSERT INTO text_documents(item_id,author) VALUES (%s,'Writer')",
                    (text,),
                )
                await conn.execute(
                    "INSERT INTO text_pages(item_id,ordinal,content) VALUES (%s,0,'secret words')",
                    (text,),
                )
            media_collection = (
                await daemon.store.portal_collection_create("Media", "media")
            )["id"]
            text_collection = (
                await daemon.store.portal_collection_create("Text", "text")
            )["id"]
            await daemon.store.portal_collection_change(
                media_collection, str(image), True, item_kind="media"
            )
            await daemon.store.portal_collection_change(
                text_collection, str(text), True, item_kind="text"
            )
            first, second = (image, text) if first_kind == "file" else (text, image)
            series = daemon.store.series
            parent = (await series.create(str(first)))["series_id"]
            assert (await series.add(parent, str(second)))["found"]
            detail = await daemon.store.portal_item(parent)
            assert detail["has_text"] and detail["has_media"]
            assert (await daemon.store.portal_blob(parent))["kind"] == first_kind
            assert parent in [
                item["id"]
                for item in (await series.list_open(item_kind="text"))["items"]
            ]
            for kind, collection in (
                ("media", media_collection),
                ("text", text_collection),
            ):
                items = await daemon.store.portal_list(
                    item_kind=kind, collection_id=collection
                )
                assert [item["id"] for item in items["items"]] == [parent]
                collections = await daemon.store.portal_collections(
                    item_id=parent, item_kind=kind
                )
                assert next(
                    entry
                    for entry in collections["collections"]
                    if entry["id"] == collection
                )["contains_item"]
            direct_collection = (
                await daemon.store.portal_collection_create("Series only", "text")
            )["id"]
            assert (
                await daemon.store.portal_collection_change(
                    direct_collection, parent, True, item_kind="text"
                )
            )["found"]
            read = await daemon.store.portal_text_read(parent, page=0)
            assert read["content"] == "secret words"
            assert read["author"] == "Writer"
            assert (await daemon.store.portal_text_update(parent, item_title="Edited"))[
                "found"
            ]
            assert (await daemon.store.portal_text_read(parent, page=0))[
                "title"
            ] == "Edited"
            assert (await daemon.store.portal_list(query="Edited", item_kind="text"))[
                "items"
            ][0]["id"] == parent
            assert (
                await daemon.store.portal_text_update(
                    parent, page=0, text="corrected words"
                )
            )["found"]
            assert (await daemon.store.portal_text_read(parent, page=0))[
                "content"
            ] == "corrected words"
            assert (await series.reorder(parent, [str(second), str(first)]))["found"]
            assert (await daemon.store.portal_blob(parent))["kind"] != first_kind
            assert (await daemon.store.portal_text_read(parent, page=0))[
                "title"
            ] == "Edited"
            assert (await daemon.store.portal_text_read(parent, page=0))[
                "content"
            ] == "corrected words"
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s", (text,)
                )
            assert not (await daemon.store.portal_list(item_kind="media"))["items"]
            assert not (await daemon.store.portal_list(item_kind="text"))["items"]
            assert not (await daemon.store.portal_text_read(parent))["found"]
            assert not (await daemon.store.portal_blob(str(image)))["found"]
            await series.remove(parent, str(text), True)
            collections = await daemon.store.portal_collections(
                item_id=parent, item_kind="text", include_nsfw=True
            )
            direct = next(
                value
                for value in collections["collections"]
                if value["id"] == direct_collection
            )
            assert direct["item_count"] == 0
            assert not direct["contains_item"]
            assert (await series.dissolve(parent, True, True))["found"]
            assert (
                await daemon.store.portal_text_read(
                    str(text), page=0, include_nsfw=True
                )
            )["content"] == "corrected words"
        finally:
            await daemon.shutdown()

    asyncio.run(run())

import asyncio
import hashlib
import io
import uuid
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from test_canalave import daemon

from cylibrarian.duplicates import image_signature, same_image


def photograph():
    pixels = np.random.default_rng(42).integers(0, 256, (600, 800, 3), dtype=np.uint8)
    image = Image.fromarray(pixels).filter(ImageFilter.GaussianBlur(2))
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, 370, 480), fill="#3468ad")
    draw.ellipse((300, 180, 680, 550), fill="#cc7733")
    draw.line((0, 600, 800, 0), fill="white", width=5)
    return image


def encoded(image, format="JPEG", **options):
    output = io.BytesIO()
    image.save(output, format=format, **options)
    return output.getvalue()


def test_reencoded_and_resized_images_match_but_lookalikes_do_not(tmp_path):
    image = photograph()
    paths = [tmp_path / str(index) for index in range(5)]
    paths[0].write_bytes(encoded(image, quality=96))
    paths[1].write_bytes(encoded(image, quality=72))
    paths[2].write_bytes(encoded(image.resize((640, 480)), "WEBP", quality=90))
    altered = image.copy()
    ImageDraw.Draw(altered).rectangle((310, 210, 390, 290), fill="black")
    paths[3].write_bytes(encoded(altered, quality=96))
    paths[4].write_bytes(encoded(image.crop((25, 0, 775, 600)), quality=96))
    signatures = [image_signature(path) for path in paths]
    assert same_image(signatures[0], signatures[1])
    assert same_image(signatures[0], signatures[2])
    assert not same_image(signatures[0], signatures[3])
    assert not same_image(signatures[0], signatures[4])


def test_flat_and_animated_images_are_not_auto_merged(tmp_path):
    path = tmp_path / "image"
    path.write_bytes(encoded(Image.new("RGB", (200, 200), "blue")))
    assert image_signature(path) is None
    photograph().save(
        path, format="GIF", save_all=True, append_images=[photograph().rotate(90)]
    )
    assert image_signature(path) is None


def test_ingest_and_historical_dedup_preserve_variants_and_mobile_deletion(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = photograph()
            payloads = [encoded(image, quality=96), encoded(image, quality=72)]
            digests = [hashlib.sha256(payload).hexdigest() for payload in payloads]
            jobs = []
            for index, payload in enumerate(payloads):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(payload)
                job = await daemon.submit(
                    "file", stage["token"], f"{index}.jpg", bool(index), {}
                )
                jobs.append(job)
                await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT id,classification FROM items WHERE kind='file'"
                )
                items = await cursor.fetchall()
                assert len(items) == 1
                target = str(items[0]["id"])
                assert items[0]["classification"] == "nsfw"
                cursor = await conn.execute(
                    "SELECT sha256 FROM file_variants WHERE item_id=%s", (target,)
                )
                assert {row["sha256"] for row in await cursor.fetchall()} == set(
                    digests
                )
                assert await daemon.inbox._mobile_found(conn, digests[1], "Mom")
                cursor = await conn.execute(
                    "SELECT contributor FROM item_contributors WHERE item_id=%s",
                    (target,),
                )
                assert "Mom" in {row["contributor"] for row in await cursor.fetchall()}
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM sources WHERE item_id=%s", (target,)
                )
                assert (await cursor.fetchone())["n"] == 2
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM item_cleanup_backups WHERE target_id=%s",
                    (target,),
                )
                assert (await cursor.fetchone())["n"] == 1
            for digest in digests:
                assert (daemon.root / "blobs" / digest[:2] / digest).exists()
            assert (await daemon.store.review_trash(target, True))["found"]
            assert (await daemon.store.review_delete(target, True, True))["found"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute("SELECT sha256 FROM mobile_deleted_files")
                assert set(digests) <= {
                    row["sha256"] for row in await cursor.fetchall()
                }
            # Existing archives are indexed in resumable one-item maintenance transactions.
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_bytes(payloads[0])
            await daemon.submit("file", stage["token"], "historical.jpg", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute("DELETE FROM duplicate_signatures")
            assert await daemon.store.deduplicate_next()
            assert not await daemon.store.deduplicate_next()
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_historical_reencodings_merge_and_parallel_uploads_do_not_duplicate(daemon):
    async def run():
        await daemon.initialize()
        try:
            image = photograph()
            payloads = [encoded(image, quality=96), encoded(image, quality=72)]
            async with await daemon.store.connect() as conn:
                for payload in payloads:
                    digest = hashlib.sha256(payload).hexdigest()
                    blob = daemon.root / "blobs" / digest[:2] / digest
                    blob.parent.mkdir(exist_ok=True)
                    blob.write_bytes(payload)
                    await conn.execute(
                        """INSERT INTO items(id,kind,name,sha256,size_bytes,archived_at,classification)
                           VALUES (%s,'file','old.jpg',%s,%s,now(),'unknown')""",
                        (uuid.uuid4(), digest, len(payload)),
                    )
            while await daemon.store.deduplicate_next():
                pass
            for index, payload in enumerate(payloads):
                stage = await daemon.prepare_upload()
                Path(stage["path"]).write_bytes(payload)
                await daemon.submit(
                    "file", stage["token"], f"copy{index}.jpg", False, {}
                )
            await asyncio.wait_for(
                asyncio.gather(
                    daemon.store.process_next(), daemon.store.process_next()
                ),
                20,
            )
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM items WHERE kind='file'"
                )
                assert (await cursor.fetchone())["n"] == 1
                cursor = await conn.execute("SELECT count(*) AS n FROM file_variants")
                assert (await cursor.fetchone())["n"] == 2
        finally:
            await daemon.shutdown()

    asyncio.run(run())

"""Local face records and owner review."""

import asyncio
import base64
import io
import math
import re
import uuid
import warnings
from pathlib import Path

from PIL import Image, ImageOps

from .tagger import image_preview


class Faces:
    def __init__(self, store):
        self.store = store

    async def add(self, item_id, box, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if (
            type(include_nsfw) is not bool
            or not isinstance(box, list)
            or len(box) != 4
            or any(
                type(value) not in (int, float) or not math.isfinite(value)
                for value in box
            )
        ):
            raise ValueError("Invalid face box")
        x, y, width, height = box
        if (
            x < 0
            or y < 0
            or width <= 0
            or height <= 0
            or x + width > 1
            or y + height > 1
        ):
            raise ValueError("Invalid face box")
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """SELECT sha256 FROM items WHERE id=%s AND kind='file'
                   AND trashed_at IS NULL
                   AND archived_at IS NOT NULL AND (classification != 'nsfw' OR %s)
                   FOR NO KEY UPDATE""",
                (item_id, include_nsfw),
            )
            item = await cur.fetchone()
            if not item or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"] or ""):
                return {"found": False}
            digest = item["sha256"]
            try:
                await asyncio.to_thread(
                    self._preview,
                    self.store.root / "blobs" / digest[:2] / digest,
                    box,
                )
            except (
                OSError,
                ValueError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ):
                return {"found": False}
            face_id = uuid.uuid4()
            # Negative ordinals and empty embeddings keep manual boxes separate from detections.
            await conn.execute(
                """INSERT INTO faces (id,item_id,ordinal,box,embedding,status)
                   SELECT %s,%s,LEAST(COALESCE(min(ordinal),0),0)-1,%s,
                          ARRAY[]::real[],'pending' FROM faces WHERE item_id=%s""",
                (face_id, item_id, box, item_id),
            )
            return {"found": True, "face_id": str(face_id)}

    async def record(self, conn, item_id, faces):
        cur = await conn.execute("""SELECT person_id, embedding FROM faces
               WHERE status='confirmed' AND person_id IS NOT NULL""")
        references = await cur.fetchall()
        for ordinal, face in enumerate(faces):
            scores = {}
            for ref in references:
                if len(face["embedding"]) != len(ref["embedding"]):
                    continue
                score = sum(a * b for a, b in zip(face["embedding"], ref["embedding"]))
                if math.isfinite(score):
                    scores[ref["person_id"]] = max(
                        score, scores.get(ref["person_id"], -1)
                    )
            ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
            candidate, score = (
                ranked[0] if ranked and ranked[0][1] >= 0.363 else (None, None)
            )
            second = ranked[1][1] if len(ranked) > 1 else -1
            automatic = (
                candidate is not None and score >= 0.65 and score - second >= 0.1
            )
            await conn.execute(
                """INSERT INTO faces (id,item_id,ordinal,box,embedding,person_id,
                                      candidate_id,similarity,status)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (item_id,ordinal) DO NOTHING""",
                (
                    uuid.uuid4(),
                    item_id,
                    ordinal,
                    face["box"],
                    face["embedding"],
                    candidate if automatic else None,
                    candidate,
                    score,
                    "automatic" if automatic else "pending",
                ),
            )

    async def review_item(
        self, excluded=(), include_nsfw=False, include_assigned=False
    ):
        if (
            not isinstance(excluded, (list, tuple))
            or type(include_nsfw) is not bool
            or type(include_assigned) is not bool
        ):
            raise ValueError("Invalid face review")
        excluded = [str(uuid.UUID(value)) for value in excluded]
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """SELECT f.id, f.item_id, f.box, f.status, f.similarity,
                          i.sha256, i.name, p.name AS suggested
                   FROM faces f JOIN items i ON i.id=f.item_id
                   LEFT JOIN people p ON p.id=coalesce(f.person_id,f.candidate_id)
                   WHERE (f.status='pending' OR (%s AND f.status IN ('automatic','confirmed')))
                     AND i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                     AND NOT (f.id=ANY(%s::uuid[]))
                   ORDER BY (f.status='pending') DESC, f.created_at, f.id LIMIT 1""",
                (include_assigned, include_nsfw, excluded),
            )
            face = await cur.fetchone()
        if not face:
            return {"found": False}
        digest = face["sha256"]
        try:
            preview = await asyncio.to_thread(
                self._preview,
                self.store.root / "blobs" / digest[:2] / digest,
                face["box"],
                face["name"],
            )
        except (
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ):
            preview = None
        return {
            "found": True,
            "face_id": str(face["id"]),
            "item_id": str(face["item_id"]),
            "name": face["name"],
            "suggested": face["suggested"],
            "status": face["status"],
            "preview": preview,
        }

    @staticmethod
    def _preview(path, box, name=""):
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            if Path(name).suffix.lower() in {".crw", ".svg"}:
                preview = image_preview(path, name)
                source = io.BytesIO(base64.b64decode(preview[1]))
            else:
                source = path
            with Image.open(source) as image:
                image = ImageOps.exif_transpose(image)
                width, height = image.size
                x, y, w, h = box
                left = max(0, min(width, int(x * width)))
                top = max(0, min(height, int(y * height)))
                right = max(0, min(width, int((x + w) * width)))
                bottom = max(0, min(height, int((y + h) * height)))
                if right <= left or bottom <= top:
                    raise ValueError("Invalid face bounds")
                image = image.crop((left, top, right, bottom)).convert("RGB")
                image.thumbnail((512, 512))
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=85)
                return output.getvalue()

    async def assign(self, face_id, name, include_nsfw=False):
        face_id = uuid.UUID(face_id)
        if not isinstance(name, str) or type(include_nsfw) is not bool:
            raise ValueError("Invalid face name")
        name = " ".join(name.split())
        if not 1 <= len(name) <= 64 or not name.isprintable():
            raise ValueError("Invalid face name")
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                "SELECT item_id FROM faces WHERE id=%s", (face_id,)
            )
            face = await cur.fetchone()
            if not face:
                return {"found": False}
            cur = await conn.execute(
                "SELECT id FROM items WHERE id=%s AND trashed_at IS NULL AND (classification != 'nsfw' OR %s) FOR SHARE",
                (face["item_id"], include_nsfw),
            )
            if not await cur.fetchone():
                return {"found": False}
            cur = await conn.execute(
                """INSERT INTO people (id,name) VALUES (%s,%s)
                   ON CONFLICT (lower(name)) DO UPDATE SET name=people.name RETURNING id""",
                (uuid.uuid4(), name),
            )
            person = await cur.fetchone()
            await conn.execute(
                """UPDATE faces SET person_id=%s, candidate_id=%s, status='confirmed'
                   WHERE id=%s""",
                (person["id"], person["id"], face_id),
            )
        return {"found": True}

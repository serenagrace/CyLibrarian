"""Local face records and owner review."""

import asyncio
import base64
import io
import math
import re
import uuid
import warnings
from pathlib import Path

import psycopg
from PIL import Image, ImageOps

from .tagger import image_preview

GALLERY_PAGE_SIZE = 20


class Faces:
    def __init__(self, store):
        self.store = store
        self._match_revision = 0
        self._scan_revision = -1
        self._scan_after = None
        self._scan_complete = False

    @staticmethod
    async def lock(conn):
        # Transactions needing item locks must acquire them before this lock.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(%s,%s)", (0x43794C69, 0x46616365)
        )

    @staticmethod
    async def references(conn):
        cur = await conn.execute("""SELECT f.person_id,f.embedding FROM faces f
           WHERE f.status='confirmed' AND f.person_id IS NOT NULL
             AND array_length(f.embedding,1)>0
           UNION ALL
           SELECT anchor.person_id,anchor.embedding FROM (
             SELECT DISTINCT ON (f.person_id) f.person_id,f.embedding
             FROM faces f JOIN people p ON p.id=f.person_id
             WHERE p.name IS NULL AND array_length(f.embedding,1)>0
             ORDER BY f.person_id,f.created_at,f.id
           ) anchor""")
        return await cur.fetchall()

    @staticmethod
    def match(embedding, references, exclude=None):
        scores = {}
        for ref in references:
            if ref["person_id"] == exclude or len(embedding) != len(ref["embedding"]):
                continue
            score = sum(a * b for a, b in zip(embedding, ref["embedding"]))
            if math.isfinite(score):
                scores[ref["person_id"]] = max(score, scores.get(ref["person_id"], -1))
        ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)
        candidate, score = (
            ranked[0] if ranked and ranked[0][1] >= 0.363 else (None, None)
        )
        second = ranked[1][1] if len(ranked) > 1 else -1
        automatic = candidate is not None and score >= 0.65 and score - second >= 0.1
        return candidate, score, automatic

    def rematch(self):
        self._match_revision += 1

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
                """SELECT sha256 FROM items i WHERE id=%s AND kind='file'
                   AND trashed_at IS NULL
                   AND archived_at IS NOT NULL AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (
                     SELECT 1 FROM series_members sm JOIN items p ON p.id=sm.series_id
                     WHERE sm.item_id=i.id AND p.classification='nsfw' AND NOT %s)
                   FOR NO KEY UPDATE""",
                (item_id, include_nsfw, include_nsfw),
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
        if not faces:
            return
        await self.lock(conn)
        references = await self.references(conn)
        for ordinal, face in enumerate(faces):
            candidate, score, automatic = self.match(face["embedding"], references)
            person = candidate
            if not automatic:
                person = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO people (id,name) VALUES (%s,NULL)", (person,)
                )
            cur = await conn.execute(
                """INSERT INTO faces (id,item_id,ordinal,box,embedding,person_id,
                                      candidate_id,similarity,status)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (item_id,ordinal) DO NOTHING RETURNING id""",
                (
                    uuid.uuid4(),
                    item_id,
                    ordinal,
                    face["box"],
                    face["embedding"],
                    person,
                    candidate,
                    score,
                    "automatic" if automatic else "pending",
                ),
            )
            if not automatic:
                if await cur.fetchone():
                    references.append(
                        {"person_id": person, "embedding": face["embedding"]}
                    )
                else:
                    await conn.execute("DELETE FROM people WHERE id=%s", (person,))

    async def reconcile_batch(self, limit=64):
        if self._scan_revision != self._match_revision:
            self._scan_after = None
            self._scan_complete = False
            self._scan_revision = self._match_revision
        if self._scan_complete:
            return False
        revision = self._scan_revision
        async with await self.store.connect() as conn:
            await self.lock(conn)
            references = await self.references(conn)
            cur = await conn.execute(
                """SELECT f.id,f.created_at,f.embedding,f.person_id,p.name AS person_name
                   FROM faces f LEFT JOIN people p ON p.id=f.person_id
                   WHERE f.status='pending' AND array_length(f.embedding,1)>0
                     AND (%s::timestamptz IS NULL OR (f.created_at,f.id)>(%s,%s::uuid))
                   ORDER BY f.created_at,f.id LIMIT %s FOR UPDATE OF f""",
                (
                    self._scan_after[0] if self._scan_after else None,
                    self._scan_after[0] if self._scan_after else None,
                    self._scan_after[1] if self._scan_after else None,
                    limit,
                ),
            )
            rows = await cur.fetchall()
            for face in rows:
                person = face["person_id"]
                candidate, score, automatic = self.match(
                    face["embedding"], references, person
                )
                if person is None:
                    if automatic:
                        await conn.execute(
                            """UPDATE faces SET person_id=%s,candidate_id=%s,similarity=%s,
                               status='automatic' WHERE id=%s AND status='pending'""",
                            (candidate, candidate, score, face["id"]),
                        )
                    else:
                        person = uuid.uuid4()
                        await conn.execute(
                            "INSERT INTO people (id,name) VALUES (%s,NULL)", (person,)
                        )
                        await conn.execute(
                            """UPDATE faces SET person_id=%s,candidate_id=%s,similarity=%s
                               WHERE id=%s AND status='pending'""",
                            (person, candidate, score, face["id"]),
                        )
                        references.append(
                            {"person_id": person, "embedding": face["embedding"]}
                        )
                elif face["person_name"] is None and automatic:
                    await self._merge(conn, person, candidate)
                    for ref in references:
                        if ref["person_id"] == person:
                            ref["person_id"] = candidate
                elif face["person_name"] is None:
                    await conn.execute(
                        "UPDATE faces SET candidate_id=%s,similarity=%s WHERE id=%s",
                        (candidate, score, face["id"]),
                    )
        if self._match_revision == revision:
            if rows:
                self._scan_after = (rows[-1]["created_at"], rows[-1]["id"])
            if len(rows) < limit:
                self._scan_complete = True
        return bool(rows)

    @staticmethod
    async def _merge(conn, source, target, confirm=False):
        await conn.execute(
            """UPDATE faces SET person_id=%s,
               status=CASE WHEN %s THEN 'confirmed'
                           WHEN status='pending' THEN 'automatic' ELSE status END
               WHERE person_id=%s""",
            (target, confirm, source),
        )
        await conn.execute(
            "UPDATE faces SET candidate_id=%s WHERE candidate_id=%s", (target, source)
        )
        await conn.execute("DELETE FROM people WHERE id=%s", (source,))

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
                """SELECT f.id, coalesce(sm.series_id,f.item_id) AS item_id,
                          f.box, f.status, f.similarity,
                          i.sha256, i.name, coalesce(candidate.name,p.name) AS suggested
                   FROM faces f JOIN items i ON i.id=f.item_id
                   LEFT JOIN series_members sm ON sm.item_id=i.id
                   LEFT JOIN items parent ON parent.id=sm.series_id
                   LEFT JOIN people p ON p.id=f.person_id
                   LEFT JOIN people candidate ON candidate.id=f.candidate_id
                   WHERE (f.status='pending' OR (%s AND f.status IN ('automatic','confirmed')))
                     AND i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                     AND (parent.classification IS DISTINCT FROM 'nsfw' OR %s)
                     AND NOT (f.id=ANY(%s::uuid[]))
                   ORDER BY (f.status='pending') DESC, f.created_at, f.id LIMIT 1""",
                (include_assigned, include_nsfw, include_nsfw, excluded),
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
    def _preview(path, box, name="", size=512):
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
                image.thumbnail((size, size))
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
                "SELECT item_id FROM faces WHERE id=%s",
                (face_id,),
            )
            face = await cur.fetchone()
            if not face:
                return {"found": False}
            cur = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm
                     JOIN items p ON p.id=sm.series_id WHERE sm.item_id=i.id
                     AND p.classification='nsfw' AND NOT %s) FOR SHARE""",
                (face["item_id"], include_nsfw, include_nsfw),
            )
            if not await cur.fetchone():
                return {"found": False}
            await self.lock(conn)
            cur = await conn.execute(
                """SELECT f.person_id,p.name AS person_name FROM faces f
                   LEFT JOIN people p ON p.id=f.person_id WHERE f.id=%s""",
                (face_id,),
            )
            face = await cur.fetchone()
            if not face:
                return {"found": False}
            cur = await conn.execute(
                """INSERT INTO people (id,name) VALUES (%s,%s)
                   ON CONFLICT (lower(name)) DO UPDATE SET name=people.name RETURNING id""",
                (uuid.uuid4(), name),
            )
            person = await cur.fetchone()
            if face["person_id"] and face["person_name"] is None:
                await self._merge(conn, face["person_id"], person["id"], confirm=True)
            await conn.execute(
                """UPDATE faces SET person_id=%s, candidate_id=%s, status='confirmed'
                   WHERE id=%s""",
                (person["id"], person["id"], face_id),
            )
        self.rematch()
        return {"found": True}

    async def gallery(
        self,
        query="",
        status="",
        offset=0,
        include_nsfw=False,
        nsfw_only=False,
        person_id=None,
        grouped=False,
    ):
        if (
            not isinstance(query, str)
            or len(query) > 64
            or status not in ("", "pending", "automatic", "confirmed")
            or type(offset) is not int
            or not 0 <= offset <= 1000000
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or type(grouped) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid face gallery filter")
        if person_id is not None:
            person_id = uuid.UUID(person_id)
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """WITH filtered AS (
                   SELECT f.id, f.created_at, coalesce(sm.series_id,f.item_id) AS item_id,
                          f.box, f.status, i.name, i.sha256,
                          p.id AS person_id, p.name AS person_name,
                          candidate.name AS suggested,
                          count(*) OVER (PARTITION BY coalesce(p.id,f.id)) AS group_count,
                          row_number() OVER (PARTITION BY coalesce(p.id,f.id)
                                             ORDER BY f.created_at DESC,f.id DESC) AS group_rank
                   FROM faces f JOIN items i ON i.id=f.item_id
                   LEFT JOIN series_members sm ON sm.item_id=i.id
                   LEFT JOIN items parent ON parent.id=sm.series_id
                   LEFT JOIN people p ON p.id=f.person_id
                   LEFT JOIN people candidate ON candidate.id=f.candidate_id
                   WHERE i.trashed_at IS NULL
                     AND (i.classification != 'nsfw' OR %s)
                     AND (parent.classification IS DISTINCT FROM 'nsfw' OR %s)
                     AND (NOT %s OR coalesce(parent.classification,i.classification) = 'nsfw')
                     AND (%s = '' OR f.status = %s)
                     AND (%s::uuid IS NULL OR p.id=%s::uuid)
                     AND position(lower(%s) IN
                         lower(coalesce(p.name, candidate.name, ''))) > 0)
                   SELECT * FROM filtered WHERE NOT %s OR group_rank=1
                   ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s""",
                (
                    include_nsfw,
                    include_nsfw,
                    nsfw_only,
                    status,
                    status,
                    person_id,
                    person_id,
                    query.strip(),
                    grouped,
                    GALLERY_PAGE_SIZE + 1,
                    offset,
                ),
            )
            rows = await cur.fetchall()

        async def make_item(row):
            preview = None
            digest = row["sha256"]
            if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
                try:
                    data = await asyncio.to_thread(
                        self._preview,
                        self.store.root / "blobs" / digest[:2] / digest,
                        row["box"],
                        row["name"],
                        160,
                    )
                    preview = base64.b64encode(data).decode("ascii")
                except (
                    OSError,
                    ValueError,
                    Image.DecompressionBombError,
                    Image.DecompressionBombWarning,
                ):
                    pass
            return {
                "face_id": str(row["id"]),
                "item_id": str(row["item_id"]),
                "name": row["name"],
                "person_id": str(row["person_id"]) if row["person_id"] else None,
                "person_name": row["person_name"],
                "group_count": row["group_count"],
                "suggested": row["suggested"],
                "status": row["status"],
                "preview": preview,
            }

        return {
            "faces": await asyncio.gather(
                *(make_item(row) for row in rows[:GALLERY_PAGE_SIZE])
            ),
            "more": len(rows) > GALLERY_PAGE_SIZE,
        }

    async def groups(
        self, query="", status="", offset=0, include_nsfw=False, nsfw_only=False
    ):
        return await self.gallery(
            query, status, offset, include_nsfw, nsfw_only, grouped=True
        )

    async def merge_people(self, source_id, target_id, include_nsfw=False):
        source_id, target_id = uuid.UUID(source_id), uuid.UUID(target_id)
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid face merge")
        async with await self.store.connect() as conn:
            await self.lock(conn)
            cur = await conn.execute(
                """SELECT p.id,p.name FROM people p WHERE p.id=ANY(%s::uuid[])
                   AND EXISTS (SELECT 1 FROM faces f JOIN items i ON i.id=f.item_id
                     WHERE f.person_id=p.id AND i.trashed_at IS NULL
                       AND (i.classification!='nsfw' OR %s)
                       AND NOT EXISTS (SELECT 1 FROM series_members sm
                         JOIN items root ON root.id=sm.series_id
                         WHERE sm.item_id=i.id AND root.classification='nsfw' AND NOT %s))
                   ORDER BY p.id FOR UPDATE""",
                ([source_id, target_id], include_nsfw, include_nsfw),
            )
            people = {row["id"]: row["name"] for row in await cur.fetchall()}
            if source_id not in people or target_id not in people:
                return {"found": False}
            if source_id == target_id:
                return {"found": True}
            source_name, target_name = people[source_id], people[target_id]
            await self._merge(conn, source_id, target_id, confirm=True)
            if source_name and not target_name:
                await conn.execute(
                    "UPDATE people SET name=%s WHERE id=%s", (source_name, target_id)
                )
        self.rematch()
        return {"found": True}

    async def rename_person(self, person_id, person_name, include_nsfw=False):
        person_id = uuid.UUID(person_id)
        if not isinstance(person_name, str) or type(include_nsfw) is not bool:
            raise ValueError("Invalid face name")
        person_name = " ".join(person_name.split())
        if not 1 <= len(person_name) <= 64 or not person_name.isprintable():
            raise ValueError("Invalid face name")
        try:
            async with await self.store.connect() as conn:
                await self.lock(conn)
                cur = await conn.execute(
                    """SELECT p.id FROM people p WHERE p.id=%s AND EXISTS (
                           SELECT 1 FROM faces f JOIN items i ON i.id=f.item_id
                           WHERE f.person_id=p.id AND i.trashed_at IS NULL
                             AND (i.classification != 'nsfw' OR %s)
                             AND NOT EXISTS (SELECT 1 FROM series_members sm
                               JOIN items root ON root.id=sm.series_id
                               WHERE sm.item_id=i.id AND root.classification='nsfw'
                                 AND NOT %s))
                       FOR UPDATE""",
                    (person_id, include_nsfw, include_nsfw),
                )
                if not await cur.fetchone():
                    return {"found": False}
                await conn.execute(
                    "UPDATE people SET name=%s WHERE id=%s", (person_name, person_id)
                )
                await conn.execute(
                    "UPDATE faces SET status='confirmed',candidate_id=%s WHERE person_id=%s",
                    (person_id, person_id),
                )
        except psycopg.errors.UniqueViolation:
            return {"found": True, "conflict": True}
        self.rematch()
        return {"found": True, "conflict": False}

    async def remove(self, face_id, include_nsfw=False):
        face_id = uuid.UUID(face_id)
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid face removal")
        async with await self.store.connect() as conn:
            await self.lock(conn)
            cur = await conn.execute(
                """DELETE FROM faces f USING items i
                   WHERE f.id=%s AND i.id=f.item_id AND i.trashed_at IS NULL
                     AND (i.classification != 'nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm
                       JOIN items root ON root.id=sm.series_id WHERE sm.item_id=i.id
                       AND root.classification='nsfw' AND NOT %s)
                   RETURNING f.id,f.person_id""",
                (face_id, include_nsfw, include_nsfw),
            )
            removed = await cur.fetchone()
            found = bool(removed)
            if removed and removed["person_id"]:
                await conn.execute(
                    """UPDATE faces SET status='pending' WHERE id=(
                         SELECT f.id FROM faces f JOIN people p ON p.id=f.person_id
                         WHERE p.id=%s AND p.name IS NULL
                           AND NOT EXISTS (SELECT 1 FROM faces existing
                             WHERE existing.person_id=p.id AND existing.status='pending')
                         ORDER BY f.created_at,f.id LIMIT 1)""",
                    (removed["person_id"],),
                )
        if found:
            self.rematch()
        return {"found": found}

"""Ordered archive series with independent page records."""

import uuid

SERIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    item_id uuid PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    complete boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS series_members (
    series_id uuid NOT NULL REFERENCES series(item_id) ON DELETE CASCADE,
    item_id uuid NOT NULL UNIQUE REFERENCES items(id),
    position integer NOT NULL,
    PRIMARY KEY (series_id, item_id),
    UNIQUE (series_id, position) DEFERRABLE INITIALLY DEFERRED,
    CHECK (series_id != item_id)
);
CREATE TABLE IF NOT EXISTS series_collection_overrides (
    series_id uuid NOT NULL REFERENCES series(item_id) ON DELETE CASCADE,
    collection_id uuid NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    included boolean NOT NULL,
    PRIMARY KEY (series_id, collection_id)
);
CREATE OR REPLACE FUNCTION canalave_series_deletion_requeue() RETURNS trigger AS $$
BEGIN
    INSERT INTO deletion_checks (item_id)
    SELECT i.id FROM items i JOIN analysis_jobs a ON a.item_id=i.id
    WHERE i.id=OLD.item_id AND i.kind='file' AND i.archived_at IS NOT NULL
      AND i.trashed_at IS NULL AND a.status='complete'
    ON CONFLICT (item_id) DO UPDATE SET status='queued',reason='',model='',
        error=NULL,next_attempt_at=now(),updated_at=now()
    WHERE deletion_checks.status <> 'kept';
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_deletion_requeue_trigger ON series_members;
CREATE TRIGGER canalave_series_deletion_requeue_trigger
    AFTER DELETE ON series_members FOR EACH ROW
    EXECUTE FUNCTION canalave_series_deletion_requeue();
CREATE OR REPLACE FUNCTION canalave_series_item_tag() RETURNS trigger AS $$
BEGIN
    PERFORM i.id FROM items i JOIN series_members sm ON sm.series_id=i.id
    WHERE sm.item_id=NEW.item_id FOR UPDATE OF i;
    INSERT INTO item_tags (item_id,tag_id,source,confidence)
    SELECT sm.series_id,NEW.tag_id,'series-import',NEW.confidence
    FROM series_members sm JOIN tags t ON t.id=NEW.tag_id
    WHERE sm.item_id=NEW.item_id AND replace(t.name,'_','') <> 'metaseries'
      AND NOT EXISTS (
          SELECT 1 FROM review_queue r WHERE r.item_id=sm.series_id
          AND r.kind='tag' AND r.source='user' AND r.status='rejected'
          AND r.suggestion=t.name
      )
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_item_tag_trigger ON item_tags;
CREATE TRIGGER canalave_series_item_tag_trigger
    AFTER INSERT ON item_tags FOR EACH ROW EXECUTE FUNCTION canalave_series_item_tag();
CREATE OR REPLACE FUNCTION canalave_series_item_tag_removed() RETURNS trigger AS $$
BEGIN
    PERFORM i.id FROM items i JOIN series_members sm ON sm.series_id=i.id
    WHERE sm.item_id=OLD.item_id FOR UPDATE OF i;
    DELETE FROM item_tags parent_tag
    USING series_members removed
    WHERE removed.item_id=OLD.item_id
      AND parent_tag.item_id=removed.series_id
      AND parent_tag.tag_id=OLD.tag_id AND parent_tag.source='series-import'
      AND NOT EXISTS (
          SELECT 1 FROM series_members remaining JOIN item_tags child_tag
          ON child_tag.item_id=remaining.item_id AND child_tag.tag_id=OLD.tag_id
          WHERE remaining.series_id=removed.series_id);
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_item_tag_removed_trigger ON item_tags;
CREATE TRIGGER canalave_series_item_tag_removed_trigger
    AFTER DELETE ON item_tags FOR EACH ROW EXECUTE FUNCTION canalave_series_item_tag_removed();
CREATE OR REPLACE FUNCTION canalave_series_review() RETURNS trigger AS $$
BEGIN
    IF NEW.status='pending' THEN
        PERFORM i.id FROM items i JOIN series_members sm ON sm.series_id=i.id
        WHERE sm.item_id=NEW.item_id FOR UPDATE OF i;
        INSERT INTO review_queue (item_id,kind,suggestion,source,status,confidence)
        SELECT sm.series_id,NEW.kind,NEW.suggestion,'series-import','pending',NEW.confidence
        FROM series_members sm WHERE sm.item_id=NEW.item_id
          AND (NEW.kind <> 'tag' OR replace(NEW.suggestion,'_','') <> 'metaseries')
          AND NOT EXISTS (
              SELECT 1 FROM review_queue r WHERE r.item_id=sm.series_id
              AND r.kind='tag' AND r.source='user' AND r.status='rejected'
              AND r.suggestion=NEW.suggestion)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_review_trigger ON review_queue;
CREATE TRIGGER canalave_series_review_trigger
    AFTER INSERT OR UPDATE OF status,confidence ON review_queue FOR EACH ROW
    EXECUTE FUNCTION canalave_series_review();
CREATE OR REPLACE FUNCTION canalave_series_conflict() RETURNS trigger AS $$
BEGIN
    PERFORM i.id FROM items i JOIN series_members sm ON sm.series_id=i.id
    WHERE sm.item_id=NEW.item_id FOR UPDATE OF i;
    INSERT INTO tag_conflicts (item_id,incoming,source,candidates,review_needed)
    SELECT sm.series_id,NEW.incoming,'series-import',NEW.candidates,NEW.review_needed
    FROM series_members sm WHERE sm.item_id=NEW.item_id
      AND replace(NEW.incoming,'_','') <> 'metaseries'
    ON CONFLICT (item_id,incoming,source) DO UPDATE
    SET candidates=EXCLUDED.candidates,
        review_needed=tag_conflicts.review_needed OR EXCLUDED.review_needed;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_conflict_trigger ON tag_conflicts;
CREATE TRIGGER canalave_series_conflict_trigger
    AFTER INSERT OR UPDATE OF candidates,review_needed ON tag_conflicts FOR EACH ROW
    EXECUTE FUNCTION canalave_series_conflict();
CREATE OR REPLACE FUNCTION canalave_series_classification() RETURNS trigger AS $$
BEGIN
    IF NEW.classification='nsfw' AND OLD.classification IS DISTINCT FROM 'nsfw' THEN
        UPDATE items SET classification='nsfw'
        WHERE id=(SELECT series_id FROM series_members WHERE item_id=NEW.id)
          AND classification <> 'nsfw';
    END IF;
    IF NEW.classification <> 'nsfw' AND EXISTS (
        SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
        WHERE sm.series_id=NEW.id AND child.classification='nsfw'
    ) THEN
        RAISE EXCEPTION 'A series with an NSFW page must remain NSFW';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS canalave_series_classification_trigger ON items;
CREATE TRIGGER canalave_series_classification_trigger
    BEFORE UPDATE OF classification ON items FOR EACH ROW
    EXECUTE FUNCTION canalave_series_classification();
"""


class Series:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _filter(include_nsfw):
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid series filter")

    async def get(self, series_id, include_nsfw=False):
        self._filter(include_nsfw)
        series_id = uuid.UUID(series_id)
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT s.complete FROM series s JOIN items i ON i.id=s.item_id
                   WHERE s.item_id=%s AND i.trashed_at IS NULL
                   AND (i.classification!='nsfw' OR %s)""",
                (series_id, include_nsfw),
            )
            result = await cursor.fetchone()
            if not result:
                return {"found": False}
            cursor = await conn.execute(
                """SELECT i.id,i.name,i.kind FROM series_members sm
                   JOIN items i ON i.id=sm.item_id WHERE sm.series_id=%s
                   ORDER BY sm.position""",
                (series_id,),
            )
            pages = await cursor.fetchall()
        return {
            "found": True,
            "complete": result["complete"],
            "pages": [{**page, "id": str(page["id"])} for page in pages],
        }

    async def list_open(
        self, offset=0, include_nsfw=False, nsfw_only=False, item_kind=None
    ):
        self._filter(include_nsfw)
        if (
            type(offset) is not int
            or not 0 <= offset <= 1000000
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
            or item_kind not in (None, "file", "text")
        ):
            raise ValueError("Invalid series offset")
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id,i.name,cover.name AS cover_name,cover.kind AS cover_kind
                   FROM series s JOIN items i ON i.id=s.item_id
                   LEFT JOIN LATERAL (
                       SELECT child.name,child.kind FROM series_members sm
                       JOIN items child ON child.id=sm.item_id
                       WHERE sm.series_id=i.id ORDER BY sm.position LIMIT 1
                   ) cover ON true
                   WHERE NOT s.complete AND i.trashed_at IS NULL
                   AND (i.classification!='nsfw' OR %s)
                   AND (NOT %s OR i.classification='nsfw')
                   AND (%s::text IS NULL OR EXISTS (
                       SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                       WHERE sm.series_id=i.id AND child.kind=%s))
                   ORDER BY lower(i.name),i.id LIMIT 31 OFFSET %s""",
                (include_nsfw, nsfw_only, item_kind, item_kind, offset),
            )
            rows = await cursor.fetchall()
        return {
            "items": [{**row, "id": str(row["id"])} for row in rows[:30]],
            "more": len(rows) > 30,
        }

    async def create(self, item_id, include_nsfw=False):
        self._filter(include_nsfw)
        item_id, series_id = uuid.UUID(item_id), uuid.uuid4()
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT * FROM items i WHERE id=%s AND kind IN ('file','text')
                   AND archived_at IS NOT NULL AND trashed_at IS NULL
                   AND (classification!='nsfw' OR %s)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            if not await self._available_page(conn, item_id):
                return {"found": False}
            await conn.execute(
                "INSERT INTO canalave_schema(version) VALUES (2) ON CONFLICT DO NOTHING"
            )
            await conn.execute(
                """INSERT INTO items
                   (id,kind,name,content,size_bytes,classification,archived_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    series_id,
                    item["kind"],
                    item["name"],
                    item["content"],
                    item["size_bytes"],
                    item["classification"],
                    item["archived_at"],
                ),
            )
            await conn.execute("INSERT INTO series(item_id) VALUES (%s)", (series_id,))
            if item["kind"] == "text":
                await conn.execute(
                    """INSERT INTO text_documents
                       (item_id,author,publish_date,description,site)
                       SELECT %s,author,publish_date,description,site
                       FROM text_documents WHERE item_id=%s""",
                    (series_id, item_id),
                )
                await conn.execute(
                    "INSERT INTO text_documents (item_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (series_id,),
                )
            await conn.execute(
                "INSERT INTO series_members(series_id,item_id,position) VALUES (%s,%s,0)",
                (series_id, item_id),
            )
            await self._merge_page(conn, series_id, item_id)
            await conn.execute("""INSERT INTO tags(name) VALUES ('meta_series')
                   ON CONFLICT (name) DO NOTHING""")
            await conn.execute(
                """INSERT INTO item_tags(item_id,tag_id,source)
                   SELECT %s,id,'series' FROM tags WHERE name='meta_series'
                   ON CONFLICT DO NOTHING""",
                (series_id,),
            )
        return {"found": True, "series_id": str(series_id)}

    async def _merge_page(self, conn, series_id, item_id):
        await conn.execute(
            """INSERT INTO text_documents
               (item_id,title,author,publish_date,description,site)
               SELECT %s,i.name,coalesce(d.author,''),coalesce(d.publish_date,''),
                      coalesce(d.description,''),coalesce(d.site,'')
               FROM items i LEFT JOIN text_documents d ON d.item_id=i.id
               WHERE i.id=%s AND i.kind='text'
               ON CONFLICT DO NOTHING""",
            (series_id, item_id),
        )
        await conn.execute(
            """INSERT INTO item_tags(item_id,tag_id,source,confidence)
               SELECT %s,it.tag_id,'series-import',it.confidence
               FROM item_tags it JOIN tags t ON t.id=it.tag_id
               WHERE it.item_id=%s AND replace(t.name,'_','') <> 'metaseries'
                 AND NOT EXISTS (
                     SELECT 1 FROM review_queue r WHERE r.item_id=%s
                     AND r.kind='tag' AND r.source='user' AND r.status='rejected'
                     AND r.suggestion=t.name)
               ON CONFLICT DO NOTHING""",
            (series_id, item_id, series_id),
        )
        await conn.execute(
            """INSERT INTO item_contributors(item_id,contributor,contributor_key)
               SELECT %s,contributor,contributor_key FROM item_contributors
               WHERE item_id=%s ON CONFLICT DO NOTHING""",
            (series_id, item_id),
        )
        await conn.execute(
            """INSERT INTO review_queue(item_id,kind,suggestion,source,status,confidence)
               SELECT %s,r.kind,r.suggestion,'series-import','pending',r.confidence
               FROM review_queue r
               WHERE r.item_id=%s AND r.status='pending'
                 AND (r.kind <> 'tag' OR replace(r.suggestion,'_','') <> 'metaseries')
                 AND NOT EXISTS (
                     SELECT 1 FROM review_queue rejected
                     WHERE rejected.item_id=%s AND rejected.kind='tag'
                       AND rejected.source='user' AND rejected.status='rejected'
                       AND rejected.suggestion=r.suggestion)
               ON CONFLICT DO NOTHING""",
            (series_id, item_id, series_id),
        )
        await conn.execute(
            """INSERT INTO tag_conflicts(item_id,incoming,source,candidates,review_needed)
               SELECT %s,incoming,'series-import',candidates,review_needed
               FROM tag_conflicts WHERE item_id=%s
                 AND replace(incoming,'_','') <> 'metaseries'
               ON CONFLICT (item_id,incoming,source) DO UPDATE
               SET candidates=EXCLUDED.candidates,
                   review_needed=tag_conflicts.review_needed OR EXCLUDED.review_needed""",
            (series_id, item_id),
        )
        await conn.execute(
            """UPDATE items SET classification='nsfw'
               WHERE id=%s AND EXISTS (SELECT 1 FROM items
                                      WHERE id=%s AND classification='nsfw')""",
            (series_id, item_id),
        )

    async def add(self, series_id, item_id, include_nsfw=False):
        self._filter(include_nsfw)
        series_id, item_id = uuid.UUID(series_id), uuid.UUID(item_id)
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT s.complete,i.kind FROM series s JOIN items i ON i.id=s.item_id
                   WHERE s.item_id=%s AND i.trashed_at IS NULL
                   AND (i.classification!='nsfw' OR %s) FOR UPDATE OF s,i""",
                (series_id, include_nsfw),
            )
            series = await cursor.fetchone()
            if not series:
                return {"found": False}
            if series["complete"]:
                raise ValueError("Reopen the completed series before adding pages.")
            cursor = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND kind IN ('file','text')
                   AND archived_at IS NOT NULL AND trashed_at IS NULL
                   AND (classification!='nsfw' OR %s)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            if not await self._available_page(conn, item_id):
                return {"found": False}
            await conn.execute(
                """INSERT INTO series_members(series_id,item_id,position)
                   SELECT %s,%s,coalesce(max(position),-1)+1 FROM series_members
                   WHERE series_id=%s""",
                (series_id, item_id, series_id),
            )
            await self._merge_page(conn, series_id, item_id)
            await self._bump_revision(conn, series_id)
        return {"found": True}

    async def _available_page(self, conn, item_id):
        cursor = await conn.execute(
            """SELECT NOT EXISTS (SELECT 1 FROM series_members WHERE item_id=%s)
                      AND NOT EXISTS (SELECT 1 FROM series WHERE item_id=%s) AS available""",
            (item_id, item_id),
        )
        return (await cursor.fetchone())["available"]

    async def _bump_revision(self, conn, series_id):
        await conn.execute(
            "UPDATE text_documents SET revision=revision+1 WHERE item_id=%s",
            (series_id,),
        )

    async def set_complete(self, series_id, complete, include_nsfw=False):
        self._filter(include_nsfw)
        if type(complete) is not bool:
            raise ValueError("Invalid series state")
        series_id = uuid.UUID(series_id)
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """UPDATE series s SET complete=%s FROM items i
                   WHERE s.item_id=%s AND i.id=s.item_id AND i.trashed_at IS NULL
                     AND (i.classification!='nsfw' OR %s) RETURNING s.item_id""",
                (complete, series_id, include_nsfw),
            )
            return {"found": await cursor.fetchone() is not None}

    async def reorder(self, series_id, item_ids, include_nsfw=False):
        self._filter(include_nsfw)
        series_id = uuid.UUID(series_id)
        if not isinstance(item_ids, list) or not item_ids:
            raise ValueError("Invalid series order")
        ids = [uuid.UUID(value) for value in item_ids]
        if len(set(ids)) != len(ids):
            raise ValueError("Invalid series order")
        async with await self.store.connect() as conn:
            series = await self._editable(conn, series_id, include_nsfw)
            if not series:
                return {"found": False}
            cursor = await conn.execute(
                "SELECT item_id FROM series_members WHERE series_id=%s",
                (series_id,),
            )
            if set(ids) != {row["item_id"] for row in await cursor.fetchall()}:
                raise ValueError("Series pages changed; reload before reordering.")
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    """UPDATE series_members SET position=%s
                       WHERE series_id=%s AND item_id=%s""",
                    [(index, series_id, value) for index, value in enumerate(ids)],
                )
            await self._cover(conn, series_id)
            await self._bump_revision(conn, series_id)
        return {"found": True}

    async def _editable(self, conn, series_id, include_nsfw):
        cursor = await conn.execute(
            """SELECT s.complete FROM series s JOIN items i ON i.id=s.item_id
               WHERE s.item_id=%s AND i.trashed_at IS NULL
               AND (i.classification!='nsfw' OR %s) FOR UPDATE OF s,i""",
            (series_id, include_nsfw),
        )
        series = await cursor.fetchone()
        if series and series["complete"]:
            raise ValueError("Reopen the completed series before editing pages.")
        return series

    async def _cover(self, conn, series_id):
        await conn.execute(
            """UPDATE items parent SET
               name=CASE WHEN parent.kind='text' THEN parent.name ELSE cover.name END,
               content=cover.content,
               size_bytes=cover.size_bytes,archived_at=cover.archived_at
               FROM (SELECT i.* FROM series_members sm JOIN items i ON i.id=sm.item_id
                     WHERE sm.series_id=%s ORDER BY sm.position LIMIT 1) cover
               WHERE parent.id=%s""",
            (series_id, series_id),
        )

    async def remove(self, series_id, item_id, include_nsfw=False):
        self._filter(include_nsfw)
        series_id, item_id = uuid.UUID(series_id), uuid.UUID(item_id)
        async with await self.store.connect() as conn:
            if not await self._editable(conn, series_id, include_nsfw):
                return {"found": False}
            cursor = await conn.execute(
                """DELETE FROM series_members WHERE series_id=%s AND item_id=%s
                   RETURNING item_id""",
                (series_id, item_id),
            )
            if not await cursor.fetchone():
                return {"found": False}
            cursor = await conn.execute(
                "SELECT count(*) AS count FROM series_members WHERE series_id=%s",
                (series_id,),
            )
            dissolved = (await cursor.fetchone())["count"] == 0
            if dissolved:
                await conn.execute("DELETE FROM series WHERE item_id=%s", (series_id,))
                await self.store._delete_item(conn, series_id)
            else:
                await conn.execute(
                    """DELETE FROM item_tags parent_tag WHERE parent_tag.item_id=%s
                       AND parent_tag.source='series-import' AND NOT EXISTS (
                           SELECT 1 FROM series_members sm JOIN item_tags child_tag
                           ON child_tag.item_id=sm.item_id AND child_tag.tag_id=parent_tag.tag_id
                           WHERE sm.series_id=%s)""",
                    (series_id, series_id),
                )
                await conn.execute(
                    """DELETE FROM review_queue parent_review
                       WHERE parent_review.item_id=%s AND parent_review.source='series-import'
                         AND parent_review.status='pending' AND NOT EXISTS (
                           SELECT 1 FROM series_members sm JOIN review_queue child_review
                           ON child_review.item_id=sm.item_id
                           WHERE sm.series_id=%s AND child_review.status='pending'
                             AND child_review.kind=parent_review.kind
                             AND child_review.suggestion=parent_review.suggestion)""",
                    (series_id, series_id),
                )
                await conn.execute(
                    """DELETE FROM tag_conflicts parent_conflict
                       WHERE parent_conflict.item_id=%s AND parent_conflict.source='series-import'
                         AND NOT EXISTS (
                           SELECT 1 FROM series_members sm JOIN tag_conflicts child_conflict
                           ON child_conflict.item_id=sm.item_id
                           WHERE sm.series_id=%s
                             AND child_conflict.incoming=parent_conflict.incoming)""",
                    (series_id, series_id),
                )
                await self._cover(conn, series_id)
                await self._bump_revision(conn, series_id)
        return {"found": True, "dissolved": dissolved}

    async def dissolve(self, series_id, confirmed=False, include_nsfw=False):
        self._filter(include_nsfw)
        if confirmed is not True:
            raise ValueError("Confirm series dissolution.")
        series_id = uuid.UUID(series_id)
        async with await self.store.connect() as conn:
            if not await self._editable(conn, series_id, include_nsfw):
                return {"found": False}
            await conn.execute("DELETE FROM series WHERE item_id=%s", (series_id,))
            await self.store._delete_item(conn, series_id)
        return {"found": True}

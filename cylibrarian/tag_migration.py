"""Reversible, offline application of explicitly reviewed tag decisions."""

import hashlib
import json
import uuid

from psycopg.types.json import Jsonb

from .store import TAG_RULE_SCHEMA
from .tagger import normalize_tag, tag_whitespace_key


async def _snapshot(conn, names, keys, item_ids):
    queries = {
        "tags": (
            "SELECT id,name FROM tags WHERE name=ANY(%s::text[]) ORDER BY id",
            (names,),
        ),
        "item_tags": (
            """SELECT it.* FROM item_tags it JOIN tags t ON t.id=it.tag_id
               WHERE t.name=ANY(%s::text[]) ORDER BY it.item_id,it.tag_id,it.source""",
            (names,),
        ),
        "reviews": (
            """SELECT * FROM review_queue WHERE kind='tag'
               AND suggestion=ANY(%s::text[]) ORDER BY id""",
            (names,),
        ),
        "aliases": (
            """SELECT * FROM tag_aliases WHERE alias=ANY(%s::text[])
               OR target=ANY(%s::text[]) ORDER BY alias""",
            (names, names),
        ),
        "blocks": (
            "SELECT * FROM tag_blocks WHERE whitespace_key=ANY(%s::text[]) ORDER BY whitespace_key",
            (keys,),
        ),
        "conflicts": (
            """SELECT * FROM tag_conflicts
               WHERE incoming=ANY(%s::text[]) OR candidates && %s::text[] ORDER BY id""",
            (names, names),
        ),
        "items": (
            "SELECT id,trashed_at FROM items WHERE id=ANY(%s::uuid[]) ORDER BY id",
            (item_ids,),
        ),
    }
    result = {}
    for kind, (query, params) in queries.items():
        cursor = await conn.execute(
            f"SELECT coalesce(jsonb_agg(to_jsonb(r)), '[]'::jsonb) AS rows FROM ({query}) r",
            params,
        )
        result[kind] = (await cursor.fetchone())["rows"]
    return result


async def _lock(conn):
    await conn.execute(TAG_RULE_SCHEMA)
    await conn.execute("""CREATE TABLE IF NOT EXISTS tag_migration_runs (
               id uuid PRIMARY KEY,
               fingerprint text NOT NULL,
               names text[] NOT NULL,
               keys text[] NOT NULL,
               item_ids uuid[] NOT NULL,
               before_snapshot jsonb NOT NULL,
               after_snapshot jsonb NOT NULL,
               status text NOT NULL CHECK (status IN ('applied','rolled_back')),
               created_at timestamptz NOT NULL DEFAULT now()
           )""")
    await conn.execute(
        """LOCK TABLE tags,item_tags,review_queue,items,tag_aliases,tag_blocks,
                      tag_conflicts,tag_migration_runs IN ACCESS EXCLUSIVE MODE"""
    )


def _validate(groups):
    if not isinstance(groups, list) or not groups:
        raise ValueError("A nonempty reviewed tag plan is required")
    plans, seen = [], set()
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("Invalid tag group")
        action, key, target = group.get("action"), group.get("key"), group.get("target")
        variants = group.get("variants")
        if (
            action not in {"merge", "block", "trash_and_block", "keep_separate"}
            or not isinstance(key, str)
            or not key
            or not isinstance(variants, list)
            or not variants
        ):
            raise ValueError("Invalid tag group")
        names = [
            entry.get("name") if isinstance(entry, dict) else entry
            for entry in variants
        ]
        if (
            any(not isinstance(name, str) or not name for name in names)
            or len(set(names)) != len(names)
            or any(
                normalize_tag(name) != name or name.replace("_", "") != key
                for name in names
            )
            or key in seen
        ):
            raise ValueError("Invalid or repeated tag variants")
        if action == "merge":
            if (
                not isinstance(target, str)
                or not target
                or normalize_tag(target) != target
            ):
                raise ValueError("Invalid tag target")
            if target == "nsfw":
                raise ValueError("The nsfw classification is not a tag")
        elif target is not None:
            raise ValueError("Only merge decisions can specify a target")
        if "nsfw" in names:
            raise ValueError("The nsfw classification is not a tag")
        if any(
            tag_whitespace_key(name) == tag_whitespace_key("meta_series")
            for name in [*names, *([target] if target else [])]
        ):
            raise ValueError("The series tag is reserved")
        seen.add(key)
        plans.append(
            {"key": key, "action": action, "target": target, "names": sorted(names)}
        )
    return plans


async def apply_tag_migration(conn, groups):
    """Apply one reviewed plan in the caller's transaction; retain a rollback snapshot."""
    plans = _validate(groups)
    fingerprint = hashlib.sha256(
        json.dumps(plans, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    await _lock(conn)
    cursor = await conn.execute(
        "SELECT id FROM tag_migration_runs WHERE fingerprint=%s AND status='applied'",
        (fingerprint,),
    )
    existing = await cursor.fetchone()
    if existing:
        return {"id": str(existing["id"]), "already_applied": True}
    for plan in plans:
        cursor = await conn.execute(
            "SELECT name FROM tags WHERE replace(name,'_','')=%s ORDER BY name",
            (plan["key"],),
        )
        if {row["name"] for row in await cursor.fetchall()} != set(plan["names"]):
            raise ValueError("The tag inventory changed; review a fresh plan")
        if plan["target"]:
            cursor = await conn.execute(
                "SELECT 1 FROM tags WHERE name=%s", (plan["target"],)
            )
            if not await cursor.fetchone():
                raise ValueError("A selected target tag no longer exists")
    active = [plan for plan in plans if plan["action"] != "keep_separate"]
    names = sorted(
        {name for plan in active for name in plan["names"]}
        | {plan["target"] for plan in active if plan["target"]}
    )
    keys = sorted(
        plan["key"] for plan in active if plan["action"] in {"block", "trash_and_block"}
    )
    cursor = await conn.execute(
        """SELECT 1 FROM tag_conflicts
           WHERE incoming=ANY(%s::text[]) OR candidates && %s::text[] LIMIT 1""",
        (names, names),
    )
    if await cursor.fetchone():
        raise ValueError("Resolve existing tag conflicts before migration")
    cursor = await conn.execute(
        """SELECT 1 FROM tag_aliases WHERE alias=ANY(%s::text[])
           OR target=ANY(%s::text[]) LIMIT 1""",
        (names, names),
    )
    if await cursor.fetchone():
        raise ValueError("Existing tag aliases require a fresh migration review")
    merges = {}
    for plan in active:
        if plan["action"] == "merge":
            merges.setdefault(plan["target"], set()).update(plan["names"])
    cursor = await conn.execute(
        "SELECT 1 FROM tag_blocks WHERE whitespace_key=ANY(%s::text[]) LIMIT 1",
        ([target.replace("_", "") for target in merges],),
    )
    if await cursor.fetchone():
        raise ValueError("A selected target tag is blocked")
    for target, originals in merges.items():
        alternatives = sorted(originals | {target})
        cursor = await conn.execute(
            """SELECT item_id FROM review_queue
               WHERE kind='tag' AND suggestion=ANY(%s::text[])
               GROUP BY item_id,source
               HAVING bool_or(status='accepted') AND bool_or(status='rejected') LIMIT 1""",
            (alternatives,),
        )
        if await cursor.fetchone():
            raise ValueError("Conflicting review decisions require manual resolution")
        cursor = await conn.execute(
            """SELECT item_id FROM review_queue
               WHERE kind='tag' AND suggestion=ANY(%s::text[])
               GROUP BY item_id
               HAVING bool_or(source='user' AND status='rejected')
                  AND bool_or(source<>'user' AND status='accepted') LIMIT 1""",
            (alternatives,),
        )
        if await cursor.fetchone():
            raise ValueError("Conflicting user decisions require manual resolution")
    trash_names = [
        name
        for plan in active
        if plan["action"] == "trash_and_block"
        for name in plan["names"]
    ]
    cursor = await conn.execute(
        """SELECT DISTINCT i.id FROM items i JOIN item_tags it ON it.item_id=i.id
           JOIN tags t ON t.id=it.tag_id
           WHERE t.name=ANY(%s::text[]) AND i.trashed_at IS NULL AND i.kind='file'
             AND i.name ~* '\\.(jpg|jpeg|jfif|png|gif|webp|bmp|tif|tiff|heic|heif|avif|crw|svg)$'
           ORDER BY i.id""",
        (trash_names,),
    )
    item_ids = [row["id"] for row in await cursor.fetchall()]
    await conn.execute(
        "SELECT id FROM items WHERE id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE",
        (item_ids,),
    )
    cursor = await conn.execute(
        "SELECT 1 FROM collection_items WHERE item_id=ANY(%s::uuid[]) LIMIT 1",
        (item_ids,),
    )
    if await cursor.fetchone():
        raise ValueError("Dissolve collections before moving their items to Trash")
    cursor = await conn.execute(
        """SELECT 1 WHERE EXISTS (SELECT 1 FROM series WHERE item_id=ANY(%s::uuid[]))
           OR EXISTS (SELECT 1 FROM series_members WHERE item_id=ANY(%s::uuid[]))""",
        (item_ids, item_ids),
    )
    if await cursor.fetchone():
        raise ValueError("Dissolve series before moving their items to Trash")
    before = await _snapshot(conn, names, keys, item_ids)
    await conn.execute(
        "UPDATE items SET trashed_at=now() WHERE id=ANY(%s::uuid[])", (item_ids,)
    )
    for plan in active:
        old = plan["names"]
        if plan["action"] in {"block", "trash_and_block"}:
            await conn.execute(
                """DELETE FROM item_tags it USING tags t
                   WHERE it.tag_id=t.id AND t.name=ANY(%s::text[])""",
                (old,),
            )
            await conn.execute(
                "DELETE FROM review_queue WHERE kind='tag' AND suggestion=ANY(%s::text[])",
                (old,),
            )
            await conn.execute("DELETE FROM tags WHERE name=ANY(%s::text[])", (old,))
            await conn.execute(
                "INSERT INTO tag_blocks (whitespace_key) VALUES (%s) ON CONFLICT DO NOTHING",
                (plan["key"],),
            )
            continue
        target = plan["target"]
        old = [name for name in old if name != target]
        if not old:
            continue
        await conn.execute(
            """INSERT INTO item_tags (item_id,tag_id,source,confidence)
               SELECT it.item_id,dest.id,it.source,max(it.confidence)
               FROM item_tags it JOIN tags src ON src.id=it.tag_id
               JOIN tags dest ON dest.name=%s WHERE src.name=ANY(%s::text[])
               GROUP BY it.item_id,dest.id,it.source
               ON CONFLICT (item_id,tag_id,source) DO UPDATE
               SET confidence=greatest(item_tags.confidence,EXCLUDED.confidence)""",
            (target, old),
        )
        await conn.execute(
            """DELETE FROM item_tags it USING tags t
               WHERE it.tag_id=t.id AND t.name=ANY(%s::text[])""",
            (old,),
        )
        await conn.execute(
            """INSERT INTO review_queue (item_id,kind,suggestion,source,status,created_at,confidence)
               SELECT item_id,'tag',%s,source,
                      CASE WHEN bool_or(status='accepted') THEN 'accepted'
                           WHEN bool_or(status='rejected') THEN 'rejected' ELSE 'pending' END,
                      min(created_at),max(confidence)
               FROM review_queue WHERE kind='tag' AND suggestion=ANY(%s::text[])
               GROUP BY item_id,source
               ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE SET
                 status=CASE WHEN review_queue.status='accepted' OR EXCLUDED.status='accepted'
                             THEN 'accepted'
                             WHEN review_queue.status='rejected' OR EXCLUDED.status='rejected'
                             THEN 'rejected' ELSE 'pending' END,
                 created_at=least(review_queue.created_at,EXCLUDED.created_at),
                 confidence=greatest(review_queue.confidence,EXCLUDED.confidence)""",
            (target, old),
        )
        await conn.execute(
            "DELETE FROM review_queue WHERE kind='tag' AND suggestion=ANY(%s::text[])",
            (old,),
        )
        await conn.execute("DELETE FROM tags WHERE name=ANY(%s::text[])", (old,))
        await conn.execute(
            """INSERT INTO tag_aliases (alias,target)
               SELECT unnest(%s::text[]),%s""",
            (old, target),
        )
    after = await _snapshot(conn, names, keys, item_ids)
    run_id = uuid.uuid4()
    await conn.execute(
        """INSERT INTO tag_migration_runs
           (id,fingerprint,names,keys,item_ids,before_snapshot,after_snapshot,status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,'applied')""",
        (run_id, fingerprint, names, keys, item_ids, Jsonb(before), Jsonb(after)),
    )
    return {"id": str(run_id), "already_applied": False, "trashed": len(item_ids)}


async def rollback_tag_migration(conn, run_id):
    """Restore a migration only if none of its affected records have changed."""
    run_id = uuid.UUID(str(run_id))
    await _lock(conn)
    cursor = await conn.execute(
        "SELECT * FROM tag_migration_runs WHERE id=%s FOR UPDATE", (run_id,)
    )
    run = await cursor.fetchone()
    if not run:
        raise ValueError("Migration not found")
    if run["status"] == "rolled_back":
        return {"already_rolled_back": True}
    names, keys, item_ids = run["names"], run["keys"], run["item_ids"]
    if await _snapshot(conn, names, keys, item_ids) != run["after_snapshot"]:
        raise ValueError("Affected records changed; rollback requires manual review")
    before = run["before_snapshot"]
    await conn.execute(
        """DELETE FROM item_tags it USING tags t
           WHERE it.tag_id=t.id AND t.name=ANY(%s::text[])""",
        (names,),
    )
    await conn.execute(
        "DELETE FROM review_queue WHERE kind='tag' AND suggestion=ANY(%s::text[])",
        (names,),
    )
    await conn.execute(
        "DELETE FROM tag_aliases WHERE alias=ANY(%s::text[]) OR target=ANY(%s::text[])",
        (names, names),
    )
    await conn.execute(
        "DELETE FROM tag_blocks WHERE whitespace_key=ANY(%s::text[])", (keys,)
    )
    await conn.execute("DELETE FROM tags WHERE name=ANY(%s::text[])", (names,))
    await conn.execute(
        """INSERT INTO tags (id,name) OVERRIDING SYSTEM VALUE
           SELECT id,name FROM jsonb_to_recordset(%s)
           AS x(id bigint,name text)""",
        (Jsonb(before["tags"]),),
    )
    await conn.execute(
        """INSERT INTO item_tags (item_id,tag_id,source,confidence)
           SELECT item_id,tag_id,source,confidence FROM jsonb_to_recordset(%s)
           AS x(item_id uuid,tag_id bigint,source text,confidence real)""",
        (Jsonb(before["item_tags"]),),
    )
    await conn.execute(
        """INSERT INTO review_queue
           (id,item_id,kind,suggestion,source,status,created_at,confidence)
           OVERRIDING SYSTEM VALUE
           SELECT id,item_id,kind,suggestion,source,status,created_at,confidence
           FROM jsonb_to_recordset(%s)
           AS x(id bigint,item_id uuid,kind text,suggestion text,source text,
                status text,created_at timestamptz,confidence real)""",
        (Jsonb(before["reviews"]),),
    )
    await conn.execute(
        """INSERT INTO tag_aliases (alias,target)
           SELECT alias,target FROM jsonb_to_recordset(%s) AS x(alias text,target text)""",
        (Jsonb(before["aliases"]),),
    )
    await conn.execute(
        """INSERT INTO tag_blocks (whitespace_key)
           SELECT whitespace_key FROM jsonb_to_recordset(%s) AS x(whitespace_key text)""",
        (Jsonb(before["blocks"]),),
    )
    await conn.execute(
        """UPDATE items i SET trashed_at=x.trashed_at
           FROM jsonb_to_recordset(%s) AS x(id uuid,trashed_at timestamptz)
           WHERE i.id=x.id""",
        (Jsonb(before["items"]),),
    )
    await conn.execute(
        "UPDATE tag_migration_runs SET status='rolled_back' WHERE id=%s", (run_id,)
    )
    return {"already_rolled_back": False}

"""Durable Canalave records and the initial local ingestion queue."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import pwd
import re
import tempfile
import time
import uuid
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from PIL import Image, UnidentifiedImageError
from psycopg.rows import dict_row

from .duplicates import image_signature, same_image
from .series import SERIES_SCHEMA, Series
from .story_ingest import describe_story, story_source
from .tagger import (
    FORMAT,
    PROMPT,
    AnalysisUnavailable,
    EnsembleTagger,
    image_metadata_source,
    image_preview,
    normalize_tag,
    read_image_capture_date,
    tag_whitespace_key,
)
from .text_files import read_text_file
from .web_ingest import Client, IngestError, describe, source_url

logger = logging.getLogger(__name__)

ITEM_DATES = """LEFT JOIN LATERAL (
    SELECT
      (SELECT to_char(to_timestamp((m.value->'photoTakenTime'->>'timestamp')::numeric)
                     AT TIME ZONE 'UTC', 'YYYY-MM-DD')
       FROM metadata m WHERE m.item_id=i.id AND m.namespace='google_photos'
         AND CASE WHEN m.value->'photoTakenTime'->>'timestamp' ~ '^[0-9]{1,12}$'
           THEN (m.value->'photoTakenTime'->>'timestamp')::numeric
             BETWEEN 0 AND 253402300799 ELSE false END
       ORDER BY m.id LIMIT 1) AS taken,
      (SELECT m.value #>> '{}' FROM metadata m
       WHERE m.item_id=i.id AND m.namespace='image' AND m.key='capture_date'
         AND jsonb_typeof(m.value)='string'
       ORDER BY m.id LIMIT 1) AS exif,
      (SELECT m.value #>> '{}' FROM metadata m
         WHERE m.item_id=i.id AND m.namespace='video' AND m.key='capture_date'
           AND jsonb_typeof(m.value)='string'
         ORDER BY m.id LIMIT 1) AS video,
      (SELECT to_char(to_timestamp((s.metadata->'member'->>'mtime')::numeric)
                     AT TIME ZONE 'UTC', 'YYYY-MM-DD')
       FROM sources s WHERE s.item_id=i.id
         AND CASE WHEN s.metadata->'member'->>'mtime' ~ '^[0-9]{1,12}([.][0-9]{1,6})?$'
           THEN (s.metadata->'member'->>'mtime')::numeric
             BETWEEN 0 AND 253402300799 ELSE false END
       ORDER BY s.imported_at LIMIT 1) AS file_date
) d ON true"""

PORTAL_DATES = """photo_dates AS (
    SELECT DISTINCT ON (m.item_id) m.item_id,
        to_char(to_timestamp((m.value->'photoTakenTime'->>'timestamp')::numeric)
                AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS taken
    FROM metadata m JOIN filtered i ON i.id=m.item_id WHERE m.namespace='google_photos'
      AND CASE WHEN m.value->'photoTakenTime'->>'timestamp' ~ '^[0-9]{1,12}$'
        THEN (m.value->'photoTakenTime'->>'timestamp')::numeric
          BETWEEN 0 AND 253402300799 ELSE false END
    ORDER BY m.item_id,m.id
), capture_dates AS (
    SELECT DISTINCT ON (m.item_id,m.namespace) m.item_id,m.namespace,
        m.value #>> '{}' AS date
    FROM metadata m JOIN filtered i ON i.id=m.item_id
    WHERE m.namespace IN ('image','video') AND m.key='capture_date'
      AND jsonb_typeof(m.value)='string'
    ORDER BY m.item_id,m.namespace,m.id
), file_dates AS (
    SELECT DISTINCT ON (s.item_id) s.item_id,
        to_char(to_timestamp((s.metadata->'member'->>'mtime')::numeric)
                AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS file_date
    FROM sources s JOIN filtered i ON i.id=s.item_id WHERE CASE
      WHEN s.metadata->'member'->>'mtime' ~ '^[0-9]{1,12}([.][0-9]{1,6})?$'
        THEN (s.metadata->'member'->>'mtime')::numeric
          BETWEEN 0 AND 253402300799 ELSE false END
    ORDER BY s.item_id,s.imported_at
)"""

ANALYSIS_PRIORITY = """coalesce((
    SELECT min(source.item_count) FROM (
        SELECT CASE WHEN j.status IN ('stored','expired')
                    THEN coalesce(j.item_count, 2147483647) ELSE 2147483647 END AS item_count
        FROM inbox_entries e JOIN inbox_jobs j ON j.id=e.job_id
        WHERE e.item_id=a.item_id
        UNION ALL
        SELECT coalesce(j.item_count, 2147483647)
        FROM web_ingest_entries e JOIN ingest_jobs j ON j.id=e.job_id
        WHERE e.item_id=a.item_id
        UNION ALL
        SELECT 1 FROM ingest_jobs j
        WHERE j.item_id=a.item_id AND j.kind NOT IN ('url','story','story_text')
    ) source
), 1)"""

PORTAL_SEARCH = """related AS (
    SELECT id AS owner,id AS item_id FROM candidates
    UNION ALL SELECT c.id,sm.item_id FROM candidates c
        JOIN series_members sm ON sm.series_id=c.id
), documents AS (
    SELECT c.id,to_tsvector('simple',CASE WHEN c.kind='text'
        THEN coalesce(c.name,'') || ' ' || coalesce(c.content,'') ELSE '' END) AS vector
        FROM candidates c
    UNION ALL SELECT r.owner,to_tsvector('simple',coalesce(i.name,'') || ' ' || coalesce(i.content,''))
        FROM related r JOIN items i ON i.id=r.item_id
        WHERE r.owner!=r.item_id AND i.kind='text'
    UNION ALL SELECT r.owner,jsonb_to_tsvector('simple',m.value,'"string"'::jsonb)
        FROM related r JOIN metadata m ON m.item_id=r.item_id
        WHERE m.namespace='ocr'
    UNION ALL SELECT r.owner,to_tsvector('simple',p.name)
        FROM related r JOIN faces f ON f.item_id=r.item_id JOIN people p ON p.id=f.person_id
    UNION ALL SELECT r.owner,to_tsvector('simple',ic.contributor)
        FROM related r JOIN item_contributors ic ON ic.item_id=r.item_id
    UNION ALL SELECT r.owner,to_tsvector('simple',
        coalesce(d.title,'') || ' ' || d.author || ' ' || d.description || ' ' ||
        d.publish_date || ' ' || d.site)
        FROM related r JOIN text_documents d ON d.item_id=r.item_id
), all_words AS (
    SELECT id,word FROM documents CROSS JOIN LATERAL unnest(tsvector_to_array(vector)) AS word
    UNION ALL SELECT r.owner,lower(t.name)
        FROM related r JOIN item_tags it ON it.item_id=r.item_id
        JOIN tags t ON t.id=it.tag_id
), words AS (
    SELECT id,array_agg(DISTINCT word) AS words FROM all_words GROUP BY id
), filtered AS MATERIALIZED (
    SELECT c.*, ranks.relevance, ranks.term_ranks FROM candidates c
    JOIN words w ON w.id=c.id
    CROSS JOIN LATERAL (
        SELECT sum(score * (1 + 3 * power(0.5::numeric, position - 1))) AS relevance,
               array_agg(score ORDER BY position) AS term_ranks
        FROM (
            SELECT q.position, coalesce(max(
                CASE WHEN word=q.term THEN 2 WHEN strpos(word,q.term)>0 THEN 1 ELSE 0 END
            ),0) AS score
            FROM unnest(%s::text[]) WITH ORDINALITY AS q(term,position)
            CROSS JOIN LATERAL unnest(w.words) AS word
            GROUP BY q.position
        ) matches
    ) ranks
    WHERE ranks.term_ranks[1] > 0
)"""

SEARCH_VECTOR = """(
    to_tsvector('simple', coalesce(i.name, '') || ' ' || coalesce(i.content, ''))
    || to_tsvector('simple', coalesce((
        SELECT string_agg(child.name, ' ') FROM series_members sm
        JOIN items child ON child.id=sm.item_id WHERE sm.series_id=i.id
    ), ''))
    || to_tsvector('simple', coalesce((
        SELECT string_agg(replace(t.name, '_', ' '), ' ') FROM item_tags it JOIN tags t ON t.id=it.tag_id
        WHERE it.item_id=i.id), ''))
    || coalesce((
        SELECT jsonb_to_tsvector('simple', jsonb_agg(m.value), '"string"'::jsonb)
        FROM metadata m WHERE (m.item_id=i.id OR m.item_id IN (
            SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id))
          AND m.namespace IN ('google_photos', 'ocr', 'web')
    ), ''::tsvector)
    || to_tsvector('simple', coalesce((
        SELECT string_agg(p.name, ' ') FROM faces f JOIN people p ON p.id=f.person_id
        WHERE f.item_id=i.id OR f.item_id IN (
            SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id)), ''))
    || to_tsvector('simple', coalesce((
        SELECT string_agg(coalesce(d.title,'') || ' ' || d.author || ' ' || d.description || ' ' ||
                          d.publish_date || ' ' || d.site, ' ')
        FROM text_documents d WHERE d.item_id=i.id OR d.item_id IN (
            SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id)
    ), ''))
)"""

SEARCH_MATCH = f"""(cardinality(%s::text[]) > 0 AND NOT EXISTS (
   SELECT 1 FROM unnest(%s::text[], %s::text[]) AS q(term, pattern)
   WHERE NOT EXISTS (
       SELECT 1 FROM unnest(tsvector_to_array({SEARCH_VECTOR})) AS word
       WHERE strpos(word, q.term) > 0
          OR (q.pattern != '' AND length(word) <= 255 AND word ~ q.pattern)
    )
    AND NOT EXISTS (
       SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
       CROSS JOIN LATERAL unnest(tsvector_to_array(
           to_tsvector('simple', coalesce(child.content,'')))) AS word
       WHERE sm.series_id=i.id AND (
           strpos(word, q.term) > 0
           OR (q.pattern != '' AND length(word) <= 255 AND word ~ q.pattern))
    )
))"""


def fuzzy_pattern(chars):
    if len(chars) == 1:
        char = chars[0]
        return f"(?:|.|{char}.|.{char})"
    middle = len(chars) // 2
    left, right = chars[:middle], chars[middle:]
    # Factor shared prefixes to keep PostgreSQL's regex compiler bounded.
    return (
        f"(?:{fuzzy_pattern(left)}{''.join(right)}|"
        f"{''.join(left)}{fuzzy_pattern(right)}|"
        f"{''.join(left[:-1])}{right[0]}{left[-1]}{''.join(right[1:])})"
    )


async def search_terms(conn, query):
    if not query.strip():
        return [], []
    terms = re.findall(r"[^\W_]+(?:_[^\W_]+)*", query.lower())
    return terms, [""] * len(terms)


def clean_ocr(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n(?:[ \t]*\n)+", "\n", text)


def contributor_name(value):
    if not isinstance(value, str):
        raise ValueError("Invalid contributor")
    value = value.strip()
    if not value or len(value) > 100 or not value.isprintable():
        raise ValueError("Invalid contributor")
    return value


def image_location(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file, Image.open(file) as image:
            gps = image.getexif().get_ifd(0x8825)

        def coordinate(values, direction):
            value = float(values[0]) + float(values[1]) / 60 + float(values[2]) / 3600
            if direction in ("S", "W", b"S", b"W"):
                value = -value
            return value

        latitude = coordinate(gps[2], gps[1])
        longitude = coordinate(gps[4], gps[3])
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return {"latitude": latitude, "longitude": longitude}
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ZeroDivisionError,
        SyntaxError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        pass
    return None


TAG_RULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS tag_aliases (
    alias text PRIMARY KEY CHECK (alias <> 'nsfw'),
    target text NOT NULL CHECK (target <> 'nsfw')
);
CREATE INDEX IF NOT EXISTS tag_aliases_whitespace_idx
    ON tag_aliases (replace(alias, '_', ''));
CREATE TABLE IF NOT EXISTS tag_blocks (
    whitespace_key text PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS tag_conflicts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    incoming text NOT NULL,
    source text NOT NULL,
    candidates text[] NOT NULL,
    review_needed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (item_id, incoming, source)
);
"""

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS canalave_schema (version integer PRIMARY KEY);
INSERT INTO canalave_schema (version) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS items (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('file', 'text', 'url')),
    name text NOT NULL,
    content text,
    sha256 text,
    size_bytes bigint,
    classification text NOT NULL CHECK (classification IN ('unknown', 'nsfw')),
    created_at timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz
);
ALTER TABLE items ADD COLUMN IF NOT EXISTS trashed_at timestamptz;
CREATE TABLE IF NOT EXISTS trash_purge_items (
    item_id uuid PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    trashed_at timestamptz NOT NULL,
    include_nsfw boolean NOT NULL,
    error text,
    retry_at timestamptz
);
CREATE TABLE IF NOT EXISTS item_contributors (
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    contributor text NOT NULL,
    contributor_key text NOT NULL,
    PRIMARY KEY (item_id, contributor_key)
);
CREATE INDEX IF NOT EXISTS item_contributors_key_idx ON item_contributors (contributor_key, item_id);
CREATE TABLE IF NOT EXISTS sources (
    id uuid PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id),
    kind text NOT NULL,
    reference text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS metadata (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id),
    namespace text NOT NULL,
    key text NOT NULL,
    value jsonb NOT NULL,
    source text NOT NULL,
    confidence real CHECK (confidence BETWEEN 0 AND 1)
);
CREATE TABLE IF NOT EXISTS tags (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS tags_whitespace_idx ON tags (replace(name, '_', ''));
"""
    + TAG_RULE_SCHEMA
    + """
CREATE TABLE IF NOT EXISTS item_tags (
    item_id uuid NOT NULL REFERENCES items(id),
    tag_id bigint NOT NULL REFERENCES tags(id),
    source text NOT NULL,
    confidence real CHECK (confidence BETWEEN 0 AND 1),
    PRIMARY KEY (item_id, tag_id, source)
);
CREATE TABLE IF NOT EXISTS ingest_jobs (
    id uuid PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id),
    kind text NOT NULL,
    staging_name text,
    status text NOT NULL CHECK (status IN ('queued', 'waiting_capture', 'complete', 'failed')),
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE ingest_jobs ADD COLUMN IF NOT EXISTS item_count bigint;
CREATE INDEX IF NOT EXISTS items_search_idx ON items USING gin
    (to_tsvector('simple', coalesce(name, '') || ' ' || coalesce(content, '')));
CREATE INDEX IF NOT EXISTS items_classification_idx ON items (classification);
CREATE INDEX IF NOT EXISTS items_file_sha_idx ON items (sha256) WHERE kind='file';
CREATE INDEX IF NOT EXISTS sources_item_idx ON sources (item_id);
CREATE INDEX IF NOT EXISTS metadata_item_idx ON metadata (item_id);
CREATE INDEX IF NOT EXISTS metadata_source_idx ON metadata (namespace, source);
CREATE INDEX IF NOT EXISTS metadata_google_search_idx ON metadata USING gin
    (to_tsvector('simple', value::text)) WHERE namespace='google_photos';
CREATE INDEX IF NOT EXISTS metadata_ocr_search_idx ON metadata USING gin
    (to_tsvector('simple', value::text)) WHERE namespace='ocr';
CREATE INDEX IF NOT EXISTS item_tags_tag_idx ON item_tags (tag_id);
CREATE INDEX IF NOT EXISTS ingest_jobs_status_idx ON ingest_jobs (status, created_at);
CREATE INDEX IF NOT EXISTS ingest_jobs_item_idx ON ingest_jobs (item_id);
CREATE TABLE IF NOT EXISTS web_ingest_entries (
    job_id uuid NOT NULL REFERENCES ingest_jobs(id),
    ordinal integer NOT NULL,
    item_id uuid NOT NULL REFERENCES items(id),
    PRIMARY KEY (job_id, ordinal)
);
CREATE INDEX IF NOT EXISTS web_ingest_entries_item_idx ON web_ingest_entries (item_id);
CREATE TABLE IF NOT EXISTS web_ingest_backups (
    item_id uuid PRIMARY KEY,
    snapshot jsonb NOT NULL,
    migrated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS analysis_jobs (
    item_id uuid PRIMARY KEY REFERENCES items(id),
    status text NOT NULL CHECK (status IN ('queued', 'complete', 'skipped')),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    error text,
    model text,
    safety text CHECK (safety IN ('safe', 'uncertain', 'nsfw')),
    reviewed_nsfw boolean,
    updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE analysis_jobs ADD COLUMN IF NOT EXISTS batch_checkpoint jsonb;
ALTER TABLE analysis_jobs ADD COLUMN IF NOT EXISTS remote_lease uuid;
ALTER TABLE analysis_jobs ADD COLUMN IF NOT EXISTS remote_lease_until timestamptz;
CREATE INDEX IF NOT EXISTS analysis_jobs_ready_idx
    ON analysis_jobs (status, next_attempt_at);
CREATE TABLE IF NOT EXISTS deletion_checks (
    item_id uuid PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','clear','suggested','kept','archived','deleted')),
    reason text NOT NULL DEFAULT '',
    model text,
    error text,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS deletion_checks_ready_idx
    ON deletion_checks (status, next_attempt_at);
CREATE TABLE IF NOT EXISTS review_queue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id),
    kind text NOT NULL CHECK (kind IN ('tag', 'safety')),
    suggestion text NOT NULL DEFAULT '',
    source text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (item_id, kind, suggestion, source)
);
CREATE INDEX IF NOT EXISTS review_queue_pending_idx ON review_queue (status, created_at);
CREATE INDEX IF NOT EXISTS review_queue_feedback_idx ON review_queue (suggestion, item_id)
    WHERE kind='tag' AND status IN ('accepted', 'rejected');
CREATE TABLE IF NOT EXISTS collections (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    description text,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE collections ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'media'
    CHECK (kind IN ('media', 'text'));
ALTER TABLE collections ADD COLUMN IF NOT EXISTS system_role text
    CHECK (system_role IN ('archive', 'favorites'));
CREATE UNIQUE INDEX IF NOT EXISTS collections_system_role_idx ON collections (system_role)
    WHERE system_role IS NOT NULL;
CREATE TABLE IF NOT EXISTS collection_items (
    collection_id uuid NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    item_id uuid NOT NULL REFERENCES items(id),
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_id, item_id)
);
CREATE INDEX IF NOT EXISTS collection_items_item_idx ON collection_items (item_id);
CREATE TABLE IF NOT EXISTS text_documents (
    item_id uuid PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    author text NOT NULL DEFAULT '',
    publish_date text NOT NULL DEFAULT '',
    description text NOT NULL DEFAULT '',
    site text NOT NULL DEFAULT ''
);
ALTER TABLE text_documents ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 0;
ALTER TABLE text_documents ADD COLUMN IF NOT EXISTS title text;
CREATE TABLE IF NOT EXISTS text_pages (
    item_id uuid NOT NULL REFERENCES text_documents(item_id) ON DELETE CASCADE,
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    content text NOT NULL,
    source_url text,
    PRIMARY KEY (item_id, ordinal)
);
CREATE TABLE IF NOT EXISTS inbox_control (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    state text NOT NULL CHECK (state IN ('running', 'paused', 'stopped'))
);
INSERT INTO inbox_control (singleton, state) VALUES (true, 'running')
    ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS inbox_jobs (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    device bigint NOT NULL,
    inode bigint NOT NULL,
    size_bytes bigint NOT NULL,
    mtime_ns bigint NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'processing', 'stored', 'failed', 'expired')),
    source_sha256 text,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (name, device, inode, size_bytes, mtime_ns)
);
ALTER TABLE inbox_jobs ADD COLUMN IF NOT EXISTS approved boolean NOT NULL DEFAULT false;
ALTER TABLE inbox_jobs ADD COLUMN IF NOT EXISTS contributor text NOT NULL DEFAULT 'Serena';
ALTER TABLE inbox_jobs ADD COLUMN IF NOT EXISTS item_count bigint;
CREATE INDEX IF NOT EXISTS inbox_jobs_status_idx ON inbox_jobs (status, created_at);
CREATE TABLE IF NOT EXISTS mobile_job_files (
    job_id uuid NOT NULL REFERENCES inbox_jobs(id) ON DELETE CASCADE,
    ordinal bigint NOT NULL,
    sha256 text NOT NULL,
    PRIMARY KEY (job_id, ordinal)
);
CREATE INDEX IF NOT EXISTS mobile_job_files_digest_idx ON mobile_job_files (sha256);
CREATE TABLE IF NOT EXISTS mobile_pending_contributors (
    sha256 text NOT NULL,
    contributor text NOT NULL,
    contributor_key text NOT NULL,
    PRIMARY KEY (sha256, contributor_key)
);
CREATE TABLE IF NOT EXISTS mobile_deleted_files (
    sha256 text PRIMARY KEY,
    deleted_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS inbox_entries (
    job_id uuid NOT NULL REFERENCES inbox_jobs(id),
    ordinal bigint NOT NULL,
    item_id uuid NOT NULL REFERENCES items(id),
    path text NOT NULL,
    parent text NOT NULL,
    basename text NOT NULL,
    sidecar jsonb,
    PRIMARY KEY (job_id, ordinal)
);
CREATE INDEX IF NOT EXISTS inbox_entries_path_idx ON inbox_entries (parent, basename);
CREATE INDEX IF NOT EXISTS inbox_entries_item_idx ON inbox_entries (item_id);
CREATE TABLE IF NOT EXISTS inbox_removed_entries (
    job_id uuid NOT NULL REFERENCES inbox_jobs(id),
    ordinal bigint NOT NULL,
    PRIMARY KEY (job_id, ordinal)
);
CREATE TABLE IF NOT EXISTS pending_blob_deletions (
    sha256 text PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS inbox_metadata (
    job_id uuid NOT NULL REFERENCES inbox_jobs(id),
    ordinal bigint NOT NULL,
    id uuid NOT NULL UNIQUE,
    path text NOT NULL,
    parent text NOT NULL,
    basename text NOT NULL,
    sha256 text NOT NULL,
    sidecar jsonb,
    PRIMARY KEY (job_id, ordinal)
);
CREATE INDEX IF NOT EXISTS inbox_metadata_path_idx ON inbox_metadata (parent, basename);
CREATE TABLE IF NOT EXISTS item_cleanup_backups (
    item_id uuid PRIMARY KEY,
    target_id uuid,
    snapshot jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS ingest_statistics (
    singleton boolean PRIMARY KEY CHECK (singleton),
    duplicate_files bigint NOT NULL DEFAULT 0 CHECK (duplicate_files >= 0)
);
CREATE TABLE IF NOT EXISTS analysis_metrics (
    item_id uuid PRIMARY KEY REFERENCES items(id),
    kind text NOT NULL,
    duration_seconds double precision NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS people (
    id uuid PRIMARY KEY,
    name text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS people_name_idx ON people (lower(name));
CREATE TABLE IF NOT EXISTS faces (
    id uuid PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id),
    ordinal integer NOT NULL,
    box double precision[] NOT NULL,
    embedding real[] NOT NULL,
    person_id uuid REFERENCES people(id),
    candidate_id uuid REFERENCES people(id),
    similarity real,
    status text NOT NULL CHECK (status IN ('pending', 'automatic', 'confirmed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (item_id, ordinal)
);
CREATE INDEX IF NOT EXISTS faces_status_idx ON faces (status, created_at);
CREATE INDEX IF NOT EXISTS faces_person_idx ON faces (person_id, created_at, id);
CREATE TABLE IF NOT EXISTS image_fingerprints (
    item_id uuid PRIMARY KEY REFERENCES items(id),
    dhash text NOT NULL CHECK (length(dhash)=64)
);
CREATE INDEX IF NOT EXISTS image_fingerprint_part1_idx ON image_fingerprints (substr(dhash,1,16));
CREATE INDEX IF NOT EXISTS image_fingerprint_part2_idx ON image_fingerprints (substr(dhash,17,16));
CREATE INDEX IF NOT EXISTS image_fingerprint_part3_idx ON image_fingerprints (substr(dhash,33,16));
CREATE INDEX IF NOT EXISTS image_fingerprint_part4_idx ON image_fingerprints (substr(dhash,49,16));
CREATE TABLE IF NOT EXISTS file_variants (
    sha256 text PRIMARY KEY,
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS file_variants_item_idx ON file_variants(item_id);
CREATE TABLE IF NOT EXISTS duplicate_signatures (
    item_id uuid PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    sha256 text NOT NULL,
    width integer,
    height integer,
    phash text
);
CREATE INDEX IF NOT EXISTS duplicate_signatures_hash_idx ON duplicate_signatures(phash);
UPDATE inbox_jobs j SET item_count=(
    SELECT count(*) FROM inbox_entries e WHERE e.job_id=j.id)
    WHERE j.item_count IS NULL AND j.status IN ('stored','expired');
UPDATE ingest_jobs j SET item_count=greatest(1,(
    SELECT count(*) FROM web_ingest_entries e WHERE e.job_id=j.id))
    WHERE j.item_count IS NULL AND j.status='complete';
"""
)

DATE_INDEX_SCHEMA = f"""
ALTER TABLE items ADD COLUMN IF NOT EXISTS browse_capture_date text;
ALTER TABLE items ADD COLUMN IF NOT EXISTS browse_file_date text;
ALTER TABLE items ADD COLUMN IF NOT EXISTS browse_dates_indexed boolean NOT NULL DEFAULT false;
CREATE OR REPLACE FUNCTION refresh_browse_dates(target_id uuid) RETURNS void
LANGUAGE sql AS $$
    UPDATE items target SET browse_capture_date=coalesce(d.taken,d.exif,d.video),
        browse_file_date=d.file_date,browse_dates_indexed=true
    FROM items i {ITEM_DATES} WHERE target.id=i.id AND i.id=target_id
$$;
CREATE OR REPLACE FUNCTION changed_browse_dates() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        PERFORM refresh_browse_dates(OLD.item_id);
    ELSE
        PERFORM refresh_browse_dates(NEW.item_id);
        IF TG_OP='UPDATE' AND OLD.item_id IS DISTINCT FROM NEW.item_id THEN
            PERFORM refresh_browse_dates(OLD.item_id);
        END IF;
    END IF;
    RETURN NULL;
END
$$;
DROP TRIGGER IF EXISTS metadata_browse_dates ON metadata;
CREATE TRIGGER metadata_browse_dates AFTER INSERT OR UPDATE OR DELETE ON metadata
    FOR EACH ROW EXECUTE FUNCTION changed_browse_dates();
DROP TRIGGER IF EXISTS sources_browse_dates ON sources;
CREATE TRIGGER sources_browse_dates AFTER INSERT OR UPDATE OR DELETE ON sources
    FOR EACH ROW EXECUTE FUNCTION changed_browse_dates();
SELECT refresh_browse_dates(id) FROM items WHERE NOT browse_dates_indexed;
"""


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root, socket, user=None):
        self.root = Path(root)
        self.socket = str(socket)
        self.user = user or pwd.getpwuid(os.getuid()).pw_name
        self.web_migration_conflicts = 0
        self.series = Series(self)

    async def connect(self):
        return await psycopg.AsyncConnection.connect(
            host=self.socket,
            hostaddr="",
            port=5432,
            dbname="postgres",
            user=self.user,
            autocommit=False,
            row_factory=dict_row,
        )

    async def initialize(self):
        async with await self.connect() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS canalave_schema (version integer PRIMARY KEY)"
            )
            cursor = await conn.execute(
                "SELECT max(version) AS version FROM canalave_schema"
            )
            version = (await cursor.fetchone())["version"]
            if version is not None and version not in (1, 2):
                raise RuntimeError("Unsupported Canalave schema version")
            await conn.execute(SCHEMA)
            await conn.execute(DATE_INDEX_SCHEMA)
            await conn.execute("""INSERT INTO mobile_deleted_files (sha256)
                       SELECT DISTINCT f.sha256 FROM inbox_removed_entries r
                       JOIN mobile_job_files f ON f.job_id=r.job_id AND f.ordinal=r.ordinal
                       ON CONFLICT DO NOTHING""")
            await conn.execute("ALTER TABLE people ALTER COLUMN name DROP NOT NULL")
            for role, name in (("archive", "Archive"), ("favorites", "Favorites")):
                await conn.execute(
                    """INSERT INTO collections (id,name,kind,system_role)
                       VALUES (%s,%s,'media',%s) ON CONFLICT DO NOTHING""",
                    (uuid.uuid4(), name, role),
                )
            await conn.execute("""ALTER TABLE analysis_metrics
                   ADD COLUMN IF NOT EXISTS processing_seconds double precision,
                   ADD COLUMN IF NOT EXISTS remote boolean NOT NULL DEFAULT false""")
            await conn.execute(
                """INSERT INTO ingest_statistics (singleton,duplicate_files)
                   VALUES (true,0) ON CONFLICT DO NOTHING"""
            )
            await conn.execute(
                "ALTER TABLE review_queue ADD COLUMN IF NOT EXISTS confidence real CHECK (confidence BETWEEN 0 AND 1)"
            )
            await conn.execute(SERIES_SCHEMA)
            await conn.execute(
                """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                   SELECT i.id,'Serena','serena' FROM items i
                   WHERE NOT EXISTS (SELECT 1 FROM item_contributors c WHERE c.item_id=i.id)
                   ON CONFLICT DO NOTHING"""
            )
            await self._migrate_inbox_metadata(conn)
            cursor = await conn.execute(
                """SELECT (array_agg(id ORDER BY created_at,id))[1] AS id
                   FROM items WHERE kind='file' AND sha256 IS NOT NULL
                   GROUP BY sha256 HAVING count(*)>1"""
            )
            for row in await cursor.fetchall():
                await self._deduplicate_file(conn, row["id"])
            cursor = await conn.execute(
                """SELECT DISTINCT p.sha256 FROM mobile_pending_contributors p
                   WHERE EXISTS (SELECT 1 FROM items i WHERE i.kind='file'
                       AND i.sha256=p.sha256 AND i.archived_at IS NOT NULL)
                   ORDER BY p.sha256"""
            )
            for row in await cursor.fetchall():
                digest = row["sha256"]
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (digest,)
                )
                await conn.execute(
                    """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                       SELECT i.id,p.contributor,p.contributor_key
                       FROM mobile_pending_contributors p
                       CROSS JOIN LATERAL
                           (SELECT id FROM items WHERE kind='file' AND sha256=p.sha256
                            AND archived_at IS NOT NULL ORDER BY created_at,id LIMIT 1) i
                       WHERE p.sha256=%s ON CONFLICT DO NOTHING""",
                    (digest,),
                )
                await conn.execute(
                    """DELETE FROM mobile_pending_contributors p WHERE p.sha256=%s
                       AND EXISTS (SELECT 1 FROM items i WHERE i.kind='file'
                           AND i.sha256=p.sha256 AND i.archived_at IS NOT NULL)""",
                    (digest,),
                )
            await self._normalize_existing_tags(conn)
            await self._convert_nsfw_tags(conn)
            await self._cleanup_pending_tag_reviews(conn)
            cursor = await conn.execute("""SELECT DISTINCT j.id FROM ingest_jobs j
                   JOIN items i ON i.id=j.item_id
                   JOIN web_ingest_entries e ON e.job_id=j.id
                   WHERE j.kind='url' AND j.status='complete' AND i.kind='url'
                   ORDER BY j.id""")
            for row in await cursor.fetchall():
                await self._retire_web_item(conn, row["id"])
            await conn.execute(r"""WITH normalized AS (
                       SELECT id, regexp_replace(
                           replace(replace(value #>> '{}', E'\r\n', E'\n'), E'\r', E'\n'),
                           E'\n([ \t]*\n)+', E'\n', 'g') AS text
                       FROM metadata
                       WHERE namespace='ocr' AND key='text' AND jsonb_typeof(value)='string'
                   )
                   UPDATE metadata m SET value=to_jsonb(normalized.text)
                   FROM normalized WHERE m.id=normalized.id
                     AND m.value IS DISTINCT FROM to_jsonb(normalized.text)""")
            await conn.execute("""INSERT INTO analysis_jobs (item_id, status)
                   SELECT id, 'queued' FROM items
                   WHERE archived_at IS NOT NULL AND kind IN ('text', 'file')
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=items.id)
                   ON CONFLICT DO NOTHING""")
            await conn.execute("""UPDATE analysis_jobs a SET status='queued',
                       next_attempt_at=now(), error=NULL, updated_at=now()
                   FROM items i WHERE a.item_id=i.id AND a.status='skipped'
                     AND i.kind='file' AND i.archived_at IS NOT NULL
                     AND i.name ~* '[.](crw|svg|jfif|wmv)$'""")
            await conn.execute("""INSERT INTO deletion_checks (item_id)
                   SELECT i.id FROM items i JOIN analysis_jobs a ON a.item_id=i.id
                   WHERE i.kind='file' AND i.archived_at IS NOT NULL AND a.status='complete'
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                   ON CONFLICT DO NOTHING""")
        await self._delete_pending_blobs()

    async def _delete_pending_blobs(self):
        async with await self.connect() as conn:
            cursor = await conn.execute("SELECT sha256 FROM pending_blob_deletions")
            digests = [row["sha256"] for row in await cursor.fetchall()]
        for digest in digests:
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("Invalid blob digest")
            async with await self.connect() as conn:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (digest,)
                )
                cursor = await conn.execute(
                    """SELECT EXISTS(SELECT 1 FROM items WHERE sha256=%s
                       UNION ALL SELECT 1 FROM inbox_metadata WHERE sha256=%s
                       UNION ALL SELECT 1 FROM file_variants WHERE sha256=%s) AS used""",
                    (digest, digest, digest),
                )
                if not (await cursor.fetchone())["used"]:
                    path = self.root / "blobs" / digest[:2] / digest
                    path.unlink(missing_ok=True)
                    if path.parent.exists():
                        sync_directory(path.parent)
                    for extension in (".mp4", ".jpg"):
                        preview = self.root / "previews" / (digest + extension)
                        preview.unlink(missing_ok=True)
                    if (self.root / "previews").exists():
                        sync_directory(self.root / "previews")
                await conn.execute(
                    "DELETE FROM pending_blob_deletions WHERE sha256=%s", (digest,)
                )

    async def review_delete(
        self, item_id, confirmed=False, include_nsfw=False, before=None, exact=False
    ):
        item_id = uuid.UUID(item_id)
        if confirmed is not True or type(include_nsfw) is not bool:
            raise ValueError("Confirm permanent item deletion")
        async with await self.connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(647392801)")
            cursor = await conn.execute(
                "SELECT kind,sha256 FROM items WHERE id=%s", (item_id,)
            )
            snapshot = await cursor.fetchone()
            if not snapshot:
                return {"found": False}
            if snapshot["kind"] == "file" and snapshot["sha256"]:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (snapshot["sha256"],),
                )
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT kind,sha256 FROM items WHERE id=%s AND trashed_at IS NOT NULL
                   AND (classification!='nsfw' OR %s)
                   AND (%s::timestamptz IS NULL OR trashed_at <= %s::timestamptz)
                   AND (NOT %s OR trashed_at = %s::timestamptz)
                   FOR UPDATE""",
                (item_id, include_nsfw, before, before, exact, before),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            if item != snapshot:
                return {"found": False, "changed": True}
            if item["sha256"]:
                if item["kind"] == "file":
                    await conn.execute(
                        """INSERT INTO mobile_deleted_files(sha256)
                           SELECT sha256 FROM file_variants WHERE item_id=%s
                           ON CONFLICT DO NOTHING""",
                        (item_id,),
                    )
                    await conn.execute(
                        """INSERT INTO pending_blob_deletions(sha256)
                           SELECT sha256 FROM file_variants WHERE item_id=%s
                           ON CONFLICT DO NOTHING""",
                        (item_id,),
                    )
                    await conn.execute(
                        """INSERT INTO mobile_deleted_files (sha256) VALUES (%s)
                           ON CONFLICT DO NOTHING""",
                        (item["sha256"],),
                    )
                await conn.execute(
                    "INSERT INTO pending_blob_deletions VALUES (%s) ON CONFLICT DO NOTHING",
                    (item["sha256"],),
                )
            await conn.execute(
                """INSERT INTO inbox_removed_entries(job_id,ordinal)
                   SELECT job_id,ordinal FROM inbox_entries WHERE item_id=%s
                   ON CONFLICT DO NOTHING""",
                (item_id,),
            )
            await conn.execute(
                """DELETE FROM web_ingest_entries WHERE item_id=%s OR job_id IN
                   (SELECT id FROM ingest_jobs WHERE item_id=%s)""",
                (item_id, item_id),
            )
            for table in ("inbox_entries", "ingest_jobs"):
                await conn.execute(f"DELETE FROM {table} WHERE item_id=%s", (item_id,))
            await conn.execute(
                "DELETE FROM item_cleanup_backups WHERE item_id=%s OR target_id=%s",
                (item_id, item_id),
            )
            await conn.execute(
                "DELETE FROM web_ingest_backups WHERE item_id=%s", (item_id,)
            )
            await self._delete_item(conn, item_id)
        await self._delete_pending_blobs()
        return {"found": True}

    async def review_trash(self, item_id, include_nsfw=False):
        return await self._change_trash(item_id, True, include_nsfw)

    async def pending_images(self, offset=0, include_nsfw=False, nsfw_only=False):
        if (
            type(offset) is not int
            or not 0 <= offset <= 1000000
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid pending image request")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id,i.name FROM items i JOIN analysis_jobs a ON a.item_id=i.id
                   WHERE a.status='queued' AND i.kind='file' AND i.archived_at IS NOT NULL
                     AND i.trashed_at IS NULL AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND (NOT %s OR i.classification='nsfw')
                     AND i.name ~* '\\.(jpg|jpeg|jfif|png|gif|webp|bmp|tif|tiff|heic|heif|avif|crw|svg)$'
                   ORDER BY i.created_at,i.id LIMIT 31 OFFSET %s""",
                (include_nsfw, nsfw_only, offset),
            )
            rows = await cursor.fetchall()
        return {
            "items": [{"id": str(row["id"]), "name": row["name"]} for row in rows[:30]],
            "more": len(rows) > 30,
        }

    async def pending_trash(self, item_ids, include_nsfw=False, nsfw_only=False):
        if (
            not isinstance(item_ids, list)
            or not 1 <= len(item_ids) <= 30
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid pending image request")
        try:
            ids = list({uuid.UUID(value) for value in item_ids})
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid pending image request") from None
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT a.item_id FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE a.item_id=ANY(%s::uuid[]) AND a.status='queued'
                     AND i.kind='file' AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL
                     AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                     AND (NOT %s OR i.classification='nsfw')
                     AND i.name ~* '\\.(jpg|jpeg|jfif|png|gif|webp|bmp|tif|tiff|heic|heif|avif|crw|svg)$'
                   ORDER BY a.item_id FOR UPDATE OF a SKIP LOCKED""",
                (ids, include_nsfw, nsfw_only),
            )
            eligible = [row["item_id"] for row in await cursor.fetchall()]
            await conn.execute(
                "SELECT id FROM items WHERE id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE",
                (eligible,),
            )
            cursor = await conn.execute(
                """SELECT count(DISTINCT ci.item_id) AS n FROM collection_items ci
                   JOIN collections c ON c.id=ci.collection_id
                   WHERE ci.item_id=ANY(%s::uuid[]) AND c.system_role IS NULL""",
                (eligible,),
            )
            blocked = (await cursor.fetchone())["n"]
            cursor = await conn.execute(
                """UPDATE items SET trashed_at=now() WHERE id=ANY(%s::uuid[])
                   AND trashed_at IS NULL AND (classification!='nsfw' OR %s)
                   AND (NOT %s OR classification='nsfw')
                   AND NOT EXISTS (SELECT 1 FROM collection_items ci
                       JOIN collections c ON c.id=ci.collection_id
                       WHERE ci.item_id=items.id AND c.system_role IS NULL)
                   AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=items.id)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=items.id)
                   RETURNING id""",
                (eligible, include_nsfw, nsfw_only),
            )
            moved = len(await cursor.fetchall())
        result = {"moved": moved, "skipped": len(ids) - moved}
        if blocked:
            result["blocked_by_collection"] = blocked
        return result

    async def trash_restore(self, item_id, include_nsfw=False):
        return await self._change_trash(item_id, False, include_nsfw)

    async def _change_trash(self, item_id, trash, include_nsfw):
        item_id = uuid.UUID(item_id)
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid trash request")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                "SELECT id FROM items WHERE id=%s AND (classification!='nsfw' OR %s) FOR UPDATE",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            if trash:
                cursor = await conn.execute(
                    """SELECT 1 WHERE EXISTS (SELECT 1 FROM series WHERE item_id=%s)
                       OR EXISTS (SELECT 1 FROM series_members WHERE item_id=%s)""",
                    (item_id, item_id),
                )
                if await cursor.fetchone():
                    return {"found": False, "blocked_by_series": True}
                cursor = await conn.execute(
                    """SELECT 1 FROM collection_items ci JOIN collections c ON c.id=ci.collection_id
                       WHERE ci.item_id=%s AND c.system_role IS NULL LIMIT 1""",
                    (item_id,),
                )
                if await cursor.fetchone():
                    return {"found": False, "blocked_by_collection": True}
            cursor = await conn.execute(
                """UPDATE items SET trashed_at=CASE WHEN %s THEN now() ELSE NULL END
                   WHERE id=%s AND (classification!='nsfw' OR %s) RETURNING id""",
                (trash, item_id, include_nsfw),
            )
            return {"found": await cursor.fetchone() is not None}

    async def trash_list(
        self, include_nsfw=False, query="", offset=0, item_kind="all", nsfw_only=False
    ):
        if (
            type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
            or not isinstance(query, str)
            or len(query) > 200
            or type(offset) is not int
            or not 0 <= offset <= 1000000
            or item_kind not in ("all", "media", "text")
        ):
            raise ValueError("Invalid trash filter")
        async with await self.connect() as conn:
            terms, _ = await search_terms(conn, query)
            searching = bool(query.strip())
            cursor = await conn.execute(
                f"""WITH candidates AS MATERIALIZED (
                   SELECT i.id,i.name,i.kind,i.archived_at,i.classification,
                          i.created_at,i.trashed_at,i.content FROM items i
                   WHERE i.trashed_at IS NOT NULL
                   AND (i.classification!='nsfw' OR %s)
                   AND (NOT %s OR i.classification='nsfw')
                   AND (%s='all' OR (%s='text' AND i.kind='text')
                        OR (%s='media' AND i.kind!='text'))
                   AND NOT EXISTS (SELECT 1 FROM trash_purge_items p
                       WHERE p.item_id=i.id AND p.trashed_at=i.trashed_at)
                   ){f", {PORTAL_SEARCH}" if searching else ""}
                   SELECT i.id,i.name,i.kind,i.archived_at
                   FROM {"filtered" if searching else "candidates"} i
                   ORDER BY {"i.relevance DESC,i.term_ranks DESC," if searching else ""}
                       i.trashed_at DESC,i.id DESC LIMIT 31 OFFSET %s""",
                (
                    include_nsfw,
                    nsfw_only,
                    item_kind,
                    item_kind,
                    item_kind,
                    *((terms,) if searching else ()),
                    offset,
                ),
            )
            rows = await cursor.fetchall()
            return {
                "items": [
                    {
                        "id": str(row["id"]),
                        "name": row["name"],
                        "kind": row["kind"],
                        "archived": bool(row["archived_at"]),
                    }
                    for row in rows[:30]
                ],
                "more": len(rows) > 30,
            }

    async def trash_queue_purge(
        self, confirmed=False, include_nsfw=False, nsfw_only=False
    ):
        if (
            confirmed is not True
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Confirm permanent trash deletion")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """INSERT INTO trash_purge_items (item_id,trashed_at,include_nsfw)
                   SELECT id,trashed_at,%s FROM items
                   WHERE trashed_at IS NOT NULL AND (classification!='nsfw' OR %s)
                     AND (NOT %s OR classification='nsfw')
                   ON CONFLICT (item_id) DO UPDATE SET trashed_at=excluded.trashed_at,
                       include_nsfw=excluded.include_nsfw,error=NULL,retry_at=NULL
                   RETURNING item_id""",
                (include_nsfw, include_nsfw, nsfw_only),
            )
            return {"queued": len(await cursor.fetchall())}

    async def trash_purge_status(self):
        async with await self.connect() as conn:
            cursor = await conn.execute("""SELECT count(*) AS pending,
                          count(*) FILTER (WHERE error IS NOT NULL) AS failed,
                          (SELECT count(*) FROM pending_blob_deletions) AS pending_blobs
                   FROM trash_purge_items""")
            return await cursor.fetchone()

    async def trash_purge_next(self):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT item_id,trashed_at,include_nsfw FROM trash_purge_items
                   WHERE retry_at IS NULL OR retry_at <= now()
                   ORDER BY retry_at NULLS FIRST,item_id LIMIT 1"""
            )
            item = await cursor.fetchone()
        if item is None:
            await self._delete_pending_blobs()
            return False
        try:
            await self.review_delete(
                str(item["item_id"]),
                True,
                item["include_nsfw"],
                item["trashed_at"],
                True,
            )
        except Exception as error:
            async with await self.connect() as conn:
                await conn.execute(
                    """UPDATE trash_purge_items SET error=%s,
                           retry_at=now() + interval '1 minute'
                       WHERE item_id=%s AND trashed_at=%s""",
                    (str(error)[:512], item["item_id"], item["trashed_at"]),
                )
            raise
        async with await self.connect() as conn:
            await conn.execute(
                "DELETE FROM trash_purge_items WHERE item_id=%s AND trashed_at=%s",
                (item["item_id"], item["trashed_at"]),
            )
        return True

    async def trash_empty(
        self, confirmed=False, include_nsfw=False, max_items=None, before=None
    ):
        if confirmed is not True or type(include_nsfw) is not bool:
            raise ValueError("Confirm permanent trash deletion")
        if max_items is not None and (type(max_items) is not int or max_items != 1):
            raise ValueError("Invalid trash batch size")
        if before is not None:
            if max_items is None or not isinstance(before, str):
                raise ValueError("Invalid trash cutoff")
            try:
                before = datetime.fromisoformat(before)
                if before.utcoffset() is None:
                    raise ValueError
            except ValueError as error:
                raise ValueError("Invalid trash cutoff") from error
        async with await self.connect() as conn:
            if max_items is not None and before is None:
                cursor = await conn.execute("SELECT now() AS cutoff")
                before = (await cursor.fetchone())["cutoff"]
            cursor = await conn.execute(
                """SELECT id FROM items WHERE trashed_at IS NOT NULL
                   AND (classification!='nsfw' OR %s)
                   AND (%s::timestamptz IS NULL OR trashed_at <= %s::timestamptz)
                   ORDER BY id LIMIT %s""",
                (include_nsfw, before, before, max_items),
            )
            ids = [str(row["id"]) for row in await cursor.fetchall()]
        deleted = 0
        for item_id in ids:
            result = await self.review_delete(item_id, True, include_nsfw, before)
            deleted += bool(result["found"])
        await self._delete_pending_blobs()
        result = {"deleted": deleted}
        if max_items is not None:
            async with await self.connect() as conn:
                cursor = await conn.execute(
                    """SELECT EXISTS(SELECT 1 FROM items WHERE trashed_at IS NOT NULL
                       AND (classification!='nsfw' OR %s) AND trashed_at <= %s) AS remaining""",
                    (include_nsfw, before),
                )
                result["remaining"] = (await cursor.fetchone())["remaining"]
            result["before"] = before.isoformat()
        return result

    async def review_confirm_all(self, item_id, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid review request")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT id FROM items WHERE id=%s AND trashed_at IS NULL
                   AND (classification!='nsfw' OR %s) FOR SHARE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            await conn.execute(
                """UPDATE review_queue SET status='accepted',confidence=NULL
                   WHERE item_id=%s AND kind='tag' AND status='pending'""",
                (item_id,),
            )
        return {"found": True}

    async def _backup_item(self, conn, item_id, target_id=None):
        tables = (
            "sources",
            "item_contributors",
            "metadata",
            "item_tags",
            "review_queue",
            "tag_conflicts",
            "collection_items",
            "analysis_jobs",
            "analysis_metrics",
            "image_fingerprints",
            "file_variants",
            "duplicate_signatures",
            "faces",
            "inbox_entries",
            "ingest_jobs",
            "web_ingest_entries",
        )
        relations = ",".join(
            f"'{table}',coalesce((SELECT jsonb_agg(to_jsonb(r)) FROM {table} r "
            "WHERE r.item_id=i.id),'[]'::jsonb)"
            for table in tables
        )
        await conn.execute(
            f"""INSERT INTO item_cleanup_backups (item_id,target_id,snapshot)
                SELECT id,%s,jsonb_build_object('item',to_jsonb(i),{relations})
                FROM items i WHERE id=%s ON CONFLICT DO NOTHING""",
            (target_id, item_id),
        )

    async def _delete_item(self, conn, item_id):
        for table in (
            "sources",
            "metadata",
            "item_tags",
            "review_queue",
            "collection_items",
            "analysis_jobs",
            "analysis_metrics",
            "image_fingerprints",
            "faces",
        ):
            await conn.execute(f"DELETE FROM {table} WHERE item_id=%s", (item_id,))
        await conn.execute("DELETE FROM items WHERE id=%s", (item_id,))

    async def _migrate_inbox_metadata(self, conn):
        cursor = await conn.execute(
            """SELECT DISTINCT i.id FROM inbox_entries e JOIN items i ON i.id=e.item_id
               WHERE right(lower(e.basename),5)='.json'"""
        )
        ids = [row["id"] for row in await cursor.fetchall()]
        for item_id in ids:
            await self._backup_item(conn, item_id)
        await conn.execute(
            """INSERT INTO inbox_metadata (job_id,ordinal,id,path,parent,basename,sha256,sidecar)
               SELECT e.job_id,e.ordinal,e.item_id,e.path,e.parent,e.basename,i.sha256,e.sidecar
               FROM inbox_entries e JOIN items i ON i.id=e.item_id
               WHERE right(lower(e.basename),5)='.json'
               ON CONFLICT (job_id,ordinal) DO NOTHING"""
        )
        await conn.execute("""DELETE FROM inbox_entries e USING inbox_metadata m
               WHERE e.job_id=m.job_id AND e.ordinal=m.ordinal AND e.item_id=m.id""")
        for item_id in ids:
            await self._delete_item(conn, item_id)

    async def _deduplicate_file(self, conn, item_id, count_ingest=False):
        await conn.execute("SELECT pg_advisory_xact_lock(647392801)")
        cursor = await conn.execute(
            "SELECT sha256 FROM items WHERE id=%s AND kind='file'", (item_id,)
        )
        item = await cursor.fetchone()
        if not item or not item["sha256"]:
            return item_id
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (item["sha256"],)
        )
        cursor = await conn.execute(
            """SELECT i.id,i.size_bytes,sm.series_id FROM items i
               LEFT JOIN series_members sm ON sm.item_id=i.id
               WHERE i.kind='file' AND (i.sha256=%s OR i.id IN (
                   SELECT item_id FROM file_variants WHERE sha256=%s))
               ORDER BY (sm.series_id IS NOT NULL) DESC,i.created_at,i.id""",
            (item["sha256"], item["sha256"]),
        )
        matches = await cursor.fetchall()
        if sum(row["series_id"] is not None for row in matches) > 1:
            raise ValueError("Duplicate files belong to multiple series pages")
        target = matches[0]["id"]
        if len(matches) > 1 and len({row["size_bytes"] for row in matches}) != 1:
            cursor = await conn.execute(
                "SELECT count(DISTINCT sha256) AS n FROM items WHERE id=ANY(%s::uuid[])",
                ([row["id"] for row in matches],),
            )
            if (await cursor.fetchone())["n"] == 1:
                raise ValueError("Identical file digests have inconsistent sizes")
        for row in matches:
            await conn.execute(
                """INSERT INTO file_variants(sha256,item_id)
                   SELECT sha256,%s FROM items WHERE id=%s ON CONFLICT DO NOTHING""",
                (target, row["id"]),
            )
        if len(matches) > 1:
            target = await self._merge_file_matches(conn, matches, count_ingest)
        return await self._deduplicate_image(conn, target, count_ingest)

    async def _deduplicate_image(self, conn, item_id, count_ingest=False):
        cursor = await conn.execute(
            """SELECT i.id,i.sha256,i.trashed_at,sm.series_id FROM items i
               LEFT JOIN series_members sm ON sm.item_id=i.id WHERE i.id=%s""",
            (item_id,),
        )
        item = await cursor.fetchone()
        if not item or item["trashed_at"]:
            return item_id
        path = self.root / "blobs" / item["sha256"][:2] / item["sha256"]
        signature = await asyncio.to_thread(image_signature, path)
        await conn.execute(
            """INSERT INTO duplicate_signatures(item_id,sha256,width,height,phash)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT(item_id) DO UPDATE SET
               sha256=excluded.sha256,width=excluded.width,height=excluded.height,phash=excluded.phash""",
            (
                item_id,
                item["sha256"],
                *(signature[:3] if signature else (None, None, None)),
            ),
        )
        if signature is None:
            return item_id
        fingerprint = signature[2]
        cursor = await conn.execute(
            """SELECT i.id,i.sha256,i.size_bytes,sm.series_id,d.width*d.height AS pixels
               FROM duplicate_signatures d
               JOIN items i ON i.id=d.item_id
               LEFT JOIN series_members sm ON sm.item_id=i.id
               WHERE d.item_id!=%s AND i.trashed_at IS NULL
                 AND d.sha256=i.sha256 AND d.phash IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM analysis_jobs a WHERE a.item_id=i.id
                     AND a.remote_lease_until > clock_timestamp())
                 AND abs(d.width::float/d.height - %s) <= %s
                 AND bit_count(d.phash::bit(64) # %s::bit(64)) <= 8
                 AND NOT (sm.series_id IS NOT NULL AND %s::uuid IS NOT NULL)
               ORDER BY (sm.series_id IS NOT NULL) DESC,i.created_at,i.id""",
            (
                item_id,
                signature[0] / signature[1],
                signature[0] / signature[1] * 0.003,
                fingerprint,
                item["series_id"],
            ),
        )
        for candidate in await cursor.fetchall():
            other = self.root / "blobs" / candidate["sha256"][:2] / candidate["sha256"]
            comparison = await asyncio.to_thread(image_signature, other)
            if not await asyncio.to_thread(same_image, signature, comparison):
                continue
            matches = [candidate, item]
            if item["series_id"] is not None or (
                candidate["series_id"] is None
                and signature[0] * signature[1] > candidate["pixels"]
            ):
                matches.reverse()
            return await self._merge_file_matches(conn, matches, count_ingest)
        return item_id

    async def deduplicate_next(self):
        async with await self.connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(647392801)")
            cursor = await conn.execute(
                """SELECT i.id FROM items i LEFT JOIN duplicate_signatures d ON d.item_id=i.id
                   WHERE i.kind='file' AND i.sha256 IS NOT NULL AND i.archived_at IS NOT NULL
                     AND i.trashed_at IS NULL AND (d.item_id IS NULL OR d.sha256!=i.sha256)
                     AND NOT EXISTS (SELECT 1 FROM analysis_jobs a WHERE a.item_id=i.id
                         AND a.remote_lease_until > clock_timestamp())
                   ORDER BY i.created_at,i.id LIMIT 1"""
            )
            item = await cursor.fetchone()
            if not item:
                return False
            await self._deduplicate_file(conn, item["id"], count_ingest=True)
            return True

    async def _merge_file_matches(self, conn, matches, count_ingest):
        target = matches[0]["id"]
        if sum(row["series_id"] is not None for row in matches) > 1:
            raise ValueError("Duplicate files belong to multiple series pages")
        if len(matches) < 2:
            return target
        ids = [row["id"] for row in matches]
        await conn.execute(
            """SELECT item_id FROM analysis_jobs WHERE item_id=ANY(%s::uuid[])
               ORDER BY item_id FOR UPDATE""",
            (ids,),
        )
        await conn.execute(
            "SELECT id FROM items WHERE id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE",
            (ids,),
        )
        if any(row["id"] == target for row in matches[1:]):
            raise ValueError("Identical file digests have inconsistent sizes")
        await self._backup_item(conn, target)
        for duplicate in matches[1:]:
            original = duplicate["id"]
            await self._backup_item(conn, original, target)
            for table in (
                "sources",
                "metadata",
                "ingest_jobs",
                "inbox_entries",
                "web_ingest_entries",
                "file_variants",
            ):
                await conn.execute(
                    f"UPDATE {table} SET item_id=%s WHERE item_id=%s",
                    (target, original),
                )
            await conn.execute(
                """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                   SELECT %s,contributor,contributor_key FROM item_contributors
                   WHERE item_id=%s ON CONFLICT DO NOTHING""",
                (target, original),
            )
            await conn.execute(
                """INSERT INTO item_tags (item_id,tag_id,source,confidence)
                   SELECT %s,tag_id,source,confidence FROM item_tags WHERE item_id=%s
                   ON CONFLICT (item_id,tag_id,source) DO UPDATE
                   SET confidence=greatest(item_tags.confidence,excluded.confidence)""",
                (target, original),
            )
            await conn.execute(
                """INSERT INTO collection_items (collection_id,item_id,added_at)
                   SELECT collection_id,%s,added_at FROM collection_items WHERE item_id=%s
                   ON CONFLICT (collection_id,item_id) DO UPDATE
                   SET added_at=least(collection_items.added_at,excluded.added_at)""",
                (target, original),
            )
            await conn.execute(
                """INSERT INTO review_queue (item_id,kind,suggestion,source,status,created_at,confidence)
                   SELECT %s,kind,suggestion,source,status,created_at,confidence
                   FROM review_queue WHERE item_id=%s
                   ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE
                   SET status=CASE
                         WHEN review_queue.status='rejected' OR excluded.status='rejected' THEN 'rejected'
                         WHEN review_queue.status='accepted' OR excluded.status='accepted' THEN 'accepted'
                         ELSE 'pending' END,
                       created_at=least(review_queue.created_at,excluded.created_at),
                       confidence=greatest(review_queue.confidence,excluded.confidence)""",
                (target, original),
            )
            await conn.execute(
                """INSERT INTO tag_conflicts
                   (item_id,incoming,source,candidates,review_needed,created_at)
                   SELECT %s,incoming,source,candidates,review_needed,created_at
                   FROM tag_conflicts WHERE item_id=%s
                   ON CONFLICT (item_id,incoming,source) DO UPDATE SET
                     candidates=ARRAY(SELECT DISTINCT unnest(
                       tag_conflicts.candidates || EXCLUDED.candidates) ORDER BY 1),
                     review_needed=tag_conflicts.review_needed OR EXCLUDED.review_needed,
                     created_at=least(tag_conflicts.created_at,EXCLUDED.created_at)""",
                (target, original),
            )
            await conn.execute(
                """INSERT INTO analysis_jobs
                     (item_id,status,next_attempt_at,error,model,safety,reviewed_nsfw,updated_at)
                   SELECT %s,status,next_attempt_at,error,model,safety,reviewed_nsfw,updated_at
                   FROM analysis_jobs WHERE item_id=%s
                   ON CONFLICT (item_id) DO UPDATE
                   SET status=CASE
                         WHEN analysis_jobs.status='complete' OR excluded.status='complete' THEN 'complete'
                         WHEN analysis_jobs.status='queued' OR excluded.status='queued' THEN 'queued'
                         ELSE 'skipped' END,
                       next_attempt_at=least(analysis_jobs.next_attempt_at,excluded.next_attempt_at),
                       error=CASE WHEN analysis_jobs.status='complete' OR excluded.status='complete'
                                  THEN NULL ELSE coalesce(analysis_jobs.error,excluded.error) END,
                       model=coalesce(analysis_jobs.model,excluded.model),
                       safety=CASE
                         WHEN analysis_jobs.safety='nsfw' OR excluded.safety='nsfw' THEN 'nsfw'
                         WHEN analysis_jobs.safety='uncertain' OR excluded.safety='uncertain' THEN 'uncertain'
                         ELSE coalesce(analysis_jobs.safety,excluded.safety) END,
                       updated_at=greatest(analysis_jobs.updated_at,excluded.updated_at),
                       reviewed_nsfw=CASE
                         WHEN analysis_jobs.reviewed_nsfw=true OR excluded.reviewed_nsfw=true THEN true
                         WHEN analysis_jobs.reviewed_nsfw=false OR excluded.reviewed_nsfw=false THEN false END""",
                (target, original),
            )
            await conn.execute(
                """UPDATE items target SET classification=CASE
                     WHEN target.classification='nsfw' OR original.classification='nsfw'
                     THEN 'nsfw' ELSE target.classification END,
                     archived_at=least(target.archived_at,original.archived_at)
                   FROM items original WHERE target.id=%s AND original.id=%s""",
                (target, original),
            )
            for table, columns in (
                ("image_fingerprints", "dhash"),
                (
                    "analysis_metrics",
                    "kind,duration_seconds,completed_at,processing_seconds,remote",
                ),
            ):
                await conn.execute(
                    f"""INSERT INTO {table} (item_id,{columns})
                        SELECT %s,{columns} FROM {table} WHERE item_id=%s
                        ON CONFLICT DO NOTHING""",
                    (target, original),
                )
            await conn.execute(
                """UPDATE faces SET item_id=%s,ordinal=ordinal+
                     (SELECT coalesce(max(ordinal),-1)+1 FROM faces WHERE item_id=%s)
                   WHERE item_id=%s""",
                (target, target, original),
            )
            await self._delete_item(conn, original)
        if count_ingest:
            await conn.execute(
                """UPDATE ingest_statistics SET duplicate_files=duplicate_files+%s
                   WHERE singleton""",
                (len(matches) - 1,),
            )
        await conn.execute(
            """DELETE FROM item_tags it USING tags t,review_queue r
               WHERE it.item_id=%s AND it.tag_id=t.id AND r.item_id=it.item_id
                 AND r.kind='tag' AND r.source='user' AND r.status='rejected'
                 AND r.suggestion=t.name""",
            (target,),
        )
        return target

    async def _normalize_existing_tags(self, conn):
        cursor = await conn.execute("""SELECT name FROM tags UNION
               SELECT suggestion AS name FROM review_queue WHERE kind='tag'""")
        changes = []
        empty = []
        for row in await cursor.fetchall():
            old = row["name"]
            new = normalize_tag(old)
            if not new:
                empty.append(old)
            if new and old != new:
                changes.append((old, new))
        if empty:
            await conn.execute(
                """DELETE FROM item_tags it USING tags t
                   WHERE it.tag_id=t.id AND t.name=ANY(%s::text[])""",
                (empty,),
            )
            await conn.execute("DELETE FROM tags WHERE name=ANY(%s::text[])", (empty,))
            await conn.execute(
                """DELETE FROM review_queue WHERE kind='tag'
                   AND suggestion=ANY(%s::text[])""",
                (empty,),
            )
        if not changes:
            return
        await conn.execute(
            "CREATE TEMP TABLE tag_name_changes (old text PRIMARY KEY, new text NOT NULL) ON COMMIT DROP"
        )
        async with conn.cursor() as cursor:
            await cursor.executemany(
                "INSERT INTO tag_name_changes (old,new) VALUES (%s,%s)", changes
            )
        await conn.execute(
            """INSERT INTO tags (name) SELECT DISTINCT new FROM tag_name_changes
               ON CONFLICT DO NOTHING"""
        )
        await conn.execute(
            """INSERT INTO item_tags (item_id, tag_id, source, confidence)
               SELECT it.item_id, new_tag.id, it.source, max(it.confidence)
               FROM item_tags it JOIN tags old_tag ON old_tag.id=it.tag_id
               JOIN tag_name_changes c ON c.old=old_tag.name
               JOIN tags new_tag ON new_tag.name=c.new
               GROUP BY it.item_id, new_tag.id, it.source
               ON CONFLICT (item_id, tag_id, source) DO UPDATE
               SET confidence=greatest(item_tags.confidence, EXCLUDED.confidence)"""
        )
        await conn.execute("""DELETE FROM item_tags it USING tags t, tag_name_changes c
               WHERE it.tag_id=t.id AND t.name=c.old""")
        await conn.execute(
            """INSERT INTO review_queue (item_id,kind,suggestion,source,status,created_at)
               SELECT r.item_id,r.kind,c.new,r.source,
                      CASE max(CASE r.status WHEN 'accepted' THEN 2
                                   WHEN 'rejected' THEN 1 ELSE 0 END)
                           WHEN 2 THEN 'accepted' WHEN 1 THEN 'rejected' ELSE 'pending' END,
                      min(r.created_at)
               FROM review_queue r JOIN tag_name_changes c ON c.old=r.suggestion
               WHERE r.kind='tag' GROUP BY r.item_id,r.kind,c.new,r.source
               ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE
               SET status=CASE
                   WHEN review_queue.status='accepted' OR EXCLUDED.status='accepted' THEN 'accepted'
                   WHEN review_queue.status='rejected' OR EXCLUDED.status='rejected' THEN 'rejected'
                   ELSE 'pending' END,
                   created_at=least(review_queue.created_at, EXCLUDED.created_at)"""
        )
        await conn.execute("""DELETE FROM review_queue r USING tag_name_changes c
               WHERE r.kind='tag' AND r.suggestion=c.old""")
        await conn.execute(
            """UPDATE review_queue r SET status='accepted'
               WHERE r.kind='tag' AND r.source='user' AND r.status='rejected'
                 AND r.suggestion IN (SELECT new FROM tag_name_changes)
                 AND EXISTS (SELECT 1 FROM review_queue other
                             WHERE other.item_id=r.item_id AND other.kind='tag'
                               AND other.suggestion=r.suggestion AND other.status='accepted')"""
        )
        await conn.execute("""INSERT INTO item_tags (item_id,tag_id,source)
               SELECT DISTINCT r.item_id,t.id,r.source
               FROM review_queue r JOIN tags t ON t.name=r.suggestion
               WHERE r.kind='tag' AND r.status='accepted'
                 AND r.suggestion IN (SELECT new FROM tag_name_changes)
               ON CONFLICT DO NOTHING""")
        await conn.execute("""DELETE FROM tags t USING tag_name_changes c
               WHERE t.name=c.old AND NOT EXISTS
                 (SELECT 1 FROM item_tags it WHERE it.tag_id=t.id)""")

    async def _convert_nsfw_tags(self, conn):
        await conn.execute(
            """INSERT INTO analysis_jobs (item_id,status,reviewed_nsfw)
               SELECT DISTINCT it.item_id,'queued',true
               FROM item_tags it JOIN tags t ON t.id=it.tag_id WHERE t.name='nsfw'
               ON CONFLICT (item_id) DO UPDATE SET reviewed_nsfw=true,updated_at=now()"""
        )
        await conn.execute("""UPDATE items SET classification='nsfw'
               WHERE id IN (SELECT it.item_id FROM item_tags it JOIN tags t ON t.id=it.tag_id
                            WHERE t.name='nsfw')""")
        await conn.execute(
            """INSERT INTO review_queue (item_id,kind,suggestion,source,status,created_at)
               SELECT item_id,'safety','',source,status,created_at
               FROM review_queue WHERE kind='tag' AND suggestion='nsfw'
               ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE SET status=CASE
                 WHEN review_queue.status='accepted' OR EXCLUDED.status='accepted' THEN 'accepted'
                 WHEN review_queue.status='rejected' OR EXCLUDED.status='rejected' THEN 'rejected'
                 ELSE 'pending' END"""
        )
        await conn.execute(
            "DELETE FROM review_queue WHERE kind='tag' AND suggestion='nsfw'"
        )
        await conn.execute(
            "DELETE FROM item_tags it USING tags t WHERE it.tag_id=t.id AND t.name='nsfw'"
        )
        await conn.execute("DELETE FROM tags WHERE name='nsfw'")

    async def _cleanup_pending_tag_reviews(self, conn):
        await conn.execute(
            """DELETE FROM review_queue WHERE kind='tag' AND status='pending'
               AND source='opencv:mobilenetv2'"""
        )
        cur = await conn.execute("""SELECT r.id,r.suggestion,m.value FROM review_queue r
               JOIN metadata m ON m.item_id=r.item_id AND m.source=r.source
                 AND m.namespace='analysis' AND m.key='model_results'
               WHERE r.kind='tag' AND r.status='pending'""")
        remove = set()
        for row in await cur.fetchall():
            models = row["value"]
            if not isinstance(models, dict):
                continue
            for result in models.values():
                if not isinstance(result, dict):
                    continue
                tags = result.get("tags")
                if not isinstance(tags, list):
                    continue
                for tag in tags:
                    if (
                        isinstance(tag, dict)
                        and tag.get("confidence") == "high"
                        and isinstance(tag.get("name"), str)
                        and normalize_tag(tag["name"]) == row["suggestion"]
                    ):
                        remove.add(row["id"])
        if remove:
            await conn.execute(
                "DELETE FROM review_queue WHERE id=ANY(%s::bigint[]) AND status='pending'",
                (list(remove),),
            )

    async def submit(
        self,
        kind,
        value,
        name,
        nsfw,
        provenance,
        contributor="Serena",
        source_kind="discord",
    ):
        contributor = contributor_name(contributor)
        if (
            kind not in {"file", "text", "url"}
            or not isinstance(nsfw, bool)
            or source_kind not in {"discord", "android"}
        ):
            raise ValueError("Invalid submission")
        if not isinstance(value, str) or not value or not isinstance(name, str):
            raise ValueError("Invalid submission")
        story = kind in {"text", "url"} and story_source(value)
        story_from_text = bool(story and kind == "text")
        if kind == "text" and not story and re.fullmatch(r"https?://\S+", value):
            raise ValueError("Unsupported text source URL.")
        if story:
            kind = "url"
            nsfw = True
        staged_size = None
        if kind == "file":
            try:
                if uuid.UUID(value).hex != value:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Invalid staged file") from exc
            if not (self.root / "staging" / value).is_file():
                raise ValueError("Staged file is missing")
            try:
                staged_size = (self.root / "staging" / value).stat().st_size
            except OSError as exc:
                raise ValueError("Staged file is missing") from exc
        item_id, job_id, source_id = (uuid.uuid4() for _ in range(3))
        async with await self.connect() as conn:
            await conn.execute(
                """INSERT INTO items (id, kind, name, content, classification, size_bytes)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (
                    item_id,
                    (
                        "text"
                        if story or (kind == "file" and name.lower().endswith(".txt"))
                        else kind
                    ),
                    name,
                    value if kind != "file" and not story else None,
                    "nsfw" if nsfw else "unknown",
                    staged_size,
                ),
            )
            await conn.execute(
                """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                   VALUES (%s,%s,%s)""",
                (item_id, contributor, contributor.casefold()),
            )
            await conn.execute(
                "INSERT INTO sources (id, item_id, kind, reference, metadata) "
                "VALUES (%s, %s, %s, %s, %s::jsonb)",
                (
                    source_id,
                    item_id,
                    source_kind,
                    value if kind == "url" else None,
                    json.dumps(provenance),
                ),
            )
            await conn.execute(
                "INSERT INTO ingest_jobs (id, item_id, kind, staging_name, status) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    job_id,
                    item_id,
                    "story_text" if story_from_text else "story" if story else kind,
                    value if kind == "file" else None,
                    (
                        "waiting_capture"
                        if kind == "url" and not story and not source_url(value)
                        else "queued"
                    ),
                ),
            )
        return {
            "item_id": str(item_id),
            "job_id": str(job_id),
            "kind": kind,
            "status": (
                "waiting_capture"
                if kind == "url" and not story and not source_url(value)
                else "queued"
            ),
        }

    async def process_next(self, on_start=None):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT j.id, j.item_id, j.kind, j.staging_name, i.classification,
                          i.kind AS item_kind, i.name,
                          CASE WHEN j.kind IN ('story','story_text') THEN
                            (SELECT s.reference FROM sources s WHERE s.item_id=i.id
                             AND s.kind IN ('discord','android') ORDER BY s.imported_at LIMIT 1)
                          ELSE i.content END AS content
                   FROM ingest_jobs j JOIN items i ON i.id = j.item_id
                   WHERE j.status = 'queued' AND i.trashed_at IS NULL
                   ORDER BY CASE WHEN j.kind='file' THEN 0 WHEN j.kind='url' THEN 1 ELSE 2 END,
                            CASE WHEN j.kind='file' THEN i.size_bytes END NULLS LAST,
                            j.created_at,j.id
                   FOR UPDATE OF j SKIP LOCKED LIMIT 1"""
            )
            job = await cursor.fetchone()
            if job is None:
                return
            if on_start is not None:
                on_start()
            if job["kind"] in {"story", "story_text"}:
                try:
                    async with conn.transaction():
                        async with asyncio.timeout(600):
                            await self._process_story(conn, job)
                except psycopg.errors.ProgramLimitExceeded:
                    await conn.execute(
                        "UPDATE ingest_jobs SET status='failed', error=%s, updated_at=now() WHERE id=%s",
                        ("Story exceeds the full-text search limit.", job["id"]),
                    )
                except (
                    IngestError,
                    ValueError,
                    TypeError,
                    KeyError,
                    OSError,
                    TimeoutError,
                ) as exc:
                    error = (
                        str(exc)
                        if isinstance(exc, IngestError)
                        else (
                            "Source request timed out."
                            if isinstance(exc, TimeoutError)
                            else "Source metadata or storage failed."
                        )
                    )
                    await conn.execute(
                        "UPDATE ingest_jobs SET status='failed', error=%s, updated_at=now() WHERE id=%s",
                        (error, job["id"]),
                    )
                return
            if job["kind"] == "url":
                try:
                    async with conn.transaction():
                        async with asyncio.timeout(600):
                            await self._process_web(conn, job)
                except (
                    IngestError,
                    ValueError,
                    TypeError,
                    KeyError,
                    OSError,
                    TimeoutError,
                ) as exc:
                    error = (
                        str(exc)
                        if isinstance(exc, IngestError)
                        else (
                            "Source request timed out."
                            if isinstance(exc, TimeoutError)
                            else "Source metadata or storage failed."
                        )
                    )
                    await conn.execute(
                        "UPDATE ingest_jobs SET status='failed', error=%s, updated_at=now() WHERE id=%s",
                        (error, job["id"]),
                    )
                return
            if job["kind"] == "file" and job["item_kind"] == "text":
                try:
                    content, original_digest = await asyncio.to_thread(
                        read_text_file, self.root / "staging" / job["staging_name"]
                    )
                    async with conn.transaction():
                        await conn.execute(
                            "SELECT to_tsvector('simple', %s)",
                            (job["name"] + " " + content,),
                        )
                        digest, size = await self.store_blob(conn, job)
                        if digest != original_digest:
                            raise ValueError("Text file changed during import.")
                        await conn.execute(
                            """UPDATE items SET content=%s,sha256=%s,size_bytes=%s,
                               archived_at=now() WHERE id=%s""",
                            (content, digest, size, job["item_id"]),
                        )
                        await conn.execute(
                            """INSERT INTO analysis_jobs (item_id,status) VALUES (%s,'queued')
                               ON CONFLICT DO NOTHING""",
                            (job["item_id"],),
                        )
                        await conn.execute(
                            """UPDATE ingest_jobs SET status='complete',error=NULL,updated_at=now()
                               WHERE id=%s""",
                            (job["id"],),
                        )
                except psycopg.errors.ProgramLimitExceeded:
                    await conn.execute(
                        "UPDATE ingest_jobs SET status='failed',error=%s,updated_at=now() WHERE id=%s",
                        (
                            "Text exceeds the full-text search limit; staged data was retained.",
                            job["id"],
                        ),
                    )
                    return
                except (OSError, ValueError) as error:
                    message = (
                        str(error)
                        if isinstance(error, ValueError)
                        else "Text file could not be read."
                    )
                    await conn.execute(
                        "UPDATE ingest_jobs SET status='failed',error=%s,updated_at=now() WHERE id=%s",
                        (f"{message} Staged data was retained.", job["id"]),
                    )
                    return
                (self.root / "staging" / job["staging_name"]).unlink(missing_ok=True)
                return
            try:
                digest, size = await self.store_blob(conn, job)
            except (OSError, ValueError):
                await conn.execute(
                    "UPDATE ingest_jobs SET status='failed', error=%s, updated_at=now() WHERE id=%s",
                    ("Local storage failed; staged data was retained.", job["id"]),
                )
                return
            await conn.execute(
                "UPDATE items SET sha256=%s, size_bytes=%s, archived_at=now() WHERE id=%s",
                (digest, size, job["item_id"]),
            )
            await conn.execute(
                "UPDATE ingest_jobs SET status='complete', updated_at=now() WHERE id=%s",
                (job["id"],),
            )
            await conn.execute(
                "INSERT INTO analysis_jobs (item_id, status) VALUES (%s, 'queued') "
                "ON CONFLICT DO NOTHING",
                (job["item_id"],),
            )
            if job["kind"] == "file":
                await self._deduplicate_file(conn, job["item_id"], count_ingest=True)
        if job["kind"] == "file":
            (self.root / "staging" / job["staging_name"]).unlink(missing_ok=True)

    async def _process_story(self, conn, job):
        async with Client() as client:
            story = await describe_story(client, job["content"])
        content = "\n\n* * *\n\n".join(page["content"] for page in story["pages"])
        if "\x00" in content or any(
            "\x00" in story[field] or len(story[field]) > limit
            for field, limit in (
                ("title", 200),
                ("author", 200),
                ("date", 64),
                ("description", 4096),
            )
        ):
            raise IngestError("Story contains unsupported text or metadata.")
        await conn.execute(
            "SELECT to_tsvector('simple', %s)", (story["title"] + " " + content,)
        )
        digest, size = await self.store_blob(conn, {"kind": "text", "content": content})
        await conn.execute(
            """UPDATE items SET kind='text',name=%s,content=%s,classification='nsfw',
               sha256=%s,size_bytes=%s,archived_at=now() WHERE id=%s""",
            (story["title"], content, digest, size, job["item_id"]),
        )
        await conn.execute(
            """INSERT INTO text_documents (item_id,author,publish_date,description,site)
               VALUES (%s,%s,%s,%s,%s)""",
            (
                job["item_id"],
                story["author"],
                story["date"],
                story["description"],
                story["site"],
            ),
        )
        for ordinal, page in enumerate(story["pages"]):
            await conn.execute(
                """INSERT INTO text_pages (item_id,ordinal,content,source_url)
                   VALUES (%s,%s,%s,%s)""",
                (job["item_id"], ordinal, page["content"], page["url"]),
            )
        metadata = {
            "author": story["author"],
            "date": story["date"],
            "description": story["description"],
            "tags": story["tags"],
            "source_url": story["url"],
        }
        await conn.execute(
            """INSERT INTO sources (id,item_id,kind,reference,metadata)
               VALUES (%s,%s,%s,%s,%s::jsonb)""",
            (
                uuid.uuid4(),
                job["item_id"],
                story["site"],
                story["url"],
                json.dumps(metadata),
            ),
        )
        for key, value in metadata.items():
            if value:
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'web',%s,%s::jsonb,%s)""",
                    (job["item_id"], key, json.dumps(value), story["site"]),
                )
        tags = list(story["tags"])
        if story["author"]:
            tags.append(f"author_{story['author']}")
        if job["kind"] == "story_text":
            tags.append("erotica")
        await self._add_tags(conn, job["item_id"], tags, story["site"])
        await conn.execute(
            """INSERT INTO analysis_jobs (item_id,status,reviewed_nsfw)
               VALUES (%s,'queued',true) ON CONFLICT DO NOTHING""",
            (job["item_id"],),
        )
        await conn.execute(
            "UPDATE ingest_jobs SET status='complete',error=NULL,updated_at=now() WHERE id=%s",
            (job["id"],),
        )

    async def _process_web(self, conn, job):
        staged = []
        try:
            async with Client() as client:
                post = await describe(client, job["content"])
                media = post["media"]
                if not media or len(media) > 50:
                    raise IngestError(
                        "Post has no supported media or exceeds the media limit."
                    )
                prepared = []
                total = 0
                extensions = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/gif": ".gif",
                    "image/webp": ".webp",
                    "video/mp4": ".mp4",
                    "video/webm": ".webm",
                    "video/quicktime": ".mov",
                }
                for url, hosts, headers in media:
                    if not isinstance(url, str):
                        raise IngestError(
                            "Source did not provide an original media URL."
                        )
                    payload, mime = await client.read(
                        url, hosts, 100 * 1024 * 1024, headers=headers, media=True
                    )
                    total += len(payload)
                    if total > 500 * 1024 * 1024:
                        raise IngestError("Post media exceeds the total size limit.")
                    fd, name = tempfile.mkstemp(dir=self.root / "staging")
                    stage = Path(name)
                    staged.append(stage)
                    with os.fdopen(fd, "wb") as file:
                        file.write(payload)
                        file.flush()
                        os.fsync(file.fileno())
                    prepared.append((stage, extensions[mime]))
            tags = []
            if len(post["tags"]) > 2048:
                raise IngestError("Post exceeds the tag limit.")
            for name in post["tags"]:
                if isinstance(name, str):
                    name = normalize_tag(name)
                    if len(name) > 1024 or (name and not name.isprintable()):
                        raise IngestError("Post contains an unsupported tag.")
                    if name == "nsfw":
                        post["nsfw"] = True
                    elif name:
                        tags.append(name)
            downloaded = []
            for stage, suffix in prepared:
                digest, size = await self.store_blob(
                    conn, {"kind": "file", "staging_name": stage.name}
                )
                target = self.root / "blobs" / digest[:2] / digest

                def verify_blob():
                    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd, "rb") as file:
                        info = os.fstat(file.fileno())
                        return os.path.samestat(info, stage.stat()) or (
                            info.st_size == size
                            and hashlib.file_digest(file, "sha256").hexdigest()
                            == digest
                        )

                if not await asyncio.to_thread(verify_blob):
                    raise IngestError("Existing archived blob does not match.")
                downloaded.append((digest, size, suffix))
            for ordinal, (digest, size, suffix) in enumerate(downloaded):
                existing = await conn.execute(
                    """SELECT s.id AS source_id,s.item_id FROM sources s JOIN items i ON i.id=s.item_id
                       WHERE s.kind=%s AND s.reference=%s AND s.metadata->>'ordinal'=%s
                         AND (i.sha256=%s OR EXISTS (
                             SELECT 1 FROM file_variants v WHERE v.item_id=i.id AND v.sha256=%s))
                         LIMIT 1""",
                    (post["site"], post["url"], str(ordinal), digest, digest),
                )
                previous = await existing.fetchone()
                metadata = {
                    **post["metadata"],
                    "tags": post["tags"],
                    "ordinal": ordinal,
                }
                if previous:
                    item_id = previous["item_id"]
                    if job["classification"] == "nsfw":
                        await conn.execute(
                            "UPDATE items SET classification='nsfw' WHERE id=%s",
                            (previous["item_id"],),
                        )
                        await conn.execute(
                            "UPDATE analysis_jobs SET reviewed_nsfw=true WHERE item_id=%s",
                            (previous["item_id"],),
                        )
                    elif post["nsfw"]:
                        await conn.execute(
                            """UPDATE items SET classification='nsfw'
                               WHERE id=%s AND NOT EXISTS (
                                 SELECT 1 FROM analysis_jobs WHERE item_id=%s
                                 AND reviewed_nsfw IS NOT NULL)""",
                            (previous["item_id"], previous["item_id"]),
                        )
                    await conn.execute(
                        "UPDATE sources SET metadata=%s::jsonb WHERE id=%s",
                        (json.dumps(metadata), previous["source_id"]),
                    )
                    await conn.execute(
                        "DELETE FROM metadata WHERE item_id=%s AND namespace='web' AND source=%s",
                        (item_id, post["site"]),
                    )
                else:
                    item_id = uuid.uuid4()
                    name = f"{post['site']}-{job['id']}-{ordinal + 1}{suffix}"
                    await conn.execute(
                        """INSERT INTO items (id,kind,name,sha256,size_bytes,classification,archived_at)
                           VALUES (%s,'file',%s,%s,%s,%s,now())""",
                        (
                            item_id,
                            name,
                            digest,
                            size,
                            (
                                "nsfw"
                                if post["nsfw"] or job["classification"] == "nsfw"
                                else "unknown"
                            ),
                        ),
                    )
                    item_id = await self._deduplicate_file(
                        conn, item_id, count_ingest=True
                    )
                    await conn.execute(
                        """INSERT INTO sources (id,item_id,kind,reference,metadata)
                           VALUES (%s,%s,%s,%s,%s::jsonb)""",
                        (
                            uuid.uuid4(),
                            item_id,
                            post["site"],
                            post["url"],
                            json.dumps(metadata),
                        ),
                    )
                    await conn.execute(
                        "INSERT INTO analysis_jobs (item_id,status) VALUES (%s,'queued') ON CONFLICT DO NOTHING",
                        (item_id,),
                    )
                await conn.execute(
                    """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                       SELECT %s,contributor,contributor_key FROM item_contributors
                       WHERE item_id=%s ON CONFLICT DO NOTHING""",
                    (item_id, job["item_id"]),
                )
                for key, value in {"source_url": post["url"], **metadata}.items():
                    if value is not None:
                        await conn.execute(
                            """INSERT INTO metadata (item_id,namespace,key,value,source)
                               VALUES (%s,'web',%s,%s::jsonb,%s)""",
                            (item_id, key, json.dumps(value), post["site"]),
                        )
                await self._add_tags(conn, item_id, tags, post["site"])
                await conn.execute(
                    "INSERT INTO web_ingest_entries (job_id,ordinal,item_id) VALUES (%s,%s,%s)",
                    (job["id"], ordinal, item_id),
                )
            await conn.execute(
                """UPDATE ingest_jobs SET status='complete', error=NULL, updated_at=now(),
                   item_count=(SELECT count(*) FROM web_ingest_entries WHERE job_id=%s)
                   WHERE id=%s""",
                (job["id"], job["id"]),
            )
            await self._retire_web_item(conn, job["id"])
        finally:
            for stage in staged:
                stage.unlink(missing_ok=True)

    async def _retire_web_item(self, conn, job_id):
        cursor = await conn.execute(
            """SELECT j.item_id,
                      array_agg(DISTINCT e.item_id ORDER BY e.item_id) AS targets
               FROM ingest_jobs j JOIN items i ON i.id=j.item_id
               JOIN web_ingest_entries e ON e.job_id=j.id
               WHERE j.id=%s AND j.kind='url' AND j.status='complete' AND i.kind='url'
               GROUP BY j.item_id""",
            (job_id,),
        )
        job = await cursor.fetchone()
        if not job:
            return False
        item_id, targets = job["item_id"], job["targets"]
        cursor = await conn.execute(
            """SELECT EXISTS (
                 SELECT 1 FROM ingest_jobs WHERE item_id=%s AND id<>%s
                 UNION ALL SELECT 1 FROM web_ingest_entries WHERE item_id=%s
                 UNION ALL SELECT 1 FROM inbox_entries WHERE item_id=%s
                 UNION ALL SELECT 1 FROM faces WHERE item_id=%s
                 UNION ALL SELECT 1 FROM image_fingerprints WHERE item_id=%s
                 UNION ALL SELECT 1 FROM analysis_metrics WHERE item_id=%s
                 UNION ALL SELECT 1 FROM review_queue original JOIN review_queue target
                   ON target.item_id=ANY(%s::uuid[]) AND target.kind=original.kind
                     AND target.suggestion=original.suggestion AND target.source=original.source
                     AND target.status<>original.status
                   WHERE original.item_id=%s
                 UNION ALL SELECT 1 FROM analysis_jobs original JOIN items target
                   ON target.id=ANY(%s::uuid[])
                   LEFT JOIN analysis_jobs target_analysis ON target_analysis.item_id=target.id
                   WHERE original.item_id=%s AND original.reviewed_nsfw=false
                     AND (target.classification='nsfw' OR target_analysis.reviewed_nsfw=true)
                 UNION ALL SELECT 1 FROM items original
                   JOIN analysis_jobs target ON target.item_id=ANY(%s::uuid[])
                   WHERE original.id=%s AND original.classification='nsfw'
                     AND target.reviewed_nsfw=false
                 UNION ALL SELECT 1 FROM review_queue original JOIN tags t
                   ON t.name=original.suggestion JOIN item_tags target ON target.tag_id=t.id
                   WHERE original.item_id=%s AND original.kind='tag' AND original.source='user'
                     AND original.status='rejected' AND target.item_id=ANY(%s::uuid[])
               ) AS conflict""",
            (
                item_id,
                job_id,
                item_id,
                item_id,
                item_id,
                item_id,
                item_id,
                targets,
                item_id,
                targets,
                item_id,
                targets,
                item_id,
                item_id,
                targets,
            ),
        )
        if (await cursor.fetchone())["conflict"]:
            logger.warning(
                "Retaining imported URL item %s because its annotations conflict.",
                item_id,
            )
            self.web_migration_conflicts += 1
            return False
        await conn.execute(
            """INSERT INTO web_ingest_backups (item_id,snapshot)
               SELECT i.id,jsonb_build_object(
                   'item',to_jsonb(i),
                   'job',to_jsonb(j),
                   'sources',coalesce((SELECT jsonb_agg(to_jsonb(s)) FROM sources s WHERE s.item_id=i.id),'[]'::jsonb),
                   'contributors',coalesce((SELECT jsonb_agg(to_jsonb(c)) FROM item_contributors c WHERE c.item_id=i.id),'[]'::jsonb),
                   'metadata',coalesce((SELECT jsonb_agg(to_jsonb(m)) FROM metadata m WHERE m.item_id=i.id),'[]'::jsonb),
                   'tags',coalesce((SELECT jsonb_agg(to_jsonb(t)) FROM item_tags t WHERE t.item_id=i.id),'[]'::jsonb),
                   'reviews',coalesce((SELECT jsonb_agg(to_jsonb(r)) FROM review_queue r WHERE r.item_id=i.id),'[]'::jsonb),
                   'collections',coalesce((SELECT jsonb_agg(to_jsonb(c)) FROM collection_items c WHERE c.item_id=i.id),'[]'::jsonb),
                   'analysis', (SELECT to_jsonb(a) FROM analysis_jobs a WHERE a.item_id=i.id))
               FROM items i JOIN ingest_jobs j ON j.item_id=i.id WHERE j.id=%s
               ON CONFLICT (item_id) DO NOTHING""",
            (job_id,),
        )
        cursor = await conn.execute(
            "SELECT id FROM sources WHERE item_id=%s", (item_id,)
        )
        source_ids = [row["id"] for row in await cursor.fetchall()]
        for target in targets:
            await conn.execute(
                """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                   SELECT %s,contributor,contributor_key FROM item_contributors
                   WHERE item_id=%s ON CONFLICT DO NOTHING""",
                (target, item_id),
            )
            for source_id in source_ids:
                await conn.execute(
                    """INSERT INTO sources (id,item_id,kind,reference,metadata,imported_at)
                       SELECT %s,%s,kind,reference,metadata,imported_at
                       FROM sources WHERE id=%s""",
                    (uuid.uuid4(), target, source_id),
                )
            await conn.execute(
                """INSERT INTO metadata (item_id,namespace,key,value,source,confidence)
                   SELECT %s,namespace,key,value,source,confidence FROM metadata WHERE item_id=%s""",
                (target, item_id),
            )
            await conn.execute(
                """INSERT INTO item_tags (item_id,tag_id,source,confidence)
                   SELECT %s,tag_id,source,confidence FROM item_tags WHERE item_id=%s
                   ON CONFLICT (item_id,tag_id,source) DO UPDATE
                   SET confidence=greatest(item_tags.confidence,excluded.confidence)""",
                (target, item_id),
            )
            await conn.execute(
                """INSERT INTO review_queue (item_id,kind,suggestion,source,status,created_at,confidence)
                   SELECT %s,kind,suggestion,source,status,created_at,confidence
                   FROM review_queue WHERE item_id=%s
                   ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE
                   SET created_at=least(review_queue.created_at,excluded.created_at),
                       confidence=greatest(review_queue.confidence,excluded.confidence)""",
                (target, item_id),
            )
            await conn.execute(
                """INSERT INTO collection_items (collection_id,item_id,added_at)
                   SELECT collection_id,%s,added_at FROM collection_items WHERE item_id=%s
                   ON CONFLICT (collection_id,item_id) DO UPDATE
                   SET added_at=least(collection_items.added_at,excluded.added_at)""",
                (target, item_id),
            )
            await conn.execute(
                """UPDATE items SET classification='nsfw' WHERE id=%s
                   AND EXISTS (SELECT 1 FROM items WHERE id=%s AND classification='nsfw')""",
                (target, item_id),
            )
            await conn.execute(
                """UPDATE analysis_jobs SET reviewed_nsfw=original.reviewed_nsfw
                   FROM analysis_jobs original WHERE analysis_jobs.item_id=%s
                     AND original.item_id=%s AND original.reviewed_nsfw IS NOT NULL
                     AND analysis_jobs.reviewed_nsfw IS NULL""",
                (target, item_id),
            )
        await conn.execute(
            "UPDATE ingest_jobs SET item_id=%s WHERE id=%s", (targets[0], job_id)
        )
        for table in (
            "sources",
            "metadata",
            "item_tags",
            "review_queue",
            "collection_items",
            "analysis_jobs",
        ):
            await conn.execute(f"DELETE FROM {table} WHERE item_id=%s", (item_id,))
        await conn.execute("DELETE FROM items WHERE id=%s", (item_id,))
        return True

    async def store_blob(self, conn, job):
        await conn.execute("SELECT pg_advisory_xact_lock(647392801)")
        identity = await asyncio.to_thread(self._blob_identity, job)
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (identity[0],)
        )
        return await asyncio.to_thread(self._store_blob, job, identity)

    def _blob_identity(self, job):
        if job["kind"] == "text":
            payload = job["content"].encode("utf-8")
            digest = hashlib.sha256(payload).hexdigest()
            size = len(payload)
        else:
            path = self.root / "staging" / job["staging_name"]
            hasher = hashlib.sha256()
            size = 0
            with path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    hasher.update(chunk)
                    size += len(chunk)
            digest = hasher.hexdigest()
        return digest, size

    def _store_blob(self, job, identity=None):
        digest, size = identity or self._blob_identity(job)
        if job["kind"] == "text":
            payload = job["content"].encode("utf-8")
        else:
            path = self.root / "staging" / job["staging_name"]
        target = self.root / "blobs" / digest[:2] / digest
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        sync_directory(target.parent.parent)
        if job["kind"] == "text":
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=target.parent, delete=False
                ) as dest:
                    temporary = Path(dest.name)
                    dest.write(payload)
                    dest.flush()
                    os.fsync(dest.fileno())
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    pass
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        else:
            try:
                os.link(path, target)
            except FileExistsError:
                pass
        sync_directory(target.parent)
        return digest, size

    async def _analysis_media(self, conn, item, vision):
        path = self.root / "blobs" / item["sha256"][:2] / item["sha256"]
        try:
            image = await asyncio.to_thread(image_preview, path, item["name"])
        except (
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ):
            await self._analysis_retry(
                conn, item["item_id"], "Image could not be analyzed."
            )
            return None
        kind = "image"
        if image is None:
            from .video import video_preview

            try:
                image = await asyncio.to_thread(
                    video_preview, path, item["name"], getattr(vision, "threads", 2)
                )
            except AnalysisUnavailable:
                await self._analysis_retry(
                    conn,
                    item["item_id"],
                    "Local video sampling unavailable; will retry.",
                )
                return None
            kind = "video"
        if image is None:
            await self._add_tags(conn, item["item_id"], ["file"], "system")
            await conn.execute(
                "UPDATE analysis_jobs SET status='skipped', updated_at=now() WHERE item_id=%s",
                (item["item_id"],),
            )
            return None
        details, preview = image
        return kind, details, preview

    async def deletion_check_next(self, tagger):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT d.item_id, i.name, i.sha256 FROM deletion_checks d
                   JOIN items i ON i.id=d.item_id
                   WHERE d.status='queued' AND d.next_attempt_at<=now()
                     AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                   ORDER BY d.next_attempt_at,i.created_at,i.id
                   FOR UPDATE OF d SKIP LOCKED LIMIT 1"""
            )
            item = await cursor.fetchone()
            if not item:
                return False
            try:
                digest = item["sha256"]
                if not isinstance(digest, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", digest
                ):
                    raise ValueError("Invalid media digest")
                path = self.root / "blobs" / digest[:2] / digest
                preview = await asyncio.to_thread(image_preview, path, item["name"])
                kind = "image"
                if preview is None:
                    from .video import video_preview

                    preview = await asyncio.to_thread(
                        video_preview, path, item["name"], 2
                    )
                    kind = "video"
                if preview is None:
                    raise ValueError("Media preview unavailable")
                model, result = await tagger.deletion_candidate(kind, preview[1])
                if (
                    not isinstance(model, str)
                    or not isinstance(result, dict)
                    or type(result.get("suggest")) is not bool
                    or not isinstance(result.get("reason"), str)
                    or len(result["reason"]) > 300
                ):
                    raise ValueError("Invalid deletion review response")
            except (
                AnalysisUnavailable,
                OSError,
                ValueError,
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
            ):
                await conn.execute(
                    """UPDATE deletion_checks SET error='Media check unavailable; will retry.',
                       next_attempt_at=now()+interval '5 minutes',updated_at=now()
                       WHERE item_id=%s""",
                    (item["item_id"],),
                )
                return True
            await conn.execute(
                """UPDATE deletion_checks SET status=%s,reason=%s,model=%s,
                   error=NULL,updated_at=now() WHERE item_id=%s AND status='queued'
                   AND NOT EXISTS (SELECT 1 FROM series_members sm
                                   WHERE sm.item_id=deletion_checks.item_id)""",
                (
                    "suggested" if result["suggest"] else "clear",
                    result["reason"].strip(),
                    model,
                    item["item_id"],
                ),
            )
            return True

    async def deletion_list(self, offset=0, include_nsfw=False):
        if (
            type(offset) is not int
            or not 0 <= offset <= 1000000
            or type(include_nsfw) is not bool
        ):
            raise ValueError("Invalid deletion review request")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id,i.name,d.reason FROM deletion_checks d
                   JOIN items i ON i.id=d.item_id
                   WHERE d.status='suggested' AND i.trashed_at IS NULL
                     AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                   ORDER BY d.updated_at,i.id LIMIT 31 OFFSET %s""",
                (include_nsfw, offset),
            )
            rows = await cursor.fetchall()
            cursor = await conn.execute(
                """SELECT count(*) FILTER (WHERE d.status='queued') AS queued,
                          count(*) FILTER (WHERE d.status='queued' AND d.error IS NOT NULL) AS retrying
                   FROM deletion_checks d JOIN items i ON i.id=d.item_id
                   WHERE i.trashed_at IS NULL AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)""",
                (include_nsfw,),
            )
            progress = await cursor.fetchone()
        return {
            "items": [{**row, "id": str(row["id"])} for row in rows[:30]],
            "more": len(rows) > 30,
            "queued": progress["queued"],
            "retrying": progress["retrying"],
        }

    async def deletion_decide(self, item_id, decision, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if (
            decision not in ("keep", "archive", "delete")
            or type(include_nsfw) is not bool
        ):
            raise ValueError("Invalid deletion review decision")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT i.id FROM items i WHERE i.id=%s AND i.trashed_at IS NULL
                     AND (i.classification!='nsfw' OR %s)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            cursor = await conn.execute(
                """SELECT EXISTS (SELECT 1 FROM series_members WHERE item_id=%s)
                   OR EXISTS (SELECT 1 FROM series WHERE item_id=%s) AS in_series""",
                (item_id, item_id),
            )
            if (await cursor.fetchone())["in_series"]:
                return {"found": False}
            cursor = await conn.execute(
                "SELECT status FROM deletion_checks WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            check = await cursor.fetchone()
            if not check or check["status"] != "suggested":
                return {"found": False}
            if decision == "archive":
                cursor = await conn.execute(
                    """INSERT INTO collection_items (collection_id,item_id)
                       SELECT id,%s FROM collections WHERE system_role='archive'
                       ON CONFLICT (collection_id,item_id) DO UPDATE SET item_id=excluded.item_id
                       RETURNING item_id""",
                    (item_id,),
                )
                if not await cursor.fetchone():
                    return {"found": False}
            elif decision == "delete":
                await conn.execute(
                    "UPDATE items SET trashed_at=now() WHERE id=%s", (item_id,)
                )
            await conn.execute(
                "UPDATE deletion_checks SET status=%s,updated_at=now() WHERE item_id=%s",
                (
                    {"keep": "kept", "archive": "archived", "delete": "deleted"}[
                        decision
                    ],
                    item_id,
                ),
            )
            return {"found": True}

    @staticmethod
    def _checkpoint_key(item, tagger):
        payload = [
            item["name"],
            item["content"],
            item["sha256"],
            item["updated_at"].isoformat(),
            tagger.first.image_model,
            tagger.second.image_model,
            PROMPT,
            FORMAT,
        ]
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    async def analysis_batch_items(self, limit=64):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                f"""SELECT a.item_id FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE a.status='queued' AND a.next_attempt_at <= now()
                     AND (a.remote_lease_until IS NULL OR a.remote_lease_until <= clock_timestamp())
                     AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                     AND i.kind IN ('text','file')
                   ORDER BY {ANALYSIS_PRIORITY}, a.next_attempt_at, i.created_at LIMIT %s""",
                (limit,),
            )
            return [row["item_id"] for row in await cursor.fetchall()]

    async def prepare_analysis_pass(self, item_id, tagger, vision, stage):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT a.item_id, a.updated_at, a.batch_checkpoint,
                          i.kind, i.name, i.content, i.sha256
                   FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE a.item_id=%s AND a.status='queued' AND a.next_attempt_at <= now()
                     AND (a.remote_lease_until IS NULL OR a.remote_lease_until <= clock_timestamp())
                     AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                     AND i.kind='file' FOR UPDATE OF a SKIP LOCKED""",
                (item_id,),
            )
            item = await cursor.fetchone()
            if item is None:
                return
            started = time.monotonic()
            key = self._checkpoint_key(item, tagger)
            checkpoint = item["batch_checkpoint"]
            original_checkpoint = (
                json.dumps(checkpoint) if checkpoint is not None else None
            )
            if not isinstance(checkpoint, dict) or checkpoint.get("key") != key:
                checkpoint = None
            options = {}
            if stage == "first":
                if checkpoint is not None:
                    return
                media = await self._analysis_media(conn, item, vision)
                if media is None:
                    return
                kind, details, preview = media
                checkpoint = {
                    "key": key,
                    "kind": kind,
                    "details": details,
                    "preview": preview,
                    "elapsed_seconds": 0,
                    "processing_timing": True,
                }
                worker = tagger.first
            elif stage == "second":
                if checkpoint is None or "second" in checkpoint:
                    return
                worker = tagger.second
            elif stage == "refine_first":
                if (
                    checkpoint is None
                    or "second" not in checkpoint
                    or "refinement" in checkpoint
                ):
                    return
                first, second = checkpoint["first"], checkpoint["second"]
                _, baseline = tagger.combine(
                    first["model"], first["result"], second["model"], second["result"]
                )
                candidates = [
                    normalize_tag(tag["name"])
                    for tag in baseline["tags"]
                    if tag["confidence"] != "low"
                ]
                feedback = await self._related_feedback(conn, item, candidates)
                existing_tags = await self._similar_existing_tags(
                    conn, item["item_id"], candidates
                )
                if feedback:
                    options["feedback"] = feedback
                if existing_tags:
                    options["existing_tags"] = existing_tags
                checkpoint["refinement"] = {"options": options}
                if not options:
                    await conn.execute(
                        "UPDATE analysis_jobs SET batch_checkpoint=%s::jsonb WHERE item_id=%s",
                        (json.dumps(checkpoint), item_id),
                    )
                    return
                worker = tagger.first
            elif stage == "refine_second":
                if checkpoint is None:
                    return
                refinement = checkpoint.get("refinement", {})
                if (
                    refinement.get("failed")
                    or "first" not in refinement
                    or "second" in refinement
                ):
                    return
                options = refinement["options"]
                worker = tagger.second
            else:
                raise ValueError("Invalid analysis batch stage")

        try:
            model, result = await worker.analyze(
                checkpoint["kind"],
                item["content"],
                checkpoint["preview"],
                **options,
            )
        except AnalysisUnavailable:
            unavailable = True
        else:
            unavailable = False
        elapsed = time.monotonic() - started
        if self._checkpoint_key(item, tagger) != key:
            return

        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT a.item_id FROM analysis_jobs a
                   JOIN items i ON i.id=a.item_id
                   WHERE a.item_id=%s AND a.status='queued' AND a.next_attempt_at <= now()
                     AND a.updated_at=%s
                     AND a.batch_checkpoint IS NOT DISTINCT FROM %s::jsonb
                     AND (a.remote_lease_until IS NULL OR a.remote_lease_until <= clock_timestamp())
                     AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                     AND i.kind='file' AND i.sha256=%s AND i.name=%s
                     AND i.content IS NOT DISTINCT FROM %s
                   FOR UPDATE OF a SKIP LOCKED""",
                (
                    item_id,
                    item["updated_at"],
                    original_checkpoint,
                    item["sha256"],
                    item["name"],
                    item["content"],
                ),
            )
            if not await cursor.fetchone():
                return
            if unavailable:
                if stage in ("first", "second"):
                    await self._analysis_retry(
                        conn, item["item_id"], "Local analysis unavailable; will retry."
                    )
                    return
                checkpoint["refinement"]["failed"] = True
            else:
                target = (
                    checkpoint["refinement"]
                    if stage in ("refine_first", "refine_second")
                    else checkpoint
                )
                target[
                    "second" if stage in ("second", "refine_second") else "first"
                ] = {
                    "model": model,
                    "result": result,
                }
            checkpoint["elapsed_seconds"] += elapsed
            await conn.execute(
                "UPDATE analysis_jobs SET batch_checkpoint=%s::jsonb WHERE item_id=%s",
                (json.dumps(checkpoint), item_id),
            )

    async def analyze_next(
        self,
        tagger,
        vision=None,
        faces=None,
        item_id=None,
        *,
        remote_lease=None,
        remote_checkpoint=None,
        remote_visual=None,
    ):
        async with await self.connect() as conn:
            cursor = await conn.execute(
                f"""SELECT a.item_id, a.updated_at, a.batch_checkpoint,
                          i.kind, i.name, i.content, i.sha256, i.classification,
                          a.reviewed_nsfw
                   FROM analysis_jobs a JOIN items i ON i.id = a.item_id
                   WHERE a.status = 'queued' AND a.next_attempt_at <= now()
                     AND ((%s::uuid IS NULL AND (a.remote_lease_until IS NULL
                           OR a.remote_lease_until <= clock_timestamp()))
                          OR (a.remote_lease=%s::uuid
                              AND a.remote_lease_until > clock_timestamp()))
                     AND i.trashed_at IS NULL
                     AND i.archived_at IS NOT NULL AND i.kind IN ('text', 'file')
                     AND (%s::uuid IS NULL OR a.item_id=%s)
                   ORDER BY {ANALYSIS_PRIORITY}, a.next_attempt_at, i.created_at
                   FOR UPDATE OF a SKIP LOCKED LIMIT 1""",
                (remote_lease, remote_lease, item_id, item_id),
            )
            item = await cursor.fetchone()
            if item is None:
                return False
            started = time.monotonic()
            preview = None
            visual = None
            kind = item["kind"]
            checkpoint = remote_checkpoint if remote_lease else item["batch_checkpoint"]
            if (
                not isinstance(tagger, EnsembleTagger)
                or not isinstance(checkpoint, dict)
                or checkpoint.get("key") != self._checkpoint_key(item, tagger)
                or "first" not in checkpoint
                or "second" not in checkpoint
            ):
                if remote_lease:
                    return False
                checkpoint = None
            if kind == "file":
                path = self.root / "blobs" / item["sha256"][:2] / item["sha256"]
                if checkpoint is not None:
                    kind, details, preview = (
                        checkpoint["kind"],
                        checkpoint["details"],
                        checkpoint["preview"],
                    )
                else:
                    media = await self._analysis_media(conn, item, vision)
                    if media is None:
                        return False
                    kind, details, preview = media
                if remote_lease:
                    visual = remote_visual
                elif vision is not None:
                    try:
                        visual = await asyncio.to_thread(
                            vision.analyze,
                            (
                                path
                                if kind == "image"
                                and Path(item["name"]).suffix.lower()
                                not in {".crw", ".svg"}
                                else None
                            ),
                            preview,
                        )
                    except AnalysisUnavailable:
                        await self._analysis_retry(
                            conn,
                            item["item_id"],
                            "Local image analysis unavailable; will retry.",
                        )
                        return False
                source = (
                    image_metadata_source(item["name"]) if kind == "image" else "ffmpeg"
                )
                await conn.execute(
                    "DELETE FROM metadata WHERE item_id=%s AND namespace=%s AND source=%s",
                    (item["item_id"], kind, source),
                )
                for key, value in details.items():
                    await conn.execute(
                        """INSERT INTO metadata (item_id, namespace, key, value, source)
                           VALUES (%s, %s, %s, %s::jsonb, %s)""",
                        (
                            item["item_id"],
                            kind,
                            key,
                            json.dumps(value),
                            source,
                        ),
                    )
            await self._add_tags(conn, item["item_id"], [kind], "system")
            if checkpoint is not None:
                first, second = checkpoint["first"], checkpoint["second"]
                model, result = tagger.combine(
                    first["model"], first["result"], second["model"], second["result"]
                )
            else:
                try:
                    model, result = await tagger.analyze(kind, item["content"], preview)
                except AnalysisUnavailable:
                    await self._analysis_retry(
                        conn, item["item_id"], "Local analysis unavailable; will retry."
                    )
                    return False
            refined_model, refined = None, None
            if checkpoint is not None and "refinement" in checkpoint:
                refinement = checkpoint["refinement"]
                if (
                    not refinement.get("failed")
                    and "first" in refinement
                    and "second" in refinement
                ):
                    first, second = refinement["first"], refinement["second"]
                    refined_model, refined = tagger.combine(
                        first["model"],
                        first["result"],
                        second["model"],
                        second["result"],
                    )
            else:
                candidates = [
                    normalize_tag(tag["name"])
                    for tag in result["tags"]
                    if tag["confidence"] != "low"
                ]
                feedback = await self._related_feedback(conn, item, candidates)
                existing_tags = await self._similar_existing_tags(
                    conn, item["item_id"], candidates
                )
                if feedback or existing_tags:
                    options = {}
                    if feedback:
                        options["feedback"] = feedback
                    if existing_tags:
                        options["existing_tags"] = existing_tags
                    try:
                        refined_model, refined = await tagger.analyze(
                            kind, item["content"], preview, **options
                        )
                    except AnalysisUnavailable:
                        pass
            if refined_model == model:
                safety_rank = {"safe": 0, "uncertain": 1, "nsfw": 2}
                if safety_rank[refined["safety"]] < safety_rank[result["safety"]]:
                    refined["safety"] = result["safety"]
                result = refined
            if kind == "video" and result["safety"] == "safe":
                result["safety"] = "uncertain"
            cursor = await conn.execute(
                """SELECT (EXISTS(SELECT 1 FROM review_queue WHERE status='pending')
                           OR EXISTS(SELECT 1 FROM tag_conflicts)) AS pending"""
            )
            already_pending = (await cursor.fetchone())["pending"]
            added_review = False
            source = f"ollama:{model}"
            if visual is not None:
                if faces is not None and kind == "image":
                    await faces.record(conn, item["item_id"], visual.get("faces", []))
                if kind == "image" and visual.get("similarity_hash"):
                    await conn.execute(
                        """INSERT INTO image_fingerprints (item_id,dhash) VALUES (%s,%s)
                           ON CONFLICT (item_id) DO UPDATE SET dhash=EXCLUDED.dhash""",
                        (item["item_id"], visual["similarity_hash"]),
                    )
                await conn.execute(
                    "DELETE FROM metadata WHERE item_id=%s AND namespace='ocr'",
                    (item["item_id"],),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'ocr','text',%s::jsonb,'tesseract')""",
                    (item["item_id"], json.dumps(clean_ocr(visual["ocr"]))),
                )
                speakers = [
                    name
                    for name in result.get("speakers", [])
                    if re.search(
                        rf"(?<!\w){re.escape(name.casefold())}(?!\w)",
                        visual["ocr"].casefold(),
                    )
                ]
                if speakers:
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           VALUES (%s,'ocr','possible_speakers',%s::jsonb,%s)""",
                        (item["item_id"], json.dumps(speakers), source),
                    )
                for tag in visual["tags"]:
                    cv_source = "opencv:mobilenetv2"
                    tag, problem = await self._resolve_tag(
                        conn, item["item_id"], tag, cv_source
                    )
                    added_review |= problem == "ambiguous"
                    if not tag or problem:
                        continue
                    cursor = await conn.execute(
                        """SELECT status FROM review_queue
                           WHERE item_id=%s AND kind='tag' AND suggestion=%s AND source=%s""",
                        (item["item_id"], tag, cv_source),
                    )
                    previous = await cursor.fetchone()
                    if previous and previous["status"] == "rejected":
                        continue
                    await self._add_tags(conn, item["item_id"], [tag], cv_source)
            if "model_results" in result:
                await conn.execute(
                    "DELETE FROM metadata WHERE item_id=%s AND namespace='analysis' AND source=%s",
                    (item["item_id"], source),
                )
                await conn.execute(
                    """INSERT INTO metadata (item_id,namespace,key,value,source)
                       VALUES (%s,'analysis','model_results',%s::jsonb,%s)""",
                    (item["item_id"], json.dumps(result["model_results"]), source),
                )
            tags = {}
            for tag in sorted(
                result["tags"],
                key=lambda value: normalize_tag(value["name"]).replace("_", ""),
            ):
                if tag["confidence"] == "low":
                    continue
                name, problem = await self._resolve_tag(
                    conn,
                    item["item_id"],
                    tag["name"],
                    source,
                    review_needed=tag["confidence"] == "medium",
                )
                added_review |= problem == "ambiguous"
                if not name or problem:
                    continue
                if name not in tags or tag["confidence"] == "high":
                    tags[name] = {**tag, "name": name}
            medium = [
                tag["name"] for tag in tags.values() if tag["confidence"] == "medium"
            ]
            await conn.execute(
                """DELETE FROM review_queue WHERE item_id=%s AND kind='tag'
                   AND source=%s AND status='pending'
                   AND NOT (suggestion=ANY(%s::text[]))""",
                (item["item_id"], source, medium),
            )
            for tag in tags.values():
                cursor = await conn.execute(
                    """SELECT status FROM review_queue
                       WHERE item_id=%s AND kind='tag' AND suggestion=%s AND source=%s""",
                    (item["item_id"], tag["name"], source),
                )
                previous = await cursor.fetchone()
                if previous and previous["status"] == "rejected":
                    continue
                await self._add_tags(conn, item["item_id"], [tag["name"]], source)
                if tag["confidence"] == "medium":
                    added_review |= await self._add_review(
                        conn,
                        item["item_id"],
                        "tag",
                        tag["name"],
                        source,
                    )
            needs_review = (
                result["safety"] == "uncertain"
                and item["reviewed_nsfw"] is None
                and item["classification"] != "nsfw"
            )
            if needs_review:
                added_review |= await self._add_review(
                    conn, item["item_id"], "safety", "", source
                )
            await conn.execute(
                """UPDATE analysis_jobs SET status='complete', model=%s, safety=%s,
                   error=NULL, batch_checkpoint=NULL, remote_lease=NULL,
                   remote_lease_until=NULL, updated_at=now() WHERE item_id=%s""",
                (model, result["safety"], item["item_id"]),
            )
            if kind in {"image", "video"}:
                await conn.execute(
                    """INSERT INTO deletion_checks (item_id)
                       SELECT %s WHERE NOT EXISTS (
                           SELECT 1 FROM series_members WHERE item_id=%s)
                       ON CONFLICT DO NOTHING""",
                    (item["item_id"], item["item_id"]),
                )
            if result["safety"] == "nsfw" and item["reviewed_nsfw"] is None:
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s",
                    (item["item_id"],),
                )
            elapsed = time.monotonic() - started
            if checkpoint:
                previous = checkpoint["elapsed_seconds"]
                elapsed = (
                    elapsed + previous
                    if checkpoint.get("processing_timing") and previous is not None
                    else None
                )
            if elapsed is not None:
                await conn.execute(
                    """INSERT INTO analysis_metrics
                       (item_id,kind,duration_seconds,processing_seconds,remote)
                       VALUES (%s,%s,%s,%s,%s) ON CONFLICT (item_id) DO UPDATE
                       SET kind=EXCLUDED.kind, duration_seconds=EXCLUDED.duration_seconds,
                           processing_seconds=EXCLUDED.processing_seconds,
                           remote=EXCLUDED.remote, completed_at=now()""",
                    (item["item_id"], kind, elapsed, elapsed, remote_lease is not None),
                )
            return added_review and not already_pending

    async def _similar_existing_tags(self, conn, item_id, candidates):
        candidates = sorted({tag for tag in candidates if len(tag) >= 4})
        if not candidates:
            return []
        prefixes = [
            tag[:3].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for tag in candidates
        ]
        cursor = await conn.execute(
            """SELECT DISTINCT t.name FROM tags t
               JOIN item_tags it ON it.tag_id=t.id JOIN items i ON i.id=it.item_id
               WHERE t.name LIKE ANY(%s) AND i.id != %s AND i.trashed_at IS NULL
               ORDER BY t.name LIMIT 500""",
            (prefixes, item_id),
        )
        matches = []
        for row in await cursor.fetchall():
            name = row["name"]
            if name in candidates:
                continue
            score = max(SequenceMatcher(None, name, tag).ratio() for tag in candidates)
            if score >= 0.8:
                matches.append((score, name))
        return [
            name
            for _, name in sorted(matches, key=lambda match: (-match[0], match[1]))[:10]
        ]

    async def _related_feedback(self, conn, item, candidates):
        if not candidates:
            return []
        cursor = await conn.execute(
            """WITH matches AS (
                   SELECT r.item_id, r.suggestion AS tag
                   FROM review_queue r
                   WHERE r.kind='tag' AND r.status IN ('accepted', 'rejected')
                     AND r.suggestion=ANY(%s::text[])
                   UNION
                   SELECT it.item_id, t.name AS tag
                   FROM tags t JOIN item_tags it ON it.tag_id=t.id
                   WHERE t.name=ANY(%s::text[]) AND it.source='user'
               ), related AS (
                   SELECT m.item_id, count(*) AS score
                   FROM matches m JOIN items i ON i.id=m.item_id
                   WHERE i.kind=%s AND i.id != %s
                   GROUP BY m.item_id ORDER BY score DESC, m.item_id LIMIT 3
               )
               SELECT r.item_id,
                   ARRAY(SELECT DISTINCT q.suggestion FROM review_queue q
                         WHERE q.item_id=r.item_id AND q.kind='tag'
                           AND q.status='accepted' ORDER BY q.suggestion LIMIT 20) AS accepted,
                   ARRAY(SELECT DISTINCT q.suggestion FROM review_queue q
                         WHERE q.item_id=r.item_id AND q.kind='tag'
                           AND q.status='rejected' ORDER BY q.suggestion LIMIT 20) AS rejected,
                   ARRAY(SELECT DISTINCT t.name FROM item_tags it
                         JOIN tags t ON t.id=it.tag_id
                         WHERE it.item_id=r.item_id AND it.source='user'
                         ORDER BY t.name LIMIT 20) AS added,
                   a.reviewed_nsfw
               FROM related r LEFT JOIN analysis_jobs a ON a.item_id=r.item_id
               ORDER BY r.score DESC, r.item_id""",
            (candidates, candidates, item["kind"], item["item_id"]),
        )
        examples = []
        for row in await cursor.fetchall():
            accepted = set(row["accepted"]) | set(row["added"])
            examples.append(
                {
                    "accepted_tags": sorted(accepted),
                    "rejected_tags": [
                        tag for tag in row["rejected"] if tag not in accepted
                    ],
                    "reviewed_nsfw": row["reviewed_nsfw"],
                }
            )
        return examples

    async def _analysis_retry(self, conn, item_id, message):
        await conn.execute(
            """UPDATE analysis_jobs SET error=%s, next_attempt_at=now() + interval '5 minutes',
               updated_at=now() WHERE item_id=%s""",
            (message, item_id),
        )

    async def _resolve_tag(
        self, conn, item_id, name, source, review_needed=False, record_conflicts=True
    ):
        name = normalize_tag(name)
        if not name or name == "nsfw":
            return name, None
        if tag_whitespace_key(name) == tag_whitespace_key("meta_series"):
            return None, "blocked"
        compact = name.replace("_", "")
        for locked in (False, True):
            cursor = await conn.execute(
                """SELECT EXISTS(SELECT 1 FROM tag_blocks WHERE whitespace_key=%s)
                             AS blocked,
                          (SELECT target FROM tag_aliases WHERE alias=%s) AS target,
                          EXISTS(SELECT 1 FROM tags WHERE name=%s) AS exact""",
                (compact, name, name),
            )
            state = await cursor.fetchone()
            if state["blocked"]:
                return None, "blocked"
            if state["target"]:
                if tag_whitespace_key(state["target"]) == tag_whitespace_key(
                    "meta_series"
                ):
                    return None, "blocked"
                cursor = await conn.execute(
                    "SELECT 1 FROM tag_blocks WHERE whitespace_key=%s",
                    (state["target"].replace("_", ""),),
                )
                if await cursor.fetchone():
                    return None, "blocked"
                return state["target"], None
            if state["exact"]:
                return name, None
            if locked or not record_conflicts:
                break
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("cylibrarian-tag:" + compact,),
            )
        cursor = await conn.execute(
            "SELECT name FROM tags WHERE replace(name, '_', '')=%s ORDER BY name",
            (compact,),
        )
        candidates = [row["name"] for row in await cursor.fetchall()]
        key = tag_whitespace_key(name)
        candidates = [
            candidate
            for candidate in candidates
            if tag_whitespace_key(candidate) == key
        ]
        if len(candidates) == 1:
            if tag_whitespace_key(candidates[0]) == tag_whitespace_key("meta_series"):
                return None, "blocked"
            return candidates[0], None
        if not candidates:
            cursor = await conn.execute(
                """SELECT alias,target FROM tag_aliases
                   WHERE replace(alias, '_', '')=%s ORDER BY alias""",
                (compact,),
            )
            candidates = sorted(
                {
                    row["target"]
                    for row in await cursor.fetchall()
                    if tag_whitespace_key(row["alias"]) == key
                }
            )
            if len(candidates) == 1:
                if tag_whitespace_key(candidates[0]) == tag_whitespace_key(
                    "meta_series"
                ):
                    return None, "blocked"
                cursor = await conn.execute(
                    "SELECT 1 FROM tag_blocks WHERE whitespace_key=%s",
                    (candidates[0].replace("_", ""),),
                )
                if await cursor.fetchone():
                    return None, "blocked"
                return candidates[0], None
        if len(candidates) > 1:
            if record_conflicts:
                await conn.execute(
                    """INSERT INTO tag_conflicts
                       (item_id,incoming,source,candidates,review_needed)
                       VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (item_id,incoming,source) DO UPDATE SET
                         candidates=EXCLUDED.candidates,
                         review_needed=tag_conflicts.review_needed OR EXCLUDED.review_needed""",
                    (item_id, name, source, candidates, review_needed),
                )
            return None, "ambiguous"
        return name, None

    async def _add_tags(self, conn, item_id, names, source):
        result = {"blocked": [], "ambiguous": []}
        for incoming in sorted(
            names, key=lambda value: normalize_tag(value).replace("_", "")
        ):
            name, problem = await self._resolve_tag(conn, item_id, incoming, source)
            if problem:
                result[problem].append(normalize_tag(incoming))
                continue
            if not name or name == "nsfw":
                continue
            if source != "user":
                cursor = await conn.execute(
                    """SELECT EXISTS(SELECT 1 FROM review_queue WHERE item_id=%s
                       AND kind='tag' AND suggestion=%s AND source='user'
                       AND status='rejected') AS rejected""",
                    (item_id, name),
                )
                if (await cursor.fetchone())["rejected"]:
                    continue
            cursor = await conn.execute(
                """INSERT INTO tags (name) VALUES (%s)
                   ON CONFLICT (name) DO UPDATE SET name=EXCLUDED.name RETURNING id""",
                (name,),
            )
            tag = await cursor.fetchone()
            await conn.execute(
                """INSERT INTO item_tags (item_id, tag_id, source)
                   VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
                (item_id, tag["id"], source),
            )
        return result

    async def _add_review(self, conn, item_id, kind, suggestion, source):
        if kind == "tag":
            suggestion, problem = await self._resolve_tag(
                conn, item_id, suggestion, source, review_needed=True
            )
            if problem:
                return False
            if not suggestion:
                return False
            if suggestion == "nsfw":
                kind, suggestion = "safety", ""
        if kind == "tag" and source != "user":
            cursor = await conn.execute(
                """SELECT EXISTS(SELECT 1 FROM review_queue WHERE item_id=%s
                   AND kind='tag' AND suggestion=%s AND source='user'
                   AND status='rejected') AS rejected""",
                (item_id, suggestion),
            )
            if (await cursor.fetchone())["rejected"]:
                return False
        cursor = await conn.execute(
            """INSERT INTO review_queue (item_id, kind, suggestion, source)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (item_id,kind,suggestion,source) DO UPDATE
               SET confidence=NULL WHERE review_queue.status='pending'
               RETURNING id""",
            (item_id, kind, suggestion, source),
        )
        return await cursor.fetchone() is not None

    async def review_queue(self, include_nsfw=False):
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid review filter")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT id,item_id,kind,suggestion,name FROM (
                     SELECT r.id,r.item_id,r.kind,r.suggestion,i.name,r.created_at
                     FROM review_queue r JOIN items i ON i.id=r.item_id
                     WHERE r.status='pending' AND i.trashed_at IS NULL
                       AND (i.classification != 'nsfw' OR %s)
                       AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     UNION ALL
                     SELECT c.id,c.item_id,'tag_conflict' AS kind,c.incoming AS suggestion,
                            i.name,c.created_at
                     FROM tag_conflicts c JOIN items i ON i.id=c.item_id
                     WHERE i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                       AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   ) pending ORDER BY created_at,id LIMIT 10""",
                (include_nsfw, include_nsfw),
            )
            return {
                "items": [
                    {**row, "item_id": str(row["item_id"])}
                    for row in await cursor.fetchall()
                ]
            }

    async def review_item(self, item_id=None, excluded=(), include_nsfw=False):
        if type(include_nsfw) is not bool or not isinstance(excluded, (list, tuple)):
            raise ValueError("Invalid review request")
        excluded = [str(uuid.UUID(value)) for value in excluded]
        item_id = str(uuid.UUID(item_id)) if item_id is not None else None
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id, i.name, i.kind, i.content, i.classification,
                          coalesce(i.sha256, (
                            SELECT child.sha256 FROM series_members sm
                            JOIN items child ON child.id=sm.item_id
                            WHERE sm.series_id=i.id ORDER BY sm.position LIMIT 1
                          )) AS sha256
                   FROM items i
                   WHERE i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   AND ((%s::uuid IS NOT NULL AND i.id=%s::uuid)
                        OR (%s::uuid IS NULL AND NOT (i.id=ANY(%s::uuid[]))
                            AND (EXISTS (SELECT 1 FROM review_queue r
                                         WHERE r.item_id=i.id AND r.status='pending')
                                 OR EXISTS (SELECT 1 FROM tag_conflicts c
                                            WHERE c.item_id=i.id))))
                   ORDER BY least(
                       (SELECT min(r.created_at) FROM review_queue r
                        WHERE r.item_id=i.id AND r.status='pending'),
                       (SELECT min(c.created_at) FROM tag_conflicts c
                        WHERE c.item_id=i.id)), i.id
                   LIMIT 1""",
                (include_nsfw, item_id, item_id, item_id, excluded),
            )
            item = await cursor.fetchone()
            if item is None:
                return {"found": False}
            cursor = await conn.execute(
                """SELECT id, suggestion FROM review_queue
                   WHERE item_id=%s AND kind='tag' AND status='pending'
                   ORDER BY id LIMIT 20""",
                (item["id"],),
            )
            suggestions = await cursor.fetchall()
            cursor = await conn.execute(
                """SELECT id, incoming, candidates FROM tag_conflicts
                   WHERE item_id=%s ORDER BY created_at,id LIMIT 20""",
                (item["id"],),
            )
            tag_conflicts = await cursor.fetchall()
            cursor = await conn.execute(
                """SELECT EXISTS(SELECT 1 FROM review_queue
                   WHERE item_id=%s AND kind='safety' AND status='pending') AS pending""",
                (item["id"],),
            )
            safety_pending = (await cursor.fetchone())["pending"]
            cursor = await conn.execute(
                """SELECT DISTINCT t.name FROM tags t JOIN item_tags it ON it.tag_id=t.id
                   WHERE it.item_id=%s ORDER BY t.name LIMIT 30""",
                (item["id"],),
            )
            tags = [row["name"] for row in await cursor.fetchall()]
        preview = None
        if item["kind"] == "file" and item["sha256"]:
            digest = item["sha256"]
            if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
                try:
                    image = await asyncio.to_thread(
                        image_preview,
                        self.root / "blobs" / digest[:2] / digest,
                        item["name"],
                    )
                    if image is not None:
                        decoded = base64.b64decode(image[1], validate=True)
                        if len(decoded) <= 2 * 1024 * 1024:
                            preview = decoded
                except (
                    OSError,
                    ValueError,
                    Image.DecompressionBombError,
                    Image.DecompressionBombWarning,
                ):
                    pass
        return {
            "found": True,
            "item_id": str(item["id"]),
            "name": item["name"],
            "kind": item["kind"],
            "classification": item["classification"],
            "excerpt": (
                (item["content"] or "")[:500] if item["kind"] == "text" else None
            ),
            "preview": preview,
            "tags": tags,
            "suggestions": suggestions,
            "tag_conflicts": tag_conflicts,
            "safety_pending": safety_pending,
        }

    async def resolve_tag_conflict(
        self, item_id, conflict_id, candidate_name, include_nsfw=False
    ):
        item_id = uuid.UUID(item_id)
        if (
            type(conflict_id) is not int
            or conflict_id <= 0
            or not isinstance(candidate_name, str)
            or type(include_nsfw) is not bool
        ):
            raise ValueError("Invalid tag resolution")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                "SELECT incoming FROM tag_conflicts WHERE id=%s AND item_id=%s",
                (conflict_id, item_id),
            )
            conflict = await cursor.fetchone()
            if not conflict:
                return {"found": False}
            compact = conflict["incoming"].replace("_", "")
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("cylibrarian-tag:" + compact,),
            )
            cursor = await conn.execute(
                """SELECT c.incoming,c.source,c.candidates,c.review_needed
                   FROM tag_conflicts c JOIN items i ON i.id=c.item_id
                   WHERE c.id=%s AND c.item_id=%s AND i.trashed_at IS NULL
                   AND (i.classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR UPDATE OF c,i""",
                (conflict_id, item_id, include_nsfw),
            )
            conflict = await cursor.fetchone()
            if not conflict:
                return {"found": False}
            if candidate_name not in conflict["candidates"]:
                raise ValueError("Select one of the proposed existing tags")
            if tag_whitespace_key(candidate_name) == tag_whitespace_key("meta_series"):
                raise ValueError("The series tag is reserved.")
            cursor = await conn.execute(
                "SELECT 1 FROM tags WHERE name=%s", (candidate_name,)
            )
            if not await cursor.fetchone():
                raise ValueError("The selected tag no longer exists")
            cursor = await conn.execute(
                "SELECT 1 FROM tag_blocks WHERE whitespace_key=%s", (compact,)
            )
            if await cursor.fetchone():
                raise ValueError("This tag is blocked")
            await conn.execute(
                """INSERT INTO tag_aliases (alias,target) VALUES (%s,%s)
                   ON CONFLICT (alias) DO UPDATE SET target=EXCLUDED.target""",
                (conflict["incoming"], candidate_name),
            )
            if conflict["source"] == "user":
                await conn.execute(
                    """DELETE FROM review_queue WHERE item_id=%s AND kind='tag'
                       AND suggestion=%s AND source='user' AND status='rejected'""",
                    (item_id, candidate_name),
                )
            await self._add_tags(conn, item_id, [candidate_name], conflict["source"])
            if conflict["review_needed"]:
                await self._add_review(
                    conn, item_id, "tag", candidate_name, conflict["source"]
                )
            await conn.execute("DELETE FROM tag_conflicts WHERE id=%s", (conflict_id,))
            return {"found": True}

    async def review_accept(self, item_id, review_id, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if (
            type(review_id) is not int
            or review_id <= 0
            or type(include_nsfw) is not bool
        ):
            raise ValueError("Invalid review decision")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR SHARE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            cursor = await conn.execute(
                """UPDATE review_queue SET status='accepted', confidence=NULL
                   WHERE id=%s AND item_id=%s AND kind='tag' AND status='pending'
                   RETURNING id""",
                (review_id, item_id),
            )
            return {"found": await cursor.fetchone() is not None}

    async def review_finish(self, item_id, review_ids, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if (
            type(include_nsfw) is not bool
            or not isinstance(review_ids, list)
            or len(review_ids) > 20
            or any(type(value) is not int or value <= 0 for value in review_ids)
        ):
            raise ValueError("Invalid review request")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR SHARE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False, "remaining_tags": False}
            cursor = await conn.execute(
                """UPDATE review_queue SET status='rejected', confidence=NULL
                   WHERE item_id=%s AND id=ANY(%s::bigint[])
                     AND kind='tag' AND status='pending'
                   RETURNING suggestion, source""",
                (item_id, review_ids),
            )
            for review in await cursor.fetchall():
                await conn.execute(
                    """DELETE FROM item_tags it USING tags t
                       WHERE it.tag_id=t.id AND it.item_id=%s AND t.name=%s AND it.source=%s""",
                    (item_id, review["suggestion"], review["source"]),
                )
            cursor = await conn.execute(
                """SELECT EXISTS(SELECT 1 FROM review_queue
                   WHERE item_id=%s AND kind='tag' AND status='pending') AS remaining""",
                (item_id,),
            )
            return {
                "found": True,
                "remaining_tags": (await cursor.fetchone())["remaining"],
            }

    async def review_add_tag(self, item_id, name, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if not isinstance(name, str) or type(include_nsfw) is not bool:
            raise ValueError("Invalid tag")
        names = list(
            dict.fromkeys(
                normalize_tag(part) for part in name.split(",") if part.strip()
            )
        )
        if not names or any(
            not 1 <= len(tag) <= 1024 or not tag.isprintable() for tag in names
        ):
            raise ValueError("Invalid tag")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            if "nsfw" in names:
                await conn.execute(
                    """INSERT INTO analysis_jobs (item_id,status,reviewed_nsfw)
                       SELECT %s,'queued',true
                       WHERE NOT EXISTS (SELECT 1 FROM series WHERE item_id=%s)
                       ON CONFLICT (item_id)
                       DO UPDATE SET reviewed_nsfw=true,updated_at=now()""",
                    (item_id, item_id),
                )
                await conn.execute(
                    "UPDATE items SET classification='nsfw' WHERE id=%s", (item_id,)
                )
                await conn.execute(
                    """UPDATE review_queue SET status='accepted'
                       WHERE item_id=%s AND kind='safety' AND status='pending'""",
                    (item_id,),
                )
            resolved = []
            problems = {"blocked": [], "ambiguous": []}
            for name in sorted(names, key=lambda value: value.replace("_", "")):
                canonical, problem = await self._resolve_tag(
                    conn, item_id, name, "user"
                )
                if problem:
                    problems[problem].append(name)
                elif canonical:
                    resolved.append(canonical)
            await conn.execute(
                """DELETE FROM review_queue WHERE item_id=%s AND kind='tag'
                   AND suggestion=ANY(%s::text[]) AND source='user' AND status='rejected'""",
                (item_id, resolved),
            )
            await self._add_tags(conn, item_id, resolved, "user")
            return {
                "found": True,
                "applied_tags": resolved,
                "marked_nsfw": "nsfw" in names,
                **{key: value for key, value in problems.items() if value},
            }

    async def review_remove_tag(self, item_id, name, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if not isinstance(name, str) or type(include_nsfw) is not bool:
            raise ValueError("Invalid tag")
        name = normalize_tag(name)
        if not 1 <= len(name) <= 1024 or not name.isprintable():
            raise ValueError("Invalid tag")
        if name == "nsfw":
            return await self.review_classify(str(item_id), False, include_nsfw)
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            if tag_whitespace_key(name) == tag_whitespace_key("meta_series"):
                cursor = await conn.execute(
                    "SELECT 1 FROM series WHERE item_id=%s", (item_id,)
                )
                if await cursor.fetchone():
                    raise ValueError("The series tag cannot be removed.")
            cur = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR SHARE""",
                (item_id, include_nsfw),
            )
            if not await cur.fetchone():
                return {"found": False}
            resolved, problem = await self._resolve_tag(
                conn, item_id, name, "user", record_conflicts=False
            )
            if problem == "ambiguous":
                raise ValueError("Select an exact existing tag spelling")
            name = resolved or name
            await conn.execute(
                """DELETE FROM item_tags it USING tags t
                   WHERE it.item_id=%s AND it.tag_id=t.id AND t.name=%s""",
                (item_id, name),
            )
            await conn.execute(
                """UPDATE review_queue SET status='rejected', confidence=NULL
                   WHERE item_id=%s AND kind='tag' AND suggestion=%s""",
                (item_id, name),
            )
            await conn.execute(
                """INSERT INTO review_queue (item_id,kind,suggestion,source,status)
                   VALUES (%s,'tag',%s,'user','rejected')
                   ON CONFLICT (item_id,kind,suggestion,source)
                   DO UPDATE SET status='rejected'""",
                (item_id, name),
            )
            return {"found": True}

    async def review_accept_tag(self, item_id, name, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if not isinstance(name, str) or type(include_nsfw) is not bool:
            raise ValueError("Invalid tag")
        name = normalize_tag(name)
        if not 1 <= len(name) <= 1024 or not name.isprintable():
            raise ValueError("Invalid tag")
        if name == "nsfw":
            return await self.review_classify(str(item_id), True, include_nsfw)
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cur = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR SHARE""",
                (item_id, include_nsfw),
            )
            if not await cur.fetchone():
                return {"found": False}
            resolved, problem = await self._resolve_tag(
                conn, item_id, name, "user", record_conflicts=False
            )
            if problem == "ambiguous":
                raise ValueError("Select an exact existing tag spelling")
            name = resolved or name
            cur = await conn.execute(
                """UPDATE review_queue SET status='accepted', confidence=NULL
                   WHERE item_id=%s AND kind='tag' AND suggestion=%s AND status='pending'
                   RETURNING id""",
                (item_id, name),
            )
            return {"found": await cur.fetchone() is not None}

    async def review_classify(self, item_id, nsfw, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if type(nsfw) is not bool or type(include_nsfw) is not bool:
            raise ValueError("Invalid classification")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT id FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            if not await cursor.fetchone():
                return {"found": False}
            if not nsfw:
                cursor = await conn.execute(
                    """SELECT EXISTS (
                       SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                       WHERE sm.series_id=%s AND child.classification='nsfw') AS blocked""",
                    (item_id,),
                )
                if (await cursor.fetchone())["blocked"]:
                    return {"found": True, "blocked_by_series": True}
            await conn.execute(
                """INSERT INTO analysis_jobs (item_id, status, reviewed_nsfw)
                   SELECT %s, 'queued', %s
                   WHERE NOT EXISTS (SELECT 1 FROM series WHERE item_id=%s)
                   ON CONFLICT (item_id)
                   DO UPDATE SET reviewed_nsfw=EXCLUDED.reviewed_nsfw, updated_at=now()""",
                (item_id, nsfw, item_id),
            )
            await conn.execute(
                "UPDATE items SET classification=%s WHERE id=%s",
                ("nsfw" if nsfw else "unknown", item_id),
            )
            await conn.execute(
                """UPDATE review_queue SET status=%s
                   WHERE item_id=%s AND kind='safety' AND status='pending'""",
                ("accepted" if nsfw else "rejected", item_id),
            )
            return {"found": True}

    async def classify(self, item_id, nsfw):
        item_id = uuid.UUID(item_id)
        if type(nsfw) is not bool:
            raise ValueError("Invalid classification")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id,EXISTS(SELECT 1 FROM series s WHERE s.item_id=i.id) AS is_series
                   FROM items i WHERE i.id=%s
                   AND NOT EXISTS(SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR UPDATE""",
                (item_id,),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            if not item["is_series"]:
                await conn.execute(
                    """INSERT INTO analysis_jobs (item_id, status, reviewed_nsfw)
                       SELECT id, 'queued', %s FROM items WHERE id=%s
                       ON CONFLICT (item_id) DO UPDATE
                       SET reviewed_nsfw=EXCLUDED.reviewed_nsfw,
                           updated_at=now() RETURNING item_id""",
                    (nsfw, item_id),
                )
            await conn.execute(
                "UPDATE items SET classification=%s WHERE id=%s",
                ("nsfw" if nsfw else "unknown", item_id),
            )
            await conn.execute(
                """UPDATE review_queue SET status=%s
                   WHERE item_id=%s AND kind='safety' AND status='pending'""",
                ("accepted" if nsfw else "rejected", item_id),
            )
        return {"found": True}

    async def resolve_tag(self, review_id, accept):
        if type(review_id) is not int or review_id <= 0 or type(accept) is not bool:
            raise ValueError("Invalid review decision")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """UPDATE review_queue SET status=%s, confidence=NULL WHERE id=%s AND kind='tag'
                   AND status='pending' RETURNING item_id, suggestion, source""",
                ("accepted" if accept else "rejected", review_id),
            )
            review = await cursor.fetchone()
            if review is None:
                return {"found": False}
            if not accept:
                await conn.execute(
                    """DELETE FROM item_tags it USING tags t
                       WHERE it.tag_id=t.id AND it.item_id=%s AND t.name=%s AND it.source=%s""",
                    (review["item_id"], review["suggestion"], review["source"]),
                )
        return {"found": True}

    async def item_tags(self, item_id, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if type(include_nsfw) is not bool:
            raise ValueError("Invalid search")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.id, a.status, a.error FROM items i
                   LEFT JOIN analysis_jobs a ON a.item_id=i.id
                   WHERE i.id=%s AND (i.classification != 'nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)""",
                (item_id, include_nsfw),
            )
            item = await cursor.fetchone()
            if item is None:
                return {"found": False}
            cursor = await conn.execute(
                """SELECT t.name, it.source FROM item_tags it JOIN tags t ON t.id=it.tag_id
                   WHERE it.item_id=%s ORDER BY t.name, it.source""",
                (item_id,),
            )
            return {
                "found": True,
                "status": item["status"],
                "error": item["error"],
                "tags": await cursor.fetchall(),
            }

    async def search(self, query, include_nsfw=False):
        if not isinstance(query, str) or not query or type(include_nsfw) is not bool:
            raise ValueError("Invalid search")
        async with await self.connect() as conn:
            terms, _ = await search_terms(conn, query)
            cursor = await conn.execute(
                f"""WITH candidates AS MATERIALIZED (
                       SELECT i.id,i.name,i.kind,i.classification,i.archived_at,i.created_at,i.content
                       FROM items i WHERE i.trashed_at IS NULL
                       AND (i.classification != 'nsfw' OR %s)
                       AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   ), {PORTAL_SEARCH}
                   SELECT i.id, i.name, i.kind, i.classification, i.archived_at
                   FROM filtered i
                   ORDER BY i.relevance DESC, i.term_ranks DESC, i.created_at DESC LIMIT 10""",
                (include_nsfw, terms),
            )
            rows = await cursor.fetchall()
        return {
            "items": [
                {**row, "id": str(row["id"]), "archived_at": bool(row["archived_at"])}
                for row in rows
            ]
        }

    async def backfill_capture_date(self, offset=0):
        async with await self.connect() as conn:
            cur = await conn.execute(
                """SELECT i.id, i.sha256, i.name FROM items i
                   WHERE i.kind='file' AND i.trashed_at IS NULL
                   AND i.sha256 IS NOT NULL AND i.archived_at IS NOT NULL
                   AND ((i.name ~* '[.](jpg|jpeg|jfif|png|gif|webp|bmp|tif|tiff|heic|heif|avif|crw)$'
                         AND NOT EXISTS (SELECT 1 FROM metadata m WHERE m.item_id=i.id
                           AND m.namespace='image' AND m.key='capture_date'
                           AND m.source=CASE WHEN i.name ~* '[.]crw$' THEN 'rawpy' ELSE 'pillow' END))
                     OR (i.name ~* '[.](mp4|mov|m4v|mkv|avi|webm|3gp|wmv)$'
                         AND NOT EXISTS (SELECT 1 FROM metadata m WHERE m.item_id=i.id
                           AND m.namespace='video' AND m.key='capture_date'
                           AND m.source='ffprobe')))
                   ORDER BY i.created_at, i.id LIMIT 1 OFFSET %s""",
                (offset,),
            )
            item = await cur.fetchone()
            if not item:
                return False
            digest = item["sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Invalid archive digest")

            path = self.root / "blobs" / digest[:2] / digest
            if Path(item["name"]).suffix.lower() in {
                ".mp4",
                ".mov",
                ".m4v",
                ".mkv",
                ".avi",
                ".webm",
                ".3gp",
                ".wmv",
            }:
                from .video import video_capture_date

                namespace, source = "video", "ffprobe"
                date = await asyncio.to_thread(video_capture_date, path, item["name"])
            else:
                namespace, source = "image", image_metadata_source(item["name"])

                def read_date():
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd, "rb") as file:
                        return read_image_capture_date(file, item["name"])

                try:
                    date = await asyncio.to_thread(read_date)
                except (UnidentifiedImageError, ValueError):
                    date = None
            await conn.execute(
                """INSERT INTO metadata (item_id,namespace,key,value,source)
                   SELECT %s,%s,'capture_date',%s::jsonb,%s
                   WHERE NOT EXISTS (SELECT 1 FROM metadata WHERE item_id=%s
                                     AND namespace=%s AND key='capture_date'
                                     AND source=%s)""",
                (
                    item["id"],
                    namespace,
                    json.dumps(date),
                    source,
                    item["id"],
                    namespace,
                    source,
                ),
            )
            return True

    async def portal_list(
        self,
        query="",
        offset=0,
        include_nsfw=False,
        tag="",
        exclude_item=None,
        nsfw_only=False,
        collection_id=None,
        contributors=None,
        item_kind="all",
        date_from=None,
        date_to=None,
        include_tags=None,
        exclude_tags=None,
        chronological=False,
        timeline=False,
        deletion_suggested=False,
    ):
        if (
            not isinstance(query, str)
            or len(query) > 200
            or type(offset) is not int
            or not 0 <= offset <= 2147483647
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or type(chronological) is not bool
            or type(timeline) is not bool
            or type(deletion_suggested) is not bool
            or (timeline and (not chronological or item_kind != "media"))
            or (nsfw_only and not include_nsfw)
            or not isinstance(tag, str)
            or len(tag) > 1024
            or item_kind not in ("all", "media", "text")
            or (
                contributors is not None
                and (not isinstance(contributors, list) or len(contributors) > 100)
            )
            or any(
                values is not None
                and (
                    not isinstance(values, list)
                    or len(values) > 100
                    or any(
                        not isinstance(value, str) or not 1 <= len(value) <= 64
                        for value in values
                    )
                )
                for values in (include_tags, exclude_tags)
            )
        ):
            raise ValueError("Invalid portal search")
        for value in (date_from, date_to):
            if value is not None:
                try:
                    if (
                        not isinstance(value, str)
                        or date.fromisoformat(value).isoformat() != value
                    ):
                        raise ValueError
                except ValueError:
                    raise ValueError("Invalid portal date") from None
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("Invalid portal date range")
        contributors = [
            contributor_name(name).casefold() for name in (contributors or [])
        ]
        include_tags = [normalize_tag(value) for value in (include_tags or [])]
        exclude_tags = [normalize_tag(value) for value in (exclude_tags or [])]
        if any(not value for value in include_tags + exclude_tags):
            raise ValueError("Invalid portal tag filter")
        query = query.strip()
        tag = normalize_tag(tag)
        exclude_item = uuid.UUID(exclude_item) if exclude_item is not None else None
        collection_id = uuid.UUID(collection_id) if collection_id is not None else None
        filters = f"""i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                   AND (%s OR (
                       EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                       AND NOT EXISTS (
                           SELECT 1 FROM series_members sm
                           JOIN items child ON child.id=sm.item_id
                           WHERE sm.series_id=i.id AND child.kind='file'
                             AND NOT EXISTS (
                                 SELECT 1 FROM analysis_jobs reviewed
                                 WHERE reviewed.item_id=child.id AND reviewed.status='complete'
                                   AND (reviewed.safety IN ('safe','nsfw')
                                        OR reviewed.reviewed_nsfw IS NOT NULL
                                        OR child.classification='nsfw')))
                       OR NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                          AND (i.kind != 'file' OR EXISTS (
                              SELECT 1 FROM analysis_jobs reviewed
                              WHERE reviewed.item_id=i.id AND reviewed.status='complete'
                                AND (reviewed.safety IN ('safe','nsfw')
                                     OR reviewed.reviewed_nsfw IS NOT NULL
                                     OR i.classification='nsfw')))))
                   AND (%s = 'all' OR
                        (%s = 'text' AND (
                            (i.kind='text' AND NOT EXISTS
                              (SELECT 1 FROM series s WHERE s.item_id=i.id))
                            OR EXISTS (SELECT 1 FROM series_members sm JOIN items child
                              ON child.id=sm.item_id WHERE sm.series_id=i.id AND child.kind='text')))
                        OR (%s = 'media' AND (
                            (i.kind!='text' AND NOT EXISTS
                              (SELECT 1 FROM series s WHERE s.item_id=i.id))
                            OR EXISTS (SELECT 1 FROM series_members sm JOIN items child
                              ON child.id=sm.item_id WHERE sm.series_id=i.id AND child.kind='file'))))
                   AND (NOT %s OR i.classification = 'nsfw')
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   AND (NOT %s OR EXISTS (
                       SELECT 1 FROM deletion_checks dc WHERE
                         dc.item_id=i.id AND dc.status='suggested'
                         AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)))
                   AND (%s::uuid IS NOT NULL OR NOT EXISTS (
                       SELECT 1 FROM effective_collections ci JOIN collections c ON c.id=ci.collection_id
                       WHERE c.system_role='archive'
                         AND ci.item_id=i.id))
                   AND (%s::uuid IS NULL OR EXISTS (
                       SELECT 1 FROM effective_collections ci
                       WHERE ci.collection_id=%s::uuid
                         AND ci.item_id=i.id))
                   AND (%s::uuid IS NULL OR i.id != %s::uuid)
                   AND (%s = '' OR EXISTS (
                       SELECT 1 FROM item_tags it JOIN tags t ON t.id=it.tag_id
                       WHERE it.item_id=i.id AND t.name=%s))
                   AND (cardinality(%s::text[]) = 0 OR EXISTS (
                       SELECT 1 FROM item_contributors ic WHERE ic.item_id=i.id
                       AND ic.contributor_key=ANY(%s::text[])))
                   AND (cardinality(%s::text[]) = 0 OR NOT EXISTS (
                       SELECT 1 FROM unnest(%s::text[]) wanted
                       WHERE NOT EXISTS (
                           SELECT 1 FROM item_tags it JOIN tags t ON t.id=it.tag_id
                           WHERE it.item_id=i.id AND t.name=wanted)))
                   AND (cardinality(%s::text[]) = 0 OR NOT EXISTS (
                       SELECT 1 FROM item_tags it JOIN tags t ON t.id=it.tag_id
                       WHERE it.item_id=i.id AND t.name=ANY(%s::text[])))
                   """
        async with await self.connect() as conn:
            await conn.execute("SET LOCAL jit=off")
            terms, patterns = await search_terms(conn, query)
            parameters = (
                include_nsfw,
                bool(query or tag or collection_id or deletion_suggested),
                item_kind,
                item_kind,
                item_kind,
                nsfw_only,
                deletion_suggested,
                collection_id,
                collection_id,
                collection_id,
                exclude_item,
                exclude_item,
                tag,
                tag,
                contributors,
                contributors,
                include_tags,
                include_tags,
                exclude_tags,
                exclude_tags,
            )
            search = (
                PORTAL_SEARCH
                if query
                else "filtered AS NOT MATERIALIZED (SELECT * FROM candidates)"
            )
            if query:
                parameters += (terms,)
            candidate_columns = (
                "i.id,i.name,i.kind,i.classification,i.archived_at,i.created_at"
                ",i.browse_capture_date,i.browse_file_date"
                + (",i.content" if query else "")
            )
            capture_order = chronological and item_kind == "media"
            order = (
                "lower(coalesce(td.title,i.name)),i.id"
                if item_kind == "text"
                else (
                    "CASE WHEN i.date_source='capture' THEN 0 ELSE 1 END, "
                    "CASE WHEN i.date_source='capture' THEN i.date END DESC NULLS LAST, i.id DESC"
                    if capture_order
                    else (
                        "i.date DESC, i.id DESC"
                        if chronological
                        else "CASE WHEN i.date_source='ingest' THEN 1 ELSE 0 END, i.date DESC, i.id DESC"
                    )
                )
            )
            result_order = (
                "lower(coalesce(result.text_title,result.name)),result.id"
                if item_kind == "text"
                else (
                    "CASE WHEN result.date_source='capture' THEN 0 ELSE 1 END, "
                    "CASE WHEN result.date_source='capture' THEN result.date END DESC NULLS LAST, result.id DESC"
                    if capture_order
                    else (
                        "result.date DESC,result.id DESC"
                        if chronological
                        else "CASE WHEN result.date_source='ingest' THEN 1 ELSE 0 END,result.date DESC,result.id DESC"
                    )
                )
            )
            if query:
                order = "i.relevance DESC, i.term_ranks DESC, " + order
                result_order = (
                    "result.relevance DESC, result.term_ranks DESC, " + result_order
                )
            year_expression = (
                "CASE WHEN date_source='capture' THEN left(date, 4) ELSE 'No Date' END"
                if capture_order
                else "left(date, 4)"
            )
            timeline_sql = (
                f""", (SELECT COALESCE(json_agg(row_to_json(years)
                                                ORDER BY (years.year='No Date'), years.year DESC),
                                       '[]'::json)
                       FROM (SELECT {year_expression} AS year, count(*) AS count
                             FROM date_filtered GROUP BY 1) years) AS timeline"""
                if timeline and not query
                else ""
            )
            filtered_date = (
                "CASE WHEN date_source='capture' THEN date END"
                if capture_order
                else "date"
            )
            cur = await conn.execute(
                f"""WITH effective_collections AS MATERIALIZED (
                       SELECT expanded.item_id,expanded.collection_id FROM (
                           SELECT item_id,collection_id FROM collection_items
                           UNION
                           SELECT sm.series_id,ci.collection_id FROM collection_items ci
                           JOIN series_members sm ON sm.item_id=ci.item_id
                       ) expanded WHERE NOT EXISTS (
                           SELECT 1 FROM series_collection_overrides sco
                           WHERE sco.series_id=expanded.item_id
                             AND sco.collection_id=expanded.collection_id AND NOT sco.included)
                   ), candidates AS {"MATERIALIZED" if query else "NOT MATERIALIZED"} (
                       SELECT {candidate_columns} FROM items i WHERE {filters}
                   ), {search},
                   dated AS NOT MATERIALIZED (
                       SELECT i.*,
                           COALESCE(i.browse_capture_date,i.browse_file_date,
                               to_char(COALESCE(i.archived_at,i.created_at) AT TIME ZONE 'UTC','YYYY-MM-DD')) AS date,
                           CASE WHEN i.browse_capture_date IS NOT NULL THEN 'capture'
                                WHEN i.browse_file_date IS NOT NULL THEN 'file' ELSE 'ingest' END AS date_source
                       FROM filtered i
                   ), date_filtered AS MATERIALIZED (
                       SELECT * FROM dated WHERE (%s::text IS NULL OR ({filtered_date}) >= %s::text)
                           AND (%s::text IS NULL OR ({filtered_date}) <= %s::text)
                   ), page AS MATERIALIZED (
                       SELECT i.* FROM date_filtered i
                       LEFT JOIN text_documents td ON td.item_id=i.id
                       ORDER BY {order} LIMIT 31 OFFSET %s
                   )
                   SELECT totals.total {timeline_sql}, result.* FROM (SELECT count(*) AS total FROM date_filtered) totals
                   LEFT JOIN LATERAL (
                   SELECT i.id, i.name, i.kind, i.classification, i.archived_at,
                          {"i.relevance, i.term_ranks," if query else ""}
                          EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id) AS is_series,
                          EXISTS (SELECT 1 FROM collection_items ci
                              JOIN collections c ON c.id=ci.collection_id
                              WHERE c.system_role='favorites'
                                AND (ci.item_id=i.id OR ci.item_id IN (
                                    SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id))
                                AND NOT EXISTS (SELECT 1 FROM series_collection_overrides sco
                                    WHERE sco.series_id=i.id AND sco.collection_id=ci.collection_id
                                      AND NOT sco.included)) AS favorite,
                          EXISTS (SELECT 1 FROM collection_items ci
                              JOIN collections c ON c.id=ci.collection_id
                              WHERE c.system_role='archive'
                                AND (ci.item_id=i.id OR ci.item_id IN (
                                    SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id))
                                AND NOT EXISTS (SELECT 1 FROM series_collection_overrides sco
                                    WHERE sco.series_id=i.id AND sco.collection_id=ci.collection_id
                                      AND NOT sco.included)) AS in_archive,
                          coalesce(td.title,i.name) AS text_title,
                          cover.name AS cover_name,cover.kind AS cover_kind,
                          td.author,td.publish_date,
                          a.status AS analysis_status, (a.error IS NOT NULL) AS retry_pending,
                          i.date,i.date_source,
                          ARRAY(SELECT DISTINCT t.name FROM item_tags it
                                JOIN tags t ON t.id=it.tag_id
                                WHERE it.item_id=i.id ORDER BY t.name LIMIT 10) AS tags,
                          COALESCE((SELECT json_agg(json_build_object(
                              'namespace', m.namespace, 'key', m.key,
                              'value', left(m.value::text, 512),
                              'truncated', length(m.value::text) > 512) ORDER BY m.id)
                            FROM (SELECT id, namespace, key, value FROM metadata
                                  WHERE item_id=i.id
                                    AND namespace IN ('google_photos','image','video','ocr','web')
                                  ORDER BY CASE namespace WHEN 'google_photos' THEN 0
                                                           WHEN 'ocr' THEN 1 ELSE 2 END,
                                           id LIMIT 3) m), '[]'::json) AS metadata
                   FROM page i LEFT JOIN analysis_jobs a ON a.item_id=i.id
                   LEFT JOIN text_documents td ON td.item_id=i.id
                   LEFT JOIN LATERAL (
                       SELECT child.name,child.kind FROM series_members sm
                       JOIN items child ON child.id=sm.item_id
                       WHERE sm.series_id=i.id ORDER BY sm.position LIMIT 1
                   ) cover ON true
                   ORDER BY {order}
                   ) result ON true
                   ORDER BY {result_order}""",
                (*parameters, date_from, date_from, date_to, date_to, offset),
            )
            rows = await cur.fetchall()
            total = rows[0]["total"]
            years = rows[0]["timeline"] if timeline and not query else []
            rows = [
                {
                    key: value
                    for key, value in row.items()
                    if key not in ("total", "timeline", "relevance", "term_ranks")
                }
                for row in rows
                if row["id"] is not None
            ]
        result = {
            "items": [
                {**row, "id": str(row["id"]), "archived_at": bool(row["archived_at"])}
                for row in rows[:30]
            ],
            "more": len(rows) > 30,
            "total": total,
        }
        if timeline:
            result["timeline"] = years
        return result

    async def portal_contributors(self, include_nsfw=False, nsfw_only=False):
        if (
            type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid portal filter")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT DISTINCT ON (ic.contributor_key) ic.contributor
                   FROM item_contributors ic JOIN items i ON i.id=ic.item_id
                   WHERE i.trashed_at IS NULL AND (i.classification!='nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   AND (NOT %s OR i.classification='nsfw')
                   ORDER BY ic.contributor_key,ic.contributor""",
                (include_nsfw, nsfw_only),
            )
            return {
                "contributors": [row["contributor"] for row in await cursor.fetchall()]
            }

    async def portal_item(self, item_id, include_nsfw=False, nsfw_only=False):
        item_id = uuid.UUID(item_id)
        if (
            type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid portal filter")
        async with await self.connect() as conn:
            cur = await conn.execute(
                f"""SELECT id, name, kind, content, sha256, size_bytes, classification,
                          archived_at, EXISTS
                          (SELECT 1 FROM series s WHERE s.item_id=i.id) AS is_series,
                          ((i.kind='text' AND NOT EXISTS
                            (SELECT 1 FROM series s WHERE s.item_id=i.id))
                           OR EXISTS (SELECT 1 FROM series_members sm JOIN items child
                             ON child.id=sm.item_id WHERE sm.series_id=i.id AND child.kind='text')) AS has_text,
                          ((i.kind!='text' AND NOT EXISTS
                            (SELECT 1 FROM series s WHERE s.item_id=i.id))
                           OR EXISTS (SELECT 1 FROM series_members sm JOIN items child
                             ON child.id=sm.item_id WHERE sm.series_id=i.id AND child.kind='file')) AS has_media,
                          COALESCE(d.taken,d.exif,d.video,d.file_date,
                            to_char(COALESCE(i.archived_at,i.created_at) AT TIME ZONE 'UTC','YYYY-MM-DD')) AS date
                   FROM items i {ITEM_DATES}
                   WHERE id=%s AND i.trashed_at IS NULL AND (classification != 'nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND (NOT %s OR classification='nsfw')""",
                (item_id, include_nsfw, nsfw_only),
            )
            item = await cur.fetchone()
            if not item:
                return {"found": False}
            cur = await conn.execute(
                "SELECT contributor FROM item_contributors WHERE item_id=%s ORDER BY contributor_key",
                (item_id,),
            )
            contributors = [row["contributor"] for row in await cur.fetchall()]
            cur = await conn.execute(
                """SELECT DISTINCT t.name,
                   (SELECT count(DISTINCT other.item_id) FROM item_tags other
                    JOIN items i ON i.id=other.item_id
                    WHERE other.tag_id=t.id AND other.item_id<>%s AND i.trashed_at IS NULL
                      AND (i.classification != 'nsfw' OR %s)
                      AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                      AND (NOT %s OR i.classification='nsfw')) AS other_count
                   FROM tags t JOIN item_tags it ON it.tag_id=t.id
                   WHERE it.item_id=%s ORDER BY t.name""",
                (item_id, include_nsfw, nsfw_only, item_id),
            )
            tag_rows = await cur.fetchall()
            tags = [row["name"] for row in tag_rows]
            cur = await conn.execute(
                """SELECT DISTINCT suggestion FROM review_queue
                   WHERE item_id=%s AND kind='tag' AND status='pending'""",
                (item_id,),
            )
            pending = await cur.fetchall()
            pending_tags = [row["suggestion"] for row in pending]
            cur = await conn.execute(
                """SELECT suggestion FROM review_queue WHERE item_id=%s AND kind='tag'
                   AND source='user' AND status='rejected'""",
                (item_id,),
            )
            rejected = {row["suggestion"] for row in await cur.fetchall()}
            cur = await conn.execute(
                """SELECT value FROM metadata WHERE item_id=%s AND namespace='analysis'
                   AND key='model_results' ORDER BY id DESC LIMIT 10""",
                (item_id,),
            )
            suggested = set()
            for record in await cur.fetchall():
                results = record["value"]
                if not isinstance(results, dict):
                    continue
                for result in results.values():
                    if not isinstance(result, dict) or not isinstance(
                        result.get("tags"), list
                    ):
                        continue
                    for entry in result["tags"]:
                        if (
                            not isinstance(entry, dict)
                            or entry.get("confidence") != "low"
                        ):
                            continue
                        name = entry.get("name")
                        if isinstance(name, str):
                            name = normalize_tag(name)
                            resolved, problem = await self._resolve_tag(
                                conn,
                                item_id,
                                name,
                                "user",
                                record_conflicts=False,
                            )
                            if problem == "blocked":
                                continue
                            if resolved:
                                name = resolved
                        if (
                            isinstance(name, str)
                            and name != "nsfw"
                            and 1 <= len(name) <= 64
                            and all(char.isalnum() or char in " -_" for char in name)
                            and name not in tags
                            and name not in rejected
                        ):
                            suggested.add(name)
            cur = await conn.execute(
                """SELECT namespace, key, value FROM metadata WHERE item_id=%s
                   AND namespace IN ('google_photos','image','video','ocr','web')
                   ORDER BY id LIMIT 33""",
                (item_id,),
            )
            rows = await cur.fetchall()
            cur = await conn.execute(
                "SELECT reference FROM sources WHERE item_id=%s AND reference IS NOT NULL ORDER BY imported_at",
                (item_id,),
            )
            links = []

            def add_link(value):
                if not isinstance(value, str):
                    return
                try:
                    parsed = urlsplit(value)
                    if (
                        parsed.scheme in ("http", "https")
                        and parsed.hostname
                        and parsed.username is None
                    ):
                        links.append(value)
                except ValueError:
                    pass

            for source in await cur.fetchall():
                add_link(source["reference"])
            for record in rows:
                if record["namespace"] == "web" and record["key"] == "original_source":
                    add_link(record["value"])
            cur = await conn.execute(
                """SELECT value FROM metadata WHERE item_id=%s
                   AND namespace='google_photos' AND key='sidecar' ORDER BY id""",
                (item_id,),
            )
            location = None
            for sidecar in await cur.fetchall():
                value = sidecar["value"]
                if not isinstance(value, dict):
                    continue
                for key in ("geoData", "geoDataExif"):
                    geo = value.get(key)
                    if not isinstance(geo, dict):
                        continue
                    lat, lon = geo.get("latitude"), geo.get("longitude")
                    if (
                        type(lat) in (float, int)
                        and type(lon) in (float, int)
                        and -90 <= lat <= 90
                        and -180 <= lon <= 180
                        and (lat != 0 or lon != 0)
                    ):
                        location = {"latitude": lat, "longitude": lon}
                        break
                if location:
                    break
            metadata = []
            for row in rows[:32]:
                if (
                    row["namespace"] == "ocr"
                    and row["key"] == "text"
                    and isinstance(row["value"], str)
                ):
                    value = "\n".join(
                        re.sub(r"[^\S\n]+", " ", line).strip()
                        for line in row["value"].splitlines()
                    ).strip()
                    value = re.sub(r"\n{2,}", "\n", value)
                else:
                    value = json.dumps(row["value"], ensure_ascii=False)
                metadata.append(
                    {
                        "namespace": row["namespace"],
                        "key": row["key"],
                        "value": value[:4096],
                        "truncated": len(value) > 4096,
                    }
                )
        if (
            not location
            and item["kind"] == "file"
            and item["sha256"]
            and re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
        ):
            path = self.root / "blobs" / item["sha256"][:2] / item["sha256"]
            location = await asyncio.to_thread(image_location, path)
        return {
            "found": True,
            "id": str(item["id"]),
            "name": item["name"],
            "kind": item["kind"],
            "is_series": item["is_series"],
            "has_text": item["has_text"],
            "has_media": item["has_media"],
            "content": (item["content"] or "")[:4000],
            "content_truncated": len(item["content"] or "") > 4000,
            "sha256": item["sha256"],
            "size_bytes": item["size_bytes"],
            "classification": item["classification"],
            "archived": bool(item["archived_at"]),
            "date": item["date"],
            "contributors": contributors,
            "tags": tags,
            "tag_counts": {row["name"]: row["other_count"] for row in tag_rows},
            "pending_tags": pending_tags,
            "suggested_tags": sorted(suggested),
            "metadata": metadata,
            "metadata_more": len(rows) > 32,
            "source_links": list(dict.fromkeys(links)),
            "location": location,
        }

    async def portal_text_read(self, item_id, page=None, offset=0, include_nsfw=False):
        item_id = uuid.UUID(item_id)
        if (
            (page is not None and (type(page) is not int or page < 0))
            or type(offset) is not int
            or offset < 0
            or type(include_nsfw) is not bool
        ):
            raise ValueError("Invalid text request")
        async with await self.connect() as conn:
            cursor = await conn.execute(
                """SELECT coalesce(d.title,i.name) AS name,i.content,coalesce(d.author,'') AS author,
                          coalesce(d.publish_date,'') AS publish_date,
                          coalesce(d.description,'') AS description,
                          EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id) AS is_series,
                          (SELECT count(*) FROM text_pages p WHERE p.item_id=i.id) AS pages
                   FROM items i LEFT JOIN text_documents d ON d.item_id=i.id
                   WHERE i.id=%s AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL
                     AND (i.kind='text' OR EXISTS (
                       SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                       WHERE sm.series_id=i.id AND child.kind='text'))
                     AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR SHARE OF i""",
                (item_id, include_nsfw),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            cursor = await conn.execute(
                "SELECT revision FROM text_documents WHERE item_id=%s", (item_id,)
            )
            revision = await cursor.fetchone()
            if item["is_series"]:
                cursor = await conn.execute(
                    """SELECT coalesce(p.content,child.content,'') AS content
                       FROM series_members sm JOIN items child ON child.id=sm.item_id
                       LEFT JOIN text_pages p ON p.item_id=child.id
                       WHERE sm.series_id=%s AND child.kind='text'
                       ORDER BY sm.position,p.ordinal""",
                    (item_id,),
                )
                pages = await cursor.fetchall()
                count = len(pages)
                if not count or (page is not None and page >= count):
                    return {"found": False}
                text = (
                    "\n\n* * *\n\n".join(entry["content"] for entry in pages)
                    if page is None
                    else pages[page]["content"]
                )
            elif page is not None and page >= (item["pages"] or 1):
                return {"found": False}
            elif page is not None and item["pages"]:
                count = item["pages"]
                cursor = await conn.execute(
                    "SELECT content FROM text_pages WHERE item_id=%s AND ordinal=%s",
                    (item_id, page),
                )
                row = await cursor.fetchone()
                if not row:
                    return {"found": False}
                text = row["content"]
            else:
                count = item["pages"] or 1
                text = item["content"] or ""
            return {
                "found": True,
                "title": item["name"],
                "author": item["author"],
                "publish_date": item["publish_date"],
                "description": item["description"],
                "revision": revision["revision"] if revision else 0,
                "pages": count,
                "content": text[offset : offset + 131072],
                "next_offset": offset + 131072 if len(text) > offset + 131072 else None,
            }

    async def portal_text_update(
        self,
        item_id,
        item_title=None,
        author_name=None,
        publish_date=None,
        description=None,
        page=None,
        text=None,
        include_nsfw=False,
        edit_start=None,
        edit_delete=None,
        revision=None,
    ):
        item_id = uuid.UUID(item_id)
        fields = (
            (item_title, 200),
            (author_name, 200),
            (publish_date, 64),
            (description, 4096),
        )
        if (
            type(include_nsfw) is not bool
            or any(
                value is not None
                and (
                    not isinstance(value, str) or len(value) > limit or "\x00" in value
                )
                for value, limit in fields
            )
            or (item_title is not None and not item_title.strip())
            or (
                text is not None
                and (
                    not isinstance(text, str)
                    or "\x00" in text
                    or len(text.encode("utf-8")) > 256 * 1024
                )
            )
            or (text is not None and (type(page) is not int or page < 0))
            or (
                edit_start is not None
                and (
                    type(edit_start) is not int
                    or edit_start < 0
                    or type(edit_delete) is not int
                    or edit_delete < 0
                    or type(revision) is not int
                    or revision < 0
                    or text is None
                )
            )
            or (
                edit_start is None and (edit_delete is not None or revision is not None)
            )
        ):
            raise ValueError("Invalid text update")
        async with await self.connect() as conn:
            await conn.execute(
                "SELECT item_id FROM analysis_jobs WHERE item_id=%s FOR UPDATE",
                (item_id,),
            )
            cursor = await conn.execute(
                """SELECT name,content,sha256,kind,
                          EXISTS (SELECT 1 FROM series WHERE item_id=items.id) AS is_series
                   FROM items WHERE id=%s
                   AND (kind='text' OR EXISTS (
                     SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                     WHERE sm.series_id=items.id AND child.kind='text'))
                   AND archived_at IS NOT NULL AND trashed_at IS NULL
                   AND (classification!='nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=items.id)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            item = await cursor.fetchone()
            if not item:
                return {"found": False}
            await conn.execute(
                "INSERT INTO text_documents (item_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (item_id,),
            )
            if edit_start is not None:
                cursor = await conn.execute(
                    "SELECT revision FROM text_documents WHERE item_id=%s", (item_id,)
                )
                if (await cursor.fetchone())["revision"] != revision:
                    return {"found": True, "conflict": True}
            await conn.execute(
                """UPDATE text_documents SET title=coalesce(%s,title),
                   author=coalesce(%s,author),
                   publish_date=coalesce(%s,publish_date),description=coalesce(%s,description)
                   WHERE item_id=%s""",
                (
                    (
                        item_title.strip()
                        if item_title is not None and item["kind"] != "text"
                        else None
                    ),
                    author_name,
                    publish_date,
                    description,
                    item_id,
                ),
            )
            if author_name and author_name.strip():
                await self._add_tags(
                    conn, item_id, [f"author_{author_name.strip()}"], "user"
                )
            await conn.execute(
                "UPDATE items SET name=coalesce(%s,name) WHERE id=%s",
                (
                    (
                        item_title.strip()
                        if item_title is not None and item["kind"] == "text"
                        else None
                    ),
                    item_id,
                ),
            )
            if text is not None:
                edited_id = item_id
                edited_item = item
                if item["is_series"]:
                    cursor = await conn.execute(
                        """SELECT child.id,coalesce(p.ordinal,0) AS ordinal
                           FROM series_members sm JOIN items child ON child.id=sm.item_id
                           LEFT JOIN text_pages p ON p.item_id=child.id
                           WHERE sm.series_id=%s AND child.kind='text'
                           ORDER BY sm.position,p.ordinal
                           LIMIT 1 OFFSET %s""",
                        (item_id, page),
                    )
                    selected = await cursor.fetchone()
                    if not selected:
                        raise ValueError("Text page not found")
                    edited_id, page = selected["id"], selected["ordinal"]
                    cursor = await conn.execute(
                        "SELECT name,content,sha256 FROM items WHERE id=%s FOR UPDATE",
                        (edited_id,),
                    )
                    edited_item = await cursor.fetchone()
                    await conn.execute(
                        "INSERT INTO text_documents (item_id) VALUES (%s) ON CONFLICT DO NOTHING",
                        (edited_id,),
                    )
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM text_pages WHERE item_id=%s",
                    (edited_id,),
                )
                if not (await cursor.fetchone())["n"]:
                    await conn.execute(
                        "INSERT INTO text_pages (item_id,ordinal,content) VALUES (%s,0,%s)",
                        (edited_id, edited_item["content"] or ""),
                    )
                if edit_start is not None:
                    cursor = await conn.execute(
                        "SELECT content FROM text_pages WHERE item_id=%s AND ordinal=%s",
                        (edited_id, page),
                    )
                    current = await cursor.fetchone()
                    if not current:
                        raise ValueError("Text page not found")
                    previous = current["content"]
                    if edit_start > len(previous) or edit_start + edit_delete > len(
                        previous
                    ):
                        raise ValueError("Invalid text edit range")
                    text = (
                        previous[:edit_start]
                        + text
                        + previous[edit_start + edit_delete :]
                    )
                cursor = await conn.execute(
                    "UPDATE text_pages SET content=%s WHERE item_id=%s AND ordinal=%s RETURNING ordinal",
                    (text, edited_id, page),
                )
                if not await cursor.fetchone():
                    raise ValueError("Text page not found")
                cursor = await conn.execute(
                    "SELECT content FROM text_pages WHERE item_id=%s ORDER BY ordinal",
                    (edited_id,),
                )
                content = "\n\n* * *\n\n".join(
                    row["content"] for row in await cursor.fetchall()
                )
                try:
                    await conn.execute(
                        "SELECT to_tsvector('simple', %s)",
                        (
                            (
                                edited_item["name"]
                                if item["is_series"]
                                else item_title or item["name"]
                            )
                            + " "
                            + content,
                        ),
                    )
                except psycopg.errors.ProgramLimitExceeded as error:
                    raise ValueError(
                        "Text exceeds the full-text search limit."
                    ) from error
                digest, size = await self.store_blob(
                    conn, {"kind": "text", "content": content}
                )
                await conn.execute(
                    "UPDATE items SET content=%s,sha256=%s,size_bytes=%s WHERE id=%s",
                    (content, digest, size, edited_id),
                )
                await conn.execute(
                    "UPDATE text_documents SET revision=revision+1 WHERE item_id=%s",
                    (edited_id,),
                )
                if item["is_series"]:
                    await self.series._bump_revision(conn, item_id)
                if edited_item["sha256"] and edited_item["sha256"] != digest:
                    await conn.execute(
                        "INSERT INTO pending_blob_deletions VALUES (%s) ON CONFLICT DO NOTHING",
                        (edited_item["sha256"],),
                    )
        if text is not None:
            await self._delete_pending_blobs()
        return {"found": True}

    async def portal_collections(
        self, include_nsfw=False, nsfw_only=False, item_id=None, item_kind="media"
    ):
        if (
            type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
            or item_kind not in ("media", "text")
        ):
            raise ValueError("Invalid collection filter")
        item_id = uuid.UUID(item_id) if item_id is not None else None
        async with await self.connect() as conn:
            cur = await conn.execute(
                """SELECT c.id,c.name,c.system_role,count(DISTINCT i.id) AS item_count,
                   bool_or(i.id=%s::uuid) AS contains_item
                   FROM collections c
                   LEFT JOIN collection_items ci ON ci.collection_id=c.id
                   LEFT JOIN series_members sm ON sm.item_id=ci.item_id
                   LEFT JOIN items i ON i.id=coalesce(sm.series_id,ci.item_id)
                     AND i.trashed_at IS NULL
                     AND (i.classification!='nsfw' OR %s)
                     AND (NOT %s OR i.classification='nsfw')
                     AND (
                       (c.kind='text' AND (
                         (i.kind='text' AND NOT EXISTS
                           (SELECT 1 FROM series s WHERE s.item_id=i.id))
                         OR EXISTS (SELECT 1 FROM series_members members
                           JOIN items child ON child.id=members.item_id
                           WHERE members.series_id=i.id AND child.kind='text')))
                       OR (c.kind='media' AND (
                         (i.kind!='text' AND NOT EXISTS
                           (SELECT 1 FROM series s WHERE s.item_id=i.id))
                         OR EXISTS (SELECT 1 FROM series_members members
                           JOIN items child ON child.id=members.item_id
                           WHERE members.series_id=i.id AND child.kind='file'))))
                     AND NOT EXISTS (
                       SELECT 1 FROM series_collection_overrides sco
                       WHERE sco.series_id=i.id AND sco.collection_id=c.id
                         AND NOT sco.included)
                   WHERE c.kind=%s
                   GROUP BY c.id ORDER BY lower(c.name),c.id""",
                (item_id, include_nsfw, nsfw_only, item_kind),
            )
            rows = await cur.fetchall()
        return {"collections": [{**row, "id": str(row["id"])} for row in rows]}

    async def portal_tags(
        self, offset=0, include_nsfw=False, nsfw_only=False, sort="popularity"
    ):
        if (
            type(offset) is not int
            or not 0 <= offset <= 1000000
            or type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
            or sort not in ("popularity", "alphabetical")
        ):
            raise ValueError("Invalid tag filter")
        order = (
            "item_count DESC,t.name" if sort == "popularity" else "lower(t.name),t.name"
        )
        async with await self.connect() as conn:
            cur = await conn.execute(
                f"""SELECT t.name,count(DISTINCT i.id) AS item_count
                   FROM tags t JOIN item_tags it ON it.tag_id=t.id
                   JOIN items i ON i.id=it.item_id
                   WHERE i.trashed_at IS NULL AND (i.classification!='nsfw' OR %s)
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                     AND (NOT %s OR i.classification='nsfw')
                   GROUP BY t.id ORDER BY {order} LIMIT 101 OFFSET %s""",
                (include_nsfw, nsfw_only, offset),
            )
            rows = await cur.fetchall()
        return {"tags": rows[:100], "more": len(rows) > 100}

    async def portal_collection_create(self, name, item_kind="media"):
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 100
            or not name.strip().isprintable()
            or item_kind not in ("media", "text")
        ):
            raise ValueError("Invalid collection name")
        collection_id = uuid.uuid4()
        async with await self.connect() as conn:
            await conn.execute(
                "INSERT INTO collections (id,name,kind) VALUES (%s,%s,%s)",
                (collection_id, name.strip(), item_kind),
            )
        return {"id": str(collection_id)}

    async def portal_collection_dissolve(
        self, collection_id, confirmed=False, item_kind="media"
    ):
        collection_id = uuid.UUID(collection_id)
        if (
            type(confirmed) is not bool
            or not confirmed
            or item_kind not in ("media", "text")
        ):
            raise ValueError("Confirm collection dissolution.")
        async with await self.connect() as conn:
            cur = await conn.execute(
                """DELETE FROM collections WHERE id=%s AND kind=%s
                   AND system_role IS NULL RETURNING id""",
                (collection_id, item_kind),
            )
            return {"found": await cur.fetchone() is not None}

    async def portal_collection_change(
        self, collection_id, item_id, add, include_nsfw=False, item_kind=None
    ):
        collection_id, item_id = uuid.UUID(collection_id), uuid.UUID(item_id)
        if (
            type(add) is not bool
            or type(include_nsfw) is not bool
            or item_kind not in (None, "media", "text")
        ):
            raise ValueError("Invalid collection change")
        async with await self.connect() as conn:
            cur = await conn.execute(
                """SELECT kind,
                   EXISTS (SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                           WHERE sm.series_id=i.id AND child.kind='text') AS has_text,
                   EXISTS (SELECT 1 FROM series_members sm JOIN items child ON child.id=sm.item_id
                           WHERE sm.series_id=i.id AND child.kind='file') AS has_media,
                   EXISTS (SELECT 1 FROM series WHERE item_id=i.id) AS is_series
                   FROM items i WHERE id=%s AND trashed_at IS NULL
                   AND (classification!='nsfw' OR %s)
                   AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                   FOR UPDATE""",
                (item_id, include_nsfw),
            )
            item = await cur.fetchone()
            if not item:
                return {"found": False}
            actual_kind = item_kind or ("text" if item["kind"] == "text" else "media")
            allowed = (
                (item["has_text"] if actual_kind == "text" else item["has_media"])
                if item["is_series"]
                else actual_kind == ("text" if item["kind"] == "text" else "media")
            )
            cur = await conn.execute(
                "SELECT id FROM collections WHERE id=%s AND kind=%s FOR KEY SHARE",
                (collection_id, actual_kind),
            )
            if not allowed or not await cur.fetchone():
                return {"found": False}
            if item["is_series"]:
                await conn.execute(
                    """INSERT INTO series_collection_overrides(series_id,collection_id,included)
                       VALUES (%s,%s,%s) ON CONFLICT (series_id,collection_id)
                       DO UPDATE SET included=EXCLUDED.included""",
                    (item_id, collection_id, add),
                )
            if add:
                await conn.execute(
                    """INSERT INTO collection_items (collection_id,item_id) VALUES (%s,%s)
                       ON CONFLICT DO NOTHING""",
                    (collection_id, item_id),
                )
            else:
                await conn.execute(
                    "DELETE FROM collection_items WHERE collection_id=%s AND item_id=%s",
                    (collection_id, item_id),
                )
        return {"found": True}

    async def portal_blob(self, item_id, include_nsfw=False, trash=False):
        item_id = uuid.UUID(item_id)
        if type(include_nsfw) is not bool or type(trash) is not bool:
            raise ValueError("Invalid portal filter")
        async with await self.connect() as conn:
            cur = await conn.execute(
                """SELECT coalesce(cover.name,i.name) AS name, coalesce(cover.kind,i.kind) AS kind,
                          coalesce(cover.sha256,i.sha256) AS sha256,
                          coalesce(cover.archived_at,i.archived_at) AS archived_at
                FROM items i LEFT JOIN LATERAL (
                    SELECT child.name,child.kind,child.sha256,child.archived_at FROM series_members sm
                    JOIN items child ON child.id=sm.item_id
                    WHERE sm.series_id=i.id ORDER BY sm.position LIMIT 1
                ) cover ON true
                WHERE i.id=%s AND (i.trashed_at IS NOT NULL)=%s
                  AND (i.classification != 'nsfw' OR %s)
                  AND NOT EXISTS (
                    SELECT 1 FROM series_members sm JOIN items parent ON parent.id=sm.series_id
                    WHERE sm.item_id=i.id AND parent.classification='nsfw' AND NOT %s)
                  AND NOT EXISTS (SELECT 1 FROM trash_purge_items p
                    WHERE p.item_id=i.id AND p.trashed_at=i.trashed_at)""",
                (item_id, trash, include_nsfw, include_nsfw),
            )
            item = await cur.fetchone()
        if not item:
            return {"found": False}
        return {
            "found": True,
            "name": item["name"],
            "kind": item["kind"],
            "sha256": item["sha256"],
            "archived": bool(item["archived_at"]),
        }

    async def similar(self, item_id, include_nsfw=False, nsfw_only=False):
        try:
            item_id = uuid.UUID(item_id)
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Invalid item ID") from error
        if (
            type(include_nsfw) is not bool
            or type(nsfw_only) is not bool
            or (nsfw_only and not include_nsfw)
        ):
            raise ValueError("Invalid NSFW option")
        async with await self.connect() as conn:
            cur = await conn.execute(
                """SELECT f.dhash,
                          (SELECT m.value->'photoTakenTime'->>'timestamp'
                           FROM metadata m WHERE m.item_id=i.id AND m.namespace='google_photos'
                           LIMIT 1) AS taken
                   FROM items i
                   JOIN image_fingerprints f ON f.item_id=coalesce(
                     (SELECT sm.item_id FROM series_members sm WHERE sm.series_id=i.id
                      ORDER BY sm.position LIMIT 1), i.id)
                   WHERE i.id=%s AND i.trashed_at IS NULL AND (i.classification != 'nsfw' OR %s)
                     AND (NOT %s OR i.classification='nsfw')
                     AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)""",
                (item_id, include_nsfw, nsfw_only),
            )
            target = await cur.fetchone()
            if not target:
                return {"found": False, "items": []}
            cur = await conn.execute(
                """SELECT display.id, display.name, f.dhash,
                          (SELECT m.value->'photoTakenTime'->>'timestamp'
                           FROM metadata m WHERE m.item_id=i.id AND m.namespace='google_photos'
                           LIMIT 1) AS taken
                   FROM image_fingerprints f JOIN items i ON i.id=f.item_id
                   LEFT JOIN series_members sm ON sm.item_id=i.id
                   JOIN items display ON display.id=coalesce(sm.series_id,i.id)
                   WHERE display.id != %s AND i.trashed_at IS NULL AND display.trashed_at IS NULL
                     AND (display.classification != 'nsfw' OR %s)
                     AND (NOT %s OR display.classification='nsfw')
                     AND (substr(f.dhash,1,16)=substr(%s,1,16)
                       OR substr(f.dhash,17,16)=substr(%s,17,16)
                       OR substr(f.dhash,33,16)=substr(%s,33,16)
                       OR substr(f.dhash,49,16)=substr(%s,49,16))
                   LIMIT 1000""",
                (item_id, include_nsfw, nsfw_only, *([target["dhash"]] * 4)),
            )
            candidates = await cur.fetchall()

        def capture_time(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        taken = capture_time(target["taken"])
        matches = []
        for row in candidates:
            distance = sum(a != b for a, b in zip(target["dhash"], row["dhash"]))
            other_time = capture_time(row["taken"])
            near_time = (
                taken is not None
                and other_time is not None
                and abs(taken - other_time) <= 120
            )
            if distance <= (8 if near_time else 3):
                matches.append(
                    {
                        "id": str(row["id"]),
                        "name": row["name"],
                        "distance": distance,
                        "near_time": near_time,
                    }
                )
        matches.sort(key=lambda row: (row["distance"], not row["near_time"], row["id"]))
        unique = {}
        for match in matches:
            unique.setdefault(match["id"], match)
        return {"found": True, "items": list(unique.values())[:10]}

    async def job_status(self, job_id):
        try:
            job_id = uuid.UUID(job_id)
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid job ID") from exc
        async with await self.connect() as conn:
            cursor = await conn.execute(
                "SELECT status, error FROM ingest_jobs WHERE id=%s", (job_id,)
            )
            row = await cursor.fetchone()
        return {
            "status": row["status"] if row else "not found",
            "error": row["error"] if row else None,
        }

    async def retry_web(self, job_id):
        try:
            job_id = uuid.UUID(job_id)
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Invalid ingest job ID") from error
        async with await self.connect() as conn:
            cur = await conn.execute(
                """UPDATE ingest_jobs SET status='queued', error=NULL, updated_at=now()
                   WHERE id=%s AND kind IN ('url','story','story_text')
                     AND status='failed' RETURNING id""",
                (job_id,),
            )
            return {"found": bool(await cur.fetchone())}

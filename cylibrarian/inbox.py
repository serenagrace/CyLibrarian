"""Local inbox and streaming archive ingestion."""

import asyncio
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath

import psycopg

from .store import contributor_name, sync_directory
from .text_files import read_text_file

IMAGE_SUFFIXES = {
    ".jpg",
    ".jpeg",
    ".jfif",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".avif",
    ".crw",
    ".svg",
}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".3gp", ".wmv"}


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def in_use(path):
    if not shutil.which("fuser"):
        return False
    try:
        result = subprocess.run(
            ["fuser", "-s", "--", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return True


class TarStream:
    def __init__(self, source, limit=None):
        self.source = source
        self.tail = b""
        self.limit = limit
        self.total = 0

    def read(self, size=-1):
        data = self.source.read(size)
        self.total += len(data)
        if self.limit is not None and self.total > self.limit:
            raise ValueError("Archive exceeds the unpacked size limit")
        self.tail = (self.tail + data)[-1024:]
        return data


class Inbox:
    def __init__(self, store):
        self.store = store
        self.inbox = store.root / "ingest-inbox"
        self.sources = store.root / "ingest-sources"
        self.seen = {}

    async def scan(self, cleanup=True):
        now = time.monotonic()
        present = set()
        for path in self.inbox.iterdir():
            if not (
                path.name.lower().endswith((".tgz", ".tar.gz"))
                or path.suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES
            ):
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            present.add(path.name)
            identity = fingerprint(info)
            previous = self.seen.get(path.name)
            if previous is None or previous[0] != identity:
                self.seen[path.name] = (identity, now)
                continue
            if now - previous[1] < 60 or await asyncio.to_thread(in_use, path):
                continue
            if fingerprint(path.lstat()) != identity:
                self.seen.pop(path.name, None)
                continue
            async with await self.store.connect() as conn:
                await conn.execute(
                    """UPDATE inbox_jobs SET status='failed',
                           error='Source changed; approve the new file.'
                       WHERE name=%s AND status='queued' AND NOT approved
                         AND (device,inode,size_bytes,mtime_ns)<>(%s,%s,%s,%s)""",
                    (path.name, *identity),
                )
                job = None
                if not re.fullmatch(r"\.mobile-[0-9a-f]{32}-.+", path.name):
                    cur = await conn.execute(
                        """INSERT INTO inbox_jobs (id, name, device, inode, size_bytes, mtime_ns, status)
                           VALUES (%s, %s, %s, %s, %s, %s, 'queued') ON CONFLICT DO NOTHING
                           RETURNING id, status""",
                        (uuid.uuid4(), path.name, *identity),
                    )
                    job = await cur.fetchone()
                if job is None:
                    cur = await conn.execute(
                        """SELECT id, status FROM inbox_jobs WHERE name=%s AND device=%s
                           AND inode=%s AND size_bytes=%s AND mtime_ns=%s""",
                        (path.name, *identity),
                    )
                    job = await cur.fetchone()
            if cleanup and job and job["status"] == "stored":
                retained = self.sources / str(job["id"])
                try:
                    if (
                        stat.S_ISREG(retained.lstat().st_mode)
                        and fingerprint(retained.lstat()) == identity
                        and fingerprint(path.lstat()) == identity
                        and not await asyncio.to_thread(in_use, path)
                    ):
                        path.unlink()
                        sync_directory(self.inbox)
                except OSError:
                    continue
        self.seen = {
            name: value for name, value in self.seen.items() if name in present
        }

    async def pending(self):
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT id,name,size_bytes,contributor FROM inbox_jobs
                   WHERE status='queued' AND NOT approved
                   ORDER BY created_at,id LIMIT 101"""
            )
            rows = await cursor.fetchall()
            return {
                "jobs": [
                    {
                        **row,
                        "id": str(row["id"]),
                        "name": re.sub(r"^\.mobile-[0-9a-f]{32}-", "", row["name"]),
                    }
                    for row in rows[:100]
                ],
                "more": len(rows) > 100,
            }

    async def _apply_mobile_contributors(self, conn, digest, item_id):
        await conn.execute(
            """INSERT INTO item_contributors (item_id,contributor,contributor_key)
               SELECT %s,contributor,contributor_key FROM mobile_pending_contributors
               WHERE sha256=%s ON CONFLICT DO NOTHING""",
            (item_id, digest),
        )
        await conn.execute(
            "DELETE FROM mobile_pending_contributors WHERE sha256=%s", (digest,)
        )

    async def _mobile_found(self, conn, digest, contributor=None):
        cur = await conn.execute(
            """SELECT id FROM items WHERE kind='file' AND (sha256=%s OR id IN (
                   SELECT item_id FROM file_variants WHERE sha256=%s))
               AND archived_at IS NOT NULL ORDER BY created_at,id LIMIT 1""",
            (digest, digest),
        )
        item = await cur.fetchone()
        if item:
            if contributor:
                await conn.execute(
                    """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                       VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (item["id"], contributor, contributor.casefold()),
                )
            await self._apply_mobile_contributors(conn, digest, item["id"])
            return True
        cur = await conn.execute(
            "SELECT 1 FROM mobile_deleted_files WHERE sha256=%s", (digest,)
        )
        if await cur.fetchone():
            return True
        cur = await conn.execute(
            """SELECT DISTINCT j.id,j.status,j.name,j.device,j.inode,j.size_bytes,j.mtime_ns
               FROM inbox_jobs j LEFT JOIN mobile_job_files f
                 ON f.job_id=j.id
               WHERE (j.source_sha256=%s OR f.sha256=%s)
                 AND j.status IN ('queued', 'processing')""",
            (digest, digest),
        )
        for job in await cur.fetchall():
            try:
                info = (self.inbox / job["name"]).lstat()
                if stat.S_ISREG(info.st_mode) and fingerprint(info) == (
                    job["device"],
                    job["inode"],
                    job["size_bytes"],
                    job["mtime_ns"],
                ):
                    if contributor:
                        await conn.execute(
                            """INSERT INTO mobile_pending_contributors
                               (sha256,contributor,contributor_key) VALUES (%s,%s,%s)
                               ON CONFLICT DO NOTHING""",
                            (digest, contributor, contributor.casefold()),
                        )
                    return True
            except OSError:
                pass
            if job["status"] == "queued":
                await conn.execute(
                    """UPDATE inbox_jobs SET status='failed',
                       error='Mobile source changed or is missing.'
                       WHERE id=%s AND status='queued'""",
                    (job["id"],),
                )
        return False

    async def mobile_status(self, digest, contributor=None):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid digest")
        if contributor is not None:
            contributor = contributor_name(contributor)
        async with await self.store.connect() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (digest,)
            )
            return {"found": await self._mobile_found(conn, digest, contributor)}

    async def mobile_queue(self, token, digest, filename, contributor):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("Invalid staged file")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Invalid digest")
        contributor = contributor_name(contributor)
        if not isinstance(filename, str):
            raise ValueError("Invalid filename")
        filename = Path(filename).name
        if (
            not filename
            or not filename.isprintable()
            or len(filename.encode("utf-8")) > 160
            or not (
                Path(filename).suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES
                or filename.lower().endswith((".tgz", ".tar.gz"))
            )
        ):
            raise ValueError("Invalid filename")
        stage = self.store.root / "staging" / token
        info = stage.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > 2 * 1024**3
            or await asyncio.to_thread(self._hash, stage) != digest
        ):
            raise ValueError("Invalid staged file")
        archive = filename.lower().endswith((".tgz", ".tar.gz"))
        files = (
            await asyncio.to_thread(self._mobile_archive_files, stage)
            if archive
            else [(0, digest)]
        )
        if fingerprint(stage.lstat()) != fingerprint(info):
            raise ValueError("Staged file changed")
        async with await self.store.connect() as conn:
            found = {}
            for file_digest in sorted({item[1] for item in files}):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (file_digest,),
                )
                found[file_digest] = await self._mobile_found(
                    conn, file_digest, contributor
                )
            if all(found.values()):
                return {"queued": False, "found": True}
            target = self.inbox / f".mobile-{uuid.uuid4().hex}-{filename}"
            os.link(stage, target, follow_symlinks=False)
            sync_directory(self.inbox)
            try:
                job_id = uuid.uuid4()
                await conn.execute(
                    """INSERT INTO inbox_jobs
                       (id,name,device,inode,size_bytes,mtime_ns,status,source_sha256,contributor,approved)
                       VALUES (%s,%s,%s,%s,%s,%s,'queued',%s,%s,true)""",
                    (
                        job_id,
                        target.name,
                        *fingerprint(info),
                        digest,
                        contributor,
                    ),
                )
                for ordinal, file_digest in files:
                    await conn.execute(
                        """INSERT INTO mobile_job_files (job_id,ordinal,sha256)
                           VALUES (%s,%s,%s)""",
                        (job_id, ordinal, file_digest),
                    )
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        return {"queued": True, "found": True}

    @staticmethod
    def _mobile_archive_files(path):
        files = []
        total = 0
        with path.open("rb") as raw, gzip.GzipFile(fileobj=raw) as compressed:
            stream = TarStream(compressed, 2 * 1024**3 + 64 * 1024**2)
            with tarfile.open(fileobj=stream, mode="r|") as archive:
                for ordinal, member in enumerate(archive):
                    name = member.name
                    if (
                        ordinal >= 10000
                        or not member.isfile()
                        or not name
                        or name != PurePosixPath(name).name
                        or "\\" in name
                        or not name.isprintable()
                        or len(name.encode("utf-8")) > 200
                        or PurePosixPath(name).suffix.lower()
                        not in IMAGE_SUFFIXES | VIDEO_SUFFIXES
                        or member.size <= 0
                    ):
                        raise ValueError("Invalid mobile archive member")
                    total += member.size
                    if total > 2 * 1024**3:
                        raise ValueError("Mobile archive is too large")
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("Missing mobile archive member")
                    digest = hashlib.sha256()
                    with source:
                        while chunk := source.read(1024 * 1024):
                            digest.update(chunk)
                    files.append((ordinal, digest.hexdigest()))
            while stream.read(1024 * 1024):
                pass
            if not files or stream.tail != b"\0" * 1024:
                raise ValueError("Invalid mobile archive")
        return files

    async def approve(self, job_id, contributor="Serena"):
        try:
            job_id = uuid.UUID(job_id)
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Invalid ingest job ID") from error
        contributor = contributor_name(contributor)
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT * FROM inbox_jobs WHERE id=%s AND status='queued'
                   AND NOT approved FOR UPDATE""",
                (job_id,),
            )
            job = await cursor.fetchone()
            if not job:
                return {"approved": False}
            path = self.inbox / job["name"]
            expected = (job["device"], job["inode"], job["size_bytes"], job["mtime_ns"])
            try:
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or fingerprint(info) != expected
                    or await asyncio.to_thread(in_use, path)
                    or fingerprint(path.lstat()) != expected
                ):
                    return {"approved": False}
            except OSError:
                return {"approved": False}
            await conn.execute(
                "UPDATE inbox_jobs SET approved=true,contributor=%s WHERE id=%s",
                (contributor, job_id),
            )
            return {"approved": True}

    async def state(self):
        async with await self.store.connect() as conn:
            cur = await conn.execute("SELECT state FROM inbox_control WHERE singleton")
            return (await cur.fetchone())["state"]

    async def set_state(self, state):
        if state not in {"running", "paused", "stopped"}:
            raise ValueError("Invalid ingest state")
        async with await self.store.connect() as conn:
            await conn.execute(
                "UPDATE inbox_control SET state=%s WHERE singleton", (state,)
            )
        return {"state": state}

    async def status(self, local_only=(), local_batch=()):
        async with await self.store.connect() as conn:
            cur = await conn.execute("SELECT state FROM inbox_control WHERE singleton")
            state = (await cur.fetchone())["state"]
            cur = await conn.execute(
                """SELECT CASE WHEN status='queued' AND NOT approved THEN 'pending approval'
                          ELSE status END AS status, count(*) AS count
                   FROM inbox_jobs GROUP BY 1"""
            )
            jobs = {row["status"]: row["count"] for row in await cur.fetchall()}
            cur = await conn.execute("""SELECT j.id, j.name,
                          CASE WHEN j.status='queued' AND NOT j.approved THEN 'pending approval'
                               ELSE j.status END AS status, j.error,
                          ((SELECT count(*) FROM inbox_entries e WHERE e.job_id=j.id)
                           + (SELECT count(*) FROM inbox_metadata m WHERE m.job_id=j.id)
                           + (SELECT count(*) FROM inbox_removed_entries r WHERE r.job_id=j.id)) AS processed
                   FROM inbox_jobs j
                   WHERE j.status NOT IN ('stored','expired')
                      OR j.completed_at IS NULL
                      OR j.completed_at > now() - interval '24 hours'
                   ORDER BY j.created_at DESC LIMIT 5""")
            recent_jobs = await cur.fetchall()
            for job in recent_jobs:
                job["id"] = str(job["id"])
            cur = await conn.execute(
                "SELECT status, count(*) AS count FROM ingest_jobs GROUP BY status"
            )
            submission_jobs = {
                row["status"]: row["count"] for row in await cur.fetchall()
            }
            cur = await conn.execute("""SELECT j.id,
                          CASE WHEN j.kind IN ('url','story','story_text')
                                    AND i.classification='nsfw'
                               THEN 'NSFW URL submission' ELSE i.name END AS name,
                          j.status, j.error
                   FROM ingest_jobs j JOIN items i ON i.id=j.item_id
                   WHERE j.status != 'complete'
                      OR j.updated_at > now() - interval '24 hours'
                   ORDER BY j.created_at DESC LIMIT 5""")
            recent_submissions = await cur.fetchall()
            for job in recent_submissions:
                job["id"] = str(job["id"])
            cur = await conn.execute("""SELECT (SELECT count(*) FROM inbox_entries)
                          + (SELECT count(*) FROM inbox_metadata)
                          + (SELECT count(*) FROM inbox_removed_entries) AS count""")
            processed = (await cur.fetchone())["count"]
            cur = await conn.execute(
                "SELECT duplicate_files FROM ingest_statistics WHERE singleton"
            )
            duplicate_files = (await cur.fetchone())["duplicate_files"]
            cur = await conn.execute(
                """SELECT a.status, count(*) AS count FROM analysis_jobs a
                   JOIN items i ON i.id=a.item_id WHERE i.trashed_at IS NULL GROUP BY a.status"""
            )
            analysis = {row["status"]: row["count"] for row in await cur.fetchall()}
            cur = await conn.execute(
                "SELECT status, count(*) AS count FROM faces GROUP BY status"
            )
            face_counts = {row["status"]: row["count"] for row in await cur.fetchall()}
            cur = await conn.execute(
                "SELECT avg(processing_seconds) AS seconds FROM analysis_metrics WHERE kind='image'"
            )
            average = (await cur.fetchone())["seconds"]
            cur = await conn.execute(
                """SELECT
                       count(*) FILTER (WHERE a.status='queued') AS queued,
                       count(*) FILTER (WHERE a.status IN ('complete', 'skipped')) AS processed
                   FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE i.kind='file' AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL"""
            )
            files = await cur.fetchone()
            cur = await conn.execute("""SELECT count(*) AS count FROM items
                   WHERE kind='file' AND archived_at IS NOT NULL""")
            archived_files = (await cur.fetchone())["count"]
            local_only = list(local_only)
            local_batch = list(local_batch)
            cur = await conn.execute(
                """SELECT
                       count(*) FILTER (WHERE a.status='queued') AS queued,
                       count(*) FILTER (WHERE a.status='queued' AND a.next_attempt_at > now()) AS delayed,
                       count(*) FILTER (WHERE a.status='queued'
                           AND (i.kind='text' OR a.item_id=ANY(%s::uuid[]))) AS local_only,
                       count(*) FILTER (WHERE a.status='queued' AND a.next_attempt_at > now()
                           AND (i.kind='text' OR a.item_id=ANY(%s::uuid[]))) AS delayed_local_only,
                       count(*) FILTER (WHERE a.status='queued' AND a.next_attempt_at <= now()
                           AND a.item_id=ANY(%s::uuid[])) AS local_reserved,
                       count(*) FILTER (WHERE a.status='queued' AND a.next_attempt_at <= now()
                           AND a.item_id=ANY(%s::uuid[])
                           AND (i.kind='text' OR a.item_id=ANY(%s::uuid[]))) AS reserved_local_only,
                       COALESCE(max(EXTRACT(EPOCH FROM (a.next_attempt_at - now())))
                           FILTER (WHERE a.status='queued' AND a.next_attempt_at > now()), 0) AS retry_wait
                   FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE i.kind IN ('text', 'file') AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL""",
                (local_only, local_only, local_batch, local_batch, local_only),
            )
            analysis_queue = await cur.fetchone()
            cur = await conn.execute("""SELECT avg(m.processing_seconds) AS seconds
                   FROM analysis_metrics m JOIN items i ON i.id=m.item_id
                   WHERE i.trashed_at IS NULL""")
            average_analysis = (await cur.fetchone())["seconds"]
            cur = await conn.execute("""SELECT name FROM (
                       SELECT DISTINCT ON (t.name) t.name, a.completed_at
                       FROM analysis_metrics a JOIN items i ON i.id=a.item_id
                       JOIN item_tags it ON it.item_id=a.item_id
                       JOIN tags t ON t.id=it.tag_id
                       WHERE it.source LIKE 'ollama:%%' AND i.classification != 'nsfw'
                       ORDER BY t.name, a.completed_at DESC
                   ) recent ORDER BY completed_at DESC, name LIMIT 10""")
            tags = [row["name"] for row in await cur.fetchall()]
        return {
            "state": state,
            "jobs": jobs,
            "recent_jobs": recent_jobs,
            "submission_jobs": submission_jobs,
            "recent_submissions": recent_submissions,
            "files_processed": processed,
            "duplicate_files": duplicate_files,
            "analysis": analysis,
            "faces": face_counts,
            "average_seconds": average,
            "archived_files": archived_files,
            "queued_files": files["queued"],
            "processed_files": files["processed"],
            "queued_analysis": analysis_queue["queued"],
            "delayed_analysis": analysis_queue["delayed"],
            "local_only_analysis": analysis_queue["local_only"],
            "delayed_local_only_analysis": analysis_queue["delayed_local_only"],
            "local_reserved_analysis": analysis_queue["local_reserved"],
            "reserved_local_only_analysis": analysis_queue["reserved_local_only"],
            "analysis_retry_wait_seconds": float(analysis_queue["retry_wait"]),
            "average_analysis_seconds": average_analysis,
            "tags": tags,
        }

    async def retry(self, job_id):
        try:
            job_id = uuid.UUID(job_id)
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Invalid ingest job ID") from error
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """UPDATE inbox_jobs SET status='queued',
                   approved=(name ~ '^\\.mobile-[0-9a-f]{32}-'), error=NULL
                   WHERE id=%s AND status='failed' RETURNING approved""",
                (job_id,),
            )
            result = await cur.fetchone()
            return {
                "found": bool(result),
                "approval_required": bool(result and not result["approved"]),
            }

    async def process_next(self, running=lambda: True, on_start=None):
        if await self.state() != "running":
            return
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """SELECT * FROM inbox_jobs WHERE status='processing'
                   OR (status='queued' AND approved)
                   ORDER BY size_bytes,created_at,id LIMIT 1"""
            )
            job = await cur.fetchone()
            if not job:
                return
            if on_start is not None:
                on_start()
            await conn.execute(
                "UPDATE inbox_jobs SET status='processing', error=NULL WHERE id=%s",
                (job["id"],),
            )
            cur = await conn.execute(
                """SELECT ordinal FROM inbox_entries WHERE job_id=%s
                   UNION ALL SELECT ordinal FROM inbox_metadata WHERE job_id=%s
                   UNION ALL SELECT ordinal FROM inbox_removed_entries WHERE job_id=%s""",
                (job["id"], job["id"], job["id"]),
            )
            processed = {row["ordinal"] for row in await cur.fetchall()}
        path = self.inbox / job["name"]
        expected = (job["device"], job["inode"], job["size_bytes"], job["mtime_ns"])
        try:
            if (
                not stat.S_ISREG(path.lstat().st_mode)
                or fingerprint(path.lstat()) != expected
            ):
                raise ValueError("Source changed or is missing")
            iterator = self._entries(path, processed, expected)
            try:
                next_priority_check = 0.0
                while running() and await self.state() == "running":
                    entry = await asyncio.to_thread(next, iterator, None)
                    if entry is None:
                        break
                    ordinal, name, token, info = entry
                    try:
                        await self._record(job, ordinal, name, token, info)
                    finally:
                        (self.store.root / "staging" / token).unlink(missing_ok=True)
                    if time.monotonic() >= next_priority_check:
                        async with await self.store.connect() as conn:
                            cur = await conn.execute(
                                """SELECT 1 FROM inbox_jobs
                                   WHERE status IN ('queued','processing') AND approved
                                     AND size_bytes < %s LIMIT 1""",
                                (job["size_bytes"],),
                            )
                            if await cur.fetchone():
                                return
                        next_priority_check = time.monotonic() + 1
                else:
                    return
            finally:
                await asyncio.to_thread(iterator.close)
            if fingerprint(path.lstat()) != expected or await asyncio.to_thread(
                in_use, path
            ):
                raise ValueError("Source changed during import")
            digest = await asyncio.to_thread(self._hash, path)
            if fingerprint(path.lstat()) != expected or await asyncio.to_thread(
                in_use, path
            ):
                raise ValueError("Source changed during verification")
            target = self.sources / str(job["id"])
            try:
                os.link(path, target, follow_symlinks=False)
            except FileExistsError:
                if fingerprint(target.lstat()) != expected:
                    raise ValueError("Source destination already exists")
            if (
                not stat.S_ISREG(target.lstat().st_mode)
                or fingerprint(target.lstat()) != expected
                or fingerprint(path.lstat()) != expected
            ):
                raise ValueError("Source changed during retention")
            sync_directory(self.sources)
            async with await self.store.connect() as conn:
                await conn.execute(
                    """UPDATE inbox_jobs SET status='stored', source_sha256=%s,
                       completed_at=now(), error=NULL,
                       item_count=(SELECT count(*) FROM inbox_entries WHERE job_id=%s)
                       WHERE id=%s""",
                    (digest, job["id"], job["id"]),
                )
            if fingerprint(path.lstat()) == expected:
                path.unlink()
                sync_directory(self.inbox)
        except (
            OSError,
            EOFError,
            ValueError,
            tarfile.TarError,
            gzip.BadGzipFile,
            psycopg.errors.ProgramLimitExceeded,
        ):
            async with await self.store.connect() as conn:
                await conn.execute(
                    "UPDATE inbox_jobs SET status='failed', error=%s WHERE id=%s",
                    ("Import failed or source changed; original retained.", job["id"]),
                )

    def _entries(self, path, processed, expected):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as raw:
            if fingerprint(os.fstat(raw.fileno())) != expected:
                raise ValueError("Source changed before opening")
            yield from self._read_entries(path, raw, processed)

    def _read_entries(self, path, raw, processed):
        if not path.name.lower().endswith((".tgz", ".tar.gz")):
            if 0 not in processed:
                name = re.sub(r"^\.mobile-[0-9a-f]{32}-", "", path.name)
                yield 0, name, self._stage(raw), {
                    "mtime": os.fstat(raw.fileno()).st_mtime
                }
            return
        with gzip.GzipFile(fileobj=raw) as compressed:
            stream = TarStream(compressed)
            with tarfile.open(fileobj=stream, mode="r|") as archive:
                for ordinal, member in enumerate(archive):
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise ValueError("Unsupported archive member")
                    if ordinal in processed:
                        continue
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("Missing archive member")
                    with source:
                        token = self._stage(source)
                    yield ordinal, member.name, token, {
                        "mtime": member.mtime,
                        "mode": member.mode,
                        "size": member.size,
                    }
            while stream.read(1024 * 1024):
                pass
            if stream.tail != b"\0" * 1024:
                raise ValueError("Incomplete tar archive")

    def _stage(self, source):
        token = uuid.uuid4().hex
        path = self.store.root / "staging" / token
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            sync_directory(path.parent)
            return token
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    async def _record(self, job, ordinal, name, token, member_info):
        path = PurePosixPath(name)
        if not name or "\x00" in name:
            raise ValueError("Invalid archive member")
        stage = self.store.root / "staging" / token
        kind = "text" if path.suffix.lower() == ".txt" else "file"
        content, original_digest = (None, None)
        if kind == "text":
            content, original_digest = await asyncio.to_thread(read_text_file, stage)
        sidecar = None
        if path.suffix.lower() == ".json" and stage.stat().st_size <= 1024 * 1024:
            try:
                value = json.loads(stage.read_bytes())
                if (
                    isinstance(value, dict)
                    and isinstance(value.get("title"), str)
                    and any(
                        key in value
                        for key in (
                            "photoTakenTime",
                            "creationTime",
                            "geoData",
                            "geoDataExif",
                            "googlePhotosOrigin",
                            "description",
                            "people",
                        )
                    )
                ):
                    sidecar = value
            except (ValueError, UnicodeError):
                pass
        item_id, source_id = uuid.uuid4(), uuid.uuid4()
        async with await self.store.connect() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(647392801)")
            if kind == "text":
                await conn.execute(
                    "SELECT to_tsvector('simple', %s)", (path.name + " " + content,)
                )
            cursor = await conn.execute(
                "SELECT sha256 FROM mobile_job_files WHERE job_id=%s AND ordinal=%s",
                (job["id"], ordinal),
            )
            mobile = await cursor.fetchone()
            if mobile:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (mobile["sha256"],),
                )
                cursor = await conn.execute(
                    "SELECT 1 FROM mobile_deleted_files WHERE sha256=%s",
                    (mobile["sha256"],),
                )
                if await cursor.fetchone():
                    if await asyncio.to_thread(self._hash, stage) != mobile["sha256"]:
                        raise ValueError("Mobile archive member changed")
                    await conn.execute(
                        """INSERT INTO inbox_removed_entries (job_id,ordinal)
                           VALUES (%s,%s) ON CONFLICT DO NOTHING""",
                        (job["id"], ordinal),
                    )
                    return
            digest, size = await self.store.store_blob(
                conn, {"kind": "file", "staging_name": token}
            )
            blob = self.store.root / "blobs" / digest[:2] / digest
            if not os.path.samefile(stage, blob) and (
                blob.stat().st_size != size
                or await asyncio.to_thread(self._hash, blob) != digest
            ):
                raise ValueError("Existing archived blob does not match")
            if path.suffix.lower() == ".json":
                await conn.execute(
                    """INSERT INTO inbox_metadata
                         (job_id,ordinal,id,path,parent,basename,sha256,sidecar)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                    (
                        job["id"],
                        ordinal,
                        item_id,
                        name,
                        str(path.parent),
                        path.name,
                        digest,
                        json.dumps(sidecar) if sidecar is not None else None,
                    ),
                )
                await self._associate_sidecars(
                    conn, str(path.parent), path.name, sidecar
                )
                return
            if kind == "text" and original_digest != digest:
                raise ValueError("Text file changed during import")
            existing = None
            if mobile:
                if mobile["sha256"] != digest:
                    raise ValueError("Mobile archive member changed")
                cursor = await conn.execute(
                    """SELECT id FROM items WHERE kind='file' AND (sha256=%s OR id IN (
                           SELECT item_id FROM file_variants WHERE sha256=%s))
                       AND archived_at IS NOT NULL ORDER BY created_at,id LIMIT 1""",
                    (digest, digest),
                )
                existing = await cursor.fetchone()
            if existing:
                item_id = existing["id"]
            else:
                await conn.execute(
                    """INSERT INTO items (id,kind,name,content,sha256,size_bytes,classification,archived_at)
                       VALUES (%s,%s,%s,%s,%s,%s,'unknown',now())""",
                    (item_id, kind, path.name, content, digest, size),
                )
                if kind == "file":
                    item_id = await self.store._deduplicate_file(
                        conn, item_id, count_ingest=True
                    )
            if kind == "file":
                await self._apply_mobile_contributors(conn, digest, item_id)
            contributor = contributor_name(job["contributor"])
            await conn.execute(
                """INSERT INTO item_contributors (item_id,contributor,contributor_key)
                   VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                (item_id, contributor, contributor.casefold()),
            )
            await conn.execute(
                """INSERT INTO sources (id,item_id,kind,reference,metadata)
                   VALUES (%s,%s,'inbox',%s,%s::jsonb)""",
                (
                    source_id,
                    item_id,
                    name,
                    json.dumps(
                        {
                            "job_id": str(job["id"]),
                            "archive": job["name"],
                            "member": member_info,
                        }
                    ),
                ),
            )
            await conn.execute(
                """INSERT INTO inbox_entries (job_id,ordinal,item_id,path,parent,basename,sidecar)
                   VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                (
                    job["id"],
                    ordinal,
                    item_id,
                    name,
                    str(path.parent),
                    path.name,
                    json.dumps(sidecar) if sidecar is not None else None,
                ),
            )
            status = (
                "queued"
                if kind == "text"
                or path.suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES
                else "skipped"
            )
            await conn.execute(
                "INSERT INTO analysis_jobs (item_id,status) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (item_id, status),
            )
            await self._associate_sidecars(conn, str(path.parent), path.name, sidecar)

    async def _associate_sidecars(
        self, conn, parent, basename, sidecar, *, recovery_id=None
    ):
        title = sidecar["title"] if sidecar else basename
        cur = await conn.execute(
            """SELECT e.id AS item_id, e.job_id, e.basename, e.sidecar FROM inbox_metadata e
               WHERE e.parent=%s AND e.sidecar IS NOT NULL
                 AND (%s::uuid IS NULL OR e.id=%s)
                 AND (e.sidecar->>'title'=%s OR e.basename=%s
                      OR e.basename=%s OR e.basename=%s)""",
            (
                parent,
                recovery_id,
                recovery_id,
                title,
                basename,
                basename + ".supplemental-metadata.json",
                basename + ".json",
            ),
        )
        for candidate in await cur.fetchall():
            source = f"google_takeout:{candidate['item_id']}"
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (source,)
            )
            if recovery_id is not None:
                existing = await conn.execute(
                    "SELECT 1 FROM metadata WHERE namespace='google_photos' AND source=%s",
                    (source,),
                )
                if await existing.fetchone():
                    continue
            sidecar_name = candidate["basename"]
            suffix = next(
                (
                    value
                    for value in (".supplemental-metadata.json", ".json")
                    if sidecar_name.lower().endswith(value)
                ),
                None,
            )
            filename = sidecar_name[: -len(suffix)] if suffix else ""
            media = []
            fallback = []
            same_job = False
            for name in dict.fromkeys((filename, candidate["sidecar"]["title"])):
                if not name:
                    continue
                cur = await conn.execute(
                    """SELECT DISTINCT e.item_id, i.sha256, e.job_id
                       FROM inbox_entries e JOIN items i ON i.id=e.item_id
                       WHERE e.parent=%s AND e.basename=%s AND e.sidecar IS NULL""",
                    (parent, name),
                )
                matches = await cur.fetchall()
                media = [
                    item for item in matches if item["job_id"] == candidate["job_id"]
                ]
                if media:
                    same_job = True
                    break
                if matches and not fallback:
                    fallback = matches
            if not media:
                media = fallback
            if recovery_id is not None and not same_job:
                continue
            if media and len({row["sha256"] for row in media}) == 1:
                ids = list({row["item_id"] for row in media})
                await conn.execute(
                    """DELETE FROM metadata WHERE source=%s AND namespace='google_photos'
                       AND NOT (item_id=ANY(%s::uuid[]))""",
                    (source, ids),
                )
                for row in media:
                    await conn.execute(
                        """INSERT INTO metadata (item_id,namespace,key,value,source)
                           SELECT %s,'google_photos','sidecar',%s::jsonb,%s
                           WHERE NOT EXISTS (SELECT 1 FROM metadata
                               WHERE item_id=%s AND namespace='google_photos' AND source=%s)""",
                        (
                            row["item_id"],
                            json.dumps(candidate["sidecar"]),
                            source,
                            row["item_id"],
                            source,
                        ),
                    )
            elif same_job:
                await conn.execute(
                    "DELETE FROM metadata WHERE source=%s AND namespace='google_photos'",
                    (source,),
                )

    async def restore_missing_sidecars(self, after=None, limit=100):
        async with await self.store.connect() as conn:
            cur = await conn.execute(
                """SELECT m.id,m.parent,m.basename,m.sidecar FROM inbox_metadata m
                   WHERE jsonb_typeof(m.sidecar)='object'
                     AND jsonb_typeof(m.sidecar->'title')='string'
                     AND (%s::uuid IS NULL OR m.id > %s)
                     AND NOT EXISTS (
                       SELECT 1 FROM metadata WHERE namespace='google_photos'
                         AND source='google_takeout:' || m.id::text)
                   ORDER BY m.id LIMIT %s""",
                (after, after, limit),
            )
            rows = await cur.fetchall()
            for row in rows:
                await self._associate_sidecars(
                    conn,
                    row["parent"],
                    row["basename"],
                    row["sidecar"],
                    recovery_id=row["id"],
                )
        return (rows[-1]["id"] if rows else after), len(rows) < limit

    @staticmethod
    def _hash(path):
        digest = hashlib.sha256()
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            while chunk := file.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    async def expire_sources(self):
        async with await self.store.connect() as conn:
            cur = await conn.execute("""SELECT * FROM inbox_jobs
                   WHERE status='stored' AND completed_at <= now() - interval '30 days'
                   AND source_sha256 IS NOT NULL""")
            jobs = await cur.fetchall()
        for job in jobs:
            path = self.sources / str(job["id"])
            try:
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or (info.st_dev, info.st_ino) != (job["device"], job["inode"])
                    or info.st_mtime > time.time() - 30 * 24 * 60 * 60
                    or await asyncio.to_thread(in_use, path)
                ):
                    continue
                digest = await asyncio.to_thread(self._hash, path)
                if (
                    digest != job["source_sha256"]
                    or fingerprint(path.lstat()) != fingerprint(info)
                    or await asyncio.to_thread(in_use, path)
                ):
                    continue
                path.unlink()
                sync_directory(self.sources)
                async with await self.store.connect() as conn:
                    await conn.execute(
                        "UPDATE inbox_jobs SET status='expired' WHERE id=%s AND status='stored'",
                        (job["id"],),
                    )
            except OSError:
                continue

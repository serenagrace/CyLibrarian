"""Leased remote analysis for authenticated desktop workers."""

import asyncio
import json
import logging
import math
import re
import time
import uuid

from .store import ANALYSIS_PRIORITY
from .tagger import analysis_protocol, normalize_tag, parse_response

LEASE_SECONDS = 300
MAX_IMAGE_BYTES = 128 * 1024 * 1024
MAX_WORKER_STATS = 128
MAX_WORKER_LEASES = 2048
logger = logging.getLogger(__name__)


def _uuid(value):
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid worker identifier") from None


def _visual(value):
    if not isinstance(value, dict) or set(value) != {
        "tags",
        "ocr",
        "faces",
        "similarity_hash",
    }:
        raise ValueError("Invalid vision result")
    tags, ocr, faces, digest = (
        value["tags"],
        value["ocr"],
        value["faces"],
        value["similarity_hash"],
    )
    if (
        not isinstance(tags, list)
        or len(tags) > 20
        or any(
            not isinstance(tag, str)
            or not 1 <= len(tag) <= 64
            or not re.fullmatch(r"[\w -]+", tag)
            for tag in tags
        )
        or not isinstance(ocr, str)
        or len(ocr.encode("utf-8")) > 1024 * 1024
        or "\x00" in ocr
        or not isinstance(faces, list)
        or len(faces) > 100
        or (
            digest is not None
            and (not isinstance(digest, str) or not re.fullmatch(r"[01]{64}", digest))
        )
    ):
        raise ValueError("Invalid vision result")
    for face in faces:
        if not isinstance(face, dict) or set(face) != {"box", "embedding"}:
            raise ValueError("Invalid face")
        box, embedding = face["box"], face["embedding"]
        if (
            not isinstance(box, list)
            or len(box) != 4
            or not isinstance(embedding, list)
            or len(embedding) != 128
            or any(
                type(n) not in (int, float) or abs(n) > 2 or not math.isfinite(n)
                for n in box + embedding
            )
        ):
            raise ValueError("Invalid face")
        x, y, width, height = box
        if (
            x < -1
            or y < -1
            or width <= 0
            or height <= 0
            or x + width > 2
            or y + height > 2
        ):
            raise ValueError("Invalid face")
        norm = sum(n * n for n in embedding)
        if not 0.9 <= norm <= 1.1:
            raise ValueError("Invalid face embedding")
    return value


class RemoteWorker:
    def __init__(self, daemon, enabled):
        self.daemon = daemon
        self.enabled = enabled
        self.lock = asyncio.Lock()
        self.clients = {}
        self.statistics = {}
        self.completed = 0
        self.timed_completed = 0
        self.completed_seconds = 0.0
        self.jobs = {}
        self.local_only = set()

    def connected(self):
        now = time.monotonic()
        self.clients = {
            key: seen for key, seen in self.clients.items() if now - seen < 45
        }
        return len(self.clients)

    def status(self):
        self.connected()
        workers = []
        for client in sorted(self.clients, key=str):
            stats = self.statistics[client]
            count = stats["completed"]
            timed = stats["timed"]
            workers.append(
                {
                    "id": str(client),
                    "files_processed": count,
                    "untimed_files": count - timed,
                    "average_seconds": stats["seconds"] / timed if timed else None,
                }
            )
        return {
            "files_processed": self.completed,
            "untimed_files": self.completed - self.timed_completed,
            "average_seconds": (
                self.completed_seconds / self.timed_completed
                if self.timed_completed
                else None
            ),
            "workers": workers,
        }

    def expire(self):
        if self.lock.locked():
            return
        now = time.monotonic()
        for lease, job in list(self.jobs.items()):
            if now - job["seen"] >= LEASE_SECONDS:
                self.jobs.pop(lease)
                job["work"].__exit__(None, None, None)

    async def close(self):
        async with self.lock:
            for job in self.jobs.values():
                job["work"].__exit__(None, None, None)
            self.jobs.clear()

    def _client(self, client):
        if not self.enabled:
            raise ValueError("Remote workers are disabled")
        client = _uuid(client)
        self.connected()
        if client not in self.clients and len(self.clients) >= 32:
            raise ValueError("Too many workers")
        now = time.monotonic()
        if client not in self.statistics:
            if len(self.statistics) >= MAX_WORKER_STATS:
                oldest = min(
                    (key for key in self.statistics if key not in self.clients),
                    key=lambda key: self.statistics[key]["seen"],
                )
                del self.statistics[oldest]
            self.statistics[client] = {
                "completed": 0,
                "timed": 0,
                "seconds": 0.0,
                "seen": now,
            }
        self.statistics[client]["seen"] = now
        self.clients[client] = now
        return client

    def _job(self, client, lease):
        client, lease = self._client(client), _uuid(lease)
        job = self.jobs.get(lease)
        if not job or job["client"] != client:
            raise ValueError("Unknown worker lease")
        return lease, job

    async def claim(self, client, max_leases=1):
        client = self._client(client)
        if type(max_leases) is not int or not 1 <= max_leases <= MAX_WORKER_LEASES:
            raise ValueError("Invalid worker lease limit")
        daemon = self.daemon
        if not daemon.ingest_permit.is_set() or await daemon.inbox.state() != "running":
            return {"job": None}
        async with self.lock:
            for lease, job in list(self.jobs.items()):
                if time.monotonic() - job["seen"] >= LEASE_SECONDS:
                    self.jobs.pop(lease)
                    job["work"].__exit__(None, None, None)
            owned = sum(job["client"] == client for job in self.jobs.values())
            if owned >= max_leases:
                return {"job": None}
            excluded = list(daemon.local_batch | self.local_only)
            async with await daemon.store.connect() as conn:
                if max_leases > 1:
                    cursor = await conn.execute(
                        """SELECT count(*) AS total
                           FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                           WHERE a.status='queued' AND a.next_attempt_at <= now()
                             AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                             AND i.kind='file' AND NOT (a.item_id=ANY(%s::uuid[]))""",
                        (list(self.local_only),),
                    )
                    total = (await cursor.fetchone())["total"]
                    share = max(1, total // (len(self.clients) + 1))
                    if owned >= share:
                        return {"job": None}
                cursor = await conn.execute(
                    f"""SELECT a.item_id, a.updated_at, i.kind, i.name, i.content,
                              i.sha256, i.size_bytes
                       FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                       WHERE a.status='queued' AND a.next_attempt_at <= now()
                         AND (a.remote_lease_until IS NULL OR a.remote_lease_until <= clock_timestamp())
                         AND i.trashed_at IS NULL AND i.archived_at IS NOT NULL
                         AND i.kind='file' AND NOT (a.item_id=ANY(%s::uuid[]))
                       ORDER BY {ANALYSIS_PRIORITY}, a.next_attempt_at, i.created_at
                       FOR UPDATE OF a SKIP LOCKED LIMIT 1""",
                    (excluded,),
                )
                item = await cursor.fetchone()
                if item is None:
                    return {"job": None}
                media = await daemon.store._analysis_media(conn, item, daemon.vision)
                if media is None:
                    return {"job": None}
                kind, details, preview = media
                if kind == "image":
                    path = (
                        daemon.store.root
                        / "blobs"
                        / item["sha256"][:2]
                        / item["sha256"]
                    )
                    try:
                        size = path.stat().st_size
                    except OSError:
                        await daemon.store._analysis_retry(
                            conn, item["item_id"], "Image could not be analyzed."
                        )
                        return {"job": None}
                    if size > MAX_IMAGE_BYTES:
                        self.local_only.add(item["item_id"])
                        return {"job": None}
                lease = uuid.uuid4()
                await conn.execute(
                    """UPDATE analysis_jobs SET remote_lease=%s,
                       remote_lease_until=clock_timestamp() + interval '5 minutes'
                       WHERE item_id=%s""",
                    (lease, item["item_id"]),
                )
                checkpoint = {
                    "key": daemon.store._checkpoint_key(item, daemon.tagger),
                    "kind": kind,
                    "details": details,
                    "preview": preview,
                    "elapsed_seconds": 0,
                }
            work = daemon._track_work()
            work.__enter__()
            self.jobs[lease] = {
                "client": client,
                "item": item,
                "checkpoint": checkpoint,
                "started": time.monotonic(),
                "seen": time.monotonic(),
                "work": work,
            }
            return {
                "job": {
                    "lease": str(lease),
                    "protocol": analysis_protocol(),
                    "processing_timing": True,
                    "kind": kind,
                    "preview": preview,
                    "sha256": item["sha256"] if kind == "image" else None,
                    "size_bytes": size if kind == "image" else 0,
                    "first_model": daemon.tagger.first.image_model,
                    "second_model": daemon.tagger.second.image_model,
                }
            }

    async def heartbeat(self, client, lease=None):
        self._client(client)
        if (
            not self.daemon.ingest_permit.is_set()
            or await self.daemon.inbox.state() != "running"
        ):
            if lease is not None:
                await self.release(client, lease)
            return {"active": False}
        if lease is None:
            return {"active": True}
        async with self.lock:
            lease, job = self._job(client, lease)
            async with await self.daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """UPDATE analysis_jobs SET remote_lease_until=clock_timestamp()+interval '5 minutes'
                       WHERE item_id=%s AND remote_lease=%s AND status='queued'
                         AND remote_lease_until > clock_timestamp()
                         AND EXISTS (SELECT 1 FROM items i WHERE i.id=analysis_jobs.item_id
                                     AND i.trashed_at IS NULL)
                       RETURNING item_id""",
                    (job["item"]["item_id"], lease),
                )
                expired = await cursor.fetchone() is None
                if expired:
                    await conn.execute(
                        """UPDATE analysis_jobs SET remote_lease=NULL, remote_lease_until=NULL
                           WHERE item_id=%s AND remote_lease=%s""",
                        (job["item"]["item_id"], lease),
                    )
            if expired:
                self.jobs.pop(lease, None)
                job["work"].__exit__(None, None, None)
                raise ValueError("Worker lease expired")
            job["seen"] = time.monotonic()
            return {"active": True}

    async def heartbeat_many(self, client, leases):
        client = self._client(client)
        if not isinstance(leases, list) or len(leases) > MAX_WORKER_LEASES:
            raise ValueError("Invalid worker leases")
        leases = list(dict.fromkeys(_uuid(lease) for lease in leases))
        async with self.lock:
            owned = []
            for lease in leases:
                job = self.jobs.get(lease)
                if job and job["client"] != client:
                    raise ValueError("Unknown worker lease")
                if job:
                    owned.append(lease)
            active = self.daemon.ingest_permit.is_set() and (
                await self.daemon.inbox.state() == "running"
            )
            renewed = set()
            async with await self.daemon.store.connect() as conn:
                if active and owned:
                    cursor = await conn.execute(
                        """UPDATE analysis_jobs
                           SET remote_lease_until=clock_timestamp()+interval '5 minutes'
                           WHERE remote_lease=ANY(%s::uuid[]) AND status='queued'
                             AND remote_lease_until > clock_timestamp()
                             AND EXISTS (SELECT 1 FROM items i
                                         WHERE i.id=analysis_jobs.item_id
                                           AND i.trashed_at IS NULL)
                           RETURNING remote_lease""",
                        (owned,),
                    )
                    renewed = {row["remote_lease"] for row in await cursor.fetchall()}
                removed = [lease for lease in owned if lease not in renewed]
                if removed:
                    await conn.execute(
                        """UPDATE analysis_jobs SET remote_lease=NULL, remote_lease_until=NULL
                           WHERE remote_lease=ANY(%s::uuid[])""",
                        (removed,),
                    )
            now = time.monotonic()
            for lease in owned:
                if lease in renewed:
                    self.jobs[lease]["seen"] = now
                else:
                    self.jobs.pop(lease)["work"].__exit__(None, None, None)
            return {"active": active, "leases": [str(lease) for lease in renewed]}

    async def release_many(self, client, leases):
        client = self._client(client)
        if not isinstance(leases, list) or len(leases) > MAX_WORKER_LEASES:
            raise ValueError("Invalid worker leases")
        leases = list(dict.fromkeys(_uuid(lease) for lease in leases))
        async with self.lock:
            owned = []
            for lease in leases:
                job = self.jobs.get(lease)
                if job and job["client"] != client:
                    raise ValueError("Unknown worker lease")
                if job:
                    owned.append(lease)
            if owned:
                async with await self.daemon.store.connect() as conn:
                    await conn.execute(
                        """UPDATE analysis_jobs SET remote_lease=NULL, remote_lease_until=NULL
                           WHERE remote_lease=ANY(%s::uuid[])""",
                        (owned,),
                    )
                for lease in owned:
                    self.jobs.pop(lease)["work"].__exit__(None, None, None)
            return {"released": len(owned)}

    async def image(self, client, lease):
        lease, job = self._job(client, lease)
        if job["checkpoint"]["kind"] != "image":
            raise ValueError("Original image is unavailable")
        async with await self.daemon.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT i.sha256 FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                   WHERE a.item_id=%s AND a.remote_lease=%s AND a.status='queued'
                     AND a.remote_lease_until > clock_timestamp() AND i.trashed_at IS NULL""",
                (job["item"]["item_id"], lease),
            )
            item = await cursor.fetchone()
            if not item or item["sha256"] != job["item"]["sha256"]:
                raise ValueError("Worker lease expired")
            return {"sha256": item["sha256"]}

    async def guidance(self, client, lease, first, second):
        async with self.lock:
            lease, job = self._job(client, lease)
            if (
                not self.daemon.ingest_permit.is_set()
                or await self.daemon.inbox.state() != "running"
            ):
                raise ValueError("Ingest is paused")
            first = parse_response(json.dumps(first))
            second = parse_response(json.dumps(second))
            daemon, item, checkpoint = self.daemon, job["item"], job["checkpoint"]
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT item_id FROM analysis_jobs WHERE item_id=%s AND remote_lease=%s
                       AND status='queued' AND remote_lease_until > clock_timestamp()
                       AND EXISTS (SELECT 1 FROM items i WHERE i.id=analysis_jobs.item_id
                                   AND i.trashed_at IS NULL)
                       FOR UPDATE""",
                    (item["item_id"], lease),
                )
                if not await cursor.fetchone():
                    raise ValueError("Worker lease expired")
                _, baseline = daemon.tagger.combine(
                    daemon.tagger.first.image_model,
                    first,
                    daemon.tagger.second.image_model,
                    second,
                )
                candidates = [
                    normalize_tag(tag["name"])
                    for tag in baseline["tags"]
                    if tag["confidence"] != "low"
                ]
                feedback = await daemon.store._related_feedback(conn, item, candidates)
                tags = await daemon.store._similar_existing_tags(
                    conn, item["item_id"], candidates
                )
            options = {}
            if feedback:
                options["feedback"] = feedback
            if tags:
                options["existing_tags"] = tags
            checkpoint["first"] = {
                "model": daemon.tagger.first.image_model,
                "result": first,
            }
            checkpoint["second"] = {
                "model": daemon.tagger.second.image_model,
                "result": second,
            }
            checkpoint["refinement"] = {"options": options}
            return options

    async def complete(
        self,
        client,
        lease,
        visual,
        refined_first=None,
        refined_second=None,
        processing_seconds=None,
    ):
        if processing_seconds is not None:
            try:
                valid = (
                    type(processing_seconds) in (int, float)
                    and processing_seconds >= 0
                    and math.isfinite(processing_seconds)
                )
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("Invalid processing duration")
        async with self.lock:
            lease, job = self._job(client, lease)
            stats = self.statistics[job["client"]]
            if (
                not self.daemon.ingest_permit.is_set()
                or await self.daemon.inbox.state() != "running"
            ):
                raise ValueError("Ingest is paused")
            checkpoint = job["checkpoint"]
            if "refinement" not in checkpoint:
                raise ValueError("Worker guidance is required")
            visual = _visual(visual)
            refinement = checkpoint["refinement"]
            if refinement["options"]:
                if refined_first is None or refined_second is None:
                    refinement["failed"] = True
                else:
                    refinement["first"] = {
                        "model": self.daemon.tagger.first.image_model,
                        "result": parse_response(json.dumps(refined_first)),
                    }
                    refinement["second"] = {
                        "model": self.daemon.tagger.second.image_model,
                        "result": parse_response(json.dumps(refined_second)),
                    }
            checkpoint["elapsed_seconds"] = processing_seconds
            checkpoint["processing_timing"] = processing_seconds is not None
            notify = await self.daemon.store.analyze_next(
                self.daemon.tagger,
                faces=self.daemon.faces,
                item_id=job["item"]["item_id"],
                remote_lease=lease,
                remote_checkpoint=checkpoint,
                remote_visual=visual,
            )
            async with await self.daemon.store.connect() as conn:
                cursor = await conn.execute(
                    """SELECT a.status,m.processing_seconds FROM analysis_jobs a
                       LEFT JOIN analysis_metrics m ON m.item_id=a.item_id AND m.remote
                       WHERE a.item_id=%s""",
                    (job["item"]["item_id"],),
                )
                result = await cursor.fetchone()
                if not result or result["status"] != "complete":
                    await conn.execute(
                        """UPDATE analysis_jobs SET remote_lease=NULL, remote_lease_until=NULL
                           WHERE item_id=%s AND remote_lease=%s""",
                        (job["item"]["item_id"], lease),
                    )
            self.jobs.pop(lease, None)
            job["work"].__exit__(None, None, None)
            if not result or result["status"] != "complete":
                raise ValueError("Worker lease expired")
            stats["completed"] += 1
            self.completed += 1
            if processing_seconds is not None:
                elapsed = result["processing_seconds"]
                stats["timed"] += 1
                stats["seconds"] += elapsed
                self.timed_completed += 1
                self.completed_seconds += elapsed
            if notify:
                try:
                    await self.daemon.context.notify(
                        "Canalave has suggestions awaiting review. Use /library review.",
                        alert=True,
                    )
                except Exception:
                    logger.exception("Could not send Canalave review notification")
            return {"complete": True}

    async def release(self, client, lease):
        async with self.lock:
            lease, job = self._job(client, lease)
            async with await self.daemon.store.connect() as conn:
                await conn.execute(
                    """UPDATE analysis_jobs SET remote_lease=NULL, remote_lease_until=NULL
                       WHERE item_id=%s AND remote_lease=%s""",
                    (job["item"]["item_id"], lease),
                )
            self.jobs.pop(lease, None)
            job["work"].__exit__(None, None, None)
            return {"released": True}

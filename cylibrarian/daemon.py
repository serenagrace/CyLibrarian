"""Canalave's local database and ingestion worker."""

import asyncio
import logging
import math
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from cynthia.daemons.service import ServiceDaemon
from cynthia.utils.ipc import DaemonOperationError, DaemonUnavailable, IPCError

from .faces import Faces
from .inbox import IMAGE_SUFFIXES, VIDEO_SUFFIXES, Inbox
from .recovery_notice import NOTICE_KIND
from .remote_worker import RemoteWorker
from .store import Store, sync_directory
from .tagger import EnsembleTagger, LocalRuntime, Tagger
from .vision import VisualAnalyzer

logger = logging.getLogger(__name__)


def parallel_analysis_eta(
    queued, local_only, local_reserved, reserved_local_only, workers
):
    """Estimate completion time with serial workers and already-reserved jobs."""
    reserved = [local_reserved, *(worker[1] for worker in workers[1:])]
    speeds = [worker[0] for worker in workers]
    reserved[0] += local_only - reserved_local_only
    unassigned = max(0, queued - sum(reserved))

    def fits(seconds):
        capacity = [math.floor(seconds / speed) for speed in speeds]
        return (
            all(capacity[index] >= count for index, count in enumerate(reserved))
            and sum(
                max(0, available - count)
                for available, count in zip(capacity, reserved)
            )
            >= unassigned
        )

    upper = sum(count * speed for count, speed in zip(reserved, speeds))
    upper += unassigned * min(speeds)
    lower = 0.0
    for _ in range(60):
        middle = (lower + upper) / 2
        if fits(middle):
            upper = middle
        else:
            lower = middle
    return upper


def private_directory(path, owner=None, allowed_owners=None):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        if owner is not None:
            os.chown(path, owner.pw_uid, owner.pw_gid)
    if path.is_symlink():
        raise RuntimeError(f"Canalave directory must not be a symlink: {path}")
    info = path.stat()
    if (
        info.st_uid not in (allowed_owners or {os.geteuid()})
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise RuntimeError(
            f"Canalave directory must be private and owned by Cynthia: {path}"
        )


def private_file(path, owner):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    else:
        if owner is not None:
            os.fchown(fd, owner.pw_uid, owner.pw_gid)
    info = os.fstat(fd)
    expected_uid = owner.pw_uid if owner is not None else os.geteuid()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != expected_uid
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        os.close(fd)
        raise RuntimeError(
            f"Canalave file must be private and owned by its user: {path}"
        )
    return fd


def disk_usage(root):
    seen = set()
    total = 0
    pending = [root]
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
            identity = (info.st_dev, info.st_ino)
            if identity in seen:
                continue
            seen.add(identity)
            total += info.st_blocks * 512
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
        except FileNotFoundError:
            continue
    return total


class LibrarianDaemon(ServiceDaemon):
    """Own a dedicated local PostgreSQL cluster and the archive queue."""

    CONFIG_SECTION = "canalave"
    OPTIONAL_PEERS = ("LLMDaemon", "OBSDaemon", "CVDaemon")
    WORKER_STOP_SECONDS = 150

    async def initialize(self):
        self.root = Path(self.context.config.get("canalave.path")).expanduser()
        if not self.root.is_absolute():
            raise ValueError("canalave.path must be absolute")
        self.root.mkdir(parents=True, exist_ok=True)
        postgres_user = self.context.config.get("canalave.postgres_user", "")
        self.postgres_owner = None
        if os.geteuid() == 0:
            if not isinstance(postgres_user, str) or not postgres_user:
                raise ValueError(
                    "canalave.postgres_user is required when Cynthia is root"
                )
            try:
                self.postgres_owner = pwd.getpwnam(postgres_user)
            except KeyError as error:
                raise ValueError("canalave.postgres_user does not exist") from error
            if self.postgres_owner.pw_uid == 0:
                raise ValueError("canalave.postgres_user must not be root")
        elif postgres_user and postgres_user != pwd.getpwuid(os.geteuid()).pw_name:
            raise ValueError("canalave.postgres_user must match Cynthia's user")
        self.data = self.root / "postgres"
        self.socket = self.root / "socket"
        owners = {os.geteuid()}
        if self.postgres_owner is not None:
            owners.add(self.postgres_owner.pw_uid)
        private_directory(
            self.socket,
            self.postgres_owner,
            {self.postgres_owner.pw_uid} if self.postgres_owner else owners,
        )
        for name in (
            "staging",
            "blobs",
            "ingest-inbox",
            "ingest-sources",
            "ollama-models",
            "vision-models",
        ):
            private_directory(self.root / name, self.postgres_owner, owners)
        self._lock = open(self.root / ".canalave.lock", "a")
        import fcntl

        fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for program in ("initdb", "pg_ctl", "pg_isready"):
            if not shutil.which(program):
                raise RuntimeError(f"PostgreSQL executable {program} is required")
        marker = self.data / ".canalave-owned"
        if (self.data / "PG_VERSION").exists():
            if not marker.is_file() or marker.is_symlink():
                raise RuntimeError("Refusing to manage an unmarked PostgreSQL cluster")
        else:
            if self.data.exists() and any(self.data.iterdir()):
                raise RuntimeError("PostgreSQL data directory is not empty")
            await self._command(
                "initdb",
                "-D",
                str(self.data),
                "--auth-local=peer",
                "--auth-host=reject",
                *(
                    [f"--username={self.postgres_owner.pw_name}"]
                    if self.postgres_owner
                    else []
                ),
            )
            marker.touch(mode=0o600, exist_ok=False)
        status = await self._command(
            "pg_ctl", "-D", str(self.data), "status", check=False
        )
        if status not in (0, 3):
            raise RuntimeError(f"PostgreSQL status failed with exit code {status}")
        started = status != 0
        if started:
            await self._start_postgres()
        try:
            self.store = Store(
                self.root,
                self.socket,
                self.postgres_owner.pw_name if self.postgres_owner else None,
            )
            self.inbox = Inbox(self.store)
            self.faces = Faces(self.store)
            threads = self.context.config.get("canalave.analysis_threads", 2)
            if type(threads) is not int or not 1 <= threads <= 8:
                raise ValueError("canalave.analysis_threads must be between 1 and 8")
            idle_threads = self.context.config.get("canalave.analysis_idle_threads", 4)
            if type(idle_threads) is not int or not 1 <= idle_threads <= 8:
                raise ValueError(
                    "canalave.analysis_idle_threads must be between 1 and 8"
                )
            batch_size = self.context.config.get("canalave.analysis_batch_size", 64)
            if type(batch_size) is not int or not 1 <= batch_size <= 256:
                raise ValueError(
                    "canalave.analysis_batch_size must be between 1 and 256"
                )
            gpu_reserve = self.context.config.get("canalave.gpu_reserve_mib", 4096)
            if type(gpu_reserve) is not int or gpu_reserve < 0:
                raise ValueError(
                    "canalave.gpu_reserve_mib must be a non-negative integer"
                )
            self.analysis_threads = threads
            self.analysis_idle_threads = idle_threads
            self.analysis_batch_size = batch_size
            self.gpu_reserve_mib = gpu_reserve
            remote_enabled = self.context.config.get(
                "canalave.remote_worker_enabled", False
            )
            if type(remote_enabled) is not bool:
                raise ValueError("canalave.remote_worker_enabled must be a boolean")
            gpu = self.context.config.get("canalave.analysis_gpu", False)
            if type(gpu) is not bool:
                raise ValueError("canalave.analysis_gpu must be a boolean")
            self.gpu_fallback_marker = self.root / ".gpu-cpu-fallback"
            self.gpu_fallback_pending = os.path.lexists(self.gpu_fallback_marker)
            if self.gpu_fallback_pending:
                gpu = False
            self.runtime = LocalRuntime(self.root / "ollama-models", gpu=gpu)
            self.runtime.gpu_reserve_mib = self.gpu_reserve_mib
            self.runtime.on_gpu_oom = self._notify_gpu_oom
            self.vision = VisualAnalyzer(self.root / "vision-models", threads)
            text_model = self.context.config.get("canalave.text_model", "llama3.2:3b")
            self.tagger = EnsembleTagger(
                Tagger(
                    text_model,
                    self.context.config.get("canalave.image_model", "qwen2.5vl:7b"),
                    runtime=self.runtime,
                    threads=threads,
                    gpu=gpu,
                ),
                Tagger(
                    text_model,
                    self.context.config.get("canalave.second_image_model", "gemma3:4b"),
                    runtime=self.runtime,
                    threads=threads,
                    gpu=gpu,
                ),
            )
            self.coordinate_llm = self.context.config.get(
                "canalave.coordinate_llm_ingest", False
            )
            if type(self.coordinate_llm) is not bool:
                raise ValueError("canalave.coordinate_llm_ingest must be a boolean")
            self.ingest_permit = asyncio.Event()
            if not self.coordinate_llm:
                self.ingest_permit.set()
            self.ingest_active = 0
            self.analysis_active = False
            self.prefer_deletion = False
            self.local_batch = set()
            self.remote_worker = RemoteWorker(self, remote_enabled)
            self.work_active = 0
            self.started_at = datetime.now(timezone.utc)
            self.work_started = None
            self.work_seconds = 0.0
            self.disk_usage_bytes = None
            self.disk_usage_checked = 0.0
            self.disk_usage_task = None
            self.ingest_status_task = None
            self.gpu_check_lock = asyncio.Lock()
            self.gpu_reserve_until = 0.0
            self.gpu_oom_last_warning = None
            self.llm_paused = False
            self.llm_resume_pending = False
            self.ingest_recovery_checked = False
            self.ingest_recovery_required = False
            self.ingest_recovery_id = None
            self.coordination_warning = False
            try:
                await self.store.initialize()
            except psycopg.OperationalError:
                ready = await self._postgres_readiness()
                if ready not in (1, 2):
                    raise
                logger.warning("PostgreSQL unavailable during startup; waiting for it")
                started = await self._recover_postgres() or started
                await self.store.initialize()
            self.disk_usage_task = asyncio.create_task(
                asyncio.to_thread(disk_usage, self.root)
            )
        except BaseException:
            if started:
                await self._command(
                    "pg_ctl",
                    "-D",
                    str(self.data),
                    "-m",
                    "fast",
                    "-w",
                    "stop",
                    check=False,
                )
            self._lock.close()
            raise

    async def _start_postgres(self):
        log_fd = private_file(self.root / "postgres.log", self.postgres_owner)
        os.close(log_fd)
        options = [
            "-c",
            "listen_addresses=",
            "-c",
            "port=5432",
            "-c",
            f"unix_socket_directories={self.socket}",
            "-c",
            "unix_socket_permissions=0700",
        ]
        if self.postgres_owner:
            username = self.postgres_owner.pw_name.replace('"', '""')
            self._write_postgres_config(
                "canalave-hba.conf", "local all all peer map=canalave\n"
            )
            self._write_postgres_config(
                "canalave-ident.conf",
                f'canalave root "{username}"\ncanalave "{username}" "{username}"\n',
            )
            options.extend(
                [
                    "-c",
                    f"hba_file={self.socket / 'canalave-hba.conf'}",
                    "-c",
                    f"ident_file={self.socket / 'canalave-ident.conf'}",
                ]
            )
        await self._command(
            "pg_ctl",
            "-D",
            str(self.data),
            "-l",
            str(self.root / "postgres.log"),
            "-o",
            shlex.join(options),
            "-w",
            "start",
        )

    async def _postgres_readiness(self):
        return await self._command(
            "pg_isready",
            "-h",
            str(self.socket),
            "-p",
            "5432",
            "-t",
            "1",
            check=False,
        )

    async def _recover_postgres(self):
        deadline = asyncio.get_running_loop().time() + 15
        while True:
            status = await self._command(
                "pg_ctl", "-D", str(self.data), "status", check=False
            )
            if status == 3:
                await self._start_postgres()
                return True
            if status != 0:
                raise RuntimeError(f"PostgreSQL status failed with exit code {status}")
            ready = await self._postgres_readiness()
            if ready == 0:
                return False
            if ready not in (1, 2):
                raise RuntimeError(
                    f"PostgreSQL readiness failed with exit code {ready}"
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError("PostgreSQL did not become ready or stop in time")
            await asyncio.sleep(0.25)

    def _write_postgres_config(self, name, content):
        fd, path = tempfile.mkstemp(prefix=".canalave-", dir=self.socket)
        try:
            with os.fdopen(fd, "w") as config:
                os.fchown(
                    config.fileno(),
                    self.postgres_owner.pw_uid,
                    self.postgres_owner.pw_gid,
                )
                config.write(content)
            os.replace(path, self.socket / name)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    async def _command(self, *args, check=True):
        identity = {}
        if self.postgres_owner:
            identity = {
                "user": self.postgres_owner.pw_uid,
                "group": self.postgres_owner.pw_gid,
                "extra_groups": os.getgrouplist(
                    self.postgres_owner.pw_name, self.postgres_owner.pw_gid
                ),
            }
        process = await asyncio.create_subprocess_exec(
            *args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **identity
        )
        code = await process.wait()
        if check and code:
            raise RuntimeError(f"{args[0]} failed with exit code {code}")
        return code

    @property
    def operations(self):
        operations = {
            "prepare_upload": self.prepare_upload,
            "submit": self.submit,
            "search": self.search,
            "job_status": self.job_status,
            "review_queue": self.review_queue,
            "classify": self.classify,
            "item_tags": self.item_tags,
            "resolve_tag": self.resolve_tag,
            "review_item": self.review_item,
            "review_accept": self.review_accept,
            "review_finish": self.review_finish,
            "review_add_tag": self.review_add_tag,
            "resolve_tag_conflict": self.store.resolve_tag_conflict,
            "review_remove_tag": self.review_remove_tag,
            "review_accept_tag": self.review_accept_tag,
            "review_confirm_all": self.store.review_confirm_all,
            "review_trash": self.store.review_trash,
            "pending_images": self.store.pending_images,
            "pending_trash": self.store.pending_trash,
            "trash_list": self.store.trash_list,
            "trash_restore": self.store.trash_restore,
            "trash_empty": self.store.trash_empty,
            "trash_queue_purge": self.store.trash_queue_purge,
            "trash_purge_status": self.store.trash_purge_status,
            "review_classify": self.review_classify,
            "ingest_state": self.ingest_state,
            "ingest_status": self.ingest_status,
            "ingest_retry": self.ingest_retry,
            "inbox_pending": self.inbox.pending,
            "inbox_approve": self.inbox.approve,
            "mobile_status": self.inbox.mobile_status,
            "mobile_queue": self.inbox.mobile_queue,
            "ingest_gpu_enable": self.ingest_gpu_enable,
            "ingest_cpu_enable": self.ingest_cpu_enable,
            "prepare_gpu_workload": self.prepare_gpu_workload,
            "ingest_recover": self.ingest_recover,
            "ingest_recovery_status": self.ingest_recovery_status,
            "face_review_item": self.face_review_item,
            "face_assign": self.face_assign,
            "face_add": self.face_add,
            "face_gallery": self.faces.gallery,
            "face_groups": self.faces.groups,
            "face_merge": self.faces.merge_people,
            "face_rename": self.faces.rename_person,
            "face_remove": self.faces.remove,
            "similar": self.similar,
            "portal_list": self.portal_list,
            "portal_item": self.portal_item,
            "portal_blob": self.portal_blob,
            "portal_collections": self.store.portal_collections,
            "portal_tags": self.store.portal_tags,
            "portal_contributors": self.store.portal_contributors,
            "portal_collection_create": self.store.portal_collection_create,
            "portal_collection_dissolve": self.store.portal_collection_dissolve,
            "portal_collection_change": self.store.portal_collection_change,
            "deletion_list": self.store.deletion_list,
            "deletion_decide": self.store.deletion_decide,
            "series_create": self.store.series.create,
            "series_add": self.store.series.add,
            "series_get": self.store.series.get,
            "series_list": self.store.series.list_open,
            "series_complete": self.store.series.set_complete,
            "series_reorder": self.store.series.reorder,
            "series_remove": self.store.series.remove,
            "series_dissolve": self.store.series.dissolve,
            "portal_text_read": self.store.portal_text_read,
            "portal_text_update": self.store.portal_text_update,
        }
        if self.remote_worker.enabled:
            operations.update(
                worker_claim=self.remote_worker.claim,
                worker_heartbeat=self.remote_worker.heartbeat,
                worker_heartbeat_many=self.remote_worker.heartbeat_many,
                worker_image=self.remote_worker.image,
                worker_guidance=self.remote_worker.guidance,
                worker_complete=self.remote_worker.complete,
                worker_release=self.remote_worker.release,
                worker_release_many=self.remote_worker.release_many,
            )
        return operations

    async def prepare_upload(self):
        token = uuid.uuid4().hex
        path = self.root / "staging" / token
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        sync_directory(path.parent)
        return {"token": token, "path": str(path)}

    async def submit(
        self,
        kind,
        value,
        item_name,
        nsfw,
        provenance,
        contributor="Serena",
        source_kind="discord",
    ):
        return await self.store.submit(
            kind, value, item_name, nsfw, provenance, contributor, source_kind
        )

    async def search(self, query, include_nsfw=False):
        return await self.store.search(query, include_nsfw)

    async def job_status(self, job_id):
        return await self.store.job_status(job_id)

    async def review_queue(self, include_nsfw=False):
        return await self.store.review_queue(include_nsfw)

    async def classify(self, item_id, nsfw):
        return await self.store.classify(item_id, nsfw)

    async def item_tags(self, item_id, include_nsfw=False):
        return await self.store.item_tags(item_id, include_nsfw)

    async def resolve_tag(self, review_id, accept):
        return await self.store.resolve_tag(review_id, accept)

    async def review_item(self, item_id=None, excluded=(), include_nsfw=False):
        return await self.store.review_item(item_id, excluded, include_nsfw)

    async def review_accept(self, item_id, review_id, include_nsfw=False):
        return await self.store.review_accept(item_id, review_id, include_nsfw)

    async def review_finish(self, item_id, review_ids, include_nsfw=False):
        return await self.store.review_finish(item_id, review_ids, include_nsfw)

    async def review_add_tag(self, item_id, tag_name, include_nsfw=False):
        return await self.store.review_add_tag(item_id, tag_name, include_nsfw)

    async def review_remove_tag(self, item_id, tag_name, include_nsfw=False):
        return await self.store.review_remove_tag(item_id, tag_name, include_nsfw)

    async def review_accept_tag(self, item_id, tag_name, include_nsfw=False):
        return await self.store.review_accept_tag(item_id, tag_name, include_nsfw)

    async def review_classify(self, item_id, nsfw, include_nsfw=False):
        return await self.store.review_classify(item_id, nsfw, include_nsfw)

    async def ingest_state(self, state):
        return await self.inbox.set_state(state)

    async def ingest_status(self):
        task = self.ingest_status_task
        if task is None:
            task = self.ingest_status_task = asyncio.create_task(self._ingest_status())
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self.ingest_status_task is task:
                self.ingest_status_task = None

    async def _ingest_status(self):
        local_only = set(self.remote_worker.local_only)
        local_batch = set(self.local_batch)
        result = await self.inbox.status(local_only, local_batch)
        result["gpu_enabled"] = bool(self.runtime.gpu)
        async with await self.store.connect() as conn:
            cursor = await conn.execute(
                """SELECT avg(m.processing_seconds) FILTER (WHERE m.completed_at >= %s) AS uptime,
                          avg(m.processing_seconds) FILTER (WHERE i.trashed_at IS NULL) AS historical
                   FROM analysis_metrics m JOIN items i ON i.id=m.item_id
                   WHERE NOT m.remote""",
                (self.started_at,),
            )
            local_timing = await cursor.fetchone()
            result["average_ingest_uptime_seconds"] = local_timing["uptime"]
            async with self.remote_worker.lock:
                cursor = await conn.execute(
                    """SELECT a.remote_lease FROM analysis_jobs a
                       JOIN items i ON i.id=a.item_id
                       WHERE a.status='queued' AND a.next_attempt_at <= now()
                         AND a.remote_lease IS NOT NULL AND a.remote_lease_until > now()
                         AND i.kind IN ('text','file') AND i.archived_at IS NOT NULL
                         AND i.trashed_at IS NULL"""
                )
                leases = [row["remote_lease"] for row in await cursor.fetchall()]
                jobs = {
                    lease: job["client"]
                    for lease, job in self.remote_worker.jobs.items()
                }
                result["remote_worker_statistics"] = self.remote_worker.status()
                result["connected_workers"] = len(
                    result["remote_worker_statistics"]["workers"]
                )
        now = time.monotonic()
        task = self.disk_usage_task
        if task is not None and task.done():
            try:
                self.disk_usage_bytes = task.result()
            except OSError:
                logger.exception("Could not calculate Canalave disk usage")
                self.disk_usage_bytes = None
            self.disk_usage_checked = now
            self.disk_usage_task = None
        if self.disk_usage_task is None and (
            not self.disk_usage_checked or now - self.disk_usage_checked >= 60
        ):
            self.disk_usage_task = asyncio.create_task(
                asyncio.to_thread(disk_usage, self.root)
            )
        result["disk_usage_bytes"] = self.disk_usage_bytes
        result["active_seconds"] = self.work_seconds + (
            now - self.work_started if self.work_started is not None else 0
        )
        queued = result["queued_analysis"]
        remote = result["remote_worker_statistics"]["workers"]
        counts = {worker["id"]: 0 for worker in remote}
        unknown_leases = False
        for lease in leases:
            client = str(jobs.get(lease))
            if client not in counts:
                unknown_leases = True
            else:
                counts[client] += 1
        local_average = local_timing["uptime"] or local_timing["historical"]
        workers = [(local_average, 0)] + [
            (worker["average_seconds"], counts[worker["id"]]) for worker in remote
        ]
        timed = all(
            speed is not None and math.isfinite(speed) and speed > 0
            for speed, _ in workers
        )
        result["analysis_eta_seconds"] = None
        if queued == 0:
            result["analysis_eta_seconds"] = 0
        elif (
            result["state"] == "running"
            and self.ingest_permit.is_set()
            and timed
            and not unknown_leases
        ):
            estimate = parallel_analysis_eta(
                queued,
                result["local_only_analysis"],
                result["local_reserved_analysis"],
                result["reserved_local_only_analysis"],
                workers,
            )
            if result["delayed_analysis"]:
                delayed = parallel_analysis_eta(
                    result["delayed_analysis"],
                    result["delayed_local_only_analysis"],
                    0,
                    0,
                    [(speed, 0) for speed, _ in workers],
                )
                estimate = max(
                    estimate,
                    result["analysis_retry_wait_seconds"] + delayed,
                )
            result["analysis_eta_seconds"] = estimate
        result["analysis_eta_reason"] = (
            None
            if result["analysis_eta_seconds"] is not None
            else (
                "Ingest is not running"
                if result["state"] != "running"
                else (
                    "Waiting for processing resources"
                    if not self.ingest_permit.is_set()
                    else (
                        "Waiting for an untracked worker lease to expire"
                        if unknown_leases
                        else (
                            "Waiting for timing samples from all connected workers"
                            if remote and local_average
                            else "No timed analysis samples"
                        )
                    )
                )
            )
        )
        return result

    @contextmanager
    def _track_work(self):
        if not self.work_active:
            self.work_started = time.monotonic()
        self.work_active += 1
        try:
            yield
        finally:
            self.work_active -= 1
            if not self.work_active:
                self.work_seconds += time.monotonic() - self.work_started
                self.work_started = None

    async def ingest_retry(self, job_id):
        result = await self.store.retry_web(job_id)
        return result if result["found"] else await self.inbox.retry(job_id)

    async def ingest_gpu_enable(self):
        async with self.gpu_check_lock:
            workload = await self._gpu_workload_state()
            try:
                free = await self._gpu_free_mib()
            except (OSError, ValueError, UnicodeError, TimeoutError):
                free = None
                await self._warn_gpu_memory()
            if free is not None and free < self.gpu_reserve_mib and workload is True:
                return {"enabled": False, "reason": "GPU memory is below the reserve."}
            await self.runtime.close()
            await self.context.patch_config({"canalave.analysis_gpu": True})
            if os.path.lexists(self.gpu_fallback_marker):
                fd = private_file(self.gpu_fallback_marker, None)
                os.close(fd)
                self.gpu_fallback_marker.unlink()
                sync_directory(self.root)
            self.gpu_fallback_pending = False
            self.runtime.gpu = True
            self.runtime.gpu_reserve_mib = (
                0
                if workload is False and time.monotonic() >= self.gpu_reserve_until
                else self.gpu_reserve_mib
            )
            self.tagger.first.gpu = True
            self.tagger.second.gpu = True
            return {"enabled": True}

    async def prepare_gpu_workload(self):
        async with self.gpu_check_lock:
            self.gpu_reserve_until = time.monotonic() + 60
            self._set_analysis_threads(self.analysis_threads)
            if self.runtime.gpu:
                await self.runtime.close()
            self.runtime.gpu_reserve_mib = self.gpu_reserve_mib
            return {"prepared": True}

    async def ingest_cpu_enable(self):
        async with self.gpu_check_lock:
            await self.context.patch_config({"canalave.analysis_gpu": False})
            changed = self.runtime.gpu
            self.runtime.gpu = False
            self.tagger.first.gpu = False
            self.tagger.second.gpu = False
            if changed:
                await self.runtime.close()
            return {"enabled": True}

    async def ingest_recover(self, server_cleared):
        if server_cleared is not True:
            raise ValueError("Confirm that the previous archive model server stopped.")
        if not self.ingest_recovery_required:
            return {"recovered": False}
        self.ingest_recovery_required = False
        self.llm_paused = False
        self.llm_resume_pending = True
        return {"recovered": True}

    async def ingest_recovery_status(self):
        return {
            "required": self.ingest_recovery_required,
            "recovery_id": self.ingest_recovery_id,
        }

    async def face_review_item(
        self, excluded=(), include_nsfw=False, include_assigned=False
    ):
        return await self.faces.review_item(excluded, include_nsfw, include_assigned)

    async def face_assign(
        self, face_id, name=None, include_nsfw=False, *, person_name=None
    ):
        if person_name is not None:
            name = person_name
        return await self.faces.assign(face_id, name, include_nsfw)

    async def face_add(self, item_id, box, include_nsfw=False):
        return await self.faces.add(item_id, box, include_nsfw)

    async def similar(self, item_id, include_nsfw=False, nsfw_only=False):
        return await self.store.similar(item_id, include_nsfw, nsfw_only)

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
        return await self.store.portal_list(
            query,
            offset,
            include_nsfw,
            tag,
            exclude_item,
            nsfw_only,
            collection_id,
            contributors,
            item_kind,
            date_from,
            date_to,
            include_tags,
            exclude_tags,
            chronological,
            timeline,
            deletion_suggested,
        )

    async def portal_item(self, item_id, include_nsfw=False, nsfw_only=False):
        return await self.store.portal_item(item_id, include_nsfw, nsfw_only)

    async def portal_blob(self, item_id, include_nsfw=False, trash=False):
        return await self.store.portal_blob(item_id, include_nsfw, trash)

    async def run(self):
        await asyncio.gather(
            self._coordination_loop(),
            self._gpu_guard_loop(),
            self._ingest_loop(),
            self._analysis_loop(),
            self._inbox_loop(),
            self._date_loop(),
            self._trash_purge_loop(),
        )

    async def _trash_purge_loop(self):
        while self.ns.run:
            try:
                if not await self.store.trash_purge_next():
                    await asyncio.sleep(2)
            except Exception:
                logger.exception("Canalave trash deletion failed; will retry")
                await asyncio.sleep(5)

    async def _has_ingest_work(self):
        if await self.inbox.state() != "running":
            return False
        async with await self.store.connect() as conn:
            cur = await conn.execute("""SELECT EXISTS (
                     SELECT 1 FROM ingest_jobs j JOIN items i ON i.id=j.item_id
                       WHERE j.status='queued' AND i.trashed_at IS NULL
                     UNION ALL SELECT 1 FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                       WHERE a.status='queued' AND i.trashed_at IS NULL
                     UNION ALL SELECT 1 FROM deletion_checks d JOIN items i ON i.id=d.item_id
                       WHERE d.status='queued' AND d.next_attempt_at<=now() AND i.trashed_at IS NULL
                       AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                       AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                     UNION ALL SELECT 1 FROM inbox_jobs
                       WHERE status='processing' OR (status='queued' AND approved)
                   ) AS pending""")
            if (await cur.fetchone())["pending"]:
                return True
        return any(
            p.is_file()
            and (
                p.name.lower().endswith((".tgz", ".tar.gz"))
                or p.suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES
            )
            for p in self.inbox.inbox.iterdir()
        )

    async def _has_analysis_work(self):
        async with await self.store.connect() as conn:
            cur = await conn.execute("""SELECT EXISTS (
                     SELECT 1 FROM analysis_jobs a JOIN items i ON i.id=a.item_id
                     WHERE a.status='queued' AND a.next_attempt_at <= now()
                       AND (a.remote_lease_until IS NULL OR a.remote_lease_until <= clock_timestamp())
                       AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL
                       AND i.kind IN ('text','file')
                   ) AS pending""")
            return (await cur.fetchone())["pending"]

    async def _has_deletion_work(self):
        async with await self.store.connect() as conn:
            cur = await conn.execute("""SELECT EXISTS (
                     SELECT 1 FROM deletion_checks d JOIN items i ON i.id=d.item_id
                     WHERE d.status='queued' AND d.next_attempt_at<=now()
                       AND i.archived_at IS NOT NULL AND i.trashed_at IS NULL
                       AND NOT EXISTS (SELECT 1 FROM series_members sm WHERE sm.item_id=i.id)
                       AND NOT EXISTS (SELECT 1 FROM series s WHERE s.item_id=i.id)
                   ) AS pending""")
            return (await cur.fetchone())["pending"]

    async def _coordinate_ingest(self):
        if not self.coordinate_llm:
            return
        work = await self._has_ingest_work()
        if not self.ingest_recovery_checked:
            try:
                status = await self.context.request(
                    "LLMDaemon", "ingest_pause_status", timeout=5
                )
                if type(status.get("paused")) is not bool:
                    raise ValueError("Invalid chat model pause status")
            except (IPCError, TimeoutError, ValueError, AttributeError):
                if work and not self.coordination_warning:
                    await self.context.notify(
                        "Canalave is waiting: the chat model cannot be checked.",
                        alert=True,
                    )
                    self.coordination_warning = True
                return
            self.ingest_recovery_checked = True
            if status["paused"]:
                self.ingest_recovery_required = True
                self.ingest_recovery_id = uuid.uuid4().hex
                await self.context.notify(
                    {"kind": NOTICE_KIND, "recovery_id": self.ingest_recovery_id},
                    alert=True,
                )
        if self.ingest_recovery_required:
            return
        if work and not self.llm_paused:
            try:
                result = await self.context.request(
                    "LLMDaemon", "pause_for_ingest", timeout=120
                )
                if result != {"paused": True}:
                    raise ValueError("Chat model pause was not confirmed")
            except (IPCError, TimeoutError, ValueError):
                self.llm_resume_pending = True
                if not self.coordination_warning:
                    await self.context.notify(
                        "Canalave is waiting: the chat model could not be disabled.",
                        alert=True,
                    )
                    self.coordination_warning = True
                return
            self.llm_paused = True
            self.llm_resume_pending = False
            self.coordination_warning = False
            self.ingest_permit.set()
        elif (
            not work
            and (self.llm_paused or self.llm_resume_pending)
            and not self.ingest_active
        ):
            self.ingest_permit.clear()
            await self.runtime.close()
            self.llm_paused = False
            self.llm_resume_pending = True
            try:
                result = await self.context.request(
                    "LLMDaemon", "resume_after_ingest", timeout=10
                )
                if result != {"paused": False}:
                    raise ValueError("Chat model resume was not confirmed")
            except (IPCError, TimeoutError, ValueError):
                if not self.coordination_warning:
                    await self.context.notify(
                        "Canalave finished, but the chat model could not be resumed.",
                        alert=True,
                    )
                    self.coordination_warning = True
                return
            self.llm_resume_pending = False
            self.coordination_warning = False

    async def _coordination_loop(self):
        while self.ns.run:
            try:
                await self._coordinate_ingest()
            except Exception:
                logger.exception("Canalave ingest coordination failed")
            await asyncio.sleep(1)

    async def _gpu_free_mib(self):
        process = await asyncio.create_subprocess_exec(
            "nvidia-smi",
            "--query-gpu=memory.free",
            "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        values = output.decode("ascii").splitlines()
        if process.returncode or len(values) != 1:
            raise ValueError("GPU memory query failed")
        return int(values[0].strip())

    async def _gpu_workload_state(self):
        endpoints = getattr(self.context, "_endpoints", {})
        uns = getattr(self.context, "uns", None)
        if "CVDaemon" not in endpoints:
            cv_active = False
        elif not getattr(uns, "cv_resource_managed", False):
            cv_active = None
        else:
            state = getattr(uns, "cv_resource_state", "unknown")
            cv_active = (
                False
                if state == "paused"
                else True if state in ("running", "starting", "stopping") else None
            )
        if "OBSDaemon" not in endpoints:
            obs_active = None
        else:
            try:
                status = await self.context.request(
                    "OBSDaemon", "process_state", timeout=5
                )
                obs_active = (
                    not status["closed"] if type(status.get("closed")) is bool else None
                )
            except (
                IPCError,
                TimeoutError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                obs_active = None
        if cv_active is True or obs_active is True:
            self.gpu_workload_warning = False
            return True
        if cv_active is False and obs_active is False:
            self.gpu_workload_warning = False
            return False
        if not getattr(self, "gpu_workload_warning", False):
            self.gpu_workload_warning = True
            try:
                await self.context.notify(
                    "Canalave cannot confirm OBS or CV state; normal resource "
                    "limits remain enabled.",
                    alert=True,
                )
            except Exception:
                logger.exception("Could not send Canalave workload warning")
        return None

    async def _warn_gpu_memory(self):
        if not getattr(self, "gpu_memory_warning", False):
            self.gpu_memory_warning = True
            try:
                await self.context.notify(
                    "Canalave cannot check GPU memory; GPU analysis will continue.",
                    alert=True,
                )
            except Exception:
                logger.exception("Could not send Canalave GPU memory warning")

    async def _notify_gpu_oom(self):
        now = time.monotonic()
        previous = getattr(self, "gpu_oom_last_warning", None)
        if previous is not None and now - previous < 600:
            return
        self.gpu_oom_last_warning = now
        try:
            await self.context.notify(
                "Canalave GPU analysis ran out of memory. The item will retry; "
                "GPU mode remains enabled.",
                alert=True,
            )
        except Exception:
            logger.exception("Could not send Canalave GPU memory warning")

    def _set_analysis_threads(self, threads):
        self.vision.threads = threads
        if isinstance(self.tagger, EnsembleTagger):
            self.tagger.first.threads = threads
            self.tagger.second.threads = threads
        else:
            self.tagger.threads = threads

    async def _check_gpu_memory(self):
        async with self.gpu_check_lock:
            if self.gpu_fallback_pending:
                await self._persist_cpu_fallback()
            if not self.analysis_active:
                return
            workload = await self._gpu_workload_state()
            idle = workload is False and time.monotonic() >= self.gpu_reserve_until
            self._set_analysis_threads(
                self.analysis_idle_threads if idle else self.analysis_threads
            )
            if not self.runtime.gpu:
                return
            reserve = 0 if idle else self.gpu_reserve_mib
            if self.runtime.gpu_reserve_mib != reserve:
                await self.runtime.close()
                self.runtime.gpu_reserve_mib = reserve
            try:
                available = await self._gpu_free_mib()
            except (OSError, ValueError, UnicodeError, TimeoutError):
                await self._warn_gpu_memory()
                return
            self.gpu_memory_warning = False
            if workload is not True or available >= self.gpu_reserve_mib:
                return
            self.runtime.gpu = False
            self.tagger.first.gpu = False
            self.tagger.second.gpu = False
            self.gpu_fallback_pending = True
            try:
                fd = private_file(self.gpu_fallback_marker, None)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                sync_directory(self.root)
            except (OSError, RuntimeError):
                logger.warning("Could not save Canalave CPU fallback marker; retrying.")
            await self.runtime.close()
            await self._persist_cpu_fallback()
            await self.context.notify(
                f"Canalave switched to CPU: GPU memory is below the {self.gpu_reserve_mib} MiB reserve "
                "while OBS or CV is active. Re-enable GPU manually after resolving it.",
                alert=True,
            )

    async def _persist_cpu_fallback(self):
        try:
            result = await self.context.patch_config({"canalave.analysis_gpu": False})
            if not isinstance(result, dict) or result.get("applied") is not True:
                raise ValueError("CPU fallback was not acknowledged")
            if self.gpu_fallback_pending:
                fd = private_file(self.gpu_fallback_marker, None)
                os.close(fd)
                self.gpu_fallback_pending = False
            self._gpu_fallback_retry_since = None
            self._gpu_fallback_retry_warned = False
            self._gpu_fallback_alert_sent = False
            self._gpu_fallback_notice_warned = False
            return
        except Exception as exc:
            transient = isinstance(exc, (DaemonUnavailable, TimeoutError)) or (
                isinstance(exc, DaemonOperationError) and exc.code == "unavailable"
            )
            if transient:
                now = time.monotonic()
                started = getattr(self, "_gpu_fallback_retry_since", None)
                if started is None:
                    self._gpu_fallback_retry_since = now
                    return
                if now - started < 30:
                    return
                if not getattr(self, "_gpu_fallback_retry_warned", False):
                    logger.warning(
                        "Canalave CPU fallback is still waiting for the bot."
                    )
                    self._gpu_fallback_retry_warned = True
            elif not getattr(self, "_gpu_fallback_retry_warned", False):
                logger.warning(
                    "Could not save Canalave CPU fallback (%s); retrying.",
                    type(exc).__name__,
                )
                self._gpu_fallback_retry_warned = True
        if not getattr(self, "_gpu_fallback_alert_sent", False):
            try:
                result = await self.context.request(
                    "Bot",
                    "notify",
                    timeout=2,
                    source=type(self).__name__,
                    text="Canalave could not save its CPU fallback; it will retry.",
                    alert=True,
                )
                self._gpu_fallback_alert_sent = (
                    isinstance(result, dict) and result.get("accepted") is True
                )
            except (IPCError, TimeoutError):
                pass
            except Exception:
                if not getattr(self, "_gpu_fallback_notice_warned", False):
                    logger.warning("Could not queue Canalave CPU fallback alert.")
                    self._gpu_fallback_notice_warned = True

    async def _gpu_guard_loop(self):
        while self.ns.run:
            try:
                self.remote_worker.expire()
                await self._check_gpu_memory()
            except Exception:
                logger.exception("Canalave GPU memory guard failed")
            await asyncio.sleep(1)

    async def _date_loop(self):
        offset = 0
        sidecar_cursor = None
        sidecars_restored = False
        while self.ns.run:
            try:
                indexed = False
                matched = False
                if not sidecars_restored:
                    sidecar_cursor, sidecars_restored = (
                        await self.inbox.restore_missing_sidecars(sidecar_cursor)
                    )
                if await self.inbox.state() == "running":
                    indexed = await self.store.deduplicate_next()
                    indexed = await self.store.backfill_capture_date(offset) or indexed
                    matched = await self.faces.reconcile_batch()
                    if not indexed:
                        offset = 0
            except Exception:
                logger.exception("Canalave capture date indexing failed")
                offset += 1
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(
                    1 if indexed or matched or not sidecars_restored else 60
                )

    async def _ingest_loop(self):
        reported_conflicts = 0
        while self.ns.run:
            try:
                conflicts = getattr(self.store, "web_migration_conflicts", 0)
                if conflicts > reported_conflicts:
                    try:
                        await self.context.notify(
                            "Canalave retained imported link items with conflicting "
                            "annotations. Review the log before removing them.",
                            alert=True,
                        )
                    except Exception:
                        logger.exception(
                            "Could not send Canalave link migration warning"
                        )
                    reported_conflicts = conflicts
                if (
                    self.ingest_permit.is_set()
                    and await self.inbox.state() == "running"
                    and self.ingest_permit.is_set()
                ):
                    self.ingest_active += 1
                    try:
                        with ExitStack() as work:
                            await self.store.process_next(
                                on_start=lambda: work.enter_context(self._track_work())
                            )
                    finally:
                        self.ingest_active -= 1
            except Exception:
                logger.exception("Canalave queue worker failed")
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(1)

    async def _analysis_loop(self):
        while self.ns.run:
            try:
                if (
                    not self.ingest_permit.is_set()
                    or await self.inbox.state() != "running"
                ):
                    await asyncio.sleep(1)
                    continue
                analysis = await self._has_analysis_work()
                deletion = await self._has_deletion_work()
                if not analysis and not deletion:
                    await asyncio.sleep(1)
                    continue
                if not self.ingest_permit.is_set():
                    continue
                self.ingest_active += 1
                self.analysis_active = True
                try:
                    with self._track_work():
                        await self._check_gpu_memory()
                        if deletion and (not analysis or self.prefer_deletion):
                            try:
                                for _ in range(self.analysis_batch_size):
                                    if (
                                        not self.ns.run
                                        or not self.ingest_permit.is_set()
                                        or await self.inbox.state() != "running"
                                    ):
                                        break
                                    if not await self.store.deletion_check_next(
                                        getattr(self.tagger, "first", self.tagger)
                                    ):
                                        break
                            finally:
                                await self.runtime.close()
                            self.prefer_deletion = False
                            notify = False
                        elif isinstance(self.tagger, EnsembleTagger):
                            try:
                                notify = await self._analyze_batch()
                            finally:
                                await self.runtime.close()
                            self.prefer_deletion = True
                        else:
                            notify = await self.store.analyze_next(
                                self.tagger, self.vision, self.faces
                            )
                            self.prefer_deletion = True
                finally:
                    self.analysis_active = False
                    self.ingest_active -= 1
                if notify:
                    await self.context.notify(
                        "Canalave has suggestions awaiting review. Use /library review.",
                        alert=True,
                    )
            except Exception:
                logger.exception("Canalave analysis worker failed")
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(1)

    async def _analyze_batch(self):
        items = await self.store.analysis_batch_items(limit=self.analysis_batch_size)
        notify = False
        self.local_batch = set(items)
        try:
            for stage in ("first", "second", "refine_first", "refine_second", "finish"):
                for item_id in items:
                    if (
                        not self.ns.run
                        or not self.ingest_permit.is_set()
                        or await self.inbox.state() != "running"
                        or not self.ingest_permit.is_set()
                    ):
                        return notify
                    if stage == "finish":
                        notify |= await self.store.analyze_next(
                            self.tagger, self.vision, self.faces, item_id=item_id
                        )
                    else:
                        await self.store.prepare_analysis_pass(
                            item_id, self.tagger, self.vision, stage
                        )
        finally:
            self.local_batch.clear()
        return notify

    async def _inbox_loop(self):
        last_cleanup = 0.0
        while self.ns.run:
            try:
                running = await self.inbox.state() == "running"
                await self.inbox.scan(cleanup=running)
                if running:
                    if self.ingest_permit.is_set():
                        self.ingest_active += 1
                        try:
                            with ExitStack() as work:
                                await self.inbox.process_next(
                                    lambda: self.ns.run,
                                    on_start=lambda: work.enter_context(
                                        self._track_work()
                                    ),
                                )
                        finally:
                            self.ingest_active -= 1
                    now = asyncio.get_running_loop().time()
                    if now - last_cleanup >= 3600:
                        await self.inbox.expire_sources()
                        last_cleanup = now
            except Exception:
                logger.exception("Canalave inbox worker failed")
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(1)

    async def shutdown(self):
        try:
            if self.ingest_status_task is not None:
                self.ingest_status_task.cancel()
                await asyncio.gather(self.ingest_status_task, return_exceptions=True)
            await self.remote_worker.close()
            await self.runtime.close()
            if (
                self.coordinate_llm
                and self.ingest_recovery_checked
                and not self.ingest_recovery_required
                and (self.llm_paused or self.llm_resume_pending)
            ):
                try:
                    if await self.inbox.state() == "paused":
                        result = await self.context.request(
                            "LLMDaemon", "resume_after_ingest", timeout=10
                        )
                        if result != {"paused": False}:
                            raise ValueError("Chat model resume was not confirmed")
                except (IPCError, TimeoutError, ValueError, psycopg.Error):
                    logger.warning(
                        "Could not release chat model pause during shutdown; "
                        "recovery may be required."
                    )
            await self._command(
                "pg_ctl", "-D", str(self.data), "-m", "fast", "-t", "120", "-w", "stop"
            )
        finally:
            self._lock.close()

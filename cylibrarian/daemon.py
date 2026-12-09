"""Canalave's local database and ingestion worker."""

import asyncio
import logging
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path

from cynthia.daemons.service import ServiceDaemon

from .faces import Faces
from .inbox import Inbox
from .store import Store, sync_directory
from .tagger import EnsembleTagger, LocalRuntime, Tagger
from .vision import VisualAnalyzer

logger = logging.getLogger(__name__)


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


class LibrarianDaemon(ServiceDaemon):
    """Own a dedicated local PostgreSQL cluster and the archive queue."""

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
        for program in ("initdb", "pg_ctl"):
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
            gpu = self.context.config.get("canalave.analysis_gpu", False)
            if type(gpu) is not bool:
                raise ValueError("canalave.analysis_gpu must be a boolean")
            self.runtime = LocalRuntime(self.root / "ollama-models", gpu=gpu)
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
            await self.store.initialize()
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
        return {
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
            "review_remove_tag": self.review_remove_tag,
            "review_accept_tag": self.review_accept_tag,
            "review_classify": self.review_classify,
            "ingest_state": self.ingest_state,
            "ingest_status": self.ingest_status,
            "ingest_retry": self.ingest_retry,
            "face_review_item": self.face_review_item,
            "face_assign": self.face_assign,
            "face_add": self.face_add,
            "similar": self.similar,
            "portal_list": self.portal_list,
            "portal_item": self.portal_item,
            "portal_blob": self.portal_blob,
            "portal_collections": self.store.portal_collections,
            "portal_tags": self.store.portal_tags,
            "portal_collection_create": self.store.portal_collection_create,
            "portal_collection_change": self.store.portal_collection_change,
        }

    async def prepare_upload(self):
        token = uuid.uuid4().hex
        path = self.root / "staging" / token
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        sync_directory(path.parent)
        return {"token": token, "path": str(path)}

    async def submit(self, kind, value, item_name, nsfw, provenance):
        return await self.store.submit(kind, value, item_name, nsfw, provenance)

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
        return await self.inbox.status()

    async def ingest_retry(self, job_id):
        result = await self.store.retry_web(job_id)
        return result if result["found"] else await self.inbox.retry(job_id)

    async def face_review_item(
        self, excluded=(), include_nsfw=False, include_assigned=False
    ):
        return await self.faces.review_item(excluded, include_nsfw, include_assigned)

    async def face_assign(self, face_id, name, include_nsfw=False):
        return await self.faces.assign(face_id, name, include_nsfw)

    async def face_add(self, item_id, box, include_nsfw=False):
        return await self.faces.add(item_id, box, include_nsfw)

    async def similar(self, item_id, include_nsfw=False):
        return await self.store.similar(item_id, include_nsfw)

    async def portal_list(
        self,
        query="",
        offset=0,
        include_nsfw=False,
        tag="",
        exclude_item=None,
        nsfw_only=False,
        collection_id=None,
    ):
        return await self.store.portal_list(
            query, offset, include_nsfw, tag, exclude_item, nsfw_only, collection_id
        )

    async def portal_item(self, item_id, include_nsfw=False, nsfw_only=False):
        return await self.store.portal_item(item_id, include_nsfw, nsfw_only)

    async def portal_blob(self, item_id, include_nsfw=False):
        return await self.store.portal_blob(item_id, include_nsfw)

    async def run(self):
        await asyncio.gather(
            self._ingest_loop(),
            self._analysis_loop(),
            self._inbox_loop(),
            self._date_loop(),
        )

    async def _date_loop(self):
        offset = 0
        while self.ns.run:
            try:
                indexed = False
                if await self.inbox.state() == "running":
                    indexed = await self.store.backfill_capture_date(offset)
                    if not indexed:
                        offset = 0
            except Exception:
                logger.exception("Canalave capture date indexing failed")
                offset += 1
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(1 if indexed else 60)

    async def _ingest_loop(self):
        while self.ns.run:
            try:
                if await self.inbox.state() == "running":
                    await self.store.process_next()
            except Exception:
                logger.exception("Canalave queue worker failed")
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(1)

    async def _analysis_loop(self):
        while self.ns.run:
            try:
                if await self.inbox.state() != "running":
                    await asyncio.sleep(1)
                    continue
                notify = await self.store.analyze_next(
                    self.tagger, self.vision, self.faces
                )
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

    async def _inbox_loop(self):
        last_cleanup = 0.0
        while self.ns.run:
            try:
                if await self.inbox.state() == "running":
                    await self.inbox.scan()
                    await self.inbox.process_next(lambda: self.ns.run)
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
            await self.runtime.close()
            await self._command(
                "pg_ctl", "-D", str(self.data), "-m", "fast", "-w", "stop"
            )
        finally:
            self._lock.close()

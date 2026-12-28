import asyncio
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psycopg
import pytest
from cynthia.utils.config import Config
from cynthia.utils.ipc import DaemonOperationError, DaemonUnavailable
from discord import Embed, app_commands
from host_support import cynthia_host, cynthia_ipc

from cylibrarian.cog import LibrarianCog
from cylibrarian.daemon import LibrarianDaemon, disk_usage
from cylibrarian.recovery_notice import (
    NOTICE_DESCRIPTION,
    NOTICE_FOOTER,
    NOTICE_KIND,
    NOTICE_TITLE,
)


@pytest.fixture
def daemon(tmp_path):
    if not all(shutil.which(name) for name in ("initdb", "pg_ctl", "postgres")):
        pytest.skip("PostgreSQL server binaries are not installed")
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.context = SimpleNamespace(
        config=Config({"canalave": {"path": str(tmp_path)}})
    )
    return daemon


def interaction(request):
    return SimpleNamespace(
        id=42,
        channel_id=2,
        guild_id=3,
        client=SimpleNamespace(owner="1", dman=SimpleNamespace(request=request)),
        user=SimpleNamespace(id=1),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def test_staged_file_jobs_prioritize_smaller_uploads(daemon):
    async def run():
        await daemon.initialize()
        try:
            large = await daemon.prepare_upload()
            Path(large["path"]).write_bytes(b"x" * 100)
            large_job = await daemon.submit(
                "file", large["token"], "large.jpg", False, {}
            )
            small = await daemon.prepare_upload()
            Path(small["path"]).write_bytes(b"x")
            small_job = await daemon.submit(
                "file", small["token"], "small.jpg", False, {}
            )
            await daemon.store.process_next()
            assert (await daemon.job_status(small_job["job_id"]))[
                "status"
            ] == "complete"
            assert (await daemon.job_status(large_job["job_id"]))["status"] == "queued"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_real_database_queue_search_and_restart(daemon):
    async def run():
        await daemon.initialize()
        try:
            safe = await daemon.submit("text", "a bright library", "safe", False, {})
            adult = await daemon.submit("text", "a bright secret", "adult", True, {})
            url = await daemon.submit(
                "url", "https://example.com/story", "story", False, {}
            )
            stage = await daemon.prepare_upload()
            Path(stage["path"]).write_bytes(b"original file")
            uploaded = await daemon.submit(
                "file", stage["token"], "photo.jpg", False, {}
            )
            bad_stage = await daemon.prepare_upload()
            failed = await daemon.submit(
                "file", bad_stage["token"], "missing", False, {}
            )
            Path(bad_stage["path"]).unlink()
            await daemon.store.process_next()
            await daemon.store.process_next()
            await daemon.store.process_next()
            await daemon.store.process_next()
            assert (await daemon.job_status(safe["job_id"]))["status"] == "complete"
            assert (await daemon.job_status(uploaded["job_id"]))["status"] == "complete"
            assert (await daemon.job_status(url["job_id"]))[
                "status"
            ] == "waiting_capture"
            assert (await daemon.job_status(failed["job_id"]))["status"] == "failed"
            digest = hashlib.sha256(b"original file").hexdigest()
            assert (
                daemon.root / "blobs" / digest[:2] / digest
            ).read_bytes() == b"original file"
            assert not Path(stage["path"]).exists()
            assert [x["id"] for x in (await daemon.search("bright"))["items"]] == [
                safe["item_id"]
            ]
            assert {
                x["id"] for x in (await daemon.search("bright", True))["items"]
            } == {
                safe["item_id"],
                adult["item_id"],
            }
            pending = await daemon.submit(
                "text", "queued before restart", "pending", False, {}
            )
        finally:
            await daemon.shutdown()
        await daemon.initialize()
        try:
            assert (await daemon.job_status(safe["job_id"]))["status"] == "complete"
            assert len((await daemon.search("bright", True))["items"]) == 2
            assert (await daemon.job_status(pending["job_id"]))["status"] == "queued"
            await daemon.store.process_next()
            assert (await daemon.job_status(pending["job_id"]))["status"] == "complete"
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_worker_and_real_ipc_process_queued_text(daemon, tmp_path):
    from cynthia.utils.ipc import Client, Server

    async def run():
        daemon.ns = SimpleNamespace(run=True)
        await daemon.initialize()
        daemon.tagger = SimpleNamespace(
            analyze=AsyncMock(return_value=("test", {"tags": [], "safety": "safe"}))
        )
        server = Server(str(tmp_path / "ipc.sock"), daemon.operations)
        await server.start()
        worker = asyncio.create_task(daemon.run())
        try:
            client = Client({"LibrarianDaemon": str(tmp_path / "ipc.sock")})
            result = await client.request(
                "LibrarianDaemon",
                "submit",
                kind="text",
                value="distant mountain",
                item_name="note",
                nsfw=False,
                provenance={},
            )
            for _ in range(50):
                status = await client.request(
                    "LibrarianDaemon", "job_status", job_id=result["job_id"]
                )
                if status["status"] == "complete":
                    break
                await asyncio.sleep(0.1)
            assert status["status"] == "complete"
            found = await client.request("LibrarianDaemon", "search", query="mountain")
            assert found["items"][0]["id"] == result["item_id"]
        finally:
            daemon.ns.run = False
            await worker
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_host_waits_for_slow_postgres_shutdown():
    from cynthia.daemons.dman import DMan

    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.ns = SimpleNamespace(run=True, done=False)
        daemon.process = Mock()
        daemon.process.is_alive.side_effect = lambda: not daemon.ns.done
        manager = DMan.__new__(DMan)
        manager._DMan__running_daemons = {"LibrarianDaemon": daemon}
        manager._policies = {}
        manager._forget = Mock()
        completion = None

        async def shutdown(*args, **kwargs):
            nonlocal completion

            async def finish():
                await asyncio.sleep(10.2)
                daemon.ns.done = True

            completion = asyncio.create_task(finish())

        manager.request = shutdown
        try:
            await manager.stop_daemons(daemons=["LibrarianDaemon"])
            assert daemon.ns.done
            daemon.process.terminate.assert_not_called()
        finally:
            if completion is not None:
                completion.cancel()
                await asyncio.gather(completion, return_exceptions=True)

    asyncio.run(run())


def test_unsafe_internal_directory_rejected(daemon, tmp_path):
    socket = tmp_path / "socket"
    socket.mkdir(mode=0o755)
    socket.chmod(0o755)
    with pytest.raises(RuntimeError, match="must be private"):
        asyncio.run(daemon.initialize())


def test_existing_unowned_cluster_is_not_managed(daemon, tmp_path):
    data = tmp_path / "postgres"
    data.mkdir()
    (data / "PG_VERSION").write_text("17")
    with pytest.raises(RuntimeError, match="unmarked"):
        asyncio.run(daemon.initialize())
    assert (data / "PG_VERSION").read_text() == "17"
    daemon._lock.close()


def test_startup_recovers_postgres_shutdown_race(tmp_path, monkeypatch):
    data = tmp_path / "postgres"
    data.mkdir()
    (data / "PG_VERSION").touch()
    (data / ".canalave-owned").touch()
    monkeypatch.setattr("cylibrarian.daemon.os.geteuid", lambda: 1000)
    monkeypatch.setattr(
        "cylibrarian.daemon.private_directory",
        lambda path, *args: path.mkdir(mode=0o700, exist_ok=True),
    )
    monkeypatch.setattr("cylibrarian.daemon.shutil.which", lambda name: name)
    store = SimpleNamespace(
        root=tmp_path,
        initialize=AsyncMock(side_effect=[psycopg.OperationalError("shutdown"), None]),
    )
    monkeypatch.setattr("cylibrarian.daemon.Store", lambda *args: store)
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.context = SimpleNamespace(
        config=Config({"canalave": {"path": str(tmp_path)}})
    )
    statuses = iter([0, 0, 0, 3])
    readiness = iter([1, 1, 2])
    commands = []

    async def command(*args, check=True):
        commands.append(args)
        if args[0] == "pg_isready":
            return next(readiness)
        if args[-1] == "status":
            return next(statuses)
        return 0

    daemon._command = command
    daemon._start_postgres = AsyncMock()
    monkeypatch.setattr("cylibrarian.daemon.asyncio.sleep", AsyncMock())

    async def run():
        await daemon.initialize()
        assert store.initialize.await_count == 2
        daemon._start_postgres.assert_awaited_once()
        await daemon.shutdown()
        assert commands[-1][-1] == "stop"

    asyncio.run(run())


def test_startup_does_not_restart_ready_postgres_on_connection_error(
    tmp_path, monkeypatch
):
    data = tmp_path / "postgres"
    data.mkdir()
    (data / "PG_VERSION").touch()
    (data / ".canalave-owned").touch()
    monkeypatch.setattr("cylibrarian.daemon.os.geteuid", lambda: 1000)
    monkeypatch.setattr(
        "cylibrarian.daemon.private_directory",
        lambda path, *args: path.mkdir(mode=0o700, exist_ok=True),
    )
    monkeypatch.setattr("cylibrarian.daemon.shutil.which", lambda name: name)
    store = SimpleNamespace(
        root=tmp_path,
        initialize=AsyncMock(side_effect=psycopg.OperationalError("authentication")),
    )
    monkeypatch.setattr("cylibrarian.daemon.Store", lambda *args: store)
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.context = SimpleNamespace(
        config=Config({"canalave": {"path": str(tmp_path)}})
    )
    daemon._command = AsyncMock(return_value=0)
    daemon._start_postgres = AsyncMock()

    with pytest.raises(psycopg.OperationalError, match="authentication"):
        asyncio.run(daemon.initialize())
    daemon._start_postgres.assert_not_awaited()
    assert daemon._lock.closed


def test_postgres_recovery_waits_only_for_a_bounded_time(tmp_path, monkeypatch):
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.data = tmp_path / "postgres"
    daemon._command = AsyncMock(return_value=0)
    daemon._postgres_readiness = AsyncMock(return_value=1)
    daemon._start_postgres = AsyncMock()

    async def run():
        clock = iter([0, 16])
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "time", lambda: next(clock))
            with pytest.raises(RuntimeError, match="did not become ready or stop"):
                await daemon._recover_postgres()

    asyncio.run(run())
    daemon._start_postgres.assert_not_awaited()


def test_postgres_recovery_reuses_server_that_becomes_ready(tmp_path):
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.data = tmp_path / "postgres"
    daemon._command = AsyncMock(return_value=0)
    daemon._postgres_readiness = AsyncMock(return_value=0)
    daemon._start_postgres = AsyncMock()

    assert asyncio.run(daemon._recover_postgres()) is False
    daemon._start_postgres.assert_not_awaited()


@pytest.mark.parametrize("account", ["", "root", "canalave-no-such-user"])
def test_root_requires_nonroot_database_account(daemon, monkeypatch, account):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    daemon.context.config = Config(
        {
            "canalave": {
                "path": str(daemon.context.config.get("canalave.path")),
                "postgres_user": account,
            }
        }
    )
    with pytest.raises(ValueError, match="canalave.postgres_user"):
        asyncio.run(daemon.initialize())


def test_root_database_identity_and_runtime_transition(tmp_path):
    account_name = os.environ.get("CANALAVE_TEST_POSTGRES_USER")
    if os.geteuid() != 0 or not account_name:
        pytest.skip(
            "requires root and an isolated unprivileged PostgreSQL test account"
        )
    if not all(shutil.which(name) for name in ("initdb", "pg_ctl", "postgres")):
        pytest.skip("PostgreSQL server binaries are not installed")
    account = pwd.getpwnam(account_name)
    assert account.pw_uid != 0
    tmp_path.parent.chmod(0o711)
    os.chown(tmp_path, account.pw_uid, account.pw_gid)
    command = """
import asyncio, sys
from types import SimpleNamespace
from cynthia.utils.config import Config
from cylibrarian.daemon import LibrarianDaemon

async def run():
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.context = SimpleNamespace(config=Config({"canalave": {"path": sys.argv[1]}}))
    await daemon.initialize()
    try:
        await daemon.submit("text", "transition proof", "proof", False, {})
        await daemon.store.process_next()
        assert (await daemon.search("transition"))["items"]
    finally:
        await daemon.shutdown()
asyncio.run(run())
"""

    def run_unprivileged():
        subprocess.run(
            [sys.executable, "-c", command, str(tmp_path)],
            check=True,
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
        )

    run_unprivileged()
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.context = SimpleNamespace(
        config=Config(
            {"canalave": {"path": str(tmp_path), "postgres_user": account_name}}
        )
    )

    async def run_root():
        for _ in range(2):
            await daemon.initialize()
            try:
                pid = int(
                    (tmp_path / "postgres" / "postmaster.pid")
                    .read_text()
                    .splitlines()[0]
                )
                assert Path(f"/proc/{pid}").stat().st_uid == account.pw_uid
                assert (tmp_path / "socket").stat().st_uid == account.pw_uid
                async with await daemon.store.connect() as conn:
                    row = await (
                        await conn.execute(
                            "SELECT current_user, current_setting('listen_addresses') AS listen"
                        )
                    ).fetchone()
                    assert row["current_user"] == account_name
                    assert row["listen"] == ""
                assert (await daemon.search("transition"))["items"]
            finally:
                await daemon.shutdown()

    asyncio.run(run_root())
    run_unprivileged()

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    os.chown(fresh, account.pw_uid, account.pw_gid)
    for name in ("vision-models", "ollama-models"):
        directory = fresh / name
        directory.mkdir(mode=0o700)
        os.chown(directory, account.pw_uid, account.pw_gid)
    new_daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    new_daemon.context = SimpleNamespace(
        config=Config(
            {
                "canalave": {
                    "path": str(fresh),
                    "postgres_user": account_name,
                    "analysis_threads": 0,
                }
            }
        )
    )

    async def run_fresh():
        with pytest.raises(ValueError, match="analysis_threads"):
            await new_daemon.initialize()
        assert not (fresh / "postgres" / "postmaster.pid").exists()
        new_daemon.context.config = Config(
            {"canalave": {"path": str(fresh), "postgres_user": account_name}}
        )
        await new_daemon.initialize()
        try:
            pid = int(
                (fresh / "postgres" / "postmaster.pid").read_text().splitlines()[0]
            )
            assert Path(f"/proc/{pid}").stat().st_uid == account.pw_uid
            assert (fresh / "postgres").stat().st_uid == account.pw_uid
            assert (fresh / "ingest-inbox").stat().st_uid == account.pw_uid
            await new_daemon.submit("text", "fresh archive", "proof", False, {})
            await new_daemon.store.process_next()
            assert (await new_daemon.search("fresh"))["items"]
        finally:
            await new_daemon.shutdown()

    asyncio.run(run_fresh())


def test_file_command_stages_attachment(monkeypatch, tmp_path):
    stage = tmp_path / "upload"
    stage.write_bytes(b"")

    class Content:
        async def iter_chunked(self, size):
            yield b"photo "
            yield b"bytes"

    class Response:
        status = 200
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, allow_redirects):
            assert not allow_redirects
            return Response()

    monkeypatch.setattr("cylibrarian.cog.aiohttp.ClientSession", Session)
    request = AsyncMock(
        side_effect=[{"token": "token", "path": str(stage)}, {"job_id": "job"}]
    )
    event = interaction(request)
    attachment = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/photo",
        size=11,
        filename="photo.jpg",
    )
    asyncio.run(
        LibrarianCog.file.callback(LibrarianCog(), event, attachment, True, "Mom")
    )
    assert stage.read_bytes() == b"photo bytes"
    assert request.await_args.kwargs["value"] == "token"
    assert request.await_args.kwargs["nsfw"] is True
    assert request.await_args.kwargs["contributor"] == "Mom"


def test_disk_usage_counts_allocated_blocks_once_and_does_not_follow_links(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    file = root / "file"
    file.write_bytes(b"x" * 8192)
    os.link(file, root / "hardlink")
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    assert disk_usage(root) == sum(
        path.lstat().st_blocks * 512 for path in (root, file, root / "link")
    )


def test_active_ingest_time_counts_overlapping_work_once(monkeypatch):
    daemon = LibrarianDaemon.__new__(LibrarianDaemon)
    daemon.work_active = 0
    daemon.work_started = None
    daemon.work_seconds = 0
    clock = iter([10.0, 25.0])
    monkeypatch.setattr("cylibrarian.daemon.time.monotonic", lambda: next(clock))
    with daemon._track_work():
        with daemon._track_work():
            assert daemon.work_active == 2
        assert daemon.work_active == 1
    assert daemon.work_seconds == 15
    assert daemon.work_started is None


def test_status_command_displays_summary():
    result = {
        "state": "running",
        "jobs": {"processing": 1},
        "submission_jobs": {"complete": 2},
        "recent_jobs": [
            {
                "id": "job-1",
                "name": "archive.tgz",
                "status": "processing",
                "processed": 3,
            }
        ],
        "recent_submissions": [{"id": "job-2", "name": "note", "status": "complete"}],
        "archived_files": 5,
        "queued_files": 3,
        "processed_files": 2,
        "disk_usage_bytes": 2048,
        "active_seconds": 65,
        "connected_workers": 2,
        "remote_worker_statistics": {
            "files_processed": 3,
            "average_seconds": 15,
            "workers": [
                {"id": "12345678-example", "files_processed": 3, "average_seconds": 15},
                {
                    "id": "87654321-example",
                    "files_processed": 0,
                    "average_seconds": None,
                },
            ],
        },
        "average_analysis_seconds": 10,
        "average_ingest_uptime_seconds": 13,
        "analysis_eta_seconds": 30,
    }
    request = AsyncMock(return_value=result)
    event = interaction(request)
    asyncio.run(LibrarianCog.status.callback(LibrarianCog(), event))
    request.assert_awaited_once_with("LibrarianDaemon", "ingest_status", timeout=15)
    embed = event.followup.send.await_args.kwargs["embed"]
    for expected in (
        "job-1",
        "Connected desktop workers: 2",
        "Remote analyses this uptime: 3; average time: 15s",
        "Worker 12345678: 3 files; average time: 15s",
        "Worker 87654321: 0 files; average time: Unavailable",
        "job-2",
        "Archived files (including Trash): 5",
        "Files queued for analysis: 3",
        "Files analyzed or skipped: 2",
        "2.0 KiB",
        "1m 5s",
        "10s",
        "Average local processing time this uptime: 13s",
        "30s",
        "excludes future imports",
    ):
        assert expected in embed.description
    assert not LibrarianCog.status.parameters


def test_text_command_uses_real_host_and_ipc(cynthia_host, cynthia_ipc):
    async def run():
        async def submit(**kwargs):
            assert kwargs["value"] == "hello"
            assert kwargs["nsfw"] is True
            return {"job_id": "job"}

        async with cynthia_host({"bot": {"owner": "1"}}) as bot:
            async with cynthia_ipc(bot, {"LibrarianDaemon": {"submit": submit}}):
                event = interaction(bot.dman.request)
                event.client = bot
                await LibrarianCog.text.callback(LibrarianCog(), event, "hello", True)
                assert (
                    "queued"
                    in event.followup.send.await_args.kwargs["embed"].description
                )

    asyncio.run(run())


def test_cog_commands_survive_host_command_reload(cynthia_host):
    async def run():
        async with cynthia_host() as bot:
            cog = LibrarianCog()
            await bot.add_cog(cog)
            assert bot.tree.get_command("canalave").get_command("url") is not None
            _, errors = await bot.tree.load_commands()
            assert not errors
            for command in cog.get_app_commands():
                assert bot.tree.get_command(command.name) is command
            assert bot.tree.get_command("canalave").get_command("url").binding is cog
            assert bot.tree.get_command("library") is not None

    asyncio.run(run())


def test_recovery_notice_handler_survives_cog_reload(cynthia_host):
    async def run():
        async with cynthia_host() as bot:
            await bot.load_extension("cylibrarian.cog")
            first = bot.daemon_notice_handlers[NOTICE_KIND]
            await bot.reload_extension("cylibrarian.cog")
            assert bot.daemon_notice_handlers[NOTICE_KIND] != first
            await bot.unload_extension("cylibrarian.cog")
            assert NOTICE_KIND not in bot.daemon_notice_handlers

    asyncio.run(run())


def test_ingest_waits_for_model_pause_and_resumes_after_queue():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.coordinate_llm = True
        daemon.llm_paused = False
        daemon.llm_resume_pending = False
        daemon.ingest_recovery_checked = True
        daemon.ingest_recovery_required = False
        daemon.coordination_warning = False
        daemon.ingest_permit = asyncio.Event()
        daemon.ingest_active = 0
        daemon.runtime = SimpleNamespace(close=AsyncMock())
        daemon._has_ingest_work = AsyncMock(return_value=True)
        daemon.context = SimpleNamespace(
            request=AsyncMock(side_effect=DaemonUnavailable("offline")),
            notify=AsyncMock(),
        )
        await daemon._coordinate_ingest()
        await daemon._coordinate_ingest()
        assert not daemon.ingest_permit.is_set()
        assert daemon.context.notify.await_count == 1
        daemon.context.request.side_effect = None
        daemon.context.request.return_value = {"paused": True}
        await daemon._coordinate_ingest()
        assert daemon.ingest_permit.is_set()
        daemon._has_ingest_work.return_value = False
        daemon.ingest_active = 1
        await daemon._coordinate_ingest()
        assert daemon.ingest_permit.is_set()
        daemon.ingest_active = 0
        daemon.context.request.return_value = {"paused": False}
        await daemon._coordinate_ingest()
        assert not daemon.ingest_permit.is_set()
        daemon.runtime.close.assert_awaited_once()
        assert daemon.context.request.await_args.args[:2] == (
            "LLMDaemon",
            "resume_after_ingest",
        )

    asyncio.run(run())


def test_failed_pause_is_resumed_if_queue_becomes_empty():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.coordinate_llm = True
        daemon.llm_paused = False
        daemon.llm_resume_pending = False
        daemon.ingest_recovery_checked = True
        daemon.ingest_recovery_required = False
        daemon.coordination_warning = False
        daemon.ingest_permit = asyncio.Event()
        daemon.ingest_active = 0
        daemon.runtime = SimpleNamespace(close=AsyncMock())
        daemon._has_ingest_work = AsyncMock(return_value=True)
        daemon.context = SimpleNamespace(
            request=AsyncMock(side_effect=DaemonUnavailable("outcome uncertain")),
            notify=AsyncMock(),
        )
        await daemon._coordinate_ingest()
        assert daemon.llm_resume_pending and not daemon.ingest_permit.is_set()
        daemon._has_ingest_work.return_value = False
        daemon.context.request.side_effect = None
        daemon.context.request.return_value = {"paused": False}
        await daemon._coordinate_ingest()
        assert not daemon.llm_resume_pending
        assert daemon.context.request.await_args.args[:2] == (
            "LLMDaemon",
            "resume_after_ingest",
        )

    asyncio.run(run())


def test_paused_ingest_waits_for_active_work_before_resuming_chat():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.coordinate_llm = True
        daemon.llm_paused = True
        daemon.llm_resume_pending = False
        daemon.ingest_recovery_checked = True
        daemon.ingest_recovery_required = False
        daemon.coordination_warning = False
        daemon.ingest_permit = asyncio.Event()
        daemon.ingest_permit.set()
        daemon.ingest_active = 1
        daemon.inbox = SimpleNamespace(state=AsyncMock(return_value="paused"))
        daemon.runtime = SimpleNamespace(close=AsyncMock())
        daemon.context = SimpleNamespace(
            request=AsyncMock(return_value={"paused": False}), notify=AsyncMock()
        )
        await daemon._coordinate_ingest()
        daemon.runtime.close.assert_not_awaited()
        daemon.ingest_active = 0
        await daemon._coordinate_ingest()
        daemon.runtime.close.assert_awaited_once()
        daemon.context.request.assert_awaited_once_with(
            "LLMDaemon", "resume_after_ingest", timeout=10
        )

    asyncio.run(run())


def test_low_gpu_memory_switches_to_cpu_and_warns(tmp_path):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.analysis_active = True
        daemon.root = tmp_path
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = False
        daemon.analysis_threads = 2
        daemon.analysis_idle_threads = 4
        daemon.gpu_reserve_mib = 2048
        daemon._set_analysis_threads = Mock()
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=2048, close=AsyncMock()
        )
        daemon.tagger = SimpleNamespace(
            first=SimpleNamespace(gpu=True), second=SimpleNamespace(gpu=True)
        )
        daemon.context = SimpleNamespace(
            patch_config=AsyncMock(return_value={"applied": True}), notify=AsyncMock()
        )
        daemon.gpu_reserve_until = 0
        daemon._gpu_workload_state = AsyncMock(return_value=True)
        daemon._gpu_free_mib = AsyncMock(return_value=2047)
        await asyncio.gather(daemon._check_gpu_memory(), daemon._check_gpu_memory())
        assert not daemon.runtime.gpu
        assert not daemon.tagger.first.gpu and not daemon.tagger.second.gpu
        daemon.runtime.close.assert_awaited_once()
        daemon.context.patch_config.assert_awaited_once_with(
            {"canalave.analysis_gpu": False}
        )
        daemon.context.notify.assert_awaited_once()
        assert daemon.gpu_fallback_marker.is_file()
        daemon._gpu_free_mib.return_value = 2048
        assert await daemon.ingest_gpu_enable() == {"enabled": True}
        assert daemon.runtime.gpu and not daemon.gpu_fallback_marker.exists()

    asyncio.run(run())


def test_configured_limits_and_idle_threads(daemon):
    async def run():
        daemon.context.config = Config(
            {
                "canalave": {
                    "path": str(daemon.context.config.get("canalave.path")),
                    "analysis_threads": 3,
                    "analysis_idle_threads": 6,
                    "analysis_batch_size": 17,
                    "gpu_reserve_mib": 2048,
                }
            }
        )
        await daemon.initialize()
        try:
            assert daemon.runtime.gpu_reserve_mib == 2048
            daemon.store.analysis_batch_items = AsyncMock(return_value=[])
            await daemon._analyze_batch()
            daemon.store.analysis_batch_items.assert_awaited_once_with(limit=17)
            daemon.analysis_active = True
            daemon._gpu_workload_state = AsyncMock(return_value=False)
            await daemon._check_gpu_memory()
            assert daemon.vision.threads == 6
            assert daemon.tagger.first.threads == daemon.tagger.second.threads == 6
            daemon._gpu_workload_state.return_value = None
            await daemon._check_gpu_memory()
            assert daemon.vision.threads == 3
            assert daemon.tagger.first.threads == daemon.tagger.second.threads == 3
            daemon._gpu_workload_state.return_value = True
            await daemon._check_gpu_memory()
            assert daemon.vision.threads == 3
            daemon._gpu_workload_state.return_value = False
            await daemon._check_gpu_memory()
            await daemon.prepare_gpu_workload()
            assert daemon.vision.threads == 3
            await daemon._check_gpu_memory()
            assert daemon.vision.threads == 3
            assert daemon.runtime.gpu_reserve_mib == 2048
        finally:
            await daemon.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("analysis_idle_threads", 0),
        ("analysis_idle_threads", 9),
        ("analysis_batch_size", 0),
        ("analysis_batch_size", 257),
        ("gpu_reserve_mib", -1),
        ("gpu_reserve_mib", True),
    ],
)
def test_invalid_analysis_limits_are_rejected(daemon, name, value):
    async def run():
        daemon.context.config = Config(
            {
                "canalave": {
                    "path": daemon.context.config.get("canalave.path"),
                    name: value,
                }
            }
        )
        with pytest.raises(ValueError, match=name):
            await daemon.initialize()

    asyncio.run(run())


def test_cpu_ingest_mode_is_persisted_and_gpu_runtime_stopped():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=4096, close=AsyncMock()
        )
        daemon.tagger = SimpleNamespace(
            first=SimpleNamespace(gpu=True), second=SimpleNamespace(gpu=True)
        )
        daemon.context = SimpleNamespace(patch_config=AsyncMock())
        assert await daemon.ingest_cpu_enable() == {"enabled": True}
        assert not daemon.runtime.gpu
        assert not daemon.tagger.first.gpu and not daemon.tagger.second.gpu
        daemon.context.patch_config.assert_awaited_once_with(
            {"canalave.analysis_gpu": False}
        )
        daemon.runtime.close.assert_awaited_once()
        await daemon.ingest_cpu_enable()
        daemon.runtime.close.assert_awaited_once()

    asyncio.run(run())


def test_discord_ingest_mode_selects_cpu_or_gpu():
    async def run():
        request = AsyncMock(return_value={"enabled": True})
        event = interaction(request)
        await LibrarianCog.ingest_mode.callback(LibrarianCog(), event, False)
        assert request.await_args.args[:2] == ("LibrarianDaemon", "ingest_cpu_enable")
        await LibrarianCog.ingest_mode.callback(LibrarianCog(), event, True)
        assert request.await_args.args[:2] == ("LibrarianDaemon", "ingest_gpu_enable")

    asyncio.run(run())


def test_fallback_marker_survives_failed_config_update(tmp_path):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.root = tmp_path
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = False
        daemon.analysis_active = True
        daemon.analysis_threads = 2
        daemon.analysis_idle_threads = 4
        daemon.gpu_reserve_mib = 4096
        daemon._set_analysis_threads = Mock()
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=4096, close=AsyncMock()
        )
        daemon.tagger = SimpleNamespace(
            first=SimpleNamespace(gpu=True), second=SimpleNamespace(gpu=True)
        )
        daemon.context = SimpleNamespace(
            patch_config=AsyncMock(side_effect=RuntimeError("offline")),
            notify=AsyncMock(),
            request=AsyncMock(return_value={"accepted": True}),
        )
        daemon.gpu_reserve_until = 0
        daemon._gpu_workload_state = AsyncMock(return_value=True)
        daemon._gpu_free_mib = AsyncMock(return_value=4095)
        await daemon._check_gpu_memory()
        assert daemon.gpu_fallback_marker.is_file()
        assert daemon.gpu_fallback_pending and not daemon.runtime.gpu
        daemon.context.patch_config.side_effect = None
        daemon.context.patch_config.return_value = {"applied": True}
        await daemon._check_gpu_memory()
        assert daemon.gpu_fallback_marker.is_file()
        assert not daemon.gpu_fallback_pending

    asyncio.run(run())


def test_fallback_keeps_config_retry_pending_when_marker_creation_fails(
    tmp_path, monkeypatch
):
    import cylibrarian.daemon as module

    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = False
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.analysis_active = True
        daemon.gpu_reserve_until = 0
        daemon.gpu_reserve_mib = 4096
        daemon.analysis_threads = daemon.analysis_idle_threads = 2
        daemon._set_analysis_threads = Mock()
        daemon._gpu_workload_state = AsyncMock(return_value=True)
        daemon._gpu_free_mib = AsyncMock(return_value=1)
        daemon._persist_cpu_fallback = AsyncMock()
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=4096, close=AsyncMock()
        )
        daemon.tagger = SimpleNamespace(
            first=SimpleNamespace(gpu=True), second=SimpleNamespace(gpu=True)
        )
        daemon.context = SimpleNamespace(notify=AsyncMock())
        monkeypatch.setattr(module, "private_file", Mock(side_effect=OSError("failed")))
        await daemon._check_gpu_memory()
        assert daemon.gpu_fallback_pending
        daemon._persist_cpu_fallback.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    "error",
    [
        DaemonUnavailable("not ready"),
        DaemonOperationError("not ready", code="unavailable"),
        TimeoutError("not ready"),
    ],
)
def test_fallback_retries_unavailable_bot_without_false_error(tmp_path, caplog, error):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = True
        daemon.context = SimpleNamespace(patch_config=AsyncMock(side_effect=error))
        await daemon._persist_cpu_fallback()
        assert daemon.gpu_fallback_pending
        assert not caplog.records
        daemon.context.patch_config.side_effect = None
        daemon.context.patch_config.return_value = {"applied": True}
        await daemon._persist_cpu_fallback()
        assert not daemon.gpu_fallback_pending

    asyncio.run(run())


def test_fallback_reports_prolonged_failure_once_while_pending(tmp_path, caplog):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = True
        daemon._gpu_fallback_retry_since = time.monotonic() - 31
        daemon.context = SimpleNamespace(
            patch_config=AsyncMock(side_effect=DaemonUnavailable("not ready")),
            request=AsyncMock(return_value={"accepted": True}),
        )
        await daemon._persist_cpu_fallback()
        await daemon._persist_cpu_fallback()
        assert len(caplog.records) == 1
        daemon.context.request.assert_awaited_once()
        assert daemon.context.request.await_args.kwargs["alert"]
        daemon.context.patch_config.side_effect = None
        daemon.context.patch_config.return_value = {"applied": True}
        await daemon._persist_cpu_fallback()
        daemon.context.request.assert_awaited_once()
        assert not daemon.gpu_fallback_pending

    asyncio.run(run())


def test_fallback_drops_unsent_warning_if_retry_recovers(tmp_path):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = True
        daemon._gpu_fallback_retry_since = time.monotonic() - 31
        daemon.context = SimpleNamespace(
            patch_config=AsyncMock(side_effect=DaemonUnavailable("not ready")),
            request=AsyncMock(side_effect=DaemonUnavailable("not ready")),
        )
        await daemon._persist_cpu_fallback()
        daemon.context.patch_config.side_effect = None
        daemon.context.patch_config.return_value = {"applied": True}
        await daemon._persist_cpu_fallback()
        assert daemon.context.request.await_count == 1
        assert not daemon.gpu_fallback_pending

    asyncio.run(run())


def test_fallback_keeps_retrying_without_acknowledgement(tmp_path, caplog):
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_fallback_marker = tmp_path / ".gpu-cpu-fallback"
        daemon.gpu_fallback_pending = True
        daemon.context = SimpleNamespace(
            patch_config=AsyncMock(return_value={}),
            request=AsyncMock(return_value={"accepted": True}),
        )
        await daemon._persist_cpu_fallback()
        assert daemon.gpu_fallback_pending
        assert len(caplog.records) == 1
        assert caplog.records[0].exc_info is None
        daemon.context.request.assert_awaited_once()

    asyncio.run(run())


def test_gpu_reserve_depends_on_confirmed_obs_and_cv_state():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.context = SimpleNamespace(
            _endpoints={"CVDaemon": "cv", "OBSDaemon": "obs"},
            uns=SimpleNamespace(cv_resource_managed=True, cv_resource_state="paused"),
            request=AsyncMock(return_value={"closed": True}),
            notify=AsyncMock(),
        )
        assert await daemon._gpu_workload_state() is False
        daemon.context.uns.cv_resource_state = "running"
        assert await daemon._gpu_workload_state() is True
        daemon.context.uns.cv_resource_state = "paused"
        daemon.context.request.return_value = {"closed": False}
        assert await daemon._gpu_workload_state() is True
        daemon.context.request.return_value = {}
        assert await daemon._gpu_workload_state() is None
        assert await daemon._gpu_workload_state() is None
        daemon.context.notify.assert_awaited_once()

    asyncio.run(run())


def test_gpu_guard_warns_without_fallback_when_memory_unavailable():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.gpu_fallback_pending = False
        daemon.analysis_active = True
        daemon.analysis_threads = 2
        daemon.analysis_idle_threads = 4
        daemon.gpu_reserve_mib = 4096
        daemon._set_analysis_threads = Mock()
        daemon.gpu_reserve_until = 0
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=4096, close=AsyncMock()
        )
        daemon.context = SimpleNamespace(notify=AsyncMock())
        daemon._gpu_workload_state = AsyncMock(return_value=True)
        daemon._gpu_free_mib = AsyncMock(side_effect=OSError("unavailable"))
        await daemon._check_gpu_memory()
        await daemon._check_gpu_memory()
        assert daemon.runtime.gpu
        daemon.runtime.close.assert_not_awaited()
        daemon.context.notify.assert_awaited_once()

    asyncio.run(run())


def test_gpu_reserve_releases_only_when_both_workloads_inactive():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.gpu_check_lock = asyncio.Lock()
        daemon.gpu_fallback_pending = False
        daemon.analysis_active = True
        daemon.analysis_threads = 2
        daemon.analysis_idle_threads = 4
        daemon.gpu_reserve_mib = 4096
        daemon._set_analysis_threads = Mock()
        daemon.gpu_reserve_until = 0
        daemon.runtime = SimpleNamespace(
            gpu=True, gpu_reserve_mib=4096, close=AsyncMock()
        )
        daemon.context = SimpleNamespace(notify=AsyncMock())
        daemon._gpu_workload_state = AsyncMock(return_value=False)
        daemon._gpu_free_mib = AsyncMock(return_value=100)
        await daemon._check_gpu_memory()
        assert daemon.runtime.gpu and daemon.runtime.gpu_reserve_mib == 0
        assert await daemon.prepare_gpu_workload() == {"prepared": True}
        assert daemon.runtime.gpu_reserve_mib == 4096
        await daemon._check_gpu_memory()
        assert daemon.runtime.gpu
        assert daemon.runtime.gpu_reserve_mib == 4096

    asyncio.run(run())


def test_fallback_config_patch_is_authorized_by_host():
    from cynthia.daemons.dman import DMan

    async def run():
        manager = DMan.__new__(DMan)
        manager._DMan__loaded_daemons = {"LibrarianDaemon": LibrarianDaemon}
        manager.context = SimpleNamespace(
            config=Config({"canalave": {"analysis_gpu": True}})
        )
        await manager._config_event("LibrarianDaemon", {"canalave.analysis_gpu": False})
        assert manager.context.config.get("canalave.analysis_gpu") is False

    asyncio.run(run())


def test_ingest_worker_rechecks_permit_after_inbox_state():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.ns = SimpleNamespace(run=True)
        daemon.ingest_permit = asyncio.Event()
        daemon.ingest_permit.set()
        daemon.ingest_active = 0

        async def state():
            daemon.ingest_permit.clear()
            daemon.ns.run = False
            return "running"

        daemon.inbox = SimpleNamespace(state=state)
        daemon.store = SimpleNamespace(process_next=AsyncMock())
        await daemon._ingest_loop()
        daemon.store.process_next.assert_not_awaited()
        assert daemon.ingest_active == 0

    asyncio.run(run())


def test_interrupted_ingest_requires_explicit_recovery():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.coordinate_llm = True
        daemon.ingest_recovery_checked = False
        daemon.ingest_recovery_required = False
        daemon.coordination_warning = False
        daemon.llm_paused = False
        daemon.llm_resume_pending = False
        daemon.ingest_active = 0
        daemon.ingest_permit = asyncio.Event()
        daemon.runtime = SimpleNamespace(close=AsyncMock())
        daemon._has_ingest_work = AsyncMock(return_value=False)
        daemon.context = SimpleNamespace(
            request=AsyncMock(return_value={"paused": True}), notify=AsyncMock()
        )
        await daemon._coordinate_ingest()
        assert daemon.ingest_recovery_required
        assert not daemon.ingest_permit.is_set()
        daemon.context.notify.assert_awaited_once()
        notice = daemon.context.notify.await_args
        assert notice.kwargs == {"alert": True}
        assert notice.args[0] == {
            "kind": NOTICE_KIND,
            "recovery_id": daemon.ingest_recovery_id,
        }
        with pytest.raises(ValueError):
            await daemon.ingest_recover(False)
        assert await daemon.ingest_recover(True) == {"recovered": True}
        daemon.context.request.return_value = {"paused": False}
        await daemon._coordinate_ingest()
        assert daemon.context.request.await_args.args[:2] == (
            "LLMDaemon",
            "resume_after_ingest",
        )

    asyncio.run(run())


def test_recovery_notice_delivery_skips_stale_events():
    async def run():
        owner = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(
            owner="1",
            config=SimpleNamespace(silent=False),
            fetch_user=AsyncMock(return_value=owner),
            dman=SimpleNamespace(
                request=AsyncMock(
                    return_value={"required": True, "recovery_id": "current"}
                )
            ),
        )
        cog = LibrarianCog(bot)
        await cog.deliver_recovery_notice({"recovery_id": "old"}, alert=True)
        owner.send.assert_not_awaited()
        await cog.deliver_recovery_notice({"recovery_id": "current"}, alert=True)
        embed = owner.send.await_args.kwargs["embed"]
        assert embed.title == NOTICE_TITLE and embed.description == NOTICE_DESCRIPTION
        assert embed.footer.text == NOTICE_FOOTER + "current"
        bot.dman.request.return_value["required"] = False
        await cog.deliver_recovery_notice({"recovery_id": "current"}, alert=True)
        assert owner.send.await_count == 1

    asyncio.run(run())


def test_recovery_clears_only_matching_owner_notices_and_is_repeatable():
    async def run():
        legacy = SimpleNamespace(
            author=SimpleNamespace(id=9),
            embeds=[Embed(title=NOTICE_TITLE, description=NOTICE_DESCRIPTION)],
            delete=AsyncMock(),
        )
        identified_embed = Embed(title=NOTICE_TITLE, description=NOTICE_DESCRIPTION)
        identified_embed.set_footer(text=NOTICE_FOOTER + "previous")
        identified = SimpleNamespace(
            author=SimpleNamespace(id=9), embeds=[identified_embed], delete=AsyncMock()
        )
        unrelated = SimpleNamespace(
            author=SimpleNamespace(id=9),
            embeds=[Embed(title=NOTICE_TITLE, description="Another message")],
            delete=AsyncMock(),
        )
        other_author = SimpleNamespace(
            author=SimpleNamespace(id=8), embeds=legacy.embeds, delete=AsyncMock()
        )

        async def history(**kwargs):
            assert kwargs["limit"] is None and kwargs["before"] is not None
            for message in (legacy, identified, unrelated, other_author):
                yield message

        owner = SimpleNamespace(
            create_dm=AsyncMock(return_value=SimpleNamespace(history=history))
        )
        event = interaction(
            AsyncMock(side_effect=[{"recovered": True}, {"recovered": False}])
        )
        event.client.owner = "1"
        event.client.user = SimpleNamespace(id=9)
        event.client.fetch_user = AsyncMock(return_value=owner)
        cog = LibrarianCog()
        await LibrarianCog.ingest_recover.callback(cog, event, True)
        await LibrarianCog.ingest_recover.callback(cog, event, True)
        assert legacy.delete.await_count == 2 and identified.delete.await_count == 2
        unrelated.delete.assert_not_awaited()
        other_author.delete.assert_not_awaited()
        assert (
            "No recovery is pending."
            in event.followup.send.await_args.kwargs["embed"].description
        )

    asyncio.run(run())


def test_recovery_reports_dm_cleanup_failure():
    async def run():
        event = interaction(AsyncMock(return_value={"recovered": True}))
        event.client.owner = "1"
        event.client.fetch_user = AsyncMock(side_effect=OSError("offline"))
        await LibrarianCog.ingest_recover.callback(LibrarianCog(), event, True)
        assert (
            "could not be cleared"
            in event.followup.send.await_args.kwargs["embed"].description
        )

    asyncio.run(run())


def test_recovery_cleanup_allows_progress_through_long_history(monkeypatch):
    async def run():
        monkeypatch.setattr("cylibrarian.cog.RECOVERY_NOTICE_TIMEOUT", 0.2)
        notice = SimpleNamespace(
            author=SimpleNamespace(id=9),
            embeds=[Embed(title=NOTICE_TITLE, description=NOTICE_DESCRIPTION)],
            delete=AsyncMock(),
        )
        unrelated = SimpleNamespace(
            author=SimpleNamespace(id=8), embeds=[], delete=AsyncMock()
        )

        async def history(**kwargs):
            yield notice
            for _ in range(4):
                await asyncio.sleep(0.07)
                yield unrelated

        owner = SimpleNamespace(
            create_dm=AsyncMock(return_value=SimpleNamespace(history=history))
        )
        event = interaction(AsyncMock(return_value={"recovered": True}))
        event.client.owner = "1"
        event.client.user = SimpleNamespace(id=9)
        event.client.fetch_user = AsyncMock(return_value=owner)
        await LibrarianCog.ingest_recover.callback(LibrarianCog(), event, True)
        notice.delete.assert_awaited_once()
        assert (
            event.followup.send.await_args.kwargs["embed"].description
            == "Ingest recovery acknowledged."
        )

    asyncio.run(run())


def test_recovery_cleanup_reports_stalled_history(monkeypatch):
    async def run():
        monkeypatch.setattr("cylibrarian.cog.RECOVERY_NOTICE_TIMEOUT", 0.02)

        async def history(**kwargs):
            await asyncio.sleep(0.1)
            yield None

        owner = SimpleNamespace(
            create_dm=AsyncMock(return_value=SimpleNamespace(history=history))
        )
        event = interaction(AsyncMock(return_value={"recovered": True}))
        event.client.owner = "1"
        event.client.user = SimpleNamespace(id=9)
        event.client.fetch_user = AsyncMock(return_value=owner)
        await LibrarianCog.ingest_recover.callback(LibrarianCog(), event, True)
        assert (
            "could not be cleared"
            in event.followup.send.await_args.kwargs["embed"].description
        )

    asyncio.run(run())


def test_paused_clean_shutdown_releases_chat_pause_only_after_runtime_stops():
    async def run():
        daemon = LibrarianDaemon.__new__(LibrarianDaemon)
        daemon.ingest_status_task = None
        daemon.coordinate_llm = True
        daemon.ingest_recovery_checked = True
        daemon.ingest_recovery_required = False
        daemon.llm_paused = True
        daemon.llm_resume_pending = False
        daemon.data = Path("/unused")
        daemon._lock = Mock()
        daemon._command = AsyncMock()
        daemon.inbox = SimpleNamespace(state=AsyncMock(return_value="paused"))
        order = Mock()
        daemon.remote_worker = SimpleNamespace(close=AsyncMock())
        daemon.runtime = SimpleNamespace(close=AsyncMock())
        daemon.context = SimpleNamespace(
            request=AsyncMock(return_value={"paused": False})
        )
        order.attach_mock(daemon.runtime.close, "runtime_close")
        order.attach_mock(daemon.context.request, "request")
        await daemon.shutdown()
        assert [call[0] for call in order.mock_calls] == ["runtime_close", "request"]
        daemon.ingest_recovery_required = True
        daemon.context.request.reset_mock()
        await daemon.shutdown()
        daemon.context.request.assert_not_awaited()

    asyncio.run(run())


def test_ingest_work_detects_inbox_and_database_queue(daemon):
    async def run():
        await daemon.initialize()
        try:
            assert not await daemon._has_ingest_work()
            source = daemon.inbox.inbox / "sample.png"
            source.write_bytes(b"synthetic")
            assert await daemon._has_ingest_work()
            source.unlink()
            await daemon.submit("text", "synthetic", "example", False, {})
            assert await daemon._has_ingest_work()
            await daemon.store.process_next()
            assert await daemon._has_ingest_work()
            await daemon.inbox.set_state("paused")
            assert not await daemon._has_ingest_work()
            await daemon.inbox.set_state("running")
            assert await daemon._has_ingest_work()
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_unavailable_daemon_is_user_facing():
    event = interaction(AsyncMock(side_effect=DaemonUnavailable("private detail")))
    with pytest.raises(app_commands.CheckFailure, match="Canalave is unavailable"):
        asyncio.run(LibrarianCog.text.callback(LibrarianCog(), event, "hello", False))


def test_url_capture_is_explicitly_pending_and_credentials_are_rejected():
    event = interaction(AsyncMock(return_value={"job_id": "job"}))
    asyncio.run(
        LibrarianCog.url.callback(LibrarianCog(), event, "https://example.com", False)
    )
    assert "not archived" in event.followup.send.await_args.kwargs["embed"].description
    with pytest.raises(app_commands.CheckFailure):
        asyncio.run(
            LibrarianCog.url.callback(
                LibrarianCog(), interaction(AsyncMock()), "https://@example.com", False
            )
        )


def test_commands_are_owner_only():
    for command in (
        LibrarianCog.text,
        LibrarianCog.url,
        LibrarianCog.file,
        LibrarianCog.search,
        LibrarianCog.status,
        LibrarianCog.review,
        LibrarianCog.resolve,
        LibrarianCog.classify,
        LibrarianCog.tags,
        LibrarianCog.ingest_mode,
    ):
        event = interaction(AsyncMock())
        event.user.id = 2
        with pytest.raises(app_commands.CheckFailure, match="bot owner"):
            asyncio.run(command.checks[0](event))

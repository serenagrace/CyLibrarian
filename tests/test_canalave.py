import asyncio
import hashlib
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cynthia.utils.config import Config
from cynthia.utils.ipc import DaemonUnavailable
from discord import app_commands
from host_support import cynthia_host, cynthia_ipc

from cylibrarian.cog import LibrarianCog
from cylibrarian.daemon import LibrarianDaemon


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
    asyncio.run(LibrarianCog.file.callback(LibrarianCog(), event, attachment, True))
    assert stage.read_bytes() == b"photo bytes"
    assert request.await_args.kwargs["value"] == "token"
    assert request.await_args.kwargs["nsfw"] is True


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
            assert bot.tree.get_command("canalave_url") is not None
            _, errors = await bot.tree.load_commands()
            assert not errors
            for command in cog.get_app_commands():
                assert bot.tree.get_command(command.name) is command
            assert bot.tree.get_command("canalave_url").binding is cog
            assert bot.tree.get_command("library") is not None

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
    ):
        event = interaction(AsyncMock())
        event.user.id = 2
        with pytest.raises(app_commands.CheckFailure, match="bot owner"):
            asyncio.run(command.checks[0](event))

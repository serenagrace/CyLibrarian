import asyncio
import io
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cynthia.utils.config import Config
from cynthia.utils.ipc import Client, Server
from fastapi import FastAPI
from PIL import Image
from test_canalave import daemon

from cylibrarian.portal_auth import create_credentials, load_credentials
from cylibrarian.remote_auth import create_token, load_token
from cylibrarian.remote_client import DesktopWorker, gpu_reserve_mib
from cylibrarian.tagger import LocalRuntime
from cylibrarian.web import create_router


async def add_image(daemon, color):
    image = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(image, format="PNG")
    stage = await daemon.prepare_upload()
    Path(stage["path"]).write_bytes(image.getvalue())
    item = await daemon.submit("file", stage["token"], "sample.png", False, {})
    await daemon.store.process_next()
    return item, image.getvalue()


def test_desktop_rejects_mismatched_analysis_protocol():
    worker = DesktopWorker("https://canalave.test", "a" * 64, None, 4, None)
    with pytest.raises(ValueError, match="protocols differ"):
        asyncio.run(
            worker.process(None, {"lease": str(uuid.uuid4()), "protocol": "old"})
        )


def test_desktop_gpu_budget(monkeypatch):
    monkeypatch.setattr(
        "cylibrarian.remote_client.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="16384\n"),
    )
    assert gpu_reserve_mib(6) == 10240
    assert gpu_reserve_mib(16) == 0
    assert gpu_reserve_mib(1e308) == 0
    for invalid in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            gpu_reserve_mib(invalid)
    monkeypatch.setattr(
        "cylibrarian.remote_client.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(stdout="16384\n8192\n"),
    )
    with pytest.raises(ValueError, match="exactly one"):
        gpu_reserve_mib(6)

    def missing(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr("cylibrarian.remote_client.subprocess.run", missing)
    with pytest.raises(ValueError, match="Cannot determine"):
        gpu_reserve_mib(6)


def test_desktop_budget_configures_private_runtime(tmp_path, monkeypatch):
    from cylibrarian import remote_client

    token_file = tmp_path / "token"
    token_file.write_text("a" * 64)
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "models"))
    monkeypatch.setattr(remote_client, "gpu_reserve_mib", lambda budget: 10240)
    monkeypatch.setattr(
        "sys.argv",
        [
            "remote_client",
            "--url",
            "https://canalave.test",
            "--token-file",
            str(token_file),
            "--vision-models",
            str(tmp_path),
            "--threads",
            "12",
            "--gpu-memory-gib",
            "6",
        ],
    )
    workers = []

    def run(coroutine):
        coroutine.close()

    class Worker:
        def __init__(self, origin, token, vision, threads, context, runtime):
            workers.append((threads, vision, runtime))

        async def run(self):
            pass

    monkeypatch.setattr(remote_client, "DesktopWorker", Worker)
    monkeypatch.setattr(remote_client.asyncio, "run", run)
    remote_client.main()
    threads, vision, runtime = workers[0]
    assert threads == vision.threads == 12
    assert isinstance(runtime, LocalRuntime) and runtime.gpu
    assert runtime.models == str(tmp_path / "models")
    assert runtime.gpu_reserve_mib == 10240
    assert runtime.no_prune


def test_desktop_closes_owned_runtime_on_failure():
    async def run():
        runtime = SimpleNamespace(close=AsyncMock())
        worker = DesktopWorker(
            "https://canalave.test", "a" * 64, None, 4, None, runtime
        )
        worker._run = AsyncMock(side_effect=RuntimeError("failed"))
        with pytest.raises(RuntimeError, match="failed"):
            await worker.run()
        runtime.close.assert_awaited_once()

    asyncio.run(run())


def test_remote_worker_leases_and_completes_without_local_duplication(daemon):
    async def run():
        await daemon.initialize()
        daemon.context.notify = AsyncMock()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            first, data = await add_image(daemon, "blue")
            second, _ = await add_image(daemon, "red")
            client = str(uuid.uuid4())
            claimed = (await daemon.remote_worker.claim(client))["job"]
            lease = claimed["lease"]
            assert daemon.remote_worker.connected() == 1
            assert len(await daemon.store.analysis_batch_items()) == 1
            assert (await daemon.remote_worker.image(client, lease))["sha256"]
            assert (
                await daemon.store.prepare_analysis_pass(
                    uuid.UUID(first["item_id"]), daemon.tagger, daemon.vision, "first"
                )
                is None
            )
            other_client = str(uuid.uuid4())
            with pytest.raises(ValueError):
                await daemon.remote_worker.image(other_client, lease)
            assert (await daemon.remote_worker.heartbeat(client, lease))["active"]
            baseline = {
                "safety": "safe",
                "tags": [{"name": "garden", "confidence": "high"}],
            }
            options = await daemon.remote_worker.guidance(
                client, lease, baseline, baseline
            )
            assert options == {}
            visual = {
                "tags": ["flower"],
                "ocr": "hello",
                "faces": [],
                "similarity_hash": None,
            }
            daemon.remote_worker.jobs[uuid.UUID(lease)]["started"] -= 10
            result = await daemon.remote_worker.complete(client, lease, visual)
            assert result == {"complete": True}
            status = (await daemon.ingest_status())["remote_worker_statistics"]
            workers = {worker["id"]: worker for worker in status["workers"]}
            assert status["files_processed"] == 1
            assert status["average_seconds"] >= 10
            assert workers[client]["files_processed"] == 1
            assert workers[client]["average_seconds"] == status["average_seconds"]
            assert workers[other_client]["files_processed"] == 0
            assert workers[other_client]["average_seconds"] is None
            detail = await daemon.store.portal_item(first["item_id"])
            assert set(detail["tags"]) >= {"garden", "flower"}
            assert any(
                row["namespace"] == "ocr" and "hello" in row["value"]
                for row in detail["metadata"]
            )
            assert len(await daemon.store.analysis_batch_items()) == 1
            with pytest.raises(ValueError):
                await daemon.remote_worker.complete(client, lease, visual)
            assert daemon.remote_worker.status()["files_processed"] == 1
            daemon.remote_worker.clients[uuid.UUID(client)] -= 46
            assert client not in {
                worker["id"] for worker in daemon.remote_worker.status()["workers"]
            }
            await daemon.remote_worker.heartbeat(client)
            workers = {
                worker["id"]: worker
                for worker in daemon.remote_worker.status()["workers"]
            }
            assert workers[client]["files_processed"] == 1
            other_job = (await daemon.remote_worker.claim(other_client))["job"]
            await daemon.remote_worker.guidance(
                other_client, other_job["lease"], baseline, baseline
            )
            await daemon.remote_worker.complete(
                other_client, other_job["lease"], visual
            )
            status = daemon.remote_worker.status()
            workers = {worker["id"]: worker for worker in status["workers"]}
            assert status["files_processed"] == 2
            assert workers[client]["files_processed"] == 1
            assert workers[other_client]["files_processed"] == 1
            assert status["average_seconds"] == pytest.approx(
                (
                    workers[client]["average_seconds"]
                    + workers[other_client]["average_seconds"]
                )
                / 2
            )
            assert data
            assert second
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_remote_lease_expiry_restores_local_work(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")
            client = str(uuid.uuid4())
            lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET remote_lease_until=clock_timestamp()-interval '1 second' WHERE item_id=%s",
                    (uuid.UUID(item["item_id"]),),
                )
            assert await daemon.store.analysis_batch_items() == [
                uuid.UUID(item["item_id"])
            ]
            with pytest.raises(ValueError):
                await daemon.remote_worker.heartbeat(client, lease)
            assert daemon.work_active == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_restart_keeps_unfinished_lease_until_expiry(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        await daemon.inbox.set_state("running")
        item, _ = await add_image(daemon, "blue")
        client = str(uuid.uuid4())
        lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
        await daemon.shutdown()
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            assert await daemon.store.analysis_batch_items() == []
            with pytest.raises(ValueError):
                await daemon.remote_worker.heartbeat(client, lease)
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET remote_lease_until=clock_timestamp()-interval '1 second' WHERE item_id=%s",
                    (uuid.UUID(item["item_id"]),),
                )
            assert await daemon.store.analysis_batch_items() == [
                uuid.UUID(item["item_id"])
            ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_pausing_ingest_releases_remote_work(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")
            client = str(uuid.uuid4())
            lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
            await daemon.inbox.set_state("paused")
            assert await daemon.remote_worker.heartbeat(client, lease) == {
                "active": False
            }
            assert await daemon.store.analysis_batch_items() == [
                uuid.UUID(item["item_id"])
            ]
            assert daemon.work_active == 0
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_trashing_pending_remote_image_revokes_lease(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")
            client = str(uuid.uuid4())
            lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
            assert await daemon.store.pending_trash([item["item_id"]]) == {
                "moved": 1,
                "skipped": 0,
            }
            with pytest.raises(ValueError):
                await daemon.remote_worker.image(client, lease)
            with pytest.raises(ValueError):
                await daemon.remote_worker.guidance(
                    client,
                    lease,
                    {"safety": "safe", "tags": []},
                    {"safety": "safe", "tags": []},
                )
            with pytest.raises(ValueError):
                await daemon.remote_worker.heartbeat(client, lease)
            assert daemon.work_active == 0
            assert (await daemon.store.trash_restore(item["item_id"]))["found"]
            assert await daemon.store.analysis_batch_items() == [
                uuid.UUID(item["item_id"])
            ]
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_stale_and_invalid_remote_results_are_not_applied(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")
            client = str(uuid.uuid4())
            lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
            baseline = {"safety": "safe", "tags": []}
            await daemon.remote_worker.guidance(client, lease, baseline, baseline)
            invalid = {
                "tags": [],
                "ocr": "x",
                "faces": [{"box": [0, 0, 1, 1], "embedding": [0]}],
                "similarity_hash": None,
            }
            with pytest.raises(ValueError):
                await daemon.remote_worker.complete(client, lease, invalid)
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET remote_lease_until=clock_timestamp()-interval '1 second' WHERE item_id=%s",
                    (uuid.UUID(item["item_id"]),),
                )
            valid = {"tags": [], "ocr": "x", "faces": [], "similarity_hash": None}
            with pytest.raises(ValueError):
                await daemon.remote_worker.complete(client, lease, valid)
            assert await daemon.store.analysis_batch_items() == [
                uuid.UUID(item["item_id"])
            ]
            assert (await daemon.store.portal_item(item["item_id"]))["tags"] == []
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_worker_api_requires_proxy_and_dedicated_token(daemon, tmp_path, monkeypatch):
    async def run():
        monkeypatch.chdir(tmp_path)
        create_credentials(tmp_path, "synthetic-password")
        create_token(tmp_path)
        token = load_token(tmp_path)
        _, _, proxy_key = load_credentials(tmp_path)
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        server = Server(str(tmp_path / "worker.sock"), daemon.operations)
        await server.start()
        try:
            await daemon.inbox.set_state("running")
            _, image = await add_image(daemon, "blue")
            context = SimpleNamespace(
                config=Config(
                    {
                        "canalave": {
                            "path": str(daemon.root),
                            "portal_enabled": True,
                            "remote_worker_enabled": True,
                            "portal_origin": "https://canalave.test",
                            "portal_networks": ["127.0.0.0/8"],
                        }
                    }
                ),
                request=Client(
                    {"LibrarianDaemon": str(tmp_path / "worker.sock")}
                ).request,
            )
            app = FastAPI()
            app.include_router(create_router(context))
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
            client_id = str(uuid.uuid4())
            async with httpx.AsyncClient(
                transport=transport, base_url="https://canalave.test"
            ) as client:
                headers = {"x-canalave-proxy-key": proxy_key}
                assert (
                    await client.post(
                        "/canalave/worker/claim",
                        json={"client": client_id},
                        headers=headers,
                    )
                ).status_code == 401
                assert (
                    await client.post(
                        "/canalave/worker/claim",
                        json={"client": client_id},
                        headers={"authorization": f"Bearer {token}"},
                    )
                ).status_code == 404
                headers["authorization"] = f"Bearer {token}"
                response = await client.post(
                    "/canalave/worker/claim",
                    json={"client": client_id},
                    headers=headers,
                )
                assert response.status_code == 200
                lease = response.json()["job"]["lease"]
                response = await client.post(
                    "/canalave/worker/image",
                    json={"client": client_id, "lease": lease},
                    headers=headers,
                )
                assert response.status_code == 200 and response.content == image
                assert response.headers["cache-control"] == "no-store"
                response = await client.post(
                    "/canalave/worker/release",
                    json={"client": client_id, "lease": lease},
                    headers=headers,
                )
                assert response.json() == {"released": True}
        finally:
            await server.close()
            await daemon.shutdown()

    asyncio.run(run())


def test_desktop_worker_executes_full_remote_flow(daemon, tmp_path, monkeypatch):
    class Model:
        def __init__(self, *args, **kwargs):
            pass

        async def analyze(self, *args, **kwargs):
            return "test", {
                "safety": "safe",
                "tags": [{"name": "garden", "confidence": "high"}],
            }

    class Vision:
        def analyze(self, image, preview):
            assert image.read().startswith(b"\x89PNG")
            return {
                "tags": ["flower"],
                "ocr": "hello",
                "faces": [],
                "similarity_hash": None,
            }

    class Response:
        def __init__(self, response):
            self.response = response
            self.content = self

        def raise_for_status(self):
            self.response.raise_for_status()

        async def json(self):
            return self.response.json()

        async def iter_chunked(self, size):
            yield self.response.content

    class Request:
        def __init__(self, client, url, kwargs, proxy_key):
            self.client, self.url, self.kwargs, self.proxy_key = (
                client,
                url,
                kwargs,
                proxy_key,
            )

        async def __aenter__(self):
            self.kwargs.pop("allow_redirects")
            self.kwargs["headers"]["x-canalave-proxy-key"] = self.proxy_key
            return Response(await self.client.post(self.url, **self.kwargs))

        async def __aexit__(self, *args):
            pass

    async def run():
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("cylibrarian.remote_client.Tagger", Model)
        create_credentials(tmp_path, "synthetic-password")
        create_token(tmp_path)
        token = load_token(tmp_path)
        _, _, proxy_key = load_credentials(tmp_path)
        await daemon.initialize()
        daemon.context.notify = AsyncMock()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")

            async def request(peer, operation, timeout, **kwargs):
                return await daemon.operations[operation](**kwargs)

            context = SimpleNamespace(
                config=Config(
                    {
                        "canalave": {
                            "path": str(daemon.root),
                            "portal_enabled": True,
                            "remote_worker_enabled": True,
                            "portal_origin": "https://canalave.test",
                            "portal_networks": ["127.0.0.0/8"],
                        }
                    }
                ),
                request=request,
            )
            app = FastAPI()
            app.include_router(create_router(context))
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
            async with httpx.AsyncClient(
                transport=transport, base_url="https://canalave.test"
            ) as http:
                session = SimpleNamespace(
                    post=lambda url, **kwargs: Request(http, url, kwargs, proxy_key)
                )
                worker = DesktopWorker(
                    "https://canalave.test", token, Vision(), 4, None
                )
                job = (await worker.call(session, "claim"))["job"]
                await worker.process(session, job)
                detail = await daemon.store.portal_item(item["item_id"])
                assert set(detail["tags"]) >= {"garden", "flower"}
                assert daemon.remote_worker.connected() == 1
                assert (await daemon.ingest_status())["connected_workers"] == 1
        finally:
            await daemon.shutdown()

    asyncio.run(run())

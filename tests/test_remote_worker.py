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
from cylibrarian.remote_client import (
    BatchWorker,
    DesktopWorker,
    WorkerDisplay,
    gpu_reserve_mib,
)
from cylibrarian.tagger import AnalysisUnavailable, LocalRuntime, analysis_protocol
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


@pytest.mark.parametrize("supports_timing", [True, False])
def test_desktop_processing_time_excludes_download(monkeypatch, supports_timing):
    async def run():
        clock = [0]
        monkeypatch.setattr(
            "cylibrarian.remote_client.time",
            SimpleNamespace(monotonic=lambda: clock[0]),
            raising=False,
        )

        class Model:
            def __init__(self, *args, **kwargs):
                pass

            async def analyze(self, *args, **kwargs):
                clock[0] += 2
                return "model", {"safety": "safe", "tags": []}

        def visual(*args):
            clock[0] += 4
            return {}

        monkeypatch.setattr("cylibrarian.remote_client.Tagger", Model)
        worker = DesktopWorker(
            "https://canalave.test", "a" * 64, SimpleNamespace(analyze=visual), 4, None
        )
        worker.heartbeat = AsyncMock()

        async def image(*args):
            clock[0] += 1000

        worker.image = image
        completed = []

        async def call(session, operation, **kwargs):
            if operation == "guidance":
                clock[0] += 3
                return {}
            completed.append(kwargs)
            return {"complete": True}

        worker.call = call
        await worker.process(
            None,
            {
                "lease": str(uuid.uuid4()),
                "protocol": analysis_protocol(),
                "processing_timing": supports_timing,
                "kind": "image",
                "preview": "",
                "first_model": "one",
                "second_model": "two",
            },
        )
        if supports_timing:
            assert completed[0]["processing_seconds"] == 11
        else:
            assert "processing_seconds" not in completed[0]

    asyncio.run(run())


@pytest.mark.parametrize("seconds", [-1, True, float("nan"), float("inf"), 10**400])
def test_remote_rejects_invalid_processing_duration(seconds):
    from cylibrarian.remote_worker import RemoteWorker

    worker = RemoteWorker(None, True)
    with pytest.raises(ValueError, match="Invalid processing duration"):
        asyncio.run(
            worker.complete(
                str(uuid.uuid4()), str(uuid.uuid4()), {}, processing_seconds=seconds
            )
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
    assert runtime.max_loaded_models == 2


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


@pytest.mark.parametrize("has_setter", [True, False])
def test_worker_runs_without_opencv_get_log_level(monkeypatch, has_setter):
    async def run():
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        levels = []

        def set_level(level):
            levels.append(level)
            return 3

        cv2 = SimpleNamespace(**({"setLogLevel": set_level} if has_setter else {}))
        monkeypatch.setattr("cylibrarian.remote_client.cv2", cv2)
        runtime = SimpleNamespace(close=AsyncMock())
        worker = DesktopWorker(
            "https://canalave.test", "a" * 64, None, 4, None, runtime
        )
        stream = Terminal()
        worker.display = WorkerDisplay(worker, stream)
        worker._run = AsyncMock()
        await worker.run()
        worker._run.assert_awaited_once()
        runtime.close.assert_awaited_once()
        assert levels == ([2, 3] if has_setter else [])
        assert stream.getvalue().endswith("\x1b[?25h\x1b[?1049l")

    asyncio.run(run())


def test_worker_restores_display_when_opencv_setup_fails(monkeypatch):
    async def run():
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        def fail(level):
            raise RuntimeError("OpenCV setup failed")

        monkeypatch.setattr(
            "cylibrarian.remote_client.cv2", SimpleNamespace(setLogLevel=fail)
        )
        runtime = SimpleNamespace(close=AsyncMock())
        worker = DesktopWorker(
            "https://canalave.test", "a" * 64, None, 4, None, runtime
        )
        stream = Terminal()
        worker.display = WorkerDisplay(worker, stream)
        with pytest.raises(RuntimeError, match="OpenCV setup failed"):
            await worker.run()
        runtime.close.assert_awaited_once()
        assert stream.getvalue().endswith("\x1b[?25h\x1b[?1049l")

    asyncio.run(run())


def test_worker_display_tracks_model_residency_without_scrollback():
    async def run():
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        class Response:
            def __init__(self, models):
                self.models = models

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def raise_for_status(self):
                pass

            async def json(self):
                return {"models": self.models}

        class Session:
            def __init__(self):
                self.models = [
                    {"name": "first:latest", "size": 100, "size_vram": 100},
                    {"name": "second:4b", "size": 100, "size_vram": 50},
                ]

            def get(self, url):
                assert url == "http://127.0.0.1:11434/api/ps"
                if self.models is None:
                    raise TimeoutError()
                return Response(self.models)

        worker = BatchWorker(
            "https://canalave.test", "a" * 64, None, 4, None, None, 32, 1024**3
        )
        stream = Terminal()
        display = WorkerDisplay(worker, stream)
        display.start()
        display.set_models({"first_model": "first", "second_model": "second:4b"})
        session = Session()
        await display.poll_models(session)
        display.render()
        screen = stream.getvalue().split("\x1b[H\x1b[2J")[-1]
        assert "Batch size: 32" in screen
        assert "first: loaded, GPU 100%" in screen
        assert "second:4b: loaded, GPU 50%" in screen
        assert "Both loaded: yes  Both fully on GPU: no" in screen

        session.models[1]["size_vram"] = 100
        await display.poll_models(session)
        display.render()
        assert "Both loaded: yes  Both fully on GPU: yes" in stream.getvalue()
        del session.models[1]["size_vram"]
        await display.poll_models(session)
        display.render()
        assert (
            "Both loaded: yes  Both fully on GPU: unknown"
            in stream.getvalue().split("\x1b[H\x1b[2J")[-1]
        )
        session.models = None
        await display.poll_models(session)
        display.render()
        assert (
            "Models: status unavailable" in stream.getvalue().split("\x1b[H\x1b[2J")[-1]
        )
        display.close()
        assert stream.getvalue().startswith("\x1b[?1049h\x1b[?25l")
        assert stream.getvalue().endswith("\x1b[?25h\x1b[?1049l")

    asyncio.run(run())


def test_worker_display_noninteractive_deduplicates_warnings():
    worker = DesktopWorker("https://canalave.test", "a" * 64, None, 4, None)
    stream = io.StringIO()
    display = WorkerDisplay(worker, stream)
    display.start()
    display.warn("Retrying.")
    display.warn("Retrying.")
    display.close()
    assert stream.getvalue().count("Retrying.") == 1
    assert "\x1b" not in stream.getvalue()


def test_batch_worker_respects_memory_limit_and_groups_model_passes(monkeypatch):
    async def run():
        calls = []
        completed = []
        clock = [0]
        monkeypatch.setattr(
            "cylibrarian.remote_client.time",
            SimpleNamespace(monotonic=lambda: clock[0]),
            raising=False,
        )

        class Model:
            def __init__(self, first, *args, **kwargs):
                self.model = first

            async def analyze(self, kind, content, preview, **kwargs):
                clock[0] += 2
                calls.append((self.model, preview))
                return self.model, {"safety": "safe", "tags": []}

        def visual(image, preview):
            clock[0] += 4
            return {"tags": [], "ocr": "", "faces": [], "similarity_hash": None}

        monkeypatch.setattr("cylibrarian.remote_client.Tagger", Model)
        worker = BatchWorker(
            "https://canalave.test",
            "a" * 64,
            SimpleNamespace(analyze=visual),
            4,
            None,
            None,
            2,
            8,
        )
        jobs = [
            {
                "lease": str(uuid.uuid4()),
                "protocol": analysis_protocol(),
                "processing_timing": True,
                "kind": "image",
                "preview": str(index),
                "size_bytes": 3,
                "first_model": "one",
                "second_model": "two",
            }
            for index in range(3)
        ]
        queue = iter(jobs)

        async def call(session, operation, **kwargs):
            if operation == "claim":
                clock[0] += 100
                return {"job": next(queue)}
            if operation == "guidance":
                clock[0] += 3
                return {}
            if operation == "complete":
                completed.append(kwargs)
            return {"complete": True, "released": 1}

        worker.call = call
        worker.image = AsyncMock(side_effect=lambda *args: io.BytesIO(b"abc"))
        batch = await worker.prefetch(None)
        assert len(batch) == 2 and worker.cached_bytes == 8
        assert await worker.prefetch(None) == []
        assert worker.cached_bytes == 8
        clock[0] += 1000
        await worker.analyze_batch(None, batch)
        assert calls == [("one", "0"), ("one", "1"), ("two", "0"), ("two", "1")]
        assert [result["processing_seconds"] for result in completed] == [11, 11]
        assert worker.cached_bytes == 0 and not worker.leases

    asyncio.run(run())


def test_batch_discards_download_if_lease_is_revoked():
    async def run():
        worker = BatchWorker(
            "https://canalave.test", "a" * 64, None, 4, None, None, 2, 8
        )
        lease = str(uuid.uuid4())
        job = {
            "lease": lease,
            "protocol": analysis_protocol(),
            "kind": "image",
            "preview": "a",
            "size_bytes": 3,
            "first_model": "one",
            "second_model": "two",
        }
        jobs = iter([job, None])
        downloading = asyncio.Event()
        proceed = asyncio.Event()
        worker.call = AsyncMock(side_effect=lambda *args, **kwargs: {"job": next(jobs)})

        async def image(*args):
            downloading.set()
            await proceed.wait()
            return io.BytesIO(b"abc")

        worker.image = image
        task = asyncio.create_task(worker.prefetch(None))
        await downloading.wait()
        worker.discard(lease)
        proceed.set()
        assert await task == []
        assert worker.cached_bytes == 0 and not worker.leases

    asyncio.run(run())


def test_batch_cli_configures_two_models_and_bounds(tmp_path, monkeypatch):
    from cylibrarian import remote_client

    token_file = tmp_path / "token"
    token_file.write_text("a" * 64)
    monkeypatch.setattr(remote_client, "gpu_reserve_mib", lambda budget: 6144)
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
            "--gpu-memory-gib",
            "10",
            "--batch-size",
            "1024",
            "--prefetch-memory-gib",
            "8",
        ],
    )
    workers = []

    class Worker:
        def __init__(self, *args):
            workers.append(args)

        async def run(self):
            pass

    monkeypatch.setattr(remote_client, "BatchWorker", Worker)
    monkeypatch.setattr(
        remote_client.asyncio, "run", lambda coroutine: coroutine.close()
    )
    remote_client.main()
    runtime, batch_size, memory = workers[0][-3:]
    assert runtime.max_loaded_models == 2
    assert runtime.gpu_reserve_mib == 6144
    assert runtime.keep_alive == "1h"
    assert batch_size == 1024 and memory == 8 * 1024**3


@pytest.mark.parametrize("size", ["0", "1025"])
def test_batch_cli_rejects_out_of_range_size(tmp_path, monkeypatch, size):
    from cylibrarian import remote_client

    monkeypatch.setattr(
        "sys.argv",
        [
            "remote_client",
            "--url",
            "https://canalave.test",
            "--token-file",
            str(tmp_path / "token"),
            "--vision-models",
            str(tmp_path),
            "--batch-size",
            size,
        ],
    )
    with pytest.raises(SystemExit):
        remote_client.main()


def test_batch_prefetch_runs_while_model_pass_is_active(monkeypatch):
    async def run():
        class Session:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        monkeypatch.setattr("cylibrarian.remote_client.aiohttp.ClientSession", Session)
        monkeypatch.setattr(
            "cylibrarian.remote_client.aiohttp.TCPConnector", lambda **kwargs: None
        )
        worker = BatchWorker(
            "https://canalave.test", "a" * 64, None, 4, None, None, 2, 8
        )
        model_running = asyncio.Event()
        prefetch_running = asyncio.Event()
        finished = asyncio.Event()
        calls = 0

        async def prefetch(session):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [{"job": {"lease": "first"}}]
            assert model_running.is_set()
            prefetch_running.set()
            return []

        async def analyze(session, batch):
            model_running.set()
            await asyncio.wait_for(prefetch_running.wait(), 1)
            finished.set()

        worker.prefetch = prefetch
        worker.analyze_batch = analyze
        worker.release = AsyncMock()
        task = asyncio.create_task(worker._run())
        await asyncio.wait_for(finished.wait(), 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        worker.release.assert_awaited_once()

    asyncio.run(run())


def test_batch_refinement_failure_keeps_baseline_and_other_items(monkeypatch):
    async def run():
        class Model:
            def __init__(self, first, *args, **kwargs):
                self.model = first

            async def analyze(self, kind, content, preview, **kwargs):
                if preview == "0" and kwargs:
                    raise AnalysisUnavailable("refinement unavailable")
                return self.model, {"model": self.model, "refined": bool(kwargs)}

        monkeypatch.setattr("cylibrarian.remote_client.Tagger", Model)
        worker = BatchWorker(
            "https://canalave.test",
            "a" * 64,
            SimpleNamespace(analyze=lambda image, preview: {}),
            4,
            None,
            None,
            2,
            8,
        )
        batch = []
        for preview in ("0", "1"):
            lease = str(uuid.uuid4())
            entry = {
                "job": {
                    "lease": lease,
                    "kind": "image",
                    "preview": preview,
                    "first_model": "one",
                    "second_model": "two",
                },
                "image": None,
                "bytes": 1,
            }
            batch.append(entry)
            worker.leases[lease] = entry
            worker.cached_bytes += 1
        completed = []

        async def call(session, operation, **kwargs):
            if operation == "guidance":
                return {"feedback": ["example"]}
            if operation == "complete":
                completed.append(kwargs)
            return {}

        worker.call = call
        await worker.analyze_batch(None, batch)
        assert len(completed) == 2
        assert completed[0]["refined_first"] is None
        assert completed[0]["refined_second"] is None
        assert completed[1]["refined_first"]["refined"]
        assert completed[1]["refined_second"]["refined"]
        assert not worker.leases and worker.cached_bytes == 0

    asyncio.run(run())


def test_parallel_eta_tracks_worker_claim_during_status_collection(daemon, monkeypatch):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            text = await daemon.submit("text", "sample", "note", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='complete' WHERE item_id=%s",
                    (uuid.UUID(text["item_id"]),),
                )
                await conn.execute(
                    """INSERT INTO analysis_metrics
                       (item_id,kind,duration_seconds,processing_seconds)
                       VALUES (%s,'text',10,10)""",
                    (uuid.UUID(text["item_id"]),),
                )
            await add_image(daemon, "blue")
            client = daemon.remote_worker._client(str(uuid.uuid4()))
            daemon.remote_worker.statistics[client].update(
                completed=1, timed=1, seconds=5
            )
            original_status = daemon.inbox.status

            async def status_and_claim(*args):
                result = await original_status(*args)
                assert (await daemon.remote_worker.claim(str(client)))["job"]
                return result

            monkeypatch.setattr(daemon.inbox, "status", status_and_claim)
            status = await daemon.ingest_status()
            assert status["analysis_eta_seconds"] == pytest.approx(5)
            assert status["analysis_eta_reason"] is None
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_parallel_eta_counts_actual_worker_leases_and_local_batches(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            text = await daemon.submit("text", "sample", "note", False, {})
            await daemon.store.process_next()
            async with await daemon.store.connect() as conn:
                await conn.execute(
                    "UPDATE analysis_jobs SET status='complete' WHERE item_id=%s",
                    (uuid.UUID(text["item_id"]),),
                )
                await conn.execute(
                    """INSERT INTO analysis_metrics
                       (item_id,kind,duration_seconds,processing_seconds)
                       VALUES (%s,'text',10,10)""",
                    (uuid.UUID(text["item_id"]),),
                )
            images = [
                await add_image(daemon, color)
                for color in ("blue", "red", "green", "yellow")
            ]
            client = str(uuid.uuid4())
            lease = (await daemon.remote_worker.claim(client))["job"]["lease"]
            daemon.remote_worker.statistics[uuid.UUID(client)].update(
                completed=1, timed=1, seconds=5
            )
            status = await daemon.ingest_status()
            assert status["queued_analysis"] == 4
            assert status["analysis_eta_seconds"] == pytest.approx(15)

            assigned = daemon.remote_worker.jobs[uuid.UUID(lease)]["item"]["item_id"]
            daemon.local_batch.update(
                uuid.UUID(item["item_id"])
                for item, _ in images
                if uuid.UUID(item["item_id"]) != assigned
            )
            status = await daemon.ingest_status()
            assert status["analysis_eta_seconds"] == pytest.approx(30)
            daemon.local_batch.clear()
            daemon.remote_worker.clients.clear()
            status = await daemon.ingest_status()
            assert status["analysis_eta_seconds"] is None
            assert "lease" in status["analysis_eta_reason"]
        finally:
            await daemon.shutdown()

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
            daemon.remote_worker.jobs[uuid.UUID(lease)]["started"] -= 1000
            result = await daemon.remote_worker.complete(
                client, lease, visual, processing_seconds=2
            )
            assert result == {"complete": True}
            status = (await daemon.ingest_status())["remote_worker_statistics"]
            workers = {worker["id"]: worker for worker in status["workers"]}
            assert status["files_processed"] == 1
            assert 2 <= status["average_seconds"] < 5
            assert workers[client]["files_processed"] == 1
            assert workers[client]["average_seconds"] == status["average_seconds"]
            assert workers[other_client]["files_processed"] == 0
            assert workers[other_client]["average_seconds"] is None
            assert (await daemon.ingest_status())[
                "average_ingest_uptime_seconds"
            ] is None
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
                other_client, other_job["lease"], visual, processing_seconds=4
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
            third, _ = await add_image(daemon, "green")
            untimed = (await daemon.remote_worker.claim(other_client))["job"]
            await daemon.remote_worker.guidance(
                other_client, untimed["lease"], baseline, baseline
            )
            await daemon.remote_worker.complete(other_client, untimed["lease"], visual)
            assert daemon.remote_worker.status()["files_processed"] == 3
            assert daemon.remote_worker.status()["untimed_files"] == 1
            assert (
                daemon.remote_worker.status()["average_seconds"]
                == status["average_seconds"]
            )
            async with await daemon.store.connect() as conn:
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM analysis_metrics WHERE item_id=%s",
                    (third["item_id"],),
                )
                assert (await cursor.fetchone())["n"] == 0
            assert data
            assert second
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_batch_leases_are_fair_renewable_and_releasable(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            for color in ("red", "green", "blue", "yellow"):
                await add_image(daemon, color)
            first, second = str(uuid.uuid4()), str(uuid.uuid4())
            claimed = [
                (await daemon.remote_worker.claim(first, max_leases=8))["job"]
                for _ in range(3)
            ]
            assert claimed[0] and claimed[1] and claimed[2] is None
            other = (await daemon.remote_worker.claim(second, max_leases=8))["job"]
            assert other
            leases = [job["lease"] for job in claimed[:2]]
            result = await daemon.remote_worker.heartbeat_many(first, leases)
            assert result["active"] and set(result["leases"]) == set(leases)
            with pytest.raises(ValueError):
                await daemon.remote_worker.release_many(first, [other["lease"]])
            assert (await daemon.remote_worker.release_many(first, leases)) == {
                "released": 2
            }
            assert len(await daemon.store.analysis_batch_items()) == 3
        finally:
            await daemon.shutdown()

    asyncio.run(run())


def test_batch_heartbeat_revokes_trashed_and_paused_leases(daemon):
    async def run():
        await daemon.initialize()
        daemon.remote_worker.enabled = True
        try:
            await daemon.inbox.set_state("running")
            item, _ = await add_image(daemon, "blue")
            client = str(uuid.uuid4())
            job = (await daemon.remote_worker.claim(client, max_leases=4))["job"]
            await daemon.store.pending_trash([item["item_id"]])
            result = await daemon.remote_worker.heartbeat_many(client, [job["lease"]])
            assert result == {"active": True, "leases": []}
            assert not daemon.remote_worker.jobs
            await daemon.store.trash_restore(item["item_id"])
            job = (await daemon.remote_worker.claim(client, max_leases=4))["job"]
            await daemon.inbox.set_state("paused")
            result = await daemon.remote_worker.heartbeat_many(client, [job["lease"]])
            assert result == {"active": False, "leases": []}
            assert daemon.work_active == 0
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


@pytest.mark.parametrize("batched", [False, True])
def test_desktop_worker_executes_full_remote_flow(
    daemon, tmp_path, monkeypatch, batched
):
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
            if batched:
                for color in ("red", "green", "yellow"):
                    await add_image(daemon, color)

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
                if batched:
                    worker = BatchWorker(
                        "https://canalave.test",
                        token,
                        Vision(),
                        4,
                        None,
                        None,
                        2,
                        1024**3,
                    )
                    batch = await worker.prefetch(session)
                    assert len(batch) == 2
                    await worker.analyze_batch(session, batch)
                    assert not worker.leases
                    assert daemon.remote_worker.completed == 2
                else:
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

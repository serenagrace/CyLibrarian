"""Desktop analysis worker for a private Canalave portal."""

import argparse
import asyncio
import hashlib
import io
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import cv2

from .remote_worker import MAX_IMAGE_BYTES
from .tagger import AnalysisUnavailable, LocalRuntime, Tagger, analysis_protocol
from .vision import VisualAnalyzer


class LocalOllama:
    gpu = True
    on_gpu_oom = None
    endpoint = "http://127.0.0.1:11434"

    async def start(self):
        return self.endpoint

    async def close(self):
        pass


class WorkerDisplay:
    def __init__(self, worker, stream=None):
        self.worker = worker
        self.stream = stream or sys.stdout
        self.interactive = False
        self.message = "Starting"
        self.phase = "Waiting"
        self.completed = 0
        self.failures = 0
        self.model_names = None
        self.models = None
        self.last_warning = None
        self.batch_count = 0
        self.console = None

    def start(self):
        self.interactive = self.stream.isatty()
        if self.interactive and os.name == "nt":
            import ctypes

            kernel = ctypes.windll.kernel32
            kernel.GetStdHandle.argtypes = [ctypes.c_int]
            kernel.GetStdHandle.restype = ctypes.c_void_p
            kernel.GetConsoleMode.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint),
            ]
            kernel.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            handle = kernel.GetStdHandle(-11)
            mode = ctypes.c_uint()
            self.interactive = bool(
                kernel.GetConsoleMode(handle, ctypes.byref(mode))
                and kernel.SetConsoleMode(handle, mode.value | 4)
            )
            if self.interactive:
                self.console = (kernel, handle, mode.value)
        if self.interactive:
            self.stream.write("\x1b[?1049h\x1b[?25l")
            self.render()
        else:
            print(
                f"Worker session: {self.worker.client[:8]}",
                file=self.stream,
                flush=True,
            )

    def close(self):
        if self.interactive:
            self.stream.write("\x1b[?25h\x1b[?1049l")
            self.stream.flush()
            if self.console is not None:
                kernel, handle, mode = self.console
                kernel.SetConsoleMode(handle, mode)

    def warn(self, message):
        self.failures += 1
        self.message = message
        if not self.interactive and message != self.last_warning:
            print(message, file=self.stream, flush=True)
            self.last_warning = message

    def set_models(self, job):
        names = (job["first_model"], job["second_model"])
        if names != self.model_names:
            self.model_names = names
            self.models = None

    @staticmethod
    def model_key(name):
        name = name.casefold()
        return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

    def render(self):
        names = self.model_names
        models = self.models
        lines = [
            "Canalave worker",
            f"Session: {self.worker.client[:8]}",
            f"Status: {self.message}",
            f"Batch size: {getattr(self.worker, 'batch_size', 1)}  "
            f"Completed: {self.completed}  Failed attempts: {self.failures}",
            f"Progress: {self.phase}",
        ]
        if hasattr(self.worker, "leases"):
            lines.append(
                f"Current batch: {self.batch_count}  Reserved: {len(self.worker.leases)}  "
                f"Cached: {self.worker.cached_bytes / 1024**3:.2f} / "
                f"{self.worker.memory_limit / 1024**3:.2f} GiB"
            )
        if not names:
            lines.append("Models: waiting for work")
        elif models is None:
            lines.append("Models: status unavailable")
        else:
            loaded = []
            gpu = []
            for name in names:
                model = models.get(self.model_key(name))
                loaded.append(model is not None)
                size = model.get("size") if model else None
                vram = model.get("size_vram") if model else None
                full_gpu = None
                if model is None:
                    full_gpu = False
                elif type(size) is int and size > 0 and type(vram) is int and vram >= 0:
                    full_gpu = vram >= size
                gpu.append(full_gpu)
                label = "".join(c if c.isprintable() else "?" for c in name)[:42]
                if not model:
                    state = "not loaded"
                elif type(size) is int and size > 0 and type(vram) is int and vram >= 0:
                    state = f"loaded, GPU {min(100, 100 * vram // size)}%"
                else:
                    state = "loaded, GPU usage unknown"
                lines.append(f"{label}: {state}")
            lines.append(
                f"Both loaded: {'yes' if all(loaded) else 'no'}  "
                f"Both fully on GPU: "
                f"{'no' if False in gpu else 'unknown' if None in gpu else 'yes'}"
            )
        lines.append("Ctrl+C to stop")
        columns, rows = shutil.get_terminal_size(fallback=(80, 24))
        text = "\n".join(
            line[: max(1, columns - 1)] for line in lines[: max(1, rows - 1)]
        )
        self.stream.write("\x1b[H\x1b[2J" + text)
        self.stream.flush()

    async def poll_models(self, session):
        runtime = self.worker.runtime
        endpoint = getattr(runtime, "endpoint", None)
        process = getattr(runtime, "process", None)
        if isinstance(runtime, LocalRuntime) and (
            process is None or process.returncode is not None
        ):
            endpoint = None
        self.models = None
        if endpoint and self.model_names:
            try:
                async with session.get(endpoint + "/api/ps") as response:
                    response.raise_for_status()
                    data = await response.json()
                self.models = {
                    self.model_key(model["name"]): model
                    for model in data["models"]
                    if isinstance(model, dict) and isinstance(model.get("name"), str)
                }
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
                pass

    async def refresh(self):
        timeout = aiohttp.ClientTimeout(total=2)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                await self.poll_models(session)
                self.render()
                await asyncio.sleep(2)


def gpu_reserve_mib(budget_gib):
    if not math.isfinite(budget_gib) or budget_gib <= 0:
        raise ValueError("GPU memory budget must be a positive number of GiB")
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        totals = [int(value.strip()) for value in result.stdout.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("Cannot determine NVIDIA GPU memory") from error
    if len(totals) != 1 or totals[0] <= 0:
        raise ValueError("GPU memory budget requires exactly one NVIDIA GPU")
    return max(0, totals[0] - int(min(budget_gib, totals[0] / 1024) * 1024))


class DesktopWorker:
    def __init__(self, origin, token, vision, threads, ssl_context, runtime=None):
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Worker URL must be an HTTPS origin")
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise ValueError("Invalid worker credential")
        self.origin = origin.rstrip("/")
        self.token = token
        self.vision = vision
        self.threads = threads
        self.ssl_context = ssl_context
        self.client = str(uuid.uuid4())
        self.runtime = runtime or LocalOllama()
        self.display = WorkerDisplay(self)

    async def call(self, session, operation, **body):
        async with session.post(
            f"{self.origin}/canalave/worker/{operation}",
            json={"client": self.client, **body},
            headers={"Authorization": f"Bearer {self.token}"},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def image(self, session, job):
        async with session.post(
            f"{self.origin}/canalave/worker/image",
            json={"client": self.client, "lease": job["lease"]},
            headers={"Authorization": f"Bearer {self.token}"},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            data = io.BytesIO()
            digest = hashlib.sha256()
            size = 0
            expected_size = job.get("size_bytes", MAX_IMAGE_BYTES)
            if (
                type(expected_size) is not int
                or not 0 <= expected_size <= MAX_IMAGE_BYTES
            ):
                raise ValueError("Invalid image size")
            async for chunk in response.content.iter_chunked(1024 * 1024):
                size += len(chunk)
                if size > expected_size:
                    raise ValueError("Image exceeds worker limit")
                digest.update(chunk)
                data.write(chunk)
        if digest.hexdigest() != job["sha256"]:
            raise ValueError("Image integrity check failed")
        data.seek(0)
        return data

    async def heartbeat(self, session, lease):
        while True:
            await asyncio.sleep(30)
            if not (await self.call(session, "heartbeat", lease=lease))["active"]:
                raise AnalysisUnavailable("Ingest is paused")

    async def ping(self, session):
        while True:
            await asyncio.sleep(20)
            try:
                await self.call(session, "heartbeat")
            except (aiohttp.ClientError, TimeoutError):
                pass

    async def process(self, session, job):
        lease = job["lease"]
        if job.get("protocol") != analysis_protocol():
            raise ValueError("Worker and server analysis protocols differ")
        self.display.set_models(job)
        heartbeat = asyncio.create_task(self.heartbeat(session, lease))
        try:
            self.display.phase = "Downloading"
            image = await self.image(session, job) if job["kind"] == "image" else None
            started = time.monotonic()
            first = Tagger(
                job["first_model"],
                job["first_model"],
                runtime=self.runtime,
                threads=self.threads,
                gpu=True,
            )
            second = Tagger(
                job["second_model"],
                job["second_model"],
                runtime=self.runtime,
                threads=self.threads,
                gpu=True,
            )
            self.display.phase = "First model"
            _, first_result = await first.analyze(job["kind"], None, job["preview"])
            if heartbeat.done():
                heartbeat.result()
            self.display.phase = "Second model"
            _, second_result = await second.analyze(job["kind"], None, job["preview"])
            if heartbeat.done():
                heartbeat.result()
            options = await self.call(
                session,
                "guidance",
                lease=lease,
                first=first_result,
                second=second_result,
            )
            refined_first = refined_second = None
            if options:
                try:
                    self.display.phase = "Refinement"
                    _, refined_first = await first.analyze(
                        job["kind"], None, job["preview"], **options
                    )
                    if heartbeat.done():
                        heartbeat.result()
                    _, refined_second = await second.analyze(
                        job["kind"], None, job["preview"], **options
                    )
                except AnalysisUnavailable:
                    refined_first = refined_second = None
            if heartbeat.done():
                heartbeat.result()
            self.display.phase = "Visual analysis"
            visual = await asyncio.to_thread(self.vision.analyze, image, job["preview"])
            if heartbeat.done():
                heartbeat.result()
            timing = (
                {"processing_seconds": time.monotonic() - started}
                if job.get("processing_timing")
                else {}
            )
            await self.call(
                session,
                "complete",
                lease=lease,
                visual=visual,
                refined_first=refined_first,
                refined_second=refined_second,
                **timing,
            )
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def run(self):
        self.display.start()
        opencv_set_level = getattr(cv2, "setLogLevel", None)
        opencv_level = None
        monitor = None
        try:
            if self.display.interactive and callable(opencv_set_level):
                opencv_level = opencv_set_level(2)
            if self.display.interactive:
                monitor = asyncio.create_task(self.display.refresh())
            await self._run()
        finally:
            self.display.message = "Stopping"
            try:
                await self.runtime.close()
            finally:
                if monitor is not None:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
                try:
                    if opencv_level is not None:
                        opencv_set_level(opencv_level)
                finally:
                    self.display.close()

    async def _run(self):
        timeout = aiohttp.ClientTimeout(total=180)
        connector = aiohttp.TCPConnector(ssl=self.ssl_context)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector
        ) as session:
            ping = asyncio.create_task(self.ping(session))
            try:
                while True:
                    job = None
                    try:
                        job = (await self.call(session, "claim"))["job"]
                        if job is None:
                            self.display.message = "Waiting for work"
                            self.display.phase = "Waiting"
                            await asyncio.sleep(10)
                            continue
                        self.display.message = "Processing"
                        await self.process(session, job)
                        self.display.completed += 1
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        AnalysisUnavailable,
                        ValueError,
                        KeyError,
                    ):
                        if job is not None:
                            try:
                                await self.call(session, "release", lease=job["lease"])
                            except (aiohttp.ClientError, TimeoutError):
                                pass
                        self.display.warn(
                            "Retrying: check HTTPS, models, Tesseract and vision assets."
                        )
                        await asyncio.sleep(30)
            finally:
                ping.cancel()
                await asyncio.gather(ping, return_exceptions=True)


class BatchWorker(DesktopWorker):
    def __init__(
        self, origin, token, vision, threads, ssl_context, runtime, batch_size, memory
    ):
        super().__init__(origin, token, vision, threads, ssl_context, runtime)
        self.batch_size = batch_size
        self.memory_limit = memory
        self.cached_bytes = 0
        self.leases = {}

    def discard(self, lease):
        entry = self.leases.pop(lease, None)
        if entry is not None:
            self.cached_bytes -= entry["bytes"]
            entry["image"] = None
            entry["job"]["preview"] = ""

    async def release(self, session, leases):
        if not leases:
            return
        try:
            await self.call(session, "release_many", leases=leases)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            pass
        finally:
            for lease in leases:
                self.discard(lease)

    async def renew(self, session):
        while True:
            await asyncio.sleep(30)
            leases = list(self.leases)
            try:
                result = await self.call(session, "heartbeat_many", leases=leases)
                renewed = set(result["leases"])
                for lease in leases:
                    if lease not in renewed:
                        self.discard(lease)
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
                pass

    async def prefetch(self, session):
        batch = []
        for _ in range(self.batch_size):
            job = (await self.call(session, "claim", max_leases=self.batch_size * 2))[
                "job"
            ]
            if job is None:
                break
            lease = job["lease"]
            entry = {"job": job, "image": None, "bytes": 0}
            self.leases[lease] = entry
            batch.append(entry)
            try:
                if job.get("protocol") != analysis_protocol():
                    raise ValueError("Worker and server analysis protocols differ")
                self.display.set_models(job)
                size = job["size_bytes"]
                if type(size) is not int or not 0 <= size <= MAX_IMAGE_BYTES:
                    raise ValueError("Invalid image size")
                needed = size + len(job["preview"].encode("ascii"))
                if self.cached_bytes + needed > self.memory_limit:
                    await self.release(session, [lease])
                    batch.pop()
                    break
                entry["bytes"] = needed
                self.cached_bytes += needed
                if job["kind"] == "image":
                    entry["image"] = await self.image(session, job)
                if lease not in self.leases:
                    batch.pop()
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
                await self.release(session, [lease])
                batch.pop()
                raise
        return batch

    async def analyze_batch(self, session, batch):
        async def stage(entry, name, started):
            job = entry["job"]
            if name in {"first", "second", "refine_first", "refine_second"}:
                if name.startswith("refine_") and (
                    not entry.get("options") or entry.get("refinement_failed")
                ):
                    return
                model = job["first_model" if name.endswith("first") else "second_model"]
                tagger = Tagger(
                    model, model, runtime=self.runtime, threads=self.threads, gpu=True
                )
                options = entry["options"] if name.startswith("refine_") else {}
                try:
                    _, entry[name] = await tagger.analyze(
                        job["kind"], None, job["preview"], **options
                    )
                except AnalysisUnavailable:
                    if not name.startswith("refine_"):
                        raise
                    entry["refinement_failed"] = True
            elif name == "guidance":
                entry["options"] = await self.call(
                    session,
                    "guidance",
                    lease=job["lease"],
                    first=entry["first"],
                    second=entry["second"],
                )
            else:
                visual = await asyncio.to_thread(
                    self.vision.analyze, entry["image"], job["preview"]
                )
                if job["lease"] not in self.leases:
                    return
                await self.call(
                    session,
                    "complete",
                    lease=job["lease"],
                    visual=visual,
                    refined_first=(
                        None
                        if entry.get("refinement_failed")
                        else entry.get("refine_first")
                    ),
                    refined_second=(
                        None
                        if entry.get("refinement_failed")
                        else entry.get("refine_second")
                    ),
                    **(
                        {
                            "processing_seconds": entry.get("processing_seconds", 0)
                            + time.monotonic()
                            - started
                        }
                        if job.get("processing_timing")
                        else {}
                    ),
                )
                self.discard(job["lease"])
                self.display.completed += 1

        for name in (
            "first",
            "second",
            "guidance",
            "refine_first",
            "refine_second",
            "finish",
        ):
            for index, entry in enumerate(batch, 1):
                lease = entry["job"]["lease"]
                if lease not in self.leases:
                    continue
                self.display.phase = (
                    f"{name.replace('_', ' ').title()} {index}/{len(batch)}"
                )
                try:
                    started = time.monotonic()
                    await stage(entry, name, started)
                except (
                    aiohttp.ClientError,
                    TimeoutError,
                    AnalysisUnavailable,
                    ValueError,
                    KeyError,
                ):
                    await self.release(session, [lease])
                    self.display.warn("An item could not be analyzed; it will retry.")
                finally:
                    entry["processing_seconds"] = entry.get("processing_seconds", 0) + (
                        time.monotonic() - started
                    )

    async def _run(self):
        timeout = aiohttp.ClientTimeout(total=180)
        connector = aiohttp.TCPConnector(ssl=self.ssl_context)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=connector
        ) as session:
            heartbeat = asyncio.create_task(self.renew(session))
            upcoming = None
            batch = []
            try:
                while True:
                    try:
                        if not batch:
                            self.display.message = "Prefetching"
                            self.display.phase = "Fetching batch"
                            batch = await self.prefetch(session)
                        if not batch:
                            self.display.message = "Waiting for work"
                            self.display.phase = "Waiting"
                            await asyncio.sleep(10)
                            continue
                        self.display.message = "Processing"
                        self.display.batch_count = len(batch)
                        upcoming = asyncio.create_task(self.prefetch(session))
                        await self.analyze_batch(session, batch)
                        self.display.batch_count = 0
                        batch = await upcoming
                        upcoming = None
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        AnalysisUnavailable,
                        ValueError,
                        KeyError,
                    ):
                        if upcoming is not None:
                            upcoming.cancel()
                            await asyncio.gather(upcoming, return_exceptions=True)
                            upcoming = None
                        await self.release(session, list(self.leases))
                        batch = []
                        self.display.batch_count = 0
                        self.display.warn(
                            "Retrying: check HTTPS, models, vision assets and batch support."
                        )
                        await asyncio.sleep(30)
            finally:
                if upcoming is not None:
                    upcoming.cancel()
                    await asyncio.gather(upcoming, return_exceptions=True)
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                await self.release(session, list(self.leases))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="HTTPS Canalave portal origin")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--vision-models", type=Path, required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--gpu-memory-gib", type=float)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--prefetch-memory-gib", type=float, default=8)
    args = parser.parse_args()
    if not 1 <= args.threads <= 256:
        parser.error("--threads must be between 1 and 256")
    if not 1 <= args.batch_size <= 1024:
        parser.error("--batch-size must be between 1 and 1024")
    if not math.isfinite(args.prefetch_memory_gib) or args.prefetch_memory_gib < 0.25:
        parser.error("--prefetch-memory-gib must be at least 0.25 GiB")
    if args.token_file.is_symlink() or not args.token_file.is_file():
        parser.error("Token file must be a regular file")
    token = args.token_file.read_text(encoding="ascii").strip()
    context = ssl.create_default_context(
        cafile=str(args.ca_file) if args.ca_file else None
    )
    runtime = None
    if args.gpu_memory_gib is not None:
        try:
            reserve = gpu_reserve_mib(args.gpu_memory_gib)
        except ValueError as error:
            parser.error(str(error))
        models = Path(
            os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models"
        )
        runtime = LocalRuntime(models, gpu=True)
        runtime.gpu_reserve_mib = reserve
        runtime.no_prune = True
        runtime.max_loaded_models = 2
        if args.batch_size > 1:
            runtime.keep_alive = "1h"
    arguments = (
        args.url,
        token,
        VisualAnalyzer(args.vision_models, args.threads),
        args.threads,
        context,
        runtime,
    )
    worker = (
        DesktopWorker(*arguments)
        if args.batch_size == 1
        else BatchWorker(
            *arguments, args.batch_size, int(args.prefetch_memory_gib * 1024**3)
        )
    )
    try:
        asyncio.run(worker.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

"""Desktop analysis worker for a private Canalave portal."""

import argparse
import asyncio
import hashlib
import io
import math
import os
import re
import ssl
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from .remote_worker import MAX_IMAGE_BYTES
from .tagger import AnalysisUnavailable, LocalRuntime, Tagger, analysis_protocol
from .vision import VisualAnalyzer


class LocalOllama:
    gpu = True
    on_gpu_oom = None

    async def start(self):
        return "http://127.0.0.1:11434"

    async def close(self):
        pass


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
            data = bytearray()
            async for chunk in response.content.iter_chunked(1024 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("Image exceeds worker limit")
        if hashlib.sha256(data).hexdigest() != job["sha256"]:
            raise ValueError("Image integrity check failed")
        return io.BytesIO(data)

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
        heartbeat = asyncio.create_task(self.heartbeat(session, lease))
        try:
            image = await self.image(session, job) if job["kind"] == "image" else None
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
            _, first_result = await first.analyze(job["kind"], None, job["preview"])
            if heartbeat.done():
                heartbeat.result()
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
            visual = await asyncio.to_thread(self.vision.analyze, image, job["preview"])
            if heartbeat.done():
                heartbeat.result()
            await self.call(
                session,
                "complete",
                lease=lease,
                visual=visual,
                refined_first=refined_first,
                refined_second=refined_second,
            )
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def run(self):
        try:
            await self._run()
        finally:
            await self.runtime.close()

    async def _run(self):
        print(f"Worker session: {self.client[:8]}", flush=True)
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
                            await asyncio.sleep(10)
                            continue
                        await self.process(session, job)
                        print("Analysis completed.", flush=True)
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
                        print(
                            "Worker unavailable; check HTTPS, local models, Tesseract, "
                            "and vision assets. Retrying.",
                            flush=True,
                        )
                        await asyncio.sleep(30)
            finally:
                ping.cancel()
                await asyncio.gather(ping, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="HTTPS Canalave portal origin")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--vision-models", type=Path, required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--gpu-memory-gib", type=float)
    args = parser.parse_args()
    if not 1 <= args.threads <= 256:
        parser.error("--threads must be between 1 and 256")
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
    worker = DesktopWorker(
        args.url,
        token,
        VisualAnalyzer(args.vision_models, args.threads),
        args.threads,
        context,
        runtime,
    )
    try:
        asyncio.run(worker.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

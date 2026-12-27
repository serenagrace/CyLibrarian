"""Private, bounded browser playback and thumbnail cache."""

import asyncio
import os
import secrets
import stat
from collections import OrderedDict

VIDEO_INPUT_FORMATS = {
    "video/mp4": "mov",
    "video/quicktime": "mov",
    "video/webm": "matroska",
    "video/x-matroska": "matroska",
    "video/x-msvideo": "avi",
    "video/mpeg": "mpeg",
    "video/x-mpegvideo": "mpegvideo",
    "video/mp2t": "mpegts",
    "video/x-ms-wmv": "asf",
}


class MediaError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class ImagePreviewCache:
    def __init__(self, max_bytes=256 * 1024 * 1024, max_entries=4096):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.size = 0
        self.entries = OrderedDict()
        self.locks = {}
        self.slots = asyncio.Semaphore(2)

    def cached(self, key):
        value = self.entries.get(key)
        if value is not None:
            self.entries.move_to_end(key)
        return value

    async def get(self, key, generate):
        value = self.cached(key)
        if value is not None:
            return value
        entry = self.locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                value = self.cached(key)
                if value is not None:
                    return value
                async with self.slots:
                    value = await generate()
                if value is not None and len(value) <= self.max_bytes:
                    while self.entries and (
                        self.size + len(value) > self.max_bytes
                        or len(self.entries) >= self.max_entries
                    ):
                        _, evicted = self.entries.popitem(last=False)
                        self.size -= len(evicted)
                    if self.max_entries:
                        self.entries[key] = value
                        self.size += len(value)
                return value
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self.locks[key]


class VideoCache:
    def __init__(self, root):
        self.root = root
        self.slots = asyncio.Semaphore(2)
        self.locks = {}

    @staticmethod
    def source_exists(path, fd):
        try:
            source = os.stat(path, follow_symlinks=False)
            opened = os.fstat(fd)
            return (
                stat.S_ISREG(source.st_mode)
                and opened.st_nlink > 0
                and (source.st_dev, source.st_ino) == (opened.st_dev, opened.st_ino)
            )
        except OSError:
            return False

    @staticmethod
    async def stop(process):
        if process.returncode is not None:
            return
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()

    async def get(self, digest, source, source_fd, container, thumbnail, validate):
        key = (digest, thumbnail)
        entry = self.locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._get(
                    digest, source, source_fd, container, thumbnail, validate
                )
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self.locks[key]

    async def _get(self, digest, source, source_fd, container, thumbnail, validate):
        async with self.slots:
            directory = self.root / "previews"
            try:
                directory.mkdir(mode=0o700, exist_ok=True)
                directory_fd = os.open(
                    directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                try:
                    os.fchmod(directory_fd, 0o700)
                except OSError:
                    os.close(directory_fd)
                    raise
            except OSError:
                raise MediaError(503, "Video cache unavailable") from None
            try:
                name = digest + (".jpg" if thumbnail else ".mp4")
                if not self.source_exists(source, source_fd):
                    raise MediaError(404, "Video no longer exists")
                try:
                    cached = os.open(
                        name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
                    )
                except FileNotFoundError:
                    cached = None
                if cached is not None:
                    info = os.fstat(cached)
                    if stat.S_ISREG(info.st_mode) and info.st_size:
                        try:
                            os.fchmod(cached, 0o600)
                        except OSError:
                            os.close(cached)
                            raise
                        return cached
                    os.close(cached)
                    raise MediaError(503, "Invalid video cache")

                temporary = f".{digest}-{secrets.token_hex(16)}.tmp"
                output_fd = os.open(
                    temporary,
                    os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )
                try:
                    os.fchmod(output_fd, 0o600)
                    input_format = VIDEO_INPUT_FORMATS[container]
                    args = [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-threads",
                        "2",
                        "-filter_threads",
                        "1",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-f",
                        input_format,
                        "-i",
                        f"/proc/self/fd/{source_fd}",
                        "-map",
                        "0:V:0",
                    ]
                    if thumbnail:
                        args += [
                            "-frames:v",
                            "1",
                            "-vf",
                            "scale=640:640:force_original_aspect_ratio=decrease",
                            "-c:v",
                            "mjpeg",
                            "-threads",
                            "1",
                            "-f",
                            "image2",
                        ]
                    else:
                        args += [
                            "-map",
                            "0:a:0?",
                            "-vf",
                            "scale=w='min(1280,iw)':h='min(720,ih)':"
                            "force_original_aspect_ratio=decrease:force_divisible_by=2",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "veryfast",
                            "-pix_fmt",
                            "yuv420p",
                            "-threads",
                            "2",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "128k",
                            "-movflags",
                            "+faststart",
                            "-f",
                            "mp4",
                        ]
                    args += ["-y", f"/proc/self/fd/{output_fd}"]
                    launch = asyncio.create_task(
                        asyncio.create_subprocess_exec(
                            *args,
                            stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.DEVNULL,
                            pass_fds=(source_fd, output_fd),
                        )
                    )
                    try:
                        process = await asyncio.shield(launch)
                    except asyncio.CancelledError:
                        try:
                            process = await launch
                        except OSError:
                            pass
                        else:
                            await self.stop(process)
                        raise
                    except OSError:
                        raise MediaError(503, "Video converter unavailable") from None
                    try:
                        await asyncio.wait_for(
                            process.wait(), 120 if thumbnail else 900
                        )
                    except asyncio.TimeoutError:
                        await self.stop(process)
                        raise MediaError(503, "Video conversion timed out") from None
                    except asyncio.CancelledError:
                        await self.stop(process)
                        raise
                    if process.returncode != 0 or os.fstat(output_fd).st_size == 0:
                        raise MediaError(415, "Video could not be converted")
                    if not await validate() or not self.source_exists(
                        source, source_fd
                    ):
                        raise MediaError(404, "Video no longer exists")
                    os.replace(
                        temporary,
                        name,
                        src_dir_fd=directory_fd,
                        dst_dir_fd=directory_fd,
                    )
                    if not self.source_exists(source, source_fd):
                        published = os.stat(
                            name, dir_fd=directory_fd, follow_symlinks=False
                        )
                        output = os.fstat(output_fd)
                        if (published.st_dev, published.st_ino) == (
                            output.st_dev,
                            output.st_ino,
                        ):
                            os.unlink(name, dir_fd=directory_fd)
                        raise MediaError(404, "Video no longer exists")
                    return os.open(
                        name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
                    )
                finally:
                    os.close(output_fd)
                    try:
                        os.unlink(temporary, dir_fd=directory_fd)
                    except FileNotFoundError:
                        pass
            except OSError:
                raise MediaError(503, "Video cache unavailable") from None
            finally:
                os.close(directory_fd)

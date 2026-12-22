import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from cylibrarian import media, video, web

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42" + b"video data"
MATROSKA = b"\x1a\x45\xdf\xa3\x8b\x42\x82\x88matroska" + b"video data"
WEBM = b"\x1a\x45\xdf\xa3\x87\x42\x82\x84webm" + b"video data"
ITEM_ID = "00000000-0000-0000-0000-000000000001"


def test_video_capture_date_uses_valid_embedded_tags(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"synthetic")
    monkeypatch.setattr(video.shutil, "which", lambda name: "/usr/bin/ffprobe")
    result = SimpleNamespace(
        stdout=json.dumps(
            {
                "format": {"tags": {"creation_time": "invalid"}},
                "streams": [{"tags": {"creation_time": "2021-08-03T23:00:00-05:00"}}],
            }
        ).encode()
    )
    monkeypatch.setattr(video.subprocess, "run", lambda *args, **kwargs: result)
    assert video.video_capture_date(source, source.name) == "2021-08-03"
    result.stdout = b'{"format": {}, "streams": []}'
    assert video.video_capture_date(source, source.name) is None


@pytest.mark.parametrize(
    ("name", "content", "media_type", "disposition"),
    [
        ("misnamed.webm", MP4, "video/mp4", "inline"),
        ("misnamed.m4v", MATROSKA, "video/x-matroska", "inline"),
        ("video.mkv", MATROSKA, "video/x-matroska", "inline"),
        ("video.m4v", MP4, "video/mp4", "inline"),
        ("misnamed.mp4", WEBM, "video/webm", "inline"),
        (
            "video.3gp",
            MP4,
            "application/octet-stream",
            'attachment; filename="canalave-download"',
        ),
        ("photo.jpg", b"non-video bytes", "image/jpeg", "inline"),
        (
            "unknown.m4v",
            b"\x1a\x45\xdf\xa3\x8b\x42\x82\x88broken",
            "application/octet-stream",
            'attachment; filename="canalave-download"',
        ),
    ],
)
def test_video_container_type_and_ranges(
    tmp_path, monkeypatch, name, content, media_type, disposition
):
    digest = hashlib.sha256(content).hexdigest()
    blob = tmp_path / "blobs" / digest[:2] / digest
    blob.parent.mkdir(parents=True)
    blob.write_bytes(content)
    monkeypatch.setattr(web, "load_credentials", lambda path: ("", "", "proxy-key"))

    async def request(daemon, operation, **kwargs):
        assert daemon == "LibrarianDaemon"
        assert operation == "portal_blob"
        return {
            "found": True,
            "archived": True,
            "kind": "file",
            "sha256": digest,
            "name": name,
        }

    context = SimpleNamespace(
        config={
            "canalave.portal_enabled": True,
            "canalave.portal_password_bypass": True,
            "canalave.portal_origin": "https://canalave.test",
            "canalave.portal_networks": ["127.0.0.0/8"],
            "canalave.path": str(tmp_path),
        },
        request=request,
    )
    app = FastAPI()
    app.include_router(web.create_router(context))

    async def run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://canalave.test",
            headers={"x-canalave-proxy-key": "proxy-key"},
        ) as client:
            login = await client.post(
                "/canalave/api/login",
                json={},
                headers={"origin": "https://canalave.test"},
            )
            assert login.status_code == 204
            url = f"/canalave/media/{ITEM_ID}"
            response = await client.get(url)
            assert response.status_code == 200
            assert response.content == content
            assert response.headers["content-type"] == media_type
            assert response.headers["content-disposition"] == disposition
            assert response.headers["x-content-type-options"] == "nosniff"
            for value, expected, content_range in (
                ("bytes=0-9", content[:10], f"bytes 0-9/{len(content)}"),
                (
                    "bytes=-4",
                    content[-4:],
                    f"bytes {len(content)-4}-{len(content)-1}/{len(content)}",
                ),
                ("bytes=4-", content[4:], f"bytes 4-{len(content)-1}/{len(content)}"),
            ):
                response = await client.get(url, headers={"range": value})
                assert response.status_code == 206
                assert response.content == expected
                assert response.headers["content-type"] == media_type
                assert response.headers["content-range"] == content_range
                assert int(response.headers["content-length"]) == len(expected)
            response = await client.get(url, headers={"range": "bytes=999-"})
            assert response.status_code == 416
            assert response.headers["content-range"] == f"bytes */{len(content)}"
            if name == "unknown.m4v":
                response = await client.get(url, params={"playback": "true"})
                assert response.status_code == 415
                assert response.json()["detail"] == "Unsupported video container"
            if name == "video.m4v":

                async def missing_converter(*args, **kwargs):
                    raise FileNotFoundError

                monkeypatch.setattr(
                    media.asyncio, "create_subprocess_exec", missing_converter
                )
                response = await client.get(url, params={"playback": "true"})
                assert response.status_code == 503
                assert response.json()["detail"] == "Video converter unavailable"
                assert blob.read_bytes() == content
                assert list((tmp_path / "previews").iterdir()) == []

    asyncio.run(run())


def test_container_detection_rejects_truncated_headers_and_image_brands():
    assert web.video_container_type(MP4[:12]) is None
    assert web.video_container_type(MATROSKA[:10]) is None
    assert web.video_container_type(b"\x00\x00\x00\x10ftypheic\x00\x00\x00\x00") is None
    assert (
        web.video_container_type(b"\x00\x00\x00\x10ftypqt  \x00\x00\x00\x00")
        == "video/quicktime"
    )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
def test_new_formats_have_safe_portal_previews(tmp_path, monkeypatch):
    source = tmp_path / "source.wmv"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=32x32:r=5:d=1",
            "-c:v",
            "wmv2",
            "-threads",
            "1",
            str(source),
        ],
        check=True,
    )
    contents = {
        ITEM_ID: ("clip.wmv", source.read_bytes()),
        "00000000-0000-0000-0000-000000000002": (
            "graphic.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>',
        ),
    }
    items = {}
    for item_id, (name, data) in contents.items():
        digest = hashlib.sha256(data).hexdigest()
        blob = tmp_path / "blobs" / digest[:2] / digest
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(data)
        items[item_id] = {
            "found": True,
            "archived": True,
            "kind": "file",
            "sha256": digest,
            "name": name,
        }
    monkeypatch.setattr(web, "load_credentials", lambda path: ("", "", "proxy-key"))

    async def request(daemon, operation, **kwargs):
        return items[kwargs["item_id"]]

    context = SimpleNamespace(
        config={
            "canalave.portal_enabled": True,
            "canalave.portal_password_bypass": True,
            "canalave.portal_origin": "https://canalave.test",
            "canalave.portal_networks": ["127.0.0.0/8"],
            "canalave.path": str(tmp_path),
        },
        request=request,
    )
    app = FastAPI()
    app.include_router(web.create_router(context))

    async def run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://canalave.test",
            headers={"x-canalave-proxy-key": "proxy-key"},
        ) as client:
            login = await client.post(
                "/canalave/api/login",
                json={},
                headers={"origin": "https://canalave.test"},
            )
            assert login.status_code == 204
            for item_id in items:
                response = await client.get(
                    f"/canalave/media/{item_id}", params={"preview": "true"}
                )
                assert response.status_code == 200
                assert response.headers["content-type"] == "image/jpeg"
            response = await client.get(
                f"/canalave/media/{ITEM_ID}", params={"playback": "true"}
            )
            assert response.status_code == 200
            assert response.headers["content-type"] == "video/mp4"
            svg = await client.get(
                "/canalave/media/00000000-0000-0000-0000-000000000002"
            )
            assert svg.headers["content-disposition"].startswith("attachment")

    asyncio.run(run())


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="ffmpeg and ffprobe are required for video playback tests",
)
def test_video_playback_and_thumbnail_cache(tmp_path, monkeypatch):
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=65x49:rate=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "1",
            "-c:v",
            "ffv1",
            "-threads",
            "1",
            "-pix_fmt",
            "bgr0",
            "-c:a",
            "pcm_s16le",
            str(source),
        ],
        check=True,
    )
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    blob = tmp_path / "blobs" / digest[:2] / digest
    blob.parent.mkdir(parents=True)
    source.rename(blob)
    monkeypatch.setattr(web, "load_credentials", lambda path: ("", "", "proxy-key"))

    async def request(daemon, operation, **kwargs):
        assert operation == "portal_blob"
        return {
            "found": True,
            "archived": True,
            "kind": "file",
            "sha256": digest,
            "name": "misnamed.m4v",
        }

    app = FastAPI()
    app.include_router(
        web.create_router(
            SimpleNamespace(
                config={
                    "canalave.portal_enabled": True,
                    "canalave.portal_password_bypass": True,
                    "canalave.portal_origin": "https://canalave.test",
                    "canalave.portal_networks": ["127.0.0.0/8"],
                    "canalave.path": str(tmp_path),
                },
                request=request,
            )
        )
    )
    spawn = asyncio.create_subprocess_exec
    launches = []

    async def counted_spawn(*args, **kwargs):
        launches.append(args[0])
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(media.asyncio, "create_subprocess_exec", counted_spawn)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
            base_url="https://canalave.test",
            headers={"x-canalave-proxy-key": "proxy-key"},
        ) as client:
            assert (
                await client.post(
                    "/canalave/api/login",
                    json={},
                    headers={"origin": "https://canalave.test"},
                )
            ).status_code == 204
            url = f"/canalave/media/{ITEM_ID}"
            thumbnail = await client.get(url, params={"preview": "true"})
            assert thumbnail.status_code == 200
            assert thumbnail.headers["content-type"] == "image/jpeg"
            outputs = await asyncio.gather(
                *[client.get(url, params={"playback": "true"}) for _ in range(2)]
            )
            assert all(response.status_code == 200 for response in outputs)
            assert outputs[0].content == outputs[1].content
            assert outputs[0].headers["content-type"] == "video/mp4"
            playback = outputs[0].content
            part = await client.get(
                url, params={"playback": "true"}, headers={"range": "bytes=3-12"}
            )
            assert part.status_code == 206 and part.content == playback[3:13]
            assert (await client.get(url)).content == original
            assert len(launches) == 2
            assert (
                await client.get(url, params={"preview": "true", "playback": "true"})
            ).status_code == 400

    asyncio.run(run())
    cache = tmp_path / "previews"
    assert os.stat(cache).st_mode & 0o777 == 0o700
    assert os.stat(cache / (digest + ".mp4")).st_mode & 0o777 == 0o600
    assert os.stat(cache / (digest + ".jpg")).st_mode & 0o777 == 0o600
    assert blob.read_bytes() == original
    with Image.open(cache / (digest + ".jpg")) as image:
        assert image.format == "JPEG"
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,width,height",
            "-of",
            "json",
            str(cache / (digest + ".mp4")),
        ],
        capture_output=True,
        check=True,
    )
    streams = json.loads(probe.stdout)["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    assert (video["codec_name"], video["pix_fmt"]) == ("h264", "yuv420p")
    assert video["width"] % 2 == 0 and video["height"] % 2 == 0
    assert any(
        stream["codec_type"] == "audio" and stream["codec_name"] == "aac"
        for stream in streams
    )


def test_conversion_cancellation_terminates_process_and_removes_partial(
    tmp_path, monkeypatch
):
    source = tmp_path / "source"
    source.write_bytes(MP4)
    digest = hashlib.sha256(MP4).hexdigest()
    cache = media.VideoCache(tmp_path)
    started = asyncio.Event()
    stopped = asyncio.Event()

    class Process:
        returncode = None

        async def wait(self):
            started.set()
            await stopped.wait()
            self.returncode = -15
            return self.returncode

        def terminate(self):
            stopped.set()

    async def spawn(*args, **kwargs):
        return Process()

    async def validate():
        return True

    async def run():
        monkeypatch.setattr(media.asyncio, "create_subprocess_exec", spawn)
        fd = os.open(source, os.O_RDONLY)
        try:
            task = asyncio.create_task(
                cache.get(digest, source, fd, "video/mp4", False, validate)
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stopped.is_set()
        finally:
            os.close(fd)

    asyncio.run(run())
    assert list((tmp_path / "previews").iterdir()) == []


def test_deleted_source_is_not_published_to_cache(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(MP4)
    digest = hashlib.sha256(MP4).hexdigest()
    cache = media.VideoCache(tmp_path)

    class Process:
        returncode = 0

        async def wait(self):
            return 0

    async def spawn(*args, **kwargs):
        os.write(kwargs["pass_fds"][1], b"synthetic output")
        return Process()

    async def validate():
        source.unlink()
        return True

    async def run():
        monkeypatch.setattr(media.asyncio, "create_subprocess_exec", spawn)
        fd = os.open(source, os.O_RDONLY)
        try:
            with pytest.raises(media.MediaError) as error:
                await cache.get(digest, source, fd, "video/mp4", False, validate)
            assert error.value.status == 404
        finally:
            os.close(fd)

    asyncio.run(run())
    assert list((tmp_path / "previews").iterdir()) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
def test_invalid_video_does_not_leave_cache(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(MP4)
    digest = hashlib.sha256(MP4).hexdigest()

    async def validate():
        return True

    async def run():
        fd = os.open(source, os.O_RDONLY)
        try:
            with pytest.raises(media.MediaError) as error:
                await media.VideoCache(tmp_path).get(
                    digest, source, fd, "video/mp4", False, validate
                )
            assert error.value.status == 415
        finally:
            os.close(fd)

    asyncio.run(run())
    assert source.read_bytes() == MP4
    assert list((tmp_path / "previews").iterdir()) == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
@pytest.mark.parametrize(
    ("format_name", "codec", "extra", "expected"),
    [
        ("avi", "mpeg2video", [], "video/x-msvideo"),
        ("asf", "wmv2", [], "video/x-ms-wmv"),
        ("mpeg", "mpeg2video", [], "video/mpeg"),
        ("mpegts", "mpeg2video", [], "video/mp2t"),
        ("mpegts", "mpeg2video", ["-mpegts_m2ts_mode", "1"], "video/mp2t"),
        ("3gp", "mpeg4", [], "video/mp4"),
    ],
)
def test_additional_video_containers_convert(
    tmp_path, format_name, codec, extra, expected
):
    source = tmp_path / "source"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=25",
            "-t",
            "0.4",
            "-c:v",
            codec,
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            *extra,
            "-f",
            format_name,
            str(source),
        ],
        check=True,
    )
    content = source.read_bytes()
    container = web.video_container_type(content[:4096])
    assert container == expected
    digest = hashlib.sha256(content).hexdigest()

    async def validate():
        return True

    async def run():
        fd = os.open(source, os.O_RDONLY)
        try:
            output = await media.VideoCache(tmp_path).get(
                digest, source, fd, container, False, validate
            )
            try:
                assert web.video_container_type(os.read(output, 4096)) == "video/mp4"
            finally:
                os.close(output)
        finally:
            os.close(fd)

    asyncio.run(run())
    assert source.read_bytes() == content

"""Bounded local frame sampling for video analysis."""

import base64
import io
import json
import math
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from .tagger import AnalysisUnavailable

FORMATS = {
    ".mp4": "mov",
    ".mov": "mov",
    ".m4v": "mov",
    ".3gp": "mov",
    ".mkv": "matroska",
    ".webm": "matroska",
    ".avi": "avi",
    ".wmv": "asf",
}


def video_capture_date(path, name):
    format_name = FORMATS.get(Path(name).suffix.lower())
    if not format_name:
        return None
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise AnalysisUnavailable("Local video metadata tools unavailable")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            probe = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    format_name,
                    "-show_entries",
                    "format_tags=creation_time,com.apple.quicktime.creationdate:"
                    "stream_tags=creation_time",
                    "-of",
                    "json",
                    f"/proc/self/fd/{fd}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                pass_fds=(fd,),
                timeout=30,
                check=True,
            )
        finally:
            os.close(fd)
    except subprocess.CalledProcessError:
        return None
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AnalysisUnavailable("Local video metadata tools unavailable") from error
    try:
        result = json.loads(probe.stdout)
        tags = [result.get("format", {}).get("tags", {})]
        tags.extend(stream.get("tags", {}) for stream in result.get("streams", []))
        for group in tags:
            for key in ("com.apple.quicktime.creationdate", "creation_time"):
                value = group.get(key)
                if isinstance(value, str):
                    try:
                        return (
                            datetime.fromisoformat(value.replace("Z", "+00:00"))
                            .date()
                            .isoformat()
                        )
                    except ValueError:
                        continue
    except (ValueError, TypeError, AttributeError):
        return None
    return None


def video_preview(path, name, threads=2):
    format_name = FORMATS.get(Path(name).suffix.lower())
    if not format_name:
        return None
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise AnalysisUnavailable("Local video tools unavailable")
    common = ["-protocol_whitelist", "file,pipe", "-f", format_name]
    try:
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                *common,
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
        duration = float(json.loads(probe.stdout)["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Invalid duration")
        frames = []
        fractions = []
        for fraction in (0.15, 0.5, 0.85):
            output = subprocess.run(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-threads",
                    str(threads),
                    "-filter_threads",
                    "1",
                    *common,
                    "-ss",
                    str(duration * fraction),
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=640:640:force_original_aspect_ratio=decrease",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-threads",
                    "1",
                    "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
            if output.returncode or not output.stdout:
                continue
            if len(output.stdout) > 8 * 1024 * 1024:
                raise ValueError("Invalid video frame")
            with Image.open(io.BytesIO(output.stdout)) as frame:
                frame.load()
                frames.append(frame.convert("RGB"))
                fractions.append(fraction)
        if not frames:
            raise ValueError("No video frames")
        montage = Image.new(
            "RGB",
            (
                max(frame.width for frame in frames),
                sum(frame.height for frame in frames),
            ),
        )
        y = 0
        for frame in frames:
            montage.paste(frame, (0, y))
            y += frame.height
        output = io.BytesIO()
        montage.save(output, format="JPEG", quality=85)
        return (
            {"duration_seconds": duration, "sample_fractions": fractions},
            base64.b64encode(output.getvalue()).decode("ascii"),
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        subprocess.SubprocessError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
    ) as error:
        raise AnalysisUnavailable("Local video sampling failed") from error

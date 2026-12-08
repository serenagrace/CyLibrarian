"""Bounded local frame sampling for video analysis."""

import base64
import io
import json
import math
import shutil
import subprocess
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
}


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
                check=True,
            )
            if not output.stdout:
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

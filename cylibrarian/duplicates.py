"""Conservative, encoding-independent still-image comparison."""

import warnings

import cv2
import numpy as np
from PIL import Image, ImageOps


def image_signature(path):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as source:
                if getattr(source, "n_frames", 1) != 1:
                    return None
                image = ImageOps.exif_transpose(source)
                width, height = image.size
                if min(width, height) < 64:
                    return None
                image = image.convert("RGBA")
                background = Image.new("RGBA", image.size, "white")
                background.alpha_composite(image)
                image = background.convert("RGB")
                image.thumbnail((512, 512), Image.Resampling.LANCZOS)
                rgb = np.asarray(image).copy()
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        if float(gray.std()) < 12:
            return None
        small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
        frequencies = cv2.dct(small.astype(np.float32))[:8, :8].flatten()
        median = np.median(frequencies[1:])
        fingerprint = "".join("1" if value > median else "0" for value in frequencies)
        return width, height, fingerprint, rgb
    except (
        OSError,
        ValueError,
        cv2.error,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        return None


def same_image(left, right):
    if left is None or right is None:
        return False
    lw, lh, fingerprint, a = left
    rw, rh, other, b = right
    if abs(lw / lh - rw / rh) / (lw / lh) > 0.003:
        return False
    if sum(x != y for x, y in zip(fingerprint, other)) > 8:
        return False
    width, height = min(a.shape[1], b.shape[1]), min(a.shape[0], b.shape[0])
    a = cv2.resize(a, (width, height), interpolation=cv2.INTER_AREA).astype(np.float32)
    b = cv2.resize(b, (width, height), interpolation=cv2.INTER_AREA).astype(np.float32)
    if float(np.mean(np.abs(a - b))) > 5:
        return False
    # Local structure rejects lookalikes, crops, overlays, and adjacent burst frames.
    for size in (2, 4):
        x = cv2.resize(a, (width // size, height // size), interpolation=cv2.INTER_AREA)
        y = cv2.resize(b, (width // size, height // size), interpolation=cv2.INTER_AREA)
        mx = cv2.GaussianBlur(x, (11, 11), 1.5)
        my = cv2.GaussianBlur(y, (11, 11), 1.5)
        vx = np.maximum(0, cv2.GaussianBlur(x * x, (11, 11), 1.5) - mx * mx)
        vy = np.maximum(0, cv2.GaussianBlur(y * y, (11, 11), 1.5) - my * my)
        covariance = cv2.GaussianBlur(x * y, (11, 11), 1.5) - mx * my
        similarity = ((2 * mx * my + 6.5025) * (2 * covariance + 58.5225)) / (
            (mx * mx + my * my + 6.5025) * (vx + vy + 58.5225)
        )
        if float(np.mean(similarity)) < 0.97:
            return False
        if float(np.quantile(np.mean(similarity, axis=2), 0.01)) < 0.85:
            return False
    return True

"""CPU-only image classifiers and OCR."""

import base64
import io
import os
import re
import shutil
import subprocess
import warnings

import cv2
import numpy as np
from PIL import Image, ImageOps

from .tagger import AnalysisUnavailable


class VisualAnalyzer:
    def __init__(self, models, threads=2):
        self.models = models
        self.threads = threads
        self.classifier = None
        self.labels = None
        self.detector = None
        self.recognizer = None

    def analyze(self, path, preview):
        if self.classifier is None:
            try:
                cv2.setNumThreads(self.threads)
                self.classifier = cv2.dnn.readNet(str(self.models / "mobilenet.onnx"))
                self.classifier.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
                self.classifier.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
                self.labels = (
                    (self.models / "imagenet-labels.txt").read_text().splitlines()
                )
                if len(self.labels) != 1000:
                    raise ValueError("Invalid classification labels")
                self.detector = cv2.FaceDetectorYN.create(
                    str(self.models / "yunet.onnx"), "", (320, 320), 0.9, 0.3, 5000
                )
                self.recognizer = cv2.FaceRecognizerSF.create(
                    str(self.models / "sface.onnx"), ""
                )
            except (OSError, ValueError, cv2.error) as error:
                self.classifier = None
                raise AnalysisUnavailable(
                    "Local image classifier unavailable"
                ) from error
        try:
            image = cv2.imdecode(
                np.frombuffer(base64.b64decode(preview, validate=True), dtype=np.uint8),
                cv2.IMREAD_COLOR,
            )
            if image is None:
                raise ValueError("Invalid preview")
            height, width = image.shape[:2]
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            reduced = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
            similarity_hash = None
            if float(gray.std()) >= 10:
                similarity_hash = "".join(
                    "1" if value else "0"
                    for value in (reduced[:, 1:] > reduced[:, :-1]).flatten()
                )
            detected = None
            if width >= 32 and height >= 32:
                self.detector.setInputSize((width, height))
                detected = self.detector.detect(image)[1]
            faces = []
            if detected is not None:
                for face in sorted(detected, key=lambda value: (value[1], value[0])):
                    x, y, w, h = (float(value) for value in face[:4])
                    if w <= 0 or h <= 0:
                        continue
                    crop = self.recognizer.alignCrop(image, face)
                    feature = self.recognizer.feature(crop).reshape(-1)
                    norm = np.linalg.norm(feature)
                    if not np.isfinite(norm) or norm == 0:
                        continue
                    faces.append(
                        {
                            "box": [x / width, y / height, w / width, h / height],
                            "embedding": (feature / norm).tolist(),
                        }
                    )
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            rgb = cv2.resize(rgb, (256, 256))[16:240, 16:240]
            array = rgb.astype(np.float32) / 255.0
            array = (
                array - np.array([0.485, 0.456, 0.406], dtype=np.float32)
            ) / np.array([0.229, 0.224, 0.225], dtype=np.float32)
            self.classifier.setInput(array.transpose(2, 0, 1)[None])
            logits = self.classifier.forward().reshape(-1)
            if len(logits) != len(self.labels):
                raise ValueError("Invalid classifier output")
            weights = np.exp(logits - np.max(logits))
            probabilities = weights / np.sum(weights)
            tags = []
            for index in np.argsort(probabilities)[-3:][::-1]:
                if probabilities[index] < 0.5:
                    continue
                name = self.labels[index].split(",")[0].lower().strip()
                if 1 <= len(name) <= 64 and re.fullmatch(r"[\w -]+", name):
                    tags.append(name)
            ocr_source = (
                path if path is not None else io.BytesIO(base64.b64decode(preview))
            )
            return {
                "tags": tags,
                "ocr": self.ocr(ocr_source),
                "faces": faces,
                "similarity_hash": similarity_hash,
            }
        except (ValueError, cv2.error) as error:
            raise AnalysisUnavailable("Local image classifier failed") from error

    def ocr(self, path):
        tesseract = shutil.which("tesseract")
        if not tesseract:
            raise AnalysisUnavailable("Local OCR is not installed")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(path) as image:
                    image = ImageOps.exif_transpose(image)
                    image.thumbnail((4096, 4096))
                    image = image.convert("RGB")
                    if max(image.size) < 1200:
                        scale = min(2, 1200 / max(image.size))
                        image = image.resize(
                            (
                                max(1, round(image.width * scale)),
                                max(1, round(image.height * scale)),
                            ),
                            Image.Resampling.LANCZOS,
                        )
                    data = io.BytesIO()
                    image.save(data, format="PNG")
            env = dict(os.environ, OMP_THREAD_LIMIT=str(self.threads))
            result = subprocess.run(
                [tesseract, "stdin", "stdout"],
                input=data.getvalue(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=300,
                check=True,
            )
            if len(result.stdout) > 1024 * 1024:
                raise ValueError("OCR output is too large")
            return result.stdout.decode("utf-8").replace("\x00", "")
        except (
            OSError,
            ValueError,
            UnicodeError,
            subprocess.SubprocessError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ) as error:
            raise AnalysisUnavailable("Local OCR failed") from error

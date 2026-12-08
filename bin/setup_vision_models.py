#!/usr/bin/env python3
"""Install checksum-pinned local vision assets without overwriting existing files."""

import argparse
import hashlib
import os
import tempfile
import urllib.request
from pathlib import Path

REVISION = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
ZOO = f"https://media.githubusercontent.com/media/opencv/opencv_zoo/{REVISION}/"
RAW = f"https://raw.githubusercontent.com/opencv/opencv_zoo/{REVISION}/"
ASSETS = {
    "mobilenet.onnx": (
        ZOO
        + "models/image_classification_mobilenet/image_classification_mobilenetv2_2022apr.onnx",
        "c0c3f76d93fa3fd6580652a45618618a220fced18babf65774ed169de0432ad5",
    ),
    "yunet.onnx": (
        ZOO + "models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    ),
    "sface.onnx": (
        ZOO + "models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    ),
    "LICENSE.opencv-zoo": (
        RAW + "models/image_classification_mobilenet/LICENSE",
        "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    ),
    "LICENSE.yunet": (
        RAW + "models/face_detection_yunet/LICENSE",
        "c83b8120c50ccbd4c4f96edf53141bdd566ebb8f8e9227e415326aa1b1aba958",
    ),
    "imagenet-labels.txt": (
        "https://raw.githubusercontent.com/pytorch/hub/a6fc887fbbbda0dd37c440bf8a145f1da6707d6b/imagenet_classes.txt",
        "0df974a6fdfba8f5bbb7510f1794a7865206e887f0730a498f548fe48b28f933",
    ),
}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def install(directory, name, url, expected):
    target = directory / name
    if target.exists() or target.is_symlink():
        if target.is_symlink() or digest(target) != expected:
            raise RuntimeError(f"Existing asset does not match: {target}")
        return
    fd, temporary = tempfile.mkstemp(prefix=".vision-", dir=directory)
    path = Path(temporary)
    try:
        with (
            os.fdopen(fd, "wb") as output,
            urllib.request.urlopen(url, timeout=120) as source,
        ):
            if name == "imagenet-labels.txt":
                labels = source.read(1024 * 1024).decode("utf-8")
                output.write((labels.replace("'", "").rstrip() + "\n").encode())
            else:
                while block := source.read(1024 * 1024):
                    output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if digest(path) != expected:
            raise RuntimeError(f"Checksum mismatch: {name}")
        os.link(path, target)
    finally:
        path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    directory = parser.parse_args().directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, (url, expected) in ASSETS.items():
        install(directory, name, url, expected)
        print(f"Verified {name}")


if __name__ == "__main__":
    main()

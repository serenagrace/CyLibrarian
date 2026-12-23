"""Decode staged text while retaining the original archived bytes."""

import hashlib
import os
import stat


def read_text_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 32 * 1024 * 1024:
            raise ValueError("Text file exceeds the supported size.")
        data = source.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024:
        raise ValueError("Text file exceeds the supported size.")
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16")
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1252")
    except UnicodeError as error:
        raise ValueError("Text file uses an unsupported encoding.") from error
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        raise ValueError("Text file contains unsupported control characters.")
    return (
        text.replace("\r\n", "\n").replace("\r", "\n"),
        hashlib.sha256(data).hexdigest(),
    )

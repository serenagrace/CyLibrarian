"""Create and load the private desktop-worker credential."""

import os
import re
import secrets
import stat
from pathlib import Path

from .portal_auth import check_git_exclusions

TOKEN_FILE = "canalave-worker-token"


def create_token(directory):
    directory = Path(directory)
    check_git_exclusions(directory, (TOKEN_FILE,))
    path = directory / TOKEN_FILE
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(secrets.token_hex(32) + "\n")
        output.flush()
        os.fsync(output.fileno())


def load_token(directory):
    fd = os.open(Path(directory) / TOKEN_FILE, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 128
        ):
            raise ValueError("Worker credential must be private and owner-controlled")
        token = source.read().decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("Invalid worker credential")
    return token


if __name__ == "__main__":
    create_token(Path.cwd())
    print("Worker credential created in the application working directory.")

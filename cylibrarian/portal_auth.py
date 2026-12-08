"""Local portal credentials and Nginx trust bootstrap."""

import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
from pathlib import Path

AUTH_FILE = "canalave-portal-auth.json"
PROXY_FILE = "canalave-portal-proxy.conf"


def password_hash(password, salt):
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=32768, r=8, p=3, maxmem=128 * 1024 * 1024
    )


def check_git_exclusions(directory):
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--is-inside-work-tree"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise RuntimeError("Cannot verify Git exclusions") from error
    if result.returncode:
        if b"not a git repository" in result.stderr.lower():
            return
        raise RuntimeError("Cannot verify Git exclusions")
    for name in (AUTH_FILE, PROXY_FILE):
        ignored = subprocess.run(
            [
                "git",
                "-C",
                str(directory),
                "check-ignore",
                "-q",
                "--no-index",
                "--",
                name,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        tracked = subprocess.run(
            ["git", "-C", str(directory), "ls-files", "--error-unmatch", "--", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if ignored.returncode != 0 or tracked.returncode != 1:
            raise RuntimeError(
                "Portal credential filenames must be ignored and untracked"
            )


def create_credentials(directory, password):
    if not isinstance(password, str) or not 12 <= len(password.encode("utf-8")) <= 256:
        raise ValueError("Password must be 12 to 256 UTF-8 bytes")
    directory = Path(directory)
    check_git_exclusions(directory)
    auth_path, proxy_path = directory / AUTH_FILE, directory / PROXY_FILE
    salt = secrets.token_bytes(16)
    key = secrets.token_hex(32)
    value = {
        "salt": salt.hex(),
        "password_hash": password_hash(password, salt).hex(),
        "proxy_key": key,
    }
    created = []
    try:
        for path, content in (
            (auth_path, json.dumps(value) + "\n"),
            (proxy_path, f'proxy_set_header X-Canalave-Proxy-Key "{key}";\n'),
        ):
            fd = os.open(
                path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
            )
            created.append(path)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise


def load_credentials(directory):
    path = Path(directory) / AUTH_FILE
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > 4096
        ):
            raise ValueError(
                "Portal credential file must be private and owner-controlled"
            )
        data = json.load(file)
    salt = bytes.fromhex(data["salt"])
    expected = bytes.fromhex(data["password_hash"])
    key = data["proxy_key"]
    if (
        len(salt) != 16
        or len(expected) != 64
        or not isinstance(key, str)
        or not re.fullmatch(r"[0-9a-f]{64}", key)
    ):
        raise ValueError("Invalid portal credentials")
    return salt, expected, key


def verify_password(password, salt, expected):
    if not isinstance(password, str) or not 1 <= len(password.encode("utf-8")) <= 256:
        return False
    return hmac.compare_digest(password_hash(password, salt), expected)


def main():
    first = getpass.getpass("New Canalave portal password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise SystemExit("Passwords do not match.")
    create_credentials(Path.cwd(), first)
    print("Portal credentials created in the application working directory.")


if __name__ == "__main__":
    main()

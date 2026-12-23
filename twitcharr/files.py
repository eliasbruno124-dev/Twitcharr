"""Small files in the data folder.

Dispatcharr's web server, Celery workers and stream starts read them at any
time and may run as different users: every write replaces the whole file at
once and leaves it readable for all of them. Only a file with a password is
for the streams alone.
"""

from __future__ import annotations

import json
import os
import threading


def read_json(path: str) -> dict:
    """The JSON object in `path`; {} when it is missing, damaged or not an object."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_text(path: str, text: str, *, secret: bool = False) -> None:
    """`secret`: there is a password in it."""
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    # Several processes write the same files; a shared temp name could interleave.
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            if not (secret and _given_to_streams(f.fileno(), folder)):
                os.fchmod(f.fileno(), 0o644)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _given_to_streams(file: int, folder: str) -> bool:
    """The open file belongs to the user that streams run as, the owner of the data folder. False = that is not certain.

    With separate containers Celery runs as root and the streams do not.
    """
    owner, user = os.stat(folder), os.geteuid()
    if user or not owner.st_uid:
        return bool(user) and user == owner.st_uid
    try:
        os.fchown(file, owner.st_uid, owner.st_gid)
    except OSError:
        return False
    return True


def write_if_changed(path: str, text: str, *, secret: bool = False) -> bool:
    """Write only new content, so nothing is rewritten on every scheduler tick."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except (OSError, ValueError):
        pass
    write_text(path, text, secret=secret)
    return True

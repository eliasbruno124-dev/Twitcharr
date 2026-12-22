"""Small files in the data folder.

Dispatcharr's web server, Celery workers and stream starts read them at any
time and may run as different users: every write replaces the whole file at
once and leaves it readable for all of them.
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


def write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Several processes write the same files; a shared temp name could interleave.
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o644)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_if_changed(path: str, text: str) -> bool:
    """Write only new content, so nothing is rewritten on every scheduler tick."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except (OSError, ValueError):
        pass
    write_text(path, text)
    return True

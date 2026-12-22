"""Auto-updater for the newest verified streamlink-ttvlol twitch.py plugin.

Source: the newest stable GitHub release from 2bc4/streamlink-ttvlol.

The downloaded file lives in <data_dir>/streamlink_plugins/twitch.py and is
fed to streamlink via --plugin-dir (so the system-wide streamlink install is
never modified). Twitcharr never executes a newly downloaded file unless its
size, SHA-256 digest, basic content, and Python syntax all validate.

A release can still need another Streamlink than the installed one. Streamlink
then does not know the plugin's options and refuses to start at all. So the
installed Streamlink has to load a new file once, in a process of its own,
before the file replaces the old one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from importlib import metadata
from typing import Any

import requests

from . import web
from .text_clean import clean_text

logger = logging.getLogger(__name__)

RELEASES_API = "https://api.github.com/repos/2bc4/streamlink-ttvlol/releases/latest"
ASSET_NAME = "twitch.py"
EXPECTED_DOWNLOAD_PREFIX = "https://github.com/2bc4/streamlink-ttvlol/releases/download/"
DEFAULT_TIMEOUT = 10
MIN_PLUGIN_BYTES = 10_000
MAX_PLUGIN_BYTES = 2_000_000
# Takes half a second; the rest is for a busy machine.
LOAD_CHECK_SECONDS = 20
# After a failed attempt. GitHub allows 60 requests per hour and address, and other programs use them too.
RETRY_SECONDS = 3600
RETRY_WITHOUT_FILE_SECONDS = 300


class UnsuitableRelease(RuntimeError):
    """The newest release does not work with the installed Streamlink, and nothing older is installed that does."""


@dataclass
class TtvlolUpdateResult:
    updated: bool
    skipped_reason: str = ""
    bytes_written: int = 0
    target_path: str = ""
    release_tag: str = ""
    etag: str = ""
    sha256: str = ""


PROXY_LIST_URL = "https://raw.githubusercontent.com/2bc4/streamlink-ttvlol/master/playlist-proxies.txt"
PROXY_LIST_FILENAME = "ttvlol-proxies.txt"
PROXY_LIST_MAX_AGE_SECONDS = 24 * 3600
MAX_PROXY_LIST_BYTES = 64_000
MAX_PROJECT_PROXIES = 40
_PROXY_ENTRY = re.compile(
    r"^(?:https://[A-Za-z0-9.-]{1,253}(?::\d{1,5})?/?|httpproxy://[A-Za-z0-9.-]{1,253}:\d{1,5})$"
)


def parse_proxy_list(text: str) -> list[str]:
    """Plain playlist proxy and HTTP proxy URLs from the project's list."""
    proxies: list[str] = []
    for line in (text or "").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or not _PROXY_ENTRY.match(entry):
            continue
        entry = entry.rstrip("/")
        if entry not in proxies:
            proxies.append(entry)
        if len(proxies) >= MAX_PROJECT_PROXIES:
            break
    return proxies


def project_proxies(data_dir: str, *, now: float | None = None) -> list[str]:
    """The streamlink-ttvlol project's public proxy list, refreshed daily.

    Same project as the Streamlink plugin Twitcharr installs. The list is
    cached in the data directory; a failed download keeps the cached copy.
    Entries are validated (https:// or httpproxy://host:port only) and capped.
    """
    path = os.path.join(data_dir, PROXY_LIST_FILENAME)
    now = time.time() if now is None else now
    try:
        fresh = 0 <= now - os.path.getmtime(path) < PROXY_LIST_MAX_AGE_SECONDS
    except OSError:
        fresh = False
    if not fresh and not _is_pause(_load_state(data_dir).get("proxy_list_retry_at"), now):
        try:
            resp = web.request("GET", PROXY_LIST_URL, seconds=DEFAULT_TIMEOUT, max_bytes=MAX_PROXY_LIST_BYTES,
                               headers={"User-Agent": "Twitcharr"}, allow_redirects=True)
            text = resp.content.decode("utf-8", errors="replace")
            if resp.status_code != 200 or not parse_proxy_list(text):
                raise ValueError(f"no proxy list (HTTP {resp.status_code})")
            _write_file(path, text)
        except (requests.RequestException, OSError, ValueError) as exc:
            logger.info("Could not download the ttv.lol proxy list: %s", exc)
            _remember(data_dir, proxy_list_retry_at=int(now) + RETRY_SECONDS)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse_proxy_list(f.read(MAX_PROXY_LIST_BYTES))
    except OSError:
        return []


def plugin_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "streamlink_plugins")


def plugin_file(data_dir: str) -> str:
    return os.path.join(plugin_dir(data_dir), "twitch.py")


def _state_file(data_dir: str) -> str:
    return os.path.join(plugin_dir(data_dir), ".state.json")


def _load_state(data_dir: str) -> dict:
    try:
        with open(_state_file(data_dir), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_file(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _remember(data_dir: str, **changes: Any) -> None:
    """Merge `changes` into the state file; None removes an entry."""
    state = {key: value for key, value in {**_load_state(data_dir), **changes}.items() if value is not None}
    try:
        _write_file(_state_file(data_dir), json.dumps(state))
    except OSError as exc:
        # With separate containers, the web process may only read here.
        logger.debug("Could not write %s: %s", _state_file(data_dir), exc)


def _is_pause(retry_at: Any, now: float) -> bool:
    """True before `retry_at`, unless that lies further ahead than it can: then the clock was wrong."""
    return isinstance(retry_at, (int, float)) and now < retry_at <= now + RETRY_SECONDS


def _sha256_bytes(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(128 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, timeout: float, max_bytes: int, **headers: str) -> requests.Response:
    try:
        resp = web.request("GET", url, seconds=timeout, max_bytes=max_bytes, allow_redirects=True,
                           headers={"User-Agent": "Twitcharr", **headers})
    except requests.RequestException as exc:
        raise RuntimeError(f"GitHub: {web.reason(exc)}") from None
    if resp.status_code in (403, 429):
        raise RuntimeError(f"GitHub accepts no more requests from this address for now ({resp.status_code})")
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub answered with an error ({resp.status_code})")
    return resp


def _latest_release_asset(timeout: float | None = None) -> dict[str, str | int]:
    """Return the newest stable twitch.py asset and GitHub's SHA-256 digest."""
    resp = _download(RELEASES_API, timeout or DEFAULT_TIMEOUT, web.MAX_BYTES, Accept="application/vnd.github+json")
    try:
        release = resp.json()
    except ValueError as exc:
        raise RuntimeError("Latest-release check returned invalid JSON") from exc
    release = release if isinstance(release, dict) else {}
    tag = str(release.get("tag_name") or "").strip()
    if not re.fullmatch(r"[\w.+-]{1,80}", tag) or release.get("draft") or release.get("prerelease"):
        raise RuntimeError("GitHub did not return a stable tagged ttv.lol release")
    assets = release.get("assets")
    asset = next(
        (item for item in assets if isinstance(item, dict) and item.get("name") == ASSET_NAME),
        None,
    ) if isinstance(assets, list) else None
    if not asset:
        raise RuntimeError(f"Latest ttv.lol release {tag} has no {ASSET_NAME} asset")

    url = str(asset.get("browser_download_url") or "").strip()
    digest = str(asset.get("digest") or "").strip().lower()
    size = asset.get("size")
    if not url.startswith(f"{EXPECTED_DOWNLOAD_PREFIX}{tag}/"):
        raise RuntimeError("Latest ttv.lol release returned an unexpected download URL")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError("Latest ttv.lol asset has no usable SHA-256 digest")
    if not isinstance(size, int) or not MIN_PLUGIN_BYTES <= size <= MAX_PLUGIN_BYTES:
        raise RuntimeError("Latest ttv.lol asset has an unexpected size")
    return {
        "release_tag": tag,
        "download_url": url,
        "sha256": digest.removeprefix("sha256:"),
        "size": size,
    }


# ---------------------------------------------------------------------------
# Does it work with the installed Streamlink?
# ---------------------------------------------------------------------------

# What this process found out, by file and Streamlink version, for the case that it cannot write the state
# file: the problem ("" = none, None = the test could not be finished) and when.
_tested: dict[str, tuple[str | None, float]] = {}


def _streamlink_version() -> str:
    try:
        return metadata.version("streamlink")
    except metadata.PackageNotFoundError:
        return ""


def _known_problem(data_dir: str, sha256: str) -> str | None:
    """What `_load_problem` found out about this file before; None if it was not tested with this Streamlink."""
    key = f"{sha256}:{_streamlink_version()}"
    results = _load_state(data_dir).get("load_problems")
    known = results.get(key) if isinstance(results, dict) else None
    return known if isinstance(known, str) else _tested.get(key, (None, 0.0))[0]


def _load_problem(data_dir: str, directory: str, sha256: str) -> str:
    """Why the installed Streamlink cannot use the twitch.py in `directory`, "" if it can.

    RuntimeError if that could not be found out.
    """
    streamlink = shutil.which("streamlink")
    if not streamlink:
        raise RuntimeError("Streamlink is not installed")
    command = [
        streamlink, "--config", os.devnull, "--plugin-dir", directory,
        # The options Twitcharr uses. Only this plugin has them: without them,
        # Streamlink would report success with its built-in Twitch plugin.
        "--twitch-proxy-playlist", "https://127.0.0.1:9", "--twitch-proxy-playlist-exclude", "twitch",
        "--twitch-proxy-playlist-fallback", "--can-handle-url-no-redirect", "https://twitch.tv/twitch",
    ]
    try:
        run = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                             timeout=LOAD_CHECK_SECONDS, check=False,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Streamlink did not start within {LOAD_CHECK_SECONDS} seconds") from None
    except OSError as exc:
        raise RuntimeError(f"Streamlink does not start: {exc.strerror}") from None
    if run.returncode < 0:
        raise RuntimeError(f"Streamlink was stopped by signal {-run.returncode}")
    problem = ""
    if run.returncode:
        lines = [line.strip() for line in f"{run.stdout}\n{run.stderr}".splitlines() if line.strip()]
        errors = [line for line in lines if re.match(r"[\w.]*(Error|Exception)\b", line)]
        problem = clean_text((errors or lines or [f"exit code {run.returncode}"])[-1], 200)
    key = f"{sha256}:{_streamlink_version()}"
    _tested[key] = (problem, time.monotonic())
    results = _load_state(data_dir).get("load_problems")
    results = {**(results if isinstance(results, dict) else {}), key: problem}
    _remember(data_dir, load_problems=dict(list(results.items())[-6:]))
    return problem


def usable(data_dir: str) -> bool:
    """True if twitch.py is installed and the installed Streamlink can load it. Never raises.

    Found out once for each file and Streamlink version, then remembered.
    """
    target = plugin_file(data_dir)
    try:
        _make_readable(target)
        sha256 = _sha256_file(target)
    except OSError:
        return False
    known = _known_problem(data_dir, sha256)
    if known is not None:
        return not known
    key = f"{sha256}:{_streamlink_version()}"
    if key in _tested and time.monotonic() - _tested[key][1] < RETRY_WITHOUT_FILE_SECONDS:
        return False  # could not be finished a moment ago
    try:
        problem = _load_problem(data_dir, plugin_dir(data_dir), sha256)
    except RuntimeError as exc:
        logger.warning("The ttv.lol plugin could not be tested and is not used for now: %s", exc)
        _tested[key] = (None, time.monotonic())
        return False
    if problem:
        logger.warning("The ttv.lol plugin does not work with Streamlink %s and is not used: %s",
                       _streamlink_version(), problem)
    return not problem


def _make_readable(path: str) -> None:
    """Streamlink can run as another user than the one who downloaded the file."""
    if os.stat(path).st_mode & 0o444 != 0o444:
        try:
            os.chmod(path, 0o644)
        except OSError:
            logger.debug("Could not change the mode of %s", path)


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------

def update_ttvlol(data_dir: str, *, force: bool = False, timeout: float = 10.0) -> TtvlolUpdateResult:
    """Install the newest stable upstream release after SHA-256 verification.

    `force=True` reinstalls the newest asset; verification remains mandatory.
    `timeout` is the limit for each of the two requests as a whole.

    A release the installed Streamlink cannot load is left out: `updated` is
    False and `skipped_reason` says why. Raises if the check failed or nothing
    usable is installed; `needs_check` is False for a while then.
    """
    try:
        return _update(data_dir, force=force, timeout=timeout)
    except Exception as exc:
        waits = isinstance(exc, UnsuitableRelease) or os.path.exists(plugin_file(data_dir))
        _remember(data_dir, retry_at=int(time.time()) + (RETRY_SECONDS if waits else RETRY_WITHOUT_FILE_SECONDS))
        raise


def _update(data_dir: str, *, force: bool, timeout: float) -> TtvlolUpdateResult:
    target = plugin_file(data_dir)
    target_dir = os.path.dirname(target)
    os.makedirs(target_dir, exist_ok=True)

    release = _latest_release_asset(timeout)
    release_tag = str(release["release_tag"])
    expected_sha256 = str(release["sha256"])
    installed_sha256 = ""
    if os.path.exists(target):
        _make_readable(target)
        installed_sha256 = _sha256_file(target)

    is_new = force or installed_sha256 != expected_sha256
    problem = _known_problem(data_dir, expected_sha256)
    if is_new and (force or not problem):
        resp = _download(str(release["download_url"]), timeout, MAX_PLUGIN_BYTES)
        problem = _install(data_dir, resp.content, release)
        if not problem:
            etag = resp.headers.get("ETag", "") or ""
            _remember(data_dir, etag=etag, last_check=int(time.time()), last_update=int(time.time()), retry_at=None,
                      release_tag=release_tag, size=len(resp.content), sha256=expected_sha256)
            logger.info("streamlink-ttvlol updated: %s bytes, tag=%s", len(resp.content), release_tag)
            return TtvlolUpdateResult(updated=True, bytes_written=len(resp.content), target_path=target,
                                      release_tag=release_tag, etag=etag, sha256=expected_sha256)
    elif not is_new:
        _remember(data_dir, release_tag=release_tag, sha256=installed_sha256, size=os.path.getsize(target))
        if problem is None:
            problem = _load_problem(data_dir, target_dir, installed_sha256)

    reason = f"ttv.lol release {release_tag} does not work with Streamlink {_streamlink_version()} ({problem})"
    if problem and (not is_new or not usable(data_dir)):
        raise UnsuitableRelease(reason)
    _remember(data_dir, last_check=int(time.time()), retry_at=None)
    state = _load_state(data_dir)
    return TtvlolUpdateResult(
        updated=False,
        skipped_reason=f"{reason}; the installed one stays" if problem else "newest verified release already installed",
        target_path=target,
        release_tag=str(state.get("release_tag") or ""),
        etag=str(state.get("etag") or ""),
        sha256=installed_sha256,
    )


def _install(data_dir: str, body: bytes, release: dict[str, str | int]) -> str:
    """Verify the downloaded plugin and put it in place. Returns why Streamlink cannot load it, "" after success."""
    target = plugin_file(data_dir)
    if len(body) != release["size"]:
        raise RuntimeError(
            f"Downloaded plugin size does not match GitHub release metadata "
            f"(expected {release['size']}, got {len(body)})"
        )
    actual_sha256 = _sha256_bytes(body)
    if actual_sha256 != release["sha256"]:
        raise RuntimeError(
            "Downloaded plugin failed SHA-256 verification; refusing to install "
            f"(expected {release['sha256']}, got {actual_sha256})"
        )
    # Sanity-check that what we got actually looks like the streamlink twitch plugin.
    head = body[:4096].decode("utf-8", errors="ignore")
    if "streamlink" not in head.lower() or "twitch" not in head.lower():
        raise RuntimeError("Downloaded file does not look like a streamlink Twitch plugin; refusing to install")
    try:
        compile(body, target, "exec")
    except (SyntaxError, ValueError) as exc:
        raise RuntimeError(f"Downloaded Twitch plugin is not valid Python: {exc}") from exc

    # Next to the old file, so that the swap is atomic.
    with tempfile.TemporaryDirectory(prefix=".new-", dir=os.path.dirname(target),
                                     ignore_cleanup_errors=True) as directory:
        new_file = os.path.join(directory, os.path.basename(target))
        with open(new_file, "wb") as f:
            f.write(body)
        os.chmod(new_file, 0o644)
        problem = _load_problem(data_dir, directory, actual_sha256)
        if not problem:
            os.replace(new_file, target)
    return problem


def info(data_dir: str) -> dict:
    """Return current state for UI/logging — never raises."""
    state = _load_state(data_dir)
    target = plugin_file(data_dir)
    return {
        "installed": os.path.exists(target),
        "path": target,
        "release_tag": state.get("release_tag", ""),
        "last_update": state.get("last_update"),
        "last_check": state.get("last_check"),
        "size": state.get("size"),
        "sha256": state.get("sha256"),
    }


def needs_check(data_dir: str, *, max_age_hours: float = 24) -> bool:
    """True if no plugin file or the last successful check was > max_age_hours ago.

    False for a while after a failed attempt.
    """
    state = _load_state(data_dir)
    now = time.time()
    if _is_pause(state.get("retry_at"), now):
        return False
    if not os.path.exists(plugin_file(data_dir)):
        return True
    last = state.get("last_check")
    return not isinstance(last, (int, float)) or not 0 <= now - last < max_age_hours * 3600

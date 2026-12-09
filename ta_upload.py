#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["httpx>=0.27,<1"]
# ///
"""Upload a folder tree of files to a Time Atlas team, skipping the files a previous run already uploaded."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import mimetypes
import os
import statistics
import sys
import threading
import time
import types
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

if sys.version_info < (3, 10):  # noqa: UP036, the check is for interpreters older than requires-python
    sys.exit("This script needs Python 3.10 or later.")

try:
    import httpx
except ImportError:
    sys.exit(
        "This script needs httpx. Run it with one of:\n"
        "  uv run ta_upload.py ...\n"
        "  pipx run ta_upload.py ...\n"
        "  python3 -m venv .venv && .venv/bin/pip install httpx, then .venv/bin/python ta_upload.py ..."
    )

DEFAULT_EXTENSIONS = "jpg,jpeg,png,tif,tiff,jp2"
DEFAULT_MAX_BYTES = 500 * 1024 * 1024
MAX_FOLDER_LENGTH = 1024
LIST_PAGE_SIZE = 500
RATE_WINDOW_SECONDS = 300
INTERRUPT_REPEAT_SECONDS = 0.3
TOKEN_VARIABLE = "TIME_ATLAS_TOKEN"
DEFAULT_LOG_FOLDER = "logs"
# settings that can come from the environment or an --env-file, as defaults for the options of the same name
SETTINGS = {
    "TIME_ATLAS_LOCAL_FOLDER": "source",
    "TIME_ATLAS_API": "api",
    "TIME_ATLAS_TEAM": "team",
    "TIME_ATLAS_TEAM_FOLDER": "team_folder",
    "TIME_ATLAS_LOG_FOLDER": "log_folder",
    TOKEN_VARIABLE: None,
}
PROBLEM_STATUSES = ("failed", "rejected", "mismatch", "conflict", "duplicate", "too_large", "unreadable", "fatal")
# seconds to wait before looking for a file whose upload ended without an answer, longer than the server takes to store one
RETRY_CHECK_DELAY = 30
# errors before the request left, so sending it again cannot create a copy
UNSENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# errors while sending the body: a server that has the file is seen by a check, and one without it never gets it later
INCOMPLETE_ERRORS = (httpx.WriteError, httpx.WriteTimeout)
# the server timed out reading the request, so it never had the whole file
UNSENT_STATUSES = (408,)

mimetypes.add_type("image/jp2", ".jp2")


@dataclass(frozen=True)
class Item:
    path: Path
    folder: str | None
    size: int

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def label(self) -> str:
        return f"{self.folder}/{self.name}" if self.folder else self.name


class FatalError(Exception):
    pass


class ListingError(ValueError):
    pass


class HashingReader:
    """Computes the SHA-256 of the bytes the HTTP client reads, so each file is read from disk only once."""

    def __init__(self, stream, max_rate: float | None = None):
        self._stream = stream
        self._hash = hashlib.sha256()
        self._max_rate = max_rate
        self._started = time.monotonic()
        self._read = 0

    def fileno(self) -> int:
        return self._stream.fileno()

    def tell(self) -> int:
        return self._stream.tell()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        position = self._stream.seek(offset, whence)
        if position == 0:
            self._hash = hashlib.sha256()
            self._started = time.monotonic()
            self._read = 0
        return position

    def read(self, size: int = -1) -> bytes:
        chunk = self._stream.read(size)
        self._hash.update(chunk)
        self._read += len(chunk)
        if self._max_rate:
            ahead = self._read / self._max_rate - (time.monotonic() - self._started)
            if ahead > 0:
                time.sleep(ahead)
        return chunk

    def hexdigest(self) -> str:
        return self._hash.hexdigest()

    @property
    def sent(self) -> int:
        return self._read


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def retry_after(response: httpx.Response, default: float = 60.0) -> float:
    try:
        return max(float(response.headers.get("Retry-After", default)), 1.0)
    except ValueError:
        return default


def excerpt(response: httpx.Response, limit: int = 300) -> str:
    try:
        payload = response.json()
        text = payload.get("message") or json.dumps(payload)
    except (ValueError, AttributeError):
        text = response.text
    return " ".join(text.split())[:limit]


def valid_entry(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("original_filename"), str)
        and isinstance(entry.get("size_bytes"), int)
        and isinstance(entry.get("checksum_sha256"), (str, type(None)))
    )


class Api:
    def __init__(
        self,
        api_url: str,
        team: str,
        token: str,
        concurrency: int,
        upload_timeout: float,
        max_rate: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.upload_timeout = httpx.Timeout(upload_timeout, connect=30)
        self.max_rate = max_rate
        self.client = httpx.Client(
            base_url=f"{api_url.rstrip('/')}/teams/{team}/",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "time-atlas-bulk-upload",
            },
            timeout=httpx.Timeout(60, connect=30),
            limits=httpx.Limits(max_connections=concurrency + 2, max_keepalive_connections=concurrency + 2),
            transport=transport,
        )

    def check_access(self) -> None:
        try:
            response = self.client.get("files", params={"per_page": 1})
        except httpx.TransportError as error:
            raise FatalError(f"Cannot reach the API: {error}") from error
        messages = {
            401: "The token was rejected. Check that it is complete and has not expired.",
            403: "The token's user has no access to this team's workspace.",
            404: "The team was not found. Check the team UUID and the API URL.",
        }
        if response.status_code in messages:
            raise FatalError(f"{messages[response.status_code]} ({excerpt(response)})")
        if response.status_code != 200:
            raise FatalError(f"Unexpected answer from the API: HTTP {response.status_code}: {excerpt(response)}")

    def get_files(self, params: dict, attempts: int = 6) -> dict:
        for attempt in range(1, attempts + 1):
            try:
                response = self.client.get("files", params=params)
            except httpx.TransportError:
                if attempt == attempts:
                    raise
                time.sleep(min(5 * 2**attempt, 120))
                continue
            if response.status_code == 429 and attempt < attempts:
                time.sleep(retry_after(response))
                continue
            if response.status_code >= 500 and attempt < attempts:
                time.sleep(min(5 * 2**attempt, 120))
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError("unreachable")

    def list_folder(self, folder: str | None) -> list[dict]:
        files: list[dict] = []
        page = 1
        while True:
            payload = self.get_files(
                {"folder": folder or "", "per_page": LIST_PAGE_SIZE, "page": page, "sort_by": "name"}
            )
            payload = payload if isinstance(payload, dict) else {}
            meta = payload.get("meta")
            data, last_page = payload.get("data"), meta.get("last_page") if isinstance(meta, dict) else None
            if not isinstance(data, list) or not isinstance(last_page, int) or not all(map(valid_entry, data)):
                raise ListingError(f"unexpected listing of folder '{folder or '(root)'}', page {page}")
            files.extend(data)
            if page >= last_page:
                return files
            page += 1

    def find_stored(self, item: Item, digest: str) -> dict | None:
        """The file of the item's folder with the item's name and size, preferring one with the item's checksum.

        Raises when the folder cannot be listed, so that a failed check is never taken for a missing file.
        """
        matches = [
            entry
            for entry in self.list_folder(item.folder)
            if entry.get("original_filename") == item.name and entry.get("size_bytes") == item.size
        ]
        return next((e for e in matches if e.get("checksum_sha256") == digest), matches[0] if matches else None)

    def upload(self, item: Item, stats: Stats | None = None) -> tuple[httpx.Response, str]:
        mime_type = mimetypes.guess_type(item.name)[0] or "application/octet-stream"
        data = {"virtual_folder_path": item.folder} if item.folder else {}
        with item.path.open("rb") as stream:
            reader = HashingReader(stream, self.max_rate)
            with stats.sending(reader) if stats else contextlib.nullcontext() as attempt:
                response = self.client.post(
                    "files", data=data, files={"file": (item.name, reader, mime_type)}, timeout=self.upload_timeout
                )
                if attempt is not None and response.status_code == 201:
                    attempt.stored = True
        return response, reader.hexdigest()


class Throttle:
    """Pauses every worker when the API answers 429, as the hourly budget belongs to the whole team."""

    def __init__(self, stop: threading.Event):
        self._stop = stop
        self._lock = threading.Lock()
        self._until = 0.0

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def paused_for(self) -> float:
        with self._lock:
            return max(0.0, self._until - time.monotonic())

    def wait(self) -> bool:
        """Waits until uploads may go on. Returns False when the run is stopping."""
        while True:
            with self._lock:
                delay = self._until - time.monotonic()
            if delay <= 0:
                return not self._stop.is_set()
            if self._stop.wait(min(delay, 5)):
                return False


class Output:
    def __init__(self, log_path: Path, quiet: bool):
        self._lock = threading.Lock()
        self._log = log_path.open("a", encoding="utf-8")
        self._quiet = quiet

    def say(self, message: str, always: bool = True) -> None:
        if always or not self._quiet:
            with self._lock:
                print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)

    def log(self, record: dict) -> None:
        line = json.dumps({"time": datetime.now().astimezone().isoformat(timespec="seconds"), **record}, ensure_ascii=False)
        with self._lock:
            self._log.write(line + "\n")
            self._log.flush()

    def close(self) -> None:
        self._log.close()


class Stats:
    def __init__(self, total_files: int, total_bytes: int):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.started = time.monotonic()
        self.statuses: Counter[str] = Counter()
        self.done_files = 0
        self.done_bytes = 0
        self.uploaded_bytes = 0
        self.seconds: list[float] = []
        self.rates: list[float] = []
        self.interrupted = False
        self._lock = threading.Lock()
        # bytes of stored files and of uploads still running, so the rate does not wait for files to finish.
        # The bytes of a failed attempt are dropped, so that retries never look like progress.
        self._readers: set[HashingReader] = set()
        self._stored_sent = 0
        self._samples: deque[tuple[float, int]] = deque([(self.started, 0)])
        self.retries = 0
        self.throttle: Throttle | None = None

    @contextlib.contextmanager
    def sending(self, reader: HashingReader):
        attempt = types.SimpleNamespace(stored=False)
        with self._lock:
            self._readers.add(reader)
        try:
            yield attempt
        finally:
            with self._lock:
                self._readers.discard(reader)
                if attempt.stored:
                    self._stored_sent += reader.sent
                else:
                    # earlier samples still hold the dropped bytes, so the recent rate starts again from here
                    current = self._stored_sent + sum(r.sent for r in self._readers)
                    self._samples = deque([(time.monotonic(), current)])

    def retried(self) -> None:
        with self._lock:
            self.retries += 1

    def add(self, item: Item, record: dict) -> None:
        with self._lock:
            self.statuses[record["status"]] += 1
            if record["status"] == "cancelled":
                return
            self.done_files += 1
            self.done_bytes += item.size
            if record["status"] == "uploaded":
                self.uploaded_bytes += item.size
                if record.get("recovered"):
                    # its attempt ended without a 201, so its bytes were not counted while it was sent
                    self._stored_sent += item.size
                if record.get("seconds"):
                    self.seconds.append(record["seconds"])
                    self.rates.append(item.size / record["seconds"] / 1e6)

    def progress(self) -> str:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self.started
            in_flight = sum(reader.sent for reader in self._readers)
            sent = self._stored_sent + in_flight
            self._samples.append((now, sent))
            while len(self._samples) > 2 and self._samples[1][0] <= now - RATE_WINDOW_SECONDS:
                self._samples.popleft()
            since, sent_then = self._samples[0]
            recent_rate = max(0.0, (sent - sent_then) / (now - since)) if now > since else 0.0
            average_rate = sent / elapsed if elapsed > 0 else 0.0
            done = min(self.done_bytes + in_flight, self.total_bytes)
            eta = format_duration((self.total_bytes - done) / recent_rate) if recent_rate > 0 else "unknown"
            problems = sum(self.statuses[s] for s in PROBLEM_STATUSES)
            line = (
                f"{self.done_files}/{self.total_files} files | "
                f"{gb(done)}/{gb(self.total_bytes)} | "
                f"{average_rate / 1e6:.1f} MB/s average, {recent_rate / 1e6:.1f} MB/s last 5 min | "
                f"ETA {eta} | {problems} problems"
            )
            if self.retries:
                line += f" | {self.retries} retries"
        paused = self.throttle.paused_for() if self.throttle else 0.0
        if paused > 0:
            line += f" | paused for the rate limit, {format_duration(paused)} left"
        return line

    def summary(self) -> dict:
        with self._lock:
            elapsed = time.monotonic() - self.started
            result = {
                "event": "summary",
                "statuses": dict(self.statuses),
                "uploaded_bytes": self.uploaded_bytes,
                "elapsed_seconds": round(elapsed, 1),
                "average_mb_per_s": round(self.uploaded_bytes / elapsed / 1e6, 2) if elapsed > 0 else 0,
            }
            if self.seconds:
                ordered = sorted(self.seconds)
                result["file_seconds_median"] = round(statistics.median(ordered), 1)
                result["file_seconds_p95"] = round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 1)
                result["file_mb_per_s_median"] = round(statistics.median(self.rates), 2)
            return result


def gb(size: int) -> str:
    return f"{size / 1e9:.2f} GB"


def mb(size: int) -> str:
    return f"{size / 1e6:.1f} MB"


def format_duration(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{seconds % 60:02d}s"


def scan(source: Path, prefix: str | None, extensions: set[str]) -> tuple[list[Item], list[tuple[Item, str, str]]]:
    """The files to consider, and the folders and files that could not be read."""
    prefix_parts = [part for part in (prefix or "").split("/") if part]

    def folder_of(directory: Path) -> str | None:
        return "/".join([*prefix_parts, *directory.relative_to(source).parts]) or None

    items: list[Item] = []
    unreadable: list[tuple[Item, str, str]] = []

    def on_error(error: OSError) -> None:
        path = Path(error.filename) if error.filename else source
        folder = folder_of(path.parent) if path != source else None
        unreadable.append((Item(path, folder, 0), "unreadable", f"cannot list the folder: {error.strerror or error}"))

    for root, directories, files in os.walk(source, onerror=on_error):
        directories[:] = sorted(d for d in directories if not d.startswith("."))
        folder = folder_of(Path(root))
        for name in sorted(files):
            if name.startswith(".") or Path(name).suffix.lower().lstrip(".") not in extensions:
                continue
            path = Path(root) / name
            try:
                items.append(Item(path, folder, path.stat().st_size))
            except OSError as error:
                unreadable.append((Item(path, folder, 0), "unreadable", f"cannot read the file: {error.strerror or error}"))
    return items, unreadable


def plan(api: Api, items: list[Item], args: argparse.Namespace, output: Output) -> tuple[list[Item], list[tuple[Item, str, str]]]:
    """Splits the items into the ones to upload and the ones to skip, with the reason of each skip."""
    pending: list[Item] = []
    skipped: list[tuple[Item, str, str]] = []
    existing: dict[str | None, dict[str, list[dict]]] = {}

    # the API refuses to list a folder path over the limit, and plan() rejects those files below
    folders = sorted(
        {item.folder for item in items if not item.folder or len(item.folder) <= MAX_FOLDER_LENGTH},
        key=lambda folder: folder or "",
    )
    if not args.no_skip:
        for index, folder in enumerate(folders, 1):
            entries = api.list_folder(folder)
            by_name: dict[str, list[dict]] = {}
            for entry in entries:
                by_name.setdefault(entry.get("original_filename"), []).append(entry)
            existing[folder] = by_name
            output.say(f"Listed folder {index}/{len(folders)} '{folder or '(root)'}': {len(entries)} files on the server")

    digests = checksums(items, existing, args, output) if args.verify else {}

    for item in items:
        if item.size > args.max_bytes:
            skipped.append((item, "too_large", f"{mb(item.size)} is over the limit of {mb(args.max_bytes)}"))
        elif item.size == 0:
            skipped.append((item, "rejected", "empty file"))
        elif item.folder and len(item.folder) > MAX_FOLDER_LENGTH:
            skipped.append((item, "rejected", f"folder path is longer than {MAX_FOLDER_LENGTH} characters"))
        elif args.no_skip:
            pending.append(item)
        else:
            matches = existing.get(item.folder, {}).get(item.name, [])
            same_size = [entry for entry in matches if entry.get("size_bytes") == item.size]
            digest = digests.get(item)
            if same_size and isinstance(digest, OSError):
                skipped.append((item, "unreadable", f"cannot read the file: {digest.strerror or digest}"))
            elif same_size and digest and not any(e.get("checksum_sha256") == digest for e in same_size):
                skipped.append((item, "conflict", "the server has this name and size with another checksum"))
            elif digest and (extras := other_files(matches, digest)):
                skipped.append((item, "duplicate", f"the server has other files with this name: {extras}"))
            elif same_size:
                skipped.append((item, "exists", ""))
            elif matches:
                sizes = ", ".join(str(entry.get("size_bytes")) for entry in matches)
                skipped.append((item, "conflict", f"the server has this name with another size ({sizes} bytes)"))
            else:
                pending.append(item)

    if args.limit is not None:
        pending = pending[: args.limit]
    return pending, skipped


def other_files(matches: list[dict], digest: str) -> str:
    """The files with the item's name besides the one that matches its checksum, described for the log."""
    kept = next(entry for entry in matches if entry.get("checksum_sha256") == digest)
    extras = []
    for entry in matches:
        if entry is kept:
            continue
        if entry.get("checksum_sha256") == digest:
            kind = "identical copy"
        elif entry.get("size_bytes") == kept.get("size_bytes"):
            kind = "other content"
        else:
            kind = f"other size, {entry.get('size_bytes')} bytes"
        extras.append(f"{entry.get('uuid')} ({kind})")
    return ", ".join(extras)


def checksums(
    items: list[Item], existing: dict[str | None, dict[str, list[dict]]], args: argparse.Namespace, output: Output
) -> dict[Item, str | OSError]:
    """The SHA-256 of each local file that the server already has with the same name and size."""
    candidates = [
        item
        for item in items
        if any(e.get("size_bytes") == item.size for e in existing.get(item.folder, {}).get(item.name, []))
    ]
    total = sum(item.size for item in candidates)
    output.say(f"Verifying {len(candidates)} files already on the server, {gb(total)} to read")
    results: dict[Item, str | OSError] = {}
    done = 0
    started = last_report = time.monotonic()

    def progress() -> str:
        elapsed = time.monotonic() - started
        rate = done / elapsed if elapsed > 0 else 0.0
        eta = format_duration((total - done) / rate) if rate > 0 else "unknown"
        return (
            f"Verified {len(results)}/{len(candidates)} files | {gb(done)}/{gb(total)} | "
            f"{rate / 1e6:.1f} MB/s | ETA {eta}"
        )

    def digest(item: Item) -> str | OSError:
        try:
            return file_sha256(item.path)
        except OSError as error:
            return error

    executor = ThreadPoolExecutor(max_workers=args.concurrency)
    try:
        for item, result in zip(candidates, executor.map(digest, candidates)):
            results[item] = result
            done += item.size
            if len(results) < len(candidates) and time.monotonic() - last_report >= args.progress_interval:
                last_report = time.monotonic()
                output.say(progress())
    finally:
        # after Ctrl-C, only the files being read finish
        executor.shutdown(wait=False, cancel_futures=True)
    if candidates:
        output.say(f"{progress()} | done in {format_duration(time.monotonic() - started)}")
    return results


def describe_plan(items: list[Item], pending: list[Item], skipped: list[tuple[Item, str, str]], output: Output) -> None:
    sizes = sorted(item.size for item in items)
    if sizes:
        output.say(
            f"Found {len(items)} files, {gb(sum(sizes))}. Sizes: min {mb(sizes[0])}, "
            f"median {mb(int(statistics.median(sizes)))}, p95 {mb(sizes[min(len(sizes) - 1, int(len(sizes) * 0.95))])}, "
            f"max {mb(sizes[-1])}"
        )
    reasons = Counter(reason for _, reason, _ in skipped)
    for reason, count in sorted(reasons.items()):
        examples = [item.label for item, r, _ in skipped if r == reason][:5]
        output.say(f"Skipping {count} files ({reason}), for example: {', '.join(examples)}")
    output.say(f"To upload: {len(pending)} files, {gb(sum(item.size for item in pending))}")


def upload_item(
    api: Api,
    item: Item,
    args: argparse.Namespace,
    throttle: Throttle,
    stop: threading.Event,
    output: Output,
    stats: Stats | None = None,
) -> dict:
    record = {"path": str(item.path), "folder": item.folder, "name": item.name, "size": item.size}
    failures = 0
    while True:
        if not throttle.wait():
            return {**record, "status": "cancelled"}

        started = time.monotonic()
        try:
            response, digest = api.upload(item, stats)
            error, unsent, incomplete = None, False, False
        except httpx.TransportError as exception:
            response, digest = None, ""
            error = f"{type(exception).__name__}: {exception}".rstrip(": ")
            unsent = isinstance(exception, UNSENT_ERRORS)
            incomplete = isinstance(exception, INCOMPLETE_ERRORS)
        except OSError as exception:
            return {**record, "status": "failed", "error": f"cannot read the file: {exception}"}
        seconds = round(time.monotonic() - started, 2)

        if response is not None:
            status = response.status_code
            if status == 201:
                return verify(record, item, response.json().get("data", {}), digest, seconds, failures + 1)
            if status == 429:
                delay = retry_after(response)
                throttle.pause(delay)
                if stats:
                    stats.retried()
                output.say(f"Rate limit reached, all uploads pause for {format_duration(delay)}")
                continue
            if status in (401, 403):
                stop.set()
                return {**record, "status": "fatal", "http_status": status, "error": excerpt(response)}
            if status < 500 and status != 408:
                return {**record, "status": "rejected", "http_status": status, "error": excerpt(response)}
            error = f"HTTP {status}: {excerpt(response)}"
            unsent = status in UNSENT_STATUSES

        failures += 1
        if not unsent:
            result = find_after_error(api, item, record, digest, seconds, failures, error, stop)
            if result is not None:
                return result
            if not incomplete:
                # The server may still be storing the file, and sending it again could create a copy
                return {
                    **record,
                    "status": "failed",
                    "attempts": failures,
                    "error": f"{error}. The server may still store the file, so it was not sent again. "
                    "The next run will check.",
                }
        if failures > args.retries:
            return {**record, "status": "failed", "attempts": failures, "error": error}
        delay = retry_delay(failures)
        if stats:
            stats.retried()
        output.say(f"Retrying {item.label} in {delay}s after attempt {failures}: {error}")
        if stop.wait(delay):
            return {**record, "status": "cancelled", "error": error}


def find_after_error(
    api: Api, item: Item, record: dict, digest: str, seconds: float, attempts: int, error: str, stop: threading.Event
) -> dict | None:
    """The final record when the file is on the server or the check fails, None when the server confirms it is absent."""
    if stop.wait(RETRY_CHECK_DELAY):
        return {**record, "status": "cancelled", "error": error}
    local_digest = digest or file_sha256(item.path)
    try:
        stored = api.find_stored(item, local_digest)
    except (httpx.HTTPError, ValueError) as exception:
        return {
            **record,
            "status": "failed",
            "attempts": attempts,
            "error": f"{error}; then checking whether the file reached the server failed: {exception}. "
            "It was not sent again. The next run will check.",
        }
    if stored is not None:
        return verify(record, item, stored, local_digest, seconds, attempts, note=f"found on the server after: {error}")
    return None


def retry_delay(failures: int) -> float:
    return min(10 * 2 ** (failures - 1), 300)


def verify(record: dict, item: Item, stored: dict, digest: str, seconds: float, attempts: int, note: str | None = None) -> dict:
    mismatches = []
    if stored.get("original_filename") != item.name:
        mismatches.append(f"name {stored.get('original_filename')!r}")
    if stored.get("size_bytes") != item.size:
        mismatches.append(f"size {stored.get('size_bytes')}")
    if stored.get("checksum_sha256") != digest:
        mismatches.append("checksum")
    result = {
        **record,
        "status": "mismatch" if mismatches else "uploaded",
        "uuid": stored.get("uuid"),
        "attempts": attempts,
        "seconds": seconds,
        "mb_per_s": round(item.size / seconds / 1e6, 2) if seconds > 0 else None,
    }
    if mismatches:
        result["error"] = "the server has a different " + ", ".join(mismatches)
    if note:
        result["note"] = note
        result["recovered"] = True
    return result


def run(api: Api, pending: list[Item], skipped: list[tuple[Item, str, str]], args: argparse.Namespace, output: Output) -> Stats:
    stats = Stats(len(pending), sum(item.size for item in pending))
    stats.statuses.update(reason for _, reason, _ in skipped)
    stop = threading.Event()
    reporter_stop = threading.Event()
    throttle = Throttle(stop)
    stats.throttle = throttle

    def report() -> None:
        while not reporter_stop.wait(args.progress_interval):
            output.say(stats.progress())

    def handle(item: Item, record: dict) -> None:
        stats.add(item, record)
        if record["status"] == "cancelled":
            return
        output.log(record)
        if record["status"] == "uploaded":
            output.say(f"uploaded  {item.label}  {mb(item.size)}  {record['seconds']}s  {record['mb_per_s']} MB/s", always=False)
        else:
            output.say(f"{record['status']}  {item.label}  {record.get('error', '')}")
        if record["status"] == "fatal":
            output.say("Stopping: the API refused the token. Fix the token or the team access, then run again.")

    threading.Thread(target=report, daemon=True).start()
    executor = ThreadPoolExecutor(max_workers=args.concurrency)
    remaining = {
        executor.submit(upload_item, api, item, args, throttle, stop, output, stats): item for item in pending
    }

    def drain() -> None:
        for future in as_completed(list(remaining)):
            item = remaining.pop(future)
            try:
                record = future.result()
            except Exception as exception:  # noqa: BLE001, any failure of one file becomes a failed record
                record = {
                    "path": str(item.path),
                    "folder": item.folder,
                    "name": item.name,
                    "size": item.size,
                    "status": "failed",
                    "error": f"unexpected error: {type(exception).__name__}: {exception}",
                }
            handle(item, record)

    first_interrupt: float | None = None
    try:
        while True:
            try:
                drain()
                break
            except KeyboardInterrupt:
                now = time.monotonic()
                if first_interrupt is None:
                    first_interrupt = now
                    stats.interrupted = True
                    stop.set()
                    output.say("Stopping: the uploads in progress will finish first. Press Ctrl-C again to quit at once.")
                # uv forwards the terminal's interrupt, so one Ctrl-C can arrive twice within milliseconds
                elif now - first_interrupt > INTERRUPT_REPEAT_SECONDS:
                    output.say("Quitting. The next run will check which files reached the server.")
                    output.close()
                    os._exit(130)
    finally:
        # on an unexpected error, the queued uploads must not go on without anyone logging them
        stop.set()
        reporter_stop.set()
        executor.shutdown(wait=True, cancel_futures=True)
    return stats


def read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        token = args.token_file.read_text(encoding="utf-8").strip()
    else:
        token = args.settings.get(TOKEN_VARIABLE, "").strip()
    if not token:
        raise FatalError(f"No token. Set {TOKEN_VARIABLE}, add it to the --env-file or pass --token-file.")
    return token


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, with optional quotes and export. Blank lines and lines starting with # are ignored."""
    values: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key:
            raise ValueError(f"{path}, line {number}: expected KEY=VALUE")
        if key not in SETTINGS:
            raise ValueError(f"{path}, line {number}: unknown setting {key}, expected one of {', '.join(SETTINGS)}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Upload a folder tree of files to a Time Atlas team.\nSubfolders become folders in the team's files.",
        epilog="example: %(prog)s --env-file upload.env --dry-run\nThe README explains the settings file, the statuses in the log and the exit codes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    where = parser.add_argument_group("where to upload")
    where.add_argument("source", metavar="LOCAL_FOLDER", type=Path, nargs="?", help="local folder to upload (or TIME_ATLAS_LOCAL_FOLDER)")
    where.add_argument("--api", metavar="URL", help="API base URL, for example https://api.timeatlas.eu/v1 (or TIME_ATLAS_API)")
    where.add_argument("--team", metavar="UUID", help="team UUID (or TIME_ATLAS_TEAM)")
    where.add_argument(
        "--team-folder", metavar="PATH", help="team folder that receives the tree, for example collections/maps (or TIME_ATLAS_TEAM_FOLDER)"
    )
    where.add_argument(
        "--token-file", metavar="FILE", type=Path, help=f"file that holds the API token (or {TOKEN_VARIABLE}, which holds the token itself)"
    )
    where.add_argument("--env-file", metavar="FILE", type=Path, help="file with TIME_ATLAS_* settings, one KEY=VALUE per line")

    what = parser.add_argument_group("what to upload")
    what.add_argument("--extensions", metavar="LIST", default=DEFAULT_EXTENSIONS, help=f"file extensions to upload (default {DEFAULT_EXTENSIONS})")
    what.add_argument("--max-bytes", metavar="N", type=int, default=DEFAULT_MAX_BYTES, help="skip larger files (default 500 MiB, the server limit)")

    checks = parser.add_argument_group("checks")
    checks.add_argument("--dry-run", action="store_true", help="show what would be uploaded and stop")
    checks.add_argument("--limit", metavar="N", type=int, help="upload at most N files, to try a few first")
    checks.add_argument(
        "--verify",
        action="store_true",
        help="compare the checksum of files the server already has, which reads them all from disk again",
    )

    speed = parser.add_argument_group("speed and retries")
    speed.add_argument("--concurrency", metavar="N", type=int, default=2, help="parallel uploads (default 2)")
    speed.add_argument("--retries", metavar="N", type=int, default=5, help="retries per file after a network or server error (default 5)")
    speed.add_argument("--timeout", metavar="SECONDS", type=float, default=900, help="seconds without progress before an upload is given up (default 900)")

    output = parser.add_argument_group("output")
    output.add_argument("--quiet", action="store_true", help="print no line per uploaded file")
    output.add_argument("--progress-interval", metavar="SECONDS", type=float, default=30, help="seconds between progress lines (default 30)")
    output.add_argument(
        "--log-folder", metavar="FOLDER", type=Path, help="folder for the JSON lines logs, one per run (default logs, or TIME_ATLAS_LOG_FOLDER)"
    )

    tests = parser.add_argument_group("for tests")
    tests.add_argument("--no-skip", action="store_true", help="upload files that the server already has, to measure the speed again")
    tests.add_argument("--max-rate", metavar="MBPS", type=float, help="upload speed limit per file in MB/s, to simulate a slow link")
    return parser


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)

    # options given on the command line win over the environment, which wins over the env file
    file_settings: dict[str, str] = {}
    if args.env_file:
        try:
            file_settings = read_env_file(args.env_file)
        except (OSError, ValueError) as error:
            parser.error(f"cannot read --env-file: {error}")
    args.settings = {
        key: os.environ[key] if key in os.environ else file_settings[key]
        for key in SETTINGS
        if key in os.environ or key in file_settings
    }
    file_name = args.env_file.name if args.env_file else None
    args.origins = {key: "environment" if key in os.environ else file_name for key in args.settings}
    for key, option in SETTINGS.items():
        if not option:
            continue
        if getattr(args, option) is not None:
            args.origins[key] = "command line"
        elif args.settings.get(key):
            setattr(args, option, Path(args.settings[key]) if option in ("source", "log_folder") else args.settings[key])
        else:
            args.origins[key] = "default"
    if args.token_file:
        args.origins[TOKEN_VARIABLE] = f"--token-file {args.token_file}"
    variables = {option: key for key, option in SETTINGS.items() if option}
    for option in ("source", "api", "team"):
        if getattr(args, option) is None:
            name = "the local folder" if option == "source" else f"--{option}"
            parser.error(f"{name} is required; give it on the command line or set {variables[option]}")

    if args.verify and args.no_skip:
        parser.error("--verify and --no-skip cannot be used together")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.team_folder and (args.team_folder.startswith("/") or ".." in args.team_folder.split("/")):
        parser.error("--team-folder must be a relative path without '..'")
    if args.log_folder is None:
        args.log_folder = Path(DEFAULT_LOG_FOLDER)
    return args


def new_log(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    name = f"upload-log-{datetime.now():%Y%m%d-%H%M%S}"
    for suffix in ("", *(f"-{n}" for n in range(2, 100))):
        path = folder / f"{name}{suffix}.jsonl"
        try:
            path.open("x").close()
        except FileExistsError:
            continue
        return path
    raise FileExistsError(f"too many logs named {name} in {folder}")


def describe_settings(args: argparse.Namespace, source: Path) -> dict[str, dict[str, str | None]]:
    """Each setting with where it came from, so a variable left in the shell cannot redirect the upload unnoticed."""
    origins = args.origins
    return {
        "team": {"value": args.team, "from": origins["TIME_ATLAS_TEAM"]},
        "team folder": {"value": args.team_folder or "(top folder)", "from": origins["TIME_ATLAS_TEAM_FOLDER"]},
        "local folder": {"value": str(source), "from": origins["TIME_ATLAS_LOCAL_FOLDER"]},
        "API": {"value": args.api, "from": origins["TIME_ATLAS_API"]},
        "token": {"value": None, "from": origins.get(TOKEN_VARIABLE, "missing")},
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    source = args.source.resolve()
    if not source.is_dir():
        print(f"Not a folder: {source}", file=sys.stderr)
        return 2
    extensions = {e.strip().lower().lstrip(".") for e in args.extensions.split(",") if e.strip()}
    try:
        log_path = new_log(args.log_folder)
    except OSError as error:
        print(f"Cannot write a log in {args.log_folder}: {error}", file=sys.stderr)
        return 2
    output = Output(log_path, args.quiet)
    settings = describe_settings(args, source)
    output.say("Settings: " + ", ".join(
        f"{name} {setting['value']} ({setting['from']})" if setting["value"] else f"{name} ({setting['from']})"
        for name, setting in settings.items()
    ))
    output.log({"event": "settings", **settings})

    try:
        max_rate = args.max_rate * 1e6 if args.max_rate else None
        api = Api(args.api, args.team, read_token(args), args.concurrency, args.timeout, max_rate)
        api.check_access()
        output.say(f"Scanning {source}")
        items, unreadable = scan(source, args.team_folder, extensions)
        pending, skipped = plan(api, items, args, output)
        skipped = unreadable + skipped
    except FatalError as error:
        print(error, file=sys.stderr)
        return 2
    except (httpx.HTTPError, ValueError) as error:
        print(f"Listing the team's files failed: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Stopped before uploading.", file=sys.stderr)
        return 130

    describe_plan(items, pending, skipped, output)
    if args.dry_run:
        return 0

    output.log({
        "event": "start", "source": str(source), "api": args.api, "team": args.team, "folder": args.team_folder,
        "concurrency": args.concurrency, "pending_files": len(pending), "pending_bytes": sum(i.size for i in pending),
    })
    for item, reason, detail in skipped:
        output.log({
            "path": str(item.path), "folder": item.folder, "name": item.name, "size": item.size,
            "status": reason, "error": detail or None,
        })

    stats = run(api, pending, skipped, args, output)
    summary = stats.summary()
    output.log(summary)
    output.say(stats.progress())
    output.say(
        f"Summary: {json.dumps(summary['statuses'])}, {gb(summary['uploaded_bytes'])} "
        f"in {format_duration(summary['elapsed_seconds'])}, {summary['average_mb_per_s']} MB/s"
    )
    if "file_seconds_median" in summary:
        output.say(
            f"Per file: median {summary['file_seconds_median']}s, p95 {summary['file_seconds_p95']}s, "
            f"median {summary['file_mb_per_s_median']} MB/s"
        )
    output.say(f"Log: {log_path.resolve()}")
    output.close()
    if any(summary["statuses"].get(s) for s in PROBLEM_STATUSES):
        return 1
    return 130 if stats.interrupted else 0


if __name__ == "__main__":
    sys.exit(main())

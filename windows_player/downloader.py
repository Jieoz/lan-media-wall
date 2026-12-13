"""Resumable media download + sha256 verification + cache manager (§6).

Downloads media items in the background via HTTP Range (WebDAV/HTTP GET — SMB
deliberately avoided per §6.1). Partial downloads land in `<item>.part` and are
resumed from their current byte length using a `Range: bytes=N-` request. On
completion the file is sha256-verified against the item's `sha256` (when given)
and atomically renamed into place. Cache state is exposed in the exact shape
status.cache wants: "ready" | "downloading:NN%" | "error" | "verifying".

The Range math (offset/headers/expected total) is pure and unit-tested; the
network loop is thin around it.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import requests
except Exception:  # pragma: no cover
    requests = None  # type: ignore


def range_header(existing_bytes: int) -> Optional[Dict[str, str]]:
    """Header to resume from `existing_bytes`. None when starting fresh."""
    if existing_bytes <= 0:
        return None
    return {"Range": f"bytes={existing_bytes}-"}


def percent(downloaded: int, total: Optional[int]) -> int:
    """Integer 0–100 progress. Unknown total → 0 until done is signalled."""
    if not total or total <= 0:
        return 0
    return max(0, min(100, int(downloaded * 100 // total)))


def expected_total(existing_bytes: int, resp_status: int,
                   content_length: Optional[int],
                   content_range_total: Optional[int]) -> Optional[int]:
    """Resolve the full object size from a (possibly partial) response.

    - 206 + Content-Range "bytes a-b/TOTAL" → TOTAL is authoritative.
    - 206 with only Content-Length L → existing + L.
    - 200 (server ignored Range) → Content-Length is the whole object.
    """
    if resp_status == 206:
        if content_range_total is not None:
            return content_range_total
        if content_length is not None:
            return existing_bytes + content_length
        return None
    # 200 OK: full body, server ignored our Range
    return content_length


def parse_content_range_total(value: Optional[str]) -> Optional[int]:
    """Parse the TOTAL out of a Content-Range header: 'bytes 0-99/12345'."""
    if not value:
        return None
    try:
        # format: bytes <start>-<end>/<total>  (total may be '*')
        tail = value.split("/")[-1].strip()
        if tail == "*":
            return None
        return int(tail)
    except (ValueError, IndexError):
        return None


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


@dataclass
class CacheEntry:
    item_id: str
    state: str = "pending"   # pending|downloading|verifying|ready|error
    progress: int = 0        # 0–100
    error: str = ""
    path: Optional[Path] = None
    expected_size: Optional[int] = None

    def status_value(self) -> str:
        """Render to the status.cache string form (§5.1 / §6.4).

        Truthfulness invariant (E0001): the wire string is the ONLY completion
        signal the controller can see, and it must NEVER report 100 before the
        atomic finalize + checksum. The last chunk makes ``progress`` reach 100
        while ``state`` is still ``downloading`` (verify+``part.replace`` happen
        after), so the DOWNLOADING projection is capped at 99. 100 appears only
        as ``ready`` — after sha256 verify and the atomic publish.
        """
        if self.state == "ready":
            return "ready"
        if self.state == "downloading":
            pct = 99 if self.progress >= 100 else max(0, self.progress)
            return f"downloading:{pct}%"
        if self.state == "verifying":
            return "verifying"
        if self.state == "retrying":
            return "retrying"
        if self.state == "error":
            return f"error:{self.error}" if self.error else "error"
        return self.state


class Downloader:
    """Two workers, 64 runnable contents, overflow retained as plain metadata."""

    def __init__(self, cache_dir: Path, *,
                 on_change: Optional[Callable[[], None]] = None,
                 chunk_size: int = 256 * 1024,
                 timeout: float = 30.0,
                 retry_base_delay_s: float = 1.0,
                 retry_max_delay_s: float = 30.0,
                 max_retry_attempts: int = 5):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.on_change = on_change
        self.chunk_size = chunk_size
        self.timeout = timeout
        # §6 transport-layer retry budget (mirrors Android Downloader).
        # Instant ConnectionError / short reads share this budget with any
        # future HTTP 429/503 path; field evidence on Android: 2 of 96 music
        # items died on ConnectException with zero retries while siblings of
        # the same batch succeeded.
        self.retry_base_delay_s = retry_base_delay_s
        self.retry_max_delay_s = retry_max_delay_s
        self.max_retry_attempts = max_retry_attempts
        self._entries: Dict[str, CacheEntry] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pending: List[Dict[str, Any]] = []
        self._backlog: List[Dict[str, Any]] = []
        self._active: set[str] = set()
        self._condition = threading.Condition(self._lock)
        self._aliases: Dict[str, str] = {}

    # --- public API ---------------------------------------------------
    def local_path(self, item: Dict[str, Any]) -> Path:
        """Stable on-disk name. Prefer sha256 (content-addressed) so identical
        media de-dupes; fall back to item_id + extension."""
        iid = str(item["item_id"])
        name = item.get("name", iid)
        for value in (iid, name):
            if (not isinstance(value, str) or not value or
                    re.search(r'[<>:"/\\|?*\x00-\x1f]', value) or
                    value in ('.', '..') or value.endswith((' ', '.')) or
                    re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', value, re.I)):
                raise ValueError("unsafe cache identifier")
        ext = os.path.splitext(name)[1] or ".bin"
        sha = item.get("sha256")
        if sha and not re.fullmatch(r'[0-9a-fA-F]{64}', str(sha)):
            raise ValueError("invalid sha256")
        stem = sha if sha else str(item["item_id"])
        target = self.cache_dir / f"{stem}{ext}"
        self._check_write_path(target)
        return target

    def _check_write_path(self, path: Path) -> None:
        if not self.owns_path(path) or path.is_symlink():
            raise ValueError("unsafe cache path")
        # Windows junctions/reparse points must not be followed for writes.
        if path.exists() and getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError("cache reparse point")

    def owns_path(self, path) -> bool:
        """Fail closed unless *path* resolves inside the configured cache root."""
        try:
            root = self.cache_dir.resolve()
            candidate = Path(path).resolve()
            return candidate == root or root in candidate.parents
        except (OSError, RuntimeError, ValueError):
            return False

    def cache_status(self) -> Dict[str, str]:
        with self._lock:
            return {k: e.status_value() for k, e in self._entries.items()}

    def is_ready(self, item_id: str) -> bool:
        with self._lock:
            e = self._entries.get(item_id)
            return bool(e and e.state == "ready")

    def ready_path(self, item_id: str) -> Optional[Path]:
        with self._lock:
            e = self._entries.get(item_id)
            if e and e.state == "ready" and e.path:
                return e.path
            return None

    def ready_paths(self) -> Dict[str, Path]:
        """item_id -> on-disk path for every READY entry (cache inventory)."""
        with self._lock:
            return {k: e.path for k, e in self._entries.items()
                    if e.state == "ready" and e.path}

    def inflight_paths(self) -> Dict[str, Optional[Path]]:
        """item_id -> partial path (or None) for entries still downloading /
        verifying — these are protected as ``inflight`` (their ``.part`` must
        never be reclaimed under a delete window)."""
        with self._lock:
            out: Dict[str, Optional[Path]] = {}
            for k, e in self._entries.items():
                if e.state in ("pending", "downloading", "verifying", "retrying"):
                    out[k] = e.path
            return out

    def prune_entries(self, item_ids: List[str]) -> None:
        """Drop cache-index rows whose physical blob was just deleted, so no
        entry keeps pointing at a removed file (design §4.2 step 6)."""
        with self._lock:
            removed = set(item_ids)
            for iid in removed:
                self._entries.pop(iid, None)
            # Worker keys are pool slots, independent of media identifiers.
            self._aliases = {alias: leader for alias, leader in self._aliases.items()
                             if alias not in removed and leader not in removed}
        self._notify()

    def delete_ready_path_if_idle(self, path: Path) -> bool:
        """Delete under the lock that owns downloader state publication."""
        with self._lock:
            if not self.owns_path(path):
                return False
            target = Path(path).resolve(strict=False)
            for entry in self._entries.values():
                if entry.path is None:
                    continue
                if (Path(entry.path).resolve(strict=False) == target and
                        entry.state in ("pending", "downloading", "verifying",
                                      "retrying")):
                    return False
            try:
                if not target.exists():
                    return False
                target.unlink()
                return not target.exists()
            except OSError:
                return False

    def prefetch(self, items: List[Dict[str, Any]], *, priority: bool = False) -> None:
        """Queue a batch; foreground prepare promotes pending work, never preempts IO."""
        for item in items:
            try:
                self._ensure_entry_and_start(item, priority=priority)
            except ValueError:
                self._fail(item['item_id'], 'unsafe-path')

    def _ensure_entry_and_start(self, item: Dict[str, Any], *, priority=False) -> None:
        item_id = item["item_id"]
        target = self.local_path(item)
        with self._lock:
            if self._stop.is_set() or item_id in self._active:
                return
            for queued in self._pending + self._backlog:
                if queued['item_id'] == item_id:
                    if priority:
                        self._promote_locked(item_id)
                    return
            for leader, entry in self._entries.items():
                if (entry.path == target and leader != item_id and
                        entry.state in ('pending', 'downloading', 'verifying', 'retrying') and
                        (leader in self._active or any(q['item_id'] == leader
                         for q in self._pending + self._backlog))):
                    self._aliases[item_id] = leader
                    self._entries[item_id] = CacheEntry(item_id=item_id, state=entry.state,
                                                       path=target, progress=entry.progress,
                                                       expected_size=item.get('size'))
                    if priority:
                        self._promote_locked(leader)
                    return
            # already on disk and matching → mark ready without re-download
            self._aliases.pop(item_id, None)
            entry = self._entries.get(item_id)
            if entry and entry.state in ("downloading", "verifying", "retrying"):
                return  # in flight
            if target.exists() and self._quick_ok(target, item):
                self._entries[item_id] = CacheEntry(
                    item_id=item_id, state="ready", progress=100, path=target)
            else:
                self._entries[item_id] = CacheEntry(
                    item_id=item_id, state="pending", path=target,
                    expected_size=item.get('size'))
                # Execution capacity is not a playlist-size limit. Like Android,
                # retain overflow as data and feed it as workers free queue slots.
                if priority:
                    if len(self._pending) >= 64:
                        self._backlog.insert(0, self._pending.pop())
                    self._pending.insert(0, dict(item))
                elif len(self._pending) < 64:
                    self._pending.append(dict(item))
                else:
                    self._backlog.append(dict(item))
                if not self._threads:
                    for n in range(2):
                        t = threading.Thread(target=self._consume, name=f'dl-worker-{n}', daemon=True)
                        self._threads[str(n)] = t
                        t.start()
                self._condition.notify_all()
        # on_change may synchronously read cache_status; never invoke under lock.
        self._notify()

    def _promote_locked(self, item_id: str) -> None:
        for queue in (self._pending, self._backlog):
            for item in queue:
                if item['item_id'] == item_id:
                    queue.remove(item)
                    if len(self._pending) >= 64:
                        self._backlog.insert(0, self._pending.pop())
                    self._pending.insert(0, item)
                    return

    def _pump_backlog_locked(self) -> None:
        while self._backlog and len(self._pending) < 64 and not self._stop.is_set():
            self._pending.append(self._backlog.pop(0))

    def _consume(self) -> None:
        while not self._stop.is_set():
            with self._condition:
                self._condition.wait_for(lambda: self._pending or self._stop.is_set())
                if self._stop.is_set():
                    return
                item = self._pending.pop(0)
                self._pump_backlog_locked()
                self._active.add(item['item_id'])
                self._entries[item['item_id']].state = 'downloading'
            try:
                self._worker(item)
            finally:
                with self._condition:
                    self._active.discard(item['item_id'])
                    self._condition.notify_all()

    def restore_cached(self, items: List[Dict[str, Any]]) -> None:
        """Rebuild only requested persisted entries; no network or directory scan."""
        for item in items:
            try:
                target = self.local_path(item)
                if (target.is_file() and self._quick_ok(target, item) and
                        (not item.get('sha256') or
                         sha256_file(target).lower() == str(item['sha256']).lower())):
                    self._set(item['item_id'], state='ready', progress=100, path=target)
            except (ValueError, OSError):
                continue

    def _quick_ok(self, path: Path, item: Dict[str, Any]) -> bool:
        size = item.get("size")
        if size is not None and path.stat().st_size != size:
            return False
        # Fast reuse trusts a previously verified publish; process restart uses
        # restore_cached to rehash before rebuilding the in-memory ready index.
        return True

    # --- worker -------------------------------------------------------
    def _retry_delay_s(self, attempt: int) -> float:
        """Exponential backoff for transport retries. `attempt` is 1-based."""
        shift = min(max(attempt - 1, 0), 20)
        return min(self.retry_max_delay_s,
                   self.retry_base_delay_s * (2 ** shift))

    def _sleep_interruptibly(self, delay_s: float) -> bool:
        """Sleep in slices so stop() can cut a retry wait short. True = continue."""
        remaining = delay_s
        while not self._stop.is_set() and remaining > 0:
            slice_s = min(remaining, 0.05)
            time.sleep(slice_s)
            remaining -= slice_s
        return not self._stop.is_set()

    def _worker(self, item: Dict[str, Any]) -> None:
        item_id = item["item_id"]
        target = self.local_path(item)
        part = target.with_suffix(target.suffix + ".part")
        url = item["url"]
        if requests is None:
            self._fail(item_id, "requests-unavailable")
            return
        attempt = 0
        try:
            while not self._stop.is_set():
                self._check_write_path(part)
                self._check_write_path(target)
                existing = part.stat().st_size if part.exists() else 0
                headers = range_header(existing) or {}
                try:
                    with requests.get(url, headers=headers, stream=True,
                                      timeout=self.timeout) as resp:
                        if resp.status_code in (429, 503):
                            if attempt >= self.max_retry_attempts:
                                self._fail(item_id, f"http-{resp.status_code}")
                                return
                            attempt += 1
                            self._set(item_id, state="retrying", path=target)
                            if not self._sleep_interruptibly(
                                    self._retry_delay_s(attempt)):
                                return
                            continue
                        if resp.status_code not in (200, 206):
                            self._fail(item_id, f"http-{resp.status_code}")
                            return
                        if resp.status_code == 200 and existing:
                            # server ignored Range → restart from scratch
                            existing = 0
                            part.unlink(missing_ok=True)
                        clen = resp.headers.get("Content-Length")
                        clen_i = int(clen) if clen and clen.isdigit() else None
                        cr_total = parse_content_range_total(
                            resp.headers.get("Content-Range"))
                        range_end = None
                        if resp.status_code == 206:
                            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',
                                                 resp.headers.get('Content-Range', ''))
                            if not match:
                                self._fail(item_id, 'content-range')
                                return
                            start, range_end, range_total = map(int, match.groups())
                            if (start != existing or range_end < start or range_end >= range_total or
                                    (clen_i is not None and clen_i != range_end-start+1)):
                                self._fail(item_id, 'content-range')
                                return
                        total = expected_total(
                            existing, resp.status_code, clen_i, cr_total
                        ) or item.get("size")
                        downloaded = existing
                        self._set(item_id, state="downloading",
                                  progress=percent(downloaded, total),
                                  path=target)
                        mode = "ab" if existing else "wb"
                        self._check_write_path(part)
                        with part.open(mode) as f:
                            for chunk in resp.iter_content(self.chunk_size):
                                if self._stop.is_set():
                                    return  # leave .part for next resume
                                if not chunk:
                                    continue
                                f.write(chunk)
                                downloaded += len(chunk)
                                self._set(item_id, state="downloading",
                                          progress=percent(downloaded, total))
                        if self._stop.is_set():
                            return
                        # §6 short read = transport cut, NOT content error.
                        # Keep .part and resume with Range on the next attempt.
                        # True content corruption (full length, wrong sha) still
                        # falls through to the sha256 guard below — that is the
                        # B2 black-screen root-cause guard and must stay terminal.
                        if total and total > 0 and downloaded < total:
                            if attempt >= self.max_retry_attempts:
                                self._fail(item_id, "truncated")
                                return
                            attempt += 1
                            self._set(item_id, state="retrying", path=target)
                            if not self._sleep_interruptibly(
                                    self._retry_delay_s(attempt)):
                                return
                            continue
                        if range_end is not None and downloaded != range_end + 1:
                            self._fail(item_id, 'content-range')
                            return
                        if total is not None and downloaded != total:
                            self._fail(item_id, 'size-mismatch')
                            return
                        break  # body complete → verify
                except Exception as exc:
                    # Transport failure shares the same budget as 429/503.
                    # Preserve the real exception name for diagnosis; keep
                    # .part so the next attempt resumes with Range.
                    if self._stop.is_set():
                        return
                    if attempt >= self.max_retry_attempts:
                        self._fail(item_id, type(exc).__name__)
                        return
                    attempt += 1
                    self._set(item_id, state="retrying", path=target)
                    if not self._sleep_interruptibly(
                            self._retry_delay_s(attempt)):
                        return
                    continue
            if self._stop.is_set():
                return
            # verify
            self._set(item_id, state="verifying")
            if item.get('size') is not None and part.stat().st_size != item['size']:
                self._fail(item_id, 'size-mismatch')
                return
            sha = item.get("sha256")
            if sha:
                actual = sha256_file(part)
                if actual.lower() != str(sha).lower():
                    part.unlink(missing_ok=True)  # corrupt; force clean retry
                    self._fail(item_id, "sha256-mismatch")
                    return
            with self._lock:
                entry = self._entries.get(item_id)
                if entry is None or entry.state not in ("downloading", "verifying",
                                                       "retrying"):
                    return
                self._check_write_path(part)
                self._check_write_path(target)
                part.replace(target)  # atomic publish under cleanup exclusion
                entry.state = "ready"
                entry.progress = 100
                entry.path = target
                for alias, leader in list(self._aliases.items()):
                    if leader == item_id:
                        del self._aliases[alias]
                        follower = self._entries.get(alias)
                        if follower is None or follower.path != target:
                            continue
                        expected = follower.expected_size
                        valid = expected is None or expected == downloaded
                        self._entries[alias] = CacheEntry(
                            alias, state='ready' if valid else 'error',
                            progress=100 if valid else 0, path=target,
                            error='' if valid else 'size-mismatch', expected_size=expected)
            self._notify()
        except Exception as exc:  # unexpected non-transport failure
            if not self._stop.is_set():
                self._fail(item_id, type(exc).__name__)

    # --- state helpers ------------------------------------------------
    def _set(self, item_id: str, **kw: Any) -> None:
        with self._lock:
            e = self._entries.setdefault(item_id, CacheEntry(item_id=item_id))
            for k, v in kw.items():
                setattr(e, k, v)
            for alias, leader in list(self._aliases.items()):
                if leader == item_id and alias in self._entries:
                    for k, v in kw.items():
                        setattr(self._entries[alias], k, v)
                    if e.state == 'error':
                        del self._aliases[alias]
        self._notify()

    def _fail(self, item_id: str, err: str) -> None:
        self._set(item_id, state="error", error=err)

    def _notify(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

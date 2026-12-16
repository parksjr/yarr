"""Shared rate-limit-safe download pacing, backoff, and circuit breaker."""

import contextlib
import math
import random
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from app import config
from app.jobs import Job, JobCancelled, PlaylistTrack

# Process-wide lock ensuring at most one audio download runs at a time across
# YouTube and Spotify, even if multiple tabs submit jobs concurrently.
DOWNLOAD_LOCK = threading.Lock()

_RETRY_AFTER_RE = re.compile(r"retry[-_\s]?after\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_HTTP_429_RE = re.compile(r"\b429\b")
_HTTP_403_RE = re.compile(r"\b403\b")


class PausedSignal(Exception):
    """Internal signal raised when a pause is requested while waiting for a slot."""


@dataclass
class PacingConfig:
    min_delay: float = 4.0
    max_delay: float = 10.0
    cooldown_every: int = 10
    cooldown_min: float = 20.0
    cooldown_max: float = 35.0
    backoff_base: float = 30.0
    max_retries: int = 2
    circuit_breaker: int = 2

    @classmethod
    def from_config(cls) -> "PacingConfig":
        min_d = max(0.0, config.PLAYLIST_MIN_DELAY)
        max_d = max(min_d, config.PLAYLIST_MAX_DELAY)
        cd_min = max(0.0, config.PLAYLIST_COOLDOWN_MIN)
        cd_max = max(cd_min, config.PLAYLIST_COOLDOWN_MAX)
        return cls(
            min_delay=min_d,
            max_delay=max_d,
            cooldown_every=max(0, config.PLAYLIST_COOLDOWN_EVERY),
            cooldown_min=cd_min,
            cooldown_max=cd_max,
            backoff_base=max(0.0, config.PLAYLIST_BACKOFF_BASE),
            max_retries=max(0, config.PLAYLIST_MAX_RETRIES),
            circuit_breaker=max(1, config.PLAYLIST_CIRCUIT_BREAKER),
        )


@dataclass
class RateLimitMatch:
    is_rate_limit: bool
    retry_after: Optional[float] = None
    reason: str = ""


def classify_error(exc_or_msg) -> RateLimitMatch:
    """Detect upstream rate-limit / bot-check signals and optional Retry-After."""
    text = str(exc_or_msg or "")
    lower = text.lower()
    retry_after: Optional[float] = None
    ra_match = _RETRY_AFTER_RE.search(text)
    if ra_match:
        try:
            retry_after = max(0.0, float(ra_match.group(1)))
        except ValueError:
            retry_after = None

    if _HTTP_429_RE.search(lower) or "too many requests" in lower:
        return RateLimitMatch(True, retry_after, "HTTP 429 Too Many Requests")
    if (
        "confirm you're not a bot" in lower
        or "confirm you\u2019re not a bot" in lower
        or "sign in to confirm" in lower
        or "not a bot" in lower
    ):
        return RateLimitMatch(True, retry_after, "YouTube bot check")
    if "page needs to be reloaded" in lower:
        return RateLimitMatch(True, retry_after, "YouTube block (page reload required)")
    if _HTTP_403_RE.search(lower) or "forbidden" in lower:
        return RateLimitMatch(True, retry_after, "HTTP 403 Forbidden")
    if "rate limit" in lower or "rate-limit" in lower or "ratelimit" in lower or "throttl" in lower:
        return RateLimitMatch(True, retry_after, "Rate limited")
    if retry_after is not None:
        return RateLimitMatch(True, retry_after, "Retry-After requested")
    return RateLimitMatch(False)


def compute_backoff(attempt: int, base: float, retry_after: Optional[float] = None) -> float:
    """Exponential backoff (e.g. 30s -> 90s), honoring Retry-After if larger."""
    delay = max(0.0, base) * (3 ** max(0, attempt))
    if retry_after is not None and retry_after > delay:
        delay = retry_after
    return max(0.0, delay)


@contextlib.contextmanager
def acquire_download_slot(
    lock: Optional[threading.Lock] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    poll_interval: float = 0.2,
    sleep_fn: Callable[[float], None] = time.sleep,
):
    """Acquire the process-wide download lock without blocking cancel/pause."""
    target_lock = lock or DOWNLOAD_LOCK
    acquired = False
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelled()
            if pause_event is not None and pause_event.is_set():
                raise PausedSignal()
            if target_lock.acquire(blocking=False):
                acquired = True
                break
            sleep_fn(poll_interval)
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelled()
        if pause_event is not None and pause_event.is_set():
            raise PausedSignal()
        yield
    finally:
        if acquired:
            target_lock.release()


def interruptible_sleep(
    seconds: float,
    cancel_event: threading.Event,
    pause_event: Optional[threading.Event] = None,
    on_tick: Optional[Callable[[float], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    tick_interval: float = 0.5,
) -> str:
    """Sleep for ``seconds`` while polling cancel/pause and emitting countdown ticks.

    Returns ``"completed"``, ``"cancelled"``, or ``"paused"``.
    """
    if cancel_event.is_set():
        if on_tick:
            on_tick(0.0)
        return "cancelled"
    if pause_event is not None and pause_event.is_set():
        if on_tick:
            on_tick(0.0)
        return "paused"
    if seconds <= 0:
        if on_tick:
            on_tick(0.0)
        return "completed"

    deadline = monotonic_fn() + seconds
    while True:
        if cancel_event.is_set():
            if on_tick:
                on_tick(0.0)
            return "cancelled"
        if pause_event is not None and pause_event.is_set():
            if on_tick:
                on_tick(0.0)
            return "paused"
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            break
        if on_tick:
            on_tick(remaining)
        sleep_fn(min(tick_interval, remaining))

    if on_tick:
        on_tick(0.0)
    if cancel_event.is_set():
        return "cancelled"
    if pause_event is not None and pause_event.is_set():
        return "paused"
    return "completed"


def _pause_job(job: Job, reason: str) -> None:
    job.current_track_index = None
    job.cooldown_remaining = 0.0
    job.pause_reason = reason
    job.status = "paused"
    job.stage = "Paused"


def _compute_overall_progress(tracks: list[PlaylistTrack]) -> float:
    relevant = [t for t in tracks if t.available and t.selected]
    if not relevant:
        return 1.0
    finished = sum(1 for t in relevant if t.status in ("done", "saved", "failed"))
    return round(min(1.0, finished / len(relevant)), 3)


def run_paced_downloads(
    job: Job,
    track_indices: list[int],
    download_fn: Callable[[Job, PlaylistTrack, Path], tuple[str, dict]],
    staging_root: Path,
    cfg: Optional[PacingConfig] = None,
    rng=None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    lock: Optional[threading.Lock] = None,
) -> None:
    """Download selected playlist tracks serially with pacing, backoff, and circuit breaker."""
    cfg = cfg or PacingConfig.from_config()
    rng = rng or random
    target_lock = lock or DOWNLOAD_LOCK
    tracks = job.playlist_tracks or []
    by_index = {t.index: t for t in tracks}

    seen: set[int] = set()
    work_queue: list[PlaylistTrack] = []
    for idx in track_indices:
        if idx in seen:
            continue
        seen.add(idx)
        track = by_index.get(idx)
        if track is None or not track.available:
            continue
        if track.status in ("done", "saved"):
            continue
        track.selected = True
        track.status = "pending"
        track.error = None
        work_queue.append(track)

    for track in tracks:
        if track.available and not track.selected and track.status == "pending" and track.index not in seen:
            track.status = "skipped"

    total_work = len(work_queue)
    if total_work == 0:
        job.current_track_index = None
        job.cooldown_remaining = 0.0
        job.progress = 1.0
        job.status = "done"
        job.stage = "Ready"
        return

    completed_this_run = 0
    for pos, track in enumerate(work_queue):
        if job.cancel_event.is_set():
            raise JobCancelled()
        if job.pause_event.is_set():
            _pause_job(job, job.pause_reason or "Paused by you.")
            return

        if pos > 0:
            is_breather = (
                cfg.cooldown_every > 0
                and completed_this_run > 0
                and (completed_this_run % cfg.cooldown_every == 0)
            )
            if is_breather:
                delay = rng.uniform(cfg.cooldown_min, cfg.cooldown_max)
                label = "Cooling down"
            else:
                delay = rng.uniform(cfg.min_delay, cfg.max_delay)
                label = "Waiting before next track"

            def on_wait_tick(rem: float, _label: str = label) -> None:
                job.cooldown_remaining = rem
                job.stage = (
                    f"{_label} ({int(math.ceil(rem))}s)"
                    if rem > 0
                    else "Preparing next track"
                )

            outcome = interruptible_sleep(
                delay,
                job.cancel_event,
                job.pause_event,
                on_tick=on_wait_tick,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
            )
            if outcome == "cancelled":
                raise JobCancelled()
            if outcome == "paused":
                _pause_job(job, job.pause_reason or "Paused by you.")
                return

        track_staging = staging_root / f"track_{track.index:04d}"
        attempt = 0
        while True:
            track.status = "downloading"
            track.error = None
            job.current_track_index = track.index
            job.stage = f"Downloading track {pos + 1} of {total_work}: {track.title or 'track'}"
            try:
                with acquire_download_slot(
                    lock=target_lock,
                    cancel_event=job.cancel_event,
                    pause_event=job.pause_event,
                    sleep_fn=sleep_fn,
                ):
                    mp3_path, meta = download_fn(job, track, track_staging)
                track.mp3_path = mp3_path
                track.metadata = meta
                track.status = "done"
                track.error = None
                job.consecutive_rate_limits = 0
                completed_this_run += 1
                if not job.mp3_path:
                    job.mp3_path = mp3_path
                job.progress = _compute_overall_progress(tracks)
                break
            except JobCancelled:
                shutil.rmtree(track_staging, ignore_errors=True)
                raise
            except PausedSignal:
                shutil.rmtree(track_staging, ignore_errors=True)
                track.status = "pending"
                _pause_job(job, job.pause_reason or "Paused by you.")
                return
            except Exception as exc:
                if job.cancel_event.is_set():
                    shutil.rmtree(track_staging, ignore_errors=True)
                    raise JobCancelled() from exc
                shutil.rmtree(track_staging, ignore_errors=True)
                if job.pause_event.is_set():
                    track.status = "pending"
                    _pause_job(job, job.pause_reason or "Paused by you.")
                    return

                rl = classify_error(exc)
                if rl.is_rate_limit:
                    if attempt < cfg.max_retries:
                        backoff = compute_backoff(attempt, cfg.backoff_base, rl.retry_after)
                        attempt += 1
                        track.status = "backoff"
                        track.error = f"{rl.reason}; retrying in {int(math.ceil(backoff))}s"

                        def on_backoff_tick(
                            rem: float,
                            _reason: str = rl.reason,
                            _pos: int = pos,
                        ) -> None:
                            job.cooldown_remaining = rem
                            if rem > 0:
                                job.stage = f"{_reason} — retrying track {_pos + 1} in {int(math.ceil(rem))}s"
                            else:
                                job.stage = f"Retrying track {_pos + 1} of {total_work}"

                        outcome = interruptible_sleep(
                            backoff,
                            job.cancel_event,
                            job.pause_event,
                            on_tick=on_backoff_tick,
                            sleep_fn=sleep_fn,
                            monotonic_fn=monotonic_fn,
                        )
                        if outcome == "cancelled":
                            raise JobCancelled()
                        if outcome == "paused":
                            track.status = "pending"
                            _pause_job(job, job.pause_reason or "Paused by you.")
                            return
                        continue

                    track.status = "failed"
                    track.error = str(exc)
                    job.consecutive_rate_limits += 1
                    completed_this_run += 1
                    job.progress = _compute_overall_progress(tracks)
                    if job.consecutive_rate_limits >= cfg.circuit_breaker:
                        _pause_job(
                            job,
                            f"Paused after {job.consecutive_rate_limits} consecutive rate-limit "
                            f"errors ({rl.reason}). Completed tracks are ready to review and save.",
                        )
                        return
                    break

                track.status = "failed"
                track.error = str(exc)
                job.consecutive_rate_limits = 0
                completed_this_run += 1
                job.progress = _compute_overall_progress(tracks)
                break

    job.current_track_index = None
    job.cooldown_remaining = 0.0
    job.progress = 1.0
    done_count = sum(1 for t in tracks if t.status in ("done", "saved"))
    job.status = "done"
    job.stage = "Ready" if done_count > 0 else "No tracks downloaded"

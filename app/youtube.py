import logging
import re
import shutil
from pathlib import Path
from typing import Optional

import yt_dlp
from yt_dlp.utils import DownloadError

from app import abort, config, library, metadata
from app.jobs import Job, JobAborted, JobCancelled, PlaylistTrack

logger = logging.getLogger("yarr.youtube")

_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*topic\s*$", re.IGNORECASE)
_UNAVAILABLE_TITLES = {
    "[deleted video]",
    "[private video]",
    "deleted video",
    "private video",
}


def _progress_hook(job: Job, cancel, data: dict) -> None:
    # yt-dlp calls a progress hook often (once per downloaded block) and always
    # once more after each postprocessor, so this is the hook that stops the
    # download promptly, even while a subprocess such as ffmpeg is running.
    # ``cancel`` raises once the user has asked to cancel.
    cancel()
    status = data.get("status")
    if status == "downloading":
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        downloaded = data.get("downloaded_bytes") or 0
        if total:
            job.progress = round(min(0.9, 0.05 + 0.85 * (downloaded / total)), 3)
        job.stage = "Downloading audio"
    elif status == "finished":
        job.progress = 0.9
        job.stage = "Converting to MP3"


def _postprocessor_hook(cancel) -> None:
    # Covers a cancel that arrives between progress hooks, for example while a
    # postprocessor is running.
    cancel()


def _apply_ytdlp_env_opts(opts: dict, staging_dir: Path) -> None:
    if config.YTDLP_COOKIEFILE:
        cookie_path = Path(config.YTDLP_COOKIEFILE)
        if cookie_path.is_file():
            # yt-dlp writes the cookie jar back after extraction, so work on a
            # writable copy inside the per-job staging dir. The mounted source
            # can stay read-only.
            cookie_copy = staging_dir / "cookies.txt"
            shutil.copyfile(cookie_path, cookie_copy)
            opts["cookiefile"] = str(cookie_copy)
        else:
            logger.warning(
                "YTDLP_COOKIEFILE is set but %s is not a readable file; "
                "continuing without cookies.",
                cookie_path,
            )
    if config.YTDLP_PLAYER_CLIENTS:
        clients = [c.strip() for c in config.YTDLP_PLAYER_CLIENTS.split(",") if c.strip()]
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": clients}}


def _pick_thumbnail(entry: dict) -> str:
    thumb = str(entry.get("thumbnail") or "").strip()
    if thumb:
        return thumb
    thumbs = entry.get("thumbnails") or []
    for item in reversed(thumbs):
        if isinstance(item, dict) and item.get("url"):
            return str(item["url"]).strip()
    return ""


def resolve_playlist(
    job: Job,
    url: str,
    staging_dir: Path,
    library_root: Optional[Path] = None,
) -> tuple[str, list[PlaylistTrack]]:
    """Resolve YouTube playlist metadata without downloading audio."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    if job.cancel_event.is_set():
        raise JobCancelled()
    opts = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
        "skip_download": True,
    }
    _apply_ytdlp_env_opts(opts, staging_dir)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except (JobAborted, JobCancelled) as exc:
        raise JobCancelled() from exc
    except DownloadError as exc:
        if job.cancel_event.is_set():
            raise JobCancelled() from exc
        raise RuntimeError(str(exc)) from exc

    if job.cancel_event.is_set():
        raise JobCancelled()
    if not info:
        raise RuntimeError("Could not read that YouTube playlist.")

    entries = list(info.get("entries") or [])
    if not entries:
        raise RuntimeError("No tracks were found in that YouTube playlist.")

    collection_title = str(info.get("title") or "").strip() or "YouTube Playlist"
    index = library.scan_library(library_root or config.MUSIC_LIBRARY_PATH)
    tracks: list[PlaylistTrack] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            tracks.append(
                PlaylistTrack(
                    index=idx,
                    title="Unavailable video",
                    available=False,
                    unavailable_reason="Video is private or deleted",
                    selected=False,
                    status="unavailable",
                )
            )
            continue

        raw_title = str(entry.get("title") or "").strip()
        video_id = str(entry.get("id") or "").strip()
        raw_url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
        availability = str(entry.get("availability") or "").strip().lower()
        is_unavailable = (
            raw_title.lower() in _UNAVAILABLE_TITLES
            or availability in ("private", "unavailable")
            or (not video_id and not raw_url)
        )
        if is_unavailable:
            tracks.append(
                PlaylistTrack(
                    index=idx,
                    source_id=video_id,
                    url=raw_url,
                    title=raw_title or "Unavailable video",
                    available=False,
                    unavailable_reason="Video is private or deleted",
                    selected=False,
                    status="unavailable",
                )
            )
            continue

        if raw_url.startswith(("http://", "https://")):
            track_url = raw_url
        elif video_id:
            track_url = f"https://www.youtube.com/watch?v={video_id}"
        else:
            track_url = raw_url

        raw_uploader = str(
            entry.get("channel")
            or entry.get("uploader")
            or entry.get("playlist_uploader")
            or ""
        ).strip()
        uploader_clean = _TOPIC_SUFFIX_RE.sub("", raw_uploader).strip()
        artist, title = metadata.guess_artist_track(raw_title, uploader_clean)
        raw_duration = entry.get("duration")
        try:
            duration = int(round(float(raw_duration))) if raw_duration is not None else None
        except (TypeError, ValueError):
            duration = None

        match = index.find_match(artist, title)
        tracks.append(
            PlaylistTrack(
                index=idx,
                source_id=video_id,
                url=track_url,
                title=title,
                artist=artist,
                album="",
                album_artist=artist,
                date="",
                genre="",
                track_number=idx + 1,
                duration=duration,
                thumbnail=_pick_thumbnail(entry),
                available=True,
                in_library=bool(match),
                library_match=match,
                selected=not bool(match),
                status="pending",
            )
        )
    return collection_title, tracks


def _track_progress_hook(job: Job, cancel, track: PlaylistTrack, data: dict) -> None:
    cancel()
    status = data.get("status")
    if status == "downloading":
        job.stage = f"Downloading {track.title or 'track'}"
    elif status == "finished":
        job.stage = f"Converting {track.title or 'track'} to MP3"


def download_track(
    job: Job,
    track: PlaylistTrack,
    track_staging_dir: Path,
    quality: str = "192",
) -> tuple[str, dict]:
    """Download a single YouTube playlist track into ``track_staging_dir``."""
    track_staging_dir.mkdir(parents=True, exist_ok=True)
    if job.cancel_event.is_set():
        raise JobCancelled()
    cancel = abort.armed_abort(job.cancel_event, "youtube track download aborted")
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(track_staging_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "writethumbnail": True,
        "retries": 2,
        "fragment_retries": 2,
        "progress_hooks": [cancel, lambda d: _track_progress_hook(job, cancel, track, d)],
        "postprocessor_hooks": [lambda d: _postprocessor_hook(cancel)],
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(quality)},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ],
    }
    _apply_ytdlp_env_opts(opts, track_staging_dir)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(track.url, download=True)
    except (JobAborted, JobCancelled) as exc:
        raise JobCancelled() from exc
    except DownloadError as exc:
        if job.cancel_event.is_set():
            raise JobCancelled() from exc
        raise RuntimeError(str(exc)) from exc

    if job.cancel_event.is_set():
        raise JobCancelled()
    if not info:
        raise RuntimeError("Could not download that track from YouTube.")
    mp3 = _find_mp3(track_staging_dir)
    if mp3 is None:
        raise RuntimeError("The download finished but no MP3 file was produced.")
    meta = metadata.read_tags(mp3, info)
    if meta.get("track") is None and track.track_number:
        meta["track"] = track.track_number
    return mp3, meta


def fetch(job: Job, url: str, staging_dir: Path, quality: str = "192"):
    staging_dir.mkdir(parents=True, exist_ok=True)
    cancel = abort.armed_abort(job.cancel_event, "youtube fetch aborted")
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(staging_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "writethumbnail": True,
        "retries": 2,
        "fragment_retries": 2,
        # The bare ``cancel`` object is yt-dlp's preferred abort hook: its own
        # progress wrapper calls it and turns the failure into a stopped
        # download. The job's progress hook sits behind it.
        "progress_hooks": [cancel, lambda d: _progress_hook(job, cancel, d)],
        "postprocessor_hooks": [lambda d: _postprocessor_hook(cancel)],
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(quality)},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ],
    }
    _apply_ytdlp_env_opts(opts, staging_dir)
    if job.cancel_event.is_set():
        raise JobCancelled()
    from app import pacing

    try:
        with pacing.acquire_download_slot(pacing.DOWNLOAD_LOCK, job.cancel_event):
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
    except (JobAborted, JobCancelled) as exc:
        # The hook stop signal: yt-dlp reports the exception the hook raised.
        raise JobCancelled() from exc
    except DownloadError as exc:
        if job.cancel_event.is_set():
            # Belt and braces: anything else yt-dlp reports while a cancel is
            # pending is really the cancel, so report it as such.
            raise JobCancelled() from exc
        message = str(exc)
        if "403" in message or "Forbidden" in message:
            raise RuntimeError(
                "YouTube returned 403 Forbidden. This usually means YouTube rate-limited "
                "your IP after recent downloads, or the video needs a logged-in account "
                "(age-restricted or music content). Wait a few minutes and retry, or add a "
                "cookies file via the YTDLP_COOKIEFILE environment variable."
            ) from exc
        raise RuntimeError(message) from exc
    if job.cancel_event.is_set():
        raise JobCancelled()
    if not info:
        raise RuntimeError("Could not read that URL. Check that it is a valid YouTube link.")
    if info.get("_type") in ("playlist", "multi_video"):
        raise RuntimeError("Playlists are not supported. Paste a single video URL.")
    mp3 = _find_mp3(staging_dir)
    if mp3 is None:
        raise RuntimeError("The download finished but no MP3 file was produced.")
    # Imported lazily here to avoid a circular import (app.source imports this
    # module at startup).
    from app.source import FetchResult

    return FetchResult(mp3_paths=[mp3], info=info, chapters=info.get("chapters"))


def _find_mp3(staging_dir: Path):
    files = sorted(staging_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(files[0]) if files else None

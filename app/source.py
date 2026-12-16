"""Source routing for yarr downloads.

``main.py`` calls ``source.detect`` and ``source.fetch`` instead of importing a
specific downloader directly, so YouTube and Spotify share one fetch/save flow.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from app import youtube
from app.jobs import Job, JobCancelled


@dataclass
class UrlClassification:
    """Classified URL target for single-track vs collection routing."""

    source: str
    kind: str  # "single", "playlist", or "album"
    playlist_url: Optional[str] = None

    @property
    def is_collection(self) -> bool:
        return self.kind in ("playlist", "album")


@dataclass
class FetchResult:
    """What a source produced in the per-job staging directory."""

    mp3_paths: list[str]
    info: dict
    tracks: Optional[list] = None     # per-track metadata for multi-track Spotify
    chapters: Optional[list] = None   # raw YouTube chapters


def _is_real_youtube_playlist_id(list_id: str) -> bool:
    """Return True for real YouTube playlists; ignore auto-generated Mix/Radio IDs.

    Auto-generated YouTube Mixes use ``RD...`` IDs (such as ``RD...``,
    ``RDMM...``, ``RDAMVM...``), whereas editorial YouTube Music playlists use
    ``RDCLAK...``.
    """
    cleaned = (list_id or "").strip()
    if not cleaned:
        return False
    upper = cleaned.upper()
    if upper.startswith("RD") and not upper.startswith("RDCLAK"):
        return False
    return True


def classify(url: str) -> UrlClassification:
    """Classify a YouTube or Spotify URL into source, kind, and optional playlist_url.

    Only http(s) URLs on trusted domains are allowed. ``urlparse().hostname``
    is lowercased before matching so a mixed-case host cannot slip through.
    """
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Enter a YouTube or Spotify URL.")
    host = (parsed.hostname or "").lower()
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        qs = parse_qs(parsed.query)
        list_id = (qs.get("list") or [""])[0].strip()
        path = (parsed.path or "").rstrip("/").lower()
        has_video = (
            bool(qs.get("v"))
            or (host == "youtu.be" and bool(path.strip("/")))
            or path.startswith(("/shorts/", "/live/", "/embed/"))
        )
        if path == "/playlist" and list_id:
            return UrlClassification(source="youtube", kind="playlist")
        if has_video and list_id and _is_real_youtube_playlist_id(list_id):
            pl_host = "music.youtube.com" if host == "music.youtube.com" else "www.youtube.com"
            return UrlClassification(
                source="youtube",
                kind="single",
                playlist_url=f"https://{pl_host}/playlist?list={list_id}",
            )
        if not has_video and list_id and _is_real_youtube_playlist_id(list_id):
            return UrlClassification(source="youtube", kind="playlist")
        return UrlClassification(source="youtube", kind="single")

    if host == "open.spotify.com" or host.endswith(".spotify.com"):
        path = (parsed.path or "").lower()
        if "/playlist/" in path:
            return UrlClassification(source="spotify", kind="playlist")
        if "/album/" in path:
            return UrlClassification(source="spotify", kind="album")
        if "/track/" in path:
            return UrlClassification(source="spotify", kind="single")

    raise ValueError("Enter a YouTube or Spotify URL.")


def detect(url: str) -> str:
    """Return the source name for a URL, or raise ValueError."""
    return classify(url).source


def fetch(job: Job, url: str, staging_dir: Path, quality: str) -> FetchResult:
    """Detect the source and run its downloader into ``staging_dir``.

    Raises ``JobCancelled`` when the user aborts the fetch.
    """
    if job.cancel_event.is_set():
        raise JobCancelled()
    src = detect(url)
    if src == "youtube":
        result = youtube.fetch(job, url, staging_dir, quality)
    elif src == "spotify":
        # Lazy import: spotDL (and its heavy dependency tree) must not load at
        # app startup, only when a Spotify URL is actually fetched.
        from app import spotify

        result = spotify.fetch(job, url, staging_dir, quality)
    else:
        raise ValueError(f"Unsupported source: {src}")
    if job.cancel_event.is_set():
        raise JobCancelled()
    result.info["source"] = src
    return result

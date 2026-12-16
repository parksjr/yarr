import hashlib
import os
import shutil
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import chapters, config, jobs, library, metadata, pacing, source, youtube

STATIC_DIR = Path(__file__).parent / "static"


class NoCacheStaticFiles(StaticFiles):
    """Serve static assets with Cache-Control: no-cache so browsers revalidate after deploys."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _asset_version(filename: str) -> str:
    """Return a short content hash for a static file, or empty string if missing."""
    asset = STATIC_DIR / filename
    if not asset.is_file():
        return ""
    return hashlib.sha256(asset.read_bytes()).hexdigest()[:10]


def _render_index_html() -> str:
    """Inject content-hash query params into index.html for static CSS/JS."""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for filename in ("style.css", "app.js"):
        ver = _asset_version(filename)
        if ver:
            html = html.replace(f'"/static/{filename}"', f'"/static/{filename}?v={ver}"')
    return html


_INDEX_HTML = _render_index_html()


@asynccontextmanager
async def lifespan(_: FastAPI):
    config.STAGING_PATH.mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(title="yarr", version="0.1.0", lifespan=lifespan)
store = jobs.JobStore()


class CancelRequest(BaseModel):
    reason: str = ""


class FetchRequest(BaseModel):
    url: str


class SaveRequest(BaseModel):
    title: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    date: str = ""
    genre: str = ""
    track: int | None = None


class SaveManyRequest(BaseModel):
    tracks: list[SaveRequest]


class IndexedSaveTrack(SaveRequest):
    index: int | None = None


class SaveTracksRequest(BaseModel):
    tracks: list[IndexedSaveTrack]


class StartPlaylistRequest(BaseModel):
    track_indices: list[int] | None = None


class ResumePlaylistRequest(BaseModel):
    retry_failed: bool = False
    track_indices: list[int] | None = None


class BatchTrackRequest(SaveRequest):
    job_id: str


class BatchSaveRequest(BaseModel):
    tracks: list[BatchTrackRequest]


_SOURCE_LABELS = {"youtube": "YouTube", "spotify": "Spotify"}


def _info_subset(info: dict) -> dict:
    """Whitelist the info fields we expose on a job.

    YouTube jobs keep the same keys as before; ``source`` records which
    downloader produced the result, and Spotify's extra keys are included when
    present.
    """
    subset = {
        k: info.get(k)
        for k in ("id", "title", "uploader", "channel", "webpage_url", "duration", "thumbnail")
    }
    subset["source"] = info.get("source")
    if info.get("playlist_url"):
        subset["playlist_url"] = info["playlist_url"]
    # Spotify-only keys must not leak onto YouTube jobs (keeps the pre-change
    # YouTube payload exactly as before).
    if info.get("source") == "spotify":
        for k in ("artist", "album", "cover_url", "type", "count"):
            if info.get(k) is not None:
                subset[k] = info[k]
    return subset


def _run_fetch(job_id: str, url: str) -> None:
    job = store.get(job_id)
    if job is None:
        return
    job.status = "running"
    staging = config.STAGING_PATH / job_id
    try:
        if job.cancel_event.is_set():
            raise jobs.JobCancelled()
        clf = source.classify(url)
        src = clf.source
        job.source = src
        job.stage = f"Contacting {_SOURCE_LABELS.get(src, src)}"
        result = source.fetch(job, url, staging, config.AUDIO_QUALITY)
        if clf.playlist_url:
            result.info["playlist_url"] = clf.playlist_url
        job.info = _info_subset(result.info)
        if result.tracks:
            # Spotify: metadata comes from the Song objects, not from re-reading
            # tags. A single track uses the ordinary single-save flow; multiple
            # tracks stay in staging until save_tracks moves them.
            job.track_paths = result.mp3_paths
            if len(result.tracks) == 1:
                job.metadata = result.tracks[0]
                job.mp3_path = result.mp3_paths[0]
                job.tracks = None
            else:
                job.tracks = result.tracks
                job.mp3_path = result.mp3_paths[0]
        else:
            job.stage = "Reading metadata"
            mp3 = result.mp3_paths[0]
            job.metadata = metadata.read_tags(mp3, result.info)
            job.mp3_path = mp3
        job.staging_dir = str(staging)
        job.chapters = chapters.normalize_chapters(result.chapters, result.info.get("duration"))
        if job.cancel_event.is_set():
            raise jobs.JobCancelled()
        job.progress = 1.0
        job.stage = "Ready"
        job.status = "done"
    except jobs.JobCancelled:
        # The user aborted (or asked to abort) a fetch that was still starting
        # up. Leave the status/error text to the cancel endpoint when it already
        # reported the cancel, and clean the staging dir here too so the partial
        # download goes away as soon as this thread lets go of it.
        if job.status != "cancelled":
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = "Cancelled by you."
            job.progress = 0.0
        job.clear_result()
        job.clean_staging()
    except Exception as exc:
        if job.status == "cancelled":
            # The cancel endpoint got there first; keep its status and message.
            job.clean_staging()
            return
        job.status = "error"
        job.stage = "Failed"
        job.error = str(exc)
        job.clean_staging()


def _run_resolve_playlist(job_id: str, url: str, clf: source.UrlClassification) -> None:
    job = store.get(job_id)
    if job is None:
        return
    job.status = "resolving"
    staging = config.STAGING_PATH / job_id
    try:
        if job.cancel_event.is_set():
            raise jobs.JobCancelled()
        if clf.source == "youtube":
            collection_title, tracks = youtube.resolve_playlist(job, url, staging)
            collection_type = "playlist"
        elif clf.source == "spotify":
            from app import spotify

            collection_title, collection_type, tracks = spotify.resolve_collection(job, url)
        else:
            raise ValueError(f"Unsupported source: {clf.source}")

        if job.cancel_event.is_set():
            raise jobs.JobCancelled()

        job.collection_title = collection_title
        job.collection_type = collection_type
        job.playlist_tracks = tracks
        job.staging_dir = str(staging)
        job.info = {
            "title": collection_title,
            "source": clf.source,
            "type": collection_type,
            "count": len(tracks),
        }
        job.progress = 1.0
        job.stage = "Preview ready"
        job.status = "preview"
    except jobs.JobCancelled:
        if job.status != "cancelled":
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = "Cancelled by you."
            job.progress = 0.0
        job.clear_result()
        job.clean_staging()
    except Exception as exc:
        if job.status == "cancelled":
            job.clean_staging()
            return
        job.status = "error"
        job.stage = "Failed"
        job.error = str(exc)
        job.clean_staging()


def _run_playlist_download(job_id: str, track_indices: list[int]) -> None:
    job = store.get(job_id)
    if job is None:
        return
    staging = Path(job.staging_dir or (config.STAGING_PATH / job_id))
    job.staging_dir = str(staging)
    try:
        if job.cancel_event.is_set():
            raise jobs.JobCancelled()
        if job.source == "youtube":
            def download_fn(j, tr, track_dir):
                return youtube.download_track(j, tr, track_dir, config.AUDIO_QUALITY)
        elif job.source == "spotify":
            from app import spotify

            def download_fn(j, tr, track_dir):
                return spotify.download_track(j, tr, track_dir, config.AUDIO_QUALITY)
        else:
            raise ValueError(f"Unsupported source: {job.source}")

        pacing.run_paced_downloads(job, track_indices, download_fn, staging)
    except jobs.JobCancelled:
        if job.status != "cancelled":
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = "Cancelled by you."
            job.progress = 0.0
        job.clear_result()
        job.clean_staging()
    except Exception as exc:
        if job.status == "cancelled":
            job.clean_staging()
            return
        job.status = "error"
        job.stage = "Failed"
        job.error = str(exc)
        job.clean_staging()


@app.get("/")
def index() -> HTMLResponse:
    return HTMLResponse(_INDEX_HTML, headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    root = config.MUSIC_LIBRARY_PATH
    return {
        "status": "ok",
        "library_path": str(root),
        "library_exists": root.exists(),
    }


@app.post("/api/fetch")
def fetch(req: FetchRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Enter a YouTube or Spotify URL.")
    job = store.create(url)
    try:
        clf = source.classify(url)
    except ValueError:
        clf = None
    if clf is not None and clf.is_collection:
        job.is_playlist = True
        job.source = clf.source
        job.collection_type = clf.kind
        job.status = "resolving"
        job.stage = f"Loading {_SOURCE_LABELS.get(clf.source, clf.source)} {clf.kind}"
        threading.Thread(target=_run_resolve_playlist, args=(job.id, url, clf), daemon=True).start()
        return {"job_id": job.id, "is_playlist": True}
    threading.Thread(target=_run_fetch, args=(job.id, url), daemon=True).start()
    return {"job_id": job.id, "is_playlist": False}


def _cleanup_after_cancel(job) -> None:
    """Delete a cancelled job's staging dir, retrying once the worker stops.

    The worker holds its downloaded files open until its download call unwinds,
    and Docker Desktop for macOS lets such a file survive a delete (it reappears
    when the handle closes). So try immediately, then once more a moment later.
    """
    job.clean_staging()
    if not os.path.isdir(job.staging_dir_path()):
        return

    def retry() -> None:
        for _ in range(40):  # about 4 s
            time.sleep(0.1)
            job.clean_staging()
            if not os.path.isdir(job.staging_dir_path()):
                return

    threading.Thread(target=retry, daemon=True).start()


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, req: CancelRequest | None = None):
    """Abort an in-flight fetch and clean up after it.

    ``job.cancel()`` stops the running downloader: its hooks raise as soon as
    they see the cancel, and the downloader-side abort handle (see
    ``app.abort``) interrupts the read loop so no subprocess is left working.
    The job is marked cancelled and its result cleared right away, so the user
    gets a clean slate and nothing from the aborted fetch can be saved. The
    staging directory is then removed (repeatedly if needed, because the worker
    thread may still hold the files open for a moment).
    """
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")

    note = (req.reason if req else "") or "Cancelled by you."
    job.cancel()
    job.status = "cancelled"
    job.stage = "Cancelled"
    job.error = note
    job.progress = 0.0
    # Drop the result: a cancelled fetch must not be previewable or savable,
    # even if the worker thread finishes its download before it notices.
    job.clear_result()
    _cleanup_after_cancel(job)
    return {"status": "cancelled", "message": note}


@app.get("/api/jobs/active")
def get_active_job():
    job = store.latest_active()
    return {"job": job.public_dict() if job else None}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job.public_dict()


@app.post("/api/jobs/{job_id}/start")
def start_playlist(job_id: str, req: StartPlaylistRequest | None = None):
    job = store.get(job_id)
    if job is None or not job.is_playlist or job.playlist_tracks is None:
        raise HTTPException(status_code=404, detail="Playlist job not found.")
    if job.status == "cancelled":
        raise HTTPException(status_code=400, detail="This playlist was cancelled.")
    if job.status == "downloading":
        raise HTTPException(status_code=400, detail="This playlist is already downloading.")
    if job.status not in ("preview", "paused", "done"):
        raise HTTPException(status_code=400, detail="This playlist is not ready to download.")

    if req is not None and req.track_indices is not None:
        wanted = set(req.track_indices)
        for track in job.playlist_tracks:
            track.selected = track.available and (track.index in wanted)
            if not track.selected and track.status == "pending":
                track.status = "skipped"
            elif track.selected and track.status == "skipped":
                track.status = "pending"

    indices = [
        t.index
        for t in job.playlist_tracks
        if t.selected and t.available and t.status not in ("done", "saved")
    ]
    if not indices:
        raise HTTPException(status_code=400, detail="Select at least one available track to download.")

    job.clear_pause()
    job.consecutive_rate_limits = 0
    job.error = None
    job.progress = 0.0
    job.status = "downloading"
    job.stage = f"Starting download ({len(indices)} tracks)"
    threading.Thread(target=_run_playlist_download, args=(job.id, indices), daemon=True).start()
    return job.public_dict()


@app.post("/api/jobs/{job_id}/pause")
def pause_playlist(job_id: str):
    job = store.get(job_id)
    if job is None or not job.is_playlist:
        raise HTTPException(status_code=404, detail="Playlist job not found.")
    if job.status == "paused":
        return {"status": "paused", "job": job.public_dict()}
    if job.status != "downloading":
        raise HTTPException(status_code=400, detail="This playlist is not currently downloading.")
    job.request_pause("Paused by you.")
    return {"status": "pausing", "job": job.public_dict()}


@app.post("/api/jobs/{job_id}/resume")
def resume_playlist(job_id: str, req: ResumePlaylistRequest | None = None):
    job = store.get(job_id)
    if job is None or not job.is_playlist or job.playlist_tracks is None:
        raise HTTPException(status_code=404, detail="Playlist job not found.")
    if job.status == "downloading":
        raise HTTPException(status_code=400, detail="This playlist is already downloading.")
    if job.status not in ("paused", "done"):
        raise HTTPException(status_code=400, detail="This playlist cannot be resumed right now.")

    retry_failed = bool(req.retry_failed) if req is not None else False
    if req is not None and req.track_indices is not None:
        wanted = set(req.track_indices)
        indices = [
            t.index
            for t in job.playlist_tracks
            if t.index in wanted and t.available and t.status not in ("done", "saved")
        ]
    else:
        allowed_statuses = ("pending", "backoff", "failed") if retry_failed else ("pending", "backoff")
        indices = [
            t.index
            for t in job.playlist_tracks
            if t.selected and t.available and t.status in allowed_statuses
        ]

    if not indices:
        raise HTTPException(status_code=400, detail="No remaining tracks to download.")

    job.clear_pause()
    job.consecutive_rate_limits = 0
    job.error = None
    job.status = "downloading"
    job.stage = f"Resuming ({len(indices)} remaining)"
    threading.Thread(target=_run_playlist_download, args=(job.id, indices), daemon=True).start()
    return job.public_dict()


@app.get("/api/jobs/{job_id}/tracks/{index}/cover")
def get_track_cover(job_id: str, index: int):
    job = store.get(job_id)
    if job is None or not job.is_playlist or not job.playlist_tracks:
        raise HTTPException(status_code=404, detail="Cover art not available.")
    track = next((t for t in job.playlist_tracks if t.index == index), None)
    if track is None or not track.mp3_path or not os.path.exists(track.mp3_path):
        raise HTTPException(status_code=404, detail="Cover art not available.")
    cover = metadata.read_cover(track.mp3_path)
    if cover is None:
        raise HTTPException(status_code=404, detail="Cover art not available.")
    mime, data = cover
    return Response(content=data, media_type=mime)


@app.get("/api/jobs/{job_id}/cover")
def get_cover(job_id: str):
    job = store.get(job_id)
    if job is None or not job.mp3_path or not os.path.exists(job.mp3_path):
        raise HTTPException(status_code=404, detail="Cover art not available.")
    cover = metadata.read_cover(job.mp3_path)
    if cover is None:
        raise HTTPException(status_code=404, detail="Cover art not available.")
    mime, data = cover
    return Response(content=data, media_type=mime)


@app.get("/api/library")
def get_library():
    return {
        "root": str(config.MUSIC_LIBRARY_PATH),
        "artists": library.list_artists(config.MUSIC_LIBRARY_PATH),
    }


@app.get("/api/library/albums")
def get_library_albums(artist: str = Query("")):
    return {"albums": library.list_albums(config.MUSIC_LIBRARY_PATH, artist)}


@app.post("/api/jobs/{job_id}/preview")
def preview(job_id: str, req: SaveRequest):
    job = store.get(job_id)
    if job is None or job.status not in ("done", "paused", "preview"):
        raise HTTPException(status_code=400, detail="This download is not ready to preview.")
    root = config.MUSIC_LIBRARY_PATH.resolve()
    dest = library.build_path(root, req.model_dump())
    return {"path": str(dest.relative_to(root)), "absolute": str(dest)}


@app.post("/api/jobs/{job_id}/split")
def split(job_id: str):
    job = store.get(job_id)
    if job is None or job.status != "done":
        raise HTTPException(status_code=400, detail="This download is not ready to split.")
    if not job.chapters or len(job.chapters) < 2:
        raise HTTPException(status_code=400, detail="This video does not have chapters to split.")
    if not job.mp3_path or not os.path.exists(job.mp3_path):
        raise HTTPException(status_code=400, detail="The MP3 file is missing. Fetch the video again.")
    if not job.split_paths:
        split_dir = Path(job.staging_dir) / "split"
        try:
            job.split_paths = chapters.split_mp3_by_chapters(
                job.mp3_path, job.chapters, split_dir, job
            )
        except jobs.JobCancelled:
            raise HTTPException(status_code=400, detail="The split was cancelled.") from None
    tracks = metadata.chapter_tracks(job.chapters, job.info, job.metadata)
    return {"tracks": tracks}


def _save_paths(job, root, src_paths, track_models, cover, missing_message):
    """Apply metadata and move each track into the library.

    Shared by the chapter-split and Spotify multi-track save flows. The caller
    validates path counts up front; files move one at a time, so a mid-way
    failure can still leave earlier tracks saved.
    """
    saved = []
    for i, (src_path, track) in enumerate(zip(src_paths, track_models)):
        job.stage = f"Saving track {i + 1} of {len(src_paths)}"
        src = Path(src_path)
        if not src.exists():
            raise RuntimeError(f"Track {i + 1} is missing. {missing_message}")
        meta = track.model_dump()
        metadata.apply_metadata(str(src), meta, cover=cover)
        dest = library.place_file(src, root, meta)
        relative = str(dest.relative_to(root))
        saved.append({
            "path": str(dest),
            "relative": relative,
            "folder": relative.rsplit("/", 1)[0] if "/" in relative else "",
            "title": meta.get("title") or "",
            "artist": meta.get("artist") or "",
        })
    return saved


@app.post("/api/jobs/{job_id}/save_many")
def save_many(job_id: str, req: SaveManyRequest):
    job = store.get(job_id)
    if job is None or job.status == "cancelled":
        raise HTTPException(status_code=400, detail="This download was cancelled.")
    if job.status not in ("done", "save_error"):
        raise HTTPException(status_code=400, detail="There is nothing ready to save. Fetch it first.")
    if not req.tracks:
        raise HTTPException(status_code=400, detail="No tracks to save.")
    if not job.split_paths or len(job.split_paths) != len(req.tracks):
        raise HTTPException(status_code=400, detail="Split the video into chapters first.")
    root = config.MUSIC_LIBRARY_PATH.resolve()
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)
    cover = metadata.read_cover(job.mp3_path) if job.mp3_path else None
    job.status = "saving"
    job.stage = "Saving tracks"
    try:
        saved = _save_paths(
            job, root, job.split_paths, req.tracks, cover, "Split the video again."
        )
        job.status = "saved"
        job.stage = "Saved"
        if job.staging_dir and os.path.isdir(job.staging_dir):
            shutil.rmtree(job.staging_dir, ignore_errors=True)
        return {"status": "saved", "tracks": saved}
    except Exception as exc:
        job.status = "save_error"
        job.stage = "Save failed"
        job.error = str(exc)
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/jobs/{job_id}/save_tracks")
def save_tracks(job_id: str, req: SaveTracksRequest):
    job = store.get(job_id)
    if job is None or job.status == "cancelled":
        raise HTTPException(status_code=400, detail="This download was cancelled.")
    if job.status not in ("done", "paused", "save_error"):
        raise HTTPException(status_code=400, detail="There is nothing ready to save. Fetch it first.")
    if not req.tracks:
        raise HTTPException(status_code=400, detail="No tracks to save.")

    root = config.MUSIC_LIBRARY_PATH.resolve()
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)

    if job.is_playlist and job.playlist_tracks is not None:
        by_index = {t.index: t for t in job.playlist_tracks}
        seen_indices: set[int] = set()
        target_tracks = []
        src_paths = []
        for pos, item in enumerate(req.tracks):
            if item.index is None:
                raise HTTPException(status_code=400, detail=f"Track {pos + 1} is missing its playlist index.")
            if item.index in seen_indices:
                raise HTTPException(status_code=400, detail=f"Duplicate track index {item.index}.")
            seen_indices.add(item.index)
            track = by_index.get(item.index)
            if track is None:
                raise HTTPException(status_code=400, detail=f"Track index {item.index} not found.")
            if track.status != "done" or not track.mp3_path or not os.path.exists(track.mp3_path):
                raise HTTPException(
                    status_code=400,
                    detail=f"Track '{track.title or item.index}' is not downloaded and ready to save.",
                )
            target_tracks.append(track)
            src_paths.append(track.mp3_path)

        prev_status = job.status
        job.status = "saving"
        job.stage = "Saving tracks"
        try:
            saved = _save_paths(job, root, src_paths, req.tracks, None, "Download the track again.")
            for track, saved_item in zip(target_tracks, saved):
                old_mp3 = track.mp3_path
                track.status = "saved"
                track.in_library = True
                track.library_match = saved_item["relative"]
                track.mp3_path = None
                if old_mp3:
                    track_dir = Path(old_mp3).parent
                    if track_dir.name.startswith("track_") and track_dir.is_dir():
                        shutil.rmtree(track_dir, ignore_errors=True)

            remaining_mp3 = next(
                (t.mp3_path for t in job.playlist_tracks if t.status == "done" and t.mp3_path),
                None,
            )
            job.mp3_path = remaining_mp3

            has_unsaved_done = any(t.status == "done" for t in job.playlist_tracks)
            has_pending = any(
                t.selected and t.available and t.status in ("pending", "backoff")
                for t in job.playlist_tracks
            )
            if prev_status == "paused" and (has_pending or has_unsaved_done):
                job.status = "paused"
                job.stage = "Paused"
            elif has_unsaved_done:
                job.status = "done"
                job.stage = "Ready"
            elif has_pending:
                job.status = "paused"
                job.stage = "Paused"
            else:
                job.status = "saved"
                job.stage = "Saved"
                if job.staging_dir and os.path.isdir(job.staging_dir):
                    shutil.rmtree(job.staging_dir, ignore_errors=True)
            return {"status": "saved", "tracks": saved, "job": job.public_dict()}
        except Exception as exc:
            job.status = "save_error"
            job.stage = "Save failed"
            job.error = str(exc)
            raise HTTPException(status_code=400, detail=str(exc))

    if not job.track_paths or len(job.track_paths) != len(req.tracks):
        raise HTTPException(status_code=400, detail="This download does not have that many tracks. Fetch it again.")
    job.status = "saving"
    job.stage = "Saving tracks"
    try:
        # cover=None: each Spotify MP3 already carries its own embedded art, so
        # we must not overwrite per-track covers with the first track's cover.
        saved = _save_paths(job, root, job.track_paths, req.tracks, None, "Fetch it again.")
        job.status = "saved"
        job.stage = "Saved"
        if job.staging_dir and os.path.isdir(job.staging_dir):
            shutil.rmtree(job.staging_dir, ignore_errors=True)
        return {"status": "saved", "tracks": saved}
    except Exception as exc:
        job.status = "save_error"
        job.stage = "Save failed"
        job.error = str(exc)
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/batch/save")
def batch_save(req: BatchSaveRequest):
    if not req.tracks:
        raise HTTPException(status_code=400, detail="No songs to save.")
    root = config.MUSIC_LIBRARY_PATH.resolve()
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)

    # Validate every queued job up front so a bad one does not leave a
    # half-saved batch behind.
    jobs = []
    for i, track in enumerate(req.tracks):
        job = store.get(track.job_id)
        if job is None or job.status == "cancelled":
            raise HTTPException(status_code=400, detail=f"Song {i + 1} was cancelled. Fetch it again.")
        if job.status not in ("done", "save_error"):
            raise HTTPException(status_code=400, detail=f"Song {i + 1} is not ready to save. Fetch it again.")
        if not job.mp3_path or not os.path.exists(job.mp3_path):
            raise HTTPException(status_code=400, detail=f"Song {i + 1} is missing its audio file. Fetch it again.")
        jobs.append(job)

    saved = []
    for i, (track, job) in enumerate(zip(req.tracks, jobs)):
        # One song per job, saved on its own. Each track keeps its own
        # artist/album metadata, so a batch of unrelated songs is expected.
        meta = track.model_dump(exclude={"job_id"})
        label = meta.get("title") or f"song {i + 1}"
        try:
            metadata.apply_metadata(job.mp3_path, meta)
            dest = library.place_file(Path(job.mp3_path), root, meta)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Save stopped at song {i + 1} of {len(req.tracks)} ({label}): {exc} "
                    f"The {len(saved)} song(s) saved before it are already in the library."
                ),
            ) from exc
        relative = str(dest.relative_to(root))
        saved.append({
            "path": str(dest),
            "relative": relative,
            "folder": relative.rsplit("/", 1)[0] if "/" in relative else "",
            "title": meta.get("title") or "",
            "artist": meta.get("artist") or "",
        })
        job.status = "saved"
        job.stage = "Saved"
        if job.staging_dir and os.path.isdir(job.staging_dir):
            shutil.rmtree(job.staging_dir, ignore_errors=True)
    return {"status": "saved", "tracks": saved}


@app.post("/api/jobs/{job_id}/save")
def save(job_id: str, req: SaveRequest):
    job = store.get(job_id)
    if job is None or job.status not in ("done", "save_error"):
        raise HTTPException(status_code=400, detail="There is nothing ready to save. Fetch a video first.")
    if not job.mp3_path or not os.path.exists(job.mp3_path):
        raise HTTPException(status_code=400, detail="The MP3 file is missing. Fetch the video again.")
    job.status = "saving"
    job.stage = "Applying metadata"
    try:
        metadata.apply_metadata(job.mp3_path, req.model_dump())
        root = config.MUSIC_LIBRARY_PATH.resolve()
        if not root.exists():
            root.mkdir(parents=True, exist_ok=True)
        dest = library.place_file(Path(job.mp3_path), root, req.model_dump())
        job.result_path = str(dest)
        job.status = "saved"
        job.stage = "Saved"
        if job.staging_dir and os.path.isdir(job.staging_dir):
            shutil.rmtree(job.staging_dir, ignore_errors=True)
        return {"status": "saved", "path": str(dest), "relative": str(dest.relative_to(root))}
    except Exception as exc:
        job.status = "save_error"
        job.stage = "Save failed"
        job.error = str(exc)
        raise HTTPException(status_code=400, detail=str(exc))


app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")

# Playlist & Album Support Design

This document captures the agreed architecture and requirements for two-step, rate-limit-safe playlist and album downloading in **yarr**.

## 1. Scope & URL Routing

- **Unified multi-track flow**:
  - YouTube playlists (`youtube.com/playlist?list=...`, `music.youtube.com/playlist?list=...`)
  - Spotify playlists (`open.spotify.com/playlist/...`)
  - Spotify albums (`open.spotify.com/album/...`)
- **Hybrid YouTube links (`watch?v=...&list=...`)**:
  - Fetch as a single video by default (`noplaylist: True`).
  - When `list` is a real playlist (ignoring auto-generated Mix/Radio IDs starting with `RD`, except editorial `RDCLAK...` lists), expose `playlist_url` on the job info so the UI displays a banner offering **"Load full playlist instead"**.
- **Single items**:
  - Single YouTube videos and single Spotify tracks retain their fast one-step fetch -> preview -> save flow.

## 2. Two-Step Preview & Duplicate Detection

- **Step 1 — Metadata-only preview**:
  - Resolve track list metadata without downloading audio:
    - YouTube: yt-dlp with `extract_flat="in_playlist"` (respecting `YTDLP_COOKIEFILE` and `YTDLP_PLAYER_CLIENTS`), flagging unavailable/private entries and guessing artist/title.
    - Spotify: spotDL `parse_query` with `playlist_numbering=False` and `playlist_retain_track_cover=True`, caching the resolved `Song` objects on the job for Step 2.
  - Scan `/music` (`MUSIC_LIBRARY_PATH`) once into a normalized in-memory index to detect likely duplicates.
  - Flag matches with an **"In library"** badge and leave them unchecked by default (still re-checkable by the user).
  - Provide quick selection controls (**Select all**, **Select missing**, **Select none**) and a soft UI warning when more than 50 tracks are selected.
- **Step 2 — Paced download**:
  - Only checked tracks are downloaded when the user clicks **"Download N selected"**.

## 3. Rate-Limit-Safe Pacing, Backoff, & Circuit Breaker

- **Process-wide serialization**:
  - Enforce 1 audio download at a time across both YouTube and Spotify (replacing spotDL's `threads: 2` concurrent batch download) via a server-side lock so multiple tabs cannot defeat pacing.
- **Inter-track pacing & breathers** (all interruptible on pause/cancel with live countdown updates):
  - `PLAYLIST_MIN_DELAY=4.0` / `PLAYLIST_MAX_DELAY=10.0`: randomized jitter between tracks.
  - `PLAYLIST_COOLDOWN_EVERY=10`: every *N* tracks, take a longer breather (`PLAYLIST_COOLDOWN_MIN=20.0` to `PLAYLIST_COOLDOWN_MAX=35.0`).
- **Rate-limit / bot-check backoff**:
  - Detect rate-limit and bot-check signals (`429`, `403 Forbidden`, `"confirm you're not a bot"`, `Retry-After`).
  - Retry with exponential backoff (`PLAYLIST_BACKOFF_BASE=30.0`, e.g., `30s -> 90s`, honoring `Retry-After` if present) up to `PLAYLIST_MAX_RETRIES=2`.
- **Circuit breaker**:
  - After `PLAYLIST_CIRCUIT_BREAKER=2` consecutive rate-limit failures (or exhausted retries), transition the job to `paused` instead of hammering upstream.
  - Preserve all completed tracks for review/save and expose **"Resume remaining"**.
- **Per-track non-rate-limit errors**:
  - Ordinary single-track failures (deleted/private video, no spotDL match) mark that track `failed`, reset the consecutive rate-limit counter, and continue with the remaining tracks.

## 4. Stage-First Review & Plex Library Organization

- **Stage-first & partial saves**:
  - Each track downloads into an isolated per-track staging subdirectory (`staging/<job_id>/track_NNNN/`).
  - Tracks stay in staging until reviewed and saved; completed tracks remain savable even if the user pauses/stops early or some tracks fail.
- **Default layout vs. Compilation mode**:
  - Default metadata keeps each track's own Artist and Album (and Spotify tracks preserve their original album track numbers).
  - A reversible **"Treat as compilation"** toggle sets `Album = <Playlist Name>`, `Album Artist = Various Artists`, and sequential track numbers `1..N` (restorable to original metadata).
  - `app/library.py` (`build_path`) prefers `album_artist` when set (falling back to `artist`) for the top-level artist directory so compilation tracks land together in `Various Artists/<Playlist Name>/`.
- **Review UX**:
  - Clickable track list with per-track status pills, per-track cover art preview (`GET /api/jobs/{id}/tracks/{index}/cover`), exclude toggles, and the existing `sharedFieldMap` apply-to-all checkboxes.

## 5. State Machine, API, & Tab Resilience

- **In-memory `JobStore` with tab reconnect**:
  - `JobStore` stays in-memory (no disk DB; resets on container restart).
  - `GET /api/jobs/active` returns the latest active job (`resolving`, `preview`, `downloading`, `paused`, or `done`) so refreshing or reopening the browser tab reattaches seamlessly.
- **Lifecycle states**:
  - `resolving` → `preview` → `downloading` ⇄ `paused` → `done` → `saving` → `saved` (plus `cancelled`, `error`, `save_error`).
- **Endpoints**:
  - `POST /api/fetch` (extended for two-step playlist/album resolution)
  - `GET /api/jobs/active`
  - `POST /api/jobs/{id}/start`
  - `POST /api/jobs/{id}/pause`
  - `POST /api/jobs/{id}/resume`
  - `GET /api/jobs/{id}/tracks/{index}/cover`
  - `POST /api/jobs/{id}/save_tracks` (extended for partial/indexed track saves)

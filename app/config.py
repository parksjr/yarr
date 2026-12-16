import os
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


MUSIC_LIBRARY_PATH = Path(os.environ.get("MUSIC_LIBRARY_PATH", "/music"))
STAGING_PATH = Path(os.environ.get("STAGING_PATH", "/data/staging"))
AUDIO_QUALITY = os.environ.get("AUDIO_QUALITY", "192")
PORT = int(os.environ.get("PORT", "7734"))
HOST = os.environ.get("HOST", "0.0.0.0")

# Optional Netscape cookies.txt (mounted into the container) for age-restricted
# or login-required videos, and to reduce YouTube 403 rate limiting.
YTDLP_COOKIEFILE = os.environ.get("YTDLP_COOKIEFILE", "/cookies.txt")
# Optional comma-separated yt-dlp YouTube player clients, e.g. "android,tv".
YTDLP_PLAYER_CLIENTS = os.environ.get("YTDLP_PLAYER_CLIENTS", "")

# Optional Spotify API credentials. When unset, spotDL uses its bundled public
# client id/secret, which resolves public links with zero configuration. Set
# both to use your own app credentials (needed for some private links).
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")

# Rate-limit-safe playlist/album pacing defaults.
PLAYLIST_MIN_DELAY = _env_float("PLAYLIST_MIN_DELAY", 4.0)
PLAYLIST_MAX_DELAY = _env_float("PLAYLIST_MAX_DELAY", 10.0)
PLAYLIST_COOLDOWN_EVERY = _env_int("PLAYLIST_COOLDOWN_EVERY", 10)
PLAYLIST_COOLDOWN_MIN = _env_float("PLAYLIST_COOLDOWN_MIN", 20.0)
PLAYLIST_COOLDOWN_MAX = _env_float("PLAYLIST_COOLDOWN_MAX", 35.0)
PLAYLIST_BACKOFF_BASE = _env_float("PLAYLIST_BACKOFF_BASE", 30.0)
PLAYLIST_MAX_RETRIES = _env_int("PLAYLIST_MAX_RETRIES", 2)
PLAYLIST_CIRCUIT_BREAKER = _env_int("PLAYLIST_CIRCUIT_BREAKER", 2)

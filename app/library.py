import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

ILLEGAL_CHARS = set('<>:"/\\|?*') | {chr(c) for c in range(32)}
AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".wma"}

_NOISE_TAG_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:"
    r"official\s+(?:music\s+|lyric\s+|hd\s+|4k\s+)?(?:video|audio|visualizer|mv)"
    r"|lyric(?:s|\s+video)?"
    r"|audio(?:\s+only)?"
    r"|visualizer"
    r"|hd|hq|4k|mv"
    r"|explicit|clean"
    r"|radio\s+edit|single\s+version|album\s+version"
    r"|remaster(?:ed)?(?:\s+\d{4})?|\d{4}\s+remaster(?:ed)?"
    r")"
    r"[\)\]]",
    re.IGNORECASE,
)
_LEADING_TRACK_RE = re.compile(r"^\s*\d{1,3}\s*[-._)]\s*")
_DUP_COUNTER_RE = re.compile(r"\s*\(\d+\)\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*topic\s*$", re.IGNORECASE)
_FEAT_SPLIT_RE = re.compile(r"\b(?:feat|ft|featuring)\b|[,&;]")
_TITLE_SPLIT_SEPS = (" - ", " – ", " — ")


def sanitize(name) -> str:
    name = str(name or "")
    if not name.strip(" ."):
        return ""
    name = "".join(" " if ch in ILLEGAL_CHARS else ch for ch in name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:150].rstrip(" .")


def safe_join(root: Path, *parts: str) -> Path:
    root = root.resolve()
    path = root
    for part in parts:
        path = path / sanitize(part)
    path = path.resolve()
    if path != root and not str(path).startswith(str(root) + os.sep):
        raise ValueError("Destination escapes the music library.")
    return path


def list_dirs(path: Path):
    if not path.exists() or not path.is_dir():
        return []
    return sorted(p.name for p in path.iterdir() if p.is_dir() and not p.name.startswith("."))


def list_artists(root: Path):
    return list_dirs(root)


def list_albums(root: Path, artist: str):
    if not artist:
        return []
    try:
        return list_dirs(safe_join(root, artist))
    except ValueError:
        return []


def build_path(root: Path, meta: dict) -> Path:
    folder_artist = (
        sanitize(meta.get("album_artist"))
        or sanitize(meta.get("artist"))
        or "Unknown Artist"
    )
    album = sanitize(meta.get("album"))
    title = sanitize(meta.get("title")) or "Unknown Title"
    track = meta.get("track")
    try:
        track_int = int(track) if track not in (None, "", 0) else None
    except (TypeError, ValueError):
        track_int = None
    filename = f"{track_int:02d} - {title}.mp3" if track_int else f"{title}.mp3"
    if album:
        return safe_join(root, folder_artist, album) / filename
    return safe_join(root, folder_artist) / filename


def _strip_noise(text: str) -> str:
    prev = None
    out = text or ""
    while prev != out:
        prev = out
        out = _NOISE_TAG_RE.sub("", out)
    return out


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    ascii_ish = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = ascii_ish.lower()
    cleaned = _NON_ALNUM_RE.sub(" ", lowered)
    return " ".join(cleaned.split())


def _normalize_artist(artist: str) -> str:
    stripped = _TOPIC_SUFFIX_RE.sub("", str(artist or "").strip())
    return _normalize_text(stripped)


def _primary_artist(norm_artist: str) -> str:
    if not norm_artist:
        return ""
    part = _FEAT_SPLIT_RE.split(norm_artist, maxsplit=1)[0]
    return " ".join(part.split())


def _normalize_title(title: str) -> str:
    text = str(title or "").strip()
    text = _LEADING_TRACK_RE.sub("", text)
    text = _DUP_COUNTER_RE.sub("", text)
    text = _strip_noise(text)
    return _normalize_text(text)


@dataclass
class LibraryIndex:
    """In-memory index of existing audio files in the music library."""

    by_artist_title: dict[tuple[str, str], str] = field(default_factory=dict)
    by_title: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    def add(self, artist_norm: str, title_norm: str, relative_path: str) -> None:
        if not title_norm:
            return
        self.by_artist_title.setdefault((artist_norm, title_norm), relative_path)
        self.by_title.setdefault(title_norm, []).append((artist_norm, relative_path))

    def _match_pair(self, artist: str, title: str) -> Optional[str]:
        na = _normalize_artist(artist)
        nt = _normalize_title(title)
        if not nt:
            return None
        exact = self.by_artist_title.get((na, nt))
        if exact:
            return exact
        pa = _primary_artist(na)
        if pa and pa != na:
            primary_hit = self.by_artist_title.get((pa, nt))
            if primary_hit:
                return primary_hit
        candidates = self.by_title.get(nt, [])
        if na:
            for lib_a, rel in candidates:
                if not lib_a:
                    continue
                if (len(lib_a) >= 3 and lib_a in na) or (len(na) >= 3 and na in lib_a):
                    return rel
                lib_pa = _primary_artist(lib_a)
                if lib_pa and pa and ((len(lib_pa) >= 3 and lib_pa in pa) or (len(pa) >= 3 and pa in lib_pa)):
                    return rel
        if len(nt) >= 4:
            for lib_a, rel in candidates:
                if lib_a == "various artists":
                    return rel
        return None

    def find_match(self, artist: str, title: str) -> Optional[str]:
        hit = self._match_pair(artist, title)
        if hit:
            return hit
        raw_title = str(title or "")
        for sep in _TITLE_SPLIT_SEPS:
            if sep in raw_title:
                left, right = raw_title.split(sep, 1)
                left, right = left.strip(), right.strip()
                if left and right:
                    hit = self._match_pair(left, right)
                    if hit:
                        return hit
                break
        return None


def scan_library(root: Path) -> LibraryIndex:
    """Scan ``root`` in a single pass and build a normalized duplicate index."""
    index = LibraryIndex()
    if not root or not root.exists() or not root.is_dir():
        return index
    root_resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = Path(dirpath, fname)
            if fpath.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            rel = fpath.relative_to(root_resolved).as_posix()
            parts = Path(rel).parts
            folder_artist = _normalize_artist(parts[0]) if len(parts) >= 2 else ""
            stem = fpath.stem
            title_norm = _normalize_title(stem)
            index.add(folder_artist, title_norm, rel)
            cleaned_stem = _LEADING_TRACK_RE.sub("", stem).strip()
            for sep in _TITLE_SPLIT_SEPS:
                if sep in cleaned_stem:
                    left, right = cleaned_stem.split(sep, 1)
                    left_norm = _normalize_artist(left)
                    right_norm = _normalize_title(right)
                    if left_norm and right_norm:
                        index.add(left_norm, right_norm, rel)
                    break
    return index


def place_file(mp3_path: Path, root: Path, meta: dict) -> Path:
    dest = build_path(root, meta)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        counter = 2
        while dest.exists():
            dest = dest.with_name(f"{stem} ({counter}){suffix}")
            counter += 1
    shutil.move(str(mp3_path), str(dest))
    return dest

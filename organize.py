#!/usr/bin/env python3
"""Build a DLNA-friendly symlink tree from Stremio torrent cache."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

CACHE_ROOT = Path(os.environ.get("STREMIO_CACHE_ROOT", "/cache/stremio-cache"))
OUTPUT_ROOT = Path(os.environ.get("DLNA_MEDIA_ROOT", "/media"))
STATE_DIR = Path(os.environ.get("DLNA_STATE_DIR", "/state"))
MIN_BYTES = int(os.environ.get("MIN_FILE_BYTES", str(5 * 1024 * 1024)))
FETCH_ART = os.environ.get("FETCH_ART", "1") not in {"0", "false", "no", "NO"}
CINEMETA_BASE = os.environ.get("CINEMETA_BASE", "https://v3-cinemeta.strem.io")
ART_CACHE_DIR = STATE_DIR / "art-cache"

VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".m4v",
    ".webm",
    ".ts",
    ".mpg",
    ".mpeg",
    ".mov",
}

SKIP_NAME_PARTS = (
    ".nfo",
    ".txt",
    ".jpg",
    ".jpeg",
    ".png",
    "sample",
    "rarbg.com",
    "torrent downloaded",
    "new upcoming releases",
)

SERIES_PATTERNS = (
    re.compile(
        r"^(?P<show>.+?)[\.\s_-]+[Ss](?P<season>\d{1,2})[EeXx](?P<episode>\d{1,2})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?P<show>.+?)[\.\s_-]+(?P<season>\d{1,2})x(?P<episode>\d{1,2})\b",
        re.IGNORECASE,
    ),
)

INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class MediaLink:
    source: Path
    dest: Path
    kind: str
    title: str
    filename: str
    expected_bytes: int


def bdecode(raw: bytes, index: int = 0):
    if index >= len(raw):
        raise ValueError("unexpected end of bencode data")

    char = raw[index : index + 1]
    if char == b"i":
        end = raw.index(b"e", index + 1)
        return int(raw[index + 1 : end]), end + 1
    if char == b"l":
        items = []
        index += 1
        while raw[index : index + 1] != b"e":
            item, index = bdecode(raw, index)
            items.append(item)
        return items, index + 1
    if char == b"d":
        mapping = {}
        index += 1
        while raw[index : index + 1] != b"e":
            key, index = bdecode(raw, index)
            value, index = bdecode(raw, index)
            mapping[key] = value
        return mapping, index + 1
    if char.isdigit():
        colon = raw.index(b":", index)
        length = int(raw[index:colon])
        start = colon + 1
        end = start + length
        return raw[start:end], end

    raise ValueError(f"invalid bencode prefix {char!r} at {index}")


def decode_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def sanitize_component(name: str, max_len: int = 120) -> str:
    cleaned = name.replace(".", " ").strip()
    cleaned = INVALID_PATH_CHARS.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "Unknown"
    return cleaned[:max_len].rstrip(" .")


def should_skip(filename: str) -> bool:
    lower = filename.lower()
    ext = Path(filename).suffix.lower()
    if ext and ext not in VIDEO_EXTENSIONS:
        return True
    return any(part in lower for part in SKIP_NAME_PARTS)


def parse_series(filename: str):
    stem = Path(filename).stem
    for pattern in SERIES_PATTERNS:
        match = pattern.search(stem)
        if not match:
            continue
        show = sanitize_component(match.group("show"))
        season = int(match.group("season"))
        episode = int(match.group("episode"))
        return show, season, episode
    return None


def clean_movie_title(filename: str) -> str:
    stem = Path(filename).stem
    title = re.split(r"[\[\(]", stem, maxsplit=1)[0]
    title = re.sub(r"[._]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    return sanitize_component(title or stem)


def torrent_files(info: dict) -> list[tuple[str, int]]:
    name = decode_text(info.get(b"name", b""))
    if b"files" in info:
        entries = []
        for item in info[b"files"]:
            path_parts = [decode_text(part) for part in item[b"path"]]
            entries.append(("/".join(path_parts), int(item[b"length"])))
        return entries
    if b"length" in info:
        return [(name, int(info[b"length"]))]
    return []


def load_torrent_metadata(cache_file: Path) -> list[tuple[str, int]]:
    raw = cache_file.read_bytes()
    decoded, _ = bdecode(raw)
    info = decoded[b"info"]
    return torrent_files(info)


def score_candidate(source: Path, filename: str, expected_bytes: int, dest: Path) -> tuple[int, int]:
    size = source.stat().st_size
    score = 0

    if expected_bytes > 0:
        ratio = size / expected_bytes
        if ratio > 1.01:
            score -= 200
        elif ratio >= 0.98:
            score += 100
        else:
            score += int(ratio * 80)

    if 400_000_000 <= size <= 1_600_000_000:
        score += 40
    elif size > 1_800_000_000:
        score -= 150

    lower = filename.lower()
    if any(tag in lower for tag in ("1080", "2160", "4k", "10bit")):
        score += 20
    elif "720" in lower:
        score += 10

    source_episode = parse_series(filename)
    dest_episode = parse_series(dest.name)
    if source_episode and dest_episode and source_episode[1:] == dest_episode[1:]:
        score += 50

    return score, -size


def pick_best_links(candidates: list[MediaLink]) -> list[MediaLink]:
    grouped: dict[str, MediaLink] = {}
    for link in candidates:
        key = str(link.dest)
        current = grouped.get(key)
        if current is None:
            grouped[key] = link
            continue
        if score_candidate(link.source, link.filename, link.expected_bytes, link.dest) > score_candidate(
            current.source, current.filename, current.expected_bytes, current.dest
        ):
            grouped[key] = link
    return sorted(grouped.values(), key=lambda item: str(item.dest))


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.strip()).strip("-").lower()
    return slug or "unknown"


def fetch_json(url: str, timeout: int = 20):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "stremio-dlna-organizer/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def download_file(url: str, dest: Path, timeout: int = 30) -> None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "stremio-dlna-organizer/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        dest.write_bytes(response.read())


def cinemeta_search(kind: str, title: str) -> dict | None:
    query = urllib.parse.quote(title)
    url = f"{CINEMETA_BASE}/catalog/{kind}/top/search={query}.json"
    try:
        payload = fetch_json(url)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"WARN art search failed for {title!r}: {exc}", file=sys.stderr)
        return None

    metas = payload.get("metas") or []
    if not metas:
        return None

    wanted = normalize_title(title)
    for meta in metas:
        if normalize_title(meta.get("name", "")) == wanted:
            return meta

    for meta in metas:
        name = normalize_title(meta.get("name", ""))
        if wanted in name or name in wanted:
            return meta

    return metas[0]


def poster_url(meta: dict) -> str | None:
    poster = meta.get("poster")
    if not poster:
        return None

    imdb_id = meta.get("imdb_id") or meta.get("id")
    if imdb_id and str(imdb_id).startswith("tt"):
        return f"https://images.metahub.space/poster/medium/{imdb_id}/img"
    return poster


def cached_art_path(kind: str, title: str) -> Path:
    return ART_CACHE_DIR / f"{kind}-{slugify(title)}.jpg"


def cached_meta_path(kind: str, title: str) -> Path:
    return ART_CACHE_DIR / f"{kind}-{slugify(title)}.json"


def ensure_cached_art(kind: str, title: str) -> tuple[Path | None, bool]:
    cache_file = cached_art_path(kind, title)
    meta_file = cached_meta_path(kind, title)

    if cache_file.is_file() and meta_file.is_file():
        return cache_file, False

    meta = cinemeta_search(kind, title)
    if not meta:
        return None, False

    url = poster_url(meta)
    if not url:
        return None, False

    ART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        download_file(url, cache_file)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"WARN art download failed for {title!r}: {exc}", file=sys.stderr)
        return None, False

    meta_file.write_text(
        json.dumps(
            {
                "title": title,
                "matched_name": meta.get("name"),
                "imdb_id": meta.get("imdb_id") or meta.get("id"),
                "poster": url,
            },
            indent=2,
        )
        + "\n"
    )
    return cache_file, True


def install_art(dest: Path, kind: str, title: str) -> tuple[bool, bool]:
    cached, fetched = ensure_cached_art(kind, title)
    if not cached:
        return False, fetched

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == cached.stat().st_size:
        return False, fetched

    shutil.copy2(cached, dest)
    return True, fetched


def sync_artwork(links: list[MediaLink]) -> tuple[int, int]:
    if not FETCH_ART:
        return 0, 0

    installed = 0
    fetched = 0
    series_titles = sorted({link.title for link in links if link.kind == "series"})
    for title in series_titles:
        show_dir = OUTPUT_ROOT / "Series" / title
        copied, got = install_art(show_dir / "folder.jpg", "series", title)
        installed += int(copied)
        fetched += int(got)

        season_dirs = sorted(
            {link.dest.parent for link in links if link.kind == "series" and link.title == title}
        )
        for season_dir in season_dirs:
            copied, got = install_art(season_dir / "folder.jpg", "series", title)
            installed += int(copied)
            fetched += int(got)

    for link in links:
        if link.kind != "movie":
            continue
        copied, got = install_art(link.dest.with_suffix(".jpg"), "movie", link.title)
        installed += int(copied)
        fetched += int(got)

    return installed, fetched


def build_links() -> list[MediaLink]:
    links: list[MediaLink] = []
    if not CACHE_ROOT.is_dir():
        return links

    for torrent_dir in sorted(CACHE_ROOT.iterdir()):
        if not torrent_dir.is_dir():
            continue
        cache_file = torrent_dir / "cache"
        if not cache_file.is_file() or cache_file.stat().st_size < 64:
            continue

        try:
            files = load_torrent_metadata(cache_file)
        except Exception as exc:
            print(f"WARN {torrent_dir.name}: failed to parse cache ({exc})", file=sys.stderr)
            continue

        for index, (filename, length) in enumerate(files):
            if should_skip(filename):
                continue

            source = torrent_dir / str(index)
            if not source.is_file():
                continue
            try:
                if source.stat().st_size < MIN_BYTES:
                    continue
            except OSError:
                continue

            ext = Path(filename).suffix.lower() or ".mkv"
            series = parse_series(filename)
            if series:
                show, season, episode = series
                dest = (
                    OUTPUT_ROOT
                    / "Series"
                    / show
                    / f"Season {season:02d}"
                    / f"{show} S{season:02d}E{episode:02d}{ext}"
                )
                links.append(
                    MediaLink(source, dest, "series", show, filename, length)
                )
            else:
                title = clean_movie_title(filename)
                dest = OUTPUT_ROOT / "Movies" / f"{title}{ext}"
                links.append(
                    MediaLink(source, dest, "movie", title, filename, length)
                )

    return pick_best_links(links)


def ensure_link(source: Path, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = source.resolve()

    if dest.exists() or dest.is_symlink():
        if dest.is_symlink():
            current = dest.resolve()
        elif dest.is_file():
            current = dest.resolve()
        else:
            dest.unlink()
            current = None

        if current == source:
            return False
        dest.unlink()

    try:
        os.link(source, dest)
        return True
    except OSError as exc:
        print(f"WARN hardlink failed for {dest.name}: {exc}", file=sys.stderr)

    if dest.exists() or dest.is_symlink():
        dest.unlink()
    os.symlink(source, dest)
    return True


ART_FILENAMES = {"folder.jpg", "cover.jpg", "poster.jpg"}


def is_art_file(path: Path) -> bool:
    if path.name.lower() in ART_FILENAMES:
        return True
    if path.parent.name == "Movies" and path.suffix.lower() == ".jpg":
        return True
    return False


def clear_generated_tree() -> None:
    for category in ("Series", "Movies"):
        path = OUTPUT_ROOT / category
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            continue

        for item in sorted(path.rglob("*"), reverse=True):
            if item.is_file() and not is_art_file(item):
                item.unlink()
            elif item.is_dir() and not any(item.iterdir()):
                item.rmdir()


def fingerprint(links: list[MediaLink]) -> str:
    payload = [
        {
            "source": str(link.source),
            "dest": str(link.dest),
            "kind": link.kind,
            "title": link.title,
        }
        for link in sorted(links, key=lambda item: str(item.dest))
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def write_manifest(links: list[MediaLink], digest: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fingerprint": digest,
        "count": len(links),
        "series": sorted({link.title for link in links if link.kind == "series"}),
        "movies": sorted({link.title for link in links if link.kind == "movie"}),
        "items": [
            {
                "kind": link.kind,
                "title": link.title,
                "source": str(link.source),
                "dest": str(link.dest.relative_to(OUTPUT_ROOT)),
            }
            for link in links
        ],
    }
    (STATE_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def main() -> int:
    links = build_links()
    digest = fingerprint(links)

    previous = ""
    fingerprint_file = STATE_DIR / "fingerprint"
    if fingerprint_file.is_file():
        previous = fingerprint_file.read_text().strip()

    clear_generated_tree()
    created = 0
    for link in links:
        if ensure_link(link.source, link.dest):
            created += 1

    art_installed, art_fetched = sync_artwork(links)

    write_manifest(links, digest)
    fingerprint_file.write_text(digest + "\n")

    changed = digest != previous or art_fetched > 0
    print(
        f"organized {len(links)} items ({created} new/changed links, {art_installed} art files); "
        f"library {'updated' if changed else 'unchanged'}"
    )
    return 0 if changed else 1


if __name__ == "__main__":
    raise SystemExit(main())

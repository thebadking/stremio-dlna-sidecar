# stremio-dlna-sidecar

Expose your [Stremio server](https://www.stremio.com/) torrent cache to smart TVs over **DLNA/UPnP**, with automatic series/movie sorting and optional poster art from Stremio Cinemeta.

Stremio’s cache stores files by info-hash and numeric index. This sidecar reads torrent metadata from each cache entry, builds a TV-friendly library tree, hard-links media in place (no extra disk use on the same filesystem), fetches posters from Cinemeta, and serves everything via MiniDLNA.

## Features

- Scans Stremio cache and picks up new downloads automatically
- Sorts episodes into `Series/Show Name/Season XX/`
- Puts non-series content in `Movies/`
- Resolves duplicate torrents for the same episode (prefers complete, sane-sized releases)
- Fetches poster art from Stremio Cinemeta (IMDB-backed)
- Restarts MiniDLNA when the library changes

## Requirements

- Docker and Docker Compose
- Stremio server with cache on a local filesystem (e.g. `/mnt/nvme/stremio-cache`)
- Cache and DLNA output on the **same filesystem** (hard links)

## Quick start

```bash
git clone git@github.com:thebadking/stremio-dlna-sidecar.git
cd stremio-dlna-sidecar

cp .env.example .env
# Edit .env for your cache and output paths

mkdir -p /mnt/nvme/stremio-dlna/.state/dlna-db
mkdir -p /mnt/nvme/stremio-dlna/.state/dlna-log

docker compose up -d
```

On your TV, open the media server browser and look for the name set in `MINIDLNA_FRIENDLY_NAME` (default: **Stremio Library**).

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `NVME_MOUNT` | `/mnt/nvme` | Host mount passed into the organizer container |
| `STREMIO_CACHE_ROOT` | `/mnt/nvme/stremio-cache/stremio-cache` | Stremio torrent cache directory |
| `DLNA_MEDIA_ROOT` | `/mnt/nvme/stremio-dlna` | Organized library output |
| `DLNA_STATE_DIR` | `/mnt/nvme/stremio-dlna/.state` | Manifest, art cache, state |
| `MINIDLNA_FRIENDLY_NAME` | `Stremio Library` | DLNA server name on the TV |
| `MINIDLNA_NETWORK_INTERFACE` | `eth0` | Interface for SSDP discovery |
| `ORGANIZE_INTERVAL_SECONDS` | `60` | How often to rescan the cache |
| `FETCH_ART` | `1` | Set to `0` to disable poster fetching |
| `MIN_FILE_BYTES` | `5242880` | Minimum file size to include (5 MB) |

## Library layout

```
stremio-dlna/
├── Series/
│   └── Example Show/
│       ├── folder.jpg
│       └── Season 01/
│           ├── folder.jpg
│           └── Example Show S01E03.mkv
└── Movies/
    ├── Example Movie.mkv
    └── Example Movie.jpg
```

## How it works

1. **Organizer** (`organize.py`) reads each torrent’s `cache` file (bencoded metadata) in the Stremio cache.
2. Maps file indices to release names, detects `SxxExx` patterns, and hard-links into the output tree.
3. When multiple torrents contain the same episode, the best candidate is chosen by completeness and size heuristics (not simply the largest file).
4. Posters are searched via [Cinemeta](https://github.com/Stremio/stremio-api) and written as `folder.jpg` / `{title}.jpg`.
5. **MiniDLNA** serves the organized tree to DLNA clients on the LAN.

## Useful commands

```bash
# Logs
docker logs -f stremio-dlna-organizer
docker logs -f stremio-dlna

# Current manifest
cat /mnt/nvme/stremio-dlna/.state/manifest.json

# MiniDLNA status page
curl -s http://127.0.0.1:8200/
```

## Integration with Stremio Docker

If Stremio mounts cache at `/cache` inside its container and `/mnt/nvme/stremio-cache` on the host:

```yaml
# stremio-server (your existing stack)
volumes:
  - /mnt/nvme/stremio-cache:/cache
```

Point `STREMIO_CACHE_ROOT` at `/mnt/nvme/stremio-cache/stremio-cache` in this sidecar’s `.env`.

## License

MIT

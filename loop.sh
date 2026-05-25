#!/bin/sh
set -eu

INTERVAL="${ORGANIZE_INTERVAL_SECONDS:-60}"
MINIDLNA_CONTAINER="${MINIDLNA_CONTAINER:-stremio-dlna}"

rescan_minidlna() {
  if command -v curl >/dev/null 2>&1; then
    curl -sS --unix-socket /var/run/docker.sock \
      -X POST "http://localhost/containers/${MINIDLNA_CONTAINER}/restart?t=10" \
      >/dev/null 2>&1 && echo "restarted $MINIDLNA_CONTAINER" && return
  fi
  if command -v docker >/dev/null 2>&1; then
    docker restart "$MINIDLNA_CONTAINER" >/dev/null 2>&1 \
      && echo "restarted $MINIDLNA_CONTAINER" && return
  fi
  echo "minidlna container unavailable, skipping rescan"
}

organize() {
  if python3 /app/organize.py; then
    echo "library changed, requesting minidlna rescan"
    rescan_minidlna
  fi
}

organize
while true; do
  sleep "$INTERVAL"
  organize
done

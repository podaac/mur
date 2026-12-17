#!/bin/bash
# Paths are relative to this script, so it runs from anywhere.
HERE="$(cd "$(dirname "$0")" && pwd)"
docker run --rm \
  --memory=8g \
  --memory-swap=8g \
  --shm-size=2g \
  -v "$HERE"/testing/output:/data/output/iquam \
  -v "$HERE"/testing/cache:/data/cache/iquam \
  -v "$HERE"/testing/logs:/data/logs \
  iquam:latest \
  /tmp/makebic \
  /data/logs \
  /data/output/iquam \
  /data/cache/iquam
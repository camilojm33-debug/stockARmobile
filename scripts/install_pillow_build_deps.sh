#!/usr/bin/env bash
# Native headers required to build the pinned, upstream-patched Pillow source.
# Keep this shared by GitHub Actions and Render so image codec support is consistent.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  APT=(apt-get)
elif command -v sudo >/dev/null 2>&1; then
  APT=(sudo apt-get)
else
  echo "Cannot install Pillow build dependencies: root or sudo is required." >&2
  exit 2
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Unsupported build environment: apt-get is required for the pinned Pillow source build." >&2
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
"${APT[@]}" update
"${APT[@]}" install -y --no-install-recommends \
  build-essential \
  pkg-config \
  libjpeg-dev \
  zlib1g-dev \
  libtiff-dev \
  libfreetype6-dev \
  liblcms2-dev \
  libwebp-dev \
  libopenjp2-7-dev \
  libavif-dev \
  libharfbuzz-dev \
  libfribidi-dev \
  libxcb1-dev

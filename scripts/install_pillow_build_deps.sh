#!/usr/bin/env bash
# Native headers required to build the pinned, upstream-patched Pillow source.
# Keep this shared by GitHub Actions and Render. Render's native runtime is
# intentionally unprivileged and already includes a general build toolchain and
# libvips development dependencies, so it cannot run apt-get as root.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  APT=(apt-get)
elif command -v sudo >/dev/null 2>&1; then
  APT=(sudo apt-get)
else
  # Do not fail merely because the native Render build user cannot use apt.
  # Pillow requires JPEG and zlib headers; other codec integrations are
  # optional and Pillow enables each one only when its headers are available.
  missing_core=()
  for header in /usr/include/jpeglib.h /usr/include/zlib.h; do
    if [ ! -f "$header" ]; then
      missing_core+=("$header")
    fi
  done

  if [ "${#missing_core[@]}" -gt 0 ]; then
    printf 'Cannot build Pillow without privileged package installation; missing required headers: %s\\n' "${missing_core[*]}" >&2
    exit 2
  fi

  echo "Using the native build toolchain and JPEG/zlib headers preinstalled by Render."
  for header in \
    /usr/include/tiffio.h \
    /usr/include/freetype2/ft2build.h \
    /usr/include/lcms2.h \
    /usr/include/webp/decode.h \
    /usr/include/openjpeg-2.5/openjpeg.h \
    /usr/include/openjpeg-2.4/openjpeg.h \
    /usr/include/avif/avif.h \
    /usr/include/harfbuzz/hb.h \
    /usr/include/fribidi/fribidi.h \
    /usr/include/xcb/xcb.h; do
    if [ -f "$header" ]; then
      echo "Pillow optional codec header available: $header"
    fi
  done
  exit 0
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Unsupported build environment: apt-get is required to install missing Pillow build dependencies." >&2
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

#!/bin/sh
set -eu
make all
file=third_party/kilix-mask/third_party/soft-raster/src/soft_raster.c
build=${BUILD_DIR:-build}
stage=$(mktemp -d)
stamp=$(mktemp)
trap 'rm -rf "$stamp" "$stage"' EXIT
touch -r "$build/display/kilix-mask" "$stamp"
touch "$file"
make install DESTDIR="$stage" PREFIX=/usr
test "$build/display/kilix-mask" -nt "$stamp"

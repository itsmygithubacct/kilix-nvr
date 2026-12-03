#!/bin/sh
set -eu
make sanitize
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
make install PREFIX=/usr DESTDIR="$stage"
for file in bin/kilix-nvr libexec/kilix-nvr/terminal.so; do
    deps=$(readelf -d "$stage/usr/$file")
    if echo "$deps" | grep -Eq 'NEEDED.*lib(asan|ubsan)'; then exit 1; fi
done

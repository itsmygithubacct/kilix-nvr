#!/bin/sh
set -eu
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
for component in kilix-object-detect kilix-sound-detect; do
    make -C "third_party/$component" all
done
install_detectors() {
    for component in kilix-object-detect kilix-sound-detect; do
        make -C "third_party/$component" DESTDIR="$stage" PREFIX=/usr install
    done
}
for order in first last; do
    if [ "$order" = first ]; then install_detectors; fi
    make DESTDIR="$stage" PREFIX=/usr install
    if [ "$order" = last ]; then install_detectors; fi
    # Both recorder providers resolve their default tool beside /proc/self/exe.
    private=$(dirname "$(readlink -f "$stage/usr/bin/kilix-nvr")")
    for pair in 'kilix-look-detect kilix-object-detect' 'kilix-listen-classify kilix-sound-detect'; do
        set -- $pair
        cmp "tools/$1" "$private/$1"
        cmp "third_party/$2/tools/$1" "$stage/usr/bin/$1"
    done
done

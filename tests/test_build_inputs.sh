#!/bin/sh
# Packaging inputs: caller CPPFLAGS, a staging path with spaces, and a
# checkout whose submodules were never initialized.
set -eu
root=$(pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# A conventional packager flag on the command line must not replace the
# project's own include paths and feature definitions.
make --no-print-directory BUILD_DIR="$work/flags" \
	CPPFLAGS=-DKILIX_PACKAGER_FLAG all >"$work/flags.log" 2>&1 || {
	tail -20 "$work/flags.log" >&2; exit 1; }
grep -q -- '-DKILIX_PACKAGER_FLAG .*-Iinclude\|-Iinclude .*-DKILIX_PACKAGER_FLAG' "$work/flags.log"

# Every install destination is one operand, whatever the stage is called.
mkdir "$work/cwd"
stage="$work/stage with space"
(cd "$work/cwd" && make --no-print-directory -C "$root" BUILD_DIR="$work/flags" \
	DESTDIR="$stage" PREFIX=/usr install >/dev/null)
test -x "$stage/usr/libexec/kilix-nvr/kilix-nvr"
test -L "$stage/usr/bin/kilix-nvr"
test -x "$stage/usr/bin/kilix-coral-install"
test ! -e "$work/stage" && test ! -e "$work/with" && test ! -e "$work/space"
test -z "$(ls -A "$work/cwd")"

# An archive of the superproject has empty submodule directories. The
# first error must say how to fetch them, and clean must still work.
mkdir "$work/bare"
git ls-files -s | awk -F '\t' '$1 !~ /^160000 / { print $2 }' |
	tar -c -T - | tar -x -C "$work/bare"
git ls-files -s | awk -F '\t' '$1 ~ /^160000 / { print $2 }' |
	while read -r gitlink; do mkdir -p "$work/bare/$gitlink"; done
if make --no-print-directory -C "$work/bare" >"$work/bare.log" 2>&1; then
	echo 'build without submodules succeeded' >&2; exit 1
fi
grep -q 'git submodule update --init --recursive' "$work/bare.log" || {
	cat "$work/bare.log" >&2; exit 1; }
! grep -q 'No such file' "$work/bare.log"
make --no-print-directory -C "$work/bare" clean >/dev/null

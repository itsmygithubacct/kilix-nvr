#!/bin/sh
# Recorder suites that run at the same time, or in different build
# directories, must not share fixtures, rings or binaries.
set -eu
root=$(pwd)
build_dir=${BUILD_DIR:-build}
build=$(cd "$root" && mkdir -p "$build_dir" && cd "$build_dir" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Make needs the same target spelling as its rule, even on a clean tree.
# Use the absolute path only when running from the temporary directory.
make --no-print-directory BUILD_DIR="$build_dir" "$build_dir/test-run" >/dev/null

# Concurrent cross-process ring tests must not attach to each other's ring.
mkdir "$work/ring"
i=0
while test "$i" -lt 8; do
	(cd "$work/ring" && for n in 1 2 3 4 5; do
		"$build/test-run" >/dev/null 2>&1 || echo fail; done) \
		>"$work/ring/$i.out" &
	i=$((i + 1))
done
wait
if cat "$work/ring"/*.out | grep -q fail; then
	echo 'concurrent test-run instances collided' >&2
	exit 1
fi

# A fresh tree with BUILD_DIR set runs entirely from, and writes only to,
# that directory.
tree="$work/tree"
mkdir "$tree"
for path in $(git ls-tree --name-only HEAD | grep -vx tests); do
	ln -s "$root/$path" "$tree/$path"
done
cp -R tests "$tree/tests"
make --no-print-directory -C "$tree" BUILD_DIR=out test >"$work/test.log" 2>&1 || {
	tail -30 "$work/test.log" >&2; exit 1; }
test -x "$tree/out/test-consumer"
if test -e "$tree/build"; then
	echo 'the suite wrote to build/ with BUILD_DIR=out' >&2
	find "$tree/build" >&2
	exit 1
fi

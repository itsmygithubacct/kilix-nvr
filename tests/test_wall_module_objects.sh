#!/bin/sh
# The wall's terminal bridge needs only the terminal session stack. Any
# recorder, detector, mask or raster code in it is dead weight that also
# forces a relink on recorder-only changes.
set -eu
module=${1:-build/display/terminal.so}
extra=$(nm -D --defined-only "$module" | awk '{print $3}' |
	grep -E '^(krtsp|kmd|kmask|ksd|kod|sr)_' || true)
if test -n "$extra"; then
	printf 'terminal module exports unrelated vendor symbols:\n%s\n' "$extra" >&2
	exit 1
fi
nm -D --defined-only "$module" | grep -q ' kittyts_'
nm -D --defined-only "$module" | grep -q ' kittyin_'

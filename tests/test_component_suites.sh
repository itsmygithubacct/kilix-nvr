#!/bin/sh
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export CALLS="$work/calls"
cat > "$work/make" <<'STUB'
#!/bin/sh
set -eu
test "$1" = -C
test "$3" = test
basename "$2" >> "$CALLS"
test "${FAIL:-}" != "$(basename "$2")"
STUB
chmod +x "$work/make"
make test-components MAKE="$work/make"
test "$(sort -u "$CALLS" | wc -l)" -eq 11
test "$(wc -l < "$CALLS")" -eq 11
if FAIL=kitty-input make test-components MAKE="$work/make"; then exit 1; fi

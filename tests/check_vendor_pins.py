"""Every checkout of a repeated module must use the same source revision."""
import subprocess
import sys

refs = subprocess.check_output(["git", "submodule", "status", "--recursive"], text=True)
if any(row[0] != " " for row in refs.splitlines()):
    sys.exit("initialize and check out all recorded submodule revisions")
pins = {}
rows = subprocess.check_output([
    "git", "submodule", "foreach", "--quiet", "--recursive",
    'url=$(git -C "$toplevel" config -f .gitmodules --get "submodule.$name.url") && '
    'printf "%s %s %s\\n" "$url" "$sha1" "$displaypath"',
], text=True)
for row in rows.splitlines():
    url, revision, path = row.split(" ", 2)
    first, first_path = pins.setdefault(url, (revision, path))
    if revision != first:
        sys.exit(f"{path} and {first_path} have different pins for {url}")

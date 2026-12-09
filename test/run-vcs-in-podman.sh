#!/usr/bin/env bash
# The version-control backends against real tools: Mercurial, Jujutsu, Fossil, Subversion and CVS
# from Arch's own repos and Perforce's p4 + p4d (test/Containerfile.vcs), so their tests run without
# installing any of them on the host — the host suite skips the tests of a tool it doesn't have.
# Nothing touches the host.
#
# Usage: bash test/run-vcs-in-podman.sh [pytest args …]   (default: every test_vcs_*.py, quiet)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"

command -v podman >/dev/null 2>&1 || { echo "podman not found" >&2; exit 127; }

img="configsys-test:vcs"
echo ">> building $img"
podman build -q -t "$img" -f "$here/Containerfile.vcs" "$repo"
echo ">> jj $(podman run --rm "$img" jj --version | cut -d' ' -f2) · $(podman run --rm "$img" hg --version | head -1) · fossil $(podman run --rm "$img" fossil version | cut -d' ' -f5) · svn $(podman run --rm "$img" svn --version --quiet) · $(podman run --rm "$img" cvs --version | sed -n 's/.*(CVS) \([0-9.]*\).*/cvs \1/p') · $(podman run --rm "$img" p4 -V | sed -n 's#^Rev\. P4/[^/]*/\([^/]*\)/.*#p4 \1#p')"
if [ $# -eq 0 ]; then
    set -- -q test/test_vcs_backends.py test/test_vcs_detect.py test/test_vcs_merge3.py \
        test/test_vcs_hg.py test/test_vcs_jj.py test/test_vcs_fossil.py test/test_vcs_svn.py \
        test/test_vcs_cvs.py test/test_vcs_p4.py test/test_vcs_builds.py
fi
podman run --rm "$img" .venv/bin/python -m pytest -p no:cacheprovider "$@"

#!/usr/bin/env bash
# Package only tracked source from the exact green CI commit.
set -euo pipefail
sha="${GITHUB_SHA:?}"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
test "$(git rev-parse HEAD)" = "$sha"
test -z "$(git status --porcelain --untracked-files=no)"
out="${1:?output directory required}"
mkdir -p "$out"
git archive --format=tar "$sha" | gzip -n > "$out/janeway-$sha.tar.gz"
(
    cd "$out"
    sha256sum "janeway-$sha.tar.gz" > SHA256SUMS
    sha256sum --check SHA256SUMS
)
python3 - "$out" <<'PY'
import json
import os
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
data = {
    "commit": os.environ["GITHUB_SHA"],
    "repository": os.environ["GITHUB_REPOSITORY"],
    "workflow_run": os.environ["GITHUB_RUN_ID"],
    "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    "ref": os.environ["GITHUB_REF"],
    "archive_sha256": (root / "SHA256SUMS").read_text().split()[0],
}
(root / "release.json").write_text(json.dumps(data, indent=2) + "\n")
PY

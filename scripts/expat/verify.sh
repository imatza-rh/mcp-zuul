#!/bin/bash
# Verify the signed Git object, then bind the unpacked archive to its entire tree.
# GitHub signs test merges. This does not establish maintainer release approval.
set -euo pipefail
proof=$(cd "$(dirname "$0")" && pwd)
source_dir=${1:?Extracted Expat source directory required}
revision=${2:?Pinned upstream commit required}
signer=968479A1AFF927E37D1A566BB5690EEEBB952194
export GNUPGHOME
GNUPGHOME=$(mktemp -d)
trap 'rm -rf "$GNUPGHOME"' EXIT
gpg --batch --no-autostart --import "$proof/web-flow.asc"
cd "$source_dir"
test ! -e .git
git init --quiet --object-format=sha1
# The raw Git signature has space-only continuation lines. Preserve them.
base64 -d <"$proof/upstream.commit.b64" >"$GNUPGHOME/commit"
commit=$(git hash-object -w -t commit "$GNUPGHOME/commit")
test "$commit" = "$revision"
if ! git -c gpg.program=gpg verify-commit --raw "$commit" 2>"$GNUPGHOME/status"; then
    echo "Invalid Expat commit signature" >&2
    exit 1
fi
grep -Fq "[GNUPG:] VALIDSIG $signer " "$GNUPGHOME/status"
git -c core.autocrlf=false add --force -- .
actual=$(git write-tree)
expected=$(git cat-file commit "$commit" | sed -n '1s/^tree //p')
if [[ -z $expected || $actual != "$expected" ]]; then
    echo "Expat archive differs from signed tree" >&2
    exit 1
fi

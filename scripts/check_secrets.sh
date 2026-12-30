#!/usr/bin/env bash
# Gitleaks 8.30.1. Scan tracked worktree files, a PR range or all fetched history.
set -euo pipefail

die() { printf '%s\n' "$1" >&2; exit 2; }
root=$(git rev-parse --show-toplevel)
cd "$root"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Run outside the checkout so repository-local exclusions cannot hide a leak.
cat > "$tmp/rules.toml" <<'TOML'
[extend]
useDefault = true

# Limit this prose match to one rule. A global path allowlist can skip the whole file.
[[allowlists]]
targetRules = ["generic-api-key"]
description = "Literal authentication guide link in docs/index.md"
condition = "AND"
paths = ['''^(tree/)?docs/index\.md$''']
regexTarget = "match"
regexes = ['''^Token, Kerberos[/]SPNEGO $''']
TOML
: > "$tmp/empty"
flags=(--config "$tmp/rules.toml" --gitleaks-ignore-path "$tmp/empty"
       --ignore-gitleaks-allow --redact=100 --no-banner --no-color)
case "${1-tree}" in
    tree)
        (( $# <= 1 )) || die "tree takes no arguments"
        # Include unstaged changes. Avoid untracked files, submodules and symlinks.
        mkdir "$tmp/tree"
        python3 -I - "$tmp/tree" <<'PY'
import os
from pathlib import Path
import shutil
import subprocess
import sys

files = subprocess.check_output(["git", "ls-files", "-z", "--", ".", ":(exclude,glob)**/.venv/**"])
for name in files.split(b"\0"):
    path = Path(os.fsdecode(name))
    if not name or path.resolve() != path.absolute() or not path.is_file():
        continue
    target = Path(sys.argv[1]) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, target)
PY
        cd "$tmp"
        # Gitleaks reads a target-local ignore file even with an explicit ignore path.
        [[ ! -f tree/.gitleaksignore ]] || die "Tracked .gitleaksignore files are not supported"
        gitleaks dir "${flags[@]}" tree
        ;;
    range|history)
        # Gitleaks can report success on an invalid git log range. Verify first.
        [[ $(git rev-parse --is-shallow-repository) == false ]] || die "Fetch full history first"
        if [[ $1 == range ]]; then
            (( $# == 3 )) || die "range requires base and head commit SHAs"
            for sha in "$2" "$3"; do
                [[ $sha =~ ^[[:xdigit:]]{40}$ && $(git cat-file -t "$sha") == commit ]] ||
                    die "Expected an available full commit SHA"
            done
            revisions=$2..$3
        else
            (( $# == 1 )) || die "history takes no arguments"
            revisions=--all
        fi
        [[ -n $(git rev-list -1 "$revisions") ]] || die "No commits to scan"
        GIT_DIR=$(git rev-parse --absolute-git-dir)
        export GIT_DIR
        cd "$tmp"
        gitleaks git "${flags[@]}" --log-opts="$revisions --full-history --diff-merges=separate --no-textconv --no-ext-diff" .
        ;;
    *) die "Usage: check_secrets.sh [tree|history|range BASE_SHA HEAD_SHA]" ;;
esac

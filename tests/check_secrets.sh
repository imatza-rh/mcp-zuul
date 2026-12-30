#!/usr/bin/env bash
# Exercise the installed scanner against an isolated repository with a synthetic marker.
set -euo pipefail
script=$PWD/scripts/check_secrets.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_COMMON_DIR
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init -q "$tmp/repo"
cd "$tmp/repo"
git config user.name Fixture
git config user.email fixture@example.invalid
mkdir docs
printf 'Token, %s setup\n' 'Kerberos/SPNEGO' > docs/index.md
git add docs/index.md
git commit -qm clean
base=$(git rev-parse HEAD)

expect_status() {
    local expected=$1 status=0
    shift
    bash "$script" "$@" > "$tmp/scan.log" 2>&1 || status=$?
    if [[ $status != "$expected" ]] || grep -qF "$marker" "$tmp/scan.log"; then
        echo "Unexpected Gitleaks status or unredacted output for $1" >&2
        exit 1
    fi
}

marker="ghp_$(printf 'a1B2c3D4e5F6%.0s' 1 2 3)"
expect_status 0 tree
printf 'token = "%s" # gitleaks:allow\n' "$marker" > docs/index.md
expect_status 1 tree
# A one-character change to the known prose must still trigger the generic key rule.
printf 'Token, %s setup\n' 'Kerberos/SPNEGZ' > docs/index.md
expect_status 1 tree
git commit -qam introduce
echo clean > docs/index.md
git commit -qam remove
head=$(git rev-parse HEAD)
expect_status 0 tree
expect_status 1 range "$base" "$head"
expect_status 1 history
expect_status 2 range "$head" "$head"
expect_status 2 range --all "$head"

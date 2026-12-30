#!/bin/sh
# GitHub-hosted Ubuntu runners. Verify release archives before extraction.
set -eu
: "${RUNNER_TEMP:?}" "${GITHUB_PATH:?}"
case "$1" in
    gitleaks)
        url=https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz
        digest=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
        ;;
    grype)
        case "$(uname -m)" in
            x86_64)
                arch=amd64
                digest=eac3d7bfde660dcf286c32da3e470e1dd957fe5fe31bf4b32967587b35fb28fe
                ;;
            aarch64)
                arch=arm64
                digest=aa47fcf12b17facbb55c7d620ce2eb819e2bc4a2fd3f1b5a67c416532cb5f145
                ;;
            *) echo "Unsupported Grype runner architecture" >&2; exit 2 ;;
        esac
        url="https://github.com/anchore/grype/releases/download/v0.124.0/grype_0.124.0_linux_${arch}.tar.gz"
        ;;
    *) echo "Expected gitleaks or grype" >&2; exit 2 ;;
esac
dir=$(mktemp -d "$RUNNER_TEMP/$1.XXXXXXXX")
cd "$dir"
curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location \
    --retry 3 --max-time 120 --output scanner.tgz "$url"
printf '%s  scanner.tgz\n' "$digest" | sha256sum --check -
tar -xzf scanner.tgz "$1"
test -x "$1"
printf '%s\n' "$dir" >> "$GITHUB_PATH"

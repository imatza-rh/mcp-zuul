#!/bin/sh
# Scan exactly the image built by container-check, with no registry fallback.
set -eu

tmp=$(mktemp -d "${TMPDIR:-/tmp}/zuul-image.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
docker image save --output "$tmp/image.tar" mcp-zuul:ci

# Docker's containerd store can export both manifests with compressed
# layers. The Docker archive reader expects uncompressed layers.
tar -tf "$tmp/image.tar" > "$tmp/members"
format=docker-archive
if grep -Eq '^(\./)?oci-layout$' "$tmp/members"; then
    format=oci-archive
fi

# An explicit config prevents a checkout's .grype.yaml from suppressing matches.
printf '{}\n' > "$tmp/grype.yaml"
arch=$(docker image inspect --format '{{.Architecture}}' mcp-zuul:ci)
python3 -I "$(dirname "$0")/scan_image.py" "$tmp" "$format:$tmp/image.tar" "$arch"

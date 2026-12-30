#!/usr/bin/env bash
# Verify the exact OCI index that will be copied to GHCR, including both platforms.
set -euo pipefail
archive="oci-archive:${1:?Expected a Buildx OCI archive}"
digest=${2:?Expected the Buildx index digest}
[[ $digest =~ ^sha256:[a-f0-9]{64}$ ]]
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
skopeo inspect --raw "$archive" > "$tmp/index.json"
printf '%s  %s\n' "${digest#sha256:}" "$tmp/index.json" | sha256sum --check

# Only BuildKit attestation manifests may accompany the two runtime images.
jq -e '
    [.manifests[] | select(
        (.platform.os == "unknown" and .platform.architecture == "unknown" and
         .annotations["vnd.docker.reference.type"] == "attestation-manifest") | not
    ) | .platform | .os + "/" + .architecture] | sort == ["linux/amd64", "linux/arm64"]
' "$tmp/index.json" >/dev/null

# Use the same fresh database for both scans. Never inherit scanner exclusions.
for key in "${!GRYPE_@}" "${!SYFT_@}"; do
    if [[ $key != GRYPE_DB_CACHE_DIR ]]; then unset "$key"; fi
done
printf '{}\n' > "$tmp/grype.yaml"
export GRYPE_CHECK_FOR_APP_UPDATE=false GRYPE_DB_VALIDATE_AGE=true
export GRYPE_DB_VALIDATE_BY_HASH_ON_START=true
export GRYPE_INCLUDE_MATCHER_SUPPRESSIONS=true
grype --config "$tmp/grype.yaml" db update
export GRYPE_DB_AUTO_UPDATE=false
status=0
for arch in amd64 arm64; do
    echo "Scanning linux/$arch"
    manifest=$(jq -er --arg arch "$arch" '
        .manifests[] | select(.platform.architecture == $arch) | .digest
    ' "$tmp/index.json")
    [[ $manifest =~ ^sha256:[a-f0-9]{64}$ ]]
    # Scan both CPUs even on High matches. Tool errors must also block publication.
    python3 -I "$(dirname "$0")/scan_image.py" "$tmp" "$archive" "$arch" "$manifest" || {
        status=$?
        if [[ $status != 2 ]]; then exit "$status"; fi
    }
done
exit "$status"

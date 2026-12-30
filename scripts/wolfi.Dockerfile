# Isolated vendor probe. This image is never published.
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:c9fed9cbb8ca6037d15ebc1f6d5f04fbc19be26b558e8f678396a9ada2651f32 AS runtime

RUN apk upgrade --no-cache && \
    apk add --no-cache python-3.13 krb5-libs ca-certificates-bundle

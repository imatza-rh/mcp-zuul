FROM docker.io/library/oraclelinux:10@sha256:14b1e29a37e22cbe49733010249b6c25c808e1be4a434619c516a4ad97ecd23f AS oracle

FROM oracle AS build
ARG TARGETARCH
ADD --checksum=sha256:5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9 https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-unknown-linux-gnu.tar.gz /tmp/uv-amd64.tar.gz
ADD --checksum=sha256:8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef https://github.com/astral-sh/uv/releases/download/0.14.0/uv-aarch64-unknown-linux-gnu.tar.gz /tmp/uv-arm64.tar.gz
RUN dnf -y --setopt=install_weak_deps=False --setopt=gpgcheck=1 --setopt=tsflags=nodocs \
        install python3-devel krb5-devel gcc tar gzip ca-certificates && \
    tar -xf "/tmp/uv-$TARGETARCH.tar.gz" -C /usr/local/bin --strip-components=1 --wildcards '*/uv'
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --locked --no-cache --no-editable \
        --no-default-groups --extra kerberos --python /usr/bin/python3 --no-python-downloads && \
    uv pip check --python /opt/venv/bin/python

FROM oracle AS sqlite-build
RUN dnf -y --setopt=install_weak_deps=False --setopt=gpgcheck=1 --setopt=tsflags=nodocs \
        install rpm-build redhat-rpm-config gcc make ncurses-devel readline-devel glibc-devel \
                autoconf tcl tcl-devel unzip patch binutils python3 cpio diffutils tar gzip xz
ADD --chmod=0444 --checksum=sha256:1372afe6c82c75d0943d91f42501f4b0bddd7ef1b869b170f0db5ddc14dc8c2f https://yum.oracle.com/repo/OracleLinux/OL10/baseos/latest/x86_64/getPackageSource/sqlite-3.46.1-8.el10_3.src.rpm /tmp/sqlite.src.rpm
RUN mkdir -p /build/SOURCES /build/SPECS && chown -R 10002:10002 /build
COPY --chmod=0444 scripts/sqlite-3.46.1-CVE-2026-159452.patch scripts/sqlite-3.46.1-notify-test.patch scripts/sqlite-3.46.1-test-output.patch /build/SOURCES/
COPY --chmod=0444 scripts/build_sqlite_rpm.sh /tmp/
ENV HOME=/build
USER 10002:10002
RUN --network=none /bin/bash /tmp/build_sqlite_rpm.sh

# OL10's signed Expat lacks XML_SetHashSalt16Bytes. Rebuild only CPython's
# XML extensions against the upstream 2.12.0 prerelease snapshot.
# Verify the GitHub-signed test merge and its entire source tree offline.
# Switch to the signed stable release when available.
# No system files or RPM records change. Keep the shared library, license,
# source revisions and a component inventory together in the application venv.
FROM build AS xml
WORKDIR /xml
RUN dnf -y --setopt=install_weak_deps=False --setopt=gpgcheck=1 install git-core gnupg2
ADD --checksum=sha256:710c3e75dac8b2f258d9cd0f76e5c4c2e9175fac9e249c98901552f7cf33b7dd \
    https://www.python.org/ftp/python/3.12.16/Python-3.12.16.tgz python.tgz
ADD --checksum=sha256:fe13210452b183d98fea696a80d504b6ff793b9d8cf7376c49df5e609b1f43b3 \
    https://codeload.github.com/libexpat/libexpat/tar.gz/6ac34cceb359b2db1fd7296cec09c097896cb4b5 expat.tgz
COPY scripts/expat/verify.sh scripts/expat/upstream.commit.b64 scripts/expat/web-flow.asc /xml/proof/
COPY scripts/build_xml.sh scripts/xml-components.cdx.json /xml/
RUN --network=none /bin/bash /xml/build_xml.sh


FROM oracle AS runtime
ARG TARGETARCH
# Install signed packages and retain the original RPM database, including SQLite.
RUN dnf -y --installroot=/rootfs --releasever=10 --setopt=install_weak_deps=False \
        --setopt=gpgcheck=1 --setopt=tsflags=nodocs \
        install python3 krb5-libs ca-certificates 'sqlite-libs >= 3.46.1-8.el10_3' && \
    dnf --installroot=/rootfs --releasever=10 clean all

# No runtime installation or shell scripts. Remove the shell and the ensurepip
# bootstrap wheel after all install scripts and certificate updates have run.
RUN --network=none set -eu; \
    rpm --root /rootfs -e --nodeps --noscripts --notriggers bash python3-pip-wheel; \
    rpm --root /rootfs -qa | sort; \
    test "$(rpm --root /rootfs -q --queryformat '%{VERSION}-%{RELEASE}' sqlite-libs)" = 3.46.1-8.el10_3; \
    case "$TARGETARCH" in \
        amd64) sha=e31a9388fa50a30ff9ff111a0e335f0d39839035298d14c1677129ae41357aef ;; \
        arm64) sha=e2442a793c927b25f1fd23c4ec5ea6197ec3e1587fce6c8963b21e9dafe22214 ;; \
        *) exit 1 ;; \
    esac; \
    cd /rootfs; \
    printf '%s  %s\n' "$sha" usr/lib64/libsqlite3.so.0.8.6 | sha256sum -c -; \
    printf 'mcp:x:10001:10001:MCP:/nonexistent:/usr/sbin/nologin\n' >> etc/passwd; \
    printf 'mcp:x:10001:\n' >> etc/group; \
    test -s etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem; \
    for tool in sh bash rpm dnf microdnf yum gcc; do test ! -e "usr/bin/$tool"; done

# Compare against the signed vendor library on this CPU before installing
# the local rebuild. Both the original and rebuilt RPM record their source.
FROM sqlite-build AS checked
COPY --chmod=0444 scripts/verify_sqlite.sh /tmp/
RUN --network=none --mount=type=bind,from=runtime,source=/rootfs/usr/lib64,target=/vendor \
    /bin/bash /tmp/verify_sqlite.sh

FROM runtime AS patched
RUN --network=none --mount=type=bind,from=checked,source=/build,target=/artifacts \
    rpm --root /rootfs -U /artifacts/sqlite-libs.rpm && \
    rpm --root /rootfs -V sqlite-libs && \
    install -D -m 0444 /artifacts/sqlite.sha256 /rootfs/usr/share/mcp-zuul/sqlite.sha256

FROM scratch AS checks
COPY --chmod=0444 scripts/smoke_install.py /smoke_install.py

FROM scratch
COPY --from=patched /rootfs /
COPY --from=xml /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:/usr/bin:/bin" \
    SSL_CERT_FILE=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem
WORKDIR /app
USER 10001:10001

# Exercise the actual runtime on each target, including multi-platform tag builds.
RUN --network=none --mount=type=bind,from=checks,target=/checks \
    ["python", "-I", "/checks/smoke_install.py", "--container-libraries"]

LABEL io.github.imatza-rh.mcp-zuul.sqlite-backports="fce5d43893053024c604670a0d84c45a373bff37" \
      io.github.imatza-rh.mcp-zuul.xml-sbom-sha256="143a2d42da1fee5d11a9e70877f70f29627c636ac33a4d85a5bc1cb1d423ce74" \
      org.opencontainers.image.title="mcp-zuul" \
      org.opencontainers.image.description="MCP server for Zuul CI — build failure analysis, log search, pipeline status, and job configuration" \
      org.opencontainers.image.source="https://github.com/imatza-rh/mcp-zuul" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.documentation="https://imatza-rh.github.io/mcp-zuul/"

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD ["python", "-I", "-c", "import mcp_zuul"]

ENTRYPOINT ["mcp-zuul"]

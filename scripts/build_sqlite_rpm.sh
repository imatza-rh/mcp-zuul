#!/bin/bash
# Rebuild the exact signed Oracle Linux 10 SRPM. Retain its 18 patches,
# compiler flags, subpackages, tests and source records. Drop on vendor fix.
set -euo pipefail
cd /build/SOURCES
rpmkeys --checksig /tmp/sqlite.src.rpm | grep -F 'digests signatures OK'
rpm2cpio /tmp/sqlite.src.rpm | cpio -id --quiet --no-absolute-filenames
sha256sum -c - <<'SUMS'
ef5f2db8334aeb259bc107a10c29b752e0f44c0830d339570bbd93f18cc4fd9d  sqlite.spec
da52701a27334ad4082525edbdf5ab8f07ed8d6d0f874847e3fa77f92d0f3176  sqlite-3.46.1-CVE-2026-159452.patch
9067221fa8c1651d6ebd5c7fcbaf3eb43ca02d16f7988db5f030ce5e181775fe  sqlite-3.46.1-notify-test.patch
a2570909117b310bb711a65ed1871eea9b683c34fc5e97d56a6e8cdf54b0e610  sqlite-3.46.1-test-output.patch
SUMS
sed '
s/^Release: 8%{?dist}$/Release: 8.el10_3.mcp1\nVendor: mcp-zuul\nPackager: mcp-zuul/
/^Patch18:/a Patch19: sqlite-3.46.1-CVE-2026-159452.patch\nPatch20: sqlite-3.46.1-notify-test.patch\nPatch21: sqlite-3.46.1-test-output.patch
/^%patch -P 18 -p1$/a echo "5a2982d09c699f3b08e969b3f65b53e3c2cc5811dfb7b93e272c5c5d941bd1d0  ext/fts5/fts5_index.c" | sha256sum -c -\n%patch -P 19 -p1 -F 0\necho "0cf00b145e057acbb2c4da6e4881b0c365f9e4a343fa1a49ebb55c4339f01edc  ext/fts5/fts5_index.c" | sha256sum -c -\necho "42c5fa43fd34ae5f90219306e6b1c2f435b2b0bdf85d4a1352e1f9d498e863f6  src/test_thread.c" | sha256sum -c -\n%patch -P 20 -p1 -F 0\necho "4ef95989e4b3b371c484e0365f6f694f4b320315d8cf9c751f155de0b9791f08  src/test_thread.c" | sha256sum -c -\necho "5c4c2881737e9b5d488ad453be74630bc8209d3ee5cf1492dc08a9a1f6166aa7  test/tester.tcl" | sha256sum -c -\n%patch -P 21 -p1 -F 0\necho "d6dac8259736c594be24bca3e18927f577a012a9f30081fd142a9dc2584b8aec  test/tester.tcl" | sha256sum -c -
/^%changelog$/a * Wed Dec 30 2026 mcp-zuul - 3.46.1-8.el10_3.mcp1\n- Backport upstream SQLite d24f3115a8bd for CVE-2026-159452.\n- Recheck the condition after each wake in the Tcl test fixture.\n- Format the VCheck P4 operand as a label in the Tcl diagnostic output.\n
' sqlite.spec > /build/SPECS/sqlite.spec
rpmbuild --define '_topdir /build' -ba /build/SPECS/sqlite.spec
arch=$(rpm --eval '%{_arch}')
release=3.46.1-8.el10_3.mcp1
pkg="/build/RPMS/$arch/sqlite-libs-$release.$arch.rpm"
test "$(rpm -qp --qf '%{NAME} %{VERSION}-%{RELEASE} %{ARCH} %{SOURCERPM} %{VENDOR}' "$pkg")" = \
    "sqlite-libs $release $arch sqlite-$release.src.rpm mcp-zuul"
cp "$pkg" /build/sqlite-libs.rpm

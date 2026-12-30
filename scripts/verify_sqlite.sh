#!/bin/bash
# Run without network access in the unprivileged RPM build stage. Use the
# signed library from the runtime as our ABI and feature reference.
set -euo pipefail
cd /build
rpm2cpio sqlite-libs.rpm | cpio -id --quiet --no-absolute-filenames
ln -s usr/lib64/libsqlite3.so.0.8.6 libsqlite3.so
readelf -dW libsqlite3.so > dynamic.txt
grep -F 'Library soname: [libsqlite3.so.0]' dynamic.txt
grep -w BIND_NOW dynamic.txt
readelf -lW libsqlite3.so > segments.txt
grep -w GNU_RELRO segments.txt
grep -E 'GNU_STACK .* RW ' segments.txt

sqlite_exports() {
    nm -D --defined-only --format=posix "$1" > symbols.txt
    awk '{print $1, $2}' symbols.txt | LC_ALL=C sort
}
sqlite_exports /vendor/libsqlite3.so.0 > vendor.abi
sqlite_exports ./libsqlite3.so > patched.abi
test -s vendor.abi
diff -u vendor.abi patched.abi

# Compare the two libraries actually mapped by Python. A loader fallback
# to the system copy would make the option comparison meaningless.
options='
import sqlite3
import sys
from pathlib import Path

library = Path(sys.argv[1]).resolve(strict=True)
assert str(library) in Path("/proc/self/maps").read_text().split(), library
print(sorted(sqlite3.connect(":memory:").execute("PRAGMA compile_options")))
'
LD_LIBRARY_PATH=/vendor python3 -I -c "$options" /vendor/libsqlite3.so.0 > vendor.options
ln -s libsqlite3.so libsqlite3.so.0
LD_LIBRARY_PATH="$PWD" python3 -I -c "$options" ./libsqlite3.so > patched.options
diff -u vendor.options patched.options
sha256sum libsqlite3.so > library.sum
cut -d ' ' -f 1 library.sum > /build/sqlite.sha256

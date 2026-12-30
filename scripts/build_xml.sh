#!/bin/bash
# Private CPython extensions for the service venv. Run offline in the XML stage.
set -euo pipefail
test "$(python3 -I -c 'import platform; print(platform.python_version())')" = 3.12.16
tar -xzf python.tgz --strip-components=1 Python-3.12.16/Modules Python-3.12.16/LICENSE
mkdir upstream
tar -xzf expat.tgz --strip-components=1 -C upstream
bash proof/verify.sh upstream 6ac34cceb359b2db1fd7296cec09c097896cb4b5
mv upstream/expat expat
out=/opt/venv/lib/mcp-zuul-xml
site=$(/opt/venv/bin/python -I -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
mkdir -p "$out"
cp LICENSE expat/COPYING "$out/"
# Linux glibc on little-endian x86-64 and AArch64. Preserve DTD/namespace
# support for defusedxml while using glibc's arc4random_buf for parser entropy.
cat > expat_config.h <<'CONFIG'
#define BYTEORDER 1234
#define HAVE_ARC4RANDOM_BUF 1
#define XML_CONTEXT_BYTES 1024
#define XML_DTD 1
#define XML_GE 1
#define XML_NS 1
CONFIG
# Follow upstream Expat build flags for safe optimization (libexpat #1495).
flags=(-O2 -DNDEBUG -fno-strict-aliasing -fPIC -shared -fstack-protector-strong -D_FORTIFY_SOURCE=3
       "-Wl,-z,relro,-z,now,-z,noexecstack")
case "$(uname -m)" in
    x86_64) flags+=(-fcf-protection=full) ;;
    aarch64) flags+=(-mbranch-protection=standard) ;;
    *) exit 1 ;;
esac
# Use the exact upstream VERSION filename as a private SONAME. Using just
# libexpat.so.1 risks resolving an already loaded system copy instead.
gcc "${flags[@]}" -I. -Iexpat/lib expat/lib/xcs.c expat/lib/random_arc4random_buf.c \
    expat/lib/xmlparse.c expat/lib/xmlrole.c expat/lib/xmltok.c \
    -Wl,-z,defs,-soname,libexpat.so.1.15.0 -o "$out/libexpat.so.1.15.0"
for module in pyexpat _elementtree; do
    gcc "${flags[@]}" -I. -Iexpat/lib -I/usr/include/python3.12 -I/usr/include/python3.12/internal \
        "Modules/$module.c" "$out/libexpat.so.1.15.0" "-Wl,-rpath,\$ORIGIN" -o "$out/$module.so"
done
nm -D "$out/pyexpat.so" | grep -w XML_SetHashSalt16Bytes
printf "import sys; sys.path.insert(0, '%s')\n" "$out" > "$site/mcp_zuul_xml.pth"
cp /xml/xml-components.cdx.json "$out/"
/opt/venv/bin/python -I - <<'PY'
from pathlib import Path
import _elementtree, pyexpat
from defusedxml import ElementTree
root = Path("/opt/venv/lib/mcp-zuul-xml")
assert pyexpat.version_info == (2, 12, 0)
assert all(Path(m.__file__).parent == root for m in (pyexpat, _elementtree))
assert ElementTree.fromstring(b"<testsuite/>").tag == "testsuite"
assert str(root / "libexpat.so.1.15.0") in Path("/proc/self/maps").read_text().split()
PY

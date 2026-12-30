"""Exercise the wheel's console script with only its runtime dependencies installed."""

import asyncio
import json
import sys
import sysconfig
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters, stdio_client


async def serve_tenants(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer the one expected Zuul request over loopback."""
    try:
        request = await reader.readuntil(b"\r\n\r\n")
        if request.startswith(b"GET /api/tenants "):
            writer.write(
                b'HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n[{"name":"local"}]'
            )
        else:
            writer.write(b"HTTP/1.0 404 Not Found\r\n\r\n")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def check_server(session: ClientSession) -> None:
    info = (await session.initialize()).server_info
    assert info.name == "zuul-ci" and info.version == version("mcp-zuul"), info

    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    writes = {"enqueue", "dequeue", "promote", "reenqueue_buildset"}
    assert not (exposed := writes.intersection(tools)), f"Write tools enabled by default: {exposed}"

    # Autohold tools remain discoverable, but the server must refuse both writes.
    for name, args in (
        ("autohold_create", {"project": "example/repo", "job": "example"}),
        ("autohold_delete", {"autohold_id": "1"}),
    ):
        assert tools[name].annotations.read_only_hint is False
        denied = await session.call_tool(name, {"tenant": "local", **args})
        assert "Write operations disabled" in json.loads(denied.content[0].text)["error"], denied

    log = tools["get_build_log"]
    properties = log.input_schema["properties"]
    assert properties["grep"]["type"] == "string"
    assert properties["context"]["type"] == "integer"
    assert log.annotations and log.annotations.read_only_hint is True
    assert log.annotations.destructive_hint is False

    result = await session.call_tool("list_tenants", {})
    assert not result.is_error and result.content[0].type == "text", result
    assert json.loads(result.content[0].text)[0]["name"] == "local", result
    print(f"{info.name} {info.version} passed stdio smoke test ({len(tools)} tools)")


async def main() -> None:
    async with (
        asyncio.timeout(30),
        await asyncio.start_server(serve_tenants, "127.0.0.1", 0) as api,
    ):
        port = api.sockets[0].getsockname()[1]
        with TemporaryDirectory() as cwd:
            server = StdioServerParameters(
                command=str(Path(sysconfig.get_path("scripts")) / "mcp-zuul"),
                args=[],
                cwd=cwd,
                env={"ZUUL_URL": f"http://127.0.0.1:{port}", "MCP_TRANSPORT": "stdio"},
            )
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await check_server(session)


async def check_container_sqlite() -> None:
    """Exercise the library loaded by CPython, including the SDK's OAuth dependency."""
    import hashlib
    import secrets
    import sqlite3
    from contextlib import closing

    from mcp.client.oauth import FileOAuthStore, StoreKey

    library = Path("/usr/lib64/libsqlite3.so.0").resolve(strict=True)
    receipt = Path("/usr/share/mcp-zuul/sqlite.sha256").read_text().strip()
    assert hashlib.sha256(library.read_bytes()).hexdigest() == receipt, "Unexpected SQLite build"
    mapped = Path("/proc/self/maps").read_text().split()
    assert str(library) in mapped, "Python loaded another SQLite"

    with TemporaryDirectory() as directory:
        store = FileOAuthStore(directory, encryption_key=secrets.token_bytes(32))
        key = StoreKey(kind="pending_authorization", id="offline-test")
        assert await store.compare_and_set(key, None, "local", 60)
        assert await store.get(key) == "local"
        assert await store.compare_and_set(key, "local", None, None)
        assert await store.get(key) is None

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE logs USING fts5(message)")
        db.execute("INSERT INTO logs VALUES (?)", ("Zuul check",))
        for query in ("zuul", "zuu*", "NEAR(zuul check)"):
            matches = db.execute("SELECT message FROM logs WHERE logs MATCH ?", (query,))
            assert matches.fetchall() == [("Zuul check",)], query
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        # Column-filter a position list that spans multiple FTS5 pages.
        db.execute("CREATE VIRTUAL TABLE jobs USING fts5(name, details)")
        db.execute("INSERT INTO jobs VALUES (?, ?)", ("check", "task " * 12000))
        for query, count in (("details:task", 1), ("name:task", 0)):
            result = db.execute("SELECT count(*) FROM jobs WHERE jobs MATCH ?", (query,))
            assert result.fetchone() == (count,)


def check_container() -> None:
    """Check runtime libraries and privileges without requesting a Kerberos ticket."""
    import os
    import pyexpat
    import ssl
    from shutil import which

    import gssapi
    from defusedxml import ElementTree

    asyncio.run(check_container_sqlite())
    assert sys.version_info[:3] == (3, 12, 16), "Review the pinned XML extensions"
    assert pyexpat.version_info == (2, 12, 0)
    assert Path(pyexpat.__file__).parent == Path(sys.prefix, "lib", "mcp-zuul-xml")
    assert ElementTree.fromstring(b"<testsuite/>").tag == "testsuite"
    assert os.getuid() == os.getgid() == 10001
    assert not os.access(sys.prefix, os.W_OK), "Service user can modify the Python environment"
    forbidden = ("sh", "bash", "busybox", "apk", "rpm", "dnf", "microdnf", "yum", "gcc", "uv")
    assert all(which(cmd) is None for cmd in forbidden)
    for daemon in ("krb5kdc", "kadmind"):
        assert not Path("/usr/sbin", daemon).exists()
    assert ssl.create_default_context().get_ca_certs(), "No trusted CA certificates"
    assert gssapi.MechType.kerberos in gssapi.raw.indicate_mechs(), "No Kerberos mechanism"


if __name__ == "__main__":
    if sys.argv[1:] in (["--container"], ["--container-libraries"]):
        check_container()
    if sys.argv[1:] != ["--container-libraries"]:
        asyncio.run(main())

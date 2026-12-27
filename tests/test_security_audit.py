from __future__ import annotations

import asyncio
import gzip
import os
import sys
from typing import TYPE_CHECKING

import pytest
from django.test import override_settings

from servestatic import ServeStatic, ServeStaticASGI, responders
from servestatic.cli import main as cli_main
from servestatic.middleware import ServeStaticMiddleware
from servestatic.responders import MissingFileError
from servestatic.utils import AsyncFile, scantree

if TYPE_CHECKING:
    from pathlib import Path


def _wsgi_call(app, path: str, method: str = "GET", headers: dict[str, str] | None = None, query: str = ""):
    environ: dict[str, object] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
    }
    for key, value in (headers or {}).items():
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    captured: dict[str, object] = {}

    def start_response(status, response_headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = list(response_headers)

    result = app(environ, start_response)
    try:
        body = b"".join(result)
    finally:
        if hasattr(result, "close"):
            result.close()
    return captured["status"], captured["headers"], body


async def _asgi_call(
    app,
    path: str,
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
    extensions: dict[str, object] | None = None,
):
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "headers": headers or [],
    }
    if extensions is not None:
        scope["extensions"] = extensions
    events: list[dict[str, object]] = []

    async def receive():  # noqa: RUF029
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):  # noqa: RUF029
        events.append(event)

    await app(scope, receive, send)
    start = next(e for e in events if e["type"] == "http.response.start")
    body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")
    return start["status"], start["headers"], body


def test_nested_root_compressed_variant_symlink_escape_blocked(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    outer = tmp_path / "site"
    inner = outer / "public"
    inner.mkdir(parents=True)
    secret = outer / "secret.gz"
    secret.write_bytes(gzip.compress(b"TOP-SECRET-OUTER"))
    (inner / "app.js").write_bytes(b"console.log('public');")
    (inner / "app.js.gz").symlink_to(secret)

    wsgi_app = ServeStatic(None, autorefresh=True, allow_unsafe_symlinks=False)
    wsgi_app.add_files(inner, prefix="/public/")
    wsgi_app.add_files(outer, prefix="/internal/")

    status, headers, body = _wsgi_call(wsgi_app, "/public/app.js", headers={"Accept-Encoding": "gzip"})
    assert status == "200 OK"
    assert dict(headers).get("Content-Encoding") is None
    assert body == b"console.log('public');"

    asgi_app = ServeStaticASGI(None, autorefresh=True, allow_unsafe_symlinks=False)
    asgi_app.add_files(inner, prefix="/public/")
    asgi_app.add_files(outer, prefix="/internal/")

    asgi_status, asgi_headers, asgi_body = asyncio.run(
        _asgi_call(asgi_app, "/public/app.js", headers=[(b"accept-encoding", b"gzip")])
    )
    assert asgi_status == 200
    assert dict(asgi_headers).get(b"content-encoding") is None
    assert asgi_body == b"console.log('public');"


def test_nested_root_index_file_symlink_escape_blocked(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    outer = tmp_path / "site"
    inner = outer / "public"
    (inner / "sub").mkdir(parents=True)
    secret = outer / "secret.html"
    secret.write_bytes(b"TOP-SECRET-INDEX")
    (inner / "sub" / "index.html").symlink_to(secret)
    (inner / "index.html").symlink_to(secret)

    app = ServeStatic(None, autorefresh=True, index_file=True, allow_unsafe_symlinks=False)
    app.add_files(inner, prefix="/public/")
    app.add_files(outer, prefix="/internal/")

    for url in ("/public/sub/", "/public/sub", "/public/sub/index.html", "/public/", "/public"):
        status, _, body = _wsgi_call(app, url)
        assert status == "404 Not Found", f"unexpected status {status} for {url}"
        assert b"TOP-SECRET-INDEX" not in body

    with pytest.raises(MissingFileError):
        app.find_file_at_path(str(inner / "sub" / "index.html"), "/public/sub/index.html", root=str(inner))


def test_nested_root_same_prefix_picks_deepest_root(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    outer = tmp_path / "site"
    inner = outer / "public"
    inner.mkdir(parents=True)
    secret = outer / "secret.gz"
    secret.write_bytes(gzip.compress(b"OUTER-SECRET"))
    (inner / "app.js").write_bytes(b"public")
    (inner / "app.js.gz").symlink_to(secret)

    app = ServeStatic(None, autorefresh=True, allow_unsafe_symlinks=False)
    app.add_files(inner, prefix="/static/")
    app.add_files(outer, prefix="/static/")

    # When both outer and inner match the same prefix, the deepest root (inner) wins.
    resolved_root = app._find_root_for_path(str(inner / "app.js"), url="/static/app.js")
    assert resolved_root is not None
    assert os.path.realpath(resolved_root) == os.path.realpath(inner)


def test_url_is_canonical_rejects_nul_byte_even_with_unsafe_symlinks(tmp_path: Path):
    (tmp_path / "app.js").write_bytes(b"ok")
    assert ServeStatic.url_is_canonical("/static/app.js\x00.txt") is False
    app = ServeStatic(None, root=tmp_path, prefix="/static/", autorefresh=True, allow_unsafe_symlinks=True)
    assert app.find_file("/static/app.js\x00.txt") is None


def test_is_compressed_variant_case_insensitive(tmp_path: Path):
    base = tmp_path / "app.js"
    base.write_bytes(b"console.log(1);")
    cache = {str(base): os.stat(base)}
    for suffix in (".GZ", ".Gz", ".BR", ".ZSTD"):
        assert ServeStatic.is_compressed_variant(f"{base}{suffix}") is True
        assert ServeStatic.is_compressed_variant(f"{base}{suffix}", stat_cache=cache) is True


def test_parse_http_date_overflow_and_length_cap(tmp_path: Path):
    overflow_date = "Fri, 31 Dec 9999 23:59:59 -0100"
    assert responders._parse_http_date(overflow_date) is None
    assert responders._parse_http_date("Fri, 31 Dec 9999 23:59:59 -2359") is None
    assert responders._parse_http_date("Mon, 01 Jan 1970 00:00:00 " + "A" * 300) is None

    (tmp_path / "app.js").write_bytes(b"console.log(1);")
    wsgi_app = ServeStatic(None, root=tmp_path, prefix="/static/")
    asgi_app = ServeStaticASGI(None, root=tmp_path, prefix="/static/")

    status_ims, _, body_ims = _wsgi_call(wsgi_app, "/static/app.js", headers={"If-Modified-Since": overflow_date})
    assert status_ims == "200 OK"
    assert body_ims == b"console.log(1);"

    status_ir, _, body_ir = _wsgi_call(
        wsgi_app,
        "/static/app.js",
        headers={"Range": "bytes=0-3", "If-Range": overflow_date},
    )
    assert status_ir == "200 OK"
    assert body_ir == b"console.log(1);"

    asgi_status, _, asgi_body = asyncio.run(
        _asgi_call(
            asgi_app,
            "/static/app.js",
            headers=[(b"if-modified-since", overflow_date.encode("latin-1"))],
        )
    )
    assert asgi_status == 200
    assert asgi_body == b"console.log(1);"


def test_scantree_skips_parent_cycles_and_outside_symlink_dirs(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"SECRET")

    root = tmp_path / "static"
    (root / "sub").mkdir(parents=True)
    (root / "ok.txt").write_bytes(b"ok")
    (root / "sub" / "nested.txt").write_bytes(b"nested")
    # Two parent-directory symlinks would cause exponential traversal without cycle tracking.
    (root / "a").symlink_to("..")
    (root / "b").symlink_to("..")
    # Non-cyclic intra-root alias should still be traversed.
    (root / "alias").symlink_to(root / "sub")
    # Symlink to outside directory should not be traversed when allow_unsafe_symlinks=False.
    (root / "escape").symlink_to(outside)

    # Direct scantree stops cycles cleanly.
    scanned = dict(scantree(root))
    assert str(root / "ok.txt") in scanned
    assert str(root / "alias" / "nested.txt") in scanned

    # Startup scan with allow_unsafe_symlinks=False skips outside dir without descending.
    descended: list[str] = []
    orig_scandir = os.scandir

    def tracking_scandir(path):
        descended.append(str(path))
        return orig_scandir(path)

    app = ServeStatic(None, autorefresh=False, allow_unsafe_symlinks=False)
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(os, "scandir", tracking_scandir)
        app.add_files(root, prefix="/static/")
    finally:
        monkeypatch.undo()

    assert "/static/ok.txt" in app.files
    assert "/static/alias/nested.txt" in app.files
    assert "/static/escape/secret.txt" not in app.files
    assert not any(path.endswith("escape") for path in descended)


def test_django_middleware_no_double_decoding_and_prefixed_dirs(tmp_path: Path):
    prefixed_dir = tmp_path / "prefixed"
    prefixed_dir.mkdir()
    (prefixed_dir / "scoped.txt").write_text("SCOPED", encoding="utf-8")

    normal_dir = tmp_path / "normal"
    normal_dir.mkdir()
    (normal_dir / "ok.txt").write_text("OK", encoding="utf-8")

    async def dummy_get_response(_request):  # noqa: RUF029
        return None

    with override_settings(
        DEBUG=True,
        STATIC_URL="/static/",
        STATICFILES_DIRS=[("sub", str(prefixed_dir)), str(normal_dir)],
        STATIC_ROOT=str(tmp_path / "collected"),
    ):
        mw = ServeStaticMiddleware(dummy_get_response)
        assert mw.find_file("/static/%2e%2e/secret.txt") is None
        assert mw.find_file("/static/sub/%2e%2e/%2e%2e/secret.txt") is None
        assert mw.find_file("/static/ok%2etxt") is None
        assert mw.find_file("/static/scoped.txt") is None
        assert mw.find_file("/static/sub/scoped.txt") is not None
        assert mw.find_file("/static/ok.txt") is not None
        # Direct candidate_paths_for_url suppresses SuspiciousFileOperation.
        assert list(mw.candidate_paths_for_url("/static/../secret.txt")) == []


def test_asgi_closes_file_on_response_start_error(tmp_path: Path, monkeypatch):
    file_path = tmp_path / "a.txt"
    file_path.write_bytes(b"hello")
    app = ServeStaticASGI(None, root=tmp_path)

    async def receive():  # noqa: RUF029
        return {"type": "http.request", "body": b"", "more_body": False}

    async def failing_start_send(event):  # noqa: RUF029
        if event["type"] == "http.response.start":
            msg = "client disconnected before start"
            raise ConnectionResetError(msg)

    # 1. zerocopysend (sync file object) closed when http.response.start fails
    opened_sync = []
    real_open = open

    def tracking_open(path, *args, **kwargs):
        f = real_open(path, *args, **kwargs)
        if str(path) == str(file_path):
            opened_sync.append(f)
        return f

    monkeypatch.setattr("builtins.open", tracking_open)
    with pytest.raises(ConnectionResetError):
        asyncio.run(
            app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/a.txt",
                    "query_string": b"",
                    "headers": [],
                    "extensions": {"http.response.zerocopysend": {}},
                },
                receive,
                failing_start_send,
            )
        )
    assert len(opened_sync) == 1
    assert opened_sync[0].closed is True

    # 2. AsyncFile closed when http.response.start fails
    created_async: list[AsyncFile] = []
    orig_init = AsyncFile.__init__

    def tracking_async_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created_async.append(self)

    monkeypatch.setattr(AsyncFile, "__init__", tracking_async_init)
    with pytest.raises(ConnectionResetError):
        asyncio.run(
            app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/a.txt",
                    "query_string": b"",
                    "headers": [],
                },
                receive,
                failing_start_send,
            )
        )
    assert len(created_async) == 1
    assert created_async[0].closed is True
    assert created_async[0]._executor_shutdown is True

    # 3. HEAD request (response.file is None) re-raises cleanly
    with pytest.raises(ConnectionResetError):
        asyncio.run(
            app(
                {
                    "type": "http",
                    "method": "HEAD",
                    "path": "/a.txt",
                    "query_string": b"",
                    "headers": [],
                },
                receive,
                failing_start_send,
            )
        )


def test_cli_rejects_clear_when_src_inside_dest(tmp_path: Path):
    dest = tmp_path / "out"
    src = dest / "src"
    src.mkdir(parents=True)
    keep_file = src / "keep.txt"
    keep_file.write_text("important", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--clear", "--compress", str(src), str(dest)])

    assert exc_info.value.code == 2
    assert keep_file.exists()

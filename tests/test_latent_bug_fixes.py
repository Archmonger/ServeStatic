from __future__ import annotations

import asyncio
import gzip
import json
import os
import stat
import sys
from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import trio
from django.core.checks import run_checks
from django.test import RequestFactory, override_settings

from servestatic import ServeStatic, ServeStaticASGI
from servestatic.asgi import NotFoundASGI
from servestatic.cli import main as cli_main
from servestatic.compress import Compressor
from servestatic.compress import main as compress_main
from servestatic.manifest_hash import ManifestHashGenerator
from servestatic.media_types import MediaTypes
from servestatic.middleware import AsyncServeStaticFileResponse, ServeStaticMiddleware
from servestatic.responders import AsyncSlicedFile, MissingFileError, Redirect, StaticFile
from servestatic.runserver_nostatic.apps import ServeStaticRunserverNoStaticAliasConfig
from servestatic.storage import CompressedManifestStaticFilesStorage, CompressedStaticFilesStorage
from servestatic.utils import AsyncFile, AsyncFileIterator, AsyncToSyncIterator, parse_accept_encoding, scantree
from servestatic.wsgi import FileServerWSGI, NotFoundWSGI

if TYPE_CHECKING:
    from pathlib import Path


class _CustomServeStaticMiddleware(ServeStaticMiddleware):
    pass


# --- Helper for running WSGI/ASGI apps directly ---


def _wsgi_call(app, path: str, method: str = "GET", headers: dict[str, str] | None = None, query: str = ""):
    environ: dict[str, object] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
    }
    for k, v in (headers or {}).items():
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    captured: dict[str, object] = {}

    def start_response(status, response_headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = list(response_headers)

    body_iter = app(environ, start_response)
    try:
        body = b"".join(body_iter)
    finally:
        close = getattr(body_iter, "close", None)
        if close is not None:
            close()
    return captured["status"], captured["headers"], body


async def _asgi_call(
    app,
    path: str,
    *,
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
    root_path: str = "",
    extensions: dict[str, object] | None = None,
):
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "root_path": root_path,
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


# --- 1. Core routing, utils, media_types ---


@pytest.mark.parametrize("autorefresh", [False, True])
def test_compressed_variant_symlink_outside_root_blocked(tmp_path: Path, autorefresh: bool):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    secret = tmp_path / "secret.gz"
    secret.write_bytes(gzip.compress(b"TOP-SECRET"))
    root = tmp_path / "root"
    root.mkdir()
    (root / "app.txt").write_bytes(b"public-content")
    (root / "app.txt.gz").symlink_to(secret)

    app = ServeStatic(None, root=root, autorefresh=autorefresh, allow_unsafe_symlinks=False)
    status, headers, body = _wsgi_call(app, "/app.txt", headers={"Accept-Encoding": "gzip"})
    assert status == "200 OK"
    assert dict(headers).get("Content-Encoding") is None
    assert body == b"public-content"


def test_index_file_symlink_outside_root_blocked_autorefresh(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    secret = tmp_path / "secret.html"
    secret.write_bytes(b"SECRET-INDEX")
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "index.html").symlink_to(secret)

    app = ServeStatic(None, root=root, index_file=True, autorefresh=True, allow_unsafe_symlinks=False)
    status_slash, _, _ = _wsgi_call(app, "/sub/")
    status_noslash, _, _ = _wsgi_call(app, "/sub")
    assert status_slash == "404 Not Found"
    assert status_noslash == "404 Not Found"


def test_double_slash_url_rejected_as_non_canonical(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_bytes(b"ok")
    app = ServeStatic(None, root=root, autorefresh=True)
    assert app.url_is_canonical("//etc/passwd") is False
    status, _, _ = _wsgi_call(app, f"//{root.as_posix().lstrip('/')}/a.txt")
    assert status == "404 Not Found"


def test_root_index_does_not_register_empty_key(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "index.html").write_bytes(b"home")
    app = ServeStatic(None, root=root, index_file=True, autorefresh=False)
    assert "" not in app.files
    assert "/" in app.files


def test_prefix_root_redirects_in_autorefresh(tmp_path: Path):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "index.html").write_bytes(b"docs")
    app = ServeStatic(None, root=root, prefix="/docs/", index_file=True, autorefresh=True)
    status, headers, _ = _wsgi_call(app, "/docs")
    assert status == "302 Found"
    assert dict(headers)["Location"] == "docs/"


def test_insert_directory_readd_promotes_precedence(tmp_path: Path):
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "f.txt").write_bytes(b"from-A")
    (dir_b / "f.txt").write_bytes(b"from-B")

    app = ServeStatic(None, autorefresh=True)
    app.add_files(dir_a)
    app.add_files(dir_b)
    app.add_files(dir_a)
    status, _, body = _wsgi_call(app, "/f.txt")
    assert status == "200 OK"
    assert body == b"from-A"


def test_find_root_for_path_returns_none_when_unmatched(tmp_path: Path):
    app = ServeStatic(None, root=tmp_path, autorefresh=True)
    assert app._find_root_for_path("/nonexistent/unrelated/path.txt") is None


def test_scantree_skips_broken_and_looping_symlinks(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")
    (tmp_path / "good.txt").write_bytes(b"ok")
    (tmp_path / "broken.txt").symlink_to(tmp_path / "does_not_exist")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    found = dict(scantree(tmp_path))
    assert str(tmp_path / "good.txt") in found
    assert str(tmp_path / "broken.txt") not in found
    assert str(tmp_path / "loop") not in found


def test_parse_accept_encoding_rejects_invalid_qvalues_and_empty_coding():
    assert dict(parse_accept_encoding(";q=0.5")) == {}
    assert dict(parse_accept_encoding("gzip;q=+0.5")) == {}
    assert dict(parse_accept_encoding("gzip;q= 0.5")) == {}
    assert dict(parse_accept_encoding("gzip;q=1e-1")) == {}
    assert dict(parse_accept_encoding("gzip;q=0.5_0")) == {}
    assert dict(parse_accept_encoding("gzip;q=0.1234")) == {}
    assert dict(parse_accept_encoding("gzip;q=0.5, br;q=1.000")) == {"gzip": 0.5, "br": 1.0}


def test_async_to_sync_iterator_closes_generator_on_early_stop(tmp_path: Path):
    f = tmp_path / "big.bin"
    f.write_bytes(b"x" * 32768)
    af = AsyncFile(f, "rb")
    it = iter(AsyncToSyncIterator(AsyncFileIterator(af)))
    chunk = next(it)
    assert len(chunk) > 0
    it.close()
    assert af.closed is True
    assert af.file_obj is None

    # Also cover an AsyncIterable without an aclose() method
    class SimpleAsyncIter:
        def __init__(self) -> None:
            self.done = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if self.done:
                raise StopAsyncIteration
            self.done = True
            return b"hi"

    assert list(AsyncToSyncIterator(SimpleAsyncIter())) == [b"hi"]

    # Also cover early close when called from inside a running asyncio loop
    async def run_inside_loop():
        await asyncio.sleep(0)
        af_in_loop = AsyncFile(f, "rb")
        it_in_loop = iter(AsyncToSyncIterator(AsyncFileIterator(af_in_loop)))
        next(it_in_loop)
        it_in_loop.close()
        assert af_in_loop.closed is True

    asyncio.run(run_inside_loop())


def test_async_to_sync_iterator_cleanup_runs_when_aclose_raises_baseexception(monkeypatch):
    created_loops = []
    real_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop():
        loop = real_new_event_loop()
        created_loops.append(loop)
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", tracking_new_event_loop)

    class FailingCloseAsyncIter:
        def __init__(self) -> None:
            self.sent = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return b"hi"

        async def aclose(self) -> None:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        list(AsyncToSyncIterator(FailingCloseAsyncIter()))

    assert len(created_loops) == 1
    assert created_loops[0].is_closed()


def test_async_file_double_close_and_cross_loop_and_trio_cancel(tmp_path: Path):
    f = tmp_path / "data.bin"
    f.write_bytes(b"hello world")

    # Cross asyncio.run() loops + idempotent close
    af = AsyncFile(f, "rb")
    assert asyncio.run(af.read(5)) == b"hello"
    assert asyncio.run(af.read(6)) == b" world"
    asyncio.run(af.close())
    asyncio.run(af.close())  # must not crash
    assert af.closed is True

    # Sync _close_sync with an open file_obj
    af2 = AsyncFile(f, "rb")
    assert asyncio.run(af2.read(2)) == b"he"
    assert af2.file_obj is not None
    af2._close_sync()
    assert af2.closed is True
    assert af2.file_obj is None

    # Trio cancel during close must still close the fd
    async def trio_cancel_close():
        af3 = AsyncFile(f, "rb")
        await af3.read(5)
        raw_file = af3.file_obj
        assert raw_file is not None
        with trio.CancelScope() as scope:
            scope.cancel()
            await af3.close()
        assert raw_file.closed is True
        assert af3.closed is True

    trio.run(trio_cancel_close)


def test_media_types_extra_types_case_insensitive():
    mt = MediaTypes(extra_types={"README": "text/plain", ".FOO": "application/x-foo"})
    assert mt.get_type("README") == "text/plain"
    assert mt.get_type("readme") == "text/plain"
    assert mt.get_type("file.foo") == "application/x-foo"
    assert mt.get_type("file.FOO") == "application/x-foo"


# --- 2. Responders ---


def test_suffix_range_zero_and_invalid_ranges(tmp_path: Path):
    f = tmp_path / "ten.txt"
    f.write_bytes(b"0123456789")
    app = ServeStatic(None, root=tmp_path)

    status, headers, body = _wsgi_call(app, "/ten.txt", headers={"Range": "bytes=-0"})
    assert status.startswith("416 ")
    assert dict(headers)["Content-Range"] == "bytes */10"
    assert body == b""

    # Open-ended range bytes=5-
    status_open, headers_open, body_open = _wsgi_call(app, "/ten.txt", headers={"Range": "bytes=5-"})
    assert status_open == "206 Partial Content"
    assert dict(headers_open)["Content-Range"] == "bytes 5-9/10"
    assert body_open == b"56789"

    for bad_range in ("bytes=--5", "bytes=+0-+5", "bytes=0--5", "bytes=0_0-0_5", "bytes=\u0660-\u0665", "bytes=-"):
        status, _, body = _wsgi_call(app, "/ten.txt", headers={"Range": bad_range})
        assert status == "200 OK", f"Expected 200 for {bad_range!r}, got {status}"
        assert body == b"0123456789"


def test_vary_header_merged_for_compressed_variants(tmp_path: Path):
    f = tmp_path / "style.css"
    f.write_bytes(b"body { color: red; }\n" * 50)
    (tmp_path / "style.css.gz").write_bytes(gzip.compress(f.read_bytes()))

    def add_vary_origin(headers, path, url):
        headers["Vary"] = "Origin"

    app = ServeStatic(None, root=tmp_path, add_headers_function=add_vary_origin)
    status, headers, _ = _wsgi_call(app, "/style.css")
    assert status == "200 OK"
    assert dict(headers)["Vary"] == "Origin, Accept-Encoding"

    # Existing Accept-Encoding should not be duplicated
    def add_vary_ae(headers, path, url):
        headers["Vary"] = "Origin, Accept-Encoding"

    app2 = ServeStatic(None, root=tmp_path, add_headers_function=add_vary_ae)
    _, headers2, _ = _wsgi_call(app2, "/style.css")
    assert dict(headers2)["Vary"] == "Origin, Accept-Encoding"


def test_distinct_strong_etag_per_encoding_and_if_range(tmp_path: Path):
    f = tmp_path / "app.css"
    raw = b"body { background: white; }\n" * 50
    f.write_bytes(raw)
    (tmp_path / "app.css.gz").write_bytes(gzip.compress(raw))

    app = ServeStatic(None, root=tmp_path)
    _, h_id, _ = _wsgi_call(app, "/app.css", headers={"Accept-Encoding": "identity"})
    _, h_gz, _ = _wsgi_call(app, "/app.css", headers={"Accept-Encoding": "gzip"})
    etag_id = dict(h_id)["ETag"]
    etag_gz = dict(h_gz)["ETag"]
    assert etag_gz != etag_id
    assert etag_gz.endswith('-gzip"')

    # 304 with gzip ETag on gzip request (sync & async)
    status_304, h_304, _ = _wsgi_call(app, "/app.css", headers={"Accept-Encoding": "gzip", "If-None-Match": etag_gz})
    assert status_304 == "304 Not Modified"
    assert dict(h_304)["ETag"] == etag_gz

    asgi_app = ServeStaticASGI(None, root=tmp_path)
    status_a304, ha_304, _ = asyncio.run(
        _asgi_call(
            asgi_app,
            "/app.css",
            headers=[(b"accept-encoding", b"gzip"), (b"if-none-match", etag_gz.encode("latin-1"))],
        )
    )
    assert status_a304 == 304
    assert dict(ha_304)[b"etag"] == etag_gz.encode("latin-1")

    # 304 with identity ETag on ASGI (hits cached self.not_modified_response)
    status_a304_id, _, _ = asyncio.run(
        _asgi_call(
            asgi_app,
            "/app.css",
            headers=[(b"accept-encoding", b"identity"), (b"if-none-match", etag_id.encode("latin-1"))],
        )
    )
    assert status_a304_id == 304

    # Unquoted custom ETag is not mutated for compressed variants
    app_custom = ServeStatic(
        None,
        root=tmp_path,
        add_headers_function=lambda h, _p, _u: h.__setitem__("ETag", "custom-etag"),
    )
    _, h_custom_gz, _ = _wsgi_call(app_custom, "/app.css", headers={"Accept-Encoding": "gzip"})
    assert dict(h_custom_gz)["ETag"] == "custom-etag"

    # If-Range with gzip ETag on identity request MUST return 200 full file, not 206
    status_ir, _, body_ir = _wsgi_call(
        app,
        "/app.css",
        headers={"Accept-Encoding": "identity", "Range": "bytes=0-10", "If-Range": etag_gz},
    )
    assert status_ir == "200 OK"
    assert body_ir == raw


def test_malformed_if_modified_since_ignored(tmp_path: Path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello")
    app = ServeStatic(None, root=tmp_path)
    status, _, _ = _wsgi_call(app, "/a.txt", headers={"If-Modified-Since": "Mon, 32 Dec 9999 23:59:59 GMT"})
    assert status == "200 OK"
    # Valid asctime date (naive datetime branch) in distant future returns 304
    status2, _, _ = _wsgi_call(app, "/a.txt", headers={"If-Modified-Since": "Sun Nov  6 08:49:37 2099"})
    assert status2 == "304 Not Modified"


def test_redirect_method_enforcement_and_query_sanitization():
    redir = Redirect("docs/")
    resp_post = redir.get_response("POST", {})
    assert resp_post.status == HTTPStatus.METHOD_NOT_ALLOWED

    resp_crlf = redir.get_response("GET", {"QUERY_STRING": "a=1\r\nSet-Cookie: injected=1"})
    loc = dict(resp_crlf.headers)["Location"]
    assert loc is not None
    assert "\r" not in loc
    assert "\n" not in loc

    resp_unicode = redir.get_response("GET", {"QUERY_STRING": "q=\u2713"})
    loc_u = dict(resp_unicode.headers)["Location"]
    assert loc_u == "docs/?q=%E2%9C%93"

    resp_fragment = redir.get_response("GET", {"QUERY_STRING": "x=1#frag"})
    assert dict(resp_fragment.headers)["Location"] == "docs/?x=1%23frag"

    resp_percent = redir.get_response("GET", {"QUERY_STRING": "a=%20%2F&b=%zz&c=[1]"})
    assert dict(resp_percent.headers)["Location"] == "docs/?a=%20%2F&b=%25zz&c=%5B1%5D"


# --- 3. ASGI / WSGI / Middleware ---


def test_asgi_duplicate_headers_root_path_underscores_and_not_found_head(tmp_path: Path):
    f = tmp_path / "app.css"
    raw = b"body { color: blue; }\n" * 50
    f.write_bytes(raw)
    (tmp_path / "app.css.gz").write_bytes(gzip.compress(raw))

    def add_underscore_header(headers, path, url):
        headers["X_Custom_Header"] = "val"

    app = ServeStaticASGI(None, root=tmp_path, add_headers_function=add_underscore_header)

    # Duplicate Accept-Encoding headers comma-joined + underscore response header preserved
    status, headers, _ = asyncio.run(
        _asgi_call(
            app,
            "/sub/app.css",
            root_path="/sub",
            headers=[(b"accept-encoding", b"gzip"), (b"accept-encoding", b"identity")],
        )
    )
    assert status == 200
    hmap = dict(headers)
    assert hmap[b"content-encoding"] == b"gzip"
    assert hmap[b"x_custom_header"] == b"val"

    # NotFoundASGI HEAD returns empty body
    status_nf, _, body_nf = asyncio.run(_asgi_call(NotFoundASGI(), "/missing", method="HEAD"))
    assert status_nf == 404
    assert body_nf == b""


def test_asgi_zerocopysend_closes_file_on_send_error(tmp_path: Path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello")
    app = ServeStaticASGI(None, root=tmp_path)
    opened_files = []

    async def failing_send(event):  # noqa: RUF029
        if event["type"] == "http.response.zerocopysend":
            opened_files.append(event["file"])
            msg = "client disconnected"
            raise ConnectionResetError(msg)

    async def receive():  # noqa: RUF029
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/a.txt",
        "query_string": b"",
        "headers": [],
        "extensions": {"http.response.zerocopysend": {}},
    }
    with pytest.raises(ConnectionResetError):
        asyncio.run(app(scope, receive, failing_send))
    assert len(opened_files) == 1
    assert opened_files[0].closed is True


def test_wsgi_closes_file_on_start_response_error_and_not_found_head(tmp_path: Path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"hello")
    sf = StaticFile(str(f), [])
    opened = []
    orig_get = sf.get_response

    class SpyStaticFile:
        def get_response(self, method, headers):
            resp = orig_get(method, headers)
            if resp.file is not None:
                opened.append(resp.file)
            return resp

    def bad_start_response(status, headers, exc_info=None):
        msg = "start_response failed"
        raise RuntimeError(msg)

    # GET (response.file is not None)
    with pytest.raises(RuntimeError, match="start_response failed"):
        FileServerWSGI(SpyStaticFile())({"REQUEST_METHOD": "GET"}, bad_start_response)  # type: ignore[arg-type]
    assert len(opened) == 1
    assert opened[0].closed is True

    # HEAD (response.file is None)
    with pytest.raises(RuntimeError, match="start_response failed"):
        FileServerWSGI(SpyStaticFile())({"REQUEST_METHOD": "HEAD"}, bad_start_response)  # type: ignore[arg-type]

    # NotFoundWSGI HEAD returns empty body
    status, _, body = _wsgi_call(NotFoundWSGI(), "/missing", method="HEAD")
    assert status == "404 Not Found"
    assert body == b""


def test_middleware_honors_injected_settings_and_closes_async_file_response(tmp_path: Path):
    async def dummy_get_response(request):  # noqa: RUF029
        return None

    injected = SimpleNamespace(
        DEBUG=True,
        STATIC_URL="/static/",
        STATIC_ROOT=str(tmp_path),
        INSTALLED_APPS=["servestatic"],
        SERVESTATIC_KEEP_ONLY_HASHED_FILES=True,
        SERVESTATIC_USE_FINDERS=False,
        SERVESTATIC_USE_MANIFEST=False,
    )
    mw = ServeStaticMiddleware(dummy_get_response, settings=injected)  # type: ignore[arg-type]
    assert mw.keep_only_hashed_files is True
    req = RequestFactory().get("/static/missing.js")
    req.path = "/static/missing.js"
    with pytest.raises(MissingFileError):
        asyncio.run(mw(req))

    # AsyncServeStaticFileResponse.close() closes underlying AsyncFile & AsyncSlicedFile
    f = tmp_path / "big.bin"
    f.write_bytes(b"0123456789" * 2000)
    af = AsyncFile(f, "rb")
    resp = AsyncServeStaticFileResponse(af)
    it = iter(resp)
    next(it)
    resp.close()
    it.close()
    assert af.closed is True
    assert af.file_obj is None

    af_sliced = AsyncFile(f, "rb")
    resp_sliced = AsyncServeStaticFileResponse(AsyncSlicedFile(af_sliced, 0, 100))
    resp_sliced.close()
    assert af_sliced.closed is True


# --- 4. Compress & CLI ---


def test_cli_dest_inside_src_and_rerun_manifest_and_early_validation(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.css").write_text("body { color: red; }\n" * 50)

    # dest inside src rejected
    with pytest.raises(SystemExit) as exc:
        cli_main(["--all", str(src), str(src / "dist")])
    assert exc.value.code == 2

    # incremental re-run without --clear does not pollute manifest with .gz/.br
    dest = tmp_path / "dest"
    assert cli_main(["--compress", "--no-zstd", str(src), str(dest)]) == 0
    assert cli_main(["--hash", "--manifest", str(src), str(dest)]) == 0
    manifest = json.loads((dest / "staticfiles.json").read_text())
    assert list(manifest["paths"].keys()) == ["app.css"]

    # invalid zstd-dict fails before creating/mutating dest
    dest2 = tmp_path / "dest2"
    with pytest.raises((RuntimeError, FileNotFoundError)):
        cli_main([
            "--hash",
            "--manifest",
            "--compress",
            "--zstd-dict",
            str(tmp_path / "missing.dict"),
            str(src),
            str(dest2),
        ])
    assert not dest2.exists()


def test_cli_hashes_source_precompressed_assets(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    raw = b"console.log('hello');\n" * 50
    (src / "app.js").write_bytes(raw)
    (src / "app.js.gz").write_bytes(gzip.compress(raw))
    dest = tmp_path / "dest"

    assert cli_main(["--hash", "--manifest", str(src), str(dest)]) == 0

    manifest = json.loads((dest / "staticfiles.json").read_text())
    assert set(manifest["paths"]) == {"app.js", "app.js.gz"}
    for original, hashed in manifest["paths"].items():
        assert hashed != original
        assert (dest / hashed).is_file()


def test_compress_main_nonexistent_root_and_case_minify_and_atomic_write(tmp_path: Path, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        compress_main([str(tmp_path / "does_not_exist")])
    assert exc.value.code == 2

    # Case-insensitive minify for .CSS and .JS
    css_upper = tmp_path / "A.CSS"
    css_upper.write_text("body {\n    /* comment */\n    color: red;\n}\n" * 20)
    js_upper = tmp_path / "B.JS"
    js_upper.write_text("function foo() {\n    // comment\n    return 1;\n}\n" * 20)
    comp = Compressor(use_gzip=True, use_brotli=False, use_zstd=False, minify=True, quiet=True)
    comp.compress(css_upper)
    comp.compress(js_upper)
    assert b"comment" not in gzip.decompress((tmp_path / "A.CSS.gz").read_bytes())
    assert b"comment" not in gzip.decompress((tmp_path / "B.JS.gz").read_bytes())

    # Permissions + nanosecond mtime + atomic cleanup on write error
    secret = tmp_path / "secret.css"
    secret.write_bytes(b"body { color: red; }\n" * 50)
    os.chmod(secret, 0o600)
    target_ns = 1_700_000_000_123_456_789
    os.utime(secret, ns=(target_ns, target_ns))
    src_stat = os.stat(secret)
    out_gz = Compressor.write_data(str(secret), gzip.compress(secret.read_bytes()), ".gz", src_stat)
    out_stat = os.stat(out_gz)
    if sys.platform != "win32":
        assert stat.S_IMODE(out_stat.st_mode) == 0o600
    assert out_stat.st_mtime_ns == src_stat.st_mtime_ns

    # Simulated write failure cleans up temp file and leaves no partial output
    def boom_replace(src_p, dst_p):
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(os, "replace", boom_replace)
    partial_target = tmp_path / "atomic.css"
    partial_target.write_bytes(b"abc")
    with pytest.raises(OSError, match="disk full"):
        Compressor.write_data(str(partial_target), b"data", ".gz", os.stat(partial_target))
    assert not (tmp_path / "atomic.css.gz").exists()
    assert not list(tmp_path.glob(".servestatic-*"))


# --- 5. Storage & ManifestHashGenerator ---


def test_storage_and_manifest_hash_fixes(tmp_path: Path):
    # 1. prefix_len slice on non-normalized path
    r1 = tmp_path / "r1"
    (r1 / "sub").mkdir(parents=True)
    (r1 / "sub" / "app.js").write_text("console.log('hello world'); " * 100)
    s1 = CompressedStaticFilesStorage(location=str(r1))
    out1 = list(s1.post_process({"./sub/app.js": (s1, "./sub/app.js")}))
    assert out1
    for _, compressed_name, _ in out1:
        assert compressed_name.startswith("./sub/app.js.")

    # 2. manifest_strict = False on subclass preserved
    class NonStrictStorage(CompressedManifestStaticFilesStorage):
        manifest_strict = False

    s2 = NonStrictStorage(location=str(r1))
    assert s2.manifest_strict is False

    # 3. make_helpful_exception handles non-str ValueError and preserves __notes__
    non_str_err = ValueError(42)
    assert s2.make_helpful_exception(non_str_err, "app.css") is non_str_err

    noted_err = ValueError("The file 'missing.png' could not be found with storage.")
    if hasattr(noted_err, "add_note"):
        noted_err.add_note("Referenced from line 12")
        helpful = s2.make_helpful_exception(noted_err, "app.css")
        assert getattr(helpful, "__notes__", []) == ["Referenced from line 12"]

    # 4. stat_static_root uses storage location and handles empty STATIC_ROOT
    custom_loc = tmp_path / "custom_loc"
    custom_loc.mkdir()
    (custom_loc / "only_here.txt").write_text("hi")
    s5 = CompressedManifestStaticFilesStorage(location=str(custom_loc))
    assert "only_here.txt" in s5.stat_static_root()

    with override_settings(STATIC_ROOT=""):
        s5.base_location = ""
        assert s5.stat_static_root() == {}

    # 5. _new_files cleaned up when post_process_with_compression raises
    def failing_iter():
        yield ("a.css", "a.123.css", True)
        msg = "boom"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="boom"):
        list(s2.post_process_with_compression(failing_iter()))
    assert s2._new_files is None

    # 6. ManifestHashGenerator supports symlinked root
    if sys.platform != "win32":
        real_root = tmp_path / "real_root"
        real_root.mkdir()
        (real_root / "app.js").write_text("x = 1;")
        link_root = tmp_path / "link_root"
        link_root.symlink_to(real_root)
        gen = ManifestHashGenerator(link_root, quiet=True)
        rel_orig, rel_hashed = gen.process(link_root / "app.js")
        assert rel_orig == "app.js"
        assert rel_hashed.startswith("app.")


def test_manifest_hash_preserves_symlinked_file_aliases(tmp_path: Path):
    if sys.platform == "win32":
        pytest.skip("POSIX symlink test")

    root = tmp_path / "root"
    root.mkdir()
    (root / "target.js").write_text("target = true;")
    (root / "alias.js").symlink_to("target.js")
    outside = tmp_path / "outside.js"
    outside.write_text("outside = true;")
    (root / "external.js").symlink_to(outside)

    generator = ManifestHashGenerator(root, keep_original=False, quiet=True)

    rel_orig, rel_hashed = generator.process(root / "alias.js")
    assert rel_orig == "alias.js"
    assert rel_hashed.startswith("alias.")
    assert rel_hashed.endswith(".js")
    assert (root / rel_hashed).is_file()
    assert not (root / "alias.js").exists()
    assert (root / "target.js").is_file()

    rel_orig, rel_hashed = generator.process(root / "external.js")
    assert rel_orig == "external.js"
    assert (root / rel_hashed).is_file()
    assert not (root / "external.js").exists()
    assert outside.is_file()

    link_root = tmp_path / "link_root"
    link_root.symlink_to(root)
    (root / "linked.js").write_text("linked = true;")
    via_link = ManifestHashGenerator(link_root, quiet=True)
    assert via_link.process(link_root / "linked.js")[0] == "linked.js"
    assert via_link.process(root / "linked.js")[0] == "linked.js"
    with pytest.raises(ValueError):
        via_link.process(outside)


# --- 6. Django checks & runserver ---


def test_django_checks_and_legacy_runserver_fixes(monkeypatch):
    # 1. Legacy AppConfig sets default = True
    assert ServeStaticRunserverNoStaticAliasConfig.default is True

    # 2. iter_lower_priority_apps recognizes servestatic.runserver_nostatic
    from servestatic.management.commands import runserver as runserver_mod

    app_configs = [
        SimpleNamespace(name="servestatic.runserver_nostatic"),
        SimpleNamespace(name="django.contrib.staticfiles"),
    ]
    monkeypatch.setattr(runserver_mod.apps, "get_app_configs", lambda: app_configs)
    assert list(runserver_mod.iter_lower_priority_apps()) == ["django.contrib.staticfiles", "django.core"]
    monkeypatch.undo()

    # 3. SERVESTATIC_CHARSET=None and SERVESTATIC_AUTOREFRESH=None flagged
    with override_settings(SERVESTATIC_CHARSET=None, SERVESTATIC_AUTOREFRESH=None):
        ids = {err.id for err in run_checks()}
        assert "servestatic.E017" in ids
        assert "servestatic.E011" in ids

    # 4. bytes PathLike SERVESTATIC_ROOT flagged
    class BytesPathRoot:
        def __fspath__(self) -> bytes:
            return b"/tmp/bytes-root"

    with override_settings(SERVESTATIC_ROOT=BytesPathRoot()):
        ids = {err.id for err in run_checks()}
        assert "servestatic.E010" in ids

    # 5. E001 detects ServeStaticMiddleware subclasses and ignores unimportable entries
    with override_settings(
        MIDDLEWARE=[
            "nonexistent.module.FakeMiddleware",
            "django.middleware.gzip.GZipMiddleware",
            f"{__name__}._CustomServeStaticMiddleware",
        ]
    ):
        ids = {err.id for err in run_checks()}
        assert "servestatic.E001" in ids

    with override_settings(
        MIDDLEWARE=[
            "nonexistent.module.FakeMiddleware",
            "django.middleware.gzip.GZipMiddleware",
        ]
    ):
        ids = {err.id for err in run_checks()}
        assert "servestatic.E001" not in ids

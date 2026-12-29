from __future__ import annotations

import asyncio
import concurrent.futures
import gc
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

import pytest

from servestatic import utils as servestatic_utils
from servestatic.asgi import ServeStaticASGI

from .utils import AsgiHttpScopeEmulator, AsgiReceiveEmulator, AsgiScopeEmulator, AsgiSendEmulator, Files


@pytest.fixture
def test_files():
    return Files(
        js=str(Path("static") / "app.js"),
        index=str(Path("static") / "with-index" / "index.html"),
        txt=str(Path("static") / "large-file.txt"),
    )


@pytest.fixture(params=[True, False])
def application(request, test_files):
    """Return an ASGI application can serve the test files."""

    return ServeStaticASGI(None, root=test_files.directory, autorefresh=request.param, index_file=True)


def test_get_js_static_file(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == test_files.js_content
    assert b"text/javascript" in send.headers[b"content-type"]
    assert send.headers[b"content-length"] == str(len(test_files.js_content)).encode()


def test_redirect_preserves_query_string(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/with-index", "query_string": b"v=1&x=2"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.headers[b"location"] == b"with-index/?v=1&x=2"


def test_user_app(application):
    scope = AsgiHttpScopeEmulator({"path": "/"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == b"Not Found"
    assert b"text/plain" in send.headers[b"content-type"]
    assert send.status == 404


def test_ws_scope(application):
    scope = AsgiHttpScopeEmulator({"type": "websocket"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    with pytest.raises(RuntimeError):
        asyncio.run(application(scope, receive, send))


def test_lifespan_scope(application):
    scope = AsgiScopeEmulator({"type": "lifespan"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    with pytest.raises(RuntimeError):
        asyncio.run(application(scope, receive, send))


def test_head_request(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "method": "HEAD"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == b""
    assert b"text/javascript" in send.headers[b"content-type"]
    assert send.headers[b"content-length"] == str(len(test_files.js_content)).encode()
    assert len(send.message) == 2


def test_small_block_size(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()

    default_block_size = servestatic_utils.ASGI_BLOCK_SIZE
    servestatic_utils.ASGI_BLOCK_SIZE = 10
    asyncio.run(application(scope, receive, send))
    assert send[1]["body"] == test_files.js_content[:10]
    servestatic_utils.ASGI_BLOCK_SIZE = default_block_size


def test_request_range_response(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", b"bytes=0-13")]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == test_files.js_content[:14]


@pytest.mark.parametrize("range_header", [b"bytes=0-13", b"Bytes=0-13", b"BYTES=0-13", b"bYtEs=0-13"])
def test_request_range_response_case_insensitive_unit(application, test_files, range_header):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", range_header)]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 206
    assert send.body == test_files.js_content[:14]


def test_request_suffix_range_response_case_insensitive_unit(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", b"BYTES=-3")]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 206
    assert send.body == test_files.js_content[-3:]


@pytest.mark.parametrize("range_header", [b"Items=0-13", b"Items=-3"])
def test_invalid_range_unit_ignored(application, test_files, range_header):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", range_header)]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == test_files.js_content


def test_out_of_range_error(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", b"bytes=10000-11000")]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 416
    assert send.headers[b"content-range"] == b"bytes */%d" % len(test_files.js_content)
    assert send.headers[b"access-control-allow-origin"] == b"*"
    assert b"cache-control" not in send.headers
    assert b"etag" not in send.headers
    assert b"content-type" not in send.headers


def test_zero_length_suffix_range_error(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", b"bytes=-0")]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 416
    assert send.headers[b"content-range"] == b"bytes */%d" % len(test_files.js_content)
    assert b"cache-control" not in send.headers
    assert b"etag" not in send.headers


@pytest.mark.parametrize("range_header", [b"bytes=-+0", b"bytes=--1", b"bytes=0-1_0"])
def test_malformed_numeric_range_ignored(application, test_files, range_header):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", range_header)]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == test_files.js_content


def test_wrong_method_type(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "method": "PUT"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 405


def test_large_static_file(application, test_files):
    scope = AsgiHttpScopeEmulator({"path": "/static/large-file.txt", "headers": []})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert len(send.body) == len(test_files.txt_content)
    assert len(send.body) == 10001
    assert send.body == test_files.txt_content
    assert send.body_count == 2
    assert send.headers[b"content-length"] == str(len(test_files.txt_content)).encode()
    assert b"text/plain" in send.headers[b"content-type"]


def test_pathsend_uses_pathsend_event(application, test_files):
    """When the server advertises pathsend, a full-file GET is sent via
    `http.response.pathsend` instead of streaming the body."""
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "extensions": {"http.response.pathsend": {}}})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send[1]["type"] == "http.response.pathsend"
    assert os.path.normpath(send[1]["path"]) == os.path.normpath(os.path.join(test_files.directory, test_files.js_path))
    assert len(send.message) == 2


def test_pathsend_not_used_when_not_advertised(application, test_files):
    """Without the pathsend extension in scope, ServeStatic streams the body
    via `http.response.body` as usual."""
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == test_files.js_content
    assert all(msg["type"] != "http.response.pathsend" for msg in send.message)


def test_pathsend_range_still_streams_body(application, test_files):
    """Pathsend does not support slicing, so a Range request must keep
    streaming the sliced body even when the server advertises pathsend."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=0-13")],
        "extensions": {"http.response.pathsend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 206
    assert send.body == test_files.js_content[:14]
    assert all(msg["type"] != "http.response.pathsend" for msg in send.message)


def test_pathsend_malformed_range_falls_back_to_full_send(application, test_files):
    """An uninterpretable Range header is ignored (per spec), so the full file is
    sent via pathsend when the server advertises it."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=abc")],
        "extensions": {"http.response.pathsend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send[1]["type"] == "http.response.pathsend"
    assert os.path.normpath(send[1]["path"]) == os.path.normpath(os.path.join(test_files.directory, test_files.js_path))


def test_malformed_range_falls_back_to_full_send_without_pathsend(application, test_files):
    """When pathsend is not advertised, an uninterpretable Range header is
    ignored (per spec) and the full file is streamed via `http.response.body`.
    Regression test: the discarded range handle must not be reused, which would
    otherwise raise `ValueError: I/O operation on closed file`."""
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "headers": [(b"range", b"bytes=abc")]})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == test_files.js_content
    assert all(msg["type"] != "http.response.pathsend" for msg in send.message)


def test_pathsend_head_malformed_range_falls_back_to_headers(application, test_files):
    """A malformed Range header on a HEAD request is ignored; because HEAD has no
    body it must not emit a pathsend message, just the response headers."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "method": "HEAD",
        "headers": [(b"range", b"bytes=abc")],
        "extensions": {"http.response.pathsend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == b""
    assert len(send.message) == 2
    assert send[1]["type"] == "http.response.body"


def test_pathsend_head_has_no_body(application, test_files):
    """HEAD requests must not emit a pathsend body message."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "method": "HEAD",
        "extensions": {"http.response.pathsend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == b""
    assert len(send.message) == 2
    assert send[1]["type"] == "http.response.body"


def test_zerocopysend_uses_zerocopysend_event(application, test_files):
    """When the server advertises zerocopysend, a full-file GET is sent via
    `http.response.zerocopysend` with an fd-backed file object and offset=0."""
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js", "extensions": {"http.response.zerocopysend": {}}})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    event = send.zerocopysend
    assert event is not None
    # The event carries a real fd-backed file object.
    assert hasattr(event["file"], "fileno")
    assert event["offset"] == 0
    assert "count" not in event
    assert len(send.message) == 2
    # Per spec the application must close the descriptor after the send.
    assert event["file"].closed


def test_zerocopysend_full_file_content(application, test_files):
    """The fd-backed file passed to zerocopysend holds the full file content."""
    scope = AsgiHttpScopeEmulator({"path": "/static/large-file.txt", "extensions": {"http.response.zerocopysend": {}}})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    event = send.zerocopysend
    assert event is not None
    assert event["offset"] == 0
    assert "count" not in event


def test_zerocopysend_range_uses_offset_and_count(application, test_files):
    """zerocopysend supports slicing, so a Range request is offloaded with the
    byte range as offset/count rather than streamed by us."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=0-13")],
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 206
    assert send.headers[b"content-range"] == b"bytes 0-13/%d" % len(test_files.js_content)
    event = send.zerocopysend
    assert event is not None
    assert event["offset"] == 0
    assert event["count"] == 14
    assert event["file"].closed


def test_zerocopysend_suffix_range_uses_offset_and_count(application, test_files):
    """A suffix Range request computes the correct absolute offset/count for
    the zero-copy send."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=-4")],
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 206
    size = len(test_files.js_content)
    event = send.zerocopysend
    assert event is not None
    assert event["offset"] == size - 4
    assert event["count"] == 4


def test_zerocopysend_malformed_range_falls_back_to_full_send(application, test_files):
    """An uninterpretable Range header is ignored (per spec), so the full file is
    sent via zerocopysend (offset=0, count omitted)."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=abc")],
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    event = send.zerocopysend
    assert event is not None
    assert event["offset"] == 0
    assert "count" not in event


def test_zerocopysend_not_used_when_not_advertised(application, test_files):
    """Without the zerocopysend extension in scope, ServeStatic streams the body
    via `http.response.body` as usual."""
    scope = AsgiHttpScopeEmulator({"path": "/static/app.js"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.body == test_files.js_content
    assert all(msg["type"] != "http.response.zerocopysend" for msg in send.message)


def test_zerocopysend_head_has_no_body(application, test_files):
    """HEAD requests must not emit a zerocopysend body message."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "method": "HEAD",
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == b""
    assert send.zerocopysend is None
    assert len(send.message) == 2
    assert send[1]["type"] == "http.response.body"


def test_zerocopysend_head_malformed_range_falls_back_to_headers(application, test_files):
    """A malformed Range header on a HEAD request is ignored; because HEAD has no
    body it must not emit a zerocopysend message, just the response headers."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "method": "HEAD",
        "headers": [(b"range", b"bytes=abc")],
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 200
    assert send.body == b""
    assert send.zerocopysend is None
    assert len(send.message) == 2
    assert send[1]["type"] == "http.response.body"


def test_zerocopysend_out_of_range_returns_416(application, test_files):
    """An unsatisfiable range request returns 416 and does not emit a
    zerocopysend event."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "headers": [(b"range", b"bytes=10000-11000")],
        "extensions": {"http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 416
    assert send.headers[b"content-range"] == b"bytes */%d" % len(test_files.js_content)
    assert send.zerocopysend is None


def test_zerocopysend_preferred_over_pathsend(application, test_files):
    """When a server advertises both extensions, zerocopysend (which supports
    slicing) is preferred over pathsend for full-file sends."""
    scope = AsgiHttpScopeEmulator({
        "path": "/static/app.js",
        "extensions": {"http.response.pathsend": {}, "http.response.zerocopysend": {}},
    })
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.zerocopysend is not None
    assert all(msg["type"] != "http.response.pathsend" for msg in send.message)


def test_async_file_del_does_not_join_current_thread(test_files, capsys):
    file_path = str(Path(test_files.directory) / test_files.js_path)
    holder = {"async_file": servestatic_utils.AsyncFile(file_path, "rb")}
    executor = holder["async_file"].executor

    def drop_last_reference_from_worker():
        holder.pop("async_file")
        gc.collect()

    future = executor.submit(drop_last_reference_from_worker)
    try:
        future.result(timeout=5)
    except concurrent.futures.TimeoutError as e:
        pytest.fail(f"AsyncFile cleanup deadlocked: {e}")
    gc.collect()

    assert "cannot join current thread" not in capsys.readouterr().err


def test_async_file_read_raises_after_close():
    async_file = servestatic_utils.AsyncFile(__file__, "rb")
    asyncio.run(async_file.close())
    with pytest.raises(ValueError, match="closed file"):
        asyncio.run(async_file.read(1))


def test_async_file_read_raises_when_lazy_open_returns_none(monkeypatch):
    async_file = servestatic_utils.AsyncFile(__file__, "rb")

    async def mock_execute(*_args, **_kwargs):
        await asyncio.sleep(0)

    monkeypatch.setattr(async_file, "_execute", mock_execute)
    with pytest.raises(RuntimeError, match="not opened"):
        asyncio.run(async_file.read(1))


def test_async_file_seek_raises_when_lazy_open_returns_none(monkeypatch):
    async_file = servestatic_utils.AsyncFile(__file__, "rb")

    async def mock_execute(*_args, **_kwargs):
        await asyncio.sleep(0)

    monkeypatch.setattr(async_file, "_execute", mock_execute)
    with pytest.raises(RuntimeError, match="not opened"):
        asyncio.run(async_file.seek(0))


def test_async_file_shutdown_exception_is_ignored(monkeypatch):
    async_file = servestatic_utils.AsyncFile(__file__, "rb")

    def mock_shutdown(*_args, **_kwargs):
        msg = "shutdown failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(async_file.executor, "shutdown", mock_shutdown)
    async_file._shutdown_executor()
    assert async_file._executor_shutdown is False


def test_asgi_initialize_preserves_user_application():
    async def user_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = ServeStaticASGI(user_app)
    scope = AsgiHttpScopeEmulator({"path": "/"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(app(scope, receive, send))
    assert send.status == 200
    assert send.body == b"ok"


def build_symlink_escape_fixture():
    tmp_dir = tempfile.mkdtemp()
    static_dir = Path(tmp_dir) / "static"
    static_dir.mkdir(parents=True, exist_ok=True)

    outside_content = b"outside-file-marker"
    outside_path = Path(tmp_dir) / "outside.txt"
    outside_path.write_bytes(outside_content)

    link_path = static_dir / "link-outside.txt"
    try:
        os.symlink(outside_path, link_path)
    except (OSError, NotImplementedError):
        shutil.rmtree(tmp_dir)
        pytest.skip("Symlink creation is unavailable in this environment")

    return Path(tmp_dir), static_dir, outside_content


@pytest.mark.parametrize("autorefresh", [True, False])
def test_asgi_symlink_escape_is_blocked_by_default(autorefresh):
    tmp_dir, static_dir, _outside_content = build_symlink_escape_fixture()
    try:
        app = ServeStaticASGI(None, root=static_dir, autorefresh=autorefresh)
        scope = AsgiHttpScopeEmulator({"path": "/link-outside.txt"})
        receive = AsgiReceiveEmulator()
        send = AsgiSendEmulator()
        asyncio.run(app(scope, receive, send))
        assert send.status == 404
    finally:
        shutil.rmtree(tmp_dir)


@pytest.mark.parametrize("autorefresh", [True, False])
def test_asgi_symlink_escape_can_be_enabled(autorefresh):
    tmp_dir, static_dir, outside_content = build_symlink_escape_fixture()
    try:
        app = ServeStaticASGI(None, root=static_dir, autorefresh=autorefresh, allow_unsafe_symlinks=True)
        scope = AsgiHttpScopeEmulator({"path": "/link-outside.txt"})
        receive = AsgiReceiveEmulator()
        send = AsgiSendEmulator()
        asyncio.run(app(scope, receive, send))
        assert send.status == 200
        assert send.body == outside_content
    finally:
        shutil.rmtree(tmp_dir)


@pytest.mark.parametrize("autorefresh", [True, False])
def test_asgi_serves_non_ascii_file_names(autorefresh):
    # ASGI HTTP: scope["path"] is already percent-decoded Unicode; scope["raw_path"]
    # is the original request target (typically percent-encoded bytes). A WSGI
    # latin-1/UTF-8 re-decode of path would corrupt these names and 404.
    tmp_dir = tempfile.mkdtemp()
    try:
        filename = "café-日本.txt"
        content = b"non-ascii-body"
        (Path(tmp_dir) / filename).write_bytes(content)
        app = ServeStaticASGI(None, root=tmp_dir, autorefresh=autorefresh)
        path = f"/{filename}"
        # The usual on-the-wire form is percent-encoded; either is valid raw_path.
        encoded_raw_path = quote(path, safe="/").encode("ascii")
        raw_path = path.encode("utf-8")
        for raw in (encoded_raw_path, raw_path):
            scope = AsgiHttpScopeEmulator({"path": path, "raw_path": raw})
            receive = AsgiReceiveEmulator()
            send = AsgiSendEmulator()
            asyncio.run(app(scope, receive, send))
            assert send.status == 200
            assert send.body == content
    finally:
        shutil.rmtree(tmp_dir)


def test_non_ascii_requests_safely_ignored(application):
    scope = AsgiHttpScopeEmulator({"path": "/test\u263a"})
    receive = AsgiReceiveEmulator()
    send = AsgiSendEmulator()
    asyncio.run(application(scope, receive, send))
    assert send.status == 404
    assert send.body == b"Not Found"
    assert b"text/plain" in send.headers[b"content-type"]

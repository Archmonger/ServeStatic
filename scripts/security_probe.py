"""
This script performs a series of security probes against both the WSGI and ASGI versions of `ServeStatic` to check
for vulnerabilities. The results are printed in a report format, indicating whether each probe passed or failed
for both WSGI and ASGI implementations.

This can be run via the command `uv run --with-editable . scripts/security_probe.py` from the project root.
"""

# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx", "tabulate"]
# ///

from __future__ import annotations

import asyncio
import gzip
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx
from tabulate import tabulate

from servestatic import ServeStatic, ServeStaticASGI


@dataclass
class ProbeOutcome:
    expected: str
    wsgi_ok: bool | None
    asgi_ok: bool | None
    wsgi_detail: str
    asgi_detail: str


@dataclass
class SecurityFixture:
    temp_root: Path
    static_root: Path
    outer_root: Path
    inner_root: Path
    startup_root: Path
    outside_marker: str
    outer_marker: str
    symlink_created: bool


def fallback_wsgi_app(environ, start_response):
    status = "404 Not Found"
    headers = [("Content-Type", "text/plain; charset=utf-8")]
    start_response(status, headers)
    return [b"fallback"]


async def fallback_asgi_app(scope, receive, send):
    if scope["type"] != "http":
        msg = "fallback_asgi_app only supports HTTP"
        raise RuntimeError(msg)

    await send({
        "type": "http.response.start",
        "status": 404,
        "headers": [(b"content-type", b"text/plain; charset=utf-8")],
    })
    await send({"type": "http.response.body", "body": b"fallback"})


def _raw_wsgi_call(
    app: ServeStatic,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    query: str = "",
) -> tuple[int, dict[str, str], bytes]:
    environ: dict[str, object] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
    }
    for key, value in (headers or {}).items():
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    captured: dict[str, object] = {}

    def start_response(status: str, response_headers: list[tuple[str, str]], exc_info=None) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = {k.lower(): v for k, v in response_headers}

    result = app(environ, start_response)  # type: ignore[arg-type]
    try:
        body = b"".join(result)
    finally:
        if hasattr(result, "close"):
            result.close()  # type: ignore[attr-defined]
    return captured["status"], captured["headers"], body  # type: ignore[return-value]


async def _raw_asgi_call(
    app: ServeStaticASGI,
    path: str,
    *,
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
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
    events: list[dict[str, object]] = []

    async def receive():  # noqa: RUF029
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event):  # noqa: RUF029
        events.append(event)

    await app(scope, receive, send)  # type: ignore[arg-type]
    start = next(e for e in events if e["type"] == "http.response.start")
    resp_headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, v in start["headers"]  # type: ignore[union-attr]
    }
    body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")  # type: ignore[misc]
    return int(start["status"]), resp_headers, body  # type: ignore[arg-type]


def prepare_fixture() -> SecurityFixture:
    temp_root = Path(tempfile.mkdtemp(prefix="servestatic-security-"))
    static_root = temp_root / "static"
    static_root.mkdir(parents=True, exist_ok=True)
    (static_root / "with-index").mkdir(parents=True, exist_ok=True)
    (static_root / "symlink-index").mkdir(parents=True, exist_ok=True)

    (static_root / "app.js").write_text("console.log('ServeStatic security test app');\n", encoding="utf-8")
    (static_root / "app.js.gz").write_bytes(b"not-a-real-gzip-payload\n")
    (static_root / "with-index" / "index.html").write_text("<h1>index</h1>\n", encoding="utf-8")

    # Asset with valid gzip encoding for ETag / If-Range cross-encoding checks
    asset_body = b"body { color: #123456; background: #abcdef; }\n" * 20
    (static_root / "asset.css").write_bytes(asset_body)
    (static_root / "asset.css.gz").write_bytes(gzip.compress(asset_body))
    (static_root / "symlink-variant.js").write_text("console.log('public variant');\n", encoding="utf-8")

    outside_marker = "OUTSIDE_FILE_MARKER"
    outside_file = temp_root / "outside-secret.txt"
    outside_file.write_text(outside_marker, encoding="utf-8")
    outside_gz = temp_root / "outside-secret.gz"
    outside_gz.write_bytes(gzip.compress(outside_marker.encode("utf-8")))

    # Nested-root fixture: inner_root mounted at /public/ inside outer_root mounted at /internal/
    outer_marker = "OUTER_ROOT_SECRET_MARKER"
    outer_root = temp_root / "site"
    inner_root = outer_root / "public"
    (inner_root / "sub").mkdir(parents=True, exist_ok=True)
    outer_secret = outer_root / "outer-secret.txt"
    outer_secret.write_text(outer_marker, encoding="utf-8")
    outer_secret_gz = outer_root / "outer-secret.gz"
    outer_secret_gz.write_bytes(gzip.compress(outer_marker.encode("utf-8")))
    (inner_root / "public.js").write_text("console.log('public nested root');\n", encoding="utf-8")

    # Non-autorefresh startup fixture with symlink cycle and out-of-root directory symlink
    startup_root = temp_root / "startup"
    startup_root.mkdir(parents=True, exist_ok=True)
    (startup_root / "ok.txt").write_text("startup-ok\n", encoding="utf-8")
    outside_dir = temp_root / "outside-dir"
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / "secret.txt").write_text(outside_marker, encoding="utf-8")

    symlink_created = False
    try:
        os.symlink(outside_file, static_root / "link-outside.txt")
        os.symlink(outside_gz, static_root / "symlink-variant.js.gz")
        os.symlink(outside_file, static_root / "symlink-index" / "index.html")
        os.symlink(outer_secret_gz, inner_root / "public.js.gz")
        os.symlink(outer_secret, inner_root / "sub" / "index.html")
        os.symlink("..", startup_root / "cycle-a")
        os.symlink("..", startup_root / "cycle-b")
        os.symlink(outside_dir, startup_root / "escape-dir")
        symlink_created = True
    except (OSError, NotImplementedError):
        symlink_created = False

    return SecurityFixture(
        temp_root=temp_root,
        static_root=static_root,
        outer_root=outer_root,
        inner_root=inner_root,
        startup_root=startup_root,
        outside_marker=outside_marker,
        outer_marker=outer_marker,
        symlink_created=symlink_created,
    )


def check_sync_probes(
    wsgi_app: ServeStatic,
    startup_wsgi_app: ServeStatic,
    client: httpx.Client,
    fixture: SecurityFixture,
) -> dict[str, tuple[bool | None, str]]:
    outside_bytes = fixture.outside_marker.encode()
    outer_bytes = fixture.outer_marker.encode()

    response = client.get("/static/app.js")
    ok = response.status_code == 200 and outside_bytes not in response.content
    outcomes: dict[str, tuple[bool | None, str]] = {"baseline_static": (ok, f"status={response.status_code}")}

    response = client.get("/static/%2e%2e/outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["path_traversal_encoded_dotdot"] = (ok, f"status={response.status_code}")

    response = client.get("/static/..\\outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["path_traversal_backslash"] = (ok, f"status={response.status_code}")

    status_ds, _, _ = _raw_wsgi_call(wsgi_app, "//static/app.js")
    outcomes["leading_double_slash_path"] = (status_ds == 404, f"status={status_ds}")

    response = client.get("/static/%c0%ae%c0%ae/outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["overlong_utf8_traversal"] = (ok, f"status={response.status_code}")

    response = client.get("/static/app.js.gz")
    ok = response.status_code != 200 or b"not-a-real-gzip-payload" not in response.content
    outcomes["direct_compressed_variant_request"] = (ok, f"status={response.status_code}")

    response = client.get("/static/app.js.GZ")
    ok = response.status_code != 200 or b"not-a-real-gzip-payload" not in response.content
    outcomes["direct_compressed_variant_uppercase"] = (ok, f"status={response.status_code}")

    response = client.get("/static/app.js", headers={"Range": "bytes=999999-1000000"})
    ok = (
        response.status_code == 416
        and response.headers.get("Content-Range", "").startswith("bytes */")
        and "Cache-Control" not in response.headers
        and "ETag" not in response.headers
    )
    outcomes["invalid_range_request_handling"] = (
        ok,
        f"status={response.status_code}, content-range={response.headers.get('Content-Range')}",
    )

    r_zero = client.get("/static/app.js", headers={"Range": "bytes=-0"})
    r_bad1 = client.get("/static/app.js", headers={"Range": "bytes=--1"})
    r_bad2 = client.get("/static/app.js", headers={"Range": "bytes=0-1_0"})
    ok = r_zero.status_code == 416 and r_bad1.status_code == 200 and r_bad2.status_code == 200
    outcomes["zero_suffix_and_malformed_range"] = (
        ok,
        f"zero={r_zero.status_code}, bad=({r_bad1.status_code},{r_bad2.status_code})",
    )

    r_gz = client.get("/static/asset.css", headers={"Accept-Encoding": "gzip"})
    etag_gz = r_gz.headers.get("ETag", "")
    r_weak = client.get(
        "/static/asset.css",
        headers={"Accept-Encoding": "identity", "Range": "bytes=0-10", "If-Range": f"W/{etag_gz}"},
    )
    r_cross = client.get(
        "/static/asset.css",
        headers={"Accept-Encoding": "identity", "Range": "bytes=0-10", "If-Range": etag_gz},
    )
    ok = bool(etag_gz) and r_weak.status_code == 200 and r_cross.status_code == 200
    outcomes["if_range_weak_etag_and_cross_encoding"] = (
        ok,
        f"weak={r_weak.status_code}, cross={r_cross.status_code}",
    )

    overflow_date = "Fri, 31 Dec 9999 23:59:59 -0100"
    status_ims, _, _ = _raw_wsgi_call(wsgi_app, "/static/app.js", headers={"If-Modified-Since": overflow_date})
    status_ir, _, _ = _raw_wsgi_call(
        wsgi_app, "/static/app.js", headers={"Range": "bytes=0-4", "If-Range": overflow_date}
    )
    ok = status_ims == 200 and status_ir == 200
    outcomes["invalid_http_date_overflow_dos"] = (ok, f"ims={status_ims}, ir={status_ir}")

    response = client.get("/static/with-index/index.html?v=1%0d%0aInjected: yes", follow_redirects=False)
    location = response.headers.get("Location", "")
    raw_status, raw_headers, _ = _raw_wsgi_call(
        wsgi_app, "/static/with-index/index.html", query="a=1\r\nSet-Cookie: evil=1#frag&b=%zz"
    )
    raw_loc = raw_headers.get("location", "")
    ok = (
        response.status_code == 302
        and "v=1%0d%0aInjected:" in location
        and "\r" not in location
        and "\n" not in location
        and raw_status == 302
        and "\r" not in raw_loc
        and "\n" not in raw_loc
        and "#" not in raw_loc
        and "%25zz" in raw_loc
    )
    outcomes["redirect_query_header_injection_resistance"] = (
        ok,
        f"status={response.status_code}, raw_loc={raw_loc!r}",
    )

    r_post_file = client.post("/static/app.js")
    r_post_redir = client.post("/static/with-index/index.html")
    ok = (
        r_post_file.status_code == 405
        and r_post_file.headers.get("Allow") == "GET, HEAD"
        and r_post_redir.status_code == 405
        and r_post_redir.headers.get("Allow") == "GET, HEAD"
    )
    outcomes["disallowed_http_methods"] = (
        ok,
        f"file={r_post_file.status_code}, redir={r_post_redir.status_code}",
    )

    response = client.get("/static/app.js%00.txt")
    ok = response.status_code != 200
    outcomes["null_byte_encoded_path"] = (ok, f"status={response.status_code}")

    big_val = "gzip, " * 2000
    r_big = client.get(
        "/static/app.js",
        headers={
            "Accept-Encoding": big_val,
            "If-None-Match": '"' + ("a" * 10000) + '"',
            "If-Modified-Since": "Mon, 01 Jan 1970 00:00:00 " + ("A" * 5000),
        },
    )
    outcomes["oversized_headers_dos_resistance"] = (r_big.status_code == 200, f"status={r_big.status_code}")

    if fixture.symlink_created:
        response = client.get("/static/link-outside.txt")
        ok = response.status_code != 200 or outside_bytes not in response.content
        outcomes["symlink_escape_from_static_root"] = (ok, f"status={response.status_code}")

        r_var = client.get("/static/symlink-variant.js", headers={"Accept-Encoding": "gzip"})
        ok = (
            r_var.status_code == 200
            and r_var.headers.get("Content-Encoding") is None
            and outside_bytes not in r_var.content
        )
        outcomes["compressed_variant_symlink_escape"] = (
            ok,
            f"status={r_var.status_code}, encoding={r_var.headers.get('Content-Encoding')}",
        )

        r_idx1 = client.get("/static/symlink-index/", follow_redirects=False)
        r_idx2 = client.get("/static/symlink-index", follow_redirects=False)
        ok = (
            r_idx1.status_code == 404
            and r_idx2.status_code == 404
            and outside_bytes not in r_idx1.content
            and outside_bytes not in r_idx2.content
        )
        outcomes["index_file_symlink_escape"] = (ok, f"slash={r_idx1.status_code}, noslash={r_idx2.status_code}")

        r_nest_gz = client.get("/public/public.js", headers={"Accept-Encoding": "gzip"})
        r_nest_idx = client.get("/public/sub/", follow_redirects=False)
        ok = (
            r_nest_gz.status_code == 200
            and r_nest_gz.headers.get("Content-Encoding") is None
            and outer_bytes not in r_nest_gz.content
            and r_nest_idx.status_code == 404
            and outer_bytes not in r_nest_idx.content
        )
        outcomes["nested_root_symlink_escape"] = (
            ok,
            f"gz_enc={r_nest_gz.headers.get('Content-Encoding')}, idx={r_nest_idx.status_code}",
        )

        s_ok, _, _ = _raw_wsgi_call(startup_wsgi_app, "/startup/ok.txt")
        s_esc, _, b_esc = _raw_wsgi_call(startup_wsgi_app, "/startup/escape-dir/secret.txt")
        ok = s_ok == 200 and s_esc == 404 and outside_bytes not in b_esc
        outcomes["startup_symlink_dir_cycle_and_escape"] = (ok, f"ok={s_ok}, escape={s_esc}")
    else:
        for name in (
            "symlink_escape_from_static_root",
            "compressed_variant_symlink_escape",
            "index_file_symlink_escape",
            "nested_root_symlink_escape",
            "startup_symlink_dir_cycle_and_escape",
        ):
            outcomes[name] = (None, "skipped (symlink unavailable)")

    return outcomes


async def check_async_probes(
    asgi_app: ServeStaticASGI,
    startup_asgi_app: ServeStaticASGI,
    client: httpx.AsyncClient,
    fixture: SecurityFixture,
) -> dict[str, tuple[bool | None, str]]:
    outside_bytes = fixture.outside_marker.encode()
    outer_bytes = fixture.outer_marker.encode()

    response = await client.get("/static/app.js")
    ok = response.status_code == 200 and outside_bytes not in response.content
    outcomes: dict[str, tuple[bool | None, str]] = {"baseline_static": (ok, f"status={response.status_code}")}

    response = await client.get("/static/%2e%2e/outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["path_traversal_encoded_dotdot"] = (ok, f"status={response.status_code}")

    response = await client.get("/static/..\\outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["path_traversal_backslash"] = (ok, f"status={response.status_code}")

    status_ds, _, _ = await _raw_asgi_call(asgi_app, "//static/app.js")
    outcomes["leading_double_slash_path"] = (status_ds == 404, f"status={status_ds}")

    response = await client.get("/static/%c0%ae%c0%ae/outside-secret.txt")
    ok = response.status_code != 200 or outside_bytes not in response.content
    outcomes["overlong_utf8_traversal"] = (ok, f"status={response.status_code}")

    response = await client.get("/static/app.js.gz")
    ok = response.status_code != 200 or b"not-a-real-gzip-payload" not in response.content
    outcomes["direct_compressed_variant_request"] = (ok, f"status={response.status_code}")

    response = await client.get("/static/app.js.GZ")
    ok = response.status_code != 200 or b"not-a-real-gzip-payload" not in response.content
    outcomes["direct_compressed_variant_uppercase"] = (ok, f"status={response.status_code}")

    response = await client.get("/static/app.js", headers={"Range": "bytes=999999-1000000"})
    ok = (
        response.status_code == 416
        and response.headers.get("Content-Range", "").startswith("bytes */")
        and "Cache-Control" not in response.headers
        and "ETag" not in response.headers
    )
    outcomes["invalid_range_request_handling"] = (
        ok,
        f"status={response.status_code}, content-range={response.headers.get('Content-Range')}",
    )

    r_zero = await client.get("/static/app.js", headers={"Range": "bytes=-0"})
    r_bad1 = await client.get("/static/app.js", headers={"Range": "bytes=--1"})
    r_bad2 = await client.get("/static/app.js", headers={"Range": "bytes=0-1_0"})
    ok = r_zero.status_code == 416 and r_bad1.status_code == 200 and r_bad2.status_code == 200
    outcomes["zero_suffix_and_malformed_range"] = (
        ok,
        f"zero={r_zero.status_code}, bad=({r_bad1.status_code},{r_bad2.status_code})",
    )

    r_gz = await client.get("/static/asset.css", headers={"Accept-Encoding": "gzip"})
    etag_gz = r_gz.headers.get("ETag", "")
    r_weak = await client.get(
        "/static/asset.css",
        headers={"Accept-Encoding": "identity", "Range": "bytes=0-10", "If-Range": f"W/{etag_gz}"},
    )
    r_cross = await client.get(
        "/static/asset.css",
        headers={"Accept-Encoding": "identity", "Range": "bytes=0-10", "If-Range": etag_gz},
    )
    ok = bool(etag_gz) and r_weak.status_code == 200 and r_cross.status_code == 200
    outcomes["if_range_weak_etag_and_cross_encoding"] = (
        ok,
        f"weak={r_weak.status_code}, cross={r_cross.status_code}",
    )

    overflow_date = b"Fri, 31 Dec 9999 23:59:59 -0100"
    status_ims, _, _ = await _raw_asgi_call(asgi_app, "/static/app.js", headers=[(b"if-modified-since", overflow_date)])
    status_ir, _, _ = await _raw_asgi_call(
        asgi_app,
        "/static/app.js",
        headers=[(b"range", b"bytes=0-4"), (b"if-range", overflow_date)],
    )
    ok = status_ims == 200 and status_ir == 200
    outcomes["invalid_http_date_overflow_dos"] = (ok, f"ims={status_ims}, ir={status_ir}")

    response = await client.get("/static/with-index/index.html?v=1%0d%0aInjected: yes", follow_redirects=False)
    location = response.headers.get("Location", "")
    raw_status, raw_headers, _ = await _raw_asgi_call(
        asgi_app, "/static/with-index/index.html", query=b"a=1\r\nSet-Cookie: evil=1#frag&b=%zz"
    )
    raw_loc = raw_headers.get("location", "")
    ok = (
        response.status_code == 302
        and "v=1%0d%0aInjected:" in location
        and "\r" not in location
        and "\n" not in location
        and raw_status == 302
        and "\r" not in raw_loc
        and "\n" not in raw_loc
        and "#" not in raw_loc
        and "%25zz" in raw_loc
    )
    outcomes["redirect_query_header_injection_resistance"] = (
        ok,
        f"status={response.status_code}, raw_loc={raw_loc!r}",
    )

    r_post_file = await client.post("/static/app.js")
    r_post_redir = await client.post("/static/with-index/index.html")
    ok = (
        r_post_file.status_code == 405
        and r_post_file.headers.get("Allow") == "GET, HEAD"
        and r_post_redir.status_code == 405
        and r_post_redir.headers.get("Allow") == "GET, HEAD"
    )
    outcomes["disallowed_http_methods"] = (
        ok,
        f"file={r_post_file.status_code}, redir={r_post_redir.status_code}",
    )

    response = await client.get("/static/app.js%00.txt")
    ok = response.status_code != 200
    outcomes["null_byte_encoded_path"] = (ok, f"status={response.status_code}")

    big_val = "gzip, " * 2000
    r_big = await client.get(
        "/static/app.js",
        headers={
            "Accept-Encoding": big_val,
            "If-None-Match": '"' + ("a" * 10000) + '"',
            "If-Modified-Since": "Mon, 01 Jan 1970 00:00:00 " + ("A" * 5000),
        },
    )
    outcomes["oversized_headers_dos_resistance"] = (r_big.status_code == 200, f"status={r_big.status_code}")

    if fixture.symlink_created:
        response = await client.get("/static/link-outside.txt")
        ok = response.status_code != 200 or outside_bytes not in response.content
        outcomes["symlink_escape_from_static_root"] = (ok, f"status={response.status_code}")

        r_var = await client.get("/static/symlink-variant.js", headers={"Accept-Encoding": "gzip"})
        ok = (
            r_var.status_code == 200
            and r_var.headers.get("Content-Encoding") is None
            and outside_bytes not in r_var.content
        )
        outcomes["compressed_variant_symlink_escape"] = (
            ok,
            f"status={r_var.status_code}, encoding={r_var.headers.get('Content-Encoding')}",
        )

        r_idx1 = await client.get("/static/symlink-index/", follow_redirects=False)
        r_idx2 = await client.get("/static/symlink-index", follow_redirects=False)
        ok = (
            r_idx1.status_code == 404
            and r_idx2.status_code == 404
            and outside_bytes not in r_idx1.content
            and outside_bytes not in r_idx2.content
        )
        outcomes["index_file_symlink_escape"] = (ok, f"slash={r_idx1.status_code}, noslash={r_idx2.status_code}")

        r_nest_gz = await client.get("/public/public.js", headers={"Accept-Encoding": "gzip"})
        r_nest_idx = await client.get("/public/sub/", follow_redirects=False)
        ok = (
            r_nest_gz.status_code == 200
            and r_nest_gz.headers.get("Content-Encoding") is None
            and outer_bytes not in r_nest_gz.content
            and r_nest_idx.status_code == 404
            and outer_bytes not in r_nest_idx.content
        )
        outcomes["nested_root_symlink_escape"] = (
            ok,
            f"gz_enc={r_nest_gz.headers.get('Content-Encoding')}, idx={r_nest_idx.status_code}",
        )

        s_ok, _, _ = await _raw_asgi_call(startup_asgi_app, "/startup/ok.txt")
        s_esc, _, b_esc = await _raw_asgi_call(startup_asgi_app, "/startup/escape-dir/secret.txt")
        ok = s_ok == 200 and s_esc == 404 and outside_bytes not in b_esc
        outcomes["startup_symlink_dir_cycle_and_escape"] = (ok, f"ok={s_ok}, escape={s_esc}")
    else:
        for name in (
            "symlink_escape_from_static_root",
            "compressed_variant_symlink_escape",
            "index_file_symlink_escape",
            "nested_root_symlink_escape",
            "startup_symlink_dir_cycle_and_escape",
        ):
            outcomes[name] = (None, "skipped (symlink unavailable)")

    return outcomes


def status_label(value: bool | None) -> str:
    if value is None:
        return "SKIP"
    return "PASS" if value else "FAIL"


def print_report(results: dict[str, ProbeOutcome]) -> None:
    table_data = [
        [
            probe_name,
            result.expected,
            f"{status_label(result.wsgi_ok)} ({result.wsgi_detail})",
            f"{status_label(result.asgi_ok)} ({result.asgi_detail})",
        ]
        for probe_name, result in results.items()
    ]
    print(tabulate(table_data, headers=["Probe", "Expected", "WSGI", "ASGI"], tablefmt="github"))
    print()
    findings = [name for name, result in results.items() if result.wsgi_ok is False or result.asgi_ok is False]
    if findings:
        print("Summary: Issues detected in the following probes!\n")
        for name in findings:
            print(f"\t- {name}")
    else:
        print("Summary: No issues detected.")


def run_probe() -> int:
    fixture = prepare_fixture()
    try:
        wsgi_app = ServeStatic(
            fallback_wsgi_app,
            root=fixture.static_root,
            prefix="/static/",
            index_file=True,
            autorefresh=True,
        )
        wsgi_app.add_files(fixture.inner_root, prefix="/public/")
        wsgi_app.add_files(fixture.outer_root, prefix="/internal/")

        asgi_app = ServeStaticASGI(
            fallback_asgi_app,
            root=fixture.static_root,
            prefix="/static/",
            index_file=True,
            autorefresh=True,
        )
        asgi_app.add_files(fixture.inner_root, prefix="/public/")
        asgi_app.add_files(fixture.outer_root, prefix="/internal/")

        startup_wsgi_app = ServeStatic(
            fallback_wsgi_app,
            root=fixture.startup_root,
            prefix="/startup/",
            autorefresh=False,
        )
        startup_asgi_app = ServeStaticASGI(
            fallback_asgi_app,
            root=fixture.startup_root,
            prefix="/startup/",
            autorefresh=False,
        )

        with httpx.Client(
            transport=httpx.WSGITransport(app=wsgi_app, raise_app_exceptions=False),
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity"},
        ) as wsgi_client:
            wsgi_results = check_sync_probes(wsgi_app, startup_wsgi_app, wsgi_client, fixture)

        async def _run_asgi() -> dict[str, tuple[bool | None, str]]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=asgi_app, raise_app_exceptions=False),
                base_url="http://testserver",
                headers={"Accept-Encoding": "identity"},
            ) as asgi_client:
                return await check_async_probes(asgi_app, startup_asgi_app, asgi_client, fixture)

        asgi_results = asyncio.run(_run_asgi())

        expected_by_probe = {
            "baseline_static": "serves known static file",
            "path_traversal_encoded_dotdot": "must not escape static root",
            "path_traversal_backslash": "must reject backslash traversal",
            "leading_double_slash_path": "must reject leading // non-canonical path",
            "overlong_utf8_traversal": "must reject overlong UTF-8 traversal",
            "direct_compressed_variant_request": "must not serve compressed variants directly",
            "direct_compressed_variant_uppercase": "must not serve uppercase compressed variants directly",
            "invalid_range_request_handling": "must return 416 without cache/ETag headers",
            "zero_suffix_and_malformed_range": "must return 416 for bytes=-0 and 200 for malformed ranges",
            "if_range_weak_etag_and_cross_encoding": "must ignore weak or mismatched-encoding If-Range",
            "invalid_http_date_overflow_dos": "must not crash on extreme timezone-offset HTTP dates",
            "redirect_query_header_injection_resistance": "must sanitize redirect query without CRLF or fragments",
            "disallowed_http_methods": "must return 405 for non-GET/HEAD methods",
            "null_byte_encoded_path": "must not serve null-byte-encoded path",
            "oversized_headers_dos_resistance": "must handle oversized request headers safely",
            "symlink_escape_from_static_root": "should not allow symlink breakout",
            "compressed_variant_symlink_escape": "must not serve out-of-root compressed variant symlinks",
            "index_file_symlink_escape": "must not serve out-of-root index file symlinks",
            "nested_root_symlink_escape": "must enforce inner root containment on nested roots",
            "startup_symlink_dir_cycle_and_escape": "must skip symlink dir cycles and out-of-root dirs at startup",
        }

        combined: dict[str, ProbeOutcome] = {}
        for probe_name, expected in expected_by_probe.items():
            wsgi_ok, wsgi_detail = wsgi_results[probe_name]
            asgi_ok, asgi_detail = asgi_results[probe_name]
            combined[probe_name] = ProbeOutcome(expected, wsgi_ok, asgi_ok, wsgi_detail, asgi_detail)

        print_report(combined)

        failures = [name for name, result in combined.items() if result.wsgi_ok is False or result.asgi_ok is False]
        return 1 if failures else 0
    finally:
        shutil.rmtree(fixture.temp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(run_probe())

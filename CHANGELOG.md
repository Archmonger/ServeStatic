# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
Using the following categories, list your changes in this order:
[Added, Changed, Deprecated, Removed, Fixed, Security]

Don't forget to remove deprecated code on each major release!
-->

## [Unreleased]

### Changed

- Moved `servestatic.utils.open_lazy` into a class method `servestatic.utils.AsyncFile.open_lazy`. This function was not documented as part of the public API, thus `servestatic` will not receive a major version revision for this change.

## [4.5.3] - 2026-12-29

### Fixed

- Byte-range `Range` headers now treat the range unit case-insensitively per RFC 9110 section 14.1, so `Bytes=0-1` and `BYTES=-3` are honoured instead of being ignored and returning the full file.
- The legacy `servestatic.compress` CLI now reports `root is not a directory: <path>` for a missing or non-directory root.
- The `servestatic` CLI now rejects a `src` path that exists but is not a directory with a clear error and exit code 2 instead of raising `NotADirectoryError` during the copy step.

## [4.5.2] - 2026-12-26

### Fixed

- A `Range: bytes=-0` request, which asks for a zero-length suffix, now returns `416 Range Not Satisfiable` instead of serving the whole file with `206 Partial Content`.
- Byte-range parsing now requires ASCII decimal digits per RFC 9110 instead of accepting Python `int()` syntax such as signs, underscores, internal spaces, or non-ASCII digits (for example `bytes=--1` or `bytes=-+0`); malformed `Range` headers are ignored and served as `200 OK`.
- `ServeStaticBase` now avoids registering an empty-string redirect key for a root `index_file`, handles prefix-root redirects consistently in `autorefresh=True` mode, and promotes re-added `(root, prefix)` entries to the front of `directories`.
- `scantree()` now skips broken, looping, or unreadable symlinks instead of crashing startup, and `MediaTypes` normalizes `extra_types` keys to lowercase so mixed-case custom filenames and extensions match.
- `parse_accept_encoding()` now rejects empty content codings and non-RFC-9110 `qvalue` strings.
- Fixed file descriptor and thread-pool cleanup bugs in `AsyncFile`, `AsyncFileIterator`, `AsyncToSyncIterator`, `FileServerASGI` (`zerocopysend`), and `FileServerWSGI` (idempotent `close()`, loop-agnostic execution across event loops, Trio cancel-shielded `close()`, closing async generators on early sync exit, closing handles on send/`start_response` errors or `response.close()`, and running iterator loop/executor cleanup even when `aclose()` raises a `BaseException`).
- `StaticFile` now merges `Vary: Accept-Encoding` with existing `Vary` values instead of overwriting them, assigns distinct strong ETags per compressed representation (so `If-None-Match` and `If-Range` match per encoding), and ignores malformed `If-Modified-Since` dates.
- `Redirect` now enforces `GET`/`HEAD` (`405 Method Not Allowed` for other methods).
- `ServeStaticASGI` and `FileServerASGI` now comma-join duplicate request headers, strip `scope["root_path"]` before static file lookup, preserve underscores in custom response header names, and omit bodies on `HEAD` in `NotFoundASGI` (with the same `HEAD` fix in `NotFoundWSGI`, plus safe `REQUEST_METHOD` lookup in `FileServerWSGI`).
- `ServeStaticMiddleware` now honours an injected `settings` object for `SERVESTATIC_KEEP_ONLY_HASHED_FILES`, `DEBUG`, and `STATIC_URL`, and registers prefixed `STATICFILES_DIRS` storages under their scoped URL prefix instead of exposing them at the bare static root in `autorefresh=True` mode.
- `FileServerASGI` now closes opened file handles and async file executors if sending `http.response.start` fails, and the `servestatic` CLI rejects `--clear` when the source directory is inside the destination directory.
- `Compressor.write_data()` now writes compressed variants atomically via a temporary file, preserves source file permissions and nanosecond `mtime`, matches `.css`/`.js` minification case-insensitively, and `compress.main()` now rejects nonexistent root directories.
- The `servestatic` CLI now rejects destinations inside the source directory, validates `Compressor` configuration before mutating the destination, and skips previously generated `.gz`/`.br`/`.zstd` variants when scanning for hashing/manifest generation on incremental re-runs while still hashing and adding source-shipped precompressed assets present in the source tree.
- `CompressedStaticFilesStorage`, `CompressedManifestStaticFilesStorage`, and `ManifestHashGenerator` now handle non-normalized relative paths, preserve subclass `manifest_strict = False`, use storage `base_location` in `stat_static_root()`, clean up `_new_files` tracking on errors, preserve exception `__notes__` and guard non-string `ValueError` arguments in `make_helpful_exception()`, support a symlink `STATIC_ROOT`, and preserve symlinked file aliases when hashing.
- Django system checks now distinguish unset settings from explicit `None` (flagging `SERVESTATIC_CHARSET=None` and `SERVESTATIC_AUTOREFRESH=None`), reject `bytes`-returning `os.PathLike` in `SERVESTATIC_ROOT`, and detect `ServeStaticMiddleware` subclasses in `servestatic.E001`.
- Legacy `servestatic.runserver_nostatic` now sets `default = True` on its `AppConfig` (so deprecation warnings and system checks run) and preserves `django.contrib.staticfiles` `runserver` inheritance.

### Security

- Enforced `path_within_root` on compressed `.gz`/`.br`/`.zstd` variants and `index_file` targets so `allow_unsafe_symlinks=False` cannot be bypassed via symlink variants or index files.
- Rejected leading `//` and NUL-byte (`\x00`) paths in `url_is_canonical()`, and matched compressed `.gz`/`.br`/`.zstd` suffixes case-insensitively in `is_compressed_variant()` to prevent direct variant access on case-insensitive file systems.
- Stopped `ServeStaticMiddleware.candidate_paths_for_url()` from double percent-decoding `request.path_info` via `url2pathname()`, preventing `SuspiciousFileOperation` crashes and non-canonical URL matching while preserving Windows separator normalization.
- Added ancestor cycle tracking and root-containment filtering to `scantree()` during startup scans so directory symlink cycles and out-of-root directory symlinks cannot hang startup or traverse outside the static root.
- Sanitized `QUERY_STRING` when building `Location` headers in `Redirect.get_response()` to prevent CRLF header injection, non-ASCII header bytes, and Django `BadHeaderError` crashes; valid percent-encoded sequences are preserved while stray `%`, `#`, and brackets are percent-encoded.

## [4.5.1] - 2026-12-01

### Fixed

- ASGI requests for static files with non-ASCII names are now served correctly. `ServeStaticASGI` previously applied the WSGI latin-1/UTF-8 path re-decode to `scope["path"]`, which the ASGI HTTP specification already provides as a decoded Unicode string, so those requests returned 404.

## [4.5.0] - 2026-11-23

### Changed

- `Accept-Encoding` handling now follows RFC 9110 qvalues: the acceptable variant with the highest qvalue is served (ties go to the smallest file), an explicitly requested `identity` is preferred when it has a higher qvalue than a compressed variant, `x-gzip` is treated as `gzip`, and the `*` wildcard is treated as accepting no codings. Header parsing is capped at 2048 bytes to avoid excessive work on attacker-controlled input.
- `If-None-Match` handling now follows RFC 9110 section 13.1.2: comparison is weak, so `W/` prefixes are ignored on both sides; the header may be `*` or a comma-separated list of entity tags; and opaque tags containing commas are parsed correctly. Header parsing is capped at 2048 bytes.
- Common per-file header tuples (`Content-Type`, `Cache-Control`, `Vary`, `Content-Encoding`, and `Access-Control-Allow-Origin`) are now interned and shared between static files, reducing memory use on sites with many static files. The cache is bounded so per-file custom header values cannot grow it without limit.
- `CompressedManifestStaticFilesStorage` now compresses hashed files first and copies those compressed variants for unhashed files whose contents are identical, avoiding a second compression pass whenever the hashed file produced variants.

### Fixed

- The `servestatic` CLI now exits with a non-zero status code when any file fails to hash or compress, and reports each error, including the file name, to standard error even when `--quiet` is used. Previously, errors were only logged to standard output and the command still exited `0`, which hid failures from CI and build scripts.
- Range requests now honour the `If-Range` header per RFC 9110 section 13.1.5. A strong entity tag must match exactly, weak entity tags never match, and a date must equal `Last-Modified`; otherwise the full representation is returned with `200` instead of a `206`, preventing clients from splicing ranges from different versions of a file.
- Generated ETags are now independent of the server's time zone, so servers in different time zones produce the same ETag for the same file and `If-None-Match`/`If-Range` keep working across them. ETags change once for servers not running in UTC.
- `416 Range Not Satisfiable` responses now carry only `Access-Control-Allow-Origin` (plus `Content-Range`) instead of all base headers. Cache headers, validators, and content headers are omitted so caches do not store the error response.
- `.woff` files are now served as `font/woff` (matching nginx since 2018), and `apple-app-site-association` files are served as `application/json`.
- `collectstatic` now removes a previously generated `.gz`, `.br`, or `.zstd` variant when compression of that encoding is no longer effective, so clients are not served stale compressed content under the current validators. Compressed files supplied as static sources are preserved rather than treated as stale variants.
- Reusing a hashed file's compressed variants for an identical unhashed file no longer leaves behind stale variants from a previous run (for example a `.br` file when only gzip compression is still effective), which could otherwise be served with the unhashed file's current validators.

## [4.4.1] - 2026-11-14

### Fixed

- `SERVESTATIC_IMMUTABLE_FILE_TEST` is now honoured by `ServeStaticMiddleware`. Previously the setting was read but ignored, because the middleware's manifest-based check never consulted the user-provided function or regex.

## [4.4.0] - 2026-10-02

### Added

- Support the ASGI `http.response.pathsend` extension for full-file sends. When the ASGI server advertises this extension (e.g. Granian), ServeStatic now offloads the file transmission to the server via `pathsend` instead of streaming the file through Python file IO. Range (sliced) requests continue to stream over `http.response.body` since `pathsend` has no slicing support.
- Support the ASGI `http.response.zerocopysend` extension (e.g. nonecorn or anycorn). When the ASGI server advertises this extension, ServeStatic offloads file transmission to the server via `zerocopysend`. Unlike `pathsend`, `zerocopysend` supports slicing, so both full-file and Range (sliced) requests are transmitted zero-copy. When a server advertises both extensions, `zerocopysend` is preferred for performance reasons.

### Changed

- Make the standalone ASGI/WSGI serving core compatible with the trio async backend. Thread-offload now detects the running async library (via sniffio, lazily and optionally) and dispatches to asyncio or trio, so ServeStatic no longer returns empty responses under trio-based servers (e.g. Anycorn `--worker-class trio`).

## [4.3.4] - 2026-09-07

### Fixed

- Prevent an unhandled `ValueError` crash when a request path contains a NUL byte (`%00`) that survives normalization, which could be triggered by an unauthenticated request to crash the server (DoS / log-flood).

## [4.3.3] - 2026-09-02

### Changed

- Parse the `Accept-Encoding` header rather than matching it as a substring. A coding refused with `q=0`, such as `gzip;q=0`, is no longer served, and a coding is only offered when its name appears as a whole token.

### Fixed

- Keep CORS / cache headers on `416` (Range Not Satisfiable) and `304` (Not Modified) responses, so that cross-origin media probes are not broken.

## [4.3.2] - 2026-09-01

### Changed

- Remove the redundant `packaging` build dependency.

## [4.3.1] - 2026-06-06

- Fix manifest file mangling during `collectstatic` dry run.

## [4.3.0] - 2026-04-09

### Fixed

- Fix a bug where the Django `collectstatic` command could crash when encountering static files that reference a URL containing query parameters.

## [4.2.0] - 2026-04-01

### Added

- Added new Django setting `SERVESTATIC_USE_STATIC_ROOT` to allow users to opt in to having `ServeStatic` scan all files within `STATIC_ROOT` at start-up.
- Add JavaScript and CSS minification support to the `servestatic` CLI command.
- Add JavaScript and CSS minification support to Django.

## [4.1.0] - 2026-03-07

!!! tip

    This release includes some changes to the default behavior of `ServeStatic` for security hardening. If you are affected by any of these changes, please read the relevant sections in the documentation on `allow_unsafe_symlinks`.

### Added

- Added support for `zstd` compression on Python 3.14+.
- Added support for the top-level `servestatic` module to run as a Django app.
- Added Django system checks to test for common misconfigurations.
- Added `allow_unsafe_symlinks` configuration option for WSGI/ASGI
- Added `SERVESTATIC_ALLOW_UNSAFE_SYMLINKS` configuration option for Django.
- Added `jxl` image support.

### Changed

- Improved event-loop handling for ASGI file iterator.
- Installing `servestatic` as a Django app is now the suggested configuration. A warning will appear if it is not detected in `INSTALLED_APPS` when `DEBUG` is `True`.
- `servestatic.runserver_nostatic` is no longer the recommended Django app installation path. This import path will be retained to ease `WhiteNoise` to `ServeStatic` migration, but now the documentation recommends to use the top-level `servestatic` module instead.

### Fixed

- Fixed a range-request edge case where the last byte could be requested but would not be served.

### Security

- Hardened `autorefresh` path matching to prevent potential path traversal or path clobbering.
- Hardened static file resolution to block symlink breakout by default. If your symlinks point to files outside of your static root, it is highly recommended to copy them instead.

## [4.0.0] - 2026-03-05

### Added

- Added `servestatic` CLI command for creating manifests, hashing, and compressing for static files.

### Changed

- Minimum python version is now 3.10.
- `immutable_file_test` now defaults to a regex matching the file name format generated by `servestatic --hash` (for example `app.db8f2edc0c8a.js`).

### Deprecated

- Calling the compression API via `python -m servestatic.compress` is now deprecated. Please use the `servestatic --compress` CLI instead.

### Fixed

- Fix race condition where `ServeStatic` could throw an exception when shutting down async file threads.

## [3.1.0] - 2025-06-10

### Added

- Added support for running `ServeStatic` in standalone WSGI/ASGI mode (without an app).

## [3.0.2] - 2025-06-03

### Fixed

- Fixed a bug where `ServeStaticASGI` was preventing compatibility with the `lifespan` protocol. All non-HTTP requests are now properly forwarded to the user's ASGI app.

## [3.0.1] - 2025-03-02

### Fixed

- Fixed compatibility between the two following Django settings: `SERVESTATIC_KEEP_ONLY_HASHED_FILES` and `SERVESTATIC_USE_MANIFEST`

## [3.0.0] - 2025-01-10

### Changed

- Drop Django 3.2 and 4.1 support.
- Any errors from threads in the `servestatic.compress` command are now raised.
- Compression code has been refactored to match upstream (WhiteNoise).

### Fixed

- Add `asgiref` to dependencies to fix import error.

## [2.1.1] - 2024-10-27

### Fixed

- Make sure WSGI `SlicedFile` is closed properly to prevent subtle bugs.

## [2.1.0] - 2024-10-02

### Added

- Support Python 3.13.

### Changed

- Query strings are now preserved during HTTP redirection.

## [2.0.1] - 2024-09-13

### Fixed

- Fix crash when running `manage.py collectstatic` when Django's `settings.py:STATIC_ROOT` is a `Path` object.

## [2.0.0] - 2024-09-12

### Added

- Django `settings.py:SERVESTATIC_USE_MANIFEST` will allow ServeStatic to use the Django manifest rather than scanning the filesystem.
    - When also using ServeStatic's `CompressedManifestStaticFilesStorage` backend, ServeStatic will no longer need to call `os.stat`.

### Changed

- Minimum python version is now 3.9.
- Django `setings.py:SERVESTATIC_USE_FINDERS` will now discover files strictly using the [finders API](https://docs.djangoproject.com/en/stable/ref/contrib/staticfiles/#finders-module). Previously, ServeStatic would also scan `settings.py:STATIC_ROOT` for files not found by the finders API.
- Async file reading is now done via threads rather than [`aiofiles`](https://github.com/Tinche/aiofiles) due [recent performance tests](https://github.com/mosquito/aiofile/issues/88#issuecomment-2314380621).
- `BaseServeStatic` has been renamed to `ServeStaticBase`.
- `AsgiFileServer` has been renamed to `FileServerASGI`.
- Lots of internal refactoring to improve performance, code quality, and maintainability.

## [1.2.0] - 2024-08-30

### Added

- Verbose Django `404` error page when `settings.py:DEBUG` is `True`

### Fixed

- Fix Django compatibility with third-party sync middleware.
    - ServeStatic Django middleware now only runs in async mode to avoid clashing with Django's internal usage of `asgiref.AsyncToSync`.
- Respect Django `settings.py:FORCE_SCRIPT_NAME` configuration value.

## [1.1.0] - 2024-08-27

### Added

- Files are now compressed within a thread pool to increase performance.

### Fixed

- Fix Django `StreamingHttpResponse must consume synchronous iterators` warning.
- Fix Django bug where file paths could fail to be followed on Windows.

## [1.0.0] - 2024-05-08

### Changed

- Forked from [`whitenoise`](https://github.com/evansd/whitenoise) to add ASGI support.

[Unreleased]: https://github.com/Archmonger/ServeStatic/compare/4.5.3...HEAD
[4.5.3]: https://github.com/Archmonger/ServeStatic/compare/4.5.2...4.5.3
[4.5.2]: https://github.com/Archmonger/ServeStatic/compare/4.5.1...4.5.2
[4.5.1]: https://github.com/Archmonger/ServeStatic/compare/4.5.0...4.5.1
[4.5.0]: https://github.com/Archmonger/ServeStatic/compare/4.4.1...4.5.0
[4.4.1]: https://github.com/Archmonger/ServeStatic/compare/4.4.0...4.4.1
[4.4.0]: https://github.com/Archmonger/ServeStatic/compare/4.3.4...4.4.0
[4.3.4]: https://github.com/Archmonger/ServeStatic/compare/4.3.3...4.3.4
[4.3.3]: https://github.com/Archmonger/ServeStatic/compare/4.3.2...4.3.3
[4.3.2]: https://github.com/Archmonger/ServeStatic/compare/4.3.1...4.3.2
[4.3.1]: https://github.com/Archmonger/ServeStatic/compare/4.3.0...4.3.1
[4.3.0]: https://github.com/Archmonger/ServeStatic/compare/4.2.0...4.3.0
[4.2.0]: https://github.com/Archmonger/ServeStatic/compare/4.1.0...4.2.0
[4.1.0]: https://github.com/Archmonger/ServeStatic/compare/4.0.0...4.1.0
[4.0.0]: https://github.com/Archmonger/ServeStatic/compare/3.1.0...4.0.0
[3.1.0]: https://github.com/Archmonger/ServeStatic/compare/3.0.2...3.1.0
[3.0.2]: https://github.com/Archmonger/ServeStatic/compare/3.0.1...3.0.2
[3.0.1]: https://github.com/Archmonger/ServeStatic/compare/3.0.0...3.0.1
[3.0.0]: https://github.com/Archmonger/ServeStatic/compare/2.1.1...3.0.0
[2.1.1]: https://github.com/Archmonger/ServeStatic/compare/2.1.0...2.1.1
[2.1.0]: https://github.com/Archmonger/ServeStatic/compare/2.0.1...2.1.0
[2.0.1]: https://github.com/Archmonger/ServeStatic/compare/2.0.0...2.0.1
[2.0.0]: https://github.com/Archmonger/ServeStatic/compare/1.2.0...2.0.0
[1.2.0]: https://github.com/Archmonger/ServeStatic/compare/1.1.0...1.2.0
[1.1.0]: https://github.com/Archmonger/ServeStatic/compare/1.0.0...1.1.0
[1.0.0]: https://github.com/Archmonger/ServeStatic/releases/tag/1.0.0

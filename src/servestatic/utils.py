from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import importlib
import os
import re
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType
from typing import TYPE_CHECKING, Concatenate, ParamSpec, TypeVar, cast

# The standalone ASGI/WSGI core only hard-depends on asgiref. To remain trio-
# compatible without adding a hard dependency on anyio/trio, we optionally use
# sniffio (pulled in by trio/anyio when one of those backends is in use) to detect
# the running async backend and dispatch to the appropriate thread-offload
# primitive. If sniffio isn't available we assume asyncio, which is safe because
# asymmetric asyncio-only code paths are the fallback used when no trio is present.

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
    from io import IOBase
    from os import PathLike

    from servestatic.responders import AsyncSlicedFile

P = ParamSpec("P")
T = TypeVar("T")

# This is the same size as wsgiref.FileWrapper
ASGI_BLOCK_SIZE = 8192


def get_block_size() -> int:
    return ASGI_BLOCK_SIZE


def current_async_library() -> str:
    """Return the name of the running async library ("asyncio", "trio", ...).

    Uses sniffio when available, falling back to "asyncio" otherwise. This mirrors
    how anyio reports the backend and keeps the dependency-free core safe. sniffio is
    an optional transitive dependency (pulled in by trio/anyio), so it is loaded
    dynamically to keep the dependency-free core and pyright's strict type check
    happy.
    """
    try:
        sniffio = importlib.import_module("sniffio")
    except ImportError:  # pragma: no cover - asyncio is assumed when sniffio is absent
        return "asyncio"
    try:
        return sniffio.current_async_library()
    except sniffio.AsyncLibraryNotFoundError:  # pragma: no cover - outside any async context
        return "asyncio"


async def run_async_in_thread(func: Callable[..., T], *args: object) -> T:
    """Run a blocking callable in a worker thread from the current async backend.

    This shim lets the standalone core run under both asyncio and trio without a
    hard dependency on anyio. Under asyncio it delegates to ``asyncio.to_thread``;
    under trio it uses ``trio.to_thread.run_sync``.
    """
    if current_async_library() == "trio":
        # trio is an optional backend; import it dynamically so the dependency-free
        # core (and pyright's strict type checking) never need it at build time.
        trio = importlib.import_module("trio")
        return await trio.to_thread.run_sync(func, *args)
    return await asyncio.to_thread(func, *args)


# Follow Django in treating URLs as UTF-8 encoded (which requires undoing the
# implicit ISO-8859-1 decoding applied in Python 3). Strictly speaking, URLs
# should only be ASCII anyway, but UTF-8 can be found in the wild.
def decode_path_info(path_info: str) -> str:
    return path_info.encode("iso-8859-1", "replace").decode("utf-8", "replace")


def ensure_leading_trailing_slash(path: str | None) -> str:
    path = (path or "").strip("/")
    return f"/{path}/" if path else "/"


# Recipients should treat x-gzip as equivalent to gzip:
# https://www.rfc-editor.org/rfc/rfc9110#section-8.4.1.3
CODING_ALIASES = MappingProxyType({"x-gzip": "gzip"})

# RFC 9110 section 12.4.2: qvalue = ( "0" [ "." 0*3DIGIT ] ) / ( "1" [ "." 0*3("0") ] )
_QVALUE_RE = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")


def parse_accept_encoding(header: str) -> Mapping[str, float]:
    """
    Return a mapping of content codings the client accepts to their qvalues,
    per RFC 9110 section 12.5.3.

    Refused codings, with ``q=0``, are omitted. The wildcard ``*`` is treated
    as accepting no codings.
    """
    if len(header) > 2048:
        # Protect against DoS attacks by limiting the length we're willing to parse
        return MappingProxyType({})

    # Content codings and parameter names are case-insensitive:
    # https://www.rfc-editor.org/rfc/rfc9110#section-8.4.1
    return _parse_accept_encoding(header.lower())


# Browsers send a limited set of Accept-Encoding headers, so cache parsed results
@functools.lru_cache
def _parse_accept_encoding(header: str) -> Mapping[str, float]:
    accepted: dict[str, float] = {}
    for part in header.split(","):
        stripped = part.strip()
        if not stripped:
            continue
        parsed = _parse_accept_encoding_part(stripped)
        if parsed is not None:
            coding, quality = parsed
            accepted[coding] = max(quality, accepted.get(coding, 0.0))
    return MappingProxyType(accepted)


def _parse_accept_encoding_part(part: str) -> tuple[str, float] | None:
    if part.startswith("*"):
        return None

    if ";" not in part:
        return CODING_ALIASES.get(part, part), 1.0

    coding, params = part.split(";", 1)
    coding = coding.strip()
    if not coding:
        return None
    params = params.strip()
    if params.startswith("q="):
        qvalue_str = params[2:]
        if not _QVALUE_RE.match(qvalue_str):
            return None
        quality = float(qvalue_str)
        if 0 < quality <= 1:
            return CODING_ALIASES.get(coding, coding), quality

    return None


def scantree(
    root: str | PathLike[str],
    *,
    should_descend: Callable[[str], bool] | None = None,
    _ancestors: frozenset[str] | None = None,
) -> Iterator[tuple[str, os.stat_result]]:
    """
    Recurse the given directory yielding (pathname, os.stat(pathname)) pairs
    """
    if _ancestors is None:
        _ancestors = frozenset({os.path.normcase(os.path.realpath(root))})
    for entry in os.scandir(root):
        try:
            if entry.is_dir():
                if should_descend is not None and not should_descend(entry.path):
                    continue
                real_dir = os.path.normcase(os.path.realpath(entry.path))
                if real_dir in _ancestors:
                    continue
                yield from scantree(
                    entry.path,
                    should_descend=should_descend,
                    _ancestors=_ancestors | {real_dir},
                )
            else:
                yield entry.path, entry.stat()
        except OSError:
            continue


def stat_files(paths: Iterable[str]) -> dict[str, os.stat_result]:
    """Stat a list of file paths via threads."""

    with concurrent.futures.ThreadPoolExecutor() as executor:
        futures = {abs_path: executor.submit(os.stat, abs_path) for abs_path in paths}
        return {abs_path: future.result() for abs_path, future in futures.items()}


class AsyncToSyncIterator:
    """Converts any async iterator to sync as efficiently as possible while retaining
    full compatibility with any environment.

    This converter must create a temporary event loop in a thread for two reasons:
    1. Allows us to stream the iterator instead of buffering all contents in memory.
    2. Allows the iterator to be used in environments where an event loop may not exist,
    or may be closed unexpectedly.
    """

    def __init__(self, iterator: AsyncIterable[bytes]) -> None:
        self.iterator = iterator

    def __iter__(self) -> Iterator[bytes]:
        # Create a dedicated event loop to run the async iterator on.
        loop = asyncio.new_event_loop()
        thread_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="ServeStatic-AsyncFile-Runtime"
        )
        generator = None
        try:
            # Convert from async to sync by stepping through the async iterator and yielding
            # the result of each step.
            generator = self.iterator.__aiter__()
            with contextlib.suppress(GeneratorExit, StopAsyncIteration):
                while True:
                    yield thread_executor.submit(loop.run_until_complete, generator.__anext__()).result()
        finally:
            try:
                aclose = getattr(generator, "aclose", None)
                if aclose is not None:
                    with (
                        contextlib.suppress(Exception),
                        concurrent.futures.ThreadPoolExecutor(
                            max_workers=1, thread_name_prefix="ServeStatic-AsyncFile-Close"
                        ) as close_executor,
                    ):
                        close_executor.submit(loop.run_until_complete, aclose()).result()
            finally:
                try:
                    loop.close()
                finally:
                    thread_executor.shutdown(wait=True)


def open_lazy(
    f: Callable[Concatenate[AsyncFile, P], Awaitable[T]],
) -> Callable[Concatenate[AsyncFile, P], Awaitable[T]]:
    """Decorator that ensures the file is open before calling a function.
    This can be turned into a @staticmethod on `AsyncFile` once we drop Python 3.9 compatibility.
    """

    @functools.wraps(f)
    async def wrapper(self: AsyncFile, *args: P.args, **kwargs: P.kwargs) -> T:
        if self.closed:
            msg = "I/O operation on closed file."
            raise ValueError(msg)
        if self.file_obj is None:
            self.file_obj = await self._execute(open, *self.open_args)
        return await f(self, *args, **kwargs)

    return wrapper


class AsyncFile:
    """An async clone of the Python `open` function that utilizes threads for async file IO.

    This currently only covers the file operations needed by ServeStatic, but could be expanded
    in the future."""

    def __init__(
        self,
        file_path: str | PathLike[str],
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
        closefd: bool = True,
        opener: Callable[[str, int], int] | None = None,
    ) -> None:
        self.open_args: tuple[object, ...] = (
            file_path,
            mode,
            buffering,
            encoding,
            errors,
            newline,
            closefd,
            opener,
        )
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ServeStatic-AsyncFile")
        self.file_obj: IOBase | None = cast("IOBase | None", None)
        self.closed = False
        self._executor_shutdown = False

    def _shutdown_executor(self) -> None:
        if self._executor_shutdown:
            return
        try:
            self.executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            return
        self._executor_shutdown = True

    async def _execute(self, func: Callable[..., T], *args: object) -> T:
        """Run a function in a dedicated thread (specific to each AsyncFile instance)."""
        if current_async_library() == "trio":
            # Under trio there is no asyncio loop; offload via trio's thread pool.
            trio = importlib.import_module("trio")
            return await trio.to_thread.run_sync(func, *args)
        return await asyncio.get_running_loop().run_in_executor(self.executor, func, *args)

    async def close(self) -> None:
        self.closed = True
        file_obj = self.file_obj
        self.file_obj = None
        try:
            if file_obj is not None:
                if current_async_library() == "trio":
                    trio = importlib.import_module("trio")
                    with trio.CancelScope(shield=True):
                        await trio.to_thread.run_sync(file_obj.close)
                else:
                    await self._execute(file_obj.close)
        finally:
            self._shutdown_executor()

    def _close_sync(self) -> None:
        self.closed = True
        file_obj = self.file_obj
        self.file_obj = None
        if file_obj is not None:
            with contextlib.suppress(Exception):
                file_obj.close()
        self._shutdown_executor()

    @open_lazy
    async def read(self, size: int = -1) -> bytes:
        if self.file_obj is None:
            msg = "File object was not opened"
            raise RuntimeError(msg)
        return await self._execute(self.file_obj.read, size)

    @open_lazy
    async def seek(self, offset: int, whence: int = 0) -> int:
        if self.file_obj is None:
            msg = "File object was not opened"
            raise RuntimeError(msg)
        return await self._execute(self.file_obj.seek, offset, whence)

    @open_lazy
    async def __aenter__(self) -> AsyncFile:  # noqa: PYI034
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        await self.close()

    def __del__(self) -> None:
        self._close_sync()


class EmptyAsyncIterator:
    """Placeholder async iterator for responses that have no content."""

    def __aiter__(self) -> EmptyAsyncIterator:
        return self

    async def __anext__(self) -> bytes:
        raise StopAsyncIteration


class AsyncFileIterator:
    """Async iterator that yields chunks of data from the provided async file."""

    def __init__(self, async_file: AsyncFile | AsyncSlicedFile) -> None:
        self.async_file = async_file
        self.block_size = get_block_size()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async with self.async_file as file:
            while True:
                chunk = await file.read(self.block_size)
                if not chunk:
                    break
                yield chunk

    def close(self) -> None:
        if isinstance(self.async_file, AsyncFile):
            self.async_file._close_sync()
        else:
            self.async_file.fileobj._close_sync()

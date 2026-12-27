from __future__ import annotations

import contextlib
import os
import re
import warnings
from posixpath import normpath
from typing import TYPE_CHECKING
from wsgiref.headers import Headers

from servestatic.media_types import MediaTypes
from servestatic.responders import (
    IsDirectoryError,
    MissingFileError,
    Redirect,
    StaticFile,
)
from servestatic.utils import ensure_leading_trailing_slash, scantree

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


class ServeStaticBase:
    # Ten years is what nginx sets a max age if you use 'expires max;'
    # so we'll follow its lead
    FOREVER = 10 * 365 * 24 * 60 * 60
    DEFAULT_IMMUTABLE_FILE_TEST = re.compile(r"^.+\.[0-9a-f]{12}\..+$")

    __call__: Callable
    """Subclasses must implement `__call__`."""

    def __init__(
        self,
        application: Callable | None,
        root: Path | str | None = None,
        prefix: str | None = None,
        *,
        autorefresh: bool = False,
        max_age: int | None = 60,
        allow_all_origins: bool = True,
        charset: str = "utf-8",
        mimetypes: dict[str, str] | None = None,
        add_headers_function: Callable[[Headers, str, str], None] | None = None,
        index_file: str | bool | None = None,
        immutable_file_test: Callable[[str, str], bool] | str | None = None,
        allow_unsafe_symlinks: bool = False,
    ) -> None:
        self.autorefresh = autorefresh
        self.max_age = max_age
        self.allow_all_origins = allow_all_origins
        self.charset = charset
        self.add_headers_function = add_headers_function
        self._immutable_file_test = immutable_file_test
        self._immutable_file_test_regex: re.Pattern | None = None
        self.allow_unsafe_symlinks = allow_unsafe_symlinks
        self.media_types = MediaTypes(extra_types=mimetypes)
        self.application = application
        self.files: dict[str, StaticFile | Redirect] = {}
        self.directories: list[tuple[str, str]] = []

        if index_file is True:
            self.index_file: str | None = "index.html"
        elif isinstance(index_file, str):
            self.index_file = index_file
        else:
            self.index_file = None

        if isinstance(immutable_file_test, str):
            self.user_immutable_file_test = re.compile(immutable_file_test)
        else:
            self.user_immutable_file_test = immutable_file_test

        if root is not None:
            self.add_files(root, prefix)

        self.initialize()

    def initialize(self) -> None:
        """Perform any necessary setup/initialization steps."""
        msg = "Subclasses must implement this method."
        raise NotImplementedError(msg)

    def insert_directory(self, root: str | os.PathLike[str], prefix: str) -> None:
        root = os.fspath(root)
        # Later calls to `add_files` overwrite earlier ones, hence we need
        # to store the list of directories in reverse order so later ones
        # match first when they're checked in "autorefresh" mode. If the same
        # (root, prefix) is added again, promote it to the front.
        with contextlib.suppress(ValueError):
            self.directories.remove((root, prefix))
        self.directories.insert(0, (root, prefix))

    def add_files(self, root: str | os.PathLike[str], prefix: str | None = None) -> None:
        root = os.path.abspath(root)
        root = root.rstrip(os.path.sep) + os.path.sep
        prefix = ensure_leading_trailing_slash(prefix)
        if self.autorefresh:
            self.insert_directory(root, prefix)
        elif os.path.isdir(root):
            self.update_files_dictionary(root, prefix)
        else:
            warnings.warn(f"No directory at: {root}", stacklevel=3)

    def update_files_dictionary(self, root: str, prefix: str) -> None:
        # Build a mapping from paths to the results of `os.stat` calls
        # so we only have to touch the filesystem once
        stat_cache = dict(scantree(root, should_descend=lambda path: self.path_within_root(root, path)))
        for path in stat_cache:
            relative_path = path[len(root) :]
            relative_url = relative_path.replace("\\", "/")
            url = prefix + relative_url
            self.add_file_to_dictionary(url, path, root=root, stat_cache=stat_cache)

    def add_file_to_dictionary(
        self,
        url: str,
        path: str,
        root: str | os.PathLike[str] | None = None,
        stat_cache: dict[str, os.stat_result] | None = None,
    ) -> None:
        if root and not self.path_within_root(root, path):
            return
        if self.is_compressed_variant(path, stat_cache=stat_cache):
            return
        if self.index_file is not None and url.endswith(f"/{self.index_file}"):
            index_url = url[: -len(self.index_file)]
            index_no_slash = index_url.rstrip("/")
            self.files[url] = self.redirect(url, index_url)
            if index_no_slash:
                self.files[index_no_slash] = self.redirect(index_no_slash, index_url)
            url = index_url
        static_file = self.get_static_file(path, url, stat_cache=stat_cache, root=root)
        self.files[url] = static_file

    def find_file(self, url: str) -> StaticFile | Redirect | None:
        # Optimization: bail early if the URL can never match a file
        if self.index_file is None and url.endswith("/"):
            return
        if not self.url_is_canonical(url):
            return
        for path in self.candidate_paths_for_url(url):
            with contextlib.suppress(MissingFileError):
                return self.find_file_at_path(path, url, root=self._find_root_for_path(path, url=url))
        return None

    def _find_root_for_path(self, path: str, url: str | None = None) -> str | None:
        matching_roots: list[str] = []
        for root, prefix in self.directories:
            if url is not None and not (
                url.startswith(prefix) or (self.index_file is not None and prefix != "/" and url == prefix.rstrip("/"))
            ):
                continue
            if self.path_within_root(root, path):
                matching_roots.append(root)
        if not matching_roots:
            return None
        # Choose the most specific (deepest) matching root so a broader outer
        # root cannot relax containment checks for a nested inner root.
        return max(
            matching_roots,
            key=lambda r: len(os.path.normpath(r))
            if getattr(self, "allow_unsafe_symlinks", False)
            else len(os.path.realpath(r)),
        )

    def candidate_paths_for_url(self, url: str) -> Iterator[str]:
        for root, prefix in self.directories:
            if url.startswith(prefix):
                path = os.path.join(root, url[len(prefix) :])
                if self.path_within_root(root, path):
                    yield path
            elif self.index_file is not None and prefix != "/" and url == prefix.rstrip("/"):
                yield root

    def path_within_root(self, root: str | os.PathLike[str], path: str | os.PathLike[str]) -> bool:
        normalized_root = os.path.normpath(os.fspath(root))
        normalized_path = os.path.normpath(os.fspath(path))

        if not self._path_is_within(normalized_root, normalized_path):
            return False
        if getattr(self, "allow_unsafe_symlinks", False):
            return True

        try:
            resolved_root = os.path.realpath(normalized_root)
            resolved_path = os.path.realpath(normalized_path)
        except ValueError:
            # A raw NUL byte (e.g. from a request path containing %00) survives
            # normpath() but makes realpath() raise. Treat such a path as being
            # outside the root (i.e. not found/forbidden) rather than letting an
            # unhandled ValueError propagate and crash the request.
            return False
        return self._path_is_within(resolved_root, resolved_path)

    @staticmethod
    def _path_is_within(root: str, path: str) -> bool:
        with contextlib.suppress(ValueError):
            return os.path.commonpath((root, path)) == root
        return False

    def find_file_at_path(
        self,
        path: str,
        url: str,
        root: str | os.PathLike[str] | None = None,
    ) -> StaticFile | Redirect:
        if self.is_compressed_variant(path):
            raise MissingFileError(path)

        if self.index_file is not None:
            if url.endswith("/"):
                path = os.path.join(path, self.index_file)
                if root and not self.path_within_root(root, path):
                    raise MissingFileError(path)
                return self.get_static_file(path, url, root=root)
            if url.endswith(f"/{self.index_file}"):
                if (not root or self.path_within_root(root, path)) and os.path.isfile(path):
                    return self.redirect(url, url[: -len(self.index_file)])
            else:
                try:
                    return self.get_static_file(path, url, root=root)
                except IsDirectoryError:
                    index_path = os.path.join(path, self.index_file)
                    if (not root or self.path_within_root(root, index_path)) and os.path.isfile(index_path):
                        return self.redirect(url, f"{url}/")
            raise MissingFileError(path)

        return self.get_static_file(path, url, root=root)

    @staticmethod
    def url_is_canonical(url: str) -> bool:
        """
        Check that the URL path is in canonical format i.e. has normalised
        slashes and no path traversal elements
        """
        if "\\" in url or "\x00" in url or url.startswith("//"):
            return False
        normalised = normpath(url)
        if url.endswith("/") and url != "/":
            normalised += "/"
        return normalised == url

    @staticmethod
    def is_compressed_variant(path: str, stat_cache: dict[str, os.stat_result] | None = None) -> bool:
        path_lower = path.lower()
        for suffix in (".gz", ".br", ".zstd"):
            if path_lower.endswith(suffix):
                uncompressed_path = path[: -len(suffix)]
                if stat_cache is None:
                    return os.path.isfile(uncompressed_path)
                return uncompressed_path in stat_cache
        return False

    def get_static_file(
        self,
        path: str,
        url: str,
        stat_cache: dict[str, os.stat_result] | None = None,
        root: str | os.PathLike[str] | None = None,
    ) -> StaticFile:
        # Optimization: bail early if file does not exist
        if stat_cache is None and not os.path.exists(path):
            raise MissingFileError(path)
        headers = Headers([])
        self.add_mime_headers(headers, path, url)
        self.add_cache_headers(headers, path, url)
        if self.allow_all_origins:
            headers["Access-Control-Allow-Origin"] = "*"
        if self.add_headers_function is not None:
            self.add_headers_function(headers, path, url)
        encodings = {"zstd": f"{path}.zstd", "gzip": f"{path}.gz", "br": f"{path}.br"}
        if root is not None:
            encodings = {enc: alt for enc, alt in encodings.items() if self.path_within_root(root, alt)}
        return StaticFile(
            path,
            headers.items(),
            stat_cache=stat_cache,
            encodings=encodings,
        )

    def add_mime_headers(self, headers: Headers, path: str, url: str) -> None:
        media_type = self.media_types.get_type(path)
        params = {"charset": str(self.charset)} if media_type.startswith("text/") else {}
        headers.add_header("Content-Type", str(media_type), **params)

    def add_cache_headers(self, headers: Headers, path: str, url: str) -> None:
        if self.immutable_file_test(path, url):
            headers["Cache-Control"] = f"max-age={self.FOREVER}, public, immutable"
        elif self.max_age is not None:
            headers["Cache-Control"] = f"max-age={self.max_age}, public"

    def immutable_file_test(self, path: str, url: str) -> bool:
        """
        This should be implemented by sub-classes (see e.g. ServeStaticMiddleware)
        or by setting the `immutable_file_test` config option
        """
        if self.user_immutable_file_test is not None:
            if callable(self.user_immutable_file_test):
                return self.user_immutable_file_test(path, url)
            return bool(self.user_immutable_file_test.search(url))
        return bool(self.DEFAULT_IMMUTABLE_FILE_TEST.search(url))

    def redirect(self, from_url: str, to_url: str) -> Redirect:
        """
        Return a relative 302 redirect

        We use relative redirects as we don't know the absolute URL the app is
        being hosted under
        """
        if to_url == f"{from_url}/":
            relative_url = from_url.rsplit("/", maxsplit=1)[-1] + "/"
        elif self.index_file is not None and from_url == to_url + self.index_file:
            relative_url = "./"
        else:
            msg = f"Cannot handle redirect: {from_url} > {to_url}"
            raise ValueError(msg)
        headers = {"Cache-Control": f"max-age={self.max_age}, public"} if self.max_age is not None else {}
        return Redirect(relative_url, headers=headers)

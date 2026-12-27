from __future__ import annotations

import argparse
import contextlib
import gzip
import os
import re
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from importlib import import_module
from io import BytesIO
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

try:
    import brotli
except ImportError:  # pragma: no cover
    brotli = None

try:
    zstd = import_module("compression.zstd")
except ImportError:  # pragma: no cover
    zstd = None

try:
    import rcssmin  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    rcssmin = None

try:
    import rjsmin  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    rjsmin = None


class Compressor:
    # Extensions that it's not worth trying to compress
    SKIP_COMPRESS_EXTENSIONS = (
        # Images
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "jxl",
        "avif",
        # Compressed files
        "zip",
        "gz",
        "tgz",
        "bz2",
        "tbz",
        "xz",
        "br",
        "zstd",
        # Flash
        "swf",
        "flv",
        # Fonts
        "woff",
        "woff2",
        # Video
        "3gp",
        "3gpp",
        "asf",
        "avi",
        "m4v",
        "mov",
        "mp4",
        "mpeg",
        "mpg",
        "webm",
        "wmv",
    )

    def __init__(
        self,
        extensions: Iterable[str] | None = None,
        use_gzip: bool = True,
        use_brotli: bool = True,
        use_zstd: bool = True,
        minify: bool = False,
        zstd_dict: str | os.PathLike[str] | bytes | bytearray | memoryview | object | None = None,
        zstd_dict_is_raw: bool = False,
        zstd_level: int | None = None,
        log: Callable[[str], None] = print,
        quiet: bool = False,
    ) -> None:
        logger = (lambda _: None) if quiet else log
        if extensions is None:
            extensions = self.SKIP_COMPRESS_EXTENSIONS
        self.extension_re = self.get_extension_re(extensions)
        self.use_gzip = use_gzip
        if use_brotli and brotli is None:
            logger("Warning: Brotli compression requested but brotli is not installed. Skipping Brotli output.")
        self.use_brotli = use_brotli and (brotli is not None)
        if use_zstd and zstd is None:
            logger(
                "Warning: Zstandard compression requested but compression.zstd is unavailable. Skipping Zstandard output."
            )
        if zstd_dict is not None and zstd is None:
            msg = "Zstandard dictionary support requires Python 3.14+ with compression.zstd available"
            raise RuntimeError(msg)
        self.use_zstd = use_zstd and (zstd is not None)
        # Suffixes this compressor may write. Used to clean up variants which
        # are no longer valid after a file's contents change.
        suffixes = []
        if self.use_zstd:
            suffixes.append(".zstd")
        if self.use_brotli:
            suffixes.append(".br")
        if self.use_gzip:
            suffixes.append(".gz")
        self.suffixes = tuple(suffixes)
        # Full paths which are static sources rather than generated variants.
        # Storage backends populate this before compressing so that supplied
        # compressed files are not removed as stale.
        self._protected_paths: Collection[str] = ()
        self.zstd_level = zstd_level
        self.zstd_dict = self.load_zstd_dictionary(zstd_dict, is_raw=zstd_dict_is_raw)
        self.log = logger
        self.minify = minify
        if self.minify and (rcssmin is None or rjsmin is None):
            error_msg = "Minification requested but rcssmin or rjsmin is not installed."
            raise ImportError(error_msg)

    @staticmethod
    def load_zstd_dictionary(
        zstd_dict: str | os.PathLike[str] | bytes | bytearray | memoryview | object | None,
        *,
        is_raw: bool = False,
    ) -> object | None:
        if zstd_dict is None:
            return None
        if zstd is None:
            msg = "Zstandard is not available"
            raise RuntimeError(msg)
        if isinstance(zstd_dict, (str, os.PathLike)):
            with open(zstd_dict, "rb") as f:
                zstd_dict = f.read()
        if isinstance(zstd_dict, (bytes, bytearray, memoryview)):
            return zstd.ZstdDict(bytes(zstd_dict), is_raw=is_raw)
        # Allow callers to provide a pre-built zstd dictionary object.
        return zstd_dict

    @staticmethod
    def get_extension_re(extensions: Iterable[str]) -> re.Pattern[str]:
        if not extensions:
            return re.compile(r"^$")
        return re.compile(rf"\.({'|'.join(map(re.escape, extensions))})$", re.IGNORECASE)

    def should_compress(self, filename: str) -> bool:
        return not self.extension_re.search(filename)

    def compress(self, path: str | os.PathLike[str], protected_paths: Collection[str] | None = None) -> list[str]:
        path = os.fspath(path)
        protected: Collection[str] = (
            getattr(self, "_protected_paths", ()) if protected_paths is None else protected_paths
        )
        filenames = []
        with open(path, "rb") as f:
            stat_result = os.fstat(f.fileno())
            data = f.read()

        if self.minify:
            path_lower = path.lower()
            if path_lower.endswith(".css"):
                with contextlib.suppress(UnicodeDecodeError):
                    data = rcssmin.cssmin(data.decode("utf-8")).encode("utf-8")  # type: ignore
            elif path_lower.endswith(".js"):
                with contextlib.suppress(UnicodeDecodeError):
                    data = rjsmin.jsmin(data.decode("utf-8")).encode("utf-8")  # type: ignore

        size = len(data)
        if self.use_zstd:
            compressed = self.compress_zstd(data, level=self.zstd_level, zstd_dict=self.zstd_dict)
            if self.is_compressed_effectively("Zstandard", path, size, compressed):
                filenames.append(self.write_data(path, compressed, ".zstd", stat_result))
            else:
                self.remove_stale(path + ".zstd", protected)

        if self.use_brotli:
            compressed = self.compress_brotli(data)
            if self.is_compressed_effectively("Brotli", path, size, compressed):
                filenames.append(self.write_data(path, compressed, ".br", stat_result))
            else:
                self.remove_stale(path + ".br", protected)

        if self.use_gzip:
            compressed = self.compress_gzip(data)
            if self.is_compressed_effectively("Gzip", path, size, compressed):
                filenames.append(self.write_data(path, compressed, ".gz", stat_result))
            else:
                self.remove_stale(path + ".gz", protected)

        return filenames

    @staticmethod
    def compress_gzip(data: bytes) -> bytes:
        output = BytesIO()
        # Explicitly set mtime to 0 so gzip content is fully determined
        # by file content (0 = "no timestamp" according to gzip spec)
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=9, mtime=0) as gz_file:
            gz_file.write(data)
        return output.getvalue()

    @staticmethod
    def compress_brotli(data: bytes) -> bytes:
        if brotli is None:
            msg = "Brotli is not installed"
            raise RuntimeError(msg)
        return brotli.compress(data)

    @staticmethod
    def compress_zstd(data: bytes, level: int | None = None, zstd_dict: object | None = None) -> bytes:
        if zstd is None:
            msg = "Zstandard is not available"
            raise RuntimeError(msg)
        kwargs = {}
        if level is not None:
            kwargs["level"] = level
        if zstd_dict is not None:
            kwargs["zstd_dict"] = zstd_dict
        return zstd.compress(data, **kwargs)

    def is_compressed_effectively(self, encoding_name: str, path: str, orig_size: int, data: bytes) -> bool:
        compressed_size = len(data)
        is_effective = False if orig_size == 0 else compressed_size / orig_size <= 0.95
        if is_effective:
            self.log(f"{encoding_name} compressed {path} ({orig_size // 1024}K -> {compressed_size // 1024}K)")
        else:
            self.log(f"Skipping {path} ({encoding_name} compression not effective)")
        return is_effective

    @staticmethod
    def remove_stale(filename: str, protected_paths: Collection[str] = ()) -> None:
        """
        Remove a compressed variant which is no longer a valid representation
        of the current file contents.

        Missing files are ignored so that a first compression run, which has no
        previous variants to clean up, does not fail. Paths in
        ``protected_paths`` are left alone so that compressed files supplied as
        static sources are not mistaken for generated variants.
        """
        if filename in protected_paths or not os.path.isfile(filename):
            return
        with contextlib.suppress(FileNotFoundError):
            os.remove(filename)

    @staticmethod
    def write_data(path: str, data: bytes, suffix: str, stat_result: os.stat_result) -> str:
        filename = path + suffix
        directory = os.path.dirname(filename) or "."
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".servestatic-", suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp_path, stat.S_IMODE(stat_result.st_mode))
            os.utime(tmp_path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))
            os.replace(tmp_path, filename)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
            raise
        return filename


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Search for all files inside <root> *not* matching "
        "<extensions> and produce compressed versions with "
        "'.gz', '.br', and '.zstd' suffixes (as long as this results in a "
        "smaller file)"
    )
    parser.add_argument("-q", "--quiet", help="Don't produce log output", action="store_true")
    parser.add_argument(
        "--no-gzip",
        help="Don't produce gzip '.gz' files",
        action="store_false",
        dest="use_gzip",
    )
    parser.add_argument(
        "--no-brotli",
        help="Don't produce brotli '.br' files",
        action="store_false",
        dest="use_brotli",
    )
    parser.add_argument(
        "--no-zstd",
        help="Don't produce zstd '.zstd' files",
        action="store_false",
        dest="use_zstd",
    )
    parser.add_argument(
        "--zstd-dict",
        help="Path to a zstd dictionary file.",
    )
    parser.add_argument(
        "--zstd-dict-raw",
        help="Treat the zstd dictionary as raw content.",
        action="store_true",
    )
    parser.add_argument(
        "--zstd-level",
        help="Compression level for zstd output.",
        type=int,
    )
    parser.add_argument("root", help="Path root from which to search for files")
    default_exclude = ", ".join(Compressor.SKIP_COMPRESS_EXTENSIONS)
    parser.add_argument(
        "extensions",
        nargs="*",
        help=f"File extensions to exclude from compression (default: {default_exclude})",
        default=Compressor.SKIP_COMPRESS_EXTENSIONS,
    )
    args = parser.parse_args(argv)
    if not os.path.isdir(args.root):
        parser.error(f"Root directory '{args.root}' does not exist.")

    compressor = Compressor(
        extensions=args.extensions,
        use_gzip=args.use_gzip,
        use_brotli=args.use_brotli,
        use_zstd=args.use_zstd,
        zstd_dict=args.zstd_dict,
        zstd_dict_is_raw=args.zstd_dict_raw,
        zstd_level=args.zstd_level,
        quiet=args.quiet,
    )

    futures = []
    with ThreadPoolExecutor() as executor:
        for dirpath, _dirs, files in os.walk(args.root):
            futures.extend(
                executor.submit(compressor.compress, os.path.join(dirpath, filename))
                for filename in files
                if compressor.should_compress(filename)
            )
        # Trigger any errors
        for future in as_completed(futures):
            future.result()

    return 0


if __name__ == "__main__":  # pragma: no cover
    from warnings import warn

    # Note: To simplify WhiteNoise -> ServeStatic migration, the capability to run this file directly will be retained long-term,
    # but it is not recommended. Future updates will be made to our new CLI, and not to this interface.
    warn(
        "Calling this file directly is deprecated. Use the 'servestatic --compress' command instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    raise SystemExit(main())

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from servestatic.compress import Compressor
from servestatic.manifest_hash import ManifestHashGenerator


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Process static files: copy, optionally hash, and compress.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    # Operation flags
    parser.add_argument(
        "--all",
        action="store_true",
        help="Perform all operations (equivalent to --hash --manifest --compress).",
    )
    parser.add_argument(
        "--hash",
        action="store_true",
        help="Generate hashed versions of files.",
    )
    parser.add_argument(
        "--manifest",
        action="store_true",
        help="Generate a manifest file (staticfiles.json).",
    )
    parser.add_argument(
        "--compress",
        action="store_true",
        help="Generate compressed versions (gzip/zstd/brotli) of files.",
    )
    parser.add_argument(
        "--minify",
        action="store_true",
        help="Minify CSS and JS files.",
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Empty the destination directory before processing.",
    )
    parser.add_argument(
        "--merge-manifest",
        action="store_true",
        help="Merge the new manifest with an existing manifest in the dest directory. Fails if the existing manifest is not found.",
    )
    parser.add_argument(
        "--copy-original",
        action="store_true",
        help="Copy the original unhashed files into the dest directory alongside the hashed versions (only applies with --hash).",
    )

    # Compression specific flags
    parser.add_argument(
        "--no-gzip",
        action="store_false",
        dest="use_gzip",
        help="Don't produce gzip '.gz' files (only applies with --compress).",
    )
    parser.add_argument(
        "--no-brotli",
        action="store_false",
        dest="use_brotli",
        help="Don't produce brotli '.br' files (only applies with --compress).",
    )
    parser.add_argument(
        "--no-zstd",
        action="store_false",
        dest="use_zstd",
        help="Don't produce zstd '.zstd' files (only applies with --compress).",
    )
    parser.add_argument(
        "--zstd-dict",
        help="Path to a zstd dictionary file (only applies with --compress).",
    )
    parser.add_argument(
        "--zstd-dict-raw",
        action="store_true",
        help="Treat the zstd dictionary as raw content (only applies with --compress).",
    )
    parser.add_argument(
        "--zstd-level",
        type=int,
        help="Compression level for zstd output (only applies with --compress).",
    )

    # General flags
    parser.add_argument("-q", "--quiet", action="store_true", help="Don't produce log output.")
    parser.add_argument(
        "-e",
        "--exclude",
        action="append",
        help="Glob pattern(s) to exclude from processing (compression/hashing). These files are still copied.",
    )

    # Positional arguments
    parser.add_argument("src", help="Source directory containing static files.")
    parser.add_argument("dest", help="Destination directory for processed files.")

    args = parser.parse_args(argv)

    if args.merge_manifest:
        args.manifest = True

    if args.all:
        args.hash = True
        args.manifest = True
        args.compress = True

    if not (args.hash or args.manifest or args.compress):
        parser.error("At least one of --hash, --manifest, --compress, or --all must be provided. Use --help for usage.")

    src_path = Path(args.src).resolve()
    dest_path = Path(args.dest).resolve()

    if not src_path.exists():
        parser.error(f"Source directory '{src_path}' does not exist.")
    if not src_path.is_dir():
        parser.error(f"Source path '{src_path}' is not a directory.")
    if src_path == dest_path:
        parser.error("Source and destination directories cannot be the same.")
    if dest_path.is_relative_to(src_path):
        parser.error("Destination directory cannot be inside the source directory.")
    if args.clear and src_path.is_relative_to(dest_path):
        parser.error("Cannot use --clear when the source directory is inside the destination directory.")

    existing_manifest_data = {}
    existing_manifest_paths = {}
    manifest_path_file = dest_path / "staticfiles.json"
    if args.merge_manifest:
        if not manifest_path_file.exists():
            parser.error(f"Existing manifest not found at '{manifest_path_file}' for merging.")
        try:
            with open(manifest_path_file, encoding="utf-8") as f:
                existing_manifest_data = json.load(f)
                if not isinstance(existing_manifest_data, dict):
                    parser.error("Existing manifest must be a JSON object.")
                existing_manifest_paths = existing_manifest_data.get("paths", {})
                if not isinstance(existing_manifest_paths, dict):
                    parser.error("Existing manifest 'paths' must be a JSON object.")
        except Exception as e:
            parser.error(f"Failed to read existing manifest: {e}")

    log = (lambda _: None) if args.quiet else print

    compressor = (
        Compressor(
            use_gzip=args.use_gzip,
            use_brotli=args.use_brotli,
            use_zstd=args.use_zstd,
            zstd_dict=args.zstd_dict,
            zstd_dict_is_raw=args.zstd_dict_raw,
            zstd_level=args.zstd_level,
            minify=args.minify,
            quiet=args.quiet,
            log=log,
            # We explicitly rely on the compressor class's default extension exclusion filter
        )
        if args.compress
        else None
    )

    def is_excluded(path: Path) -> bool:
        if not args.exclude:
            return False
        rel_path = path.relative_to(dest_path).as_posix()
        return any(
            fnmatch.fnmatch(rel_path, pattern) or fnmatch.fnmatch(path.name, pattern) for pattern in args.exclude
        )

    if args.clear and dest_path.exists():
        log(f"Clearing destination directory {dest_path}...")
        for item in dest_path.iterdir():
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()

    # 1. Copy src to dest (ensure dest exists)
    log(f"Copying files from {src_path} to {dest_path}...")
    shutil.copytree(src_path, dest_path, dirs_exist_ok=True)

    # Gather files in dest to process
    files_to_process = []
    excluded_files = []
    # Using os.walk for efficiency
    for dirpath, _dirs, files in os.walk(dest_path):
        file_set = set(files)
        for filename in files:
            p = Path(dirpath) / filename
            # Skip manifest itself if it exists (though usually created later)
            if p.name == "staticfiles.json":
                continue
            # Skip compressed variants generated by an earlier run whose
            # uncompressed counterpart exists. Assets present in the source
            # tree (for example source-shipped .gz assets) are still processed.
            relative_dest_path = p.relative_to(dest_path)
            if any(
                filename.endswith(suffix)
                and filename[: -len(suffix)] in file_set
                and not (src_path / relative_dest_path).is_file()
                for suffix in (".gz", ".br", ".zstd")
            ):
                continue

            # Check exclusions
            if is_excluded(p):
                excluded_files.append(p)
                continue

            files_to_process.append(p)

    # Set to True if any file fails to hash or compress, so we can exit non-zero
    had_errors = False

    def log_error(message: str) -> None:
        # Errors are always written to stderr, even with --quiet
        sys.stderr.write(f"{message}\n")

    # 2. Hashing and Manifest
    manifest_paths = {}
    if args.hash or args.manifest:
        # First, add all files to the manifest (even excluded ones, to map them to themselves)
        for p in files_to_process + excluded_files:
            rel_path = p.relative_to(dest_path).as_posix()
            manifest_paths[rel_path] = rel_path

    if args.hash:
        log("Hashing files...")
        generator = ManifestHashGenerator(
            root=dest_path,
            keep_original=args.copy_original,
            quiet=args.quiet,
            log=log,
        )

        # Then overwrite the mapped path with the hashed path for processed files
        with ThreadPoolExecutor() as executor:
            futures = {executor.submit(generator.process, p): p for p in files_to_process}
            for future in as_completed(futures):
                try:
                    rel_original, rel_hashed = future.result()
                    manifest_paths[rel_original] = rel_hashed
                except Exception as e:
                    had_errors = True
                    log_error(f"Error hashing {futures[future]}: {e}")

    # Write manifest
    if args.manifest:
        log("Writing manifest...")
        manifest_data = {"paths": manifest_paths, "version": "1.0"}
        if args.merge_manifest:
            manifest_data = {
                **existing_manifest_data,
                "paths": {**existing_manifest_paths, **manifest_paths},
            }
            manifest_data.setdefault("version", "1.0")

        manifest_path = dest_path / "staticfiles.json"
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2)
        log(f"Manifest written to {manifest_path.name}")

        # Re-scanning dest seems safest to catch all generated artifacts before compression.

    # 3. Compression
    if compressor is not None:
        log("Compressing files...")
        # Re-scan in case hashing added files or removed them.
        files_to_compress = []
        for dirpath, _dirs, files in os.walk(dest_path):
            for filename in files:
                p = Path(dirpath) / filename
                if p.name == "staticfiles.json":
                    continue

                # Check exclusions - apply logic against the current file path
                if is_excluded(p):
                    continue
                files_to_compress.append(p)

        with ThreadPoolExecutor() as executor:
            # Check if it's worth compressing based on extension (images, zip, etc)
            futures = {
                executor.submit(compressor.compress, str(p)): p
                for p in files_to_compress
                if compressor.should_compress(p.name)
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    had_errors = True
                    log_error(f"Error compressing {futures[future]}: {e}")

    return 1 if had_errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

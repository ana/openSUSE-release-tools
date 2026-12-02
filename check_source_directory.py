#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
check_source_directory.py - Local Source Package Validator for openSUSE Factory

Directly invokes and reuses validation methods from CheckSource (check_source.py)
on a local directory without modifying or rewriting their logic.

When inspecting a package, it automatically checks whether the package exists in
openSUSE:Factory via the public OBS API (without requiring an osc user),
downloads the previous version to compare changelog and patches, or treats it as
a new package if it does not exist.
"""

import argparse
import fnmatch
import glob
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import List, Optional

# Ensure current script directory is in sys.path to import local modules
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

try:
    from check_source import CheckSource
except ImportError as e:
    raise ImportError(
        f"Failed to import CheckSource from check_source.py in {SCRIPT_DIR}. "
    ) from e

DEFAULT_IGNORED_PATHS = (".git", ".gitea", ".gitattributes", ".gitignore", ".osc", ".svn", ".hg", ".check_source_dir_*", "*.swp")

def fetch_factory_package(
    package_name: str,
    target_dir: str,
    apiurl: str = "https://api.opensuse.org",
    verbose: bool = False
) -> bool:
    """
    Downloads package files from openSUSE:Factory using the public OBS API.

    Returns:
        True if the package exists in Factory and was downloaded.
        False if the package does not exist (404, treated as a new package).
    """
    encoded_pkg = urllib.parse.quote(package_name, safe="")
    url = f"{apiurl.rstrip('/')}/public/source/openSUSE:Factory/{encoded_pkg}"

    if verbose:
        print(f"\n    [DEBUG] Querying public API: {url}")

    def _open_url(request_url: str):
        req = urllib.request.Request(
            request_url,
            headers={"User-Agent": "openSUSE-release-tools/check_source_directory"}
        )
        return urllib.request.urlopen(req, timeout=30)

    try:
        with _open_url(url) as resp:
            content = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            if verbose:
                print(f"    [DEBUG] HTTP 404 received: Package '{package_name}' does not exist in openSUSE:Factory")
            return False
        raise

    os.makedirs(target_dir, exist_ok=True)
    root = ET.fromstring(content)

    entries = root.findall("entry")
    if verbose:
        print(f"    [DEBUG] Package exists in Factory. Found {len(entries)} file entries in repository.")

    newline_printed = verbose

    for entry in entries:
        filename = entry.attrib.get("name")
        if not filename:
            continue
        filename = os.path.basename(filename)
        if not filename or filename in (".", ".."):
            continue
        try:
            size = int(entry.attrib.get("size", "0"))
        except ValueError:
            size = 0

        dest_file = os.path.join(target_dir, filename)

        # For very large archive files (> 10MB), touch an empty file so validators
        # and patch checkers know the file existed without downloading it.
        if size > 10 * 1024 * 1024:
            if not newline_printed:
                print()
                newline_printed = True
            print(f"    [NOTE] Skipping large binary download (>10MB): {filename} ({size} bytes, touched empty placeholder)")
            with open(dest_file, "wb"):
                pass
            continue

        encoded_file = urllib.parse.quote(filename, safe="")
        file_url = f"{apiurl.rstrip('/')}/public/source/openSUSE:Factory/{encoded_pkg}/{encoded_file}"
        if verbose:
            print(f"    [DEBUG] Downloading: {filename} ({size} bytes)")
        try:
            with _open_url(file_url) as file_resp, open(dest_file, "wb") as out_f:
                out_f.write(file_resp.read())
        except Exception as e:
            raise RuntimeError(f"Failed to download '{filename}' from {file_url}: {e}") from e

    return True

def normalize_ignore_patterns() -> List[str]:
    """Normalize the default ignored paths into path/glob patterns."""
    patterns = []
    for entry in DEFAULT_IGNORED_PATHS:
        item = str(entry).strip().replace(os.sep, "/")
        if item.startswith("./"):
            item = item[2:]
        item = item.rstrip("/")
        if item and item not in patterns:
            patterns.append(item)
    return patterns


def make_ignore_filter(base_dir: str, patterns: List[str], verbose: bool = False):
    """Return a shutil.copytree() ignore callback for the given patterns."""
    base_dir = os.path.abspath(base_dir)

    def ignore(src: str, names: List[str]):
        ignored = set()
        for name in names:
            path = os.path.join(src, name)
            rel = os.path.relpath(path, base_dir).replace(os.sep, "/")
            abspath = os.path.abspath(path).replace(os.sep, "/")
            for pattern in patterns:
                if pattern.startswith("/"):
                    matched = fnmatch.fnmatchcase(abspath, pattern)
                elif "/" in pattern:
                    matched = fnmatch.fnmatchcase(rel, pattern)
                else:
                    matched = fnmatch.fnmatchcase(name, pattern)
                if matched:
                    ignored.add(name)
                    if verbose:
                        print(f"    [DEBUG] Ignoring path: {rel}")
                    break
        return ignored

    return ignore


def _link_or_copy(src: str, dst: str) -> None:
    """Hard-link files when possible, fall back to a regular copy."""
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError:
        shutil.copy2(src, dst, follow_symlinks=False)


def prepare_check_directory(
    directory: str,
    pkg_name: str,
    temp_dir: str,
    ignore_patterns: List[str],
    verbose: bool = False
) -> str:
    """
    Build the directory handed to check_source.py.

    check_source.py methods rely on `os.path.basename(directory)` matching the
    package name, and ignored paths must not be visible to the validators.
    A filtered tree in temp_dir satisfies both without touching the source.
    Hard links keep this cheap for large source archives; the original files
    are never modified because validators only unlink/rename, never edit them.
    """
    directory = os.path.abspath(directory)
    target = os.path.join(temp_dir, pkg_name)
    shutil.copytree(
        directory,
        target,
        ignore=make_ignore_filter(directory, ignore_patterns, verbose),
        symlinks=True,
        copy_function=_link_or_copy,
    )
    return target


@dataclass
class CheckContext:
    target_dir: str
    old_dir: str
    specs: List[str]
    package_name: str
    verbose: bool
    checker: CheckSource


def _check_spec_name(ctx: CheckContext) -> int:
    print("  • Checking Package & Spec Name Match...", end=" ", flush=True)

    is_container_or_image = (
        any(f.endswith(".kiwi") for f in os.listdir(ctx.target_dir))
        or os.path.exists(os.path.join(ctx.target_dir, "Dockerfile"))
        or any(f.endswith("mkosi.conf") for f in os.listdir(ctx.target_dir))
    )
    if is_container_or_image:
        print("[PASS] (exempt: container/image package)")
        return 0

    if not shutil.which("rpmspec"):
        print("[FAIL]")
        print("\nEnvironment Error:")
        print("'rpmspec' not found (install 'rpm-build' to enable).\n")
        return 2

    expected_spec = f"{ctx.package_name}.spec"
    spec_path = os.path.join(ctx.target_dir, expected_spec)
    if not os.path.exists(spec_path):
        print("[FAIL]")
        print("\nValidation Error:")
        print(f"Expected spec file '{expected_spec}' not found in {ctx.specs}\n")
        return 1

    if ctx.verbose:
        print(f"\n    [DEBUG] Running command: rpmspec -q --srpm --qf '%{{NAME}}' {spec_path}")

    try:
        res = subprocess.run(
            ["rpmspec", "-q", "--srpm", "--qf", "%{NAME}\n", spec_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            print("[FAIL]")
            print("\nValidation Error:")
            print(f"rpmspec failed on {spec_path}: {res.stderr.strip()}\n")
            return 1

        lines = res.stdout.strip().splitlines()
        if not lines:
            print("[FAIL]")
            print("\nValidation Error:")
            print(f"rpmspec produced no output for {spec_path}\n")
            return 1

        parsed_name = lines[0]
        if ctx.verbose:
            print(f"    [DEBUG] Parsed Name tag: '{parsed_name}' | Expected: '{ctx.package_name}'")

        if ctx.checker.git_normalize(parsed_name) != ctx.checker.git_normalize(ctx.package_name):
            print("[FAIL]")
            print("\nValidation Error:")
            print(
                f"A package submitted as {ctx.package_name} has to build as "
                f"'Name: {ctx.package_name}' - found Name '{parsed_name}'\n"
            )
            return 1
        print("[PASS]")
        return 0
    except Exception as e:
        print("[FAIL]")
        print("\nValidation Error:")
        print(f"Failed running rpmspec: {e}\n")
        return 1


def _check_service_file(ctx: CheckContext) -> int:
    print("  • Checking Service File Policy (_service)...", end=" ", flush=True)
    ctx.checker.review_messages.pop("declined", None)
    # check_source.py intentionally unlinks _service in the staging copy so that
    # subsequent source validators run without interference. The original user
    # directory remains untouched.
    service_path = os.path.join(ctx.target_dir, "_service")
    if os.path.exists(service_path):
        try:
            s_tree = ET.parse(service_path)
        except ET.ParseError as e:
            print("[FAIL]")
            print("\nValidation Error:")
            print(f"Malformed _service XML: {e}\n")
            return 1

        if ctx.verbose:
            print(f"\n    [DEBUG] Inspecting _service file: {service_path}")
            for s in s_tree.findall("service"):
                print(f"    [DEBUG] Found service: name='{s.get('name')}', mode='{s.get('mode')}'")
    elif ctx.verbose:
        print("\n    [DEBUG] No _service file present (OK)")

    try:
        ok = ctx.checker.check_service_file(ctx.target_dir)
    except Exception as e:
        print("[FAIL]")
        print("\nValidation Error:")
        print(f"Failed to validate _service file: {e}\n")
        return 1

    if not ok:
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or "Service file validation failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


def _check_rpmlint(ctx: CheckContext) -> int:
    print("  • Checking Rpmlint Configuration (*rpmlintrc)...", end=" ", flush=True)
    ctx.checker.review_messages.pop("declined", None)
    if ctx.verbose:
        rpmlintrcs = glob.glob(os.path.join(ctx.target_dir, "*rpmlintrc"))
        if rpmlintrcs:
            print(f"\n    [DEBUG] Inspecting rpmlintrc files: {[os.path.basename(r) for r in rpmlintrcs]}")
        else:
            print("\n    [DEBUG] No *rpmlintrc files found")

    if not ctx.checker.check_rpmlint(ctx.target_dir):
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or "Rpmlint check failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


def _check_spec_policy(ctx: CheckContext) -> int:
    print("  • Checking Spec & Changes Policy...", end=" ", flush=True)
    if not ctx.specs:
        print("[PASS] (exempt: no spec file)")
        return 0

    ctx.checker.review_messages.pop("declined", None)

    if ctx.verbose:
        print(f"\n    [DEBUG] Checking spec policy for: {ctx.specs}")
        print(f"    [DEBUG] Checking changes file: {ctx.package_name}.changes")
        if os.path.isdir(ctx.old_dir):
            old_changes = os.path.join(ctx.old_dir, f"{ctx.package_name}.changes")
            new_changes = os.path.join(ctx.target_dir, f"{ctx.package_name}.changes")
            if os.path.exists(old_changes) and os.path.exists(new_changes):
                cmp_res = subprocess.run(["cmp", "-s", old_changes, new_changes]).returncode
                cmp_status = "DIFFERENT (Updated via osc vc)" if cmp_res != 0 else "IDENTICAL (Not updated)"
                print(f"    [DEBUG] Changelog comparison against previous version: {cmp_status}")

    if not ctx.checker.check_spec_policy(ctx.old_dir, ctx.target_dir, ctx.specs):
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or "Spec policy check failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


def _check_patches(ctx: CheckContext) -> int:
    print("  • Checking Documented Patches in Changelog...", end=" ", flush=True)
    if not ctx.specs:
        print("[PASS] (exempt: no spec file)")
        return 0

    ctx.checker.review_messages.pop("declined", None)

    if ctx.verbose:
        if not os.path.isdir(ctx.old_dir):
            print("\n    [DEBUG] New package (no previous version): patch changelog check skipped")
        else:
            old_p = ctx.checker.list_patches(ctx.old_dir)
            new_p = ctx.checker.list_patches(ctx.target_dir)
            print(f"\n    [DEBUG] Patches in previous version ({len(old_p)}): {sorted(list(old_p))}")
            print(f"    [DEBUG] Patches in local version    ({len(new_p)}): {sorted(list(new_p))}")
            added = new_p - old_p
            deleted = old_p - new_p
            if added:
                print(f"    [DEBUG] Added patches requiring changelog entry: {sorted(list(added))}")
            if deleted:
                print(f"    [DEBUG] Deleted patches requiring changelog entry: {sorted(list(deleted))}")
            if not added and not deleted:
                print("    [DEBUG] No patch additions or deletions detected")

    if not ctx.checker.detect_mentioned_patches(ctx.old_dir, ctx.target_dir, ctx.specs):
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or "Patch changelog check failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


def _check_source_validator(ctx: CheckContext) -> int:
    print("  • Checking OBS Source Validator...", end=" ", flush=True)
    ctx.checker.review_messages.pop("declined", None)
    scripts = [s for s in glob.glob("/usr/lib/obs/service/source_validators/*") if not os.path.isdir(s)]

    if not scripts:
        print("[FAIL]")
        print("\nEnvironment Error:")
        print(
            "No source validator scripts found in /usr/lib/obs/service/source_validators/* "
            "(install 'obs-service-source_validator' to enable).\n"
        )
        return 2

    if ctx.verbose:
        print(
            f"\n    [DEBUG] Found {len(scripts)} source validator script(s): "
            f"{[os.path.basename(s) for s in scripts]}"
        )
        print(f"    [DEBUG] Executing source validators in batchmode on {ctx.target_dir}")

    if not ctx.checker.run_source_validator(ctx.old_dir, ctx.target_dir):
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or "Source validator failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


def _check_urls(ctx: CheckContext) -> int:
    print("  • Checking Upstream Source URLs...", end=" ", flush=True)
    ctx.checker.review_messages.pop("declined", None)
    ctx.checker.review_messages.pop("new", None)
    download_files_bin = "/usr/lib/obs/service/download_files"

    if not os.path.exists(download_files_bin):
        print("[FAIL]")
        print("\nEnvironment Error:")
        print(
            f"'{download_files_bin}' not found "
            "(install 'obs-service-download_files' to enable).\n"
        )
        return 2

    if ctx.verbose:
        print(f"\n    [DEBUG] Executing: {download_files_bin} --enforceupstream yes --enforcelocal yes")

    try:
        urls_ok = ctx.checker.check_urls(ctx.old_dir, ctx.target_dir, ctx.specs)
    except FileNotFoundError as e:
        print("[FAIL]")
        print("\nEnvironment Error:")
        print(
            f"Failed to execute '{download_files_bin}': {e} "
            "(install 'obs-service-download_files' to enable).\n"
        )
        return 2

    if not urls_ok:
        print("[FAIL]")
        print("\nValidation Error:")
        msg = ctx.checker.review_messages.get("declined") or ctx.checker.review_messages.get("new") or "URL check failed"
        print(f"{msg}\n")
        return 1
    print("[PASS]")
    return 0


_CHECKS = (
    _check_spec_name,
    _check_service_file,
    _check_rpmlint,
    _check_spec_policy,
    _check_patches,
    _check_source_validator,
    _check_urls,
)


def run_checks(
    directory: str,
    old_directory: Optional[str] = None,
    package_name: Optional[str] = None,
    verbose: bool = False
) -> int:

    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        print(f"[ERROR] Directory '{directory}' does not exist.", file=sys.stderr)
        return 2

    if old_directory:
        old_directory = os.path.abspath(old_directory)
        if not os.path.isdir(old_directory):
            print(f"[ERROR] Old directory '{old_directory}' does not exist.", file=sys.stderr)
            return 2

    specs = [os.path.basename(x) for x in glob.glob(os.path.join(directory, "*.spec"))]
    if not specs:
        is_container_or_image = (
            any(f.endswith(".kiwi") for f in os.listdir(directory))
            or os.path.exists(os.path.join(directory, "Dockerfile"))
            or any(f.endswith("mkosi.conf") for f in os.listdir(directory))
        )
        if not is_container_or_image:
            print(f"[ERROR] No .spec file found in '{directory}'.", file=sys.stderr)
            return 1

    if not package_name:
        if len(specs) == 1:
            package_name = specs[0][:-5]
        else:
            package_name = os.path.basename(directory)

    ignore_patterns = normalize_ignore_patterns()

    print(f"==> Validating package: {package_name} ({directory})")
    if ignore_patterns:
        print(f"  • Ignoring paths: {', '.join(ignore_patterns)}")
    if old_directory:
        print(f"==> Comparing against previous version: {old_directory}")

    log_level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="    [%(levelname)s] %(message)s", force=True)
    logger = logging.getLogger("CheckSourceDir")
    logger.setLevel(log_level)

    checker = CheckSource(apiurl="https://api.opensuse.org", dryrun=True, logger=logger)
    checker.review_messages = checker.DEFAULT_REVIEW_MESSAGES.copy()

    try:
        temp_ctx = tempfile.TemporaryDirectory(prefix=".check_source_dir_", dir=os.path.dirname(directory))
    except OSError:
        temp_ctx = tempfile.TemporaryDirectory()

    with temp_ctx as temp_dir:
        target_dir = prepare_check_directory(directory, package_name, temp_dir, ignore_patterns, verbose)

        if old_directory:
            old_dir = prepare_check_directory(
                old_directory, package_name, os.path.join(temp_dir, "old_base"), ignore_patterns, verbose
            )
        else:
            old_source = os.path.join(temp_dir, "old_download", package_name)
            old_dir = os.path.join(temp_dir, "old_base", package_name)
            print("  • Fetching previous version from openSUSE:Factory (public API)...", end=" ", flush=True)
            try:
                exists = fetch_factory_package(package_name, old_source, verbose=verbose)
                if exists:
                    print("[FOUND]")
                    old_dir = prepare_check_directory(
                        old_source, package_name, os.path.join(temp_dir, "old_base"), ignore_patterns, verbose
                    )
                else:
                    print("[NOT FOUND - New Package]")
            except Exception as e:
                print(f"[ERROR] Could not fetch previous version from openSUSE:Factory: {e}")
                return 2

        ctx = CheckContext(
            target_dir=target_dir,
            old_dir=old_dir,
            specs=specs,
            package_name=package_name,
            verbose=verbose,
            checker=checker,
        )
        for check in _CHECKS:
            result = check(ctx)
            if result != 0:
                return result

    print("\n✔ All enabled checks completed successfully!")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Run check_source.py validations directly on a local package directory."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Path to the package directory to check (default: current directory)."
    )
    parser.add_argument(
        "--old",
        metavar="PATH",
        dest="old_directory",
        help="Optional: explicit path to previous version directory (overrides automatic download from Factory)."
    )
    parser.add_argument(
        "--package",
        metavar="NAME",
        dest="package_name",
        help="Override the package name (defaults to spec file name or directory name)."
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose output with detailed step-by-step progress and sub-command outputs."
    )

    args = parser.parse_args()

    exit_code = run_checks(
        directory=args.directory,
        old_directory=args.old_directory,
        package_name=args.package_name,
        verbose=args.verbose
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()

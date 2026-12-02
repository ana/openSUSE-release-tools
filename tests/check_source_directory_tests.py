#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import glob
import io
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, PropertyMock, mock_open, patch

# Ensure check_source_directory and local modules are importable
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
PARENT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

# In minimal test environments, mock CheckSource if its dependencies (e.g. osc) are missing
if "check_source" not in sys.modules:
    try:
        import check_source  # noqa: F401
    except ImportError:
        mock_mod = MagicMock()
        mock_mod.CheckSource = MagicMock
        sys.modules["check_source"] = mock_mod

import check_source_directory
from check_source_directory import (
    CheckContext,
    _check_patches,
    _check_rpmlint,
    _check_service_file,
    _check_source_validator,
    _check_spec_name,
    _check_spec_policy,
    _check_urls,
    _link_or_copy,
    fetch_factory_package,
    main,
    make_ignore_filter,
    normalize_ignore_patterns,
    prepare_check_directory,
    run_checks,
)


class TestIgnorePatterns(unittest.TestCase):
    def test_normalize_ignore_patterns(self):
        patterns = normalize_ignore_patterns()
        self.assertIsInstance(patterns, list)
        self.assertIn(".git", patterns)
        self.assertIn(".osc", patterns)
        self.assertIn("*.swp", patterns)
        # Should not have leading ./ or trailing /
        for p in patterns:
            self.assertFalse(p.startswith("./"))
            self.assertFalse(p.endswith("/"))

    def test_make_ignore_filter_filename(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            filter_fn = make_ignore_filter(tmpdir, [".git", "*.swp"])
            ignored = filter_fn(tmpdir, [".git", "foo.spec", "bar.swp", "README"])
            self.assertEqual(ignored, {".git", "bar.swp"})

    def test_make_ignore_filter_relative_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            subdir = os.path.join(tmpdir, "sub")
            os.makedirs(subdir, exist_ok=True)
            filter_fn = make_ignore_filter(tmpdir, ["sub/temp*"])
            ignored = filter_fn(subdir, ["temp1", "normal.txt"])
            self.assertEqual(ignored, {"temp1"})

    def test_make_ignore_filter_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            abs_pattern = os.path.abspath(os.path.join(tmpdir, "ignored_*")).replace(os.sep, "/")
            filter_fn = make_ignore_filter(tmpdir, [abs_pattern])
            ignored = filter_fn(tmpdir, ["ignored_file", "valid_file"])
            self.assertEqual(ignored, {"ignored_file"})

    def test_make_ignore_filter_verbose(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            filter_fn = make_ignore_filter(tmpdir, ["*.swp"], verbose=True)
            with patch("sys.stdout", new=io.StringIO()) as fake_out:
                ignored = filter_fn(tmpdir, ["test.swp"])
                self.assertIn("test.swp", ignored)
                self.assertIn("[DEBUG] Ignoring path:", fake_out.getvalue())


class TestDirectoryPreparation(unittest.TestCase):
    def test_link_or_copy_success(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "src.txt")
            dst = os.path.join(tmpdir, "dst.txt")
            with open(src, "w") as f:
                f.write("content")

            _link_or_copy(src, dst)
            self.assertTrue(os.path.exists(dst))
            with open(dst, "r") as f:
                self.assertEqual(f.read(), "content")
            # In Linux/Unix, verify hard link inode match
            if hasattr(os.path, "samefile"):
                self.assertTrue(os.path.samefile(src, dst))

    @patch("os.link", side_effect=OSError("Cross-device link"))
    @patch("shutil.copy2")
    def test_link_or_copy_fallback_on_oserror(self, mock_copy2, mock_link):
        _link_or_copy("/path/src", "/path/dst")
        mock_copy2.assert_called_once_with("/path/src", "/path/dst", follow_symlinks=False)

    def test_prepare_check_directory(self):
        with tempfile.TemporaryDirectory() as src_dir, tempfile.TemporaryDirectory() as tmp_dir:
            # Create files: spec, git dir, swap file
            with open(os.path.join(src_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            with open(os.path.join(src_dir, "file.swp"), "w") as f:
                f.write("swap")
            git_dir = os.path.join(src_dir, ".git")
            os.makedirs(git_dir)
            with open(os.path.join(git_dir, "config"), "w") as f:
                f.write("gitconfig")

            target = prepare_check_directory(
                directory=src_dir,
                pkg_name="pkg",
                temp_dir=tmp_dir,
                ignore_patterns=[".git", "*.swp"],
                verbose=False,
            )

            self.assertEqual(target, os.path.join(tmp_dir, "pkg"))
            self.assertTrue(os.path.exists(os.path.join(target, "pkg.spec")))
            self.assertFalse(os.path.exists(os.path.join(target, "file.swp")))
            self.assertFalse(os.path.exists(os.path.join(target, ".git")))


class TestFetchFactoryPackage(unittest.TestCase):
    OBS_XML_LISTING = """<directory name="mypkg">
        <entry name="mypkg.spec" size="100"/>
        <entry name="mypkg.changes" size="50"/>
        <entry name="large_archive.tar.gz" size="15000000"/>
        <entry name="." size="0"/>
        <entry name=".." size="0"/>
    </directory>"""

    @patch("urllib.request.urlopen")
    def test_fetch_factory_package_success(self, mock_urlopen):
        # First call returns XML directory listing, subsequent calls return file content
        resp_xml = MagicMock()
        resp_xml.read.return_value = self.OBS_XML_LISTING.encode("utf-8")
        resp_xml.__enter__.return_value = resp_xml

        resp_file1 = MagicMock()
        resp_file1.read.return_value = b"Name: mypkg\n"
        resp_file1.__enter__.return_value = resp_file1

        resp_file2 = MagicMock()
        resp_file2.read.return_value = b"* Wed Dec 2 2026 Author\n"
        resp_file2.__enter__.return_value = resp_file2

        mock_urlopen.side_effect = [resp_xml, resp_file1, resp_file2]

        with tempfile.TemporaryDirectory() as target_dir:
            result = fetch_factory_package("mypkg", target_dir, verbose=True)
            self.assertTrue(result)
            self.assertTrue(os.path.exists(os.path.join(target_dir, "mypkg.spec")))
            self.assertTrue(os.path.exists(os.path.join(target_dir, "mypkg.changes")))
            # Large archive should be touched as 0-byte file without downloading
            large_file = os.path.join(target_dir, "large_archive.tar.gz")
            self.assertTrue(os.path.exists(large_file))
            self.assertEqual(os.path.getsize(large_file), 0)

    @patch("urllib.request.urlopen")
    def test_fetch_factory_package_404_not_found(self, mock_urlopen):
        err = urllib.error.HTTPError(
            url="https://api.opensuse.org/public/source/openSUSE:Factory/newpkg",
            code=404,
            msg="Not Found",
            hdrs={},
            fp=io.BytesIO(b""),
        )
        mock_urlopen.side_effect = err
        with tempfile.TemporaryDirectory() as target_dir:
            result = fetch_factory_package("newpkg", target_dir, verbose=True)
            self.assertFalse(result)

    @patch("urllib.request.urlopen")
    def test_fetch_factory_package_http_500_raises(self, mock_urlopen):
        err = urllib.error.HTTPError(
            url="https://api.opensuse.org/public/source/openSUSE:Factory/mypkg",
            code=500,
            msg="Internal Error",
            hdrs={},
            fp=io.BytesIO(b""),
        )
        mock_urlopen.side_effect = err
        with tempfile.TemporaryDirectory() as target_dir:
            with self.assertRaises(urllib.error.HTTPError):
                fetch_factory_package("mypkg", target_dir)

    @patch("urllib.request.urlopen")
    def test_fetch_factory_package_file_download_error(self, mock_urlopen):
        resp_xml = MagicMock()
        resp_xml.read.return_value = b'<directory name="p"><entry name="file.txt" size="10"/></directory>'
        resp_xml.__enter__.return_value = resp_xml

        mock_urlopen.side_effect = [resp_xml, RuntimeError("Connection lost")]
        with tempfile.TemporaryDirectory() as target_dir:
            with self.assertRaises(RuntimeError) as cm:
                fetch_factory_package("p", target_dir)
            self.assertIn("Failed to download 'file.txt'", str(cm.exception))


class TestCheckSpecName(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.git_normalize.side_effect = lambda x: x.replace("+", "_")

    def test_container_exempt_kiwi(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.kiwi"), "w") as f:
                f.write("<image/>")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 0)

    def test_container_exempt_dockerfile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "Dockerfile"), "w") as f:
                f.write("FROM opensuse/tumbleweed\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 0)

    def test_container_exempt_mkosi(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "mkosi.conf"), "w") as f:
                f.write("[Output]\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 0)

    @patch("shutil.which", return_value=None)
    def test_missing_rpmspec_returns_2(self, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 2)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    def test_missing_expected_spec_returns_1(self, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["other.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 1)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run")
    def test_rpmspec_nonzero_returncode_returns_1(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            mock_run.return_value = MagicMock(returncode=1, stderr="Unknown tag: %{go_provides}")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 1)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run")
    def test_rpmspec_empty_output_returns_1(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 1)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run")
    def test_rpmspec_name_match_returns_0(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            mock_run.return_value = MagicMock(returncode=0, stdout="pkg\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 0)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run")
    def test_rpmspec_name_mismatch_returns_1(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.spec"), "w") as f:
                f.write("Name: other\n")
            mock_run.return_value = MagicMock(returncode=0, stdout="other\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 1)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run")
    def test_rpmspec_git_normalize_equivalence_returns_0(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg+plus.spec"), "w") as f:
                f.write("Name: pkg+plus\n")
            mock_run.return_value = MagicMock(returncode=0, stdout="pkg+plus\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg+plus.spec"],
                package_name="pkg_plus",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 0)

    @patch("shutil.which", return_value="/usr/bin/rpmspec")
    @patch("subprocess.run", side_effect=OSError("Command execution failure"))
    def test_rpmspec_exception_returns_1(self, mock_run, mock_which):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_name(ctx), 1)


class TestCheckServiceFile(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    def test_no_service_file_passes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.checker.check_service_file.return_value = True
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_service_file(ctx), 0)
            self.checker.check_service_file.assert_called_once_with(tmpdir)

    def test_malformed_xml_fails(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "_service"), "w") as f:
                f.write("<services><broken>")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_service_file(ctx), 1)

    def test_checker_failure_returns_1(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "_service"), "w") as f:
                f.write('<services><service name="obs_scm" mode="trylocal"/></services>')
            self.checker.check_service_file.return_value = False
            self.checker.review_messages = {"declined": "Invalid mode"}
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_service_file(ctx), 1)

    def test_checker_exception_returns_1(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.checker.check_service_file.side_effect = RuntimeError("Parser error")
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=False,
                checker=self.checker,
            )
            self.assertEqual(_check_service_file(ctx), 1)


class TestCheckRpmlint(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    def test_rpmlint_pass_returns_0(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.checker.check_rpmlint.return_value = True
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_rpmlint(ctx), 0)

    def test_rpmlint_fail_returns_1(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "pkg-rpmlintrc"), "w") as f:
                f.write("setBadness('foo', 1000)\n")
            self.checker.check_rpmlint.return_value = False
            self.checker.review_messages = {"declined": "setBadness forbidden"}
            ctx = CheckContext(
                target_dir=tmpdir,
                old_dir="",
                specs=[],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_rpmlint(ctx), 1)


class TestCheckSpecPolicy(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    def test_no_specs_exempt_returns_0(self):
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=[],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_spec_policy(ctx), 0)
        self.checker.check_spec_policy.assert_not_called()

    def test_spec_policy_pass_returns_0(self):
        self.checker.check_spec_policy.return_value = True
        ctx = CheckContext(
            target_dir="/tmp/new",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_spec_policy(ctx), 0)
        self.checker.check_spec_policy.assert_called_once_with("/tmp/old", "/tmp/new", ["pkg.spec"])

    def test_spec_policy_fail_returns_1(self):
        self.checker.check_spec_policy.return_value = False
        self.checker.review_messages = {"declined": "Spec missing copyright"}
        ctx = CheckContext(
            target_dir="/tmp/new",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_spec_policy(ctx), 1)

    @patch("subprocess.run")
    def test_spec_policy_verbose_changelog_cmp(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        with tempfile.TemporaryDirectory() as old_dir, tempfile.TemporaryDirectory() as new_dir:
            with open(os.path.join(old_dir, "pkg.changes"), "w") as f:
                f.write("old")
            with open(os.path.join(new_dir, "pkg.changes"), "w") as f:
                f.write("new")

            self.checker.check_spec_policy.return_value = True
            ctx = CheckContext(
                target_dir=new_dir,
                old_dir=old_dir,
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_spec_policy(ctx), 0)


class TestCheckPatches(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    def test_no_specs_exempt_returns_0(self):
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=[],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_patches(ctx), 0)

    def test_patches_pass_returns_0(self):
        self.checker.detect_mentioned_patches.return_value = True
        ctx = CheckContext(
            target_dir="/tmp/new",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_patches(ctx), 0)

    def test_patches_fail_returns_1(self):
        self.checker.detect_mentioned_patches.return_value = False
        self.checker.review_messages = {"declined": "Patch added without changelog entry"}
        ctx = CheckContext(
            target_dir="/tmp/new",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_patches(ctx), 1)

    def test_patches_verbose_with_patches(self):
        with tempfile.TemporaryDirectory() as old_dir, tempfile.TemporaryDirectory() as new_dir:
            self.checker.list_patches.side_effect = [
                {"patch1.patch"},              # old patches
                {"patch1.patch", "patch2.patch"}  # new patches (patch2 added)
            ]
            self.checker.detect_mentioned_patches.return_value = True

            ctx = CheckContext(
                target_dir=new_dir,
                old_dir=old_dir,
                specs=["pkg.spec"],
                package_name="pkg",
                verbose=True,
                checker=self.checker,
            )
            self.assertEqual(_check_patches(ctx), 0)


class TestCheckSourceValidator(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    @patch("glob.glob", return_value=[])
    def test_missing_scripts_returns_2(self, mock_glob):
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_source_validator(ctx), 2)

    @patch("glob.glob", return_value=["/usr/lib/obs/service/source_validators/01-check-spec"])
    @patch("os.path.isdir", return_value=False)
    def test_source_validator_pass_returns_0(self, mock_isdir, mock_glob):
        self.checker.run_source_validator.return_value = True
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=True,
            checker=self.checker,
        )
        self.assertEqual(_check_source_validator(ctx), 0)

    @patch("glob.glob", return_value=["/usr/lib/obs/service/source_validators/01-check-spec"])
    @patch("os.path.isdir", return_value=False)
    def test_source_validator_fail_returns_1(self, mock_isdir, mock_glob):
        self.checker.run_source_validator.return_value = False
        self.checker.review_messages = {"declined": "Source validator error"}
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_source_validator(ctx), 1)


class TestCheckUrls(unittest.TestCase):
    def setUp(self):
        self.checker = MagicMock()
        self.checker.review_messages = {}

    @patch("os.path.exists", return_value=False)
    def test_missing_download_files_binary_returns_2(self, mock_exists):
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_urls(ctx), 2)

    @patch("os.path.exists", return_value=True)
    def test_download_files_file_not_found_returns_2(self, mock_exists):
        self.checker.check_urls.side_effect = FileNotFoundError("download_files not found")
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_urls(ctx), 2)

    @patch("os.path.exists", return_value=True)
    def test_urls_pass_returns_0(self, mock_exists):
        self.checker.check_urls.return_value = True
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=True,
            checker=self.checker,
        )
        self.assertEqual(_check_urls(ctx), 0)

    @patch("os.path.exists", return_value=True)
    def test_urls_fail_returns_1(self, mock_exists):
        self.checker.check_urls.return_value = False
        self.checker.review_messages = {"declined": "Invalid source URL"}
        ctx = CheckContext(
            target_dir="/tmp",
            old_dir="/tmp/old",
            specs=["pkg.spec"],
            package_name="pkg",
            verbose=False,
            checker=self.checker,
        )
        self.assertEqual(_check_urls(ctx), 1)


class TestRunChecks(unittest.TestCase):
    def test_nonexistent_directory_returns_2(self):
        ret = run_checks("/nonexistent/path/for/package")
        self.assertEqual(ret, 2)

    def test_nonexistent_old_directory_returns_2(self):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            ret = run_checks(pkg_dir, old_directory="/nonexistent/old/path")
            self.assertEqual(ret, 2)

    def test_no_spec_and_not_container_returns_1(self):
        with tempfile.TemporaryDirectory() as pkg_dir:
            ret = run_checks(pkg_dir)
            self.assertEqual(ret, 1)

    @patch("check_source_directory.CheckSource")
    @patch("check_source_directory._CHECKS", new=())
    def test_container_without_spec_proceeds(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "Dockerfile"), "w") as f:
                f.write("FROM opensuse\n")
            with patch("check_source_directory.fetch_factory_package", return_value=False):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 0)

    @patch("check_source_directory.CheckSource")
    def test_single_spec_infers_package_name(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "mypkg.spec"), "w") as f:
                f.write("Name: mypkg\n")

            recorded_contexts = []

            def dummy_check(ctx):
                recorded_contexts.append(ctx)
                return 0

            with patch("check_source_directory._CHECKS", new=(dummy_check,)), \
                 patch("check_source_directory.fetch_factory_package", return_value=False):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 0)
                self.assertEqual(len(recorded_contexts), 1)
                self.assertEqual(recorded_contexts[0].package_name, "mypkg")

    @patch("check_source_directory.CheckSource")
    def test_multiple_specs_infers_directory_name(self, mock_check_source):
        with tempfile.TemporaryDirectory() as base_tmp:
            pkg_dir = os.path.join(base_tmp, "custom_dir")
            os.makedirs(pkg_dir)
            with open(os.path.join(pkg_dir, "spec1.spec"), "w") as f:
                f.write("Name: spec1\n")
            with open(os.path.join(pkg_dir, "spec2.spec"), "w") as f:
                f.write("Name: spec2\n")

            recorded_contexts = []

            def dummy_check(ctx):
                recorded_contexts.append(ctx)
                return 0

            with patch("check_source_directory._CHECKS", new=(dummy_check,)), \
                 patch("check_source_directory.fetch_factory_package", return_value=False):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 0)
                self.assertEqual(len(recorded_contexts), 1)
                self.assertEqual(recorded_contexts[0].package_name, "custom_dir")

    @patch("check_source_directory.CheckSource")
    def test_explicit_old_directory(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir, tempfile.TemporaryDirectory() as old_dir:
            with open(os.path.join(pkg_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")
            with open(os.path.join(old_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")

            with patch("check_source_directory.fetch_factory_package") as mock_fetch, \
                 patch("check_source_directory._CHECKS", new=()):
                ret = run_checks(pkg_dir, old_directory=old_dir)
                self.assertEqual(ret, 0)
                mock_fetch.assert_not_called()

    @patch("check_source_directory.CheckSource")
    def test_factory_download_found(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")

            def mock_fetch(pkg, target_dir, verbose=False):
                os.makedirs(target_dir, exist_ok=True)
                with open(os.path.join(target_dir, "pkg.spec"), "w") as f:
                    f.write("Name: pkg\n")
                return True

            with patch("check_source_directory.fetch_factory_package", side_effect=mock_fetch), \
                 patch("check_source_directory._CHECKS", new=()):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 0)

    @patch("check_source_directory.CheckSource")
    def test_factory_download_error_returns_2(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")

            with patch("check_source_directory.fetch_factory_package", side_effect=RuntimeError("DNS failure")):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 2)

    @patch("check_source_directory.CheckSource")
    def test_early_check_failure_aborts(self, mock_check_source):
        with tempfile.TemporaryDirectory() as pkg_dir:
            with open(os.path.join(pkg_dir, "pkg.spec"), "w") as f:
                f.write("Name: pkg\n")

            check1 = MagicMock(return_value=1)
            check2 = MagicMock(return_value=0)

            with patch("check_source_directory._CHECKS", new=(check1, check2)), \
                 patch("check_source_directory.fetch_factory_package", return_value=False):
                ret = run_checks(pkg_dir)
                self.assertEqual(ret, 1)
                check1.assert_called_once()
                check2.assert_not_called()


class TestMainCli(unittest.TestCase):
    @patch("check_source_directory.run_checks", return_value=0)
    @patch("sys.exit")
    def test_main_default_arguments(self, mock_exit, mock_run_checks):
        with patch.object(sys, "argv", ["check_source_directory.py"]):
            main()
            mock_run_checks.assert_called_once_with(
                directory=".",
                old_directory=None,
                package_name=None,
                verbose=False,
            )
            mock_exit.assert_called_once_with(0)

    @patch("check_source_directory.run_checks", return_value=1)
    @patch("sys.exit")
    def test_main_custom_arguments(self, mock_exit, mock_run_checks):
        with patch.object(sys, "argv", [
            "check_source_directory.py",
            "/path/to/pkg",
            "--old", "/path/to/old",
            "--package", "custom_pkg",
            "-v",
        ]):
            main()
            mock_run_checks.assert_called_once_with(
                directory="/path/to/pkg",
                old_directory="/path/to/old",
                package_name="custom_pkg",
                verbose=True,
            )
            mock_exit.assert_called_once_with(1)


# Optional tests for _parse_spec_name_from_file if implemented in check_source_directory
if hasattr(check_source_directory, "_parse_spec_name_from_file"):
    class TestParseSpecNameFromFile(unittest.TestCase):
        def test_parse_spec_name_simple(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("Name: age\nVersion: 1.3.2\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "age")

        def test_parse_spec_name_with_unexpanded_macro(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("Name: age\nVersion: 1.3.2\n%{go_provides}\n\n%description\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "age")

        def test_parse_spec_name_with_define(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("%define _name age\nName: %{_name}\nVersion: 1.0\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "age")

        def test_parse_spec_name_with_global(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("%global pkgname age\nName: %{pkgname}\nVersion: 1.0\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "age")

        def test_parse_spec_name_with_compound_prefix(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("%define modname age\nName: python-%{modname}\nVersion: 1.0\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "python-age")

        def test_parse_spec_name_with_inline_comment(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("Name: age # inline comment\nVersion: 1.0\n")
                f.flush()
                self.assertEqual(check_source_directory._parse_spec_name_from_file(f.name), "age")

        def test_parse_spec_name_missing_name(self):
            with tempfile.NamedTemporaryFile("w+", suffix=".spec") as f:
                f.write("Summary: Just a summary\nVersion: 1.0\n")
                f.flush()
                self.assertIsNone(check_source_directory._parse_spec_name_from_file(f.name))


if __name__ == "__main__":
    unittest.main()

import errno
import os
import tempfile
import unittest
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from repo_radar.audit import IGNORED_DIRECTORIES, _visible_files, audit_repository
from repo_radar.cli import main


@contextmanager
def observe_scans(root, fail_at=None, error=None):
    # pathlib routes scanning differently across supported CPython versions.
    # Patch the underlying scan rather than relying on permission bits,
    # which do not reliably cause errors for privileged CI runners.
    visited = Counter()
    original = os.scandir

    def scan(path):
        path = Path(path)
        if path == root or root in path.parents:
            visited[path.relative_to(root)] += 1
        if path == fail_at:
            raise error
        return original(path)

    with patch("os.scandir", side_effect=scan):
        if hasattr(Path, "_accessor"):
            with patch.object(Path._accessor, "scandir", side_effect=scan):
                yield visited
        else:
            yield visited


def complete_repository(root):
    for name in ("README.md", "LICENSE", ".gitignore", "pyproject.toml"):
        (root / name).write_text("content", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_example.py").write_text("pass", encoding="utf-8")
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("name: CI", encoding="utf-8")


def legacy_visible(root):
    return {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file()
        and not any(part in IGNORED_DIRECTORIES for part in path.relative_to(root).parts)
    }


class VisibleFilesTests(unittest.TestCase):
    def test_ignored_subtrees_never_opened(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            complete_repository(root)
            for name in IGNORED_DIRECTORIES:
                ignored = root / "src" / name / "nested"
                ignored.mkdir(parents=True)
                (ignored / "large.bin").write_bytes(b"x" * 2048)
            # An ignored component may also be a file (e.g. a .git pointer).
            (root / "src" / "dist-file").mkdir()
            (root / "src" / "dist-file" / ".git").write_bytes(b"x" * 2048)
            (root / "src" / "normal.py").write_text("pass", encoding="utf-8")
            with observe_scans(root) as scans:
                result = audit_repository(root, max_file_kb=1)
            self.assertEqual(result.percentage, 100)
            self.assertIn(Path("src"), scans)
            self.assertFalse(any(part in IGNORED_DIRECTORIES for path in scans for part in path.parts), scans)

    def test_visible_files_and_size_gate_match_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "node_modules"
            root.mkdir()
            complete_repository(root)
            (root / "src").mkdir()
            (root / "src" / "a.txt").write_bytes(b"x" * 1025)
            (root / "src" / "b.txt").write_bytes(b"x" * 1025)
            (root / "src" / "boundary.txt").write_bytes(b"x" * 1024)
            (root / "Node_modules").mkdir()
            (root / "Node_modules" / "visible.txt").write_text("ok")
            (root / "vendor" / "build").mkdir(parents=True)
            (root / "vendor" / "build" / "ignored.bin").write_bytes(b"x" * 8192)
            self.assertEqual({p.relative_to(root) for p in _visible_files(root)}, legacy_visible(root))
            result = audit_repository(root, max_file_kb=1)
            check = next(c for c in result.checks if c.key == "large_files")
            self.assertFalse(check.passed)
            self.assertEqual(check.detail, f"2 file(s) exceed 1 KB; largest is {Path('src/b.txt')}")
            out = StringIO()
            with redirect_stdout(out):
                code = main([str(root), "--max-file-kb", "1", "--fail-under", "100"])
            self.assertEqual(code, 1)
            self.assertIn("90/100", out.getvalue())

    def test_symlinked_file_counted_but_directory_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            external = Path(directory) / "external"
            external.mkdir()
            target = external / "large.bin"
            target.write_bytes(b"x" * 2048)
            try:
                (root / "file-link").symlink_to(target)
                (root / "dir-link").symlink_to(external, target_is_directory=True)
                (root / "dangling").symlink_to(external / "missing")
                (root / "loop").symlink_to(root, target_is_directory=True)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"Symlinks unavailable: {error}")
            with observe_scans(root) as scans:
                files = {p.relative_to(root) for p in _visible_files(root)}
            self.assertEqual(files, {Path("file-link")})
            self.assertEqual(files, legacy_visible(root))
            self.assertNotIn(Path("dir-link"), scans)
            self.assertNotIn(Path("loop"), scans)

    def test_visible_scan_errors_match_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            complete_repository(root)
            bad = root / "src" / "probe"
            bad.mkdir(parents=True)
            (bad / "large.bin").write_bytes(b"x" * 2048)
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("guide")
            def outcome(scan, error):
                with observe_scans(root, bad, error=error) as visits:
                    try:
                        files = scan()
                    except OSError as exc:
                        self.assertEqual(exc.errno, error.errno)
                        result = ("error", exc.errno)
                    else:
                        result = ("files", files)
                self.assertIn(Path("src/probe"), visits)
                return result

            for error in (OSError(errno.EIO, "controlled scan error"), PermissionError(errno.EACCES, "controlled permission error")):
                with self.subTest(error=error.errno):
                    expected = outcome(lambda: legacy_visible(root), error)
                    actual = outcome(lambda: {p.relative_to(root) for p in _visible_files(root)}, error)
                    self.assertEqual(actual, expected)
                    # Exercise the actual CI gate, not just the file iterator.
                    out = StringIO()
                    with observe_scans(root, bad, error=error), redirect_stdout(out):
                        if expected[0] == "error":
                            with self.assertRaises(OSError):
                                main([str(root), "--max-file-kb", "1", "--fail-under", "100"])
                            self.assertEqual(out.getvalue(), "")
                        else:
                            self.assertEqual(main([str(root), "--max-file-kb", "1", "--fail-under", "100"]), 0)
                            self.assertIn("100/100", out.getvalue())

    def test_ignored_scan_failure_never_touched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            complete_repository(root)
            bad = root / "node_modules" / "probe"
            bad.mkdir(parents=True)
            with observe_scans(root, bad, OSError(errno.EIO, "ignored error")) as scans:
                self.assertEqual(audit_repository(root).percentage, 100)
            self.assertNotIn(Path("node_modules"), scans)
            self.assertNotIn(Path("node_modules/probe"), scans)


if __name__ == "__main__":
    unittest.main()

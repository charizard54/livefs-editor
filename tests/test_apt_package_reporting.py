from pathlib import Path
import tempfile
import unittest
from unittest import mock

from livefs_edit.apt_packages import (
    AptPackageDownloader,
    PackageIdentity,
    RepositoryPackage,
    write_package_report,
)


class PackageReportingTests(unittest.TestCase):
    def test_excluded_direct_package_can_be_downloaded_as_dependency(self):
        included = PackageIdentity("included", "1", "riscv64")
        excluded = PackageIdentity("excluded", "1", "riscv64")
        packages = {
            identity: RepositoryPackage("a" * 64, "https://example.test/a.deb", ("source", "1"))
            for identity in (included, excluded)
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, base, apt = (root / name for name in ("work", "base", "apt"))
            for path in (work, base / "etc/apt", apt):
                path.mkdir(parents=True)
            runner = mock.Mock()
            runner.check_output.return_value = b""
            downloader = AptPackageDownloader(runner)
            with mock.patch.object(downloader, "_enabled_binary_repositories", return_value={"repo"}), \
                    mock.patch.object(downloader, "_collect_packages", return_value=packages), \
                    mock.patch.object(downloader, "_download_dependencies") as dependencies:
                selected = downloader.download(work, base, apt, "riscv64", excludes=["excluded"])
            self.assertEqual(selected, {included})
            self.assertEqual(runner.run.call_count, 1)
            dependencies.assert_called_once()
            self.assertEqual(dependencies.call_args.args[0], "included")
            self.assertIn("Package: excluded\n", (work / "preferences").read_text())

    def test_excluding_every_direct_selection_fails(self):
        identity = PackageIdentity("excluded", "1", "riscv64")
        packages = {identity: RepositoryPackage("a" * 64, "https://example.test/a.deb", ("source", "1"))}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("work", "base", "apt"):
                (root / name).mkdir()
            downloader = AptPackageDownloader(mock.Mock())
            with mock.patch.object(downloader, "_enabled_binary_repositories", return_value={"repo"}), \
                    mock.patch.object(downloader, "_collect_packages", return_value=packages), \
                    self.assertRaisesRegex(ValueError, "No binary packages remain"):
                downloader.download(root / "work", root / "base", root / "apt", "riscv64", excludes=["excluded"])

    def test_report_lists_archive_size_and_dependency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "large.deb").write_bytes(b"x" * 2048)
            (root / "small.deb").write_bytes(b"x" * 10)
            selected = PackageIdentity("selected", "1", "riscv64")
            dependency = PackageIdentity("dependency", "2", "all")
            with mock.patch(
                "livefs_edit.apt_packages.package_identity",
                side_effect=lambda path: selected if path.name == "small.deb" else dependency,
            ):
                write_package_report(root, root / "report.tsv", {selected})
            lines = (root / "report.tsv").read_text().splitlines()
            self.assertEqual(lines[2], "2048\t0.00\tdependency\t2\tall\tdependency")
            self.assertEqual(lines[3], "10\t0.00\tselected\t1\triscv64\tselected")


if __name__ == "__main__":
    unittest.main()

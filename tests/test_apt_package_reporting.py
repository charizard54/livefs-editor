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

    def test_report_orders_dependencies_and_labels_possible_dependents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "large.deb").write_bytes(b"x" * 2048)
            (root / "small.deb").write_bytes(b"x" * 10)
            selected = PackageIdentity("selected", "1", "riscv64")
            with mock.patch(
                "livefs_edit.apt_packages.subprocess.check_output",
                side_effect=lambda args, **kw: (
                    "Package: selected\nVersion: 1\nArchitecture: riscv64\n"
                    "Depends: virtual-dep (>= 2) | other\n"
                    if args[-1].endswith("small.deb") else
                    "Package: dependency\nVersion: 2\nArchitecture: all\n"
                    "Provides: virtual-dep (= 2)\n"
                ),
            ):
                write_package_report(root, root / "report.tsv", {selected}, "riscv64")
            lines = (root / "report.tsv").read_text().splitlines()
            self.assertEqual(
                lines[4], "1\t2048\t0.00\tdependency\t2\tall\tdependency\tselected:riscv64=1\t"
            )
            self.assertEqual(
                lines[5], "2\t10\t0.00\tselected\t1\triscv64\tselected\t\tDepends: virtual-dep (>= 2) | other"
            )

    def test_dependency_cycles_are_grouped_before_dependents(self):
        from livefs_edit.apt_packages import _dependency_order

        graph = {"a": {"b"}, "b": {"a"}, "c": {"a"}, "d": {"c"}}
        groups, _ = _dependency_order(graph)
        self.assertEqual(groups, [["a", "b"], ["c"], ["d"]])


if __name__ == "__main__":
    unittest.main()

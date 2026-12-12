from pathlib import Path
from typing import Sequence

from .action_registry import register_action
from .apt_packages import (
    AptPackageDownloader,
    REPOSITORY_PACKAGE_ARCHIVES_CACHE_KEY,
    add_packages_to_pool,
    write_package_report,
)


@register_action()
def download_repository_packages(
        ctxt, source_root, packages: Sequence[str] = (),
        exclude_packages: Sequence[str] = (), report_path=None):
    from .actions import get_squash_names

    base = Path(ctxt.edit_squashfs(get_squash_names(ctxt)[0]))
    work = Path(ctxt.tmpdir())
    selected = AptPackageDownloader().download(
        work, base, Path(source_root) / "etc/apt", ctxt.get_arch(),
        packages, exclude_packages)
    if report_path is not None:
        write_package_report(work / "archives", Path(report_path), selected, ctxt.get_arch())
    ctxt._cache.setdefault(REPOSITORY_PACKAGE_ARCHIVES_CACHE_KEY, []).append(
        work / "archives")


@register_action()
def add_downloaded_repository_packages_to_pool(ctxt):
    from .actions import add_debs_to_pool

    cache_key = REPOSITORY_PACKAGE_ARCHIVES_CACHE_KEY
    archive_dirs = ctxt._cache.get(cache_key)
    if not archive_dirs:
        raise ValueError("No downloaded repository packages are available")

    pool = Path(ctxt.p("new/iso/pool"))
    if add_packages_to_pool(archive_dirs, pool):
        add_debs_to_pool(ctxt, debs=[])
    del ctxt._cache[cache_key]

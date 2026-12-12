import hashlib
import heapq
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from typing import Iterable, NamedTuple, Optional, Tuple
from urllib.parse import quote


APT_HELPER = "/usr/lib/apt/apt-helper"
REPOSITORY_PACKAGE_ARCHIVES_CACHE_KEY = "repository_package_archives"
_PACKAGE_SELECTOR = re.compile(
    r"([a-z0-9][a-z0-9+.-]*)(?::([a-z0-9][a-z0-9-]*))?(?:=(\S+))?")


def _normalize_repository_uri(uri):
    return uri if uri.endswith("/") else uri + "/"


class PackageIdentity(NamedTuple):
    name: str
    version: str
    architecture: str


class PackageSelector(NamedTuple):
    name: str
    architecture: Optional[str]
    version: Optional[str]

    @classmethod
    def parse(cls, value):
        if not isinstance(value, str):
            raise ValueError(f"Package selector must be a string, got {value!r}")
        match = _PACKAGE_SELECTOR.fullmatch(value)
        if not match:
            raise ValueError(
                f"Invalid package selector {value!r}; "
                "expected package[:architecture][=version]")
        return cls(*match.groups())

    def matches(self, identity):
        return (
            self.name == identity.name
            and (self.architecture is None or self.architecture == identity.architecture)
            and (self.version is None or self.version == identity.version)
        )


class RepositoryPackage(NamedTuple):
    sha256: str
    uri: str
    source_identity: Tuple[str, str]


class AptPackageDownloader:
    def __init__(self, runner=subprocess, apt_helper=APT_HELPER):
        self.runner = runner
        self.apt_helper = apt_helper

    def download(self, work, base, apt, architecture, selectors=(), excludes=()):
        from debian.deb822 import Deb822
        import apt_pkg

        selectors = tuple(PackageSelector.parse(value) for value in selectors)
        excludes = tuple(PackageSelector.parse(value) for value in excludes)
        repositories = self._enabled_binary_repositories(apt, Deb822)
        if not repositories:
            raise ValueError("No enabled binary APT repositories configured")

        (work / "apt.conf.d").mkdir()
        (work / "archives").mkdir()
        (work / "status").touch()
        config = work / "apt.conf"
        config.write_text(
            f'Dir::Etc "{base / "etc/apt"}";\n'
            f'Dir::Etc::parts "{work / "apt.conf.d"}";\n'
            f'Dir::Etc::main "/dev/null";\n'
            f'Dir::Etc::preferences "{work / "preferences"}";\n'
            f'Dir::Etc::netrcparts "{apt / "auth.conf.d"}";\n'
            f'Dir::State "{work}";\n'
            f'Dir::State::status "{work / "status"}";\n'
            f'Dir::State::lists "{base / "var/lib/apt/lists"}";\n'
            f'Dir::Cache "{work}";\n'
            f'APT::Architecture "{architecture}";\n'
            f'APT::Architectures {{ "{architecture}"; }};\n'
            'Acquire::Languages "none";\n'
        )
        env = {**os.environ, "APT_CONFIG": str(config)}
        targets = self.runner.check_output(
            ["apt-get", "indextargets", "Created-By: Packages"], env=env)
        packages = self._collect_packages(
            Deb822.iter_paragraphs(targets.splitlines()),
            repositories,
            architecture,
            selectors,
        )
        selected = {
            identity: package for identity, package in packages.items()
            if not any(selector.matches(identity) for selector in excludes)
        }
        if not selected:
            raise ValueError("No binary packages remain after applying exclusions")

        for identity, package in selected.items():
            filename = (
                f"{identity.name}_{apt_pkg.quote_string(identity.version, ':')}_"
                f"{identity.architecture}.deb")
            self.runner.run(
                [
                    self.apt_helper,
                    "download-file",
                    package.uri,
                    str(work / "archives" / filename),
                    f"SHA256:{package.sha256}",
                ],
                env=env,
                check=True,
            )

        preferences_path = base / "etc/apt/preferences"
        base_preferences = preferences_path.read_text() if preferences_path.exists() else ""
        for identity in selected:
            self._write_preferences(
                work / "preferences", packages, identity, base_preferences)
            target = (
                f"{identity.name}={identity.version}"
                if identity.architecture == "all"
                else f"{identity.name}:{identity.architecture}={identity.version}")
            self._download_dependencies(identity.name, target, env)
        return set(selected)

    @staticmethod
    def _enabled_binary_repositories(apt, deb822):
        repositories = set()
        for source in (apt / "sources.list.d").glob("*.sources"):
            for entry in deb822.iter_paragraphs(source.read_text().splitlines()):
                if entry.get("Enabled", "yes").lower() == "no":
                    continue
                if "deb" not in entry.get("Types", "").split():
                    continue
                repositories.update(
                    _normalize_repository_uri(uri)
                    for uri in entry.get("URIs", "").split())
        return repositories

    def _collect_packages(self, targets, repositories, architecture, selectors=()):
        from debian.deb822 import Deb822

        packages = {}
        seen_repositories = set()
        matched_selectors = set()
        for target in targets:
            repository = _normalize_repository_uri(target["Repo-URI"])
            if repository not in repositories:
                continue
            seen_repositories.add(repository)
            index = self.runner.check_output(
                [self.apt_helper, "cat-file", target["Filename"]])
            for entry in Deb822.iter_paragraphs(index.splitlines()):
                identity = PackageIdentity(
                    *(entry[field] for field in ("Package", "Version", "Architecture")))
                if identity.architecture not in (architecture, "all"):
                    continue
                matches = tuple(selector for selector in selectors if selector.matches(identity))
                if selectors and not matches:
                    continue
                matched_selectors.update(matches)

                digest = entry["SHA256"].lower()
                filename = PurePosixPath(entry["Filename"])
                if (
                    not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or filename.is_absolute()
                    or ".." in filename.parts
                    or not filename.name.endswith(".deb")
                ):
                    raise ValueError(
                        f"Invalid package index entry for {identity} in {repository}")

                source = entry.get("Source", identity.name)
                source_match = re.fullmatch(r"(\S+)(?: \((\S+)\))?", source)
                if not source_match:
                    raise ValueError(f"Invalid source package for {identity} in {repository}")
                source_identity = (source_match[1], source_match[2] or identity.version)
                package = RepositoryPackage(
                    digest,
                    repository + quote(str(filename), safe="/+~"),
                    source_identity,
                )
                previous = packages.setdefault(identity, package)
                if (
                    previous.sha256 != digest
                    or previous.source_identity != source_identity
                ):
                    raise ValueError(
                        f"Conflicting package metadata for {identity} "
                        "in the configured repositories")

        missing_repositories = repositories - seen_repositories
        if missing_repositories:
            raise ValueError(
                "No binary package index for: "
                + ", ".join(sorted(missing_repositories)))

        missing_selectors = set(selectors) - matched_selectors
        if missing_selectors:
            raise ValueError(
                "No package found for: "
                + ", ".join(
                    f"{selector.name}"
                    f"{':' + selector.architecture if selector.architecture else ''}"
                    f"{'=' + selector.version if selector.version else ''}"
                    for selector in sorted(
                        missing_selectors,
                        key=lambda item: (item.name, item.architecture or "", item.version or ""),
                    )
                ))
        if not packages:
            raise ValueError("No binary packages found in the configured repositories")
        return packages

    @staticmethod
    def _write_preferences(path, packages, identity, base_preferences):
        source = packages[identity].source_identity
        preferences = "".join(
            f"Package: {package_identity.name}\n"
            f"Pin: version {package_identity.version}\n"
            f"Pin-Priority: "
            f"{1002 if package_identity.version == identity.version else 1001}\n\n"
            for package_identity, package in packages.items()
            if package.source_identity == source
        )
        path.write_text(preferences + base_preferences)

    def _download_dependencies(self, package, target, env):
        result = self.runner.run(
            ["apt-get", "-s", "--no-install-recommends", "install", target],
            env=env,
            stdout=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            self.runner.run(
                [
                    "apt-get", "-y", "--download-only", "--no-install-recommends",
                    "install", target,
                ],
                env=env,
                check=True,
            )
            return

        print(f"APT could not resolve {target}; trying aptitude", file=sys.stderr)
        result = self.runner.run(
            ["aptitude", "-d", "-y", "--without-recommends", "install", target],
            env={**env, "LC_ALL": "C"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        )
        print(result.stdout, end="")
        if result.returncode:
            raise subprocess.CalledProcessError(
                result.returncode, result.args, output=result.stdout)
        sections = re.findall(
            r"The following NEW packages will be installed:\n((?:[ \t].*\n)+)",
            result.stdout,
        )
        selected = {
            item.split("{", 1)[0].split(":", 1)[0]
            for item in sections[-1].split()
        } if sections else set()
        if package not in selected:
            raise ValueError(f"aptitude did not select the requested package {target}")


def package_identity(path, runner=subprocess):
    output = runner.check_output(
        [
            "dpkg-deb",
            "--show",
            "--showformat=${Package}\t${Version}\t${Architecture}",
            str(path),
        ],
        encoding="utf-8",
    )
    return PackageIdentity(*output.split("\t"))


def package_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dependency_order(graph):
    # Collapse cycles before sorting, so packages outside a cycle are ordered
    # correctly even when they depend on a cyclic group.
    reverse = {node: set() for node in graph}
    for node, dependencies in graph.items():
        for dependency in dependencies:
            reverse[dependency].add(node)
    visited = set()
    finished = []
    for node in sorted(graph):
        if node in visited:
            continue
        visited.add(node)
        stack = [(node, iter(sorted(graph[node])))]
        while stack:
            current, neighbours = stack[-1]
            dependency = next(neighbours, None)
            if dependency is None:
                finished.append(current)
                stack.pop()
            elif dependency not in visited:
                visited.add(dependency)
                stack.append((dependency, iter(sorted(graph[dependency]))))
    components = []
    assigned = set()
    for node in reversed(finished):
        if node in assigned:
            continue
        assigned.add(node)
        group = []
        stack = [node]
        while stack:
            current = stack.pop()
            group.append(current)
            for neighbour in reverse[current]:
                if neighbour not in assigned:
                    assigned.add(neighbour)
                    stack.append(neighbour)
        components.append(sorted(group))
    component_of = {node: index for index, group in enumerate(components) for node in group}
    dependencies = [set() for _ in components]
    dependents = [set() for _ in components]
    for node, children in graph.items():
        parent = component_of[node]
        for child in children:
            target = component_of[child]
            if parent != target:
                dependencies[parent].add(target)
                dependents[target].add(parent)
    ready = [(group[0], index) for index, group in enumerate(components) if not dependencies[index]]
    heapq.heapify(ready)
    ordered = []
    while ready:
        _, index = heapq.heappop(ready)
        ordered.append(components[index])
        for parent in dependents[index]:
            dependencies[parent].remove(index)
            if not dependencies[parent]:
                heapq.heappush(ready, (components[parent][0], parent))
    return ordered, reverse


def write_package_report(archive_dir: Path, report_path: Path, selected, architecture):
    from debian.deb822 import Deb822
    import apt_pkg

    apt_pkg.init_system()
    packages = {}
    providers = {}
    for path in archive_dir.glob("*.deb"):
        control = Deb822(subprocess.check_output(
            ["dpkg-deb", "--field", str(path)], encoding="utf-8"))
        identity = PackageIdentity(*(control[field] for field in ("Package", "Version", "Architecture")))
        if identity in packages:
            raise ValueError(f"Duplicate downloaded package identity: {identity}")
        packages[identity] = (path.stat().st_size, control)
        providers.setdefault(identity.name, []).append((identity, identity.version))
        for alternatives in apt_pkg.parse_depends(control.get("Provides", ""), False, architecture):
            for name, version, _ in alternatives:
                providers.setdefault(name, []).append((identity, version))

    graph = {identity: set() for identity in packages}
    for identity, (_, control) in packages.items():
        for field in ("Pre-Depends", "Depends"):
            for alternatives in apt_pkg.parse_depends(control.get(field, ""), False, architecture):
                for name, version, operator in alternatives:
                    name, _, qualifier = name.partition(":")
                    for candidate, provided_version in providers.get(name, ()):
                        if qualifier not in ("", "any", "native") and candidate.architecture not in (qualifier, "all"):
                            continue
                        if operator and (not provided_version or not apt_pkg.check_dep(provided_version, operator, version)):
                            continue
                        if candidate != identity:
                            graph[identity].add(candidate)

    groups, reverse = _dependency_order(graph)
    def label(identity):
        return f"{identity.name}:{identity.architecture}={identity.version}"

    with report_path.open("w", encoding="utf-8") as report:
        report.write("# Downloaded archives; sizes are compressed .deb bytes, not installed or incremental ISO size.\n")
        report.write("# Dependencies precede dependents; packages in the same group may form a cycle.\n")
        report.write("# Possible required-by relationships come from package metadata, not APT's chosen alternatives.\n")
        report.write("group\tbytes\tMiB\tpackage\tversion\tarchitecture\tselection\tpossible_required_by\tdeclared_dependencies\n")
        for number, group in enumerate(groups, 1):
            for identity in group:
                size, control = packages[identity]
                selection = "selected" if identity in selected else "dependency"
                required_by = "; ".join(label(item) for item in sorted(reverse[identity]))
                declared = "; ".join(
                    f"{field}: {' '.join(control[field].split())}"
                    for field in ("Pre-Depends", "Depends") if control.get(field)
                )
                report.write(
                    f"{number}\t{size}\t{size / 1048576:.2f}\t{identity.name}\t"
                    f"{identity.version}\t{identity.architecture}\t{selection}\t"
                    f"{required_by}\t{declared}\n"
                )


def add_packages_to_pool(archive_dirs: Iterable[Path], pool: Path):
    existing = {}
    for path in sorted(pool.rglob("*.deb")):
        existing.setdefault(package_identity(path), []).append(path)

    added = False
    for archive_dir in archive_dirs:
        for path in sorted(archive_dir.glob("*.deb")):
            identity = package_identity(path)
            if identity in existing:
                if path.resolve() in {
                    previous.resolve() for previous in existing[identity]
                }:
                    continue
                digest = package_sha256(path)
                if any(package_sha256(previous) != digest for previous in existing[identity]):
                    raise ValueError(
                        f"Conflicting SHA256 checksums for {identity} in the ISO package pool")
                path.unlink()
                continue

            filename = (
                f"{identity.name}_{quote(identity.version, safe='+~')}_"
                f"{identity.architecture}.deb")
            destination = pool / "main" / filename
            if destination.exists():
                raise ValueError(f"Package filename collision: {filename}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(destination))
            existing[identity] = [destination]
            added = True
    return added

import copy
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from .action_registry import register_action


_MEDIA_SIGNING_KEY_RELATIVE = Path("trusted.gpg.d/custom-iso-key.gpg")
_MEDIA_SIGNING_KEY = f"/etc/apt/{_MEDIA_SIGNING_KEY_RELATIVE.as_posix()}"


def _is_media_uri(uri):
    parsed = urlsplit(uri)
    if parsed.scheme.lower() == "cdrom":
        return True
    return (
        parsed.scheme.lower() == "file"
        and parsed.netloc.lower() in ("", "localhost")
        and (parsed.path == "/cdrom" or parsed.path.startswith("/cdrom/"))
    )


def _read_sources(path):
    from debian.deb822 import Deb822

    with path.open() as stream:
        return list(Deb822.iter_paragraphs(stream, use_apt_pkg=False))


def _write_sources(path, entries):
    with path.open("w") as stream:
        for entry in entries:
            stream.write(entry.dump() + "\n")


def _set_apt_auth_dir(ctxt, path):
    if not os.path.isabs(path) or not os.path.isdir(path):
        raise ValueError(f"APT authentication directory does not exist: {path}")
    ctxt._cache["apt_auth_dir"] = path


@register_action()
def set_apt_auth_dir(ctxt, path):
    _set_apt_auth_dir(ctxt, path)


def _copy_apt_source(ctxt, source, key_root, dest):
    from .actions import interpret_path

    entries = _read_sources(Path(interpret_path(ctxt, source)))
    root = Path(key_root).resolve()
    apt_root = (root / "etc/apt").resolve()
    try:
        apt_root.relative_to(root)
    except ValueError:
        raise ValueError(f"APT directory is outside key root: {apt_root}")
    for entry in entries:
        key_path = Path(entry["Signed-By"]).relative_to("/")
        if ".." in key_path.parts or key_path.parts[:2] != ("etc", "apt"):
            raise ValueError(f"Unexpected APT signing key path: {key_path}")
        key_file = (root / key_path).resolve()
        try:
            key_file.relative_to(apt_root)
        except ValueError:
            raise ValueError(f"APT signing key is outside {apt_root}: {key_path}")
        key = ctxt.run(
            [
                "gpg", "--batch", "--no-default-keyring",
                "--keyring", str(key_file), "--armor", "--export",
            ],
            stdout=subprocess.PIPE,
            encoding="utf-8",
        ).stdout.strip()
        if not key.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----"):
            raise ValueError(f"Empty APT signing key: {key_path}")
        entry["Signed-By"] = "\n" + "\n".join(
            " " + (line or ".") for line in key.splitlines())
    target = Path(interpret_path(ctxt, dest))
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_sources(target, entries)


@register_action()
def copy_apt_source(ctxt, source, key_root, dest):
    _copy_apt_source(ctxt, source, key_root, dest)


@register_action()
def add_apt_configuration(ctxt, source_root, cleanup_file):
    from .actions import cp

    cache_key = "apt_configuration_cleanup"
    if cache_key in ctxt._cache:
        raise ValueError("APT configuration has already been added")
    root = Path(source_root).resolve()
    sources = sorted((root / "etc/apt/sources.list.d").glob("*.sources"))
    if not sources:
        raise ValueError(f"No deb822 APT sources found in {root}")

    cleanup_paths = []
    for path in Path(cleanup_file).read_text().splitlines():
        relative = Path(path).relative_to("/")
        if ".." in relative.parts or relative.parts[:2] != ("etc", "apt"):
            raise ValueError(f"Unexpected APT cleanup path: {path}")
        cleanup_paths.append(f"$LAYERS[0]/{relative}")

    auth_dir = root / "etc/apt/auth.conf.d"
    set_apt_auth_dir(ctxt, path=str(auth_dir))
    for source in sources:
        copy_apt_source(
            ctxt,
            source=str(source.resolve()),
            key_root=str(root),
            dest=f"$LAYERS[0]/{source.relative_to(root)}",
        )
    for auth_file in sorted(auth_dir.glob("*")):
        if auth_file.is_file():
            cp(
                ctxt,
                source=str(auth_file.resolve()),
                dest=f"$LAYERS[0]/{auth_file.relative_to(root)}",
            )
    ctxt._cache[cache_key] = cleanup_paths


@register_action()
def remove_apt_configuration(ctxt):
    from .actions import rm

    cache_key = "apt_configuration_cleanup"
    if cache_key not in ctxt._cache:
        raise ValueError("APT configuration was not added")
    for path in ctxt._cache[cache_key]:
        rm(ctxt, path=path)
    del ctxt._cache[cache_key]


@register_action()
def disable_media_sources(ctxt):
    from .actions import get_squash_names

    root = Path(ctxt.edit_squashfs(get_squash_names(ctxt)[0]))
    apt_root = root / "etc/apt"
    sources_dir = apt_root / "sources.list.d"
    cache_key = "disabled_media_sources"
    if cache_key in ctxt._cache:
        raise ValueError("ISO media sources are already disabled")

    legacy = [apt_root / "sources.list", *sources_dir.glob("*.list")]
    for path in legacy:
        if not path.is_file():
            continue
        for line in path.read_text().splitlines():
            if line.lstrip().startswith(("deb ", "deb-src ")) and any(
                    _is_media_uri(token) for token in line.split()):
                raise ValueError(f"ISO media APT source in {path} must use deb822")

    backups = {}
    for path in sources_dir.glob("*.sources"):
        entries = _read_sources(path)
        changed = False
        for entry in entries:
            uris = entry.get("URIs", "").split()
            remaining = [uri for uri in uris if not _is_media_uri(uri)]
            if uris and not remaining:
                entry["Enabled"] = "no"
                changed = True
            elif remaining != uris:
                entry["URIs"] = " ".join(remaining)
                changed = True
        if changed:
            backups[path] = path.read_bytes()
            _write_sources(path, entries)
    ctxt._cache[cache_key] = backups


@register_action()
def restore_media_sources(ctxt):
    from .actions import get_squash_names

    cache_key = "disabled_media_sources"
    if cache_key not in ctxt._cache:
        raise ValueError("ISO media sources were not disabled")
    root = Path(ctxt.edit_squashfs(get_squash_names(ctxt)[0]))
    apt_root = root / "etc/apt"
    sources_dir = apt_root / "sources.list.d"

    key = apt_root / _MEDIA_SIGNING_KEY_RELATIVE
    release = Path(ctxt.p("new/iso")) / "dists" / ctxt.get_suite() / "Release"
    ctxt.run(["gpgv", "--keyring", str(key), str(release) + ".gpg", str(release)])

    for path, content in ctxt._cache[cache_key].items():
        path.write_bytes(content)

    updated_sources = {}
    media_uri_count = 0
    for path in sources_dir.glob("*.sources"):
        entries = _read_sources(path)
        changed = False
        updated_entries = []
        for entry in entries:
            uris = entry.get("URIs", "").split()
            media_uris = [uri for uri in uris if _is_media_uri(uri)]
            if not media_uris:
                updated_entries.append(entry)
                continue

            other_uris = [uri for uri in uris if not _is_media_uri(uri)]
            media_uri_count += len(media_uris)
            changed = True
            if other_uris:
                media_entry = copy.deepcopy(entry)
                entry["URIs"] = " ".join(other_uris)
                updated_entries.append(entry)
                media_entry["URIs"] = " ".join(media_uris)
                media_entry["Signed-By"] = _MEDIA_SIGNING_KEY
                media_entry["Enabled"] = "yes"
                updated_entries.append(media_entry)
            else:
                entry["Signed-By"] = _MEDIA_SIGNING_KEY
                entry["Enabled"] = "yes"
                updated_entries.append(entry)
        if changed:
            updated_sources[path] = updated_entries
    if not media_uri_count:
        raise ValueError("No ISO media APT source found")
    for path, entries in updated_sources.items():
        _write_sources(path, entries)
    del ctxt._cache[cache_key]

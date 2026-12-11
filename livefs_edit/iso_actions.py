from pathlib import Path

from .action_registry import register_action


@register_action()
def validate_iso(ctxt, suite, architecture):
    if not suite or not architecture:
        raise ValueError("Expected suite and architecture must not be empty")
    actual_suite = ctxt.get_suite()
    actual_arch = ctxt.get_arch()
    if actual_suite != suite or actual_arch != architecture:
        raise ValueError(
            f"Expected a {suite} {architecture} ISO, got {actual_suite} {actual_arch}")


@register_action()
def set_installer_kernel(ctxt, package):
    import yaml

    path = Path(ctxt.p("new/iso/casper/install-sources.yaml"))
    with path.open() as stream:
        config = yaml.safe_load(stream)
    config["kernel"]["default"] = package
    with path.open("w") as stream:
        yaml.safe_dump(config, stream, sort_keys=False)


@register_action()
def ensure_multipath_bindings(ctxt):
    from .actions import get_squash_names

    root = Path(ctxt.edit_squashfs(get_squash_names(ctxt)[0]))
    bindings = root / "etc/multipath/bindings"
    if not bindings.exists() or bindings.stat().st_size == 0:
        bindings.parent.mkdir(parents=True, exist_ok=True)
        bindings.write_text(
            "# Multipath bindings, Version : 1.0\n"
            "# NOTE: this file is automatically maintained by the multipath program.\n"
            "# You should not need to edit this file in normal circumstances.\n"
            "#\n"
            "# Format:\n"
            "# alias wwid\n"
            "#\n")


@register_action()
def update_media_checksums(ctxt):
    def update():
        ctxt.run(
            [
                "bash", "-o", "pipefail", "-c",
                "export LC_ALL=C; find . -type f ! -name md5sum.txt "
                "! -name boot.cat ! -name boot.catalog -print0 | "
                "sort -z | xargs -0 -r md5sum > md5sum.txt",
            ],
            cwd=ctxt.p("new/iso"),
        )

    ctxt.add_pre_repack_hook(update)

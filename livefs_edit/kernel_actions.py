import glob
import os
from pathlib import Path
import subprocess

from .action_registry import register_action


@register_action()
def replace_kernel(ctxt, flavor, preserve_layers=False):
    from .actions import (
        LayerfsLoc,
        add_debs_to_pool,
        cache_for_dir,
        download_missing_pool_debs,
        get_layerfs_path,
        get_squash_names,
        rm_f,
    )

    meta_package = "linux-" + flavor
    layerfs_path, layerfs_location = get_layerfs_path(ctxt)
    if preserve_layers and (
        not layerfs_path or layerfs_location != LayerfsLoc.INITRD
    ):
        raise ValueError(
            "preserve_layers requires a layer stack selected by the initramfs")

    squash_names = get_squash_names(ctxt)
    base = ctxt.edit_squashfs(squash_names[0])

    cache = cache_for_dir(ctxt, base)
    from apt.progress.text import AcquireProgress

    with ctxt.logged(
        "** updating apt lists... **",
        "** updating apt lists done **",
    ):
        cache.update(AcquireProgress())

    if layerfs_path and not preserve_layers:
        below_kernel = [base]
        for squash_name in squash_names:
            squash_mount = ctxt.mount_squash(squash_name)
            modules_dir = squash_mount.p("usr/lib/modules")
            if os.path.exists(modules_dir) and os.listdir(modules_dir):
                break
            below_kernel.append(squash_mount)
        else:
            raise ValueError("Cannot find the layer that includes the kernel")
    else:
        below_kernel = [base] + [
            ctxt.mount_squash(squash) for squash in squash_names[1:]
        ]

    if preserve_layers:
        squash_name = f"{squash_names[-1]}.{flavor}"
        if os.path.lexists(ctxt.p(f"new/iso/casper/{squash_name}.squashfs")):
            raise ValueError(f"Kernel layer {squash_name}.squashfs already exists")

    new_kernel_layer = ctxt.add_overlay(below_kernel)
    if layerfs_path is not None:
        new_squash_path = ctxt.p(f"new/iso/casper/{squash_name}.squashfs")

        def repack_kernel_layer():
            for directory in ("var/lib/apt", "etc/apt", "var/cache/apt"):
                rm_f(os.path.join(new_kernel_layer.upperdir, directory))
            if not preserve_layers:
                ctxt.run(["rm", new_squash_path])
            ctxt.run(["mksquashfs", new_kernel_layer.upperdir, new_squash_path])

        ctxt.add_pre_repack_hook(repack_kernel_layer)

    ctxt.add_sys_mounts(new_kernel_layer.p())

    script = f'''
#!/bin/sh
case $1 in
prereqs) exit 0;;
esac

echo {meta_package} > /run/kernel-meta-package
'''
    if layerfs_path is None:
        script += '''
mkdir -p $rootmnt/usr/lib/modules
mount $rootmnt/cdrom/casper/extras/modules.squashfs-custom \\
      $rootmnt/usr/lib/modules
mkdir -p /run/systemd/system/usr-lib-modules.mount.d
echo '[Mount]' >> /run/systemd/system/usr-lib-modules.mount.d/lazy.conf
echo 'LazyUnmount=yes' >> /run/systemd/system/usr-lib-modules.mount.d/lazy.conf
'''

    new_kernel_layer.write(
        "etc/initramfs-tools/scripts/init-bottom/live-server",
        script,
    )
    os.chmod(
        new_kernel_layer.p("etc/initramfs-tools/scripts/init-bottom/live-server"),
        0o755,
    )
    new_kernel_layer.write(
        "etc/initramfs-tools/conf.d/casperize.conf",
        "export CASPER_GENERATE_UUID=1\n",
    )
    if layerfs_path is not None:
        new_kernel_layer.write(
            "etc/initramfs-tools/conf.d/default-layer.conf",
            f"LAYERFS_PATH={squash_name}.squashfs\n",
        )

    cache = cache_for_dir(ctxt, new_kernel_layer.p())
    cache[meta_package].mark_install()
    debs = download_missing_pool_debs(ctxt, cache)
    add_debs_to_pool(ctxt, debs=debs)

    media_mount = new_kernel_layer.p("mnt")
    ctxt.add_mount(None, ctxt.p("new/iso"), media_mount, options="bind")
    os_release = new_kernel_layer.p("etc/os-release")
    codename = ctxt.run(
        ["bash", "-c", f"source {os_release}; echo $VERSION_CODENAME"],
        stdout=subprocess.PIPE,
        encoding="utf-8",
    ).stdout.strip()
    new_kernel_layer.write(
        "etc/apt/sources.list",
        f"deb [check-date=no] file:///mnt {codename} main restricted\n",
    )
    apt_command = ["chroot", new_kernel_layer.p(), "apt-get"]
    if preserve_layers:
        apt_command += ["-o", "Dir::Etc::sourceparts=-"]

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    env["LANG"] = "C.UTF-8"
    try:
        ctxt.run([*apt_command, "update"])
        ctxt.run([*apt_command, "install", "-y", meta_package], env=env)
    finally:
        ctxt.umount(media_mount)

    [old_kernel] = glob.glob(ctxt.p("old/iso/casper/vmlinu?"))
    [kernel] = glob.glob(new_kernel_layer.p(f"boot/vmlinu?-*{flavor}*"))
    [initrd] = glob.glob(new_kernel_layer.p(f"boot/initrd.img-*{flavor}*"))
    ctxt.run([
        "mv",
        kernel,
        ctxt.p("new/iso/casper/" + os.path.basename(old_kernel)),
    ])
    ctxt.run(["mv", initrd, ctxt.p("new/iso/casper/initrd")])

    initrd_dir = ctxt.tmpdir()
    ctxt.run(["unmkinitramfs", ctxt.p("new/iso/casper/initrd"), initrd_dir])
    unpacked_initrd = Path(initrd_dir)
    uuid_conf = unpacked_initrd / "conf/uuid.conf"
    if not uuid_conf.exists():
        uuid_conf = next(
            (
                path / "conf/uuid.conf"
                for path in sorted(unpacked_initrd.iterdir(), reverse=True)
                if path.is_dir() and (path / "conf/uuid.conf").exists()
            ),
            None,
        )
    if uuid_conf is None:
        raise ValueError("uuid.conf not found in replacement initrd")
    if preserve_layers:
        layer_conf = uuid_conf.parent / "conf.d/default-layer.conf"
        expected_layer = f"LAYERFS_PATH={squash_name}.squashfs"
        if not layer_conf.is_file() or expected_layer not in layer_conf.read_text().splitlines():
            raise ValueError("Replacement initrd does not select the new kernel layer")
    ctxt.run([
        "mv",
        str(uuid_conf),
        ctxt.p("new/iso/.disk/casper-uuid-custom"),
    ])

    if layerfs_path is None:
        ctxt.run([
            "mksquashfs",
            new_kernel_layer.p("lib/modules"),
            ctxt.p("new/iso/casper/extras/modules.squashfs-custom"),
        ])

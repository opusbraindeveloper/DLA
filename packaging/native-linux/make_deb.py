"""Package an already frozen candidate without installing it anywhere.

Only private Ubuntu 24.04 x86_64 evaluation is supported. Shared-library
dependencies come from dpkg-shlibdeps plus the introspection-loaded GTK/WebKit
runtime; no Python package or manual Python installation is required by users.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from notices import source_date_epoch, verify_for_bundle
from package_layout import (COMMAND, DESKTOP_ENTRY, DOCUMENTATION, EXECUTABLE,
                            ICON, LEGACY_PACKAGE, PACKAGE, RUNTIME)
from source_bundle import verify_companion


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", required=True, help="Explicit Debian version for this source build")
    parser.add_argument("--notices", type=Path, required=True, help="Generated and verified notices for this exact bundle")
    parser.add_argument("--inventory", type=Path, required=True,
                        help="Original inventory used to generate the notices")
    parser.add_argument("--source-companion", type=Path,
                        help="Verified separate source tar; adds a bound retrieval receipt to package documentation")
    parser.add_argument("--application-license", type=Path,
                        default=Path(__file__).resolve().parents[2] / "LICENSE")
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9][0-9A-Za-z.+~:-]*', args.version):
        parser.error("Invalid Debian version")
    try:
        build_date = source_date_epoch()
    except ValueError as error:
        parser.error(str(error))
    bundle = args.bundle.resolve(strict=True)
    application_license = args.application_license.resolve(strict=True)
    notice_verification = verify_for_bundle(args.notices, bundle, expected_version=args.version,
                                            inventory_path=args.inventory,
                                            application_license_path=application_license)
    source_receipt = None
    if args.source_companion:
        source_receipt = verify_companion(args.source_companion, notice_verification['inventory_sha256'],
                                          notice_verification.get('inventory_binding'))
    stage = args.work_dir.resolve() / "deb-stage"
    if stage.exists():
        parser.error(f"Staging already exists; use a fresh work directory: {stage}")
    (stage / "DEBIAN").mkdir(parents=True)
    (stage / "debian").mkdir()
    control = (f"Source: {PACKAGE}\nMaintainer: DLA private candidate\n\nPackage: {PACKAGE}\n"
               "Architecture: amd64\nDescription: DownLoadAnything private desktop candidate\n")
    (stage / "debian/control").write_text(control)
    elf = []
    for path in sorted(bundle.rglob("*")):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                if stream.read(4) == b"\x7fELF":
                    elf.append(path)
    shlibs = subprocess.run(["dpkg-shlibdeps", "-O", "--ignore-missing-info", *[f"-e{p}" for p in elf]],
                            cwd=stage, check=True, capture_output=True, text=True)
    dependency_line = next(line for line in shlibs.stdout.splitlines() if line.startswith("shlibs:Depends="))
    dependencies = dependency_line.split("=", 1)[1]
    # GI loads these dynamically, so ELF dependency scanning cannot discover them.
    dependencies += ", libgtk-3-0t64 (>= 3.24.41), libwebkit2gtk-4.1-0 (>= 2.52.6), libgdk-pixbuf-2.0-0, shared-mime-info"
    shutil.rmtree(stage / "debian")
    runtime = stage / RUNTIME
    docs = stage / DOCUMENTATION
    shutil.copytree(bundle, runtime, symlinks=True)
    shutil.copytree(args.notices, runtime / "THIRD-PARTY-NOTICES")
    shutil.copytree(args.notices, docs)
    shutil.copy2(application_license, runtime / "LICENSE")
    shutil.copy2(application_license, docs / "LICENSE")
    if source_receipt:
        for directory in (runtime, docs):
            (directory / 'SOURCE-COMPANION.json').write_text(json.dumps(source_receipt, indent=2) + '\n')
            (directory / 'SOURCE-COMPANION.txt').write_text(
                'Matching component sources are provided separately alongside this package:\n'
                + source_receipt['filename'] + '\nSHA256: ' + source_receipt['sha256']
                + '\nKeep both artifacts together when sharing this private candidate.\n'
                'The companion includes native source packages and certifi source, with original licences.\n'
                'See its README and manifests. This is not complete redistribution clearance.\n')
    desktop = stage / DESKTOP_ENTRY
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        "[Desktop Entry]\nType=Application\nName=DownLoadAnything\n"
        f"Exec=/{EXECUTABLE}\nTerminal=false\nCategories=Network;FileTransfer;\nIcon=/{ICON}\n")
    command = stage / COMMAND
    command.parent.mkdir(parents=True)
    command.symlink_to(f"/{EXECUTABLE}")
    installed_size = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file() and not p.is_symlink()) // 1024
    (stage / "DEBIAN/control").write_text(
        f"Package: {PACKAGE}\nVersion: {args.version}\nArchitecture: amd64\n"
        "Maintainer: DLA private candidate\nSection: net\nPriority: optional\n"
        f"Installed-Size: {installed_size}\nDepends: {dependencies}\n"
        f"Conflicts: {LEGACY_PACKAGE}\nReplaces: {LEGACY_PACKAGE}\n"
        "Description: DownLoadAnything private desktop candidate\n"
        " Requires the distribution GTK3/WebKitGTK runtime and a graphical session.\n"
        " Not a portable runtime or a certified public release.\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        parser.error("Refusing to overwrite an earlier package")
    dpkg_options = ["--root-owner-group"]
    epoch = None
    if build_date is not None:
        epoch = int(build_date.timestamp())
        # dpkg only clamps newer mtimes. Older inputs can differ between builds.
        for path in [stage, *stage.rglob("*")]:
            os.utime(path, (epoch, epoch), follow_symlinks=False)
        dpkg_options += ["--threads-max=1", "-Zxz", "-z6"]
    subprocess.run(["dpkg-deb", *dpkg_options, "--build", str(stage), str(args.output.resolve())], check=True)
    result = {"package": str(args.output.resolve()), "sha256": hashlib.sha256(args.output.read_bytes()).hexdigest(),
              "version": args.version, "package_name": PACKAGE, "source_date_epoch": epoch,
              "notice_verification": notice_verification,
              "source_companion": source_receipt,
              "application_license_sha256": hashlib.sha256(application_license.read_bytes()).hexdigest(),
              "bytes": args.output.stat().st_size, "depends": dependencies, "elf_files_scanned": len(elf),
              "dpkg_shlibdeps_warnings": shlibs.stderr, "installed": False}
    (args.work_dir / "deb-result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "dpkg_shlibdeps_warnings"}, indent=2))


if __name__ == "__main__":
    main()

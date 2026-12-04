#!/usr/bin/env python3
"""Build dist/github-runner-manager_<version>_all.deb using only the Python stdlib
(works on Windows, macOS or Linux - no dpkg-deb needed).

    python packaging/build_deb.py [--maintainer "Name <email>"]
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rm_core  # noqa: E402

PKG = "github-runner-manager"
LIB = f"usr/lib/{PKG}"
APP_FILES = ["runner_manager.py", "rm_core.py", "rm_platform.py"]

LAUNCHER = f"""#!/bin/sh
exec python3 /{LIB}/runner_manager.py "$@"
"""

DESKTOP = f"""[Desktop Entry]
Type=Application
Name=GitHub Runner Manager
GenericName=Self-hosted Runner Manager
Comment=Manage GitHub Actions self-hosted runners: start/stop, register, live job logs
Exec={PKG}
Icon={PKG}
Terminal=false
Categories=Development;
Keywords=github;actions;runner;ci;self-hosted;
StartupWMClass={PKG}
StartupNotify=true
"""

POSTINST = """#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
"""

PRERM = f"""#!/bin/sh
set -e
rm -rf /{LIB}/__pycache__
exit 0
"""

POSTRM = """#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
    command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
"""

def _read_lf(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def _copyright_text() -> str:
    lic = ROOT / "LICENSE"
    if lic.is_file():
        body = "\n".join(" " + (l if l else ".") for l in lic.read_text(encoding="utf-8").splitlines())
    else:
        body = " Permission is hereby granted, free of charge, to any person obtaining a copy of this software."
    return (
        "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n"
        f"Upstream-Name: {PKG}\n\n"
        "Files: *\n"
        f"Copyright: {time.strftime('%Y')} GitHub Runner Manager authors\n"
        "License: MIT\n"
        f"{body}\n"
    )


def build_files() -> dict[str, tuple[bytes, int]]:
    """path inside package -> (content, mode)"""
    files: dict[str, tuple[bytes, int]] = {}
    for f in APP_FILES:
        files[f"{LIB}/{f}"] = (_read_lf(ROOT / f), 0o755 if f == "runner_manager.py" else 0o644)
    files[f"usr/bin/{PKG}"] = (LAUNCHER.encode(), 0o755)
    files[f"usr/share/applications/{PKG}.desktop"] = (DESKTOP.encode(), 0o644)
    for n in (32, 48, 64, 128, 256):
        files[f"usr/share/icons/hicolor/{n}x{n}/apps/{PKG}.png"] = (rm_core.png_bytes(n), 0o644)
    files[f"usr/share/pixmaps/{PKG}.png"] = (rm_core.png_bytes(128), 0o644)
    files[f"usr/share/doc/{PKG}/copyright"] = (_copyright_text().encode(), 0o644)
    if (ROOT / "README.md").exists():
        files[f"usr/share/doc/{PKG}/README.md"] = (_read_lf(ROOT / "README.md"), 0o644)
    return files


def tar_gz(entries: dict[str, tuple[bytes, int]], add_dirs: bool, mtime: int | None = None) -> bytes:
    buf = io.BytesIO()
    if mtime is None:
        mtime = int(os.environ.get("SOURCE_DATE_EPOCH", int(time.time())))
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=mtime) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
            def info(name, mode, size=0, kind=tarfile.REGTYPE):
                ti = tarfile.TarInfo("./" + name if name else ".")
                ti.mode, ti.size, ti.type, ti.mtime = mode, size, kind, mtime
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = "root"
                return ti
            if add_dirs:
                dirs = {""}
                for path in entries:
                    parts = path.split("/")[:-1]
                    for i in range(1, len(parts) + 1):
                        dirs.add("/".join(parts[:i]))
                for d in sorted(dirs):
                    tar.addfile(info(d, 0o755, kind=tarfile.DIRTYPE))
            else:
                tar.addfile(info("", 0o755, kind=tarfile.DIRTYPE))
            for path, (data, mode) in sorted(entries.items()):
                tar.addfile(info(path, mode, len(data)), io.BytesIO(data))
    return buf.getvalue()


def ar_archive(members: list[tuple[str, bytes]], mtime: int | None = None) -> bytes:
    out = bytearray(b"!<arch>\n")
    if mtime is None:
        mtime = int(os.environ.get("SOURCE_DATE_EPOCH", int(time.time())))
    for name, data in members:
        hdr = f"{name:<16}{mtime:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode()
        assert len(hdr) == 60
        out += hdr + data
        if len(data) % 2:
            out += b"\n"
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--maintainer", default=os.environ.get("DEB_MAINTAINER",
                                                           "GitHub Runner Manager maintainers <noreply@localhost>"))
    ap.add_argument("--out", default=str(ROOT / "dist"))
    a = ap.parse_args()

    version = rm_core.APP_VERSION
    files = build_files()
    installed_kb = sum(len(d) for d, _ in files.values()) // 1024 + 1
    control = f"""Package: {PKG}
Version: {version}
Section: devel
Priority: optional
Architecture: all
Depends: python3 (>= 3.8), python3-tk
Recommends: pkexec | policykit-1, xdg-utils
Suggests: gh, libnotify-bin
Installed-Size: {installed_kb}
Maintainer: {a.maintainer}
Description: Desktop manager for GitHub Actions self-hosted runners
 Discover the self-hosted runners on this machine, start/stop/restart them
 (systemd services or interactive), register new runners and remove old ones.
 Follow the runner's diagnostic logs and step output live with a per-job step
 tracker, browse job history, see workflow runs and edit runner labels (gh).
"""
    mtime = int(os.environ.get("SOURCE_DATE_EPOCH", int(time.time())))
    md5sums = "".join(f"{hashlib.md5(d).hexdigest()}  {p}\n" for p, (d, _) in sorted(files.items()))
    control_tar = tar_gz({
        "control": (control.encode(), 0o644),
        "md5sums": (md5sums.encode(), 0o644),
        "postinst": (POSTINST.encode(), 0o755),
        "prerm": (PRERM.encode(), 0o755),
        "postrm": (POSTRM.encode(), 0o755),
    }, add_dirs=False, mtime=mtime)
    data_tar = tar_gz(files, add_dirs=True, mtime=mtime)
    deb = ar_archive([("debian-binary", b"2.0\n"), ("control.tar.gz", control_tar), ("data.tar.gz", data_tar)], mtime=mtime)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{PKG}_{version}_all.deb"
    target.write_bytes(deb)
    print(f"Built {target} ({len(deb) / 1024:.0f} KB)")


if __name__ == "__main__":
    main()

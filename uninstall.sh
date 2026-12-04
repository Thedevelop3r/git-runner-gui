#!/bin/sh
# Remove a per-user install made by install.sh. Runners are not touched.
# (If you installed the .deb, use:  sudo apt remove github-runner-manager)
PKG=github-runner-manager
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
rm -rf "$DATA/$PKG"
rm -f "$HOME/.local/bin/$PKG" "$DATA/applications/$PKG.desktop"
for n in 32 48 64 128 256; do rm -f "$DATA/icons/hicolor/${n}x${n}/apps/$PKG.png"; done
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q "$DATA/applications" || true
echo "GitHub Runner Manager removed. (Settings in ~/.config/$PKG were kept.)"

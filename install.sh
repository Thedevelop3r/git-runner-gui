#!/bin/sh
# Install GitHub Runner Manager for the current user on any Linux distro
# (Fedora, Arch, openSUSE, ... - on Debian/Ubuntu/Mint you can use the .deb instead).
# No root needed. Adds an app-menu entry and the 'github-runner-manager' command.
#
#   sh install.sh
set -e
PKG=github-runner-manager
SRC=$(cd "$(dirname "$0")" && pwd)
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DEST="$DATA/$PKG"
BIN="$HOME/.local/bin"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required." >&2; exit 1
fi
if ! python3 -c "import tkinter" >/dev/null 2>&1; then
    echo "Python tkinter is missing. Install it first:" >&2
    echo "  Debian/Ubuntu/Mint: sudo apt install python3-tk" >&2
    echo "  Fedora:             sudo dnf install python3-tkinter" >&2
    echo "  Arch/Manjaro:       sudo pacman -S tk" >&2
    echo "  openSUSE:           sudo zypper install python3-tk" >&2
    exit 1
fi

mkdir -p "$DEST" "$BIN" "$DATA/applications"
for f in runner_manager.py rm_core.py rm_platform.py README.md uninstall.sh; do
    [ -f "$SRC/$f" ] && cp "$SRC/$f" "$DEST/"
done
chmod +x "$DEST/runner_manager.py" "$DEST/uninstall.sh" 2>/dev/null || true

for n in 32 48 64 128 256; do
    mkdir -p "$DATA/icons/hicolor/${n}x${n}/apps"
    python3 "$DEST/runner_manager.py" --write-png "$n" "$DATA/icons/hicolor/${n}x${n}/apps/$PKG.png"
done

ESCAPED_APP=$(printf '%s' "$DEST/runner_manager.py" | sed "s/'/'\\\\''/g")
printf '#!/bin/sh\nexec python3 '\''%s'\'' "$@"\n' "$ESCAPED_APP" > "$BIN/$PKG"
chmod +x "$BIN/$PKG"

ESCAPED_EXEC=$(printf '%s' "$BIN/$PKG" | sed 's/\\/\\\\/g; s/"/\\"/g')
cat > "$DATA/applications/$PKG.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=GitHub Runner Manager
GenericName=Self-hosted Runner Manager
Comment=Manage GitHub Actions self-hosted runners
Exec="$ESCAPED_EXEC"
Icon=$PKG
Terminal=false
Categories=Development;
Keywords=github;actions;runner;ci;
StartupWMClass=$PKG
EOF

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q "$DATA/applications" || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t "$DATA/icons/hicolor" || true

echo "Installed to $DEST"
echo "Open 'GitHub Runner Manager' from your app menu, or run: $PKG"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "(Add $BIN to your PATH to use the command from a terminal.)";; esac
command -v pkexec >/dev/null 2>&1 || echo "Tip: install pkexec/polkit so service actions can ask for your password."

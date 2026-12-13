#!/bin/bash
# FM-1 Capture installer for Fedora — by qb
# Installs what it needs with dnf (asks for your password once), then puts the app in your
# applications menu. Run it from this folder:  bash install.sh
set -e
cd "$(dirname "$0")"

echo "== FM-1 Capture: installing =="

need=()
python3 -c "import tkinter" 2>/dev/null || need+=(python3-tkinter)
command -v parec >/dev/null || need+=(pulseaudio-utils)
command -v ffmpeg >/dev/null || need+=(ffmpeg-free)
command -v xdg-open >/dev/null || need+=(xdg-utils)
if [ ${#need[@]} -gt 0 ]; then
    echo "Installing: ${need[*]}"
    sudo dnf install -y "${need[@]}"
else
    echo "Everything it needs is already installed."
fi

mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"
install -m 755 fm1-capture.py "$HOME/.local/bin/fm1-capture"
install -m 644 fm1-capture.svg "$HOME/.local/share/icons/hicolor/scalable/apps/fm1-capture.svg"
cat > "$HOME/.local/share/applications/fm1-capture.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=FM-1 Capture
Comment=Show and record the FM-1's screen and sound over USB
Exec=$HOME/.local/bin/fm1-capture
Icon=fm1-capture
Terminal=false
Categories=AudioVideo;Audio;Video;Recorder;
EOF
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo
echo "Done. Open \"FM-1 Capture\" from your applications menu, or type:  fm1-capture"
echo "Videos and screenshots go to: $(xdg-user-dir VIDEOS 2>/dev/null || echo "$HOME/Videos")/FM-1"
echo "To remove it later:  bash uninstall.sh"

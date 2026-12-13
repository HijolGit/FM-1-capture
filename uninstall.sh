#!/bin/bash
# Removes FM-1 Capture (your videos stay where they are).
rm -f "$HOME/.local/bin/fm1-capture" \
      "$HOME/.local/share/applications/fm1-capture.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/fm1-capture.svg"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "FM-1 Capture removed."

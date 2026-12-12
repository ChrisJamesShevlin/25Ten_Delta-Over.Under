#!/usr/bin/env bash
# One-off on a new laptop: adds the "Grovers" icon to the applications menu, pointing at this folder's start_app.sh.
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p ~/.local/share/applications
sed "s|__APP_DIR__|$here|" "$here/grovers.desktop" > ~/.local/share/applications/grovers.desktop
update-desktop-database ~/.local/share/applications 2>/dev/null || true
echo "Installed: search 'Grovers' in the applications menu."

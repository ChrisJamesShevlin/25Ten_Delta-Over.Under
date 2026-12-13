#!/usr/bin/env bash
# One-off on a new laptop: adds the "25Ten Delta" icon to the applications menu, pointing at this folder's start_app.sh.
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p ~/.local/share/applications
rm -f ~/.local/share/applications/grovers.desktop   # old name
sed "s|__APP_DIR__|$here|g" "$here/25tendelta.desktop" > ~/.local/share/applications/25tendelta.desktop
update-desktop-database ~/.local/share/applications 2>/dev/null || true
echo "Installed: search '25Ten Delta' in the applications menu."

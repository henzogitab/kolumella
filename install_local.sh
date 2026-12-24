#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Installa Kolumella per l'utente corrente: comando, icona e voce di menu.
# I file del programma restano in questa cartella.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ICON_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/scalable/apps"

if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    echo "Manca l'ambiente Python: $APP_DIR/.venv" >&2
    exit 1
fi

mkdir -p "$BIN_DIR" "$APPS_DIR" "$ICON_DIR"

cat > "$BIN_DIR/kolumella" << EOF
#!/usr/bin/env bash
exec "$APP_DIR/.venv/bin/python" "$APP_DIR/app.py" "\$@"
EOF
chmod +x "$BIN_DIR/kolumella"

cp "$APP_DIR/kolumella.svg" "$ICON_DIR/kolumella.svg"

cat > "$APPS_DIR/kolumella.desktop" << EOF
[Desktop Entry]
Name=Kolumella
GenericName=PDF Editor
GenericName[it]=Editor PDF
Comment=Lightweight PDF editor
Comment[it]=Editor PDF leggero
Exec="$BIN_DIR/kolumella" %f
Icon=kolumella
Terminal=false
Type=Application
Categories=Office;Viewer;Graphics;
MimeType=application/pdf;
StartupWMClass=kolumella
EOF

# Il vecchio nome: il comando resta come alias, la voce di menu doppia sparisce
if [ -e "$BIN_DIR/litepdf" ] || [ -L "$BIN_DIR/litepdf" ]; then
    ln -sf kolumella "$BIN_DIR/litepdf"
fi
if command -v xdg-mime >/dev/null 2>&1 \
    && [ "$(xdg-mime query default application/pdf 2>/dev/null || true)" = "litepdf.desktop" ]; then
    xdg-mime default kolumella.desktop application/pdf || true
fi
rm -f "$APPS_DIR/litepdf.desktop" "$ICON_DIR/litepdf.svg"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPS_DIR" || true
fi

echo "Installazione completata:"
echo "  Comando: $BIN_DIR/kolumella"
echo "  Menu:    $APPS_DIR/kolumella.desktop"

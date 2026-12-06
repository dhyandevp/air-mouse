#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$(mktemp -d)"
REPO_DIR="${BUILD_DIR}/repo"
APP_DIR="${BUILD_DIR}/app"
OUT_BUNDLE="${ROOT_DIR}/dev.dhyandev.AirMouse.flatpak"

trap 'rm -rf "${BUILD_DIR}"' EXIT

flatpak build-init --arch=x86_64 "${APP_DIR}" dev.dhyandev.AirMouse org.freedesktop.Sdk org.freedesktop.Platform 26.08

mkdir -p "${APP_DIR}/files/bin" \
         "${APP_DIR}/files/share/applications" \
         "${APP_DIR}/files/share/metainfo" \
         "${APP_DIR}/files/share/icons/hicolor/scalable/apps"

install -Dm755 "${ROOT_DIR}/air_mouse.py" "${APP_DIR}/files/bin/air_mouse.py"
cat > "${APP_DIR}/files/bin/air-mouse" <<'EOF'
#!/bin/sh
exec python3 /app/bin/air_mouse.py "$@"
EOF
chmod +x "${APP_DIR}/files/bin/air-mouse"

install -Dm644 "${ROOT_DIR}/air_mouse/air_mouse.ino" \
  "${APP_DIR}/files/share/air-mouse/air_mouse/air_mouse.ino"
install -Dm644 "${ROOT_DIR}/air_mouse/secrets.example.h" \
  "${APP_DIR}/files/share/air-mouse/air_mouse/secrets.example.h"
install -Dm644 "${ROOT_DIR}/flatpak/dev.dhyandev.AirMouse.desktop" \
  "${APP_DIR}/files/share/applications/dev.dhyandev.AirMouse.desktop"
install -Dm644 "${ROOT_DIR}/flatpak/dev.dhyandev.AirMouse.metainfo.xml" \
  "${APP_DIR}/files/share/metainfo/dev.dhyandev.AirMouse.metainfo.xml"
install -Dm644 "${ROOT_DIR}/flatpak/dev.dhyandev.AirMouse.svg" \
  "${APP_DIR}/files/share/icons/hicolor/scalable/apps/dev.dhyandev.AirMouse.svg"

flatpak build-finish "${APP_DIR}" \
  --runtime=org.gnome.Platform/x86_64/50 \
  --command=air-mouse \
  --share=network \
  --share=ipc \
  --socket=wayland \
  --socket=fallback-x11 \
  --device=all \
  --filesystem=xdg-config/autostart:create

flatpak build-export "${REPO_DIR}" "${APP_DIR}"
flatpak build-bundle "${REPO_DIR}" "${OUT_BUNDLE}" dev.dhyandev.AirMouse
echo "Built Flatpak bundle: ${OUT_BUNDLE}"

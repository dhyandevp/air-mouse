#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$(mktemp -d)"
REPO_DIR="${BUILD_DIR}/repo"
APP_DIR="${BUILD_DIR}/app"
OUT_BUNDLE="${ROOT_DIR}/dev.dhyandev.AirMouse.flatpak"

trap 'rm -rf "${BUILD_DIR}"' EXIT

cargo build --release --manifest-path "${ROOT_DIR}/tracking_core/Cargo.toml"

flatpak build-init --arch=x86_64 "${APP_DIR}" dev.dhyandev.AirMouse org.freedesktop.Sdk org.freedesktop.Platform 26.08

mkdir -p "${APP_DIR}/files/bin" \
         "${APP_DIR}/files/lib" \
         "${APP_DIR}/files/share/applications" \
         "${APP_DIR}/files/share/metainfo" \
         "${APP_DIR}/files/share/icons/hicolor/128x128/apps" \
         "${APP_DIR}/files/share/icons/hicolor/256x256/apps" \
         "${APP_DIR}/files/share/icons/hicolor/512x512/apps"

install -Dm755 "${ROOT_DIR}/tracking_core/target/release/libair_mouse_core.so" "${APP_DIR}/files/lib/libair_mouse_core.so"
install -Dm755 "${ROOT_DIR}/air_mouse.py" "${APP_DIR}/files/bin/air_mouse.py"
cat > "${APP_DIR}/files/bin/air-mouse" <<'EOF'
#!/bin/sh
exec python3 /app/bin/air_mouse.py "$@"
EOF
chmod +x "${APP_DIR}/files/bin/air-mouse"

install -Dm644 "${ROOT_DIR}/flatpak/dev.dhyandev.AirMouse.desktop" \
  "${APP_DIR}/files/share/applications/dev.dhyandev.AirMouse.desktop"
install -Dm644 "${ROOT_DIR}/flatpak/dev.dhyandev.AirMouse.metainfo.xml" \
  "${APP_DIR}/files/share/metainfo/dev.dhyandev.AirMouse.metainfo.xml"
install -Dm644 "${ROOT_DIR}/flatpak/icons/128x128.png" \
  "${APP_DIR}/files/share/icons/hicolor/128x128/apps/dev.dhyandev.AirMouse.png"
install -Dm644 "${ROOT_DIR}/flatpak/icons/256x256.png" \
  "${APP_DIR}/files/share/icons/hicolor/256x256/apps/dev.dhyandev.AirMouse.png"
install -Dm644 "${ROOT_DIR}/flatpak/icons/512x512.png" \
  "${APP_DIR}/files/share/icons/hicolor/512x512/apps/dev.dhyandev.AirMouse.png"

flatpak build-finish "${APP_DIR}" \
  --runtime=org.gnome.Platform/x86_64/50 \
  --command=air-mouse \
  --share=network \
  --share=ipc \
  --socket=wayland \
  --socket=fallback-x11 \
  --device=all \
  --filesystem=xdg-config/air-mouse:create \
  --filesystem=xdg-config/autostart:create

flatpak build-export "${REPO_DIR}" "${APP_DIR}"
flatpak build-bundle "${REPO_DIR}" "${OUT_BUNDLE}" dev.dhyandev.AirMouse
echo "Built Flatpak bundle: ${OUT_BUNDLE}"

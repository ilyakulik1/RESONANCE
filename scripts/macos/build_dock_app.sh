#!/bin/bash
# Собирает RESONANCE.app в корне проекта. Приложение можно перетащить в Dock:
# оно запускает main.py из .venv и не открывает Terminal.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC_DIR="$ROOT/scripts/macos"
APP="$ROOT/RESONANCE.app"
ICON_SRC="$SRC_DIR/icon.png"
PYTHON_FW="/Library/Frameworks/Python.framework/Versions/3.14"

if [[ ! -f "$ICON_SRC" ]]; then
  echo "Нет иконки: $ICON_SRC" >&2
  exit 1
fi
if [[ ! -f "$PYTHON_FW/Headers/Python.h" ]]; then
  echo "Не найден Python.framework 3.14, на котором собран .venv." >&2
  exit 1
fi

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

ICONSET="$(mktemp -d)/AppIcon.iconset"
mkdir -p "$ICONSET"
for spec in \
  "16:icon_16x16.png" \
  "32:icon_16x16@2x.png" \
  "32:icon_32x32.png" \
  "64:icon_32x32@2x.png" \
  "128:icon_128x128.png" \
  "256:icon_128x128@2x.png" \
  "256:icon_256x256.png" \
  "512:icon_256x256@2x.png" \
  "512:icon_512x512.png" \
  "1024:icon_512x512@2x.png"
do
  size="${spec%%:*}"
  name="${spec##*:}"
  sips -z "$size" "$size" "$ICON_SRC" --out "$ICONSET/$name" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"
rm -rf "$(dirname "$ICONSET")"
cp "$ICON_SRC" "$APP/Contents/Resources/icon.png"
cp "$SRC_DIR/bootstrap.py" "$APP/Contents/Resources/bootstrap.py"

clang -arch arm64 \
  -mmacosx-version-min=12.0 \
  -I"$PYTHON_FW/Headers" \
  -o "$APP/Contents/MacOS/RESONANCE" \
  "$SRC_DIR/launcher.c" \
  "$PYTHON_FW/Python"

cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>ru</string>
  <key>CFBundleDisplayName</key>
  <string>RESONANCE</string>
  <key>CFBundleExecutable</key>
  <string>RESONANCE</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>app.resonance.player</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>RESONANCE</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1.0</string>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.music</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSPrincipalClass</key>
  <string>NSApplication</string>
</dict>
</plist>
EOF

codesign --force --sign - "$APP/Contents/MacOS/RESONANCE"
codesign --force --sign - "$APP"

LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [[ -x "$LSREGISTER" ]]; then
  "$LSREGISTER" -f "$APP" >/dev/null
fi

echo "Собрано: $APP"

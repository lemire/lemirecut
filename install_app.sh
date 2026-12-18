#!/bin/bash
# Put "Karaoke Studio" in /Applications, so that it opens from Spotlight,
# Launchpad or the Dock like any other app.
#
#   ./install_app.sh
#
# The app runs the code in this folder: after editing or pulling, just reopen
# it. Run this again only if you move the folder or change app/. macOS may then
# ask for the recording permissions again.
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
DEST="/Applications/Karaoke Studio.app"
OLD="$HOME/Applications/Karaoke Studio.app"      # where it used to go
[ -w /Applications ] || { echo "error: /Applications is not writable by this account" >&2; exit 1; }
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
APP="$BUILD/Karaoke Studio.app"

command -v clang >/dev/null || { echo "error: needs clang (xcode-select --install)" >&2; exit 1; }
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$BUILD/icon.iconset"

/usr/bin/clang -O2 -fobjc-arc -framework Cocoa "-DREPO=\"$REPO\"" \
    "$REPO/app/launcher.m" -o "$APP/Contents/MacOS/karaoke-studio"

for s in 16 32 128 256 512; do
    sips -z $s $s "$REPO/app/icon.png" --out "$BUILD/icon.iconset/icon_${s}x${s}.png" >/dev/null
    sips -z $((s * 2)) $((s * 2)) "$REPO/app/icon.png" \
        --out "$BUILD/icon.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$BUILD/icon.iconset" -o "$APP/Contents/Resources/icon.icns"

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>Karaoke Studio</string>
    <key>CFBundleIdentifier</key><string>local.lemirecut.karaoke-studio</string>
    <key>CFBundleExecutable</key><string>karaoke-studio</string>
    <key>CFBundleIconFile</key><string>icon</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>1.0</string>
    <key>LSUIElement</key><true/>
    <key>NSMicrophoneUsageDescription</key><string>Records your voice with the screen.</string>
    <key>NSCameraUsageDescription</key><string>Records the webcam picture-in-picture.</string>
    <key>NSAppleEventsUsageDescription</key><string>Brings windows to the front and resizes the one you record.</string>
</dict>
</plist>
PLIST
plutil -lint -s "$APP/Contents/Info.plist"
codesign --force --sign - "$APP" 2>/dev/null

rm -rf "$DEST"
mv "$APP" "$DEST"
rm -rf "$OLD"
echo "✓ installed $DEST"
echo "  open it from Spotlight (⌘Space, \"Karaoke Studio\")"

#!/bin/bash
# Installs the pinned OBS Studio build under ~/.aw-obs-studio/ without admin
# rights. Run detached; progress is written to install.json (one JSON object
# per write, atomically replaced). Arguments come from the app, never from
# the network: $1 url, $2 sha256, $3 version.
set -u
URL="$1"; SHA="$2"; VER="$3"
ROOT="$HOME/.aw-obs-studio"
DL="$ROOT/dl"
APP="$ROOT/OBS.app"
STATE="$ROOT/install.json"
mkdir -p "$DL"; chmod 700 "$ROOT"

write() { # phase, ok(0/1), message
  printf '{"phase":"%s","done":%s,"error":"%s","version":"%s","updated_at":%s}\n' \
    "$1" "$2" "$3" "$VER" "$(date +%s)" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}
fail() { write "failed" true "$1"; exit 1; }

if [ -f "$APP/Contents/Info.plist" ] && \
   [ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "$APP/Contents/Info.plist" 2>/dev/null)" = "$VER" ]; then
  write "installed" true ""; exit 0
fi

DMG="$DL/OBS-$VER.dmg"
write "downloading" false ""
if [ ! -f "$DMG" ] || [ "$(shasum -a 256 "$DMG" | cut -d' ' -f1)" != "$SHA" ]; then
  curl -fL --retry 3 --retry-delay 2 -o "$DMG.part" "$URL" || fail "download failed"
  mv "$DMG.part" "$DMG"
fi
write "verifying" false ""
GOT="$(shasum -a 256 "$DMG" | cut -d' ' -f1)"
if [ "$GOT" != "$SHA" ]; then
  rm -f "$DMG"; fail "sha256 mismatch (got $GOT)"
fi
write "mounting" false ""
MNT="$ROOT/mnt"; mkdir -p "$MNT"
hdiutil attach -nobrowse -readonly -noverify -mountpoint "$MNT" "$DMG" >/dev/null 2>&1 || fail "hdiutil attach failed"
write "copying" false ""
rm -rf "$APP.new"
if ! ditto "$MNT/OBS.app" "$APP.new"; then hdiutil detach "$MNT" -force >/dev/null 2>&1; fail "copy failed"; fi
hdiutil detach "$MNT" -force >/dev/null 2>&1
rm -rf "$APP"; mv "$APP.new" "$APP"
xattr -dr com.apple.quarantine "$APP" 2>/dev/null
write "checking" false ""
spctl --assess --type execute "$APP" >/dev/null 2>&1 || true
[ -x "$APP/Contents/MacOS/OBS" ] || fail "OBS binary missing after copy"
rm -f "$DMG"
write "installed" true ""

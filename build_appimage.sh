#!/usr/bin/env bash
#
# Builds "Moodle_Video_Downloader-x86_64.AppImage" - a portable Linux app that
# bundles Python, Tkinter, Playwright + Chromium (including ALL of Chromium's own
# shared libraries) and ffmpeg (with its libraries).
#
# At RUNTIME the AppImage needs no installed Python, ffmpeg, browser or system
# libraries beyond a compatible glibc (the host's dynamic loader and C library).
#
# Build-time requirements: curl, tar, readelf, a system ffmpeg to copy, internet
# access, and FUSE (for appimagetool).
#
set -euo pipefail

# ---- Configuration --------------------------------------------------------
APP_NAME="Moodle_Video_Downloader"
PY_VERSION_PREFIX="3.12"   # python-build-standalone variant
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_APP="$HERE/moodle_downloader_gui.py"

BUILD="${BUILD_DIR:-$HERE/build}"
DL="$BUILD/downloads"
APPDIR="$BUILD/AppDir"
OUT="$HERE/${APP_NAME}-x86_64.AppImage"

mkdir -p "$DL"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/app" "$APPDIR/usr/playwright" \
         "$APPDIR/usr/lib/ffmpeg" "$APPDIR/usr/lib/chromium"

# ---- helper: copy an ELF's full (recursive) ldd closure into a directory,
#      skipping the glibc family (provided by the host loader). --------------
copy_closure() {  # $1 = ELF file, $2 = destination dir
  ldd "$1" 2>/dev/null | awk '{print $3}' | grep -E '^/' | while read -r lib; do
    case "$(basename "$lib")" in
      ld-linux*|libc.so*|libm.so*|libdl.so*|libpthread*|librt.so*|libresolv*|\
      libnss_*|libnsl.so*|libutil.so*|libBrokenLocale*|libanl.so*) continue;;
    esac
    cp -Ln "$lib" "$2/" 2>/dev/null || true
  done
}

echo "==> 1/7  Fetch relocatable Python (python-build-standalone)"
PY_TARBALL="$DL/python.tar.gz"
if [ ! -s "$PY_TARBALL" ]; then
  PY_URL="$(curl -fsSL https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest \
    | grep -oE 'https://[^"]*cpython-'"$PY_VERSION_PREFIX"'\.[0-9]+(\+|%2B)[0-9]+-x86_64-unknown-linux-gnu-install_only\.tar\.gz' \
    | head -1)"
  [ -n "$PY_URL" ] || { echo "   !! No matching Python release URL found." >&2; exit 1; }
  echo "   -> $PY_URL"
  curl -fsSL -o "$PY_TARBALL" "$PY_URL"
fi
tar -xzf "$PY_TARBALL" -C "$BUILD"          # extracts top-level folder "python/"
cp -a "$BUILD/python/." "$APPDIR/usr/"
rm -rf "$BUILD/python"
PYBIN="$APPDIR/usr/bin/python3"
"$PYBIN" --version

echo "==> 2/7  Install Python packages (playwright)"
"$PYBIN" -m pip install --no-cache-dir --upgrade pip >/dev/null
"$PYBIN" -m pip install --no-cache-dir playwright

echo "==> 3/7  Put Chromium (for Playwright) into the AppImage"
PW_CACHE="$DL/playwright-browsers"
mkdir -p "$PW_CACHE"
PLAYWRIGHT_BROWSERS_PATH="$PW_CACHE" "$PYBIN" -m playwright install chromium
cp -a "$PW_CACHE/." "$APPDIR/usr/playwright/"

echo "==> 4/7  Bundle ALL of Chromium's shared libraries"
CHROME="$(find "$APPDIR/usr/playwright" -maxdepth 3 -name chrome -type f | head -1)"
[ -n "$CHROME" ] || { echo "   !! Chromium binary not found." >&2; exit 1; }
CLDIR="$(dirname "$CHROME")"
copy_closure "$CHROME" "$APPDIR/usr/lib/chromium"
for so in "$CLDIR"/*.so*; do
  [ -e "$so" ] && copy_closure "$so" "$APPDIR/usr/lib/chromium"
done
echo "   -> $(ls "$APPDIR/usr/lib/chromium" | wc -l) libraries bundled for Chromium"
# Completeness check: every NEEDED soname of chrome / its helpers / the bundle
# must be either a glibc lib or present in the bundle (or beside chrome).
"$PYBIN" - "$CHROME" "$CLDIR" "$APPDIR/usr/lib/chromium" <<'PYEOF'
import os, sys, subprocess, glob
chrome, cldir, bundle = sys.argv[1:4]
glibc = {'ld-linux-x86-64.so.2','ld-linux.so.2','libc.so.6','libm.so.6','libdl.so.2',
         'libpthread.so.0','librt.so.1','libresolv.so.2','libnsl.so.1','libutil.so.1',
         'libBrokenLocale.so.1','libanl.so.1'}
have = {os.path.basename(p) for p in glob.glob(bundle + '/*')}
have |= {os.path.basename(p) for p in glob.glob(cldir + '/*.so*')}
def needed(f):
    try:
        out = subprocess.check_output(['readelf', '-d', f], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return []
    return [ln.split('[')[1].split(']')[0] for ln in out.splitlines() if 'NEEDED' in ln]
elfs = [chrome] + glob.glob(cldir + '/*.so*') + glob.glob(bundle + '/*')
missing = {n for e in elfs for n in needed(e) if n not in glibc and n not in have}
if missing:
    print("   !! Chromium bundle incomplete, missing:", sorted(missing)); sys.exit(1)
print("   -> Chromium library closure is complete")
PYEOF

echo "==> 5/7  Bundle ffmpeg (system) + its libraries"
# A fully-static ffmpeg (johnvansickle) segfaults on DNS/network (NSS issue with
# static glibc). So we bundle the dynamic system ffmpeg plus its libraries;
# glibc/loader come from the host.
SYS_FF="$(command -v ffmpeg || true)"
[ -n "$SYS_FF" ] || { echo "   !! A system ffmpeg is required to build (e.g. 'apt install ffmpeg')." >&2; exit 1; }
cp -L "$SYS_FF" "$APPDIR/usr/bin/ffmpeg"; chmod +x "$APPDIR/usr/bin/ffmpeg"
copy_closure "$SYS_FF" "$APPDIR/usr/lib/ffmpeg"
echo "   -> $(ls "$APPDIR/usr/lib/ffmpeg" | wc -l) libraries bundled for ffmpeg"

echo "==> 6/7  Add app, AppRun, desktop entry and icon"
cp "$SRC_APP" "$APPDIR/usr/app/moodle_downloader_gui.py"

# Icon (256x256 PNG) without extra packages.
"$PYBIN" - "$APPDIR/${APP_NAME}.png" <<'PYEOF'
import sys, struct, zlib
path = sys.argv[1]
W = H = 256
bg = (241, 103, 35)      # Moodle orange
fg = (255, 255, 255)
cx = cy = 128; rad = 74
rows = bytearray()
for y in range(H):
    rows.append(0)       # PNG filter type 0
    for x in range(W):
        r, g, b = fg if (x - cx) ** 2 + (y - cy) ** 2 <= rad ** 2 else bg
        rows += bytes((r, g, b))
def chunk(tag, data):
    c = tag + data
    return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
png = b"\x89PNG\r\n\x1a\n"
png += chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(bytes(rows), 9))
png += chunk(b"IEND", b"")
open(path, "wb").write(png)
PYEOF
mkdir -p "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp "$APPDIR/${APP_NAME}.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/${APP_NAME}.png"

cat > "$APPDIR/${APP_NAME}.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Moodle Video Downloader
Comment=Download Moodle videos via their detected .m3u8 stream
Exec=AppRun
Icon=${APP_NAME}
Categories=AudioVideo;Network;Utility;
Terminal=false
EOF

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/bash
HERE="$(dirname "$(readlink -f "${0}")")"
export PATH="$HERE/usr/bin:$PATH"
export PLAYWRIGHT_BROWSERS_PATH="$HERE/usr/playwright"
export MDL_FFMPEG="$HERE/usr/bin/ffmpeg"
# Bundled libraries are kept per-subprocess (see the app) so they do not affect
# Python itself; the app prepends these dirs to LD_LIBRARY_PATH for ffmpeg and
# for the Chromium browser process respectively.
export MDL_FFMPEG_LIBS="$HERE/usr/lib/ffmpeg"
export MDL_CHROMIUM_LIBS="$HERE/usr/lib/chromium"
# Help Tkinter find its bundled Tcl/Tk.
for d in "$HERE"/usr/lib/tcl*; do [ -d "$d" ] && export TCL_LIBRARY="$d"; done
for d in "$HERE"/usr/lib/tk*;  do [ -d "$d" ] && export TK_LIBRARY="$d"; done
exec "$HERE/usr/bin/python3" "$HERE/usr/app/moodle_downloader_gui.py" "$@"
EOF
chmod +x "$APPDIR/AppRun"

echo "==> 6b/7  Sanitize: strip locally compiled bytecode and build-path leaks"
# Python recompiles source as needed at runtime; removing the locally built
# .pyc files (which embed the absolute build path in their metadata) keeps the
# builder's username/paths out of the published image and shrinks it a little.
find "$APPDIR/usr/lib/python3.12/site-packages" -type d -name __pycache__ \
     -prune -exec rm -rf {} + 2>/dev/null || true
# The console-script wrapper is unused at runtime (we import playwright as a
# module); give it a portable shebang instead of the absolute build python.
if [ -f "$APPDIR/usr/bin/playwright" ]; then
  sed -i '1s|^#!.*|#!/usr/bin/env python3|' "$APPDIR/usr/bin/playwright"
fi
# Playwright records the absolute driver path in its .links registry; rewrite
# the build path to a neutral placeholder (the driver is located via the
# package itself, so this hint does not need to be a real path).
if [ -d "$APPDIR/usr/playwright/.links" ]; then
  grep -rIl -- "$APPDIR" "$APPDIR/usr/playwright/.links" 2>/dev/null | \
    while read -r f; do sed -i "s|$APPDIR|/app|g" "$f"; done
fi

echo "==> 7/7  Fetch appimagetool and package"
AIT="$DL/appimagetool-x86_64.AppImage"
if [ ! -s "$AIT" ]; then
  curl -fsSL -o "$AIT" \
    https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-x86_64.AppImage
  chmod +x "$AIT"
fi
rm -f "$OUT"
if ! ARCH=x86_64 "$AIT" "$APPDIR" "$OUT" 2>"$BUILD/ait.log"; then
  echo "   (FUSE run failed, retrying with --appimage-extract-and-run)"
  ARCH=x86_64 "$AIT" --appimage-extract-and-run "$APPDIR" "$OUT"
fi
chmod +x "$OUT"

echo
echo "DONE: $OUT"
ls -lh "$OUT"

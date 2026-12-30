#!/usr/bin/env python3
"""
Build a self-contained desktop app with PyInstaller, bundling Playwright's
Chromium and a static ffmpeg. Run this ON the target OS:

  * Windows -> dist/MoodleVideoDownloader/  (folder with MoodleVideoDownloader.exe)
  * macOS   -> dist/MoodleVideoDownloader.app

It is what the GitHub Actions release workflow runs on the Windows and macOS
runners. The Linux build uses build_appimage.sh instead.

Requires: pip install playwright pyinstaller   (done by the workflow).
"""
import io
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
BROWSERS = os.path.join(ROOT, "ms-playwright")      # Chromium is installed here
FFDIR = os.path.join(ROOT, "ffmpeg_bin")            # static ffmpeg lands here
APPNAME = "MoodleVideoDownloader"
IS_WIN = sys.platform.startswith("win")

# A static ffmpeg per OS (single self-contained binary, no system libraries).
FFMPEG_WIN = ("https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
              "ffmpeg-master-latest-win64-gpl.zip")
FFMPEG_MAC = "https://evermeet.cx/ffmpeg/getrelease/zip"


def run(cmd, **kw):
    print("+", " ".join(cmd), flush=True)
    subprocess.check_call(cmd, **kw)


def download(url: str) -> bytes:
    print("downloading", url, flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "moodle-video-downloader-build"})
    with urllib.request.urlopen(req) as resp:
        return resp.read()


def install_chromium() -> None:
    env = os.environ.copy()
    env["PLAYWRIGHT_BROWSERS_PATH"] = BROWSERS
    run([sys.executable, "-m", "playwright", "install", "chromium"], env=env)


def fetch_ffmpeg() -> str:
    os.makedirs(FFDIR, exist_ok=True)
    z = zipfile.ZipFile(io.BytesIO(download(FFMPEG_WIN if IS_WIN else FFMPEG_MAC)))
    if IS_WIN:
        member = next(n for n in z.namelist() if n.endswith("bin/ffmpeg.exe"))
        out = os.path.join(FFDIR, "ffmpeg.exe")
    else:
        member = next(n for n in z.namelist() if n.rstrip("/").endswith("ffmpeg"))
        out = os.path.join(FFDIR, "ffmpeg")
    with z.open(member) as src, open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
    if not IS_WIN:
        os.chmod(out, 0o755)
    print("ffmpeg ->", out, flush=True)
    return out


def build(ffmpeg_path: str) -> None:
    sep = ";" if IS_WIN else ":"
    args = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--windowed", "--name", APPNAME,
        # Chromium: bundle folder -> <bundle>/ms-playwright (the app points
        # PLAYWRIGHT_BROWSERS_PATH here at runtime).
        "--add-data", f"{BROWSERS}{sep}ms-playwright",
        # ffmpeg: bundle binary -> <bundle>/ffmpeg/ffmpeg(.exe).
        "--add-binary", f"{ffmpeg_path}{sep}ffmpeg",
        # Pull in Playwright's package data and its Node driver.
        "--collect-all", "playwright",
        os.path.join(ROOT, "moodle_downloader_gui.py"),
    ]
    run(args)


def main() -> None:
    install_chromium()
    ff = fetch_ffmpeg()
    build(ff)
    print("\nDone. See the dist/ folder.", flush=True)


if __name__ == "__main__":
    main()

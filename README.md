# Moodle Video Downloader (GUI + AppImage)

A standalone graphical Moodle video downloader.
You only provide the **website URL** of the Moodle page that holds the video -
the program captures the video stream(s) automatically and downloads them. Both
HLS streams (`.m3u8`) and direct video files (`.mp4`, e.g. H5P interactive
videos) are detected, by watching network traffic and by reading the players in
the page. Each suggested file name comes from the page heading (emoji removed).

## Modes

- **Single page** - enter the URL of a page that contains the video(s); open the
  browser, log in, play, and the stream(s) are captured.
- **Scan module** - enter the course/module start page; the program opens every
  section and video page (`mod/page`, `mod/url`, `mod/resource`, `mod/hvp`,
  `mod/lti`, …) and collects the streams automatically. Players that only load on
  play may need a manual click; afterwards you can still play any missed video by
  hand in the same window.

The login is saved (see "Login"), so in scan mode you usually only log in once.

## Usage

1. Enter the **website URL** of the Moodle page.
2. Choose an **output folder**.
3. Click **"Open browser & capture link(s)"** -> a Chromium window opens.
4. **Log in** there and **start the video**. As the stream loads, every detected
   `.m3u8` link appears in the list (together with the cookies/headers needed for
   authenticated streams).
5. In the list, **tick** the streams you want and give each one a **file name**.
   You can download several videos in one go.
6. Close the browser window, then click **"Download selected"**.

## Login (persistent session)

You log in once in the browser window; the session (cookies incl. the Moodle
session cookie, and localStorage) is saved to
`~/.config/moodle-video-downloader/browser-profile/state.json` and restored on
the next start - the program never sees or stores your password. Use the
**"Reset login"** button to delete the saved session.

## Notes

The captured cookies/headers are passed to ffmpeg so that login-protected streams
work too. If a page exposes several `.m3u8` links (e.g. different qualities) they
all appear as separate rows. You can also paste a link manually via "Add".

## Download

Grab the build for your OS from the [latest release](https://github.com/Zogl/moodle-video-downloader/releases/latest).
Every build is self-contained (bundles Python, Chromium and ffmpeg) - nothing
needs to be installed.

### Linux (AppImage)

```bash
chmod +x Moodle_Video_Downloader-x86_64.AppImage
./Moodle_Video_Downloader-x86_64.AppImage
```

### Windows

Download `MoodleVideoDownloader-Windows-x64.zip`, unzip it, and run
`MoodleVideoDownloader.exe`. The app is unsigned, so Windows SmartScreen may warn
on first launch - choose "More info" -> "Run anyway".

### macOS

Download `MoodleVideoDownloader-macOS-x64.zip`, unzip it, and move
`MoodleVideoDownloader.app` to Applications. The app is unsigned, so on first
launch right-click it and choose "Open" (or run
`xattr -dr com.apple.quarantine MoodleVideoDownloader.app`). The macOS build is
x86_64 and runs on Apple Silicon via Rosetta.

## Without the AppImage (development)

```bash
pip install playwright
playwright install chromium
# ffmpeg must be on PATH
python3 moodle_downloader_gui.py
```

## Building yourself

Linux (AppImage):

```bash
./build_appimage.sh
```

Build-time requirements: `curl`, `tar`, `readelf`, a system `ffmpeg` to copy,
FUSE and internet access. The script downloads a relocatable Python
(python-build-standalone) and Playwright's Chromium, bundles Chromium's and
ffmpeg's complete shared-library closures (verified for completeness), and
packages everything with `appimagetool`.

Windows / macOS (run on the target OS):

```bash
pip install playwright pyinstaller
python build_desktop.py   # output in dist/
```

The Windows and macOS releases are built automatically on GitHub-hosted runners
by `.github/workflows/release.yml`: push a tag like `v1.2.3` (or run the workflow
by hand against an existing tag) and the built apps are attached to that release.

## Files

- `moodle_downloader_gui.py` - the application (Tkinter GUI + Playwright + ffmpeg)
- `build_appimage.sh` - Linux AppImage build script
- `build_desktop.py` - Windows/macOS build script (PyInstaller)
- `.github/workflows/release.yml` - CI that builds and publishes Win/macOS releases
- `LICENSE` - MIT license

The built binaries are large (they bundle Chromium, ffmpeg and Python) and are
intentionally not committed; they are published as GitHub Release assets.

## License

Released under the MIT License - see [`LICENSE`](LICENSE).

The AppImage bundles third-party components (Chromium, ffmpeg, Python), each
under its own license; they are invoked as separate programs and keep their
respective licenses. The MIT license above covers only the code in this
repository.

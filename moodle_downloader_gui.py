#!/usr/bin/env python3
"""
Moodle Video Downloader - GUI with automatic .m3u8 detection

You only enter the website URL of the Moodle page that contains the video. The
program then opens a real browser (Chromium via Playwright). You log in there as
usual and start the video. As soon as the video stream loads, the program
automatically captures the .m3u8 link(s) - including the required cookies/headers
- and downloads the video afterwards with ffmpeg.

HLS streams usually expose a "master" playlist that references several "variant"
(quality) playlists. A player also fires analytics requests that merely contain
".m3u8" inside a query parameter. To avoid a confusing list, the program:
  * only treats a request as a stream when its URL *path* ends in ".m3u8"
    (so analytics pings such as .../ping.gif?...m3u8... are ignored), and
  * groups the real playlists by their folder and shows one entry per folder
    (preferring the master), so you normally get exactly one row per video.

The suggested file name for each video is taken from the heading shown above the
embedded player on the Moodle page.

Workflow:
  1. Enter the website URL and choose an output folder.
  2. Click "Open browser" -> Chromium opens, log in, start the video.
  3. Detected video streams appear in the table. Tick the ones you want and
     double-click the Name cell to rename. Columns are resizable (drag the
     header borders).
  4. Click "Download selected" (multiple videos are downloaded one after another).

Requires ffmpeg and Playwright Chromium. The AppImage bundles both (and all of
Chromium's own libraries), so no system packages are needed.
"""

import os
import re
import sys
import queue
import shlex
import shutil
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlparse


def _bundle_dir() -> str | None:
    """Resource directory when running as a PyInstaller bundle, else None.
    Used by the packaged Windows/macOS builds to locate bundled binaries."""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return None


def _bundled_ffmpeg() -> str | None:
    """Path to an ffmpeg binary shipped inside the bundle, if present."""
    base = _bundle_dir()
    if not base:
        return None
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    for cand in (os.path.join(base, "ffmpeg", exe), os.path.join(base, exe)):
        if os.path.exists(cand):
            return cand
    return None


def configure_bundled_runtime() -> None:
    """When frozen (PyInstaller), point Playwright at the Chromium bundled next to
    the app and expose the bundled ffmpeg, so the packaged Windows/macOS app is
    self-contained. A no-op when running from source."""
    base = _bundle_dir()
    if not base:
        return
    browsers = os.path.join(base, "ms-playwright")
    if os.path.isdir(browsers) and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers
    ff = _bundled_ffmpeg()
    if ff and not os.environ.get("MDL_FFMPEG"):
        os.environ["MDL_FFMPEG"] = ff


def find_ffmpeg() -> str | None:
    """Locate ffmpeg: environment variable first (AppImage), then a bundled copy
    (PyInstaller Windows/macOS build), then PATH."""
    env = os.environ.get("MDL_FFMPEG")
    if env and os.path.exists(env):
        return env
    bundled = _bundled_ffmpeg()
    if bundled:
        return bundled
    return shutil.which("ffmpeg")


def subprocess_env_with_libs(var_name: str) -> dict:
    """Return a copy of the environment with the bundled library directory named
    by ``var_name`` prepended to LD_LIBRARY_PATH (used to isolate ffmpeg's and
    Chromium's bundled libraries from each other and from Python)."""
    env = os.environ.copy()
    libs = os.environ.get(var_name)
    if libs and os.path.isdir(libs):
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = libs + (os.pathsep + prev if prev else "")
    return env


def browser_profile_dir() -> str:
    """Directory where the browser keeps its session (cookies/login), so you only
    have to log in once. Honours XDG_CONFIG_HOME, else ~/.config."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    d = os.path.join(base, "moodle-video-downloader", "browser-profile")
    os.makedirs(d, exist_ok=True)
    return d


# Direct (progressive) video file extensions - e.g. an H5P interactive video
# usually points <video src> straight at an .mp4 file instead of an HLS playlist.
VIDEO_FILE_EXTS = (".mp4", ".m4v", ".webm", ".mov", ".ogv", ".m4a")


def is_playlist_url(url: str) -> bool:
    """True only if the URL path ends in .m3u8 (ignores query strings). This
    rejects analytics/tracking requests that merely carry an .m3u8 URL inside a
    query parameter (e.g. JWPlayer's ping.gif?...&mu=...playlist.m3u8...)."""
    try:
        return urlparse(url).path.lower().endswith(".m3u8")
    except Exception:  # noqa: BLE001
        return False


def is_video_file_url(url: str) -> bool:
    """True if the URL path ends in a direct video file extension."""
    try:
        return urlparse(url).path.lower().endswith(VIDEO_FILE_EXTS)
    except Exception:  # noqa: BLE001
        return False


def is_capturable_media(url: str) -> bool:
    """A stream we can download: an HLS playlist or a direct video file."""
    return is_playlist_url(url) or is_video_file_url(url)


# Match emoji / pictographs so they can be stripped from suggested names.
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF\U00002B00-\U00002BFF\uFE0F\u200D]"
)


def clean_title(title: str) -> str:
    """Drop emoji/pictographs (e.g. a leading 💡) and collapse whitespace."""
    t = _EMOJI_RE.sub("", title or "")
    return re.sub(r"\s+", " ", t).strip()


def classify_url(url: str) -> tuple[str, str, int]:
    """Classify a stream URL by its path. Returns (folder, role, bitrate).
    A direct video file is its own group (keyed by the full URL) so two files in
    the same directory are never collapsed into one row."""
    if is_video_file_url(url):
        return url, "file", -1
    path = urlparse(url).path
    folder, _, fname = path.rpartition("/")
    fname = fname.lower()
    m = re.search(r"_b(\d+)", fname)
    bitrate = int(m.group(1)) if m else -1
    if ("chunklist" not in fname) and (
        "playlist" in fname or "master" in fname or fname.startswith("index")
    ):
        role = "master"
    elif "chunklist" in fname or "media" in fname or bitrate >= 0:
        role = "variant"
    else:
        role = "media"
    return folder, role, bitrate


# JavaScript that, given an <iframe> element, returns the text of the nearest
# heading that precedes it (walking previous siblings and climbing ancestors).
JS_FIND_HEADING = """
node => {
    const isH = e => e && /^H[1-6]$/.test(e.tagName);
    let n = node;
    while (n) {
        let p = n.previousElementSibling;
        while (p) {
            if (isH(p)) return p.textContent.trim();
            const h = p.querySelector && p.querySelector('h1,h2,h3,h4,h5,h6');
            if (h) return h.textContent.trim();
            p = p.previousElementSibling;
        }
        n = n.parentElement;
    }
    return '';
}
"""


# JavaScript that returns the Moodle page's own main heading (used as a fallback
# when a stream's issuing iframe has no nearby heading of its own).
JS_PAGE_HEADING = """
() => {
    const sels = ['h1.h2', '#page-header h1', '.page-context-header h1',
                  '#region-main h1', 'h1'];
    for (const s of sels) {
        const e = document.querySelector(s);
        if (e && e.textContent.trim()) return e.textContent.trim();
    }
    return (document.title || '').replace(/\\s*\\|\\s*Moodle\\s*$/i, '').trim();
}
"""


# JavaScript that collects direct media URLs (<video>/<audio>/<source>) from a
# frame's document - catches progressive .mp4 videos that never hit an .m3u8.
JS_COLLECT_MEDIA = """
() => {
    const out = [];
    const push = u => { if (u && /^https?:/i.test(u)) out.push(u); };
    document.querySelectorAll('video,audio').forEach(v => {
        push(v.currentSrc); push(v.src);
        v.querySelectorAll('source').forEach(s => push(s.src));
    });
    document.querySelectorAll('source').forEach(s => push(s.src));
    return out;
}
"""


def title_to_filename(title: str, index: int) -> str:
    """Turn a heading into a safe .mp4 file name, or fall back to video_N.mp4."""
    t = clean_title(title)
    if not t:
        return f"video_{index}.mp4"
    t = re.sub(r'[\\/:*?"<>|\0]+', "", t)   # drop characters illegal in file names
    t = re.sub(r"\s+", " ", t).strip(" .")
    t = t[:120].strip()
    return (t or f"video_{index}") + ".mp4"


def group_streams(raw: list[dict]) -> tuple[list[dict], list[dict]]:
    """Given the raw detected stream dicts ({url, headers, title}), return
    (representatives, all). One representative per folder (master preferred, else
    highest-bitrate variant, else first). The folder's title is carried onto every
    entry of that folder (the master is often requested too early to resolve its
    own title and inherits it from a sibling variant)."""
    groups: dict[str, list[dict]] = {}
    for item in raw:
        folder, role, bitrate = classify_url(item["url"])
        groups.setdefault(folder, []).append(
            {
                "url": item["url"],
                "headers": item.get("headers", {}),
                "title": item.get("title", ""),
                "role": role,
                "bitrate": bitrate,
            }
        )

    reps: list[dict] = []
    all_items: list[dict] = []
    for entries in groups.values():
        folder_title = next((e["title"] for e in entries if e.get("title")), "")
        for e in entries:
            e["title"] = e.get("title") or folder_title
        all_items.extend(entries)

        masters = [e for e in entries if e["role"] == "master"]
        if masters:
            rep = masters[0]
        else:
            with_br = [e for e in entries if e["bitrate"] >= 0]
            rep = max(with_br, key=lambda e: e["bitrate"]) if with_br else entries[0]
        reps.append({**rep, "role": "video", "title": folder_title or rep.get("title", "")})
    return reps, all_items


class MoodleDownloaderGUI:
    # Table columns: internal id -> (heading, width, stretch, anchor)
    COLUMNS = {
        "sel": ("\u2713", 40, False, "center"),
        "type": ("Type", 80, False, "center"),
        "name": ("Name (double-click to edit)", 300, True, "w"),
        "url": ("Stream URL", 520, True, "w"),
    }

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Moodle Video Downloader")
        self.root.minsize(900, 700)

        self.ff_proc: subprocess.Popen | None = None
        self.browser_thread: threading.Thread | None = None
        self.browser_stop = threading.Event()
        self.cancel_event = threading.Event()
        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()

        self.auto_items: list[dict] = []       # one representative per folder
        self.auto_items_all: list[dict] = []   # every detected playlist
        self.manual_items: list[dict] = []     # manually added links
        self.name_overrides: dict[str, str] = {}  # url -> name the user typed
        self.checked: dict[str, bool] = {}        # url -> ticked?
        self.by_url: dict[str, dict] = {}         # url -> current item (headers…)
        self._editor: ttk.Entry | None = None

        self._build_ui()
        self._poll_ui_queue()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 5}
        frm = ttk.Frame(self.root, padding=12)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        r = 0
        ttk.Label(
            frm, text="Moodle Video Downloader", font=("TkDefaultFont", 14, "bold")
        ).grid(row=r, column=0, columnspan=3, sticky="w")
        r += 1
        self.help_var = tk.StringVar()
        ttk.Label(
            frm, textvariable=self.help_var, foreground="#555555",
            wraplength=860, justify="left",
        ).grid(row=r, column=0, columnspan=3, sticky="w", pady=(0, 8))

        r += 1
        modebar = ttk.Frame(frm)
        modebar.grid(row=r, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 2))
        ttk.Label(modebar, text="Mode:").pack(side="left")
        self.mode_var = tk.StringVar(value="single")
        ttk.Radiobutton(
            modebar, text="Single page", value="single",
            variable=self.mode_var, command=self._on_mode_change,
        ).pack(side="left", padx=6)
        ttk.Radiobutton(
            modebar, text="Scan module", value="scan",
            variable=self.mode_var, command=self._on_mode_change,
        ).pack(side="left", padx=6)

        r += 1
        self.url_label_var = tk.StringVar(value="Page URL:")
        ttk.Label(frm, textvariable=self.url_label_var).grid(row=r, column=0, sticky="w", **pad)
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(frm, textvariable=self.url_var)
        url_entry.grid(row=r, column=1, columnspan=2, sticky="ew", **pad)
        url_entry.focus()

        r += 1
        ttk.Label(frm, text="Output folder:").grid(row=r, column=0, sticky="w", **pad)
        self.folder_var = tk.StringVar(value=os.path.expanduser("~"))
        ttk.Entry(frm, textvariable=self.folder_var).grid(
            row=r, column=1, sticky="ew", **pad
        )
        ttk.Button(frm, text="Browse…", command=self._choose_folder).grid(
            row=r, column=2, sticky="ew", **pad
        )

        r += 1
        openrow = ttk.Frame(frm)
        openrow.grid(row=r, column=0, columnspan=3, sticky="ew", **pad)
        openrow.columnconfigure(0, weight=1)
        self.open_btn = ttk.Button(
            openrow, text="1) Open browser & capture stream(s)", command=self._go
        )
        self.open_btn.grid(row=0, column=0, sticky="ew")
        ttk.Button(openrow, text="Reset login", command=self._reset_login).grid(
            row=0, column=1, padx=(6, 0)
        )

        r += 1
        header = ttk.Frame(frm)
        header.grid(row=r, column=0, columnspan=3, sticky="ew", padx=10)
        ttk.Label(header, text="Detected video streams:").pack(side="left")
        self.show_all_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            header, text="Show variants too", variable=self.show_all_var,
            command=self._refresh_tree,
        ).pack(side="right", padx=6)
        ttk.Button(header, text="Select all", command=lambda: self._select_all(True)).pack(
            side="right", padx=2
        )
        ttk.Button(header, text="Deselect all", command=lambda: self._select_all(False)).pack(
            side="right", padx=2
        )

        # Table with resizable columns + vertical and horizontal scrollbars.
        r += 1
        table = ttk.Frame(frm)
        table.grid(row=r, column=0, columnspan=3, sticky="nsew", **pad)
        frm.rowconfigure(r, weight=1)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)

        cols = tuple(self.COLUMNS.keys())
        self.tree = ttk.Treeview(table, columns=cols, show="headings", height=9)
        for cid, (heading, width, stretch, anchor) in self.COLUMNS.items():
            self.tree.heading(cid, text=heading)
            self.tree.column(cid, width=width, minwidth=40, stretch=stretch, anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        hsb = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-Button-1>", self._on_tree_double)

        r += 1
        manual = ttk.Frame(frm)
        manual.grid(row=r, column=0, columnspan=3, sticky="ew", **pad)
        manual.columnconfigure(1, weight=1)
        ttk.Label(manual, text="Add link manually:").grid(row=0, column=0, sticky="w")
        self.manual_var = tk.StringVar()
        ttk.Entry(manual, textvariable=self.manual_var).grid(
            row=0, column=1, sticky="ew", padx=6
        )
        ttk.Button(manual, text="Add", command=self._add_manual).grid(row=0, column=2)

        r += 1
        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=3, sticky="ew", **pad)
        btns.columnconfigure(0, weight=1)
        btns.columnconfigure(1, weight=1)
        self.download_btn = ttk.Button(
            btns, text="2) Download selected", command=self._start_download
        )
        self.download_btn.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.cancel_btn = ttk.Button(
            btns, text="Cancel", command=self._cancel_download, state="disabled"
        )
        self.cancel_btn.grid(row=0, column=1, sticky="ew", padx=(5, 0))

        r += 1
        self.progress = ttk.Progressbar(frm, mode="indeterminate")
        self.progress.grid(row=r, column=0, columnspan=3, sticky="ew", **pad)

        r += 1
        ttk.Label(frm, text="Log:").grid(row=r, column=0, sticky="w", **pad)
        r += 1
        log_frame = ttk.Frame(frm)
        log_frame.grid(row=r, column=0, columnspan=3, sticky="nsew", **pad)
        frm.rowconfigure(r, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=7, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text["yscrollcommand"] = scroll.set

        r += 1
        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(frm, textvariable=self.status_var, foreground="#1a7f37").grid(
            row=r, column=0, columnspan=3, sticky="w", padx=10
        )

        self._on_mode_change()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_mode_change(self) -> None:
        if self.mode_var.get() == "scan":
            self.url_label_var.set("Course/Module URL:")
            self.open_btn.configure(text="1) Open browser & scan module")
            self.help_var.set(
                "Scan mode: enter the course/module start-page URL. Log in once if "
                "needed, then the program opens every section and video page and "
                "collects the streams automatically. Players that only load on play "
                "may need a manual click - afterwards you can still play any missed "
                "video by hand in the same window."
            )
        else:
            self.url_label_var.set("Page URL:")
            self.open_btn.configure(text="1) Open browser & capture stream(s)")
            self.help_var.set(
                "Single page: enter the URL of the page that holds the video(s), open "
                "the browser, log in and start the video - the stream(s) are detected "
                "automatically."
            )

    def _go(self) -> None:
        if self.mode_var.get() == "scan":
            self._start_scan()
        else:
            self._open_browser()

    # ------------------------------------------------------------- Helpers
    def _choose_folder(self) -> None:
        start = self.folder_var.get() or os.path.expanduser("~")
        folder = filedialog.askdirectory(title="Choose output folder", initialdir=start)
        if folder:
            self.folder_var.set(folder)

    def _log(self, text: str) -> None:
        self.log_text["state"] = "normal"
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text["state"] = "disabled"

    def _clear_log(self) -> None:
        self.log_text["state"] = "normal"
        self.log_text.delete("1.0", "end")
        self.log_text["state"] = "disabled"

    def _select_all(self, value: bool) -> None:
        for url in self.tree.get_children():
            self.checked[url] = value
            self.tree.set(url, "sel", "\u2611" if value else "\u2610")

    # --------------------------------------------------------- Table model
    def _displayed_items(self) -> list[dict]:
        base = self.auto_items_all if self.show_all_var.get() else self.auto_items
        return base + self.manual_items

    def _refresh_tree(self) -> None:
        """Repopulate the table. Checkbox state persists per URL; the name is what
        the user typed, otherwise (re)generated from the current title."""
        self._cancel_editor()
        items = self._displayed_items()
        self.by_url = {it["url"]: it for it in items}
        self.tree.delete(*self.tree.get_children())
        for i, it in enumerate(items, 1):
            url = it["url"]
            self.checked.setdefault(url, True)
            name = self.name_overrides.get(url) or title_to_filename(it.get("title", ""), i)
            self.tree.insert(
                "", "end", iid=url,
                values=("\u2611" if self.checked[url] else "\u2610",
                        it["role"], name, url),
            )

    def _on_tree_click(self, event) -> None:
        # Toggle the checkbox when the first column is clicked.
        if self.tree.identify("region", event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        url = self.tree.identify_row(event.y)
        if not url:
            return
        self.checked[url] = not self.checked.get(url, True)
        self.tree.set(url, "sel", "\u2611" if self.checked[url] else "\u2610")

    def _on_tree_double(self, event) -> None:
        # Edit the Name cell with an inline entry overlay.
        if self.tree.identify("region", event.x, event.y) != "cell":
            return
        col = self.tree.identify_column(event.x)
        if col != f"#{list(self.COLUMNS).index('name') + 1}":
            return
        url = self.tree.identify_row(event.y)
        if not url:
            return
        bbox = self.tree.bbox(url, col)
        if not bbox:
            return
        x, y, w, h = bbox
        self._cancel_editor()
        self._editor = ttk.Entry(self.tree)
        self._editor.insert(0, self.tree.set(url, "name"))
        self._editor.select_range(0, "end")
        self._editor.focus_set()
        self._editor.place(x=x, y=y, width=w, height=h)

        def commit(_e=None):
            if self._editor is None:
                return
            value = self._editor.get().strip()
            self._cancel_editor()
            if value:
                self.name_overrides[url] = value
                self.tree.set(url, "name", value)

        self._editor.bind("<Return>", commit)
        self._editor.bind("<FocusOut>", commit)
        self._editor.bind("<Escape>", lambda e: self._cancel_editor())

    def _cancel_editor(self) -> None:
        if self._editor is not None:
            try:
                self._editor.destroy()
            except Exception:  # noqa: BLE001
                pass
            self._editor = None

    def _add_manual(self) -> None:
        url = self.manual_var.get().strip()
        if not url:
            return
        if url in self.by_url or any(it["url"] == url for it in self.manual_items):
            messagebox.showinfo("Already present", "This link is already in the list.")
            return
        self.manual_items.append({"url": url, "headers": {}, "role": "manual", "title": ""})
        self.manual_var.set("")
        self._refresh_tree()

    def _reset_login(self) -> None:
        """Delete the saved login (storage_state), so the next browser session
        starts logged out."""
        state_file = os.path.join(browser_profile_dir(), "state.json")
        if self.browser_thread and self.browser_thread.is_alive():
            messagebox.showinfo(
                "Browser open",
                "Please close the browser window first, then reset the login "
                "(otherwise it would be saved again immediately).",
            )
            return
        if not os.path.exists(state_file):
            messagebox.showinfo("Reset login", "No saved login found - nothing to reset.")
            return
        if not messagebox.askyesno(
            "Reset login",
            "Delete the saved login? You will have to log in again next time.",
        ):
            return
        try:
            os.remove(state_file)
            self._log("[session] saved login deleted.\n")
            self.status_var.set("Saved login reset - you will log in again next time.")
        except OSError as exc:
            messagebox.showerror("Error", f"Could not delete the saved login:\n{exc}")

    # --------------------------------------------------------- Browser part
    def _open_browser(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("Error", "Please enter the website URL first.")
            return
        if not (url.startswith("http://") or url.startswith("https://")):
            url = "https://" + url
            self.url_var.set(url)

        if self.browser_thread and self.browser_thread.is_alive():
            messagebox.showinfo(
                "Browser running",
                "A browser window is already open. Log in there and start the video.",
            )
            return

        self.browser_stop.clear()
        self.open_btn["state"] = "disabled"
        self.status_var.set("Opening browser … please log in and start the video.")
        self._log("\n--- Browser opened. Log in and play the video. ---\n")
        self.browser_thread = threading.Thread(
            target=self._browser_worker, args=(url,), daemon=True
        )
        self.browser_thread.start()

    def _browser_worker(self, url: str) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("log", f"[Error] Playwright not available: {exc}\n"))
            self.ui_queue.put(("browser_done", None))
            return

        launch_env = subprocess_env_with_libs("MDL_CHROMIUM_LIBS")
        caught: dict[str, dict] = {}   # url -> {headers, frame, title, attempts}

        def snapshot():
            return [
                {"url": u, "headers": d["headers"], "title": d.get("title") or ""}
                for u, d in caught.items()
            ]

        state_file = os.path.join(browser_profile_dir(), "state.json")

        def save_state(context):
            # storage_state captures cookies (incl. session cookies) + localStorage,
            # so the login survives a full restart - which a browser profile alone
            # does not for session cookies.
            try:
                context.storage_state(path=state_file)
            except Exception:  # noqa: BLE001
                pass

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=False, env=launch_env)
                ctx_kwargs = {}
                if os.path.exists(state_file):
                    ctx_kwargs["storage_state"] = state_file
                    self.ui_queue.put(("log", "[session] restored saved login.\n"))
                else:
                    self.ui_queue.put(("log", "[session] no saved login yet - log in once.\n"))
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()

                def on_request(req):
                    try:
                        u = req.url
                        if is_capturable_media(u) and u not in caught:
                            try:
                                headers = req.all_headers()
                            except Exception:  # noqa: BLE001
                                headers = dict(req.headers)
                            caught[u] = {"headers": headers, "frame": req.frame,
                                         "title": None}
                            kind = "playlist" if is_playlist_url(u) else "media"
                            self.ui_queue.put(("log", f"[{kind}] {u}\n"))
                            self.ui_queue.put(("streams_raw", snapshot()))
                    except Exception:  # noqa: BLE001
                        pass

                page.on("request", on_request)

                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:  # noqa: BLE001
                    self.ui_queue.put(("log", f"[Note] goto: {exc}\n"))

                try:
                    ua = page.evaluate("()=>navigator.userAgent")
                except Exception:  # noqa: BLE001
                    ua = ""

                tick = 0
                while not self.browser_stop.is_set():
                    try:
                        page.wait_for_timeout(500)
                    except Exception:  # noqa: BLE001
                        break  # page/browser closed

                    # Pick up direct <video> files (e.g. H5P .mp4) that fire no
                    # .m3u8 request - cheap DOM scan every ~2 s.
                    if tick % 4 == 0:
                        self._collect_dom_media(page, context, ua, caught, snapshot)

                    changed = False
                    for u, d in list(caught.items()):
                        if d.get("title") or d.get("attempts", 0) >= 12:
                            continue
                        t = self._resolve_title(page, d.get("frame"))
                        if t:
                            d["title"] = t
                            changed = True
                            self.ui_queue.put(("log", f"[title] {t}\n"))
                        else:
                            d["attempts"] = d.get("attempts", 0) + 1
                            if d["attempts"] >= 12:
                                d["title"] = ""
                    if changed:
                        self.ui_queue.put(("streams_raw", snapshot()))

                    # Periodically persist the login so it survives even if the
                    # window is closed abruptly.
                    tick += 1
                    if tick % 6 == 0:
                        save_state(context)

                save_state(context)
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("log", f"[Error] Browser: {exc}\n"))
        finally:
            self.ui_queue.put(("browser_done", None))

    def _resolve_title(self, page, frame) -> str:
        """Best heading for a stream: first the heading above the top-level
        <iframe> that issued it (so multiple videos on one page get their own
        titles), else the Moodle page's own main heading."""
        # 1) heading above the issuing iframe
        try:
            if frame is not None:
                fr = frame
                main = page.main_frame
                while fr.parent_frame is not None and fr.parent_frame != main:
                    fr = fr.parent_frame
                if fr != main:
                    el = fr.frame_element()
                    t = clean_title(el.evaluate(JS_FIND_HEADING) or "")
                    if t:
                        return t
        except Exception:  # noqa: BLE001
            pass
        # 2) fall back to the page's own main heading (good for a single video)
        try:
            return clean_title(page.evaluate(JS_PAGE_HEADING) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _collect_dom_media(self, page, context, ua, caught, snapshot) -> list:
        """Scan every frame's DOM for direct <video>/<source> URLs. Catches
        progressive .mp4 videos (e.g. H5P interactive video) that never request
        an .m3u8. Returns the list of newly discovered URLs."""
        new = []
        for fr in page.frames:
            try:
                urls = fr.evaluate(JS_COLLECT_MEDIA) or []
            except Exception:  # noqa: BLE001
                urls = []
            for u in urls:
                if u in caught or not is_video_file_url(u):
                    continue
                headers = {"referer": page.url}
                if ua:
                    headers["user-agent"] = ua
                try:
                    cookies = context.cookies(u)
                    ck = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                    if ck:
                        headers["cookie"] = ck
                except Exception:  # noqa: BLE001
                    pass
                caught[u] = {"headers": headers, "frame": fr, "title": None}
                new.append(u)
                self.ui_queue.put(("log", f"[media] {u}\n"))
        if new:
            self.ui_queue.put(("streams_raw", snapshot()))
        return new

    # --------------------------------------------------------- Scan module
    # Activity module types that may carry a video.
    VIDEO_MODS = ("/mod/page/", "/mod/url/", "/mod/resource/", "/mod/hvp/",
                  "/mod/h5pactivity/", "/mod/lti/", "/mod/scorm/", "/mod/book/")

    def _start_scan(self) -> None:
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("Error", "Please enter the course/module URL first.")
            return
        if not (url.startswith("http://") or url.startswith("https://")):
            url = "https://" + url
            self.url_var.set(url)
        if self.browser_thread and self.browser_thread.is_alive():
            messagebox.showinfo(
                "Browser running", "A browser window is already open. Close it first."
            )
            return
        self.browser_stop.clear()
        self.open_btn["state"] = "disabled"
        self.status_var.set("Opening course … log in if needed, then scanning.")
        self._log("\n--- Scan started. Opening course page (log in if needed). ---\n")
        self.browser_thread = threading.Thread(
            target=self._scan_worker, args=(url,), daemon=True
        )
        self.browser_thread.start()

    def _nudge_play(self, page) -> None:
        """Best-effort: try to start every player so the HLS manifest loads."""
        js = (
            "()=>{document.querySelectorAll('video').forEach(v=>{try{v.muted=true;"
            "v.play().catch(()=>{});}catch(e){}});"
            "['.jw-icon-display','.jwplayer','.vjs-big-play-button',"
            "'.h5p-splash','.h5p-play','.h5p-interactive-video-play-button',"
            "'button[aria-label*=\"Play\" i]','button[aria-label*=\"Abspielen\" i]',"
            "'[title*=\"Play\" i]','[title*=\"Abspielen\" i]','.play-button']"
            ".forEach(s=>{document.querySelectorAll(s).forEach(b=>{try{b.click();}"
            "catch(e){}});});}"
        )
        for fr in page.frames:
            try:
                fr.evaluate(js)
            except Exception:  # noqa: BLE001
                pass

    # JS: unique data-section numbers of the tiles present on a course page.
    _JS_TILE_SECTIONS = (
        "()=>[...new Set([...document.querySelectorAll("
        "'a.tile-link[data-section], li.tile[data-section]')].map("
        "e=>e.getAttribute('data-section')))].filter(n=>n && n!=='0')"
    )
    # JS: click the tile for a given section number (uses the page's own handler
    # so the section content loads inline via AJAX instead of navigating away).
    _JS_CLICK_TILE = (
        "n=>{const el=document.querySelector('a.tile-link[data-section=\"'+n+'\"]')"
        "||document.querySelector('#tile-'+n+' a')"
        "||document.querySelector('#tile-'+n); if(el){el.click(); return true;}"
        " return false;}"
    )

    def _collect_course_activities(self, page) -> list:
        """Return [{url, name}] for every activity on the course page. Handles
        'tiles' courses by clicking each tile to load its section via AJAX, and
        ordinary courses by reading the links already rendered on the page."""
        activities: list = []
        seen = set()

        def harvest(selector):
            try:
                acts = page.eval_on_selector_all(
                    selector,
                    "els=>els.map(e=>({url:e.href,"
                    "name:(e.getAttribute('aria-label')||e.textContent||'').trim()}))",
                )
            except Exception:  # noqa: BLE001
                acts = []
            for a in acts:
                u = a["url"]
                if "view.php" not in u or u in seen:
                    continue
                if not any(m in u for m in self.VIDEO_MODS):
                    continue
                seen.add(u)
                name = clean_title((a["name"] or "").split("\n")[0])
                activities.append({"url": u, "name": name})

        # Activities already on the page (ordinary formats + the open/top tile).
        harvest("a[href*='/mod/']")

        # Tiles course: open each tile and read the section it loads.
        try:
            nums = page.evaluate(self._JS_TILE_SECTIONS) or []
        except Exception:  # noqa: BLE001
            nums = []
        if nums:
            self.ui_queue.put(("log", f"[scan] {len(nums)} tile(s) to open.\n"))
        course_url = page.url
        for n in nums:
            if self.browser_stop.is_set():
                break
            try:
                page.evaluate(self._JS_CLICK_TILE, n)
            except Exception:  # noqa: BLE001
                pass
            # A tile click should load inline; if it navigated away, go back.
            try:
                if "/mod/" in page.url or "section.php" in page.url:
                    page.goto(course_url, wait_until="domcontentloaded", timeout=60000)
            except Exception:  # noqa: BLE001
                pass
            # Wait (up to ~8 s) for the section's activities to appear.
            for _ in range(16):
                if self.browser_stop.is_set():
                    break
                try:
                    cnt = page.eval_on_selector_all(
                        f"#section-{n} a[href*='/mod/']", "els=>els.length"
                    )
                except Exception:  # noqa: BLE001
                    cnt = 0
                if cnt:
                    break
                page.wait_for_timeout(500)
            harvest(f"#section-{n} a[href*='/mod/']")
            # Some tiles configurations open the section in a modal popup.
            harvest(".modal.show .modal-body a[href*='/mod/'], "
                    ".modal.in .modal-body a[href*='/mod/']")
        return activities

    def _scan_worker(self, course_url: str) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("log", f"[Error] Playwright not available: {exc}\n"))
            self.ui_queue.put(("browser_done", None))
            return

        launch_env = subprocess_env_with_libs("MDL_CHROMIUM_LIBS")
        state_file = os.path.join(browser_profile_dir(), "state.json")

        def save_state(context):
            try:
                context.storage_state(path=state_file)
            except Exception:  # noqa: BLE001
                pass

        caught: dict[str, dict] = {}

        def snapshot():
            return [
                {"url": u, "headers": d["headers"], "title": d.get("title") or ""}
                for u, d in caught.items()
            ]

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=False, env=launch_env)
                ctx_kwargs = {}
                if os.path.exists(state_file):
                    ctx_kwargs["storage_state"] = state_file
                    self.ui_queue.put(("log", "[session] restored saved login.\n"))
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()

                def on_request(req):
                    try:
                        u = req.url
                        if is_capturable_media(u) and u not in caught:
                            try:
                                headers = req.all_headers()
                            except Exception:  # noqa: BLE001
                                headers = dict(req.headers)
                            caught[u] = {"headers": headers, "frame": req.frame,
                                         "title": None}
                    except Exception:  # noqa: BLE001
                        pass

                page.on("request", on_request)

                try:
                    page.goto(course_url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:  # noqa: BLE001
                    self.ui_queue.put(("log", f"[Note] goto: {exc}\n"))

                try:
                    ua = page.evaluate("()=>navigator.userAgent")
                except Exception:  # noqa: BLE001
                    ua = ""

                # Wait until we are on a course page (user may need to log in first).
                told = False
                waited = 0
                while not self.browser_stop.is_set():
                    u = page.url
                    if "course/view.php" in u or "course/section.php" in u:
                        break
                    if ("login" in u or "/auth/" in u or "idp" in u) and not told:
                        self.ui_queue.put(("log", "Please log in in the browser window …\n"))
                        told = True
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:  # noqa: BLE001
                        self.ui_queue.put(("browser_done", None))
                        return
                    waited += 1
                    if waited > 300:
                        break
                save_state(context)

                # 1+2) Collect candidate activity (video) links. In a "tiles"
                # course the sections load via AJAX when a tile is clicked
                # (visiting section.php just bounces back to the course page), so
                # we click each tile and read what it loads.
                activities = self._collect_course_activities(page)
                self.ui_queue.put(
                    ("log", f"[scan] {len(activities)} candidate video page(s).\n")
                )

                # 3) Visit each activity, start the player, capture streams + titles.
                for i, act in enumerate(activities, 1):
                    if self.browser_stop.is_set():
                        break
                    label = act["name"][:45] or act["url"]
                    self.ui_queue.put(("log", f"[scan {i}/{len(activities)}] {label}\n"))
                    before = set(caught)
                    try:
                        page.goto(act["url"], wait_until="domcontentloaded", timeout=60000)
                        page.wait_for_timeout(2000)
                        self._nudge_play(page)
                        page.wait_for_timeout(3500)
                        # Also read direct <video> .mp4 URLs straight from the DOM.
                        self._collect_dom_media(page, context, ua, caught, snapshot)
                    except Exception as exc:  # noqa: BLE001
                        self.ui_queue.put(("log", f"   (skipped: {exc})\n"))
                        continue
                    new = [u for u in caught if u not in before]
                    for u in new:
                        t = self._resolve_title(page, caught[u]["frame"]) or clean_title(act["name"])
                        caught[u]["title"] = t
                    if new:
                        self.ui_queue.put(("streams_raw", snapshot()))
                    save_state(context)

                self.ui_queue.put((
                    "log",
                    "[scan] finished. Play any missed video manually in the window, "
                    "or close it and download.\n",
                ))

                # 4) Keep the window open so the user can catch any missed videos.
                ktick = 0
                while not self.browser_stop.is_set():
                    try:
                        page.wait_for_timeout(500)
                    except Exception:  # noqa: BLE001
                        break
                    ktick += 1
                    if ktick % 4 == 0:
                        self._collect_dom_media(page, context, ua, caught, snapshot)
                    changed = False
                    for u, d in list(caught.items()):
                        if d.get("title") is not None or d.get("attempts", 0) >= 12:
                            continue
                        t = self._resolve_title(page, d.get("frame"))
                        if t:
                            d["title"] = t
                            changed = True
                        else:
                            d["attempts"] = d.get("attempts", 0) + 1
                            if d["attempts"] >= 12:
                                d["title"] = ""
                    if changed:
                        self.ui_queue.put(("streams_raw", snapshot()))
                save_state(context)
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self.ui_queue.put(("log", f"[Error] Scan: {exc}\n"))
        finally:
            self.ui_queue.put(("browser_done", None))

    # ------------------------------------------------------------- Download
    def _build_ffmpeg_cmd(self, ffmpeg, url, headers, out) -> list[str]:
        cmd = [ffmpeg, "-y"]
        ua = headers.get("user-agent")
        if ua:
            cmd += ["-user_agent", ua]
        hdr = ""
        if headers.get("referer"):
            hdr += f"Referer: {headers['referer']}\r\n"
        if headers.get("cookie"):
            hdr += f"Cookie: {headers['cookie']}\r\n"
        if hdr:
            cmd += ["-headers", hdr]
        cmd += ["-i", url, "-c", "copy"]
        # The h264_mp4toannexb bitstream filter is needed when remuxing an HLS
        # (MPEG-TS) stream into MP4. Applying it to a direct MP4 would corrupt
        # it, so only add it for actual .m3u8 playlists.
        if is_playlist_url(url):
            cmd += ["-bsf:v", "h264_mp4toannexb"]
        cmd += [out]
        return cmd

    def _start_download(self) -> None:
        self._cancel_editor()
        folder = self.folder_var.get().strip()
        if not folder:
            messagebox.showerror("Error", "Please choose an output folder.")
            return

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            messagebox.showerror(
                "ffmpeg missing",
                "ffmpeg was not found. The AppImage bundles ffmpeg; outside of it "
                "please install ffmpeg.",
            )
            return

        jobs = []
        for url in self.tree.get_children():
            if not self.checked.get(url, True):
                continue
            name = self.tree.set(url, "name").strip()
            if not name:
                messagebox.showerror("Error", f"Please enter a file name for:\n{url}")
                return
            headers = self.by_url.get(url, {}).get("headers", {})
            jobs.append((url, headers, name))

        if not jobs:
            messagebox.showerror(
                "Nothing selected",
                "Tick at least one stream to download, or add a link manually.",
            )
            return

        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Error", f"Folder error:\n{exc}")
            return

        full_jobs = [
            (url, headers, os.path.join(folder, name)) for url, headers, name in jobs
        ]
        self._clear_log()
        self._log(f"Downloading {len(full_jobs)} file(s) to: {folder}\n")
        self.cancel_event.clear()
        self._set_running(True)
        self.status_var.set(f"Downloading … (0/{len(full_jobs)})")
        threading.Thread(
            target=self._download_worker, args=(ffmpeg, full_jobs), daemon=True
        ).start()

    def _download_worker(self, ffmpeg, jobs) -> None:
        env = subprocess_env_with_libs("MDL_FFMPEG_LIBS")
        total = len(jobs)
        ok = 0
        for i, (url, headers, out) in enumerate(jobs, 1):
            if self.cancel_event.is_set():
                self.ui_queue.put(("log", "\n[Cancelled]\n"))
                break
            self.ui_queue.put(("progress", (i - 1, total)))
            self.ui_queue.put(("log", f"\n=== [{i}/{total}] -> {out} ===\n"))
            cmd = self._build_ffmpeg_cmd(ffmpeg, url, headers, out)
            shown = " ".join(
                shlex.quote("Cookie: <hidden>" if c.startswith("Cookie:") else c)
                for c in cmd
            )
            self.ui_queue.put(("log", f"{shown}\n"))
            rc = -1
            try:
                self.ff_proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, text=True, bufsize=1, env=env,
                )
                assert self.ff_proc.stdout is not None
                for line in self.ff_proc.stdout:
                    self.ui_queue.put(("log", line))
                self.ff_proc.wait()
                rc = self.ff_proc.returncode
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("log", f"\n[Error] {exc}\n"))
            if rc == 0:
                ok += 1
            else:
                self.ui_queue.put(("log", f"[failed, exit {rc}]\n"))
        self.ff_proc = None
        self.ui_queue.put(("all_done", (ok, total)))

    def _cancel_download(self) -> None:
        self.cancel_event.set()
        if self.ff_proc and self.ff_proc.poll() is None:
            try:
                self.ff_proc.terminate()
            except Exception:  # noqa: BLE001
                pass

    def _set_running(self, running: bool) -> None:
        self.download_btn["state"] = "disabled" if running else "normal"
        self.cancel_btn["state"] = "normal" if running else "disabled"
        if running:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)

    # ---------------------------------------------------------- UI pumping
    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "streams_raw":
                    self.auto_items, self.auto_items_all = group_streams(payload)
                    self._refresh_tree()
                    hidden = len(self.auto_items_all) - len(self.auto_items)
                    extra = f" ({hidden} variant(s) hidden)" if hidden else ""
                    self.status_var.set(
                        f"{len(self.auto_items)} video(s) detected{extra}. Close the "
                        "browser, then 'Download selected'."
                    )
                elif kind == "browser_done":
                    self.open_btn["state"] = "normal"
                elif kind == "progress":
                    done, total = payload
                    self.status_var.set(f"Downloading … ({done}/{total})")
                elif kind == "all_done":
                    ok, total = payload
                    self._set_running(False)
                    self.status_var.set(f"Done. {ok}/{total} file(s) downloaded.")
                    if ok == total:
                        messagebox.showinfo("Done", f"All {total} file(s) downloaded.")
                    else:
                        messagebox.showwarning(
                            "Finished with errors",
                            f"{ok} of {total} file(s) downloaded. See log.",
                        )
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui_queue)

    def _on_close(self) -> None:
        self.browser_stop.set()
        self.cancel_event.set()
        if self.ff_proc and self.ff_proc.poll() is None:
            try:
                self.ff_proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


def main() -> None:
    configure_bundled_runtime()
    root = tk.Tk()
    MoodleDownloaderGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()

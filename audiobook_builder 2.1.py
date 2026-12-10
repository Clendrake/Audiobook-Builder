#!/usr/bin/env python3
"""
Audiobook Builder
------------------
A GUI for turning a folder of separate chapter audio files (mp3 or opus) into a single chaptered
.m4b audiobook.

Requires ffmpeg and ffprobe on your system PATH, plus two Python packages:
    pip install tkinterdnd2 pillow
(tkinterdnd2 enables dragging files onto the app; pillow enables the cover
image preview thumbnail. Everything else is Python's standard library.)

Run with:  python audiobook_builder.py
"""

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAVE_DND = True
except ImportError:
    HAVE_DND = False

try:
    from PIL import Image, ImageTk
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

# Characters Windows will not allow in file/folder names
INVALID_CHARS = '\\/:*?"<>|'

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp")
AUDIO_EXTENSIONS = (".mp3", ".opus", ".ogg")

COVER_PREVIEW_SIZE = (150, 220)  # roughly a paperback aspect ratio


def sanitize_filename(name):
    for ch in INVALID_CHARS:
        name = name.replace(ch, "-")
    return name


def check_tool(name):
    return shutil.which(name) is not None


def parse_dnd_paths(data):
    """Parse the string tkinterdnd2 hands back on a drop into a clean list
    of file paths (it wraps paths containing spaces in {curly braces})."""
    paths = []
    token = ""
    in_brace = False
    for ch in data:
        if ch == "{":
            in_brace = True
            token = ""
        elif ch == "}":
            in_brace = False
            paths.append(token)
            token = ""
        elif ch == " " and not in_brace:
            if token:
                paths.append(token)
                token = ""
        else:
            token += ch
    if token:
        paths.append(token)
    return paths


try:
    import ctypes
    _user32 = ctypes.windll.user32  # only exists on Windows
except Exception:
    _user32 = None

VK_SHIFT = 0x10
VK_CONTROL = 0x11


def _os_key_is_down(vk):
    """Ask Windows directly whether a key is currently held, bypassing Tk's
    own internal modifier tracking (which can be stale for the first click
    after this window regains focus from another application)."""
    if _user32 is None:
        return False
    try:
        return bool(_user32.GetKeyState(vk) & 0x8000)
    except Exception:
        return False


def format_duration(seconds):
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def format_size(num_bytes):
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def parse_bitrate_value(bitrate_str):
    """'32k' -> 32000 (bits per second)."""
    s = bitrate_str.strip().lower()
    if s.endswith("k"):
        return int(float(s[:-1]) * 1000)
    return int(s)


# A known ffmpeg limitation (a 32-bit sample-count counter in its MOV/MP4 writer,
# matching the documented ffmpeg bug at exactly 2^31 samples) silently corrupts
# chapter data once a single file's audio runs past roughly 13.5 hours at a
# 44100 Hz sample rate -- Apple's Books/iTunes then refuses to read any chapters
# from the file at all, even though more lenient players still play it back fine.
# This threshold keeps a safety margin under that ~13h31m theoretical cutoff.
SAFE_MAX_PART_SECONDS = 13 * 3600


def best_balanced_split(durations, k):
    """Split a sequential list of durations into exactly k contiguous groups,
    minimizing the largest single group's total duration -- the most balanced
    possible split that never separates two durations that must stay in order.
    Returns a list of k (start_index, end_index) pairs (end exclusive)."""
    n = len(durations)
    prefix = [0] * (n + 1)
    for i, d in enumerate(durations):
        prefix[i + 1] = prefix[i] + d

    INF = float("inf")
    dp = [[INF] * (n + 1) for _ in range(k + 1)]
    choice = [[0] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = 0
    for j in range(1, k + 1):
        for i in range(1, n + 1):
            for p in range(j - 1, i):
                if dp[j - 1][p] == INF:
                    continue
                group_sum = prefix[i] - prefix[p]
                val = max(dp[j - 1][p], group_sum)
                if val < dp[j][i]:
                    dp[j][i] = val
                    choice[j][i] = p

    bounds = []
    i = n
    for j in range(k, 0, -1):
        p = choice[j][i]
        bounds.append((p, i))
        i = p
    bounds.reverse()
    return bounds


def plan_chapter_split(chapter_durations, safe_max=SAFE_MAX_PART_SECONDS):
    """Decide how to split a sequential list of chapter durations (seconds)
    into parts such that no chapter is ever split across parts, a chapter
    longer than safe_max becomes its own standalone part, and every other
    contiguous run of chapters is split (only if needed) into the fewest
    parts that keep each part's duration <= safe_max, as evenly balanced
    as possible. Returns a list of (start_index, end_index) pairs (end
    exclusive) covering every chapter in order -- a single pair means no
    split is needed at all."""
    n = len(chapter_durations)
    if n == 0:
        return [(0, 0)]

    total = sum(chapter_durations)
    if total <= safe_max and not any(d > safe_max for d in chapter_durations):
        return [(0, n)]

    parts = []
    i = 0
    while i < n:
        if chapter_durations[i] > safe_max:
            parts.append((i, i + 1))
            i += 1
            continue
        j = i
        while j < n and chapter_durations[j] <= safe_max:
            j += 1
        run = chapter_durations[i:j]
        run_total = sum(run)
        if run_total <= safe_max:
            parts.append((i, j))
        else:
            k = 2
            bounds = None
            while True:
                bounds = best_balanced_split(run, k)
                if max(sum(run[s:e]) for s, e in bounds) <= safe_max:
                    break
                k += 1
            for (s, e) in bounds:
                parts.append((i + s, i + e))
        i = j
    return parts


def part_output_path(base_path, part_num, total_parts):
    """Insert ' - Part N' before the extension of an output path."""
    root, ext = os.path.splitext(base_path)
    return f"{root} - Part {part_num}{ext or '.m4b'}"


def probe_m4b(path):
    """Read format/stream/chapter info from an existing m4b (or similar) file."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", "-show_chapters", path],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed:\n{result.stderr[-800:]}")
    data = json.loads(result.stdout)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    chapters = data.get("chapters", [])

    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)

    duration = float(fmt.get("duration", 0.0)) if fmt.get("duration") else 0.0
    channels = int(audio_stream.get("channels", 2)) if audio_stream else 2
    codec_name = audio_stream.get("codec_name", "?") if audio_stream else "?"

    bitrate = 0
    if audio_stream and audio_stream.get("bit_rate"):
        bitrate = int(audio_stream["bit_rate"])
    elif fmt.get("bit_rate"):
        bitrate = int(fmt["bit_rate"])
    elif duration > 0:
        bitrate = int(os.path.getsize(path) * 8 / duration)

    return {
        "duration": duration,
        "channels": channels,
        "codec_name": codec_name,
        "bitrate": bitrate,
        "has_cover": video_stream is not None,
        "tags": fmt.get("tags", {}) or {},
        "chapters": [
            {
                "title": c.get("tags", {}).get("title", ""),
                "start": float(c.get("start_time", 0.0)),
                "end": float(c.get("end_time", 0.0)),
            }
            for c in chapters
        ],
        "file_size": os.path.getsize(path),
    }


class Chapter:
    """One source audio file (mp3/opus/ogg) that will become one chapter."""
    def __init__(self, path):
        self.path = path
        self.title = os.path.splitext(os.path.basename(path))[0]
        self.trim_intro_seconds = 0.0
        self.trim_outro_seconds = 0.0

    def to_dict(self):
        return {
            "path": self.path,
            "title": self.title,
            "trim_intro_seconds": self.trim_intro_seconds,
            "trim_outro_seconds": self.trim_outro_seconds,
        }

    @staticmethod
    def from_dict(d):
        c = Chapter(d["path"])
        c.title = d.get("title", c.title)
        # Back-compat with old project files that only had "trim_seconds" (outro-only)
        c.trim_outro_seconds = float(d.get("trim_outro_seconds", d.get("trim_seconds", 0.0)))
        c.trim_intro_seconds = float(d.get("trim_intro_seconds", 0.0))
        return c


# Base window class: use TkinterDnD's Tk subclass if available so drag-and-drop
# works; otherwise fall back to plain Tk (app still runs, just without DnD).
_BaseTk = TkinterDnD.Tk if HAVE_DND else tk.Tk


class AudiobookBuilder(_BaseTk):
    def __init__(self):
        super().__init__()
        self.title("Audiobook Builder")
        self.geometry("1020x700")
        self.chapters = []
        self.cover_path = tk.StringVar()
        self.book_title = tk.StringVar()      # this file's own title
        self.book_series = tk.StringVar()      # overall series/collection ("Album")
        self.book_author = tk.StringVar()
        self.book_composer = tk.StringVar()
        self.book_year = tk.StringVar()
        self.book_genre = tk.StringVar()
        self.output_path = tk.StringVar()
        self.bitrate = tk.StringVar(value="32k")
        self.mono = tk.BooleanVar(value=True)
        self.log_queue = queue.Queue()

        self._cover_photo = None   # keep a reference so Tk doesn't garbage-collect it
        self._drag_index = None    # index currently being dragged within the listbox

        # -- Recompress tab state --
        self.recompress_source_path = tk.StringVar()
        self.recompress_bitrate = tk.StringVar(value="32k")
        self.recompress_mono = tk.BooleanVar(value=False)
        self.recompress_source_info = None  # dict from probe_m4b(), set once a valid file is loaded
        self.recompress_log_queue = queue.Queue()

        # Shared between both tabs: force a single output file even past the safe
        # duration threshold, accepting the risk of the chapter-corruption bug.
        # Off by default -- splitting is the recommended, safe behavior.
        self.never_split_long_books = tk.BooleanVar(value=False)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        chapters_tab = ttk.Frame(self.notebook)
        recompress_tab = ttk.Frame(self.notebook)
        self.notebook.add(chapters_tab, text="Build from Chapters")
        self.notebook.add(recompress_tab, text="Recompress Existing Book")

        self._build_chapters_tab(chapters_tab)
        self._build_recompress_tab(recompress_tab)

        self._check_dependencies()
        self.after(100, self._poll_log_queue)
        self.after(100, self._poll_recompress_log_queue)

    # ---------- UI construction: "Build from Chapters" tab ----------

    def _build_chapters_tab(self, parent):
        main = ttk.Frame(parent, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        # --- Left: file list ---
        left = ttk.Frame(main)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))

        header_text = "Chapters (in play order)"
        if not HAVE_DND:
            header_text += "  [drag-and-drop unavailable: install tkinterdnd2]"
        ttk.Label(left, text=header_text, font=("", 10, "bold")).pack(anchor="w")
        ttk.Label(
            left,
            text="Drag files here to add them. Drag rows to reorder. "
                 "Ctrl/Shift-click to select multiple.",
            foreground="#555555", wraplength=380, justify="left",
        ).pack(anchor="w", pady=(0, 4))

        self.listbox = tk.Listbox(left, height=20, exportselection=False, selectmode=tk.EXTENDED)
        self.listbox.pack(fill=tk.BOTH, expand=True, pady=(4, 4))
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        self.listbox.bind("<Button-1>", self._on_listbox_button_press)
        self.listbox.bind("<B1-Motion>", self._on_listbox_motion)
        self.listbox.bind("<ButtonRelease-1>", self._on_listbox_release)

        if HAVE_DND:
            self.listbox.drop_target_register(DND_FILES)
            self.listbox.dnd_bind("<<Drop>>", self._on_drop_files)

        btn_row = ttk.Frame(left)
        btn_row.pack(fill=tk.X)
        ttk.Button(btn_row, text="Add Files...", command=self._add_files).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="Remove", command=self._remove_selected).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_row, text="Move Up", command=lambda: self._move(-1)).pack(side=tk.LEFT)
        ttk.Button(btn_row, text="Move Down", command=lambda: self._move(1)).pack(side=tk.LEFT, padx=4)

        proj_row = ttk.Frame(left)
        proj_row.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(proj_row, text="Save Project...", command=self._save_project).pack(side=tk.LEFT)
        ttk.Button(proj_row, text="Load Project...", command=self._load_project).pack(side=tk.LEFT, padx=4)

        # --- Right: details + book settings ---
        right = ttk.Frame(main)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # -- Selected chapter / batch-edit panel --
        self.detail_frame = ttk.LabelFrame(right, text="Selected chapter", padding=8)
        self.detail_frame.pack(fill=tk.X, pady=(0, 8))

        self.detail_path_row_lbl = ttk.Label(self.detail_frame, text="Source file:")
        self.detail_path_row_lbl.grid(row=0, column=0, sticky="w")
        self.detail_path_lbl = ttk.Label(self.detail_frame, text="(none selected)", wraplength=350)
        self.detail_path_lbl.grid(row=0, column=1, sticky="w")

        self.detail_title_row_lbl = ttk.Label(self.detail_frame, text="Chapter title:")
        self.detail_title_row_lbl.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.detail_title = ttk.Entry(self.detail_frame, width=40)
        self.detail_title.grid(row=1, column=1, sticky="w", pady=(4, 0))

        ttk.Label(self.detail_frame, text="Trim intro (seconds):").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.detail_trim_intro = ttk.Entry(self.detail_frame, width=10)
        self.detail_trim_intro.grid(row=2, column=1, sticky="w", pady=(4, 0))

        ttk.Label(self.detail_frame, text="Trim outro (seconds):").grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.detail_trim_outro = ttk.Entry(self.detail_frame, width=10)
        self.detail_trim_outro.grid(row=3, column=1, sticky="w", pady=(4, 0))

        self.detail_hint_lbl = ttk.Label(self.detail_frame, text="", foreground="#555555", wraplength=350)
        self.detail_hint_lbl.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.detail_apply_btn = ttk.Button(self.detail_frame, text="Apply", command=self._apply_detail)
        self.detail_apply_btn.grid(row=5, column=1, sticky="w", pady=(6, 0))

        self._show_no_selection()

        # -- Book settings --
        book = ttk.LabelFrame(right, text="Book settings", padding=8)
        book.pack(fill=tk.X, pady=(0, 8))

        book_fields = ttk.Frame(book)
        book_fields.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        ttk.Label(book_fields, text="Series / collection title:").grid(row=0, column=0, sticky="w")
        ttk.Entry(book_fields, textvariable=self.book_series, width=34).grid(row=0, column=1, sticky="w")

        ttk.Label(book_fields, text="Title (this file):").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(book_fields, textvariable=self.book_title, width=34).grid(row=1, column=1, sticky="w", pady=(4, 0))

        ttk.Label(book_fields, text="Author:").grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(book_fields, textvariable=self.book_author, width=34).grid(row=2, column=1, sticky="w", pady=(4, 0))

        ttk.Label(book_fields, text="Composer:").grid(row=3, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(book_fields, textvariable=self.book_composer, width=34).grid(row=3, column=1, sticky="w", pady=(4, 0))

        ttk.Label(book_fields, text="Year:").grid(row=4, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(book_fields, textvariable=self.book_year, width=10).grid(row=4, column=1, sticky="w", pady=(4, 0))

        ttk.Label(book_fields, text="Genre:").grid(row=5, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(book_fields, textvariable=self.book_genre, width=34).grid(row=5, column=1, sticky="w", pady=(4, 0))

        ttk.Label(book_fields, text="Cover image:").grid(row=6, column=0, sticky="w", pady=(4, 0))
        cover_row = ttk.Frame(book_fields)
        cover_row.grid(row=6, column=1, sticky="w", pady=(4, 0))
        ttk.Entry(cover_row, textvariable=self.cover_path, width=24).pack(side=tk.LEFT)
        ttk.Button(cover_row, text="Browse...", command=self._browse_cover).pack(side=tk.LEFT, padx=4)
        self.cover_path.trace_add("write", lambda *_: self._update_cover_preview())

        ttk.Label(book_fields, text="Bitrate:").grid(row=7, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(book_fields, textvariable=self.bitrate, values=["24k", "32k", "48k", "64k", "96k", "128k"],
                     width=8, state="readonly").grid(row=7, column=1, sticky="w", pady=(4, 0))

        ttk.Checkbutton(book_fields, text="Mono (recommended for spoken word)", variable=self.mono).grid(
            row=8, column=1, sticky="w", pady=(4, 0))

        # -- Cover preview panel --
        cover_preview_frame = ttk.Frame(book)
        cover_preview_frame.pack(side=tk.LEFT, padx=(12, 0), anchor="n")
        ttk.Label(cover_preview_frame, text="Preview:").pack(anchor="w")
        self.cover_preview_lbl = tk.Label(
            cover_preview_frame, width=COVER_PREVIEW_SIZE[0], height=COVER_PREVIEW_SIZE[1],
            bg="#dddddd", text="No cover", relief="sunken",
        )
        self.cover_preview_lbl.pack()
        if not HAVE_PIL:
            ttk.Label(cover_preview_frame, text="(install pillow to preview)",
                      foreground="#555555").pack()
        if HAVE_DND:
            for widget in (self.cover_preview_lbl, cover_preview_frame):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop_cover)

        out = ttk.LabelFrame(right, text="Output", padding=8)
        out.pack(fill=tk.X, pady=(0, 8))
        out_row = ttk.Frame(out)
        out_row.pack(fill=tk.X)
        ttk.Entry(out_row, textvariable=self.output_path, width=40).pack(side=tk.LEFT)
        ttk.Button(out_row, text="Save As...", command=self._browse_output).pack(side=tk.LEFT, padx=4)

        self.build_btn = ttk.Button(right, text="Build Audiobook", command=self._start_build)
        self.build_btn.pack(fill=tk.X, pady=(4, 8))

        ttk.Label(right, text="Log:").pack(anchor="w")
        self.log_text = tk.Text(right, height=14, state="disabled", wrap="word")
        self.log_text.pack(fill=tk.BOTH, expand=True)

        ttk.Checkbutton(
            right, text="Never split long books (not recommended)",
            variable=self.never_split_long_books,
        ).pack(anchor="w", pady=(4, 0))

    def _check_dependencies(self):
        missing = [t for t in ("ffmpeg", "ffprobe") if not check_tool(t)]
        if missing:
            messagebox.showerror(
                "Missing dependency",
                f"Could not find {', '.join(missing)} on your PATH.\n\n"
                "This program needs ffmpeg and ffprobe installed and added to "
                "your system PATH before it can build audiobooks."
            )
        notes = []
        if not HAVE_DND:
            notes.append("- Drag-and-drop is unavailable (install with: pip install tkinterdnd2)")
        if not HAVE_PIL:
            notes.append("- Cover image preview is unavailable (install with: pip install pillow)")
        if notes:
            self._log("Note:\n" + "\n".join(notes) + "\n")

    # ---------- List management ----------

    def _refresh_listbox(self, keep_selection=None):
        # Rebuilding the listbox (delete + re-insert) resets its scroll position to the
        # top as a side effect; save/restore it so editing a chapter far down a long list
        # doesn't keep bouncing the view back to the start.
        scroll_pos = self.listbox.yview()[0]
        self.listbox.delete(0, tk.END)
        for i, ch in enumerate(self.chapters, start=1):
            trims = []
            if ch.trim_intro_seconds:
                trims.append(f"intro -{ch.trim_intro_seconds:g}s")
            if ch.trim_outro_seconds:
                trims.append(f"outro -{ch.trim_outro_seconds:g}s")
            trim_note = f" ({', '.join(trims)})" if trims else ""
            self.listbox.insert(tk.END, f"{i}. {ch.title}{trim_note}")
        if keep_selection:
            for i in keep_selection:
                if 0 <= i < len(self.chapters):
                    self.listbox.selection_set(i)
        self.listbox.yview_moveto(scroll_pos)

    def _add_paths(self, paths, insert_at=None):
        new_chapters = []
        for p in paths:
            if os.path.isdir(p):
                # Whole folder dropped: pull in its audio files, alphabetically
                for name in sorted(os.listdir(p)):
                    if name.lower().endswith(AUDIO_EXTENSIONS):
                        new_chapters.append(Chapter(os.path.join(p, name)))
            elif p.lower().endswith(AUDIO_EXTENSIONS):
                new_chapters.append(Chapter(p))
        if not new_chapters:
            return
        if insert_at is None or insert_at > len(self.chapters):
            insert_at = len(self.chapters)
        self.chapters[insert_at:insert_at] = new_chapters
        self._refresh_listbox()

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select chapter audio files",
            filetypes=[("Audio files", "*.mp3 *.opus *.ogg"), ("All files", "*.*")]
        )
        self._add_paths(paths)

    def _on_drop_files(self, event):
        paths = parse_dnd_paths(event.data)
        drop_index = self.listbox.nearest(event.y) if self.chapters else 0
        # Drop below the row that was dropped on, not on top of it
        if self.chapters:
            drop_index += 1
        self._add_paths(paths, insert_at=drop_index)

    def _remove_selected(self):
        sel = self.listbox.curselection()
        for i in reversed(sel):
            del self.chapters[i]
        self._refresh_listbox()
        self._on_select()

    def _move(self, direction):
        sel = self.listbox.curselection()
        if not sel:
            return
        i = sel[0]
        j = i + direction
        if 0 <= j < len(self.chapters):
            self.chapters[i], self.chapters[j] = self.chapters[j], self.chapters[i]
            self._refresh_listbox()
            self.listbox.selection_set(j)
            self._on_select()

    # -- Drag-to-reorder within the listbox (plain click-drag; Ctrl/Shift
    #    clicks are left alone so the built-in multi-select still works) --

    @staticmethod
    def _is_modified_click(event):
        # Bit 0x0001 = Shift, 0x0004 = Control on both Windows and X11.
        # Also check the live OS key state: Tk's own event.state can be
        # wrong on the very first click after this window regains focus
        # from another application (see _os_key_is_down above).
        if bool(event.state & 0x0001) or bool(event.state & 0x0004):
            return True
        return _os_key_is_down(VK_SHIFT) or _os_key_is_down(VK_CONTROL)

    def _on_listbox_button_press(self, event):
        if self._is_modified_click(event):
            self._drag_index = None
            return  # let Tk's default Shift/Ctrl multi-select behavior run
        index = self.listbox.nearest(event.y)
        if index < 0 or index >= len(self.chapters):
            self._drag_index = None
            return
        # Replicate Tk's own plain-click selection behavior exactly, via its
        # real Tcl procedure, rather than hand-rolling it: a plain selection_set
        # only updates the visible selection, not the internal anchor / "last
        # clicked" state Tk uses for Shift-click range extension, which is what
        # caused Shift-click ranges to only work in one direction.
        self.listbox.tk.call("tk::ListboxBeginSelect", str(self.listbox), index)
        self._drag_index = index
        self._on_select()
        return "break"

    def _on_listbox_motion(self, event):
        if self._drag_index is None:
            return
        new_index = self.listbox.nearest(event.y)
        if new_index != self._drag_index and 0 <= new_index < len(self.chapters):
            self.chapters.insert(new_index, self.chapters.pop(self._drag_index))
            self._drag_index = new_index
            self._refresh_listbox()
            self.listbox.selection_set(new_index)
            self.listbox.activate(new_index)
        return "break"

    def _on_listbox_release(self, event):
        if self._drag_index is not None:
            self._on_select()
        self._drag_index = None

    # -- Detail / batch-edit panel --

    def _show_no_selection(self):
        self.detail_frame.config(text="Selected chapter")
        self.detail_path_row_lbl.grid()
        self.detail_path_lbl.grid()
        self.detail_path_lbl.config(text="(none selected)")
        self.detail_title_row_lbl.grid()
        self.detail_title.grid()
        self.detail_title.delete(0, tk.END)
        self.detail_title.config(state="disabled")
        self.detail_trim_intro.delete(0, tk.END)
        self.detail_trim_outro.delete(0, tk.END)
        self.detail_trim_intro.config(state="disabled")
        self.detail_trim_outro.config(state="disabled")
        self.detail_hint_lbl.config(text="")
        self.detail_apply_btn.config(text="Apply", state="disabled")

    def _show_single_detail(self, index):
        ch = self.chapters[index]
        self.detail_frame.config(text="Selected chapter")
        self.detail_path_row_lbl.grid()
        self.detail_path_lbl.grid()
        self.detail_path_lbl.config(text=ch.path)
        self.detail_title_row_lbl.grid()
        self.detail_title.grid()
        self.detail_title.config(state="normal")
        self.detail_title.delete(0, tk.END)
        self.detail_title.insert(0, ch.title)
        self.detail_trim_intro.config(state="normal")
        self.detail_trim_intro.delete(0, tk.END)
        self.detail_trim_intro.insert(0, str(ch.trim_intro_seconds))
        self.detail_trim_outro.config(state="normal")
        self.detail_trim_outro.delete(0, tk.END)
        self.detail_trim_outro.insert(0, str(ch.trim_outro_seconds))
        self.detail_hint_lbl.config(text="")
        self.detail_apply_btn.config(text="Apply", state="normal")

    def _show_multi_detail(self, indices):
        n = len(indices)
        self.detail_frame.config(text=f"{n} chapters selected")
        # Hide the single-file-only rows; batch editing is trims only.
        self.detail_path_row_lbl.grid_remove()
        self.detail_path_lbl.grid_remove()
        self.detail_title_row_lbl.grid_remove()
        self.detail_title.grid_remove()
        self.detail_trim_intro.config(state="normal")
        self.detail_trim_outro.config(state="normal")
        self.detail_trim_intro.delete(0, tk.END)
        self.detail_trim_outro.delete(0, tk.END)
        self.detail_hint_lbl.config(
            text="Leave a field blank to leave that setting unchanged for these chapters. "
                 "Fill one in to apply it to all selected."
        )
        self.detail_apply_btn.config(text=f"Apply to {n} selected", state="normal")

    def _on_select(self, event=None):
        sel = self.listbox.curselection()
        if len(sel) == 0:
            self._show_no_selection()
        elif len(sel) == 1:
            self._show_single_detail(sel[0])
        else:
            self._show_multi_detail(sel)

    def _apply_detail(self):
        sel = self.listbox.curselection()
        if not sel:
            return

        def parse_trim(entry):
            raw = entry.get().strip()
            if raw == "":
                return None  # meaning: leave unchanged
            try:
                return max(0.0, float(raw))
            except ValueError:
                return "invalid"

        intro_val = parse_trim(self.detail_trim_intro)
        outro_val = parse_trim(self.detail_trim_outro)
        if intro_val == "invalid" or outro_val == "invalid":
            messagebox.showerror("Invalid value", "Trim seconds must be numbers.")
            return

        if len(sel) == 1:
            ch = self.chapters[sel[0]]
            ch.title = self.detail_title.get().strip() or ch.title
            if intro_val is not None:
                ch.trim_intro_seconds = intro_val
            if outro_val is not None:
                ch.trim_outro_seconds = outro_val
        else:
            for i in sel:
                ch = self.chapters[i]
                if intro_val is not None:
                    ch.trim_intro_seconds = intro_val
                if outro_val is not None:
                    ch.trim_outro_seconds = outro_val

        self._refresh_listbox(keep_selection=sel)

    # -- Cover image --

    def _browse_cover(self):
        p = filedialog.askopenfilename(
            title="Select cover image",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.bmp *.gif *.webp"), ("All files", "*.*")]
        )
        if p:
            self.cover_path.set(p)

    def _on_drop_cover(self, event):
        paths = parse_dnd_paths(event.data)
        for p in paths:
            if p.lower().endswith(IMAGE_EXTENSIONS):
                self.cover_path.set(p)
                return

    def _update_cover_preview(self):
        path = self.cover_path.get().strip()
        if not path or not os.path.isfile(path):
            self._cover_photo = None
            self.cover_preview_lbl.config(image="", text="No cover", bg="#dddddd")
            return
        if not HAVE_PIL:
            self.cover_preview_lbl.config(image="", text="(preview needs\npillow)", bg="#dddddd")
            return
        try:
            img = Image.open(path)
            img.thumbnail(COVER_PREVIEW_SIZE)
            self._cover_photo = ImageTk.PhotoImage(img)
            self.cover_preview_lbl.config(image=self._cover_photo, text="", bg="black")
        except Exception:
            self._cover_photo = None
            self.cover_preview_lbl.config(image="", text="Can't preview\nthis file", bg="#dddddd")

    def _browse_output(self):
        p = filedialog.asksaveasfilename(
            title="Save audiobook as",
            defaultextension=".m4b",
            filetypes=[("M4B audiobook", "*.m4b")]
        )
        if p:
            self.output_path.set(p)

    # ---------- Project save/load ----------

    def _save_project(self):
        p = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("Project files", "*.json")])
        if not p:
            return
        data = {
            "chapters": [c.to_dict() for c in self.chapters],
            "book_title": self.book_title.get(),
            "book_series": self.book_series.get(),
            "book_author": self.book_author.get(),
            "book_composer": self.book_composer.get(),
            "book_year": self.book_year.get(),
            "book_genre": self.book_genre.get(),
            "cover_path": self.cover_path.get(),
            "output_path": self.output_path.get(),
            "bitrate": self.bitrate.get(),
            "mono": self.mono.get(),
        }
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        messagebox.showinfo("Saved", f"Project saved to {p}")

    def _load_project(self):
        p = filedialog.askopenfilename(filetypes=[("Project files", "*.json")])
        if not p:
            return
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.chapters = [Chapter.from_dict(d) for d in data.get("chapters", [])]
        self.book_title.set(data.get("book_title", ""))
        self.book_series.set(data.get("book_series", ""))
        self.book_author.set(data.get("book_author", ""))
        self.book_composer.set(data.get("book_composer", ""))
        self.book_year.set(data.get("book_year", ""))
        self.book_genre.set(data.get("book_genre", ""))
        self.cover_path.set(data.get("cover_path", ""))
        self.output_path.set(data.get("output_path", ""))
        self.bitrate.set(data.get("bitrate", "32k"))
        self.mono.set(data.get("mono", True))
        self._refresh_listbox()
        self._on_select()
        self._update_cover_preview()

    # ---------- Logging ----------

    def _log(self, msg):
        self.log_queue.put(msg)

    def _poll_log_queue(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_text.config(state="normal")
                self.log_text.insert(tk.END, msg + "\n")
                self.log_text.see(tk.END)
                self.log_text.config(state="disabled")
        except queue.Empty:
            pass
        self.after(100, self._poll_log_queue)

    # ---------- Build pipeline ----------

    def _start_build(self):
        if not self.chapters:
            messagebox.showerror("No chapters", "Add at least one audio file first.")
            return
        if not self.output_path.get():
            messagebox.showerror("No output file", "Choose where to save the finished audiobook first.")
            return
        if not all(check_tool(t) for t in ("ffmpeg", "ffprobe")):
            messagebox.showerror("Missing dependency", "ffmpeg/ffprobe not found on PATH.")
            return

        if self.never_split_long_books.get():
            plan = [(0, len(self.chapters))]
        else:
            self.build_btn.config(state="disabled", text="Checking chapter lengths...")
            self.update_idletasks()
            try:
                estimated_durations = [self._estimate_chapter_duration(ch) for ch in self.chapters]
            except Exception as e:
                self.build_btn.config(state="normal", text="Build Audiobook")
                messagebox.showerror("Couldn't read source files", str(e))
                return
            plan = plan_chapter_split(estimated_durations)
            if len(plan) > 1 and not self._confirm_split_plan(plan, estimated_durations):
                self.build_btn.config(state="normal", text="Build Audiobook")
                return

        self.build_btn.config(state="disabled", text="Building...")
        thread = threading.Thread(target=self._run_build, args=(plan,), daemon=True)
        thread.start()

    def _estimate_chapter_duration(self, ch):
        """A quick pre-build estimate (source duration minus trims) used only to plan
        where a long book should split. The authoritative duration used for actual
        chapter placement is always measured fresh from the real trimmed output later."""
        total = self._ffprobe_duration(ch.path)
        return max(0.1, total - ch.trim_intro_seconds - ch.trim_outro_seconds)

    def _confirm_split_plan(self, plan, durations):
        total_parts = len(plan)
        lines = [
            f"This book is about {format_duration(sum(durations))} long \u2014 over the "
            f"~13.5-hour single-file limit some players (like iTunes) run into with very "
            f"long chapters.\n",
            f"It will be split into {total_parts} parts:",
        ]
        for idx, (s, e) in enumerate(plan, start=1):
            part_len = sum(durations[s:e])
            if e - s == 1:
                chapter_desc = f"Chapter {s + 1}"
                extra = "  (this chapter alone is longer than the safe limit)" if part_len > SAFE_MAX_PART_SECONDS else ""
            else:
                chapter_desc = f"Chapters {s + 1}-{e}"
                extra = ""
            lines.append(f"  Part {idx}: {chapter_desc} (~{format_duration(part_len)}){extra}")
        lines.append("\nContinue with this split?")
        return messagebox.askyesno("Long book \u2014 split into parts?", "\n".join(lines))

    def _ffprobe_duration(self, path):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True
        )
        return float(result.stdout.strip())

    def _run_build(self, plan):
        out_path = self.output_path.get()
        out_dir = os.path.dirname(out_path)
        out_name = sanitize_filename(os.path.basename(out_path))
        out_path = os.path.join(out_dir, out_name)
        self.output_path.set(out_path)

        total_parts = len(plan)
        built_paths = []
        try:
            for part_num, (s, e) in enumerate(plan, start=1):
                part_path = out_path if total_parts == 1 else part_output_path(out_path, part_num, total_parts)
                if total_parts > 1:
                    self._log(f"\n=== Part {part_num} of {total_parts}: chapters {s + 1}-{e} ===")
                self._build_one_book_part(self.chapters[s:e], part_path,
                                           part_num if total_parts > 1 else None,
                                           total_parts if total_parts > 1 else None)
                built_paths.append(part_path)
            if total_parts == 1:
                self._log("\nDone! Audiobook saved to:\n" + built_paths[0])
            else:
                self._log("\nDone! Saved " + str(total_parts) + " files:\n" + "\n".join(built_paths))
            self.log_queue.put("__BUILD_SUCCESS__")
        except Exception as e:
            self._log(f"\nERROR: {e}")
            self.log_queue.put("__BUILD_FAILED__")
        finally:
            self.after(0, lambda: self.build_btn.config(state="normal", text="Build Audiobook"))

    def _build_one_book_part(self, chapters, out_path, part_num, total_parts):
        """Build one .m4b from a (possibly partial) list of chapters. part_num/total_parts
        are None for a normal, unsplit book; otherwise the title gets ' Part N' appended
        and a track-number tag is set, so multi-part books group correctly in iTunes."""
        channels = "1" if self.mono.get() else "2"
        bitrate = self.bitrate.get()

        with tempfile.TemporaryDirectory(prefix="audiobook_build_") as tmp:
            wav_paths = []
            durations = []

            # Step 1: trim intro/outro (if needed) and convert each source to a clean WAV.
            # Trimming happens pre-encode; the WAV's *actual* resulting duration is
            # measured fresh afterward (never trusted from a calculation) so chapter
            # placement stays accurate even if the source's own duration header lied.
            for i, ch in enumerate(chapters, start=1):
                self._log(f"[{i}/{len(chapters)}] Processing: {os.path.basename(ch.path)}")
                wav_path = os.path.join(tmp, f"chapter_{i:03d}.wav")

                cmd = ["ffmpeg", "-y"]
                if ch.trim_intro_seconds > 0:
                    cmd += ["-ss", str(ch.trim_intro_seconds)]
                cmd += ["-i", ch.path]

                if ch.trim_intro_seconds > 0 or ch.trim_outro_seconds > 0:
                    total = self._ffprobe_duration(ch.path)
                    remaining = total - ch.trim_intro_seconds - ch.trim_outro_seconds
                    cmd += ["-t", str(max(0.1, remaining))]

                cmd += ["-map_metadata", "-1", "-ar", "44100", "-ac", channels,
                        "-c:a", "pcm_s16le", wav_path]

                result = subprocess.run(cmd, capture_output=True, text=True)
                if result.returncode != 0:
                    raise RuntimeError(f"ffmpeg failed on {ch.path}:\n{result.stderr[-1000:]}")

                wav_paths.append(wav_path)
                durations.append(self._ffprobe_duration(wav_path))

            # Step 2: build the concat list file
            self._log("Building chapter list...")
            concat_list_path = os.path.join(tmp, "concat_list.txt")
            with open(concat_list_path, "w", encoding="utf-8") as f:
                for wp in wav_paths:
                    escaped = wp.replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")

            # Step 3: build the FFMETADATA chapters file
            chapters_meta_path = os.path.join(tmp, "chapters.txt")
            with open(chapters_meta_path, "w", encoding="utf-8") as f:
                f.write(";FFMETADATA1\n")
                cursor_ms = 0
                for ch, dur in zip(chapters, durations):
                    dur_ms = int(round(dur * 1000))
                    f.write("[CHAPTER]\nTIMEBASE=1/1000\n")
                    f.write(f"START={cursor_ms}\nEND={cursor_ms + dur_ms}\n")
                    title_escaped = ch.title.replace("=", "\\=").replace(";", "\\;")
                    f.write(f"title={title_escaped}\n\n")
                    cursor_ms += dur_ms

            # Step 4: final merge into m4b
            self._log("Encoding final .m4b (this can take a while)...")
            cmd = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list_path,
                   "-i", chapters_meta_path]

            cover = self.cover_path.get().strip()
            has_cover = bool(cover) and os.path.isfile(cover)
            if has_cover:
                cmd += ["-i", cover]

            cmd += ["-map_metadata", "1", "-map", "0:a"]
            if has_cover:
                cmd += ["-map", "2:v", "-disposition:v", "attached_pic", "-c:v", "copy"]

            cmd += ["-c:a", "aac", "-b:a", bitrate, "-ac", channels, "-ar", "44100"]

            title = self.book_title.get().strip()
            if total_parts:
                title = f"{title} Part {part_num}" if title else f"Part {part_num}"
            if title:
                cmd += ["-metadata", f"title={title}"]
            # The series/collection title stays identical across every part -- that's
            # what groups split books into one entry in iTunes rather than several.
            if self.book_series.get().strip():
                cmd += ["-metadata", f"album={self.book_series.get().strip()}"]
            if self.book_author.get().strip():
                cmd += ["-metadata", f"artist={self.book_author.get().strip()}"]
            if self.book_composer.get().strip():
                cmd += ["-metadata", f"composer={self.book_composer.get().strip()}"]
            if self.book_year.get().strip():
                cmd += ["-metadata", f"date={self.book_year.get().strip()}"]
            if self.book_genre.get().strip():
                cmd += ["-metadata", f"genre={self.book_genre.get().strip()}"]
            if total_parts:
                cmd += ["-metadata", f"track={part_num}/{total_parts}"]

            cmd += ["-movflags", "+faststart", out_path]

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"Final merge failed:\n{result.stderr[-1500:]}")

    # ---------- UI construction: "Recompress Existing Book" tab ----------

    def _build_recompress_tab(self, parent):
        frame = ttk.Frame(parent, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)

        # -- Source file --
        source_box = ttk.LabelFrame(frame, text="Source audiobook", padding=8)
        source_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(
            source_box,
            text="Drag an existing .m4b here, or Browse.",
            foreground="#555555",
        ).pack(anchor="w")
        source_row = ttk.Frame(source_box)
        source_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Entry(source_row, textvariable=self.recompress_source_path, width=70).pack(
            side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(source_row, text="Browse...", command=self._browse_recompress_source).pack(
            side=tk.LEFT, padx=4)
        self.recompress_source_path.trace_add("write", lambda *_: self._refresh_recompress_info())

        if HAVE_DND:
            for widget in (source_box, source_row):
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop_recompress_source)

        # -- Source info (read-only) --
        info_box = ttk.LabelFrame(frame, text="Source Info", padding=8)
        info_box.pack(fill=tk.X, pady=(0, 8))
        self.recompress_info_format_lbl = ttk.Label(info_box, text="(no file selected)")
        self.recompress_info_format_lbl.grid(row=0, column=0, sticky="w")
        self.recompress_info_duration_lbl = ttk.Label(info_box, text="")
        self.recompress_info_duration_lbl.grid(row=1, column=0, sticky="w")
        self.recompress_info_chapters_lbl = ttk.Label(info_box, text="")
        self.recompress_info_chapters_lbl.grid(row=2, column=0, sticky="w")
        self.recompress_info_size_lbl = ttk.Label(info_box, text="")
        self.recompress_info_size_lbl.grid(row=3, column=0, sticky="w")

        # -- Recompress settings --
        settings_box = ttk.LabelFrame(frame, text="Recompress settings", padding=8)
        settings_box.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(settings_box, text="Target bitrate:").grid(row=0, column=0, sticky="w")
        self.recompress_bitrate_combo = ttk.Combobox(
            settings_box, textvariable=self.recompress_bitrate,
            values=["24k", "32k", "48k", "64k", "96k", "128k"], width=8, state="readonly")
        self.recompress_bitrate_combo.grid(row=0, column=1, sticky="w")
        self.recompress_bitrate_combo.bind("<<ComboboxSelected>>", lambda e: self._update_bitrate_warning())

        self.recompress_bitrate_warning_lbl = ttk.Label(settings_box, text="", foreground="#b03030")
        self.recompress_bitrate_warning_lbl.grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))

        self.recompress_mono_check = ttk.Checkbutton(
            settings_box, text="Convert to mono (source is stereo)", variable=self.recompress_mono)
        self.recompress_mono_check.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.recompress_mono_check.grid_remove()  # only shown once we know the source is stereo

        self.recompress_btn = ttk.Button(
            frame, text="Recompress Audiobook...", command=self._start_recompress, state="disabled")
        self.recompress_btn.pack(fill=tk.X, pady=(4, 8))

        ttk.Label(frame, text="Log:").pack(anchor="w")
        self.recompress_log_text = tk.Text(frame, height=14, state="disabled", wrap="word")
        self.recompress_log_text.pack(fill=tk.BOTH, expand=True)

        ttk.Checkbutton(
            frame, text="Never split long books (not recommended)",
            variable=self.never_split_long_books,
        ).pack(anchor="w", pady=(4, 0))

    # -- Source selection --

    def _browse_recompress_source(self):
        p = filedialog.askopenfilename(
            title="Select an existing audiobook",
            filetypes=[("M4B/M4A audiobook", "*.m4b *.m4a"), ("All files", "*.*")],
        )
        if p:
            self.recompress_source_path.set(p)

    def _on_drop_recompress_source(self, event):
        paths = parse_dnd_paths(event.data)
        for p in paths:
            if p.lower().endswith((".m4b", ".m4a")):
                self.recompress_source_path.set(p)
                return

    def _refresh_recompress_info(self):
        path = self.recompress_source_path.get().strip()
        if not path or not os.path.isfile(path):
            self.recompress_source_info = None
            self.recompress_info_format_lbl.config(text="(no file selected)")
            self.recompress_info_duration_lbl.config(text="")
            self.recompress_info_chapters_lbl.config(text="")
            self.recompress_info_size_lbl.config(text="")
            self.recompress_mono_check.grid_remove()
            self.recompress_mono.set(False)
            self.recompress_bitrate_warning_lbl.config(text="")
            self.recompress_btn.config(state="disabled")
            return

        try:
            info = probe_m4b(path)
        except Exception as e:
            self.recompress_source_info = None
            self.recompress_info_format_lbl.config(text="Could not read this file.")
            self.recompress_info_duration_lbl.config(text="")
            self.recompress_info_chapters_lbl.config(text="")
            self.recompress_info_size_lbl.config(text="")
            self.recompress_mono_check.grid_remove()
            self.recompress_btn.config(state="disabled")
            self._log_recompress(f"Could not read source file: {e}")
            return

        self.recompress_source_info = info
        channel_desc = "Mono" if info["channels"] == 1 else (
            "Stereo" if info["channels"] == 2 else f"{info['channels']} channels")
        bitrate_desc = f"{info['bitrate'] // 1000} kbps" if info["bitrate"] else "unknown bitrate"
        self.recompress_info_format_lbl.config(
            text=f"Format: {info['codec_name'].upper()}, {bitrate_desc}, {channel_desc}")
        self.recompress_info_duration_lbl.config(text=f"Duration: {format_duration(info['duration'])}")
        n = len(info["chapters"])
        if n:
            self.recompress_info_chapters_lbl.config(text=f"Chapters: {n} found (titles preserved)")
        else:
            self.recompress_info_chapters_lbl.config(text="Chapters: none in this file")
        self.recompress_info_size_lbl.config(text=f"File size: {format_size(info['file_size'])}")

        if info["channels"] == 2:
            self.recompress_mono_check.grid()
        else:
            self.recompress_mono_check.grid_remove()
            self.recompress_mono.set(False)

        self.recompress_btn.config(state="normal")
        self._update_bitrate_warning()

    def _update_bitrate_warning(self):
        if not self.recompress_source_info or not self.recompress_source_info["bitrate"]:
            self.recompress_bitrate_warning_lbl.config(text="")
            return
        target = parse_bitrate_value(self.recompress_bitrate.get())
        source = self.recompress_source_info["bitrate"]
        if target >= source:
            self.recompress_bitrate_warning_lbl.config(
                text=f"\u26a0 {self.recompress_bitrate.get()} is not lower than the source "
                     f"(~{source // 1000}k) \u2014 this won't shrink the file."
            )
        else:
            self.recompress_bitrate_warning_lbl.config(text="")

    # -- Logging (separate from the Build tab's log) --

    def _log_recompress(self, msg):
        self.recompress_log_queue.put(msg)

    def _poll_recompress_log_queue(self):
        try:
            while True:
                msg = self.recompress_log_queue.get_nowait()
                self.recompress_log_text.config(state="normal")
                self.recompress_log_text.insert(tk.END, msg + "\n")
                self.recompress_log_text.see(tk.END)
                self.recompress_log_text.config(state="disabled")
        except queue.Empty:
            pass
        self.after(100, self._poll_recompress_log_queue)

    # -- Build pipeline --

    def _start_recompress(self):
        if not self.recompress_source_info:
            messagebox.showerror("No source file", "Choose an existing audiobook file first.")
            return
        if not all(check_tool(t) for t in ("ffmpeg", "ffprobe")):
            messagebox.showerror("Missing dependency", "ffmpeg/ffprobe not found on PATH.")
            return

        info = self.recompress_source_info
        chapter_durations = [c["end"] - c["start"] for c in info["chapters"]]

        # No chapters at all means there's nothing to protect by splitting -- always a
        # single file. Otherwise, plan a split unless the user has opted out entirely.
        if not chapter_durations or self.never_split_long_books.get():
            plan = [(0, len(chapter_durations))] if chapter_durations else [(0, 0)]
        else:
            plan = plan_chapter_split(chapter_durations)
            if len(plan) > 1 and not self._confirm_split_plan(plan, chapter_durations):
                return

        source_path = self.recompress_source_path.get()
        base, ext = os.path.splitext(os.path.basename(source_path))
        default_name = sanitize_filename(f"{base} ({self.recompress_bitrate.get()}){ext or '.m4b'}")
        output_path = filedialog.asksaveasfilename(
            title="Save recompressed audiobook as",
            initialdir=os.path.dirname(source_path),
            initialfile=default_name,
            defaultextension=".m4b",
            filetypes=[("M4B audiobook", "*.m4b")],
        )
        if not output_path:
            return

        if os.path.abspath(output_path) == os.path.abspath(source_path):
            messagebox.showerror(
                "Same file",
                "The output file can't be the same as the source file, since ffmpeg needs to "
                "read the source while it writes the new one. Please choose a different name "
                "or location.",
            )
            return

        self.recompress_btn.config(state="disabled", text="Recompressing...")
        thread = threading.Thread(target=self._run_recompress, args=(output_path, plan), daemon=True)
        thread.start()

    def _run_recompress(self, output_path, plan):
        total_parts = len(plan)
        built_paths = []
        try:
            if total_parts <= 1:
                self._recompress_audiobook(output_path)
                built_paths.append(output_path)
            else:
                info = self.recompress_source_info
                source_path = self.recompress_source_path.get()
                extracted_cover = None
                tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="recompress_split_")
                tmp = tmp_dir_ctx.__enter__()
                try:
                    if info["has_cover"]:
                        extracted_cover = os.path.join(tmp, "cover.png")
                        cmd = ["ffmpeg", "-y", "-i", source_path, "-map", "0:v",
                               "-frames:v", "1", extracted_cover]
                        result = subprocess.run(cmd, capture_output=True, text=True)
                        if result.returncode != 0:
                            extracted_cover = None  # non-fatal: parts just won't have a cover

                    for part_num, (s, e) in enumerate(plan, start=1):
                        part_path = part_output_path(output_path, part_num, total_parts)
                        self._log_recompress(f"\n=== Part {part_num} of {total_parts}: chapters {s + 1}-{e} ===")
                        self._recompress_one_split_part(
                            source_path, part_path, s, e, part_num, total_parts, extracted_cover)
                        built_paths.append(part_path)
                finally:
                    tmp_dir_ctx.__exit__(None, None, None)

            if total_parts <= 1:
                self._log_recompress("\nDone! Saved to:\n" + built_paths[0])
            else:
                self._log_recompress("\nDone! Saved " + str(total_parts) + " files:\n" + "\n".join(built_paths))
        except Exception as e:
            self._log_recompress(f"\nERROR: {e}")
        finally:
            self.after(0, lambda: self.recompress_btn.config(state="normal", text="Recompress Audiobook..."))

    def _confirm_split_plan(self, plan, durations):
        total_parts = len(plan)
        lines = [
            f"This book is about {format_duration(sum(durations))} long \u2014 over the "
            f"~13.5-hour single-file limit some players (like iTunes) run into with very "
            f"long chapters.\n",
            f"It will be split into {total_parts} parts:",
        ]
        for idx, (s, e) in enumerate(plan, start=1):
            part_len = sum(durations[s:e])
            if e - s == 1:
                chapter_desc = f"Chapter {s + 1}"
                extra = "  (this chapter alone is longer than the safe limit)" if part_len > SAFE_MAX_PART_SECONDS else ""
            else:
                chapter_desc = f"Chapters {s + 1}-{e}"
                extra = ""
            lines.append(f"  Part {idx}: {chapter_desc} (~{format_duration(part_len)}){extra}")
        lines.append("\nContinue with this split?")
        return messagebox.askyesno("Long book \u2014 split into parts?", "\n".join(lines))

    def _recompress_one_split_part(self, source_path, out_path, chapter_start_idx, chapter_end_idx,
                                    part_num, total_parts, extracted_cover):
        info = self.recompress_source_info
        bitrate = self.recompress_bitrate.get()
        convert_to_mono = info["channels"] == 2 and self.recompress_mono.get()

        part_chapters = info["chapters"][chapter_start_idx:chapter_end_idx]
        seg_start = part_chapters[0]["start"]
        seg_end = part_chapters[-1]["end"]
        seg_duration = max(0.1, seg_end - seg_start)

        note = f"Recompressing to {bitrate}"
        if convert_to_mono:
            note += ", converting to mono"
        self._log_recompress(note + f" ({format_duration(seg_duration)})...")

        with tempfile.TemporaryDirectory(prefix="recompress_part_") as tmp:
            # Rebuild a chapters file scoped to just this part, with times re-based to
            # start at 0 -- copying the source's chapter atom as-is (as the whole-file
            # path does) would carry over absolute timestamps that no longer make sense
            # once the audio has been cut down to a shorter segment.
            chapters_meta_path = os.path.join(tmp, "chapters.txt")
            with open(chapters_meta_path, "w", encoding="utf-8") as f:
                f.write(";FFMETADATA1\n")
                for c in part_chapters:
                    start_ms = int(round((c["start"] - seg_start) * 1000))
                    end_ms = int(round((c["end"] - seg_start) * 1000))
                    f.write("[CHAPTER]\nTIMEBASE=1/1000\n")
                    f.write(f"START={start_ms}\nEND={end_ms}\n")
                    title_escaped = c["title"].replace("=", "\\=").replace(";", "\\;")
                    f.write(f"title={title_escaped}\n\n")

            source_title = info["tags"].get("title", "").strip()
            source_album = info["tags"].get("album", "").strip() or source_title
            part_title = f"{source_title} Part {part_num}" if source_title else f"Part {part_num}"

            cmd = ["ffmpeg", "-y", "-ss", str(seg_start), "-t", str(seg_duration), "-i", source_path]
            audio_input_idx = 0
            next_input_idx = 1
            cover_input_idx = None
            if extracted_cover:
                cmd += ["-i", extracted_cover]
                cover_input_idx = next_input_idx
                next_input_idx += 1
            cmd += ["-i", chapters_meta_path]
            chapters_input_idx = next_input_idx

            cmd += ["-map", f"{audio_input_idx}:a"]
            if cover_input_idx is not None:
                cmd += ["-map", f"{cover_input_idx}:v", "-c:v", "copy", "-disposition:v", "attached_pic"]

            cmd += ["-c:a", "aac", "-b:a", bitrate]
            if convert_to_mono:
                cmd += ["-ac", "1"]

            cmd += ["-map_metadata", "0", "-map_chapters", str(chapters_input_idx)]
            cmd += ["-metadata", f"title={part_title}"]
            if source_album:
                cmd += ["-metadata", f"album={source_album}"]
            cmd += ["-metadata", f"track={part_num}/{total_parts}"]
            cmd += ["-movflags", "+faststart", out_path]

            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"ffmpeg failed on part {part_num}:\n{result.stderr[-1500:]}")

            out_info = probe_m4b(out_path)
            expected_chapters = len(part_chapters)
            out_chapters = len(out_info["chapters"])
            duration_ratio = (out_info["duration"] / seg_duration) if seg_duration > 0 else 1.0
            if duration_ratio < 0.9:
                try:
                    os.remove(out_path)
                except OSError:
                    pass
                raise RuntimeError(
                    f"Part {part_num} only got {format_duration(out_info['duration'])} of audio "
                    f"out of an expected {format_duration(seg_duration)}. This usually means "
                    f"ffmpeg's decoder couldn't fully read this file's audio. The broken output "
                    f"file has been deleted; your original file was never modified."
                )
            if expected_chapters == out_chapters:
                self._log_recompress(
                    f"Part {part_num}: {out_chapters} chapters, duration {format_duration(out_info['duration'])}."
                )
            else:
                self._log_recompress(
                    f"WARNING: Part {part_num} expected {expected_chapters} chapters but got "
                    f"{out_chapters}. Check this file manually before deleting the original."
                )

    def _recompress_audiobook(self, output_path):
        info = self.recompress_source_info
        source_path = self.recompress_source_path.get()
        bitrate = self.recompress_bitrate.get()
        convert_to_mono = info["channels"] == 2 and self.recompress_mono.get()

        note = f"Recompressing to {bitrate}"
        if convert_to_mono:
            note += ", converting to mono"
        self._log_recompress(note + "...")

        cmd = ["ffmpeg", "-y", "-i", source_path, "-map", "0:a"]
        if info["has_cover"]:
            cmd += ["-map", "0:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
        cmd += ["-c:a", "aac", "-b:a", bitrate]
        if convert_to_mono:
            cmd += ["-ac", "1"]
        cmd += ["-map_metadata", "0", "-map_chapters", "0", "-movflags", "+faststart", output_path]

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg failed:\n{result.stderr[-1500:]}")

        # Sanity check: compare chapters/duration against the source, the same way we'd
        # verify manually via VLC/ffprobe, so a problem surfaces immediately in the log
        # instead of only being discovered later on a phone or in Apple Books.
        out_info = probe_m4b(output_path)
        src_chapter_count = len(info["chapters"])
        out_chapter_count = len(out_info["chapters"])
        duration_diff = abs(out_info["duration"] - info["duration"])
        duration_ratio = (out_info["duration"] / info["duration"]) if info["duration"] > 0 else 1.0

        if info["duration"] > 0 and duration_ratio < 0.9:
            # ffmpeg exited without an error, but produced far less audio than the source
            # actually has. Seen with some third-party-packaged m4b/m4a files where ffmpeg's
            # decoder can't fully read the embedded audio even though the file plays fine in
            # VLC or other players -- a limitation with that specific file, not a sign
            # anything is wrong with the original. Treat this as a real failure rather than
            # a soft warning: delete the broken output so it can't be mistaken for a
            # finished book, and don't report success.
            try:
                os.remove(output_path)
            except OSError:
                pass
            raise RuntimeError(
                f"Only got {format_duration(out_info['duration'])} of audio out of an "
                f"expected {format_duration(info['duration'])}. This usually means ffmpeg's "
                f"decoder couldn't fully read this file's audio, even though it may play "
                f"fine in VLC or other players -- a limitation with this specific file, not "
                f"something wrong with your original. The broken output file has been "
                f"deleted; your original file was never modified."
            )

        if src_chapter_count == 0:
            self._log_recompress("Source had no chapters \u2014 output is a single continuous track, as expected.")
        elif src_chapter_count == out_chapter_count and duration_diff < 2.0:
            self._log_recompress(
                f"Sanity check passed: {out_chapter_count} chapters preserved, "
                f"duration {format_duration(out_info['duration'])} "
                f"(source was {format_duration(info['duration'])})."
            )
        else:
            self._log_recompress(
                f"WARNING: chapter count or duration mismatch \u2014 source had "
                f"{src_chapter_count} chapters ({format_duration(info['duration'])}), output has "
                f"{out_chapter_count} chapters ({format_duration(out_info['duration'])}). "
                f"Check the output manually (e.g. in VLC) before deleting the original."
            )


if __name__ == "__main__":
    app = AudiobookBuilder()
    app.mainloop()

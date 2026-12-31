#!/usr/bin/python3.10
"""
Audiobook Builder
------------------
A GUI for turning a folder of separate chapter audio files (mp3 or opus) into a
single chaptered .m4b audiobook.

Requires ffmpeg and ffprobe on your system PATH, plus these Python packages:
    pip install tkinterdnd2 pillow numpy
(tkinterdnd2 enables dragging files onto the app; pillow enables the cover
image preview thumbnail; numpy enables "Auto-detect intros/outros". Each is
optional: without it, only that one feature is switched off. The preview
play buttons use ffplay, which comes with ffmpeg.)

The first line tells Windows which Python opens this file from the Start menu
pin or AI Narrator. It must name one that has the packages above installed.

Run with:  python audiobook_builder.py
"""

import collections
import json
import os
import sys
import queue
import re
import shutil
import struct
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

APP_VERSION = "3.5"

# Characters Windows will not allow in file/folder names
INVALID_CHARS = '\\/:*?"<>|'

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp")
AUDIO_EXTENSIONS = (".mp3", ".opus", ".ogg")

COVER_PREVIEW_SIZE = (150, 220)  # roughly a paperback aspect ratio

# Quiet, non-interactive ffmpeg output: no banner, no progress meter, warnings and errors only.
FFMPEG_QUIET = ["-hide_banner", "-nostdin", "-nostats", "-v", "warning"]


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


def format_clock(seconds):
    """0:46.2 / 41:12.0 / 1:02:03.5 style times for trim points."""
    seconds = max(0.0, float(seconds))
    tenths = int(round(seconds * 10))
    h, rem = divmod(tenths, 36000)
    m, rem = divmod(rem, 600)
    s = rem / 10
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def format_hm(seconds):
    """Hours and minutes only: 48696 -> '13 h 31 m'."""
    total_minutes = int(seconds // 60)
    h, m = divmod(total_minutes, 60)
    return f"{h} h {m:02d} m"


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


# ---------------------------------------------------------------------------------------
# The single-file length limit
#
# What is known: once ONE file's audio runs past 2^31 samples (13 h 31 m at 44.1 kHz,
# 27 h 03 m at 22.05 kHz), iTunes / Apple Books show no chapters for it, even though VLC and
# ffprobe read the chapters fine. At exactly that point ffmpeg's MP4 writer has to switch the
# audio track header ('mdhd') from its 32-bit form to its 64-bit form, because the track
# length no longer fits in 32 bits. ffmpeg's output there is valid; it is Apple's reader
# that stumbles. The limit is counted in SAMPLES, not hours, so a lower sample rate raises it.
# Confirmed on iTunes and an iPhone in 3.2 testing: 22.05 kHz at 14 h keeps its chapters. The
# real culprit turned out to be the chapter track, which the 3.2 chapter fix below repairs.
# ---------------------------------------------------------------------------------------
MAX_TRACK_TICKS = 2 ** 31
DEFAULT_SAMPLE_RATE = 44100
SAMPLE_RATE_CHOICES = ["44100", "32000", "24000", "22050"]
# Safety margin: split at 13 hours' worth of samples at 44.1 kHz (about 96% of the limit).
SAFE_MAX_PART_TICKS = 13 * 3600 * 44100


def safe_max_part_seconds(sample_rate):
    """Longest a single output file should be before the app splits the book."""
    return SAFE_MAX_PART_TICKS / float(sample_rate or DEFAULT_SAMPLE_RATE)


def hard_limit_seconds(sample_rate):
    """Length at which a single file passes 2^31 samples."""
    return MAX_TRACK_TICKS / float(sample_rate or DEFAULT_SAMPLE_RATE)


# The 44.1 kHz value (13 hours); kept as the default for plan_chapter_split().
SAFE_MAX_PART_SECONDS = safe_max_part_seconds(DEFAULT_SAMPLE_RATE)


def check_track_ticks(duration_seconds, sample_rate, has_chapters):
    """Return a warning if a finished file with chapters is past the 2^31-sample line."""
    if not has_chapters:
        return None
    rate = sample_rate or DEFAULT_SAMPLE_RATE
    if duration_seconds * float(rate) < MAX_TRACK_TICKS:
        return None
    return (
        f"WARNING: this file is {format_duration(duration_seconds)} long at {rate} Hz, past the "
        f"{format_hm(hard_limit_seconds(rate))} one file can hold before ffmpeg has to switch to a "
        f"64-bit track header. VLC will show its chapters, but iTunes / Apple Books probably "
        f"will not. Splitting the book into parts avoids this."
    )


# ---------------------------------------------------------------------------------------
# The Apple chapter fix (3.2)
#
# Tested on David's PC and iPhone, 2026-12-11, with silent 14 h test books: the real cause is
# the CHAPTER track, not the audio. ffmpeg gives the chapter track the same time units as the
# audio (44,100 per second), so on a long book its length also passes 2^31, and Apple's apps
# then ignore it. Patching only the audio header did not help (test C).
# mp4chaps (mp4v2) rebuilds the chapter track in milliseconds, which Apple reads fine (test E),
# but it also switches the whole file to milliseconds without converting the edit lists, so
# iTunes then shows a 617-hour book. Converting the edit lists too fixed that (test F): one
# 14 h file at 44.1 kHz with all chapters, correct length and seeking in iTunes and on iPhone.
# The fix runs on a copy; the original file is only replaced if the copy checks out.
# ---------------------------------------------------------------------------------------

def _mp4_boxes(buf, start, end):
    """Yield (type, payload_start, box_end) for the boxes in buf[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, kind, hdr = struct.unpack_from(">I", buf, pos)[0], buf[pos + 4:pos + 8], 8
        if size == 1:
            size, hdr = struct.unpack_from(">Q", buf, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield kind, pos + hdr, pos + size
        pos += size


def _read_moov(path):
    """Return (file offset of moov's payload, payload bytes). The last moov wins, since
    mp4chaps may leave the old one behind as free space and append a new one."""
    total = os.path.getsize(path)
    found = None
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= total:
            f.seek(pos)
            head = f.read(16)
            size, kind, hdr = struct.unpack_from(">I", head, 0)[0], head[4:8], 8
            if size == 1:
                size, hdr = struct.unpack_from(">Q", head, 8)[0], 16
            elif size == 0:
                size = total - pos
            if size < hdr:
                break
            if kind == b"moov":
                found = (pos + hdr, size - hdr)
            pos += size
        if not found:
            raise RuntimeError("no 'moov' box found")
        f.seek(found[0])
        return found[0], f.read(found[1])


def mp4_timing(path):
    """Movie timescale, plus every track's handler, timescale and length, plus the file
    offsets of every edit-list entry's duration field (for rescaling)."""
    base, moov = _read_moov(path)
    movie_ts = None
    tracks = []
    for kind, ps, pe in _mp4_boxes(moov, 0, len(moov)):
        if kind == b"mvhd":
            movie_ts = struct.unpack_from(">I", moov, ps + (20 if moov[ps] == 1 else 12))[0]
        if kind != b"trak":
            continue
        trk = {"handler": None, "timescale": None, "duration": None, "edits": []}
        for k2, s2, e2 in _mp4_boxes(moov, ps, pe):
            if k2 == b"edts":
                for k3, s3, e3 in _mp4_boxes(moov, s2, e2):
                    if k3 == b"elst":
                        ver = moov[s3]
                        count = struct.unpack_from(">I", moov, s3 + 4)[0]
                        entry = 20 if ver == 1 else 12
                        for i in range(count):
                            off = s3 + 8 + i * entry
                            if off + entry > e3:
                                break
                            trk["edits"].append((base + off, 8 if ver == 1 else 4))
            elif k2 == b"mdia":
                for k3, s3, e3 in _mp4_boxes(moov, s2, e2):
                    if k3 == b"mdhd":
                        if moov[s3] == 1:
                            trk["timescale"], trk["duration"] = struct.unpack_from(">IQ", moov, s3 + 20)
                        else:
                            trk["timescale"], trk["duration"] = struct.unpack_from(">II", moov, s3 + 12)
                    elif k3 == b"hdlr":
                        trk["handler"] = moov[s3 + 8:s3 + 12].decode("latin-1")
        tracks.append(trk)
    return movie_ts, tracks


def needs_apple_chapter_fix(path):
    """True if a chapter (text) track is too long for Apple's apps to read."""
    _ts, tracks = mp4_timing(path)
    return any(t["handler"] == "text" and (t["duration"] or 0) >= MAX_TRACK_TICKS for t in tracks)


def _write_mp4chaps_file(chapters, path):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for c in chapters:
            ms = int(round(c["start"] * 1000))
            h, rest = divmod(ms, 3600000)
            m, rest = divmod(rest, 60000)
            sec, ms = divmod(rest, 1000)
            title = " ".join((c["title"] or "").split())
            f.write(f"{h:02d}:{m:02d}:{sec:02d}.{ms:03d} {title}\n")


def apply_apple_chapter_fix(path, log):
    """Rewrite a long book's chapters so iTunes / Apple Books can read them (see above).
    Returns True if the file was fixed. On any problem the original file is left as it was."""
    if not check_tool("mp4chaps"):
        log("WARNING: mp4chaps was not found, so the iTunes / Apple Books chapter fix could not "
            "run. VLC will show this book's chapters, but Apple's apps probably will not. "
            "Install mp4v2 (for example: choco install mp4v2), or tick 'Split long books'.")
        return False
    before = probe_m4b(path)
    root, ext = os.path.splitext(path)
    work = root + ".chapterfix" + ext
    chap_txt = root + ".chapterfix.chapters.txt"
    try:
        log("Applying the iTunes / Apple Books chapter fix...")
        shutil.copyfile(path, work)
        old_ts, _ = mp4_timing(work)
        _write_mp4chaps_file(before["chapters"], chap_txt)
        for args in (["-r"], ["-i", "-A"]):
            r = subprocess.run(["mp4chaps", "-q", *args, work], capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if r.returncode != 0:
                raise RuntimeError(f"mp4chaps {' '.join(args)} failed: {(r.stderr or r.stdout).strip()[-300:]}")

        # mp4chaps changes the movie's time units without converting the edit lists.
        new_ts, tracks = mp4_timing(work)
        if not old_ts or not new_ts:
            raise RuntimeError("couldn't read the file's time units")
        if new_ts != old_ts:
            with open(work, "r+b") as f:
                for t in tracks:
                    for off, size in t["edits"]:
                        f.seek(off)
                        fmt = ">Q" if size == 8 else ">I"
                        value = struct.unpack(fmt, f.read(size))[0]
                        f.seek(off)
                        f.write(struct.pack(fmt, int(round(value * new_ts / old_ts))))

        # Check the copy before it replaces the original.
        after = probe_m4b(work)
        problems = []
        if len(after["chapters"]) != len(before["chapters"]):
            problems.append(f"{len(after['chapters'])} chapters instead of {len(before['chapters'])}")
        elif any(abs(a["start"] - b["start"]) > 0.01 for a, b in zip(after["chapters"], before["chapters"])):
            problems.append("chapter start times moved")
        elif [a["title"] for a in after["chapters"]] != [" ".join((b["title"] or "").split())
                                                          for b in before["chapters"]]:
            problems.append("chapter titles changed")
        if abs(after["duration"] - before["duration"]) > 2.0:
            problems.append(f"length {format_duration(after['duration'])} instead of "
                            f"{format_duration(before['duration'])}")
        if before["has_cover"] and not after["has_cover"]:
            problems.append("cover art lost")
        if needs_apple_chapter_fix(work):
            problems.append("chapter track still too long")
        if problems:
            raise RuntimeError("; ".join(problems))
        os.replace(work, path)
        log(f"Chapter fix done: {len(after['chapters'])} chapters, "
            f"length {format_duration(after['duration'])}.")
        return True
    except Exception as e:
        log(f"WARNING: the iTunes / Apple Books chapter fix didn't work ({e}). The book itself "
            f"is fine and VLC will show its chapters, but Apple's apps probably will not. "
            f"Tick 'Split long books' and build again for Apple devices.")
        return False
    finally:
        for leftover in (work, chap_txt):
            try:
                os.remove(leftover)
            except OSError:
                pass


def finish_long_file(path, info, sample_rate, log):
    """After a file is written: apply the chapter fix if it needs one, else warn as before."""
    if check_track_ticks(info["duration"], info["sample_rate"] or sample_rate, bool(info["chapters"])) is None:
        return
    try:
        needed = needs_apple_chapter_fix(path)
    except Exception as e:
        log(f"(Couldn't read this file's chapter track to check it: {e})")
        needed = True
    if needed:
        apply_apple_chapter_fix(path, log)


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


# ---------------------------------------------------------------------------------------
# Running ffmpeg and keeping what it says
#
# ffmpeg often exits with "success" even when its decoder could not read part of a file; the
# only trace is in its warnings. These helpers keep a compact digest of those warnings (a
# damaged file can produce millions of repeated lines, so they are counted, not stored).
# ---------------------------------------------------------------------------------------
_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]+")


def normalize_log_line(line):
    """Make repeats of the same message identical (memory addresses differ per line)."""
    return _ADDRESS_RE.sub("0x?", line.strip())


class FfmpegLogSummary:
    """Bounded-memory digest of ffmpeg's stderr."""
    MAX_DISTINCT = 300

    def __init__(self):
        self.counts = {}
        self.total = 0
        self.overflow = 0   # lines whose message was new after MAX_DISTINCT distinct ones
        self.tail = collections.deque(maxlen=40)

    # Harmless messages ffmpeg 9 prints for every normal .m4b (its chapter text track);
    # left out so they aren't mistaken for problems.
    HARMLESS = ("timescale not set",)

    def add(self, line):
        line = line.strip()
        if not line or any(h in line for h in self.HARMLESS):
            return
        self.total += 1
        self.tail.append(line)
        key = normalize_log_line(line)
        if key in self.counts:
            self.counts[key] += 1
        elif len(self.counts) < self.MAX_DISTINCT:
            self.counts[key] = 1
        else:
            self.overflow += 1

    def top(self, n=5):
        return sorted(self.counts.items(), key=lambda kv: -kv[1])[:n]

    def tail_text(self):
        return "\n".join(self.tail)

    def top_lines(self, n=5):
        return [f"  x{count}: {text[:160]}" for text, count in self.top(n)]


def run_ffmpeg(cmd):
    """Run an ffmpeg command, digesting stderr as it arrives.
    Returns (return_code, FfmpegLogSummary)."""
    summary = FfmpegLogSummary()
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    for line in proc.stderr:
        summary.add(line)
    proc.wait()
    return proc.returncode, summary


def probe_m4b(path):
    """Read format/stream/chapter info from an existing m4b (or similar) file."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", "-show_chapters", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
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
    profile = (audio_stream.get("profile") or "") if audio_stream else ""
    try:
        sample_rate = int(audio_stream.get("sample_rate", 0) or 0) if audio_stream else 0
    except (TypeError, ValueError):
        sample_rate = 0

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
        "profile": profile,
        "sample_rate": sample_rate,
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


# ---------------------------------------------------------------------------------------
# Cover art (3.1)
# ffmpeg 9 silently stops encoding the audio after a fraction of a second when the cover is
# stream-copied straight out of the source .m4b in the same command (exit code 0, "audio:0KiB").
# Reproduced on David's PC with Sword of Destiny: 0.19 s out of 12 h 34 m. So the cover is
# always saved to its own image file first and added back as a separate input, which works.
# Only JPEG and PNG covers display in iTunes / Apple Books and the mp4 muxer rejects WebP and
# GIF outright, so anything else is converted to JPEG.
# ---------------------------------------------------------------------------------------
COPYABLE_COVER_CODECS = {"mjpeg": ".jpg", "png": ".png"}


def prepare_cover_from_image(image_path, tmp_dir):
    """Return a JPEG/PNG path for a cover the user chose (converting other formats)."""
    ext = os.path.splitext(image_path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png"):
        return image_path
    out = os.path.join(tmp_dir, "cover.jpg")
    returncode, summary = run_ffmpeg(["ffmpeg", "-y", *FFMPEG_QUIET, "-i", image_path,
                                      "-frames:v", "1", "-q:v", "2", "-pix_fmt", "yuvj420p", out])
    if returncode != 0 or not os.path.isfile(out):
        raise RuntimeError(f"Couldn't convert the cover image to JPEG:\n{summary.tail_text()[-800:]}")
    return out


def extract_cover(source_path, tmp_dir):
    """Save the first embedded cover of an audiobook to its own file. Returns None if there
    is no cover or it can't be read (the book is then made without one)."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
         "-of", "default=noprint_wrappers=1:nokey=1", source_path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    codec = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    if not codec:
        return None
    if codec in COPYABLE_COVER_CODECS:
        out = os.path.join(tmp_dir, "cover" + COPYABLE_COVER_CODECS[codec])
        cmd = ["ffmpeg", "-y", *FFMPEG_QUIET, "-i", source_path, "-map", "0:v:0",
               "-c", "copy", "-frames:v", "1", out]
    else:
        out = os.path.join(tmp_dir, "cover.jpg")
        cmd = ["ffmpeg", "-y", *FFMPEG_QUIET, "-i", source_path, "-map", "0:v:0",
               "-frames:v", "1", "-q:v", "2", "-pix_fmt", "yuvj420p", out]
    returncode, _summary = run_ffmpeg(cmd)
    if returncode != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
        return None
    return out


def ffprobe_duration(path):
    """Duration in seconds of any audio file, with a readable error if ffprobe can't read it."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    text = result.stdout.strip()
    try:
        return float(text.splitlines()[0])
    except (IndexError, ValueError):
        detail = (result.stderr or "").strip()[-500:] or "ffprobe returned no duration"
        raise RuntimeError(f"Couldn't read the length of {os.path.basename(path)}:\n{detail}")


# ---------- Intro / outro auto-detect (added in 3.3) ----------
#
# Podcast episodes usually open and close with the same jingle or read. To find them, the
# first and last few minutes of every file are decoded to low-rate mono, turned into a
# coarse "spectrogram fingerprint" (energy in 32 frequency bands every 0.1 s), and each
# file is compared with its neighbours in the list. A stretch of a few seconds that sounds
# alike in two files, even at different times in each, is treated as shared intro/outro
# material. Everything runs locally with ffmpeg + numpy; no audio leaves the PC.

DETECT_SAMPLE_RATE = 8000        # Hz; plenty for matching jingles and voices
DETECT_WINDOW_SECONDS = 300      # how much of each file's start and end is searched
DETECT_HOP = 800                 # samples between fingerprint frames (0.1 s)
DETECT_FFT = 1024                # samples per fingerprint frame
DETECT_BANDS = 32
DETECT_MATCH_SECONDS = 3.0       # shortest stretch that counts as shared material
DETECT_MATCH_THRESHOLD = 0.66    # average similarity (0-1) a stretch must reach
DETECT_STRONG_SCORE = 0.80       # a short stretch must sound at least this alike...
DETECT_LONG_SECONDS = 6.0        # ...unless it lasts this long (a talked-over jingle scores lower)
DETECT_EDGE_THRESHOLD = 0.45     # frame similarity used to tidy the edges of a stretch
DETECT_CHAIN_GAP_SECONDS = 20.0  # shared stretches closer than this join into one intro
DETECT_INTRO_MAX_START = 90.0    # an intro must begin within this many seconds of the start
DETECT_OUTRO_MAX_END = 120.0     # an outro must reach within this many seconds of the end
DETECT_NEIGHBOURS = 3            # compare each file with up to 3 files before and after it
DETECT_SNAP_SECONDS = 2.0        # look this far past a match edge for a pause to cut in
DETECT_LEAD_IN = 0.3             # keep this much of the pause before the chapter's first word

PREVIEW_SECONDS = 8              # length of each preview clip

try:
    import numpy as np
    HAVE_NUMPY = True
except ImportError:
    np = None
    HAVE_NUMPY = False


def decode_mono_pcm(path, start, duration):
    """Decode part of an audio file to 8 kHz mono samples (a numpy float32 array).
    Uses the same input seeking (-ss before -i) as the build step and the preview,
    so a time found here lands at the same spot in the finished book."""
    cmd = ["ffmpeg", *FFMPEG_QUIET]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-t", f"{duration:.3f}", "-i", path, "-map", "0:a:0", "-ac", "1",
            "-ar", str(DETECT_SAMPLE_RATE), "-f", "s16le", "-"]
    result = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
    if result.returncode != 0 and not result.stdout:
        detail = result.stderr.decode("utf-8", "replace").strip()[-400:]
        raise RuntimeError(f"Couldn't read {os.path.basename(path)}:\n{detail}")
    data = result.stdout[: len(result.stdout) // 2 * 2]
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def _band_matrix():
    """Sum FFT bins into DETECT_BANDS log-spaced bands between 100 Hz and 3800 Hz."""
    n_bins = DETECT_FFT // 2 + 1
    freqs = np.arange(n_bins) * DETECT_SAMPLE_RATE / DETECT_FFT
    edges = np.geomspace(100.0, 3800.0, DETECT_BANDS + 1)
    m = np.zeros((n_bins, DETECT_BANDS), dtype=np.float32)
    for b in range(DETECT_BANDS):
        sel = (freqs >= edges[b]) & (freqs < edges[b + 1])
        if not sel.any():  # very narrow low bands: take the nearest bin
            sel = np.zeros(n_bins, dtype=bool)
            sel[int(np.argmin(np.abs(freqs - (edges[b] + edges[b + 1]) / 2)))] = True
        m[sel, b] = 1.0
    return m


def audio_fingerprint(pcm):
    """Return (features, loud) for 0.1 s frames: features are unit vectors of
    mean-removed log band energies (so volume and EQ differences matter little);
    loud marks frames with real sound in them (silence must not 'match' silence)."""
    if len(pcm) < DETECT_FFT:
        return np.zeros((0, DETECT_BANDS), np.float32), np.zeros(0, bool)
    n = 1 + (len(pcm) - DETECT_FFT) // DETECT_HOP
    idx = np.arange(DETECT_FFT)[None, :] + DETECT_HOP * np.arange(n)[:, None]
    frames = pcm[idx] * np.hanning(DETECT_FFT).astype(np.float32)
    power = np.abs(np.fft.rfft(frames, axis=1)).astype(np.float32) ** 2
    bands = power @ _band_matrix()
    logb = np.log10(bands + 1e-9)
    total_db = 10 * np.log10(bands.sum(axis=1) + 1e-12)
    loud_ref = np.percentile(total_db, 95) if n else 0.0
    loud = total_db > max(loud_ref - 40.0, -70.0)
    feats = logb - (logb[loud].mean(axis=0) if loud.any() else logb.mean(axis=0))
    feats -= feats.mean(axis=1, keepdims=True)
    norms = np.linalg.norm(feats, axis=1, keepdims=True)
    feats = np.where(norms > 1e-6, feats / np.maximum(norms, 1e-6), 0.0).astype(np.float32)
    feats[~loud] = 0.0
    return feats, loud


def fine_level_db(pcm, step_seconds=0.02, window_seconds=0.1):
    """Loudness (dB) every 20 ms, smoothed over 100 ms, for finding pauses to cut in."""
    step = int(DETECT_SAMPLE_RATE * step_seconds)
    if len(pcm) < step:
        return np.zeros(0, np.float32)
    n = len(pcm) // step
    energy = (pcm[: n * step].reshape(n, step) ** 2).mean(axis=1)
    k = max(1, int(round(window_seconds / step_seconds)))
    energy = np.convolve(energy, np.ones(k) / k, mode="same")
    return (10 * np.log10(energy + 1e-10)).astype(np.float32)


def find_shared_segments(fa, fb):
    """Find stretches that sound alike in two fingerprints, at any offset between them.
    Returns a list of (a_start, a_end, b_start, b_end, score) in frames, best first,
    with near-duplicates (the same stretch seen one frame over) removed."""
    na, nb = len(fa), len(fb)
    fps = DETECT_SAMPLE_RATE / DETECT_HOP
    w = max(3, int(round(DETECT_MATCH_SECONDS * fps)))
    if na < w or nb < w:
        return []
    sim = fa @ fb.T  # na x nb, -1..1
    # Skew the matrix so each diagonal (a fixed offset between the files) becomes a column.
    width = na + nb - 1
    skew = np.zeros((na, width), dtype=np.float32)
    rows = np.repeat(np.arange(na), nb)
    cols = (np.arange(nb)[None, :] - np.arange(na)[:, None] + (na - 1)).ravel()
    skew[rows, cols] = sim.ravel()
    del sim, rows, cols
    csum = np.vstack([np.zeros((1, width), np.float32), np.cumsum(skew, axis=0)])
    window_mean = (csum[w:] - csum[:-w]) / w     # (na - w + 1) x width
    good = window_mean >= DETECT_MATCH_THRESHOLD
    candidates = np.nonzero(good.any(axis=0))[0]
    segments = []
    for col in candidates:
        lag = col - (na - 1)                       # b = a + lag
        g = good[:, col]
        # Frames covered by at least one good window
        covered = np.zeros(na + 1, dtype=np.int32)
        starts = np.nonzero(g)[0]
        np.add.at(covered, starts, 1)
        np.add.at(covered, starts + w, -1)
        covered = np.cumsum(covered[:na]) > 0
        diag = skew[:, col]
        a = 0
        while a < na:
            if not covered[a]:
                a += 1
                continue
            b = a
            while b < na and covered[b]:
                b += 1
            s, e = a, b                            # [s, e) in file A frames
            while s < e and diag[s] < DETECT_EDGE_THRESHOLD:
                s += 1
            while e > s and diag[e - 1] < DETECT_EDGE_THRESHOLD:
                e -= 1
            if e - s >= w:
                score = float(diag[s:e].mean())
                # Different speech in the same voice can look alike for a few seconds, so a
                # short stretch has to be a very close match; a long one can be looser.
                if score >= DETECT_STRONG_SCORE or (e - s) >= DETECT_LONG_SECONDS * fps:
                    segments.append((s, e, s + lag, e + lag, score))
            a = b
    # Keep the best of any overlapping, near-identical detections.
    segments.sort(key=lambda t: (t[1] - t[0]) * t[4], reverse=True)
    kept = []
    for seg in segments:
        s, e = seg[0], seg[1]
        dup = False
        for k in kept:
            overlap = min(e, k[1]) - max(s, k[0])
            if overlap > 0.5 * min(e - s, k[1] - k[0]) and abs((seg[2] - s) - (k[2] - k[0])) <= 5:
                dup = True
                break
        if not dup:
            kept.append(seg)
    return kept


def _chain_intro(segments_seconds):
    """segments_seconds: list of (start, end) in seconds for one file's head.
    Returns the end of the intro: the earliest shared stretch (starting near the top),
    extended through any further shared stretches that follow closely."""
    segs = sorted(s for s in segments_seconds if s[0] <= DETECT_INTRO_MAX_START)
    if not segs:
        return None
    end = segs[0][1]
    for s, e in sorted(segments_seconds):
        if s <= end + DETECT_CHAIN_GAP_SECONDS and e > end:
            end = e
    return end


def _chain_outro(segments_seconds, clip_len):
    """Mirror of _chain_intro for the tail: returns where the outro starts (seconds
    into the tail clip), working back from the shared stretch nearest the end."""
    segs = sorted((s for s in segments_seconds if s[1] >= clip_len - DETECT_OUTRO_MAX_END),
                  key=lambda t: t[1], reverse=True)
    if not segs:
        return None
    start = segs[0][0]
    for s, e in sorted(segments_seconds, key=lambda t: t[1], reverse=True):
        if e >= start - DETECT_CHAIN_GAP_SECONDS and s < start:
            start = s
    return start


def _snap_forward(level_db, t, clip_len):
    """Move an intro cut a little later, into the pause before the chapter's first word,
    so it doesn't clip a fading jingle or the first syllable."""
    if len(level_db) == 0:
        return t
    step = 0.02
    loud_ref = float(np.percentile(level_db, 90))
    quiet = level_db < loud_ref - 25.0
    i0 = int(t / step)
    i1 = min(len(level_db), int((t + DETECT_SNAP_SECONDS) / step))
    i = i0
    while i < i1 and not quiet[i]:
        i += 1
    if i >= i1:
        return t                       # no pause nearby: trust the match edge
    j = i
    while j < len(level_db) and quiet[j]:
        j += 1                         # j = where sound resumes
    cut = max(i * step, j * step - DETECT_LEAD_IN)
    return min(cut, clip_len)


def _snap_backward(level_db, t):
    """Move an outro cut a little earlier, into the pause after the chapter's last word."""
    if len(level_db) == 0:
        return t
    step = 0.02
    loud_ref = float(np.percentile(level_db, 90))
    quiet = level_db < loud_ref - 25.0
    i1 = min(len(level_db) - 1, int(t / step))
    i0 = max(0, int((t - DETECT_SNAP_SECONDS) / step))
    i = i1
    while i > i0 and not quiet[i]:
        i -= 1
    if i <= i0 and not quiet[i]:
        return t
    j = i
    while j > 0 and quiet[j]:
        j -= 1                         # j = last frame of the final word
    cut = min(i * step, (j + 1) * step + DETECT_LEAD_IN)
    return max(cut, 0.0)


def detect_intros_outros(paths, log=print, progress=None, should_stop=lambda: False):
    """Suggest trims for a list of chapter files. Returns one dict per file:
    {"duration", "intro" (seconds to cut from the start, or None if no intro was found),
     "outro" (seconds to cut from the end, or None), "intro_partners", "outro_partners"}."""
    if not HAVE_NUMPY:
        raise RuntimeError("Auto-detect needs numpy. Install it with:  pip install numpy")
    n = len(paths)
    fps = DETECT_SAMPLE_RATE / DETECT_HOP
    info = []
    for i, p in enumerate(paths):
        if should_stop():
            return None
        if progress:
            progress(f"Reading {i + 1}/{n}: {os.path.basename(p)}")
        dur = ffprobe_duration(p)
        # Head and tail windows never overlap, so a short file isn't matched against itself.
        if dur >= 2 * DETECT_WINDOW_SECONDS:
            head_len = tail_len = DETECT_WINDOW_SECONDS
        else:
            head_len = tail_len = dur / 2
        head = decode_mono_pcm(p, 0, head_len)
        tail_start = dur - tail_len
        tail = decode_mono_pcm(p, tail_start, tail_len)
        hf, _ = audio_fingerprint(head)
        tf, _ = audio_fingerprint(tail)
        info.append({
            "duration": dur, "head_len": len(head) / DETECT_SAMPLE_RATE,
            "tail_start": tail_start, "tail_len": len(tail) / DETECT_SAMPLE_RATE,
            "head_fp": hf, "tail_fp": tf,
            "head_db": fine_level_db(head), "tail_db": fine_level_db(tail),
            "head_segs": [], "tail_segs": [],
        })

    pairs = [(i, j) for i in range(n) for j in range(i + 1, min(n, i + DETECT_NEIGHBOURS + 1))]
    for k, (i, j) in enumerate(pairs, start=1):
        if should_stop():
            return None
        if progress:
            progress(f"Comparing files ({k}/{len(pairs)})")
        for part in ("head", "tail"):
            for s_a, e_a, s_b, e_b, score in find_shared_segments(info[i][part + "_fp"],
                                                                  info[j][part + "_fp"]):
                info[i][part + "_segs"].append((s_a / fps, e_a / fps, j, score))
                info[j][part + "_segs"].append((s_b / fps, e_b / fps, i, score))

    def agreed(found, compared, conservative):
        """found: one (cut, strongest stretch) per partner that shared material with this file.
        A single partner's match could be a fluke (two unrelated bits of speech that happen
        to sound alike), so: with several partners, take the middle value, leaning toward
        the smaller trim; with one partner out of several compared, only trust a strong match."""
        if not found:
            return None
        if len(found) == 1:
            cut, (length, score) = found[0]
            if compared >= 2 and not (score >= 0.8 and length >= 5.0):
                return None
            return cut
        cuts = sorted(c for c, _ in found)
        if conservative is min:          # intro end: lower middle
            return cuts[(len(cuts) - 1) // 2]
        return cuts[len(cuts) // 2]      # outro start: upper middle

    partner_count = [0] * n
    for i, j in pairs:
        partner_count[i] += 1
        partner_count[j] += 1

    results = []
    for i, f in enumerate(info):
        found_intro = []
        by_partner = collections.defaultdict(list)
        for s, e, j, score in f["head_segs"]:
            by_partner[j].append((s, e, score))
        for j, segs in by_partner.items():
            end = _chain_intro([(s, e) for s, e, _ in segs])
            if end is not None:
                best = max(((e - s), sc) for s, e, sc in segs if s < end)
                found_intro.append((end, best))
        intro_end = agreed(found_intro, partner_count[i], min)
        found_outro = []
        by_partner = collections.defaultdict(list)
        for s, e, j, score in f["tail_segs"]:
            by_partner[j].append((s, e, score))
        for j, segs in by_partner.items():
            start = _chain_outro([(s, e) for s, e, _ in segs], f["tail_len"])
            if start is not None:
                best = max(((e - s), sc) for s, e, sc in segs if e > start)
                found_outro.append((start, best))
        outro_start = agreed(found_outro, partner_count[i], max)
        intro_partners, outro_partners = found_intro, found_outro

        intro = None
        if intro_end is not None:
            intro = round(_snap_forward(f["head_db"], intro_end, f["head_len"]), 1)
        outro = None
        if outro_start is not None:
            cut = _snap_backward(f["tail_db"], outro_start)
            # Measured from the file's own length, the same way the build works out the end.
            outro = round(max(0.0, f["duration"] - (f["tail_start"] + cut)), 1)
        if intro is not None and outro is not None and intro + outro > f["duration"] - 5:
            outro = None  # never suggest trimming the whole file away
        results.append({"duration": f["duration"], "intro": intro, "outro": outro,
                        "intro_partners": len(intro_partners), "outro_partners": len(outro_partners)})
    return results


def describe_audio(info):
    """One-line description of a probed file's audio: 'AAC (LC), 64 kbps, Stereo, 44100 Hz'."""
    codec = info["codec_name"].upper()
    if info.get("profile"):
        codec += f" ({info['profile']})"
    bitrate_desc = f"{info['bitrate'] // 1000} kbps" if info["bitrate"] else "unknown bitrate"
    channel_desc = "Mono" if info["channels"] == 1 else (
        "Stereo" if info["channels"] == 2 else f"{info['channels']} channels")
    parts = [codec, bitrate_desc, channel_desc]
    if info.get("sample_rate"):
        parts.append(f"{info['sample_rate']} Hz")
    return ", ".join(parts)


def write_short_output_report(log_path, source_path, info, got, expected, returncode, cmd, summary):
    """Save everything known about a recompress that came out far too short, so the cause can
    be worked out later. Returns True if the file was written."""
    try:
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(f"Audiobook Builder {APP_VERSION} - ffmpeg report for a recompress that came out short\n")
            f.write(f"Source: {source_path}\n")
            f.write(f"Source audio: {describe_audio(info)}\n")
            f.write(f"Source length: {format_duration(info['duration'])}, "
                    f"{len(info['chapters'])} chapters\n")
            f.write(f"Output stopped at {format_duration(got)} of {format_duration(expected)} expected\n")
            f.write(f"ffmpeg exit code: {returncode}\n\n")
            f.write("Command:\n  " + " ".join(f'"{c}"' if " " in c else c for c in cmd) + "\n\n")
            f.write(f"ffmpeg wrote {summary.total} warning/error lines. "
                    f"Distinct messages, most frequent first:\n")
            if not summary.counts:
                f.write("  (none - ffmpeg said nothing about it)\n")
            for text, count in sorted(summary.counts.items(), key=lambda kv: -kv[1]):
                f.write(f"  x{count}: {text}\n")
            if summary.overflow:
                f.write(f"  (plus {summary.overflow} more lines with other, rarer messages)\n")
            f.write("\nLast lines ffmpeg wrote:\n")
            for line in summary.tail:
                f.write("  " + line + "\n")
            f.write("\nNext step: run m4b_diagnose.py on the source file and send both reports.\n")
        return True
    except OSError:
        return False


def short_output_message(label, got, expected, summary, log_path, log_written):
    """Plain-language error text for a recompress that came out far too short."""
    lines = [
        f"{label}only got {format_duration(got)} of audio out of an expected "
        f"{format_duration(expected)}. ffmpeg stopped reading this file's audio early. Two common "
        f"causes: the file is incomplete or damaged (a partial download, say), or ffmpeg's "
        f"decoder is stricter than other players, so the file can play fine in VLC and still "
        f"stop early here. Your original file was never modified, and the broken output file "
        f"has been deleted.",
    ]
    if summary.counts:
        lines.append("What ffmpeg said while reading the source (most frequent first):")
        lines.extend(summary.top_lines(5))
    else:
        lines.append("ffmpeg said nothing about it, which points at the file's index rather than "
                     "its audio data.")
    if log_written:
        lines.append(f"Details were saved to: {log_path}")
    lines.append("To pin down the cause, run m4b_diagnose.py on the source file.")
    return "\n".join(lines)


class Chapter:
    """One source audio file (mp3/opus/ogg) that will become one chapter."""
    def __init__(self, path):
        self.path = path
        self.title = os.path.splitext(os.path.basename(path))[0]
        self.trim_intro_seconds = 0.0
        self.trim_outro_seconds = 0.0
        self.duration = None   # cached length in seconds (not saved in project files)

    def get_duration(self):
        if self.duration is None:
            self.duration = ffprobe_duration(self.path)
        return self.duration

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
        self.title(f"Audiobook Builder {APP_VERSION}")
        self.geometry("1020x780")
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
        self.sample_rate = tk.StringVar(value=str(DEFAULT_SAMPLE_RATE))
        self.mono = tk.BooleanVar(value=True)
        self.log_queue = queue.Queue()

        self._cover_photo = None   # keep a reference so Tk doesn't garbage-collect it
        self._drag_index = None    # index currently being dragged within the listbox
        self._preview_proc = None  # running ffplay preview, if any
        self._detect_stop = threading.Event()
        self._detecting = False

        # -- Recompress tab state --
        self.recompress_source_path = tk.StringVar()
        self.recompress_bitrate = tk.StringVar(value="32k")
        self.recompress_sample_rate = tk.StringVar(value="Keep source")
        self.recompress_mono = tk.BooleanVar(value=False)
        self.recompress_source_info = None  # dict from probe_m4b(), set once a valid file is loaded
        self.recompress_log_queue = queue.Queue()

        # Shared between both tabs. Since 3.2 long books stay one file and get the Apple chapter
        # fix; ticking this brings back the old behaviour of splitting them into parts.
        self.split_long_books = tk.BooleanVar(value=False)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        chapters_tab = ttk.Frame(self.notebook)
        recompress_tab = ttk.Frame(self.notebook)
        self.notebook.add(chapters_tab, text="Build from Chapters")
        self.notebook.add(recompress_tab, text="Recompress Existing Book")

        self._build_chapters_tab(chapters_tab)
        self._build_recompress_tab(recompress_tab)

        self.sample_rate.trace_add("write", lambda *_: self._update_sample_rate_hint())
        self._update_sample_rate_hint()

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

        detect_row = ttk.Frame(left)
        detect_row.pack(fill=tk.X, pady=(6, 0))
        self.detect_btn = ttk.Button(detect_row, text="Auto-detect intros/outros",
                                     command=self._start_autodetect)
        self.detect_btn.pack(side=tk.LEFT)
        self.detect_stop_btn = ttk.Button(detect_row, text="Cancel", command=self._cancel_autodetect,
                                          state="disabled")
        self.detect_stop_btn.pack(side=tk.LEFT, padx=4)
        self.detect_status_lbl = ttk.Label(detect_row, text="", foreground="#555555")
        self.detect_status_lbl.pack(side=tk.LEFT, padx=(4, 0))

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
        intro_row = ttk.Frame(self.detail_frame)
        intro_row.grid(row=2, column=1, sticky="w", pady=(4, 0))
        self.detail_trim_intro = ttk.Entry(intro_row, width=10)
        self.detail_trim_intro.pack(side=tk.LEFT)
        self.play_start_btn = ttk.Button(intro_row, text="\u25b6 Play start", width=12,
                                         command=lambda: self._play_preview("start"))
        self.play_start_btn.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(self.detail_frame, text="Trim outro (seconds):").grid(row=3, column=0, sticky="w", pady=(4, 0))
        outro_row = ttk.Frame(self.detail_frame)
        outro_row.grid(row=3, column=1, sticky="w", pady=(4, 0))
        self.detail_trim_outro = ttk.Entry(outro_row, width=10)
        self.detail_trim_outro.pack(side=tk.LEFT)
        self.play_end_btn = ttk.Button(outro_row, text="\u25b6 Play end", width=12,
                                       command=lambda: self._play_preview("end"))
        self.play_end_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.stop_preview_btn = ttk.Button(outro_row, text="\u25a0 Stop", width=7,
                                           command=self._stop_preview)
        self.stop_preview_btn.pack(side=tk.LEFT, padx=(4, 0))
        for entry in (self.detail_trim_intro, self.detail_trim_outro):
            entry.bind("<KeyRelease>", lambda e: self._update_cut_hint())
            entry.bind("<Return>", lambda e: self._apply_detail())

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
        encode_row = ttk.Frame(book_fields)
        encode_row.grid(row=7, column=1, sticky="w", pady=(4, 0))
        ttk.Combobox(encode_row, textvariable=self.bitrate, values=["24k", "32k", "48k", "64k", "96k", "128k"],
                     width=8, state="readonly").pack(side=tk.LEFT)
        ttk.Label(encode_row, text="Sample rate (Hz):").pack(side=tk.LEFT, padx=(14, 4))
        ttk.Combobox(encode_row, textvariable=self.sample_rate, values=SAMPLE_RATE_CHOICES,
                     width=8, state="readonly").pack(side=tk.LEFT)

        self.sample_rate_hint_lbl = ttk.Label(book_fields, text="", foreground="#555555",
                                              wraplength=420, justify="left")
        self.sample_rate_hint_lbl.grid(row=8, column=0, columnspan=2, sticky="w", pady=(2, 0))

        ttk.Checkbutton(book_fields, text="Mono (recommended for spoken word)", variable=self.mono).grid(
            row=9, column=1, sticky="w", pady=(4, 0))

        # -- Cover preview panel --
        cover_preview_frame = ttk.Frame(book)
        cover_preview_frame.pack(side=tk.LEFT, padx=(12, 0), anchor="n")
        ttk.Label(cover_preview_frame, text="Preview:").pack(anchor="w")
        # A text label's width/height are counted in characters and lines (not pixels) until it
        # shows an image, so an empty one asked for ~1350 x 3960 pixels and pushed the Output box,
        # Build button and Log out of the window. Holding the label in a frame of fixed pixel size
        # keeps the preview at exactly COVER_PREVIEW_SIZE whether or not a cover is loaded.
        cover_box = tk.Frame(cover_preview_frame, width=COVER_PREVIEW_SIZE[0], height=COVER_PREVIEW_SIZE[1])
        cover_box.pack_propagate(False)
        cover_box.pack()
        self.cover_preview_lbl = tk.Label(cover_box, bg="#dddddd", text="No cover", relief="sunken")
        self.cover_preview_lbl.pack(fill=tk.BOTH, expand=True)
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
            right, text="Split long books into parts (instead of one file)",
            variable=self.split_long_books,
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
        if not check_tool("mp4chaps"):
            notes.append("- mp4chaps (mp4v2) not found: long books will be split into parts, because "
                         "the iTunes / Apple Books chapter fix needs it (install with: choco install mp4v2)")
        if not HAVE_DND:
            notes.append("- Drag-and-drop is unavailable (install with: pip install tkinterdnd2)")
        if not HAVE_PIL:
            notes.append("- Cover image preview is unavailable (install with: pip install pillow)")
        if notes:
            self._log("Note:\n" + "\n".join(notes) + "\n")

    # ---------- Sample rate ----------

    def _selected_sample_rate(self):
        try:
            return int(self.sample_rate.get())
        except ValueError:
            return DEFAULT_SAMPLE_RATE

    def _update_sample_rate_hint(self):
        rate = self._selected_sample_rate()
        text = (f"Books over ~{format_hm(hard_limit_seconds(rate))} get an automatic chapter fix "
                f"for iTunes / Apple Books.")
        self.sample_rate_hint_lbl.config(text=text)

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
        self._set_play_buttons("disabled")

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
        self._set_play_buttons("normal")
        self._update_cut_hint()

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
        self._set_play_buttons("disabled")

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

    # -- Preview: hear where a chapter will start and end --

    def _set_play_buttons(self, state):
        for b in (self.play_start_btn, self.play_end_btn):
            b.config(state=state)

    def _entry_seconds(self, entry, fallback):
        """The value typed in a trim box (even before Apply), or the saved value."""
        try:
            return max(0.0, float(entry.get().strip()))
        except ValueError:
            return fallback

    def _selected_single_chapter(self):
        sel = self.listbox.curselection()
        return self.chapters[sel[0]] if len(sel) == 1 else None

    def _update_cut_hint(self):
        ch = self._selected_single_chapter()
        if ch is None:
            return
        try:
            dur = ch.get_duration()
        except Exception:
            self.detail_hint_lbl.config(text="")
            return
        start = self._entry_seconds(self.detail_trim_intro, ch.trim_intro_seconds)
        end = dur - self._entry_seconds(self.detail_trim_outro, ch.trim_outro_seconds)
        if end - start < 0.1:
            text = f"These trims leave nothing of this {format_clock(dur)} file."
        else:
            text = (f"Chapter will play {format_clock(start)} to {format_clock(end)} "
                    f"of this {format_clock(dur)} file ({format_clock(end - start)} long).")
        self.detail_hint_lbl.config(text=text)

    def _play_preview(self, which):
        ch = self._selected_single_chapter()
        if ch is None:
            return
        if not check_tool("ffplay"):
            messagebox.showerror("ffplay not found",
                                 "The preview uses ffplay, which normally comes with ffmpeg, but it "
                                 "wasn't found on your PATH. Download an ffmpeg build that includes "
                                 "ffplay (for example the 'full' build from gyan.dev).")
            return
        try:
            dur = ch.get_duration()
        except Exception as e:
            messagebox.showerror("Couldn't read file", str(e))
            return
        start_cut = self._entry_seconds(self.detail_trim_intro, ch.trim_intro_seconds)
        end_cut = dur - self._entry_seconds(self.detail_trim_outro, ch.trim_outro_seconds)
        if end_cut - start_cut < 0.1:
            messagebox.showerror("Nothing to play", "These trims leave nothing of this file.")
            return
        if which == "start":
            begin = start_cut
            length = min(PREVIEW_SECONDS, end_cut - start_cut)
        else:
            begin = max(start_cut, end_cut - PREVIEW_SECONDS)
            length = end_cut - begin
        self._stop_preview()
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
               "-ss", f"{begin:.2f}", "-t", f"{length:.2f}", ch.path]
        kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                  "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._preview_proc = subprocess.Popen(cmd, **kwargs)
        except OSError as e:
            messagebox.showerror("Couldn't play", str(e))

    def _stop_preview(self):
        proc, self._preview_proc = self._preview_proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    # -- Auto-detect intros and outros --

    def _start_autodetect(self):
        if self._detecting:
            return
        if not HAVE_NUMPY:
            messagebox.showerror(
                "numpy needed",
                "Auto-detect needs the numpy package. Install it by running this in a "
                "Command Prompt, then restart the app:\n\n    pip install numpy")
            return
        if len(self.chapters) < 2:
            messagebox.showinfo(
                "Add more files",
                "Auto-detect works by finding the parts that sound the same in different "
                "episodes, so it needs at least 2 files.")
            return
        chapters = list(self.chapters)
        selected = [self.chapters[i] for i in self.listbox.curselection()]
        targets = selected if len(selected) >= 2 else chapters
        self._detecting = True
        self._detect_stop.clear()
        self.detect_btn.config(state="disabled")
        self.detect_stop_btn.config(state="normal")
        self._log(f"\nAuto-detect: listening to the start and end of {len(chapters)} files...")
        thread = threading.Thread(target=self._run_autodetect, args=(chapters, targets), daemon=True)
        thread.start()

    def _cancel_autodetect(self):
        self._detect_stop.set()
        self.detect_status_lbl.config(text="Cancelling...")

    def _run_autodetect(self, chapters, targets):
        def progress(text):
            self.after(0, lambda: self.detect_status_lbl.config(text=text))
        try:
            results = detect_intros_outros([c.path for c in chapters], progress=progress,
                                           should_stop=self._detect_stop.is_set)
            error = None
        except Exception as e:
            results, error = None, str(e)
        self.after(0, lambda: self._finish_autodetect(chapters, targets, results, error))

    def _finish_autodetect(self, chapters, targets, results, error):
        self._detecting = False
        self.detect_btn.config(state="normal")
        self.detect_stop_btn.config(state="disabled")
        self.detect_status_lbl.config(text="")
        if error:
            self._log(f"Auto-detect stopped: {error}")
            messagebox.showerror("Auto-detect failed", error)
            return
        if results is None:
            self._log("Auto-detect cancelled. No trims were changed.")
            return

        lines = []
        suggestions = {}
        for ch, r in zip(chapters, results):
            ch.duration = r["duration"]
            if ch not in targets:
                continue
            intro = "not found" if r["intro"] is None else f"cut {format_clock(r['intro'])}"
            outro = "not found" if r["outro"] is None else f"cut last {format_clock(r['outro'])}"
            lines.append(f"  {os.path.basename(ch.path)}: intro {intro}; outro {outro}")
            suggestions[ch] = r
        found_intro = sum(1 for r in suggestions.values() if r["intro"] is not None)
        found_outro = sum(1 for r in suggestions.values() if r["outro"] is not None)
        self._log("Auto-detect suggestions:\n" + "\n".join(lines))
        if not found_intro and not found_outro:
            messagebox.showinfo(
                "Nothing found",
                "No shared intro or outro was found in these files. That usually means the "
                "episodes don't repeat the same jingle or read, or that it differs too much "
                "between episodes. No trims were changed.")
            return
        scope = (f"the {len(targets)} selected files" if len(targets) < len(chapters)
                 else f"all {len(chapters)} files")
        msg = (f"Found an intro in {found_intro} and an outro in {found_outro} of {scope}.\n\n"
               f"Fill in these suggested trims? Files where nothing was found keep their "
               f"current trims. The full list is in the Log.\n\n"
               f"Tip: select a file and use the Play buttons to check each cut.")
        if not messagebox.askyesno("Use suggested trims?", msg):
            self._log("Suggestions not applied.")
            return
        for ch, r in suggestions.items():
            if r["intro"] is not None:
                ch.trim_intro_seconds = r["intro"]
            if r["outro"] is not None:
                ch.trim_outro_seconds = r["outro"]
        keep = list(self.listbox.curselection())
        self._refresh_listbox(keep_selection=keep)
        self._on_select()
        self._log("Suggested trims filled in.")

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
            "sample_rate": self.sample_rate.get(),
            "mono": self.mono.get(),
        }
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        messagebox.showinfo("Saved", f"Project saved to {p}")

    def _load_project(self):
        p = filedialog.askopenfilename(filetypes=[("Project files", "*.json")])
        if not p:
            return
        self._load_project_file(p)

    def _load_project_file(self, p):
        """Fill in the Build tab from a project file. Also used when another program
        (AI Narrator's "Send to Audiobook Builder") starts this one with a project file."""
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
        self.sample_rate.set(str(data.get("sample_rate", DEFAULT_SAMPLE_RATE)))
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
                if msg in ("__BUILD_SUCCESS__", "__BUILD_FAILED__"):
                    continue  # internal markers, not for display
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

        sample_rate = self._selected_sample_rate()
        if not self._should_split():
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
            plan = plan_chapter_split(estimated_durations, safe_max_part_seconds(sample_rate))
            if len(plan) > 1 and not self._confirm_split_plan(plan, estimated_durations, sample_rate):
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

    def _should_split(self):
        """Split long books only if asked to, or if the chapter fix can't run here."""
        return self.split_long_books.get() or not check_tool("mp4chaps")

    def _confirm_split_plan(self, plan, durations, sample_rate):
        """Ask before splitting a long book (used by both tabs)."""
        safe_max = safe_max_part_seconds(sample_rate)
        total_parts = len(plan)
        lines = [
            f"This book is about {format_duration(sum(durations))} long. At {sample_rate} Hz, one file "
            f"can hold about {format_hm(hard_limit_seconds(sample_rate))} before some players "
            f"(like iTunes and Apple Books) stop reading its chapters, so it will be split with "
            f"a safety margin. (Untick 'Split long books' to keep it as one file instead.)\n",
            f"It will be split into {total_parts} parts:",
        ]
        for idx, (s, e) in enumerate(plan, start=1):
            part_len = sum(durations[s:e])
            if e - s == 1:
                chapter_desc = f"Chapter {s + 1}"
                extra = "  (this chapter alone is longer than the safe limit)" if part_len > safe_max else ""
            else:
                chapter_desc = f"Chapters {s + 1}-{e}"
                extra = ""
            lines.append(f"  Part {idx}: {chapter_desc} (~{format_duration(part_len)}){extra}")
        lines.append("\nContinue with this split?")
        return messagebox.askyesno("Long book — split into parts?", "\n".join(lines))

    def _ffprobe_duration(self, path):
        return ffprobe_duration(path)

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
        sample_rate = str(self._selected_sample_rate())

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

                cmd = ["ffmpeg", "-y", *FFMPEG_QUIET]
                if ch.trim_intro_seconds > 0:
                    cmd += ["-ss", str(ch.trim_intro_seconds)]
                cmd += ["-i", ch.path]

                if ch.trim_intro_seconds > 0 or ch.trim_outro_seconds > 0:
                    total = self._ffprobe_duration(ch.path)
                    remaining = total - ch.trim_intro_seconds - ch.trim_outro_seconds
                    cmd += ["-t", str(max(0.1, remaining))]

                # -map 0:a:0 ignores embedded cover art; -rf64 auto lets a very long chapter
                # pass the 4 GB WAV size limit instead of producing a broken file.
                cmd += ["-map", "0:a:0", "-map_metadata", "-1", "-ar", sample_rate, "-ac", channels,
                        "-c:a", "pcm_s16le", "-rf64", "auto", wav_path]

                returncode, summary = run_ffmpeg(cmd)
                if returncode != 0:
                    raise RuntimeError(f"ffmpeg failed on {ch.path}:\n{summary.tail_text()[-1000:]}")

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
            cmd = ["ffmpeg", "-y", *FFMPEG_QUIET, "-f", "concat", "-safe", "0", "-i", concat_list_path,
                   "-i", chapters_meta_path]

            cover = self.cover_path.get().strip()
            has_cover = bool(cover) and os.path.isfile(cover)
            if has_cover:
                cover = prepare_cover_from_image(cover, tmp)
                cmd += ["-i", cover]

            cmd += ["-map_metadata", "1", "-map", "0:a"]
            if has_cover:
                cmd += ["-map", "2:v", "-disposition:v", "attached_pic", "-c:v", "copy"]

            cmd += ["-c:a", "aac", "-b:a", bitrate, "-ac", channels, "-ar", sample_rate]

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

            returncode, summary = run_ffmpeg(cmd)
            if returncode != 0:
                raise RuntimeError(f"Final merge failed:\n{summary.tail_text()[-1500:]}")

        # Quick look at what was actually written, the same way you would check by hand in VLC.
        try:
            out_info = probe_m4b(out_path)
        except Exception as e:
            self._log(f"(Could not re-read the finished file to check it: {e})")
            return
        expected_duration = sum(durations)
        self._log(f"Check: {len(out_info['chapters'])} chapters (expected {len(chapters)}), "
                  f"duration {format_duration(out_info['duration'])} "
                  f"(expected about {format_duration(expected_duration)}).")
        if len(out_info["chapters"]) != len(chapters) or abs(out_info["duration"] - expected_duration) > max(
                2.0, expected_duration * 0.01):
            self._log("WARNING: chapter count or duration is not what was expected. "
                      "Check this file in VLC before relying on it.")
        finish_long_file(out_path, out_info, int(sample_rate), self._log)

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

        ttk.Label(settings_box, text="Sample rate (Hz):").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.recompress_rate_combo = ttk.Combobox(
            settings_box, textvariable=self.recompress_sample_rate,
            values=["Keep source"] + SAMPLE_RATE_CHOICES, width=12, state="readonly")
        self.recompress_rate_combo.grid(row=2, column=1, sticky="w", pady=(4, 0))
        self.recompress_rate_combo.bind("<<ComboboxSelected>>", lambda e: self._update_recompress_rate_hint())

        self.recompress_rate_hint_lbl = ttk.Label(settings_box, text="", foreground="#555555",
                                                  wraplength=600, justify="left")
        self.recompress_rate_hint_lbl.grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 0))

        self.recompress_mono_check = ttk.Checkbutton(
            settings_box, text="Convert to mono (source is stereo)", variable=self.recompress_mono)
        self.recompress_mono_check.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.recompress_mono_check.grid_remove()  # only shown once we know the source is stereo

        self.recompress_btn = ttk.Button(
            frame, text="Recompress Audiobook...", command=self._start_recompress, state="disabled")
        self.recompress_btn.pack(fill=tk.X, pady=(4, 8))

        ttk.Label(frame, text="Log:").pack(anchor="w")
        self.recompress_log_text = tk.Text(frame, height=14, state="disabled", wrap="word")
        self.recompress_log_text.pack(fill=tk.BOTH, expand=True)

        ttk.Checkbutton(
            frame, text="Split long books into parts (instead of one file)",
            variable=self.split_long_books,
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
            self.recompress_rate_hint_lbl.config(text="")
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
            self.recompress_rate_hint_lbl.config(text="")
            self.recompress_btn.config(state="disabled")
            self._log_recompress(f"Could not read source file: {e}")
            return

        self.recompress_source_info = info
        self.recompress_info_format_lbl.config(text="Format: " + describe_audio(info))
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
        self._update_recompress_rate_hint()

    def _update_bitrate_warning(self):
        if not self.recompress_source_info or not self.recompress_source_info["bitrate"]:
            self.recompress_bitrate_warning_lbl.config(text="")
            return
        target = parse_bitrate_value(self.recompress_bitrate.get())
        source = self.recompress_source_info["bitrate"]
        if target >= source:
            self.recompress_bitrate_warning_lbl.config(
                text=f"⚠ {self.recompress_bitrate.get()} is not lower than the source "
                     f"(~{source // 1000}k) — this won't shrink the file."
            )
        else:
            self.recompress_bitrate_warning_lbl.config(text="")

    def _recompress_effective_rate(self):
        """The sample rate the recompressed file will have: the chosen one, or the source's own."""
        choice = self.recompress_sample_rate.get()
        if choice.isdigit():
            return int(choice)
        info = self.recompress_source_info
        return (info or {}).get("sample_rate") or DEFAULT_SAMPLE_RATE

    def _update_recompress_rate_hint(self):
        info = self.recompress_source_info
        if not info:
            self.recompress_rate_hint_lbl.config(text="")
            return
        rate = self._recompress_effective_rate()
        text = (f"Output will be {rate} Hz. Books over about {format_hm(hard_limit_seconds(rate))} "
                f"at this rate get an automatic chapter fix for iTunes / Apple Books.")
        source_rate = info.get("sample_rate") or 0
        if self.recompress_sample_rate.get().isdigit():
            if source_rate and rate > source_rate:
                text += " (The source is only " + str(source_rate) + " Hz, so a higher rate adds nothing.)"
        self.recompress_rate_hint_lbl.config(text=text)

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
        sample_rate = self._recompress_effective_rate()

        # No chapters at all means there's nothing to protect by splitting -- always a
        # single file. Otherwise, plan a split unless the user has opted out entirely.
        if not chapter_durations or not self._should_split():
            plan = [(0, len(chapter_durations))] if chapter_durations else [(0, 0)]
        else:
            plan = plan_chapter_split(chapter_durations, safe_max_part_seconds(sample_rate))
            if len(plan) > 1 and not self._confirm_split_plan(plan, chapter_durations, sample_rate):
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
                        # None if it can't be read: the parts are then made without a cover.
                        extracted_cover = extract_cover(source_path, tmp)
                        if extracted_cover is None:
                            self._log_recompress("Note: couldn't read the cover art; the parts will have none.")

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

    def _note_decoder_messages(self, summary):
        """After a recompress that looks complete: mention anything ffmpeg complained about."""
        if summary.total:
            self._log_recompress(
                f"Note: ffmpeg logged {summary.total} warning/error lines while reading the source. "
                f"Most frequent:")
            for line in summary.top_lines(3):
                self._log_recompress(line)

    def _recompress_one_split_part(self, source_path, out_path, chapter_start_idx, chapter_end_idx,
                                    part_num, total_parts, extracted_cover):
        info = self.recompress_source_info
        bitrate = self.recompress_bitrate.get()
        convert_to_mono = info["channels"] == 2 and self.recompress_mono.get()
        rate_choice = self.recompress_sample_rate.get()

        part_chapters = info["chapters"][chapter_start_idx:chapter_end_idx]
        seg_start = part_chapters[0]["start"]
        seg_end = part_chapters[-1]["end"]
        seg_duration = max(0.1, seg_end - seg_start)

        note = f"Recompressing to {bitrate}"
        if rate_choice.isdigit():
            note += f", {rate_choice} Hz"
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

            cmd = ["ffmpeg", "-y", *FFMPEG_QUIET,
                   "-ss", str(seg_start), "-t", str(seg_duration), "-i", source_path]
            audio_input_idx = 0
            next_input_idx = 1
            cover_input_idx = None
            if extracted_cover:
                cmd += ["-i", extracted_cover]
                cover_input_idx = next_input_idx
                next_input_idx += 1
            cmd += ["-i", chapters_meta_path]
            chapters_input_idx = next_input_idx

            cmd += ["-map", f"{audio_input_idx}:a:0"]
            if cover_input_idx is not None:
                cmd += ["-map", f"{cover_input_idx}:v", "-c:v", "copy", "-disposition:v", "attached_pic"]

            cmd += ["-c:a", "aac", "-b:a", bitrate]
            if rate_choice.isdigit():
                cmd += ["-ar", rate_choice]
            if convert_to_mono:
                cmd += ["-ac", "1"]

            cmd += ["-map_metadata", "0", "-map_chapters", str(chapters_input_idx)]
            cmd += ["-metadata", f"title={part_title}"]
            if source_album:
                cmd += ["-metadata", f"album={source_album}"]
            cmd += ["-metadata", f"track={part_num}/{total_parts}"]
            cmd += ["-movflags", "+faststart", out_path]

            returncode, summary = run_ffmpeg(cmd)
            if returncode != 0:
                raise RuntimeError(f"ffmpeg failed on part {part_num}:\n{summary.tail_text()[-1500:]}")

            out_info = probe_m4b(out_path)
            expected_chapters = len(part_chapters)
            out_chapters = len(out_info["chapters"])
            duration_ratio = (out_info["duration"] / seg_duration) if seg_duration > 0 else 1.0
            if duration_ratio < 0.9:
                try:
                    os.remove(out_path)
                except OSError:
                    pass
                log_path = out_path + ".ffmpeg-log.txt"
                written = write_short_output_report(
                    log_path, source_path, info, out_info["duration"], seg_duration,
                    returncode, cmd, summary)
                raise RuntimeError(short_output_message(
                    f"Part {part_num} ", out_info["duration"], seg_duration, summary, log_path, written))
            if expected_chapters == out_chapters:
                self._log_recompress(
                    f"Part {part_num}: {out_chapters} chapters, duration {format_duration(out_info['duration'])}."
                )
            else:
                self._log_recompress(
                    f"WARNING: Part {part_num} expected {expected_chapters} chapters but got "
                    f"{out_chapters}. Check this file manually before deleting the original."
                )
            self._note_decoder_messages(summary)
            finish_long_file(out_path, out_info, self._recompress_effective_rate(), self._log_recompress)

    def _recompress_audiobook(self, output_path):
        info = self.recompress_source_info
        source_path = self.recompress_source_path.get()
        bitrate = self.recompress_bitrate.get()
        convert_to_mono = info["channels"] == 2 and self.recompress_mono.get()
        rate_choice = self.recompress_sample_rate.get()

        note = f"Recompressing to {bitrate}"
        if rate_choice.isdigit():
            note += f", {rate_choice} Hz"
        if convert_to_mono:
            note += ", converting to mono"
        self._log_recompress(note + "...")

        with tempfile.TemporaryDirectory(prefix="recompress_") as tmp:
            # Never stream-copy the cover straight from the source in the same command:
            # ffmpeg 9 then stops the audio after a fraction of a second (see extract_cover).
            cover = extract_cover(source_path, tmp) if info["has_cover"] else None
            if info["has_cover"] and cover is None:
                self._log_recompress("Note: couldn't read the cover art; the new file will have none.")
            cmd = ["ffmpeg", "-y", *FFMPEG_QUIET, "-i", source_path]
            if cover:
                cmd += ["-i", cover]
            cmd += ["-map", "0:a:0"]
            if cover:
                cmd += ["-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
            cmd += ["-c:a", "aac", "-b:a", bitrate]
            if rate_choice.isdigit():
                cmd += ["-ar", rate_choice]
            if convert_to_mono:
                cmd += ["-ac", "1"]
            cmd += ["-map_metadata", "0", "-map_chapters", "0", "-movflags", "+faststart", output_path]

            returncode, summary = run_ffmpeg(cmd)
        if returncode != 0:
            raise RuntimeError(f"ffmpeg failed:\n{summary.tail_text()[-1500:]}")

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
            # finished book, and don't report success. What ffmpeg said while reading is
            # saved next to where the output would have been, since that is the only clue.
            try:
                os.remove(output_path)
            except OSError:
                pass
            log_path = output_path + ".ffmpeg-log.txt"
            written = write_short_output_report(
                log_path, source_path, info, out_info["duration"], info["duration"],
                returncode, cmd, summary)
            raise RuntimeError(short_output_message(
                "", out_info["duration"], info["duration"], summary, log_path, written).replace(
                    "only got", "Only got", 1))

        if src_chapter_count == 0:
            self._log_recompress("Source had no chapters — output is a single continuous track, as expected.")
        elif src_chapter_count == out_chapter_count and duration_diff < 2.0:
            self._log_recompress(
                f"Sanity check passed: {out_chapter_count} chapters preserved, "
                f"duration {format_duration(out_info['duration'])} "
                f"(source was {format_duration(info['duration'])})."
            )
        else:
            self._log_recompress(
                f"WARNING: chapter count or duration mismatch — source had "
                f"{src_chapter_count} chapters ({format_duration(info['duration'])}), output has "
                f"{out_chapter_count} chapters ({format_duration(out_info['duration'])}). "
                f"Check the output manually (e.g. in VLC) before deleting the original."
            )
        self._note_decoder_messages(summary)
        finish_long_file(output_path, out_info, self._recompress_effective_rate(), self._log_recompress)


def open_from_command_line(app, args):
    """Since 3.4: a project file (.json), a folder or audio files given when the program
    starts are opened in the Build tab. With nothing given it opens empty, as before."""
    if not args:
        return
    try:
        if len(args) == 1 and args[0].lower().endswith(".json"):
            app._load_project_file(args[0])
            missing = [c.path for c in app.chapters if not os.path.isfile(c.path)]
            if missing:
                messagebox.showwarning(
                    "Some chapters are missing",
                    "These chapter files weren't found:\n\n" + "\n".join(missing[:10]))
        else:
            app._add_paths(list(args))
    except Exception as e:  # never stop the program from opening
        messagebox.showerror("Couldn't open", f"Couldn't open {args[0]}:\n\n{e}")


if __name__ == "__main__":
    app = AudiobookBuilder()
    app.after(200, open_from_command_line, app, sys.argv[1:])
    app.mainloop()

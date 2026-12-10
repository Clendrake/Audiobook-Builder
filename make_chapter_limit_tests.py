#!/usr/bin/env python3
"""
Chapter-limit test books
========================
Builds four SILENT test audiobooks (4 chapters each) so you can see, in iTunes /
Apple Books on your own devices, how Apple's software treats very long files.
Nothing is uploaded anywhere; the books are just silence, and each is only ~10-20 MB.

  A  44.1 kHz, 14 h   a long book at the normal rate   (expected: chapters MISSING in Apple's apps)
  B  22.05 kHz, 14 h  same length, half the sample rate (expected: chapters show)
  C  44.1 kHz, 14 h   like A, but one header field is rewritten after encoding (the experiment)
  D  44.1 kHz, 12 h   shorter control                   (expected: chapters show)

Needs ffmpeg + ffprobe on your PATH.  Run:      python make_chapter_limit_tests.py
Output: a folder called  chapter_limit_tests  in the folder you run it from.
        (Pass a different folder name as the first argument if you like.)

The books are encoded one after another. Expect a few minutes in total (longer on a slow PC).
Heads-up on memory: on my Linux test machine ffmpeg briefly used about 5 GB of RAM while
finishing a 14-hour MP4/M4B. If your PC is short on RAM, close other programs first.
If you stop the script and run it again, books that already finished are not rebuilt.
"""
import os
import shutil
import struct
import subprocess
import sys
import time

ALBUM = "Chapter Limit Test"
CHAPTER_FRACTIONS = [0.0, 0.2143, 0.5, 0.7857, 1.0]

# Build order matters: C is made from A, so A comes first.
VARIANTS = [
    dict(key="A", rate=44100, hours=14, patch=False, name="Test A - 44.1kHz 14h"),
    dict(key="C", rate=44100, hours=14, patch=True, name="Test C - 44.1kHz 14h patched", copy_of="A"),
    dict(key="B", rate=22050, hours=14, patch=False, name="Test B - 22.05kHz 14h"),
    dict(key="D", rate=44100, hours=12, patch=False, name="Test D - 44.1kHz 12h control"),
]


# ---------- tiny MP4 helpers (just enough to find and rewrite the audio 'mdhd' box) ----------

def u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def u64(b, o):
    return struct.unpack_from(">Q", b, o)[0]


def read_moov(path):
    """Return (absolute offset of moov's payload, payload bytes)."""
    total = os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= total:
            f.seek(pos)
            head = f.read(16)
            size, kind, hdr = u32(head, 0), head[4:8], 8
            if size == 1:
                size, hdr = u64(head, 8), 16
            elif size == 0:
                size = total - pos
            if size < hdr:
                break
            if kind == b"moov":
                f.seek(pos + hdr)
                return pos + hdr, f.read(size - hdr)
            pos += size
    raise RuntimeError("No moov box found in " + path)


def child_boxes(buf, start, end):
    pos = start
    while pos + 8 <= end:
        size, kind, hdr = u32(buf, pos), buf[pos + 4:pos + 8], 8
        if size == 1:
            size, hdr = u64(buf, pos + 8), 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield kind, pos, pos + hdr, pos + size
        pos += size


def find_audio_mdhd(path):
    """Return (absolute file offset, box size, box version) of the audio track's mdhd."""
    base, moov = read_moov(path)
    for kind, _p, bstart, bend in child_boxes(moov, 0, len(moov)):
        if kind != b"trak":
            continue
        for k2, _p2, s2, e2 in child_boxes(moov, bstart, bend):
            if k2 != b"mdia":
                continue
            mdhd, handler = None, None
            for k3, p3, s3, e3 in child_boxes(moov, s2, e2):
                if k3 == b"mdhd":
                    mdhd = (base + p3, e3 - p3, moov[s3])
                elif k3 == b"hdlr":
                    handler = moov[s3 + 8:s3 + 12]
            if handler == b"soun" and mdhd:
                return mdhd
    raise RuntimeError("No audio track found in " + path)


def describe(path):
    off, size, ver = find_audio_mdhd(path)
    with open(path, "rb") as f:
        f.seek(off)
        box = f.read(size)
    if ver == 1:
        timescale, duration = u32(box, 28), u64(box, 32)
    else:
        timescale, duration = u32(box, 20), u32(box, 24)
    flag = "  (>= 2^31)" if duration >= 2 ** 31 else ""
    return (f"audio header 'mdhd' is version {ver}, timescale {timescale}, "
            f"{duration} ticks = {duration / timescale / 3600:.2f} h{flag}")


def downgrade_mdhd(path):
    """Rewrite a 64-bit (version 1) audio 'mdhd' box as a 32-bit (version 0) box, padded with a
    'free' box so every other byte offset in the file stays exactly where it was."""
    off, size, ver = find_audio_mdhd(path)
    if ver != 1 or size != 44:
        raise RuntimeError(f"Expected a 44-byte version-1 mdhd box, found version {ver}, {size} bytes. "
                           "(Your ffmpeg may already write this differently - that is useful to know!)")
    with open(path, "r+b") as f:
        f.seek(off)
        box = f.read(44)
        creation, modification = struct.unpack(">QQ", box[12:28])
        timescale, duration = u32(box, 28), u64(box, 32)
        language, predefined = box[40:42], box[42:44]
        if duration >= 2 ** 32:
            raise RuntimeError("Duration does not fit in 32 bits.")
        new_box = struct.pack(">I4sB3sIIII2s2s", 32, b"mdhd", 0, b"\0\0\0",
                              min(creation, 0xFFFFFFFF), min(modification, 0xFFFFFFFF),
                              timescale, duration, language, predefined)
        free_box = struct.pack(">I4s4s", 12, b"free", b"\0\0\0\0")
        f.seek(off)
        f.write(new_box + free_box)


# ---------- building the books ----------

def write_chapters(path, total_seconds):
    bounds = [int(round(total_seconds * frac)) * 1000 for frac in CHAPTER_FRACTIONS]
    with open(path, "w", encoding="utf-8") as f:
        f.write(";FFMETADATA1\n")
        for i in range(4):
            f.write("[CHAPTER]\nTIMEBASE=1/1000\n")
            f.write(f"START={bounds[i]}\nEND={bounds[i + 1]}\ntitle=Chapter {i + 1}\n\n")


def probe_summary(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-show_chapters", "-of", "csv=p=0", path],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    chapters = [ln for ln in lines if ln.count(",") >= 4]
    return f"ffprobe reads {len(chapters)} chapters"


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def encode_book(v, final, work):
    """Encode one silent book with ffmpeg into `final` (written to a .part file first)."""
    total = v["hours"] * 3600
    chap = os.path.join(work, f"chapters_{v['key']}.txt")
    write_chapters(chap, total)
    part = final + ".part"
    log_path = os.path.join(work, f"ffmpeg_{v['key']}.log")
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-v", "error", "-y",
           "-f", "lavfi", "-i", f"anullsrc=r={v['rate']}:cl=mono",
           "-i", chap, "-map", "0:a", "-map_metadata", "1",
           "-c:a", "aac", "-b:a", "32k", "-ac", "1", "-ar", str(v["rate"]),
           "-t", str(total),
           "-metadata", f"title={v['name']}", "-metadata", f"album={ALBUM}",
           "-metadata", "artist=Test", "-movflags", "+faststart", "-f", "ipod", part]
    started = time.time()
    with open(log_path, "w", encoding="utf-8", errors="replace") as log:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log)
        try:
            while True:
                try:
                    proc.wait(timeout=30)
                    break
                except subprocess.TimeoutExpired:
                    print(f"      ... still encoding ({clock(time.time() - started)} so far)", flush=True)
        except KeyboardInterrupt:
            proc.kill()
            proc.wait()
            if os.path.exists(part):
                os.remove(part)
            sys.exit("\nStopped. Run the script again later; finished books are kept.")
    if proc.returncode != 0:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            err = f.read()[-1500:]
        if os.path.exists(part):
            os.remove(part)
        hint = ""
        if proc.returncode in (-9, 137, 9):
            hint = "\n(The process was killed - that usually means the PC ran out of memory.)"
        sys.exit(f"ffmpeg failed for test {v['key']} (exit code {proc.returncode}):\n{err}{hint}")
    os.replace(part, final)
    return time.time() - started


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else "chapter_limit_tests"
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        sys.exit("ffmpeg / ffprobe were not found on your PATH.")
    os.makedirs(out_dir, exist_ok=True)
    work = os.path.join(out_dir, "_work")
    os.makedirs(work, exist_ok=True)

    print("Building four silent test books, one after another. Please wait...\n")
    finals = {}
    notes = {}
    for n, v in enumerate(VARIANTS, 1):
        final = os.path.join(out_dir, v["name"] + ".m4b")
        finals[v["key"]] = final
        label = f"[{n}/{len(VARIANTS)}] Test {v['key']}: {v['rate'] / 1000:g} kHz, {v['hours']} h"
        if os.path.exists(final):
            print(f"{label} - already built, keeping it")
            continue
        if v.get("copy_of"):
            source = finals[v["copy_of"]]
            print(f"{label} - copy of Test {v['copy_of']} with the audio header rewritten")
            shutil.copyfile(source, final)
            try:
                downgrade_mdhd(final)
            except RuntimeError as e:
                os.remove(final)
                notes[v["key"]] = f"SKIPPED: {e}"
                print(f"      skipped: {e}")
            continue
        print(f"{label} - encoding...", flush=True)
        took = encode_book(v, final, work)
        print(f"      done in {clock(took)}")

    print("\nResults (what YOUR ffmpeg wrote):")
    for v in VARIANTS:
        final = finals[v["key"]]
        if v["key"] in notes:
            print(f"  {v['key']}: {notes[v['key']]}")
            continue
        print(f"  {v['key']}: {os.path.basename(final)}\n      {describe(final)}\n      {probe_summary(final)}")
    shutil.rmtree(work, ignore_errors=True)

    print("\nDone. Next:")
    print(f"  1. Add the .m4b files in the '{out_dir}' folder to iTunes (they are silent).")
    print("  2. Sync them to your iPhone, or just open each one in iTunes / Apple Books.")
    print("  3. For each of A, B, C and D, note whether its 4 chapters show up.")
    print("  4. Paste the 'Results' lines above, plus what you saw, back to Claude.")


if __name__ == "__main__":
    main()

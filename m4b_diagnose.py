#!/usr/bin/env python3
"""
m4b_diagnose.py - find out WHY ffmpeg can't fully read an audiobook.

    python m4b_diagnose.py "C:\\path\\to\\book.m4b"

Read-only: nothing is modified and no audio leaves your PC. It prints a report and also
saves it as  <bookname>.diagnosis.txt  in the folder you run it from. Paste that report
to Claude.  Needs ffmpeg and ffprobe on your PATH.

What it checks:
  1. Does the file contain all the audio its own header promises? (truncated copy/download)
  2. Does ffmpeg decode the whole thing, and if not, where does it stop and what does it say?
  3. When it stops: does a fresh start just before that spot work, and do other ffmpeg
     settings get past it?

Optional:  --at SECONDS   skip the full decode and analyse around that time instead
                          (useful if you already know where the output stopped).
"""
import argparse
import json
import os
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time

REPORT = []
TWO31 = 2 ** 31


def say(text=""):
    print(text, flush=True)
    REPORT.append(text)


def hms(seconds):
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def first_line(text):
    return (text.strip().splitlines() or [""])[0]


def probe(path):
    r = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
             "-show_streams", "-show_chapters", path])
    if r.returncode != 0:
        sys.exit("ffprobe could not read this file:\n" + r.stderr[-800:])
    return json.loads(r.stdout)


# ---------- reading the MP4 sample tables (what the header PROMISES) ----------

def iter_boxes(buf, start, end):
    pos = start
    while pos + 8 <= end:
        size = struct.unpack_from(">I", buf, pos)[0]
        kind = bytes(buf[pos + 4:pos + 8])
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack_from(">Q", buf, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield kind, pos + hdr, pos + size
        pos += size


def sub(buf, start, end, kind):
    for k, s, e in iter_boxes(buf, start, end):
        if k == kind:
            return s, e
    return None


def mp4_facts(path):
    """Compare the audio track's sample tables with the file on disk. Returns a dict or None."""
    disk = os.path.getsize(path)
    moov = None
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= disk:
            f.seek(pos)
            head = f.read(16)
            size, kind, hdr = struct.unpack_from(">I", head, 0)[0], head[4:8], 8
            if size == 1:
                size, hdr = struct.unpack_from(">Q", head, 8)[0], 16
            elif size == 0:
                size = disk - pos
            if size < hdr:
                break
            if kind == b"moov":
                f.seek(pos + hdr)
                moov = f.read(min(size - hdr, disk - pos - hdr))
                break
            pos += size
    if moov is None:
        return None
    for kind, s, e in iter_boxes(moov, 0, len(moov)):
        if kind != b"trak":
            continue
        mdia = sub(moov, s, e, b"mdia")
        if not mdia:
            continue
        hdlr = sub(moov, *mdia, b"hdlr")
        if not hdlr or moov[hdlr[0] + 8:hdlr[0] + 12] != b"soun":
            continue
        mdhd = sub(moov, *mdia, b"mdhd")
        minf = sub(moov, *mdia, b"minf")
        stbl = sub(moov, *minf, b"stbl") if minf else None
        if not (mdhd and stbl):
            continue
        out = {"file_size": disk}
        ver = moov[mdhd[0]]
        if ver == 1:
            out["timescale"] = struct.unpack_from(">I", moov, mdhd[0] + 20)[0]
            out["ticks"] = struct.unpack_from(">Q", moov, mdhd[0] + 24)[0]
        else:
            out["timescale"] = struct.unpack_from(">I", moov, mdhd[0] + 12)[0]
            out["ticks"] = struct.unpack_from(">I", moov, mdhd[0] + 16)[0]
        out["mdhd_version"] = ver
        stsz, stsc = sub(moov, *stbl, b"stsz"), sub(moov, *stbl, b"stsc")
        stco, co64 = sub(moov, *stbl, b"stco"), sub(moov, *stbl, b"co64")
        if not (stsz and stsc and (stco or co64)):
            return out
        const_size, count = struct.unpack_from(">II", moov, stsz[0] + 4)
        sizes = None if const_size else list(struct.unpack_from(f">{count}I", moov, stsz[0] + 12))
        n_runs = struct.unpack_from(">I", moov, stsc[0] + 4)[0]
        runs = [struct.unpack_from(">III", moov, stsc[0] + 8 + 12 * i) for i in range(n_runs)]
        c_start, c_fmt, c_len = (stco[0], ">I", 4) if stco else (co64[0], ">Q", 8)
        n_chunks = struct.unpack_from(">I", moov, c_start + 4)[0]
        offsets = [struct.unpack_from(c_fmt, moov, c_start + 8 + c_len * i)[0] for i in range(n_chunks)]
        idx = present = data_end = 0
        run_i = 0
        for ci, off in enumerate(offsets, 1):
            while run_i + 1 < len(runs) and ci >= runs[run_i + 1][0]:
                run_i += 1
            n = runs[run_i][1]
            if sizes is None:
                chunk_bytes = n * const_size
            else:
                chunk_bytes = sum(sizes[idx:idx + n])
            end = off + chunk_bytes
            data_end = max(data_end, end)
            if end <= disk:
                present += n
            elif off < disk:
                pos_in = off
                for k in range(n):
                    sz = const_size if sizes is None else sizes[idx + k]
                    if pos_in + sz > disk:
                        break
                    pos_in += sz
                    present += 1
            idx += n
        out.update({"samples": count, "samples_present": present, "data_end": data_end})
        return out
    return None


# ---------- decoding tests ----------

def normalize(line):
    return re.sub(r"0x[0-9a-fA-F]+", "0x?", line.strip())


def decode_test(path, stream="0:a:0", ss=None, t=None, in_opts=(), copy_to=None):
    """Decode (or stream-copy to ADTS when copy_to is given) and report how much came out."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "warning", "-nostats", "-progress", "pipe:1"]
    if ss is not None:
        cmd += ["-ss", f"{ss:.3f}"]
    if t is not None:
        cmd += ["-t", f"{t:.3f}"]
    cmd += list(in_opts) + ["-i", path, "-map", stream, "-vn", "-sn", "-dn"]
    if copy_to:
        cmd += ["-c", "copy", "-f", "adts", "-y", copy_to]
    else:
        cmd += ["-f", "null", "-"]
    started = time.time()
    r = run(cmd)
    seconds = 0.0
    for ln in r.stdout.splitlines():
        if ln.startswith(("out_time_us=", "out_time_ms=")):
            val = ln.split("=", 1)[1].strip()
            if val.lstrip("-").isdigit():
                seconds = max(seconds, int(val) / 1_000_000)
    counts, order = {}, []
    for ln in r.stderr.splitlines():
        if not ln.strip():
            continue
        key = normalize(ln)
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
    return {"seconds": seconds, "messages": [(counts[k], k) for k in order],
            "returncode": r.returncode, "elapsed": time.time() - started}


def show_messages(res, limit=8):
    if not res["messages"]:
        say("    (no warnings or errors from ffmpeg)")
        return
    for count, text in sorted(res["messages"], key=lambda m: -m[0])[:limit]:
        say(f"    x{count}: {text[:200]}")
    if len(res["messages"]) > limit:
        say(f"    ... and {len(res['messages']) - limit} more distinct messages")


HINTS = [
    (r"partial file|Packet corrupt|corrupt input packet",
     "ffmpeg says the file ends before its own index says it should (an incomplete copy or "
     "download), or the index points past the data."),
    (r"is not allocated|Reserved bit set|exceeds limit|Prediction is not allowed|"
     r"Input buffer exhausted|Sample rate index|Invalid data found",
     "The AAC decoder is being handed data it cannot parse. That is what damaged data looks "
     "like - but it can also be a valid AAC variant that ffmpeg's decoder is stricter about "
     "than other players."),
    (r"SBR|sbr",
     "SBR messages point at the HE-AAC layer (used for very low bitrates)."),
]


def print_hints(messages):
    joined = "\n".join(text for _count, text in messages)
    shown = False
    for pattern, hint in HINTS:
        if re.search(pattern, joined):
            if not shown:
                say("  What the messages usually mean:")
                shown = True
            say("   - " + hint)


def packet_scan(path, around, span=30):
    start = max(0.0, around - span / 2)
    r = run(["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-read_intervals", f"{start:.3f}%+{span}",
             "-show_entries", "packet=pts_time,dts_time,duration_time,size",
             "-of", "csv=p=0", path])
    rows = []

    def num(x):
        try:
            return float(x)
        except ValueError:
            return None
    for ln in r.stdout.splitlines():
        parts = ln.split(",")
        if len(parts) >= 4:
            rows.append((num(parts[0]), num(parts[1]), num(parts[2]), num(parts[3])))
    if not rows:
        say("  Packet scan: no packets returned for that window.")
        return
    sizes = [r_[3] for r_ in rows if r_[3] is not None]
    say(f"  Packet scan {hms(start)}-{hms(start + span)}: {len(rows)} packets, "
        f"size min/median/max = {int(min(sizes))}/{int(statistics.median(sizes))}/{int(max(sizes))} bytes")
    zero = sum(1 for s in sizes if s == 0)
    dts = [r_[1] for r_ in rows if r_[1] is not None]
    backwards = sum(1 for a, b in zip(dts, dts[1:]) if b < a)
    typical = statistics.median([r_[2] for r_ in rows if r_[2]] or [0])
    gaps = sum(1 for a, b in zip(dts, dts[1:]) if typical and (b - a) > typical * 1.5)
    say(f"  Odd packets: {zero} empty, {backwards} timestamps going backwards, {gaps} timing gaps")


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("book", help="path to the .m4b / .m4a / .mp4 file")
    ap.add_argument("--at", type=float, metavar="SECONDS", help="analyse around this time instead of decoding everything")
    args = ap.parse_args()
    path = args.book
    if not os.path.isfile(path):
        sys.exit("File not found: " + path)
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        sys.exit("ffmpeg / ffprobe were not found on your PATH.")

    say("== Environment ==")
    say("  " + first_line(run(["ffmpeg", "-version"]).stdout))
    decoders = run(["ffmpeg", "-hide_banner", "-decoders"]).stdout
    names = sorted(set(re.findall(r"\b(aac\w*|libfdk_aac|libfaad\w*)\b", decoders)))
    say("  AAC decoders in this ffmpeg: " + ", ".join(names))
    say("  faad on PATH: " + ("yes" if shutil.which("faad") else "no"))

    info = probe(path)
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    duration = float(fmt.get("duration") or 0)
    say("\n== File ==")
    say(f"  container: {fmt.get('format_name')}  duration: {hms(duration)}  "
        f"size: {int(fmt.get('size', 0)) / 1e6:.1f} MB  chapters: {len(info.get('chapters', []))}")
    tags = fmt.get("tags", {}) or {}
    say(f"  encoder tag: {tags.get('encoder', '(none)')}   brand: {tags.get('major_brand', '?')}")
    audio_streams = []
    for s in streams:
        kind = s.get("codec_type")
        say(f"  stream #{s.get('index')}: {kind} {s.get('codec_name')} "
            f"profile={s.get('profile', '-')} rate={s.get('sample_rate', '-')} "
            f"ch={s.get('channels', '-')} bitrate={s.get('bit_rate', '-')} "
            f"duration={s.get('duration', '-')} time_base={s.get('time_base', '-')}")
        if kind == "audio":
            audio_streams.append(s)
    if len(audio_streams) != 1:
        say(f"  NOTE: this file has {len(audio_streams)} audio streams (most books have exactly 1).")

    say("\n== Does the file hold what its header promises? ==")
    incomplete = False
    try:
        facts = mp4_facts(path)
    except Exception as e:  # a damaged index must not stop the rest of the report
        facts = None
        say(f"  Could not read the sample tables: {e}")
    if facts and "samples" in facts:
        ticks, ts = facts["ticks"], facts["timescale"]
        say(f"  audio header 'mdhd': version {facts['mdhd_version']}, timescale {ts}, "
            f"{ticks} ticks = {hms(ticks / ts)}" + ("  (at or above 2^31)" if ticks >= TWO31 else ""))
        pct = 100 * facts["samples_present"] / max(1, facts["samples"])
        say(f"  index lists {facts['samples']} audio frames; audio data should end at byte "
            f"{facts['data_end']:,}; the file is {facts['file_size']:,} bytes")
        if facts["data_end"] > facts["file_size"]:
            incomplete = True
            say(f"  ** INCOMPLETE FILE: {facts['data_end'] - facts['file_size']:,} bytes are missing. "
                f"Only {pct:.1f}% of the frames are actually in the file "
                f"(about {hms(duration * pct / 100)} of audio). Get a complete copy of this book. **")
        else:
            say("  OK - every frame the index lists is inside the file.")
    elif facts:
        say("  (found the audio track but could not read its sample tables)")
    else:
        say("  (no 'moov' index found)")

    say("\n== Full decode test (read-only; can take a few minutes) ==")
    failing_at = None
    all_messages = []
    if args.at is not None:
        failing_at = args.at
        say(f"  (skipped: analysing around {hms(args.at)} as requested)")
    else:
        for n in range(min(len(audio_streams), 3)):
            res = decode_test(path, stream=f"0:a:{n}")
            pct = 100 * res["seconds"] / duration if duration else 0
            say(f"  audio stream {n}: decoded {hms(res['seconds'])} of {hms(duration)} "
                f"({pct:.1f}%) in {res['elapsed']:.0f}s, ffmpeg exit code {res['returncode']}")
            show_messages(res)
            if n == 0:
                all_messages = res["messages"]
                if pct < 98:
                    failing_at = res["seconds"]
        print_hints(all_messages)

    if failing_at is None:
        total = sum(c for c, _t in all_messages)
        if total:
            say(f"\nVerdict: ffmpeg reached the end of the audio, but logged {total} warning/error lines"
                "\n(listed above). Those spots will be silent or glitchy in a recompress.")
        else:
            say("\nVerdict: ffmpeg decoded the whole first audio stream with no complaints. If a"
                "\nrecompress still came out short, the cause is elsewhere (send this report plus"
                "\nthe app's log).")
    elif incomplete:
        say(f"\nVerdict: the file itself is incomplete (see above); ffmpeg stopped at {hms(failing_at)} because"
            "\nthe data ends there. A recompress can't recover audio that isn't in the file.")
    else:
        say(f"\n== Output stops around {hms(failing_at)}: looking closer ==")
        packet_scan(path, failing_at)
        start = max(0.0, failing_at - 30)
        say(f"\n  Fresh-start windows ({hms(start)} for 150 s) with different ffmpeg settings:")
        trials = [("default settings", []),
                  ("-err_detect ignore_err", ["-err_detect", "ignore_err"]),
                  ("-ignore_editlist 1", ["-ignore_editlist", "1"]),
                  ("-fflags +discardcorrupt+genpts", ["-fflags", "+discardcorrupt+genpts"]),
                  ("decoder aac_fixed", ["-c:a", "aac_fixed"])]
        if "libfdk_aac" in names:
            trials.append(("decoder libfdk_aac", ["-c:a", "libfdk_aac"]))
        for label, opts in trials:
            res = decode_test(path, ss=start, t=150, in_opts=opts)
            say(f"  - {label}: decoded {res['seconds']:.0f} s of 150")
            show_messages(res, limit=3)
        with tempfile.TemporaryDirectory(prefix="m4bdiag_") as tmp:
            adts = os.path.join(tmp, "window.aac")
            cp = decode_test(path, ss=start, t=150, copy_to=adts)
            if os.path.isfile(adts) and os.path.getsize(adts) > 0:
                res = decode_test(adts, stream="0:a:0")
                say(f"  - copied to a bare ADTS stream first, then decoded: {res['seconds']:.0f} s of 150")
                show_messages(res, limit=3)
            else:
                say("  - could not copy this window to ADTS: " + (cp["messages"][0][1] if cp["messages"] else "no output"))
        say("\nHow to read this: if a fresh-start window decodes fully, the failure depends on the"
            "\ndecoder's state (something earlier in the file); if every variant stops at the same"
            "\nspot, the audio data itself is what ffmpeg's decoder rejects.")

    out_name = os.path.basename(path) + ".diagnosis.txt"
    try:
        with open(out_name, "w", encoding="utf-8") as f:
            f.write("\n".join(REPORT) + "\n")
        say(f"\nReport saved as {os.path.abspath(out_name)}")
    except OSError as e:
        say(f"\n(Could not save the report file: {e})")


if __name__ == "__main__":
    main()

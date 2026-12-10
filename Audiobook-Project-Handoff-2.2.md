# Project Handoff: Audiobook Builder (consolidated, version 2.2)
Written 2026-11-04 at the end of the second conversation. This replaces `Audiobook-Project-Handoff.md` and `Handoff-Addendum-2.2.md` (both may be deleted once David has checked this one).

## For the next Claude: read this first
- Latest source: `audiobook_builder 2.2.py` (project doc). Companion scripts: `make_chapter_limit_tests.py`, `m4b_diagnose.py`.
- **2.2 has only been tested in a Linux sandbox** (real Tk and real ffmpeg 6.1.1 on Python 3.12, about 55 automated checks; compiled and logic-tested on real Python 3.10.20). It has NOT been run on David's Windows PC. David's last confirmed-working build is his own **2.1**.
- David's version numbering: 1.5 (end of conversation 1) -> 2.1 (conversation 2, first update, Opus support; Claude called it "1.6") -> 2.2 (this document). **Next is 2.3.**
- Two bugs (7 and 10 below) are open. Do not change code for them until David reports the test results in section 6.
- David is a teacher and hobbyist, privacy-minded (keeps things local), on Windows with Python 3.10. Do not use Python 3.12-only syntax (nested same-quote f-strings etc.).

## 1. Goal
One local program, two jobs:
1. Merge a folder of chapter audio files (mp3, opus, ogg) into a single chaptered `.m4b`, with per-chapter intro/outro trimming.
2. Re-encode an already-built `.m4b` at a lower bitrate (optionally a different sample rate), preserving chapters and metadata.
Both jobs split very long books into balanced multi-part files at chapter boundaries when needed.

## 2. Environment (David's Windows PC)
- ffmpeg and ffprobe on PATH. Python 3.10 with tkinterdnd2 and pillow installed (the app degrades gracefully without them).
- Left over from the old m4b-tool era and no longer needed: PHP, m4b-tool.phar. mp4v2 (`mp4tags`, `mp4chaps`) is installed; `mp4tags` is the safe tool for pure metadata edits (never `ffmpeg -c copy`, see bug 6). `mp4chaps` has not been tried.

## 3. Features (2.2)
**Build from Chapters tab**
- Add files by Browse or drag-and-drop (files or folders); accepted types: `.mp3 .opus .ogg`. Drag rows to reorder, Move Up/Down, Ctrl/Shift multi-select with batch trim editing.
- Per-chapter intro/outro trim (seconds) and title.
- Metadata: Series/collection (Album tag), Title (this file), Author, Composer, Year, Genre. Cover image (Browse or drag) with a fixed-size preview frame.
- Bitrate (default 32k), **Sample rate** (44100 default, 32000, 24000, 22050; a one-line hint states how long one file can be at that rate), Mono checkbox (default on).
- Save/Load Project `.json` (stores `sample_rate`; old files load as 44100). Build button with live log.
- How a build works: each source file is trimmed if needed and re-encoded (never stream-copied) to a clean metadata-free WAV at the chosen rate; each WAV's real duration is measured with ffprobe and used for chapter placement; WAVs are concatenated and encoded once to AAC with a generated FFMETADATA chapter file and all metadata embedded. After the build the app probes the result, logs a "Check:" line, and warns on mismatches or when the file is past the 2^31-sample line (see bug 10).

**Recompress Existing Book tab**
- Source via Browse or drag-and-drop; Source Info shows format (codec, profile, bitrate, channels, sample rate), duration, chapter count, size.
- Target bitrate with a warning if not lower than the source; Sample rate ("Keep source" default); Mono checkbox only for stereo sources.
- Save-As prefilled like `Book (32k).m4b`; same path as source is blocked.
- Post-build sanity check compares chapters and duration with the source. If the output is under 90% of the expected duration, the broken output is deleted, `<output>.ffmpeg-log.txt` is written, and the error lists the most frequent ffmpeg messages and points to `m4b_diagnose.py` (never a false "Done!").

**Shared: auto-split of long books**
- Threshold is counted in samples: the safe limit is 13 h of samples at 44.1 kHz (about 96% of 2^31), scaled by sample rate (13 h at 44.1k, about 17 h 55 m at 32k, 23 h 53 m at 24k, 26 h at 22.05k, 11 h 56 m at 48k). Only applies when chapters exist.
- Exact balancing algorithm: split points always at chapter boundaries, parts as equal in length as possible; a single chapter longer than the limit becomes its own part.
- Confirmation dialog shows the plan; declining writes nothing. One Save-As covers the book; parts are named ` - Part N`. Parts share Album/Author/Composer/Year/Genre/Cover; each Title gets " Part N" and a `track=N/total` tag.
- Shared, unchecked-by-default "Never split long books (not recommended)" checkbox on both tabs.

## 4. Bugs fixed (do not reintroduce)
1. Stale mp3 duration headers after `-c copy` trimming misplace chapters: always re-encode and measure real durations.
2. Stale metadata through re-encoding: `-map_metadata -1` on every intermediate step.
3. Apple Books caches stale chapters by title/filename: verify a rebuilt file in VLC/ffprobe before assuming the build is broken.
4. Shift-click range selection worked one way only: delegate plain clicks to Tk's `tk::ListboxBeginSelect`.
5. First click after regaining focus can miss Shift/Ctrl: also check live key state via ctypes `GetKeyState` on Windows.
6. A retitle-only `ffmpeg -c copy` set the cover's `timed_thumbnails` disposition, making iTunes/Explorer hang: use `mp4tags` for metadata-only edits.
8. A severely short recompress used to report false success: now deleted and reported as an error.
9. Chapter list scroll reset on every edit: save/restore the scroll fraction around rebuilds.
11. `-t` placed between two `-i` inputs attached to the wrong input: keep `-ss` and `-t` immediately before their `-i`.
12. (2.2) ffprobe output is now decoded as UTF-8 (non-ASCII chapter titles survive on Windows).
13. (2.2) An empty text `tk.Label` sizes in characters/lines, not pixels, and pushed Output/Build/Log off-window: the cover preview sits in a fixed-pixel frame.
14. (2.2) ffmpeg's stderr is never discarded when the exit code is 0 (that hid the real decoder messages in bug 7). Every run goes through `run_ffmpeg`, which keeps a bounded digest.
15. Never hard-code "13 hours": the limit is 2^31 samples, so it depends on sample rate.

## 5. Open bugs (revised understanding)
**Bug 10: no chapters in iTunes/iPhone on very long files.**
- Confirmed (atom dumps of ffmpeg-written books plus David's real-book data): ffmpeg writes the audio `mdhd` header with a 32-bit duration (version 0) and switches to a 64-bit one (version 1) once the duration in track ticks (samples, for AAC) reaches 2^31. Hours until that line: 48 kHz 12 h 25 m; 44.1 kHz 13 h 31 m; 32 kHz 18 h 38 m; 24 kHz 24 h 51 m; 22.05 kHz 27 h 03 m (m4b-tool's README states the same "27 h at 22050 Hz" limit for iPod-style files).
- Files past the line are structurally valid; ffprobe and VLC read every chapter. The earlier claim "ffmpeg corrupts chapter data" is NOT demonstrated; only the correlation with Apple apps showing no chapters is.
- Unverified: why Apple fails. H1: Apple's parser mishandles a version-1 `mdhd`. H2: it reads the duration as signed 32-bit.
- Current fix in the app: splitting (default behavior unchanged). Lower sample rates are offered but flagged "not yet confirmed on Apple devices".

**Bug 7: "The Fires of December" (third-party Backerkit m4b delivered as .mp4, made by m4b-tool 0.5.2): ffmpeg exits 0 but decodes only about 8 min of 12 h 42 m.**
- Earlier tests (editlist flags, stream copy, remux-then-reencode, seek-past-start) pointed at the decoder; resolved for that book by rebuilding from the publisher's mp3s. The cause was never pinned down because stderr was discarded (fixed in 2.2).
- Hypotheses: (a) incomplete/damaged copy (a truncated test file reproduced the exact symptom: exit 0, short output, "partial file", "Packet corrupt"); (b) ffmpeg's native AAC decoder stricter than others (FFmpeg trac #4460 closed, #2458 open: files FAAD/other decoders play but ffmpeg rejects); (c) decoder state failure after a bad frame; (d) HE-AAC/SBR signalling (m4b-tool can emit HE-AAC at 32k and under). The earlier stream-copy test reportedly worked, which argues against plain truncation, but its outcome was never written down.
- `m4b_diagnose.py` (read-only) compares the index with the real file size, runs a full decode, and if it stops early retries fresh-start windows with `-err_detect ignore_err`, `-ignore_editlist 1`, discard-corrupt, `aac_fixed`, libfdk_aac if present, and copy-to-ADTS-first. If a fresh-start window decodes, the failure is state-dependent; if every variant stops at the same spot, the data itself is rejected. It saves `<book>.diagnosis.txt`.
- Deliberately not built: chunked decoding with a fresh decoder per chunk (only helps if state-dependent). Untested ideas if the data is rejected: another decoder (faad, or VLC convert-to-WAV) then ffmpeg encode, or get the publisher's mp3s.
- The original file's whereabouts are unknown; the diagnostic has not been run on it.

## 6. Pending experiments and how to act on them
`make_chapter_limit_tests.py` builds four silent 4-chapter books with David's own ffmpeg (one at a time; ffmpeg used about 5 GB RAM briefly in the sandbox, unknown on Windows) and prints what his ffmpeg wrote. David adds them to iTunes/iPhone and reports which show chapters:
| Book | What it is | Chapters SHOW means | Chapters MISSING means |
|---|---|---|---|
| A | 44.1 kHz, 14 h | (not expected) | reproduces the bug |
| D | 44.1 kHz, 12 h | expected control | something else is wrong |
| B | 22.05 kHz, 14 h | a lower sample rate really avoids it: drop the "not confirmed" note, consider suggesting 22.05k for books up to about 27 h instead of splitting | not only the sample count; splitting is the only fix |
| C | A with `mdhd` rewritten as version 0 (padded with a `free` box so no offsets move) | H1: add an optional post-build header patch (logic in `downgrade_mdhd`), good to about 2^32 samples | H2 or the sample count itself: only fewer samples per file works |
If A unexpectedly shows chapters, the whole theory needs rethinking (deeper investigation worthwhile). Also pending: run `m4b_diagnose.py` on the original Fires of December file if it still exists, and have David try 2.2 on his PC (one build, one recompress; watch the window layout and the sample-rate row).

## 7. How to verify changes
- Real-GUI test: Xvfb plus Python 3.12 with tkinter, driving the real app against real ffmpeg (builds from mp3/opus, 22050 build, split build, project save/load, stereo recompress, shortfall handling, planner limits, log digest). Stand-alone Python 3.10 (Tk 9.0) crashes at startup under Xvfb, so use 3.12 for GUI runs; check 3.10 by compiling and by a non-window logic test (`uv python install 3.10` fetches it).
- Long-file muxer behavior can be memory-hungry (see section 6); build long test files one at a time.

## 8. Workflow for a new book
1. Build tab: put the chapter files in a folder, add them, reorder/trim/title, fill metadata and cover, choose bitrate (and sample rate if needed), Build; confirm the split plan if prompted.
2. Recompress tab: load an `.m4b`, check Source Info, pick a lower bitrate, Recompress; confirm any split plan.
3. Verify chapters in VLC or `ffprobe -show_chapters` before syncing to a phone.

## 9. Sources
[m4b-tool README](https://github.com/sandreas/m4b-tool), [FFmpeg trac #4460](https://trac.ffmpeg.org/ticket/4460), [FFmpeg trac #2458](https://trac.ffmpeg.org/ticket/2458).

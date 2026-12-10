# Audiobook Builder — Developer Handoff

Dec 9, 2026 · @David

## What the program does

Audiobook Builder is a single-file Python/Tkinter desktop app that runs locally on David's Windows PC and drives ffmpeg to make chaptered `.m4b` audiobooks. It has two tabs, and both split very long books into balanced parts at chapter boundaries.

**Build from Chapters** merges a folder of chapter files (`.mp3`, `.opus`, `.ogg`) into one `.m4b`:

1. Each source file is trimmed (per-chapter intro/outro seconds) and re-encoded to a clean, metadata-free 16-bit WAV at the chosen sample rate. It is never stream-copied.
2. Each WAV's real duration is measured with ffprobe and used to place chapter marks.
3. The WAVs are concatenated (concat demuxer) and encoded once to AAC, with a generated FFMETADATA chapter file, tags and cover embedded, `-movflags +faststart`.
4. The result is probed; a "Check:" line is logged, with warnings on chapter/duration mismatch or when the file passes 2^31 samples.

UI features: drag-and-drop files and folders, drag-to-reorder, Ctrl/Shift multi-select with batch trim editing, per-chapter titles, Series (Album), Title, Author, Composer, Year, Genre, cover image with preview, bitrate (default 32k), sample rate (44100 default, 32000, 24000, 22050), mono (default on), Save/Load Project `.json`.

**Recompress Existing Book** re-encodes an existing `.m4b`/`.m4a` at a lower bitrate (optionally a new sample rate or mono), keeping chapters, tags and cover. Source Info shows codec, profile, bitrate, channels, sample rate, duration, chapter count and size. If the output is under 90% of the expected length, the output is deleted, `<output>.ffmpeg-log.txt` is written, and an error is shown instead of "Done!".

**Auto-split (both tabs):** the safe limit is 13 h of samples at 44.1 kHz (about 96% of 2^31 samples), scaled by sample rate. Split points are always chapter boundaries, chosen by an exact min-max dynamic program; a chapter longer than the limit becomes its own part. A dialog shows the plan first; parts are named `  - Part N `, share Album/Author/Composer/Year/Genre/Cover, and get " Part N" in the title plus a `track=N/total` tag. A "Never split long books (not recommended)" checkbox overrides this.

**Environment:** Windows, Python 3.10 (no 3.12-only syntax such as nested same-quote f-strings), ffmpeg and ffprobe on PATH, `tkinterdnd2` and `pillow` (optional; the app degrades without them). mp4v2 (`mp4tags`, `mp4chaps`) is installed; PHP and m4b-tool are leftovers from the old workflow. The owner keeps everything local and uses his own version numbers.

## Latest version of each script

The latest app is version 2.2, stored in the "Audiobook Builder" Claude project; it has never run on David's PC, and his last confirmed-working build is 2.1. The working copies live on David's Windows desktop, not in the project.

| Script | Latest file (project path) | Version | Tested where |
| --- | --- | --- | --- |
| Main app | `audiobook_builder 2.2.py` (an identical copy is at `claude/audiobook_builder 2.2.py`) | 2.2 (`APP_VERSION = "2.2"`) | Linux sandbox only: Python 3.12 + Tk + ffmpeg 6.1.1, about 55 automated checks; compiled and logic-tested on Python 3.10.20 |
| Last known-good app | `audiobook_builder 2.1.py` on David's PC (not stored in the project) | 2.1 | David's PC: a real Opus book under 13 h; chapters showed in VLC and iTunes |
| Chapter-limit test pack | `claude/make_chapter_limit_tests.py` | 2.2-era, only version | Sandbox only; not yet run by David |
| Decoder diagnostic | `claude/m4b_diagnose.py` | 2.2-era, only version | Sandbox only (on a deliberately truncated file); never run on the real failing book |
| Handoff notes | `Audiobook-Project-Handoff-2.2.md` (copy at `claude/Audiobook-Project-Handoff-2.2.md`) | 2.2 | Supersedes `claude/Handoff-Addendum-2.2.md` |

Version history: 1.5 (first conversation) → 2.1 (Opus/Ogg input) → 2.2 (sample-rate option, stderr capture, layout fix). The project instructions now say the next version is **3.1**; the older handoff text says 2.3, so use 3.1.

## Known bugs and limitations

Two bugs are open and both are blocked on tests David has not yet run; a third problem ("larger books and recompress still misbehave") was reported in December 2026 without recorded details.

### Bug 10: no chapters in iTunes / Apple Books on very long files

- **Symptom:** a single `.m4b` longer than about 13 h 31 m at 44.1 kHz shows no chapters at all in iTunes or on the iPhone. VLC and `ffprobe -show_chapters` read every chapter. First seen on 3 of 5 Pokemon "Origin of Species" arc books.
- **Error messages:** none from ffmpeg (exit 0, valid file). The app itself logs: `WARNING: this file is H:MM:SS long at N Hz, past the ... one file can hold before ffmpeg has to switch to a 64-bit track header. VLC will show its chapters, but iTunes / Apple Books probably will not.`
- **What is confirmed:** the threshold is 2^31 samples, not a time. At that point ffmpeg writes the audio track's `mdhd` header as version 1 (64-bit duration) instead of version 0. The hour limits are 12 h 25 m at 48 kHz, 13 h 31 m at 44.1 kHz, 18 h 38 m at 32 kHz, 24 h 51 m at 24 kHz and 27 h 03 m at 22.05 kHz. The file is structurally valid.
- **What is not confirmed:** why Apple fails. H1: Apple mishandles a version-1 `mdhd`. H2: Apple reads the duration as signed 32-bit, so anything at or past 2^31 breaks.
- **Current workaround:** auto-split at 13 h of 44.1 kHz samples. Lower sample rates are offered but flagged in the UI as "not yet confirmed on Apple devices".

### Bug 7: recompress silently decodes only part of a book

- **Symptom:** recompressing "The Fires of December" (a Backerkit download delivered as `.mp4`, renamed `.m4b`, written by m4b-tool 0.5.2) produced about 8 minutes of a 12 h 42 m book. ffmpeg exited 0; the original plays fully in VLC.
- **Error messages:** before 2.2, none were seen because stderr was discarded on exit 0. In 2.2 the app shows: `Only got H:MM:SS of audio out of an expected H:MM:SS. ffmpeg stopped reading this file's audio early...` plus the five most frequent ffmpeg messages, and saves `<output>.ffmpeg-log.txt`. A deliberately truncated sandbox file produced `partial file` and `Packet corrupt`; `channel element X.Y is not allocated` is a candidate message, not yet seen on the real book.
- **Hypotheses:** (a) damaged or incomplete copy; (b) ffmpeg's native AAC decoder is stricter than others (FFmpeg trac #4460, #2458); (c) decoder state fails after one bad frame; (d) HE-AAC/SBR signalling, which m4b-tool can emit at 32k and under.
- **Status:** worked around for that book by rebuilding from the publisher's mp3s. The original file's location is unknown, so the cause is still unknown. Whether other books fail is unknown.

### Reported December 2026, no details recorded

David reports that the app handles simple merges but "frequently has problems with larger books and with re-encoding existing .m4b files to lower bitrate", and that several chat-based patch attempts did not fix it. No error text, book names or version numbers were recorded for these, and it is unclear whether they happened on 2.1 or 2.2. The first job for the new developer is to reproduce them on David's PC and capture the log.

### Limitations found by reading the 2.2 code (unverified on Windows)

- **UI freeze before large builds:** `_start_build` runs ffprobe on every chapter on the Tk main thread to plan the split, so a 60+ chapter book can show "Not Responding" for a while.
- **Temp disk use:** step 1 writes uncompressed WAVs to the system temp folder, about 4 GB for 13 h of mono 44.1 kHz audio (8 GB stereo). A full `C:` drive or a slow temp folder would break or stall big builds.
- **WAV 4 GB ceiling:** a single chapter longer than about 6 h 45 m stereo (13 h 30 m mono) at 44.1 kHz exceeds the RIFF size field; ffmpeg's WAV output is not written as RF64 here.
- **Unhandled ffprobe failure:** `_ffprobe_duration` does `float(result.stdout.strip())` with no error check, so an unreadable file surfaces as `could not convert string to float: ''`.
- **Step 1 bypasses `run_ffmpeg`:** per-chapter conversions use `subprocess.run(capture_output=True)` without `FFMPEG_QUIET`, so all stderr is held in memory and decoder warnings are not digested.
- **Recompress of a long book with no chapters** is never split, so it can cross 2^31 samples; only the warning applies.

### Fixed bugs (do not reintroduce)

| # | Problem | Fix |
| --- | --- | --- |
| 1 | `-c copy` trimming left stale mp3 duration headers, misplacing chapters | Always re-encode; measure real WAV durations |
| 2 | Old metadata leaked through re-encoding | `-map_metadata -1` on every intermediate step |
| 3 | Apple Books caches stale chapters by title/filename | Verify in VLC/ffprobe before blaming a build |
| 4 | Shift-click range selection worked in one direction only | Plain clicks call Tk's `tk::ListboxBeginSelect` |
| 5 | First click after refocus missed Shift/Ctrl | Also check `GetKeyState` via ctypes on Windows |
| 6 | Retitling with `ffmpeg -c copy` set the cover's `timed_thumbnails` disposition; iTunes/Explorer hung | Use `mp4tags` for metadata-only edits |
| 8 | A far-too-short recompress reported "Done!" | Output deleted, error shown |
| 9 | Chapter list jumped to top after each edit | Save/restore scroll position |
| 11 | `-t` between two `-i` inputs applied to the wrong input | Keep `-ss`/`-t` directly before their `-i` |
| 12 | Non-ASCII chapter titles garbled on Windows | Decode ffprobe output as UTF-8 |
| 13 | Empty cover `tk.Label` sized in characters pushed Output/Build/Log off-window | Fixed-pixel frame around the preview |
| 14 | ffmpeg stderr discarded on exit 0 | All final encodes go through `run_ffmpeg` |
| 15 | "13 hours" hard-coded | Limit is computed from 2^31 samples and the sample rate |

## Fixes tried and why they didn't work

No attempt has fixed either open bug at its root; what works today are workarounds (splitting, and rebuilding from the publisher's mp3s).

| Bug | What was tried | Result | Why it fell short |
| --- | --- | --- | --- |
| 10 | Checked whether Apple Books was showing cached chapters | Chapters still missing | Not the cause |
| 10 | Checked the date tag, the cover's `timed_thumbnails` disposition; checked chapter titles for bad characters | Chapters still missing | Not the cause |
| 10 | Truncation copy to test a pure duration threshold | Bug did not reproduce | Ruled out at the time; why a truncated copy behaved differently from a real rebuild was never explained. Superseded by the subset rebuilds |
| 10 | David rebuilt Arc 2 in chapter-count subsets | Short subsets showed chapters, long ones didn't | Located the threshold (about 13 h 31 m at 44.1 kHz) but not a fix |
| 10 | Original explanation: "ffmpeg corrupts chapter data past 2^31" | Withdrawn in 2.2 | Atom dumps show the file is valid; only Apple's reading fails |
| 10 | Auto-split at chapter boundaries (shipped) | Works as a workaround | Forces multi-part books; not a single-file fix |
| 10 | Lower sample-rate option (shipped in 2.2) | Untested on Apple | Raises the limit only if Apple's limit really is the sample count (test book B) |
| 7 | `-ignore_editlist 1` / editlist flags | Still about 8 minutes | Edit list was not the cause |
| 7 | Stream copy of the audio (`-c copy`) | Reported fine, outcome never written down | Copying does not decode, so it can't show a decoder failure |
| 7 | Remux to a new container, then re-encode | Still short | Container is not the cause; points at the AAC data or decoder |
| 7 | Seek past the failure point (`-ss` before `-i`) and decode from there | Still failed | Pointed at the decoder; exact results were not written down |
| 7 | 2.2: treat <90% output as failure, keep stderr, write `.ffmpeg-log.txt` | Shipped | Detects and explains the failure; does not recover the audio |
| 7 | Rebuild from the publisher's per-chapter mp3s | Worked for that book | Only possible when the publisher supplies separate files |

Patches to the larger-book and recompress problems reported in December 2026 were attempted in chat, but what each tried and what happened was not recorded.

## Ideas not yet tried

The first two ideas are already scripted and only need David's hardware; the rest are unbuilt.

**For bug 10 (Apple chapter limit)**

- **Run the four test books** from `make_chapter_limit_tests.py` (needs about 5 GB free RAM; builds one book at a time) and act on the result:

| Book | What it is | If chapters show | If chapters are missing |
| --- | --- | --- | --- |
| A | 44.1 kHz, 14 h | Theory is wrong; investigate further | Reproduces the bug (expected) |
| B | 22.05 kHz, 14 h | Lower rates work: drop the "not confirmed" note; offer 22.05k for books up to about 27 h instead of splitting | Limit isn't just sample count; splitting is the only fix |
| C | Book A with `mdhd` rewritten as version 0 (padded with a `free` box, no offsets moved) | H1 is right: add an optional post-build header patch (`downgrade_mdhd` in the test script), good to about 2^32 samples | H2 or sample count itself: only fewer samples per file works |
| D | 44.1 kHz, 12 h (control) | Expected | Something else is wrong |

- **Write chapters with `mp4chaps`** (mp4v2, already installed) after the encode, a different code path from ffmpeg's chapter writer.
- **Try a newer ffmpeg build** in case upstream changed how it writes long tracks.

**For bug 7 (short decode)**

- **Run `m4b_diagnose.py`** on the original Fires of December file if it still exists. It compares the index with the real file size, runs a full decode, and if that stops early retries fresh-start windows with `-err_detect ignore_err`, `-ignore_editlist 1`, discard-corrupt, `aac_fixed`, libfdk\_aac (if present) and copy-to-ADTS-first. It writes `<book>.diagnosis.txt`. If a fresh window decodes, the failure is state-dependent; if every variant stops at the same spot, the data itself is rejected.
- **Chunked decoding with a fresh decoder per chunk:** deliberately not built; only worth it if the diagnostic shows a state-dependent failure.
- **Decode with another decoder** (faad, or VLC's convert-to-WAV), then encode that WAV with ffmpeg: for files whose data ffmpeg's native decoder rejects.

**For the general larger-book problems (from reading the code)**

- Move the pre-build ffprobe pass onto the worker thread.
- Write intermediates as FLAC or use `-rf64 auto` to avoid the WAV 4 GB ceiling, and let the user pick the temp folder or check free space first.
- Route the per-chapter step through `run_ffmpeg` and add error handling to `_ffprobe_duration`.
- Split chapterless long books in the Recompress tab by time, or at least ask.

## Suggested next steps

Get real Windows evidence before changing code: every open question depends on output from David's PC.

1. Run 2.2 on David's PC: one Build and one Recompress. Check the window layout and the sample-rate row, and save both logs.
2. Reproduce the December "larger books / recompress" failures on 2.2 and capture the exact log text, book length, chapter count and source format.
3. Run `make_chapter_limit_tests.py` and record what iTunes/iPhone show for books A–D; act on the table above.
4. Run `m4b_diagnose.py` on the Fires of December original, if it can be found.
5. Then fix, numbering the next release 3.1.

**Testing tips:** GUI tests ran on Linux under Xvfb with Python 3.12 (standalone Python 3.10 with Tk 9.0 crashes at startup there); check 3.10 compatibility by compiling and with non-window logic tests (`uv python install 3.10`). ffmpeg 6.1.1's muxer peaked near 5 GB RAM finishing a 14 h file, so build long test files one at a time. Always confirm chapters with VLC or `ffprobe -show_chapters` before syncing to a phone.

**Sources:** [m4b-tool README](https://github.com/sandreas/m4b-tool) (27 h at 22050 Hz limit; HE-AAC notes) · [FFmpeg trac #4460](https://trac.ffmpeg.org/ticket/4460) · [FFmpeg trac #2458](https://trac.ffmpeg.org/ticket/2458) · project files `Audiobook-Project-Handoff-2.2.md`, `claude/Handoff-Addendum-2.2.md`, `audiobook_builder 2.2.py`.

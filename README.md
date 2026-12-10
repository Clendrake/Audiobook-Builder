# Audiobook Builder

A Windows desktop program (Python + Tkinter, driving ffmpeg) with two jobs:

1. **Build from Chapters:** merge a folder of chapter files (`.mp3`, `.opus`, `.ogg`) into one chaptered `.m4b`.
2. **Recompress Existing Book:** re-encode an `.m4b` at a lower bitrate to save space, keeping chapters, tags and cover.

Run it with `python "audiobook_builder 3.1.py"`. Needs ffmpeg/ffprobe on PATH; `pip install tkinterdnd2 pillow` adds drag-and-drop and the cover preview.

Audio files and cover images are never stored here (see `.gitignore`).

## Version 3.1 (December 2026)

Tested on David's PC (Windows 11, Python 3.10.6, ffmpeg 9.0.1) with real books.

**Main fix: recompressing a book with cover art failed.** When the cover was copied straight out of the source
`.m4b` in the same ffmpeg command, ffmpeg 9 stopped encoding the audio after a fraction of a second but still
reported success. Sword of Destiny came out as 0.19 seconds out of 12 h 34 m, and 2.2 then reported
"Only got 0:00:00 of audio", which wrongly blamed the book file. 3.1 saves the cover to its own image first and
adds it back as a separate input.

Other changes:
- WebP, GIF and BMP covers are converted to JPEG (ffmpeg refused WebP/GIF, and BMP covers don't show in iTunes).
- Only the first audio track and first cover are used, so books with extra tracks or images don't trip it up.
- Very long single chapters (over about 13 h mono / 6 h 45 m stereo) no longer hit the 4 GB WAV limit.
- An unreadable chapter file now gives a clear message naming the file instead of `could not convert string to float`.
- Chapter conversion messages go through the same quiet, memory-safe log as the rest.
- A harmless ffmpeg message ("timescale not set") is no longer reported as a warning.

Test results with 3.1:

| Test | Result |
| --- | --- |
| Recompress Sword of Destiny (12 h 34 m, 56 chapters) to 32k mono | Full length, 56 chapters, cover kept; 720 MB to 197 MB, 6.5 min |
| Recompress The Last Wish (10 h 18 m, 65 chapters) to 32k mono | Full length, 65 chapters; 591 MB to 162 MB, 5 min |
| Build Pokemon Arc 2 (19 mp3s, 14 h 50 m) with a WebP cover | Split into 2 parts, all chapters, cover shown, 8 min |
| Build Pokemon Arc 3 (18 mp3s, 20 h 12 m) as one file | All 18 chapters; warns about the Apple chapter limit as designed |
| Recompress that 20 h file to 24k mono | Split into 2 parts (10 h 20 m + 9 h 52 m), all chapters and cover |
| Same Sword of Destiny recompress with 2.2 | Fails after 2 s with "Only got 0:00:00 of audio" (the old bug) |

Still open (see the handoff notes): why Apple apps show no chapters past 2^31 samples (bug 10), and the one
downloaded book that only decoded 8 minutes (bug 7; the file is gone).

## Files

- `audiobook_builder 3.1.py`: current version.
- `audiobook_builder 2.2.py`, `audiobook_builder 2.1.py`: earlier versions, kept for reference.
- `m4b_diagnose.py`, `make_chapter_limit_tests.py`: helper scripts from version 2.2.
- `Audiobook-Project-Handoff-2.2.md`, `Audiobook Builder — Developer Handoff.md`: background notes and bug history.

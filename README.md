# Audiobook Builder

A Windows desktop program (Python + Tkinter, driving ffmpeg) with two jobs:

1. **Build from Chapters:** merge a folder of chapter files (`.mp3`, `.opus`, `.ogg`) into one chaptered `.m4b`.
2. **Recompress Existing Book:** re-encode an `.m4b` at a lower bitrate to save space, keeping chapters, tags and cover.

Current version: **3.5** (also shown in the window title). Open it from the Start menu pin, or run `python audiobook_builder.py`. Needs ffmpeg/ffprobe on PATH (plus ffplay, which comes with ffmpeg, for the Play buttons), and mp4chaps (mp4v2) for long books; `pip install tkinterdnd2 pillow numpy` adds drag-and-drop, the cover preview and intro/outro auto-detect.

Audio files and cover images are never stored here (see `.gitignore`).

## Updating without breaking the shortcut

David's Start menu pin opens `audiobook_builder.py` in this folder, so that file is never renamed or moved. For each new version:

1. Check that `Old versions` has a numbered copy of the current program. If not, copy it there first.
2. Make the changes in `audiobook_builder.py` and raise `APP_VERSION`, which sets the number in the window title.
3. When it's finished, copy it to `Old versions/audiobook_builder X.Y.py`.
4. Update this README, then check that the program still opens from the shortcut.

To go back to an older version, copy its contents over `audiobook_builder.py`, keeping that file name.

## Version 3.5 (December 2026)

**Main change: drag and drop works again from the Start menu pin and from AI Narrator.** Nothing had been removed.
David's PC has two Pythons, and Windows was opening the program in 3.11, which lacks `tkinterdnd2` and `numpy`, so
drag and drop and intro/outro auto-detect were switched off. The first line of `audiobook_builder.py` now asks for
Python 3.10, which has all the packages. If 3.10 is ever uninstalled, change that line to the Python that replaces it
and install the packages there.

## Version 3.4 (December 2026)

**Main change: AI Narrator can send a book here.** In AI Narrator, Book > Send to Audiobook Builder opens this
program with the book's chapter MP3s, chapter names, book title and a save spot (the book's Finished folder)
already filled in. Add a cover or author if you like and press Build. Everything else works as in 3.3.

- When the program is started with a project file (`.json`), a folder or audio files, it opens them in the
  Build from Chapters tab. Started from the Start menu pin, it opens empty as before.
- Tested on David's PC: the four finished Aerti chapters opened in order with their names, and the window title
  showed 3.4.

## Version 3.3 (December 2026)

**Main change: help with trimming intros and outros.** Building, recompressing and the long-book chapter fix work as in 3.2.

- **Auto-detect intros/outros** compares the start and end of the files, finds the parts they share, and suggests trims. It asks before filling them in. Needs at least 2 files and numpy.
- **Play start / Play end** plays up to 8 seconds from where the selected chapter will begin or before it will end.
- A line under the trim boxes shows where the chapter will start and end, and its length. Enter in a trim box applies it.

Check suggested cuts with the Play buttons before building: if speech runs straight into or out of a jingle, a cut can
take up to about 2 seconds of it.

Not yet tested: auto-detect on real files on Windows. See `Audiobook Builder 3.3 notes.md` for the tests on made-up
episodes and the limits.

## Version 3.2 (December 2026)

**Main change: long books keep their chapters in iTunes and on iPhone as one file.** Before, any book over about
13 h 31 m at 44.1 kHz lost all its chapters in Apple's apps (bug 10), so the app split it into parts.
Testing with silent 14 h books on David's PC and iPhone found the real cause: ffmpeg stores the chapter list in the
same fine time units as the audio, and on a long book that number gets too big for Apple's apps. 3.2 rewrites the
chapter list with mp4chaps in milliseconds after the build, and corrects one length value that mp4chaps gets wrong
(without that, iTunes showed a 14 h book as 617 h). The fix works on a copy and only replaces the book if chapters,
titles, length and cover all check out.

- Long books now stay one file by default. A "Split long books into parts" checkbox brings back splitting.
- If mp4chaps isn't installed, the app splits long books as before and says why.

| Test (iTunes 12.13 on PC; iPhone Books app) | Chapters |
| --- | --- |
| 14 h, 44.1 kHz, as 3.1 built it | Missing (1 chapter on iPhone) |
| Same, with only the audio header patched | Missing |
| 14 h at 22.05 kHz | Shown |
| 12 h control | Shown |
| 14 h split into two 7 h parts (same album) | Shown; iPhone joins them into one book |
| 14 h, 44.1 kHz with the 3.2 fix | Shown, correct length, seeking works |
| Pokemon Arc 2 (19 mp3s, 14 h 50 m, cover) built by 3.2 as one file | Shown in iTunes, correct length and chapter at 13 h 53 m; 9 min build |

Not yet tested: Arc 2 on the iPhone, and recompressing a long book with the fix.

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

Still open (see the handoff notes): the one downloaded book that only decoded 8 minutes (bug 7; the file is gone).
Bug 10 (Apple chapters on long books) is fixed in 3.2.

## Files

- `audiobook_builder.py`: the current version. The Start menu pin opens this file, so its name and place stay the same.
- `Old versions/`: a numbered copy of every version (2.1, 2.2, 3.1, 3.2, 3.3, 3.4, 3.5).
- `Audiobook Builder.ico`: a copy of the app's icon.
- `Audiobook Builder 3.3 notes.md`: what 3.3 added, how it was tested, and its limits.
- `m4b_diagnose.py`, `make_chapter_limit_tests.py`: helper scripts from version 2.2.
- `Audiobook-Project-Handoff-2.2.md`, `Audiobook Builder — Developer Handoff.md`: background notes and bug history.

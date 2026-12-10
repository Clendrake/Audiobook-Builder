# Project Handoff: Audiobook Creation Tool (Update)

## Goal
Two related jobs, both handled by one program:
1. Take a folder of separate chapter mp3s and merge them into a single
   chaptered `.m4b` audiobook, with intro/outro trimming per chapter.
2. Take an *already-built* `.m4b` (from this tool, or downloaded/ripped
   from elsewhere) and re-encode it at a lower bitrate to shrink the file,
   while preserving its chapters and metadata exactly.

Both jobs now also handle a real, confirmed ffmpeg limitation with very
long single files by automatically splitting into balanced multi-part
files at chapter boundaries when needed (see below).

## Current status: working, two-tab interface
`audiobook_builder.py` is a single Python/Tkinter GUI file covering both
jobs as two tabs: **"Build from Chapters"** and **"Recompress Existing
Book."** Both have been built, tested (including automated tests run
against real ffmpeg output, not just eyeballed), and used successfully on
real audiobooks. This is the finished, current tool — no need to rebuild
from scratch in a new conversation; keep revising this file.

## Environment (Windows PC)
- **ffmpeg** and **ffprobe** — on PATH, used for everything.
- **tkinterdnd2** and **pillow** — confirmed already installed (Python
  3.10, under `AppData\Local\Programs\Python\Python310\Lib\site-packages`).
  These enable real drag-and-drop and a JPEG cover-image preview. The app
  degrades gracefully (features quietly disable) if either is ever
  missing, but on this PC both are present, so the full experience applies.
- **mp4v2** (`mp4tags`, `mp4chaps`) — installed via Chocolatey, left over
  from the old m4b-tool era. `mp4tags` was used directly once for careful
  metadata editing during debugging (see bugs below). `mp4chaps` has
  **not** been tried yet but is a plausible alternative worth exploring if
  the chapter-overflow bug (below) ever needs a different fix path, since
  it writes chapters via completely different code than ffmpeg.
- PHP, m4b-tool.phar, and the old m4b-tool-based workflow are fully
  superseded and no longer needed, but still left in place.

## Tab 1: Build from Chapters
Turns a folder of chapter mp3s into one chaptered `.m4b`.

Features:
- Add files via **Browse or drag-and-drop** (files or whole folders) onto
  the chapter list; **drag rows within the list to reorder** them, plus
  Move Up/Down buttons; **Ctrl/Shift-click for multi-select**, with a
  batch-edit panel for setting trim values across many chapters at once
  (e.g. "these 15 chapters all have the same 6-second outro").
- Per-chapter **independent intro and outro trim** (seconds).
- Book metadata: **Series/collection title** (maps to the Album tag, so a
  book stays grouped with its parts in iTunes), **Title** (this file's own
  title), Author, Composer, Year, Genre.
- **Cover image**: Browse or drag-and-drop, with a live thumbnail preview.
- Bitrate dropdown (default 32k) and mono checkbox (default on).
- Save Project / Load Project (`.json`) to pause and resume a book.
- Build button with a live log. Editing a chapter's title/trim in a long
  (60+ chapter) list **no longer resets scroll position** to the top.

### How a normal build works internally
1. Each source mp3 is trimmed (if needed) and **re-encoded** (never
   stream-copied) to a clean, metadata-stripped WAV.
2. Each WAV's *actual* duration is measured fresh via ffprobe (never
   trusted from a calculation) and used for chapter placement.
3. All WAVs are concatenated and encoded once to AAC in the final `.m4b`,
   with a generated FFMETADATA chapters file supplying chapter markers,
   and cover art / all metadata fields embedded via `-metadata` flags.

## Tab 2: Recompress Existing Book
Given an existing `.m4b`/`.m4a`, re-encodes just the audio at a lower
bitrate while leaving everything else — chapters, cover, all metadata —
untouched.

Features:
- Source file via Browse or drag-and-drop.
- **Source Info** panel (read-only): format/bitrate/channels, duration,
  chapter count (or "none in this file"), file size.
- Bitrate dropdown with an inline warning if the chosen bitrate isn't
  actually lower than the source's.
- Mono checkbox, shown only when the source is stereo.
- Clicking Recompress opens a Save-As dialog prefilled with a name like
  `Book (32k).m4b`; picking the same path as the source is blocked.
- A post-build sanity check compares chapter count/duration against the
  source and logs a clear pass/warning/failure result.
- **If the output comes out severely short** (ffmpeg's decoder silently
  failing to read the source's audio fully — see the Fires of December
  bug below) the broken output file is **deleted automatically** and a
  plain-language error is shown instead of a false "Done!"

## Shared feature: auto-split for long books
Both tabs now detect when a book/source is long enough to risk the
chapter-corruption bug described below, and handle it the same way:

- A safe threshold of **13 hours** (a safety margin under the real
  ~13h31m limit) triggers splitting, *only* when chapters actually exist
  (a chapterless book/source is never split — nothing to protect).
- The split uses an **exact balancing algorithm**: it finds the split
  points, always at chapter boundaries, that make every part as close to
  equal in length as possible — not just "cut at 13 hours" and not just
  "split by chapter count" (a few very long chapters at the end correctly
  push fewer chapters into that part to keep durations balanced).
- A single chapter longer than the safe threshold on its own becomes its
  own standalone part; the chapters before and after it are each treated
  as independent groups and split further only if *they* need it.
- Before building, a **confirmation dialog** shows the planned part
  breakdown (chapter ranges and lengths) and requires an explicit
  yes/no; declining aborts the build entirely with nothing written.
- A single Save-As/output choice still covers the whole book — part files
  are auto-named by appending ` - Part 1`, ` - Part 2`, etc.
- Split parts share **identical** Album/Author/Composer/Year/Genre/Cover
  across every part (so iTunes groups them as one book); each part's own
  **Title gets " Part N" appended**, and a `track=N/total` tag is set —
  modeled directly on a real, officially-published multi-part example of
  one of David's own books, shown via screenshot.
- A shared, **unchecked-by-default** "Never split long books (not
  recommended)" checkbox exists on both tabs (same variable, so toggling
  it in either tab affects both), tucked at the bottom of the UI since
  it's expected to be rarely used.

## Bugs already diagnosed and fixed — do not reintroduce
1. **Stale mp3 duration headers.** Trimming with `-c copy` leaves a stale
   duration header even though the audio is shorter, misplacing chapters
   by the trimmed amount (compounding across files). Fixed by always
   re-encoding and measuring real output durations, never headers.
2. **Stale metadata carried through re-encoding.** `-map_metadata -1` is
   required on every intermediate step.
3. **Apple Books app caching stale chapters by title/filename**, showing
   old broken timestamps even after a corrected file is re-synced.
   Verifying a rebuilt file via VLC/ffprobe before assuming the *build*
   is broken saves debugging time — this looked identical to a real bug
   once already.
4. **Shift-click range selection only worked in one direction.** Caused by
   a custom click handler that managed the visible selection by hand but
   never updated Tk's internal "last clicked" tracking used for Shift-click
   ranges. Fixed by delegating plain clicks to Tk's own
   `tk::ListboxBeginSelect` procedure instead of hand-rolling it.
5. **First click after the window regains focus from another app can miss
   a held Shift/Ctrl key** — a real, documented Tk/Windows quirk (Tk's own
   modifier-key tracking can be stale for that first click). Mitigated by
   also checking the live OS key state via `ctypes`/`GetKeyState` on
   Windows, with a safe no-op fallback on other platforms.
6. **A retitle-only `ffmpeg -c copy` accidentally set a cover image's
   `timed_thumbnails` disposition flag**, which caused iTunes and Windows
   Explorer to hang/freeze when touching that specific file. Confirmed via
   direct comparison that none of the original files had this flag — it
   was introduced by an imperfect test command, not a real file property.
   `mp4tags` (edits tags without touching streams at all) is the safer
   tool for pure metadata edits going forward, not `ffmpeg -c copy`.
7. **"The Fires of December" (third-party Kickstarter/Backerkit `.m4b`,
   originally delivered as `.mp4`) failed to recompress**: ffmpeg reported
   success but the output was only ~8 minutes of a 12h42m book. Extensive
   diagnosis (editlist flags, pure stream-copy test, remux-then-reencode
   test, seek-past-start test — all run directly via ffmpeg, bypassing the
   app, to confirm it wasn't a bug in our code) narrowed this to ffmpeg's
   AAC **decoder** being unable to fully read this specific file's audio
   content, unrelated to its container/chapters/timestamps — likely tied
   to the file being produced by third-party tool `m4b-tool 0.5.2` rather
   than a major publisher's encoder. Resolved for that specific book by
   rebuilding from the publisher's separately-provided mp3 chapter files
   instead. **This is a decoder limitation with certain source files, not
   something fixable in our code** — if it recurs, rebuilding from an
   mp3/alternate source is the practical fix, not further ffmpeg-flag
   chasing.
8. **A severe recompress failure (bug 7's shape) used to report false
   success.** Fixed: the post-build sanity check now treats a severely
   short output (<90% of expected duration) as an outright failure —
   deletes the broken file and shows a clear error instead of a soft
   warning.
9. **Chapter list scroll position reset to the top on every edit** in long
   (60+ chapter) lists, because rebuilding the listbox widget resets its
   scroll as a side effect. Fixed by saving/restoring the scroll fraction
   around each rebuild.
10. **Real cause of "3 of 5 fresh builds show no chapters in iTunes/iPhone,
    despite VLC/ffprobe reading them fine"**: a confirmed, documented
    ffmpeg bug — a 32-bit sample-count overflow in ffmpeg's own MOV/MP4
    writer (matching a real ffmpeg bug report at exactly `2^31`) that
    silently corrupts chapter data once a single file's audio exceeds
    roughly **13 hours 31 minutes** at 44100 Hz. Below that line, fine;
    above it, Apple's strict parser refuses to read any chapters at all,
    while lenient tools (VLC, ffprobe) still can. Ruled out several other
    theories first (Apple caching, a date metadata tag, a `timed_thumbnails`
    flag, mangled chapter-title characters) before this one, which fit
    every data point — both diagnostic tests and David's own from-scratch
    chapter-count rebuild tests — with zero exceptions. **This is why the
    auto-split feature above exists**; it is the practical, verified fix.
11. **An ffmpeg argument-ordering bug in the new split-recompress code**:
    `-t <duration>` was placed *between* two `-i` inputs, so ffmpeg silently
    attached it to the wrong (later) input instead of the intended audio
    input, making Part 1 of a split ignore its trim entirely. Fixed by
    keeping `-ss` and `-t` grouped together immediately before the `-i`
    they apply to.

## Known open questions / things to watch
- The Fires of December-style decoder failure (bug 7) could recur on other
  third-party-packaged files. If it starts happening often, it may be
  worth trying a newer ffmpeg build, or the untried `mp4chaps` alternative
  mentioned above — but for now the practical answer is "rebuild from an
  alternate source if this happens," not deeper ffmpeg debugging.
- The auto-split feature has been tested thoroughly with short synthetic
  audio standing in for hours-long books (via a lowered test threshold) and
  with real ffmpeg runs, but has **not yet been exercised on an actual
  13+ hour real book** or verified end-to-end in real iTunes/iPhone syncing.
  The next genuinely long book built or recompressed is the real-world test.

## Workflow for a new book (current, recommended approach)
1. **Build tab**: put a book's mp3 chapter files in their own folder, add
   them, reorder/trim/title as needed, fill in book metadata and cover,
   choose bitrate, and Build. If the book is long, confirm the split plan
   when prompted.
2. **Recompress tab**: to shrink an existing `.m4b`, load it, check the
   Source Info panel, pick a bitrate genuinely lower than the source's,
   and Recompress. Confirm the split plan if prompted for a long book.
3. Either way, verify chapters in VLC (or `ffprobe -show_chapters`) before
   syncing to a phone/player — cheap insurance given the project's history.

## Where things stand right now
Both tabs are feature-complete and tested for everything built so far.
The immediate next real-world tests, whenever they come up naturally, are:
(a) building or recompressing an actual 13+ hour book to see the auto-split
trigger for real, and (b) syncing a split multi-part book to an iPhone via
iTunes to confirm it groups correctly as one book with ordered parts, the
way the real Arc 2 reference example does.

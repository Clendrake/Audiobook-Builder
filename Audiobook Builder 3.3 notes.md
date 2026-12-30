# Audiobook Builder 3.3 (Dec 30, 2026)

Built on version 3.2 (Dec 11, 2026, from GitHub Clendrake/Audiobook-Builder). Everything in 3.2 works as before.

## New
- **Auto-detect intros/outros** button (under the chapter list). Listens to the first and last 5 minutes of every file,
  finds the stretches that sound alike between episodes (the shared jingle or read), and suggests trims just after the
  intro and just before the outro, placed in the pause before the first / after the last word. Asks before filling
  them in. Files where nothing is found keep their current trims. With 2+ rows selected, only those get suggestions.
- **Play start / Play end / Stop** next to the trim boxes. Plays 8 seconds from where the chapter will start, or the last
  8 seconds before where it will end, using whatever is typed in the boxes (no need to press Apply first).
- A line under the trim boxes shows where the chapter will play from and to, and its length.
- Press Enter in a trim box to apply it.

## Needs
- `pip install numpy` for auto-detect (the rest of the app runs without it).
- ffplay for the preview (comes with ffmpeg).

## Tested (Linux test machine, synthetic podcast episodes)
- 6 episodes (~4 min) and 12 episodes (~10 min) with a shared intro jingle, a spoken outro plus jingle, an episode with
  no intro, one with no outro, one where the host talks over the jingle, one with a different pre-roll before the
  intro, and an identical ad 2 minutes in on every third episode: all 36 cut points correct to within 0.2 s, and no
  false cuts. About 3.5 s per 10-minute file.
- Build with the suggested trims: 6 chapters, correct lengths.

## Limits
- Needs at least 2 files. An intro must start within the first 90 s; an outro must end within the last 2 minutes.
- A spoken line that changes every episode (e.g. "This is episode 12") isn't shared, so it may stay in. Use Play start.

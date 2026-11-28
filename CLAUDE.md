# clip-machine — how Claude runs it

Long video in → vertical 1080×1920 Shorts with word-pop captions out.
Python does transcription, cutting, framing, captions. **You (Claude) pick the moments.**

## The loop (or just run `/clip <file or URL>`)

Use the venv for everything: `.venv/bin/python clip.py …` (ffmpeg/ffprobe are in `bin/`).

0. **Dashboard** — `.venv/bin/python dashboard.py` (background) → http://localhost:8765.
   Live tab: read-only view of `work/<name>/status.json`, `transcript.txt`, `clips.json`, `plan.md` and `out/<name>/*.mp4`.
   Plan & Upload tab: the user drops reference files into `inspiration/` (+ `inspiration/notes.md`) and long videos into `uploads/`.
   `/clip` with no argument uses the newest file in `uploads/`.

1. **Transcribe**
   `python clip.py transcribe "<path or URL>" --name <short-name>`
   → `work/<name>/transcript.txt` (timestamped lines) + `transcript.json` (word timings)

2. **Read the brief** — `brief.md` holds the current campaign's rules. Read it first, every time.
   Respect: allowed length, banned topics/words, required tags/mentions, anything they say not to clip.

2b. **Plan** — `.venv/bin/python clip.py plan work/<name>` lists `inspiration/` and prints ACTIVE recipes.
   Read brief.md, notes.md, images/text in inspiration/. **Don't open reel videos/frames**: the local extract agent
   (`extract.py`, zero tokens) already turned them into recipes + `styles/<id>.json`. Write `work/<name>/plan.md`
   (under 15 lines): what to hunt for, hook styles to copy, topics to favor/avoid. Pick with this plan in mind.
   Render with `--style <id>` (or per-clip `"style"` in clips.json) to use a reel's look.

3. **Pick moments** — first run `.venv/bin/python clip.py pick work/<name> --target N` (tells the dashboard).
   Write clips.json one clip at a time (rewrite the whole valid array after each pick) so picks appear live.
   Read ALL of `transcript.txt` (in chunks if long). Choose clips (default 5, or what the brief asks).
   A good clip:
   - **Opens on the hook.** First line grabs on its own: a bold claim, a number, a question, conflict. Never start on "so", "um", "and", "yeah", or mid-thought.
   - **Stands alone.** A stranger scrolling understands it with zero context.
   - **Ends on the payoff.** Punchline, answer, or a line that lands. Never mid-sentence.
   - **Length:** 25–55s unless the brief says otherwise.
   - Rank by: money/numbers, strong opinion or controversy, story with a turn, emotion, quotable one-liner.
   - No two clips from the same 60 seconds.

   Write `work/<name>/clips.json`:
   ```json
   [
     {"id": 1, "start": "00:41:12.0", "end": "00:41:58.5",
      "title": "Short YouTube title, under 70 chars",
      "hook": "2.8s on-screen text, under 8 words",
      "why": "one line: why this will hold attention"}
   ]
   ```
   Times come straight from transcript.txt. The renderer snaps to word boundaries, so ±0.5s is fine.
   Set `"hook": ""` if the brief bans text overlays.

4. **Render**
   `python clip.py render work/<name>`  (options: `--only 2,4`, `--mode face|blur|center`)
   → `out/<name>/NN_title.mp4` + `out/<name>/review.md`

5. **Self-check** — for each clip, pull a frame at 1s and at the middle
   (`ffmpeg -ss 1 -i out/<name>/01_x.mp4 -frames:v 1 /tmp/f.png`) and look at it:
   is the speaker in frame, captions readable, hook not covering a face?
   Fix with `--mode blur` for screen-share/wide shots, re-render just that id.

6. **Stop.** Report the clips in a table (id, title, length, why). A human checks every clip
   against the brief before anything is posted or submitted. Never post or submit yourself.

## Dashboard CLIP IT + Shorts upload
- **CLIP IT** (link bar / upload rows): `dashboard.py` runs `clip.py transcribe` itself, then starts `claude -p` headless
  on `work/<name>` with a fixed tool allowlist (`CLIP_TOOLS`). Logs: `logs/<name>.transcribe.log`, `logs/<name>.claude.jsonl`.
  When started this way nobody can answer questions: decide and keep going. Still never post or upload anything.
- **UPLOAD TO SHORTS** (`youtube.py`): the human presses it after ticking "I watched this clip". Never call the upload
  endpoint yourself. Secrets live in `youtube/` (git-ignored); per-run records in `out/<name>/youtube.json`.

## Framing modes
- `face` (default): tracks the biggest face, hard-cuts between speakers like a podcast edit. Falls back to blur if no steady face.
- `blur`: whole frame fit to width over a blurred copy — for screen recordings, slides, wide shots.
- `center`: plain center crop.
- `split` (**preview**, never the default): gameplay on top, auto-found facecam below, for 16:9 stream VODs with a cam overlay.
  Falls back to `face` when no steady facecam is found. Comes from "Use as template" on a split-screen reel, or `--mode split`.

## Reel extract agent (local, 0 tokens)
`extract.py <reel file or URL>` → `inspiration/.extract/<id>/facts.json`: cuts and pacing, speech (local Whisper),
on-screen hook and caption text (Apple Vision OCR), caption colours, size and position, closest font from `fonts/`.
`extract.py apply <id> similar,font,template [--font NAME]` → `styles/<id>.json` (+ `recipe.json` when similar).
The dashboard's Reels panel runs both. Font = closest match from bundled fonts, never the exact file.

## Style
Edit `config.json`: caption font/size/colors, highlight color, words per chunk, hook overlay on/off, whisper model.

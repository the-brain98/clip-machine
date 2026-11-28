---
description: Turn a long video into vertical captioned Shorts
argument-hint: [video path or URL] [number of clips]
---

Run the full clip-machine loop from CLAUDE.md on: $ARGUMENTS

If the arguments include `--style <id>`, render every clip with that preset from `styles/` (pass `--style <id>` to `clip.py render`).

If no video was given, use the newest video in `uploads/` (files dropped on the dashboard's Plan & Upload tab). If uploads/ is empty too, ask for a path or URL.

Always run the script with the project venv: `.venv/bin/python clip.py ...` (ffmpeg/ffprobe live in `bin/`; clip.py adds them to PATH itself).

0. Start the live dashboard in the background (Bash `run_in_background`): `.venv/bin/python dashboard.py`.
   It prints its URL (default http://localhost:8765; if it's already running it says so and exits). Tell the user the URL.
1. Transcribe it (pick a short --name from the video). Run it in the background if the video is long; the dashboard shows progress.
2. **Plan.** Run `.venv/bin/python clip.py plan work/<name>`. It lists everything in `inspiration/` and prints any
   ACTIVE "create similar" recipes. Those are one-line JSON summaries the local extract agent already made from reels.
   **Save tokens: use the recipes as-is. Never open reel videos or their frames** (unless the user asks).
   Read brief.md, `inspiration/notes.md`, images and text/PDF files in inspiration/.
   With active recipes, copy their hook formula, target length and opening style when picking.
   Write `work/<name>/plan.md`: a short plan in plain words, covering what moments to hunt for, hook styles to copy,
   topics to favor or avoid, and how the inspiration shaped it. Keep it under 15 lines. The dashboard shows it.
   If inspiration/ is empty, write the plan from the brief alone.
3. Run `.venv/bin/python clip.py pick work/<name> --target <N>` (N = number of clips you'll pick), then read the whole transcript with the plan in mind.
4. Write clips.json **one clip at a time**: after choosing each moment, rewrite the full file as a valid JSON array with every clip so far.
   The dashboard shows each pick as soon as it lands. 5 clips unless a number was given or the brief says otherwise.
5. Render (`--style <recipe style>` when one recipe is active. A recipe with layout "split-screen (preview)" renders gameplay on top
   and an auto-found facecam below; it's experimental, so check those frames closely and re-render with `--mode face` if the cam crop is wrong.
   With several recipes active, set `"style"` per clip in clips.json
   to the recipe each clip imitates), then self-check a frame from each clip and fix framing if needed.
6. Finish with a table: id, title, length, hook, why. Do not post or submit anything.

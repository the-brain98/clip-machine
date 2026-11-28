# clip-machine

**Put a long video in and get vertical YouTube Shorts / Reels / TikToks out, with the best moments picked by AI.**

You give it a podcast, a stream VOD or a YouTube link. It:

1. **Transcribes the video on your Mac.** Whisper runs locally, so there's no upload and no transcription bill.
2. **Has Claude read the whole transcript** and pick the moments most likely to hold attention: a strong hook, a clear payoff, and something a stranger can follow with no context.
3. **Cuts each moment into a 1080×1920 vertical clip.** It follows the speaker's face, adds word-by-word "pop" captions and puts a hook title at the top.
4. **Shows everything live on a dashboard.** When you're happy with a clip, you can upload it to YouTube Shorts from there.

No API key needed. The AI part runs through **Claude Code on a regular $20/month Claude Pro subscription**. Everything else (transcription, cutting, face tracking, captions) runs locally for free.

> Mac only for now. The reel-style extractor uses Apple's on-device text recognition.

---

## One-time setup (Mac)

You only do this once. Open the **Terminal** app and paste each command.

### 1. Install Homebrew (if you don't have it)
Homebrew is the standard Mac installer for developer tools.
```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```
When it finishes, it prints two "Next steps" commands. Run those too.

### 2. Install Python, ffmpeg and git
```bash
brew install python ffmpeg git
```
- **Python** runs the scripts.
- **ffmpeg** cuts and encodes the video.
- **git** downloads this project.

### 3. Install Claude Code
You need a Claude Pro (or Max) subscription.
```bash
curl -fsSL https://claude.ai/install.sh | bash
```
Then run `claude` once and sign in with your Claude account.

### 4. Download this project
```bash
cd ~/Downloads
git clone https://github.com/the-brain98/clip-machine.git
cd clip-machine
```

### 5. Install the Python packages
This creates a private Python environment inside the folder (`.venv`) so nothing touches the rest of your Mac.
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

That's it. The first time you transcribe, it downloads the Whisper speech model (about 500 MB). After that, it works offline.

> **ffmpeg note:** the scripts look in the project's `bin/` folder first, then your normal PATH. The Homebrew ffmpeg from step 2 just works. If you'd rather use a standalone ffmpeg build, drop `ffmpeg` and `ffprobe` into `bin/`.

---

## Making clips with `/clip`

1. Open the project in Claude Code:
   ```bash
   cd ~/Downloads/clip-machine
   claude
   ```
2. *(Optional)* Edit **`brief.md`** with the rules for whatever you're clipping: allowed length, banned topics, required tags and so on. Claude reads it before every run. The example in there is a Twitch clipping campaign.
3. Type:
   ```
   /clip https://www.youtube.com/watch?v=VIDEO_ID
   ```
   You can also pass a file on your Mac (`/clip ~/Movies/podcast.mp4`), choose how many clips you want (`/clip <link> 8`), or type just `/clip` to use the newest video you dropped on the dashboard.

Claude then starts the dashboard, transcribes the video, writes a short plan, picks the moments, renders the clips and checks a frame from each one. It finishes with a table: title, length, hook, and why it picked each one.

Your clips land in **`out/<name>/`** with a `review.md` checklist. **Watch every clip yourself before posting.** Claude never posts anything on its own.

> Speed: on an M-series Mac, a 1-hour video takes roughly 5–15 minutes to transcribe. For faster transcription (slightly less accurate), set `"whisper_model": "base.en"` in `config.json`.

---

## The dashboard

`/clip` starts it automatically. To open it yourself:
```bash
.venv/bin/python dashboard.py
```
Then go to **http://localhost:8765** in your browser.

### Live run tab
This tab shows the current run as it happens:
- The three stages (**transcribe → pick → render**), each with a progress bar.
- The transcript appearing as it's written, with picked moments highlighted.
- A card for each clip the moment Claude picks it (title, hook, why).
- A player for each finished clip, so you can watch it right there.

You can also skip the terminal entirely. Paste a video link into the bar at the top and hit **CLIP IT**. The dashboard transcribes it, then runs Claude Code in the background to do the rest. **STOP** cancels a run, and **SHOW CLAUDE'S REPORT** shows the final table.

### Plan & Upload tab
This tab is where you feed it material:
1. **Inspiration:** drop screenshots, scripts or links to clips you like, and type ideas into the notes box. Claude reads all of it when it plans a run, and the plan shows up here.
2. **Long-form video:** drop a long video or VOD here. It's saved to `uploads/`, and running `/clip` with no link uses the newest one.
3. **Reels → extract:** drop a short-form reel (a file, or an Instagram/TikTok/YouTube link) whose style you want to copy. A local helper watches it and pulls out the hook text, caption colors, position and the closest matching font. It doesn't use your Claude quota. Click **APPLY** and your next clips copy that look. If Instagram blocks a link, download the reel and drop the `.mp4` on its card.

---

## Connecting YouTube (optional)

This lets you upload a finished clip to YouTube Shorts straight from the dashboard. You set it up once.

1. Go to **https://console.cloud.google.com** and create a new project, for example "clip-machine".
2. **Turn on the YouTube API:** APIs & Services → Library → search **YouTube Data API v3** → **Enable**.
3. **Set up the consent screen** (Google Auth Platform / OAuth consent screen):
   - App type: **External**. Give it a name and enter your email.
   - Under **Audience → Test users**, **add the Google account that owns your YouTube channel.**
     If you skip this, sign-in fails with *"Access blocked: … has not completed the Google verification process"*.
4. **Create the login key:** Clients (Credentials) → **Create client** → type **Desktop app** → download the JSON file.
5. Rename that file to **`client_secret.json`** and move it into the **`youtube/`** folder inside clip-machine (create the folder if it doesn't exist).
6. In the dashboard, press **UPLOAD TO SHORTS** on any clip, then **CONNECT YOUTUBE**, and sign in.

After that, each upload goes like this: edit the title and description, choose public/unlisted/private, tick **"I watched this clip"**, then upload.

Good to know:
- Uploads from a new, unverified Google project start as **private**. Switch them to public in YouTube Studio.
- Google's default quota allows about **6 uploads a day**.
- `youtube/` holds your keys and is **git-ignored**, so it never gets committed. Never share those files.

---

## Customizing the look

Edit `config.json` to change caption font, size, colors, the highlight color, words per caption chunk, and the hook overlay. Framing modes (pass `--mode` when rendering):

| mode | use it for |
|---|---|
| `face` (default) | Podcasts and talking heads. Follows the biggest face and cuts between speakers. |
| `blur` | Screen recordings, slides and wide shots. The full frame sits over a blurred copy of itself. |
| `center` | A plain center crop. |
| `split` (preview) | Stream VODs: gameplay on top, facecam below. |

Prefer to drive it by hand? The step-by-step manual loop is in [`CLAUDE.md`](CLAUDE.md).

---

## What's in the folder

| path | what it is |
|---|---|
| `clip.py` | Transcribe, plan, pick and render commands |
| `dashboard.py`, `dashboard/` | The local web dashboard |
| `extract.py` | Local reel-style extractor |
| `youtube.py` | YouTube Shorts uploader |
| `CLAUDE.md`, `.claude/commands/clip.md` | Instructions Claude follows for `/clip` |
| `brief.md` | Your campaign rules (edit this) |
| `config.json` | Caption and render style |
| `fonts/` | Caption fonts (Google Fonts, open licenses) |
| `work/`, `out/`, `uploads/`, `inspiration/`, `logs/` | Created as you use it. Git-ignored. |

## License

MIT. See [LICENSE](LICENSE). The bundled fonts keep their own open licenses (SIL Open Font License / Apache 2.0).

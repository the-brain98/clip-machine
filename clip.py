#!/usr/bin/env python3
"""clip-machine — long video in, vertical captioned Shorts out.

  python clip.py transcribe <video path or URL> [--name NAME]
  python clip.py render work/NAME [--only 1,3] [--mode face|blur|center]

Claude Code sits between the two steps: it reads work/NAME/transcript.txt
(+ brief.md) and writes work/NAME/clips.json. See CLAUDE.md.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Use the bundled ffmpeg/ffprobe in ./bin and this venv's tools (yt-dlp) first.
os.environ["PATH"] = os.pathsep.join(
    [str(ROOT / "bin"), str(Path(sys.executable).parent), os.environ.get("PATH", "")])
CONFIG = json.loads((ROOT / "config.json").read_text())
CURRENT_WORK = None  # set by each command so errors land in status.json


# ---------- helpers ----------

def sh(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def write_status(work, reset=False, **kw):
    """Live progress for the dashboard: work/<name>/status.json (atomic write)."""
    p = work / "status.json"
    cur = {}
    if not reset:
        try:
            cur = json.loads(p.read_text())
        except Exception:
            cur = {}
    cur.update(kw)
    cur["updated"] = time.time()
    tmp = p.with_name(".status.tmp")
    tmp.write_text(json.dumps(cur))
    os.replace(tmp, p)


def run_ffmpeg_progress(cmd, dur, on_progress):
    """Run ffmpeg, calling on_progress(0..1) about twice a second."""
    proc = subprocess.Popen([cmd[0], "-progress", "pipe:1", "-nostats"] + cmd[1:],
                            stdout=subprocess.PIPE, text=True)
    last = 0.0
    for line in proc.stdout:
        if line.startswith("out_time_us="):
            v = line.split("=", 1)[1].strip()
            if v.isdigit() and time.time() - last > 0.5:
                last = time.time()
                on_progress(min(1.0, int(v) / 1e6 / max(dur, 0.01)))
    if proc.wait() != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd)


def probe(path):
    out = sh(["ffprobe", "-v", "error", "-select_streams", "v:0",
              "-show_entries", "stream=width,height,r_frame_rate",
              "-show_entries", "format=duration", "-of", "json", str(path)],
             capture_output=True, text=True).stdout
    j = json.loads(out)
    s = j["streams"][0]
    n, d = s["r_frame_rate"].split("/")
    return int(s["width"]), int(s["height"]), float(n) / float(d), float(j["format"]["duration"])


def fmt_ts(t):
    h, m, s = int(t // 3600), int(t % 3600 // 60), t % 60
    return f"{h:02d}:{m:02d}:{s:04.1f}"


def parse_ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(p) for p in str(v).strip().split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def slug(text, n=40):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n].strip("-") or "clip"


# ---------- step 1: transcribe ----------

def transcribe_wav(wav):
    """Whisper on a 16 kHz mono WAV → lazy generator of segments (with word timings).
    Feeds samples directly: faster-whisper's own decoder (PyAV) breaks with newer av releases."""
    import wave
    import numpy as np
    from faster_whisper import WhisperModel
    model = WhisperModel(CONFIG["whisper_model"], device="auto", compute_type="int8")
    with wave.open(str(wav), "rb") as wf:
        audio = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(audio, word_timestamps=True, vad_filter=True,
                                   language=CONFIG.get("language") or None)
    return segments


def cmd_transcribe(args):
    src = args.source
    name = args.name or (slug(Path(src).stem) if not src.startswith("http") else None)
    if not name:
        name = "video"
    work = ROOT / "work" / name
    work.mkdir(parents=True, exist_ok=True)
    global CURRENT_WORK
    CURRENT_WORK = work
    # Fresh run: move the previous run's picks aside so the dashboard starts clean.
    for f in ("transcript.json", "transcript.txt"):
        (work / f).unlink(missing_ok=True)
    if (work / "clips.json").exists():
        os.replace(work / "clips.json", work / "clips.prev.json")
    write_status(work, reset=True, stage="download", progress=0.0, started=time.time(),
                 source=src, message="Preparing video")

    if src.startswith("http"):
        if not shutil.which("yt-dlp"):
            sys.exit("yt-dlp not installed: pip install yt-dlp")
        video = work / "source.mp4"
        if not video.exists():
            print("[1/3] downloading…")
            write_status(work, message="Downloading video")
            sh(["yt-dlp", "--no-playlist", "-f", "bv*[height<=1080]+ba/b[height<=1080]",
                "--merge-output-format", "mp4", "-o", str(video), src])
    else:
        video = Path(src).expanduser().resolve()
        if not video.exists():
            sys.exit(f"not found: {video}")

    w, h, fps, dur = probe(video)
    (work / "meta.json").write_text(json.dumps(
        {"source": str(video), "width": w, "height": h, "fps": fps, "duration": dur}, indent=2))

    wav = work / "audio.wav"
    print(f"[2/3] extracting audio ({fmt_ts(dur)})…")
    write_status(work, stage="audio", message="Extracting audio", duration=dur)
    sh(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])

    print(f"[3/3] transcribing with whisper '{CONFIG['whisper_model']}' (first run downloads the model)…")
    write_status(work, stage="transcribe", message=f"Loading Whisper {CONFIG['whisper_model']}")
    segments = transcribe_wav(wav)
    write_status(work, message="Transcribing")
    segs = []
    # transcript.txt is written line by line so the dashboard can stream it.
    with open(work / "transcript.txt", "w") as txt:
        for seg in segments:
            words = [{"s": round(wd.start, 2), "e": round(wd.end, 2), "w": wd.word.strip()}
                     for wd in (seg.words or []) if wd.word.strip()]
            segs.append({"start": round(seg.start, 2), "end": round(seg.end, 2),
                         "text": seg.text.strip(), "words": words})
            txt.write(f"[{fmt_ts(seg.start)}] {seg.text.strip()}\n")
            txt.flush()
            write_status(work, progress=min(1.0, seg.end / max(dur, 0.01)),
                         message=f"{fmt_ts(seg.end)} / {fmt_ts(dur)}")
            print(f"  {fmt_ts(seg.end)} / {fmt_ts(dur)}", end="\r")
    (work / "transcript.json").write_text(json.dumps({"segments": segs}))
    wav.unlink(missing_ok=True)
    write_status(work, stage="transcribed", progress=1.0, message=f"{len(segs)} lines")
    print(f"\ndone → {work.relative_to(ROOT)}/transcript.txt  ({len(segs)} lines)")
    print(f"next: pick moments → {work.relative_to(ROOT)}/clips.json, then: python clip.py render {work.relative_to(ROOT)}")


# ---------- captions (ASS) ----------

def ass_color(hex_rgb, alpha=0):
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(t):
    t = max(0.0, t)
    h, m = int(t // 3600), int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def ass_escape(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


def chunk_words(words, max_words, max_chars):
    chunks, cur = [], []
    for i, wd in enumerate(words):
        if cur:
            gap = wd["s"] - cur[-1]["e"]
            text_len = len(" ".join(x["w"] for x in cur + [wd]))
            if len(cur) >= max_words or text_len > max_chars or gap > 0.45 \
                    or re.search(r"[.!?,;:]$", cur[-1]["w"]):
                chunks.append(cur)
                cur = []
        cur.append(wd)
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(words, clip_len, hook, cfg):
    c = cfg["captions"]
    hk = cfg["hook_overlay"]
    upper = c.get("uppercase", True)
    cb = -1 if c.get("bold", True) else 0
    hb = -1 if hk.get("bold", True) else 0
    if hk.get("box", True):  # opaque box behind the hook (BorderStyle 3)
        hook_style = (f"Style: Hook,{hk['font']},{hk['size']},{ass_color(hk['color'])},{ass_color(hk['color'])},"
                      f"{ass_color(hk['box_color'])},{ass_color(hk['box_color'])},{hb},0,0,0,100,100,0,0,3,18,0,8,80,80,{hk['margin_top']},1")
    else:  # plain outlined text
        oc = hk.get("outline_color", "#000000")
        hook_style = (f"Style: Hook,{hk['font']},{hk['size']},{ass_color(hk['color'])},{ass_color(hk['color'])},"
                      f"{ass_color(oc)},&H80000000,{hb},0,0,0,100,100,0,0,1,{hk.get('outline', 6)},{hk.get('shadow', 2)},8,80,80,{hk['margin_top']},1")
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{c['font']},{c['size']},{ass_color(c['color'])},{ass_color(c['color'])},{ass_color(c['outline_color'])},&H80000000,{cb},0,0,0,100,100,0,0,1,{c['outline']},{c.get('shadow', 2)},2,60,60,{c['margin_bottom']},1
{hook_style}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    hi = ass_color(c["highlight_color"])
    base = ass_color(c["color"])
    ev = []
    for ch in chunk_words(words, c["max_words"], c["max_chars"]):
        toks = [ass_escape(w["w"].upper() if upper else w["w"]) for w in ch]
        for i, wd in enumerate(ch):
            start = wd["s"]
            end = ch[i + 1]["s"] if i + 1 < len(ch) else wd["e"] + 0.12
            if end <= start:
                continue
            parts = []
            for j, tok in enumerate(toks):
                if j == i:
                    parts.append(r"{\c" + hi + r"\fscx108\fscy108}" + tok + r"{\c" + base + r"\fscx100\fscy100}")
                else:
                    parts.append(tok)
            ev.append(f"Dialogue: 1,{ass_time(start)},{ass_time(min(end, clip_len))},Cap,,0,0,0,,{' '.join(parts)}")
    if hook and hk.get("enabled", True):
        txt = ass_escape(hook.upper() if hk.get("uppercase", True) else hook)
        ev.append(f"Dialogue: 2,{ass_time(0)},{ass_time(min(hk['seconds'], clip_len))},Hook,,0,0,0,,{txt}")
    return head + "\n".join(ev) + "\n"


# ---------- framing ----------

def find_facecam(video, start, dur, w, h, bottom_h):
    """PREVIEW: locate a streamer facecam (a small, steady face, usually a corner overlay) for the split layout.
    Returns a crop rect (x, y, cw, ch) in source pixels with the bottom panel's aspect, or None when unsure."""
    import cv2
    import numpy as np
    sw = 640
    sh_ = int(round(h * sw / w / 2) * 2)
    rate = 2
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{min(dur, 40):.3f}",
         "-vf", f"fps={rate},scale={sw}:{sh_}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        stdout=subprocess.PIPE)
    front = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if front.empty():
        proc.kill()
        return None
    size = sw * sh_
    boxes, n = [], 0
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        n += 1
        img = np.frombuffer(buf, np.uint8).reshape(sh_, sw)
        faces = front.detectMultiScale(img, 1.1, 5, minSize=(sh_ // 22, sh_ // 22))
        if len(faces):
            boxes.append(max(faces, key=lambda f: f[2] * f[3]))
    proc.wait()
    if n == 0 or len(boxes) < max(2, 0.3 * n):
        return None  # no steady face → caller falls back
    b = np.array(boxes, dtype=float)
    fx, fy, fw, fh = np.median(b, axis=0)
    if np.median(np.abs(b[:, 0] - fx)) > fw * 0.6:
        return None  # face wanders around: not a fixed facecam
    k = w / sw
    fx, fy, fw, fh = fx * k, fy * k, fw * k, fh * k
    if fh > 0.45 * h:
        return None  # full-frame talking head, not a facecam overlay; split adds nothing
    cw = min(w, fw * 3.4)
    ch = cw * bottom_h / 1080
    if ch > h:
        ch = h
        cw = ch * 1080 / bottom_h
    cx, cy = fx + fw / 2, fy + fh / 2
    x = int(max(0, min(w - cw, cx - cw / 2)))
    y = int(max(0, min(h - ch, cy - ch * 0.42)))  # face a little above centre, like a real cam crop
    return x // 2 * 2, y // 2 * 2, int(cw) // 2 * 2, int(ch) // 2 * 2


def face_track(video, start, dur, w, h):
    """Sample frames, return list of (t, center_x_px or None)."""
    import cv2
    import numpy as np
    sw = 480
    sh_ = int(round(h * sw / w / 2) * 2)
    rate = 4
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{dur:.3f}",
         "-vf", f"fps={rate},scale={sw}:{sh_}", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        stdout=subprocess.PIPE)
    front = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    prof = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")
    if front.empty() or prof.empty():
        print("  face detector missing (pip install 'opencv-python-headless<5') → blur-fit")
        proc.kill()
        return []
    size = sw * sh_
    out, k = [], 0
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        img = np.frombuffer(buf, np.uint8).reshape(sh_, sw)
        minsz = (sh_ // 12, sh_ // 12)
        faces = list(front.detectMultiScale(img, 1.15, 5, minSize=minsz))
        if not faces:
            faces = list(prof.detectMultiScale(img, 1.15, 5, minSize=minsz))
            faces += [(sw - x - fw, y, fw, fh) for (x, y, fw, fh)
                      in prof.detectMultiScale(cv2.flip(img, 1), 1.15, 5, minSize=minsz)]
        cx = None
        if faces:
            x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
            cx = (x + fw / 2) * w / sw
        out.append((k / rate, cx))
        k += 1
    proc.wait()
    return out


def plan_crop(samples, w, h, cw):
    """Turn noisy face centers into a few hard cuts (podcast-style), not a wobbly pan."""
    def clamp_x(cx):
        return int(max(0, min(w - cw, cx - cw / 2)) // 2 * 2)

    xs = [cx for _, cx in samples]
    if sum(x is not None for x in xs) < max(2, len(xs) * 0.25):
        return None  # not enough faces → caller falls back to blur
    # fill gaps with last known
    last = next(x for x in xs if x is not None)
    filled = []
    for x in xs:
        last = x if x is not None else last
        filled.append(last)
    # median smooth (window 5)
    sm = []
    for i in range(len(filled)):
        win = sorted(filled[max(0, i - 2): i + 3])
        sm.append(win[len(win) // 2])
    thresh = w * 0.12
    cur = sm[0]
    plan = [(0.0, clamp_x(cur))]
    i = 1
    while i < len(sm):
        if abs(sm[i] - cur) > thresh and all(abs(v - cur) > thresh for v in sm[i:i + 3]):
            cur = sorted(sm[i:i + 3])[len(sm[i:i + 3]) // 2]
            plan.append((samples[i][0], clamp_x(cur)))
            i += 3
        else:
            i += 1
    # merge identical neighbours
    merged = [plan[0]]
    for t, x in plan[1:]:
        if x != merged[-1][1]:
            merged.append((t, x))
    return merged


def crop_x_expr(plan):
    expr = str(plan[-1][1])
    for i in range(len(plan) - 2, -1, -1):
        expr = f"if(lt(t,{plan[i + 1][0]:.2f}),{plan[i][1]},{expr})"
    return expr


def video_filter(mode, w, h, plan=None, punch_every=None, cam=None, split=0.5):
    if mode == "split" and cam and w / h > 9 / 16 + 0.01:  # PREVIEW: gameplay on top, facecam below
        top_h = int(1920 * split) // 2 * 2
        bot_h = 1920 - top_h
        x, y, cw, ch = cam
        vf = (f"split[g][c];[g]scale=1080:{top_h}:force_original_aspect_ratio=increase,crop=1080:{top_h}[top];"
              f"[c]crop={cw}:{ch}:{x}:{y},scale=1080:{bot_h}:force_original_aspect_ratio=increase,crop=1080:{bot_h}[bot];"
              f"[top][bot]vstack")
    elif w / h <= 9 / 16 + 0.01:  # already vertical
        vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    elif mode == "center":
        vf = "crop=ih*9/16:ih,scale=1080:1920"
    elif mode == "face" and plan:
        cw = int(h * 9 / 16) // 2 * 2
        vf = f"crop={cw}:{h}:x='{crop_x_expr(plan)}':y=0,scale=1080:1920"
    else:
        blur = CONFIG.get("blur_strength", 40)
        vf = (f"split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
              f"gblur=sigma={blur},eq=brightness=-0.08[bg];[b]scale=1080:-2[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2")
    if punch_every:  # template pacing: hard punch-in (8%) on every other beat, like an editor's zoom cut
        n = max(1.5, float(punch_every))
        vf += (f",zoompan=z='if(mod(floor(in_time/{n:.2f}),2),1.08,1)':d=1"
               f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=30")
    return vf


STYLES_DIR = ROOT / "styles"
FONTS_DIR = ROOT / "fonts"


def load_style(name):
    """Config with a styles/<name>.json preset (from the reel extractor) merged over config.json."""
    import copy
    cfg = copy.deepcopy(CONFIG)
    cfg["template"] = {}
    if not name:
        return cfg
    p = STYLES_DIR / f"{name}.json"
    if not p.exists():
        sys.exit(f"style not found: {p.relative_to(ROOT)} (see styles/)")
    preset = json.loads(p.read_text())
    for key in ("captions", "hook_overlay"):
        cfg[key].update(preset.get(key) or {})
    cfg["template"] = preset.get("template") or {}
    return cfg


# ---------- step 2: render ----------

def snap(words, start, end):
    inside = [wd for wd in words if wd["s"] >= start - 0.3 and wd["e"] <= end + 0.3]
    if not inside:
        return start, end, []
    return max(0.0, inside[0]["s"] - 0.12), inside[-1]["e"] + 0.25, inside


def cmd_plan(args):
    """Planning step: list what's in inspiration/ for Claude and mark the stage for the dashboard."""
    work = Path(args.workdir).resolve()
    insp = ROOT / "inspiration"
    files = sorted(f for f in insp.iterdir() if f.is_file() and not f.name.startswith(".")) if insp.is_dir() else []
    notes = insp / "notes.md"
    others = [f for f in files if f != notes]
    write_status(work, stage="plan", progress=0.0,
                 message=f"Planning from brief + {len(others)} inspiration files" + (" + notes" if notes in files else ""))
    print(f"inspiration/ → {len(others)} files" + (", notes.md" if notes in files else ", no notes.md"))
    for f in others:
        kind = ("video" if f.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".m4v"} else
                "image" if f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic"} else "file")
        print(f"  [{kind}] {f.relative_to(ROOT)}  ({f.stat().st_size / 1e6:.1f} MB)")
    recipes = []
    ex = insp / ".extract"
    for rp in sorted(ex.glob("*/recipe.json")) if ex.is_dir() else []:
        try:
            r = json.loads(rp.read_text())
        except Exception:
            continue
        if r.get("active"):
            recipes.append(r)
    if recipes:
        print(f"\nACTIVE 'create similar' recipes ({len(recipes)}). Already extracted locally: plan from these, don't open reel frames:")
        for r in recipes:
            print(json.dumps({k: v for k, v in r.items() if k != "active"}, separators=(",", ":")))
        print("render with: clip.py render work/<name> --style <style from the recipe> (or per-clip \"style\" in clips.json)")
    print(f"next: read them, write {work.relative_to(ROOT)}/plan.md, then: clip.py pick {work.relative_to(ROOT)} --target N")


def cmd_pick(args):
    """Tell the dashboard Claude is now picking moments (and how many it's aiming for)."""
    work = Path(args.workdir).resolve()
    if not (work / "transcript.json").exists():
        sys.exit(f"no transcript in {work} — transcribe first")
    write_status(work, stage="pick", target=args.target, progress=0.0,
                 message=f"Reading transcript, picking {args.target}")
    print(f"dashboard → picking {args.target} clips. Write {work.relative_to(ROOT)}/clips.json one clip at a time.")


def cmd_render(args):
    work = Path(args.workdir).resolve()
    global CURRENT_WORK
    CURRENT_WORK = work
    meta = json.loads((work / "meta.json").read_text())
    clips_path = work / "clips.json"
    if not clips_path.exists():
        sys.exit(f"no clips.json in {work} — pick moments first (see CLAUDE.md)")
    clips = json.loads(clips_path.read_text())
    words = [wd for seg in json.loads((work / "transcript.json").read_text())["segments"] for wd in seg["words"]]
    video, w, h = meta["source"], meta["width"], meta["height"]
    only = {int(x) for x in args.only.split(",")} if args.only else None
    mode = args.mode or CONFIG.get("crop_mode", "face")
    outdir = ROOT / "out" / work.name
    outdir.mkdir(parents=True, exist_ok=True)
    FONTS_DIR.mkdir(exist_ok=True)  # libass fontsdir must exist
    review = [f"# Review — {work.name}\n", "Check every clip against brief.md before posting.\n"]
    todo = [(n, c) for n, c in enumerate(clips, 1) if not only or c.get("id", n) in only]
    total = len(todo)
    st = {}
    try:
        st = json.loads((work / "status.json").read_text())
    except Exception:
        pass
    # Re-rendering a subset keeps the other clips marked done.
    done_ids = [i for i in st.get("render", {}).get("done", []) if only and i not in only]
    render_started = time.time()
    write_status(work, stage="render", progress=0.0, message=f"Rendering {total} clips",
                 render={"done": done_ids, "current": None, "total": total, "index": 0,
                         "clip_progress": 0.0, "phase": "", "started": render_started})

    def rstat(index, cid, cp, phase, msg):
        write_status(work, progress=(index - 1 + cp) / max(total, 1), message=msg,
                     render={"done": done_ids, "current": cid, "total": total, "index": index,
                             "clip_progress": cp, "phase": phase,
                             "started": render_started})

    for index, (n, clip) in enumerate(todo, 1):
        cid = clip.get("id", n)
        s0, e0 = parse_ts(clip["start"]), parse_ts(clip["end"])
        start, end, cw_words = snap(words, s0, e0)
        dur = end - start
        rel = [{"s": wd["s"] - start, "e": wd["e"] - start, "w": wd["w"]} for wd in cw_words]
        style_name = clip.get("style") or args.style
        cfg = load_style(style_name)
        tpl = cfg["template"]
        ass = outdir / f"{cid:02d}.ass"
        ass.write_text(build_ass(rel, dur, clip.get("hook"), cfg))

        clip_mode = args.mode or tpl.get("crop_mode") or mode
        cam, split = None, float(tpl.get("split_ratio") or 0.5)
        if clip_mode == "split":  # PREVIEW
            if w / h <= 9 / 16 + 0.01:
                print(f"[{cid}] split (preview): source is already vertical → normal framing")
                clip_mode = "face"
            else:
                print(f"[{cid}] split (preview): looking for the facecam…")
                rstat(index, cid, 0.0, "tracking", f"Clip {cid}: finding facecam (preview)")
                cam = find_facecam(video, start, dur, w, h, 1920 - int(1920 * split) // 2 * 2)
                if not cam:
                    print(f"[{cid}] split (preview): no clear facecam → face crop instead")
                    clip_mode = "face"
        plan, used = None, clip_mode
        if clip_mode == "face" and w / h > 9 / 16 + 0.01:
            print(f"[{cid}] tracking faces…")
            rstat(index, cid, 0.0, "tracking", f"Clip {cid}: tracking faces")
            plan = plan_crop(face_track(video, start, dur, w, h), w, h, int(h * 9 / 16) // 2 * 2)
            if not plan:
                used = "blur"
                print(f"[{cid}] no steady face found → blur-fit")
        vf = video_filter(used, w, h, plan, tpl.get("punch_in_every"), cam, split)

        def esc_path(pth):
            return str(pth).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        fc = f"[0:v]{vf}[v0];[v0]ass='{esc_path(ass)}':fontsdir='{esc_path(FONTS_DIR)}'[v]"
        out = outdir / f"{cid:02d}_{slug(clip.get('title', 'clip'))}.mp4"
        tmp_out = out.with_name("." + out.name)  # hidden until finished, so players never load a half file
        print(f"[{cid}] rendering {fmt_ts(start)} → {fmt_ts(end)} ({dur:.0f}s, {used})…")
        rstat(index, cid, 0.0, "encoding", f"Clip {cid}: encoding ({used})")
        run_ffmpeg_progress(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", video, "-t", f"{dur:.3f}",
             "-filter_complex", fc, "-map", "[v]", "-map", "0:a?",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", str(CONFIG.get("crf", 20)),
             "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", str(tmp_out)],
            dur, lambda p: rstat(index, cid, p, "encoding", f"Clip {cid}: encoding {int(p * 100)}%"))
        for old in outdir.glob(f"{cid:02d}_*.mp4"):  # drop stale renders of this id
            old.unlink()
        os.replace(tmp_out, out)
        done_ids.append(cid)
        rstat(index, cid, 1.0, "done", f"Clip {cid} ready")
        review.append(f"## {cid:02d} — {clip.get('title', '')}\n"
                      f"- file: `{out.name}`\n- source: {fmt_ts(start)} → {fmt_ts(end)} ({dur:.0f}s), framing: {used}"
                      f"{' (preview, check the facecam crop)' if used == 'split' else ''}"
                      f"{', style: ' + style_name if style_name else ''}\n"
                      f"- hook: {clip.get('hook', '—')}\n- why: {clip.get('why', '—')}\n"
                      f"- words: {' '.join(wd['w'] for wd in cw_words)}\n- [ ] matches brief  - [ ] captions correct  - [ ] framing ok\n")
    (outdir / "review.md").write_text("\n".join(review))
    write_status(work, stage="done", progress=1.0, message=f"{total} clips ready",
                 render={"done": done_ids, "current": None, "total": total, "index": total,
                         "clip_progress": 1.0, "phase": "done",
                         "started": render_started},
                 finished=time.time())
    print(f"done → {outdir.relative_to(ROOT)}/  (open review.md)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("transcribe")
    t.add_argument("source")
    t.add_argument("--name")
    pl = sub.add_parser("plan", help="list inspiration/ and mark the planning step (for the dashboard)")
    pl.add_argument("workdir")
    k = sub.add_parser("pick", help="mark the pick step as started (for the dashboard)")
    k.add_argument("workdir")
    k.add_argument("--target", type=int, default=5, help="how many clips you plan to pick")
    r = sub.add_parser("render")
    r.add_argument("workdir")
    r.add_argument("--only", help="comma-separated clip ids")
    r.add_argument("--mode", choices=["face", "blur", "center", "split"],
                   help="split = PREVIEW: gameplay on top, auto-found facecam below (falls back to face)")
    r.add_argument("--style", help="style preset from styles/ (made by the reel extractor)")
    a = p.parse_args()
    try:
        {"transcribe": cmd_transcribe, "plan": cmd_plan, "pick": cmd_pick, "render": cmd_render}[a.cmd](a)
    except (Exception, KeyboardInterrupt) as e:
        if CURRENT_WORK:
            write_status(CURRENT_WORK, stage="error", message=f"{type(e).__name__}: {e}"[:300])
        raise


if __name__ == "__main__":
    main()

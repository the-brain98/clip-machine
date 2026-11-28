#!/usr/bin/env python3
"""extract.py — the local "extract agent" for inspiration reels. Uses ZERO Claude tokens.

  python extract.py <reel file or URL> [--id ID] [--link URL]   watch a reel, write facts
  python extract.py apply <ID> similar,font,template [--font NAME]   turn facts into presets
  python extract.py fonts                                              list caption fonts

It "watches" a reel with local tools only:
  ffmpeg scene detection → cuts + pacing      local Whisper → speech + opening words
  Apple Vision OCR (on-device) → on-screen hook + caption text, position, size, CAPS, words per caption
  pixel colours inside the text boxes → fill / outline / highlight   glyph-shape matching → closest caption font

Output: inspiration/.extract/<id>/  (status.json, facts.json, frames/, strip.jpg, caption_crop.png, hook_crop.png)
`apply` writes styles/<id>.json (render with: clip.py render work/X --style <id>)
and, for "create similar", inspiration/.extract/<id>/recipe.json, a ~200-token summary Claude reads at plan time.
"""
import argparse
import json
import math
import re
import shutil
import statistics
import subprocess
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import clip  # noqa: E402  (puts bin/ffmpeg on PATH, CONFIG, write_status, probe, slug)

INSP = ROOT / "inspiration"
EXTRACT = INSP / ".extract"
STYLES = clip.STYLES_DIR
FONTS = clip.FONTS_DIR
SYSTEM_FONTS = {  # already on every Mac, no download
    "Arial Black": "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "Impact": "/System/Library/Fonts/Supplemental/Impact.ttf",
}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".flv", ".ts"}
REEL_HOSTS = ("instagram.com", "tiktok.com", "youtube.com", "youtu.be")
URL_RE = re.compile(r"https?://[^\s)>\]]+")
PLAY_Y = 1920  # ASS canvas height
SIZE_K = 1.8  # ASS font size ≈ fast-OCR text-box height × 1.8 (calibrated on our own Arial Black renders)


# ---------- ids & discovery (also used by dashboard.py) ----------

def reel_id(src):
    if str(src).startswith("http"):
        u = urlparse(src)
        host = u.netloc.lower()
        plat = ("ig" if "instagram" in host else "tt" if "tiktok" in host
                else "yt" if "youtu" in host else "web")
        parts = [p for p in u.path.split("/") if p]
        code = parts[-1] if parts else "link"
        q = parse_qs(u.query)
        if plat == "yt" and "v" in q:
            code = q["v"][0]
        return f"{plat}-{clip.slug(code, 40)}"
    return "file-" + clip.slug(Path(src).stem, 50)


def notes_links():
    """Reel links found in inspiration/notes.md (dropped links land there)."""
    notes = INSP / "notes.md"
    if not notes.exists():
        return []
    out, seen = [], set()
    for m in URL_RE.finditer(notes.read_text(errors="replace")):
        url = m.group(0).rstrip(".,;")
        if any(h in urlparse(url).netloc.lower() for h in REEL_HOSTS) and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def list_reels():
    """Every reel: video files in inspiration/ + links in notes.md."""
    reels = []
    if INSP.is_dir():
        for f in sorted(INSP.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXT:
                reels.append({"id": reel_id(f.name), "kind": "file", "source": f.name})
    for url in notes_links():
        reels.append({"id": reel_id(url), "kind": "link", "source": url})
    return reels


def read_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


# ---------- small helpers ----------

def status(d, **kw):
    clip.write_status(d, **kw)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def has_audio(video):
    r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(video)])
    return bool(r.stdout.strip())


def frame_at(video, t, scale=None):
    """One frame as a PIL image (full res unless scale='W:H')."""
    from PIL import Image
    import io
    vf = ["-vf", f"scale={scale}"] if scale else []
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t):.3f}", "-i", str(video), "-frames:v", "1",
                        *vf, "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
    if not r.stdout:
        return None
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


def hexc(rgb):
    return "#%02X%02X%02X" % tuple(int(max(0, min(255, round(v)))) for v in rgb)


def lum(rgb):
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def sat(rgb):
    mx, mn = max(rgb), min(rgb)
    return 0 if mx == 0 else (mx - mn) / mx


def cdist(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def similar(a, b):
    return SequenceMatcher(None, a, b).ratio()


# ---------- 1. download ----------

def fetch(url, d):
    for old in d.glob("source.*"):
        old.unlink()
    r = run(["yt-dlp", "--no-playlist", "--no-warnings", "-f", "mp4/bv*+ba/b", "--merge-output-format", "mp4",
             "-o", str(d / "source.%(ext)s"), url], timeout=600)
    got = [p for p in d.glob("source.*") if p.suffix.lower() in VIDEO_EXT]
    if r.returncode == 0 and got:
        return got[0], None
    err = (r.stderr or r.stdout or "").strip().splitlines()
    msg = err[-1] if err else "download failed"
    low = msg.lower()
    if "instagram" in url and any(k in low for k in ("login", "cookies", "rate", "private", "not available",
                                                       "isn't available", "can't be seen", "401", "403")):
        msg = ("Instagram won't hand this reel over without a login (it's restricted or private). "
               "Save it from Instagram and drop the .mp4 here.")
    elif "private" in low or "login" in low:
        msg = "This video needs a login. Download it and drop the file on this card."
    return None, msg[:300]


# ---------- 2. cuts & keyframes ----------

def find_cuts(video, dur):
    r = run(["ffmpeg", "-v", "error", "-i", str(video), "-an",
             "-vf", "scale=320:-2,select='gt(scene,0.30)',metadata=print:file=-", "-f", "null", "-"])
    times = [float(m) for m in re.findall(r"pts_time:([\d.]+)", r.stdout)]
    cuts = []
    for t in times:
        if 0.25 < t < dur - 0.25 and (not cuts or t - cuts[-1] > 0.35):
            cuts.append(round(t, 2))
    return cuts


def keyframes(video, d, dur, cuts):
    from PIL import Image
    fd = d / "frames"
    shutil.rmtree(fd, ignore_errors=True)
    fd.mkdir()
    want = sorted({round(min(t, dur - 0.1), 2) for t in [0.5, 1.5, 3.0] + [c + 0.25 for c in cuts]})
    picked = []
    for t in want:
        if not picked or t - picked[-1] > 0.6:
            picked.append(t)
    if len(picked) > 10:  # spread 10 across the reel
        picked = [picked[round(i * (len(picked) - 1) / 9)] for i in range(10)]
    thumbs = []
    for i, t in enumerate(picked):
        im = frame_at(video, t, "-2:640")
        if im is None:
            continue
        im.save(fd / f"k{i:02d}.jpg", quality=85)
        thumbs.append(im.resize((int(im.width * 320 / im.height), 320)))
    if thumbs:
        strip = Image.new("RGB", (sum(t.width for t in thumbs) + 6 * (len(thumbs) - 1), 320), (0, 0, 0))
        x = 0
        for t in thumbs:
            strip.paste(t, (x, 0))
            x += t.width + 6
        strip.save(d / "strip.jpg", quality=82)
    return picked


def framing_guess(video, dur):
    """'blur' if the reel is letterboxed / blur-filled (sharp middle, soft top+bottom), else 'face'."""
    import numpy as np
    im = frame_at(video, dur / 2, "360:-2")
    if im is None:
        return "face"
    g = np.asarray(im.convert("L"), dtype=np.float32)
    h = g.shape[0]

    def sharp(a):
        return float(np.var(np.diff(a, axis=0))) + float(np.var(np.diff(a, axis=1)))
    top, mid, bot = sharp(g[: int(h * .14)]), sharp(g[int(h * .35): int(h * .65)]), sharp(g[int(h * .86):])
    return "blur" if mid > 0 and top < mid * 0.2 and bot < mid * 0.2 else "face"


def layout_guess(video, dur):
    """PREVIEW: is this a stacked split-screen (gameplay + facecam)? Looks for a horizontal seam that stays put
    across frames, with the face on one side of it. Returns {"layout", "split_ratio", "face_side"}."""
    import cv2
    import numpy as np
    det = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    rows, faces = [], []
    for i in range(8):
        im = frame_at(video, dur * (i + 0.5) / 8, "360:-2")
        if im is None:
            continue
        g = np.asarray(im.convert("L"), dtype=np.float32)
        rows.append(np.abs(np.diff(g, axis=0)).mean(1))
        for (x, y, fw, fh) in det.detectMultiScale(g.astype(np.uint8), 1.1, 5, minSize=(g.shape[0] // 25,) * 2):
            faces.append((y + fh / 2) / g.shape[0])
    if len(rows) < 4:
        return {"layout": "single"}
    prof = np.median(np.array(rows), axis=0)  # a real seam is in the same row in every frame
    H = len(prof)
    lo, hi = int(H * 0.3), int(H * 0.75)
    band = prof[lo:hi]
    y = int(np.argmax(band)) + lo
    if not (band.max() > 2.5 * max(1e-3, float(np.median(band))) and band.max() > 6) or not faces:
        return {"layout": "single"}
    ratio = (y + 1) / (H + 1)
    below = sum(f > ratio for f in faces) / len(faces)
    side = "bottom" if below >= 0.6 else "top" if below <= 0.4 else None
    if not side:
        return {"layout": "single"}
    return {"layout": "split", "split_ratio": round(ratio, 3), "face_side": side}


# ---------- 3. speech ----------

def listen(video, d, dur):
    if not has_audio(video):
        return {"has_audio": False, "speech_coverage": 0.0, "first_3s": "", "transcript": ""}
    wav = d / "audio.wav"
    clip.sh(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
    words, spoken = [], 0.0
    try:
        for seg in clip.transcribe_wav(wav):
            spoken += max(0.0, seg.end - seg.start)
            words += [(wd.start, wd.end, wd.word.strip()) for wd in (seg.words or []) if wd.word.strip()]
    finally:
        wav.unlink(missing_ok=True)
    return {"has_audio": True, "speech_coverage": round(min(1.0, spoken / max(dur, 0.01)), 2),
            "first_3s": " ".join(w for s, e, w in words if s < 3.0),
            "transcript": " ".join(w for _, _, w in words)[:1500],
            "words_per_sec": round(len(words) / max(dur, 0.01), 2)}


# ---------- 4. on-screen text (Apple Vision OCR, on-device) ----------

def read_text(video, d, w, h, dur):
    from PIL import Image
    from ocrmac import ocrmac
    rate = 3.0 if dur <= 90 else max(0.5, 270 / dur)
    sw = 540
    sh = int(round(h * sw / w / 2) * 2)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(video), "-an",
                             "-vf", f"fps={rate},scale={sw}:{sh}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                            stdout=subprocess.PIPE)
    size = sw * sh * 3
    obs, k = [], 0
    total = max(1, int(dur * rate))
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        t = k / rate
        img = Image.frombuffer("RGB", (sw, sh), buf)
        for text, conf, (x, y, bw, bh) in ocrmac.OCR(img, recognition_level="fast").recognize():
            text = text.strip()
            if conf >= 0.3 and text and bh >= 0.012:
                obs.append({"t": round(t, 2), "text": text, "x": x, "y": 1 - y - bh, "w": bw, "h": bh})
        k += 1
        if k % 6 == 0:
            status(d, progress=0.55 + 0.3 * min(1, k / total), message=f"Reading on-screen text {min(100, int(k / total * 100))}%")
    proc.wait()
    return analyze_text(obs, k, rate)


def merge_lines(obs):
    """Vision often splits one caption line (e.g. a highlighted word) into several boxes: join boxes per frame by row."""
    by_t = {}
    for o in obs:
        by_t.setdefault(o["t"], []).append(o)
    out = []
    for t, group in by_t.items():
        rows = []
        for o in sorted(group, key=lambda o: o["y"] + o["h"] / 2):
            yc = o["y"] + o["h"] / 2
            for r in rows:
                if abs(r["yc"] - yc) < 0.6 * max(r["h"], o["h"]):
                    r["items"].append(o)
                    break
            else:
                rows.append({"yc": yc, "h": o["h"], "items": [o]})
        for r in rows:
            it = sorted(r["items"], key=lambda o: o["x"])
            x0, y0 = min(o["x"] for o in it), min(o["y"] for o in it)
            x1, y1 = max(o["x"] + o["w"] for o in it), max(o["y"] + o["h"] for o in it)
            out.append({"t": t, "text": " ".join(o["text"] for o in it), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0})
    return out


def analyze_text(obs, nframes, rate):
    """Split OCR boxes into watermark / hook / captions and measure the caption look."""
    if not obs:
        return {"text_frames": 0.0, "hook": None, "captions": None, "watermarks": []}
    norm = lambda s: re.sub(r"\s+", " ", s.upper()).strip()  # noqa: E731
    obs = merge_lines(obs)
    seen = {}
    for o in obs:
        o["n"] = norm(o["text"])
        o["yc"] = o["y"] + o["h"] / 2
        seen.setdefault(o["n"], set()).add(o["t"])
    # watermarks / usernames: same text on most frames, or @handles
    marks = {n for n, ts in seen.items() if len(ts) > 0.6 * nframes or n.startswith("@") or "TIKTOK" in n}
    o2 = [o for o in obs if o["n"] not in marks]
    frames_with_text = len({o["t"] for o in o2})

    # hook: the biggest text in the first ~3.5s that lasts at least 2 samples
    hook = None
    early = [o for o in o2 if o["t"] < 3.5]
    if early:
        groups = {}
        for o in early:
            groups.setdefault(round(o["yc"] / 0.06), []).append(o)
        def gscore(g):
            return statistics.mean(o["h"] for o in g) * len({o["t"] for o in g})
        band = max(groups.values(), key=gscore)
        texts = {}
        for o in band:
            texts.setdefault(o["n"], []).append(o)
        best = max(texts.values(), key=lambda g: (len(g), len(g[0]["n"])))
        if len(best) >= 2:
            first = min(o["t"] for o in best)
            last = first
            for o in sorted(o2, key=lambda o: o["t"]):  # how long it stays up
                if o["t"] >= first and abs(o["yc"] - best[0]["yc"]) < 0.06 and similar(o["n"], best[0]["n"]) > 0.6:
                    if o["t"] - last <= 1.2:
                        last = o["t"]
            ref = max(best, key=lambda o: o["w"])
            hook = {"text": ref["text"], "x": ref["x"], "y": ref["y"], "w": ref["w"], "h": ref["h"],
                    "t": ref["t"], "start": first, "seconds": round(last - first + 1 / rate, 2)}

    # captions: the band whose text changes most often (excluding the hook text)
    caps = [o for o in o2 if not (hook and abs(o["yc"] - (hook["y"] + hook["h"] / 2)) < 0.05
                                   and similar(o["n"], norm(hook["text"])) > 0.6)]
    captions = None
    if caps:
        bands = {}
        for o in caps:
            bands.setdefault(round(o["yc"] / 0.07), []).append(o)
        band = max(bands.values(), key=lambda g: len({o["n"] for o in g}))
        distinct = []
        for o in sorted(band, key=lambda o: o["t"]):
            if not distinct or similar(o["n"], distinct[-1]["n"]) < 0.8:
                distinct.append(o)
        if len(distinct) >= 3:
            letters = "".join(ch for o in distinct for ch in o["text"] if ch.isalpha())
            words = [len(o["text"].split()) for o in distinct]
            chars = [len(o["text"]) for o in distinct]
            best = sorted(band, key=lambda o: -o["w"] * o["h"])
            captions = {
                "y": statistics.median(o["y"] for o in band), "h": statistics.median(o["h"] for o in band),
                "x_center": statistics.median(o["x"] + o["w"] / 2 for o in band),
                "caps_ratio": round(sum(ch.isupper() for ch in letters) / max(1, len(letters)), 2),
                "words_per_chunk": statistics.median(words), "chars_per_chunk": statistics.median(chars),
                "changes_per_sec": round(len(distinct) / max(1, len({o["t"] for o in band}) / rate), 2),
                "samples": [{"t": o["t"], "text": o["text"], "x": o["x"], "y": o["y"], "w": o["w"], "h": o["h"]}
                            for o in best[:4]],
                "examples": [o["text"] for o in distinct[:8]],
            }
    return {"text_frames": round(frames_with_text / max(1, nframes), 2), "hook": hook,
            "captions": captions, "watermarks": sorted(marks)[:5]}


# ---------- 5. colours, crops, font ----------

def kmeans(px, k=5, iters=10):
    import numpy as np
    rng = np.random.default_rng(0)
    cent = px[rng.choice(len(px), size=min(k, len(px)), replace=False)].astype(np.float32)
    for _ in range(iters):
        lab = np.argmin(((px[:, None, :] - cent[None]) ** 2).sum(-1), axis=1)
        for j in range(len(cent)):
            m = px[lab == j]
            if len(m):
                cent[j] = m.mean(0)
    return cent, lab


def text_clusters(crop):
    """Colour clusters that belong to the text in one padded crop: [{rgb, n, adj}].
    Text colours live inside the tight OCR box; background colours appear just as much around it."""
    import numpy as np
    a = np.asarray(crop.convert("RGB"), dtype=np.float32)
    hh, ww = a.shape[:2]
    sy, sx = max(1, hh // 120), max(1, ww // 400)
    small = a[::sy, ::sx]
    cent, lab = kmeans(small.reshape(-1, 3), 8)
    lab2 = lab.reshape(small.shape[:2])
    count = np.bincount(lab, minlength=len(cent))
    text = []
    inner = crop.info.get("inner")
    if inner:
        ix0, iy0, ix1, iy1 = inner
        ins = np.zeros(lab2.shape, bool)
        ins[max(0, iy0 // sy): max(1, -(-iy1 // sy)), max(0, ix0 // sx): max(1, -(-ix1 // sx))] = True
        n_in, n_out = max(1, int(ins.sum())), max(1, int((~ins).sum()))
        for j in range(len(cent)):
            c_in, c_out = int((ins & (lab2 == j)).sum()), int((~ins & (lab2 == j)).sum())
            if c_in > 0.02 * n_in and (c_in / n_in) > 2.0 * (c_out / n_out):
                text.append(j)
    if not text:  # fallback: colours that barely touch the crop border
        border = np.concatenate([lab2[0], lab2[-1], lab2[:, 0], lab2[:, -1]])
        share_b = np.bincount(border, minlength=len(cent)) / max(1, len(border))
        text = [j for j in range(len(cent)) if share_b[j] < 0.10 and count[j] > 0.01 * len(lab)]
    bg = ~np.isin(lab2, text)
    near = bg.copy()
    near[1:] |= bg[:-1]
    near[:-1] |= bg[1:]
    near[:, 1:] |= bg[:, :-1]
    near[:, :-1] |= bg[:, 1:]
    bgc = small[bg].mean(0) if bg.any() else np.zeros(3)
    return [{"rgb": tuple(float(v) for v in cent[j]), "n": int(count[j]), "adj": float(near[lab2 == j].mean()),
             "bg": tuple(float(v) for v in bgc)} for j in text]


def text_colors(crops):
    """Fill / outline / active-word colours, pooled over several caption crops (the fill covers the most words)."""
    if not isinstance(crops, (list, tuple)):
        crops = [crops]
    pool = []
    for c in crops:
        for k in text_clusters(c):
            for m in pool:  # merge near-identical colours across crops
                if cdist(m["rgb"], k["rgb"]) < 45:
                    tot = m["n"] + k["n"]
                    m["rgb"] = tuple((m["rgb"][i] * m["n"] + k["rgb"][i] * k["n"]) / tot for i in range(3))
                    m["adj"] = (m["adj"] * m["n"] + k["adj"] * k["n"]) / tot
                    m["contrast"] = max(m["contrast"], cdist(k["rgb"], k["bg"]))
                    m["n"] = tot
                    break
            else:
                pool.append({**k, "contrast": cdist(k["rgb"], k["bg"])})
    if not pool:
        return {"fill": (255, 255, 255), "outline": None, "highlight": None}
    total = sum(m["n"] for m in pool)
    # outline: genuinely dark, hugs the background, and big enough to be a stroke (not a soft shadow)
    dark = [m for m in pool if lum(m["rgb"]) < 95 and max(m["rgb"]) < 110 and m["n"] > 0.12 * total]
    outline = max(dark, key=lambda m: m["n"] * m["adj"]) if dark else None
    rest = [m for m in pool if m is not outline and lum(m["rgb"]) > 60]
    if not rest:
        rest = [m for m in pool if m is not outline] or pool
    if outline:  # with an outline, the fill is the big colour sitting inside it
        fill = min([m for m in rest if m["n"] > 0.12 * total] or rest, key=lambda m: m["adj"])
    else:  # no outline: the text colour that stands out most from what's behind it (not the antialiased blend)
        big = [m for m in rest if m["n"] > 0.15 * total] or rest
        fill = max(big, key=lambda m: m["contrast"] * (0.5 + m["n"] / total))
    whites = [m for m in rest if sat(m["rgb"]) < 0.15 and lum(m["rgb"]) > 200 and m["n"] > 0.08 * total]
    if whites and sat(fill["rgb"]) > 0.3 and max(whites, key=lambda m: m["n"])["n"] * 2.5 >= fill["n"]:
        fill = max(whites, key=lambda m: m["n"])  # most reels: white words, coloured active word
    fill_colourful = sat(fill["rgb"]) > 0.3
    hl = [m for m in rest if m is not fill and cdist(m["rgb"], fill["rgb"]) > 80
          and ((sat(m["rgb"]) > 0.4 and lum(m["rgb"]) > 140)  # a clear, bright colour, not an antialias blend
               or (fill_colourful and sat(m["rgb"]) < 0.15 and lum(m["rgb"]) > 200))
          and m["n"] > 0.06 * total and (outline is None or cdist(m["rgb"], outline["rgb"]) > 80)]
    highlight = max(hl, key=lambda m: m["n"]) if hl else None
    return {"fill": fill["rgb"], "outline": outline["rgb"] if outline else None,
            "highlight": highlight["rgb"] if highlight else None}


def boxed(full, box):
    """Is the hook text on a solid box? Look at the ring just outside the OCR box."""
    import numpy as np
    W, H = full.size
    x, y, w, h = box["x"] * W, box["y"] * H, box["w"] * W, box["h"] * H
    pad = h * 0.35
    a = np.asarray(full, dtype=np.float32)
    x0, y0, x1, y1 = int(max(0, x - pad)), int(max(0, y - pad)), int(min(W, x + w + pad)), int(min(H, y + h + pad))
    ring = np.concatenate([a[y0:int(y), x0:x1].reshape(-1, 3), a[int(y + h):y1, x0:x1].reshape(-1, 3)])
    if len(ring) < 20:
        return None
    q = (ring // 24).astype(int)
    keys, counts = np.unique(q[:, 0] * 10000 + q[:, 1] * 100 + q[:, 2], return_counts=True)
    if float(ring.std(0).mean()) < 16 or counts.max() > 0.85 * len(ring):
        k = keys[counts.argmax()]
        sel = (q[:, 0] * 10000 + q[:, 1] * 100 + q[:, 2]) == k
        return tuple(float(v) for v in ring[sel].mean(0))
    return None


def crop_box(full, box, pad_k=0.3):
    """Padded crop around an OCR box; the crop remembers where the tight text box sits inside it (crop.info['inner'])."""
    W, H = full.size
    pad = box["h"] * H * pad_k
    x0, y0 = int(max(0, box["x"] * W - pad)), int(max(0, box["y"] * H - pad))
    x1, y1 = int(min(W, (box["x"] + box["w"]) * W + pad)), int(min(H, (box["y"] + box["h"]) * H + pad))
    c = full.crop((x0, y0, x1, y1))
    c.info["inner"] = (int(box["x"] * W) - x0, int(box["y"] * H) - y0,
                       int((box["x"] + box["w"]) * W) - x0, int((box["y"] + box["h"]) * H) - y0)
    return c


def refine(full, box, text):
    """Re-read the area around an OCR box at full resolution (accurate mode). Returns a tightened box, or None when
    the text isn't actually there (captions change fast, so a full-res grab can land between words)."""
    from ocrmac import ocrmac
    W, H = full.size
    pad_x, pad_y = 0.08, box["h"] * 1.5
    x0, y0 = max(0.0, box["x"] - pad_x), max(0.0, box["y"] - pad_y)
    x1, y1 = min(1.0, box["x"] + box["w"] + pad_x), min(1.0, box["y"] + box["h"] + pad_y)
    region = full.crop((int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)))
    rw, rh = x1 - x0, y1 - y0
    best, best_sim = None, 0.0
    lines = merge_lines([{"t": 0, "text": t.strip(), "x": bx, "y": 1 - by - bh, "w": bw, "h": bh}
                         for t, c, (bx, by, bw, bh) in ocrmac.OCR(region, recognition_level="accurate").recognize() if t.strip()])
    for o in lines:
        sim = similar(o["text"].upper(), text.upper())
        if sim > best_sim:
            best, best_sim = o, sim
    if not best or best_sim < 0.5:
        return None
    return {"x": x0 + best["x"] * rw, "y": y0 + best["y"] * rh, "w": best["w"] * rw, "h": best["h"] * rh,
            "text": best["text"], "t": box.get("t")}


def font_candidates():
    from PIL import ImageFont
    out = []
    files = sorted(FONTS.glob("*.ttf")) + sorted(FONTS.glob("*.otf")) if FONTS.is_dir() else []
    for f in files:
        try:
            fam, sty = ImageFont.truetype(str(f), 40).getname()
        except Exception:
            continue
        name = fam if sty.lower() in ("regular", "normal", "") else f"{fam} {sty}"
        out.append({"name": name, "path": str(f), "file": f.name, "bundled": True})
    for name, path in SYSTEM_FONTS.items():
        if Path(path).exists():
            out.append({"name": name, "path": path, "file": None, "bundled": False})
    return out


def ink_mask(img, color, tol=70):
    import numpy as np
    a = np.asarray(img.convert("RGB"), dtype=np.float32)
    return (np.sqrt(((a - np.array(color, dtype=np.float32)) ** 2).sum(-1)) < tol)


def silhouette(outline):
    """Outlined text → solid glyph shapes: anything not reachable from the crop edge without crossing the outline."""
    import numpy as np
    from PIL import Image, ImageDraw
    h, w = outline.shape
    canvas = Image.new("L", (w + 2, h + 2), 0)
    canvas.paste(Image.fromarray(outline.astype(np.uint8) * 255), (1, 1))
    ImageDraw.floodfill(canvas, (0, 0), 128, thresh=60)
    a = np.asarray(canvas)[1:-1, 1:-1]
    return a != 128


def bbox(mask):
    import numpy as np
    ys, xs = np.where(mask)
    if not len(xs):
        return None
    return xs.min(), ys.min(), xs.max() + 1, ys.max() + 1


def shape_score(font, text, mc, strokes):
    """Best similarity of `text` drawn in `font` vs the target ink mask `mc` (cropped to its bbox)."""
    import numpy as np
    from PIL import Image, ImageDraw
    hc, wc = mc.shape
    ar_c, d_c = wc / hc, float(mc.mean())
    best = 0.0
    for sw in strokes:
        st = int(160 * sw)
        canvas = Image.new("L", (int(160 * 0.9 * len(text)) + 200 + 4 * st, 320 + 4 * st), 0)
        ImageDraw.Draw(canvas).text((40 + st, 40 + st), text, font=font, fill=255, stroke_width=st, stroke_fill=255)
        r = np.asarray(canvas) > 127
        rb = bbox(r)
        if not rb:
            continue
        mr = r[rb[1]:rb[3], rb[0]:rb[2]]
        ar_r = mr.shape[1] / mr.shape[0]
        rs = np.asarray(Image.fromarray(mr.astype(np.uint8) * 255).resize((wc, hc), Image.BILINEAR)) > 127
        iou = float((rs & mc).sum()) / max(1, float((rs | mc).sum()))
        d_r = float(rs.mean())
        best = max(best, 0.45 * iou + 0.30 * math.exp(-abs(math.log(ar_r / ar_c)) * 4)
                   + 0.25 * max(0.0, 1 - abs(d_r - d_c) / max(d_c, 0.05)))
    return best


def match_fonts(crop, text, colors, extra=True):
    """Rank candidate fonts by how well their glyphs for `text` match the crop's ink. Local, no tokens."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    from PIL import ImageFont
    targets = []  # (mask, stroke widths to try, weight)
    if colors.get("outline"):
        sil = silhouette(ink_mask(crop, colors["outline"], 80))  # outline + everything it encloses
        inner = ink_mask(crop, colors["fill"])
        if colors.get("highlight"):
            inner |= ink_mask(crop, colors["highlight"])
        inner &= sil  # true letter shapes inside the outline; background can't leak in
        targets += [(sil, [0, 0.04, 0.08, 0.12], 0.4), (inner, [0], 0.6)]
    else:  # every text colour in this crop (base + active word), minus soft shadows
        m = ink_mask(crop, colors["fill"])
        if colors.get("highlight"):
            m |= ink_mask(crop, colors["highlight"])
        if extra:
            for k in text_clusters(crop):
                if lum(k["rgb"]) > 0.6 * lum(colors["fill"]):
                    m |= ink_mask(crop, k["rgb"], 50)
        targets.append((m, [0], 1.0))
    inner = crop.info.get("inner")
    if inner:  # only this text line's rows: neighbouring lines / emphasis words can't leak into the shape
        import numpy as np
        ix0, iy0, ix1, iy1 = inner
        grow = int((iy1 - iy0) * 0.35)
        keep = np.zeros(targets[0][0].shape, bool)
        keep[max(0, iy0 - grow): iy1 + grow, max(0, ix0 - grow): ix1 + grow] = True
        targets = [(m & keep, st, w) for m, st, w in targets]
    prepared = []
    for m, strokes, wgt in targets:
        bb = bbox(m)
        if not bb:
            continue
        mc = m[bb[1]:bb[3], bb[0]:bb[2]]
        if mc.shape[0] >= 6 and mc.shape[1] >= 6:
            prepared.append((mc, strokes, wgt))
    if not prepared or not text.strip():
        return []
    total = sum(w for _, _, w in prepared)
    ranked = []
    for f in font_candidates():
        try:
            font = ImageFont.truetype(f["path"], 160)
        except Exception:
            continue
        score = sum(wgt * shape_score(font, text, mc, strokes) for mc, strokes, wgt in prepared) / total
        ranked.append({"name": f["name"], "file": f["file"], "score": round(score, 3)})
    return sorted(ranked, key=lambda x: -x["score"])


def style_pass(video, d, text):
    """Colours + crops + font ranking for captions and hook."""
    out = {}
    cap = text.get("captions")
    if cap:
        def clean(t):
            toks = t.split()
            letters = sum(ch.isalpha() for ch in t)
            return letters >= 0.7 * max(1, len(t.replace(" ", ""))) and sum(len(x) == 1 for x in toks) <= max(1, len(toks) // 3)
        samples = [x for x in cap["samples"] if clean(x["text"])] or cap["samples"]
        crops = []
        for smp in samples[:6]:
            full = frame_at(video, smp["t"])
            seen = refine(full, smp, smp["text"]) if full is not None else None
            if seen:  # the text really is in this full-res frame
                crops.append((crop_box(full, smp, 0.6), smp["text"], crop_box(full, seen, 0.6), seen["text"]))
            if len(crops) >= 3:
                break
        if crops:
            cols = text_colors([c[0] for c in crops])  # colours: calibrated boxes
            best = None
            for _, _, crop, txt in crops:  # font shapes: whole-word boxes from the accurate read
                ranks = match_fonts(crop, txt, cols)
                top = ranks[0]["score"] if ranks else -1
                if best is None or top > best["top"]:
                    best = {"crop": crop, "ranks": ranks, "text": txt, "top": top}
            best["crop"].save(d / "caption_crop.png")
            out["captions"] = {"fill": hexc(cols["fill"]), "outline": hexc(cols["outline"]) if cols["outline"] else None,
                               "highlight": hexc(cols["highlight"]) if cols["highlight"] else None,
                               "fonts": best["ranks"][:8], "crop_text": best["text"]}
    hook = text.get("hook")
    if hook:
        full = None
        for tt in (hook["t"], hook["start"] + 0.5, hook["start"] + hook["seconds"] / 2):  # a frame where it's readable
            cand = frame_at(video, tt)
            if cand is not None and refine(cand, hook, hook["text"]):
                full = cand
                break
        if full is not None:
            box_rgb = boxed(full, hook)
            crop = crop_box(full, hook, 0.6)
            crop.save(d / "hook_crop.png")
            if box_rgb:  # text = the colour furthest from the box
                cols = text_colors(crop)
                cols_all = [c for c in (cols["fill"], cols["outline"], cols["highlight"]) if c]
                tcol = max(cols_all, key=lambda c: cdist(c, box_rgb)) if cols_all else (0, 0, 0)
                cols = {"fill": tcol, "outline": None, "highlight": None}
            else:
                cols = text_colors(crop)
            sharp = refine(full, hook, hook["text"])
            fcrop, ftext = (crop_box(full, sharp, 0.6), sharp["text"]) if sharp else (crop, hook["text"])
            out["hook"] = {"boxed": bool(box_rgb), "box": hexc(box_rgb) if box_rgb else None,
                           "fill": hexc(cols["fill"]), "outline": hexc(cols["outline"]) if cols.get("outline") else None,
                           "fonts": match_fonts(fcrop, ftext, cols, extra=False)[:8]}
    return out


# ---------- main: extract ----------

def extract(src, rid=None, link=None):
    rid = rid or reel_id(link or src)
    d = EXTRACT / rid
    d.mkdir(parents=True, exist_ok=True)
    status(d, reset=True, stage="download", progress=0.02, started=time.time(),
           source=str(src), link=link or (src if str(src).startswith("http") else None), message="Getting the video")
    try:
        if str(src).startswith("http"):
            video, err = fetch(src, d)
            if not video:
                status(d, stage="needs_file", progress=0.0, message=err)
                print("needs file:", err)
                return 0
        else:
            video = Path(src).expanduser().resolve()
            if not video.exists():
                status(d, stage="error", message=f"not found: {video.name}")
                return 1
        w, h, fps, dur = clip.probe(video)

        status(d, stage="cuts", progress=0.15, message="Finding cuts")
        cuts = find_cuts(video, dur)
        frames = keyframes(video, d, dur, cuts)
        framing = framing_guess(video, dur) if w / h <= 9 / 16 + 0.02 else "face"
        layout = layout_guess(video, dur) if w / h <= 9 / 16 + 0.02 else {"layout": "single"}

        status(d, stage="listen", progress=0.3, message="Listening (local Whisper)")
        speech = listen(video, d, dur)

        status(d, stage="read", progress=0.55, message="Reading on-screen text")
        text = read_text(video, d, w, h, dur)

        status(d, stage="style", progress=0.88, message="Measuring colours + matching fonts")
        look = style_pass(video, d, text)

        facts = {
            "id": rid, "source": str(video.relative_to(ROOT)) if video.is_relative_to(ROOT) else str(video),
            "link": link or (src if str(src).startswith("http") else None),
            "duration": round(dur, 2), "width": w, "height": h, "fps": round(fps, 2),
            "vertical": w / h <= 9 / 16 + 0.02, "framing": framing, "layout": layout,
            "cuts": cuts, "cut_count": len(cuts), "avg_shot": round(dur / (len(cuts) + 1), 2),
            "keyframe_times": frames, "speech": speech, "text": text, "look": look,
            "extracted_at": time.time(),
        }
        (d / "facts.json").write_text(json.dumps(facts, indent=1))
        bits = [f"{dur:.0f}s", f"{len(cuts)} cuts"]
        bits.append("captions found" if text.get("captions") else "no captions")
        if text.get("hook"):
            bits.append("hook found")
        status(d, stage="done", progress=1.0, message=" · ".join(bits), finished=time.time())
        print(f"done → {d.relative_to(ROOT)}/facts.json  ({' · '.join(bits)})")
        return 0
    except Exception as e:
        status(d, stage="error", message=f"{type(e).__name__}: {e}"[:300])
        raise


# ---------- apply: facts → style preset + recipe ----------

def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def caption_style(facts, font=None, swap=False):
    base = dict(clip.CONFIG["captions"])
    cap = (facts.get("text") or {}).get("captions")
    look = (facts.get("look") or {}).get("captions") or {}
    if font is None:
        font = (look.get("fonts") or [{}])[0].get("name") or base["font"]
    s = {"font": font, "bold": font == "Arial Black"}
    if cap:
        size = int(clamp(round(cap["h"] * PLAY_Y * SIZE_K), 40, 170))
        s.update({
            "size": size,
            "margin_bottom": int(clamp(round((1 - cap["y"] - cap["h"]) * PLAY_Y - 10), 80, 1500)),
            "uppercase": cap["caps_ratio"] > 0.8,
            "max_words": int(clamp(round(cap["words_per_chunk"]), 1, 6)),
            "max_chars": int(clamp(round(cap["chars_per_chunk"]) + 4, 8, 40)),
        })
        s["color"] = look.get("fill") or base["color"]
        s["highlight_color"] = look.get("highlight") or s["color"]
        if swap:  # user says: the words are the other colour, the active word is this one
            s["color"], s["highlight_color"] = s["highlight_color"], s["color"]
        if look.get("outline"):
            s.update({"outline_color": look["outline"], "outline": max(2, round(size / 12))})
        else:
            s.update({"outline_color": "#000000", "outline": 0, "shadow": 3})
    return s


def hook_style(facts, cap_font):
    base = dict(clip.CONFIG["hook_overlay"])
    hook = (facts.get("text") or {}).get("hook")
    look = (facts.get("look") or {}).get("hook") or {}
    if not hook:
        return {"enabled": True, "font": cap_font, "bold": cap_font == "Arial Black"}
    font = (look.get("fonts") or [{}])[0].get("name") or cap_font
    size = int(clamp(round(hook["h"] * PLAY_Y * SIZE_K), 40, 170))
    s = {"enabled": True, "font": font, "bold": font == "Arial Black", "size": size,
         "seconds": float(clamp(hook["seconds"], 1.5, 5.0)),
         "uppercase": sum(c.isupper() for c in hook["text"]) >= 0.8 * max(1, sum(c.isalpha() for c in hook["text"])),
         "margin_top": int(clamp(round(hook["y"] * PLAY_Y - 14), 40, 1400)),
         "color": look.get("fill") or base["color"]}
    if look.get("boxed"):
        s.update({"box": True, "box_color": look.get("box") or base["box_color"]})
    else:
        s.update({"box": False, "outline_color": look.get("outline") or "#000000",
                  "outline": max(2, round(size / 12)) if look.get("outline") else 3})
    return s


def hook_formula(text):
    t = (text or "").strip()
    low = t.lower()
    if not t:
        return "no on-screen hook (spoken hook only)"
    if re.search(r"\d", t):
        return "number-led claim"
    if t.endswith("?"):
        return "question"
    if low.startswith(("pov", "when ", "me when", "me after")):
        return "relatable POV"
    if low.startswith(("how ", "why ", "the reason", "this is why")):
        return "curiosity / explainer"
    if "!" in t or t.isupper():
        return "bold reaction / statement"
    return "statement"


def recipe(facts, style_name):
    text = facts.get("text") or {}
    hook = text.get("hook") or {}
    cap = text.get("captions") or {}
    sp = facts.get("speech") or {}
    dur = facts["duration"]
    return {
        "reel": facts["id"], "style": style_name,
        "length_s": round(dur), "target_range_s": [int(clamp(dur * 0.75, 15, 60)), int(clamp(dur * 1.25, 15, 60))],
        "hook_text": hook.get("text") or "", "hook_formula": hook_formula(hook.get("text")),
        "hook_on_screen_s": hook.get("seconds"), "opening_words": sp.get("first_3s", "")[:160],
        "pace": {"cuts": facts["cut_count"], "avg_shot_s": facts["avg_shot"]},
        "speech": {"coverage": sp.get("speech_coverage"), "words_per_sec": sp.get("words_per_sec")},
        "captions": {"words": cap.get("words_per_chunk"), "caps": (cap.get("caps_ratio") or 0) > 0.8} if cap else None,
        "framing": facts.get("framing"),
        "layout": ("split-screen gameplay/facecam (preview)" if (facts.get("layout") or {}).get("layout") == "split" else "single"),
        "how_to_use": "Pick moments with the same hook formula and length; open on the payoff like this reel does.",
    }


def apply(rid, actions, font=None, swap=False):
    d = EXTRACT / rid
    facts = read_json(d / "facts.json")
    if not facts:
        sys.exit(f"no facts for {rid}: run extract first")
    actions = set(actions)
    out = {}
    if actions & {"font", "template", "similar"}:
        cap = caption_style(facts, font, swap)
        preset = {"name": rid, "from_reel": facts.get("link") or facts.get("source"), "made": time.time(),
                  "actions": sorted(actions), "captions": cap}
        if actions & {"template", "similar"}:
            preset["hook_overlay"] = hook_style(facts, cap["font"])
            n = facts["avg_shot"]
            lay = facts.get("layout") or {}
            split = lay.get("layout") == "split"
            preset["template"] = {
                "length_s": round(facts["duration"]),
                "crop_mode": "split" if split else facts.get("framing", "face"),
                "punch_in_every": round(clamp(n, 2, 6), 2) if facts["cut_count"] >= 2 else None,
            }
            if split:  # PREVIEW: gameplay on top, facecam below, same seam height as the reel
                preset["template"].update({"split_ratio": lay["split_ratio"], "preview": ["split"]})
        STYLES.mkdir(exist_ok=True)
        (STYLES / f"{rid}.json").write_text(json.dumps(preset, indent=1))
        out["style"] = rid
    rp = d / "recipe.json"
    if "similar" in actions:
        r = recipe(facts, rid)
        r["active"] = True
        rp.write_text(json.dumps(r, indent=1))
        out["recipe"] = str(rp.relative_to(ROOT))
    if "deactivate" in actions and rp.exists():
        r = read_json(rp, {})
        r["active"] = False
        rp.write_text(json.dumps(r, indent=1))
    (d / "applied.json").write_text(json.dumps({"actions": sorted(actions), "font": font, "swap": swap, "at": time.time(), **out}))
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "apply":
        ap = argparse.ArgumentParser(prog="extract.py apply")
        ap.add_argument("cmd")
        ap.add_argument("id")
        ap.add_argument("actions", help="comma list: similar,font,template,deactivate")
        ap.add_argument("--font")
        a = ap.parse_args()
        print(json.dumps(apply(a.id, a.actions.split(","), a.font)))
        return 0
    if len(sys.argv) > 1 and sys.argv[1] == "fonts":
        for f in font_candidates():
            print(f["name"], "—", f["file"] or f["path"])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source")
    ap.add_argument("--id")
    ap.add_argument("--link", help="original URL when the file was dropped by hand")
    a = ap.parse_args()
    return extract(a.source, a.id, a.link)


if __name__ == "__main__":
    sys.exit(main())

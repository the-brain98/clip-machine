#!/usr/bin/env python3
"""clip-machine dashboard — live view of a /clip run + a Plan & Upload tab.

  python dashboard.py [--port 8765]

Open http://localhost:8765. The Live tab only reads work/ and out/.
The Plan & Upload tab writes to exactly two folders:
  inspiration/  — reference files + notes.md, read by Claude in the planning step
  uploads/      — long-form videos to clip (/clip uploads/<file>)
Reels in inspiration/ can be sent to the local extract agent (extract.py, zero Claude tokens);
its results land in inspiration/.extract/<id>/ and presets in styles/.
"""
import argparse
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
WORK, OUT = ROOT / "work", ROOT / "out"
PAGE = ROOT / "dashboard" / "index.html"
TS_RE = re.compile(r"^\[(\d+):(\d+):(\d+(?:\.\d+)?)\]\s?(.*)$")
SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
DROP_DIRS = {"inspiration": ROOT / "inspiration", "uploads": ROOT / "uploads"}
NOTES = DROP_DIRS["inspiration"] / "notes.md"
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".flv", ".ts"}
sys.path.insert(0, str(ROOT))
import extract  # noqa: E402  (ids, reel discovery, apply; heavy libs load lazily)

import youtube  # noqa: E402

EXTRACT_DIR = extract.EXTRACT
JOBS = queue.Queue()  # one extraction at a time keeps the laptop responsive
LOGS = ROOT / "logs"
URL_RE = re.compile(r"^https?://[^\s\"'<>]{4,500}$")
CLIP_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep",
              "Bash(.venv/bin/python clip.py:*)", "Bash(bin/ffmpeg:*)", "Bash(ffmpeg:*)",
              "Bash(bin/ffprobe:*)", "Bash(ffprobe:*)", "Bash(ls:*)", "Bash(wc:*)", "Bash(head:*)"]
AGENT = {"state": "idle"}  # the one CLIP IT job (transcribe locally → headless Claude picks + renders)
AGENT_LOCK = threading.Lock()


def find_claude():
    for c in (shutil.which("claude"), Path.home() / ".local/bin/claude", Path.home() / ".claude/local/claude",
              "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def run_name(src):
    if src.startswith("http"):
        m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{6,20})", src)
        return ("yt-" + m.group(1)) if m else "link-" + time.strftime("%m%d-%H%M")
    return extract.clip.slug(Path(src).stem)


def agent_set(**kw):
    with AGENT_LOCK:
        AGENT.update(kw)


def clip_job(src, name, count):
    work = WORK / name
    LOGS.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": os.pathsep.join([str(ROOT / "bin"), str(ROOT / ".venv/bin"), os.environ.get("PATH", "")])}
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):  # the dashboard may have been started from a Claude session
        env.pop(k, None)
    try:
        st = read_json(work / "status.json", {}) or {}
        if st.get("source") == src and (work / "transcript.json").exists():
            agent_set(activity="Already transcribed, reusing it")
        else:
            agent_set(state="transcribing", activity="Transcribing locally (no Claude usage)")
            with open(LOGS / f"{name}.transcribe.log", "w") as log:
                p = subprocess.Popen([sys.executable, str(ROOT / "clip.py"), "transcribe", src, "--name", name],
                                     cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=env)
                agent_set(proc=p)
                if p.wait() != 0:
                    if AGENT.get("stopped"):
                        return agent_set(state="stopped", activity="Stopped", finished=time.time(), proc=None)
                    msg = (read_json(work / "status.json", {}) or {}).get("message") or ""
                    if "yt-dlp" in msg:
                        msg = "couldn't download that link. Check it's a public video page (not a channel or playlist)"
                    msg = f"{msg or 'unknown error'}. Details: logs/{name}.transcribe.log"
                    return agent_set(state="error", error=f"Transcription failed: {msg}", finished=time.time(), proc=None)
        claude = find_claude()
        if not claude:
            return agent_set(state="error", finished=time.time(), proc=None,
                             error="Transcribed, but the claude command wasn't found. Run /clip work/" + name + " in Claude Code.")
        prompt = (
            f"Run the clip-machine loop (CLAUDE.md and .claude/commands/clip.md) on work/{name}. "
            f"It is already transcribed (work/{name}/transcript.txt), so skip steps 0 and 1 and start by reading brief.md. "
            f"Then plan (clip.py plan work/{name}), pick {count} clips unless the brief says otherwise "
            f"(clip.py pick work/{name} --target N, write clips.json one clip at a time), render, self-check a frame of each clip "
            f"with bin/ffmpeg, and finish with the table. The dashboard is already running, so don't start it. "
            f"You were started headless by the dashboard's CLIP IT button: nobody can answer questions, so decide and keep going. "
            f"Never post, upload or submit anything.")
        agent_set(state="claude", activity="Claude is reading the brief")
        log = LOGS / f"{name}.claude.jsonl"
        agent_set(log=str(log))
        with open(log, "w") as fh:
            p = subprocess.Popen([claude, "-p", prompt, "--output-format", "stream-json", "--verbose",
                                  "--allowedTools", ",".join(CLIP_TOOLS)],
                                 cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
            agent_set(proc=p)
            code = p.wait()
        res = agent_log(log)
        if AGENT.get("stopped"):
            agent_set(state="stopped", activity="Stopped", finished=time.time(), proc=None, **res)
        elif code != 0 or res.get("is_error"):
            agent_set(state="error", error=res.get("result") or f"Claude exited with code {code}: see logs/{name}.claude.jsonl",
                      finished=time.time(), proc=None, **res)
        else:
            agent_set(state="done", activity="Finished", finished=time.time(), proc=None, **res)
    except Exception as e:
        agent_set(state="error", error=str(e), finished=time.time(), proc=None)


def agent_log(path):
    """Latest activity + final result from Claude's stream-json log."""
    out = {}
    try:
        lines = Path(path).read_text(errors="replace").splitlines()[-400:]
    except Exception:
        return out
    for raw in lines:
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        if ev.get("type") == "assistant":
            for part in (ev.get("message") or {}).get("content") or []:
                if part.get("type") == "text" and part.get("text", "").strip():
                    out["activity"] = part["text"].strip().splitlines()[0][:160]
                elif part.get("type") == "tool_use":
                    inp = part.get("input") or {}
                    what = inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
                    out["activity"] = f"{part.get('name')}: {str(what).replace(str(ROOT) + '/', '')}"[:160]
        elif ev.get("type") == "result":
            out.update(result=str(ev.get("result") or "")[:20000], is_error=bool(ev.get("is_error")),
                       cost=ev.get("total_cost_usd"))
    return out


def agent_view():
    with AGENT_LOCK:
        a = {k: v for k, v in AGENT.items() if k not in ("proc", "log")}
        log = AGENT.get("log")
    if a.get("state") == "claude" and log:
        a.update({k: v for k, v in agent_log(log).items() if k == "activity"})
    a["claude_found"] = bool(find_claude())
    return a


def extract_worker():
    while True:
        rid, src, link = JOBS.get()
        d = EXTRACT_DIR / rid
        cmd = [sys.executable, str(ROOT / "extract.py"), str(src), "--id", rid] + (["--link", link] if link else [])
        with open(d / "extract.log", "w") as log:
            r = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        st = extract.read_json(d / "status.json", {}) or {}
        if r.returncode != 0 and st.get("stage") not in ("error", "needs_file"):
            extract.clip.write_status(d, stage="error", message="Extractor crashed: see extract.log")
        JOBS.task_done()


def enqueue(rid, src, link=None):
    d = EXTRACT_DIR / rid
    d.mkdir(parents=True, exist_ok=True)
    extract.clip.write_status(d, reset=True, stage="queued", progress=0.0, message="Queued", link=link,
                              queued=time.time())
    JOBS.put((rid, src, link))


def reel_source(reel):
    """(path-or-url, link) to hand the extractor."""
    d = EXTRACT_DIR / reel["id"]
    if reel["kind"] == "file":
        return str(DROP_DIRS["inspiration"] / reel["source"]), None
    attached = [p for p in d.glob("source.*") if p.suffix.lower() in VIDEO_EXT] if d.is_dir() else []
    return (str(attached[0]), reel["source"]) if attached else (reel["source"], reel["source"])


def reel_view(reel):
    rid = reel["id"]
    d = EXTRACT_DIR / rid
    st = extract.read_json(d / "status.json", {}) or {}
    facts = extract.read_json(d / "facts.json")
    applied = extract.read_json(d / "applied.json")
    rec = extract.read_json(d / "recipe.json")
    v = int(st.get("updated", 0))

    def asset(name):
        return f"/reel/{rid}/{name}?v={v}" if (d / name).exists() else None
    if reel["kind"] == "file":
        f = DROP_DIRS["inspiration"] / reel["source"]
        video = f"/files/inspiration/{reel['source']}?v={int(f.stat().st_mtime)}" if f.exists() else None
    else:
        src = [p for p in d.glob("source.*") if p.suffix.lower() in VIDEO_EXT] if d.is_dir() else []
        video = f"/reel/{rid}/{src[0].name}?v={v}" if src else None
    out = {**reel, "stage": st.get("stage", "new"), "progress": st.get("progress", 0), "message": st.get("message", ""),
           "video": video, "strip": asset("strip.jpg"), "caption_crop": asset("caption_crop.png"),
           "hook_crop": asset("hook_crop.png"), "applied": applied,
           "active": bool(rec and rec.get("active")), "style_file": f"styles/{rid}.json" if (extract.STYLES / f"{rid}.json").exists() else None}
    if facts:
        t, look, sp = facts.get("text") or {}, facts.get("look") or {}, facts.get("speech") or {}
        cap_style = extract.caption_style(facts)
        out["facts"] = {
            "duration": facts["duration"], "cuts": facts["cut_count"], "avg_shot": facts["avg_shot"],
            "speech": sp.get("speech_coverage"), "first_3s": sp.get("first_3s"), "framing": facts.get("framing"),
            "layout": facts.get("layout") or {"layout": "single"},
            "hook": (t.get("hook") or {}).get("text"), "hook_seconds": (t.get("hook") or {}).get("seconds"),
            "hook_boxed": (look.get("hook") or {}).get("boxed"), "hook_formula": extract.hook_formula((t.get("hook") or {}).get("text")),
            "captions": t.get("captions") and {k: t["captions"][k] for k in ("words_per_chunk", "caps_ratio", "examples")},
            "caption_style": cap_style, "fonts": (look.get("captions") or look.get("hook") or {}).get("fonts", []),
            "font_sample": (look.get("captions") or {}).get("crop_text") or (t.get("hook") or {}).get("text") or "Sample caption",
        }
    return out


def clean_name(name):
    """Turn an uploaded filename into a safe one; never returns a dotfile."""
    base = Path(name.replace("\\", "/")).name
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")[:80] or "file"
    ext = re.sub(r"[^A-Za-z0-9.]", "", ext)[:10].lower()
    return stem + ext


def unique_path(d, name):
    p = d / name
    stem, ext = os.path.splitext(name)
    k = 2
    while p.exists():
        p = d / f"{stem}-{k}{ext}"
        k += 1
    return p


def list_dir(kind):
    d = DROP_DIRS[kind]
    if not d.is_dir():
        return []
    items = []
    for f in d.iterdir():
        if not f.is_file() or f.name.startswith(".") or f == NOTES:
            continue
        st = f.stat()
        mime = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        items.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime, "type": mime,
                      "url": f"/files/{kind}/{f.name}?v={int(st.st_mtime)}"})
    return sorted(items, key=lambda x: x["mtime"], reverse=True)


def library():
    plan = None
    for run in runs():
        pp = WORK / run / "plan.md"
        if pp.exists():
            plan = {"run": run, "text": pp.read_text(errors="replace")[:20000],
                    "mtime": pp.stat().st_mtime}
            break
    return {"inspiration": list_dir("inspiration"), "uploads": list_dir("uploads"),
            "notes": NOTES.read_text(errors="replace") if NOTES.exists() else "",
            "plan": plan}


def parse_ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    sec = 0.0
    for p in str(v).strip().split(":"):
        sec = sec * 60 + float(p)
    return sec


def read_json(p, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def runs():
    if not WORK.is_dir():
        return []
    ds = [d for d in WORK.iterdir() if d.is_dir() and SAFE.match(d.name)]

    def mtime(d):
        s = d / "status.json"
        return s.stat().st_mtime if s.exists() else d.stat().st_mtime
    return [d.name for d in sorted(ds, key=mtime, reverse=True)]


def state(run):
    all_runs = runs()
    if not run or run not in all_runs:
        run = all_runs[0] if all_runs else None
    if not run:
        return {"runs": [], "run": None, "now": time.time(), "agent": agent_view(), "yt": youtube.status()}
    work = WORK / run
    status = read_json(work / "status.json", {}) or {}

    lines = []
    tp = work / "transcript.txt"
    if tp.exists():
        for raw in tp.read_text(errors="replace").splitlines():
            m = TS_RE.match(raw)
            if m:
                h, mi, s, text = m.groups()
                lines.append({"t": int(h) * 3600 + int(mi) * 60 + float(s),
                              "ts": f"{h}:{mi}:{s.split('.')[0]}", "text": text})

    clips, clips_ok = None, True
    cp = work / "clips.json"
    if cp.exists():
        raw = read_json(cp)
        if isinstance(raw, list):
            clips = []
            for n, c in enumerate(raw, 1):
                if not isinstance(c, dict):
                    continue
                try:
                    s, e = parse_ts(c.get("start", 0)), parse_ts(c.get("end", 0))
                except Exception:
                    continue
                clips.append({"id": c.get("id", n), "start": s, "end": e,
                              "title": c.get("title", ""), "hook": c.get("hook", ""),
                              "why": c.get("why", "")})
        else:
            clips_ok = False  # mid-write; client keeps the last good list
    else:
        clips = []

    files = []
    od = OUT / run
    started = status.get("started", 0)
    if od.is_dir():
        for f in sorted(od.glob("[0-9][0-9]_*.mp4")):
            st = f.stat()
            if st.st_mtime + 1 < started:
                continue  # left over from an earlier run of the same name
            files.append({"id": int(f.name[:2]), "name": f.name, "size": st.st_size,
                          "url": f"/media/{run}/{f.name}?v={int(st.st_mtime)}"})

    return {"runs": all_runs, "run": run, "now": time.time(), "status": status,
            "meta": read_json(work / "meta.json", {}), "transcript": lines,
            "transcript_done": (work / "transcript.json").exists(),
            "clips": clips, "clips_ok": clips_ok, "files": files,
            "youtube": youtube.records(od) if od.is_dir() else {}, "yt": youtube.status(), "agent": agent_view()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path in ("/", "/index.html"):
                body = PAGE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/ping":
                self.send_json({"app": "clip-machine"})
            elif u.path == "/api/state":
                q = parse_qs(u.query)
                self.send_json(state((q.get("run") or [None])[0]))
            elif u.path == "/api/reels":
                self.send_json({"reels": [reel_view(r) for r in extract.list_reels()],
                                "fonts": [{"name": f["name"], "file": f["file"]} for f in extract.font_candidates()]})
            elif u.path.startswith("/reel/"):
                parts = [unquote(p) for p in u.path.split("/")[2:]]
                if len(parts) not in (2, 3) or not all(SAFE.match(p) and not p.startswith(".") for p in parts):
                    return self.send_error(404)
                f = EXTRACT_DIR.joinpath(*parts)
                if not f.is_file():
                    return self.send_error(404)
                self.send_video(f, mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            elif u.path.startswith("/fonts/"):
                name = unquote(u.path[len("/fonts/"):])
                f = extract.FONTS / name
                if not SAFE.match(name) or not name.endswith((".ttf", ".otf")) or not f.is_file():
                    return self.send_error(404)
                self.send_video(f, "font/ttf")
            elif u.path == "/api/library":
                self.send_json(library())
            elif u.path == "/api/yt/connect":
                try:
                    url = youtube.auth_url(f"http://127.0.0.1:{self.server.server_address[1]}/api/yt/callback")
                except RuntimeError as e:
                    return self.send_page(str(e))
                self.send_response(302)
                self.send_header("Location", url)
                self.end_headers()
            elif u.path == "/api/yt/callback":
                q = parse_qs(u.query)
                if q.get("error"):
                    return self.send_page(f"Google sign-in was cancelled ({q['error'][0]}).")
                try:
                    ch = youtube.finish_auth((q.get("state") or [""])[0], (q.get("code") or [""])[0])
                except Exception as e:
                    return self.send_page(str(e))
                self.send_page(f"YouTube connected{' as ' + ch if ch else ''}. Close this tab and go back to the dashboard.", ok=True)
            elif u.path.startswith("/files/"):
                parts = [unquote(p) for p in u.path.split("/")[2:]]
                if len(parts) != 2 or parts[0] not in DROP_DIRS or not SAFE.match(parts[1]) \
                        or parts[1].startswith("."):
                    return self.send_error(404)
                f = DROP_DIRS[parts[0]] / parts[1]
                if not f.is_file():
                    return self.send_error(404)
                self.send_video(f, mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            elif u.path.startswith("/media/"):
                parts = [unquote(p) for p in u.path.split("/")[2:]]
                if len(parts) != 2 or not all(SAFE.match(p) for p in parts) \
                        or parts[1].startswith(".") or not parts[1].endswith(".mp4"):
                    return self.send_error(404)
                f = OUT / parts[0] / parts[1]
                if not f.is_file():
                    return self.send_error(404)
                self.send_video(f)
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_page(self, msg, ok=False):
        import html
        port = self.server.server_address[1]
        body = (f"<!doctype html><meta charset=utf-8><title>Clip Machine</title>"
                f"<body style='background:#000;color:#F4F2FB;font:20px ui-monospace,Menlo,monospace;padding:48px'>"
                f"<h1 style='color:{'#B9A6FF' if ok else '#FF9C9C'}'>{'Connected' if ok else 'YouTube'}</h1>"
                f"<p>{html.escape(msg)}</p><p><a style='color:#B9A6FF' href='http://localhost:{port}/'>Back to the dashboard</a></p>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def post_clip(self, body):
        count = body.get("count", 5)
        if not isinstance(count, int) or not 1 <= count <= 15:
            return self.send_json({"error": "Pick 1 to 15 clips"}, 400)
        raw = str(body.get("source") or "").strip()
        if raw.startswith("uploads/"):
            fname = raw[len("uploads/"):]
            if fname not in {f["name"] for f in list_dir("uploads")}:
                return self.send_json({"error": "That upload isn't there anymore"}, 404)
            src = str(DROP_DIRS["uploads"] / fname)
        elif URL_RE.match(raw):
            src = raw
        else:
            return self.send_json({"error": "Paste a full video link (https://…)"}, 400)
        name = run_name(src)
        with AGENT_LOCK:
            if AGENT.get("state") in ("transcribing", "claude"):
                return self.send_json({"error": f"Already clipping {AGENT.get('name')}. Stop it first."}, 409)
            AGENT.clear()
            AGENT.update(state="transcribing", name=name, source=raw, count=count, started=time.time(),
                         activity="Starting")
        threading.Thread(target=clip_job, args=(src, name, count), daemon=True).start()
        self.send_json({"ok": True, "name": name})

    def post_yt_upload(self, body):
        run, fname = str(body.get("run") or ""), str(body.get("file") or "")
        if run not in runs() or not SAFE.match(fname) or not re.match(r"^\d\d_.+\.mp4$", fname):
            return self.send_json({"error": "unknown clip"}, 404)
        f = OUT / run / fname
        if not f.is_file():
            return self.send_json({"error": "That clip file is gone"}, 404)
        if not body.get("checked"):
            return self.send_json({"error": "Tick the box saying you checked the clip first"}, 400)
        try:
            youtube.start_upload(OUT / run, f, body.get("title"), body.get("description"), body.get("privacy"))
        except (ValueError, RuntimeError) as e:
            return self.send_json({"error": str(e)}, 400)
        self.send_json({"ok": True})

    # ---------- writes (Plan & Upload tab) ----------

    def local_origin(self):
        """Block other websites from writing via the browser (CSRF): only same-origin requests."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = urlparse(origin).hostname
        return host in ("localhost", "127.0.0.1", "[::1]", "::1")

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path != "/api/upload" or not self.local_origin():
            return self.send_error(403)
        q = parse_qs(u.query)
        kind = (q.get("kind") or [""])[0]
        if kind not in DROP_DIRS:
            return self.send_error(400, "bad kind")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.send_error(411)
        name = clean_name((q.get("name") or ["file"])[0])
        attach = (q.get("attach") or [""])[0]
        if (kind == "uploads" or attach) and os.path.splitext(name)[1] not in VIDEO_EXT:
            return self.send_json({"error": "That needs to be a video file"}, 400)
        if attach:  # a reel file for a link card Instagram wouldn't let us download
            reel = next((r for r in extract.list_reels() if r["id"] == attach and r["kind"] == "link"), None)
            if not reel:
                return self.send_json({"error": "unknown reel"}, 404)
            d = EXTRACT_DIR / attach
            d.mkdir(parents=True, exist_ok=True)
            for old in d.glob("source.*"):
                old.unlink()
            dest = d / ("source" + os.path.splitext(name)[1])
        else:
            d = DROP_DIRS[kind]
            d.mkdir(exist_ok=True)
            dest = unique_path(d, name)
        tmp = d / f".partial-{dest.name}"
        left = length
        try:
            with open(tmp, "wb") as fh:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    fh.write(chunk)
                    left -= len(chunk)
            if left:
                raise ConnectionError("upload cut off")
            os.replace(tmp, dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            return
        if attach:
            enqueue(attach, str(dest), reel["source"])
        self.send_json({"name": dest.name, "size": length, "kind": kind, "attached": attach or None})

    def read_body_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 100_000:
            return None
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return None

    def do_POST(self):
        u = urlparse(self.path)
        if not self.local_origin():
            return self.send_error(403)
        if u.path in ("/api/clip", "/api/clip/stop", "/api/yt/upload", "/api/yt/disconnect"):
            body = self.read_body_json()
            if not isinstance(body, dict):
                return self.send_json({"error": "bad request"}, 400)
            if u.path == "/api/clip":
                return self.post_clip(body)
            if u.path == "/api/yt/upload":
                return self.post_yt_upload(body)
            if u.path == "/api/yt/disconnect":
                youtube.disconnect()
                return self.send_json({"ok": True})
            with AGENT_LOCK:
                p = AGENT.get("proc")
                AGENT["stopped"] = True
            if p and p.poll() is None:
                p.terminate()
            return self.send_json({"ok": True})
        if u.path in ("/api/extract", "/api/apply"):
            body = self.read_body_json()
            if not isinstance(body, dict):
                return self.send_json({"error": "bad request"}, 400)
            reel = next((r for r in extract.list_reels() if r["id"] == body.get("id")), None)
            if not reel:
                return self.send_json({"error": "unknown reel"}, 404)
            if u.path == "/api/extract":
                st = extract.read_json(EXTRACT_DIR / reel["id"] / "status.json", {}) or {}
                if st.get("stage") in ("queued", "download", "cuts", "listen", "read", "style") \
                        and time.time() - st.get("updated", 0) < 300:
                    return self.send_json({"ok": True, "already": True})
                src, link = reel_source(reel)
                enqueue(reel["id"], src, link)
                return self.send_json({"ok": True})
            actions = [a for a in body.get("actions", []) if a in ("similar", "font", "template", "deactivate")]
            font = body.get("font")
            if font is not None and font not in {f["name"] for f in extract.font_candidates()}:
                return self.send_json({"error": "unknown font"}, 400)
            if not actions:
                return self.send_json({"error": "pick at least one action"}, 400)
            try:
                return self.send_json({"ok": True, **extract.apply(reel["id"], actions, font, bool(body.get("swap")))})
            except SystemExit as e:
                return self.send_json({"error": str(e)}, 400)
        if u.path != "/api/notes":
            return self.send_error(404)
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 2_000_000:
            return self.send_error(413)
        text = self.rfile.read(length).decode("utf-8", "replace")
        NOTES.parent.mkdir(exist_ok=True)
        tmp = NOTES.with_name(".notes.tmp")
        tmp.write_text(text)
        os.replace(tmp, NOTES)
        self.send_json({"ok": True, "saved": time.time()})

    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path != "/api/file" or not self.local_origin():
            return self.send_error(403)
        q = parse_qs(u.query)
        kind, name = (q.get("kind") or [""])[0], (q.get("name") or [""])[0]
        if kind not in DROP_DIRS or not SAFE.match(name) or name.startswith("."):
            return self.send_error(400)
        f = DROP_DIRS[kind] / name
        if f == NOTES or not f.is_file():
            return self.send_error(404)
        f.unlink()
        self.send_json({"ok": True})

    def send_video(self, f, ctype="video/mp4"):
        size = f.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def already_running(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            return json.load(r).get("app") == "clip-machine"
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError:
        if already_running(a.port):
            print(f"Dashboard already running: http://localhost:{a.port}", flush=True)
            return
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)  # port busy → any free port
    srv.daemon_threads = True
    threading.Thread(target=extract_worker, daemon=True).start()
    print(f"Dashboard: http://localhost:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

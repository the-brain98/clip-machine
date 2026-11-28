#!/usr/bin/env python3
"""YouTube Shorts upload for the dashboard (stdlib only, no Google client libraries).

One-time setup:
  1. console.cloud.google.com → new project → enable "YouTube Data API v3".
  2. OAuth consent screen → External, add yourself as a test user.
  3. Credentials → Create OAuth client ID → type "Desktop app" → download JSON.
  4. Save it as youtube/client_secret.json in this folder.
  5. Dashboard → a finished clip → UPLOAD TO SHORTS → CONNECT YOUTUBE.

Files: youtube/client_secret.json (yours), youtube/token.json (written on connect). Both are git-ignored.
Uploads are recorded per run in out/<run>/youtube.json.
Google keeps videos from unverified API projects private until the project passes its audit.
"""
import base64
import hashlib
import json
import os
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
YT_DIR = ROOT / "youtube"
CLIENT = YT_DIR / "client_secret.json"
TOKEN = YT_DIR / "token.json"
SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK = 8 * 1024 * 1024
PRIVACY = ("private", "unlisted", "public")
_pending = {}  # oauth state -> (verifier, redirect_uri, created)
_lock = threading.Lock()

try:
    import certifi
    _CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:  # pragma: no cover
    _CTX = ssl.create_default_context()


def _read(p, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def _write(p, obj, mode=0o600):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    os.chmod(tmp, mode)
    os.replace(tmp, p)


def _client():
    j = _read(CLIENT) or {}
    c = j.get("installed") or j.get("web") or {}
    return c if c.get("client_id") and c.get("client_secret") else None


def _post_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=_CTX) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(_google_error(e)) from None


def _google_error(e):
    try:
        j = json.loads(e.read() or b"{}")
        err = j.get("error")
        if isinstance(err, dict):
            reasons = [x.get("reason") for x in err.get("errors", []) if x.get("reason")]
            msg = err.get("message", "")
            if "quotaExceeded" in reasons or "uploadLimitExceeded" in reasons:
                return "YouTube upload quota used up for today. Try again tomorrow."
            return f"YouTube said: {msg or e.reason}"
        return f"Google said: {j.get('error_description') or err or e.reason}"
    except Exception:
        return f"Google said: HTTP {e.code}"


# ---------- auth ----------

def status():
    tok = _read(TOKEN) or {}
    return {"configured": bool(_client()), "connected": bool(tok.get("refresh_token")),
            "channel": tok.get("channel")}


def auth_url(redirect_uri):
    c = _client()
    if not c:
        raise RuntimeError("Add youtube/client_secret.json first")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    with _lock:
        now = time.time()
        for k in [k for k, v in _pending.items() if now - v[2] > 900]:
            del _pending[k]
        _pending[state] = (verifier, redirect_uri, now)
    q = {"client_id": c["client_id"], "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPES,
         "access_type": "offline", "prompt": "consent", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def finish_auth(state, code):
    with _lock:
        p = _pending.pop(state or "", None)
    if not p:
        raise RuntimeError("Sign-in expired or didn't start here. Press CONNECT YOUTUBE again.")
    verifier, redirect_uri, _ = p
    c = _client()
    tok = _post_form(TOKEN_URL, {"code": code, "client_id": c["client_id"], "client_secret": c["client_secret"],
                                 "redirect_uri": redirect_uri, "grant_type": "authorization_code",
                                 "code_verifier": verifier})
    if not tok.get("refresh_token"):
        raise RuntimeError("Google didn't return a refresh token. Remove the app at myaccount.google.com/permissions and connect again.")
    tok["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
    _write(TOKEN, tok)
    try:
        tok["channel"] = _channel_name(tok["access_token"])
        _write(TOKEN, tok)
    except Exception:
        pass
    return tok.get("channel")


def disconnect():
    TOKEN.unlink(missing_ok=True)


def _access_token():
    tok = _read(TOKEN) or {}
    if not tok.get("refresh_token"):
        raise RuntimeError("YouTube isn't connected")
    if tok.get("access_token") and time.time() < tok.get("expires_at", 0):
        return tok["access_token"]
    c = _client()
    if not c:
        raise RuntimeError("youtube/client_secret.json is missing")
    new = _post_form(TOKEN_URL, {"client_id": c["client_id"], "client_secret": c["client_secret"],
                                 "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    tok.update(access_token=new["access_token"], expires_at=time.time() + new.get("expires_in", 3600) - 60)
    _write(TOKEN, tok)
    return tok["access_token"]


def _channel_name(access):
    req = urllib.request.Request("https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
                                 headers={"Authorization": f"Bearer {access}"})
    with urllib.request.urlopen(req, timeout=20, context=_CTX) as r:
        items = json.load(r).get("items") or []
    return items[0]["snippet"]["title"] if items else None


# ---------- upload records ----------

def records(run_dir):
    return _read(run_dir / "youtube.json", {}) or {}


def _record(run_dir, fname, **kw):
    with _lock:
        recs = records(run_dir)
        recs.setdefault(fname, {}).update(kw, updated=time.time())
        _write(run_dir / "youtube.json", recs, 0o644)


def busy(run_dir, fname):
    r = records(run_dir).get(fname) or {}
    return r.get("state") == "uploading" and time.time() - r.get("updated", 0) < 300


# ---------- upload ----------

def start_upload(run_dir, video, title, description, privacy):
    title = " ".join(str(title or "").split())[:100]
    if not title:
        raise ValueError("Title can't be empty")
    if "<" in title or ">" in title:
        raise ValueError("YouTube titles can't contain < or >")
    description = str(description or "")[:5000].replace("<", "‹").replace(">", "›")
    if privacy not in PRIVACY:
        raise ValueError("bad privacy setting")
    if not status()["connected"]:
        raise RuntimeError("YouTube isn't connected")
    if busy(run_dir, video.name):
        raise RuntimeError("That clip is already uploading")
    _record(run_dir, video.name, state="uploading", progress=0.0, error=None, title=title, privacy=privacy,
            started=time.time())
    threading.Thread(target=_upload, args=(run_dir, video, title, description, privacy), daemon=True).start()


def _upload(run_dir, video, title, description, privacy):
    try:
        size = video.stat().st_size
        meta = {"snippet": {"title": title, "description": description, "categoryId": "22"},
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
        req = urllib.request.Request(UPLOAD_URL, data=json.dumps(meta).encode(), method="POST", headers={
            "Authorization": f"Bearer {_access_token()}", "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
        try:
            with urllib.request.urlopen(req, timeout=60, context=_CTX) as r:
                session = r.headers["Location"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(_google_error(e)) from None

        sent, result, tries = 0, None, 0
        with open(video, "rb") as fh:
            while result is None:
                fh.seek(sent)
                chunk = fh.read(CHUNK)
                end = sent + len(chunk) - 1
                put = urllib.request.Request(session, data=chunk, method="PUT", headers={
                    "Authorization": f"Bearer {_access_token()}", "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {sent}-{end}/{size}"})
                try:
                    with urllib.request.urlopen(put, timeout=300, context=_CTX) as r:
                        result = json.load(r)
                except urllib.error.HTTPError as e:
                    if e.code == 308:  # chunk accepted, keep going
                        rng = e.headers.get("Range")
                        sent = int(rng.split("-")[1]) + 1 if rng else 0
                        tries = 0
                    elif e.code >= 500 and tries < 5:
                        tries += 1
                        time.sleep(2 ** tries)
                        continue
                    else:
                        raise RuntimeError(_google_error(e)) from None
                except (urllib.error.URLError, TimeoutError, ConnectionError):
                    if tries >= 5:
                        raise RuntimeError("Lost connection to YouTube while uploading") from None
                    tries += 1
                    time.sleep(2 ** tries)
                    continue
                _record(run_dir, video.name, progress=min(0.99, sent / max(size, 1)))
        vid = result["id"]
        got = (result.get("status") or {}).get("privacyStatus", privacy)
        _record(run_dir, video.name, state="done", progress=1.0, video_id=vid, privacy=got,
                url=f"https://youtube.com/shorts/{vid}", studio=f"https://studio.youtube.com/video/{vid}/edit",
                finished=time.time())
    except Exception as e:
        _record(run_dir, video.name, state="error", error=str(e) or e.__class__.__name__)

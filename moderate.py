"""VMContent moderation bot.

Runs on a schedule (GitHub Actions). For every video with status 'pending':
  1. downloads it from Supabase Storage,
  2. extracts audio and transcribes it offline with Vosk,
  3. checks the transcript against the same banned_words / allowed_words tables
     the database uses for comments and descriptions,
  4. approves it (and uploads a thumbnail) or rejects it with a reason and a timestamp.

No paid AI is involved: only a keyword list and an offline speech recogniser.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import wave

URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
MODEL_DIR = os.environ.get("VOSK_MODEL", "model")
MAX_DURATION_SEC = 62
BATCH = 15

TRANSLATE = str.maketrans("aeopcyxkmtbhё03@$6", "аеорсухкмтвнеозасб")


def api(method, path, body=None, headers=None, raw=False):
    h = {"apikey": KEY, "Authorization": "Bearer " + KEY}
    data = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        else:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    req = urllib.request.Request(URL + path, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=180) as resp:
        content = resp.read()
    if raw:
        return content
    return json.loads(content) if content else None


def normalize(token):
    t = token.lower().translate(TRANSLATE)
    t = re.sub(r"[^а-яa-z]", "", t)
    return re.sub(r"(.)\1+", r"\1", t)


class WordFilter:
    def __init__(self):
        self.banned = [(normalize(w["word"]), w["mode"], w["reason"])
                       for w in api("GET", "/rest/v1/banned_words?select=word,mode,reason")]
        self.allowed = [normalize(w["word"])
                        for w in api("GET", "/rest/v1/allowed_words?select=word")]

    def reason(self, word):
        if re.search(r"[а-яёa-z]\*+[а-яёa-z]", word.lower()):
            return "Нецензурная лексика"
        tok = normalize(word)
        if len(tok) < 2:
            return None
        if any(tok.startswith(a) for a in self.allowed if a):
            return None
        for root, mode, reason in self.banned:
            if not root:
                continue
            if (mode == "any" and root in tok) or \
               (mode == "start" and tok.startswith(root)) or \
               (mode == "exact" and tok == root):
                return reason
        return None


def run(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def probe(path):
    res = run(["ffprobe", "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", path])
    if res.returncode != 0:
        return None
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams", [])
    duration = float(info.get("format", {}).get("duration") or 0)
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return duration, has_video, has_audio


def transcribe(model, video_path, workdir):
    from vosk import KaldiRecognizer
    wav_path = os.path.join(workdir, "audio.wav")
    res = run(["ffmpeg", "-y", "-loglevel", "error", "-i", video_path,
               "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav_path])
    if res.returncode != 0:
        return []
    words = []
    with wave.open(wav_path, "rb") as wf:
        rec = KaldiRecognizer(model, wf.getframerate())
        rec.SetWords(True)
        while True:
            data = wf.readframes(8000)
            if not data:
                break
            if rec.AcceptWaveform(data):
                words += json.loads(rec.Result()).get("result", [])
        words += json.loads(rec.FinalResult()).get("result", [])
    return words


def make_thumb(video_path, duration, workdir):
    thumb = os.path.join(workdir, "thumb.jpg")
    at = "%.2f" % min(1.0, max(duration / 2, 0))
    res = run(["ffmpeg", "-y", "-loglevel", "error", "-ss", at, "-i", video_path,
               "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5", thumb])
    if res.returncode != 0 or not os.path.exists(thumb):
        return None
    return thumb


def fmt_time(sec):
    sec = int(sec)
    return "%d:%02d" % (sec // 60, sec % 60)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def storage_path(bucket, name):
    return "/storage/v1/object/%s/%s" % (bucket, urllib.parse.quote(name))


def reject(video, reason):
    print("  REJECT:", reason)
    api("PATCH", "/rest/v1/videos?id=eq." + video["id"],
        {"status": "rejected", "reject_reason": reason, "checked_at": now_iso()},
        headers={"Prefer": "return=minimal"})
    try:
        api("DELETE", storage_path("videos", video["video_path"]))
    except urllib.error.HTTPError as e:
        print("  could not delete file:", e)
    try:
        api("POST", "/rest/v1/rpc/vm_add_strike", {"uid": video["author_id"]})
    except urllib.error.HTTPError as e:
        print("  could not add strike:", e)


def approve(video, duration, thumb):
    patch = {"status": "approved", "reject_reason": None,
             "duration_sec": int(round(duration)), "checked_at": now_iso()}
    if thumb:
        name = video["id"] + ".jpg"
        with open(thumb, "rb") as f:
            api("POST", storage_path("thumbs", name), f.read(),
                headers={"Content-Type": "image/jpeg", "x-upsert": "true"})
        patch["thumb_path"] = name
    api("PATCH", "/rest/v1/videos?id=eq." + video["id"], patch,
        headers={"Prefer": "return=minimal"})
    print("  APPROVED")


def fetch_pending():
    return api("GET", "/rest/v1/videos?select=id,author_id,video_path,description"
                      "&status=eq.pending&order=created_at.asc&limit=%d" % BATCH)


def moderate_one(model, word_filter, video):
    print("video", video["id"])
    if not video["video_path"].startswith(video["author_id"] + "/"):
        reject(video, "Файл загружен неправильно, попробуйте ещё раз")
        return
    with tempfile.TemporaryDirectory() as workdir:
        local = os.path.join(workdir, "video")
        try:
            with open(local, "wb") as f:
                f.write(api("GET", storage_path("videos", video["video_path"]), raw=True))
        except urllib.error.HTTPError as e:
            print("  download failed:", e)
            if e.code in (400, 404):
                reject(video, "Видео не найдено на сервере, загрузите его ещё раз")
            return

        info = probe(local)
        if info is None or not info[1]:
            reject(video, "Файл не похож на видео")
            return
        duration, _, has_audio = info
        if duration > MAX_DURATION_SEC:
            reject(video, "Видео длиннее 60 секунд")
            return

        if has_audio:
            for w in transcribe(model, local, workdir):
                reason = word_filter.reason(w.get("word", ""))
                if reason:
                    reject(video, "%s в речи на %s" % (reason, fmt_time(w.get("start", 0))))
                    return

        approve(video, duration, make_thumb(local, duration, workdir))


def main():
    if not URL or not KEY:
        print("SUPABASE_URL / SUPABASE_SERVICE_KEY are not set")
        return 1

    pending = fetch_pending()
    if "--check" in sys.argv:
        out = os.environ.get("GITHUB_OUTPUT")
        line = "pending=%d\n" % len(pending)
        if out:
            with open(out, "a") as f:
                f.write(line)
        print(line.strip())
        return 0

    if not pending:
        print("nothing to moderate")
        return 0

    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    model = Model(MODEL_DIR)
    word_filter = WordFilter()

    seen = set()
    while pending:
        for video in pending:
            seen.add(video["id"])
            try:
                moderate_one(model, word_filter, video)
            except Exception as e:  # keep going with the rest of the queue
                print("  error:", repr(e))
        pending = [v for v in fetch_pending() if v["id"] not in seen]
    return 0


if __name__ == "__main__":
    sys.exit(main())

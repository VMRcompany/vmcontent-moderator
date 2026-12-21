"""VMContent moderation bot.

Runs on a schedule (GitHub Actions). For every video with status 'pending':
  1. downloads it from Backblaze B2 (pending/...),
  2. cuts the part chosen by the author (at most 4:30) and re-encodes it to 480p H.264
     (about 20-30 MB for 4:30), then transcribes the audio offline with Vosk,
  3. checks the transcript against the same banned_words / allowed_words tables
     the database uses for comments, channel names and descriptions,
  4. approves it (moves it to public/, makes a thumbnail) or rejects it with a reason and a timestamp.
Also deletes files of removed videos/channels (storage_trash) from B2.

No paid AI is involved: only a keyword list and an offline speech recogniser.
"""

import concurrent.futures
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave

URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
B2_KEY_ID = os.environ.get("B2_KEY_ID", "")
B2_APP_KEY = os.environ.get("B2_APP_KEY", "")
B2_BUCKET = os.environ.get("B2_BUCKET", "")
B2_REGION = os.environ.get("B2_REGION", "")
MODEL_DIR = os.environ.get("VOSK_MODEL", "model")
MAX_DURATION_SEC = 270
SHORT_SIDE = 480
VIDEO_KBPS = 600  # Russian mobile networks often give only ~0.5 Mbit/s without VPN
BATCH = 10
WORKERS = 4  # GitHub runners have 4 CPU cores

TRANSLATE = str.maketrans("aeopcyxkmtbhё03@$6", "аеорсухкмтвнеозасб")


def api(method, path, body=None, headers=None):
    h = {"apikey": KEY}
    if KEY.startswith("eyJ"):  # legacy JWT service key; new sb_secret_ keys go only in apikey
        h["Authorization"] = "Bearer " + KEY
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    if headers:
        h.update(headers)
    req = urllib.request.Request(URL + path, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=180) as resp:
        content = resp.read()
    return json.loads(content) if content else None


def s3():
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3",
        endpoint_url="https://s3.%s.backblazeb2.com" % B2_REGION,
        aws_access_key_id=B2_KEY_ID,
        aws_secret_access_key=B2_APP_KEY,
        region_name=B2_REGION,
        config=Config(signature_version="s3v4", retries={"max_attempts": 5}),
    )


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
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    width = height = 0
    if video:
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        rotate = str((video.get("tags") or {}).get("rotate", "0"))
        for side in video.get("side_data_list") or []:
            if "rotation" in side:
                rotate = str(abs(int(side["rotation"])))
        if rotate in ("90", "270"):
            width, height = height, width
    return duration, video is not None, has_audio, width, height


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


def already_small(path, duration):
    """True for files the app has already compressed: H.264, short side <= 480, ~1 Mbit/s, <= 30 fps."""
    res = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
    if res.returncode != 0:
        return False
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video or video.get("codec_name") != "h264" or any(a.get("codec_name") != "aac" for a in audio):
        return False
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    num, _, den = str(video.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num or 0) / float(den or 1) if float(den or 1) else 0
    kbps = os.path.getsize(path) * 8 / 1000 / max(duration, 1)
    return 0 < min(w, h) <= SHORT_SIDE and fps <= 31 and kbps <= (VIDEO_KBPS + 64) * 1.2


def remux(src, workdir):
    out = os.path.join(workdir, "out.mp4")
    res = run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-map", "0:v:0", "-map", "0:a:0?",
               "-c", "copy", "-movflags", "+faststart", out])
    return out if res.returncode == 0 and os.path.exists(out) else None


def transcode(src, start, end, workdir):
    """Cuts [start, end) and re-encodes to H.264 with the short side at most 480 px, 30 fps."""
    out = os.path.join(workdir, "out.mp4")
    scale = "scale='if(gt(iw,ih),-2,min(%d,iw))':'if(gt(iw,ih),min(%d,ih),-2)'" % (SHORT_SIDE, SHORT_SIDE)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", "%.3f" % start, "-i", src,
           "-t", "%.3f" % (end - start), "-map", "0:v:0", "-map", "0:a:0?",
           "-vf", scale, "-fpsmax", "30",
           "-c:v", "libx264", "-preset", "medium", "-crf", "26", "-profile:v", "main", "-pix_fmt", "yuv420p",
           "-maxrate", "%dk" % VIDEO_KBPS, "-bufsize", "%dk" % (VIDEO_KBPS * 2),
           "-c:a", "aac", "-b:a", "64k", "-ac", "2",
           "-movflags", "+faststart", out]
    res = run(cmd)
    if res.returncode != 0 or not os.path.exists(out):
        print("  ffmpeg:", res.stderr[-500:])
        return None
    return out


def make_thumb(video_path, duration, workdir):
    thumb = os.path.join(workdir, "thumb.jpg")
    at = "%.2f" % min(1.0, max(duration / 2, 0))
    res = run(["ffmpeg", "-y", "-loglevel", "error", "-ss", at, "-i", video_path,
               "-frames:v", "1", "-vf", "scale='min(540,iw)':-2", "-q:v", "4", thumb])
    if res.returncode != 0 or not os.path.exists(thumb):
        return None
    return thumb


def fmt_time(sec):
    sec = int(sec)
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, sec // 60 % 60, sec % 60)
    return "%d:%02d" % (sec // 60, sec % 60)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def reject(client, video, reason):
    print("  REJECT:", reason)
    api("PATCH", "/rest/v1/videos?id=eq." + video["id"],
        {"status": "rejected", "reject_reason": reason, "checked_at": now_iso()},
        headers={"Prefer": "return=minimal"})
    try:
        client.delete_object(Bucket=B2_BUCKET, Key=video["storage_key"])
    except Exception as e:
        print("  could not delete file:", e)
    try:
        api("POST", "/rest/v1/rpc/vm_add_strike", {"uid": video["author_id"]})
    except urllib.error.HTTPError as e:
        print("  could not add strike:", e)


def approve(client, video, path, info, thumb):
    duration, _, _, width, height = info
    pending_key = video["storage_key"]
    public_key = "public/videos/%s/%s.mp4" % (video["author_id"], video["id"])
    client.upload_file(path, B2_BUCKET, public_key, ExtraArgs={"ContentType": "video/mp4"})
    patch = {"status": "approved", "reject_reason": None, "storage_key": public_key,
             "size_bytes": os.path.getsize(path),
             "duration_sec": min(MAX_DURATION_SEC, int(round(duration))), "width": width, "height": height,
             "checked_at": now_iso()}
    if thumb:
        thumb_key = "public/thumbs/%s.jpg" % video["id"]
        client.upload_file(thumb, B2_BUCKET, thumb_key, ExtraArgs={"ContentType": "image/jpeg"})
        patch["thumb_key"] = thumb_key
    api("PATCH", "/rest/v1/videos?id=eq." + video["id"], patch, headers={"Prefer": "return=minimal"})
    client.delete_object(Bucket=B2_BUCKET, Key=pending_key)
    print("  APPROVED")


def fetch_pending():
    return api("GET", "/rest/v1/videos?select=id,author_id,storage_key,description,trim_start,trim_end"
                      "&status=eq.pending&order=created_at.asc&limit=%d" % BATCH)


def fetch_trash():
    return api("GET", "/rest/v1/storage_trash?select=key&limit=500")


def empty_trash(client):
    for row in fetch_trash():
        key = row["key"]
        try:
            client.delete_object(Bucket=B2_BUCKET, Key=key)
        except Exception as e:
            print("trash delete failed:", key, e)
            continue
        api("DELETE", "/rest/v1/storage_trash?key=eq." + urllib.request.quote(key, safe=""),
            headers={"Prefer": "return=minimal"})
        print("trash removed:", key)


def moderate_one(client, model, word_filter, video):
    print("video", video["id"])
    if not video["storage_key"].startswith("pending/" + video["author_id"] + "/"):
        reject(client, video, "Файл загружен неправильно, попробуйте ещё раз")
        return
    with tempfile.TemporaryDirectory() as workdir:
        local = os.path.join(workdir, "video")
        try:
            client.download_file(B2_BUCKET, video["storage_key"], local)
        except Exception as e:
            print("  download failed:", e)
            if "404" in str(e) or "Not Found" in str(e):
                reject(client, video, "Видео не загрузилось до конца, отправьте его ещё раз")
            return

        info = probe(local)
        if info is None or not info[1]:
            reject(client, video, "Файл не похож на видео")
            return
        start = max(0.0, float(video.get("trim_start") or 0))
        end = float(video.get("trim_end") or info[0])
        end = min(end, info[0], start + MAX_DURATION_SEC)
        if end - start < 1:
            reject(client, video, "Выбранный кусок видео слишком короткий")
            return

        whole = start == 0 and end >= info[0] - 0.5
        out = None
        if whole and already_small(local, info[0]):
            out = remux(local, workdir)
        if out is None:
            out = transcode(local, start, end, workdir)
        os.remove(local)
        info = probe(out) if out else None
        if info is None or not info[1]:
            reject(client, video, "Не удалось обработать видео, попробуйте другой файл")
            return
        duration, _, has_audio, _, _ = info

        if has_audio:
            for w in transcribe(model, out, workdir):
                reason = word_filter.reason(w.get("word", ""))
                if reason:
                    reject(client, video, "%s в речи на %s" % (reason, fmt_time(w.get("start", 0))))
                    return

        approve(client, video, out, info, make_thumb(out, duration, workdir))


def main():
    if not URL or not KEY:
        print("SUPABASE_URL / SUPABASE_SERVICE_KEY are not set")
        return 1

    pending = fetch_pending()
    trash = fetch_trash()
    if "--check" in sys.argv:
        work = 1 if (pending or trash) else 0
        out = os.environ.get("GITHUB_OUTPUT")
        line = "pending=%d\n" % (len(pending) + len(trash))
        if out:
            with open(out, "a") as f:
                f.write(line)
        print(line.strip(), "work" if work else "idle")
        return 0

    if "--loop" in sys.argv:
        return loop(int(sys.argv[sys.argv.index("--loop") + 1]))

    client = s3()
    if trash:
        empty_trash(client)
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
                moderate_one(client, model, word_filter, video)
            except Exception as e:  # keep going with the rest of the queue
                print("  error:", repr(e))
        pending = [v for v in fetch_pending() if v["id"] not in seen]
    return 0


AVATAR_MAX = 1024 * 1024


def clean_avatars(client):
    """Logos are uploaded straight to B2 by presigned links, so oversized or non-image files are removed here."""
    token = None
    while True:
        kwargs = {"Bucket": B2_BUCKET, "Prefix": "public/avatars/"}
        if token:
            kwargs["ContinuationToken"] = token
        page = client.list_objects_v2(**kwargs)
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if obj["Size"] > AVATAR_MAX or not key.lower().endswith((".jpg", ".png", ".webp")):
                client.delete_object(Bucket=B2_BUCKET, Key=key)
                print("bad avatar removed:", key, obj["Size"])
        if not page.get("IsTruncated"):
            return
        token = page.get("NextContinuationToken")


def loop(seconds):
    """Keeps watching the queue so a new review is checked within seconds, not on the next cron tick."""
    from vosk import Model, SetLogLevel
    SetLogLevel(-1)
    client = s3()
    model = Model(MODEL_DIR)
    deadline = time.time() + seconds
    word_filter, filter_loaded = None, 0
    failures = {}
    running = {}
    last_cleanup = 0
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS)

    def work(video, words):
        try:
            moderate_one(client, model, words, video)
        except Exception as e:
            failures[video["id"]] = failures.get(video["id"], 0) + 1
            print("  error:", video["id"], repr(e))

    while time.time() < deadline:
        try:
            for vid in [v for v, f in running.items() if f.done()]:
                del running[vid]
            if time.time() - filter_loaded > 600:
                word_filter, filter_loaded = WordFilter(), time.time()
            if time.time() - last_cleanup > 600:
                last_cleanup = time.time()
                empty_trash(client)
                clean_avatars(client)
            if len(running) < WORKERS:
                for video in fetch_pending():
                    if len(running) >= WORKERS:
                        break
                    if video["id"] in running or failures.get(video["id"], 0) >= 3:
                        continue
                    running[video["id"]] = pool.submit(work, video, word_filter)
        except Exception as e:  # network hiccup: wait and poll again
            print("poll error:", repr(e))
        time.sleep(5)
    pool.shutdown(wait=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""VMContent moderation bot.

Runs on a schedule (GitHub Actions). For every video with status 'pending':
  1. downloads it from Backblaze B2 (pending/...),
  2. extracts audio and transcribes it offline with Vosk,
  3. checks the transcript against the same banned_words / allowed_words tables
     the database uses for comments, channel names and descriptions,
  4. approves it (moves it to public/, makes a thumbnail) or rejects it with a reason and a timestamp.
Also deletes files of removed videos/channels (storage_trash) from B2.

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
import urllib.request
import wave

URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
B2_KEY_ID = os.environ.get("B2_KEY_ID", "")
B2_APP_KEY = os.environ.get("B2_APP_KEY", "")
B2_BUCKET = os.environ.get("B2_BUCKET", "")
B2_REGION = os.environ.get("B2_REGION", "")
MODEL_DIR = os.environ.get("VOSK_MODEL", "model")
MAX_DURATION_SEC = 30 * 60
BATCH = 10

TRANSLATE = str.maketrans("aeopcyxkmtbhё03@$6", "аеорсухкмтвнеозасб")


def api(method, path, body=None, headers=None):
    h = {"apikey": KEY, "Authorization": "Bearer " + KEY}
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


def approve(client, video, info, thumb):
    duration, _, _, width, height = info
    pending_key = video["storage_key"]
    public_key = "public/videos/" + pending_key[len("pending/"):]
    client.copy_object(Bucket=B2_BUCKET, Key=public_key,
                       CopySource={"Bucket": B2_BUCKET, "Key": pending_key})
    patch = {"status": "approved", "reject_reason": None, "storage_key": public_key,
             "duration_sec": int(round(duration)), "width": width, "height": height,
             "checked_at": now_iso()}
    if thumb:
        thumb_key = "public/thumbs/%s.jpg" % video["id"]
        client.upload_file(thumb, B2_BUCKET, thumb_key, ExtraArgs={"ContentType": "image/jpeg"})
        patch["thumb_key"] = thumb_key
    api("PATCH", "/rest/v1/videos?id=eq." + video["id"], patch, headers={"Prefer": "return=minimal"})
    client.delete_object(Bucket=B2_BUCKET, Key=pending_key)
    print("  APPROVED")


def fetch_pending():
    return api("GET", "/rest/v1/videos?select=id,author_id,storage_key,description"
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
        duration, _, has_audio, _, _ = info
        if duration > MAX_DURATION_SEC:
            reject(client, video, "Видео длиннее 30 минут")
            return

        if has_audio:
            for w in transcribe(model, local, workdir):
                reason = word_filter.reason(w.get("word", ""))
                if reason:
                    reject(client, video, "%s в речи на %s" % (reason, fmt_time(w.get("start", 0))))
                    return

        approve(client, video, info, make_thumb(local, duration, workdir))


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


if __name__ == "__main__":
    sys.exit(main())

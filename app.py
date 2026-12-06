#!/usr/bin/env python3
"""
YouTube ダウンローダー Web版 (Flask + yt-dlp)

起動:
  pip install -r requirements.txt
  python app.py
  → http://127.0.0.1:5000 をブラウザで開く

環境変数:
  HOST         待ち受けアドレス (既定: 127.0.0.1)
  PORT         ポート (既定: 5000)
  MAX_JOBS     同時ダウンロード数 (既定: 2)
  MAX_MINUTES  受け付ける動画の最大長・分 (既定: 120)
  ACCESS_TOKEN 設定すると、アクセス時に ?token=... が必要になる

ffmpeg が必要です (映像と音声の結合、mp3変換)。
"""

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file

app = Flask(__name__)

BASE_DIR = Path(tempfile.gettempdir()) / "ytweb"
BASE_DIR.mkdir(exist_ok=True)

JOBS = {}
SLOTS = threading.BoundedSemaphore(int(os.environ.get("MAX_JOBS", "2")))
MAX_SECONDS = int(os.environ.get("MAX_MINUTES", "120")) * 60
FILE_TTL = 60 * 60  # 生成したファイルは1時間で削除
TOKEN = os.environ.get("ACCESS_TOKEN", "")

ALLOWED_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com",
    "music.youtube.com", "youtu.be",
}
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def valid_url(url):
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and (p.hostname or "").lower() in ALLOWED_HOSTS


def clean_error(e):
    return ANSI.sub("", str(e)).replace("ERROR: ", "")[:300]


@app.before_request
def check_token():
    if not TOKEN:
        return
    supplied = request.args.get("token") or request.headers.get("X-Token", "")
    if supplied != TOKEN:
        abort(401)


def run_job(job_id, url, mode, quality, audio_format):
    job = JOBS[job_id]
    outdir = BASE_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                job["progress"] = round(d["downloaded_bytes"] / total * 100, 1)
        elif d["status"] == "finished":
            job["status"] = "processing"

    opts = {
        "outtmpl": str(outdir / "%(title).150B.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 5,
        "progress_hooks": [hook],
    }
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": audio_format,
            "preferredquality": "192",
        }]
    else:
        if quality == "best":
            opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        else:
            h = int(quality)
            opts["format"] = (f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/"
                              f"bv*[height<={h}]+ba/b[height<={h}]/b")
        opts["merge_output_format"] = "mp4"

    try:
        with SLOTS:
            job["status"] = "downloading"
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if (info.get("duration") or 0) > MAX_SECONDS:
                    raise ValueError(f"動画が長すぎます(上限 {MAX_SECONDS // 60} 分)")
                ydl.process_ie_result(info, download=True)
        files = [f for f in outdir.iterdir()
                 if f.is_file() and f.suffix not in (".part", ".ytdl", ".temp")]
        if not files:
            raise RuntimeError("ファイルが生成されませんでした")
        result = max(files, key=lambda f: f.stat().st_size)
        job.update(status="done", progress=100, file=result.name)
    except Exception as e:  # noqa: BLE001
        job.update(status="error", error=clean_error(e))


def cleanup_loop():
    while True:
        time.sleep(600)
        now = time.time()
        for d in BASE_DIR.iterdir():
            try:
                if d.is_dir() and now - d.stat().st_mtime > FILE_TTL:
                    shutil.rmtree(d, ignore_errors=True)
                    JOBS.pop(d.name, None)
            except OSError:
                pass


@app.post("/api/info")
def api_info():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not valid_url(url):
        return jsonify(error="YouTube の URL を入力してください"), 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=clean_error(e)), 400
    return jsonify(
        title=info.get("title"),
        uploader=info.get("uploader"),
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
    )


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()
    mode = data.get("mode", "video")
    quality = str(data.get("quality", "best"))
    audio_format = data.get("audio_format", "mp3")

    if not valid_url(url):
        return jsonify(error="YouTube の URL を入力してください"), 400
    if mode not in ("video", "audio"):
        return jsonify(error="形式が正しくありません"), 400
    if quality not in ("best", "1080", "720", "480", "360"):
        return jsonify(error="画質が正しくありません"), 400
    if audio_format not in ("mp3", "m4a", "opus", "wav", "flac"):
        return jsonify(error="音声形式が正しくありません"), 400

    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"status": "queued", "progress": 0}
    threading.Thread(
        target=run_job, args=(job_id, url, mode, quality, audio_format), daemon=True
    ).start()
    return jsonify(job_id=job_id)


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="ジョブが見つかりません"), 404
    return jsonify(job)


@app.get("/api/file/<job_id>")
def api_file(job_id):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "done":
        abort(404)
    path = BASE_DIR / job_id / job["file"]
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=path.name)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>動画ダウンローダー</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Zen+Kaku+Gothic+New:wght@400;500;700;900&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#E6EBEF; --panel:#F8FAFB; --ink:#121B24; --muted:#5B6874;
  --line:#C5CED6; --accent:#0E7C7B; --accent-ink:#fff; --danger:#B3261E; --track:#D5DDE3;
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#10171D; --panel:#19232B; --ink:#E7EDF1; --muted:#93A1AD;
    --line:#2C3A45; --accent:#3CC5C2; --accent-ink:#0A1519; --danger:#FF8A80; --track:#26343F;
  }
}
*{box-sizing:border-box}
html,body{margin:0}
body{
  background:var(--bg); color:var(--ink);
  font-family:"Zen Kaku Gothic New","Hiragino Sans","Noto Sans JP","Yu Gothic",sans-serif;
  line-height:1.7; padding:48px 20px 80px;
}
main{max-width:640px;margin:0 auto}
h1{font-size:clamp(2rem,6vw,3rem);font-weight:900;line-height:1.15;margin:0 0 8px;letter-spacing:-.01em}
.lead{color:var(--muted);margin:0 0 32px}
form.url{display:flex;gap:8px}
input[type=url]{
  flex:1;min-width:0;font:inherit;color:inherit;background:var(--panel);
  border:1.5px solid var(--line);border-radius:10px;padding:12px 14px;
}
input[type=url]:focus,select:focus,button:focus-visible,a:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
button{
  font:inherit;font-weight:700;cursor:pointer;border:0;border-radius:10px;padding:12px 20px;
  background:var(--accent);color:var(--accent-ink);
}
button:disabled{opacity:.5;cursor:default}
button.ghost{background:transparent;color:var(--ink);border:1.5px solid var(--line)}
#msg{min-height:1.7em;margin:10px 0 0;color:var(--danger);font-size:.95rem}
#preview{display:none;margin-top:20px;background:var(--panel);border:1.5px solid var(--line);border-radius:14px;overflow:hidden}
#preview img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover;background:var(--track)}
.body{padding:18px 20px 20px}
.title{font-weight:700;font-size:1.1rem;margin:0}
.meta{color:var(--muted);font-size:.9rem;margin:2px 0 16px}
.opts{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-bottom:16px}
.seg{display:inline-flex;border:1.5px solid var(--line);border-radius:10px;overflow:hidden}
.seg input{position:absolute;opacity:0;pointer-events:none}
.seg label{padding:8px 16px;cursor:pointer;font-weight:500}
.seg input:checked+label{background:var(--ink);color:var(--bg);font-weight:700}
.seg input:focus-visible+label{outline:3px solid var(--accent);outline-offset:-3px}
select{font:inherit;color:inherit;background:var(--panel);border:1.5px solid var(--line);border-radius:10px;padding:8px 12px}
h2{font-size:1.1rem;margin:40px 0 12px}
.job{background:var(--panel);border:1.5px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:10px}
.job .name{font-weight:500;margin:0;overflow-wrap:anywhere}
.job .state{color:var(--muted);font-size:.9rem;margin:2px 0 8px}
.job.error .state{color:var(--danger)}
.bar{height:6px;border-radius:3px;background:var(--track);overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--accent);transition:width .3s}
.job a.save{display:inline-block;margin-top:10px;padding:8px 16px;border-radius:10px;background:var(--accent);color:var(--accent-ink);font-weight:700;text-decoration:none}
.note{margin-top:48px;color:var(--muted);font-size:.85rem}
@media (prefers-reduced-motion:reduce){.bar i{transition:none}}
@media (max-width:480px){form.url{flex-direction:column}}
</style>
</head>
<body>
<main>
  <h1>動画ダウンローダー</h1>
  <p class="lead">YouTube の URL を貼り付けて、動画または音声を保存します。</p>

  <form class="url" id="urlForm">
    <input type="url" id="url" placeholder="https://www.youtube.com/watch?v=..." required aria-label="YouTube の URL">
    <button type="submit" id="checkBtn">動画を確認</button>
  </form>
  <p id="msg" role="alert"></p>

  <section id="preview" aria-live="polite">
    <img id="thumb" alt="">
    <div class="body">
      <p class="title" id="vTitle"></p>
      <p class="meta" id="vMeta"></p>
      <div class="opts">
        <div class="seg" role="radiogroup" aria-label="保存形式">
          <input type="radio" name="mode" id="m-video" value="video" checked><label for="m-video">動画</label>
          <input type="radio" name="mode" id="m-audio" value="audio"><label for="m-audio">音声のみ</label>
        </div>
        <select id="quality" aria-label="画質">
          <option value="best">最高画質</option>
          <option value="1080">1080p まで</option>
          <option value="720">720p まで</option>
          <option value="480">480p まで</option>
          <option value="360">360p まで</option>
        </select>
        <select id="afmt" aria-label="音声形式" hidden>
          <option value="mp3">mp3</option>
          <option value="m4a">m4a</option>
          <option value="opus">opus</option>
          <option value="flac">flac</option>
          <option value="wav">wav</option>
        </select>
      </div>
      <button id="dlBtn" type="button">ダウンロードを開始</button>
    </div>
  </section>

  <section id="jobsWrap" hidden>
    <h2>ダウンロード状況</h2>
    <div id="jobs"></div>
  </section>

  <p class="note">自分に権利のある動画、または権利者が許可しているコンテンツの個人利用にお使いください。生成したファイルは1時間後に削除されます。</p>
</main>

<script>
const $ = s => document.querySelector(s);
const params = new URLSearchParams(location.search);
const token = params.get("token");
const withToken = p => token ? p + (p.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(token) : p;

async function api(path, body) {
  const r = await fetch(withToken(path), {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "エラーが発生しました");
  return j;
}

function fmtDuration(s) {
  if (!s) return "";
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
  return h ? `${h}時間${m}分${sec}秒` : `${m}分${sec}秒`;
}

let currentUrl = "";

$("#urlForm").addEventListener("submit", async e => {
  e.preventDefault();
  const url = $("#url").value.trim();
  $("#msg").textContent = "";
  $("#preview").style.display = "none";
  $("#checkBtn").disabled = true;
  $("#checkBtn").textContent = "確認中...";
  try {
    const info = await api("/api/info", {url});
    currentUrl = url;
    $("#thumb").src = info.thumbnail || "";
    $("#vTitle").textContent = info.title || "(タイトルなし)";
    $("#vMeta").textContent = [info.uploader, fmtDuration(info.duration)].filter(Boolean).join(" / ");
    $("#preview").style.display = "block";
  } catch (err) {
    $("#msg").textContent = err.message;
  } finally {
    $("#checkBtn").disabled = false;
    $("#checkBtn").textContent = "動画を確認";
  }
});

document.querySelectorAll("input[name=mode]").forEach(r => r.addEventListener("change", () => {
  const audio = $("#m-audio").checked;
  $("#quality").hidden = audio;
  $("#afmt").hidden = !audio;
}));

$("#dlBtn").addEventListener("click", async () => {
  const mode = $("#m-audio").checked ? "audio" : "video";
  $("#msg").textContent = "";
  $("#dlBtn").disabled = true;
  try {
    const {job_id} = await api("/api/download", {
      url: currentUrl, mode,
      quality: $("#quality").value,
      audio_format: $("#afmt").value
    });
    addJob(job_id, $("#vTitle").textContent);
  } catch (err) {
    $("#msg").textContent = err.message;
  } finally {
    $("#dlBtn").disabled = false;
  }
});

function addJob(id, title) {
  $("#jobsWrap").hidden = false;
  const el = document.createElement("div");
  el.className = "job";
  el.innerHTML = '<p class="name"></p><p class="state">待機中...</p><div class="bar"><i></i></div>';
  el.querySelector(".name").textContent = title;
  $("#jobs").prepend(el);
  const state = el.querySelector(".state"), bar = el.querySelector("i");

  const timer = setInterval(async () => {
    try {
      const r = await fetch(withToken("/api/jobs/" + id));
      const j = await r.json();
      if (!r.ok) throw new Error(j.error);
      bar.style.width = (j.progress || 0) + "%";
      if (j.status === "queued") state.textContent = "待機中...";
      else if (j.status === "downloading") state.textContent = "ダウンロード中 " + Math.round(j.progress || 0) + "%";
      else if (j.status === "processing") state.textContent = "変換中...";
      else if (j.status === "done") {
        clearInterval(timer);
        state.textContent = "完了: " + j.file;
        bar.style.width = "100%";
        const a = document.createElement("a");
        a.className = "save";
        a.href = withToken("/api/file/" + id);
        a.textContent = "ファイルを保存";
        el.appendChild(a);
      } else if (j.status === "error") {
        clearInterval(timer);
        el.classList.add("error");
        state.textContent = "失敗: " + j.error;
      }
    } catch (err) {
      clearInterval(timer);
      el.classList.add("error");
      state.textContent = "状況を取得できませんでした: " + err.message;
    }
  }, 1000);
}
</script>
</body>
</html>
"""

# gunicorn 経由でも古いファイルが削除されるよう、インポート時に起動する
threading.Thread(target=cleanup_loop, daemon=True).start()

if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        print("⚠ ffmpeg が見つかりません。高画質の結合や音声変換には必要です。")
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        threaded=True,
    )

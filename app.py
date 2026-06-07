import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from queue import Queue

import yt_dlp
from flask import Flask, render_template_string, request, jsonify, Response

app = Flask(__name__)

# 기준 폴더: exe(PyInstaller)면 exe 위치, 아니면 스크립트 위치.
# (--onefile exe는 임시 폴더에 풀리므로 __file__ 대신 sys.executable을 써야 한다.)
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 저장 폴더를 따로 지정하지 않았을 때 쓰는 기본 폴더
DEFAULT_DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DEFAULT_DOWNLOAD_DIR, exist_ok=True)


def find_ffmpeg():
    """PATH → winget Links → winget Packages 순으로 ffmpeg.exe 위치를 찾는다."""
    found = shutil.which("ffmpeg")
    if found:
        return found

    candidates = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidates.append(os.path.join(local, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
        candidates += glob.glob(
            os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", "ffmpeg.exe"),
            recursive=True,
        )
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


FFMPEG_PATH = find_ffmpeg()
FFMPEG_DIR = os.path.dirname(FFMPEG_PATH) if FFMPEG_PATH else None

# 음량 옵션 → FFmpeg 오디오 필터
# dynaudnorm: 단일 패스라 빠르고, 작은 소리를 동적으로 끌어올려 더 크게 들린다.
VOLUME_FILTERS = {
    "original": None,
    "auto": "dynaudnorm=f=200:g=15:p=0.9:m=15",
    "2": "volume=2.0",
    "3": "volume=3.0",
    "4": "volume=4.0",
}

PAGE = """
<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>YouTube 다운로더</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, "Segoe UI", "Malgun Gothic", sans-serif;
            background: linear-gradient(135deg, #1e1e2f 0%, #2d2d44 100%);
            color: #f0f0f5;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }
        .card {
            background: rgba(255, 255, 255, 0.06);
            border: 1px solid rgba(255, 255, 255, 0.12);
            border-radius: 18px;
            padding: 40px;
            width: 100%;
            max-width: 560px;
            box-shadow: 0 20px 60px rgba(0, 0, 0, 0.4);
            backdrop-filter: blur(10px);
        }
        h1 { font-size: 24px; margin-bottom: 6px; }
        .sub { color: #a0a0b8; font-size: 14px; margin-bottom: 28px; }
        label { display: block; font-size: 13px; color: #c0c0d0; margin-bottom: 8px; }
        textarea {
            width: 100%;
            min-height: 110px;
            padding: 14px 16px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.15);
            background: rgba(0, 0, 0, 0.25);
            color: #fff;
            font-size: 14px;
            line-height: 1.6;
            outline: none;
            resize: vertical;
            transition: border-color 0.2s;
            font-family: inherit;
        }
        textarea:focus { border-color: #6c63ff; }
        input[type="text"] {
            width: 100%;
            padding: 14px 16px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.15);
            background: rgba(0, 0, 0, 0.25);
            color: #fff;
            font-size: 14px;
            outline: none;
            transition: border-color 0.2s;
            font-family: inherit;
        }
        input[type="text"]:focus { border-color: #6c63ff; }
        select {
            width: 100%;
            margin-top: 16px;
            padding: 14px 16px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.15);
            background: rgba(0, 0, 0, 0.25);
            color: #fff;
            font-size: 15px;
            outline: none;
            cursor: pointer;
        }
        select:focus { border-color: #6c63ff; }
        button {
            width: 100%;
            margin-top: 18px;
            padding: 14px;
            border: none;
            border-radius: 10px;
            background: linear-gradient(135deg, #6c63ff, #5a52e0);
            color: #fff;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            transition: transform 0.1s, opacity 0.2s;
        }
        button:hover { transform: translateY(-1px); }
        button:disabled { opacity: 0.5; cursor: not-allowed; transform: none; }

        #results { margin-top: 24px; display: none; }
        #results.show { display: block; }
        .item {
            padding: 12px 14px;
            border-radius: 10px;
            background: rgba(0, 0, 0, 0.2);
            border: 1px solid rgba(255, 255, 255, 0.08);
            margin-bottom: 10px;
        }
        .item .url {
            font-size: 12px;
            color: #b8b8cc;
            word-break: break-all;
            margin-bottom: 8px;
        }
        .item .state { font-size: 13px; display: flex; align-items: center; gap: 8px; }
        .bar {
            height: 6px;
            border-radius: 4px;
            background: rgba(255, 255, 255, 0.1);
            margin-top: 8px;
            overflow: hidden;
        }
        .bar > div {
            height: 100%;
            width: 0%;
            background: linear-gradient(90deg, #6c63ff, #5a52e0);
            transition: width 0.2s;
        }
        .item.ok { border-color: rgba(46, 204, 113, 0.4); }
        .item.ok .state { color: #6ee7a0; }
        .item.fail { border-color: rgba(231, 76, 60, 0.4); }
        .item.fail .state { color: #ff9b8f; }
        .item.fail .err { font-size: 12px; color: #ff9b8f; margin-top: 6px; word-break: break-all; }

        .summary {
            margin-top: 18px;
            padding: 14px 16px;
            border-radius: 10px;
            font-size: 14px;
            display: none;
        }
        .summary.show { display: block; }
        .summary.allok { background: rgba(46, 204, 113, 0.15); color: #6ee7a0; }
        .summary.haserr { background: rgba(231, 76, 60, 0.12); color: #ffb4a8; }
        .summary ul { margin: 8px 0 0 18px; font-size: 13px; }

        .spinner {
            display: inline-block;
            width: 14px; height: 14px;
            border: 2px solid rgba(255,255,255,0.3);
            border-top-color: #fff;
            border-radius: 50%;
            animation: spin 0.8s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }
        .path { font-size: 12px; color: #8888a0; margin-top: 18px; text-align: center; }
    </style>
</head>
<body>
    <div class="card">
        <h1>YouTube 다운로더</h1>
        <p class="sub">URL을 <b>한 줄에 하나씩</b> 넣으면 순서대로 모두 받습니다.</p>

        <label for="urls">유튜브 URL (줄바꿈으로 여러 개)</label>
        <textarea id="urls" placeholder="https://www.youtube.com/watch?v=...&#10;https://youtu.be/...&#10;https://www.youtube.com/watch?v=..."></textarea>

        <label for="mode" style="margin-top:16px;">화질 / 모드</label>
        <select id="mode">
            <option value="720">720p (원본 화질 · 빠름)</option>
            <option value="720c">720p · 용량 압축 (화질 유지 · 더 작게)</option>
            <option value="1080">1080p · 용량 압축 (720p 원본보다 작게 · 느림)</option>
        </select>

        <label for="savepath" style="margin-top:16px;">저장 폴더 (비우면 기본 폴더)</label>
        <input type="text" id="savepath" placeholder="예: C:\\Users\\이름\\Videos">

        <label for="volume" style="margin-top:16px;">음량 조절</label>
        <select id="volume">
            <option value="auto">자동 음량 키우기 (권장 · 빠름)</option>
            <option value="2">2배 키우기</option>
            <option value="3">3배 키우기</option>
            <option value="4">4배 키우기</option>
            <option value="original">원본 그대로</option>
        </select>

        <button id="btn" onclick="startDownload()">다운로드</button>

        <div id="results"></div>
        <div id="summary" class="summary"></div>
        <p class="path">저장 폴더를 비우면 기본 폴더(downloads)에 저장됩니다.</p>
    </div>

    <script>
        const btn = document.getElementById('btn');
        const urlsEl = document.getElementById('urls');
        const modeEl = document.getElementById('mode');
        const volumeEl = document.getElementById('volume');
        const savepathEl = document.getElementById('savepath');
        const resultsEl = document.getElementById('results');
        const summaryEl = document.getElementById('summary');

        const items = {}; // index -> element refs

        function makeItem(index, url) {
            const div = document.createElement('div');
            div.className = 'item';
            div.innerHTML =
                '<div class="url">' + (index) + '. ' + escapeHtml(url) + '</div>' +
                '<div class="state"><span class="spinner"></span><span class="msg">대기 중...</span></div>' +
                '<div class="bar"><div></div></div>';
            resultsEl.appendChild(div);
            items[index] = {
                root: div,
                msg: div.querySelector('.msg'),
                state: div.querySelector('.state'),
                bar: div.querySelector('.bar > div'),
            };
        }

        function escapeHtml(s) {
            return s.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
        }

        async function startDownload() {
            const raw = urlsEl.value.trim();
            const urls = raw.split('\\n').map(s => s.trim()).filter(Boolean);
            if (urls.length === 0) {
                summaryEl.className = 'summary show haserr';
                summaryEl.textContent = 'URL을 한 줄에 하나씩 입력해 주세요.';
                return;
            }

            btn.disabled = true;
            resultsEl.innerHTML = '';
            resultsEl.className = 'show';
            summaryEl.className = 'summary';
            summaryEl.innerHTML = '';
            for (const k in items) delete items[k];

            urls.forEach((u, i) => makeItem(i + 1, u));

            try {
                const res = await fetch('/download', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ urls, volume: volumeEl.value, mode: modeEl.value, savepath: savepathEl.value.trim() })
                });

                const reader = res.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';

                while (true) {
                    const { done, value } = await reader.read();
                    if (done) break;
                    buffer += decoder.decode(value, { stream: true });
                    let nl;
                    while ((nl = buffer.indexOf('\\n')) >= 0) {
                        const line = buffer.slice(0, nl).trim();
                        buffer = buffer.slice(nl + 1);
                        if (line) handleEvent(JSON.parse(line));
                    }
                }
            } catch (e) {
                summaryEl.className = 'summary show haserr';
                summaryEl.textContent = '요청 실패: ' + e.message;
            } finally {
                btn.disabled = false;
            }
        }

        function handleEvent(ev) {
            const it = items[ev.index];
            switch (ev.type) {
                case 'start':
                    if (it) it.msg.textContent = '다운로드 시작...';
                    break;
                case 'progress':
                    if (it) {
                        it.msg.textContent = '다운로드 중 ' + (ev.percent || '') + (ev.speed ? ' (' + ev.speed + ')' : '');
                        if (ev.percent) it.bar.style.width = ev.percent;
                    }
                    break;
                case 'postprocess':
                    if (it) { it.msg.textContent = ev.msg || '음량 처리 중...'; it.bar.style.width = '100%'; }
                    break;
                case 'success':
                    if (it) {
                        it.root.className = 'item ok';
                        it.state.innerHTML = '<span class="msg">완료: ' + escapeHtml(ev.title) + (ev.size ? ' (' + ev.size + ')' : '') + '</span>';
                        it.bar.style.width = '100%';
                    }
                    break;
                case 'error':
                    if (it) {
                        it.root.className = 'item fail';
                        it.state.innerHTML = '<span class="msg">실패</span>';
                        const err = document.createElement('div');
                        err.className = 'err';
                        err.textContent = ev.error;
                        it.root.appendChild(err);
                    }
                    break;
                case 'done':
                    showSummary(ev.success, ev.failed);
                    break;
            }
        }

        function showSummary(success, failed) {
            const okN = success.length, failN = failed.length;
            if (failN === 0) {
                summaryEl.className = 'summary show allok';
                summaryEl.textContent = '전체 완료! ' + okN + '개 모두 저장됨.';
            } else {
                summaryEl.className = 'summary show haserr';
                let html = '완료 ' + okN + '개 / <b>실패 ' + failN + '개</b><br>실패한 항목:<ul>';
                failed.forEach(f => { html += '<li>' + escapeHtml(f.url) + '</li>'; });
                html += '</ul>';
                summaryEl.innerHTML = html;
            }
        }
    </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(PAGE)


def human_size(num_bytes):
    if not num_bytes:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if num_bytes < 1024:
            return f"{num_bytes:.1f}{unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f}TB"


def resolve_filepath(ydl, info):
    """병합/후처리 후 실제 저장된 파일 경로를 최대한 정확히 찾는다."""
    try:
        reqs = info.get("requested_downloads")
        if reqs and reqs[0].get("filepath"):
            return reqs[0]["filepath"]
    except Exception:
        pass
    return ydl.prepare_filename(info)


def _fmt_size(f, duration):
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return s
    tbr = f.get("tbr")
    if tbr and duration:
        return int(tbr * 1000 / 8 * duration)
    return None


def estimate_720p_size(info):
    """이 영상을 720p로 받았을 때의 예상 파일 용량(byte)을 계산한다."""
    formats = info.get("formats") or []
    duration = info.get("duration")

    videos = [f for f in formats if f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= 720]
    if not videos:
        return None
    videos.sort(key=lambda f: ((f.get("height") or 0), (f.get("tbr") or 0)))
    best_v = videos[-1]
    vsize = _fmt_size(best_v, duration)
    if vsize is None:
        return None

    # 영상 전용 포맷이면 오디오 용량을 더해 준다
    if best_v.get("acodec") in (None, "none"):
        audios = [f for f in formats if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
        if audios:
            audios.sort(key=lambda f: (f.get("abr") or f.get("tbr") or 0))
            asize = _fmt_size(audios[-1], duration)
            if asize:
                vsize += asize
    return vsize


def compress_to_target(infile, target_bytes, duration, audio_filter, q, index, work_dir):
    """1080p 파일을 HEVC 2-pass로 목표 용량에 맞춰 압축한다. 성공 시 결과 파일 경로 반환."""
    base, _ = os.path.splitext(infile)
    outfile = base + ".hevc.mp4"
    audio_k = 128

    use_two_pass = bool(target_bytes and duration)
    if use_two_pass:
        total_k = target_bytes * 8 / 1000 / duration  # kbps
        video_k = int(total_k - audio_k)
        if video_k < 150:
            video_k = 150
    else:
        video_k = None  # CRF 모드

    common_in = [FFMPEG_PATH, "-y", "-i", infile]
    af_args = ["-af", audio_filter] if audio_filter else []

    if use_two_pass:
        q.put({"type": "postprocess", "index": index, "msg": f"1080p 압축 중 (1/2 패스, 목표 {human_size(target_bytes)})..."})
        pass1 = common_in + [
            "-c:v", "libx265", "-b:v", f"{video_k}k",
            "-x265-params", "pass=1:log-level=error",
            "-an", "-f", "null", "NUL",
        ]
        r1 = subprocess.run(pass1, capture_output=True, text=True, cwd=work_dir)
        if r1.returncode != 0:
            raise RuntimeError("압축(1패스) 실패: " + (r1.stderr[-300:] if r1.stderr else "알 수 없는 오류"))

        q.put({"type": "postprocess", "index": index, "msg": "1080p 압축 중 (2/2 패스)..."})
        pass2 = common_in + [
            "-c:v", "libx265", "-b:v", f"{video_k}k", "-tag:v", "hvc1",
            "-x265-params", "pass=2:log-level=error",
        ] + af_args + ["-c:a", "aac", "-b:a", f"{audio_k}k", outfile]
        r2 = subprocess.run(pass2, capture_output=True, text=True, cwd=work_dir)
        if r2.returncode != 0 or not os.path.isfile(outfile):
            raise RuntimeError("압축(2패스) 실패: " + (r2.stderr[-300:] if r2.stderr else "알 수 없는 오류"))
    else:
        q.put({"type": "postprocess", "index": index, "msg": "1080p 압축 중 (CRF)..."})
        cmd = common_in + [
            "-c:v", "libx265", "-crf", "28", "-tag:v", "hvc1",
        ] + af_args + ["-c:a", "aac", "-b:a", f"{audio_k}k", outfile]
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=work_dir)
        if r.returncode != 0 or not os.path.isfile(outfile):
            raise RuntimeError("압축 실패: " + (r.stderr[-300:] if r.stderr else "알 수 없는 오류"))

    # 2-pass 통계 로그 정리
    for log in glob.glob(os.path.join(work_dir, "x265_2pass.log*")):
        try:
            os.remove(log)
        except OSError:
            pass

    os.replace(outfile, infile)
    return infile


def apply_volume(filepath, audio_filter):
    """FFmpeg로 오디오만 다시 인코딩해 음량을 조절한다. 영상 스트림은 그대로 복사."""
    if not audio_filter or not FFMPEG_PATH:
        return filepath

    base, ext = os.path.splitext(filepath)
    tmp = base + ".vol" + ext
    cmd = [
        FFMPEG_PATH, "-y", "-i", filepath,
        "-af", audio_filter,
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "192k",
        tmp,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not os.path.isfile(tmp):
        raise RuntimeError("음량 처리 실패: " + (result.stderr[-300:] if result.stderr else "알 수 없는 오류"))

    os.replace(tmp, filepath)
    return filepath


def download_one(url, audio_filter, mode, q, index, save_dir):
    """한 URL을 받아 진행 상황을 큐(q)로 보고한다. 결과 dict 반환."""
    result = {}

    def hook(d):
        if d.get("status") == "downloading":
            q.put({
                "type": "progress",
                "index": index,
                "percent": (d.get("_percent_str") or "").strip(),
                "speed": (d.get("_speed_str") or "").strip(),
            })
        elif d.get("status") == "finished":
            q.put({"type": "progress", "index": index, "percent": "100%", "speed": ""})

    try:
        if mode in ("1080", "720c"):
            if mode == "1080":
                fmt = "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
            else:
                fmt = "bestvideo[height<=720]+bestaudio/best[height<=720]/best"

            base_opts = {
                "outtmpl": os.path.join(save_dir, "%(title)s.%(ext)s"),
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "progress_hooks": [hook],
                "merge_output_format": "mp4",
                "format": fmt,
            }
            if FFMPEG_DIR:
                base_opts["ffmpeg_location"] = FFMPEG_DIR

            with yt_dlp.YoutubeDL(base_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = resolve_filepath(ydl, info)

            if mode == "1080":
                # 720p 원본보다 확실히 작게: 목표 용량 기반 2-pass
                target = estimate_720p_size(info)
                if target:
                    target = int(target * 0.9)
            else:
                # 720c: 화질 기준(CRF) 압축
                target = None
            compress_to_target(filename, target, info.get("duration"), audio_filter, q, index, save_dir)
        else:
            ydl_opts = {
                # FFmpeg 병합이 필요 없는 단일 파일(best) 중 720p 이하 mp4
                "format": "best[height<=720][ext=mp4]/best[height<=720]",
                "outtmpl": os.path.join(save_dir, "%(title)s.%(ext)s"),
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "progress_hooks": [hook],
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = resolve_filepath(ydl, info)
            if audio_filter:
                q.put({"type": "postprocess", "index": index, "msg": "음량 처리 중..."})
                apply_volume(filename, audio_filter)

        size = os.path.getsize(filename) if os.path.isfile(filename) else 0
        result["ok"] = True
        result["title"] = os.path.basename(filename)
        result["size"] = human_size(size)
    except Exception as e:
        result["ok"] = False
        result["error"] = str(e)
    finally:
        q.put({"type": "_end"})

    return result


@app.route("/download", methods=["POST"])
def download():
    data = request.get_json(silent=True) or {}
    raw_urls = data.get("urls")
    if raw_urls is None:
        single = (data.get("url") or "")
        raw_urls = [single] if single else []
    urls = [u.strip() for u in raw_urls if u and u.strip()]

    volume = (data.get("volume") or "auto").strip()
    audio_filter = VOLUME_FILTERS.get(volume, VOLUME_FILTERS["auto"])
    mode = (data.get("mode") or "720").strip()

    save_dir = (data.get("savepath") or "").strip() or DEFAULT_DOWNLOAD_DIR

    if not urls:
        return jsonify(ok=False, error="URL이 비어 있습니다."), 400

    try:
        os.makedirs(save_dir, exist_ok=True)
    except OSError as e:
        return jsonify(ok=False, error=f"저장 폴더를 만들 수 없습니다: {save_dir} ({e})"), 400

    def sse(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    def generate():
        success = []
        failed = []
        total = len(urls)

        for idx, url in enumerate(urls, start=1):
            yield sse({"type": "start", "index": idx, "total": total, "url": url})

            q = Queue()
            box = {}

            def worker():
                box["result"] = download_one(url, audio_filter, mode, q, idx, save_dir)

            t = threading.Thread(target=worker)
            t.start()

            while True:
                msg = q.get()
                if msg.get("type") == "_end":
                    break
                yield sse(msg)

            t.join()
            result = box.get("result", {"ok": False, "error": "알 수 없는 오류"})

            if result.get("ok"):
                success.append(result["title"])
                yield sse({"type": "success", "index": idx, "title": result["title"], "size": result.get("size", "")})
            else:
                failed.append({"url": url, "error": result.get("error", "")})
                yield sse({"type": "error", "index": idx, "url": url, "error": result.get("error", "")})

        yield sse({"type": "done", "success": success, "failed": failed})

    return Response(generate(), mimetype="application/x-ndjson")


def open_browser():
    webbrowser.open("http://127.0.0.1:5000")


if __name__ == "__main__":
    # 실행 시 브라우저 자동 열기 (reloader 중복 실행 방지)
    if not os.environ.get("WERKZEUG_RUN_MAIN"):
        threading.Timer(1.0, open_browser).start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)

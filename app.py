import configparser
import glob
import json
import os
import re
import shutil
import threading
import unicodedata
import webbrowser
import winreg
from queue import Queue
from urllib.parse import parse_qs, urlparse

import yt_dlp
from flask import Flask, jsonify, request, Response

app = Flask(__name__)
app.json.ensure_ascii = False

# 한 요청에 너무 많은 주소를 넣으면 실수로 긴 작업이 시작되므로 상한을 둔다.
MAX_URLS = 500
# 폴더 경로가 길면 Windows MAX_PATH(260) 안에서 파일명을 만들 수 없다.
MAX_DIR_LEN = 200

# 단일 mp4를 먼저 고른다. 없을 때만 720p 이하를 합친다.
# 합치기는 스트림 복사라 재인코딩(음량·용량 압축)보다 훨씬 빠르다.
FAST_FORMAT = (
    "best[height<=720][ext=mp4][vcodec!=none][acodec!=none]"
    "/best[height<=720][vcodec!=none][acodec!=none]"
    "/bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]"
    "/bestvideo[height<=720]+bestaudio"
    "/best[height<=720]"
)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "www.music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "youtu.be",
    "www.youtu.be",
}

# 한 번에 하나의 저장만 진행해, 같은 파일을 두 요청이 동시에 쓰지 않게 한다.
DOWNLOAD_LOCK = threading.Lock()


def find_ffmpeg():
    """PATH → winget Links → winget Packages 순으로 ffmpeg.exe 위치를 찾는다."""
    found = shutil.which("ffmpeg")
    if found:
        return found

    local = os.environ.get("LOCALAPPDATA", "")
    if not local:
        return None

    candidates = [os.path.join(local, "Microsoft", "WinGet", "Links", "ffmpeg.exe")]
    candidates += glob.glob(
        os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", "ffmpeg.exe"),
        recursive=True,
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


FFMPEG_PATH = find_ffmpeg()
FFMPEG_DIR = os.path.dirname(FFMPEG_PATH) if FFMPEG_PATH else None


def find_js_runtime():
    """유튜브 서명 확인에 쓸 JS 런타임. Node를 우선하고, 없으면 deno, bun 순이다."""
    for name in ("node", "deno", "bun"):
        found = shutil.which(name)
        if found:
            return name, found

    node = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "nodejs", "node.exe")
    if os.path.isfile(node):
        return "node", node
    return None, None


JS_RUNTIME_NAME, JS_RUNTIME_PATH = find_js_runtime()


def extract_video_id(url):
    """http(s) 유튜브 영상 주소에서 11자 영상 ID만 뽑는다. 그 외는 None."""
    if not url or len(url) > 2000 or any(ord(ch) < 32 for ch in url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in YOUTUBE_HOSTS and not host.endswith(".youtube.com") and not host.endswith(".youtube-nocookie.com"):
        return None

    if host in ("youtu.be", "www.youtu.be"):
        video_id = parsed.path.strip("/").split("/")[0]
        return video_id if VIDEO_ID_RE.match(video_id) else None

    query = parse_qs(parsed.query)
    video_values = query.get("v") or []
    if video_values and VIDEO_ID_RE.match(video_values[0]):
        return video_values[0]

    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"} and VIDEO_ID_RE.match(parts[1]):
        return parts[1]
    return None


def canonical_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def windows_downloads_dir():
    """브라우저가 따로 지정하지 않았을 때 쓰는 Windows 다운로드 폴더."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
        path = os.path.normpath(os.path.expandvars(str(raw)))
        if path:
            return path
    except OSError:
        pass
    return os.path.normpath(os.path.join(os.path.expanduser("~"), "Downloads"))


def _chromium_download_dir(user_data_dir):
    """download.default_directory만 읽는다. 다른 이름으로 저장한 마지막 폴더는 쓰지 않는다."""
    if not user_data_dir or not os.path.isdir(user_data_dir):
        return None

    def from_prefs(path):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        directory = (data.get("download") or {}).get("default_directory")
        if isinstance(directory, str) and directory.strip():
            return os.path.normpath(os.path.expandvars(directory.strip()))
        return None

    profile = "Default"
    try:
        with open(os.path.join(user_data_dir, "Local State"), encoding="utf-8") as handle:
            state = json.load(handle)
        last = (state.get("profile") or {}).get("last_used")
        if isinstance(last, str) and last.strip() and not any(ord(ch) < 32 or ch in '\\/:*?"<>|' for ch in last):
            profile = last.strip()
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass

    for name in (profile, "Default"):
        found = from_prefs(os.path.join(user_data_dir, name, "Preferences"))
        if found:
            return found
    return from_prefs(os.path.join(user_data_dir, "Preferences"))


def _unescape_pref(value):
    """prefs.js 문자열의 역슬래시 이스케이프만 푼다."""
    out = []
    index = 0
    while index < len(value):
        if value[index] != "\\" or index + 1 >= len(value):
            out.append(value[index])
            index += 1
            continue
        nxt = value[index + 1]
        if nxt == "u" and index + 5 < len(value):
            try:
                out.append(chr(int(value[index + 2:index + 6], 16)))
                index += 6
                continue
            except ValueError:
                out.append(nxt)
        elif nxt in ('\\', '"', "/"):
            out.append("\\" if nxt == "\\" else nxt)
        else:
            out.append(nxt)
        index += 2
    return "".join(out)


def _firefox_download_dir():
    appdata = os.environ.get("APPDATA", "")
    ini_path = os.path.join(appdata, "Mozilla", "Firefox", "profiles.ini")
    if not os.path.isfile(ini_path):
        return None
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read(ini_path, encoding="utf-8")
    except (OSError, configparser.Error):
        return None

    base = os.path.join(appdata, "Mozilla", "Firefox")
    profile_path = None
    for section in parser.sections():
        if parser.get(section, "Default", fallback="") != "1" or not parser.has_option(section, "Path"):
            continue
        path = parser.get(section, "Path")
        if parser.get(section, "IsRelative", fallback="1") == "1":
            profile_path = os.path.join(base, path)
        else:
            profile_path = path
        break
    if profile_path is None:
        for section in parser.sections():
            if section.startswith("Install") and parser.has_option(section, "Default"):
                path = parser.get(section, "Default")
                profile_path = path if os.path.isabs(path) else os.path.join(base, path)
                break
    if not profile_path:
        return None

    try:
        with open(os.path.join(profile_path, "prefs.js"), encoding="utf-8") as handle:
            prefs = handle.read()
    except (OSError, UnicodeError):
        return None

    folder_match = re.search(r'user_pref\("browser\.download\.folderList",\s*(\d+)\)', prefs)
    dir_match = re.search(r'user_pref\("browser\.download\.dir",\s*"((?:\\.|[^"\\])*)"\)', prefs)
    folder_list = int(folder_match.group(1)) if folder_match else 1
    if folder_list == 0:
        return os.path.normpath(os.path.join(os.path.expanduser("~"), "Desktop"))
    if folder_list == 2 and dir_match:
        directory = _unescape_pref(dir_match.group(1))
        if directory.strip():
            return os.path.normpath(os.path.expandvars(directory))
    return None


def browser_download_dir(user_agent):
    """요청을 보낸 브라우저의 기본 다운로드 폴더. 설정이 없으면 Windows 다운로드 폴더."""
    ua = user_agent or ""
    local = os.environ.get("LOCALAPPDATA", "")
    appdata = os.environ.get("APPDATA", "")
    if "Firefox/" in ua:
        return _firefox_download_dir() or windows_downloads_dir()

    if "Edg/" in ua:
        candidates = [os.path.join(local, "Microsoft", "Edge", "User Data")]
    elif "Whale/" in ua:
        candidates = [os.path.join(local, "Naver", "Naver Whale", "User Data")]
    elif "Brave" in ua:
        candidates = [os.path.join(local, "BraveSoftware", "Brave-Browser", "User Data")]
    elif "OPR/" in ua or "Opera" in ua:
        candidates = [
            os.path.join(appdata, "Opera Software", "Opera Stable"),
            os.path.join(local, "Opera Software", "Opera Stable"),
        ]
    elif "Chrome/" in ua:
        candidates = [os.path.join(local, "Google", "Chrome", "User Data")]
    else:
        candidates = []

    for directory in candidates:
        found = _chromium_download_dir(directory)
        if found:
            return found
    return windows_downloads_dir()


def resolve_save_dir(raw, user_agent=""):
    """비우면 이 브라우저의 기본 다운로드 폴더. 입력값은 절대 경로로 정리한다."""
    text = (raw or "").strip().strip('"')
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("저장 경로에 사용할 수 없는 문자가 있습니다.")

    raw_windows = text.replace("/", "\\")
    if raw_windows.startswith("\\\\.\\") or raw_windows.startswith("\\\\?\\"):
        raise ValueError("장치 경로는 저장 폴더로 쓸 수 없습니다.")

    path = os.path.abspath(os.path.expanduser(text)) if text else browser_download_dir(user_agent)
    path = os.path.normpath(path)
    windows_path = path.replace("/", "\\")
    if windows_path.startswith("\\\\.\\") or windows_path.startswith("\\\\?\\"):
        raise ValueError("장치 경로는 저장 폴더로 쓸 수 없습니다.")
    if len(path) > MAX_DIR_LEN:
        raise ValueError("저장 경로가 너무 깁니다. 더 짧은 폴더를 지정해 주세요.")
    if os.path.exists(path) and not os.path.isdir(path):
        raise ValueError("저장 경로가 폴더가 아닙니다.")

    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"저장 폴더를 만들 수 없습니다: {path} ({exc})") from exc
    return path


def human_size(num_bytes):
    if not num_bytes:
        return ""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def resolve_filepath(ydl, info):
    """저장된 파일 경로를 찾는다. 후처리로 확장자가 바뀌는 경우는 없다."""
    downloads = info.get("requested_downloads") or []
    if downloads:
        filepath = downloads[0].get("filepath") or downloads[0].get("_filename")
        if filepath:
            return filepath
    filepath = info.get("filepath") or info.get("_filename")
    if filepath:
        return filepath
    return ydl.prepare_filename(info)


def ffmpeg_hint(message):
    if FFMPEG_PATH:
        return message
    if "ffmpeg" in message.lower() or "merge" in message.lower():
        return message + " 영상과 소리가 분리된 영상이라 FFmpeg가 필요합니다."
    return message


def runtime_hint(message):
    if JS_RUNTIME_NAME:
        return message
    lowered = message.lower()
    if "javascript runtime" in lowered or "n challenge" in lowered or "403" in message:
        return message + " Node.js가 없어 유튜브 서명을 확인하지 못했습니다."
    return message


def eta_seconds(value):
    """yt-dlp가 준 남은 시간(초). 숫자가 아니면 화면에 완료 시각을 그리지 않는다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value != value:
        return None
    return int(value)


def title_limit(save_dir):
    """전체 경로가 Windows MAX_PATH에 닿지 않는 선에서 제목을 남긴다."""
    room = 240 - len(os.path.abspath(save_dir))
    if room < 40:
        return 40
    if room > 120:
        return 120
    return room


def compose_filename(path):
    """저장 파일명을 조합형 한글로 맞춘다. 자모로 풀린 이름은 더 길어져 잘린다."""
    directory, name = os.path.split(path)
    composed = unicodedata.normalize("NFC", name)
    if composed == name:
        return path
    destination = os.path.join(directory, composed)
    if os.path.exists(destination):
        return path
    os.replace(path, destination)
    return destination


def retry_sleep(attempt):
    """끊긴 연결을 바로 다시 두드리지 않도록 재시도 간격을 늘린다."""
    return min(20, 2 ** min(attempt, 4))


def download_one(url, q, index, save_dir):
    """한 영상을 받아 진행 상황을 큐로 보고한다. 음량 조절과 재압축은 하지 않는다."""
    result = {}

    def hook(event):
        status = event.get("status")
        if status == "downloading":
            q.put({
                "type": "progress",
                "index": index,
                "percent": (event.get("_percent_str") or "").strip(),
                "speed": (event.get("_speed_str") or "").strip(),
                "eta": eta_seconds(event.get("eta")),
            })
        elif status == "finished":
            q.put({"type": "progress", "index": index, "percent": "100%", "speed": ""})

    def pp_hook(event):
        if event.get("status") == "started":
            q.put({"type": "postprocess", "index": index, "msg": "영상과 소리를 합치는 중..."})

    ydl_opts = {
        "format": FAST_FORMAT,
        "paths": {"home": save_dir},
        # U는 제목을 조합형 한글로 만든 뒤 길이를 제한한다. 영상 코드는 붙이지 않는다.
        "outtmpl": f"%(title).{title_limit(save_dir)}U.%(ext)s",
        "windowsfilenames": True,
        "restrictfilenames": False,
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noplaylist": True,
        "overwrites": True,
        # 유튜브가 10MB 근처에서 연결을 끊는 경우가 있다. 작게 나눠 이어 받고, 느리면 주소를 다시 받는다.
        "continuedl": True,
        "retries": 30,
        "fragment_retries": 30,
        "socket_timeout": 30,
        "http_chunk_size": 1024 * 1024,
        "throttledratelimit": 100 * 1024,
        "retry_sleep_functions": {"http": retry_sleep, "fragment": retry_sleep},
        "progress_hooks": [hook],
        "postprocessor_hooks": [pp_hook],
        "merge_output_format": "mp4",
        # main 플레이어는 2026-11부터 서명 해석이 깨진다. tv 변형이 단일 파일을 안정적으로 준다.
        "extractor_args": {"youtube": {"player_js_variant": ["tv"]}},
    }
    if FFMPEG_DIR:
        ydl_opts["ffmpeg_location"] = FFMPEG_DIR
    if JS_RUNTIME_NAME:
        ydl_opts["js_runtimes"] = {JS_RUNTIME_NAME: {"path": JS_RUNTIME_PATH}}

    try:
        with DOWNLOAD_LOCK:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = compose_filename(resolve_filepath(ydl, info))

        if not filename or not os.path.isfile(filename):
            raise RuntimeError("다운로드는 끝났지만 저장 파일을 찾지 못했습니다.")

        result["ok"] = True
        result["title"] = os.path.basename(filename)
        result["size"] = human_size(os.path.getsize(filename))
    except Exception as exc:
        message = runtime_hint(ffmpeg_hint(str(exc))).strip()
        if len(message) > 500:
            message = message[:500]
        result["ok"] = False
        result["error"] = message
    finally:
        q.put({"type": "_end"})

    return result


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
        .sub { color: #a0a0b8; font-size: 14px; margin-bottom: 28px; line-height: 1.55; }
        label { display: block; font-size: 13px; color: #c0c0d0; margin-bottom: 8px; }
        textarea, input[type="text"] {
            width: 100%;
            padding: 14px 16px;
            border-radius: 10px;
            border: 1px solid rgba(255, 255, 255, 0.15);
            background: rgba(0, 0, 0, 0.25);
            color: #fff;
            font-size: 14px;
            line-height: 1.6;
            outline: none;
            font-family: inherit;
        }
        textarea { min-height: 140px; resize: vertical; }
        textarea:focus, input[type="text"]:focus { border-color: #6c63ff; }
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
        .item .url { font-size: 12px; color: #b8b8cc; word-break: break-all; margin-bottom: 8px; }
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
            line-height: 1.5;
        }
        .summary.show { display: block; }
        .summary.allok { background: rgba(46, 204, 113, 0.15); color: #6ee7a0; }
        .summary.haserr { background: rgba(231, 76, 60, 0.12); color: #ffb4a8; }
        .summary ul { margin: 8px 0 0 18px; font-size: 13px; }
        .summary .where { margin-top: 8px; font-size: 12px; word-break: break-all; }
        .spinner {
            display: inline-block;
            width: 14px; height: 14px;
            border: 2px solid rgba(255,255,255,0.3);
            border-top-color: #fff;
            border-radius: 50%;
            animation: spin 0.8s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }
        .path { font-size: 12px; color: #8888a0; margin-top: 18px; text-align: center; line-height: 1.5; word-break: break-all; }
    </style>
</head>
<body>
    <div class="card">
        <h1>YouTube 다운로더</h1>
        <p class="sub">주소를 한 줄에 하나씩 넣으면 720p 이하 원본을 순서대로 저장합니다. 음량을 바꾸거나 다시 압축하지 않아 가장 빠르게 끝납니다.</p>

        <label for="urls">유튜브 URL (줄바꿈으로 여러 개)</label>
        <textarea id="urls" placeholder="https://www.youtube.com/watch?v=...&#10;https://youtu.be/..."></textarea>

        <label for="savepath" style="margin-top:16px;">저장 폴더 (비우면 이 브라우저의 기본 다운로드 폴더)</label>
        <input type="text" id="savepath" autocomplete="off" placeholder="비우면 이 브라우저의 기본 다운로드 폴더">

        <button id="btn" type="button">다운로드</button>

        <div id="results"></div>
        <div id="summary" class="summary"></div>
        <p class="path" id="defaultDir"></p>
        <p class="path" id="ffmpegNote"></p>
        <p class="path" id="jsNote"></p>
    </div>

    <script>
        const DEFAULT_DIR = __DEFAULT_DIR_JSON__;
        const FFMPEG_OK = __FFMPEG_OK_JSON__;
        const JS_NOTE = __JS_NOTE_JSON__;
        const NL = String.fromCharCode(10);
        const CR = String.fromCharCode(13);

        const btn = document.getElementById('btn');
        const urlsEl = document.getElementById('urls');
        const savepathEl = document.getElementById('savepath');
        const resultsEl = document.getElementById('results');
        const summaryEl = document.getElementById('summary');

        document.getElementById('defaultDir').textContent = '이 브라우저의 기본 다운로드 폴더: ' + DEFAULT_DIR;
        document.getElementById('ffmpegNote').textContent = FFMPEG_OK
            ? 'FFmpeg가 있으면, 단일 파일이 없는 영상만 합쳐서 저장합니다.'
            : 'FFmpeg 없음: 단일 파일로 제공되는 영상만 저장됩니다.';
        document.getElementById('jsNote').textContent = JS_NOTE;

        const items = {};

        function splitLines(raw) {
            return raw.split(NL).map(function (line) {
                return line.split(CR).join('').trim();
            }).filter(Boolean);
        }

        function makeItem(index, url) {
            const div = document.createElement('div');
            div.className = 'item';

            const urlEl = document.createElement('div');
            urlEl.className = 'url';
            urlEl.textContent = index + '. ' + url;

            const state = document.createElement('div');
            state.className = 'state';
            const spinner = document.createElement('span');
            spinner.className = 'spinner';
            const msg = document.createElement('span');
            msg.className = 'msg';
            msg.textContent = '대기 중...';
            state.appendChild(spinner);
            state.appendChild(msg);

            const bar = document.createElement('div');
            bar.className = 'bar';
            const barFill = document.createElement('div');
            bar.appendChild(barFill);

            div.appendChild(urlEl);
            div.appendChild(state);
            div.appendChild(bar);
            resultsEl.appendChild(div);
            items[index] = { root: div, msg: msg, state: state, bar: barFill };
        }

        async function readError(res) {
            try {
                const body = await res.json();
                if (body && body.error) return body.error;
            } catch (e) { /* 본문이 JSON이 아니면 아래 기본 문구를 쓴다. */ }
            return '요청 실패 (' + res.status + ')';
        }

        async function startDownload() {
            const urls = splitLines(urlsEl.value);
            summaryEl.replaceChildren();
            if (urls.length === 0) {
                summaryEl.className = 'summary show haserr';
                summaryEl.textContent = 'URL을 한 줄에 하나씩 입력해 주세요.';
                return;
            }

            btn.disabled = true;
            btn.textContent = '받는 중...';
            resultsEl.replaceChildren();
            resultsEl.className = 'show';
            summaryEl.className = 'summary';
            for (const key in items) delete items[key];
            urls.forEach(function (url, i) { makeItem(i + 1, url); });

            try {
                const res = await fetch('/download', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ urls: urls, savepath: savepathEl.value.trim() })
                });
                if (!res.ok) throw new Error(await readError(res));

                const reader = res.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';
                while (true) {
                    const chunk = await reader.read();
                    if (chunk.done) break;
                    buffer += decoder.decode(chunk.value, { stream: true });
                    let nl;
                    while ((nl = buffer.indexOf(NL)) >= 0) {
                        const line = buffer.slice(0, nl).trim();
                        buffer = buffer.slice(nl + 1);
                        if (line) handleEvent(JSON.parse(line));
                    }
                }
            } catch (e) {
                summaryEl.className = 'summary show haserr';
                summaryEl.textContent = e.message || '요청 실패';
            } finally {
                btn.disabled = false;
                btn.textContent = '다운로드';
            }
        }

        function finishLabel(eta) {
            if (typeof eta !== 'number' || !isFinite(eta) || eta < 0) return '';
            const minutes = Math.ceil(eta / 60);
            if (minutes < 1) return '1분 미만 후 완료';
            return minutes + '분 후 완료';
        }

        function handleEvent(ev) {
            const it = items[ev.index];
            switch (ev.type) {
                case 'start':
                    if (it) it.msg.textContent = '다운로드 시작...';
                    break;
                case 'progress':
                    if (it) {
                        const extra = [];
                        if (ev.speed) extra.push(ev.speed);
                        const finish = finishLabel(ev.eta);
                        if (finish) extra.push(finish);
                        it.msg.textContent = '다운로드 중 ' + (ev.percent || '') + (extra.length ? ' (' + extra.join(', ') + ')' : '');
                        if (ev.percent) it.bar.style.width = ev.percent;
                    }
                    break;
                case 'postprocess':
                    if (it) {
                        it.msg.textContent = ev.msg || '저장 마무리 중...';
                        it.bar.style.width = '100%';
                    }
                    break;
                case 'success':
                    if (it) {
                        it.root.className = 'item ok';
                        it.state.textContent = '완료: ' + ev.title + (ev.size ? ' (' + ev.size + ')' : '');
                        it.bar.style.width = '100%';
                    }
                    break;
                case 'error':
                    if (it) {
                        it.root.className = 'item fail';
                        it.state.textContent = '실패';
                        const err = document.createElement('div');
                        err.className = 'err';
                        err.textContent = ev.error || '알 수 없는 오류';
                        it.root.appendChild(err);
                    }
                    break;
                case 'done':
                    showSummary(ev.success || [], ev.failed || [], ev.save_dir || '');
                    break;
            }
        }

        function showSummary(success, failed, saveDir) {
            const failN = failed.length;
            summaryEl.className = 'summary show ' + (failN === 0 ? 'allok' : 'haserr');
            summaryEl.replaceChildren();

            const head = document.createElement('div');
            head.textContent = failN === 0
                ? '전체 완료! ' + success.length + '개 모두 저장됨.'
                : '완료 ' + success.length + '개 / 실패 ' + failN + '개';
            summaryEl.appendChild(head);

            if (failN) {
                const ul = document.createElement('ul');
                failed.forEach(function (item) {
                    const li = document.createElement('li');
                    li.textContent = item.url || '(주소 없음)';
                    ul.appendChild(li);
                });
                summaryEl.appendChild(ul);
            }
            if (saveDir) {
                const where = document.createElement('div');
                where.className = 'where';
                where.textContent = '저장 위치: ' + saveDir;
                summaryEl.appendChild(where);
            }
        }

        btn.addEventListener('click', startDownload);
    </script>
</body>
</html>
"""


def render_page(default_dir):
    if JS_RUNTIME_NAME:
        js_note = "유튜브 서명 확인에 Node.js를 사용합니다."
    else:
        js_note = "Node.js가 없습니다. 일부 영상은 받지 못할 수 있습니다."
    page = PAGE.replace("__DEFAULT_DIR_JSON__", json.dumps(default_dir, ensure_ascii=False))
    page = page.replace("__FFMPEG_OK_JSON__", "true" if FFMPEG_PATH else "false")
    page = page.replace("__JS_NOTE_JSON__", json.dumps(js_note, ensure_ascii=False))
    return page


@app.route("/")
def index():
    default_dir = browser_download_dir(request.headers.get("User-Agent", ""))
    return Response(render_page(default_dir), mimetype="text/html; charset=utf-8")


@app.route("/download", methods=["POST"])
def download():
    data = request.get_json(silent=True) or {}
    raw_urls = data.get("urls")
    if raw_urls is None:
        single = data.get("url") or ""
        raw_urls = [single] if single else []
    if not isinstance(raw_urls, list):
        return jsonify(ok=False, error="URL 목록 형식이 올바르지 않습니다."), 400

    urls = []
    for item in raw_urls:
        if isinstance(item, str):
            text = item.strip()
            if text:
                urls.append(text)

    if not urls:
        return jsonify(ok=False, error="URL이 비어 있습니다."), 400
    if len(urls) > MAX_URLS:
        return jsonify(ok=False, error=f"한 번에 {MAX_URLS}개까지만 받을 수 있습니다."), 400

    try:
        save_dir = resolve_save_dir(
            data.get("savepath") if isinstance(data.get("savepath"), str) else "",
            request.headers.get("User-Agent", ""),
        )
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400

    def sse(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    def generate():
        success = []
        failed = []
        total = len(urls)

        for idx, url in enumerate(urls, start=1):
            yield sse({"type": "start", "index": idx, "total": total, "url": url})

            video_id = extract_video_id(url)
            if not video_id:
                message = "유튜브 영상 주소만 받을 수 있습니다. (watch, youtu.be, shorts)"
                failed.append({"url": url, "error": message})
                yield sse({"type": "error", "index": idx, "url": url, "error": message})
                continue

            q = Queue()
            box = {}
            target = canonical_url(video_id)

            def worker(target_url=target, item_index=idx):
                box["result"] = download_one(target_url, q, item_index, save_dir)

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()

            while True:
                msg = q.get()
                if msg.get("type") == "_end":
                    break
                yield sse(msg)

            thread.join()
            result = box.get("result", {"ok": False, "error": "알 수 없는 오류"})
            if result.get("ok"):
                success.append(result["title"])
                yield sse({
                    "type": "success",
                    "index": idx,
                    "title": result["title"],
                    "size": result.get("size", ""),
                })
            else:
                error = result.get("error", "알 수 없는 오류")
                failed.append({"url": url, "error": error})
                yield sse({"type": "error", "index": idx, "url": url, "error": error})

        yield sse({"type": "done", "success": success, "failed": failed, "save_dir": save_dir})

    return Response(generate(), mimetype="application/x-ndjson")


def open_browser():
    webbrowser.open("http://127.0.0.1:5000")


if __name__ == "__main__":
    if not os.environ.get("WERKZEUG_RUN_MAIN"):
        threading.Timer(1.0, open_browser).start()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)

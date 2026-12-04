from __future__ import annotations

import hashlib
import html
import io
import os
import re
import shutil
import subprocess
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import piexif
import requests
import yt_dlp
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from yt_dlp.utils import DownloadError

from cookies_util import build_normalized_cookies_file, load_requests_cookiejar
from db import ArchiveDB

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff"}
VIDEO_DOC_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
MIME_TO_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "image/heic": ".heic", "image/heif": ".heif", "image/gif": ".gif",
    "image/bmp": ".bmp", "image/tiff": ".tiff",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
}
CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)")
CD_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";]+)"?')
HTML_DIRECT_URL_RE = re.compile(
    r'(?:src|href|docUrl|url)["\']?\s*[:=]\s*["\']'
    r'(https?(?::\\?/\\?/|://)[a-zA-Z0-9.-]+\.(?:userapi\.com|vkuserphoto\.ru|vkuser\.net|vk-cdn\.net)[^"\'<>\s]+)["\']',
    re.IGNORECASE,
)
VK_HOSTS = ("vk.com", "vk.ru", "vkvideo.ru")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_db_dt(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        return datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def inspect_video_header(path: Path) -> str:
    """Возвращает 'ok' (валидный MP4/MOV/MKV/WEBM), 'mpeg_ts_as_mp4' или 'broken:<reason>'."""
    if not path.is_file():
        return "broken:missing"
    if path.stat().st_size == 0:
        return "broken:0_bytes"
    with path.open("rb") as f:
        head = f.read(512)
    ext = path.suffix.lower()
    if ext in {".mp4", ".mov", ".m4v"}:
        if b"ftyp" in head[:24]:
            return "ok"
        if len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
            return "mpeg_ts_as_mp4"
        return "broken:bad_mp4"
    if ext in {".mkv", ".webm"}:
        return "ok" if head.startswith(b"\x1a\x45\xdf\xa3") else "broken:bad_ebml"
    return "ok"


def remux_to_mp4(src: Path, dst: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    attempts = [
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-c", "copy", "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart", str(dst),
        ],
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst),
        ],
    ]
    for cmd in attempts:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and dst.is_file() and inspect_video_header(dst) == "ok":
            return True
        if dst.exists():
            dst.unlink(missing_ok=True)
    return False


def inject_exif_if_missing(img_bytes: bytes, dt: datetime) -> bytes:
    if not img_bytes.startswith(b"\xff\xd8"):
        return img_bytes
    exif_dt = dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")
    try:
        exif_dict = piexif.load(img_bytes)
    except Exception:
        exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

    if piexif.ExifIFD.DateTimeOriginal in exif_dict.get("Exif", {}):
        return img_bytes

    exif_dict.setdefault("0th", {})[piexif.ImageIFD.DateTime] = exif_dt
    exif_dict.setdefault("Exif", {})[piexif.ExifIFD.DateTimeOriginal] = exif_dt
    exif_dict.setdefault("Exif", {})[piexif.ExifIFD.DateTimeDigitized] = exif_dt
    try:
        out = io.BytesIO()
        piexif.insert(piexif.dump(exif_dict), img_bytes, out)
        return out.getvalue()
    except Exception:
        return img_bytes


def detect_media_kind(content: bytes, ctype: str, filename: str) -> tuple[str | None, str | None]:
    if content.startswith(b"\xff\xd8"):
        return "image", ".jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", ".png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image", ".webp"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image", ".gif"
    if content.startswith((b"II*\x00", b"MM\x00*")):
        return "image", ".tiff"
    if content.startswith(b"BM"):
        return "image", ".bmp"
    if len(content) >= 12 and content[4:8] == b"ftyp":
        brand = content[8:12].lower()
        if brand in HEIC_BRANDS:
            return "image", ".heic"
        ext = Path(filename).suffix.lower()
        return "video", ext if ext in VIDEO_DOC_EXTS else ".mp4"
    if ctype.startswith("image/"):
        return "image", MIME_TO_EXT.get(ctype, Path(filename).suffix.lower() or ".jpg")
    if ctype.startswith("video/"):
        return "video", MIME_TO_EXT.get(ctype, Path(filename).suffix.lower() or ".mp4")
    return None, None


class HostRateLimiter:
    def __init__(self, per_host: int = 2) -> None:
        self._per_host = per_host
        self._lock = threading.Lock()
        self._sems: dict[str, threading.Semaphore] = {}
        self._cooldown_until: dict[str, float] = defaultdict(float)

    def acquire(self, host: str) -> threading.Semaphore:
        with self._lock:
            sem = self._sems.get(host)
            if sem is None:
                sem = threading.Semaphore(self._per_host)
                self._sems[host] = sem
        sem.acquire()
        with self._lock:
            wait = self._cooldown_until[host] - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        return sem

    def backoff(self, host: str, seconds: float) -> None:
        with self._lock:
            target = time.monotonic() + seconds
            if target > self._cooldown_until[host]:
                self._cooldown_until[host] = target


# ======================= 1. PHOTOS =======================

def download_photos(
    db: ArchiveDB,
    dialog_id: str,
    photos_dir: Path,
    workers: int = 8,
    per_host: int = 2,
    retry_failed: bool = False,
    limit: int = 0,
) -> None:
    photos_dir.mkdir(parents=True, exist_ok=True)
    statuses = ("pending", "retryable") if retry_failed else ("pending",)
    queue = db.get_queue(dialog_id, "photo", statuses, limit=limit)
    print(f"\n[Фото | диалог {dialog_id}] В очереди: {len(queue)}")
    if not queue:
        return

    limiter = HostRateLimiter(per_host=per_host)
    tl = threading.local()

    def get_sess() -> requests.Session:
        if not hasattr(tl, "s"):
            s = requests.Session()
            s.headers.update({"User-Agent": UA})
            tl.s = s
        return tl.s

    def worker(row) -> tuple[int, str, str | None, int | None, str | None, str | None]:
        url = row["url"]
        host = urlparse(url).netloc.lower()
        dt = parse_db_dt(row["msg_date"])
        vk_id = row["vk_id"]

        last_err = ""
        for attempt in range(5):
            sem = limiter.acquire(host)
            try:
                resp = get_sess().get(url, timeout=25)
            except Exception as exc:
                last_err = str(exc)
                limiter.backoff(host, 2.0)
                continue
            finally:
                sem.release()

            if resp.status_code == 429:
                wait = 4.0 * (attempt + 1)
                limiter.backoff(host, wait)
                last_err = "429 Too Many Requests"
                continue
            if resp.status_code == 404:
                return row["id"], "dead_404", None, None, None, "404 Not Found"
            if resp.status_code >= 500:
                limiter.backoff(host, 3.0)
                last_err = f"HTTP {resp.status_code}"
                continue
            if resp.status_code != 200:
                return row["id"], "retryable", None, None, None, f"HTTP {resp.status_code}"

            ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            data = resp.content
            kind, ext = detect_media_kind(data, ctype, vk_id)
            if kind != "image":
                return row["id"], "skipped_non_image", None, None, None, f"not an image ({ctype})"

            fname = vk_id if Path(vk_id).suffix.lower() in IMAGE_EXTS else f"{vk_id}{ext or '.jpg'}"
            prefix = dt.strftime("%Y-%m-%d_%H-%M-%S") if dt else "unknown_date"
            out_path = photos_dir / f"{prefix}_{row['id']:06d}_{fname}"
            if dt:
                data = inject_exif_if_missing(data, dt)
            out_path.write_bytes(data)
            if dt:
                os.utime(out_path, (dt.timestamp(), dt.timestamp()))
            return row["id"], "done", str(out_path), len(data), sha256_bytes(data), None

        return row["id"], "retryable", None, None, None, last_err or "max retries exceeded"

    ok = dead = retryable = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, r) for r in queue]
        for done_cnt, fut in enumerate(as_completed(futures), start=1):
            row_id, status, fp, sz, sha, err = fut.result()
            if status == "done":
                db.mark_done(row_id, fp, sz, sha)
                ok += 1
            else:
                db.mark_status(row_id, status, error=err)
                if status == "dead_404":
                    dead += 1
                else:
                    retryable += 1

            if done_cnt % 100 == 0 or done_cnt == len(queue):
                print(
                    f"  Фото: {done_cnt}/{len(queue)} | ок: {ok} | 404: {dead} | врем.ошибок: {retryable}"
                )


# ======================= 2. DOCS =======================

def _add_doc_params(url: str, drop_dl: bool = False) -> str:
    parsed = urlparse(url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if drop_dl:
        params.pop("dl", None)
    params["api"] = "1"
    params["no_preview"] = "1"
    return urlunparse(parsed._replace(query=urlencode(params)))


def _extract_cd_name(resp: requests.Response, fallback: str) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    m_star = CD_FILENAME_STAR_RE.search(cd)
    if m_star:
        name = unquote(m_star.group(1).strip())
    else:
        m_plain = CD_FILENAME_RE.search(cd)
        if m_plain:
            raw = m_plain.group(1).strip()
            try:
                name = raw.encode("latin-1").decode("utf-8")
            except Exception:
                name = raw
        else:
            name = unquote(Path(urlparse(resp.url).path).name) or fallback
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .") or fallback


def _build_doc_session(cookie_src: Path, cache_dir: Path, acc_name: str) -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.headers.update({"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"})
    s.cookies.update(load_requests_cookiejar(cookie_src, cache_dir, acc_name))
    return s


def _fetch_doc_with_session(session: requests.Session, url: str) -> tuple[requests.Response | None, str]:
    resp = None
    for drop_dl in (False, True):
        resp = session.get(_add_doc_params(url, drop_dl=drop_dl), timeout=35, allow_redirects=True)
        if resp.status_code == 404:
            return None, "dead_404: 404 Not Found"
        resp.raise_for_status()
        ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "text/html":
            return resp, "ok"

        body = resp.text
        for raw_m in HTML_DIRECT_URL_RE.findall(body):
            direct = html.unescape(raw_m.replace("\\/", "/"))
            if any(x in direct.lower() for x in ("/images/", "favicon", "camera_")):
                continue
            r2 = session.get(direct, timeout=35, allow_redirects=True)
            if r2.status_code == 404:
                return None, "dead_404: 404 Not Found"
            r2.raise_for_status()
            if r2.headers.get("Content-Type", "").split(";")[0].strip().lower() != "text/html":
                return r2, "ok"

    title_m = re.search(r"<title[^>]*>(.*?)</title>", resp.text if resp else "", re.I | re.S)
    title = html.unescape(title_m.group(1)).strip() if title_m else "no title"
    return None, f"access_or_html: title='{title[:60]}'"


def _order_accounts_for_owner(
    owner_id: str, accounts: dict[str, dict], tried: set[str]
) -> list[str]:
    primary = [k for k, v in accounts.items() if str(v.get("vk_id", "")) == owner_id]
    others = [k for k in accounts if k not in primary]
    return [k for k in (*primary, *others) if k not in tried]


def download_docs(
    db: ArchiveDB,
    dialog_id: str,
    docs_dir: Path,
    accounts: dict[str, dict],
    cache_dir: Path,
    include_video_docs: bool = False,
    all_files: bool = False,
    sleep_sec: float = 0.7,
    retry_failed: bool = False,
    retry_denied: bool = False,
    retry_skipped: bool = False,
    owner_filter: str | None = None,
    limit: int = 0,
) -> None:
    docs_dir.mkdir(parents=True, exist_ok=True)
    statuses_list = ["pending"]
    if retry_failed:
        statuses_list.append("retryable")
    if retry_denied:
        statuses_list.append("access_denied")
    if retry_skipped:
        statuses_list.append("skipped_non_image")
    queue = db.get_queue(dialog_id, "doc", tuple(statuses_list), owner_id=owner_filter, limit=limit)
    print(f"\n[Документы | диалог {dialog_id}] В очереди: {len(queue)} (статусы: {', '.join(statuses_list)})")
    if not queue:
        return

    sessions: dict[str, requests.Session] = {}
    for name, acc in accounts.items():
        cp = Path(acc["cookies"])
        if cp.is_file():
            sessions[name] = _build_doc_session(cp, cache_dir, name)
    if not sessions:
        print("  Нет доступных файлов cookies в config.toml.")
        return

    ok = non_img = dead = denied = retryable = 0

    for idx, row in enumerate(queue, start=1):
        tried = {x for x in (row["tried_accounts"] or "").split(",") if x}
        if (retry_denied and row["status"] == "access_denied") or (
            retry_skipped and row["status"] == "skipped_non_image"
        ):
            tried.clear()
        acc_order = _order_accounts_for_owner(
            row["owner_id"], {k: accounts[k] for k in sessions}, tried
        )
        if not acc_order:
            acc_order = list(sessions.keys())

        dt = parse_db_dt(row["msg_date"])
        vk_id = row["vk_id"]
        saved = False
        final_status = "access_denied"
        final_err = ""

        for acc_name in acc_order:
            try:
                resp, st = _fetch_doc_with_session(sessions[acc_name], row["url"])
            except Exception as exc:
                final_status = "retryable"
                final_err = str(exc)
                break

            if resp is None:
                if st.startswith("dead_404"):
                    final_status = "dead_404"
                    final_err = st
                    break
                tried.add(acc_name)
                final_status = "access_denied"
                final_err = st
                continue

            ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            orig_name = _extract_cd_name(resp, vk_id)
            content = resp.content
            kind, ext = detect_media_kind(content, ctype, orig_name)

            allowed = all_files or kind == "image" or (include_video_docs and kind == "video")
            if not allowed:
                db.mark_status(
                    row["id"],
                    "skipped_non_image",
                    error=f"{ctype or 'unknown'} | {orig_name}",
                    tried_accounts=",".join(sorted(tried | {acc_name})),
                )
                non_img += 1
                print(f"  [{idx}/{len(queue)}] Не фото ({ctype or 'unknown'}): {orig_name}")
                saved = True
                break

            # Если реальный формат отличается (например, JPEG внутри .heic) — исправляем расширение
            cur_ext = Path(orig_name).suffix.lower()
            if ext and cur_ext != ext and (cur_ext in IMAGE_EXTS or cur_ext not in (IMAGE_EXTS | VIDEO_DOC_EXTS)):
                if cur_ext in IMAGE_EXTS and not (cur_ext == ".jpeg" and ext == ".jpg"):
                    orig_name = Path(orig_name).with_suffix(ext).name
                elif cur_ext not in (IMAGE_EXTS | VIDEO_DOC_EXTS):
                    orig_name = f"{orig_name}{ext}"

            date_prefix = dt.strftime("%Y-%m-%d_%H-%M-%S") if dt else "unknown_date"
            out_path = docs_dir / f"{date_prefix}_{vk_id}_{orig_name}"
            if dt and ext == ".jpg":
                content = inject_exif_if_missing(content, dt)
            out_path.write_bytes(content)
            if dt:
                os.utime(out_path, (dt.timestamp(), dt.timestamp()))

            db.mark_done(row["id"], str(out_path), len(content), sha256_bytes(content))
            ok += 1
            saved = True
            print(f"  [{idx}/{len(queue)}] OK [{acc_name}] ({len(content)/(1024**2):.2f} МБ): {out_path.name}")
            break

        if not saved:
            db.mark_status(row["id"], final_status, error=final_err, tried_accounts=",".join(sorted(tried)))
            if final_status == "dead_404":
                dead += 1
            elif final_status == "retryable":
                retryable += 1
            else:
                denied += 1
            print(f"  [{idx}/{len(queue)}] {final_status.upper()}: {vk_id} -> {final_err[:100]}")

        time.sleep(sleep_sec)

    print(
        f"  Итог документов: скачано={ok} | не фото={non_img} | 404={dead} | "
        f"нет доступа={denied} | врем.ошибок={retryable}"
    )


# ======================= 3. VIDEOS & UPGRADE =======================

class _YdlLogger:
    def __init__(self) -> None:
        self.oversized = False
        self.last_error = ""

    def reset(self) -> None:
        self.oversized = False
        self.last_error = ""

    def _chk(self, msg: str) -> None:
        low = msg.lower()
        if "max-filesize" in low or "larger than" in low:
            self.oversized = True

    def debug(self, msg: str) -> None:
        self._chk(msg)

    def info(self, msg: str) -> None:
        self._chk(msg)

    def warning(self, msg: str) -> None:
        self._chk(msg)

    def error(self, msg: str) -> None:
        self._chk(msg)
        self.last_error = msg.strip()


def _is_vk_target(target_url: str, ie_key: str) -> bool:
    if ie_key.lower().startswith("vk"):
        return True
    host = urlparse(target_url).netloc.lower()
    return any(host == h or host.endswith(f".{h}") for h in VK_HOSTS)


def _extract_native_vk(
    ydl: yt_dlp.YoutubeDL, url: str, allow_external: bool
) -> tuple[dict | None, str | None]:
    cur = url
    for _ in range(3):
        info = ydl.extract_info(cur, download=False, process=False)
        if not info:
            return None, None
        if info.get("_type") in ("url", "url_transparent"):
            target = info.get("url") or ""
            ie_key = info.get("ie_key") or ""
            if not allow_external and not _is_vk_target(target, ie_key):
                return None, target or ie_key or "external"
            cur = target
            continue
        return info, None
    return None, cur


def _classify_video_error(err: str) -> str:
    low = err.lower()
    if any(k in low for k in ("доступ ограничен", "access restricted", "private video")):
        return "access_denied"
    if any(k in low for k in ("видео недоступно", "video unavailable", "deleted", "404", "no video formats")):
        return "dead_404"
    return "retryable"


def _build_ydl_pool(
    videos_dir: Path,
    accounts: dict[str, dict],
    cache_dir: Path,
    limits: dict,
    prefix: str = "tmp_",
) -> tuple[dict[str, tuple[yt_dlp.YoutubeDL, _YdlLogger, list[Path]]], bool]:
    has_ffmpeg = shutil.which("ffmpeg") is not None
    max_h = int(limits.get("video_max_height", 1080))
    max_mb = int(limits.get("video_max_size_mb", 500))

    fmt = "bestvideo+bestaudio/best" if has_ffmpeg else "best[ext=mp4]/best"
    format_sort = [f"res:{max_h}", "ext:mp4:m4a"] if max_h > 0 else ["ext:mp4:m4a"]

    pool: dict[str, tuple[yt_dlp.YoutubeDL, _YdlLogger, list[Path]]] = {}
    for name, acc in accounts.items():
        cp = Path(acc["cookies"])
        if not cp.is_file():
            continue
        cfile = build_normalized_cookies_file(cp, cache_dir, name)
        logger = _YdlLogger()
        hook_files: list[Path] = []

        def make_hooks(hf: list[Path]):
            def ph(d: dict) -> None:
                if d.get("status") == "finished" and d.get("filename"):
                    hf.append(Path(d["filename"]))

            def pph(d: dict) -> None:
                if d.get("status") == "finished":
                    fp = (d.get("info_dict") or {}).get("filepath")
                    if fp:
                        hf.append(Path(fp))

            return ph, pph

        ph, pph = make_hooks(hook_files)
        opts: dict = {
            "format": fmt,
            "format_sort": format_sort,
            "outtmpl": str(videos_dir / f"{prefix}%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 3,
            "socket_timeout": 20,
            "max_filesize": max_mb * 1024 * 1024,
            "cookiefile": str(cfile),
            "logger": logger,
            "progress_hooks": [ph],
            "postprocessor_hooks": [pph],
        }
        if has_ffmpeg:
            opts["merge_output_format"] = "mp4"
        pool[name] = (yt_dlp.YoutubeDL(opts), logger, hook_files)

    return pool, has_ffmpeg


def _ensure_proper_mp4(path: Path, has_ffmpeg: bool) -> Path:
    """Если ffmpeg есть, а yt-dlp всё равно сохранил HLS MPEG-TS — перепаковываем в чистый MP4."""
    if not has_ffmpeg:
        return path
    if inspect_video_header(path) != "mpeg_ts_as_mp4":
        return path
    remuxed = path.with_name(f"{path.stem}_remux.mp4")
    if remux_to_mp4(path, remuxed):
        path.unlink(missing_ok=True)
        return remuxed
    return path


def _resolve_saved_ydl_file(result: dict | None, hook_files: list[Path]) -> Path | None:
    if result:
        for rd in result.get("requested_downloads") or ():
            if rd.get("filepath") and Path(rd["filepath"]).is_file():
                return Path(rd["filepath"])
        if result.get("filepath") and Path(result["filepath"]).is_file():
            return Path(result["filepath"])
    for p in reversed(hook_files):
        if p.is_file():
            return p
    return None


def download_videos(
    db: ArchiveDB,
    dialog_id: str,
    videos_dir: Path,
    accounts: dict[str, dict],
    cache_dir: Path,
    limits: dict,
    owner_filter: str | None = None,
    allow_external: bool = False,
    retry_failed: bool = False,
    retry_denied: bool = False,
    limit: int = 0,
) -> None:
    videos_dir.mkdir(parents=True, exist_ok=True)
    statuses_list = ["pending"]
    if retry_failed:
        statuses_list.append("retryable")
    if retry_denied:
        statuses_list.append("access_denied")

    queue = db.get_queue(
        dialog_id, "video", tuple(statuses_list), owner_id=owner_filter, only_own=True, limit=limit
    )
    free_now = shutil.disk_usage(videos_dir).free / (1024 ** 3)
    print(
        f"\n[Видео | диалог {dialog_id}] В очереди: {len(queue)} "
        f"(статусы: {', '.join(statuses_list)}) | свободно: {free_now:.1f} ГБ"
    )
    if not queue:
        return

    ydl_pool, has_ffmpeg = _build_ydl_pool(videos_dir, accounts, cache_dir, limits)
    if not ydl_pool:
        print("  Нет доступных cookies для видео.")
        return
    if not has_ffmpeg:
        print("  Внимание: ffmpeg не найден в PATH — качество будет ограничено готовыми потоками (до 720p).")

    max_mb = int(limits.get("video_max_size_mb", 500))
    min_free = float(limits.get("video_min_free_gb", 30.0))
    max_total = float(limits.get("video_max_total_gb", 0.0))
    sleep_sec = float(limits.get("video_sleep_sec", 1.0))

    try:
        session_bytes = 0
        ok = ext_cnt = oversized = dead = denied = retryable = 0

        for idx, row in enumerate(queue, start=1):
            cur_free = shutil.disk_usage(videos_dir).free / (1024 ** 3)
            if cur_free < min_free:
                print(f"\n  СТОП: свободно {cur_free:.1f} ГБ (< {min_free} ГБ).")
                break
            if max_total > 0 and (session_bytes / (1024 ** 3)) >= max_total:
                print(f"\n  СТОП: достигнут лимит партии {max_total} ГБ.")
                break

            tried = {x for x in (row["tried_accounts"] or "").split(",") if x}
            if retry_denied and row["status"] == "access_denied":
                tried.clear()
            acc_order = _order_accounts_for_owner(
                row["owner_id"], {k: accounts[k] for k in ydl_pool}, tried
            )
            if not acc_order:
                acc_order = list(ydl_pool.keys())

            dt = parse_db_dt(row["msg_date"])
            vk_id = row["vk_id"]
            handled = False
            last_status = "retryable"
            last_err = ""

            for acc_name in acc_order:
                ydl, logger, hook_files = ydl_pool[acc_name]
                logger.reset()
                hook_files.clear()
                try:
                    info, ext_url = _extract_native_vk(ydl, row["url"], allow_external)
                    if ext_url is not None:
                        db.mark_status(
                            row["id"], "skipped_external", external_url=ext_url,
                            tried_accounts=",".join(sorted(tried | {acc_name})),
                        )
                        ext_cnt += 1
                        handled = True
                        print(f"  [{idx}/{len(queue)}] ВНЕШНЕЕ: {vk_id} -> {ext_url[:75]}")
                        break
                    if info is None:
                        raise DownloadError("empty metadata")

                    result = ydl.process_ie_result(info, download=True)
                    saved_path = _resolve_saved_ydl_file(result, hook_files)

                    if saved_path and saved_path.is_file():
                        saved_path = _ensure_proper_mp4(saved_path, has_ffmpeg)
                        prefix = dt.strftime("%Y-%m-%d_%H-%M-%S") if dt else "unknown_date"
                        final_path = videos_dir / f"{prefix}_{vk_id}{saved_path.suffix}"
                        saved_path.replace(final_path)
                        sz = final_path.stat().st_size
                        session_bytes += sz
                        if dt:
                            os.utime(final_path, (dt.timestamp(), dt.timestamp()))
                        db.mark_done(row["id"], str(final_path), sz, sha256_file(final_path))
                        ok += 1
                        handled = True
                        print(
                            f"  [{idx}/{len(queue)}] OK [{acc_name}] ({sz/(1024**2):.1f} МБ | "
                            f"партия: {session_bytes/(1024**3):.2f} ГБ): {final_path.name}"
                        )
                        break

                    if logger.oversized:
                        db.mark_status(row["id"], "skipped_oversized", error=f">{max_mb}MB")
                        oversized += 1
                        handled = True
                        print(f"  [{idx}/{len(queue)}] КРУПНЕЕ {max_mb} МБ: {vk_id}")
                        break

                    raise DownloadError(logger.last_error or "file not saved")

                except KeyboardInterrupt:
                    print("\n  Остановлено пользователем.")
                    return
                except Exception as exc:
                    err_clean = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("\n", " ").strip()
                    if logger.oversized or "max-filesize" in err_clean.lower():
                        db.mark_status(row["id"], "skipped_oversized", error=err_clean)
                        oversized += 1
                        handled = True
                        print(f"  [{idx}/{len(queue)}] КРУПНЕЕ {max_mb} МБ: {vk_id}")
                        break

                    st = _classify_video_error(err_clean)
                    last_status, last_err = st, err_clean
                    tried.add(acc_name)
                    if st == "access_denied":
                        continue
                    break

            if not handled:
                db.mark_status(
                    row["id"], last_status, error=last_err, tried_accounts=",".join(sorted(tried))
                )
                if last_status == "dead_404":
                    dead += 1
                elif last_status == "access_denied":
                    denied += 1
                else:
                    retryable += 1
                print(f"  [{idx}/{len(queue)}] {last_status.upper()}: {vk_id} -> {last_err[:100]}")

            time.sleep(sleep_sec)

        print(
            f"  Итог видео: скачано={ok} ({session_bytes/(1024**3):.2f} ГБ) | "
            f"внешних={ext_cnt} | крупных={oversized} | 404={dead} | "
            f"нет доступа={denied} | врем.ошибок={retryable}"
        )
    finally:
        for ydl, _, _ in ydl_pool.values():
            ydl.close()


def _find_existing_video_file(row, videos_dir: Path) -> Path | None:
    fp = row["file_path"]
    if fp and Path(fp).is_file():
        return Path(fp)
    vk_id = row["vk_id"].lower()
    for p in videos_dir.iterdir():
        if p.is_file() and vk_id in p.name.lower() and not p.name.startswith("tmp_"):
            return p
    return None


def upgrade_videos(
    db: ArchiveDB,
    dialog_id: str,
    videos_dir: Path,
    accounts: dict[str, dict],
    cache_dir: Path,
    limits: dict,
    scope: str = "ts",
    dry_run: bool = False,
    remux_fallback: bool = True,
    limit: int = 0,
) -> None:
    if not shutil.which("ffmpeg"):
        raise SystemExit(
            "Ошибка: ffmpeg не найден в PATH.\n"
            "Установите его (winget install Gyan.FFmpeg), перезапустите терминал и повторите команду."
        )

    videos_dir.mkdir(parents=True, exist_ok=True)

    # 1. Проверяем, есть ли уже поставленные в очередь upgrade_pending, и добираем новые по --scope
    existing_pending = db.get_queue(dialog_id, "video", ("upgrade_pending",), only_own=True)
    to_mark: list[int] = []

    if existing_pending and scope == "all" and not dry_run:
        print(
            f"Продолжаю незавершённую очередь upgrade_pending ({len(existing_pending)} шт.); "
            f"уже завершённые видео повторно не добавляются."
        )

    if not existing_pending or scope == "ts":
        done_rows = db.get_queue(dialog_id, "video", ("done",), only_own=True)
        for r in done_rows:
            old_path = _find_existing_video_file(r, videos_dir)
            if scope == "all":
                to_mark.append(r["id"])
            elif old_path is not None:
                hdr = inspect_video_header(old_path)
                if hdr == "mpeg_ts_as_mp4" or hdr.startswith("broken:"):
                    to_mark.append(r["id"])

    if dry_run:
        print(
            f"[Dry-run | upgrade-videos | диалог {dialog_id} | scope={scope}]\n"
            f"  Уже в очереди upgrade_pending: {len(existing_pending)}\n"
            f"  Будет добавлено на перекачку:  {len(to_mark)}"
        )
        return

    if to_mark:
        db.mark_upgrade_pending(to_mark)

    queue = db.get_queue(dialog_id, "video", ("upgrade_pending",), only_own=True, limit=limit)
    free_now = shutil.disk_usage(videos_dir).free / (1024 ** 3)
    print(
        f"\n[Перекачка видео | диалог {dialog_id} | scope={scope}] "
        f"В очереди: {len(queue)} | свободно: {free_now:.1f} ГБ"
    )
    if not queue:
        return

    ydl_pool, has_ffmpeg = _build_ydl_pool(videos_dir, accounts, cache_dir, limits, prefix="tmp_upg_")
    max_mb = int(limits.get("video_max_size_mb", 500))
    min_free = float(limits.get("video_min_free_gb", 30.0))
    max_total = float(limits.get("video_max_total_gb", 0.0))
    sleep_sec = float(limits.get("video_sleep_sec", 1.0))

    try:
        session_bytes = 0
        upgraded = remuxed_local = oversized = kept_old = retryable = 0

        for idx, row in enumerate(queue, start=1):
            cur_free = shutil.disk_usage(videos_dir).free / (1024 ** 3)
            if cur_free < min_free:
                print(f"\n  СТОП: свободно {cur_free:.1f} ГБ (< {min_free} ГБ).")
                break
            if max_total > 0 and (session_bytes / (1024 ** 3)) >= max_total:
                print(f"\n  СТОП: достигнут лимит партии {max_total} ГБ.")
                break

            old_path = _find_existing_video_file(row, videos_dir)
            old_size = old_path.stat().st_size if (old_path and old_path.is_file()) else 0
            dt = parse_db_dt(row["msg_date"])
            vk_id = row["vk_id"]

            acc_order = _order_accounts_for_owner(
                row["owner_id"], {k: accounts[k] for k in ydl_pool}, set()
            )
            if not acc_order:
                acc_order = list(ydl_pool.keys())

            success = False
            last_st = "retryable"
            last_err = ""

            for acc_name in acc_order:
                ydl, logger, hook_files = ydl_pool[acc_name]
                logger.reset()
                hook_files.clear()
                try:
                    info, ext_url = _extract_native_vk(ydl, row["url"], allow_external=False)
                    if ext_url is not None:
                        last_st, last_err = "dead_404", f"external: {ext_url}"
                        break
                    if info is None:
                        raise DownloadError("empty metadata")

                    result = ydl.process_ie_result(info, download=True)
                    new_path = _resolve_saved_ydl_file(result, hook_files)

                    if not new_path or not new_path.is_file():
                        if logger.oversized:
                            oversized += 1
                            if old_path and old_path.is_file():
                                db.mark_done(
                                    row["id"], str(old_path), old_size,
                                    note=f"upgrade_oversized: >{max_mb}MB",
                                )
                            else:
                                db.mark_status(row["id"], "skipped_oversized", error=f">{max_mb}MB")
                            success = True
                            print(f"  [{idx}/{len(queue)}] КРУПНЕЕ {max_mb} МБ (оставлен старый): {vk_id}")
                            break
                        raise DownloadError(logger.last_error or "file not saved")

                    new_path = _ensure_proper_mp4(new_path, has_ffmpeg)
                    if inspect_video_header(new_path) != "ok":
                        new_path.unlink(missing_ok=True)
                        raise DownloadError("downloaded file failed MP4 header check")

                    prefix = dt.strftime("%Y-%m-%d_%H-%M-%S") if dt else "unknown_date"
                    final_path = videos_dir / f"{prefix}_{vk_id}{new_path.suffix}"

                    # Удаляем старый файл только ПОСЛЕ полной проверки нового
                    if old_path and old_path.is_file() and old_path.resolve() != final_path.resolve():
                        old_path.unlink(missing_ok=True)
                    new_path.replace(final_path)

                    new_size = final_path.stat().st_size
                    session_bytes += new_size
                    if dt:
                        os.utime(final_path, (dt.timestamp(), dt.timestamp()))
                    db.mark_done(row["id"], str(final_path), new_size, sha256_file(final_path))
                    upgraded += 1
                    success = True
                    print(
                        f"  [{idx}/{len(queue)}] UPGRADED [{acc_name}] "
                        f"({old_size/(1024**2):.1f} -> {new_size/(1024**2):.1f} МБ): {final_path.name}"
                    )
                    break

                except KeyboardInterrupt:
                    print("\n  Остановлено пользователем.")
                    return
                except Exception as exc:
                    err_clean = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("\n", " ").strip()
                    if logger.oversized or "max-filesize" in err_clean.lower():
                        oversized += 1
                        if old_path and old_path.is_file():
                            db.mark_done(
                                row["id"], str(old_path), old_size,
                                note=f"upgrade_oversized: >{max_mb}MB",
                            )
                        else:
                            db.mark_status(row["id"], "skipped_oversized", error=err_clean)
                        success = True
                        print(f"  [{idx}/{len(queue)}] КРУПНЕЕ {max_mb} МБ (оставлен старый): {vk_id}")
                        break

                    st = _classify_video_error(err_clean)
                    last_st, last_err = st, err_clean
                    if st == "access_denied":
                        continue
                    break

            if not success:
                if last_st == "retryable":
                    retryable += 1
                    db.mark_status(row["id"], "upgrade_pending", error=last_err)
                    print(f"  [{idx}/{len(queue)}] ВРЕМ.ОШИБКА (оставлен в очереди, старый файл цел): {vk_id} -> {last_err[:90]}")
                elif remux_fallback and old_path and old_path.is_file() and inspect_video_header(old_path) == "mpeg_ts_as_mp4":
                    remux_tmp = old_path.with_name(f"tmp_remux_{vk_id}.mp4")
                    if remux_to_mp4(old_path, remux_tmp):
                        final_path = old_path.with_suffix(".mp4")
                        old_path.unlink(missing_ok=True)
                        remux_tmp.replace(final_path)
                        if dt:
                            os.utime(final_path, (dt.timestamp(), dt.timestamp()))
                        sz = final_path.stat().st_size
                        db.mark_done(row["id"], str(final_path), sz, sha256_file(final_path), note="local_remux_fallback")
                        remuxed_local += 1
                        print(f"  [{idx}/{len(queue)}] REMUX LOCAL (на ВК удалено, перепаковано локально): {final_path.name}")
                    else:
                        kept_old += 1
                        db.mark_done(row["id"], str(old_path), old_size, note=f"upgrade_failed: {last_err[:80]}")
                        print(f"  [{idx}/{len(queue)}] ОСТАВЛЕН СТАРЫЙ: {vk_id} -> {last_err[:90]}")
                else:
                    kept_old += 1
                    if old_path and old_path.is_file():
                        db.mark_done(row["id"], str(old_path), old_size, note=f"upgrade_failed: {last_err[:80]}")
                    else:
                        db.mark_status(row["id"], last_st, error=last_err)
                    print(f"  [{idx}/{len(queue)}] ОСТАВЛЕН СТАРЫЙ ({last_st}): {vk_id} -> {last_err[:90]}")

            time.sleep(sleep_sec)

        print(
            f"\n  Итог перекачки: перекачано={upgraded} ({session_bytes/(1024**3):.2f} ГБ) | "
            f"локальный remux={remuxed_local} | крупных={oversized} | "
            f"оставлен старый={kept_old} | врем.ошибок={retryable}"
        )
    finally:
        for ydl, _, _ in ydl_pool.values():
            ydl.close()
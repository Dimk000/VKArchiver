from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

MSG_SPLIT_RE = re.compile(r'<div\s+class=["\']message["\'][^>]*>', re.IGNORECASE)
ATT_SPLIT_RE = re.compile(r'<div\s+class=["\']attachment["\'][^>]*>', re.IGNORECASE)
HEADER_RE = re.compile(r'<div\s+class=["\']message__header["\'][^>]*>(.*?)</div>', re.I | re.S)
DESC_RE = re.compile(r'<div\s+class=["\']attachment__description["\'][^>]*>(.*?)</div>', re.I | re.S)
CRUMB_RE = re.compile(r'<div\s+class=["\']ui_crumb["\'][^>]*>(.*?)</div>', re.I | re.S)
A_LINK_RE = re.compile(r"<a\b[^>]*attachment__link[^>]*>", re.IGNORECASE)
HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)
TAG_STRIP_RE = re.compile(r"<[^>]+>")

PHOTO_URL_RE = re.compile(
    r"^https?://[a-zA-Z0-9.-]+\.(?:userapi\.com|vk\.me)/"
    r"(?:(?:impg|impf)/|.+?\.(?:jpe?g|png|webp|heic|heif|gif|bmp|tiff?)(?:\?|$))",
    re.IGNORECASE,
)
AUDIO_SKIP_RE = re.compile(r"(?:/amsg2?/|\.ogg(?:$|\?)|\.mp3(?:$|\?)|voice_recording)", re.IGNORECASE)
DOC_URL_RE = re.compile(r"/(doc(-?\d+)_(\d+))", re.IGNORECASE)
VIDEO_URL_RE = re.compile(r"/(video(-?\d+)_(\d+))", re.IGNORECASE)

RU_DATE_RE = re.compile(
    r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})\s+в\s+(\d{1,2}):(\d{2})(?::(\d{2}))?",
    re.IGNORECASE,
)
EN_DATE_RE = re.compile(
    r"(\d{1,2})\s+([a-z]+)\s+(\d{4})\s+at\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(am|pm))?",
    re.IGNORECASE,
)
MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5,
    "июн": 6, "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5,
    "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def natural_sort_key(path: Path) -> tuple[int, str]:
    m = re.search(r"(\d+)", path.stem)
    return (int(m.group(1)) if m else -1, path.name)


def read_html_auto(path: Path) -> str:
    raw = path.read_bytes()
    head = raw[:1024].decode("ascii", errors="ignore").lower()
    if "windows-1251" in head or "cp1251" in head:
        return raw.decode("cp1251", errors="ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="ignore")


def parse_date(text: str) -> str | None:
    m = RU_DATE_RE.search(text)
    if m:
        day, mon_s, year, h, mi, sec = m.groups()
        mon = MONTHS.get(mon_s.lower()[:3])
        if mon:
            return datetime(int(year), mon, int(day), int(h), int(mi), int(sec or 0)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
    m = EN_DATE_RE.search(text)
    if m:
        day, mon_s, year, h, mi, sec, ampm = m.groups()
        mon = MONTHS.get(mon_s.lower()[:3])
        if mon:
            hour = int(h)
            if ampm:
                ap = ampm.lower()
                if ap == "pm" and hour != 12:
                    hour += 12
                elif ap == "am" and hour == 12:
                    hour = 0
            return datetime(int(year), mon, int(day), hour, int(mi), int(sec or 0)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
    return None


def scan_dialog_html(
    dialog_id: str, html_dir: Path, own_ids: set[str]
) -> tuple[str, list[tuple]]:
    html_files = sorted(
        (p for p in html_dir.iterdir() if p.is_file() and p.suffix.lower() == ".html"),
        key=natural_sort_key,
    )
    total_files = len(html_files)
    dialog_name = ""

    found: dict[tuple[str, str], list] = {}

    def register(
        mtype: str, vk_id: str, owner_id: str, is_own: int, url: str, dt: str | None, status: str
    ) -> None:
        key = (mtype, vk_id)
        if key not in found:
            found[key] = [owner_id, is_own, url, dt, status]
        else:
            cur = found[key]
            if dt and (cur[3] is None or dt < cur[3]):
                cur[3] = dt
            if is_own > cur[1]:
                cur[1] = is_own
                if cur[4] == "skipped_other_video":
                    cur[4] = "pending"

    for idx, html_file in enumerate(html_files, start=1):
        text = read_html_auto(html_file)
        if not dialog_name:
            crumbs = CRUMB_RE.findall(text)
            if crumbs:
                dialog_name = html.unescape(TAG_STRIP_RE.sub("", crumbs[-1])).strip()

        for chunk in MSG_SPLIT_RE.split(text)[1:]:
            hm = HEADER_RE.search(chunk)
            dt = parse_date(TAG_STRIP_RE.sub(" ", hm.group(1))) if hm else None

            for att in ATT_SPLIT_RE.split(chunk)[1:]:
                dm = DESC_RE.search(att)
                desc = html.unescape(TAG_STRIP_RE.sub("", dm.group(1))).strip().lower() if dm else ""
                am = A_LINK_RE.search(att)
                if not am:
                    continue
                href_m = HREF_RE.search(am.group(0))
                if not href_m:
                    continue
                url = html.unescape(href_m.group(1)).strip()

                if AUDIO_SKIP_RE.search(url):
                    continue

                if PHOTO_URL_RE.match(url):
                    base = re.sub(r'[<>:"/\\|?*]', "_", Path(urlparse(url).path).name)
                    if base:
                        register("photo", base, "", 1, url, dt, "pending")
                elif DOC_URL_RE.search(url):
                    m = DOC_URL_RE.search(url)
                    assert m is not None
                    register("doc", m.group(1), m.group(2), 1, url, dt, "pending")
                elif "видео" in desc or "video" in desc:
                    m = VIDEO_URL_RE.search(url)
                    if m:
                        owner_id = m.group(2)
                        is_own = 1 if (not own_ids or owner_id in own_ids) else 0
                        status = "pending" if is_own else "skipped_other_video"
                        register("video", m.group(1), owner_id, is_own, url, dt, status)

        if idx % 500 == 0 or idx == total_files:
            print(f"  [{dialog_id}] HTML: {idx}/{total_files} | найдено медиа: {len(found)}")

    rows = [
        (dialog_id, mtype, vk_id, v[0], v[1], v[2], v[3], v[4])
        for (mtype, vk_id), v in found.items()
    ]
    return dialog_name, rows
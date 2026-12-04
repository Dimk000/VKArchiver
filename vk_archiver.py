from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

from cookies_util import verify_all_accounts
from db import ArchiveDB
from downloaders import download_docs, download_photos, download_videos, upgrade_videos
from parser import scan_dialog_html

PHOTO_EXISTING_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}|unknown_date)_(?:\d+|retry\d+)_(.+)$"
)
DOC_ID_RE = re.compile(r"(doc-?\d+_\d+)", re.IGNORECASE)
VIDEO_ID_RE = re.compile(r"(video-?\d+_\d+)", re.IGNORECASE)
MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff",
    ".mp4", ".mov", ".mkv", ".webm", ".avi",
}


def find_default_config() -> Path:
    cwd_cfg = Path.cwd() / "config.toml"
    if cwd_cfg.is_file():
        return cwd_cfg
    return Path(__file__).resolve().parent / "config.toml"


def resolve_path(raw: str | Path, base_dir: Path) -> Path:
    expanded = os.path.expandvars(str(raw).strip())
    p = Path(expanded).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def normalize_config(cfg: dict, base_dir: Path) -> dict:
    cfg["db_path"] = str(resolve_path(cfg.get("db_path", "state.db"), base_dir))
    cfg["cookies_cache_dir"] = str(
        resolve_path(cfg.get("cookies_cache_dir", ".cookies_cache"), base_dir)
    )
    cfg["default_output_root"] = str(
        resolve_path(cfg.get("default_output_root", "output"), base_dir)
    )

    for acc in cfg.get("accounts", {}).values():
        raw_c = str(acc.get("cookies", "")).strip()
        if raw_c:
            acc["cookies"] = str(resolve_path(raw_c, base_dir))

    for dcfg in cfg.get("dialogs", {}).values():
        for key in ("html_dir", "photos_dir", "docs_dir", "videos_dir"):
            raw_v = str(dcfg.get(key, "")).strip()
            if raw_v:
                dcfg[key] = str(resolve_path(raw_v, base_dir))

    return cfg


def load_config(path: Path) -> tuple[dict, Path]:
    cfg_path = path.expanduser().resolve()
    if not cfg_path.is_file():
        raise SystemExit(
            f"Файл конфигурации не найден: {cfg_path}\n"
            f"Запустите мастер настройки: python setup_wizard.py"
        )
    with cfg_path.open("rb") as f:
        cfg = tomllib.load(f)
    return normalize_config(cfg, cfg_path.parent), cfg_path


def get_dialog_cfg(cfg: dict, dialog_id: str) -> dict:
    dialogs = cfg.get("dialogs", {})
    if dialog_id not in dialogs:
        avail = ", ".join(dialogs.keys()) or "(нет диалогов)"
        raise SystemExit(f"Диалог '{dialog_id}' не найден в config.toml. Доступные: {avail}")
    return dialogs[dialog_id]


def resolve_dialog_dirs(cfg: dict, dialog_id: str) -> tuple[Path, Path, Path]:
    dcfg = get_dialog_cfg(cfg, dialog_id)
    root = Path(cfg["default_output_root"]) / dialog_id
    photos = Path(dcfg["photos_dir"]) if dcfg.get("photos_dir") else root / "photos"
    docs = Path(dcfg["docs_dir"]) if dcfg.get("docs_dir") else root / "docs"
    videos = Path(dcfg["videos_dir"]) if dcfg.get("videos_dir") else root / "videos"
    return photos, docs, videos


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_file_header(path: Path) -> str:
    sz = path.stat().st_size
    if sz == 0:
        return "broken:0_bytes"
    with path.open("rb") as f:
        head = f.read(512)
    ext = path.suffix.lower()

    if ext in {".jpg", ".jpeg"}:
        return "ok" if head.startswith(b"\xff\xd8") else "broken:bad_jpeg"
    if ext == ".png":
        return "ok" if head.startswith(b"\x89PNG\r\n\x1a\n") else "broken:bad_png"
    if ext == ".webp":
        return "ok" if (head[:4] == b"RIFF" and head[8:12] == b"WEBP") else "broken:bad_webp"
    if ext == ".gif":
        return "ok" if head.startswith((b"GIF87a", b"GIF89a")) else "broken:bad_gif"
    if ext in {".heic", ".heif"}:
        if b"ftyp" in head[:16]:
            return "ok"
        if head.startswith(b"\xff\xd8"):
            return "mismatched:jpeg_in_heic"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "mismatched:png_in_heic"
        return "broken:bad_heic"
    if ext in {".mp4", ".mov", ".m4v"}:
        if b"ftyp" in head[:24]:
            return "ok"
        if len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
            return "mpeg_ts_as_mp4"
        return "broken:bad_mp4"
    if ext in {".mkv", ".webm"}:
        return "ok" if head.startswith(b"\x1a\x45\xdf\xa3") else "broken:bad_ebml"
    return "ok"


def ensure_cookies_ok(cfg: dict, ignore_bad: bool, owner_filter: str | None = None) -> dict[str, dict]:
    accounts = cfg.get("accounts", {})
    cache_dir = Path(cfg["cookies_cache_dir"])

    effective_owner = None
    if owner_filter and any(str(v.get("vk_id", "")) == str(owner_filter) for v in accounts.values()):
        effective_owner = owner_filter

    all_ok, results = verify_all_accounts(accounts, cache_dir, only_owner=effective_owner)
    working = {k: v for k, v in accounts.items() if results.get(k, (False, ""))[0]}

    if not all_ok and not ignore_bad:
        raise SystemExit(
            "\nОстановлено: не все cookies прошли проверку (см. [FAIL] выше).\n"
            "Обновите протухшие cookies или запустите с флагом --ignore-bad-cookies, "
            "если хотите продолжить только с рабочими аккаунтами."
        )
    if not working:
        raise SystemExit("\nОстановлено: нет ни одного рабочего аккаунта с валидными cookies.")
    return working


def cmd_show_config(cfg: dict, cfg_path: Path, dialog_filter: str | None) -> None:
    def mark(p: Path, expect_file: bool = False) -> str:
        ok = p.is_file() if expect_file else p.is_dir()
        return "OK     " if ok else "MISSING"

    ffmpeg = shutil.which("ffmpeg")
    print(f"=== Конфигурация ({cfg_path}) ===")
    print(f"  ffmpeg              : {'OK (' + ffmpeg + ')' if ffmpeg else 'MISSING'}")

    db_p = Path(cfg["db_path"])
    cache_p = Path(cfg["cookies_cache_dir"])
    out_p = Path(cfg["default_output_root"])
    print(f"  db_path             : [{mark(db_p, expect_file=True)}] {db_p}")
    print(f"  cookies_cache_dir   : [{mark(cache_p)}] {cache_p}")
    print(f"  default_output_root : [{mark(out_p)}] {out_p}")

    limits = cfg.get("limits", {})
    print(
        f"  limits              : workers={limits.get('photo_workers', 8)}, "
        f"per_host={limits.get('per_host_concurrency', 2)}, "
        f"max_height={limits.get('video_max_height', 1080)}, "
        f"max_size_mb={limits.get('video_max_size_mb', 500)}, "
        f"min_free_gb={limits.get('video_min_free_gb', 30.0)}, "
        f"max_total_gb={limits.get('video_max_total_gb', 0.0)}"
    )

    print("\n=== Аккаунты ===")
    for name, acc in cfg.get("accounts", {}).items():
        cp = Path(acc["cookies"]) if acc.get("cookies") else None
        st = f"[{mark(cp, expect_file=True)}] {cp}" if cp else "[MISSING] не указан"
        print(f"  {name:12s} (vk_id={acc.get('vk_id', '-')}): {st}")

    print("\n=== Диалоги ===")
    targets = [dialog_filter] if dialog_filter else list(cfg.get("dialogs", {}).keys())
    for did in targets:
        dcfg = get_dialog_cfg(cfg, did)
        h_dir = Path(dcfg["html_dir"]) if dcfg.get("html_dir") else Path("")
        p_dir, d_dir, v_dir = resolve_dialog_dirs(cfg, did)
        print(f"  [{did}] own_ids={dcfg.get('own_ids', [])}")
        print(f"    html_dir  : [{mark(h_dir)}] {h_dir}")
        print(f"    photos_dir: [{mark(p_dir)}] {p_dir}")
        print(f"    docs_dir  : [{mark(d_dir)}] {d_dir}")
        print(f"    videos_dir: [{mark(v_dir)}] {v_dir}")


def cmd_scan(cfg: dict, db: ArchiveDB, dialog_filter: str | None) -> None:
    targets = [dialog_filter] if dialog_filter else list(cfg.get("dialogs", {}).keys())
    for did in targets:
        dcfg = get_dialog_cfg(cfg, did)
        html_dir = Path(dcfg["html_dir"])
        own_ids = {str(x) for x in dcfg.get("own_ids", [])}
        if not html_dir.is_dir():
            print(f"[{did}] Папка HTML не найдена: {html_dir}")
            continue
        print(f"Сканирование диалога {did}: {html_dir}")
        name, rows = scan_dialog_html(did, html_dir, own_ids)
        db.upsert_dialog(did, name or did, html_dir, sorted(own_ids))
        db.upsert_media_batch(rows)
        print(f"  Сохранено в state.db: {len(rows)} записей (имя чата: '{name or did}')")


def cmd_adopt(cfg: dict, db: ArchiveDB, dialog_id: str, videos_done_path: Path | None, do_hash: bool) -> None:
    photos_dir, docs_dir, videos_dir = resolve_dialog_dirs(cfg, dialog_id)

    photo_map: dict[str, tuple[str | None, int | None, str | None]] = {}
    if photos_dir.is_dir():
        for p in photos_dir.iterdir():
            if not p.is_file() or p.name.startswith("tmp_") or p.suffix.lower() not in MEDIA_EXTS or p.stat().st_size == 0:
                continue
            m = PHOTO_EXISTING_RE.match(p.name)
            if m:
                photo_map[m.group(1).lower()] = (
                    str(p), p.stat().st_size, sha256_file(p) if do_hash else None
                )
    n_p = db.adopt_records(dialog_id, "photo", photo_map)

    doc_map: dict[str, tuple[str | None, int | None, str | None]] = {}
    if docs_dir.is_dir():
        for p in docs_dir.iterdir():
            if not p.is_file() or p.name.startswith("tmp_") or p.suffix.lower() not in MEDIA_EXTS or p.stat().st_size == 0:
                continue
            m = DOC_ID_RE.search(p.name)
            if m:
                doc_map[m.group(1).lower()] = (
                    str(p), p.stat().st_size, sha256_file(p) if do_hash else None
                )
    n_d = db.adopt_records(dialog_id, "doc", doc_map)

    vid_map: dict[str, tuple[str | None, int | None, str | None]] = {}
    vdone = videos_done_path or (videos_dir / "videos_done.txt")
    if vdone.is_file():
        for line in vdone.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = VIDEO_ID_RE.search(line)
            if m:
                vid_map[m.group(1).lower()] = (None, None, None)
    if videos_dir.is_dir():
        for p in videos_dir.iterdir():
            if not p.is_file() or p.name.startswith("tmp_") or p.suffix.lower() not in MEDIA_EXTS or p.stat().st_size == 0:
                continue
            m = VIDEO_ID_RE.search(p.name)
            if m:
                vid_map[m.group(1).lower()] = (
                    str(p), p.stat().st_size, sha256_file(p) if do_hash else None
                )
    n_v = db.adopt_records(dialog_id, "video", vid_map)

    print(f"Подхвачено в state.db [{dialog_id}]: фото={n_p} | документов={n_d} | видео={n_v}")


def cmd_status(db: ArchiveDB, dialog_filter: str | None) -> None:
    rows = db.get_stats(dialog_filter)
    if not rows:
        print("База пуста. Сначала выполните: python vk_archiver.py scan")
        return
    cur_key = None
    for r in rows:
        key = (r["dialog_id"], r["media_type"])
        if key != cur_key:
            print(f"\n=== Диалог {r['dialog_id']} | {r['media_type']} ===")
            cur_key = key
        gb = r["total_bytes"] / (1024 ** 3)
        gb_str = f" ({gb:.2f} ГБ)" if r["total_bytes"] else ""
        print(f"  {r['status']:22s}: {r['cnt']}{gb_str}")


def cmd_validate(cfg: dict, dialog_id: str) -> None:
    photos_dir, docs_dir, videos_dir = resolve_dialog_dirs(cfg, dialog_id)
    for label, folder in [("Фото", photos_dir), ("Документы", docs_dir), ("Видео", videos_dir)]:
        if not folder.is_dir():
            print(f"\n=== {label}: нет папки {folder} ===")
            continue

        all_entries = [p for p in folder.iterdir() if p.is_file()]
        tmp_files = [p for p in all_entries if p.name.startswith("tmp_")]
        files = [p for p in all_entries if not p.name.startswith("tmp_") and p.suffix.lower() in MEDIA_EXTS]

        status_cnt: Counter[str] = Counter()
        broken: list[tuple[Path, str]] = []
        mismatched: list[tuple[Path, str]] = []
        by_size: dict[int, list[Path]] = defaultdict(list)
        total_b = 0

        for p in files:
            sz = p.stat().st_size
            total_b += sz
            st = inspect_file_header(p)
            status_cnt[st] += 1
            if st.startswith("broken:"):
                broken.append((p, st))
            elif st.startswith("mismatched:"):
                mismatched.append((p, st))
            else:
                by_size[sz].append(p)

        dup_groups = []
        for grp in by_size.values():
            if len(grp) < 2:
                continue
            by_h: dict[str, list[Path]] = defaultdict(list)
            for p in grp:
                by_h[sha256_file(p)].append(p)
            for hg in by_h.values():
                if len(hg) > 1:
                    dup_groups.append(sorted(hg))

        extra_dups = sum(len(g) - 1 for g in dup_groups)
        print(f"\n=== {label} ({folder}) ===")
        print(f"  Файлов: {len(files)} | Объём: {total_b / (1024**3):.2f} ГБ")
        if tmp_files:
            print(f"  Временных хвостов tmp_* (от прерванных загрузок, можно удалить): {len(tmp_files)}")
        if status_cnt["mpeg_ts_as_mp4"]:
            print(f"  HLS/MPEG-TS (требуют upgrade-videos): {status_cnt['mpeg_ts_as_mp4']}")
        if mismatched:
            print(f"  С несовпадающим расширением: {len(mismatched)}")
            for p, st in mismatched[:10]:
                print(f"    ? {p.name} ({st})")
        print(f"  Реально битых / пустых: {len(broken)}")
        for p, st in broken[:10]:
            print(f"    ! {p.name} ({st})")
        print(f"  Точных дубликатов (SHA-256): {extra_dups} (в {len(dup_groups)} группах)")


def cmd_dedup(cfg: dict, dialog_id: str, move_to: Path | None) -> None:
    photos_dir, docs_dir, videos_dir = resolve_dialog_dirs(cfg, dialog_id)
    total_dups = 0
    for label, folder in [("photos", photos_dir), ("docs", docs_dir), ("videos", videos_dir)]:
        if not folder.is_dir():
            continue
        by_size: dict[int, list[Path]] = defaultdict(list)
        for p in folder.iterdir():
            if (
                p.is_file()
                and not p.name.startswith("tmp_")
                and p.suffix.lower() in MEDIA_EXTS
                and p.stat().st_size > 0
            ):
                by_size[p.stat().st_size].append(p)
        for grp in by_size.values():
            if len(grp) < 2:
                continue
            by_h: dict[str, list[Path]] = defaultdict(list)
            for p in grp:
                by_h[sha256_file(p)].append(p)
            for hg in by_h.values():
                if len(hg) < 2:
                    continue
                ordered = sorted(hg, key=lambda x: x.name)
                keep, extras = ordered[0], ordered[1:]
                for ex in extras:
                    total_dups += 1
                    if move_to:
                        dst_dir = move_to / dialog_id / label
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(ex), str(dst_dir / ex.name))
                        print(f"  [MOVED] {ex.name} (копия {keep.name})")
                    else:
                        print(f"  [DUP]   {ex.name} == {keep.name}")
    mode = "перемещено в карантин" if move_to else "найдено (dry-run, добавьте --move-to для перемещения)"
    print(f"\nИтог dedup [{dialog_id}]: {total_dups} дубликатов ({mode})")


def main() -> None:
    parser = argparse.ArgumentParser(description="VK Archive Media Archiver (SQLite)")
    parser.add_argument(
        "--config",
        type=Path,
        default=find_default_config(),
        help="Путь к config.toml (по умолч. ищется в текущей папке или рядом со скриптом)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show-config", help="Показать итоговые разрешённые пути и проверить их наличие")
    p_show.add_argument("--dialog", help="Показать только указанный диалог")

    sub.add_parser("check-cookies", help="Проверить валидность всех cookies из config.toml")

    p_scan = sub.add_parser("scan", help="Просканировать HTML-архив(ы) в SQLite")
    p_scan.add_argument("--dialog", help="ID диалога из config.toml (по умолч. все)")

    p_adopt = sub.add_parser("adopt", help="Подхватить уже скачанные файлы и videos_done.txt в SQLite")
    p_adopt.add_argument("--dialog", required=True, help="ID диалога из config.toml")
    p_adopt.add_argument("--videos-done", type=Path, help="Путь к videos_done.txt (опционально)")
    p_adopt.add_argument("--hash", action="store_true", help="Сразу посчитать SHA-256")

    p_st = sub.add_parser("status", help="Показать сводку из state.db")
    p_st.add_argument("--dialog", help="ID диалога (опционально)")

    p_dl = sub.add_parser("download", help="Скачать медиа по базе state.db")
    p_dl.add_argument("target", choices=("photos", "docs", "videos", "all"))
    p_dl.add_argument("--dialog", help="ID диалога (по умолч. все)")
    p_dl.add_argument("--retry", action="store_true", help="Повторить только временные ошибки (retryable)")
    p_dl.add_argument("--retry-denied", action="store_true", help="Также повторить access_denied")
    p_dl.add_argument(
        "--retry-skipped",
        action="store_true",
        help="Перепроверить skipped_non_image (для docs с --all-files/--include-video-docs)",
    )
    p_dl.add_argument("--owner", help="Фильтр по owner_id (для docs/videos)")
    p_dl.add_argument("--include-video-docs", action="store_true", help="Качать .MOV/.mp4 из Документов")
    p_dl.add_argument("--all-files", action="store_true", help="Качать вообще все Документы (PDF и др.)")
    p_dl.add_argument("--allow-external", action="store_true", help="Не пропускать YouTube/внешние видео")
    p_dl.add_argument("--ignore-bad-cookies", action="store_true", help="Продолжать, если часть cookies невалидна")
    p_dl.add_argument("--limit", type=int, default=0, help="Ограничить число элементов за запуск")

    p_upg = sub.add_parser(
        "upgrade-videos",
        help="Безопасно перекачать MPEG-TS (или все) видео в полноценный MP4 с помощью ffmpeg",
    )
    p_upg.add_argument("--dialog", required=True, help="ID диалога")
    p_upg.add_argument(
        "--scope",
        choices=("ts", "all"),
        default="ts",
        help="ts = только MPEG-TS/битые (по умолч.), all = перекачать все видео диалога в макс. качестве",
    )
    p_upg.add_argument("--dry-run", action="store_true", help="Только показать количество видео на перекачку")
    p_upg.add_argument("--no-remux-fallback", action="store_true", help="Не перепаковывать локально при 404")
    p_upg.add_argument("--ignore-bad-cookies", action="store_true", help="Продолжать, если часть cookies невалидна")
    p_upg.add_argument("--limit", type=int, default=0, help="Ограничить число видео за запуск (для теста)")

    p_val = sub.add_parser("validate", help="Проверить целостность файлов на диске")
    p_val.add_argument("--dialog", required=True, help="ID диалога")

    p_dup = sub.add_parser("dedup", help="Найти или перенести в карантин точные SHA-256 дубликаты")
    p_dup.add_argument("--dialog", required=True, help="ID диалога")
    p_dup.add_argument("--move-to", type=Path, help="Папка карантина для перемещения дублей")

    args = parser.parse_args()
    cfg, cfg_path = load_config(args.config)

    if args.cmd == "show-config":
        cmd_show_config(cfg, cfg_path, args.dialog)
        return

    if args.cmd == "check-cookies":
        cache_dir = Path(cfg["cookies_cache_dir"])
        all_ok, _ = verify_all_accounts(cfg.get("accounts", {}), cache_dir)
        raise SystemExit(0 if all_ok else 1)

    db = ArchiveDB(Path(cfg["db_path"]))
    try:
        if args.cmd == "scan":
            cmd_scan(cfg, db, args.dialog)
        elif args.cmd == "adopt":
            vdone = args.videos_done.expanduser() if args.videos_done else None
            cmd_adopt(cfg, db, args.dialog, vdone, args.hash)
        elif args.cmd == "status":
            cmd_status(db, args.dialog)
        elif args.cmd == "validate":
            cmd_validate(cfg, args.dialog)
        elif args.cmd == "dedup":
            dst = args.move_to.expanduser() if args.move_to else None
            cmd_dedup(cfg, args.dialog, dst)
        elif args.cmd == "upgrade-videos":
            _, _, v_dir = resolve_dialog_dirs(cfg, args.dialog)
            cache_dir = Path(cfg["cookies_cache_dir"])
            working_accounts = cfg.get("accounts", {})
            if not args.dry_run:
                working_accounts = ensure_cookies_ok(cfg, args.ignore_bad_cookies)
            upgrade_videos(
                db, args.dialog, v_dir, working_accounts, cache_dir, cfg.get("limits", {}),
                scope=args.scope,
                dry_run=args.dry_run,
                remux_fallback=not args.no_remux_fallback,
                limit=args.limit,
            )
        elif args.cmd == "download":
            targets = [args.dialog] if args.dialog else list(cfg.get("dialogs", {}).keys())
            for did in targets:
                get_dialog_cfg(cfg, did)
            limits = cfg.get("limits", {})
            cache_dir = Path(cfg["cookies_cache_dir"])
            working_accounts: dict[str, dict] = {}
            if args.target in ("docs", "videos", "all"):
                working_accounts = ensure_cookies_ok(cfg, args.ignore_bad_cookies, args.owner)

            for did in targets:
                p_dir, d_dir, v_dir = resolve_dialog_dirs(cfg, did)
                if args.target in ("photos", "all"):
                    download_photos(
                        db, did, p_dir,
                        workers=int(limits.get("photo_workers", 8)),
                        per_host=int(limits.get("per_host_concurrency", 2)),
                        retry_failed=args.retry,
                        limit=args.limit,
                    )
                if args.target in ("docs", "all"):
                    download_docs(
                        db, did, d_dir, working_accounts, cache_dir,
                        include_video_docs=args.include_video_docs,
                        all_files=args.all_files,
                        sleep_sec=float(limits.get("doc_sleep_sec", 0.7)),
                        retry_failed=args.retry,
                        retry_denied=args.retry_denied,
                        retry_skipped=args.retry_skipped,
                        owner_filter=args.owner,
                        limit=args.limit,
                    )
                if args.target in ("videos", "all"):
                    download_videos(
                        db, did, v_dir, working_accounts, cache_dir, limits,
                        owner_filter=args.owner,
                        allow_external=args.allow_external,
                        retry_failed=args.retry,
                        retry_denied=args.retry_denied,
                        limit=args.limit,
                    )
    finally:
        db.close()


if __name__ == "__main__":
    main()
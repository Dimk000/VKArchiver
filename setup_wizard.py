from __future__ import annotations

import html
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path

from cookies_util import verify_account_cookies
from parser import CRUMB_RE, TAG_STRIP_RE, natural_sort_key, read_html_auto

BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def ffmpeg_install_hint() -> str:
    if sys.platform == "win32":
        return "winget install Gyan.FFmpeg"
    if sys.platform == "darwin":
        return "brew install ffmpeg"
    return "sudo apt install ffmpeg"


def format_config_path(raw: str, base_dir: Path) -> str:
    """Пути внутри папки проекта сохраняет относительными, внешние — в POSIX-виде (или с ~/...)."""
    cleaned = raw.strip()
    if cleaned.startswith("~") or "$" in cleaned or "%" in cleaned:
        return cleaned.replace("\\", "/")
    p = Path(cleaned)
    if not p.is_absolute():
        return p.as_posix()
    try:
        return p.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def resolve_user_path(raw: str, base_dir: Path) -> Path:
    p = Path(os.path.expandvars(raw.strip())).expanduser()
    return (p if p.is_absolute() else base_dir / p).resolve()


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{prompt}{suffix}: ").strip().strip('"').strip("'")
    return val or default


def ask_int(prompt: str, default: str) -> int:
    while True:
        raw = ask(prompt, default)
        try:
            return int(raw)
        except ValueError:
            print("  Введите целое число.")


def ask_float(prompt: str, default: str) -> float:
    while True:
        raw = ask(prompt, default).replace(",", ".")
        try:
            return float(raw)
        except ValueError:
            print("  Введите число (например, 25 или 30.5).")


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    val = input(f"{prompt} ({hint}): ").strip().lower()
    if not val:
        return default
    return val in ("y", "yes", "д", "да")


def check_environment() -> bool:
    print("=== 1. Проверка окружения ===")
    ok = True
    print(f"  Python: {sys.version.split()[0]} ({sys.platform})")
    for mod in ("requests", "piexif", "yt_dlp"):
        found = importlib.util.find_spec(mod) is not None
        print(f"  Пакет {mod:10s}: {'OK' if found else 'НЕ УСТАНОВЛЕН'}")
        if not found:
            ok = False

    ffmpeg = shutil.which("ffmpeg")
    print(
        f"  ffmpeg в PATH   : {'OK (' + ffmpeg + ')' if ffmpeg else f'НЕ НАЙДЕН (установите: {ffmpeg_install_hint()})'}"
    )

    if not ok:
        print("\nУстановите недостающие Python-пакеты: pip install -r requirements.txt")
    return ok


def discover_dialogs(messages_root: Path) -> list[tuple[str, str, int]]:
    found: list[tuple[str, str, int]] = []
    for sub in messages_root.iterdir():
        if not sub.is_dir():
            continue
        htmls = sorted(
            (p for p in sub.iterdir() if p.is_file() and p.suffix.lower() == ".html"),
            key=natural_sort_key,
        )
        if not htmls:
            continue
        name = sub.name
        text = read_html_auto(htmls[0])
        crumbs = CRUMB_RE.findall(text)
        if crumbs:
            parsed_name = html.unescape(TAG_STRIP_RE.sub("", crumbs[-1])).strip()
            if parsed_name:
                name = parsed_name
        found.append((sub.name, name, len(htmls)))
    found.sort(key=lambda x: x[2], reverse=True)
    return found


def toml_str(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def toml_key(val: str) -> str:
    return val if BARE_TOML_KEY_RE.match(val) else toml_str(val)


def main() -> None:
    print("==========================================")
    print("  Мастер настройки VK Archive Downloader  ")
    print("==========================================\n")

    check_environment()
    base_dir = Path(__file__).resolve().parent
    cfg_path = base_dir / "config.toml"
    if cfg_path.exists():
        print(f"\nВнимание: {cfg_path} уже существует.")
        if not ask_yes_no("Перезаписать его (старый сохранится как config.toml.bak)?", default=False):
            print("Отменено.")
            return
        shutil.copy2(cfg_path, base_dir / "config.toml.bak")

    print("\n=== 2. Рабочие папки (можно относительные, ~/... или абсолютные) ===")
    db_path = format_config_path(ask("Путь к базе SQLite", "state.db"), base_dir)
    cache_dir = format_config_path(ask("Папка кэша cookies", ".cookies_cache"), base_dir)
    out_root = format_config_path(ask("Корневая папка для скачивания медиа", "output"), base_dir)

    print("\n=== 3. Лимиты диска и видео ===")
    min_free = ask_float("Стоп при остатке свободного места на диске (ГБ)", "30")
    max_total = ask_float("Лимит на один запуск скачивания видео (ГБ, 0 = без лимита)", "25")
    max_size = ask_int("Макс. размер одного видео (МБ)", "500")
    max_height = ask_int("Макс. разрешение видео по меньшей стороне (720 / 1080 / 0 = без лимита)", "1080")

    print("\n=== 4. Аккаунты и cookies ===")
    print("  (Нужны для документов и личных видео; выгружаются расширением Get cookies.txt LOCALLY)")
    accounts: dict[str, dict] = {}
    default_acc_name = "me"
    while True:
        acc_name = ask("Имя профиля (латиницей, например me или partner)", default_acc_name)
        vk_id = ask(f"Числовой VK ID для '{acc_name}' (без 'id')")
        cookies_raw = ask(f"Путь к cookies.txt для '{acc_name}'", f"cookies_{acc_name}.txt")
        cookies_resolved = resolve_user_path(cookies_raw, base_dir)
        accounts[acc_name] = {
            "vk_id": vk_id,
            "cookies": format_config_path(cookies_raw, base_dir),
        }

        if cookies_resolved.is_file() and ask_yes_no("Проверить эти cookies прямо сейчас?", default=True):
            ok, msg = verify_account_cookies(
                acc_name,
                {"vk_id": vk_id, "cookies": str(cookies_resolved)},
                resolve_user_path(cache_dir, base_dir),
            )
            print(f"  Результат проверки: {'OK' if ok else 'FAIL'} — {msg}")

        if not ask_yes_no("Добавить ещё один аккаунт (например, собеседника)?", default=len(accounts) == 1):
            break
        default_acc_name = "partner"

    print("\n=== 5. Выбор диалогов из архива VK ===")
    dialogs: dict[str, dict] = {}
    default_messages = "~/Downloads/Archive_VK/messages"
    messages_raw = ask("Путь к папке 'messages' внутри распакованного архива VK", default_messages)
    messages_dir = resolve_user_path(messages_raw, base_dir)

    selected_ids: list[str] = []
    if messages_dir.is_dir():
        print("Сканирую список чатов (сортировка по объёму переписки)...")
        discovered = discover_dialogs(messages_dir)
        if discovered:
            top = discovered[:20]
            for i, (did, name, cnt) in enumerate(top, start=1):
                print(f"  {i:2d}. ID={did:12s} | файлов HTML: {cnt:4d} | {name}")
            while not selected_ids:
                print("\nВведите номера из списка (через запятую) или ID папок вручную:")
                raw_sel = input("Выбор: ").strip()
                for token in re.split(r"[,\s]+", raw_sel):
                    if not token:
                        continue
                    if token.isdigit() and 1 <= int(token) <= len(top):
                        selected_ids.append(top[int(token) - 1][0])
                    else:
                        selected_ids.append(token)
        else:
            print(f"В папке {messages_dir} не найдено подпапок с *.html — введите ID диалога вручную.")
            selected_ids = [ask("ID диалога")]
    else:
        print(f"Папка {messages_dir} не найдена — введите ID диалога и путь вручную.")
        selected_ids = [ask("ID диалога")]

    known_vk_ids = [a["vk_id"] for a in accounts.values() if a["vk_id"]]
    for did in selected_ids:
        if not did:
            continue
        html_dir = messages_dir / did
        if not html_dir.is_dir():
            raw_html = ask(f"Укажите полный путь к HTML-папке для диалога {did}", str(html_dir))
            stored_html = format_config_path(raw_html, base_dir)
        elif messages_raw.strip().startswith("~"):
            stored_html = f"{messages_raw.strip().replace(chr(92), '/').rstrip('/')}/{did}"
        else:
            stored_html = format_config_path(str(html_dir), base_dir)

        default_own = ",".join(dict.fromkeys([*known_vk_ids, did]))
        own_raw = ask(f"Чьи видео считать личными в диалоге {did} (VK ID через запятую)", default_own)
        own_ids = [x.strip() for x in own_raw.split(",") if x.strip()]
        dialogs[did] = {"html_dir": stored_html, "own_ids": own_ids}

    lines = [
        "# Относительные пути считаются от папки, где лежит config.toml.",
        "# Поддерживаются также ~/..., переменные окружения и абсолютные пути.",
        f"db_path = {toml_str(db_path)}",
        f"cookies_cache_dir = {toml_str(cache_dir)}",
        f"default_output_root = {toml_str(out_root)}",
        "",
        "[limits]",
        "photo_workers = 8",
        "per_host_concurrency = 2",
        "doc_sleep_sec = 0.7",
        "video_sleep_sec = 1.0",
        f"video_min_free_gb = {min_free}",
        f"video_max_total_gb = {max_total}",
        f"video_max_size_mb = {max_size}",
        f"video_max_height = {max_height}",
        "",
    ]

    for name, acc in accounts.items():
        lines += [
            f"[accounts.{toml_key(name)}]",
            f"vk_id = {toml_str(acc['vk_id'])}",
            f"cookies = {toml_str(acc['cookies'])}",
            "",
        ]

    for did, dcfg in dialogs.items():
        own_list = ", ".join(toml_str(x) for x in dcfg["own_ids"])
        lines += [
            f"[dialogs.{toml_key(did)}]",
            f"html_dir = {toml_str(dcfg['html_dir'])}",
            f"own_ids = [{own_list}]",
            "",
        ]

    cfg_path.write_text("\n".join(lines), encoding="utf-8")
    py_cmd = "python" if sys.platform == "win32" else "python3"
    print(f"\nГотово! Конфигурация сохранена в {cfg_path}")
    print("\nСледующие шаги:")
    print(f"  1. {py_cmd} vk_archiver.py show-config")
    print(f"  2. {py_cmd} vk_archiver.py check-cookies")
    print(f"  3. {py_cmd} vk_archiver.py scan")
    print(f"  4. {py_cmd} vk_archiver.py download all --include-video-docs")


if __name__ == "__main__":
    main()
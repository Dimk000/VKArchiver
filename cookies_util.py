from __future__ import annotations

import http.cookiejar
import re
from pathlib import Path

import requests

DOMAIN_CLONES = {
    ".vk.ru": (".vk.com", ".vkvideo.ru"),
    "vk.ru": ("vk.com", "vkvideo.ru"),
    ".vk.com": (".vk.ru", ".vkvideo.ru"),
    "vk.com": ("vk.ru", "vkvideo.ru"),
}

SESSION_COOKIE_NAMES = {"remixsid", "remixnsid", "remixdsid", "remixstlid"}
CHECK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def build_normalized_cookies_file(src: Path, cache_dir: Path, account_name: str) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    dst = cache_dir / f"{account_name}_vk_all.txt"

    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return dst

    lines = src.read_text(encoding="utf-8", errors="ignore").splitlines()
    out: list[str] = ["# Netscape HTTP Cookie File"]
    seen: set[tuple[str, str, str]] = set()

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        is_httponly = line.startswith("#HttpOnly_")
        if line.startswith("#") and not is_httponly:
            continue

        body = line[len("#HttpOnly_") :] if is_httponly else line
        parts = body.split("\t")
        if len(parts) < 7:
            continue

        prefix = "#HttpOnly_" if is_httponly else ""
        dom, name, path = parts[0], parts[5], parts[2]
        targets = (dom, *DOMAIN_CLONES.get(dom, ()))

        for target_dom in targets:
            key = (target_dom, path, name)
            if key in seen:
                continue
            seen.add(key)
            out.append(prefix + "\t".join([target_dom, *parts[1:]]))

    dst.write_text("\n".join(out) + "\n", encoding="utf-8")
    return dst


def load_requests_cookiejar(src: Path, cache_dir: Path, account_name: str) -> http.cookiejar.CookieJar:
    norm_file = build_normalized_cookies_file(src, cache_dir, account_name)
    req_file = cache_dir / f"{account_name}_requests.txt"
    if not req_file.exists() or req_file.stat().st_mtime < norm_file.stat().st_mtime:
        clean_lines = [
            l[len("#HttpOnly_") :] if l.startswith("#HttpOnly_") else l
            for l in norm_file.read_text(encoding="utf-8").splitlines()
        ]
        req_file.write_text("\n".join(clean_lines) + "\n", encoding="utf-8")

    cj = http.cookiejar.MozillaCookieJar(str(req_file))
    cj.load(ignore_discard=True, ignore_expires=True)
    return cj


def verify_account_cookies(
    acc_name: str, acc_cfg: dict, cache_dir: Path
) -> tuple[bool, str]:
    raw_path = acc_cfg.get("cookies", "")
    if not raw_path:
        return False, "не указан путь к cookies в config.toml"

    src = Path(raw_path)
    if not src.is_file():
        return False, f"файл не найден: {src}"

    try:
        cj = load_requests_cookiejar(src, cache_dir, acc_name)
    except Exception as exc:
        return False, f"ошибка чтения cookies: {exc}"

    present_sess = sorted({c.name for c in cj} & SESSION_COOKIE_NAMES)
    if not present_sess:
        return False, "в файле нет сессионных кук (remixsid/remixnsid) — выгрузите cookies после входа в VK"

    try:
        resp = requests.get(
            "https://vk.com/feed",
            cookies=cj,
            headers={"User-Agent": CHECK_UA, "Accept-Language": "ru-RU,ru;q=0.9"},
            timeout=15,
            allow_redirects=True,
        )
    except Exception as exc:
        return False, f"сетевая ошибка при проверке: {exc}"

    final_url = resp.url.lower()
    if any(bad in final_url for bad in ("/login", "id.vk.", "auth")):
        return False, f"НЕ АВТОРИЗОВАН (редирект на {resp.url}) — обновите cookies под текущим VPN/IP"

    if "feed" not in final_url:
        return False, f"неожиданный редирект: {resp.url}"

    # Попытка сверить фактический uid со значением vk_id из config.toml
    expected_uid = str(acc_cfg.get("vk_id", "")).strip()
    m_uid = re.search(r'"uid"\s*:\s*(\d+)|vk\s*=\s*\{[^}]*id\s*:\s*(\d+)', resp.text)
    actual_uid = (m_uid.group(1) or m_uid.group(2)) if m_uid else ""
    if actual_uid and expected_uid and actual_uid != expected_uid:
        return False, f"перепутаны аккаунты: в config vk_id={expected_uid}, а cookies от id{actual_uid}"

    uid_info = f"id{actual_uid}" if actual_uid else f"vk_id={expected_uid or '?'}"
    return True, f"OK ({uid_info}, {resp.url})"


def verify_all_accounts(
    accounts: dict[str, dict], cache_dir: Path, only_owner: str | None = None
) -> tuple[bool, dict[str, tuple[bool, str]]]:
    results: dict[str, tuple[bool, str]] = {}
    all_ok = True

    if not accounts:
        print("Внимание: в config.toml не задано ни одного аккаунта [accounts.*].")
        return False, results

    print("=== Проверка cookies ===")
    for name, acc in accounts.items():
        if only_owner and str(acc.get("vk_id", "")) != str(only_owner):
            continue
        ok, msg = verify_account_cookies(name, acc, cache_dir)
        results[name] = (ok, msg)
        mark = "OK  " if ok else "FAIL"
        print(f"  [{mark}] {name} (vk_id={acc.get('vk_id', '-')}): {msg}")
        if not ok:
            all_ok = False

    return all_ok, results
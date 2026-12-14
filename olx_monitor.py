"""
OLX.ua монитор: циклически проверяет выдачу и шлёт в Telegram добавленные / изменённые / удалённые объявления.
Гостевой доступ, без токенов OLX.  Python 3.12.   pip install curl_cffi

Запуск:
    python olx_monitor.py          # бесконечный цикл (Ctrl+C - остановка)
    python olx_monitor.py --once   # одна проверка и выход (для Планировщика заданий)

Telegram: в файле .env рядом со скриптом:
    TG_TOKEN=123456:ABC...
    TG_CHAT_ID=123456789
Без них сообщения просто печатаются в консоль (удобно для теста).
"""
import csv
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from curl_cffi import requests

BASE = "https://www.olx.ua"
API = f"{BASE}/api/v1/offers"

# ---------- НАСТРОЙКИ ----------
SEARCH = {
    "query": "DDR5",
    "category_id": 458,
    "currency": "UAH",
    "sort_by": "created_at:desc",
    "filter_enum_subcategory[0]": "moduli-pamyati",
    "filter_float_price:from": 2500,
    "filter_float_price:to": 7500,
}
LIMIT = 40
MAX_PAGES = 30
PAGE_PAUSE = (1.5, 3.5)       # пауза между страницами, сек
CHECK_INTERVAL_MIN = 1       # период проверки, мин (+-20% случайно)
HIDE_AFTER = 1                # сколько циклов подряд объявление должно отсутствовать, чтобы прислать "Скрыто"
KEEP_HOURS = 48               # сколько часов помнить скрытое объявление (для "Восстановлено" / "Изменено")
TIME_FIELD = "refreshed"      # "created" (время создания) или "refreshed" (время поднятия)
LINK_TITLES = True            # название в сообщении - ссылка на объявление
SHOW_DESCRIPTION = True       # описание в сворачиваемой цитате (только для "Добавлено")
DESC_MAX = 300               # макс. длина описания, символов
SILENT_HIDDEN = False         # сообщения, где только "Скрыто", приходят без звука
ALERT_AFTER_FAILS = 3         # после скольких неудачных циклов подряд слать тревогу в Telegram
STATE_FILE = Path("olx_state.json")
CSV_FILE = Path("olx_results.csv")
TG_LIMIT = 3800               # лимит Telegram 4096, берём с запасом
# --------------------------------


def load_env(path: str = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------- OLX ----------------
def new_session() -> requests.Session:
    s = requests.Session(impersonate="chrome")
    s.headers.update({"accept-language": "uk"})
    s.get(f"{BASE}/uk/", timeout=30)          # гостевые cookie
    return s


def get_json(s: requests.Session, url: str, params: dict | None = None) -> tuple[dict, requests.Session]:
    for attempt in (1, 2):
        r = s.get(url, params=params, timeout=30)
        if r.status_code == 200:
            return r.json(), s
        if attempt == 1 and r.status_code in (401, 403, 429):
            log(f"HTTP {r.status_code}, пересоздаю сессию")
            time.sleep(random.uniform(5, 10))
            s = new_session()
            continue
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    raise RuntimeError("unreachable")


def slim(ad: dict) -> dict:
    price = next((p.get("value") or {} for p in ad.get("params") or [] if p.get("key") == "price"), {})
    when = ad.get("created_time") if TIME_FIELD == "created" else ad.get("last_refresh_time")
    return {
        "id": ad["id"],
        "when": when,
        "title": (ad.get("title") or "").strip(),
        "price": price.get("value"),
        "currency": price.get("currency") or "",
        "url": ad.get("url"),
        "description": shorten(clean_text(ad.get("description")), DESC_MAX) if SHOW_DESCRIPTION else "",
    }


def fetch_all() -> tuple[dict[str, dict], bool]:
    """Возвращает ({id: объявление}, выдача_дочитана_до_конца)."""
    s = new_session()
    cur: dict[str, dict] = {}
    url, params = API, {**SEARCH, "offset": 0, "limit": LIMIT}
    for page in range(1, MAX_PAGES + 1):
        data, s = get_json(s, url, params)
        ads = data.get("data") or []
        total = (data.get("metadata") or {}).get("total_elements") or 0
        if page == 1 and not ads and total:
            raise RuntimeError("первая страница пустая при total_elements > 0")
        new = 0
        for ad in ads:
            k = str(ad["id"])
            if k not in cur:
                cur[k] = slim(ad)
                new += 1
        nxt = ((data.get("links") or {}).get("next") or {}).get("href")
        if not ads or not nxt:
            return cur, True
        if new == 0:
            return cur, False
        url, params = nxt, None
        time.sleep(random.uniform(*PAGE_PAUSE))
    return cur, False


# ---------------- сравнение ----------------
def is_hidden(item: dict) -> bool:
    return bool(item.get("hidden_at"))


def expired(item: dict, now: datetime) -> bool:
    try:
        return (now - datetime.fromisoformat(item["hidden_at"])).total_seconds() > KEEP_HOURS * 3600
    except (KeyError, TypeError, ValueError):
        return True


def diff(state: dict, cur: dict):
    """added / changed / restored / hidden и новое состояние."""
    now = datetime.now()
    added, changed, restored, hidden, new_state = [], [], [], [], {}
    for k, ad in cur.items():
        old = state.get(k)
        if old is None:
            added.append(ad)
        elif (old["price"], old["currency"], old["title"]) != (ad["price"], ad["currency"], ad["title"]):
            changed.append((old, ad))
        elif is_hidden(old):
            restored.append(ad)
        new_state[k] = {**ad, "missing": 0, "hidden_at": None}
    for k, old in state.items():
        if k in cur:
            continue
        if is_hidden(old):
            if not expired(old, now):          # старше KEEP_HOURS - молча забываем
                new_state[k] = old
            continue
        miss = old.get("missing", 0) + 1
        if miss >= HIDE_AFTER:
            hidden.append(old)
            new_state[k] = {**old, "missing": miss, "hidden_at": now.isoformat(timespec="seconds")}
        else:
            new_state[k] = {**old, "missing": miss}
    return added, changed, restored, hidden, new_state


# ---------------- форматирование ----------------
def esc(t: str) -> str:
    return html.escape(t, quote=False)


def clean_text(t: str | None) -> str:
    t = re.sub(r"<br\s*/?>", " ", t or "")
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def shorten(t: str, n: int) -> str:
    if len(t) <= n:
        return t
    cut = t[:n].rsplit(" ", 1)[0] or t[:n]
    return cut.rstrip(" ,.;:-") + "…"


def fmt_when(iso: str | None) -> str:
    if not iso:
        return "?"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    now = datetime.now(timezone.utc).astimezone(dt.tzinfo)
    days = (now.date() - dt.date()).days
    if days == 0:
        return f"Сегодня {dt:%H:%M}"
    if days == 1:
        return f"Вчера {dt:%H:%M}"
    return f"{dt:%d.%m.%Y %H:%M}"


def fmt_price(ad: dict) -> str:
    return "без цены" if ad["price"] is None else f"{ad['price']} {ad['currency']}".strip()


def head(ad: dict) -> str:
    t = esc(ad["title"])
    if LINK_TITLES and ad.get("url"):
        href = html.escape(ad["url"], quote=False).replace('"', "&quot;")
        t = f'<a href="{href}">{t}</a>'
    return f"<b>{t}</b>"


def quote(ad: dict) -> str:
    d = ad.get("description") or ""
    return f"<blockquote expandable>{esc(d)}</blockquote>" if SHOW_DESCRIPTION and d else ""


def price_change(old: dict, ad: dict) -> str | None:
    if (old["price"], old["currency"]) == (ad["price"], ad["currency"]):
        return None
    if old["price"] is not None and ad["price"] is not None and old["currency"] == ad["currency"]:
        delta = ad["price"] - old["price"]
        pct = f" ({delta / old['price'] * 100:+.0f}%)" if old["price"] else ""
        return f"{'📉' if delta < 0 else '📈'} <s>{old['price']}</s> → {fmt_price(ad)}{pct}"
    return f"💱 <s>{fmt_price(old)}</s> → {fmt_price(ad)}"


def entry(ad: dict, price_html: str | None = None, was_title: str | None = None, desc: bool = False) -> str:
    """Блок объявления: название, [было], цена, время, [описание], id-хэштег (внизу)."""
    parts = [head(ad)]
    if was_title:
        parts.append(f"✏️ было: <s>{esc(was_title)}</s>")
    parts.append(price_html or f"💰 {fmt_price(ad)}")
    parts.append(f"🕒 {fmt_when(ad['when'])}")
    if desc and quote(ad):
        parts.append(quote(ad))
    parts.append(f"🆔 #id{ad['id']}")      # хэштег должен содержать буквы, чисто цифровой Telegram не распознаёт
    return "\n".join(parts)


def entry_added(ad: dict) -> str:
    return entry(ad, desc=True)


def entry_plain(ad: dict) -> str:
    return entry(ad)                      # для "Скрыто" / "Восстановлено": название - ссылка, OLX оставляет объявление доступным


def entry_changed(old: dict, ad: dict) -> str:
    return entry(ad, price_html=price_change(old, ad),
                 was_title=old["title"] if old["title"] != ad["title"] else None)


def build_messages(sections: list[tuple[str, list[str]]], footer: str = "") -> list[str]:
    """Режет по лимиту Telegram по границам объявлений, при переносе повторяет заголовок раздела."""
    chunks, cur = [], ""
    for title, entries in sections:
        first = True
        for i, e in enumerate(entries, 1):
            piece = f"{i}. {e}\n\n"
            h = f"<b>{title}</b>\n\n" if first else ""
            if cur and len(cur) + len(h) + len(piece) > TG_LIMIT:
                chunks.append(cur)
                cur = ""
                h = f"<b>{title}{'' if first else ' — продолжение'}</b>\n\n"
            cur += h + piece
            first = False
    if footer:
        if cur and len(cur) + len(footer) > TG_LIMIT:
            chunks.append(cur)
            cur = ""
        cur += footer
    chunks.append(cur)
    return [c.strip() for c in chunks if c.strip()]


# ---------------- Telegram ----------------
def tg_send(text: str, silent: bool = False) -> None:
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        print("----- (TG не настроен, вывод в консоль) -----\n" + text, flush=True)
        return
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=30, json={
        "chat_id": chat, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True, "disable_notification": silent})
    if r.status_code != 200:
        raise RuntimeError(f"Telegram {r.status_code}: {r.text[:200]}")


# ---------------- состояние и CSV ----------------
SEARCH_SIG = json.loads(json.dumps(SEARCH))


def load_state():
    if not STATE_FILE.exists():
        return None
    try:
        doc = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return doc if doc.get("search") == SEARCH_SIG else None   # поменяли SEARCH -> новая точка отсчёта


def save_state(items: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"search": SEARCH_SIG, "items": items}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def save_csv(cur: dict) -> None:
    with open(CSV_FILE, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["id", "created" if TIME_FIELD == "created" else "refreshed", "title", "price"])
        for ad in cur.values():
            w.writerow([ad["id"], ad["when"], ad["title"], ad["price"]])


# ---------------- цикл ----------------
_suspicious_streak = 0


def run_cycle() -> None:
    global _suspicious_streak
    cur, complete = fetch_all()
    if not complete:
        log("выдача получена не полностью, пропускаю сравнение")
        return
    save_csv(cur)

    doc = load_state()
    if doc is None:
        tg_send(f"🚀 Мониторинг запущен. Отслеживается объявлений: {len(cur)}")
        save_state({k: {**v, "missing": 0, "hidden_at": None} for k, v in cur.items()})
        log(f"точка отсчёта: {len(cur)} объявлений")
        return

    state = doc["items"]
    active = sum(1 for v in state.values() if not is_hidden(v))     # скрытые в сравнение не входят
    if active >= 10 and len(cur) < active * 0.5 and _suspicious_streak < 3:
        _suspicious_streak += 1
        log(f"подозрительно мало объявлений ({len(cur)} против {active}), пропускаю ({_suspicious_streak}/3)")
        return
    _suspicious_streak = 0

    added, changed, restored, hidden, new_state = diff(state, cur)
    groups = [
        ("🆕 Добавлено", [entry_added(a) for a in added]),
        ("🔄 Изменено", [entry_changed(o, n) for o, n in changed]),
        ("⤴️ Восстановлено", [entry_plain(r) for r in restored]),
        ("⤵️ Скрыто", [entry_plain(h) for h in hidden]),
    ]
    sections = [(f"{t} ({len(l)})", l) for t, l in groups if l]
    if sections:
        silent = SILENT_HIDDEN and bool(hidden) and not (added or changed or restored)
        for i, msg in enumerate(build_messages(sections, f"📊 Всего в выдаче: {len(cur)}")):
            if i:
                time.sleep(1)
            tg_send(msg, silent=silent)
    save_state(new_state)          # только после успешной отправки
    if added or changed or restored or hidden:
        log(f"всего {len(cur)}: +{len(added)} ~{len(changed)} ⤴{len(restored)} ⤵{len(hidden)}")


def main() -> None:
    load_env()
    if "--once" in sys.argv:
        run_cycle()
        return
    fails, alerted = 0, False
    log(f"запуск, период {CHECK_INTERVAL_MIN} мин. Остановка: Ctrl+C")
    try:
        while True:
            try:
                run_cycle()
                if alerted:
                    tg_send("✅ OLX-монитор снова работает.")
                fails, alerted = 0, False
            except Exception as e:
                fails += 1
                log(f"ошибка ({fails}): {e}")
                if fails >= ALERT_AFTER_FAILS and not alerted:
                    try:
                        tg_send(f"⚠️ OLX-монитор не может получить данные ({fails} раза подряд): {e}")
                        alerted = True
                    except Exception as e2:
                        log(f"не удалось отправить тревогу: {e2}")
            time.sleep(CHECK_INTERVAL_MIN * 60 * random.uniform(0.8, 1.2))
    except KeyboardInterrupt:
        log("остановлено")


if __name__ == "__main__":
    main()
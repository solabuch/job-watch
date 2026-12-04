"""Монітор вакансій і замовлень → дайджест у Telegram-бот.

Джерела:
- Telegram-канали – через особистий акаунт (сесія Telethon, у канали вступати не треба);
- RSS DOU і Djinni (офіційні стрічки, без парсингу сторінок).

Фільтр – регулярки з config.json (patterns). Нове шле в бот (TG_BOT_TOKEN / TG_CHAT_ID з .env),
бачене пам'ятає в state.json. Запуск – Планувальник завдань кожні 30 хв (див. README).

    python watch.py           # один прохід
    python watch.py --dry     # показати дайджест у консолі, нічого не слати й не зберігати
    python watch.py --login   # один раз: увійти в Telegram (телефон + код), створити сесію
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import logging
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

HERE: Path = Path(__file__).resolve().parent
CONFIG: Path = HERE / "config.json"
STATE: Path = HERE / "state.json"
ENV: Path = HERE / ".env"
LOG: Path = HERE / "watch.log"

UA: str = "Mozilla/5.0 (job_watch)"
SEEN_DAYS: int = 45          # скільки пам'ятати бачене
MSG_LIMIT: int = 3800        # ліміт Telegram 4096, із запасом
CATS: dict[str, str] = {
    "python": "🐍 Python / автоматизація",
    "orders": "🛠 Замовлення",
    "light": "🍃 Легке",
}

log = logging.getLogger("job_watch")


@dataclass
class Item:
    """Одна вакансія чи замовлення для дайджесту."""

    key: str
    cat: str
    title: str
    link: str
    source: str
    note: str = ""
    date: datetime | None = None


# ---------- службове ----------

def setup_logging() -> None:
    """Лог у файл (pythonw без консолі) і в консоль, якщо вона є."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(fh)
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        root.addHandler(sh)
    logging.getLogger("telethon").setLevel(logging.ERROR)


def load_env() -> dict[str, str]:
    """Простий .env: KEY=VALUE по рядку."""
    env: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def load_state() -> dict[str, Any]:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"tg": {}, "feeds": [], "seen": {}}


def save_state(state: dict[str, Any]) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=SEEN_DAYS)).timestamp()
    state["seen"] = {k: t for k, t in state["seen"].items() if t >= cutoff}
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE)


def compile_patterns(cfg: dict[str, Any]) -> dict[str, re.Pattern[str]]:
    return {k: re.compile(v, re.I) for k, v in cfg["patterns"].items()}


def clip(s: str, n: int = 120) -> str:
    s = re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def text_key(text: str) -> str:
    """Ключ для дедупу репостів: той самий текст у різних каналах = один запис."""
    norm = re.sub(r"[\W_]+", "", text.lower())[:300]
    return "tg:" + hashlib.sha1(norm.encode()).hexdigest()[:16]


# ---------- Telegram ----------

MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
MD_MARK = re.compile(r"\*\*|__|~~|`")
HEADER_ONLY = re.compile(
    r"(?i)^[\W\d]*(актуальні вакансії|вакансія|вакансия|vacancy|#\w+)[\W]*$"
)


def tg_title(text: str) -> str:
    """Заголовок поста: рядок Title:, інакше перший змістовний рядок."""
    t = MD_MARK.sub("", MD_LINK.sub(r"\1", text))
    title = re.search(r"(?im)^\W*title\W*:\s*(.+)$", t)
    if title:
        company = re.search(r"(?im)^\W*company name\W*:\s*(.+)$", t)
        return clip(title.group(1) + (f" – {company.group(1)}" if company else ""))
    for line in t.splitlines():
        s = re.sub(r"^(\s*#\S+)+", "", line).strip(" \t•-–—:|")
        if len(s) < 4 or HEADER_ONLY.match(s) or re.match(r"(?i)published time", s):
            continue
        return clip(s)
    return clip(t)


def classify_tg(text: str, noisy: bool, p: dict[str, re.Pattern[str]]) -> str | None:
    """Категорія поста або None, якщо не наш."""
    title = tg_title(text)
    if p["scam"].search(text) or p["self_promo"].search(text):
        return None
    if p["level_stop"].search(title) or p["offtopic"].search(title):
        return None
    if noisy and (len(text) < 200 or not p["vacancy"].search(text)):
        return None  # у чатах – лише схоже на вакансію/замовлення, без балачок
    if p["python"].search(text):
        return "orders" if p["order"].search(text) else "python"
    if p["light"].search(title):  # «підтримка» й под. трапляються будь-де – лише в заголовку
        return "light"
    return None


def make_client(env: dict[str, str]) -> Any:
    """Telethon-клієнт з .env: TG_API_ID + TG_API_HASH (або TG_CONFIG – JSON з api_id/api_hash)
    і TG_SESSION – шлях до сесії без «.session» (за замовчуванням job_watch.session поруч)."""
    from telethon import TelegramClient  # лише для Telegram-частини; RSS працює й без Telethon

    api_id, api_hash = env.get("TG_API_ID"), env.get("TG_API_HASH")
    if not (api_id and api_hash) and env.get("TG_CONFIG"):
        conf = json.loads(Path(env["TG_CONFIG"]).read_text(encoding="utf-8"))
        api_id, api_hash = conf.get("api_id"), conf.get("api_hash")
    if not (api_id and api_hash):
        raise SystemExit("Нема TG_API_ID / TG_API_HASH у .env (взяти на my.telegram.org)")
    session = env.get("TG_SESSION") or str(HERE / "job_watch")
    return TelegramClient(session, int(api_id), str(api_hash))


async def fetch_tg(
    env: dict[str, str], cfg: dict[str, Any], state: dict[str, Any],
    p: dict[str, re.Pattern[str]], cutoff: datetime,
) -> list[Item]:
    """Нові пости з каналів (з останнього id; новий канал – за first_run_hours)."""
    client = make_client(env)
    await client.connect()
    items: list[Item] = []
    try:
        if not await client.is_user_authorized():
            log.error("Telegram-сесія не авторизована – запусти один раз: python watch.py --login")
            return items
        for ch in cfg["telegram"]:
            key = str(ch["chat"])
            last: int | None = state["tg"].get(key)
            try:
                ent = await client.get_entity(ch["chat"])
                msgs = [
                    m async for m in client.iter_messages(
                        ent, limit=300 if last else 100, min_id=last or 0
                    )
                ]
            except Exception:
                log.exception("Telegram %s: не вдалося прочитати", key)
                continue
            if msgs:
                state["tg"][key] = max(m.id for m in msgs)
            uname = getattr(ent, "username", None)
            source = ch.get("name") or (f"@{uname}" if uname else getattr(ent, "title", key))
            for m in msgs:
                text = (m.text or "").strip()
                if not text or (last is None and m.date < cutoff):
                    continue
                cat = classify_tg(text, bool(ch.get("noisy")), p)
                if not cat:
                    continue
                link = f"https://t.me/{uname}/{m.id}" if uname else f"https://t.me/c/{ent.id}/{m.id}"
                items.append(Item(text_key(text), cat, tg_title(text), link, source, date=m.date))
            log.info("Telegram %s: нових постів %d", source, len(msgs))
            await asyncio.sleep(1)
    finally:
        await client.disconnect()
    return items


# ---------- RSS ----------

def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def rss_items(url: str) -> list[dict[str, Any]]:
    root = ET.fromstring(http_get(url))
    out: list[dict[str, Any]] = []
    for it in root.iter("item"):
        pub = it.findtext("pubDate")
        out.append(
            {
                "title": html.unescape(it.findtext("title") or "").replace("\xa0", " ").strip(),
                "link": (it.findtext("link") or "").strip(),
                "date": parsedate_to_datetime(pub) if pub else None,
            }
        )
    return out


def link_key(link: str) -> str:
    """DOU додає ?utm_source – ключ без query."""
    return "rss:" + link.split("?", 1)[0].rstrip("/")


DJINNI_FORMATS = ("remote", "partly_remote", "office")


def work_format(source: str, key: str, title: str, fmt: dict[str, set[str]] | None) -> str:
    """Формат роботи: «віддалено» / «гібрид» / «офіс»; "" – невідомо або вже видно із заголовка."""
    if fmt is not None:  # Djinni: формат – з окремих стрічок employment=...
        if key in fmt["remote"]:
            return "віддалено"
        if key in fmt["partly_remote"]:
            return "гібрид"
        return "офіс" if key in fmt["office"] else "офіс/гібрид"
    if source == "DOU":  # у DOU формат у заголовку: «…, Київ, віддалено»
        return "" if "віддалено" in title.lower() else "офіс"
    return ""


def fetch_rss(
    cfg: dict[str, Any], state: dict[str, Any], p: dict[str, re.Pattern[str]], cutoff: datetime
) -> list[Item]:
    items: list[Item] = []
    fmt_cache: dict[str, set[str]] = {}
    office = cfg.get("office", {})
    # які позначки формату відкидати: суто офіс, за бажанням – і гібрид
    drop_notes = {"офіс"} if office.get("drop") else set()
    if office.get("drop_hybrid"):
        drop_notes.add("гібрид")
    # місто, де офіс підходить (шукається в заголовку – у DOU там локація)
    keep_office = re.compile(office["keep"], re.I) if office.get("keep") else None
    for feed in cfg["rss"]:
        url: str = feed["url"]
        fresh_feed = url not in state["feeds"]
        try:
            rows = rss_items(url)
            fmt: dict[str, set[str]] | None = None
            if feed["name"] == "Djinni":
                # у RSS Djinni немає формату роботи – беремо ту саму стрічку з employment=...
                fmt = {}
                for emp in DJINNI_FORMATS:
                    u = f"{url}&employment={emp}"
                    if u not in fmt_cache:
                        fmt_cache[u] = {link_key(r["link"]) for r in rss_items(u)}
                    fmt[emp] = fmt_cache[u]
        except (urllib.error.URLError, TimeoutError) as e:  # 502 і т.п. – добере наступний прохід
            log.warning("RSS %s: %s", url, e)
            continue
        except Exception:
            log.exception("RSS %s: помилка", url)
            continue
        if fresh_feed:
            state["feeds"].append(url)
        n = n_office = 0
        for r in rows:
            key = link_key(r["link"])
            if key in state["seen"]:
                continue
            if fresh_feed and r["date"] and r["date"] < cutoff:
                state["seen"][key] = datetime.now(timezone.utc).timestamp()
                continue
            title = r["title"]
            off = feed["cat"] == "light" and p["offtopic"].search(title)
            if off or p["level_stop"].search(title) or p["lang_stop"].search(title):
                state["seen"][key] = datetime.now(timezone.utc).timestamp()
                continue
            note = work_format(feed["name"], key, title, fmt)
            if note in drop_notes and not (keep_office and keep_office.search(title)):
                state["seen"][key] = datetime.now(timezone.utc).timestamp()
                n_office += 1
                continue
            items.append(Item(key, feed["cat"], clip(title, 140), r["link"], feed["name"], note, r["date"]))
            n += 1
        log.info("RSS %s: нових %d, офіс/гібрид відкинуто %d", url.split("?", 1)[1][:60], n, n_office)
    return items


# ---------- дайджест ----------

def render(items: list[Item]) -> list[str]:
    """HTML-повідомлення, порізані під ліміт Telegram."""
    lines: list[str] = []
    for cat, label in CATS.items():
        sel = sorted(
            (i for i in items if i.cat == cat),
            key=lambda i: i.date or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        if not sel:
            continue
        if lines:
            lines.append("")
        lines.append(f"<b>{label}</b> ({len(sel)})")
        for i in sel:
            note = f" · {html.escape(i.note)}" if i.note else ""
            lines.append(
                f'• <a href="{html.escape(i.link, quote=True)}">{html.escape(i.title)}</a>'
                f" – {html.escape(i.source)}{note}"
            )
    chunks: list[str] = []
    buf = ""
    for line in lines:
        if len(buf) + len(line) + 1 > MSG_LIMIT:
            chunks.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        chunks.append(buf)
    return chunks


def push_inbox(env: dict[str, str], items: list[Item]) -> str | None:
    """Кладе нове у «Вхідні» трекера (Mini App). Повертає адресу трекера або None, якщо не вийшло."""
    url, key = env.get("TRACKER_URL", "").rstrip("/"), env.get("TRACKER_API_KEY")
    if not url or not key or not items:
        return None
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "in-" + hashlib.sha1(it.key.encode()).hexdigest()[:12]: {
            "kind": "freelance" if it.cat == "orders" else "job",
            "status": "inbox",
            "cat": it.cat,
            "title": it.title,
            "url": it.link,
            "source": it.source,
            "notes": it.note,
            "created": now,
        }
        for it in items
    }
    req = urllib.request.Request(
        url + "/api/bulk",
        data=json.dumps({"items": payload, "mode": "missing"}, ensure_ascii=False).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read())
        log.info("Трекер: у «Вхідні» додано %s, вже були %s", res.get("added"), res.get("skipped"))
        return url
    except Exception:
        log.exception("Трекер: не вдалося покласти у «Вхідні» – дайджест піде без кнопки")
        return None


def send(token: str, chat_id: str, text: str, silent: bool, markup: dict[str, Any] | None = None) -> None:
    fields = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
        "disable_notification": "true" if silent else "false",
    }
    if markup:
        fields["reply_markup"] = json.dumps(markup, ensure_ascii=False)
    data = urllib.parse.urlencode(fields).encode()
    try:
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30
        ).read()
    except urllib.error.HTTPError as e:  # без URL у лозі – там токен
        raise RuntimeError(f"Bot API {e.code}: {e.read()[:300]!r}") from None


def is_quiet(cfg: dict[str, Any]) -> bool:
    start, end = cfg.get("quiet_hours", [23, 8])
    h = datetime.now().hour
    return h >= start or h < end


# ---------- main ----------

def main() -> None:
    ap = argparse.ArgumentParser(description="Монітор вакансій і замовлень")
    ap.add_argument("--dry", action="store_true", help="лише показати, не слати й не зберігати")
    ap.add_argument("--no-tg", action="store_true", help="без Telegram-каналів (лише RSS)")
    ap.add_argument("--login", action="store_true", help="увійти в Telegram і зберегти сесію")
    args = ap.parse_args()

    if args.login:
        client = make_client(load_env())
        client.start()  # інтерактивно: телефон, код, пароль 2FA
        client.disconnect()
        return

    setup_logging()
    env = load_env()
    cfg: dict[str, Any] = json.loads(CONFIG.read_text(encoding="utf-8"))
    state = load_state()
    p = compile_patterns(cfg)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cfg.get("first_run_hours", 24))

    items: list[Item] = []
    if not args.no_tg:
        try:
            items += asyncio.run(fetch_tg(env, cfg, state, p, cutoff))
        except Exception:
            log.exception("Telegram: прохід зірвався")
    items += fetch_rss(cfg, state, p, cutoff)

    # дедуп: бачене раніше і повтори в межах проходу
    now = datetime.now(timezone.utc).timestamp()
    fresh: list[Item] = []
    for it in items:
        if it.key in state["seen"]:
            continue
        state["seen"][it.key] = now
        fresh.append(it)

    chunks = render(fresh)
    log.info("Нових у дайджест: %d (повідомлень %d)", len(fresh), len(chunks))
    if args.dry:
        if sys.stdout is not None:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
            print("\n---\n".join(chunks) or "нічого нового")
        return

    if chunks:
        token, chat = env.get("TG_BOT_TOKEN"), env.get("TG_CHAT_ID")
        if not token or not chat:
            log.error("Нема TG_BOT_TOKEN / TG_CHAT_ID у .env – не шлю і не зберігаю стан")
            return
        silent = is_quiet(cfg)
        tracker_url = push_inbox(env, fresh)
        markup = (
            {"inline_keyboard": [[{"text": f"📥 Розібрати у трекері ({len(fresh)})",
                                   "web_app": {"url": tracker_url + "/?tab=inbox"}}]]}
            if tracker_url else None
        )
        try:
            for n, c in enumerate(chunks):
                send(token, chat, c, silent, markup if n == len(chunks) - 1 else None)
        except Exception:
            log.exception("Не вдалося надіслати – стан не зберігаю, спробує наступного разу")
            return
    save_state(state)


if __name__ == "__main__":
    main()

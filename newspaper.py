import html
import json
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from google import genai
from google.genai import types

WEB_DIR = Path("/home/user/akeno-assistant/web")
STATE_FILE = WEB_DIR / "state.json"
KGD_TZ = timezone(timedelta(hours=2))

RU_TICKERS = [
    ("SBER", "Сбербанк"),
    ("GAZP", "Газпром"),
    ("LKOH", "ЛУКОЙЛ"),
    ("YDEX", "Яндекс"),
    ("T", "Т-Технологии"),
    ("AFLT", "Аэрофлот"),
    ("OZON", "Ozon"),
    ("GMKN", "Норникель"),
]

FOREIGN_TICKERS = [
    ("AAPL", "Apple"),
    ("MSFT", "Microsoft"),
    ("NVDA", "NVIDIA"),
    ("GOOGL", "Alphabet"),
    ("AMZN", "Amazon"),
    ("TSLA", "Tesla"),
    ("BA", "Boeing"),
    ("AIR.PA", "Airbus"),
]

IATA_CITIES = {
    "MOW": "Москва", "LED": "Санкт-Петербург", "AER": "Сочи", "KZN": "Казань",
    "SVX": "Екатеринбург", "KRR": "Краснодар", "UFA": "Уфа", "MRV": "Минеральные Воды",
    "GOJ": "Нижний Новгород", "ROV": "Ростов-на-Дону", "KUF": "Самара", "OVB": "Новосибирск",
    "CEK": "Челябинск", "PEE": "Пермь", "VOG": "Волгоград", "MMK": "Мурманск",
    "ARH": "Архангельск", "PES": "Петрозаводск", "MSQ": "Минск", "IST": "Стамбул",
    "AYT": "Анталья", "DXB": "Дубай", "EVN": "Ереван", "TBS": "Тбилиси",
}


def _fetch(url: str, timeout: int = 10, ua: str | None = None) -> str:
    headers = {
        "User-Agent": ua or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    }
    if not ua:
        headers["Accept-Language"] = "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def _clean_html(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(text or "")).split())


def _extract_img(item: ET.Element, raw_desc: str) -> str | None:
    enc = item.find("enclosure")
    if enc is not None and (
        enc.attrib.get("type", "").startswith("image")
        or any(enc.attrib.get("url", "").lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))
    ):
        return enc.attrib.get("url")
    for elem in item.iter():
        tag = elem.tag.lower()
        if tag.endswith("content") or tag.endswith("thumbnail"):
            u = elem.attrib.get("url", "")
            if u.startswith("http"):
                return u
    m = re.search(r"<img[^>]+src=[\"'](https?://[^\"']+)[\"']", raw_desc or "", flags=re.I)
    if m:
        return html.unescape(m.group(1))
    return None


def _rss_items(url: str, source_name: str, limit: int = 6) -> tuple[list[dict], str | None]:
    try:
        raw = _fetch(url)
        root = ET.fromstring(raw)
        items = []
        first_img = None
        for item in root.findall(".//item")[:limit]:
            raw_desc = item.findtext("description") or ""
            item_img = _extract_img(item, raw_desc)
            if not first_img and item_img:
                first_img = item_img
            t = _clean_html(item.findtext("title") or "")
            d = _clean_html(raw_desc)
            link = (item.findtext("link") or "").strip()
            if t:
                items.append({
                    "title": t,
                    "desc": d[:420] if d and d.lower() != t.lower() else "",
                    "link": link,
                    "source": source_name,
                    "img": item_img,
                })
        return items, first_img
    except Exception:
        return [], None


def _tg_channel_posts(url: str, source_name: str, limit: int = 6) -> list[dict]:
    try:
        raw = _fetch(url, timeout=8)
        blocks = re.findall(
            r'<div class="tgme_widget_message_wrap[^>]*>.*?data-post="([^"]+)".*?<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
            raw,
            flags=re.S,
        )
        out = []
        for post_id, m in blocks[-limit:]:
            txt = _clean_html(m)
            if txt:
                out.append({
                    "title": txt[:140] + ("..." if len(txt) > 140 else ""),
                    "desc": txt[:420],
                    "link": f"https://t.me/{post_id}",
                    "source": source_name,
                })
        return out
    except Exception:
        return []


def _newkaliningrad_afisha(limit: int = 10) -> list[dict]:
    try:
        raw = _fetch("https://www.newkaliningrad.ru/afisha/")
        matches = re.findall(r'(<a[^>]+href="(/afisha/[^"]+)"[^>]*>(.*?)</a>.{0,400})', raw, flags=re.S)
        seen = set()
        items = []
        for block, href, inner in matches:
            title = _clean_html(inner)
            if len(title) < 6 or len(title) > 95 or title in seen:
                continue
            if title.lower() in {"подробнее", "купить билет", "все события", "афиша", "кино", "концерты", "театр"}:
                continue
            seen.add(title)
            full_link = href if href.startswith("http") else f"https://www.newkaliningrad.ru{href}"
            items.append({
                "title": title,
                "desc": _clean_html(block)[:280],
                "link": full_link,
                "source": "Новый Калининград",
            })
            if len(items) >= limit:
                break
        return items
    except Exception:
        return []


def _yandex_afisha(limit: int = 12) -> list[dict]:
    skip_slug = re.compile(
        r"^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?:-\d+)?$|"
        r"^(?:today|tomorrow|weekend|pushkin-card|discount-event|places|selections|all)$"
    )
    cat_labels = {
        "concert": "Концерт",
        "theatre": "Театр",
        "standup": "Стендап",
        "excursions": "Экскурсия",
    }
    items = []
    seen = set()
    for cat, cat_ru in cat_labels.items():
        try:
            raw = _fetch(f"https://afisha.yandex.ru/kaliningrad/{cat}", timeout=10)
            matches = re.findall(
                rf'<a[^>]+href="(/kaliningrad/{cat}/([^"?#]+))[^"]*"[^>]*>(.*?)</a>',
                raw,
                flags=re.S,
            )
            cat_count = 0
            for href, slug, inner in matches:
                if skip_slug.match(slug) or "/" in slug:
                    continue
                img_m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', inner, flags=re.I)
                alt_m = re.search(r'alt="([^"]{4,120})"', inner)
                h_m = re.search(r'<h[23][^>]*>(.*?)</h[23]>', inner, flags=re.S)
                raw_title = html.unescape(alt_m.group(1)).strip() if alt_m else (_clean_html(h_m.group(1)) if h_m else _clean_html(inner))
                raw_title = re.sub(r"\s+", " ", raw_title).strip()
                if re.match(r"^(?:от\s*)?\d[\d\s]*₽$", raw_title):
                    raw_title = slug.replace("-", " ").title()
                title = raw_title
                if len(title) < 4 or len(title) > 100 or title in seen:
                    continue
                if title.lower() in {"купить билет", "подробнее", "смотреть все", "все события"}:
                    continue
                seen.add(title)
                items.append({
                    "title": f"[{cat_ru}] {title}",
                    "desc": _clean_html(inner)[:240],
                    "link": f"https://afisha.yandex.ru{href}",
                    "source": "Яндекс Афиша",
                    "img": html.unescape(img_m.group(1)) if img_m else None,
                })
                cat_count += 1
                if cat_count >= 3 or len(items) >= limit:
                    break
        except Exception:
            continue
        if len(items) >= limit:
            break
    return items


def _github_trending(limit: int = 8) -> list[dict]:
    try:
        raw = _fetch("https://github.com/trending?since=daily", timeout=8)
        articles = re.findall(r'<article class="Box-row">(.*?)</article>', raw, flags=re.S)
        items = []
        for a in articles[:limit]:
            repo = re.search(r'<h2[^>]*>.*?<a[^>]+href="/([^"]+)"', a, flags=re.S)
            desc = re.search(r'<p class="col-9[^>]*>(.*?)</p>', a, flags=re.S)
            lang = re.search(r'itemprop="programmingLanguage">(.*?)</span>', a, flags=re.S)
            stars = re.search(r'(\d[\d,]*)\s*stars today', a, flags=re.S)
            if repo:
                name = repo.group(1).strip()
                d = _clean_html(desc.group(1)) if desc else ""
                l = _clean_html(lang.group(1)) if lang else ""
                s = f"+{stars.group(1)} ★" if stars else ""
                meta = ", ".join(x for x in (l, s) if x)
                items.append({
                    "title": f"{name}" + (f" ({meta})" if meta else ""),
                    "desc": d[:240],
                    "link": f"https://github.com/{name}",
                    "source": "GitHub Trending",
                })
        return items
    except Exception:
        return []


def _hacker_news_top(limit: int = 6) -> list[dict]:
    try:
        ids = json.loads(_fetch("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=6))[:limit]
        out = []
        for i in ids:
            it = json.loads(_fetch(f"https://hacker-news.firebaseio.com/v0/item/{i}.json", timeout=5))
            if it and it.get("title"):
                out.append({
                    "title": it["title"],
                    "desc": f"Score: {it.get('score', 0)}, comments: {it.get('descendants', 0)}",
                    "link": it.get("url") or f"https://news.ycombinator.com/item?id={i}",
                    "source": "Hacker News",
                })
        return out
    except Exception:
        return []


def fetch_stocks_data() -> dict:
    ru_list = []
    try:
        raw = _fetch("https://smart-lab.ru/q/shares/", timeout=10)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", raw, flags=re.S)
        by_ticker = {}
        for r in rows:
            cols = [_clean_html(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, flags=re.S)]
            if len(cols) >= 9:
                ticker = cols[2].strip() if len(cols) > 2 else ""
                # Smart-Lab table: [#, name, ticker, ..., price, pct_change, ...]
                # Let's check both cols[1] and cols[2] as ticker fallback
                cand = cols[2] if re.fullmatch(r"[A-Z0-9]{1,6}", cols[2]) else (cols[1] if re.fullmatch(r"[A-Z0-9]{1,6}", cols[1]) else "")
                if cand:
                    price = cols[6] if len(cols) > 6 else ""
                    pct = cols[7] if len(cols) > 7 else ""
                    by_ticker[cand] = (price, pct)
        for sym, label in RU_TICKERS:
            price, pct = by_ticker.get(sym, ("—", ""))
            ru_list.append({"symbol": sym, "name": label, "price": f"{price} ₽" if price != "—" else "—", "change": pct})
    except Exception:
        for sym, label in RU_TICKERS:
            ru_list.append({"symbol": sym, "name": label, "price": "—", "change": ""})

    foreign_list = []
    for sym, label in FOREIGN_TICKERS:
        try:
            data = json.loads(
                _fetch(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=2d",
                    timeout=6,
                    ua="Mozilla/5.0",
                )
            )
            meta = data["chart"]["result"][0]["meta"]
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            cur = meta.get("currency", "USD")
            cur_sym = "$" if cur == "USD" else ("€" if cur == "EUR" else cur)
            pct_str = ""
            if price is not None and prev:
                pct = ((float(price) - float(prev)) / float(prev)) * 100.0
                pct_str = f"{pct:+.2f}%"
            price_str = f"{float(price):.2f} {cur_sym}" if price is not None else "—"
            foreign_list.append({"symbol": sym, "name": label, "price": price_str, "change": pct_str})
        except Exception:
            foreign_list.append({"symbol": sym, "name": label, "price": "—", "change": ""})

    return {
        "updated_at": datetime.now(KGD_TZ).strftime("%d.%m.%Y %H:%M"),
        "ru": ru_list,
        "foreign": foreign_list,
    }


def fetch_flights_data() -> list[dict]:
    tok = os.getenv("TRAVELPAYOUTS_TOKEN", "").strip()
    if not tok:
        return []
    url = (
        "https://api.travelpayouts.com/v2/prices/latest"
        f"?origin=KGD&currency=rub&period_type=month&limit=12&show_to_affiliates=false&token={tok}"
    )
    try:
        data = json.loads(_fetch(url, timeout=8))
        out = []
        seen = set()
        for it in data.get("data", []):
            dest = (it.get("destination") or "").upper()
            if not dest or dest in seen:
                continue
            seen.add(dest)
            city = IATA_CITIES.get(dest, dest)
            price = it.get("value")
            dep = (it.get("depart_date") or "")[:10]
            gate = it.get("gate") or "Aviasales"
            transfers = int(it.get("number_of_changes") or 0)
            ddmm = f"{dep[8:10]}{dep[5:7]}" if len(dep) == 10 else ""
            search_url = f"https://www.aviasales.ru/search/KGD{ddmm}{dest}1" if ddmm else "https://www.aviasales.ru/"
            out.append({
                "dest": dest,
                "city": city,
                "price": f"{int(price):,} ₽".replace(",", " ") if price is not None else "—",
                "depart_date": dep,
                "transfers": "Прямой" if transfers == 0 else f"Пересадок: {transfers}",
                "gate": gate,
                "url": search_url,
            })
            if len(out) >= 6:
                break
        return out
    except Exception:
        return []


def _collect_all_sources() -> dict:
    kld_raw, kld_img = _rss_items("https://www.newkaliningrad.ru/news/rss/", "Новый Калининград", 12)
    kld = [
        it for it in kld_raw
        if "/sport/" not in (it.get("link") or "").lower()
        and not re.search(r"\b(матч|чемпионат|золото|медал[ьи]|локомотив|балтик[аеу]|турнир|кубок)\b", it["title"], flags=re.I)
    ][:7]
    afisha_nk = _newkaliningrad_afisha(8)
    afisha_ya = _yandex_afisha(10)
    habr, it_img = _rss_items("https://habr.com/ru/rss/news/?fl=ru", "Habr", 7)
    opennet, on_img = _rss_items("https://www.opennet.ru/opennews/opennews_all_utf.rss", "OpenNET", 7)
    hw1, hw_img1 = _rss_items("https://www.ixbt.com/export/news.rss", "iXBT", 6)
    hw2, hw_img2 = _rss_items("https://www.ferra.ru/exports/rss.xml", "Ferra", 5)
    google_ai, g_img1 = _rss_items("https://blog.google/technology/ai/rss/", "Google AI Blog", 6)
    google_main, g_img2 = _rss_items("https://blog.google/rss/", "Google Blog", 6)
    hn = _hacker_news_top(6)
    gh = _github_trending(8)
    nyt, nyt_img = _rss_items("https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "NYT", 5)
    bbc, bbc_img = _rss_items(os.getenv("BBC_RSS_PROXY_URL", "http://127.0.0.1:8446/news/world/rss.xml"), "BBC", 5)
    kontext = _tg_channel_posts(os.getenv("TG_CHANNEL_PROXY_URL", "http://127.0.0.1:8447/s/kontext_channel"), "Контекст", 5)
    av1, av_img1 = _rss_items("https://aviation21.ru/feed/", "Aviation21", 5)
    av2, av_img2 = _rss_items("https://www.frequentflyers.ru/feed/", "FrequentFlyers", 5)
    gm1, gm_img1 = _rss_items("https://stopgame.ru/rss/rss_news.xml", "StopGame", 5)
    gm2, gm_img2 = _rss_items("https://ixbt.games/export/rss.xml", "iXBT.games", 5)

    return {
        "kld": (kld, kld_img),
        "afisha": (afisha_ya + afisha_nk, None),
        "google": (google_ai + google_main, g_img1 or g_img2),
        "it": (habr + opennet + hn, it_img or on_img),
        "hardware": (hw1 + hw2, hw_img1 or hw_img2),
        "github": (gh, None),
        "world": (nyt + bbc + kontext, nyt_img or bbc_img),
        "aviation": (av1 + av2, av_img1 or av_img2),
        "games": (gm1 + gm2, gm_img1 or gm_img2),
    }


def _fmt_raw_items(items: list[dict], max_items: int = 10) -> str:
    lines = []
    for it in items[:max_items]:
        desc = f" — {it['desc']}" if it.get("desc") else ""
        lines.append(f"- [{it.get('source', '')}] {it['title']}{desc} | URL: {it.get('link', '')}")
    return "\n".join(lines)


def build_newspaper_blocks(client: genai.Client, model: str = "gemini-3.5-flash-lite") -> list[dict]:
    src = _collect_all_sources()
    kld, kld_img = src["kld"]
    afisha, _ = src["afisha"]
    it, it_img = src["it"]
    hw, _ = src["hardware"]
    gh, _ = src["github"]
    world, world_img = src["world"]
    av, av_img = src["aviation"]
    gm, gm_img = src["games"]

    prompt = (
        "Ты — Акено Химэдзима (игривая, ласковая, на «ты», можно «милый»). "
        "Сделай утреннюю подборку новостей в Telegram из 6 отдельных блоков. "
        "Верни СТРОГО валидный JSON-объект с ключами b1, b2, b3, b4, b5, b6 (строки). "
        "ВАЖНО: каждый блок НЕ ДЛИННЕЕ 800 символов (влезает в caption к фото), без markdown-звёздочек, можно 1-2 эмодзи.\n"
        "- b1: 📰 Калининград и Светлогорск (3-4 главные новости, по 1-2 предложения).\n"
        "- b2: 🎭 Куда сходить: Яндекс Афиша и Новый Калининград (3-4 события с датами/местами).\n"
        "- b3: 💻 IT, Open Source и GitHub Trending (главное из Habr/OpenNET/HN + 2 интересных репозитория с github.com/...).\n"
        "- b4: 🌍 Мир (короткая нейтральная выдержка из BBC, NYT и Контекста, 3-4 пункта).\n"
        "- b5: ✈️ Авиация и технологии (2-3 новости авиации и железа).\n"
        "- b6: 🎮 Игровая индустрия (2-3 заметные новости игр).\n\n"
        "КАЛИНИНГРАД:\n" + _fmt_raw_items(kld) + "\n\n"
        "АФИША (Яндекс Афиша + Новый Калининград):\n" + _fmt_raw_items(afisha, 14) + "\n\n"
        "IT & GITHUB:\n" + _fmt_raw_items(it + gh, 14) + "\n\n"
        "ЖЕЛЕЗО:\n" + _fmt_raw_items(hw, 6) + "\n\n"
        "МИР:\n" + _fmt_raw_items(world, 12) + "\n\n"
        "АВИАЦИЯ:\n" + _fmt_raw_items(av, 8) + "\n\n"
        "ИГРЫ:\n" + _fmt_raw_items(gm, 8)
    )

    raw_json = ""
    for m in (model, "gemini-3.1-flash-lite", "gemini-3.6-flash"):
        try:
            resp = client.models.generate_content(
                model=m,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.4, response_mime_type="application/json"),
            )
            raw_json = (resp.text or "").strip()
            if raw_json:
                break
        except Exception:
            time.sleep(1.5)

    if "```" in raw_json:
        raw_json = raw_json.split("```")[1].lstrip("json").strip()
    data = json.loads(raw_json)

    imgs = {
        "b1": kld_img,
        "b2": None,
        "b3": it_img,
        "b4": world_img,
        "b5": av_img,
        "b6": gm_img,
    }
    return [{"text": str(data[k]).strip(), "image": imgs[k]} for k in ("b1", "b2", "b3", "b4", "b5", "b6") if data.get(k)]


def build_web_news_sections(client: genai.Client, model: str = "gemini-3.5-flash-lite") -> list[dict]:
    src = _collect_all_sources()
    specs = [
        ("kld", "📰", "Калининград и Светлогорск", src["kld"][0], src["kld"][1]),
        ("afisha", "🎭", "Куда сходить: Яндекс Афиша и события", src["afisha"][0], None),
        ("google", "✨", "Google: обновления продуктов и политик", src["google"][0], src["google"][1]),
        ("it", "💻", "IT, DevOps, Linux и AI", src["it"][0], src["it"][1]),
        ("hardware", "⚙️", "Железо, наука и технологии", src["hardware"][0], src["hardware"][1]),
        ("github", "⭐", "GitHub Trending", src["github"][0], None),
        ("aviation", "✈️", "Авиация и небо", src["aviation"][0], src["aviation"][1]),
        ("games", "🎮", "Игровая индустрия", src["games"][0], src["games"][1]),
    ]

    parsed = {}
    for batch_start in range(0, len(specs), 2):
        batch = specs[batch_start:batch_start + 2]
        raw_dump = [f"=== {key} ({title}) ===\n" + _fmt_raw_items(items, 8) for key, _icon, title, items, _img in batch]
        keys_str = ", ".join(b[0] for b in batch)
        prompt = (
            "Ты — Акено Химэдзима (игривая, умная, на «ты», можно «милый»). "
            "Сформируй подробный веб-дайджест Horizon с деталями и точными ссылками на источники. "
            f"Верни СТРОГО валидный JSON-объект с ключами: {keys_str}. "
            "Для каждого ключа верни объект:\n"
            '{"intro": "1-2 живых предложения от Акено на русском", "items": [{"headline": "Заголовок строго на русском", "details": "2-3 подробных предложения на русском с фактами и контекстом", "url": "точный URL из исходников", "source": "Название источника"}]}\n'
            "КРИТИЧНО: ВЕСЬ текст (intro, headline, details) пиши СТРОГО НА РУССКОМ ЯЗЫКЕ. "
            "Любые англоязычные и китайские новости/репозитории (Google Blog, NYT, BBC, Hacker News, GitHub Trending) ОБЯЗАТЕЛЬНО переводи на естественный русский язык (имя репозитория owner/repo можно оставить в скобках). "
            "Для категории kld (Калининград) ИГНОРИРУЙ локальный спорт (матчи, медали, золото, турниры) и светскую хронику — бери ТОЛЬКО важное для жизни: транспорт, дороги, ЖКХ, погоду, инфраструктуру, городские решения. "
            "Для категории google фокусируйся на обновлениях Gemini, AI-инструментов, Android, Chrome, Cloud, политик и продуктов Google. "
            "Выбери по 4-6 самых интересных материалов в каждую категорию. URL бери ТОЛЬКО из переданных строк `URL: ...`.\n\n"
            + "\n\n".join(raw_dump)
        )
        for m in (model, "gemini-3.1-flash-lite", "gemini-2.5-flash"):
            try:
                resp = client.models.generate_content(
                    model=m,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.35, response_mime_type="application/json"),
                )
                raw_json = (resp.text or "").strip()
                if raw_json:
                    if "```" in raw_json:
                        raw_json = raw_json.split("```")[1].lstrip("json").strip()
                    chunk = json.loads(raw_json)
                    if isinstance(chunk, dict):
                        parsed.update(chunk)
                        break
            except Exception:
                time.sleep(1.0)

    sections = []
    for key, icon, title, raw_items, img in specs:
        url_to_img = {it.get("link", ""): it.get("img") for it in raw_items if it.get("img")}
        if not img:
            img = next((it.get("img") for it in raw_items if it.get("img")), None)
        sec_ai = parsed.get(key) if isinstance(parsed, dict) else None
        items_out = []
        intro = ""
        if isinstance(sec_ai, dict) and isinstance(sec_ai.get("items"), list) and sec_ai["items"]:
            intro = str(sec_ai.get("intro", "")).strip()
            for it in sec_ai["items"][:6]:
                hl = str(it.get("headline", "")).strip()
                dt = str(it.get("details", "")).strip()
                u = str(it.get("url", "")).strip()
                s = str(it.get("source", "")).strip()
                if hl:
                    items_out.append({
                        "headline": hl,
                        "details": dt,
                        "url": u,
                        "source": s,
                        "img": url_to_img.get(u),
                    })
        if not items_out:
            for it in raw_items[:6]:
                items_out.append({
                    "headline": it["title"],
                    "details": it.get("desc", ""),
                    "url": it.get("link", ""),
                    "source": it.get("source", ""),
                    "img": it.get("img"),
                })
        sections.append({
            "id": key,
            "icon": icon,
            "title": title,
            "image": img,
            "intro": intro,
            "items": items_out,
        })
    return sections


def _linkify(text: str) -> str:
    esc = html.escape(text or "")
    esc = re.sub(r"(https?://[^\s<]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', esc)
    return esc.replace("\n", "<br>")


def _load_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_state(state: dict) -> None:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def publish_to_yandex(html_text: str) -> bool:
    url = os.getenv("HORIZON_PUBLISH_URL", "").strip()
    token = os.getenv("HORIZON_PUBLISH_TOKEN", "").strip()
    if not url or not token:
        return False
    req = urllib.request.Request(
        url,
        data=html_text.encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "X-Horizon-Token": token,
        },
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status == 200


def _render_ticker_html(stocks: dict, sections: list[dict]) -> str:
    chips = []
    for grp in ("ru", "foreign"):
        for r in (stocks or {}).get(grp, []):
            sym = html.escape(r.get("symbol", ""))
            price = html.escape(r.get("price", "—"))
            chg = str(r.get("change", "")).strip()
            cls = "up" if chg.startswith("+") else ("down" if chg.startswith("-") else "flat")
            chips.append(
                f"<span class='tick-item'><b>{sym}</b> {price} "
                f"<em class='t-chg {cls}'>{html.escape(chg or '0.00%')}</em></span>"
            )
    for sec in (sections or [])[:5]:
        items = sec.get("items") or []
        if items:
            it = items[0]
            hl = html.escape(it.get("headline", "")[:72])
            u = html.escape(it.get("url", "#"))
            chips.append(
                f"<a class='tick-item tick-news' href='{u}' target='_blank' rel='noopener'>"
                f"<span class='tick-dot'>✦</span> {hl}</a>"
            )
    if not chips:
        return ""
    track = "".join(chips)
    return (
        f"<div class='ticker-wrap' aria-label='Лента котировок и новостей'>"
        f"<div class='ticker-track'>{track}{track}</div>"
        f"</div>"
    )


def _tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _ping_ms(host: str) -> float | None:
    try:
        out = subprocess.check_output(["ping", "-c", "1", "-W", "2", host], text=True, stderr=subprocess.DEVNULL)
        m = re.search(r"time[=<]([\d.]+)\s*ms", out)
        return round(float(m.group(1)), 1) if m else None
    except Exception:
        return None


def fetch_server_telemetry(prev_history: dict | None = None) -> dict:
    # 1. Mini-PC local metrics
    cpu_pct = 0.0
    ram_pct = 0.0
    ram_used_gb = 0.0
    ram_total_gb = 0.0
    disk_pct = 0.0
    uptime = "—"
    containers_up = 0
    soloist_ok = False
    try:
        uptime = subprocess.check_output(["uptime", "-p"], text=True, timeout=3).strip().replace("up ", "")
        load1 = float(Path("/proc/loadavg").read_text().split()[0])
        cpus = os.cpu_count() or 1
        cpu_pct = min(100.0, round((load1 / cpus) * 100.0, 1))
        mem_parts = subprocess.check_output(["free", "-m"], text=True, timeout=3).splitlines()[1].split()
        total_mb = float(mem_parts[1])
        avail_mb = float(mem_parts[6])
        used_mb = max(0.0, total_mb - avail_mb)
        ram_total_gb = round(total_mb / 1024.0, 1)
        ram_used_gb = round(used_mb / 1024.0, 1)
        ram_pct = round((used_mb / total_mb) * 100.0, 1) if total_mb else 0.0
        st = os.statvfs("/")
        d_total = st.f_blocks * st.f_frsize
        d_free = st.f_bavail * st.f_frsize
        disk_pct = round(((d_total - d_free) / d_total) * 100.0, 1) if d_total else 0.0
        ps = subprocess.check_output(["docker", "ps", "--format", "{{.Status}}"], text=True, timeout=4).splitlines()
        containers_up = sum(1 for row in ps if row.startswith("Up"))
        sol = subprocess.run(["systemctl", "--user", "is-active", "soloist.service"], capture_output=True, text=True, timeout=3, check=False)
        soloist_ok = sol.stdout.strip() == "active"
    except Exception:
        pass

    # 2. Yandex & Netherlands
    ya_443 = _tcp_ok(os.getenv("RELAY_HOST", "relay.example.com"), 443)
    ya_22 = _tcp_ok(os.getenv("RELAY_HOST", "relay.example.com"), 22)
    ya_ms = _ping_ms(os.getenv("RELAY_HOST", "relay.example.com"))

    nl_443 = _tcp_ok(os.getenv("EXIT_HOST", "exit.example.com"), 443)
    nl_vpn = _tcp_ok(os.getenv("VPN_GATEWAY_HOST", "10.0.0.1"), 8443)
    nl_ms = _ping_ms(os.getenv("EXIT_HOST", "exit.example.com"))
    nl_graf = False
    try:
        with urllib.request.urlopen(os.getenv("GRAFANA_HEALTH_URL", "http://10.0.0.1:3000/api/health"), timeout=3) as r:
            nl_graf = r.status == 200
    except Exception:
        nl_graf = False

    # 3. Telegram MTProto Proxy end-to-end check (no private hostnames exported to HTML)
    tg_dns = False
    tg_tls = False
    tg_tls_ver = "—"
    try:
        ip = socket.gethostbyname(os.getenv("PROXY_DOMAIN", "proxy.example.com"))
        tg_dns = True
        ctx = ssl.create_default_context()
        with socket.create_connection((ip, 443), timeout=4) as sock:
            with ctx.wrap_socket(sock, server_hostname="ya.ru") as ssock:
                tg_tls = True
                tg_tls_ver = ssock.version() or "TLS"
    except Exception:
        pass

    hist = dict(prev_history or {})
    ya_hist = list(hist.get("ya_ms") or [])
    nl_hist = list(hist.get("nl_ms") or [])
    cpu_hist = list(hist.get("cpu_pct") or [])
    if ya_ms is not None:
        ya_hist.append(ya_ms)
    if nl_ms is not None:
        nl_hist.append(nl_ms)
    cpu_hist.append(cpu_pct)

    return {
        "updated_at": datetime.now(KGD_TZ).strftime("%H:%M"),
        "minipc": {
            "ok": soloist_ok and containers_up > 0,
            "uptime": uptime,
            "cpu_pct": cpu_pct,
            "ram_pct": ram_pct,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            "disk_pct": disk_pct,
            "containers_up": containers_up,
            "soloist_ok": soloist_ok,
        },
        "yandex": {"ok": ya_443 and ya_22, "p443": ya_443, "p22": ya_22, "ms": ya_ms},
        "nl": {"ok": nl_443 and nl_vpn and nl_graf, "p443": nl_443, "vpn": nl_vpn, "graf": nl_graf, "ms": nl_ms},
        "tg_proxy": {"ok": tg_dns and ya_443 and nl_443 and tg_tls, "dns": tg_dns, "relay": ya_443, "exit": nl_443, "tls": tg_tls, "tls_ver": tg_tls_ver},
        "history": {
            "ya_ms": ya_hist[-12:],
            "nl_ms": nl_hist[-12:],
            "cpu_pct": cpu_hist[-12:],
        },
    }


def _svg_ring(pct: float, label: str, sub: str, color: str) -> str:
    r = 26
    c = 2 * 3.14159 * r
    clamped = max(0.0, min(100.0, float(pct)))
    offset = c * (1.0 - clamped / 100.0)
    return (
        f"<div class='ring-box'>"
        f"<svg viewBox='0 0 68 68' class='ring-svg'>"
        f"<circle cx='34' cy='34' r='{r}' class='ring-bg'/>"
        f"<circle cx='34' cy='34' r='{r}' class='ring-fg' style='--c:{c:.1f};--off:{offset:.1f};stroke:{color}'/>"
        f"<text x='34' y='38' text-anchor='middle' class='ring-val'>{int(round(clamped))}%</text>"
        f"</svg>"
        f"<div class='ring-lbl'>{html.escape(label)}</div>"
        f"<div class='ring-sub'>{html.escape(sub)}</div>"
        f"</div>"
    )


def _svg_sparkline(values: list[float], color: str, unit: str = "ms") -> str:
    pts = [float(v) for v in (values or []) if v is not None]
    if not pts:
        pts = [0.0, 0.0]
    if len(pts) == 1:
        pts = [pts[0], pts[0]]
    w, h = 220, 48
    mn, mx = min(pts), max(pts)
    span = (mx - mn) or 1.0
    coords = []
    for i, v in enumerate(pts):
        x = (i / (len(pts) - 1)) * (w - 8) + 4
        y = h - 6 - ((v - mn) / span) * (h - 14)
        coords.append((x, y))
    line_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area_pts = f"4,{h} " + line_pts + f" {w-4},{h}"
    lx, ly = coords[-1]
    gid = f"g{abs(hash(color + str(len(pts)))) % 99999}"
    return (
        f"<svg viewBox='0 0 {w} {h}' class='spark-svg' preserveAspectRatio='none'>"
        f"<defs><linearGradient id='{gid}' x1='0' y1='0' x2='0' y2='1'>"
        f"<stop offset='0%' stop-color='{color}' stop-opacity='0.35'/>"
        f"<stop offset='100%' stop-color='{color}' stop-opacity='0.0'/>"
        f"</linearGradient></defs>"
        f"<polygon points='{area_pts}' fill='url(#{gid})'/>"
        f"<polyline points='{line_pts}' fill='none' stroke='{color}' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' class='spark-line'/>"
        f"<circle cx='{lx:.1f}' cy='{ly:.1f}' r='3.5' fill='{color}' class='spark-dot'/>"
        f"</svg>"
    )


def _coffee_qr_svg(url: str) -> str:
    if not url:
        return ""
    try:
        import io
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        buf = io.BytesIO()
        img.save(buf)
        svg = buf.getvalue().decode("utf-8", errors="ignore")
        return re.sub(r"<\?xml[^>]*\?>", "", svg).strip()
    except Exception:
        return ""


def _render_telemetry_html(tel: dict) -> str:
    if not tel:
        return ""
    mp = tel.get("minipc") or {}
    ya = tel.get("yandex") or {}
    nl = tel.get("nl") or {}
    tg = tel.get("tg_proxy") or {}
    hist = tel.get("history") or {}

    def _pill(ok: bool, text: str) -> str:
        cls = "ok" if ok else "err"
        return f"<span class='status-pill {cls}'><i class='pulse-dot'></i>{html.escape(text)}</span>"

    rings = (
        _svg_ring(mp.get("cpu_pct", 0), "CPU", "нагрузка", "#a78bfa")
        + _svg_ring(mp.get("ram_pct", 0), "RAM", f"{mp.get('ram_used_gb', 0)}/{mp.get('ram_total_gb', 0)} ГБ", "#c084fc")
        + _svg_ring(mp.get("disk_pct", 0), "Диск /", "SSD", "#38bdf8")
    )

    ya_ms = f"{ya['ms']} ms" if ya.get("ms") is not None else "—"
    nl_ms = f"{nl['ms']} ms" if nl.get("ms") is not None else "—"
    ya_spark = _svg_sparkline(hist.get("ya_ms") or ([ya.get("ms")] if ya.get("ms") else []), "#a78bfa")
    nl_spark = _svg_sparkline(hist.get("nl_ms") or ([nl.get("ms")] if nl.get("ms") else []), "#c084fc")

    return (
        f"<section id='infra' class='arcana-sec reveal'>"
        f"<div class='sec-head'>"
        f"<div class='arcana-num'>I</div>"
        f"<div class='head-meta'>"
        f"<span class='eyebrow'>✦ АРКАН ИНФРАСТРУКТУРЫ · КАЖДЫЕ 15 МИНУТ</span>"
        f"<h2>Состояние узлов и каналов</h2>"
        f"</div>"
        f"<span class='tel-stamp'>Обновлено в {html.escape(tel.get('updated_at', '—'))} · Только чтение</span>"
        f"</div>"
        f"<div class='infra-grid'>"
        f"<div class='tarot-card'>"
        f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
        f"<div class='card-row'><h3>🖥 Узел #1 (Домашний)</h3>{_pill(mp.get('ok', False), 'ONLINE' if mp.get('ok') else 'CHECK')}</div>"
        f"<div class='rings-row'>{rings}</div>"
        f"<div class='mini-stats'><span>Сервисы: <b>{mp.get('containers_up', 0)}</b></span><span>Uptime: <b>{html.escape(mp.get('uptime', '—'))}</b></span></div>"
        f"</div>"
        f"<div class='tarot-card'>"
        f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
        f"<div class='card-row'><h3>🛡 Узел #2 (РФ-релей)</h3>{_pill(ya.get('ok', False), 'ONLINE' if ya.get('ok') else 'DOWN')}</div>"
        f"<div class='metric-big'>{ya_ms} <span>ping</span></div>"
        f"{ya_spark}"
        f"<div class='mini-stats'><span>Порт 443: <b>{'OK' if ya.get('p443') else 'DOWN'}</b></span><span>Порт 22: <b>{'OK' if ya.get('p22') else 'DOWN'}</b></span></div>"
        f"</div>"
        f"<div class='tarot-card'>"
        f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
        f"<div class='card-row'><h3>🌐 Узел #3 (Европа)</h3>{_pill(nl.get('ok', False), 'ONLINE' if nl.get('ok') else 'DOWN')}</div>"
        f"<div class='metric-big'>{nl_ms} <span>ping</span></div>"
        f"{nl_spark}"
        f"<div class='mini-stats'><span>Порт 443: <b>{'OK' if nl.get('p443') else 'DOWN'}</b></span><span>Шлюз / Графики: <b>{'OK' if nl.get('vpn') and nl.get('graf') else 'DOWN'}</b></span></div>"
        f"</div>"
        f"<div class='tarot-card'>"
        f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
        f"<div class='card-row'><h3>📡 Связная нода (MT-Link)</h3>{_pill(tg.get('ok', False), 'ДОСТУПЕН' if tg.get('ok') else 'СБОЙ')}</div>"
        f"<div class='proxy-checks'>"
        f"<div class='pcheck'><span>DNS-резолв</span><b class='{'ok' if tg.get('dns') else 'err'}'>{'OK' if tg.get('dns') else 'ERR'}</b></div>"
        f"<div class='pcheck'><span>Входной узел (443)</span><b class='{'ok' if tg.get('relay') else 'err'}'>{'OK' if tg.get('relay') else 'ERR'}</b></div>"
        f"<div class='pcheck'><span>Внешний узел (443)</span><b class='{'ok' if tg.get('exit') else 'err'}'>{'OK' if tg.get('exit') else 'ERR'}</b></div>"
        f"<div class='pcheck'><span>Сквозной TLS (SNI)</span><b class='{'ok' if tg.get('tls') else 'err'}'>{html.escape(tg.get('tls_ver', '—')) if tg.get('tls') else 'ERR'}</b></div>"
        f"</div>"
        f"</div>"
        f"</div>"
        f"</section>"
    )


ROMAN_NUMS = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII", "XIV", "XV"]


def _roman(n: int) -> str:
    return ROMAN_NUMS[n - 1] if 1 <= n <= len(ROMAN_NUMS) else str(n)


def _render_flights_html(flights: list[dict]) -> str:
    if not flights:
        return ""
    cards = []
    for idx, f in enumerate(flights):
        dest = html.escape(f.get("dest", ""))
        city = html.escape(f.get("city", ""))
        price = html.escape(f.get("price", "—"))
        dep = html.escape(f.get("depart_date", ""))
        tr = html.escape(f.get("transfers", ""))
        url = html.escape(f.get("url", "https://www.aviasales.ru/"))
        cards.append(
            f"<a class='tarot-card fcard reveal' style='--d:{idx * 55}ms' href='{url}' target='_blank' rel='noopener'>"
            f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
            f"<div class='fcard-top'>"
            f"<span class='f-route'>KGD <span class='f-track'><i class='f-plane'>✈</i></span> {dest}</span>"
            f"<span class='f-price'>{price}</span>"
            f"</div>"
            f"<div class='f-city'>Калининград → {city}</div>"
            f"<div class='f-meta'><span>{dep}</span><span>{tr}</span></div>"
            f"<span class='f-cta'>Открыть Aviasales →</span>"
            f"</a>"
        )
    return (
        f"<section id='flights' class='arcana-sec reveal'>"
        f"<div class='sec-head'>"
        f"<div class='arcana-num'>II</div>"
        f"<div class='head-meta'>"
        f"<span class='eyebrow'>✦ ПЕРЕЛЁТЫ ИЗ ХРАБРОВО · KGD</span>"
        f"<h2>Горячие авиабилеты</h2>"
        f"</div>"
        f"</div>"
        f"<p class='intro'>Самые сладкие маршруты из Калининграда на ближайший месяц — карты сходятся к вылету~</p>"
        f"<div class='flights-grid'>{''.join(cards)}</div>"
        f"</section>"
    )


def _render_ticker_html(stocks: dict, sections: list[dict]) -> str:
    chips = []
    for grp in ("ru", "foreign"):
        for r in (stocks or {}).get(grp, []):
            sym = html.escape(r.get("symbol", ""))
            price = html.escape(r.get("price", "—"))
            chg = str(r.get("change", "")).strip()
            cls = "up" if chg.startswith("+") else ("down" if chg.startswith("-") else "flat")
            chips.append(
                f"<span class='tick-item'><b>{sym}</b> {price} "
                f"<em class='t-chg {cls}'>{html.escape(chg or '0.00%')}</em></span>"
            )
    for sec in (sections or [])[:5]:
        items = sec.get("items") or []
        if items:
            it = items[0]
            hl = html.escape(it.get("headline", "")[:72])
            u = html.escape(it.get("url", "#"))
            chips.append(
                f"<a class='tick-item tick-news' href='{u}' target='_blank' rel='noopener'>"
                f"<span class='tick-dot'>✦</span> {hl}</a>"
            )
    if not chips:
        return ""
    track = "".join(chips)
    return (
        f"<div class='ticker-wrap' aria-label='Лента котировок и новостей'>"
        f"<div class='ticker-track'>{track}{track}</div>"
        f"</div>"
    )


def _render_stocks_html(stocks: dict, sec_num: str = "III") -> str:
    if not stocks:
        return ""

    def _tbl(market_key: str, title: str, rows: list[dict]) -> str:
        trs = []
        for r in rows:
            chg = str(r.get("change", "")).strip()
            cls = "up" if chg.startswith("+") else ("down" if chg.startswith("-") else "flat")
            trs.append(
                f"<tr>"
                f"<td><span class='sym'>{html.escape(r.get('symbol', ''))}</span> "
                f"<span class='co-name'>{html.escape(r.get('name', ''))}</span></td>"
                f"<td class='num price'>{html.escape(r.get('price', '—'))}</td>"
                f"<td class='num'><span class='badge {cls}'>{html.escape(chg or '0.00%')}</span></td>"
                f"</tr>"
            )
        return (
            f"<div class='tarot-card stock-col' data-market='{market_key}'>"
            f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
            f"<h3>{title}</h3>"
            f"<table>{''.join(trs)}</table>"
            f"</div>"
        )

    upd = html.escape(stocks.get("updated_at", ""))
    ru_tbl = _tbl("ru", "🇷🇺 Россия · MOEX / Smart-Lab", stocks.get("ru", []))
    fg_tbl = _tbl("foreign", "🌍 Мир · NASDAQ / NYSE / EPA", stocks.get("foreign", []))
    return (
        f"<section id='stocks' class='arcana-sec reveal'>"
        f"<div class='sec-head'>"
        f"<div class='arcana-num'>{sec_num}</div>"
        f"<div class='head-meta'>"
        f"<span class='eyebrow'>✦ ФИНАНСОВЫЙ СРЕЗ · КАЖДЫЕ 2 ЧАСА</span>"
        f"<h2>Биржевая сводка</h2>"
        f"</div>"
        f"<div class='market-tabs' role='tablist'>"
        f"<button class='tab-btn active' data-filter='all'>Все</button>"
        f"<button class='tab-btn' data-filter='ru'>Россия</button>"
        f"<button class='tab-btn' data-filter='foreign'>Мир</button>"
        f"</div>"
        f"</div>"
        f"<p class='slide-sub'>Актуальные котировки на {upd} (Калининград)</p>"
        f"<div class='stocks-grid'>{ru_tbl}{fg_tbl}</div>"
        f"</section>"
    )


def _render_sections_html(sections: list[dict], blocks: list[dict], start_num: int = 4) -> str:
    if sections:
        out = []
        for idx, sec in enumerate(sections, start=start_num):
            rom = _roman(idx)
            sec_img = sec.get("image")
            intro = f"<p class='intro'>{html.escape(sec.get('intro', ''))}</p>" if sec.get("intro") else ""
            cards = []
            for c_idx, it in enumerate(sec.get("items", [])):
                hl = html.escape(it.get("headline", ""))
                dt = html.escape(it.get("details", ""))
                u = it.get("url", "")
                src = html.escape(it.get("source", ""))
                item_img = it.get("img") or (sec_img if c_idx == 0 else None)
                if item_img:
                    media_html = (
                        f"<div class='ncard-media'>"
                        f"<img src='{html.escape(item_img)}' alt='' loading='lazy'>"
                        f"<div class='ncard-scrim'></div>"
                        f"</div>"
                    )
                else:
                    media_html = (
                        f"<div class='ncard-media ncard-fallback'>"
                        f"<span>{html.escape(sec.get('icon', '✦'))}</span>"
                        f"</div>"
                    )
                src_badge = f"<span class='src'>{src}</span>" if src else ""
                dt_html = f"<p class='det'>{dt}</p>" if dt else ""
                link_open = f"<a class='ncard-link' href='{html.escape(u)}' target='_blank' rel='noopener'>" if u else "<div class='ncard-link'>"
                link_close = "</a>" if u else "</div>"
                cta = "<span class='read-more'>Открыть аркан →</span>" if u else ""
                cards.append(
                    f"<article class='tarot-card ncard reveal' style='--d:{c_idx * 45}ms'>"
                    f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
                    f"{link_open}"
                    f"{media_html}"
                    f"<div class='ncard-body'>"
                    f"<div class='ncard-top'>{src_badge}</div>"
                    f"<h3>{hl}</h3>"
                    f"{dt_html}"
                    f"{cta}"
                    f"</div>"
                    f"{link_close}"
                    f"</article>"
                )
            out.append(
                f"<section id='{html.escape(sec.get('id', ''))}' class='arcana-sec reveal'>"
                f"<div class='sec-head'>"
                f"<div class='arcana-num'>{rom}</div>"
                f"<div class='head-meta'>"
                f"<span class='eyebrow'>✦ {html.escape(sec.get('icon', ''))} АРКАН {rom}</span>"
                f"<h2>{html.escape(sec.get('title', ''))}</h2>"
                f"</div>"
                f"</div>"
                f"{intro}"
                f"<div class='cards-grid'>{''.join(cards)}</div>"
                f"</section>"
            )
        return "".join(out)

    out = []
    for blk in blocks or []:
        img = blk.get("image")
        txt = _linkify(blk.get("text", ""))
        img_html = f'<div class="ncard-media"><img src="{html.escape(img)}" alt="" loading="lazy"></div>' if img else ""
        out.append(f'<section class="tarot-card reveal">{img_html}<div class="body">{txt}</div></section>')
    return "".join(out)


def _extract_public_weather(status_text: str) -> str:
    for line in (status_text or "").splitlines():
        if "Погода:" in line:
            return line.split("Погода:", 1)[1].strip()
    return ""


def render_from_state(state: dict) -> Path:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(KGD_TZ).strftime("%d.%m.%Y %H:%M")
    news_upd = html.escape(state.get("news_updated_at", now_str))
    stocks_upd = html.escape(state.get("stocks_updated_at", now_str))

    weather_line = _extract_public_weather(state.get("status_text", ""))
    vac_text = state.get("vacancies_text", "")
    telemetry = state.get("telemetry") or {}
    stocks = state.get("stocks") or {}
    flights = state.get("flights") or []
    sections = state.get("web_sections") or []
    blocks = state.get("blocks") or []

    ticker_html = _render_ticker_html(stocks, sections)
    infra_html = _render_telemetry_html(telemetry)
    flights_html = _render_flights_html(flights)
    stocks_num = "III" if flights else "II"
    sec_start = 4 if flights else 3
    stocks_html = _render_stocks_html(stocks, stocks_num)
    news_html = _render_sections_html(sections, blocks, start_num=sec_start)

    ext_idx = len(sections) + sec_start
    ext_num = _roman(ext_idx)
    ext_html = (
        f"<section id='arcanatab' class='arcana-sec reveal'>"
        f"<div class='sec-head'>"
        f"<div class='arcana-num'>{ext_num}</div>"
        f"<div class='head-meta'>"
        f"<span class='eyebrow'>✦ РАСШИРЕНИЕ ДЛЯ CHROME</span>"
        f"<h2>ArcanaTab — твоя стартовая страница</h2>"
        f"</div>"
        f"</div>"
        f"<div class='tarot-card ext-card'>"
        f"<div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>"
        f"<div class='ext-grid'>"
        f"<div>"
        f"<p class='ext-lead'>Минималистичная новая вкладка для Google Chrome в стиле <b>Таро</b>, <b>Тёмный</b> и <b>Светлый</b> с досками закладок, drag-and-drop, быстрым поиском (<code>Cmd/Ctrl + K</code>) и синхронизацией через аккаунт Chrome.</p>"
        f"<ul class='ext-steps'>"
        f"<li><b>1. Скачай и распакуй:</b> нажми кнопку ниже и распакуй архив в постоянную папку.</li>"
        f"<li><b>2. Открой расширения:</b> перейди в <code>chrome://extensions</code> и включи <b>Режим разработчика</b> справа сверху.</li>"
        f"<li><b>3. Установи:</b> нажми <b>Загрузить распакованное расширение</b> и выбери распакованную папку.</li>"
        f"<li><b>4. Пользуйся:</b> открой новую вкладку (<code>Cmd/Ctrl + T</code>), перетаскивай карточки и добавляй сайты в 1 клик через иконку на панели.</li>"
        f"</ul>"
        f"</div>"
        f"<div class='ext-actions'>"
        f"<a class='f-submit ext-btn' href='https://github.com/FletusV3/ArcanaTab/releases/latest/download/ArcanaTab.zip' target='_blank' rel='noopener'>⬇ Скачать ArcanaTab (.zip)</a>"
        f"<a class='act-btn ext-btn-sec' href='https://github.com/FletusV3/ArcanaTab' target='_blank' rel='noopener'>⭐ Открыть на GitHub →</a>"
        f"</div>"
        f"</div>"
        f"</div>"
        f"</section>"
    )

    vac_num = _roman(ext_idx + 1)
    vac_html = (
        f"<section id='vacancies' class='arcana-sec reveal'>"
        f"<div class='sec-head'>"
        f"<div class='arcana-num'>{vac_num}</div>"
        f"<div class='head-meta'>"
        f"<span class='eyebrow'>✦ КАРЬЕРНЫЙ ПУТЬ</span>"
        f"<h2>Подходящие вакансии</h2>"
        f"</div>"
        f"</div>"
        f"<div class='tarot-card prose-box'><div class='tc-corner tl'>✦</div><div class='tc-corner tr'>✦</div>{_linkify(vac_text)}</div>"
        f"</section>"
    ) if vac_text else ""

    toc_links = [("infra", "I", "Серверы")]
    if flights:
        toc_links.append(("flights", "II", "Авиабилеты"))
    toc_links.append(("stocks", stocks_num, "Биржа"))
    for idx, s in enumerate(sections, start=sec_start):
        short_t = s.get("title", "").split(":")[0].split(" и ")[0]
        toc_links.append((s.get("id", ""), _roman(idx), short_t))
    toc_links.append(("arcanatab", ext_num, "ArcanaTab"))
    if vac_text:
        toc_links.append(("vacancies", vac_num, "Вакансии"))
    nav_html = "".join(
        f"<a href='#{html.escape(sid)}'><span>{num}</span> {html.escape(lbl)}</a>"
        for sid, num, lbl in toc_links
    )

    weather_pill = ""
    report_path = os.getenv("HORIZON_REPORT_PATH", "/report").strip()
    coffee_url = os.getenv("COFFEE_PAY_URL", "").strip()
    sber_url = os.getenv("COFFEE_SBER_URL", "").strip()
    coffee_opts = []
    if coffee_url:
        coffee_opts.append(("tbank", "💛 Т-Банк", coffee_url, _coffee_qr_svg(coffee_url)))
    if sber_url:
        coffee_opts.append(("sber", "💚 Сбер", sber_url, _coffee_qr_svg(sber_url)))

    if coffee_opts:
        tabs_html = ""
        if len(coffee_opts) > 1:
            btns = "".join(
                f"<button type='button' class='tab-btn{' active' if i == 0 else ''}' data-coffee='{k}'>{lbl}</button>"
                for i, (k, lbl, _u, _q) in enumerate(coffee_opts)
            )
            tabs_html = f"<div class='market-tabs' style='justify-content:center;margin-bottom:12px'>{btns}</div>"
        panels = []
        for i, (k, lbl, u, q) in enumerate(coffee_opts):
            qr_html = f"<div class='qr-box'>{q}</div>" if q else ""
            disp = "" if i == 0 else " style='display:none'"
            panels.append(
                f"<div class='coffee-panel' data-coffee-panel='{k}'{disp}>"
                f"{qr_html}"
                f"<a class='f-submit' style='display:block;text-align:center;text-decoration:none' href='{html.escape(u)}' target='_blank' rel='noopener'>Перевести через {lbl} →</a>"
                f"</div>"
            )
        coffee_body = tabs_html + "".join(panels)
    else:
        coffee_body = "<div class='qr-placeholder'>✦ Ссылка / QR для доната скоро появится здесь — просто передай ссылку Акено!</div>"

    page = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive">
<meta http-equiv="refresh" content="300">
<title>Akeno Horizon — {now_str}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,500;0,600;0,700;1,500&family=JetBrains+Mono:wght@400;600&family=Manrope:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg: #05040a;
    --card: rgba(15, 11, 28, 0.78);
    --card-hi: rgba(24, 17, 44, 0.92);
    --violet: #8b5cf6;
    --lavender: #c4b5fd;
    --orchid: #c084fc;
    --cyan: #38bdf8;
    --text: #f3efff;
    --muted: #a195be;
    --up: #4ade80;
    --down: #fb7185;
  }}
  * {{ box-sizing: border-box; }}
  html {{ scroll-behavior: smooth; }}
  body {{
    margin: 0; background: var(--bg); color: var(--text);
    font-family: 'Manrope', -apple-system, BlinkMacSystemFont, sans-serif;
    line-height: 1.6; overflow-x: hidden;
  }}

  /* COSMIC ASTRAL BACKGROUND */
  .cosmos-bg {{
    position: fixed; inset: 0; z-index: -2; pointer-events: none;
    background:
      radial-gradient(ellipse 68% 50% at 78% 14%, rgba(139, 92, 246, 0.24), transparent 62%),
      radial-gradient(ellipse 58% 48% at 15% 32%, rgba(99, 102, 241, 0.18), transparent 60%),
      radial-gradient(ellipse 65% 55% at 62% 85%, rgba(192, 132, 252, 0.14), transparent 65%),
      linear-gradient(180deg, #06040d 0%, #090614 55%, #05040a 100%);
    animation: nebulaFloat 20s ease-in-out infinite alternate;
  }}
  .cosmos-orbits {{
    position: fixed; inset: 0; z-index: -1; pointer-events: none; opacity: 0.35;
    background-image:
      radial-gradient(circle at 75% 22%, transparent 220px, rgba(196,181,253,0.12) 221px, transparent 222px),
      radial-gradient(circle at 75% 22%, transparent 360px, rgba(139,92,246,0.12) 361px, transparent 362px),
      radial-gradient(1px 1px at 14% 18%, #fff 100%, transparent),
      radial-gradient(1.5px 1.5px at 38% 12%, #c4b5fd 100%, transparent),
      radial-gradient(1px 1px at 66% 42%, #fff 100%, transparent),
      radial-gradient(1.5px 1.5px at 88% 64%, #c084fc 100%, transparent),
      radial-gradient(1px 1px at 22% 74%, #fff 100%, transparent);
  }}
  @keyframes nebulaFloat {{
    0% {{ transform: translate3d(0,0,0) scale(1); }}
    100% {{ transform: translate3d(0,-16px,0) scale(1.04); }}
  }}
  .progress-bar {{
    position: fixed; top: 0; left: 0; height: 2px; width: 0%;
    background: linear-gradient(90deg, var(--violet), var(--orchid), var(--cyan));
    z-index: 999; transition: width 0.08s linear;
  }}

  /* TAROT INTRO PRELOADER */
  .intro-overlay {{
    position: fixed; inset: 0; z-index: 2000;
    background: radial-gradient(circle at 50% 45%, #191033 0%, #05040a 72%);
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 24px;
    transition: opacity .65s cubic-bezier(.22,1,.36,1), transform .65s cubic-bezier(.22,1,.36,1), visibility .65s;
    cursor: pointer;
  }}
  .intro-overlay.done {{ opacity: 0; transform: scale(1.03); visibility: hidden; pointer-events: none; }}
  .intro-fan {{ position: relative; width: 260px; height: 210px; display: flex; align-items: center; justify-content: center; }}
  .icard {{
    position: absolute; width: 112px; height: 170px; border-radius: 13px;
    background: linear-gradient(160deg, #241547, #0b0716);
    border: 1px solid rgba(196,181,253,0.55);
    box-shadow: 0 18px 42px rgba(139,92,246,0.38), inset 0 0 20px rgba(196,181,253,0.12);
    display: flex; flex-direction: column; align-items: center; justify-content: space-between;
    padding: 12px 8px; color: var(--lavender); opacity: 0;
  }}
  .icard::after {{
    content: ""; position: absolute; inset: 5px; border-radius: 9px;
    border: 1px solid rgba(196,181,253,0.22); pointer-events: none;
  }}
  .icard svg {{ width: 58px; height: 70px; filter: drop-shadow(0 0 10px rgba(196,181,253,0.5)); }}
  .icard span {{ font-family: 'Cormorant Garamond', serif; font-size: .78rem; letter-spacing: .16em; }}
  .ic-1 {{ animation: dealLeft .8s .1s cubic-bezier(.22,1,.36,1) forwards; }}
  .ic-2 {{ z-index: 2; animation: dealMid .85s .28s cubic-bezier(.22,1,.36,1) forwards; }}
  .ic-3 {{ animation: dealRight .8s .46s cubic-bezier(.22,1,.36,1) forwards; }}
  @keyframes dealLeft {{
    0% {{ opacity: 0; transform: translateY(60px) scale(.75) rotate(0deg); }}
    100% {{ opacity: 1; transform: translate(-54px, 8px) rotate(-14deg); }}
  }}
  @keyframes dealMid {{
    0% {{ opacity: 0; transform: translateY(70px) scale(.75); }}
    100% {{ opacity: 1; transform: translate(0, -8px) scale(1.06); }}
  }}
  @keyframes dealRight {{
    0% {{ opacity: 0; transform: translateY(60px) scale(.75) rotate(0deg); }}
    100% {{ opacity: 1; transform: translate(54px, 8px) rotate(14deg); }}
  }}
  .intro-title {{
    font-family: 'Cormorant Garamond', serif; font-size: 1.55rem; letter-spacing: .24em;
    text-transform: uppercase; color: var(--lavender); opacity: 0;
    animation: fadeInTitle .6s .4s ease forwards; text-align: center;
  }}
  .intro-hint {{ font-size: .72rem; letter-spacing: .14em; text-transform: uppercase; color: var(--muted); opacity: .7; }}
  @keyframes fadeInTitle {{ from {{ opacity: 0; transform: translateY(10px); }} to {{ opacity: 1; transform: translateY(0); }} }}

  /* HERO WITH FLOATING TAROT CARDS */
  .hero {{
    position: relative; padding: 52px 24px 36px; overflow: hidden;
    border-bottom: 1px solid rgba(196,181,253,0.16);
  }}
  .hero-inner {{
    max-width: 1220px; margin: 0 auto; position: relative; z-index: 2;
    display: flex; justify-content: space-between; align-items: center; gap: 36px; flex-wrap: wrap;
  }}
  .hero-kicker {{ font-size: .76rem; letter-spacing: .24em; text-transform: uppercase; color: var(--lavender); margin-bottom: 12px; }}
  .hero h1 {{
    margin: 0; font-family: 'Cormorant Garamond', Georgia, serif; font-weight: 600;
    font-size: clamp(2.6rem, 5.5vw, 4.5rem); line-height: 0.96; letter-spacing: .02em;
  }}
  .hero h1 span {{
    display: block; font-style: italic; font-weight: 500;
    background: linear-gradient(90deg, #f3efff, var(--lavender), var(--orchid));
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }}
  .hero-sub {{ margin: 16px 0 22px; max-width: 540px; color: var(--muted); font-size: .95rem; }}
  .hero-pills {{ display: flex; gap: 10px; flex-wrap: wrap; font-size: .8rem; color: var(--lavender); }}
  .hero-pills span {{
    padding: 6px 14px; border: 1px solid rgba(196,181,253,0.28);
    border-radius: 999px; background: rgba(139,92,246,0.12); backdrop-filter: blur(8px);
  }}
  .hero-actions {{ display: flex; gap: 12px; flex-wrap: wrap; margin-top: 18px; }}
  .act-btn {{
    cursor: pointer; border: 1px solid rgba(196,181,253,0.38); border-radius: 999px;
    padding: 9px 18px; font-family: 'Manrope', sans-serif; font-size: .85rem; font-weight: 600;
    color: var(--text); background: rgba(139,92,246,0.16); backdrop-filter: blur(8px);
    transition: all .25s ease; display: inline-flex; align-items: center; gap: 8px;
  }}
  .act-btn:hover {{ background: var(--lavender); color: #090614; border-color: var(--lavender); transform: translateY(-2px); box-shadow: 0 8px 24px rgba(139,92,246,0.35); }}
  .act-btn.coffee {{ background: rgba(192,132,252,0.16); border-color: rgba(192,132,252,0.45); }}

  /* MODALS */
  .modal-backdrop {{
    position: fixed; inset: 0; z-index: 900; background: rgba(4,3,9,0.78); backdrop-filter: blur(10px);
    display: none; align-items: center; justify-content: center; padding: 16px;
  }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-card {{
    position: relative; width: 100%; max-width: 440px;
    background: linear-gradient(155deg, #17102a, #0b0817);
    border: 1px solid rgba(196,181,253,0.45); border-radius: 18px; padding: 26px 24px;
    box-shadow: 0 24px 60px rgba(139,92,246,0.35); color: var(--text);
  }}
  .modal-card::after {{
    content: ""; position: absolute; inset: 7px; border-radius: 12px;
    border: 1px solid rgba(196,181,253,0.14); pointer-events: none;
  }}
  .modal-close {{
    position: absolute; top: 14px; right: 16px; cursor: pointer; background: none; border: none;
    color: var(--muted); font-size: 1.3rem; line-height: 1; z-index: 2;
  }}
  .modal-close:hover {{ color: var(--text); }}
  .modal-card h3 {{ margin: 0 0 6px; font-family: 'Cormorant Garamond', serif; font-size: 1.7rem; color: var(--lavender); }}
  .modal-sub {{ margin: 0 0 16px; font-size: .85rem; color: var(--muted); }}
  .f-lbl {{ display: block; font-size: .78rem; text-transform: uppercase; letter-spacing: .1em; color: var(--lavender); margin: 12px 0 6px; }}
  .f-inp {{
    width: 100%; padding: 10px 12px; border-radius: 10px;
    background: rgba(9,6,20,0.85); border: 1px solid rgba(196,181,253,0.28);
    color: var(--text); font-family: 'Manrope', sans-serif; font-size: .9rem; outline: none;
  }}
  .f-inp:focus {{ border-color: var(--orchid); box-shadow: 0 0 0 2px rgba(192,132,252,0.2); }}
  .f-submit {{
    width: 100%; margin-top: 16px; padding: 11px; border: none; border-radius: 10px; cursor: pointer;
    background: linear-gradient(135deg, var(--violet), var(--orchid)); color: #fff;
    font-weight: 700; font-size: .92rem; transition: opacity .2s;
  }}
  .f-submit:hover {{ opacity: .92; }}
  .f-status {{ margin-top: 10px; font-size: .84rem; text-align: center; min-height: 20px; }}
  .qr-box {{
    margin: 14px auto; width: 210px; height: 210px; padding: 12px; border-radius: 14px;
    background: #fff; display: flex; align-items: center; justify-content: center;
  }}
  .qr-box svg {{ width: 100%; height: 100%; }}
  .qr-placeholder {{
    padding: 18px; border-radius: 12px; border: 1px dashed rgba(196,181,253,0.35);
    text-align: center; font-size: .88rem; color: var(--lavender); margin-top: 10px;
  }}

  /* TAROT FORTUNE MODAL */
  .modal-card.wide {{ max-width: 720px; }}
  .tarot-draw-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; margin: 16px 0; }}
  .flip-card {{ perspective: 1000px; height: 280px; }}
  .flip-inner {{
    position: relative; width: 100%; height: 100%;
    transform-style: preserve-3d; transition: transform .75s cubic-bezier(.22,1,.36,1);
  }}
  .flip-card.flipped .flip-inner {{ transform: rotateY(180deg); }}
  .flip-face {{
    position: absolute; inset: 0; backface-visibility: hidden; border-radius: 14px;
    border: 1px solid rgba(196,181,253,0.45); padding: 14px 12px;
    display: flex; flex-direction: column; align-items: center; justify-content: space-between; text-align: center;
  }}
  .flip-face::after {{
    content: ""; position: absolute; inset: 6px; border-radius: 9px;
    border: 1px solid rgba(196,181,253,0.2); pointer-events: none;
  }}
  .flip-front {{
    background: radial-gradient(circle at center, rgba(139,92,246,0.32), #0d081c 80%);
    color: var(--lavender); font-size: 2rem; justify-content: center;
  }}
  .flip-back {{
    transform: rotateY(180deg);
    background:
      radial-gradient(circle at 50% 42%, rgba(139,92,246,0.22), transparent 62%),
      linear-gradient(160deg, rgba(31,18,62,0.96), rgba(9,6,18,0.99));
    box-shadow: 0 12px 28px rgba(139,92,246,0.28), inset 0 0 24px rgba(196,181,253,0.08);
  }}
  .fb-pos {{ font-size: .66rem; letter-spacing: .16em; text-transform: uppercase; color: var(--orchid); font-weight: 700; z-index: 2; }}
  .fb-art {{ width: 92px; height: 112px; display: flex; align-items: center; justify-content: center; z-index: 2; }}
  .fb-art svg {{ width: 100%; height: 100%; filter: drop-shadow(0 0 10px rgba(196,181,253,0.45)); }}
  .fb-name {{ font-family: 'Cormorant Garamond', serif; font-size: 1.15rem; font-weight: 700; color: var(--text); line-height: 1.15; z-index: 2; }}
  .fb-key {{ font-size: .72rem; color: var(--muted); line-height: 1.32; z-index: 2; }}
  .fortune-box {{
    background: rgba(139,92,246,0.1); border: 1px solid rgba(196,181,253,0.26);
    border-radius: 12px; padding: 14px 16px; font-size: .88rem; line-height: 1.55; color: var(--text);
    display: flex; flex-direction: column; gap: 8px;
  }}
  .fortune-row {{ display: flex; gap: 8px; align-items: baseline; }}
  .fortune-tag {{ color: var(--lavender); font-weight: 700; white-space: nowrap; font-size: .8rem; min-width: 96px; }}
  .fortune-verdict {{
    margin-top: 4px; padding-top: 10px; border-top: 1px solid rgba(196,181,253,0.22);
    color: var(--lavender); font-style: italic;
  }}
  @media (max-width: 640px) {{
    .tarot-draw-grid {{ grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 12px 0; }}
    .flip-card {{ height: 186px; }}
    .flip-face {{ padding: 8px 6px; border-radius: 10px; }}
    .flip-face::after {{ inset: 4px; border-radius: 7px; }}
    .fb-pos {{ font-size: .54rem; letter-spacing: .06em; }}
    .fb-art {{ width: 52px; height: 64px; }}
    .fb-name {{ font-size: .84rem; }}
    .fb-key {{ display: none; }}
    .modal-card {{ padding: 18px 14px; max-height: 90dvh; overflow-y: auto; }}
    .modal-card h3 {{ font-size: 1.4rem; }}
    .fortune-row {{ flex-direction: column; gap: 2px; }}
    .fortune-tag {{ min-width: 0; }}
  }}

  /* LEVITATING TAROT DECK IN HERO */
  .hero-deck {{ position: relative; width: 290px; height: 240px; flex-shrink: 0; perspective: 900px; }}
  .h-card {{
    position: absolute; width: 142px; height: 214px; border-radius: 14px;
    background: linear-gradient(155deg, rgba(35,23,68,0.92), rgba(11,7,22,0.96));
    border: 1px solid rgba(196,181,253,0.45);
    box-shadow: 0 18px 45px rgba(139,92,246,0.32), inset 0 0 20px rgba(167,139,250,0.14);
    display: flex; flex-direction: column; align-items: center; justify-content: space-between;
    padding: 14px 12px; color: var(--lavender);
    transition: transform .5s cubic-bezier(.22,1,.36,1), box-shadow .4s ease;
  }}
  .h-card::after {{
    content: ""; position: absolute; inset: 6px; border-radius: 9px;
    border: 1px solid rgba(196,181,253,0.22); pointer-events: none;
  }}
  .h-card.c1 {{ left: 16px; top: 18px; transform: rotate(-11deg); animation: float1 6s ease-in-out infinite; }}
  .h-card.c2 {{ right: 16px; top: 4px; transform: rotate(9deg); animation: float2 7s ease-in-out infinite; }}
  .hero-deck:hover .h-card.c1 {{ transform: rotate(-16deg) translate(-8px, -8px); }}
  .hero-deck:hover .h-card.c2 {{ transform: rotate(14deg) translate(8px, -10px); }}
  @keyframes float1 {{ 0%, 100% {{ transform: rotate(-11deg) translateY(0); }} 50% {{ transform: rotate(-9deg) translateY(-10px); }} }}
  @keyframes float2 {{ 0%, 100% {{ transform: rotate(9deg) translateY(0); }} 50% {{ transform: rotate(11deg) translateY(-12px); }} }}
  .hc-num {{ font-family: 'Cormorant Garamond', serif; font-size: .9rem; letter-spacing: .18em; }}
  .hc-sym {{ font-size: 2.5rem; filter: drop-shadow(0 0 14px rgba(192,132,252,0.7)); }}
  .hc-lbl {{ font-size: .68rem; letter-spacing: .18em; text-transform: uppercase; opacity: .85; }}

  /* TICKER */
  .ticker-wrap {{ overflow: hidden; background: rgba(12, 8, 22, 0.85); border-bottom: 1px solid rgba(196,181,253,0.16); padding: 10px 0; white-space: nowrap; }}
  .ticker-track {{ display: inline-flex; gap: 28px; align-items: center; animation: marquee 48s linear infinite; }}
  .ticker-wrap:hover .ticker-track {{ animation-play-state: paused; }}
  @keyframes marquee {{ 0% {{ transform: translateX(0); }} 100% {{ transform: translateX(-50%); }} }}
  .tick-item {{ font-size: .83rem; font-family: 'JetBrains Mono', monospace; color: var(--text); display: inline-flex; gap: 6px; align-items: center; text-decoration: none; }}
  .tick-item b {{ color: var(--lavender); font-weight: 600; }}
  .tick-news {{ font-family: 'Manrope', sans-serif; color: var(--muted); transition: color .2s; }}
  .tick-news:hover {{ color: var(--text); }}
  .tick-dot {{ color: var(--orchid); }}
  .t-chg.up {{ color: var(--up); font-style: normal; font-weight: 600; }}
  .t-chg.down {{ color: var(--down); font-style: normal; font-weight: 600; }}
  .t-chg.flat {{ color: var(--muted); font-style: normal; }}

  /* STICKY TOC */
  .toc {{ position: sticky; top: 0; z-index: 50; background: rgba(5, 4, 10, 0.82); backdrop-filter: blur(14px); border-bottom: 1px solid rgba(196,181,253,0.16); }}
  .toc-inner {{ max-width: 1220px; margin: 0 auto; padding: 10px 20px; display: flex; gap: 8px; overflow-x: auto; scrollbar-width: none; }}
  .toc-inner::-webkit-scrollbar {{ display: none; }}
  .toc a {{
    flex-shrink: 0; text-decoration: none; color: var(--muted); font-size: .8rem;
    padding: 5px 13px; border-radius: 999px; border: 1px solid rgba(196,181,253,0.2);
    background: rgba(139,92,246,0.06); transition: all .25s ease;
  }}
  .toc a span {{ color: var(--orchid); font-family: 'Cormorant Garamond', serif; font-size: .95rem; margin-right: 4px; }}
  .toc a:hover, .toc a.active {{ color: #090614; background: var(--lavender); border-color: var(--lavender); box-shadow: 0 0 18px rgba(196,181,253,0.45); }}
  .toc a:hover span, .toc a.active span {{ color: #090614; }}

  /* SOLAR SYSTEM BACKGROUND */
  .solar-bg {{
    position: fixed; inset: 0; z-index: -1; pointer-events: none;
    display: flex; align-items: center; justify-content: center;
    overflow: hidden; opacity: 0.42;
  }}
  .solar-system {{
    position: relative; width: min(115vw, 115vh); height: min(115vw, 115vh);
    min-width: 720px; min-height: 720px;
  }}
  .sun {{
    position: absolute; left: 50%; top: 50%; width: 58px; height: 58px;
    transform: translate(-50%, -50%); border-radius: 50%;
    background: radial-gradient(circle at 38% 35%, #fff7d6, #f59e0b 45%, #a855f7 95%);
    box-shadow: 0 0 45px rgba(245, 158, 11, 0.55), 0 0 90px rgba(139, 92, 246, 0.45);
  }}
  .orbit {{
    position: absolute; left: 50%; top: 50%; border-radius: 50%;
    border: 1px dashed rgba(196, 181, 253, 0.16);
    transform: translate(-50%, -50%);
    animation: orbitSpin linear infinite;
  }}
  .planet {{
    position: absolute; left: 50%; top: 0; transform: translate(-50%, -50%);
    border-radius: 50%;
  }}
  .o1 {{ width: 110px; height: 110px; animation-duration: 14s; }}
  .p-merc {{ width: 6px; height: 6px; background: #cbd5e1; box-shadow: 0 0 8px #cbd5e1; }}
  .o2 {{ width: 165px; height: 165px; animation-duration: 22s; }}
  .p-ven {{ width: 10px; height: 10px; background: #fde68a; box-shadow: 0 0 12px #fbbf24; }}
  .o3 {{ width: 230px; height: 230px; animation-duration: 32s; }}
  .p-earth {{ width: 11px; height: 11px; background: #38bdf8; box-shadow: 0 0 14px #38bdf8; }}
  .p-earth::after {{
    content: ""; position: absolute; width: 4px; height: 4px; border-radius: 50%;
    background: #e2e8f0; top: -7px; left: 10px;
  }}
  .o4 {{ width: 300px; height: 300px; animation-duration: 44s; }}
  .p-mars {{ width: 8px; height: 8px; background: #fb7185; box-shadow: 0 0 10px #f43f5e; }}
  .o5 {{ width: 410px; height: 410px; animation-duration: 68s; }}
  .p-jup {{ width: 20px; height: 20px; background: linear-gradient(135deg, #fdba74, #c084fc); box-shadow: 0 0 18px rgba(253,186,116,0.55); }}
  .o6 {{ width: 530px; height: 530px; animation-duration: 92s; }}
  .p-sat {{ width: 17px; height: 17px; background: #e9d5ff; box-shadow: 0 0 16px rgba(233,213,255,0.6); }}
  .p-sat::after {{
    content: ""; position: absolute; left: 50%; top: 50%; width: 34px; height: 10px;
    transform: translate(-50%, -50%) rotate(-18deg); border-radius: 50%;
    border: 2px solid rgba(212, 175, 122, 0.75);
  }}
  .o7 {{ width: 650px; height: 650px; animation-duration: 120s; }}
  .p-ura {{ width: 12px; height: 12px; background: #67e8f9; box-shadow: 0 0 12px #22d3ee; }}
  .o8 {{ width: 760px; height: 760px; animation-duration: 150s; }}
  .p-nep {{ width: 12px; height: 12px; background: #818cf8; box-shadow: 0 0 14px #6366f1; }}
  @keyframes orbitSpin {{
    from {{ transform: translate(-50%, -50%) rotate(0deg); }}
    to {{ transform: translate(-50%, -50%) rotate(360deg); }}
  }}

  /* SECTIONS & TAROT CARDS */
  main {{ max-width: 1220px; margin: 0 auto; padding: 32px 20px 68px; display: flex; flex-direction: column; gap: 44px; }}
  .arcana-sec {{ display: flex; flex-direction: column; gap: 16px; scroll-margin-top: 64px; }}
  .sec-head {{
    display: flex; align-items: flex-end; gap: 18px; flex-wrap: wrap;
    padding-bottom: 14px; border-bottom: 1px solid rgba(196,181,253,0.2);
  }}
  .arcana-num {{
    font-family: 'Cormorant Garamond', Georgia, serif; font-size: clamp(2.4rem, 4vw, 3.2rem);
    line-height: 0.85; font-weight: 600;
    background: linear-gradient(180deg, #fff, var(--orchid));
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }}
  .head-meta {{ flex: 1; min-width: 220px; }}
  .eyebrow {{ display: block; font-size: .72rem; letter-spacing: .2em; text-transform: uppercase; color: var(--lavender); margin-bottom: 4px; }}
  .arcana-sec h2 {{ margin: 0; font-family: 'Cormorant Garamond', Georgia, serif; font-size: clamp(1.75rem, 2.8vw, 2.3rem); font-weight: 600; line-height: 1.1; }}
  .intro {{ margin: 0; font-style: italic; font-size: .95rem; color: var(--lavender); max-width: 820px; }}
  .slide-sub {{ margin: -6px 0 4px; font-size: .84rem; color: var(--muted); }}
  .tel-stamp {{ font-family: 'JetBrains Mono', monospace; font-size: .76rem; color: var(--muted); }}

  /* TAROT CARD BASE */
  .tarot-card {{
    position: relative;
    background: var(--card);
    backdrop-filter: blur(16px);
    border: 1px solid rgba(196,181,253,0.24);
    border-radius: 16px;
    padding: 20px;
    box-shadow: 0 14px 34px rgba(0,0,0,0.45), inset 0 0 24px rgba(139,92,246,0.06);
    transition: transform .35s cubic-bezier(.22,1,.36,1), border-color .35s ease, box-shadow .35s ease, background .35s ease;
  }}
  .tarot-card::after {{
    content: ""; position: absolute; inset: 6px; border-radius: 11px;
    border: 1px solid rgba(196,181,253,0.1); pointer-events: none;
  }}
  .tarot-card:hover {{
    transform: translateY(-6px);
    background: var(--card-hi);
    border-color: rgba(192,132,252,0.65);
    box-shadow: 0 20px 44px rgba(139,92,246,0.24), inset 0 0 28px rgba(167,139,250,0.12);
  }}
  .tc-corner {{ position: absolute; top: 8px; font-size: .65rem; color: rgba(196,181,253,0.45); pointer-events: none; z-index: 3; }}
  .tc-corner.tl {{ left: 10px; }}
  .tc-corner.tr {{ right: 10px; }}

  /* TELEMETRY */
  .infra-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(255px, 1fr)); gap: 16px; }}
  .card-row {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; }}
  .card-row h3 {{ margin: 0; font-family: 'Cormorant Garamond', serif; font-size: 1.25rem; font-weight: 600; color: var(--lavender); }}
  .status-pill {{
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px;
    font-family: 'JetBrains Mono', monospace; font-size: .7rem; font-weight: 600;
  }}
  .status-pill.ok {{ background: rgba(74,222,128,0.12); color: var(--up); border: 1px solid rgba(74,222,128,0.3); }}
  .status-pill.err {{ background: rgba(251,113,133,0.14); color: var(--down); border: 1px solid rgba(251,113,133,0.35); }}
  .pulse-dot {{ width: 7px; height: 7px; border-radius: 50%; background: currentColor; animation: pulse 2s infinite; }}
  @keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: .45; transform: scale(1.35); }} }}
  .rings-row {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 12px; }}
  .ring-box {{ text-align: center; }}
  .ring-svg {{ width: 64px; height: 64px; transform: rotate(-90deg); }}
  .ring-bg {{ fill: none; stroke: rgba(196,181,253,0.12); stroke-width: 5; }}
  .ring-fg {{ fill: none; stroke-width: 5; stroke-linecap: round; stroke-dasharray: var(--c); stroke-dashoffset: var(--c); transition: stroke-dashoffset 1.2s cubic-bezier(.22,1,.36,1); }}
  .visible .ring-fg {{ stroke-dashoffset: var(--off); }}
  .ring-val {{ transform: rotate(90deg); transform-origin: 34px 34px; fill: var(--text); font-family: 'JetBrains Mono', monospace; font-size: 13px; font-weight: 600; }}
  .ring-lbl {{ font-size: .78rem; font-weight: 600; color: var(--lavender); }}
  .ring-sub {{ font-size: .68rem; color: var(--muted); }}
  .metric-big {{ font-family: 'JetBrains Mono', monospace; font-size: 1.55rem; font-weight: 700; color: var(--text); margin-bottom: 6px; }}
  .metric-big span {{ font-size: .8rem; font-weight: 400; color: var(--muted); }}
  .spark-svg {{ width: 100%; height: 48px; display: block; margin-bottom: 10px; }}
  .spark-line {{ stroke-dasharray: 400; stroke-dashoffset: 400; transition: stroke-dashoffset 1.4s ease; }}
  .visible .spark-line {{ stroke-dashoffset: 0; }}
  .spark-dot {{ animation: pulse 2s infinite; }}
  .mini-stats {{ display: flex; justify-content: space-between; font-size: .78rem; color: var(--muted); padding-top: 10px; border-top: 1px solid rgba(196,181,253,0.14); }}
  .mini-stats b {{ color: var(--lavender); font-family: 'JetBrains Mono', monospace; }}
  .proxy-checks {{ display: flex; flex-direction: column; gap: 8px; margin-top: 4px; }}
  .pcheck {{ display: flex; justify-content: space-between; font-size: .82rem; padding: 6px 10px; border-radius: 10px; background: rgba(139,92,246,0.08); border: 1px solid rgba(196,181,253,0.12); }}
  .pcheck b.ok {{ color: var(--up); font-family: 'JetBrains Mono', monospace; }}
  .pcheck b.err {{ color: var(--down); font-family: 'JetBrains Mono', monospace; }}

  /* FLIGHTS */
  .flights-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 16px; }}
  .fcard {{ text-decoration: none; color: var(--text); display: flex; flex-direction: column; gap: 10px; }}
  .fcard-top {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; }}
  .f-route {{ display: flex; align-items: center; gap: 10px; font-family: 'Cormorant Garamond', serif; font-size: 1.45rem; font-weight: 700; color: var(--lavender); }}
  .f-track {{ position: relative; display: inline-block; width: 56px; height: 1px; border-top: 1px dashed rgba(196,181,253,0.5); }}
  .f-plane {{ position: absolute; top: -11px; left: 4px; font-style: normal; font-size: .95rem; color: var(--orchid); transition: left .55s cubic-bezier(.22,1,.36,1); }}
  .fcard:hover .f-plane {{ left: 38px; }}
  .f-price {{ background: linear-gradient(135deg, var(--violet), var(--orchid)); color: #fff; font-weight: 700; font-size: .88rem; padding: 4px 11px; border-radius: 999px; white-space: nowrap; font-family: 'JetBrains Mono', monospace; }}
  .f-city {{ font-size: 1rem; font-weight: 600; }}
  .f-meta {{ display: flex; justify-content: space-between; font-size: .8rem; color: var(--muted); font-family: 'JetBrains Mono', monospace; }}
  .f-cta {{ font-size: .8rem; font-weight: 700; color: var(--orchid); }}

  /* STOCKS */
  .market-tabs {{ display: flex; gap: 6px; }}
  .tab-btn {{
    cursor: pointer; border: 1px solid rgba(196,181,253,0.28); background: rgba(139,92,246,0.08); color: var(--lavender);
    padding: 6px 14px; border-radius: 999px; font-size: .8rem; font-weight: 600; transition: all .2s ease;
  }}
  .tab-btn.active, .tab-btn:hover {{ background: var(--lavender); color: #090614; border-color: var(--lavender); }}
  .stocks-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 18px; }}
  .stock-col.hidden {{ display: none; }}
  .stock-col h3 {{ margin: 0 0 10px; font-size: .94rem; letter-spacing: .04em; color: var(--lavender); }}
  table {{ width: 100%; border-collapse: collapse; font-size: .88rem; }}
  td {{ padding: 8px 4px; border-bottom: 1px solid rgba(196,181,253,0.12); }}
  tr:last-child td {{ border-bottom: none; }}
  .sym {{ font-weight: 700; color: var(--text); font-family: 'JetBrains Mono', monospace; }}
  .co-name {{ color: var(--muted); font-size: .82rem; margin-left: 5px; }}
  td.num {{ text-align: right; white-space: nowrap; font-family: 'JetBrains Mono', monospace; }}
  td.price {{ font-weight: 600; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: .78rem; font-weight: 700; }}
  .badge.up {{ background: rgba(74,222,128,0.14); color: var(--up); }}
  .badge.down {{ background: rgba(251,113,133,0.14); color: var(--down); }}
  .badge.flat {{ background: rgba(161,149,190,0.14); color: var(--muted); }}

  /* NEWS CARDS */
  .cards-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 18px; }}
  .ncard {{ padding: 0; overflow: hidden; display: flex; flex-direction: column; }}
  .ncard-link {{ color: inherit; text-decoration: none; display: flex; flex-direction: column; height: 100%; }}
  .ncard-media {{ position: relative; height: 170px; overflow: hidden; background: #0e091d; }}
  .ncard-media img {{ width: 100%; height: 100%; object-fit: cover; transition: transform .6s cubic-bezier(.22,1,.36,1); }}
  .ncard:hover .ncard-media img {{ transform: scale(1.06); }}
  .ncard-scrim {{ position: absolute; inset: 0; background: linear-gradient(180deg, transparent 40%, rgba(5,4,10,0.82) 100%); }}
  .ncard-fallback {{ display: flex; align-items: center; justify-content: center; background: radial-gradient(circle at center, rgba(139,92,246,0.28), #090614 78%); font-size: 2.5rem; color: var(--lavender); }}
  .ncard-body {{ padding: 16px 18px 18px; display: flex; flex-direction: column; flex: 1; gap: 8px; }}
  .src {{ font-family: 'JetBrains Mono', monospace; font-size: .7rem; letter-spacing: .06em; text-transform: uppercase; font-weight: 600; padding: 2px 8px; border-radius: 6px; background: rgba(139,92,246,0.18); color: var(--lavender); }}
  .ncard h3 {{ margin: 0; font-family: 'Cormorant Garamond', Georgia, serif; font-size: 1.28rem; line-height: 1.22; font-weight: 600; }}
  .det {{ margin: 0; font-size: .86rem; line-height: 1.55; color: #cfc7e6; flex: 1; }}
  .read-more {{ margin-top: 6px; font-size: .8rem; font-weight: 700; letter-spacing: .04em; color: var(--orchid); transition: transform .25s ease; display: inline-block; }}
  .ncard:hover .read-more {{ transform: translateX(4px); }}
  .prose-box {{ font-size: .94rem; line-height: 1.7; }}
  .prose-box a {{ color: var(--lavender); }}

  /* EXTENSION CARD */
  .ext-grid {{ display: grid; grid-template-columns: 1fr 250px; gap: 24px; align-items: center; }}
  .ext-lead {{ margin: 0 0 12px; font-size: .94rem; color: var(--text); }}
  .ext-steps {{ margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 6px; font-size: .86rem; color: #cfc7e6; }}
  .ext-steps code {{ background: rgba(139,92,246,0.18); color: var(--lavender); padding: 1px 6px; border-radius: 5px; font-family: 'JetBrains Mono', monospace; font-size: .8rem; }}
  .ext-actions {{ display: flex; flex-direction: column; gap: 10px; }}
  .ext-btn {{ text-align: center; text-decoration: none; margin-top: 0; }}
  .ext-btn-sec {{ text-decoration: none; justify-content: center; }}
  @media (max-width: 760px) {{ .ext-grid {{ grid-template-columns: 1fr; gap: 16px; }} }}

  /* SCROLL REVEAL */
  .reveal {{ opacity: 0; transform: translateY(24px); transition: opacity .65s ease, transform .65s cubic-bezier(.22,1,.36,1); transition-delay: var(--d, 0ms); }}
  .reveal.visible {{ opacity: 1; transform: translateY(0); }}

  @media (max-width: 640px) {{
    .cosmos-bg, .solar-bg {{ animation: none; }}
    .solar-system {{ transform: scale(0.56); }}
    .hero {{ padding: 26px 14px 22px; }}
    .hero-inner {{ gap: 18px; }}
    .hero h1 {{ font-size: 2.35rem; }}
    .hero-sub {{ font-size: .88rem; margin: 10px 0 14px; }}
    .hero-pills span {{ padding: 5px 10px; font-size: .74rem; }}
    .hero-actions {{ gap: 8px; margin-top: 14px; }}
    .act-btn {{ flex: 1 1 calc(50% - 4px); justify-content: center; padding: 9px 10px; font-size: .78rem; }}
    .hero-deck {{ width: 200px; height: 150px; margin: 4px auto 0; }}
    .h-card {{ width: 96px; height: 142px; padding: 10px 8px; }}
    .hc-sym {{ font-size: 1.8rem; }}
    .hc-num, .hc-lbl {{ font-size: .58rem; }}
    main {{ padding: 16px 12px 48px; gap: 28px; }}
    .arcana-sec {{ gap: 12px; scroll-margin-top: 56px; }}
    .sec-head {{ gap: 10px; padding-bottom: 10px; }}
    .arcana-num {{ font-size: 2rem; }}
    .infra-grid, .flights-grid, .stocks-grid, .cards-grid {{ grid-template-columns: 1fr; gap: 12px; }}
    .tarot-card {{ padding: 14px; backdrop-filter: none; background: rgba(15, 11, 28, 0.92); }}
    .ncard {{ padding: 0; }}
    .ncard-media {{ height: 150px; }}
    .ncard-body {{ padding: 14px; }}
    .co-name {{ display: block; margin-left: 0; font-size: .75rem; }}
    .ticker-wrap {{ padding: 8px 0; }}
    .tick-item {{ font-size: .76rem; }}
  }}
</style>
</head>
<body>
<div class="intro-overlay" id="tarotIntro">
  <div class="intro-fan">
    <div class="icard ic-1">
      <span>I</span>
      <svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.4"><path d="M56 32a24 24 0 1 0 18 40 20 20 0 1 1-18-40Z" fill="rgba(196,181,253,0.2)"/><circle cx="67" cy="40" r="2" fill="#e9d5ff"/></svg>
      <span>LUNA</span>
    </div>
    <div class="icard ic-2">
      <span>XVII</span>
      <svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.4"><polygon points="50,24 56,48 80,54 56,60 50,84 44,60 20,54 44,48" fill="rgba(192,132,252,0.25)"/><circle cx="50" cy="54" r="24" stroke-dasharray="2 4" stroke-opacity=".55"/></svg>
      <span>HORIZON</span>
    </div>
    <div class="icard ic-3">
      <span>XIX</span>
      <svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.4"><circle cx="50" cy="54" r="15" fill="rgba(196,181,253,0.2)"/><circle cx="50" cy="54" r="5" fill="#e9d5ff"/><line x1="50" y1="22" x2="50" y2="33"/><line x1="50" y1="75" x2="50" y2="86"/><line x1="18" y1="54" x2="29" y2="54"/><line x1="71" y1="54" x2="82" y2="54"/></svg>
      <span>SOL</span>
    </div>
  </div>
  <div class="intro-title">AKENO HORIZON</div>
  <div class="intro-hint">раскладываем карты дня · клик чтобы пропустить</div>
</div>
<div class="cosmos-bg"></div>
<div class="cosmos-orbits"></div>
<div class="solar-bg" aria-hidden="true">
  <div class="solar-system">
    <div class="sun"></div>
    <div class="orbit o1"><div class="planet p-merc"></div></div>
    <div class="orbit o2"><div class="planet p-ven"></div></div>
    <div class="orbit o3"><div class="planet p-earth"></div></div>
    <div class="orbit o4"><div class="planet p-mars"></div></div>
    <div class="orbit o5"><div class="planet p-jup"></div></div>
    <div class="orbit o6"><div class="planet p-sat"></div></div>
    <div class="orbit o7"><div class="planet p-ura"></div></div>
    <div class="orbit o8"><div class="planet p-nep"></div></div>
  </div>
</div>
<div class="progress-bar" id="pbar"></div>

<header class="hero">
  <div class="hero-inner">
    <div>
      <div class="hero-kicker">✦ ТАРО · АСТРАЛ · ЛИЧНЫЙ ДАЙДЖЕСТ</div>
      <h1>Akeno<span>Horizon</span></h1>
      <p class="hero-sub">События Калининграда, узлы связи, рынки, перелёты, Google, IT и технологии в одном живом выпуске.</p>
      <div class="hero-pills">
        {weather_pill}
        <span>📰 Лента: {news_upd} · 8 ч</span>
        <span>📈 Биржа: {stocks_upd} · 2 ч</span>
      </div>
      <div class="hero-actions">
        <button class="act-btn" id="openFortune">🔮 Посмотреть судьбу на день</button>
        <button class="act-btn" id="openReport">⚡ Сообщить о сбое</button>
        <button class="act-btn coffee" id="openCoffee">☕ Скинуть на кофе</button>
      </div>
    </div>
    <div class="hero-deck" aria-hidden="true">
      <div class="h-card c1">
        <span class="hc-num">I · INFRA</span>
        <span class="hc-sym">☽</span>
        <span class="hc-lbl">HORIZON</span>
      </div>
      <div class="h-card c2">
        <span class="hc-num">II · ORBIT</span>
        <span class="hc-sym">✦</span>
        <span class="hc-lbl">ASTRALIS</span>
      </div>
    </div>
  </div>
</header>

{ticker_html}

<nav class="toc" id="toc">
  <div class="toc-inner">{nav_html}</div>
</nav>

<main>
  {infra_html}
  {flights_html}
  {stocks_html}
  {news_html}
  {ext_html}
  {vac_html}
</main>

<div class="modal-backdrop" id="reportModal">
  <div class="modal-card">
    <button class="modal-close" data-close="reportModal" aria-label="Закрыть">✕</button>
    <h3>⚡ Сообщить о сбое</h3>
    <p class="modal-sub">Заявка сразу улетит Акено — быстро разберёмся.</p>
    <form id="reportForm">
      <label class="f-lbl" for="rName">Твоё имя</label>
      <input class="f-inp" id="rName" required maxlength="60">
      <label class="f-lbl" for="rTarget">Что не работает</label>
      <select class="f-inp" id="rTarget">
        <option value="Шлюз (Европа)">Шлюз (Европа)</option>
        <option value="Связная нода (MT-Link)">Связная нода (MT-Link)</option>
        <option value="РФ-релей (Порт 443)">РФ-релей (Порт 443)</option>
        <option value="Другое">Другое</option>
      </select>
      <label class="f-lbl" for="rDetails">Короткое описание</label>
      <textarea class="f-inp" id="rDetails" rows="3" maxlength="300"></textarea>
      <button class="f-submit" type="submit">Отправить Акено ✦</button>
      <div class="f-status" id="rStatus"></div>
    </form>
  </div>
</div>

<div class="modal-backdrop" id="coffeeModal">
  <div class="modal-card">
    <button class="modal-close" data-close="coffeeModal" aria-label="Закрыть">✕</button>
    <h3>☕ Угостить кофе</h3>
    <p class="modal-sub">На поддержку узлов, серверов и ночной кофе админу~</p>
    {coffee_body}
  </div>
</div>

<div class="modal-backdrop" id="fortuneModal">
  <div class="modal-card wide">
    <button class="modal-close" data-close="fortuneModal" aria-label="Закрыть">✕</button>
    <h3>🔮 Судьба на день</h3>
    <p class="modal-sub">Три случайных Старших Аркана подскажут настрой, главный поворот и совет дня.</p>
    <div class="tarot-draw-grid" id="tarotDrawGrid"></div>
    <div class="fortune-box" id="fortuneText"></div>
    <button class="f-submit" type="button" id="redrawFortune">↻ Вытянуть заново</button>
  </div>
</div>

<script>
  const introEl = document.getElementById('tarotIntro');
  const hideIntro = () => introEl && introEl.classList.add('done');
  if (introEl) {{
    introEl.addEventListener('click', hideIntro);
    setTimeout(hideIntro, 1850);
  }}

  const io = new IntersectionObserver((entries) => {{
    entries.forEach((e) => {{
      if (e.isIntersecting) {{
        e.target.classList.add('visible');
        io.unobserve(e.target);
      }}
    }});
  }}, {{ threshold: 0.05, rootMargin: '0px 0px -20px 0px' }});
  document.querySelectorAll('.reveal').forEach((el) => io.observe(el));

  const tocLinks = Array.from(document.querySelectorAll('#toc a'));
  const secEls = tocLinks.map((a) => document.getElementById(a.getAttribute('href').slice(1))).filter(Boolean);
  let lastActiveId = '';
  function updateScrollSpy() {{
    const h = document.documentElement;
    const pct = (h.scrollTop / Math.max(1, h.scrollHeight - h.clientHeight)) * 100;
    document.getElementById('pbar').style.width = pct + '%';

    let currentId = secEls.length ? secEls[0].id : '';
    const offset = 150;
    for (const el of secEls) {{
      if (el.getBoundingClientRect().top <= offset) currentId = el.id;
    }}
    if (currentId && currentId !== lastActiveId) {{
      lastActiveId = currentId;
      tocLinks.forEach((a) => {{
        const match = a.getAttribute('href') === '#' + currentId;
        a.classList.toggle('active', match);
        if (match) a.scrollIntoView({{ inline: 'center', behavior: 'smooth', block: 'nearest' }});
      }});
    }}
  }}
  window.addEventListener('scroll', updateScrollSpy, {{ passive: true }});
  updateScrollSpy();

  document.querySelectorAll('.tab-btn').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('.tab-btn').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      const f = btn.dataset.filter;
      document.querySelectorAll('.stock-col').forEach((col) => {{
        col.classList.toggle('hidden', f !== 'all' && col.dataset.market !== f);
      }});
    }});
  }});

  document.getElementById('openReport').addEventListener('click', () => document.getElementById('reportModal').classList.add('open'));
  document.getElementById('openCoffee').addEventListener('click', () => document.getElementById('coffeeModal').classList.add('open'));

  const TAROT_ARTS = {{
    sun: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><circle cx="50" cy="54" r="15" fill="rgba(196,181,253,0.18)"/><g stroke="#c4b5fd"><line x1="50" y1="22" x2="50" y2="33"/><line x1="50" y1="75" x2="50" y2="86"/><line x1="18" y1="54" x2="29" y2="54"/><line x1="71" y1="54" x2="82" y2="54"/><line x1="27" y1="31" x2="35" y2="39"/><line x1="65" y1="69" x2="73" y2="77"/><line x1="73" y1="31" x2="65" y2="39"/><line x1="35" y1="69" x2="27" y2="77"/></g><circle cx="50" cy="54" r="5" fill="#e9d5ff"/></svg>`,
    moon: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><path d="M56 32a24 24 0 1 0 18 40 20 20 0 1 1-18-40Z" fill="rgba(196,181,253,0.2)"/><circle cx="67" cy="40" r="2" fill="#e9d5ff"/><circle cx="32" cy="36" r="1.5" fill="#c4b5fd"/><circle cx="72" cy="78" r="1.5" fill="#c4b5fd"/><path d="M24 94q26-10 52 0" stroke-opacity=".55"/></svg>`,
    star: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><polygon points="50,24 56,48 80,54 56,60 50,84 44,60 20,54 44,48" fill="rgba(192,132,252,0.22)"/><circle cx="50" cy="54" r="24" stroke-dasharray="2 4" stroke-opacity=".5"/><circle cx="30" cy="32" r="1.5" fill="#e9d5ff"/><circle cx="70" cy="32" r="1.5" fill="#e9d5ff"/><circle cx="30" cy="82" r="1.5" fill="#c4b5fd"/><circle cx="70" cy="82" r="1.5" fill="#c4b5fd"/></svg>`,
    wheel: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><circle cx="50" cy="56" r="25"/><circle cx="50" cy="56" r="16" stroke-dasharray="3 3" stroke-opacity=".65"/><circle cx="50" cy="56" r="5" fill="rgba(196,181,253,0.4)"/><line x1="50" y1="31" x2="50" y2="81"/><line x1="25" y1="56" x2="75" y2="56"/><line x1="32" y1="38" x2="68" y2="74"/><line x1="68" y1="38" x2="32" y2="74"/></svg>`,
    crown: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><path d="M26 70L32 42l18 14 18-14 6 28Z" fill="rgba(196,181,253,0.2)"/><line x1="26" y1="76" x2="74" y2="76"/><circle cx="50" cy="34" r="3" fill="#e9d5ff"/><circle cx="32" cy="38" r="2" fill="#c4b5fd"/><circle cx="68" cy="38" r="2" fill="#c4b5fd"/><path d="M36 90h28" stroke-opacity=".55"/></svg>`,
    sword: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><polygon points="50,22 54,68 50,74 46,68" fill="rgba(196,181,253,0.22)"/><line x1="34" y1="70" x2="66" y2="70" stroke-width="2"/><line x1="50" y1="70" x2="50" y2="90" stroke-width="2"/><circle cx="50" cy="93" r="3" fill="#e9d5ff"/><path d="M28 42l10 8-10 8M72 42l-10 8 10 8" stroke-opacity=".5"/></svg>`,
    scales: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><line x1="50" y1="30" x2="50" y2="88"/><line x1="26" y1="42" x2="74" y2="42"/><line x1="36" y1="88" x2="64" y2="88"/><path d="M26 42l-8 22h16l-8-22Z" fill="rgba(196,181,253,0.16)"/><path d="M74 42l-8 22h16l-8-22Z" fill="rgba(196,181,253,0.16)"/><circle cx="50" cy="28" r="3" fill="#e9d5ff"/></svg>`,
    world: `<svg viewBox="0 0 100 120" fill="none" stroke="#e9d5ff" stroke-width="1.3"><path d="M18 112V46a32 32 0 0 1 64 0v66Z" stroke-opacity=".35"/><circle cx="50" cy="56" r="14" fill="rgba(192,132,252,0.22)"/><ellipse cx="50" cy="56" rx="30" ry="11" transform="rotate(-22 50 56)" stroke="#c4b5fd"/><ellipse cx="50" cy="56" rx="30" ry="11" transform="rotate(22 50 56)" stroke-opacity=".55"/><circle cx="50" cy="26" r="2" fill="#e9d5ff"/><circle cx="50" cy="86" r="2" fill="#e9d5ff"/></svg>`
  }};

  const TAROT_DECK = [
    ['0 · Шут', 'star', 'спонтанность, лёгкий старт', 'начни с чистого листа и не бойся импровизировать'],
    ['I · Маг', 'sword', 'сила воли, фокус, ресурс', 'у тебя уже есть все инструменты — действуй смело'],
    ['II · Верховная Жрица', 'moon', 'интуиция, скрытые детали', 'прислушайся к первому ощущению и не спеши раскрывать карты'],
    ['III · Императрица', 'crown', 'изобилие, уют, творчество', 'позволь себе немного гедонизма и красоты вокруг'],
    ['IV · Император', 'crown', 'структура, порядок, контроль', 'разложи всё по полочкам — дисциплина сегодня принесёт плоды'],
    ['V · Иерофант', 'scales', 'мудрость, проверенный путь', 'опирайся на опыт и не игнорируй ценный совет'],
    ['VI · Влюблённые', 'sun', 'выбор сердца, гармония', 'слушай, к чему лежит душа, а не только сухую логику'],
    ['VII · Колесница', 'sword', 'прорыв, скорость, победа', 'смело бери разгон — дорога сегодня открыта'],
    ['VIII · Сила', 'sun', 'мягкая уверенность, выдержка', 'спокойствие и обаяние сработают лучше любого давления'],
    ['IX · Отшельник', 'moon', 'тишина, глубокий поиск', 'час наедине с собой даст ответ, который не найти в суете'],
    ['X · Колесо Фортуны', 'wheel', 'удачный поворот, шанс', 'лови момент — случайное совпадение окажется неслучайным'],
    ['XI · Справедливость', 'scales', 'баланс, честный расчёт', 'взвесь факты трезво и получишь ровно то, что заслужил'],
    ['XII · Повешенный', 'moon', 'новый угол зрения, пауза', 'если что-то тормозит — посмотри на задачу с другой стороны'],
    ['XIII · Смерть', 'sword', 'обновление, смена этапа', 'отпусти то, что устарело, чтобы освободить место новому'],
    ['XIV · Умеренность', 'scales', 'алхимия, золотая середина', 'не торопи события — всё сойдётся в идеальной пропорции'],
    ['XV · Дьявол', 'wheel', 'искушение, страсть, драйв', 'контролируй свои желания, чтобы они работали на тебя'],
    ['XVI · Башня', 'sword', 'резкий инсайт, встряска', 'неожиданная новость снесёт лишнее и покажет суть'],
    ['XVII · Звезда', 'star', 'вдохновение, светлый ориентир', 'держи курс на большую цель — ты на верном пути'],
    ['XVIII · Луна', 'moon', 'сны, тайны, полутона', 'не верь первым теням — проверь факты дважды'],
    ['XIX · Солнце', 'sun', 'радость, ясность, успех', 'день заряжен теплом, удачей и отличным настроением'],
    ['XX · Суд', 'wheel', 'пробуждение, важный итог', 'пришло время подвести черту и шагнуть на уровень выше'],
    ['XXI · Мир', 'world', 'завершение цикла, триумф', 'пазл сложится целиком — позволь себе отпраздновать результат']
  ];

  function drawFortune() {{
    const pool = TAROT_DECK.slice().sort(() => Math.random() - 0.5).slice(0, 3);
    const pos = ['I · Настрой', 'II · Событие', 'III · Совет'];
    const grid = document.getElementById('tarotDrawGrid');
    grid.innerHTML = pool.map((c, idx) =>
      `<div class="flip-card" id="fc-${{idx}}"><div class="flip-inner">` +
      `<div class="flip-face flip-front">✦</div>` +
      `<div class="flip-face flip-back"><span class="fb-pos">${{pos[idx]}}</span><div class="fb-art">${{TAROT_ARTS[c[1]]}}</div><div class="fb-name">${{c[0]}}</div><div class="fb-key">${{c[2]}}</div></div>` +
      `</div></div>`
    ).join('');
    pool.forEach((_, idx) => setTimeout(() => document.getElementById('fc-' + idx)?.classList.add('flipped'), 120 + idx * 220));
    const verdicts = [
      'День складывается в сильный поток: если соединить утренний импульс со спокойной выдержкой, всё задуманное даст отличный результат.',
      'Карты намекают на удачное стечение обстоятельств — не суетись, делай ставку на свой главный козырь и лови момент.',
      'Очень гармоничный расклад: минимум лишних движений, максимум точности — к вечеру почувствуешь приятное удовлетворение от дня.',
      'Сегодня лучше доверять интуиции и действовать нестандартно — именно в смелом шаге спрятан главный бонус дня.'
    ];
    const vIdx = (pool[0][0].length + pool[1][0].length + pool[2][0].length) % verdicts.length;
    document.getElementById('fortuneText').innerHTML =
      `<div class="fortune-row"><span class="fortune-tag">I · Настрой:</span><span><b>${{pool[0][0]}}</b> — ${{pool[0][2]}}.</span></div>` +
      `<div class="fortune-row"><span class="fortune-tag">II · Событие:</span><span><b>${{pool[1][0]}}</b> — ${{pool[1][3]}}.</span></div>` +
      `<div class="fortune-row"><span class="fortune-tag">III · Совет:</span><span><b>${{pool[2][0]}}</b> — ${{pool[2][3]}}.</span></div>` +
      `<div class="fortune-verdict"><b>✦ Общий вывод:</b> ${{verdicts[vIdx]}}</div>`;
  }}

  document.getElementById('openFortune').addEventListener('click', () => {{
    document.getElementById('fortuneModal').classList.add('open');
    drawFortune();
  }});
  document.getElementById('redrawFortune').addEventListener('click', drawFortune);
  document.querySelectorAll('[data-coffee]').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('[data-coffee]').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      const k = btn.dataset.coffee;
      document.querySelectorAll('[data-coffee-panel]').forEach((p) => {{
        p.style.display = p.dataset.coffeePanel === k ? '' : 'none';
      }});
    }});
  }});
  document.querySelectorAll('[data-close]').forEach((b) => b.addEventListener('click', () => document.getElementById(b.dataset.close).classList.remove('open')));
  document.querySelectorAll('.modal-backdrop').forEach((m) => m.addEventListener('click', (e) => {{ if (e.target === m) m.classList.remove('open'); }}));

  document.getElementById('reportForm').addEventListener('submit', async (e) => {{
    e.preventDefault();
    const st = document.getElementById('rStatus');
    st.style.color = '#c4b5fd';
    st.textContent = 'Отправляю Акено...';
    try {{
      const res = await fetch('{report_path}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{
          name: document.getElementById('rName').value.trim(),
          target: document.getElementById('rTarget').value,
          details: document.getElementById('rDetails').value.trim()
        }})
      }});
      if (res.ok) {{
        st.style.color = '#4ade80';
        st.textContent = '✦ Передала Акено!';
        document.getElementById('reportForm').reset();
      }} else if (res.status === 429) {{
        st.style.color = '#fbbf24';
        st.textContent = 'Подожди пару секунд перед повторной отправкой.';
      }} else {{
        st.style.color = '#fb7185';
        st.textContent = 'Ошибка отправки (' + res.status + ').';
      }}
    }} catch (err) {{
      st.style.color = '#fb7185';
      st.textContent = 'Нет связи с сервером.';
    }}
  }});
</script>
</body>
</html>"""

    out = WEB_DIR / "index.html"
    out.write_text(page, encoding="utf-8")
    try:
        publish_to_yandex(page)
    except Exception:
        pass
    return out


def refresh_telemetry_and_publish() -> Path:
    state = _load_state()
    prev_hist = (state.get("telemetry") or {}).get("history")
    state["telemetry"] = fetch_server_telemetry(prev_hist)
    _save_state(state)
    return render_from_state(state)


def _stocks_incomplete(st_stocks: dict | None) -> bool:
    if not st_stocks or not st_stocks.get("foreign"):
        return True
    return all(x.get("price") in (None, "", "—") for x in st_stocks.get("foreign", []))


def render_web_digest(
    status_text: str,
    blocks: list[dict],
    vacancies_text: str = "",
    web_sections: list[dict] | None = None,
    stocks: dict | None = None,
    flights: list[dict] | None = None,
) -> Path:
    state = _load_state()
    now_str = datetime.now(KGD_TZ).strftime("%d.%m.%Y %H:%M")
    if status_text:
        state["status_text"] = status_text
    if blocks:
        state["blocks"] = blocks
    if vacancies_text:
        state["vacancies_text"] = vacancies_text
    if web_sections is not None:
        state["web_sections"] = web_sections
        state["news_updated_at"] = now_str
    elif "news_updated_at" not in state:
        state["news_updated_at"] = now_str
    if stocks is not None:
        state["stocks"] = stocks
        state["stocks_updated_at"] = stocks.get("updated_at", now_str)
    elif _stocks_incomplete(state.get("stocks")):
        state["stocks"] = fetch_stocks_data()
        state["stocks_updated_at"] = state["stocks"].get("updated_at", now_str)
    if flights is not None:
        state["flights"] = flights
    elif not state.get("flights"):
        state["flights"] = fetch_flights_data()
    prev_hist = (state.get("telemetry") or {}).get("history")
    state["telemetry"] = fetch_server_telemetry(prev_hist)
    _save_state(state)
    return render_from_state(state)


def refresh_stocks_and_publish() -> Path:
    state = _load_state()
    stocks = fetch_stocks_data()
    state["stocks"] = stocks
    state["stocks_updated_at"] = stocks.get("updated_at", datetime.now(KGD_TZ).strftime("%d.%m.%Y %H:%M"))
    prev_hist = (state.get("telemetry") or {}).get("history")
    state["telemetry"] = fetch_server_telemetry(prev_hist)
    _save_state(state)
    return render_from_state(state)


def refresh_news_and_publish(
    client: genai.Client,
    model: str = "gemini-3.5-flash-lite",
    status_text: str | None = None,
    vacancies_text: str | None = None,
) -> Path:
    state = _load_state()
    now_str = datetime.now(KGD_TZ).strftime("%d.%m.%Y %H:%M")
    sections = build_web_news_sections(client, model)
    state["web_sections"] = sections
    state["news_updated_at"] = now_str
    if status_text is not None:
        state["status_text"] = status_text
    if vacancies_text is not None:
        state["vacancies_text"] = vacancies_text
    if _stocks_incomplete(state.get("stocks")):
        stocks = fetch_stocks_data()
        state["stocks"] = stocks
        state["stocks_updated_at"] = stocks.get("updated_at", now_str)
    flights = fetch_flights_data()
    if flights:
        state["flights"] = flights
    prev_hist = (state.get("telemetry") or {}).get("history")
    state["telemetry"] = fetch_server_telemetry(prev_hist)
    _save_state(state)
    return render_from_state(state)


def build_newspaper(client: genai.Client, model: str = "gemini-3.5-flash-lite") -> str:
    blocks = build_newspaper_blocks(client, model)
    return "\n\n".join(b["text"] for b in blocks if b.get("text"))

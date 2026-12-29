import html
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from google import genai
from google.genai import types

SEEN_FILE = Path("/home/user/akeno-assistant/seen_jobs.json")

AIRLINE_KW = ("аэрофлот", "победа", "s7", "уральск", "utair", "азимут", "smartavia", "белавиа", "belavia", "россия", "авиа", "red wings", "nordwind", "ямал")
BANK_KW = ("банк", "сбер", "втб", "альфа", "т-банк", "тинькофф", "газпромбанк", "совкомбанк", "псб", "отп", "райффайзен", "мтс банк", "озон банк", "яндекс банк", "финтех", "росбанк")
CORP_KW = ("газпром", "яндекс", "vk", "вк ", "мтс", "мегафон", "ростелеком", "озон", "ozon", "wildberries", "росатом", "лукойл", "норникель", "северсталь", "x5", "магнит", "ржд", "роснефть")

RESUME_PROFILE = """
Кандидат: Павел Фролов, 27 лет, Системный инженер / Инженер сопровождения L2-L3 / SRE (опыт 3 года, ожидание ~160 000 ₽).
Стек: Linux (Ubuntu/Debian), Windows Server 2022 (RDP/AD/EventLog), Prometheus, Grafana, Zabbix, windows_exporter, Python, Bash, PowerShell, Docker, Docker Compose, n8n, Git, CI/CD, TCP/IP, MikroTik PBR, VPN (WireGuard/Amnezia), Jira/Confluence, 1С интеграции.
Локация: Калининград (удалёнка, гибрид или переезд в Москву / СПб / Северодвинск).
Приоритет компаний: 1) Авиакомпании (РФ и Беларусь), 2) Банки, 3) Крупные компании (Газпром и т.д.).
"""


def _fetch(url: str, timeout: int = 8) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AkenoJobMonitor/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def _clean(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html.unescape(text or "")).split())


def _hh_rss(base: str, query: str, period: int = 5, limit: int = 15) -> list[dict]:
    qs = urllib.parse.urlencode({
        "text": query,
        "search_period": period,
        "order_by": "publication_time",
        "items_on_page": limit,
    })
    try:
        raw = _fetch(f"{base}/search/vacancy/rss?{qs}")
        root = ET.fromstring(raw)
        out = []
        for it in root.findall(".//item"):
            title = _clean(it.findtext("title") or "")
            link = (it.findtext("link") or "").strip()
            desc = _clean(it.findtext("description") or "")
            comp_m = re.search(r"Вакансия компании:\s*(.+?)(?:\s+Создана:|$)", desc)
            reg_m = re.search(r"Регион:\s*(.+?)(?:\s+Предполагаемый|$)", desc)
            sal_m = re.search(r"Предполагаемый уровень месячного дохода:\s*(.+)$", desc)
            company = comp_m.group(1).strip() if comp_m else ""
            region = reg_m.group(1).strip() if reg_m else ""
            salary = sal_m.group(1).strip() if sal_m else ""
            if title and link:
                out.append({
                    "id": link.split("?")[0],
                    "title": title,
                    "company": company,
                    "region": region,
                    "salary": salary,
                    "link": link.split("?")[0],
                })
        return out
    except Exception:
        return []


def _habr_career(query: str, limit: int = 12) -> list[dict]:
    qs = urllib.parse.urlencode({"q": query, "type": "all"})
    try:
        data = json.loads(_fetch(f"https://career.habr.com/api/frontend/vacancies?{qs}"))
        out = []
        for v in data.get("list", [])[:limit]:
            href = v.get("href", "")
            link = f"https://career.habr.com{href}" if href.startswith("/") else href
            comp = (v.get("company") or {}).get("title", "")
            sal = (v.get("salary") or {}).get("formatted", "")
            locs = ", ".join(l.get("title", "") for l in (v.get("locations") or []))
            if v.get("remoteWork"):
                locs = f"Удалённо ({locs})" if locs else "Удалённо"
            if v.get("title") and link:
                out.append({
                    "id": link,
                    "title": v["title"],
                    "company": comp,
                    "region": locs,
                    "salary": sal,
                    "link": link,
                })
        return out
    except Exception:
        return []



def _fetch_hh_format(url: str) -> str:
    if "hh.ru/vacancy/" not in url and "rabota.by/vacancy/" not in url:
        return ""
    try:
        raw = _fetch(url, timeout=5)
        m = re.search(r"Формат работы[^<]*</[^>]+>[^<]*<[^>]+>([^<]+)<", raw, flags=re.I)
        if m:
            return _clean(m.group(1))
        m2 = re.search(r"(удалённ[а-яё]*|гибрид|на\s*месте\s*работодателя)", raw, flags=re.I)
        if m2:
            return _clean(m2.group(1)).lower()
    except Exception:
        pass
    return ""


def _priority_bucket(v: dict) -> tuple[int, str]:
    hay = f"{v.get('title', '')} {v.get('company', '')}".lower()
    if any(k in hay for k in AIRLINE_KW):
        return (1, "✈️ Авиация")
    if any(k in hay for k in BANK_KW):
        return (2, "🏦 Банк")
    if any(k in hay for k in CORP_KW):
        return (3, "🏢 Крупная компания")
    return (4, "💻 Прочее IT")


def _load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    try:
        return set(json.loads(SEEN_FILE.read_text()))
    except Exception:
        return set()


def _save_seen(seen: set[str]) -> None:
    SEEN_FILE.write_text(json.dumps(list(seen)[-600:]))


def find_matching_vacancies(client: genai.Client, model: str = "gemini-3.5-flash-lite", only_new: bool = True) -> str:
    raw_jobs: list[dict] = []
    raw_jobs.extend(_hh_rss("https://hh.ru", '(SRE OR DevOps OR "системный инженер" OR "инженер сопровождения" OR Linux OR Prometheus OR Grafana) AND (авиакомпания OR Аэрофлот OR Победа OR S7 OR Уральские авиалинии OR Utair OR Азимут OR Smartavia OR Белавиа OR авиа)', period=14, limit=15))
    raw_jobs.extend(_hh_rss("https://rabota.by", '(Linux OR DevOps OR SRE OR "системный инженер" OR "системный администратор") AND (Белавиа OR Belavia OR авиа OR банк)', period=14, limit=12))
    raw_jobs.extend(_hh_rss("https://hh.ru", '("инженер сопровождения" OR "системный инженер" OR SRE OR Prometheus OR Grafana OR Zabbix) AND (банк OR Сбер OR Т-Банк OR Альфа OR ВТБ OR Газпромбанк OR Совкомбанк OR ПСБ)', period=3, limit=15))
    raw_jobs.extend(_hh_rss("https://hh.ru", '("инженер сопровождения" OR "системный инженер" OR SRE OR "администратор Linux" OR Prometheus OR Grafana) AND (Газпром OR Яндекс OR VK OR МТС OR МегаФон OR Ростелеком OR Озон OR Росатом OR Лукойл)', period=3, limit=15))
    raw_jobs.extend(_habr_career("инженер сопровождения Linux", limit=10))
    raw_jobs.extend(_habr_career("SRE Prometheus Grafana", limit=10))

    seen = _load_seen() if only_new else set()
    dedup: dict[str, dict] = {}
    for v in raw_jobs:
        vid = v["id"]
        if vid in seen or vid in dedup:
            continue
        prio, tag = _priority_bucket(v)
        v["prio"] = prio
        v["tag"] = tag
        dedup[vid] = v

    candidates = sorted(dedup.values(), key=lambda x: x["prio"])[:25]
    for c in candidates[:15]:
        if not c.get("format"):
            c["format"] = _fetch_hh_format(c["link"]) or ("Удалённо" if "Удалённо" in c.get("region", "") else "не указан")
    if not candidates:
        return "Новых подходящих вакансий за сегодня пока не появилось."

    cand_lines = []
    for i, c in enumerate(candidates):
        sal = c["salary"] or "не указана"
        fmt = c.get('format') or 'не указан'
        cand_lines.append(f"{i+1}. [{c['tag']}] {c['title']} | Компания: {c['company']} | Локация: {c['region']} | Формат: {fmt} | ЗП: {sal} | {c['link']}")

    prompt = (
        f"{RESUME_PROFILE}\n"
        "Из списка ниже выбери до 6 НАИБОЛЕЕ подходящих вакансий под профиль Павла (исключи явный мусор вроде 1С-разработчика, чистого frontend/ML или нерелевантных должностей).\n"
        "Соблюдай приоритет: сначала Авиакомпании, затем Банки, затем Крупные компании.\n"
        "Пиши в стиле Акено (строго на ты, коротко и по делу, без приветствий и прощаний).\n"
        "Формат каждой позиции:\n"
        "• [Тег] Название — Компания | 📍 Город • Формат работы (и ЗП если есть) — 1 короткая строка почему подходит + ссылка\n\n"
        "КАНДИДАТЫ:\n" + "\n".join(cand_lines)
    )

    try:
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.2),
        )
        out = (resp.text or "").strip()
    except Exception:
        out = "\n".join(f"• [{c['tag']}] {c['title']} — {c['company']} ({c['region']}) {c['link']}" for c in candidates[:6])

    if only_new:
        seen.update(dedup.keys())
        _save_seen(seen)

    return "💼 Вакансии под твой стек:\n" + out if out else "Подходящих вакансий пока не найдено."

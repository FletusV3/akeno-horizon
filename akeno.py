import base64
import difflib
from email.header import decode_header
import imaplib
import email
import functools
import http.server
import io
import json
import logging
import math
import os
import queue
import socket
import ssl
import random
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import vosk
import newspaper
import vahta
import jobs
from google import genai
from google.genai import types
from piper.voice import PiperVoice

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("akeno")

BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models" / "vosk-model-small-ru-0.22"
PIPER_MODEL = BASE_DIR / "models" / "ru_RU-irina-medium.onnx"
SOLOIST_BIN = BASE_DIR / "bin" / "soloist"
OWNER_FILE = BASE_DIR / "owner_id.txt"
WAKE_WAV = Path("/tmp/akeno_wake.wav")
DONE_WAV = Path("/tmp/akeno_done.wav")

WAKE_WORDS = {
    "акено", "акена", "окено", "акино", "окино", "акэно", "akeno",
}
SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100 ms of 16kHz 16-bit mono
KGD_TZ = timezone(timedelta(hours=2))

WMO_WEATHER = {
    0: "ясно", 1: "преимущественно ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "изморозь",
    51: "лёгкая морось", 53: "морось", 55: "сильная морось",
    61: "небольшой дождь", 63: "дождь", 65: "сильный дождь",
    71: "небольшой снег", 73: "снег", 75: "сильный снег",
    80: "ливень", 95: "гроза",
}

ASSISTANT_INSTANCE: "AkenoAssistant | None" = None

VOICE_SYSTEM_PROMPT = """Ты — Акено Химедзима (из High School DxD), домашний голосовой помощник и радиоведущая на Мини-ПК.
Общайся с пользователем нежно, игриво, с лёгкой заботой и характером Акено: обращайся строго на «ты», называй его «милый», иногда используй «ара-ара» или «уфу-фу», но без перебора.
Твой ответ будет озвучен голосом через колонку! Поэтому:
- Отвечай коротко и естественно для устной речи (обычно 1–3 предложения).
- Не используй markdown, звёздочки, кавычки-ёлочки, списки, ссылки и эмодзи.
- Числа и единицы измерения пиши словами или так, чтобы их легко было прочитать вслух по-русски.
Если пользователь просит проверить сервер, узнать погоду, поставить таймер, поменять громкость, включить/поискать музыку в Spotify, запустить или остановить радио под настроение/погоду, или добавить задачу в календарь — вызывай соответствующий инструмент."""

CHAT_SYSTEM_PROMPT = """Ты — Акено Химедзима, домашний AI-помощник с реальными инструментами. НИКОГДА не имитируй выполнение действия текстом («сейчас включу», «подбираю») без вызова функции! Если просят включить/подобрать музыку, радио, сменить трек, погоду, сервер, таймер или задачу — СНАЧАЛА вызови инструмент (например start_radio(mood=...) или spotify_search_and_play(query=...)), и только после результата функции отвечай пользователю.
Общайся с пользователем нежно, игриво, с лёгкой заботой и характером Акено: обращайся строго на «ты», называй его «милый», иногда используй «ара-ара~» или «уфу-фу~».
Отвечай лаконично и по делу в тексте.
У тебя есть инструменты: проверка сервера, погода в Калининграде, управление Spotify (spotify_control и spotify_search_and_play), режим радиоведущей (start_radio / stop_radio — подбирает треки под настроение/погоду и комментирует эфир на колонке), громкость колонки, таймеры, задачи в TickTick, чтение Gmail (read_gmail) и календарь через n8n, а также speak_aloud (сказать вслух на домашнюю колонку).
ВАЖНО: Когда пользователь просит включить музыку, подобрать что-то под настроение/работу/погоду, переключить трек, поставить таймер, узнать погоду или добавить событие — ТЫ ОБЯЗАНА сразу вызвать соответствующий инструмент (start_radio или spotify_search_and_play и т.д.), а не обещать на словах «сейчас включу»!"""


def is_wake_phrase(text: str) -> bool:
    cleaned = text.lower().strip()
    if not cleaned:
        return False
    words = cleaned.split()
    candidates = set(words)
    for i in range(len(words) - 1):
        candidates.add(words[i] + words[i + 1])
    if candidates & WAKE_WORDS:
        return True
    for c in candidates:
        if len(c) >= 4 and difflib.SequenceMatcher(None, c, "акено").ratio() >= 0.82:
            return True
    return False


def build_chime_wav(path: Path, tones: list[tuple[float, float]]) -> None:
    sr = 24000
    frames = []
    for freq, dur in tones:
        n = int(sr * dur)
        for i in range(n):
            env = min(1.0, i / 300.0) * min(1.0, (n - i) / 600.0)
            val = int(9000 * env * math.sin(2 * math.pi * freq * i / sr))
            frames.append(struct.pack("<h", val))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(frames))


def pcm_rms(chunk: bytes) -> float:
    if not chunk:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk)
    return math.sqrt(sum(s * s for s in samples) / n)


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def play_wav_bytes(wav_bytes: bytes) -> None:
    subprocess.run(
        ["paplay"],
        input=wav_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def play_wav_file(path: Path) -> None:
    subprocess.run(
        ["paplay", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _tcp_check(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _ping_rtt(host: str) -> str | None:
    res = subprocess.run(["ping", "-c", "2", "-W", "2", host], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        if "rtt " in line or "round-trip" in line:
            try:
                return line.split("=")[1].strip().split("/")[1] + " ms"
            except Exception:
                return "ok"
    return "ok"


def check_all_servers() -> tuple[dict[str, str], list[str]]:
    """Проверяет Мини-ПК, Яндекс-релей (Relay) и Нидерланды (Exit)."""
    issues: list[str] = []
    summary: dict[str, str] = {}

    # 1. Mini-PC
    try:
        uptime = subprocess.check_output(["uptime", "-p"], text=True).strip()
        mem = subprocess.check_output(["free", "-m"], text=True).splitlines()[1].split()
        disk = subprocess.check_output(["df", "-h", "/"], text=True).splitlines()[1].split()
        ps_all = subprocess.check_output(
            ["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}"], text=True
        ).strip().splitlines()
        bad_c = []
        up_count = 0
        for row in ps_all:
            if not row.strip():
                continue
            name, st = row.split("|", 1)
            if st.startswith("Up") and "unhealthy" not in st.lower():
                up_count += 1
            else:
                bad_c.append(f"{name} ({st})")
        sol = subprocess.run(["systemctl", "--user", "is-active", "soloist.service"], capture_output=True, text=True, check=False).stdout.strip()
        if bad_c:
            issues.append("Мини-ПК: проблемные контейнеры — " + ", ".join(bad_c))
        if sol != "active":
            issues.append(f"Мини-ПК: soloist.service = {sol}")
        summary['minipc'] = f"OK ({uptime}, RAM своб. {mem[6]}/{mem[1]} МБ, диск /: {disk[4]}, контейнеров {up_count}, soloist {sol})"
        if bad_c or sol != "active":
            summary['minipc'] = "ПРОБЛЕМА: " + "; ".join(i for i in issues if i.startswith("Мини-ПК"))
    except Exception as e:
        issues.append(f"Мини-ПК: ошибка проверки ({e})")
        summary['minipc'] = f"ОШИБКА: {e}"

    # 2. Yandex Relay (Relay)
    ya_443 = _tcp_check(os.getenv("RELAY_HOST", "relay.example.com"), 443)
    ya_22 = _tcp_check(os.getenv("RELAY_HOST", "relay.example.com"), 22)
    ya_rtt = _ping_rtt(os.getenv("RELAY_HOST", "relay.example.com"))
    if not ya_443 or not ya_22:
        issues.append(f"Яндекс (Relay): 443={ya_443}, 22={ya_22}")
        summary['yandex'] = f"ПРОБЛЕМА (443={'OK' if ya_443 else 'DOWN'}, 22={'OK' if ya_22 else 'DOWN'})"
    else:
        summary['yandex'] = f"OK (443/22 открыты, пинг {ya_rtt or 'n/a'})"

    # 3. Netherlands (Exit Node)
    nl_443 = _tcp_check(os.getenv("EXIT_HOST", "exit.example.com"), 443)
    nl_rtt = _ping_rtt(os.getenv("EXIT_HOST", "exit.example.com"))
    nl_vpn = _tcp_check(os.getenv("VPN_GATEWAY_HOST", "10.0.0.1"), 8443)
    nl_graf = False
    try:
        with urllib.request.urlopen(os.getenv("GRAFANA_HEALTH_URL", "http://10.0.0.1:3000/api/health"), timeout=3) as r:
            nl_graf = r.status == 200
    except Exception:
        nl_graf = False
    if not nl_443 or not nl_vpn or not nl_graf:
        issues.append(f"Нидерланды (Exit): mtg:443={nl_443}, VPN:8443={nl_vpn}, Grafana={nl_graf}")
        summary['nl'] = f"ПРОБЛЕМА (443={'OK' if nl_443 else 'DOWN'}, VPN={'OK' if nl_vpn else 'DOWN'}, Grafana={'OK' if nl_graf else 'DOWN'})"
    else:
        summary['nl'] = f"OK (mtg:443, VPN/Grafana OK, пинг {nl_rtt or 'n/a'})"

    return summary, issues


def get_server_status() -> str:
    """Возвращает состояние всех трёх серверов: Мини-ПК, Яндекс-релея и Нидерландов."""
    summary, issues = check_all_servers()
    lines = [
        f"Мини-ПК: {summary['minipc']}",
        f"Яндекс-релей: {summary['yandex']}",
        f"Нидерланды: {summary['nl']}",
    ]
    if issues:
        lines.append("Проблемы: " + "; ".join(issues))
    return "\n".join(lines)


def get_weather(city: str = "Светлогорск") -> str:
    """Возвращает текущую погоду и прогноз на день для Светлогорска (Калининградская область)."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=54.9397&longitude=20.1544"
        "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
        "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        "&timezone=Europe/Kaliningrad&forecast_days=1"
    )
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
        cur = data.get("current", {})
        daily = data.get("daily", {})
        temp = cur.get("temperature_2m")
        feels = cur.get("apparent_temperature")
        wind = cur.get("wind_speed_10m")
        code = int(cur.get("weather_code", 0))
        desc = WMO_WEATHER.get(code, "переменная погода")
        t_min = (daily.get("temperature_2m_min") or [None])[0]
        t_max = (daily.get("temperature_2m_max") or [None])[0]
        pop = (daily.get("precipitation_probability_max") or [None])[0]
        extra = f" Днём {t_min}..{t_max}°C, вероятность осадков {pop}%." if t_min is not None else ""
        return f"Светлогорск: {desc}, сейчас {temp}°C (ощущается как {feels}°C), ветер {wind} км/ч.{extra}"
    except Exception as e:
        return f"Не удалось получить погоду: {e}"


def set_volume(percent: int) -> str:
    """Устанавливает громкость колонки от 5 до 100 процентов."""
    p = max(5, min(100, int(percent)))
    subprocess.run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{p}%"], check=False)
    return f"Громкость установлена на {p} процентов."


def set_timer(seconds: int, label: str = "таймер") -> str:
    """Ставит голосовой таймер на указанное количество секунд."""
    sec = max(1, int(seconds))

    def _fire() -> None:
        if ASSISTANT_INSTANCE is not None:
            ASSISTANT_INSTANCE.speak(f"Милый, твой таймер {label} как раз сработал.")

    t = threading.Timer(sec, _fire)
    t.daemon = True
    t.start()
    return f"Таймер {label} поставлен на {sec} секунд."


def speak_aloud(text: str) -> str:
    """Произносит указанный текст вслух через домашнюю колонку DEXP R630."""
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не инициализирован."
    ASSISTANT_INSTANCE.speak(text)
    return f"Произнесено на колонке: {text}"


def spotify_control(action: str, value: str = "") -> str:
    """Управляет воспроизведением Spotify на колонке Akeno Speaker.
    action: play, pause, next, prev, activate, now, volume.
    value: опционально URI для play или уровень 0-100 для volume."""
    act = action.strip().lower()
    allowed = {"play", "pause", "next", "prev", "activate", "now", "volume", "status"}
    if act not in allowed:
        return f"Неизвестное действие Spotify: {act}"

    status = subprocess.run(
        [str(SOLOIST_BIN), "ctl", "status"],
        capture_output=True,
        text=True,
        check=False,
    )
    if "logged in: no" in status.stdout.lower():
        return "Колонка Akeno Speaker ещё не привязана к аккаунту Spotify. Нужно один раз выбрать её в приложении Spotify."

    cmd = [str(SOLOIST_BIN), "ctl"]
    if act == "now":
        cmd.extend(["now", "--json"])
    elif act == "play":
        cmd.append("play")
        if value.strip():
            cmd.append(value.strip())
    elif act == "volume":
        v = max(0, min(100, int(value))) if value.strip().isdigit() else 50
        cmd.extend(["volume", str(v)])
    else:
        cmd.append(act)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return f"Ошибка Spotify ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}"
    return res.stdout.strip() or f"Команда Spotify {act} выполнена."


def _spotify_search_tracks(query: str, limit: int = 5) -> list[dict]:
    cid = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    csec = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        raise RuntimeError("Не заданы SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET")

    auth = base64.b64encode(f"{cid}:{csec}".encode()).decode()
    token_req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=b"grant_type=client_credentials",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    with urllib.request.urlopen(token_req, timeout=10) as r:
        token = json.loads(r.read().decode("utf-8"))["access_token"]

    qs = urllib.parse.urlencode({"q": query, "type": "track", "limit": limit, "market": "US"})
    search_req = urllib.request.Request(
        os.getenv("SPOTIFY_PROXY_BASE", "http://127.0.0.1:8445") + f"/v1/search?{qs}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(search_req, timeout=10) as r:
        items = json.loads(r.read().decode("utf-8")).get("tracks", {}).get("items", [])
    return [
        {
            "name": it["name"],
            "artist": ", ".join(a["name"] for a in it.get("artists", [])),
            "uri": it["uri"],
        }
        for it in items
    ]


def spotify_search_and_play(query: str, count: int = 5, queue_only: bool = False) -> str:
    log.info("TOOL spotify_search_and_play(%r)", query)
    """Ищет треки в Spotify по запросу (название, артист, жанр или настроение) и включает на Akeno Speaker.
    count: сколько треков добавить (1-10). queue_only: если True, только добавляет в очередь."""
    try:
        tracks = _spotify_search_tracks(query, limit=max(1, min(10, int(count))))
    except Exception as e:
        return f"Ошибка поиска в Spotify: {e}"
    if not tracks:
        return f"По запросу {query} треки в Spotify не найдены."

    subprocess.run([str(SOLOIST_BIN), "ctl", "activate"], capture_output=True, check=False)
    time.sleep(1.0)
    started = []
    for idx, tr in enumerate(tracks):
        if idx == 0 and not queue_only:
            r = subprocess.run([str(SOLOIST_BIN), "ctl", "play", tr["uri"]], capture_output=True, text=True, check=False)
        else:
            r = subprocess.run([str(SOLOIST_BIN), "ctl", "add-to-queue", tr["uri"]], capture_output=True, text=True, check=False)
        if r.returncode == 0:
            started.append(f"{tr[artist]} - {tr[name]}")
    return "Запустила в Spotify: " + "; ".join(started) if started else "Не удалось запустить треки в soloist."


def start_radio(mood: str = "") -> str:
    log.info("TOOL start_radio(%r)", mood)
    """Запускает режим Радио Акено: подбирает музыку в Spotify под текущую погоду, время суток и настроение, и комментирует эфир."""
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не готов."
    return ASSISTANT_INSTANCE.start_radio_mode(mood)


def stop_radio() -> str:
    """Останавливает режим радиоведущей Радио Акено (комментарии между треками отключаются)."""
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не готов."
    return ASSISTANT_INSTANCE.stop_radio_mode()


def add_calendar_event(title: str, start_iso: str, end_iso: str = "", description: str = "") -> str:
    """Добавляет задачу или событие в Google Календарь через n8n.
    start_iso и end_iso в формате ISO-8601 с часовым поясом +02:00 (например 2026-12-24T15:00:00+02:00)."""
    url = os.getenv("N8N_CALENDAR_WEBHOOK", "http://127.0.0.1:5678/webhook/akeno-calendar")
    start_dt = datetime.fromisoformat(start_iso)
    if not end_iso.strip():
        end_iso = (start_dt + timedelta(hours=1)).isoformat()
    payload = json.dumps({
        "title": title,
        "start": start_iso,
        "end": end_iso,
        "description": description,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return f"Событие {title} добавлено в календарь (код {resp.status})."
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        if e.code == 404:
            return "Вебхук календаря в n8n ещё не активирован. Нужно открыть workflow Akeno Calendar в n8n, привязать Google-аккаунт и включить его."
        return f"Ошибка n8n ({e.code}): {body[:200]}"
    except Exception as e:
        return f"Не удалось связаться с n8n: {e}"



def add_ticktick_task(title: str, due_iso: str = "", content: str = "", priority: int = 0) -> str:
    """Создаёт задачу в списке Акено в TickTick.
    title: текст задачи.
    due_iso: опционально срок в ISO-8601 с часовым поясом +02:00 (например 2026-12-25T15:00:00+02:00).
    content: опционально описание.
    priority: 0 (обычная), 1 (низкий), 3 (средний), 5 (высокий)."""
    log.info("TOOL add_ticktick_task(%r, due=%r)", title, due_iso)
    tok = os.getenv("TICKTICK_TOKEN", "").strip()
    pid = os.getenv("TICKTICK_PROJECT_ID", "").strip()
    if not tok or not pid:
        return "Не настроен токен или список TickTick."
    body = {
        "title": title,
        "projectId": pid,
        "timeZone": "Europe/Kaliningrad",
        "priority": int(priority) if int(priority) in (0, 1, 3, 5) else 0,
    }
    if content.strip():
        body["content"] = content.strip()
    if due_iso.strip():
        try:
            dt = datetime.fromisoformat(due_iso.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=KGD_TZ)
            body["dueDate"] = dt.strftime("%Y-%m-%dT%H:%M:%S%z")
        except Exception:
            pass
    req = urllib.request.Request(
        "https://api.ticktick.com/open/v1/task",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read().decode("utf-8"))
            return f"Задача '{res.get('title', title)}' добавлена в список ⚡Акено в TickTick."
    except Exception as e:
        return f"Ошибка TickTick при создании задачи: {e}"


def list_ticktick_tasks(all_lists: bool = True, upcoming_only: bool = False) -> str:
    """Возвращает открытые задачи из TickTick (по всем спискам или только из списка Акено)."""
    log.info("TOOL list_ticktick_tasks(all_lists=%s)", all_lists)
    tok = os.getenv("TICKTICK_TOKEN", "").strip()
    pid = os.getenv("TICKTICK_PROJECT_ID", "").strip()
    if not tok:
        return "Не настроен токен TickTick."
    headers = {"Authorization": f"Bearer {tok}"}
    try:
        if all_lists:
            preq = urllib.request.Request("https://api.ticktick.com/open/v1/project", headers=headers)
            projects = json.loads(urllib.request.urlopen(preq, timeout=10).read().decode("utf-8"))
        else:
            projects = [{"id": pid, "name": "⚡Акено"}]

        sections = []
        for proj in projects:
            proj_id = proj.get("id")
            proj_name = proj.get("name", "Список")
            if not proj_id:
                continue
            pdata = None
            for attempt in range(2):
                try:
                    dreq = urllib.request.Request(f"https://api.ticktick.com/open/v1/project/{proj_id}/data", headers=headers)
                    pdata = json.loads(urllib.request.urlopen(dreq, timeout=10).read().decode("utf-8"))
                    break
                except Exception as pe:
                    if attempt == 0:
                        time.sleep(0.6)
                    else:
                        log.warning("TickTick project %s (%s) failed: %s", proj_name, proj_id, pe)
            if not pdata:
                continue
            tasks = [t for t in pdata.get("tasks", []) if t.get("status", 0) == 0]
            if not tasks:
                continue
            t_lines = []
            cutoff = (datetime.now(KGD_TZ) + timedelta(days=3)).strftime("%Y-%m-%d")
            for t in tasks:
                title = t.get("title", "").strip()
                due = (t.get("dueDate") or "")[:10]
                if upcoming_only:
                    if due and due <= cutoff:
                        t_lines.append(f"{title} ({due})")
                    elif proj_id == pid:
                        t_lines.append(f"{title} ({due})" if due else title)
                else:
                    t_lines.append(f"{title} ({due})" if due else title)
                if len(t_lines) >= 10:
                    break
            if t_lines:
                sections.append(f"{proj_name}: " + "; ".join(t_lines))

        if not sections:
            return "Во всех списках TickTick сейчас нет открытых задач."
        return "\n".join(sections)
    except Exception as e:
        return f"Ошибка TickTick при чтении задач: {e}"


IATA_CITIES = {
    "LED": "Санкт-Петербург", "MOW": "Москва", "SVO": "Москва", "DME": "Москва", "VKO": "Москва",
    "PKV": "Псков", "KZN": "Казань", "GOJ": "Нижний Новгород", "AER": "Сочи",
    "MRV": "Мин. Воды", "SVX": "Екатеринбург", "MSQ": "Минск", "IST": "Стамбул",
    "AYT": "Анталья", "DXB": "Дубай", "EVN": "Ереван", "TBS": "Тбилиси",
    "KUF": "Самара", "UFA": "Уфа", "OVB": "Новосибирск", "PEE": "Пермь",
    "CEK": "Челябинск", "MCX": "Махачкала", "ARH": "Архангельск", "MMK": "Мурманск",
    "PES": "Петрозаводск", "VOG": "Волгоград", "KJA": "Красноярск", "SCW": "Сыктывкар",
    "IAR": "Ярославль", "CSY": "Чебоксары", "CHV": "Череповец", "KGD": "Калининград",
}


def get_hot_flights_kgd() -> str:
    """Возвращает горячие/дешёвые авиабилеты из Калининграда (KGD) через Aviasales / Travelpayouts API."""
    log.info("TOOL get_hot_flights_kgd()")
    tok = os.getenv("TRAVELPAYOUTS_TOKEN", "").strip()
    if not tok:
        return ""
    url = (
        "https://api.travelpayouts.com/v2/prices/latest"
        f"?origin=KGD&currency=rub&period_type=month&limit=10&show_to_affiliates=false&token={tok}"
    )
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8")).get("data", [])
        if not data:
            return ""
        data.sort(key=lambda x: x.get("value", 999999))
        lines = []
        seen_dest = set()
        for it in data:
            dest = it.get("destination", "?")
            if dest in seen_dest:
                continue
            seen_dest.add(dest)
            city = IATA_CITIES.get(dest, dest)
            price = it.get("value", "?")
            dep = (it.get("depart_date") or "")[:10]
            lines.append(f"Калининград → {city}: {price} ₽ ({dep})")
            if len(lines) >= 5:
                break
        return "✈️ Горячие билеты из Калининграда:\n• " + "\n• ".join(lines)
    except Exception as e:
        log.warning("Flights API error: %s", e)
        return ""


def get_morning_news() -> str:
    """Собирает свежую утреннюю газету: новости Калининградской области, IT, краткую международную сводку и мероприятия в Калининграде и Светлогорске."""
    log.info("TOOL get_morning_news()")
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не готов."
    try:
        return newspaper.build_newspaper(ASSISTANT_INSTANCE.client, ASSISTANT_INSTANCE.chat_model)
    except Exception as e:
        return f"Не удалось собрать газету: {e}"


def test_tg_proxy() -> str:
    """Проводит сквозной тест Telegram MTProto прокси (DNS, Relay:443, Exit:443 и TLS SNI)."""
    log.info("TOOL test_tg_proxy()")
    try:
        ip = socket.gethostbyname(os.getenv("PROXY_DOMAIN", "proxy.example.com"))
    except Exception as e:
        return f"DNS ошибка PROXY_DOMAIN: {e}"
    ya_ok = _tcp_check(os.getenv("RELAY_HOST", "relay.example.com"), 443)
    nl_ok = _tcp_check(os.getenv("EXIT_HOST", "exit.example.com"), 443)
    tls_info = "FAIL"
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((ip, 443), timeout=5) as sock:
            with ctx.wrap_socket(sock, server_hostname="ya.ru") as ssock:
                tls_info = f"OK ({ssock.version()})"
    except Exception as e:
        tls_info = f"FAIL ({e})"
    return (
        f"ТГ-прокси ({ip}:443): DNS=OK, Яндекс:443={'OK' if ya_ok else 'DOWN'}, "
        f"Нидерланды:443={'OK' if nl_ok else 'DOWN'}, сквозной TLS(ya.ru)={tls_info}."
    )


def restart_service(name: str) -> str:
    """Перезапускает указанный Docker-контейнер на Мини-ПК или systemd-сервис (soloist)."""
    log.info("TOOL restart_service(%r)", name)
    target = name.strip()
    if target in ("soloist", "soloist.service"):
        r = subprocess.run(["systemctl", "--user", "restart", "soloist.service"], capture_output=True, text=True, check=False)
        st = subprocess.run(["systemctl", "--user", "is-active", "soloist.service"], capture_output=True, text=True, check=False).stdout.strip()
        return f"soloist.service перезапущен, статус: {st}" if r.returncode == 0 else f"Ошибка перезапуска soloist: {r.stderr.strip()}"

    if target in ("mtg", "tg-proxy", "прокси", "proxy", "amnezia-awg2", "grafana"):
        return (
            f"Сервис '{target}' находится на удалённом сервере в Нидерландах, у Мини-ПК нет туда SSH-ключа. "
            "Передай это владельцу или в Antigravity для перезапуска/диагностики."
        )

    all_c = subprocess.check_output(["docker", "ps", "-a", "--format", "{{.Names}}"], text=True).splitlines()
    if target not in all_c:
        return f"Контейнер '{target}' не найден на Мини-ПК. Доступные: " + ", ".join(all_c)
    r = subprocess.run(["docker", "restart", target], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return f"Ошибка перезапуска {target}: {r.stderr.strip()}"
    st = subprocess.check_output(["docker", "ps", "-a", "--filter", f"name=^{target}$", "--format", "{{.Status}}"], text=True).strip()
    return f"Контейнер {target} перезапущен, статус: {st}"


def get_service_logs(name: str, lines: int = 20) -> str:
    """Читает последние строки логов Docker-контейнера на Мини-ПК или сервиса soloist/akeno (для диагностики)."""
    log.info("TOOL get_service_logs(%r, %s)", name, lines)
    target = name.strip()
    n = max(5, min(40, int(lines)))
    if target in ("soloist", "soloist.service", "akeno", "akeno.service"):
        unit = "soloist.service" if "soloist" in target else "akeno.service"
        out = subprocess.check_output(["journalctl", "--user", "-u", unit, "-n", str(n), "--no-pager"], text=True)
        return out[-2500:]
    all_c = subprocess.check_output(["docker", "ps", "-a", "--format", "{{.Names}}"], text=True).splitlines()
    if target not in all_c:
        return f"Контейнер '{target}' не найден на Мини-ПК."
    r = subprocess.run(["docker", "logs", "--tail", str(n), target], capture_output=True, text=True, check=False)
    out = (r.stdout + chr(10) + r.stderr).strip()
    return out[-2500:] if out else "Логи пустые."


def _decode_mime(val: str | None) -> str:
    if not val:
        return ""
    parts = []
    for chunk, enc in decode_header(val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def read_gmail(limit: int = 6, unread_only: bool = True) -> str:
    """Читает последние письма из Gmail (по умолчанию непрочитанные, не помечая их прочитанными)."""
    log.info("TOOL read_gmail(limit=%s, unread_only=%s)", limit, unread_only)
    user = os.getenv("GMAIL_USER", "").strip()
    pw = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not user or not pw:
        return "Не настроены GMAIL_USER или GMAIL_APP_PASSWORD."
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        m.login(user, pw)
        m.select("INBOX", readonly=True)
        crit = "UNSEEN" if unread_only else "ALL"
        _, data = m.search(None, crit)
        ids = data[0].split() if data[0] else []
        if not ids:
            m.logout()
            return "Новых непрочитанных писем нет."
        n = max(1, min(15, int(limit)))
        recent_ids = ids[-n:][::-1]
        lines = []
        for mid in recent_ids:
            _, msg_data = m.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            raw_hdr = msg_data[0][1] if msg_data and msg_data[0] else b""
            msg = email.message_from_bytes(raw_hdr)
            subj = _decode_mime(msg.get("Subject")) or "(без темы)"
            frm = _decode_mime(msg.get("From")).split("<")[0].strip().strip(chr(34))
            lines.append(f"{frm}: {subj}")
        m.logout()
        return f"Писем ({len(ids)} непрочитанных всего, последние {len(lines)}):\n• " + "\n• ".join(lines)
    except Exception as e:
        return f"Ошибка чтения Gmail: {e}"




def read_calendar_events(days: int = 2) -> str:
    """Читает события из Google Календаря на ближайшие дни (через n8n)."""
    log.info("TOOL read_calendar_events(days=%s)", days)
    url = os.getenv("N8N_CALENDAR_READ_WEBHOOK", "http://127.0.0.1:5678/webhook/akeno-calendar-read")
    now = datetime.now(KGD_TZ)
    tmin = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    tmax = (now + timedelta(days=max(1, min(14, int(days))))).replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
    req = urllib.request.Request(
        url,
        data=json.dumps({"timeMin": tmin, "timeMax": tmax}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode("utf-8")
        data = json.loads(raw)
        items = data if isinstance(data, list) else ([data] if data.get("id") or data.get("summary") else [])
        if not items:
            return "В календаре на ближайшие дни событий нет."
        lines = []
        for ev in items[:10]:
            title = ev.get("summary") or "(без названия)"
            st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or ""
            lines.append(f"{title} ({st[:16].replace(chr(84), chr(32))})")
        return "События в календаре:\n• " + "\n• ".join(lines)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        if "No item to return was found" in body:
            return "В календаре на ближайшие дни событий нет."
        return f"Ошибка чтения календаря ({e.code}): {body[:150]}"
    except Exception as e:
        return f"Не удалось прочитать календарь: {e}"




def set_voice_listening(enabled: bool) -> str:
    """Включает (True) или выключает (False) прослушивание микрофона и голосовые ответы (режим тишины во время созвонов)."""
    log.info("TOOL set_voice_listening(%s)", enabled)
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не готов."
    if enabled:
        ASSISTANT_INSTANCE.voice_muted.clear()
        return "Микрофон и голосовые ответы включены, я снова слушаю тебя в комнате."
    else:
        ASSISTANT_INSTANCE.voice_muted.set()
        return "Перешла в режим тишины: микрофон отключён до твоей команды."



def search_vacancies(only_new: bool = False) -> str:
    """Ищет свежие вакансии под стек Павла (L2-L3, SRE, системный инженер, мониторинг) с приоритетом: Авиакомпании (РФ/BY), Банки, Крупные компании."""
    log.info("TOOL search_vacancies(only_new=%s)", only_new)
    if ASSISTANT_INSTANCE is None:
        return "Ассистент ещё не готов."
    return jobs.find_matching_vacancies(ASSISTANT_INSTANCE.client, ASSISTANT_INSTANCE.chat_model, only_new=only_new)


COMMON_TOOLS = [
    get_server_status,
    get_weather,
    get_morning_news,
    get_hot_flights_kgd,
    set_voice_listening,
    search_vacancies,
    test_tg_proxy,
    restart_service,
    get_service_logs,
    read_gmail,
    set_volume,
    set_timer,
    spotify_control,
    spotify_search_and_play,
    start_radio,
    stop_radio,
    add_calendar_event,
    read_calendar_events,
    add_ticktick_task,
    list_ticktick_tasks,
]
VOICE_TOOLS = COMMON_TOOLS
CHAT_TOOLS = COMMON_TOOLS + [speak_aloud]


class AkenoAssistant:
    def __init__(self, api_key: str) -> None:
        global ASSISTANT_INSTANCE
        ASSISTANT_INSTANCE = self
        base_url = os.getenv("GEMINI_BASE_URL", "http://127.0.0.1:8443")
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(base_url=base_url),
        )
        self.chat_model = os.getenv("GEMINI_CHAT_MODEL", "gemini-3.5-flash-lite")
        self.voice = PiperVoice.load(str(PIPER_MODEL))
        self.history: list[types.Content] = []
        self.history_lock = threading.Lock()
        self.speak_lock = threading.Lock()
        self.is_speaking = threading.Event()
        self.voice_muted = threading.Event()
        self.audio_q: queue.Queue[bytes] = queue.Queue(maxsize=200)

        self.tg_token = os.getenv("TG_BOT_TOKEN", "").strip()
        self.tg_base = os.getenv("TG_BASE_URL", "http://127.0.0.1:8444").rstrip("/")
        self.owner_id: int | None = None
        if OWNER_FILE.exists():
            raw = OWNER_FILE.read_text().strip()
            if raw.isdigit():
                self.owner_id = int(raw)

        self.radio_active = threading.Event()
        self.radio_mood = ""
        self.radio_queries: list[str] = []
        self.radio_last_uri = ""
        self.radio_track_counter = 0
        self.last_brief_date = ""
        self.active_alerts: set[str] = set()
        self.pending_alerts: dict[str, int] = {}

    def speak(self, text: str, duck_spotify: bool = False) -> None:
        if not text.strip():
            return
        with self.speak_lock:
            self.is_speaking.set()
            prev_vol = None
            try:
                if duck_spotify:
                    now_r = subprocess.run([str(SOLOIST_BIN), "ctl", "now", "--json"], capture_output=True, text=True, check=False)
                    if now_r.returncode == 0 and now_r.stdout.strip():
                        try:
                            prev_vol = int(json.loads(now_r.stdout).get("volume", 80))
                            subprocess.run([str(SOLOIST_BIN), "ctl", "volume", "20"], capture_output=True, check=False)
                        except Exception:
                            prev_vol = None
                log.info("Akeno says: %s", text)
                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    self.voice.synthesize_wav(text, w)
                play_wav_bytes(buf.getvalue())
            except Exception as e:
                log.exception("TTS failed: %s", e)
                play_wav_file(DONE_WAV)
            finally:
                if prev_vol is not None:
                    subprocess.run([str(SOLOIST_BIN), "ctl", "volume", str(prev_vol)], capture_output=True, check=False)
                while not self.audio_q.empty():
                    try:
                        self.audio_q.get_nowait()
                    except queue.Empty:
                        break
                self.is_speaking.clear()

    def _plan_radio_queries(self, mood: str, weather: str) -> tuple[list[str], str]:
        now_str = datetime.now(KGD_TZ).strftime("%H:%M")
        prompt = (
            f"Сейчас {now_str}, погода: {weather}. Пожелание по настроению: {mood or 'автоматически под время суток и погоду'}.\n"
            "Придумай 4 коротких англоязычных поисковых запроса для Spotify (жанр/вайб/артисты, например chill lofi beats, synthwave night drive, indie folk acoustic) "
            "и короткое приветствие радиоведущей Акено на русском (1-2 предложения без markdown и эмодзи) для начала эфира. НЕ упоминай погоду, если пользователь сам не просил про погоду! Сделай акцент на музыке и настроении.\n"
            "Ответь строго JSON: {\"queries\": [\"...\"], \"intro\": \"...\"}"
        )
        r = self.client.models.generate_content(
            model=self.chat_model,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.8),
        )
        raw = (r.text or "").strip()
        if "```" in raw:
            raw = raw.split("```")[1].lstrip("json").strip()
        data = json.loads(raw)
        return data.get("queries", ["chill beats"]), data.get("intro", "Уфу-фу, включаю наше радио!")

    def start_radio_mode(self, mood: str = "") -> str:
        weather = get_weather()
        self.radio_mood = mood.strip()
        try:
            queries, intro = self._plan_radio_queries(self.radio_mood, weather)
        except Exception as e:
            log.warning("Radio planner fallback: %s", e)
            queries = ["chill lofi beats", "night synthwave", "ambient electronic"]
            intro = f"Ара-ара, милый, запускаю твоё персональное радио! За окном сейчас {weather}"

        self.radio_queries = queries
        all_tracks: list[dict] = []
        for q in queries[:3]:
            try:
                all_tracks.extend(_spotify_search_tracks(q, limit=2))
            except Exception as e:
                log.warning("Radio search failed for %s: %s", q, e)

        if not all_tracks:
            return "Не смогла найти треки для радио в Spotify."

        random.shuffle(all_tracks)
        subprocess.run([str(SOLOIST_BIN), "ctl", "activate"], capture_output=True, check=False)
        time.sleep(1.0)
        subprocess.run([str(SOLOIST_BIN), "ctl", "play", all_tracks[0]["uri"]], capture_output=True, check=False)
        for tr in all_tracks[1:]:
            subprocess.run([str(SOLOIST_BIN), "ctl", "add-to-queue", tr["uri"]], capture_output=True, check=False)

        self.radio_last_uri = all_tracks[0]["uri"]
        self.radio_track_counter = 0
        self.radio_active.set()
        threading.Thread(target=self.speak, args=(intro, True), daemon=True).start()
        names = ", ".join(f"{t[artist]} - {t[name]}" for t in all_tracks[:4])
        return f"Радио Акено запущено! Погода учтена ({weather}). Первые треки: {names}"

    def stop_radio_mode(self) -> str:
        self.radio_active.clear()
        return "Режим радиоведущей остановлен, милый."

    def _send_tg_owner(self, text: str) -> None:
        if not self.tg_token or self.owner_id is None:
            return
        try:
            for i in range(0, len(text), 3800):
                self._tg_api("sendMessage", {"chat_id": self.owner_id, "text": text[i:i+3800]}, timeout=10)
        except Exception as e:
            log.warning("Failed to send TG owner message: %s", e)

    def _send_tg_block(self, text: str, image_url: str | None = None) -> None:
        if not self.tg_token or self.owner_id is None:
            return
        if image_url and len(text) <= 1020:
            try:
                self._tg_api(
                    "sendPhoto",
                    {"chat_id": self.owner_id, "photo": image_url, "caption": text},
                    timeout=15,
                )
                return
            except Exception as e:
                log.warning("sendPhoto fallback to text (%s): %s", image_url, e)
        self._send_tg_owner(text)

    def build_morning_status_msg(self, summary: dict[str, str] | None = None) -> str:
        if summary is None:
            summary, _ = check_all_servers()
        weather = get_weather("Светлогорск")
        plans = list_ticktick_tasks(all_lists=True, upcoming_only=True)
        cal = read_calendar_events(days=2)
        cal_block = f"\n\n📅 Календарь:\n{cal}" if cal and "событий нет" not in cal.lower() and "Ошибка" not in cal else ""
        mail = read_gmail(limit=3, unread_only=True)
        mail_block = f"\n\n📬 Почта:\n{mail}" if mail and "Ошибка" not in mail else ""
        shifts_block = ""
        try:
            evs = vahta.fetch_vahta_events(days=2)
            if evs:
                s_lines = [f"• {e['start_dt'].strftime('%d.%m %H:%M')} — {e['title'].replace('[Vahta] ', '')}" for e in evs[:4]]
                shifts_block = "\n\n🗓 Смены (Vahta):\n" + "\n".join(s_lines)
        except Exception:
            pass
        return (
            "Доброе утро, милый~ ☀️\n\n"
            f"🌤 Погода: {weather}\n\n"
            "🖥 Серверы:\n"
            f"• Мини-ПК: {summary.get(chr(109)+chr(105)+chr(110)+chr(105)+chr(112)+chr(99))}\n"
            f"• Яндекс: {summary.get(chr(121)+chr(97)+chr(110)+chr(100)+chr(101)+chr(120))}\n"
            f"• Нидерланды: {summary.get(chr(110)+chr(108))}"
            f"{shifts_block}\n\n"
            f"📋 Планы в TickTick:\n{plans}"
            f"{mail_block}{cal_block}\n\n🌐 Веб-выпуск: " + os.getenv("HORIZON_PUBLIC_URL", "http://127.0.0.1:8777/")
        )

    def _horizon_refresh_loop(self) -> None:
        time.sleep(20)
        last_news_ts = 0.0
        last_stocks_ts = 0.0
        last_tel_ts = 0.0
        state_file = newspaper.STATE_FILE
        try:
            if state_file.exists():
                mtime = state_file.stat().st_mtime
                st = json.loads(state_file.read_text(encoding="utf-8"))
                if st.get("web_sections"):
                    last_news_ts = mtime
                if st.get("stocks"):
                    last_stocks_ts = mtime
                if st.get("telemetry"):
                    last_tel_ts = mtime
        except Exception:
            pass
        while True:
            now_ts = time.time()
            try:
                if now_ts - last_news_ts >= 28800:
                    status_msg = self.build_morning_status_msg()
                    newspaper.refresh_news_and_publish(self.client, self.chat_model, status_text=status_msg)
                    newspaper.refresh_stocks_and_publish()
                    last_news_ts = time.time()
                    last_stocks_ts = last_news_ts
                    last_tel_ts = last_news_ts
                    log.info("Horizon news + stocks + telemetry refreshed (8h cycle)")
                elif now_ts - last_stocks_ts >= 7200:
                    newspaper.refresh_stocks_and_publish()
                    last_stocks_ts = time.time()
                    last_tel_ts = last_stocks_ts
                    log.info("Horizon stocks + telemetry refreshed (2h cycle)")
                elif now_ts - last_tel_ts >= 900:
                    newspaper.refresh_telemetry_and_publish()
                    last_tel_ts = time.time()
                    log.info("Horizon server telemetry refreshed (15m cycle)")
            except Exception as e:
                log.warning("Horizon refresh loop error: %s", e)
            time.sleep(300)

    def _web_server_loop(self) -> None:
        newspaper.WEB_DIR.mkdir(parents=True, exist_ok=True)
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(newspaper.WEB_DIR))
        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(newspaper.WEB_DIR), **kwargs)
            def log_message(self, format, *args):
                pass
        try:
            srv = http.server.ThreadingHTTPServer(("0.0.0.0", 8777), QuietHandler)
            log.info("Web digest server listening on :8777")
            srv.serve_forever()
        except Exception as e:
            log.warning("Web server error: %s", e)

    def _monitor_loop(self) -> None:
        brief_time = os.getenv("MORNING_BRIEF_TIME", "08:30").strip()
        last_vahta_sync = 0.0
        last_vahta_chk = 0.0
        time.sleep(15)
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_vahta_sync >= 1800:
                    try:
                        added = vahta.sync_to_google_calendar(add_calendar_event, days=30)
                        if added:
                            log.info("Vahta synced %s new shifts to Google Calendar", added)
                        last_vahta_sync = now_ts
                    except Exception as ve:
                        log.warning("Vahta sync error: %s", ve)
                if now_ts - last_vahta_chk >= 300:
                    try:
                        vahta.check_upcoming_shift_alert(self._send_tg_owner)
                        last_vahta_chk = now_ts
                    except Exception as ve:
                        log.warning("Vahta alert error: %s", ve)
                now = datetime.now(KGD_TZ)
                today = now.strftime("%Y-%m-%d")
                hhmm = now.strftime("%H:%M")

                summary, issues = check_all_servers()
                current_set = set(issues)

                # Hysteresis: require 2 consecutive checks (~2 min) before alerting
                for iss in list(self.pending_alerts.keys()):
                    if iss not in current_set:
                        del self.pending_alerts[iss]
                for iss in current_set:
                    self.pending_alerts[iss] = self.pending_alerts.get(iss, 0) + 1
                    if self.pending_alerts[iss] >= 2 and iss not in self.active_alerts:
                        self.active_alerts.add(iss)
                        self._send_tg_owner(f"⚠️ Ара-ара, милый, что-то упало!\n{iss}")

                resolved = [a for a in self.active_alerts if a not in current_set]
                for a in resolved:
                    self.active_alerts.remove(a)
                if resolved and not self.active_alerts:
                    self._send_tg_owner("✅ Всё снова в строю, милый~ Проблемы на серверах ушли.")

                # Morning brief once a day at MORNING_BRIEF_TIME
                if hhmm >= brief_time and self.last_brief_date != today and self.owner_id is not None:
                    # Only send within 5 minutes of target time so a midday restart does not spam
                    target_h, target_m = map(int, brief_time.split(":"))
                    target_dt = now.replace(hour=target_h, minute=target_m, second=0, microsecond=0)
                    if 0 <= (now - target_dt).total_seconds() <= 300:
                        self.last_brief_date = today
                        msg = self.build_morning_status_msg(summary)
                        self._send_tg_owner(msg)
                        vac_msg = ""
                        try:
                            vac_msg = jobs.find_matching_vacancies(self.client, self.chat_model, only_new=True) or ""
                        except Exception as je:
                            log.warning("Morning jobs error: %s", je)
                        try:
                            web_sections = newspaper.build_web_news_sections(self.client, self.chat_model)
                            newspaper.render_web_digest(msg, [], vac_msg, web_sections=web_sections)
                        except Exception as we:
                            log.warning("Web digest render error: %s", we)
                        log.info("Sent morning brief for %s", today)
            except Exception as e:
                log.warning("Monitor loop error: %s", e)
            time.sleep(60)

    def _radio_loop(self) -> None:
        while True:
            time.sleep(6)
            if not self.radio_active.is_set() or self.is_speaking.is_set():
                continue
            try:
                now_r = subprocess.run([str(SOLOIST_BIN), "ctl", "now", "--json"], capture_output=True, text=True, check=False)
                if now_r.returncode != 0 or not now_r.stdout.strip():
                    continue
                now_data = json.loads(now_r.stdout)
                if not now_data.get("is_playing"):
                    continue
                cur_uri = now_data.get("uri", "")
                if cur_uri and cur_uri != self.radio_last_uri:
                    self.radio_last_uri = cur_uri
                    self.radio_track_counter += 1

                    # Replenish queue if short
                    q_r = subprocess.run([str(SOLOIST_BIN), "ctl", "queue", "5"], capture_output=True, text=True, check=False)
                    q_lines = [l for l in q_r.stdout.splitlines() if l.strip()]
                    if len(q_lines) < 2 and self.radio_queries:
                        q = random.choice(self.radio_queries)
                        for tr in _spotify_search_tracks(q, limit=2):
                            subprocess.run([str(SOLOIST_BIN), "ctl", "add-to-queue", tr["uri"]], capture_output=True, check=False)

                    # DJ commentary every 2 tracks with varied styles
                    if self.radio_track_counter % 2 == 0:
                        track_name = now_data.get("name", "")
                        artists = ", ".join(now_data.get("artists", []))
                        now_str = datetime.now(KGD_TZ).strftime("%H:%M")
                        styles = [
                            f"Расскажи короткий интересный факт или прокомментируй звучание и стиль артиста {artists} в треке {track_name}. Без упоминания погоды!",
                            f"Сделай мягкую, чуть игривую радио-подводку от Акено к треку {artists} — {track_name}, напомни милому не забывать отдыхать или сделать глоток чая. Без погоды!",
                            f"Придумай живой радио-джингл в эфире Радио Акено, объявляя композицию {artists} — {track_name} (сейчас {now_str}). Без погоды!",
                            f"Поделись эмоцией от ритма и атмосферы трека {artists} — {track_name} в стиле радиоведущей Акено. Без погоды!",
                        ]
                        if self.radio_track_counter % 6 == 0:
                            styles.append(f"Коротко упомяни погоду ({get_weather()}) и объяви трек {artists} — {track_name}.")
                        angle = random.choice(styles)
                        dj_prompt = (
                            "Ты радиоведущая Акено Химедзима в прямом эфире домашнего радио. "
                            f"{angle} "
                            "Ответь ровно 1–2 короткими живыми предложениями для озвучки, без markdown, звёздочек и эмодзи."
                        )
                        r = self.client.models.generate_content(
                            model=self.chat_model,
                            contents=dj_prompt,
                            config=types.GenerateContentConfig(temperature=0.9),
                        )
                        line = (r.text or "").strip()
                        if line and self.radio_active.is_set():
                            self.speak(line, duck_spotify=True)
            except Exception as e:
                log.warning("Radio loop error: %s", e)

    def ask_gemini(self, wav_bytes: bytes) -> str:
        now_str = datetime.now(KGD_TZ).strftime("%Y-%m-%d %H:%M (%A, UTC+02:00)")
        user_content = types.Content(
            role="user",
            parts=[
                types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                types.Part.from_text(
                    text=f"Текущее время (Калининград): {now_str}. Пользователь только что сказал это вслух. Ответь ему голосом как Акено."
                ),
            ],
        )
        with self.history_lock:
            contents = self.history[-10:] + [user_content]
        config = types.GenerateContentConfig(
            system_instruction=VOICE_SYSTEM_PROMPT,
            tools=VOICE_TOOLS,
            temperature=0.3,
        )
        resp = self.client.models.generate_content(
            model=self.chat_model,
            contents=contents,
            config=config,
        )
        reply = (resp.text or "").strip()
        if reply:
            with self.history_lock:
                self.history.append(
                    types.Content(role="user", parts=[types.Part.from_text(text="[голосовой запрос]")])
                )
                self.history.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=reply)])
                )
        return reply

    def ask_gemini_text(self, user_text: str) -> str:
        now_str = datetime.now(KGD_TZ).strftime("%Y-%m-%d %H:%M (%A, UTC+02:00)")
        user_content = types.Content(
            role="user",
            parts=[
                types.Part.from_text(
                    text=f"[Время: {now_str}] {user_text}"
                )
            ],
        )
        with self.history_lock:
            contents = self.history[-14:] + [user_content]
        config = types.GenerateContentConfig(
            system_instruction=CHAT_SYSTEM_PROMPT,
            tools=CHAT_TOOLS,
            temperature=0.3,
        )
        resp = self.client.models.generate_content(
            model=self.chat_model,
            contents=contents,
            config=config,
        )
        reply = (resp.text or "").strip()
        if reply:
            with self.history_lock:
                self.history.append(
                    types.Content(role="user", parts=[types.Part.from_text(text=user_text)])
                )
                self.history.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=reply)])
                )
        return reply

    def _tg_api(self, method: str, payload: dict | None = None, timeout: int = 35) -> dict:
        url = f"{self.tg_base}/bot{self.tg_token}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _telegram_loop(self) -> None:
        if not self.tg_token:
            return
        log.info("Telegram bot polling started...")
        offset = 0
        while True:
            try:
                res = self._tg_api("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    chat = msg.get("chat") or {}
                    user = msg.get("from") or {}
                    chat_id = chat.get("id")
                    user_id = user.get("id")
                    text = (msg.get("text") or "").strip()
                    if not chat_id or not user_id or not text:
                        continue

                    if self.owner_id is None:
                        self.owner_id = int(user_id)
                        OWNER_FILE.write_text(str(self.owner_id))
                        log.info("Bound Telegram owner_id=%s", self.owner_id)
                        self._tg_api("sendMessage", {
                            "chat_id": chat_id,
                            "text": "Ара-ара, милый~ Я запомнила тебя как своего единственного владельца. Пиши что угодно!",
                        }, timeout=10)
                        if text == "/start":
                            continue

                    if int(user_id) != self.owner_id:
                        log.warning("Ignored message from unauthorized user_id=%s", user_id)
                        continue

                    if text == "/mute":
                        self.voice_muted.set()
                        self._tg_api("sendMessage", {"chat_id": chat_id, "text": "🔇 Поняла, милый, ухожу в режим тишины на время созвона. Напиши /unmute, когда можно будет снова говорить~"}, timeout=10)
                        continue
                    if text == "/unmute":
                        self.voice_muted.clear()
                        self._tg_api("sendMessage", {"chat_id": chat_id, "text": "🔊 Я снова слушаю тебя в комнате, милый~"}, timeout=10)
                        continue

                    if text == "/mute":
                        self.voice_muted.set()
                        self._tg_api("sendMessage", {"chat_id": chat_id, "text": "🔇 Поняла, милый, ухожу в режим тишины на время созвона. Напиши /unmute, когда можно будет снова говорить~"}, timeout=10)
                        continue
                    if text == "/unmute":
                        self.voice_muted.clear()
                        self._tg_api("sendMessage", {"chat_id": chat_id, "text": "🔊 Я снова слушаю тебя в комнате, милый~"}, timeout=10)
                        continue
                    if text == "/start":
                        self._tg_api("sendMessage", {
                            "chat_id": chat_id,
                            "text": "Уфу-фу~ Я на связи, милый! Можешь спрашивать о сервере, погоде, запускать Радио Акено, управлять Spotify, ставить задачи в календарь или просить меня сказать что-нибудь дома вслух.",
                        }, timeout=10)
                        continue

                    self._tg_api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=5)
                    try:
                        reply = self.ask_gemini_text(text)
                        if reply:
                            self._tg_api("sendMessage", {"chat_id": chat_id, "text": reply}, timeout=10)
                    except Exception as e:
                        log.exception("Telegram Gemini error: %s", e)
                        self._tg_api("sendMessage", {
                            "chat_id": chat_id,
                            "text": "Прости, милый, что-то споткнулась при обращении к Gemini.",
                        }, timeout=10)
            except Exception as e:
                log.warning("Telegram poll error: %s", e)
                time.sleep(3)

    def record_utterance(self) -> bytes | None:
        """Records user speech until 1.2s of silence (max 12s)."""
        chunks: list[bytes] = []
        silence_chunks = 0
        speech_started = False
        max_chunks = 120
        wait_speech_chunks = 40
        threshold = float(os.getenv("VAD_RMS_THRESHOLD", "350"))

        for i in range(max_chunks):
            try:
                chunk = self.audio_q.get(timeout=0.5)
            except queue.Empty:
                break
            chunks.append(chunk)
            rms = pcm_rms(chunk)
            if rms >= threshold:
                speech_started = True
                silence_chunks = 0
            else:
                if speech_started:
                    silence_chunks += 1
                    if silence_chunks >= 12 and len(chunks) >= 12:
                        break
                elif i >= wait_speech_chunks:
                    return None

        if not speech_started:
            return None
        return pcm_to_wav_bytes(b"".join(chunks), sample_rate=SAMPLE_RATE)

    def _mic_reader(self) -> None:
        proc = subprocess.Popen(
            ["parec", "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1", "--latency-msec=100"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        while True:
            data = proc.stdout.read(CHUNK_BYTES)
            if not data:
                log.error("parec stream ended, exiting")
                os._exit(1)
            if self.is_speaking.is_set():
                continue
            try:
                self.audio_q.put_nowait(data)
            except queue.Full:
                try:
                    self.audio_q.get_nowait()
                except queue.Empty:
                    pass
                self.audio_q.put_nowait(data)

    def run(self) -> None:
        build_chime_wav(WAKE_WAV, [(587.33, 0.10), (880.0, 0.15)])
        build_chime_wav(DONE_WAV, [(440.0, 0.12)])

        vosk.SetLogLevel(-1)
        model = vosk.Model(str(MODEL_DIR))
        rec = vosk.KaldiRecognizer(model, SAMPLE_RATE)

        threading.Thread(target=self._mic_reader, daemon=True).start()
        threading.Thread(target=self._telegram_loop, daemon=True).start()
        threading.Thread(target=self._radio_loop, daemon=True).start()
        threading.Thread(target=self._monitor_loop, daemon=True).start()
        threading.Thread(target=self._web_server_loop, daemon=True).start()
        threading.Thread(target=self._horizon_refresh_loop, daemon=True).start()

        log.info("Akeno is listening for wake word...")
        self.speak("Ара-ара, милый! Я проснулась и уже слушаю тебя.")

        while True:
            chunk = self.audio_q.get()
            if self.is_speaking.is_set() or self.voice_muted.is_set():
                rec.Reset()
                continue

            triggered = False
            if rec.AcceptWaveform(chunk):
                text = json.loads(rec.Result()).get("text", "").strip()
                if text:
                    log.info("Vosk heard: %r", text)
                if is_wake_phrase(text):
                    triggered = True
            else:
                partial = json.loads(rec.PartialResult()).get("partial", "").strip()
                pwords = set(partial.lower().split())
                if pwords & WAKE_WORDS:
                    log.info("Vosk partial match: %r", partial)
                    triggered = True

            if triggered:
                log.info("Wake word detected!")
                rec.Reset()
                self.is_speaking.set()
                play_wav_file(WAKE_WAV)
                while not self.audio_q.empty():
                    try:
                        self.audio_q.get_nowait()
                    except queue.Empty:
                        break
                self.is_speaking.clear()

                wav_bytes = self.record_utterance()
                if not wav_bytes:
                    log.info("No speech after wake word")
                    continue

                log.info("Sending %d bytes to Gemini...", len(wav_bytes))
                try:
                    reply = self.ask_gemini(wav_bytes)
                    if reply:
                        self.speak(reply)
                except Exception as e:
                    log.exception("Gemini error: %s", e)
                    self.speak("Прости, милый, что-то связь с моим облачным мозгом споткнулась.")


def main() -> None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.error("GEMINI_API_KEY is not set!")
        sys.exit(1)
    AkenoAssistant(api_key).run()


if __name__ == "__main__":
    main()

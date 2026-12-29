import json
import os
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path("/home/user/akeno-assistant")
STATE_FILE = BASE_DIR / "vahta_state.json"
MSK_TZ = timezone(timedelta(hours=3))
KGD_TZ = timezone(timedelta(hours=2))


def _load_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"synced": {}, "notified": {}}


def _save_state(st: dict) -> None:
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_vahta_events(days: int = 30) -> list[dict]:
    url = os.getenv("VAHTA_ICAL_URL", "").strip()
    if not url:
        return []
    req = urllib.request.Request(url, headers={"User-Agent": "AkenoAssistant/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    raw = raw.replace("\r\n ", "").replace("\r\n", "\n")

    now = datetime.now(KGD_TZ)
    cutoff = now + timedelta(days=days)
    out = []
    for blk in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", raw, flags=re.S):
        d = {}
        for line in blk.strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                d[k.split(";")[0]] = v.replace("\\,", ",").strip()
        dt_s = d.get("DTSTART", "")
        dt_e = d.get("DTEND", "")
        uid = d.get("UID", "")
        if len(dt_s) < 15 or not uid:
            continue
        s_dt = datetime.strptime(dt_s[:15], "%Y%m%dT%H%M%S").replace(tzinfo=MSK_TZ).astimezone(KGD_TZ)
        e_dt = (
            datetime.strptime(dt_e[:15], "%Y%m%dT%H%M%S").replace(tzinfo=MSK_TZ).astimezone(KGD_TZ)
            if len(dt_e) >= 15
            else s_dt + timedelta(hours=1)
        )
        if e_dt <= s_dt:
            e_dt = s_dt + timedelta(hours=1)
        if now - timedelta(hours=1) <= s_dt <= cutoff:
            raw_sum = re.sub(r",?\s*с\s+\d{2}:\d{2}\s+до\s+\d{2}:\d{2}\s*-?\s*\d*", "", d.get("SUMMARY", "Смена")).strip()
            hm_range = f"{s_dt.strftime('%H:%M')}–{e_dt.strftime('%H:%M')} КГД"
            out.append({
                "uid": uid,
                "title": f"[Vahta] {raw_sum} ({hm_range})".strip(),
                "start": s_dt.isoformat(),
                "end": e_dt.isoformat(),
                "description": d.get("DESCRIPTION", ""),
                "start_dt": s_dt,
            })
    out.sort(key=lambda x: x["start_dt"])
    return out


def sync_to_google_calendar(add_event_fn, days: int = 30) -> int:
    events = fetch_vahta_events(days=days)
    if not events:
        return 0
    st = _load_state()
    synced = st.setdefault("synced", {})
    added = 0
    for ev in events:
        sig = f"{ev['start']}|{ev['end']}|{ev['title']}"
        if synced.get(ev["uid"]) == sig:
            continue
        res = add_event_fn(ev["title"], ev["start"], ev["end"], ev["description"])
        if "добавлено" in res.lower() or "200" in res:
            synced[ev["uid"]] = sig
            added += 1
    _save_state(st)
    return added


def check_upcoming_shift_alert(send_tg_fn) -> None:
    events = fetch_vahta_events(days=2)
    if not events:
        return
    st = _load_state()
    notified = st.setdefault("notified", {})
    now = datetime.now(KGD_TZ)
    changed = False
    for ev in events:
        mins = (ev["start_dt"] - now).total_seconds() / 60.0
        key = f"{ev['uid']}|{ev['start']}"
        if 30 <= mins <= 65 and key not in notified:
            start_hm = ev["start_dt"].strftime("%H:%M")
            end_hm = datetime.fromisoformat(ev["end"]).strftime("%H:%M")
            desc = f"\n📋 {ev['description']}" if ev.get("description") else ""
            send_tg_fn(
                f"⏰ Милый, напоминаю: примерно через {int(round(mins))} мин начинается смена!\n"
                f"• {ev['title']}\n"
                f"• Время: {start_hm}–{end_hm} (Калининград){desc}"
            )
            notified[key] = now.isoformat()
            changed = True
    if changed:
        _save_state(st)

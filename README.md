# Akeno Horizon — AI Assistant, Infrastructure Monitor & Live Web Digest

Персональный голосовой и текстовый AI-ассистент на базе **Google Gemini**, объединённый с системой мониторинга распределённой инфраструктуры, синхронизацией расписания с Google Calendar и автоматическим генератором интерактивного веб-дайджеста **Horizon**.

---

## Основные возможности

- **Голосовой и Telegram-ассистент (`akeno.py`):**
  - Offline wake-word и распознавание речи (`Vosk`) + локальный синтез речи (`Piper TTS`).
  - Интеграция с **Google Gemini API** (tool calling: проверка серверов, перезапуск контейнеров, погода, управление Spotify в режиме «радиоведущей», создание задач в TickTick, чтение Gmail, события Google Calendar через `n8n`).
  - Утренний отчёт в Telegram (погода, здоровье узлов, смены, задачи, почта, календарь) и алертинг при падении сервисов с гистерезисом.
- **Веб-дайджест Horizon (`newspaper.py`):**
  - Автоматический сбор и AI-суммаризация новостей по категориям (регион, афиша, Google/AI, IT/DevOps/Open Source, железо, GitHub Trending, авиация, игры) каждые 8 часов.
  - Биржевая сводка (MOEX + NASDAQ/NYSE/EPA) с обновлением каждые 2 часа.
  - Горячие авиабилеты (Travelpayouts API) и мониторинг вакансий (`jobs.py`).
  - **Живая телеметрия узлов и каналов** (обновление каждые 15 минут): загрузка CPU/RAM/Disk, пинг-спарклайны, сквозная проверка TLS/SNI.
  - Интерактивный UI (адаптивный дизайн под десктоп и смартфоны, векторные QR-коды для донатов, форма обратной связи с доставкой в Telegram).
- **Синхронизация смен (`vahta.py`):**
  - Парсинг iCal-ленты дежурств, пересчёт часового пояса (`Europe/Moscow` → `Europe/Kaliningrad`), дедупликация по `UID` и автоматическое создание событий в Google Calendar + напоминания в Telegram за час до смены.
- **Безопасная публикация (`publish_server.py`):**
  - Приём сгенерированной статики только внутри VPN-туннеля по токену (`X-Horizon-Token`) с атомарной записью и локальным проксированием обращений с rate limiting.

---

## Архитектура

```mermaid
flowchart LR
    A["Mini-PC (Python + Vosk + Piper + Gemini)"] -->|"POST /publish (VPN + Token)"| B["Relay VPS (nginx + publish_server.py)"]
    B -->|"HTTPS (Let's Encrypt + SNI stream)"| C["Web UI (Horizon Static Digest)"]
    A -->|"n8n Webhooks"| D["Google Calendar / Gmail / TickTick"]
    A -->|"Bot API"| E["Telegram Bot"]
    C -->|"POST /report (rate-limited)"| B
    B -->|"Bot API"| E
```

---

## Структура проекта

- `akeno.py` — ядро голосового и Telegram-ассистента, мониторинг узлов, планировщик циклов (15 мин / 2 ч / 8 ч).
- `newspaper.py` — сборщик RSS/HTML/биржевых данных, AI-редактор и генератор статического веб-дайджеста Horizon.
- `vahta.py` — парсер iCal-расписания и синхронизатор смен в Google Calendar.
- `jobs.py` — ежедневный парсинг и AI-фильтрация вакансий.
- `publish_server.py` — лёгкий HTTP-приёмник публикаций (VPN-only) и прокси-обработчик формы обратной связи.

---

## Быстрый старт

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Заполните переменные в .env своими ключами и адресами

python3 akeno.py
```

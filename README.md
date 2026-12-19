# 🤖 Multibot — помощник преподавателя для мониторинга замен

Telegram-бот, который подключает аккаунт преподавателя и берёт рутину с заменами на себя:
следит за веткой «Отмены/замены» в рабочем чате, проверяет, подходит ли заявка по предметам,
расписанию и правилам, отвечает в ветке **от имени самого преподавателя** и присылает
понятные уведомления в личный чат с ботом.

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0)
![Telethon](https://img.shields.io/badge/Telethon-MTProto-0088CC)
![SQLite](https://img.shields.io/badge/SQLite-3-003B57?logo=sqlite&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)

---

## ✨ Возможности

- **Онбординг за пару шагов.** Подключение Telegram по QR-коду, телефону и коду из чата
  (с поддержкой 2FA) и доступ к Тетрике по SMS-коду или cookie из браузера.
- **Безопасное хранение.** Сессии Telegram и доступ к Тетрике лежат в SQLite в зашифрованном
  виде (Fernet). Пароли, 2FA и SMS-коды не сохраняются и удаляются из чата.
- **10 предметов Тетрики.** Scratch 1–2 класс, Scratch 3–4 класс, Python, Python Pro,
  Блоксели/Мастер программирования, Roblox Lua, Roblox Lua Pro, Web разработка, Unity,
  3D-геймдизайн. У каждого пользователя свой набор отслеживаемых предметов.
- **Два режима доступности:**
  - по свободным окнам из расписания Тетрики пользователя;
  - по своим промежуткам в днях недели и часах.
- **Честный подбор замены.** Урок целиком помещается в свободное окно, стык в стык допустим,
  наложений нет, до начала заявки ≥ 60 минут, пакеты учитываются целиком, уже взятые уроки
  вычитаются из доступности.
- **Персональный воркер на каждого пользователя.** Читает ветку замен через сессию
  пользователя, принимает решение и отвечает в группе от его имени. Есть безопасный
  dry-run режим.
- **Гибкие уведомления.** В меню «🔔 Что присылать» можно выбрать:
  - ✅ только успешные замены или 📢 все сообщения по выбранным предметам;
  - 🕘 включить или выключить ежечасный отчёт о работе бота.
- **Включение и выключение бота.** Кнопка «⏸ Выключить бота» / «▶️ Включить бота»
  в главном меню останавливает и возобновляет мониторинг и автоответ от имени пользователя.
  При выключении уже поставленные в очередь уведомления отменяются, а настройки сохраняются.
- **Тихие часы 22:00–08:00 МСК.** Ночью бот не отправляет уведомления и не отвечает в группе:
  уведомления ждут в очереди до 08:00, а воркеры не шлют отчёты и не делают автоответы.
- **Панель администратора.** `/stats` — статистика сервиса, `/workers` — сводка по всем
  активным пользователям, `/audit` — журнал действий пользователей. Дополнительно
  администратору периодически приходит общий дайджест по всем активным воркерам.
- **Надёжная доставка.** Outbox-очередь в SQLite, дедупликация уведомлений, повторные
  попытки при временных ошибках Telegram.

---

## 🏗 Как это устроено

```mermaid
flowchart LR
    U["👤 Преподаватель"] -->|"/start, QR, SMS"| B["@TetrikaLesson_bot<br/>aiogram 3"]
    B --> DB[("SQLite<br/>пользователи · secrets · outbox<br/>audit_log")]
    B --> M["ZamenyManager"]
    M --> W["UserZamenyWorker<br/>на каждого пользователя"]
    W -->|"Telethon, сессия пользователя"| G["Рабочий чат<br/>ветка «Замены»"]
    G -->|"новая заявка"| W
    W -->|"подходит → ответ от имени<br/>пользователя"| G
    W -->|"offer / report / heartbeat"| DB
    B --> N["Notifier<br/>очередь + тихие часы"]
    DB --> N
    N -->|"личные сообщения"| U
    N -->|"отчёты и дайджест"| A["🛡 Администратор"]
```

Ключевые компоненты:

| Компонент | Назначение |
|---|---|
| `multibot/main.py` | Точка входа: aiogram-бот, диспетчер уведомлений и `ZamenyManager` |
| `multibot/handlers.py` | Команды, меню, статус, отключение аккаунтов |
| `multibot/tg_flow.py`, `multibot/tetrika_flow.py` | Подключение Telegram и Тетрики |
| `multibot/zameny_worker.py` | Воркеры мониторинга замен, адаптер расписания, админский дайджест |
| `multibot/notifier.py` | Доставка уведомлений из outbox с фильтрами и тихими часами |
| `multibot/availability_service.py` | Проверка доступности и кэш свободных окон |
| `multibot/db.py`, `multibot/crypto.py` | SQLite-схема, миграции, шифрование секретов |
| `zameny_bot.py` | Исходный рабочий бот: используется как legacy-решение для отката |
| `offer_parser.py`, `match_ksenia.py`, `availability.py`, `delivery_rules.py` | Общие правила разбора заявок, матчинга и доставки |

---

## 🚀 Быстрый старт

### Требования

- Python 3.11+ (проверено на 3.12–3.14)
- `api_id` и `api_hash` из [my.telegram.org](https://my.telegram.org) → API development tools
- Токен бота от [@BotFather](https://t.me/BotFather)
- Ключ шифрования Fernet

### Установка

**Windows (PowerShell):**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-multibot.txt
Copy-Item .env.example .env
```

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-multibot.txt
cp .env.example .env
```

Сгенерируйте ключ шифрования и впишите его в `.env`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Минимально в `.env` нужно заполнить:

```env
BOT_TOKEN=токен_от_BotFather
MULTIBOT_ENCRYPTION_KEY=fernet_ключ
API_ID=123456
API_HASH=ваш_api_hash
MULTIBOT_ADMIN_IDS=ваш_telegram_id
MULTIBOT_DB_PATH=data/multibot.sqlite3
MULTIBOT_TARGET_CHAT_ID=-100...
MULTIBOT_TARGET_TOPIC_ID=...
```

Все параметры с подробными комментариями — в [`.env.example`](.env.example).
Файл `.env` и каталог `data/` добавлены в `.gitignore` и не попадут в репозиторий.

### Запуск

```powershell
$env:PYTHONUTF8='1'
$env:PYTHONPATH='.'
.\.venv\Scripts\python.exe -m multibot.main
```

Или `.\run_multibot.ps1`. Не запускайте локальную копию с тем же `BOT_TOKEN`, пока работает
серверный бот: Telegram отдаёт обновления только одному polling-клиенту.

---

## ⚙️ Как работает мониторинг замен

1. Пользователь подключает Telegram и Тетрику через `@TetrikaLesson_bot`.
2. `ZamenyManager` раз в минуту проверяет список активных пользователей и поднимает для каждого
   персональный `UserZamenyWorker` на его зашифрованной сессии.
3. Воркер слушает ветку замен в рабочем чате. Новые заявки проходят через парсер и матчер:
   - предмет входит в выбранные пользователем;
   - время заявки полностью помещается в доступность пользователя;
   - до начала ≥ 60 минут; пакеты проверяются целиком;
   - уже взятые уроки учитываются.
4. Если заявка подходит и у пользователя включён автоответ — воркер отвечает в ветке
   сообщением с текстом ответа (`MULTIBOT_REPLY_TEXT`, при желании с деталями заявки) и
   привязкой к сообщению заявки. Если автоответ выключен, воркер работает в dry-run режиме и
   только собирает статистику.
5. Каждая заявка превращается в записи outbox:
   - пользователю — `offer` (с учётом его выбора «только успешные» / «все сообщения»);
   - администратору — `report` по каждой заявке;
   - периодически — `heartbeat` пользователю и общий дайджест администратору по всем воркерам.
6. `notifier` разбирает очередь и отправляет сообщения. Ночью (22:00–08:00 МСК) очередь ждёт
   до 08:00, а рабочие действия пропускаются.

---

## 🧪 Тесты

В проекте есть офлайн-набор проверок (без реальных запросов в Telegram и Тетрику):

```bash
python tests/test_availability.py
python tests/test_multibot.py
python tests/test_work_mode.py
python tests/test_zameny_worker.py
```

Покрываются: разбор и проверка доступности, предметы и алиасы, миграции БД, фильтрация
уведомлений, тихие часы, выбор «что присылать», логика рабочего бота, воркеры мультибота,
ежечасные отчёты и админский дайджест. Те же тесты запускаются в GitHub Actions
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

Проверка синтаксиса:

```bash
python -m compileall -q multibot tests
```

---

## 📁 Структура проекта

```text
.
├── multibot/                  # основной бот (@TetrikaLesson_bot)
│   ├── main.py                # запуск бота, notifier и ZamenyManager
│   ├── config.py              # настройки из .env
│   ├── db.py                  # SQLite: пользователи, уведомления, аудит
│   ├── crypto.py              # шифрование секретов (Fernet)
│   ├── handlers.py            # команды, меню, статус, отключение
│   ├── tg_flow.py             # вход в Telegram (QR / телефон / 2FA)
│   ├── tetrika_flow.py        # вход в Тетрику (SMS / cookie)
│   ├── tetrika.py             # API Тетрики и проверка календаря
│   ├── telegram_auth.py       # Telethon-клиент и проверка чата
│   ├── subjects.py            # канонические предметы и алиасы
│   ├── subjects_flow.py       # меню отслеживаемых предметов
│   ├── availability_flow.py   # меню «Когда искать замены»
│   ├── notify_flow.py         # меню «Что присылать»
│   ├── power_flow.py          # кнопка «Включить/Выключить бота»
│   ├── availability_service.py# проверка доступности и кэш окон
│   ├── notifier.py            # outbox-диспетчер и тихие часы
│   ├── zameny_worker.py       # воркеры мониторинга и админский дайджест
│   ├── ui.py, texts.py        # клавиатуры, статусы и тексты
│   └── states.py              # FSM-состояния
├── tests/                     # офлайн-тесты
├── .github/workflows/ci.yml   # CI: компиляция и тесты
├── availability.py            # общая логика доступности
├── delivery_rules.py          # тихие часы и получатели «всех заявок»
├── offer_parser.py            # разбор сообщений о заменах
├── match_ksenia.py            # подбор окон под заявку
├── zameny_bot.py              # legacy-бот (тестовое решение, запас для отката)
├── .env.example               # шаблон настроек
├── README_MULTIBOT.md         # подробное руководство по мультиботу
└── LICENSE                    # MIT
```

---

## 🖥 Деплой на сервер (systemd)

Пример для Linux-сервера (пути и пользователя замените на свои):

```ini
# /etc/systemd/system/multibot.service
[Unit]
Description=Multibot — zameny assistant
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=multibot
WorkingDirectory=/opt/multibot
Environment=PYTHONUTF8=1
Environment=PYTHONPATH=/opt/multibot
ExecStart=/opt/multibot/.venv/bin/python -m multibot.main
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now multibot.service
sudo systemctl status multibot.service
sudo journalctl -u multibot -n 100 -o cat
```

Особенности эксплуатации:

- В `.env` на сервере укажите абсолютный `MULTIBOT_DB_PATH` (например,
  `/opt/multibot/data/multibot.sqlite3`) и не коммитьте его.
- Каталог `data/` должен быть доступен для записи пользователю сервиса и находиться на
  постоянном диске (там же хранятся снапшоты расписания и состояние воркеров).
- Legacy-бот `zameny-bot.service` можно оставить остановленным на время работы нового
  воркера: два процесса не должны одновременно отвечать на одни и те же заявки.
- Перед обновлением делайте резервную копию `data/multibot.sqlite3`.

---

## 🔐 Безопасность

- Сессии Telegram, cookie и токены Тетрики хранятся только в зашифрованном виде; ключ
  `MULTIBOT_ENCRYPTION_KEY` — в `.env`, вне репозитория.
- Пароль 2FA, SMS-коды и cookie удаляются из чата и не пишутся в БД и логи.
- Действия пользователей фиксируются в `audit_log` (вход/отвязка, предметы, доступность,
  настройки уведомлений, запуск/остановка воркера, удаление данных).
- У каждого пользователя изолированный воркер, свой набор предметов, доступности и уведомлений.
- Сессия Telegram даёт полный доступ к аккаунту — подключайте только аккаунты, которые готовы
  использовать для этой задачи, и предупреждайте пользователей.

> ⚠️ Проект использует пользовательские сессии Telegram (MTProto). Перед публичным запуском
> проверьте соответствие правилам Telegram и применимому законодательству, подготовьте политику
> конфиденциальности и получайте явное согласие пользователей на подключение их аккаунтов.

---

## 📄 Лицензия

[MIT](LICENSE)

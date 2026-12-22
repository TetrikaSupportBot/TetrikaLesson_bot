"""Тесты мониторинга замен внутри мультибота (без сети и Telegram)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["MULTIBOT_ALL_OFFERS_USER_IDS"] = "700000001"
os.environ["MULTIBOT_ZAMENY_ENABLED"] = "1"
os.environ["MULTIBOT_TARGET_TOPIC_ID"] = "1234"
os.environ["MULTIBOT_REPLY_TEXT"] = "Могу взять"
os.environ["MULTIBOT_REPLY_WITH_DETAILS"] = "1"
os.environ["MULTIBOT_HEARTBEAT_SEC"] = "3600"
os.environ["MULTIBOT_ZAMENY_AUTO_REPLY"] = "1"
os.environ["MULTIBOT_ADMIN_IDS"] = "700000002"
os.environ["ZAMENY_STAFF_IDS"] = "700000003"

import delivery_rules as rules  # noqa: E402
from multibot.db import Database  # noqa: E402
from multibot.notifier import deliver_notification  # noqa: E402
from multibot.zameny_worker import (  # noqa: E402
    OutboxNotifier,
    UserScheduleAdapter,
    WorkerConfig,
    _WorkerZamenyBot,
    load_worker_config,
)
from offer_parser import MSK, STAFF_IDS  # noqa: E402
from zameny_bot import BotStore, IncomingJob  # noqa: E402

KS = 700000001
ADMIN = 700000002
NORMAL = 201
DAYTIME = datetime(2026, 12, 18, 12, 0, tzinfo=MSK)
NIGHT = datetime(2026, 12, 18, 23, 0, tzinfo=MSK)

tmp = Path(tempfile.mkdtemp(prefix="zw_test_"))
db_path = tmp / "multibot.sqlite3"
db = Database(db_path)


def add_user(uid: int, *, tg=True, tet=True, tracked=None) -> None:
    db.upsert_user(uid, f"u{uid}", f"U{uid}")
    if tg:
        db.set_tg_session(uid, "enc", uid, f"u{uid}", f"U{uid}")
    if tet:
        db.set_tetrika_cookie(uid, "enc", "ok")
    if tracked is not None:
        db.set_tracked_subjects(uid, tracked)


add_user(KS, tracked=None)
add_user(ADMIN, tg=True, tet=False)
add_user(NORMAL, tracked=["Python"])

# 1) состав воркеров: только пользователи с Telegram + Тетрикой
eligible = {u.tg_user_id for u in db.eligible_monitor_users()}
assert eligible == {KS, NORMAL}, eligible
print("eligible OK")


# 2) OutboxNotifier: Ксении — все заявки, админу — отчёт, обычному — по предметам
def decision(mid, status, subjects, report_text):
    return SimpleNamespace(
        message_id=mid,
        status=status,
        subjects=dict(subjects),
        report_text=report_text,
        posted_at=datetime(2026, 12, 18, 12, 0, tzinfo=MSK),
        units=[],
        flex=[],
    )


d_excl = decision(70001, "excluded", {"Web разработка": 1}, "REPORT EXCLUDED")
n_ks = OutboxNotifier(db, user_id=KS, admin_ids=(ADMIN,))
assert n_ks.enqueue_offer(d_excl) == 2
assert n_ks.enqueue_offer(d_excl) == 0  # дедупликация
row_ks = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70001:excluded'",
    (KS,),
).fetchone()
assert row_ks is not None and row_ks["kind"] == "offer" and row_ks["status"] == "pending"
row_admin = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='report:70001:excluded'",
    (ADMIN,),
).fetchone()
assert row_admin is not None and row_admin["kind"] == "report" and row_admin["body"] == "REPORT EXCLUDED"

n_norm = OutboxNotifier(db, user_id=NORMAL, admin_ids=(ADMIN,))
# по умолчанию у пользователя режим «только успешные замены»
assert db.get_user(NORMAL).notify_scope_value == "success"
assert db.get_user(NORMAL).notify_heartbeat_enabled is True
d_rej_py = decision(70005, "rejected", {"Python": 1}, "REPORT PY REJ")
assert n_norm.enqueue_offer(d_rej_py) == 1  # только отчёт админу
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70005:rejected'",
    (NORMAL,),
).fetchone() is None
assert n_norm.enqueue_offer(decision(70006, "ok", {"Python": 1}, "REPORT PY OK")) == 2
# режим «все сообщения» — присылаем и rejected
db.set_notify_scope(NORMAL, "all")
assert db.get_user(NORMAL).notify_scope_value == "all"

d_web = decision(70002, "rejected", {"Web разработка": 1}, "REPORT WEB")
assert n_norm.enqueue_offer(d_web) == 1  # только отчёт админу, обычному — нет
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70002:rejected'",
    (NORMAL,),
).fetchone() is None

d_py = decision(70003, "rejected", {"Python": 1}, "REPORT PY")
assert n_norm.enqueue_offer(d_py) == 2  # обычному + отчёт админу
row_norm = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70003:rejected'",
    (NORMAL,),
).fetchone()
assert row_norm is not None and row_norm["subject"] == "Python"

# excluded обычному не уходит, даже если предмет его
d_excl_py = decision(70004, "excluded", {"Python": 1}, "REPORT EXCL PY")
assert n_norm.enqueue_offer(d_excl_py) == 1  # только отчёт админу
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70004:excluded'",
    (NORMAL,),
).fetchone() is None

# excluded по фильтру типов не уходит даже получателю «всех заявок»
d_excl_kind = decision(70009, "excluded", {"Python": 1}, "REPORT EXCL KIND")
d_excl_kind.excluded_kinds = {"постоянная (тип выключен)": 1}
assert n_ks.enqueue_offer(d_excl_kind) == 1  # только отчёт админу
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:70009:excluded'",
    (KS,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:70009:excluded'",
    (ADMIN,),
).fetchone() is not None

# доставка: Ксении excluded уходит даже с пустым календарём; report — без фильтра
class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


fb = FakeBot()
assert asyncio.run(deliver_notification(fb, db, dict(row_ks), free_cache=None, now=DAYTIME)) == "sent"
assert fb.sent[-1][0] == KS
assert asyncio.run(deliver_notification(fb, db, dict(row_admin), free_cache=None, now=DAYTIME)) == "sent"
assert fb.sent[-1][0] == ADMIN
# доставка: при режиме success уведомление со статусом rejected фильтруется
fb_rej = FakeBot()
db.set_notify_scope(NORMAL, "success")
assert asyncio.run(deliver_notification(fb_rej, db, dict(row_norm), free_cache=None, now=DAYTIME)) == "filtered"
assert not fb_rej.sent
db.set_notify_scope(NORMAL, "all")

# доставка: актуальный фильтр типов/выплаты проверяется и перед отправкой
db.enqueue_notification(
    NORMAL,
    "TYPE FILTER OFFER",
    kind="offer",
    payload=json.dumps({
        "status": "ok",
        "subjects": ["Python"],
        "offer_kinds": ["permanent"],
        "increased_rate": False,
    }),
    dedupe_key="test:type:filter",
)
row_tf = dict(db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='test:type:filter'",
    (NORMAL,),
).fetchone())
db.set_offer_kinds(NORMAL, ["one_time"])
assert asyncio.run(deliver_notification(fb_rej, db, row_tf, free_cache=None, now=DAYTIME)) == "filtered"
assert not fb_rej.sent
db._conn.execute("UPDATE notifications SET status='pending' WHERE id=?", (row_tf["id"],))
db._conn.commit()
row_tf["status"] = "pending"
db.set_offer_kinds(NORMAL, ["one_time", "permanent"])
db.set_offer_increased_only(NORMAL, True)
assert asyncio.run(deliver_notification(fb_rej, db, row_tf, free_cache=None, now=DAYTIME)) == "filtered"
assert not fb_rej.sent
db._conn.execute("UPDATE notifications SET status='pending' WHERE id=?", (row_tf["id"],))
db._conn.commit()
row_tf["status"] = "pending"
db.set_offer_increased_only(NORMAL, False)
assert asyncio.run(deliver_notification(fb_rej, db, row_tf, free_cache=None, now=DAYTIME)) == "sent"
assert fb_rej.sent and fb_rej.sent[-1][0] == NORMAL
print("outbox OK")


# 3) UserScheduleAdapter: свежее расписание, кэш на диск, сохранение при ошибке
class FakeFreeCache:
    def __init__(self):
        self.calls = 0
        self.result = (
            {
                date(2026, 12, 21): [
                    (
                        datetime(2026, 12, 21, 15, 0, tzinfo=MSK),
                        datetime(2026, 12, 21, 21, 0, tzinfo=MSK),
                    )
                ]
            },
            None,
        )

    async def get(self, uid, *, force=False):
        assert force is True
        self.calls += 1
        return self.result


cache = FakeFreeCache()
cal_path = tmp / "calendar.json"
adapter = UserScheduleAdapter(cache, KS, cal_path, min_interval_sec=60)
assert adapter.snapshot() == {}
asyncio.run(adapter.ensure_fresh(force=True))
assert cache.calls == 1
snap = adapter.snapshot()
assert date(2026, 12, 21) in snap and snap[date(2026, 12, 21)][0][0].hour == 15
assert adapter.health()["refresh_error"] is None
assert cal_path.exists() and "2026-12-21" in cal_path.read_text(encoding="utf-8")
asyncio.run(adapter.ensure_fresh())  # в пределах интервала — без нового запроса
assert cache.calls == 1
cache.result = (None, "network down")
asyncio.run(adapter.ensure_fresh(force=True))
assert date(2026, 12, 21) in adapter.snapshot()  # старый снимок не потерян
assert "network down" in (adapter.health()["refresh_error"] or "")
adapter2 = UserScheduleAdapter(FakeFreeCache(), KS, cal_path)
assert date(2026, 12, 21) in adapter2.snapshot()  # загрузился с диска
print("schedule adapter OK")


# 4) _WorkerZamenyBot: автоответ днём, тихие часы ночью, заявки в outbox
class FakeClient:
    def __init__(self):
        self.requests = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=9001)


def make_worker_bot(now_box: list[datetime]):
    store = BotStore(tmp / "zameny_worker_test.sqlite3")
    client = FakeClient()
    cfg = WorkerConfig(
        enabled=True,
        topic_id=1234,
        reply_text="Могу взять",
        reply_with_details=True,
        auto_reply_override=True,
        heartbeat_sec=3600,
        admin_digest_sec=3600,
        schedule_refresh_sec=300,
        catch_up=True,
        scan_interval_sec=60.0,
        store_dir=tmp,
        admin_ids=(ADMIN,),
    )
    bot = _WorkerZamenyBot(
        adapter=adapter,
        db=db,
        user_id=KS,
        config=cfg,
        client=client,
        store=store,
        chat_id=-1001234567890,
        topic_id=1234,
        report_target=["me"],
        reply_text="Могу взять",
        report_all_offers=True,
        send_reports=False,
        auto_reply=True,
        reply_with_details=True,
        multibot_notifier=OutboxNotifier(db, user_id=KS, admin_ids=(ADMIN,)),
        availability_mode="schedule",
        custom_windows={},
        subject_provider=lambda: {"Python"},
        now_provider=lambda: now_box[0],
    )
    return bot, client, store


def job(mid: int, text: str) -> IncomingJob:
    return IncomingJob(
        message_id=mid,
        chat_id=-1001234567890,
        topic_id=1234,
        sender_id=next(iter(STAFF_IDS)),
        reply_to=None,
        text=text,
        message_date=datetime(2026, 12, 21, 12, 0, tzinfo=MSK),
        handler_wall=0.0,
        handler_mono=0.0,
        delivery_lag_ms=0.0,
    )


text = "Замена\n21.12.2026 Python 17:00-18:00 (60 минут)"
now_box = [DAYTIME]
asyncio.run(adapter.ensure_fresh(force=True))
bot, client, store = make_worker_bot(now_box)
res = asyncio.run(bot.process_job(job(11001, text)))
assert res.status == "ok", res.status
assert res.reply_sent is True and len(client.requests) == 1
assert db._conn.execute(
    "SELECT status FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:11001:ok'",
    (KS,),
).fetchone()["status"] == "pending"
assert db._conn.execute(
    "SELECT status FROM notifications WHERE tg_user_id=? AND dedupe_key='report:11001:ok'",
    (ADMIN,),
).fetchone() is not None
assert len(store.reservations()) == 1

# ночью: в группу не отвечаем, но заявки в outbox ставим (уйдут в 08:00)
now_box[0] = NIGHT
res2 = asyncio.run(bot.process_job(job(11002, "Замена\n21.12.2026 Python 18:00-19:00 (60 минут)")))
assert res2.status == "ok", res2.status
assert res2.reply_sent is False and "тихие часы" in (res2.reply_error or "")
assert len(client.requests) == 1  # нового ответа в группу нет
assert len(store.reservations()) == 1
night_rows = db._conn.execute(
    "SELECT * FROM notifications WHERE dedupe_key IN ('offer:11002:ok','report:11002:ok') ORDER BY id"
).fetchall()
assert len(night_rows) == 2, [dict(r) for r in night_rows]
fb2 = FakeBot()
for row in night_rows:
    assert asyncio.run(deliver_notification(fb2, db, dict(row), free_cache=None, now=NIGHT)) == "pending"
assert not fb2.sent
for row in night_rows:
    assert asyncio.run(deliver_notification(fb2, db, dict(row), free_cache=None, now=DAYTIME)) == "sent"
assert {t for t, _ in fb2.sent} == {KS, ADMIN}
print("worker bot OK")

# 4b) фильтр типов из БД: и автоответ, и уведомления; меняется на лету
now_box[0] = DAYTIME
db.set_offer_kinds(KS, ["permanent"])
db.set_offer_increased_only(KS, False)
res3 = asyncio.run(bot.process_job(job(11003, "Замена\n21.12.2026 Python 20:00-21:00 (60 минут)")))
assert res3.status == "excluded", res3.report_text
assert not res3.reply_sent
# получатель «всех заявок» тоже не получает offer, отсеянный его фильтром типов
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:11003:excluded'",
    (KS,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE dedupe_key='report:11003:excluded'",
).fetchone() is not None

db.set_offer_kinds(KS, ["one_time"])
db.set_offer_increased_only(KS, True)
res4 = asyncio.run(bot.process_job(job(11004, "Замена\n21.12.2026 Python 19:00-20:00 (60 минут)")))
assert res4.status == "excluded", res4.report_text
assert not res4.reply_sent
assert "без повыш. выплаты" in res4.report_text

rows_before = len(client.requests)
res5 = asyncio.run(bot.process_job(job(
    11005,
    "СРОЧНАЯ ЗАМЕНА\nПОВЫШЕННАЯ ВЫПЛАТА\n21.12.2026 Python 20:00-21:00 (60 минут)",
)))
assert res5.status == "ok" and res5.reply_sent, res5.report_text
assert len(client.requests) == rows_before + 1
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:11005:ok'",
    (KS,),
).fetchone() is not None
db.set_offer_kinds(KS, ["one_time", "permanent"])
db.set_offer_increased_only(KS, False)
print("worker kind filter OK")

# 5) конфиг из env
cfg = load_worker_config(SimpleNamespace(db_path=db_path, admin_ids=(ADMIN,)))
assert cfg.enabled and cfg.topic_id == 1234 and cfg.reply_text == "Могу взять"
assert cfg.auto_reply_override is True and cfg.admin_ids == (ADMIN,)
print("worker config OK")

# 6) селектор «что присылать»: UI, БД, ежечасные отчёты и сводка админу
from cryptography.fernet import Fernet  # noqa: E402
from multibot.crypto import SecretBox  # noqa: E402
from multibot.ui import notify_kb, notify_menu_text, status_text  # noqa: E402
from multibot.zameny_worker import ZamenyManager  # noqa: E402

assert db.get_user(NORMAL).notify_scope_value == "all"  # выставлено выше в тесте
db.set_notify_scope(NORMAL, "success")
assert db.get_user(NORMAL).notify_scope_value == "success"
db.set_notify_heartbeat(NORMAL, False)
assert db.get_user(NORMAL).notify_heartbeat_enabled is False
db.set_notify_heartbeat(NORMAL, True)
assert db.get_user(NORMAL).notify_heartbeat_enabled is True
text_menu = notify_menu_text(db.get_user(NORMAL))
assert "Только успешные замены" in text_menu and "Ежечасный отчёт" in text_menu
status_txt = status_text(db.get_user(NORMAL))
assert "Ежечасный отчёт: включён" in status_txt and "только успешные замены" in status_txt
data_buttons = [
    b.callback_data for row in notify_kb(db.get_user(NORMAL)).inline_keyboard for b in row
]
assert "notif_scope:success" in data_buttons and "notif_scope:all" in data_buttons
assert "notif_heartbeat:off" in data_buttons
db.audit(NORMAL, "notify_scope_updated", "success")
db.audit(NORMAL, "notify_heartbeat_updated", "on")
audit_actions = [r["action"] for r in db.recent_audit(5)]
assert "notify_scope_updated" in audit_actions and "notify_heartbeat_updated" in audit_actions
print("notify selector OK")

# админская сводка по всем активным пользователям
fake_settings = SimpleNamespace(
    db_path=db_path,
    admin_ids=(ADMIN,),
    target_chat_id=-1001234567890,
    calendar_url="https://example.invalid",
    calendar_timeout=5.0,
)
fake_box = SecretBox(Fernet.generate_key().decode())
manager = ZamenyManager(fake_settings, db, fake_box)
digest = asyncio.run(manager.build_digest())
assert "Отчёт о работе мультибота" in digest
assert "Пользователей с Telegram + Тетрикой: 2" in digest
assert str(KS) in digest or "U" in digest
asyncio.run(manager._send_digest())
row_digest = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND kind='report' ORDER BY id DESC LIMIT 1",
    (ADMIN,),
).fetchone()
assert row_digest is not None and "Отчёт о работе мультибота" in row_digest["body"]
assert row_digest["dedupe_key"].startswith("admin_digest:")
print("admin digest OK")

# 7) главный переключатель «Включить/Выключить бота»
from multibot.ui import main_menu_kb as _main_menu_kb  # noqa: E402

assert db.get_user(NORMAL).bot_enabled_value is True
assert db.get_user(KS).bot_enabled_value is True
active_ids = {u.tg_user_id for u in db.active_monitor_users()}
assert {KS, NORMAL} <= active_ids, active_ids

# выключаем бота обычному пользователю
db.set_bot_enabled(NORMAL, False)
u_off = db.get_user(NORMAL)
assert u_off.bot_enabled_value is False
assert "Бот: ⏸ выключен" in status_text(u_off)
off_buttons = [b.callback_data for row in _main_menu_kb(u_off).inline_keyboard for b in row]
assert "bot_toggle" in off_buttons
assert any(
    "Включить бота" in (b.text or "") and b.callback_data == "bot_toggle"
    for row in _main_menu_kb(u_off).inline_keyboard for b in row
)
assert {u.tg_user_id for u in db.active_monitor_users()} == {KS}
assert NORMAL in {u.tg_user_id for u in db.eligible_monitor_users()}

# выключенному боту не ставятся заявки и отчёты
n_off = OutboxNotifier(db, user_id=NORMAL, admin_ids=(ADMIN,))
assert n_off.enqueue_offer(decision(70900, "ok", {"Python": 1}, "OFFER DISABLED")) == 0
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE dedupe_key IN ('offer:70900:ok', 'report:70900:ok')"
).fetchone() is None

# pending-уведомления выключенного пользователя отменяются
assert db.enqueue_notification(
    NORMAL, "PENDING OFFER", kind="offer", dedupe_key="test:off:1"
)
assert db.enqueue_notification(
    NORMAL, "PENDING HEARTBEAT", kind="heartbeat", dedupe_key="test:off:2"
)
assert db.enqueue_notification(
    NORMAL, "PENDING ADMIN REPORT", kind="report", dedupe_key="test:off:3"
)
cancelled_n = db.cancel_pending_notifications(NORMAL)
assert cancelled_n >= 2, cancelled_n
rows_off = {
    r["dedupe_key"]: r
    for r in db._conn.execute(
        "SELECT dedupe_key, status, error FROM notifications "
        "WHERE tg_user_id=? AND dedupe_key LIKE 'test:off:%'",
        (NORMAL,),
    ).fetchall()
}
assert rows_off["test:off:1"]["status"] == "filtered"
assert rows_off["test:off:2"]["status"] == "filtered"
assert rows_off["test:off:3"]["status"] == "pending"  # отчёты админу/типа report не трогаем

# доставка не отправит pending выключенному пользователю
assert db.enqueue_notification(
    NORMAL, "LATE OFFER", kind="offer", dedupe_key="test:off:late"
)
late_row = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='test:off:late'",
    (NORMAL,),
).fetchone()
fb_off = FakeBot()
assert asyncio.run(
    deliver_notification(fb_off, db, dict(late_row), free_cache=None, now=DAYTIME)
) == "filtered"
assert not fb_off.sent
late_row = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='test:off:late'",
    (NORMAL,),
).fetchone()
assert "бот выключен" in (late_row["error"] or "")

# сводка админу показывает выключенного пользователя
digest_off = asyncio.run(manager.build_digest())
assert "бот выключен пользователем" in digest_off
assert "выключен пользователем: 1" in digest_off
manager_stats = db.stats()
assert manager_stats["bot_disabled"] == 1 and manager_stats["bot_enabled"] == 2

# включаем обратно
db.set_bot_enabled(NORMAL, True)
u_on = db.get_user(NORMAL)
assert u_on.bot_enabled_value is True
assert "Бот: ✅ включён" in status_text(u_on)
assert any(
    "Выключить бота" in (b.text or "") and b.callback_data == "bot_toggle"
    for row in _main_menu_kb(u_on).inline_keyboard for b in row
)
assert {u.tg_user_id for u in db.active_monitor_users()} == {KS, NORMAL}
print("bot toggle OK")

store.close()
db.close()
shutil.rmtree(tmp, ignore_errors=True)
print("ALL WORKER TESTS OK")

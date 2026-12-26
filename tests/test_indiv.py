"""Тесты индивидуальных замен (тема «Индивидуальные занятия»)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["MULTIBOT_TARGET_TOPIC_ID"] = "1234"
os.environ["MULTIBOT_INDIV_TOPIC_ID"] = "5678"
os.environ["ZAMENY_STAFF_IDS"] = "700000003"
os.environ["MULTIBOT_ALL_OFFERS_USER_IDS"] = "700000001"
os.environ["MULTIBOT_REPLY_TEXT"] = "Могу взять"
os.environ["MULTIBOT_REPLY_WITH_DETAILS"] = "1"
os.environ["MULTIBOT_ZAMENY_AUTO_REPLY"] = "1"
os.environ["MULTIBOT_ADMIN_IDS"] = "700000002"

from match_ksenia import build_units  # noqa: E402
from multibot.db import Database  # noqa: E402
from multibot.notifier import deliver_notification  # noqa: E402
from multibot.texts import HELP_TEXT, START_TEXT  # noqa: E402
from multibot.ui import notify_kb, notify_menu_text  # noqa: E402
from multibot.zameny_worker import (  # noqa: E402
    OutboxNotifier,
    WorkerConfig,
    _WorkerZamenyBot,
    load_worker_config,
)
from offer_parser import (  # noqa: E402
    INDIV_TOPIC_ID,
    MSK,
    is_offer_message,
    parse_message,
)
from offer_slots import SlotSpec  # noqa: E402
from zameny_bot import (  # noqa: E402
    BotStore,
    IncomingJob,
    evaluate_message,
)

assert INDIV_TOPIC_ID == 5678, INDIV_TOPIC_ID
KS = 700000001
ADMIN = 700000002
STAFF = 700000003
TEACHER = 555001
MAIN_TOPIC = 1234
INDIV_TOPIC = 5678
CHAT = -1001234567890
DAYTIME = datetime(2026, 12, 27, 10, 0, tzinfo=MSK)

# 1) Парсер: 10 примеров индивидуальных заявок + 49496
S1 = (
    "Ищу педагога для 2 индивов по 30 мин. Луа переустановка роблокса + м1у3. "
    "Индив нужен 28.12 в 08:00 по мск"
)
S2 = (
    "Нужен педагог на сегодня 20:00 2 индива по 30 мин Скретч 3-4 кл "
    "Темы М4Г22 и М4Г23"
)
S3 = (
    "Ищу преподавателя, Разработка игр на Unity 3 индива по 30 минут "
    "М1Г1 + установочный урок, М1Г2 Сегодня с 13:00 до 14:30"
)
S4 = (
    "Нужен индив тариф 1 индив на 60 минут Программирование на языке Lua "
    "М1Г2 Сегодня 25.12 в 10:00 по мск или 11:00 по мск"
)
S5 = (
    "Нужен индив дозапись 3 индива по 30 минут (1,5 часа) Мастер программирования "
    "м1г1; м1г2; м1г3 Сегодня 24.12 в 19:00 по мск"
)
S6 = (
    "Нужен педагог на сегодня (любое время до 19:00 закончить) Либо ПН или ВТ "
    "17:00 или 17:30 3 урока по 30 минут"
)
S7 = (
    "Нужен индив дозапись 2 по 30 минут(1час) Scratch Темы: м1у2 и м1у3\n"
    "Время: 18.12 пт в 20:30 -21:00 по мск"
)
S8 = (
    "Добрый день! Нужен индив тариф 3 индива по 60 минут Мастер программирования "
    "Темы: М2Г10, М2Г11 и М2Г12 Время: 16.12, 17.12, 18.12 с 18:00 или с 18:30 "
    "по одному индиву в день"
)
S9 = (
    "Ищу педагога для индива на 30 мин по луа, тема м3у16. Завтра в 16:00 по мск, "
    "либо 15 декабря в 09:00 или 09:30 по мск"
)
S10 = "Нужен педагог на 2 индива по 30 минут Python сегодня в 16:00 или 17:00"
S49496 = (
    "ужен индив дозапись 30 мин. Scratch. Тема:М1У1 Слоты: "
    "05.12.2026 в 10:00, 06.12.2026 в 09:30."
)


def slots_of(text: str, posted: datetime, mid: int = 1):
    return parse_message(text, posted, message_id=mid)


# #1: 2×30 последовательно 28.12 08:00
r1 = slots_of(S1, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r1.is_indiv and len(r1.slots) == 2, r1.slots
assert r1.message_subject == "Roblox Lua"
assert [(s.date.isoformat(), s.start.isoformat(), s.start.isoformat()) for s in r1.slots] == [
    ("2026-12-28", "08:00:00", "08:00:00"),
    ("2026-12-28", "08:30:00", "08:30:00"),
]
assert r1.slots[0].option_id == r1.slots[1].option_id
assert [len(u) for u in build_units(r1.slots)] == [2]

# #2: сегодня 20:00, 2×30, Scratch 3-4
r2 = slots_of(S2, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r2.is_indiv and len(r2.slots) == 2
assert r2.message_subject == "Scratch 3-4 класс"
assert [s.start.isoformat() for s in r2.slots] == ["20:00:00", "20:30:00"]
assert r2.slots[0].date.isoformat() == "2026-12-25"

# #3: 3×30 13:00–14:30 Unity
r3 = slots_of(S3, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r3.is_indiv and len(r3.slots) == 3
assert r3.message_subject == "Unity"
assert [s.start.isoformat() for s in r3.slots] == ["13:00:00", "13:30:00", "14:00:00"]
assert [s.end.isoformat() for s in r3.slots] == ["13:30:00", "14:00:00", "14:30:00"]
assert len({s.option_id for s in r3.slots}) == 1

# #4: 60 мин, альтернативы 10:00 / 11:00
r4 = slots_of(S4, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r4.is_indiv and len(r4.slots) == 2
assert [s.start.isoformat() for s in r4.slots] == ["10:00:00", "11:00:00"]
assert all(s.duration_min == 60 for s in r4.slots)
assert len({s.option_id for s in r4.slots}) == 2
assert [len(u) for u in build_units(r4.slots)] == [1, 1]

# #5: 3×30 19:00
r5 = slots_of(S5, datetime(2026, 12, 24, 10, 0, tzinfo=MSK))
assert r5.is_indiv and len(r5.slots) == 3
assert [s.start.isoformat() for s in r5.slots] == ["19:00:00", "19:30:00", "20:00:00"]
assert r5.message_subject == "Блоксели/Мастер программирования"

# #6: flex до 19:00 на 90 мин + варианты ПН/ВТ × 17:00/17:30
r6 = slots_of(S6, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r6.is_indiv and len(r6.slots) == 12, len(r6.slots)
assert len(r6.flexible) == 1
f6 = r6.flexible[0]
assert f6["reason"] == "time_window" and f6["duration_min"] == 90
assert f6["finish_before"] == "19:00:00" and f6["date"] == "2026-12-25"
assert len({s.option_id for s in r6.slots}) == 4
assert sorted({len(u) for u in build_units(r6.slots)}) == [3]

# #7: противоречие «2 по 30 минут» и диапазон 20:30–21:00 → 2 слота от старта + warning
r7 = slots_of(S7, datetime(2026, 12, 17, 10, 0, tzinfo=MSK))
assert r7.is_indiv and len(r7.slots) == 2
assert [s.start.isoformat() for s in r7.slots] == ["20:30:00", "21:00:00"]
assert all(s.duration_min == 30 for s in r7.slots)
assert any("package_range_mismatch:60!=30" in w for w in r7.slots[0].warnings)

# #8: 3 даты × 3×60, времена 18:00/18:30 → 8 вариантов × 3 слота
r8 = slots_of(S8, datetime(2026, 12, 15, 10, 0, tzinfo=MSK))
assert r8.is_indiv and len(r8.slots) == 24, len(r8.slots)
options8: dict[str, list] = {}
for s in r8.slots:
    options8.setdefault(str(s.option_id), []).append(s)
assert len(options8) == 8
for opt_slots in options8.values():
    assert [s.date.isoformat() for s in opt_slots] == [
        "2026-12-16", "2026-12-17", "2026-12-18",
    ]
    assert all(s.duration_min == 60 for s in opt_slots)
    assert all(s.start.hour in (18,) and s.start.minute in (0, 30) for s in opt_slots)
assert sorted(len(u) for u in build_units(r8.slots)) == [3] * 8

# #9: альтернативы 15.12 16:00 / 09:00 / 09:30, 30 мин
r9 = slots_of(S9, datetime(2026, 12, 14, 10, 0, tzinfo=MSK))
assert r9.is_indiv and len(r9.slots) == 3
assert [(s.date.isoformat(), s.start.isoformat()) for s in r9.slots] == [
    ("2026-12-15", "16:00:00"),
    ("2026-12-15", "09:00:00"),
    ("2026-12-15", "09:30:00"),
]
assert all(s.duration_min == 30 for s in r9.slots)
assert len({s.option_id for s in r9.slots}) == 3

# #10: 2 индива × 2 варианта времени (16:00/17:00)
r10 = slots_of(S10, datetime(2026, 12, 25, 10, 0, tzinfo=MSK))
assert r10.is_indiv and len(r10.slots) == 4
assert [s.start.isoformat() for s in r10.slots] == [
    "16:00:00", "16:30:00", "17:00:00", "17:30:00",
]
assert sorted(len(u) for u in build_units(r10.slots)) == [2, 2]

# 49496: 2 альтернативных слота по 30 мин
r49 = slots_of(S49496, datetime(2026, 12, 4, 10, 0, tzinfo=MSK), mid=49496)
assert r49.is_indiv and len(r49.slots) == 2, r49.slots
assert [(s.date.isoformat(), s.start.isoformat(), s.duration_min) for s in r49.slots] == [
    ("2026-12-05", "10:00:00", 30),
    ("2026-12-06", "09:30:00", 30),
]
assert len({s.option_id for s in r49.slots}) == 2
print("indiv parser OK")

# 2) is_offer_message: в теме 5678 преподаватель не обязан быть staff; в 1234 — обязан
assert is_offer_message(S1, sender_id=TEACHER, reply_to=INDIV_TOPIC)
assert is_offer_message(S1, sender_id=TEACHER, topic_id=INDIV_TOPIC)
assert is_offer_message(S49496, sender_id=TEACHER, reply_to=INDIV_TOPIC)
main_offer = "Нужен педагог 20.12.2026 Python 17:00-18:00 (60 минут)"
assert is_offer_message(main_offer, sender_id=STAFF, reply_to=MAIN_TOPIC)
assert not is_offer_message(main_offer, sender_id=TEACHER, reply_to=MAIN_TOPIC)
assert not is_offer_message(main_offer, sender_id=TEACHER, topic_id=MAIN_TOPIC)
for chatter in ("Слоты открыл", "Можем с 20 до 21 поставить?", "Могу", "Открыл"):
    assert not is_offer_message(chatter, sender_id=TEACHER, reply_to=INDIV_TOPIC), chatter
print("indiv offer detection OK")

# 3) evaluate_message: is_indiv, проверка пакета целиком, пустые слоты
free_28 = {datetime(2026, 12, 28, tzinfo=MSK).date(): [
    (datetime(2026, 12, 28, 8, 0, tzinfo=MSK), datetime(2026, 12, 28, 9, 0, tzinfo=MSK)),
]}
spec_ok = SlotSpec(
    slot_id=1,
    title="",
    source="schedule",
    free_by_day=free_28,
    allowed_kinds=("one_time", "permanent"),
    increased_only=False,
)
d_ok = evaluate_message(
    text=S1,
    posted_at=datetime(2026, 12, 27, 10, 0, tzinfo=MSK),
    message_id=8801,
    sender_id=TEACHER,
    reply_to=INDIV_TOPIC,
    topic_id=INDIV_TOPIC,
    this_chat_id=CHAT,
    slots=[spec_ok],
)
assert d_ok.status == "ok", (d_ok.status, d_ok.report_text)
assert d_ok.is_indiv is True
assert "/1234/" not in d_ok.report_text and f"/{INDIV_TOPIC}/8801" in d_ok.report_text

free_short = {datetime(2026, 12, 28, tzinfo=MSK).date(): [
    (datetime(2026, 12, 28, 8, 0, tzinfo=MSK), datetime(2026, 12, 28, 8, 30, tzinfo=MSK)),
]}
d_short = evaluate_message(
    text=S1,
    posted_at=datetime(2026, 12, 27, 10, 0, tzinfo=MSK),
    message_id=8802,
    sender_id=TEACHER,
    reply_to=INDIV_TOPIC,
    topic_id=INDIV_TOPIC,
    this_chat_id=CHAT,
    slots=[SlotSpec(
        slot_id=1, title="", source="schedule", free_by_day=free_short,
        allowed_kinds=("one_time", "permanent"), increased_only=False,
    )],
)
assert d_short.status == "rejected", d_short.status  # вторая половина пакета не помещается

d_empty = evaluate_message(
    text=S1,
    posted_at=datetime(2026, 12, 27, 10, 0, tzinfo=MSK),
    message_id=8803,
    sender_id=TEACHER,
    reply_to=INDIV_TOPIC,
    topic_id=INDIV_TOPIC,
    this_chat_id=CHAT,
    slots=[],
)
assert d_empty.status == "excluded" and d_empty.no_slots
print("indiv evaluation OK")

# 4) БД: поле indiv_enabled, по умолчанию включено, переключатель
tmp = Path(tempfile.mkdtemp(prefix="indiv_test_"))
db = Database(tmp / "multibot.sqlite3")
cols = [r[1] for r in db._conn.execute("PRAGMA table_info(users)")]
assert "indiv_enabled" in cols, cols
KS_ROW = 700000001


def add_user(uid: int, *, tg=True, tet=True, tracked=None) -> None:
    db.upsert_user(uid, f"u{uid}", f"U{uid}")
    if tg:
        db.set_tg_session(uid, "enc", uid, f"u{uid}", f"U{uid}")
    if tet:
        db.set_tetrika_cookie(uid, "enc", "ok")
    if tracked is not None:
        db.set_tracked_subjects(uid, tracked)


add_user(KS)
add_user(ADMIN, tg=True, tet=False)
assert db.get_user(KS).indiv_enabled_value is True
db.set_indiv_enabled(KS, False)
assert db.get_user(KS).indiv_enabled_value is False
db.set_indiv_enabled(KS, True)
assert db.get_user(KS).indiv_enabled_value is True
print("indiv db OK")

# 5) UI: переключатель в меню «Что присылать» и ссылка на GitHub в /start
kb_text = json.dumps(notify_kb(db.get_user(KS)).model_dump(), ensure_ascii=False)
assert "indiv:off" in kb_text
db.set_indiv_enabled(KS, False)
kb_text_off = json.dumps(notify_kb(db.get_user(KS)).model_dump(), ensure_ascii=False)
assert "indiv:on" in kb_text_off
assert "выключены" in notify_menu_text(db.get_user(KS))
db.set_indiv_enabled(KS, True)
for text in (START_TEXT, HELP_TEXT):
    assert "https://github.com/TetrikaSupportBot/TetrikaLesson_bot" in text
print("indiv ui OK")

# 6) WorkerConfig и воркер: темы, переключатель, автоответ и уведомления
cfg_loaded = load_worker_config(
    SimpleNamespace(db_path=tmp / "multibot.sqlite3", admin_ids=(ADMIN,))
)
assert cfg_loaded.topic_id == MAIN_TOPIC
assert cfg_loaded.indiv_topic_id == INDIV_TOPIC


class FakeAdapter:
    def __init__(self, free):
        self._free = free
        self._updated = datetime(2026, 12, 27, 9, 50, tzinfo=MSK)

    def snapshot(self):
        return dict(self._free)

    def health(self):
        return {"updated_at": self._updated, "refresh_error": None, "days": len(self._free)}

    async def ensure_fresh(self, force: bool = False):
        return 1.0


class FakeClient:
    def __init__(self):
        self.requests = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=9001)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, user_id, text, **kwargs):
        self.sent.append((user_id, text))


store = BotStore(tmp / "worker_store.sqlite3")
adapter = FakeAdapter(free_28)
client = FakeClient()
cfg = WorkerConfig(
    enabled=True,
    topic_id=MAIN_TOPIC,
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
    indiv_topic_id=INDIV_TOPIC,
)
bot = _WorkerZamenyBot(
    adapter=adapter,
    db=db,
    user_id=KS,
    config=cfg,
    client=client,
    store=store,
    chat_id=CHAT,
    topic_id=MAIN_TOPIC,
    indiv_topic_id=INDIV_TOPIC,
    report_target=["me"],
    reply_text="Могу взять",
    report_all_offers=True,
    send_reports=False,
    auto_reply=True,
    reply_with_details=True,
    multibot_notifier=OutboxNotifier(db, user_id=KS, admin_ids=(ADMIN,)),
    availability_mode="schedule",
    custom_windows={},
    subject_provider=lambda: None,
    now_provider=lambda: DAYTIME,
)


def make_event(mid: int, topic_id: int, sender_id: int, text: str,
               *, reply_msg_id: int | None = None):
    msg_date = datetime(2026, 12, 27, 9, 59, tzinfo=timezone.utc)
    if reply_msg_id is not None:
        rt = SimpleNamespace(reply_to_top_id=topic_id, reply_to_msg_id=reply_msg_id)
    else:
        rt = SimpleNamespace(reply_to_top_id=None, reply_to_msg_id=topic_id)
    return SimpleNamespace(
        out=False,
        chat_id=CHAT,
        id=mid,
        sender_id=sender_id,
        raw_text=text,
        message=SimpleNamespace(date=msg_date, reply_to=rt),
    )


# 6a) Автоответ в теме индивидуальных занятий: top_msg_id = 5678, ссылка на 5678
job_indiv = IncomingJob(
    message_id=8801,
    chat_id=CHAT,
    topic_id=INDIV_TOPIC,
    sender_id=TEACHER,
    reply_to=INDIV_TOPIC,
    text=S1,
    message_date=datetime(2026, 12, 27, 9, 59, tzinfo=MSK),
    handler_wall=0.0,
    handler_mono=0.0,
    delivery_lag_ms=0.0,
)
res = asyncio.run(bot.process_job(job_indiv))
assert res is not None and res.status == "ok", getattr(res, "status", None)
assert res.is_indiv is True
assert res.reply_sent is True and len(client.requests) == 1
sent_req = client.requests[0]
assert sent_req.reply_to.top_msg_id == INDIV_TOPIC
assert sent_req.reply_to.reply_to_msg_id == 8801
assert "Могу взять:" in sent_req.message
offer_row = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:8801:ok'",
    (KS,),
).fetchone()
assert offer_row is not None and offer_row["status"] == "pending"
assert json.loads(offer_row["payload"])["is_indiv"] is True
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:8801:ok'",
    (ADMIN,),
).fetchone() is not None

# 6b) on_new_message: тема 5678 принимает преподавателя; тема 1234 — только staff
async def feed(event):
    await bot.on_new_message(event)

asyncio.run(feed(make_event(9901, INDIV_TOPIC, TEACHER, S2)))
assert bot.queue.qsize() == 1
qjob = bot.queue.get_nowait()
assert qjob.topic_id == INDIV_TOPIC and qjob.sender_id == TEACHER
bot.queue.task_done()
asyncio.run(feed(make_event(9902, MAIN_TOPIC, TEACHER, main_offer)))
assert bot.queue.qsize() == 0
asyncio.run(feed(make_event(9903, MAIN_TOPIC, STAFF, main_offer)))
assert bot.queue.qsize() == 1
qjob2 = bot.queue.get_nowait()
assert qjob2.topic_id == MAIN_TOPIC
bot.queue.task_done()
# ответ внутри темы: reply_to = id сообщения, тема = 5678
asyncio.run(feed(make_event(9904, INDIV_TOPIC, TEACHER, S2, reply_msg_id=8801)))
qjob3 = bot.queue.get_nowait()
assert qjob3.topic_id == INDIV_TOPIC and qjob3.reply_to == 8801
bot.queue.task_done()

# 6c) Доставка уведомления: при выключенной теме — filtered
db.set_indiv_enabled(KS, False)
fbot = FakeBot()
assert asyncio.run(deliver_notification(
    fbot, db, dict(offer_row), free_cache=None, now=DAYTIME
)) == "filtered"
assert not fbot.sent

# 6d) При выключенной теме новый indiv-job не отвечает и не уведомляет; событие не ставится
client.requests.clear()
sent_before = len(fbot.sent)
res_off = asyncio.run(bot.process_job(IncomingJob(
    message_id=8804,
    chat_id=CHAT,
    topic_id=INDIV_TOPIC,
    sender_id=TEACHER,
    reply_to=INDIV_TOPIC,
    text=S1,
    message_date=datetime(2026, 12, 27, 9, 59, tzinfo=MSK),
    handler_wall=0.0,
    handler_mono=0.0,
    delivery_lag_ms=0.0,
)))
assert res_off is None
assert not client.requests
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE dedupe_key='offer:8804:ok'"
).fetchone() is None
asyncio.run(feed(make_event(9905, INDIV_TOPIC, TEACHER, S1)))
assert bot.queue.qsize() == 0

# OutboxNotifier при выключенной теме: пользователю offer не ставится, админу report — да
d_indiv = SimpleNamespace(
    message_id=77001,
    status="ok",
    subjects={"Roblox Lua": 1},
    report_text="INDIV REPORT",
    is_indiv=True,
    posted_at=DAYTIME,
    units=[],
    flex=[],
)
assert OutboxNotifier(db, user_id=KS, admin_ids=(ADMIN,)).enqueue_offer(d_indiv) == 1
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:77001:ok'",
    (KS,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:77001:ok'",
    (ADMIN,),
).fetchone() is not None

# Включаем обратно: событие снова принимается, offer ставится пользователю
db.set_indiv_enabled(KS, True)
asyncio.run(feed(make_event(9906, INDIV_TOPIC, TEACHER, S1)))
assert bot.queue.qsize() == 1
bot.queue.get_nowait()
bot.queue.task_done()
assert OutboxNotifier(db, user_id=KS, admin_ids=(ADMIN,)).enqueue_offer(d_indiv) == 1
assert db._conn.execute(
    "SELECT payload FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:77001:ok'",
    (KS,),
).fetchone() is not None

# 6e) legacy MultibotNotifier: неподходящая indiv-заявка не уходит пользователю с выключенной темой
# (проверяем через существующую БД мультибота)
from zameny_bot import MultibotNotifier  # noqa: E402

db.set_indiv_enabled(KS, False)
mn = MultibotNotifier(tmp / "multibot.sqlite3")
assert mn._conn is not None
d_indiv2 = SimpleNamespace(
    message_id=77002,
    status="ok",
    subjects={"Roblox Lua": 1},
    report_text="INDIV REPORT 2",
    is_indiv=True,
    posted_at=DAYTIME,
    units=[],
    flex=[],
    excluded_kinds={},
)
assert mn.enqueue_offer(d_indiv2) == 0
db.set_indiv_enabled(KS, True)
assert mn.enqueue_offer(d_indiv2) == 1
row2 = db._conn.execute(
    "SELECT payload FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:77002:ok'",
    (KS,),
).fetchone()
assert row2 is not None and json.loads(row2["payload"])["is_indiv"] is True
mn.close()
store.close()
print("indiv worker/outbox OK")
print("ALL INDIV TESTS OK")

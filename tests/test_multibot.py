import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ZAMENY_STAFF_IDS", "700000003")
os.environ.setdefault("MULTIBOT_ALL_OFFERS_USER_IDS", "700000001")
os.environ.setdefault("MULTIBOT_TARGET_TOPIC_ID", "1234")

import availability as av  # noqa: E402
import match_ksenia  # noqa: E402
import offer_parser  # noqa: E402
from multibot.db import Database  # noqa: E402
from multibot.notifier import deliver_notification  # noqa: E402
from multibot.subjects import (  # noqa: E402
    ALLOWED_SUBJECTS,
    dump_tracked_subjects,
    parse_tracked_subjects,
)
from multibot.ui import (  # noqa: E402
    availability_kb,
    availability_menu_text,
    kinds_kb,
    kinds_menu_text,
    main_menu_kb,
    status_text,
    subjects_kb,
    subjects_menu_text,
)
from offer_parser import MSK, STAFF_IDS  # noqa: E402
from zameny_bot import (  # noqa: E402
    IncomingJob,
    MultibotNotifier,
    ZamenyBot,
    evaluate_message,
    parse_subjects_env,
)
import delivery_rules as rules  # noqa: E402

DAYTIME_NOW = datetime(2026, 12, 18, 12, 0, tzinfo=MSK)
NIGHT_NOW = datetime(2026, 12, 18, 23, 0, tzinfo=MSK)

tmp = Path(tempfile.mkdtemp(prefix="mb_test_"))

# 1) subjects consistency and legacy aliases
assert ALLOWED_SUBJECTS == offer_parser.SUBJECTS == tuple(match_ksenia.ALLOWED_SUBJECTS), (
    ALLOWED_SUBJECTS,
    offer_parser.SUBJECTS,
    match_ksenia.ALLOWED_SUBJECTS,
)
assert len(ALLOWED_SUBJECTS) == 10
assert parse_tracked_subjects(None) == list(ALLOWED_SUBJECTS)
assert parse_tracked_subjects("not-json") == list(ALLOWED_SUBJECTS)
assert parse_tracked_subjects(dump_tracked_subjects([])) == []
assert parse_tracked_subjects('["Scratch","bad","Scratch"]') == [
    "Scratch 1-2 класс", "Scratch 3-4 класс",
]
assert parse_tracked_subjects('["Блоксели","Scratch 3-4 класс","Python Pro"]') == [
    "Scratch 3-4 класс", "Python Pro", "Блоксели/Мастер программирования",
]
assert parse_tracked_subjects('["Роблокс","Web-разработка","Мастер программирования"]') == [
    "Блоксели/Мастер программирования", "Roblox Lua", "Web разработка",
]
print("subjects OK")

# 2) database migration on copy of local DB + methods
db_path = tmp / "multibot.sqlite3"
shutil.copy2(ROOT / "data" / "multibot.sqlite3", db_path)
db = Database(db_path)
cols = [r[1] for r in db._conn.execute("PRAGMA table_info(users)")]
assert "tracked_subjects" in cols, cols
assert "availability_mode" in cols and "custom_availability" in cols, cols
assert "offer_kinds" in cols and "offer_increased_only" in cols, cols
tables = [r[0] for r in db._conn.execute("select name from sqlite_master where type='table'")]
assert "notifications" in tables, tables

u = db.upsert_user(111, "u1", "One")
assert u.tracked_subjects is None and u.tracked_subjects_list == list(ALLOWED_SUBJECTS)
assert u.availability_mode_value == "schedule" and u.custom_windows == {}
assert u.offer_kinds_list == ["one_time", "permanent"]
assert u.offer_increased_only_value is False
db.set_offer_kinds(111, ["one_time", "bad"])
db.set_offer_increased_only(111, True)
u = db.get_user(111)
assert u.offer_kinds_list == ["one_time"], u.offer_kinds_list
assert u.offer_increased_only_value is True
db.set_offer_kinds(111, ["one_time", "permanent"])
db.set_offer_increased_only(111, False)
db.set_tracked_subjects(111, ["Scratch", "Блоксели", "bad"])
u = db.get_user(111)
assert u.tracked_subjects_list == [
    "Scratch 1-2 класс", "Scratch 3-4 класс", "Блоксели/Мастер программирования",
], u.tracked_subjects_list
# custom availability
db.set_availability_mode(111, "custom")
assert db.get_user(111).availability_mode_value == "schedule"  # без промежутков — откат к schedule
raw = av.dump_custom_availability(av.parse_custom_text("пн 16:00-20:00; сб 10:00-15:00"))
db.set_custom_availability(111, raw, mode="custom")
u = db.get_user(111)
assert u.availability_mode_value == "custom", u.availability_mode
assert u.custom_windows == {1: [(960, 1200)], 6: [(600, 900)]}, u.custom_windows
db.set_custom_availability(111, None, mode="schedule")
u = db.get_user(111)
assert u.availability_mode_value == "schedule" and u.custom_windows == {}
# legacy tracked_subjects in raw DB is normalized on next open
db._conn.execute(
    "UPDATE users SET tracked_subjects = ? WHERE tg_user_id = 111",
    ('["Scratch","Роблокс","bad"]',),
)
db._conn.commit()
db.close()
db = Database(db_path)
u = db.get_user(111)
raw_after = json.loads(u.tracked_subjects)
assert raw_after == ["Scratch 1-2 класс", "Scratch 3-4 класс", "Roblox Lua"], raw_after
print("db OK")

st = db.stats()
for key in (
    "notifications_sent", "notifications_pending", "notifications_failed",
    "notifications_filtered", "availability_custom",
):
    assert key in st, (key, st)


def make_user(uid, tracked, tg=True, tet=True, mode=None, custom=None):
    db.upsert_user(uid, f"u{uid}", f"U{uid}")
    if tg:
        db.set_tg_session(uid, "enc", uid, f"u{uid}", f"U{uid}")
    if tet:
        db.set_tetrika_cookie(uid, "enc", "ok")
    if tracked is not None:
        db.set_tracked_subjects(uid, tracked)
    if custom is not None:
        db.set_custom_availability(uid, custom, mode=mode or "custom")
    elif mode is not None:
        db.set_availability_mode(uid, mode)


# 201: schedule, Scratch 1-2; 202: all subjects, schedule; 203: none
# 204: not fully onboarded; 205: custom ПН 16-20; 206: custom ВТ 10-12
make_user(201, ["Scratch 1-2 класс"], True, True)
make_user(202, None, True, True)
make_user(203, [], True, True)
make_user(204, ["Scratch 1-2 класс"], True, False)
make_user(205, None, True, True, custom='{"1":[["16:00","20:00"]]}')
make_user(206, None, True, True, custom='{"2":[["10:00","12:00"]]}')

# synthetic offer on Monday 21.12.2026 17:00-18:00 (posted 18.12 12:00)
posted = datetime(2026, 12, 18, 12, 0, tzinfo=MSK)
text = "Замена\n21.12.2026 Scratch 1-2 класс 17:00-18:00 (60 минут)"
free = {
    date(2026, 12, 21): [
        (datetime(2026, 12, 21, 15, 0, tzinfo=MSK), datetime(2026, 12, 21, 21, 0, tzinfo=MSK))
    ]
}
d = evaluate_message(
    text=text,
    posted_at=posted,
    message_id=777,
    sender_id=next(iter(STAFF_IDS)),
    reply_to=None,
    free_by_day=free,
    this_chat_id=-1001234567890,
    topic_id=1234,
)
assert d.status == "ok", (d.status, d.report_text)
assert d.units and d.units[0].intervals
assert "Scratch 1-2 класс" in d.subjects

notifier = MultibotNotifier(db_path)
assert notifier._conn is not None
n = notifier.enqueue_offer(d)
assert n == 3, n  # 201, 202, 205; 203 нет предметов, 204 не завершил, 206 не попадает в ВТ
rows = db._conn.execute(
    "SELECT tg_user_id, subject, dedupe_key, payload FROM notifications WHERE dedupe_key='offer:777:ok' ORDER BY tg_user_id"
).fetchall()
assert [r["tg_user_id"] for r in rows] == [201, 202, 205], [dict(r) for r in rows]
payload = json.loads(rows[0]["payload"])
assert payload["availability"]["units"][0]["intervals"][0][0].startswith("2026-12-21T17:00")
assert notifier.enqueue_offer(d) == 0
# предметы вне фильтра не создают уведомлений
offer_ex = SimpleNamespace(
    message_id=778,
    status="excluded",
    subjects=Counter({"Математика": 1}),
    report_text="excluded",
)
assert notifier.enqueue_offer(offer_ex) == 0
notifier.close()
print("outbox writer OK")

# 2b) legacy tracked names in raw DB still match in MultibotNotifier
db._conn.execute(
    "UPDATE users SET tracked_subjects = ? WHERE tg_user_id = 201",
    ('["Scratch"]',),
)
db._conn.commit()
notifier = MultibotNotifier(db_path)
d2 = evaluate_message(
    text=text,
    posted_at=posted,
    message_id=779,
    sender_id=next(iter(STAFF_IDS)),
    reply_to=None,
    free_by_day=free,
    this_chat_id=-1001234567890,
    topic_id=1234,
)
assert d2.status == "ok"
n2 = notifier.enqueue_offer(d2)
assert n2 == 3, n2  # 201 (алиас Scratch), 202, 205
notifier.close()
db.set_tracked_subjects(201, ["Scratch 1-2 класс"])
# убираем уведомления 779, чтобы не мешали дальнейшим проверкам
db._conn.execute("DELETE FROM notifications WHERE dedupe_key='offer:779:ok'")
db._conn.execute("DELETE FROM notifications WHERE dedupe_key='offer:778:excluded'")
db._conn.commit()
print("outbox aliases OK")

# 3) notifier delivery (fake bot, fake free-window cache)
class FakeBot:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        if self.fail:
            raise RuntimeError("network down")
        self.sent.append((chat_id, text))


class FakeCache:
    def __init__(self, windows=None, by_user=None):
        self.windows = windows or {}
        self.by_user = by_user or {}

    async def get(self, user_id):
        return self.by_user.get(user_id, self.windows), None


async def _deliver_all(free_cache=None):
    out = []
    for n in await asyncio.to_thread(db.pending_notifications, 50):
        if n["dedupe_key"] != "offer:777:ok":
            continue
        out.append((n["tg_user_id"], await deliver_notification(FakeBot(), db, n, free_cache=free_cache, now=DAYTIME_NOW)))
    return out


# 205: пользователь поменял свои промежутки на ВТ — уведомление фильтруется
db.set_custom_availability(
    205, '{"2":[["10:00","12:00"]]}', mode="custom"
)
monday_wide = {
    date(2026, 12, 21): [
        (datetime(2026, 12, 21, 15, 0, tzinfo=MSK), datetime(2026, 12, 21, 21, 0, tzinfo=MSK))
    ]
}
# 201 (schedule): пустой календарь -> не подходит; 202 (schedule): ПН 15-21 -> подходит
res = asyncio.run(_deliver_all(FakeCache({}, {202: monday_wide})))
assert dict(res)[205] == "filtered", res
assert dict(res)[202] == "sent", res
assert dict(res)[201] == "filtered", res

# 201: другой календарь (ПН 15-21) -> подходит
d3 = evaluate_message(
    text=text, posted_at=posted, message_id=780,
    sender_id=next(iter(STAFF_IDS)), reply_to=None,
    free_by_day=free, this_chat_id=-1001234567890, topic_id=1234,
)
notifier = MultibotNotifier(db_path)
assert notifier.enqueue_offer(d3) == 2  # 201 и 202; 205 (свои промежутки ВТ) сразу отсеян
notifier.close()
cache_ok = FakeCache(monday_wide)
fb_sched = FakeBot()
for n in db.pending_notifications(50):
    if n["dedupe_key"] != "offer:780:ok":
        continue
    assert n["tg_user_id"] in (201, 202)
    status = asyncio.run(deliver_notification(fb_sched, db, n, free_cache=cache_ok, now=DAYTIME_NOW))
    assert status == "sent", status
assert len(fb_sched.sent) == 2, fb_sched.sent  # 201 и 202

# retry/failed logic + HTML escaping on kind='test' (без фильтра доступности)
db.enqueue_notification(202, "rejected <тег> &", kind="test")
db.enqueue_notification(202, "second", kind="test")
pending = [n for n in db.pending_notifications(50) if n["kind"] == "test"]
assert len(pending) == 2, pending
esc_row = next(n for n in pending if "<тег>" in n["body"])
retry_row = next(n for n in pending if n["body"] == "second")
fb2 = FakeBot()
assert asyncio.run(deliver_notification(fb2, db, esc_row, now=DAYTIME_NOW)) == "sent"
assert fb2.sent[0][1] == "rejected &lt;тег&gt; &amp;", fb2.sent[0][1]

fb_fail = FakeBot(fail=True)
assert asyncio.run(deliver_notification(fb_fail, db, retry_row, now=DAYTIME_NOW)) == "pending"
row = db._conn.execute(
    "SELECT status, attempts, next_attempt_at, error FROM notifications WHERE id=?",
    (retry_row["id"],),
).fetchone()
assert (
    row["status"] == "pending"
    and row["attempts"] == 1
    and row["next_attempt_at"]
    and "network down" in row["error"]
), dict(row)
db._conn.execute("UPDATE notifications SET attempts=4 WHERE id=?", (retry_row["id"],))
db._conn.commit()
p2 = db._conn.execute(
    "SELECT * FROM notifications WHERE id=?", (retry_row["id"],)
).fetchone()
assert asyncio.run(deliver_notification(fb_fail, db, dict(p2), now=DAYTIME_NOW)) == "failed"
print("notifier delivery OK")

# 4) UI keyboards, texts, status
u201 = db.get_user(201)
assert u201 is not None
kb = subjects_kb(u201)
all_cb = [b.callback_data for row in kb.inline_keyboard for b in row]
assert all(len(c.encode()) <= 64 for c in all_cb), all_cb
assert all_cb.count("subj_test") == 1
assert "subj_toggle:0" in all_cb and "subjects_all" in all_cb and "subjects_none" in all_cb
assert "avail_menu" in all_cb
assert len([b for row in kb.inline_keyboard for b in row if b.callback_data.startswith("subj_toggle:")]) == 10
menu_cb = [b.callback_data for row in main_menu_kb(u201).inline_keyboard for b in row]
assert "subjects_menu" in menu_cb and "avail_menu" in menu_cb, menu_cb

sm = subjects_menu_text(u201)
assert "Scratch 1-2 класс" in sm and "Scratch 3-4 класс" not in sm, sm
sm_all = subjects_menu_text(db.get_user(202))
for name in ALLOWED_SUBJECTS:
    assert name in sm_all, (name, sm_all)
assert "Когда искать замены" in sm_all
status = status_text(u201)
assert "Отслеживаемые предметы" in status and "Scratch 1-2 класс" in status, status
assert "по свободным часам из расписания Тетрики" in status, status

u203 = db.get_user(203)
assert "не выбраны" in status_text(u203)
assert "не выбран ни один" in subjects_menu_text(u203)

u202 = db.get_user(202)
st202 = status_text(u202)
for name in ALLOWED_SUBJECTS:
    assert name in st202, (name, st202)

u205 = db.get_user(205)
u205 = db.get_user(205)
# 205 переведён в ВТ 10-12, проверим custom-тексты на пользователе с ПН 16-20
db.set_custom_availability(205, '{"1":[["16:00","20:00"]]}', mode="custom")
u205 = db.get_user(205)
assert u205.availability_mode_value == "custom"
at = availability_menu_text(u205)
assert "свои промежутки — пн 16:00–20:00" in at, at
assert "По свободным часам из расписания Тетрики" in at, at
akb = availability_kb(u205)
acb = [b.callback_data for row in akb.inline_keyboard for b in row]
assert all(len(c.encode()) <= 64 for c in acb), acb
assert "avail_mode:schedule" in acb and "avail_mode:custom" in acb
assert "avail_edit" in acb and "avail_clear" in acb
assert "свои промежутки — пн 16:00–20:00" in status_text(u205), status_text(u205)

a_sched = availability_kb(u201)
ascb = [b.callback_data for row in a_sched.inline_keyboard for b in row]
assert "avail_mode:schedule" in ascb and "avail_edit" in ascb and "avail_clear" not in ascb, ascb
assert "по свободным часам" in availability_menu_text(u201)

# типы замен: клавиатура, тексты, статус, кнопка в меню и в «Что присылать»
assert "kinds_menu" in menu_cb
kcb = [b.callback_data for row in kinds_kb(u201).inline_keyboard for b in row]
assert "kinds_toggle:one_time" in kcb and "kinds_toggle:permanent" in kcb
assert "kinds_rate:on" in kcb and all(len(c.encode()) <= 64 for c in kcb), kcb
assert "Разовые" in kinds_menu_text(u201) and "Постоянные" in kinds_menu_text(u201)
assert "Типы замен" in status_text(u201)
db.set_offer_kinds(201, ["permanent"])
u201_perm = db.get_user(201)
kcb_perm = [b.callback_data for row in kinds_kb(u201_perm).inline_keyboard for b in row]
assert "kinds_toggle:one_time" in kcb_perm and "kinds_toggle:permanent" in kcb_perm
perm_txt = kinds_menu_text(u201_perm)
assert "✅ постоянные" in perm_txt, perm_txt
assert "только постоянные" in status_text(u201_perm), status_text(u201_perm)
db.set_offer_increased_only(201, True)
u201_inc = db.get_user(201)
inc_cb = [b.callback_data for row in kinds_kb(u201_inc).inline_keyboard for b in row]
assert "kinds_rate:off" in inc_cb and "только повышенная" in kinds_menu_text(u201_inc)
assert "только с повышенной выплатой" in status_text(u201_inc)
db.set_offer_kinds(201, ["one_time", "permanent"])
db.set_offer_increased_only(201, False)
u201 = db.get_user(201)
print("ui OK")

# 4b) kinds flow: переключатели типов и повышенной выплаты + аудит
from multibot.kinds_flow import (  # noqa: E402
    cb_kinds_rate,
    cb_kinds_toggle,
    router as kinds_router,
)


class FakeCbMessage:
    def __init__(self):
        self.edits = []
        self.answers = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))

    async def answer(self, text, **kw):
        self.answers.append((text, kw))


class FakeCallback:
    def __init__(self, data):
        self.data = data
        self.from_user = SimpleNamespace(id=302, username="u302", first_name="U")
        self.message = FakeCbMessage()
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append((text, kw))


cb_perm = FakeCallback("kinds_toggle:permanent")
asyncio.run(cb_kinds_toggle(cb_perm, db))
u302 = db.get_user(302)
assert u302.offer_kinds_list == ["one_time"], u302.offer_kinds_list
assert cb_perm.message.edits and "✅ разовые" in cb_perm.message.edits[-1][0]
assert "Постоянные: выключены" in (cb_perm.answers[-1][0] or "")
audit = db._conn.execute(
    "SELECT action, details FROM audit_log WHERE tg_user_id=302 ORDER BY id DESC LIMIT 1"
).fetchone()
assert audit["action"] == "offer_kinds_updated" and audit["details"] == "one_time", dict(audit)

cb_rate = FakeCallback("kinds_rate:on")
asyncio.run(cb_kinds_rate(cb_rate, db))
u302 = db.get_user(302)
assert u302.offer_increased_only_value is True
assert "только повышенная" in cb_rate.message.edits[-1][0]
audit = db._conn.execute(
    "SELECT action, details FROM audit_log WHERE tg_user_id=302 ORDER BY id DESC LIMIT 1"
).fetchone()
assert audit["action"] == "offer_increased_only_updated" and audit["details"] == "on", dict(audit)

cb_rate_off = FakeCallback("kinds_rate:off")
asyncio.run(cb_kinds_rate(cb_rate_off, db))
cb_back = FakeCallback("kinds_toggle:permanent")
asyncio.run(cb_kinds_toggle(cb_back, db))
u302 = db.get_user(302)
assert u302.offer_kinds_list == ["one_time", "permanent"]
assert u302.offer_increased_only_value is False
assert len(kinds_router.observers["callback_query"].handlers) == 3
print("kinds flow OK")

# 5) availability flow: message handler parses text and saves custom windows
from multibot.availability_flow import (  # noqa: E402
    msg_custom_availability,
    router as avail_router,
)


class FakeFromUser:
    id = 301
    username = "u301"
    first_name = "U"


class FakeState:
    cleared = False

    async def clear(self):
        self.cleared = True


class FakeMessage:
    def __init__(self, text):
        self.from_user = FakeFromUser()
        self.text = text
        self.answers = []

    async def answer(self, text, **kw):
        self.answers.append((text, kw))


st_fsm = FakeState()
m_ok = FakeMessage("пн 16:00-20:00; сб 10:00-15:00")
asyncio.run(msg_custom_availability(m_ok, st_fsm, db))
assert st_fsm.cleared and m_ok.answers, m_ok.answers
u301 = db.get_user(301)
assert u301.availability_mode_value == "custom", u301.availability_mode
assert u301.custom_windows == {1: [(960, 1200)], 6: [(600, 900)]}, u301.custom_windows
assert "Промежутки сохранены" in m_ok.answers[0][0]
audit = db._conn.execute(
    "SELECT action, details FROM audit_log WHERE tg_user_id=301 ORDER BY id DESC LIMIT 1"
).fetchone()
assert audit["action"] == "availability_updated" and "пн 16:00–20:00" in audit["details"], dict(audit)

st_bad = FakeState()
m_bad = FakeMessage("пн 99:00-20:00")
asyncio.run(msg_custom_availability(m_bad, st_bad, db))
assert "Не получилось разобрать" in m_bad.answers[0][0], m_bad.answers
assert not st_bad.cleared
assert db.get_user(301).custom_windows == {1: [(960, 1200)], 6: [(600, 900)]}
callbacks = [h.callback_data for h in avail_router.observers["callback_query"].handlers if hasattr(h, "callback_data")]
observers = len(avail_router.observers["callback_query"].handlers)
assert observers >= 5, observers
print("availability flow OK")

# 6) zameny_bot: custom mode evaluation (CustomFreeDays) + packages/lead
text_pkg = (
    "Замена\n21.12.2026 Scratch 1-2 класс 17:00-18:00 (60 минут)\n"
    "21.12.2026 Scratch 1-2 класс доп.урок 18:00-18:30"
)
d_pkg = evaluate_message(
    text=text_pkg, posted_at=posted, message_id=801,
    sender_id=next(iter(STAFF_IDS)), reply_to=None,
    free_by_day=av.CustomFreeDays({1: [(960, 1140)]}),  # пн 16:00-19:00
    this_chat_id=-1001234567890, topic_id=1234,
)
assert d_pkg.status == "ok", d_pkg.report_text
d_pkg_no = evaluate_message(
    text=text_pkg, posted_at=posted, message_id=802,
    sender_id=next(iter(STAFF_IDS)), reply_to=None,
    free_by_day=av.CustomFreeDays({1: [(960, 1080)]}),  # пн 16:00-18:00 — доп.урок до 18:30 не влезает
    this_chat_id=-1001234567890, topic_id=1234,
)
assert d_pkg_no.status == "rejected", d_pkg_no.report_text
d_wrong_day = evaluate_message(
    text=text, posted_at=posted, message_id=803,
    sender_id=next(iter(STAFF_IDS)), reply_to=None,
    free_by_day=av.CustomFreeDays({2: [(600, 720)]}),  # только ВТ
    this_chat_id=-1001234567890, topic_id=1234,
)
assert d_wrong_day.status == "rejected", d_wrong_day.report_text
print("zameny custom evaluation OK")

# 7) фильтр предметов педагога для рабочего бота (ZAMENY_SUBJECTS / tracked_subjects)
assert parse_subjects_env("Python, Web-разработка; Scratch") == {
    "Scratch 1-2 класс", "Scratch 3-4 класс", "Python", "Web разработка",
}, parse_subjects_env("Python, Web-разработка; Scratch")
assert parse_subjects_env("none") == set()
try:
    parse_subjects_env("Несуществующий предмет")
except ValueError:
    pass
else:
    raise AssertionError("unknown subject must raise")
text_53009 = "🚨ЗАМЕНА🚨\nWeb-разработка_73 (90 минут)\nПТ 19:30"
posted_53009 = datetime(2026, 12, 18, 15, 36, 1, tzinfo=MSK)
free_53009 = {
    date(2026, 12, 18): [
        (datetime(2026, 12, 18, 15, 15, tzinfo=MSK), datetime(2026, 12, 18, 16, 0, tzinfo=MSK))
    ]
}
d_excl = evaluate_message(
    text=text_53009, posted_at=posted_53009, message_id=53009,
    sender_id=700000003, reply_to=None, free_by_day=free_53009,
    allowed_subjects={"Python"}, this_chat_id=-1001234567890, topic_id=1234,
)
assert d_excl.status == "excluded", (d_excl.status, d_excl.report_text)
assert d_excl.excluded_subjects["Web разработка"] == 1, d_excl.excluded_subjects
assert "ВНЕ ФИЛЬТРА" in d_excl.report_text and "фильтр: Python" in d_excl.report_text, d_excl.report_text
assert "не помещается" not in d_excl.report_text, d_excl.report_text
d_web = evaluate_message(
    text=text_53009, posted_at=posted_53009, message_id=53010,
    sender_id=700000003, reply_to=None, free_by_day=free_53009,
    allowed_subjects={"Web разработка"}, this_chat_id=-1001234567890, topic_id=1234,
)
assert d_web.status == "rejected" and "не помещается" in d_web.report_text, d_web.report_text
d_none = evaluate_message(
    text=text_53009, posted_at=posted_53009, message_id=53011,
    sender_id=700000003, reply_to=None, free_by_day=free_53009,
    allowed_subjects=set(), this_chat_id=-1001234567890, topic_id=1234,
)
assert d_none.status == "excluded" and "все предметы выключены" in d_none.report_text, d_none.report_text

# tracked_subjects_for + динамическое чтение выбора в ZamenyBot.process_job
db.set_tracked_subjects(201, ["Python"])
notifier_subj = MultibotNotifier(db_path)
assert notifier_subj._conn is not None
assert notifier_subj.tracked_subjects_for(201) == {"Python"}, notifier_subj.tracked_subjects_for(201)
assert notifier_subj.tracked_subjects_for(202) == set(ALLOWED_SUBJECTS)
assert notifier_subj.tracked_subjects_for(99999) is None


class FakeStore:
    def __init__(self):
        self.saved = []

    def exists(self, message_id):
        return False

    def reservations(self):
        return []

    def save(self, d, sender_id, text, report_sent, report_error=None, **kw):
        self.saved.append((message_id_of(d), d.status, d.report_text))


def message_id_of(d):
    return d.message_id


class FakeSchedule:
    def snapshot(self):
        return free_53009


def make_job(mid):
    return IncomingJob(
        message_id=mid, chat_id=-1001234567890, topic_id=1234, sender_id=700000003,
        reply_to=None, text=text_53009,
        message_date=datetime(2026, 12, 18, 12, 36, 1, tzinfo=timezone.utc),
        handler_wall=0.0, handler_mono=0.0, delivery_lag_ms=0.0,
    )


from datetime import timezone  # noqa: E402

store_subj = FakeStore()
bot_subj = ZamenyBot(
    client=None, schedule=FakeSchedule(), store=store_subj,
    chat_id=-1001234567890, topic_id=1234, report_target=-1,
    reply_text="Могу взять", report_all_offers=False,
    send_reports=False, auto_reply=False,
    subject_provider=lambda: notifier_subj.tracked_subjects_for(201),
)
res1 = asyncio.run(bot_subj.process_job(make_job(53009)))
assert res1.status == "excluded" and "ВНЕ ФИЛЬТРА" in res1.report_text, res1.report_text
db.set_tracked_subjects(201, ["Web разработка"])
res2 = asyncio.run(bot_subj.process_job(make_job(53010)))
assert res2.status == "rejected" and "не помещается" in res2.report_text, res2.report_text
assert notifier_subj.tracked_subjects_for(201) == {"Web разработка"}
notifier_subj.close()
print("teacher subject filter OK")

# 8) глобальные тихие часы 22:00–08:00 МСК
assert not rules.in_quiet_hours(datetime(2026, 12, 18, 21, 59, tzinfo=MSK))
assert rules.in_quiet_hours(datetime(2026, 12, 18, 22, 0, tzinfo=MSK))
assert rules.in_quiet_hours(datetime(2026, 12, 18, 23, 59, tzinfo=MSK))
assert rules.in_quiet_hours(datetime(2026, 12, 19, 0, 0, tzinfo=MSK))
assert rules.in_quiet_hours(datetime(2026, 12, 19, 7, 59, tzinfo=MSK))
assert not rules.in_quiet_hours(datetime(2026, 12, 19, 8, 0, tzinfo=MSK))
assert rules.next_quiet_end(datetime(2026, 12, 18, 23, 0, tzinfo=MSK)) == datetime(
    2026, 12, 19, 8, 0, tzinfo=MSK
)
assert rules.next_quiet_end(datetime(2026, 12, 19, 3, 0, tzinfo=MSK)) == datetime(
    2026, 12, 19, 8, 0, tzinfo=MSK
)
assert rules.next_quiet_end(datetime(2026, 12, 19, 12, 0, tzinfo=MSK)) == datetime(
    2026, 12, 19, 12, 0, tzinfo=MSK
)

# уведомление, попавшее в тихие часы, остаётся pending и уходит днём
db.enqueue_notification(202, "night message", kind="test")
night_row = [n for n in db.pending_notifications(200) if n["body"] == "night message"][-1]
fb_night = FakeBot()
assert asyncio.run(deliver_notification(fb_night, db, night_row, now=NIGHT_NOW)) == "pending"
assert not fb_night.sent
row_n = db._conn.execute(
    "SELECT status, sent_at, attempts FROM notifications WHERE id=?", (night_row["id"],)
).fetchone()
assert row_n["status"] == "pending" and row_n["sent_at"] is None and row_n["attempts"] == 0, dict(row_n)
assert asyncio.run(deliver_notification(fb_night, db, night_row, now=DAYTIME_NOW)) == "sent"
assert len(fb_night.sent) == 1
print("quiet hours notifier OK")

# 9) Получатель всех заявок (700000001) получает в бот все заявки без фильтра доступности/предметов
KSENIA_ID = 700000001
assert rules.always_notify_user_ids() == {KSENIA_ID}
make_user(KSENIA_ID, [], True, True, custom='{"1":[["09:00","10:00"]]}')
notifier_ks = MultibotNotifier(db_path)
# excluded-заявка #53009 (Web разработка вне фильтра предметов) — только Ксении
assert d_excl.status == "excluded" and d_excl.message_id == 53009
cnt_excl = notifier_ks.enqueue_offer(d_excl)
assert cnt_excl == 1, cnt_excl
ks_row = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:53009:excluded'",
    (KSENIA_ID,),
).fetchone()
assert ks_row is not None and ks_row["subject"] == "Web разработка", dict(ks_row or {})
fb_ks = FakeBot()
assert asyncio.run(
    deliver_notification(fb_ks, db, dict(ks_row), free_cache=FakeCache({}), now=DAYTIME_NOW)
) == "sent"
assert fb_ks.sent and fb_ks.sent[-1][0] == KSENIA_ID
# rejected-заявка #53010 тоже доставляется Ксении, хотя её окна не подходят
notifier_ks.enqueue_offer(d_web)
ks_row2 = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:53010:rejected'",
    (KSENIA_ID,),
).fetchone()
assert ks_row2 is not None and "не помещается" in ks_row2["body"], dict(ks_row2 or {})
assert asyncio.run(
    deliver_notification(fb_ks, db, dict(ks_row2), free_cache=FakeCache({}), now=DAYTIME_NOW)
) == "sent"
assert fb_ks.sent[-1][0] == KSENIA_ID
notifier_ks.close()
print("Test all offers OK")


# 10) тихие часы в рабочем боте: без автоответа, отчётов и heartbeat
class QuietClient:
    def __init__(self):
        self.group_requests = []
        self.reports = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.group_requests.append(request)
        return SimpleNamespace(id=9000)

    async def send_message(self, target, text):
        self.reports.append((target, text))
        return SimpleNamespace(id=1)


class QuietStore:
    def __init__(self):
        self.saved = []

    def exists(self, message_id):
        return False

    def reservations(self):
        return []

    def save(self, d, sender_id, text, report_sent, report_error=None, **kw):
        self.saved.append({
            "message_id": d.message_id,
            "status": d.status,
            "report_sent": report_sent,
            "report_error": report_error,
            "reply_sent": kw.get("reply_sent"),
            "reply_error": kw.get("reply_error"),
        })


class MondayFree:
    def snapshot(self):
        return {
            date(2026, 12, 21): [
                (datetime(2026, 12, 21, 15, 0, tzinfo=MSK),
                 datetime(2026, 12, 21, 21, 0, tzinfo=MSK))
            ]
        }


quiet_text = "Замена\n21.12.2026 Scratch 1-2 класс 17:00-18:00 (60 минут)"
lesson_posted = datetime(2026, 12, 21, 12, 0, tzinfo=MSK)
night_bot = ZamenyBot(
    client=QuietClient(), schedule=MondayFree(), store=QuietStore(),
    chat_id=-1001234567890, topic_id=1234, report_target=700000002,
    reply_text="Могу взять", report_all_offers=True, auto_reply=True,
    now_provider=lambda: NIGHT_NOW,
)
night_job = IncomingJob(
    message_id=10001, chat_id=-1001234567890, topic_id=1234,
    sender_id=next(iter(STAFF_IDS)), reply_to=None, text=quiet_text,
    message_date=lesson_posted, handler_wall=0.0, handler_mono=0.0, delivery_lag_ms=0.0,
)
night_res = asyncio.run(night_bot.process_job(night_job))
assert night_res.status == "ok", night_res.status
assert night_res.reply_sent is False and "тихие часы" in (night_res.reply_error or ""), night_res.reply_error
assert not night_bot.client.group_requests, night_bot.client.group_requests
assert not night_bot.client.reports, night_bot.client.reports
saved_night = night_bot.store.saved[-1]
assert saved_night["report_sent"] is False and "тихие часы" in (saved_night["report_error"] or ""), saved_night
assert "ОТВЕТ В ГРУППУ НЕ ОТПРАВЛЕН" in night_res.report_text and "тихие часы" in night_res.report_text
assert asyncio.run(night_bot.send_heartbeat()) == ""
assert not night_bot.client.reports
print("quiet hours worker OK")

db.close()
shutil.rmtree(tmp, ignore_errors=True)
print("ALL TESTS OK")

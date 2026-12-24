"""Тесты слотов поиска замен: БД, evaluate_message, доставка, воркер и UI.

Запуск:
    .\\.venv\\Scripts\\python.exe tests/test_slots.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["MULTIBOT_ALL_OFFERS_USER_IDS"] = "710000001"
os.environ["MULTIBOT_ZAMENY_ENABLED"] = "1"
os.environ["MULTIBOT_TARGET_TOPIC_ID"] = "1234"
os.environ["MULTIBOT_REPLY_TEXT"] = "Могу взять"
os.environ["MULTIBOT_REPLY_WITH_DETAILS"] = "1"
os.environ["MULTIBOT_HEARTBEAT_SEC"] = "3600"
os.environ["MULTIBOT_ZAMENY_AUTO_REPLY"] = "1"
os.environ["MULTIBOT_ADMIN_IDS"] = "710000002"
os.environ["ZAMENY_STAFF_IDS"] = "710000003"

import delivery_rules as rules  # noqa: E402
from availability import (  # noqa: E402
    CustomFreeDays,
    dump_custom_availability,
    parse_custom_text,
)
from multibot.db import Database  # noqa: E402
from multibot.notifier import _offer_fits_recipient, deliver_notification  # noqa: E402
from multibot.states import ConnectStates  # noqa: E402
from multibot.ui import (  # noqa: E402
    main_menu_kb,
    slot_kb,
    slot_menu_text,
    slots_kb,
    slots_menu_text,
    status_text,
)
from multibot.zameny_worker import (  # noqa: E402
    OutboxNotifier,
    UserZamenyWorker,
    WorkerConfig,
    _WorkerZamenyBot,
)
from offer_kinds import KIND_ONE_TIME, KIND_PERMANENT  # noqa: E402
from offer_parser import MSK  # noqa: E402
from offer_slots import (  # noqa: E402
    MAX_SLOTS,
    SlotSpec,
    UserSlot,
    build_slot_specs,
    format_slot_summary,
    format_slots_summary,
    slot_accepts_kind_info,
    slot_accepts_offer,
)
from zameny_bot import (  # noqa: E402
    BotStore,
    IncomingJob,
    MultibotNotifier,
    evaluate_message,
    pick_reply_candidate,
)

KS = 710000001
ADMIN = 710000002
U = 820
DAY = date(2026, 12, 21)  # понедельник
assert DAY.isoweekday() == 1, DAY
POSTED = datetime(2026, 12, 21, 12, 0, tzinfo=MSK)
DAYTIME = datetime(2026, 12, 21, 12, 0, tzinfo=MSK)

tmp = Path(tempfile.mkdtemp(prefix="slots_test_"))
db_path = tmp / "multibot.sqlite3"
db = Database(db_path)


def add_user(uid: int, *, tg: bool = True, tet: bool = True, tracked=None):
    db.upsert_user(uid, f"u{uid}", f"U{uid}")
    if tg:
        db.set_tg_session(uid, "enc", uid, f"u{uid}", f"U{uid}")
    if tet:
        db.set_tetrika_cookie(uid, "enc", "ok")
    if tracked is not None:
        db.set_tracked_subjects(uid, tracked)
    return db.get_user(uid)


# ---------------------------------------------------------------------------
# 1) БД: слоты, лимит, синхронизация legacy, миграция, пустой список
# ---------------------------------------------------------------------------
u = add_user(801)
assert u is not None and len(u.slots) == 1, u
slot1 = u.slots[0]
assert slot1.source_value == "schedule" and slot1.title == ""
assert slot1.allowed_kinds_list == ["one_time", "permanent"]
assert slot1.increased_only_value is False
assert slot1.position == 0

# legacy-сеттеры меняют первый слот
db.set_custom_availability(801, '{"1":[["19:00","21:00"]]}', mode="custom")
db.set_offer_kinds(801, ["permanent"])
db.set_offer_increased_only(801, True)
u = db.get_user(801)
s1 = u.slots[0]
assert s1.source_value == "custom" and s1.custom_windows == {1: [(1140, 1260)]}
assert s1.allowed_kinds_list == ["permanent"] and s1.increased_only_value is True
assert u.availability_mode_value == "custom"
assert u.offer_kinds_list == ["permanent"] and u.offer_increased_only_value is True

# создание/обновление второго слота, синхронизация legacy остаётся по первому
custom_raw = dump_custom_availability(parse_custom_text("сб 10:00-15:00"))
s2 = db.create_slot(
    801,
    title="Выходные только постоянные",
    source="custom",
    custom_availability=custom_raw,
    offer_kinds=["permanent", "permanent"],
    offer_increased_only=True,
)
assert s2 is not None and s2.id != s1.id
assert s2.source_value == "custom" and s2.custom_windows == {6: [(600, 900)]}
assert s2.allowed_kinds_list == ["permanent"] and s2.increased_only_value is True
u = db.get_user(801)
assert len(u.slots) == 2 and [s.id for s in u.slots] == [s1.id, s2.id]
assert u.slots[0].source_value == "custom" and u.slots[0].allowed_kinds_list == ["permanent"]
# custom без промежутков откатывается на расписание
s3 = db.create_slot(801, title="Пустой", source="custom", offer_kinds=["one_time"])
assert s3 is not None and s3.source_value == "schedule"
assert db.update_slot(s3.id, tg_user_id=999, title="Чужой") is None
assert db.get_user_slot(999, s3.id) is None
upd = db.update_slot(
    s3.id, tg_user_id=801, title="  Утро  ", offer_kinds=["one_time"],
    offer_increased_only=True,
)
assert upd is not None and upd.title == "Утро" and upd.increased_only_value is True
assert db.delete_slot(s3.id, tg_user_id=999) is False
assert db.delete_slot(s3.id, tg_user_id=801) is True
assert db.get_slot(s3.id) is None
assert len(db.get_user(801).slots) == 2

# лимит слотов
add_user(802)
for _ in range(MAX_SLOTS - 1):
    assert db.create_slot(802) is not None
assert len(db.get_user(802).slots) == MAX_SLOTS
assert db.create_slot(802) is None

# удалённые все слоты не воссоздаются даже после перезапуска БД
add_user(803)
for sl in db.get_user(803).slots:
    assert db.delete_slot(sl.id, tg_user_id=803) is True
assert not db.get_user(803).slots
u803 = db.get_user(803)
assert u803.availability_mode_value == "schedule"
assert "слоты не настроены" in status_text(u803)
assert "слоты не настроены" in format_slots_summary(u803.slots)

db.close()
db = Database(db_path)
assert not db.get_user(803).slots, "удалённые слоты не должны воссоздаваться"
assert len(db.get_user(801).slots) == 2
print("db slots OK")

# миграция старой БД: одна legacy-настройка -> один слот
old_path = tmp / "old_multibot.sqlite3"
con = sqlite3.connect(str(old_path))
con.executescript(
    """
    CREATE TABLE users (
        tg_user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        tg_session_enc TEXT,
        tg_account_id INTEGER,
        tg_account_username TEXT,
        tg_account_name TEXT,
        tg_chat_ok INTEGER,
        tg_chat_status TEXT,
        tg_chat_checked_at TEXT,
        tetrika_cookie_enc TEXT,
        tetrika_status TEXT,
        tetrika_checked_at TEXT,
        auto_reply INTEGER NOT NULL DEFAULT 0,
        tracked_subjects TEXT,
        availability_mode TEXT NOT NULL DEFAULT 'schedule',
        custom_availability TEXT,
        offer_kinds TEXT,
        offer_increased_only INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """
)
con.execute(
    """
    INSERT INTO users
        (tg_user_id, username, first_name, created_at, updated_at,
         availability_mode, custom_availability, offer_kinds, offer_increased_only)
    VALUES (810, 'old', 'Old', 't', 't', 'custom', ?, ?, 1)
    """,
    (dump_custom_availability({3: [(960, 1200)]}), json.dumps(["permanent"])),
)
con.commit()
con.close()
old_db = Database(old_path)
u810 = old_db.get_user(810)
assert u810 is not None and len(u810.slots) == 1
migrated = u810.slots[0]
assert migrated.source_value == "custom" and migrated.custom_windows == {3: [(960, 1200)]}
assert migrated.allowed_kinds_list == ["permanent"] and migrated.increased_only_value is True
old_db.close()
old_db = Database(old_path)
assert len(old_db.get_user(810).slots) == 1
old_db.close()
print("migration OK")


# ---------------------------------------------------------------------------
# 2) evaluate_message: несколько слотов, комбинация schedule + custom,
#    отчёты по слотам, пустой список, legacy-формат одного слота
# ---------------------------------------------------------------------------
def schedule_free(start_h: int = 16, end_h: int = 21) -> dict:
    return {
        DAY: [
            (
                datetime(2026, 12, 21, start_h, 0, tzinfo=MSK),
                datetime(2026, 12, 21, end_h, 0, tzinfo=MSK),
            )
        ]
    }


SCHED_FREE = schedule_free()
SLOTS_2 = [
    UserSlot(
        id=1,
        title="Разовые по расписанию",
        source="schedule",
        offer_kinds=json.dumps(["one_time"]),
        offer_increased_only=0,
    ),
    UserSlot(
        id=2,
        title="Постоянные повышенные",
        source="custom",
        custom_availability=dump_custom_availability({1: [(1140, 1230)]}),
        offer_kinds=json.dumps(["permanent"]),
        offer_increased_only=1,
    ),
]
SPECS_2 = build_slot_specs(SLOTS_2, base_free=SCHED_FREE, reserved=[])
assert [s.title for s in SPECS_2] == ["Разовые по расписанию", "Постоянные повышенные"]
assert SPECS_2[0].source == "schedule" and SPECS_2[1].source == "custom"

T_ONE = "Замена\n21.12.2026 Python 17:00-18:00 (60 минут)"
T_PERM_INC = (
    "Постоянная замена\nПОВЫШЕННАЯ ВЫПЛАТА\n"
    "21.12.2026 Python 19:00-20:00 (60 минут)"
)
T_PERM = "Постоянная замена\n21.12.2026 Python 19:00-20:00 (60 минут)"
T_ONE_MORNING = "Замена\n21.12.2026 Python 14:00-15:00 (60 минут)"
T_MIXED = (
    "Замена\nПОВЫШЕННАЯ ВЫПЛАТА\n"
    "21.12.2026 Python 17:00-18:00 (60 минут)\n"
    "Постоянная замена\n21.12.2026 Python 19:00-20:00 (60 минут)"
)


def ev(text: str, mid: int, **kw):
    return evaluate_message(
        text=text,
        posted_at=POSTED,
        message_id=mid,
        sender_id=next(iter(__import__("offer_parser").STAFF_IDS)),
        reply_to=None,
        this_chat_id=-1001234567890,
        topic_id=1234,
        **kw,
    )


# только разовая в окне расписания — проходит слот 1, не проходит слот 2
d1 = ev(T_ONE, 101, slots=SPECS_2)
assert d1.status == "ok", d1.report_text
assert len(d1.slot_results) == 2
assert d1.slot_results[0].is_ok and not d1.slot_results[1].is_ok
assert d1.slot_results[0].ok_units and d1.slot_results[1].excluded_kinds
assert "Подходящие слоты (1 из 2)" in d1.report_text
assert "«Разовые по расписанию»" in d1.report_text
assert "Другие слоты не подошли" in d1.report_text
assert "«Постоянные повышенные»" in d1.report_text
assert pick_reply_candidate(d1) is not None
assert pick_reply_candidate(d1).start == datetime(2026, 12, 21, 17, 0, tzinfo=MSK)

# постоянная повышенная в своих промежутках — проходит слот 2, не слот 1
d2 = ev(T_PERM_INC, 102, slots=SPECS_2)
assert d2.status == "ok", d2.report_text
assert not d2.slot_results[0].is_ok and d2.slot_results[1].is_ok
assert d2.slot_results[1].ok_units[0].slots[0].kind == "постоянная"
assert "💰 повышенная выплата" in d2.report_text
assert "1 из 2" in d2.report_text

# постоянная без повышенной — не подходит ни одному слоту (оба отсеяны фильтром)
d3 = ev(T_PERM, 103, slots=SPECS_2)
assert d3.status == "excluded", d3.report_text
assert "ВНЕ ФИЛЬТРА" in d3.report_text and "без повыш. выплаты" in d3.report_text
assert "«Постоянные повышенные»" in d3.report_text
assert "«Разовые по расписанию»" in d3.report_text
assert "тип выключен" in d3.report_text

# разовая вне окна расписания и вне своих промежутков — rejected по времени
d4 = ev(T_ONE_MORNING, 104, slots=SPECS_2)
assert d4.status == "rejected", d4.report_text
assert "не помещается" in d4.report_text, d4.report_text

# смешанное сообщение: разовая проходит слот 1, постоянная — слот 2
d5 = ev(T_MIXED, 105, slots=SPECS_2)
assert d5.status == "ok", d5.report_text
assert d5.slot_results[0].is_ok and d5.slot_results[1].is_ok
assert "Подходящие слоты (2 из 2)" in d5.report_text
assert not d5.excluded_kinds, d5.excluded_kinds
avail_mixed = MultibotNotifier._availability_from_decision(d5)
assert avail_mixed is not None
parts = [p for unit in avail_mixed["units"] for p in unit.get("parts", [])]
assert {p["kind"] for p in parts} == {"замена", "постоянная"}, parts
# у обоих элементов заявки пометка повышенной выплаты (message-level)
assert all(p["increased_rate"] for p in parts), parts

# пустой список слотов — заявки не подходят, отчёт предупреждает
d_empty = ev(T_ONE, 106, slots=[])
assert d_empty.status == "excluded" and d_empty.no_slots is True, d_empty.report_text
assert "ВНЕ ФИЛЬТРА" in d_empty.report_text
assert "Слоты поиска замен не настроены" in d_empty.report_text
assert not d_empty.slot_results and not d_empty.ok_units

# один слот в новом API сохраняет прежний вид отчёта (без списка слотов)
legacy = ev(T_ONE, 107, free_by_day=SCHED_FREE, allowed_kinds=["one_time"])
single = ev(T_ONE, 108, slots=[SPECS_2[0]])
assert legacy.status == "ok" and single.status == "ok"
assert "Подходящие слоты" not in single.report_text
assert "🎯 21.12 17:00-18:00" in single.report_text
assert "окно Ксении" in single.report_text
legacy_ex = ev(T_PERM_INC, 109, free_by_day=SCHED_FREE, allowed_kinds=["one_time"])
single_ex = ev(T_PERM_INC, 110, slots=[SPECS_2[0]])
assert legacy_ex.status == "excluded" and single_ex.status == "excluded"
assert "ВНЕ ФИЛЬТРА" in single_ex.report_text
assert "только разовые" in single_ex.report_text
assert "Типы: постоянная (тип выключен) ×1" in single_ex.report_text, single_ex.report_text

# брони уже взятых уроков вычитаются и из расписания, и из своих промежутков
reserved = [
    (
        datetime(2026, 12, 21, 17, 0, tzinfo=MSK),
        datetime(2026, 12, 21, 18, 0, tzinfo=MSK),
    )
]
specs_reserved = build_slot_specs(SLOTS_2, base_free=SCHED_FREE, reserved=reserved)
d_res = ev(T_ONE, 111, slots=specs_reserved)
assert d_res.status == "rejected", d_res.report_text
assert "не помещается" in d_res.report_text

# свои окна тоже учитывают резервы (CustomFreeDays reserved)
own = UserSlot(
    id=3,
    title="Свои 16-20",
    source="custom",
    custom_availability=dump_custom_availability({1: [(960, 1200)]}),
    offer_kinds=json.dumps(["one_time", "permanent"]),
)
spec_own = build_slot_specs([own], reserved=reserved)[0]
d_own_ok = ev(T_ONE, 112, slots=[spec_own])
assert d_own_ok.status == "rejected", d_own_ok.report_text
specs_own_no_res = build_slot_specs([own], reserved=[])
assert ev(T_ONE, 113, slots=specs_own_no_res).status == "ok"

# нераспознанная заявка и не-заявка
d_unparsed = ev("просто текст без заявки", 114, slots=SPECS_2)
assert d_unparsed.status in {"ignored", "unparsed"}, d_unparsed.status
print("evaluate slots OK")


# ---------------------------------------------------------------------------
# 3) Доставка уведомлений: проверка всех слотов получателя
# ---------------------------------------------------------------------------
class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


class FakeCache:
    def __init__(self, windows):
        self.windows = windows

    async def get(self, uid):
        return self.windows, None


def queue_offer(uid: int, mid: int, status: str, payload: dict | None, *, key: str | None = None) -> dict:
    dedupe = key or f"slot-test:{mid}:{status}"
    db.enqueue_notification(
        uid,
        "OFFER TEST",
        kind="offer",
        subject="Python",
        payload=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
        dedupe_key=dedupe,
    )
    row = db._conn.execute(
        "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key=?",
        (uid, dedupe),
    ).fetchone()
    assert row is not None
    return dict(row)


def offer_payload_from(d, *, status: str | None = None) -> dict:
    payload = {
        "message_id": d.message_id,
        "status": status or d.status,
        "subjects": sorted(d.subjects),
        "offer_kinds": ["one_time", "permanent"],
        "increased_rate": True,
    }
    avail = MultibotNotifier._availability_from_decision(d)
    if avail is not None:
        payload["availability"] = avail
    return payload


# пользователь 820: слот 1 — расписание + разовые; слот 2 — свои промежутки +
# постоянные с повышенной выплатой
add_user(U, tracked=["Python"])
db.set_offer_kinds(U, ["one_time"])
db.set_offer_increased_only(U, False)
s2_820 = db.create_slot(
    U,
    title="Вечер постоянные",
    source="custom",
    custom_availability=dump_custom_availability({1: [(1140, 1230)]}),
    offer_kinds=["permanent"],
    offer_increased_only=True,
)
assert len(db.get_user(U).slots) == 2
user_slots_820 = list(db.get_user(U).slots)
specs_820 = build_slot_specs(user_slots_820, base_free=None, reserved=[])

# разовая из расписания: подходит по слотам; доставка с окном расписания 16-21
d_820_one = ev(T_ONE, 201, slots=specs_820)
assert d_820_one.status == "ok"
row_one = queue_offer(U, 201, "ok", offer_payload_from(d_820_one))
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_one, free_cache=FakeCache({}), now=DAYTIME)
) == "filtered"  # пустое расписание — слот 1 не подходит, слот 2 не тот тип
assert "не подходит ни под один слот" in (db._conn.execute(
    "SELECT error FROM notifications WHERE id=?", (row_one["id"],)
).fetchone()["error"] or "")
row_one2 = queue_offer(U, 202, "ok", offer_payload_from(d_820_one), key="slot-test:202:ok")
fb_one = FakeBot()
assert asyncio.run(
    deliver_notification(fb_one, db, row_one2, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "sent"
assert fb_one.sent and fb_one.sent[-1][0] == U

# постоянная повышенная в своих промежутках: расписание может быть пустым
d_820_perm = ev(T_PERM_INC, 203, slots=specs_820)
assert d_820_perm.status == "ok"
row_perm = queue_offer(U, 203, "ok", offer_payload_from(d_820_perm))
fb_perm = FakeBot()
assert asyncio.run(
    deliver_notification(fb_perm, db, row_perm, free_cache=FakeCache({}), now=DAYTIME)
) == "sent"
assert fb_perm.sent and fb_perm.sent[-1][0] == U

# пользователь поменял слоты, пока уведомление ждало очереди: доставка фильтрует
row_recheck = queue_offer(U, 204, "ok", offer_payload_from(d_820_one), key="slot-test:204:ok")
db.set_offer_kinds(U, ["permanent"])
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_recheck, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "filtered"
db.set_offer_kinds(U, ["one_time"])

# пустой список слотов: доставка заявок запрещена
add_user(821, tracked=["Python"])
for sl in db.get_user(821).slots:
    db.delete_slot(sl.id, tg_user_id=821)
row_no_slots = queue_offer(821, 205, "ok", {"message_id": 205, "status": "ok", "subjects": ["Python"]})
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_no_slots, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "filtered"
assert "слоты поиска замен не настроены" in (db._conn.execute(
    "SELECT error FROM notifications WHERE id=?", (row_no_slots["id"],)
).fetchone()["error"] or "")

# точная проверка типа/выплаты по элементам заявки (parts) в смешанном сообщении
add_user(822, tracked=["Python"])
db.set_custom_availability(822, dump_custom_availability({1: [(960, 1260)]}), mode="schedule")
# унаследовали schedule + оба типа; сделаем только разовые + повышенная выплата
db.set_offer_kinds(822, ["one_time"])
db.set_offer_increased_only(822, True)
mixed_payload = {
    "message_id": 206,
    "status": "ok",
    "subjects": ["Python"],
    # верхнеуровневые поля (legacy-fallback) нарочно «широкие»:
    "offer_kinds": ["one_time", "permanent"],
    "increased_rate": True,
    "availability": {
        "posted_at": POSTED.isoformat(),
        "units": [
            {
                "intervals": [
                    [
                        datetime(2026, 12, 21, 17, 0, tzinfo=MSK).isoformat(),
                        datetime(2026, 12, 21, 18, 0, tzinfo=MSK).isoformat(),
                    ]
                ],
                "parts": [{"kind": "замена", "increased_rate": False}],
            },
            {
                "intervals": [
                    [
                        datetime(2026, 12, 21, 19, 0, tzinfo=MSK).isoformat(),
                        datetime(2026, 12, 21, 20, 0, tzinfo=MSK).isoformat(),
                    ]
                ],
                "parts": [{"kind": "постоянная", "increased_rate": True}],
            },
        ],
        "flex": [],
    },
}
row_mixed = queue_offer(822, 206, "ok", mixed_payload)
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_mixed, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "filtered"  # разовая без повышенной, постоянная не разрешена
# разрешаем разовые без требования выплаты — подходит первая часть
db.set_offer_increased_only(822, False)
row_mixed2 = queue_offer(822, 206, "ok", mixed_payload, key="slot-test:206:ok:2")
fb_mixed = FakeBot()
assert asyncio.run(
    deliver_notification(fb_mixed, db, row_mixed2, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "sent"
# только постоянные + повышенная — подходит вторая часть (без расписания: свои окна)
db.set_offer_kinds(822, ["permanent"])
db.set_offer_increased_only(822, True)
db.set_custom_availability(822, dump_custom_availability({1: [(1140, 1215)]}), mode="custom")
row_mixed3 = queue_offer(822, 206, "ok", mixed_payload, key="slot-test:206:ok:3")
fb_mixed3 = FakeBot()
assert asyncio.run(
    deliver_notification(fb_mixed3, db, row_mixed3, free_cache=FakeCache({}), now=DAYTIME)
) == "sent"
# если включить только постоянные БЕЗ повышенной — вторая часть всё равно проходит,
# а если запретить обе части (типы выключены) — фильтруется
db.set_offer_kinds(822, [])
row_mixed4 = queue_offer(822, 206, "ok", mixed_payload, key="slot-test:206:ok:4")
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_mixed4, free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "filtered"

# legacy payload без элементов: fallback на верхнеуровневые offer_kinds/increased_rate
db.set_offer_kinds(822, ["one_time"])
db.set_offer_increased_only(822, False)
db.set_custom_availability(822, None, mode="schedule")
legacy_payload = {
    "message_id": 207,
    "status": "ok",
    "subjects": ["Python"],
    "offer_kinds": ["permanent"],
    "increased_rate": True,
}
row_legacy = queue_offer(822, 207, "ok", legacy_payload)
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_legacy, free_cache=FakeCache({}), now=DAYTIME)
) == "filtered"
db.set_offer_kinds(822, ["permanent"])
db.set_offer_increased_only(822, True)
row_legacy2 = queue_offer(822, 207, "ok", legacy_payload, key="slot-test:207:ok:2")
fb_leg = FakeBot()
assert asyncio.run(
    deliver_notification(fb_leg, db, row_legacy2, free_cache=FakeCache({}), now=DAYTIME)
) == "sent"

# получатель «всех заявок» (Ксения): время не проверяется, но фильтр типов слотов
# проверяется точно по элементам заявки
add_user(KS, tracked=None)
db.set_offer_kinds(KS, ["one_time"])
db.set_offer_increased_only(KS, True)
row_ks_mixed = queue_offer(KS, 208, "ok", mixed_payload)
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_ks_mixed, free_cache=None, now=DAYTIME)
) == "filtered"
assert "типу замены / выплате" in (db._conn.execute(
    "SELECT error FROM notifications WHERE id=?", (row_ks_mixed["id"],)
).fetchone()["error"] or "")
db.set_offer_increased_only(KS, False)
row_ks_mixed2 = queue_offer(KS, 208, "ok", mixed_payload, key="slot-test:208:ok:2")
fb_ks = FakeBot()
assert asyncio.run(
    deliver_notification(fb_ks, db, row_ks_mixed2, free_cache=None, now=DAYTIME)
) == "sent"
assert fb_ks.sent and fb_ks.sent[-1][0] == KS

# всегда-получатель: пустой список слотов тоже запрещает offer
row_ks_empty = None
for sl in db.get_user(KS).slots:
    db.delete_slot(sl.id, tg_user_id=KS)
row_ks_empty = queue_offer(KS, 209, "ok", mixed_payload)
assert asyncio.run(
    deliver_notification(FakeBot(), db, row_ks_empty, free_cache=None, now=DAYTIME)
) == "filtered"
# вернём слот Ксении для дальнейших проверок
db.ensure_default_slot(KS)
print("notifier slots OK")


# ---------------------------------------------------------------------------
# 4) OutboxNotifier / _WorkerZamenyBot: автоответ, уведомления, пустые слоты
# ---------------------------------------------------------------------------
class FakeClient:
    def __init__(self):
        self.requests = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=9001)


class FakeSchedule:
    def __init__(self, free):
        self.free = free
        self.refreshes = 0

    def snapshot(self):
        return self.free

    async def ensure_fresh(self, *, force=False):
        self.refreshes += 1

    def health(self):
        return {"updated_at": datetime.now(MSK), "refresh_error": None, "days": 1}


def make_job(mid: int, text: str) -> IncomingJob:
    return IncomingJob(
        message_id=mid,
        chat_id=-1001234567890,
        topic_id=1234,
        sender_id=710000003,
        reply_to=None,
        text=text,
        message_date=datetime(2026, 12, 21, 12, 0, tzinfo=MSK),
        handler_wall=0.0,
        handler_mono=0.0,
        delivery_lag_ms=0.0,
    )


def make_worker_bot(uid: int, free: dict):
    store = BotStore(tmp / f"store_{uid}.sqlite3")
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
    adapter = FakeSchedule(free)
    bot = _WorkerZamenyBot(
        adapter=adapter,
        db=db,
        user_id=uid,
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
        multibot_notifier=OutboxNotifier(db, user_id=uid, admin_ids=(ADMIN,)),
        availability_mode="schedule",
        custom_windows={},
        subject_provider=lambda: set(db.get_user(uid).tracked_subjects_list),
        now_provider=lambda: datetime(2026, 12, 21, 12, 0, tzinfo=MSK),
    )
    return bot, client, store


W = 830
add_user(W, tracked=["Python"])
db.set_offer_kinds(W, ["one_time"])
db.set_offer_increased_only(W, False)
db.create_slot(
    W,
    title="Постоянные вечером",
    source="custom",
    custom_availability=dump_custom_availability({1: [(1140, 1230)]}),
    offer_kinds=["permanent"],
    offer_increased_only=True,
)
bot_w, client_w, store_w = make_worker_bot(W, SCHED_FREE)

res_w1 = asyncio.run(bot_w.process_job(make_job(12001, T_ONE)))
assert res_w1.status == "ok" and res_w1.reply_sent, res_w1.report_text
assert len(client_w.requests) == 1
row_w1 = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:12001:ok'",
    (W,),
).fetchone()
assert row_w1 is not None and row_w1["status"] == "pending"
payload_w1 = json.loads(row_w1["payload"])
assert payload_w1["availability"]["units"][0]["parts"] == [
    {"kind": "замена", "increased_rate": False}
]
fb_w1 = FakeBot()
assert asyncio.run(
    deliver_notification(fb_w1, db, dict(row_w1), free_cache=FakeCache(SCHED_FREE), now=DAYTIME)
) == "sent"
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:12001:ok'",
    (ADMIN,),
).fetchone() is not None

# постоянная без повышенной не подходит ни одному слоту: нет автоответа, нет offer
res_w2 = asyncio.run(bot_w.process_job(make_job(12002, T_PERM)))
assert res_w2.status == "excluded", res_w2.report_text
assert not res_w2.reply_sent and len(client_w.requests) == 1
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:12002:excluded'",
    (W,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:12002:excluded'",
    (ADMIN,),
).fetchone() is not None

# постоянная повышенная в своих промежутках: автоответ есть, доставка идёт даже
# при пустом расписании Тетрики (слот 2 — свои промежутки)
res_w3 = asyncio.run(bot_w.process_job(make_job(12003, T_PERM_INC)))
assert res_w3.status == "ok" and res_w3.reply_sent, res_w3.report_text
assert len(client_w.requests) == 2
row_w3 = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:12003:ok'",
    (W,),
).fetchone()
assert row_w3 is not None
fb_w3 = FakeBot()
assert asyncio.run(
    deliver_notification(fb_w3, db, dict(row_w3), free_cache=FakeCache({}), now=DAYTIME)
) == "sent"

# статус-сводка воркера показывает слоты
worker_meta = UserZamenyWorker.__new__(UserZamenyWorker)
worker_meta.db = db
worker_meta.user_id = W
worker_meta.me = SimpleNamespace(first_name="U", username=f"u{W}", user_id=W)
worker_meta.bot = bot_w
worker_meta.adapter = None
summary_w = worker_meta.status_summary()
assert "слоты:" in summary_w and "Постоянные вечером" in summary_w, summary_w
store_w.close()

# пустой список слотов у пользователя: воркер ничего не берёт и не шлёт offer
E = 831
add_user(E, tracked=["Python"])
for sl in db.get_user(E).slots:
    db.delete_slot(sl.id, tg_user_id=E)
bot_e, client_e, store_e = make_worker_bot(E, SCHED_FREE)
res_e = asyncio.run(bot_e.process_job(make_job(12010, T_ONE)))
assert res_e is not None and res_e.status == "excluded" and res_e.no_slots is True
assert not res_e.reply_sent and not client_e.requests
assert "Слоты поиска замен не настроены" in res_e.report_text
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key LIKE 'offer:12010:%'",
    (E,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='report:12010:excluded'",
    (ADMIN,),
).fetchone() is not None
store_e.close()
print("worker slots OK")


# ---------------------------------------------------------------------------
# 5) MultibotNotifier: пустые слоты, комбинированные слоты, payload
# ---------------------------------------------------------------------------
# 822 сейчас permanent+increased, schedule; 205 удалён? проверим пустые слоты на 821
runner = MultibotNotifier(db_path)
d_mn = ev(T_ONE, 210, slots=SPECS_2)
# 822 не подходит по типам (permanent), но 821 с пустыми слотами не должен получить;
# 830 (schedule one_time + custom permanent inc) подходит; 820 (one_time + perm inc) тоже
queued = runner.enqueue_offer(d_mn)
assert queued >= 1, queued
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:210:ok'",
    (821,),
).fetchone() is None
assert db._conn.execute(
    "SELECT 1 FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:210:ok'",
    (W,),
).fetchone() is not None
row_mn = db._conn.execute(
    "SELECT * FROM notifications WHERE tg_user_id=? AND dedupe_key='offer:210:ok'",
    (W,),
).fetchone()
assert row_mn is not None and "availability" in json.loads(row_mn["payload"])
runner.close()
print("MultibotNotifier slots OK")


# ---------------------------------------------------------------------------
# 6) UI слотов: меню, клавиатуры, создание/редактирование/удаление, аудит
# ---------------------------------------------------------------------------
from multibot.slots_flow import (  # noqa: E402
    cb_slot_add,
    cb_slot_custom,
    cb_slot_del,
    cb_slot_del_yes,
    cb_slot_kind,
    cb_slot_open,
    cb_slot_rate,
    cb_slot_src,
    cb_slot_title,
    cb_slots_menu,
    cmd_slots,
    msg_slot_custom,
    msg_slot_title,
)


class FakeCbMessage:
    def __init__(self):
        self.edits = []
        self.answers = []
        self.chat = SimpleNamespace(id=1)

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))

    async def answer(self, text, **kw):
        self.answers.append((text, kw))


class FakeCallback:
    def __init__(self, data: str, uid: int = 840):
        self.data = data
        self.from_user = SimpleNamespace(id=uid, username=f"u{uid}", first_name="U")
        self.message = FakeCbMessage()
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append((text, kw))


class FakeMessage:
    def __init__(self, text: str, uid: int = 840):
        self.text = text
        self.from_user = SimpleNamespace(id=uid, username=f"u{uid}", first_name="U")
        self.answers = []

    async def answer(self, text, **kw):
        self.answers.append((text, kw))


class FakeState:
    def __init__(self):
        self.state = None
        self.data = {}

    async def clear(self):
        self.state = None
        self.data = {}

    async def set_state(self, state):
        self.state = state

    async def update_data(self, **kw):
        self.data.update(kw)

    async def get_data(self):
        return dict(self.data)


U840 = 840
add_user(U840, tracked=["Python"])
u840 = db.get_user(U840)
assert len(u840.slots) == 1
menu_text = slots_menu_text(u840)
assert "Слоты поиска замен" in menu_text and "Слот 1" in menu_text
assert "разовые и постоянные" in menu_text
menu_kb = slots_kb(u840)
menu_cbs = [b.callback_data for row in menu_kb.inline_keyboard for b in row]
assert f"slot_open:{u840.slots[0].id}" in menu_cbs
assert "slot_add" in menu_cbs and "menu" in menu_cbs
assert all(len(c.encode()) <= 64 for c in menu_cbs), menu_cbs
assert "slots_menu" in [
    b.callback_data for row in main_menu_kb(u840).inline_keyboard for b in row
]

# команда /slots
cmd_msg = FakeMessage("/slots")
asyncio.run(cmd_slots(cmd_msg, db))
assert cmd_msg.answers and "Слоты поиска замен" in cmd_msg.answers[-1][0]
assert "slot_add" in [
    b.callback_data
    for row in cmd_msg.answers[-1][1]["reply_markup"].inline_keyboard
    for b in row
]

# cb_slots_menu: список, состояние очищается
state = FakeState()
state.state = ConnectStates.waiting_slot_title
cb = FakeCallback("slots_menu", uid=U840)
asyncio.run(cb_slots_menu(cb, state, db))
assert state.state is None
assert cb.message.edits and "Слоты поиска замен" in cb.message.edits[-1][0]

# добавление слота (аудит + лимит)
cb_add = FakeCallback("slot_add", uid=U840)
asyncio.run(cb_slot_add(cb_add, state, db))
u840 = db.get_user(U840)
assert len(u840.slots) == 2
added = u840.slots[1]
assert added.title == "" and added.source_value == "schedule"
assert cb_add.message.edits and "Слот добавлен" in cb_add.message.edits[-1][0]
cb_add.message.edits.clear()
audit_row = db._conn.execute(
    "SELECT action, details FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()
assert audit_row["action"] == "slot_created" and str(added.id) in audit_row["details"]

# открытие слота
cb_open = FakeCallback(f"slot_open:{added.id}", uid=U840)
asyncio.run(cb_slot_open(cb_open, state, db))
assert cb_open.message.edits and f"Слот «Слот 2»" in cb_open.message.edits[-1][0]
sl_kb = slot_kb(u840, added)
sl_cbs = [b.callback_data for row in sl_kb.inline_keyboard for b in row]
assert all(len(c.encode()) <= 64 for c in sl_cbs), sl_cbs
assert f"slot_kind:{added.id}:one_time" in sl_cbs
assert f"slot_kind:{added.id}:permanent" in sl_cbs
assert f"slot_rate:{added.id}:on" in sl_cbs
assert f"slot_del:{added.id}" in sl_cbs and "slots_menu" in sl_cbs

# название слота: ввод и обрезка до 40 символов
cb_title = FakeCallback(f"slot_title:{added.id}", uid=U840)
asyncio.run(cb_slot_title(cb_title, state, db))
assert state.state == ConnectStates.waiting_slot_title
assert state.data["slot_id"] == added.id
assert cb_title.message.edits and "Название слота" in cb_title.message.edits[-1][0]
msg_title = FakeMessage("  Утро   выходные  ", uid=U840)
asyncio.run(msg_slot_title(msg_title, state, db))
assert state.state is None
assert db.get_slot(added.id).title == "Утро выходные"
assert msg_title.answers and "Название слота сохранено" in msg_title.answers[-1][0]
assert db._conn.execute(
    "SELECT action FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()["action"] == "slot_title_updated"

# источник «свои промежутки» без окон просит ввести промежутки, затем сохраняет
cb_src_custom = FakeCallback(f"slot_src:{added.id}:custom", uid=U840)
asyncio.run(cb_slot_src(cb_src_custom, state, db))
assert state.state == ConnectStates.waiting_slot_custom
assert cb_src_custom.message.edits and "Свои промежутки" in cb_src_custom.message.edits[-1][0]
# неверный ввод: ошибка, состояние не сбрасывается, слот не меняется
msg_bad = FakeMessage("ерунда", uid=U840)
asyncio.run(msg_slot_custom(msg_bad, state, db))
assert state.state == ConnectStates.waiting_slot_custom
assert msg_bad.answers and "Не получилось разобрать" in msg_bad.answers[-1][0]
assert db.get_slot(added.id).source_value == "schedule"
# верный ввод
msg_ok = FakeMessage("пн 16:00-20:00; сб 10:00-15:00", uid=U840)
asyncio.run(msg_slot_custom(msg_ok, state, db))
assert state.state is None
added = db.get_slot(added.id)
assert added.source_value == "custom"
assert added.custom_windows == {1: [(960, 1200)], 6: [(600, 900)]}
assert msg_ok.answers and "Промежутки слота сохранены" in msg_ok.answers[-1][0]
assert db._conn.execute(
    "SELECT action FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()["action"] == "slot_custom_updated"

# переключение источника на расписание и обратно (окна уже есть)
cb_src_sched = FakeCallback(f"slot_src:{added.id}:schedule", uid=U840)
asyncio.run(cb_slot_src(cb_src_sched, state, db))
assert db.get_slot(added.id).source_value == "schedule"
cb_src_back = FakeCallback(f"slot_src:{added.id}:custom", uid=U840)
asyncio.run(cb_slot_src(cb_src_back, state, db))
assert db.get_slot(added.id).source_value == "custom"
assert db._conn.execute(
    "SELECT action FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()["action"] == "slot_source_updated"

# типы и повышенная выплата на слоте
cb_kind = FakeCallback(f"slot_kind:{added.id}:permanent", uid=U840)
asyncio.run(cb_slot_kind(cb_kind, db))
assert db.get_slot(added.id).allowed_kinds_list == ["one_time"]
assert cb_kind.answers[-1][0] and "выключены" in cb_kind.answers[-1][0]
kind_labels = [
    b.text
    for row in cb_kind.message.edits[-1][1]["reply_markup"].inline_keyboard
    for b in row
]
assert "✅ Разовые" in kind_labels and "⬜ Постоянные" in kind_labels, kind_labels
cb_kind_on = FakeCallback(f"slot_kind:{added.id}:permanent", uid=U840)
asyncio.run(cb_slot_kind(cb_kind_on, db))
assert db.get_slot(added.id).allowed_kinds_list == ["one_time", "permanent"]
assert cb_kind_on.answers[-1][0] and "включены" in cb_kind_on.answers[-1][0]
kind_labels_on = [
    b.text
    for row in cb_kind_on.message.edits[-1][1]["reply_markup"].inline_keyboard
    for b in row
]
assert "✅ Постоянные" in kind_labels_on, kind_labels_on
cb_rate = FakeCallback(f"slot_rate:{added.id}:on", uid=U840)
asyncio.run(cb_slot_rate(cb_rate, db))
assert db.get_slot(added.id).increased_only_value is True
assert cb_rate.answers[-1][0] == "Только с повышенной выплатой"
rate_labels = [
    b.text
    for row in cb_rate.message.edits[-1][1]["reply_markup"].inline_keyboard
    for b in row
]
assert "✅ 💰 Только с повышенной выплатой" in rate_labels, rate_labels
cb_rate_off = FakeCallback(f"slot_rate:{added.id}:off", uid=U840)
asyncio.run(cb_slot_rate(cb_rate_off, db))
assert db.get_slot(added.id).increased_only_value is False
assert db._conn.execute(
    "SELECT action, details FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()["action"] == "slot_increased_only_updated"

# чужой пользователь не может удалить слот владельца
add_user(841, tracked=None)
cb_foreign = FakeCallback(f"slot_del_yes:{added.id}", uid=841)
asyncio.run(cb_slot_del_yes(cb_foreign, FakeState(), db))
assert db.get_slot(added.id) is not None
assert any("не найден" in (a[0] or "") for a in cb_foreign.answers), cb_foreign.answers

# удаление своего слота
cb_del = FakeCallback(f"slot_del:{added.id}", uid=U840)
asyncio.run(cb_slot_del(cb_del, db))
assert cb_del.message.edits and "Удалить слот" in cb_del.message.edits[-1][0]
cb_del_yes = FakeCallback(f"slot_del_yes:{added.id}", uid=U840)
asyncio.run(cb_slot_del_yes(cb_del_yes, state, db))
assert db.get_slot(added.id) is None
assert cb_del_yes.answers[-1][0] == "Слот удалён"
assert db._conn.execute(
    "SELECT action FROM audit_log WHERE tg_user_id=? ORDER BY id DESC LIMIT 1",
    (U840,),
).fetchone()["action"] == "slot_deleted"
assert len(db.get_user(U840).slots) == 1

# лимит из UI
for _ in range(MAX_SLOTS - 1):
    assert db.create_slot(841) is not None
cb_limit = FakeCallback("slot_add", uid=841)
asyncio.run(cb_slot_add(cb_limit, FakeState(), db))
assert any("Достигнут лимит" in (a[0] or "") for a in cb_limit.answers), cb_limit.answers

# пустой список в UI: меню и статус предупреждают
add_user(842, tracked=None)
for sl in db.get_user(842).slots:
    db.delete_slot(sl.id, tg_user_id=842)
u842 = db.get_user(842)
assert "Сейчас слотов нет" in slots_menu_text(u842)
assert "слоты не настроены" in status_text(u842)
assert "слоты не настроены" in format_slots_summary(u842.slots)

# максимум слотов с длинными названиями и промежутками на всю неделю:
# меню укладывается в лимит Telegram, кнопки — в лимит подписи и callback_data
full_windows = dump_custom_availability(
    {day: [(0, 1440)] for day in range(1, 8)}
)
long_title = ("Очень длинное <&> название слота " * 2)[:40]
for _ in range(MAX_SLOTS):
    assert db.create_slot(
        842,
        title=long_title,
        source="custom",
        custom_availability=full_windows,
        offer_kinds=["one_time", "permanent"],
        offer_increased_only=True,
    ) is not None
u842_full = db.get_user(842)
assert len(u842_full.slots) == MAX_SLOTS
full_menu = slots_menu_text(u842_full)
assert len(full_menu) <= 4096, len(full_menu)
open_kb = slots_kb(u842_full)
open_rows = [b for row in open_kb.inline_keyboard for b in row]
assert all(
    len(b.text.encode("utf-16-le")) // 2 <= 64 for b in open_rows
), [b.text for b in open_rows]
assert all(len(b.callback_data.encode("utf-8")) <= 64 for b in open_rows)
assert all("slot_open:" in b.callback_data for b in open_rows if b.text[:1].isdigit())
print("ui slots OK")

# --- точечные проверки helper-фильтров слотов ---
s_check = UserSlot(
    id=99,
    title="Проверка",
    source="custom",
    custom_availability=dump_custom_availability({1: [(1140, 1230)]}),
    offer_kinds=json.dumps(["permanent"]),
    offer_increased_only=1,
)
payload_check = {
    "availability": {
        "posted_at": POSTED.isoformat(),
        "units": [
            {
                "intervals": [
                    [
                        datetime(2026, 12, 21, 19, 0, tzinfo=MSK).isoformat(),
                        datetime(2026, 12, 21, 20, 0, tzinfo=MSK).isoformat(),
                    ]
                ],
                "parts": [{"kind": "постоянная", "increased_rate": True}],
            }
        ],
        "flex": [],
    }
}
assert slot_accepts_kind_info(s_check, payload_check) is True
assert slot_accepts_offer(
    s_check,
    payload_check,
    payload_check["availability"],
    CustomFreeDays(s_check.custom_windows),
) is True
bad_payload = {
    "availability": {
        "posted_at": POSTED.isoformat(),
        "units": [
            {
                "intervals": [
                    [
                        datetime(2026, 12, 21, 19, 0, tzinfo=MSK).isoformat(),
                        datetime(2026, 12, 21, 20, 0, tzinfo=MSK).isoformat(),
                    ]
                ],
                "parts": [{"kind": "постоянная", "increased_rate": False}],
            }
        ],
        "flex": [],
    }
}
assert slot_accepts_kind_info(s_check, bad_payload) is False
assert slot_accepts_offer(
    s_check,
    bad_payload,
    bad_payload["availability"],
    CustomFreeDays(s_check.custom_windows),
) is False
print("slot helpers OK")

store_w.close()
db.close()
shutil.rmtree(tmp, ignore_errors=True)
print("ALL SLOTS TESTS OK")

"""Тесты очереди автоответов: одна заявка — один ответ, порядок педагогов.

Запуск:
    .\\.venv\\Scripts\\python.exe tests/test_reply_queue.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

KS = 720000001
ADMIN = 720000002
STAFF = 720000003
B = 720000201
C = 720000202
TEACHER = 720000299

CHAT = -1001234567890
MAIN = 1234
INDIV = 5678

os.environ["MULTIBOT_ALL_OFFERS_USER_IDS"] = str(KS)
os.environ["MULTIBOT_REPLY_QUEUE_USER_IDS"] = ""
os.environ["MULTIBOT_ZAMENY_ENABLED"] = "1"
os.environ["MULTIBOT_TARGET_TOPIC_ID"] = str(MAIN)
os.environ["MULTIBOT_INDIV_TOPIC_ID"] = str(INDIV)
os.environ["MULTIBOT_REPLY_TEXT"] = "Могу взять"
os.environ["MULTIBOT_REPLY_WITH_DETAILS"] = "1"
os.environ["MULTIBOT_HEARTBEAT_SEC"] = "3600"
os.environ["MULTIBOT_ADMIN_DIGEST_SEC"] = "3600"
os.environ["MULTIBOT_SCHEDULE_REFRESH_SEC"] = "300"
os.environ["MULTIBOT_ZAMENY_SCAN_SEC"] = "60"
os.environ["MULTIBOT_ADMIN_IDS"] = str(ADMIN)
os.environ["ZAMENY_STAFF_IDS"] = str(STAFF)
os.environ.pop("MULTIBOT_ZAMENY_AUTO_REPLY", None)

import delivery_rules as rules  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402
from multibot.crypto import SecretBox  # noqa: E402
from multibot.db import Database  # noqa: E402
from multibot.zameny_worker import (  # noqa: E402
    OutboxNotifier,
    ZamenyManager,
    _WorkerZamenyBot,
)
from offer_parser import MSK  # noqa: E402
from zameny_bot import BotStore, IncomingJob  # noqa: E402

MONDAY = date(2026, 12, 21)
DAYTIME = datetime(2026, 12, 21, 12, 0, tzinfo=MSK)
NIGHT = datetime(2026, 12, 21, 23, 0, tzinfo=MSK)
NOW = [DAYTIME]

tmp = Path(tempfile.mkdtemp(prefix="reply_queue_test_"))
db_path = tmp / "multibot.sqlite3"
db = Database(db_path)


def free_window(start_h: int, end_h: int) -> dict:
    return {
        MONDAY: [
            (
                datetime(2026, 12, 21, start_h, 0, tzinfo=MSK),
                datetime(2026, 12, 21, end_h, 0, tzinfo=MSK),
            )
        ]
    }


WIDE = free_window(15, 23)
NARROW = free_window(15, 16)


def add_user(uid: int, *, auto_reply: bool = True) -> None:
    db.upsert_user(uid, f"u{uid}", f"U{uid}")
    db.set_tg_session(uid, "enc", uid, f"u{uid}", f"U{uid}")
    db.set_tetrika_cookie(uid, "enc", "ok")
    db.set_auto_reply(uid, auto_reply)


add_user(KS)
add_user(B)
add_user(C)
add_user(ADMIN, auto_reply=False)


class FakeAdapter:
    def __init__(self, free: dict) -> None:
        self.free = free
        self.refresh_calls = 0

    def snapshot(self) -> dict:
        return dict(self.free)

    def health(self) -> dict:
        return {
            "updated_at": datetime.now(MSK),
            "refresh_error": None,
            "days": len(self.free),
        }

    async def ensure_fresh(self, force: bool = False) -> float:
        self.refresh_calls += 1
        return 1.0


class FakeClient:
    def __init__(self) -> None:
        self.requests = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.requests.append(request)
        return SimpleNamespace(id=90000 + len(self.requests))

    async def send_message(self, target, text):
        return SimpleNamespace(id=1)


fake_settings = SimpleNamespace(
    db_path=db_path,
    admin_ids=(ADMIN,),
    target_chat_id=CHAT,
    calendar_url="https://example.invalid",
    calendar_timeout=5.0,
)
manager = ZamenyManager(
    fake_settings, db, SecretBox(Fernet.generate_key().decode())
)

STATE: dict[int, dict] = {}


def setup_worker(uid: int, free: dict = WIDE) -> None:
    user = db.get_user(uid)
    assert user is not None
    store = BotStore(tmp / f"store_{uid}.sqlite3")
    adapter = FakeAdapter(free)
    client = FakeClient()
    bot = _WorkerZamenyBot(
        adapter=adapter,
        db=db,
        user_id=uid,
        config=manager.config,
        client=client,
        store=store,
        chat_id=CHAT,
        topic_id=MAIN,
        indiv_topic_id=INDIV if user.indiv_enabled_value else None,
        report_target=["me"],
        reply_text="Могу взять",
        report_all_offers=True,
        send_reports=False,
        auto_reply=bool(user.auto_reply),
        reply_with_details=True,
        multibot_notifier=OutboxNotifier(db, user_id=uid, admin_ids=(ADMIN,)),
        availability_mode=user.availability_mode_value,
        custom_windows=user.custom_windows,
        subject_provider=lambda uid=uid: set(
            db.get_user(uid).tracked_subjects_list
        ),
        user_slots=list(user.slots),
        now_provider=lambda: NOW[0],
    )
    STATE[uid] = {
        "bot": bot,
        "client": client,
        "store": store,
        "adapter": adapter,
    }
    manager._workers[uid] = SimpleNamespace(bot=bot, user_id=uid)


for uid in (KS, B, C):
    setup_worker(uid)


def offer_text(hour: int) -> str:
    return f"Замена\n21.12.2026 Python {hour}:00-{hour + 1}:00 (60 минут)"


def make_job(
    mid: int,
    hour: int,
    *,
    topic: int = MAIN,
    sender: int = STAFF,
    allow_reply: bool = True,
) -> IncomingJob:
    return IncomingJob(
        message_id=mid,
        chat_id=CHAT,
        topic_id=topic,
        sender_id=sender,
        reply_to=topic,
        text=offer_text(hour),
        message_date=datetime(2026, 12, 21, 12, 0, tzinfo=MSK),
        handler_wall=0.0,
        handler_mono=0.0,
        delivery_lag_ms=0.0,
        allow_reply=allow_reply,
    )


def req_count(uid: int) -> int:
    return len(STATE[uid]["client"].requests)


def offer_rows(uid: int, mid: int) -> list:
    return db._conn.execute(
        "SELECT * FROM notifications WHERE tg_user_id=? AND kind='offer' "
        "AND dedupe_key LIKE ?",
        (uid, f"offer:{mid}:%"),
    ).fetchall()


def report_rows(mid: int) -> list:
    return db._conn.execute(
        "SELECT * FROM notifications WHERE kind='report' AND dedupe_key LIKE ?",
        (f"report:{mid}:%",),
    ).fetchall()


# ---------------------------------------------------------------------------
# 1) Очередь приоритетов: env-порядок, Ксения первой
# ---------------------------------------------------------------------------
assert rules.reply_queue_user_ids({C, B, KS}) == [KS, B, C]
os.environ["MULTIBOT_REPLY_QUEUE_USER_IDS"] = f"{C},{B}"
assert rules.reply_queue_user_ids({C, B, KS}) == [KS, C, B]
os.environ["MULTIBOT_REPLY_QUEUE_USER_IDS"] = ""
print("queue order helper OK")

# ---------------------------------------------------------------------------
# 2) Все подходят: отвечает только Ксения, остальные не обрабатываются
# ---------------------------------------------------------------------------
mid = 93001
res = asyncio.run(manager.dispatch_job(make_job(mid, 17)))
assert len(res) == 1 and res[0].status == "ok" and res[0].reply_sent
assert req_count(KS) == 1 and req_count(B) == 0 and req_count(C) == 0
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == KS
assert winner["status"] == "sent" and winner["reply_message_id"] is not None
assert offer_rows(KS, mid) and not offer_rows(B, mid) and not offer_rows(C, mid)
assert report_rows(mid)
assert len(STATE[KS]["store"].reservations()) == 1
assert not STATE[B]["store"].exists(mid) and not STATE[C]["store"].exists(mid)
print("ksenia first OK")

# ---------------------------------------------------------------------------
# 3) Ксении не подходит — идёт к следующему (B), дальше не идти (C не в счёте)
# ---------------------------------------------------------------------------
STATE[KS]["adapter"].free = NARROW
mid = 93002
ks_before, b_before, c_before = req_count(KS), req_count(B), req_count(C)
ks_res_before = len(STATE[KS]["store"].reservations())
res = asyncio.run(manager.dispatch_job(make_job(mid, 18)))
assert len(res) == 2
assert res[0].status == "rejected" and not res[0].reply_sent
assert res[1].status == "ok" and res[1].reply_sent
assert req_count(KS) == ks_before and req_count(B) == b_before + 1
assert req_count(C) == c_before
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == B and winner["status"] == "sent"
# Ксения как получатель всех заявок всё равно получила справочное уведомление
assert offer_rows(KS, mid)
assert offer_rows(B, mid)
assert not offer_rows(C, mid)  # C после победителя не обрабатывается
assert STATE[KS]["store"].exists(mid) and STATE[B]["store"].exists(mid)
assert not STATE[C]["store"].exists(mid)
assert len(STATE[KS]["store"].reservations()) == ks_res_before
assert len(STATE[B]["store"].reservations()) == 1
print("ksenia miss -> next OK")

# ---------------------------------------------------------------------------
# 4) Не подходит и Ксении, и B — отвечает C (перебор по очереди)
# ---------------------------------------------------------------------------
STATE[B]["adapter"].free = NARROW
mid = 93003
ks_before, b_before, c_before = req_count(KS), req_count(B), req_count(C)
res = asyncio.run(manager.dispatch_job(make_job(mid, 19)))
assert [r.status for r in res] == ["rejected", "rejected", "ok"]
assert req_count(KS) == ks_before and req_count(B) == b_before
assert req_count(C) == c_before + 1
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == C and winner["status"] == "sent"
print("chain to third teacher OK")

# ---------------------------------------------------------------------------
# 5) Явный порядок остальных через MULTIBOT_REPLY_QUEUE_USER_IDS
# ---------------------------------------------------------------------------
STATE[B]["adapter"].free = WIDE
os.environ["MULTIBOT_REPLY_QUEUE_USER_IDS"] = f"{C},{B}"
mid = 93004
ks_before, b_before, c_before = req_count(KS), req_count(B), req_count(C)
res = asyncio.run(manager.dispatch_job(make_job(mid, 20)))
assert len(res) == 2 and res[-1].status == "ok"
assert req_count(KS) == ks_before and req_count(B) == b_before
assert req_count(C) == c_before + 1
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == C
os.environ["MULTIBOT_REPLY_QUEUE_USER_IDS"] = ""
assert rules.reply_queue_user_ids({C, B, KS}) == [KS, B, C]
print("explicit order OK")

# ---------------------------------------------------------------------------
# 6) Dry-run (автоответ выключен) не занимает заявку: отвечает следующий
# ---------------------------------------------------------------------------
STATE[KS]["adapter"].free = WIDE
db.set_auto_reply(KS, False)
mid = 93005
ks_before, b_before, c_before = req_count(KS), req_count(B), req_count(C)
ks_res_before = len(STATE[KS]["store"].reservations())
res = asyncio.run(manager.dispatch_job(make_job(mid, 16)))
assert len(res) == 2 and res[0].status == "ok" and not res[0].reply_sent
assert res[1].status == "ok" and res[1].reply_sent
assert req_count(KS) == ks_before and req_count(B) == b_before + 1
assert req_count(C) == c_before
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == B
assert offer_rows(KS, mid)
assert len(STATE[KS]["store"].reservations()) == ks_res_before
db.set_auto_reply(KS, True)
print("dry-run skipped by queue OK")

# ---------------------------------------------------------------------------
# 7) Тихие часы: автоответов нет ни у кого, уведомления ставятся в очередь
# ---------------------------------------------------------------------------
NOW[0] = NIGHT
mid = 93006
before = {uid: req_count(uid) for uid in (KS, B, C)}
res = asyncio.run(manager.dispatch_job(make_job(mid, 21)))
assert len(res) == 3 and all(r.status == "ok" and not r.reply_sent for r in res)
assert all(req_count(uid) == before[uid] for uid in (KS, B, C))
assert db.get_reply_slot(mid) is None
for uid in (KS, B, C):
    assert offer_rows(uid, mid)
    assert STATE[uid]["store"].exists(mid)
NOW[0] = DAYTIME
print("quiet hours queue OK")

# ---------------------------------------------------------------------------
# 8) Индивидуальная тема: выключенный переключатель у Ксении исключает её
# ---------------------------------------------------------------------------
db.set_indiv_enabled(KS, False)
mid = 93007
ks_before, b_before, c_before = req_count(KS), req_count(B), req_count(C)
res = asyncio.run(
    manager.dispatch_job(make_job(mid, 17, topic=INDIV, sender=TEACHER))
)
assert len(res) == 1 and res[0].status == "ok" and res[0].reply_sent
assert req_count(KS) == ks_before and req_count(B) == b_before + 1
assert req_count(C) == c_before
winner = db.get_reply_slot(mid)
assert winner is not None and int(winner["tg_user_id"]) == B
assert not offer_rows(KS, mid) and offer_rows(B, mid) and not offer_rows(C, mid)
sent_request = STATE[B]["client"].requests[-1]
assert sent_request.reply_to.top_msg_id == INDIV
db.set_indiv_enabled(KS, True)
print("indiv queue toggle OK")

# ---------------------------------------------------------------------------
# 9) Повторная обработка/догон: победитель в БД не даёт продублировать ответ
#    и не шлёт поздние уведомления остальным
# ---------------------------------------------------------------------------
mid = 93002  # ранее выиграл B
b_before, c_before = req_count(B), req_count(C)
assert asyncio.run(manager.dispatch_job(make_job(mid, 18))) == []
assert req_count(B) == b_before and req_count(C) == c_before
assert asyncio.run(STATE[C]["bot"].process_job(make_job(mid, 18))) is None
assert req_count(C) == c_before
assert not STATE[C]["store"].exists(mid)
print("duplicate winner protection OK")

# атомарный claim в БД
ok1, who1 = db.claim_reply_slot(93999, KS, MAIN)
assert ok1 is True and who1 is None
ok2, who2 = db.claim_reply_slot(93999, B, MAIN)
assert ok2 is False and who2 == KS
db.finish_reply_slot(93999, KS, status="sent", reply_message_id=777)
row = db.get_reply_slot(93999)
assert row is not None and row["status"] == "sent" and row["reply_message_id"] == 777
print("db claim OK")

# ---------------------------------------------------------------------------
# 10) Событие от любого воркера идёт в общую очередь; дубликаты отбрасываются
# ---------------------------------------------------------------------------
def make_event(mid: int, topic_id: int, sender_id: int, text: str) -> SimpleNamespace:
    return SimpleNamespace(
        out=False,
        chat_id=CHAT,
        id=mid,
        sender_id=sender_id,
        raw_text=text,
        message=SimpleNamespace(
            date=datetime(2026, 12, 21, 12, 0, tzinfo=MSK),
            reply_to=SimpleNamespace(reply_to_top_id=None, reply_to_msg_id=topic_id),
        ),
    )


async def event_dispatch_test() -> None:
    mid = 93008
    before_ks, before_b = req_count(KS), req_count(B)
    event = make_event(mid, MAIN, STAFF, offer_text(19))
    job1 = manager.submit_event(event)
    job2 = manager.submit_event(event)  # то же сообщение от другого воркера
    assert job1 is not None and job1.message_id == mid and job2 is None
    for _ in range(100):
        if db.get_reply_slot(mid) is not None:
            break
        await asyncio.sleep(0.02)
    assert req_count(KS) == before_ks + 1 and req_count(B) == before_b
    winner = db.get_reply_slot(mid)
    assert winner is not None and int(winner["tg_user_id"]) == KS
    if manager._dispatch_task is not None:
        manager._dispatch_task.cancel()
        try:
            await manager._dispatch_task
        except (asyncio.CancelledError, Exception):
            pass
        manager._dispatch_task = None


asyncio.run(event_dispatch_test())
print("event dispatch dedupe OK")

db.close()
print("ALL REPLY QUEUE TESTS OK")

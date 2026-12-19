"""Локальные тесты рабочего режима (без реальной отправки в Telegram)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("MULTIBOT_TARGET_TOPIC_ID", "1234")

from offer_parser import MSK  # noqa: E402
from zameny_bot import (  # noqa: E402
    BotStore,
    IncomingJob,
    ScheduleCache,
    ZamenyBot,
    apply_reservations,
    pick_reply_candidate,
    evaluate_message,
)
from match_ksenia import build_free_windows  # noqa: E402


DAYTIME = lambda: datetime(2026, 12, 18, 12, 0, tzinfo=MSK)  # noqa: E731


class FakeClient:
    def __init__(self) -> None:
        self.group_requests = []
        self.reports = []

    async def get_input_entity(self, x):
        return ("peer", x)

    async def __call__(self, request):
        self.group_requests.append(request)
        return SimpleNamespace(id=9000 + len(self.group_requests))

    async def send_message(self, target, text):
        self.reports.append((target, text))
        return SimpleNamespace(id=100 + len(self.reports))

    async def get_me(self):
        return SimpleNamespace(first_name="Test", username="testuser")


def load_messages():
    return {m["id"]: m for m in json.load(open(ROOT / "data" / "topic_zameny_2m.json", encoding="utf-8"))}


def make_job(m, *, allow_reply=True):
    return IncomingJob(
        message_id=m["id"],
        chat_id=-1001234567890,
        topic_id=1234,
        sender_id=m["sender_id"],
        reply_to=1234,
        text=m["text"],
        message_date=datetime.fromisoformat(m["date"]),
        handler_wall=time.time(),
        handler_mono=time.perf_counter(),
        delivery_lag_ms=0.0,
        allow_reply=allow_reply,
    )


async def test_work_reply_and_reservation(tmp: Path, msgs):
    sched = ScheduleCache(Path(ROOT / "data" / "calendar_nov_jan.json"), tmp / "no_cache.json")
    client = FakeClient()
    store = BotStore(tmp / "bot1.sqlite3")
    bot = ZamenyBot(
        client=client, schedule=sched, store=store,
        chat_id=-1001234567890, topic_id=1234, report_target=700000002,
        reply_text="Могу взять", report_all_offers=True, auto_reply=True,
        now_provider=DAYTIME,
    )
    m = msgs[52622]
    d = await bot.process_job(make_job(m))
    assert d.status == "ok", d.status
    assert d.reply_sent is True, d.reply_error
    assert len(client.group_requests) == 1
    req = client.group_requests[0]
    print("REPLY TEXT:", req.message)
    print("REPLY TO:", req.reply_to)
    assert req.message == "Могу взять: 16.12 17:00–18:30, Scratch 1-2 класс_606", req.message
    assert req.reply_to.reply_to_msg_id == 52622 and req.reply_to.top_msg_id == 1234
    assert client.reports and "ОТВЕТ ОТПРАВЛЕН В ГРУППУ" in client.reports[0][1]
    assert "Могу взять: 16.12 17:00–18:30, Scratch 1-2 класс_606" in client.reports[0][1]
    res = store.reservations()
    print("RESERVATIONS:", res)
    assert len(res) == 1 and res[0][0].strftime("%H:%M") == "17:00" and res[0][1].strftime("%H:%M") == "18:30"

    # повтор того же сообщения не отвечает и не шлёт отчёт
    d2 = await bot.process_job(make_job(m))
    assert d2 is None
    assert len(client.group_requests) == 1 and len(client.reports) == 1

    # пересекающаяся заявка с другим id не должна получить ответ
    m_dup = dict(m)
    m_dup["id"] = 999991
    d3 = await bot.process_job(make_job(m_dup))
    print("OVERLAP STATUS:", d3.status, d3.reply_sent, [u.status for u in d3.units])
    assert d3.status == "rejected" and d3.reply_sent is False
    assert len(client.group_requests) == 1
    assert len(client.reports) == 2 and "НЕ ПОДХОДИТ" in client.reports[1][1]

    # проверка БД
    con = sqlite3.connect(str(tmp / "bot1.sqlite3"))
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM offer_events WHERE message_id=?", (52622,)).fetchone()
    print("DB ROW:", dict(row)["status"], dict(row)["reply_sent"], dict(row)["reply_message_id"], dict(row)["reply_text"])
    assert row["reply_sent"] == 1 and row["reply_message_id"] == 9001
    con.close()

    # heartbeat
    hb = await bot.send_heartbeat()
    print("HEARTBEAT:\n" + hb)
    assert "работает штатно" in hb and "cookie в порядке" in hb and "ответов в группу 1" in hb
    assert client.reports[-1][1] == hb
    store.close()


async def test_multigroup_reply_names_group(tmp: Path, msgs):
    """В заявке несколько групп — в ответе указана конкретная группа и время."""
    sched = ScheduleCache(Path(ROOT / "data" / "calendar_nov_jan.json"), tmp / "no_cache.json")
    client = FakeClient()
    store = BotStore(tmp / "bot_multi.sqlite3")
    bot = ZamenyBot(
        client=client, schedule=sched, store=store,
        chat_id=-1001234567890, topic_id=1234, report_target=700000002,
        reply_text="Могу взять", report_all_offers=True, auto_reply=True,
        now_provider=DAYTIME,
    )
    d = await bot.process_job(make_job(msgs[52700]))
    assert d.status == "ok" and d.reply_sent, (d.status, d.reply_error)
    req = client.group_requests[0]
    print("MULTIGROUP REPLY:", req.message)
    assert req.message.startswith("Могу взять: 19.12 13:00–14:00, Roblox Lua_384"), req.message
    store.close()


async def test_flex(tmp: Path, msgs):
    sched = ScheduleCache(Path(ROOT / "data" / "calendar_nov_jan.json"), tmp / "no_cache.json")
    client = FakeClient()
    store = BotStore(tmp / "bot2.sqlite3")
    bot = ZamenyBot(
        client=client, schedule=sched, store=store,
        chat_id=-1001234567890, topic_id=1234, report_target=700000002,
        reply_text="Могу взять", report_all_offers=True, auto_reply=True,
        now_provider=DAYTIME,
    )
    d = await bot.process_job(make_job(msgs[47489]))
    print("FLEX STATUS:", d.status, d.reply_sent, d.reply_error, [f.status for f in d.flex])
    assert d.status == "ok" and d.reply_sent
    req = client.group_requests[0]
    print("FLEX REPLY:", req.message)
    assert req.message.startswith("Могу взять: 28.11 10:00–11:30, Python"), req.message
    assert store.reservations()[0][0].strftime("%d.%m %H:%M") == "28.11 10:00"
    store.close()


async def test_catchup_no_reply(tmp: Path, msgs):
    sched = ScheduleCache(Path(ROOT / "data" / "calendar_nov_jan.json"), tmp / "no_cache.json")
    client = FakeClient()
    store = BotStore(tmp / "bot3.sqlite3")
    bot = ZamenyBot(
        client=client, schedule=sched, store=store,
        chat_id=-1001234567890, topic_id=1234, report_target=700000002,
        reply_text="Могу взять", report_all_offers=True, auto_reply=True,
        now_provider=DAYTIME,
    )
    d = await bot.process_job(make_job(msgs[52622], allow_reply=False))
    print("CATCHUP:", d.status, d.reply_sent, d.reply_error)
    assert d.status == "ok" and not d.reply_sent and "догон" in (d.reply_error or "")
    assert not client.group_requests
    assert "ОТВЕТ В ГРУППУ НЕ ОТПРАВЛЕН" in client.reports[0][1]
    assert not store.reservations()
    store.close()


async def test_dry_run_mode(tmp: Path, msgs):
    sched = ScheduleCache(Path(ROOT / "data" / "calendar_nov_jan.json"), tmp / "no_cache.json")
    client = FakeClient()
    store = BotStore(tmp / "bot4.sqlite3")
    bot = ZamenyBot(
        client=client, schedule=sched, store=store,
        chat_id=-1001234567890, topic_id=1234, report_target=700000002,
        reply_text="Могу взять", report_all_offers=True, auto_reply=False,
        now_provider=DAYTIME,
    )
    d = await bot.process_job(make_job(msgs[52622]))
    assert d.status == "ok" and not d.reply_sent and not client.group_requests
    assert "DRY-RUN" in client.reports[0][1] and not store.reservations()
    hb = await bot.send_heartbeat()
    print("DRY HEARTBEAT:", hb.splitlines()[0], hb.splitlines()[-1])
    assert "DRY-RUN" in hb
    store.close()


def test_migration(tmp: Path):
    path = tmp / "old.sqlite3"
    con = sqlite3.connect(str(path))
    con.execute("""CREATE TABLE offer_events (
        message_id INTEGER PRIMARY KEY, message_date TEXT NOT NULL, received_at TEXT NOT NULL,
        sender_id INTEGER, status TEXT NOT NULL, reason TEXT,
        report_sent INTEGER NOT NULL DEFAULT 0, report_error TEXT, timings_json TEXT,
        slots_json TEXT, text TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    con.commit()
    con.close()
    store = BotStore(path)
    con = sqlite3.connect(str(path))
    cols = {r[1] for r in con.execute("PRAGMA table_info(offer_events)")}
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    store.close()
    assert {"reply_sent", "reply_message_id", "reply_text", "reply_error"} <= cols, cols
    assert "reservations" in tables
    print("MIGRATION OK:", sorted(cols))


async def main():
    msgs = load_messages()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        await test_work_reply_and_reservation(tmp, msgs)
        await test_multigroup_reply_names_group(tmp, msgs)
        await test_flex(tmp, msgs)
        await test_catchup_no_reply(tmp, msgs)
        await test_dry_run_mode(tmp, msgs)
        test_migration(tmp)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())

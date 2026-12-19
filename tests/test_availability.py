import sys
from datetime import date, datetime, timedelta

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import availability as av  # noqa: E402

cases = [
    "пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00",
    "пн-пт 16:00-20:00",
    "пн, ср 16:00-20:00, 20:30-21:30",
    "понедельник 09:00-10:30\nсуббота 10:00-13:00",
    "пн 16:00-20:00 вт 17:00-19:00",
    "пт-пн 10:00-12:00",
    "пн 09:00-24:00",
    "Пн 9.00-10.30",
]
for c in cases:
    try:
        w = av.parse_custom_text(c)
        print("OK", repr(c), w, "=>", av.format_custom_availability(w), "| dump:", av.dump_custom_availability(w))
    except Exception as e:
        print("ERR", repr(c), type(e).__name__, e)

bad = [
    "",
    "16:00-20:00",
    "пн",
    "пн 20:00-16:00",
    "пн 16:00",
    "пн 25:00-26:00",
    "пн 16:00-20:00 мусор",
    "абракадабра 16:00-20:00",
    "пн 16:00-20:00; ср",
    "пн 16:00-20:00; сб 10:00-12:00 лишнее",
]
for c in bad:
    try:
        w = av.parse_custom_text(c)
        print("UNEXPECTED OK", repr(c), w)
    except av.CustomAvailabilityError as e:
        print("BAD OK", repr(c), "->", e)

w = av.parse_custom_text("пн 16:00-20:00; ср 09:00-10:00")
assert w == {1: [(960, 1200)], 3: [(540, 600)]}, w
roundtrip = av.parse_custom_availability(av.dump_custom_availability(w))
assert roundtrip == w, roundtrip

# CustomFreeDays
cf = av.CustomFreeDays(w)
mon = date(2026, 12, 21)  # Monday
wed = date(2026, 12, 23)
tue = date(2026, 12, 22)
assert len(cf.get(mon)) == 1 and cf.get(mon)[0][0].strftime("%H:%M") == "16:00" and cf.get(mon)[0][1].strftime("%H:%M") == "20:00"
assert cf.get(tue) == []
assert cf.get(wed)[0][0].strftime("%H:%M") == "09:00"
print("CustomFreeDays OK")

# offer_matches_availability
posted = datetime(2026, 12, 18, 12, 0, tzinfo=av.MSK)
avail = {
    "posted_at": posted.isoformat(),
    "units": [{"intervals": [["2026-12-21T16:30:00+03:00", "2026-12-21T18:00:00+03:00"]]}],
    "flex": [],
}
assert av.offer_matches_availability(avail, cf) is True
avail_no = {"posted_at": posted.isoformat(), "units": [{"intervals": [["2026-12-21T15:00:00+03:00", "2026-12-21T16:30:00+03:00"]]}], "flex": []}
assert av.offer_matches_availability(avail_no, cf) is False
# lead < 60
avail_late = {"posted_at": datetime(2026, 12, 21, 15, 30, tzinfo=av.MSK).isoformat(),
              "units": [{"intervals": [["2026-12-21T16:10:00+03:00", "2026-12-21T17:00:00+03:00"]]}], "flex": []}
assert av.offer_matches_availability(avail_late, cf) is False
# flex time_window
avail_flex = {
    "posted_at": posted.isoformat(),
    "units": [],
    "flex": [{"day": "2026-12-21", "duration_min": 60,
              "flex": {"start": "15:00:00", "end": "19:00:00", "duration_min": 60, "reason": "time_window"}}],
}
assert av.offer_matches_availability(avail_flex, cf) is True  # 16-19 overlap >= 60
avail_flex_no = {
    "posted_at": posted.isoformat(),
    "units": [],
    "flex": [{"day": "2026-12-21", "duration_min": 90,
              "flex": {"start": "15:00:00", "end": "17:00:00", "duration_min": 90, "reason": "time_window"}}],
}
assert av.offer_matches_availability(avail_flex_no, cf) is False  # 16-17 only 60 < 90
print("offer_matches OK")

# schedule payload windows
payload = {
    "free_slot_occurrences": [
        {"id": "1", "start_time": datetime(2026, 12, 21, 10, 0, tzinfo=av.MSK).timestamp(),
         "end_time": datetime(2026, 12, 21, 15, 0, tzinfo=av.MSK).timestamp(), "state": "active"},
        {"id": "2", "start_time": datetime(2026, 12, 21, 10, 0, tzinfo=av.MSK).timestamp(),
         "end_time": datetime(2026, 12, 21, 12, 0, tzinfo=av.MSK).timestamp(), "state": "cancelled"},
    ],
    "minigroup_occurrences": [
        {"id": "3", "start_time": datetime(2026, 12, 21, 11, 0, tzinfo=av.MSK).timestamp(),
         "end_time": datetime(2026, 12, 21, 12, 0, tzinfo=av.MSK).timestamp(), "state": "finished"},
    ],
}
free = av.build_free_windows_from_payload(payload)
wins = free[date(2026, 12, 21)]
assert len(wins) == 2, wins
assert wins[0][0].strftime("%H:%M") == "10:00" and wins[0][1].strftime("%H:%M") == "11:00"
assert wins[1][0].strftime("%H:%M") == "12:00" and wins[1][1].strftime("%H:%M") == "15:00"
avail_in = {"posted_at": posted.isoformat(),
            "units": [{"intervals": [["2026-12-21T12:30:00+03:00", "2026-12-21T13:30:00+03:00"]]}],
            "flex": []}
assert av.offer_matches_availability(avail_in, free) is True
assert av.offer_matches_availability(avail_no, free) is False
print("schedule windows OK")

# build_availability_payload + CustomFreeDays reserved
u1 = (datetime(2026, 12, 21, 17, 0, tzinfo=av.MSK), datetime(2026, 12, 21, 18, 0, tzinfo=av.MSK))
p = av.build_availability_payload(posted, [[u1]], [{"day": "2026-12-21", "duration_min": 60,
     "flex": {"start": "15:00:00", "end": "19:00:00", "duration_min": 60, "reason": "time_window"}}])
assert p["posted_at"] == posted.isoformat() and len(p["units"]) == 1 and len(p["flex"]) == 1
assert av.offer_matches_availability(p, cf) is True
cf_reserved = av.CustomFreeDays(w, reserved=[(datetime(2026, 12, 21, 17, 30, tzinfo=av.MSK),
                                               datetime(2026, 12, 21, 18, 30, tzinfo=av.MSK))])
# слот 17:00-18:00 уже не влезает в 16:00-17:30, но гибкое окно 15-19 ещё даёт >= 60 мин
assert av.offer_matches_availability(p, cf_reserved) is True
p_unit_only = {"posted_at": posted.isoformat(), "units": p["units"], "flex": []}
assert av.offer_matches_availability(p_unit_only, cf_reserved) is False
cf_full = av.CustomFreeDays(w, reserved=[(datetime(2026, 12, 21, 16, 0, tzinfo=av.MSK),
                                           datetime(2026, 12, 21, 20, 0, tzinfo=av.MSK))])
assert av.offer_matches_availability(p, cf_full) is False
cf_reserved_ok = av.CustomFreeDays(w, reserved=[(datetime(2026, 12, 21, 18, 0, tzinfo=av.MSK),
                                                 datetime(2026, 12, 21, 19, 0, tzinfo=av.MSK))])
assert av.offer_matches_availability(p, cf_reserved_ok) is True  # стык в стык разрешён
print("ALL AVAILABILITY TESTS OK")

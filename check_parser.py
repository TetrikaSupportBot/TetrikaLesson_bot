"""Офлайн-проверка парсера на выгрузке data/topic_zameny_2m.json."""
from __future__ import annotations

import json
import random
import re
import sys
from collections import Counter
from datetime import datetime

from offer_parser import MSK, STAFF_IDS, is_offer_message, looks_like_offer, parse_message

PATH = "data/topic_zameny_2m.json"


def load(path=PATH):
    return json.load(open(path, encoding="utf-8"))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    msgs = load()
    msgs_sorted = sorted(msgs, key=lambda m: m["id"])
    staff = [m for m in msgs_sorted if m["sender_id"] in STAFF_IDS]

    offers = [m for m in staff if is_offer_message(m["text"], m["sender_id"], m.get("reply_to"))]
    non_offers = [m for m in staff if not is_offer_message(m["text"], m["sender_id"], m.get("reply_to"))]

    parsed = []
    for m in offers:
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        res = parse_message(m["text"], posted, message_id=m["id"], sender_id=m["sender_id"])
        parsed.append((m, res))
    # сколько слотов было бы в отфильтрованных репликах (контроль ложных отсечек)
    filtered_with_slots = []
    for m in non_offers:
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        r = parse_message(m["text"], posted, message_id=m["id"], sender_id=m["sender_id"])
        if r.slots:
            filtered_with_slots.append((m, r))

    # сообщения, похожие на заявки
    OFFER_KW = re.compile(
        r"(?i)(ищем|ищу\b|требуется|требуются|нужен\s+преподават|актуальн|срочн|"
        r"разов|постоянн|ваканс|доп\.?\s*урок|дополнительн\w*\s+урок|установочн|"
        r"нов\w*\s+групп|вводн\w*\s+урок|замен)"
    )
    HINT = re.compile(r"_\d+|\d{1,2}[:.]\d{2}")

    with_slots = [(m, r) for m, r in parsed if r.slots]
    with_flex = [(m, r) for m, r in parsed if r.flexible]
    with_inc = [(m, r) for m, r in parsed if r.incomplete]
    warnings = Counter()
    for _, r in parsed:
        for s in r.slots:
            for w in s.warnings:
                warnings[w.split(":")[0]] += 1
        for w in r.warnings:
            warnings["msg:" + w.split(":")[0]] += 1

    total_slots = sum(len(r.slots) for _, r in parsed)
    print(f"staff msgs: {len(staff)}, offers: {len(offers)}, parsed with slots: {len(with_slots)}, slots: {total_slots}")
    print(f"flexible msgs: {len(with_flex)}, incomplete msgs: {len(with_inc)}")
    print("filtered non-offer msgs:", len(non_offers), "of them with slots:", len(filtered_with_slots))
    print("warnings:", dict(warnings.most_common()))

    kinds = Counter(s.kind for _, r in parsed for s in r.slots)
    print("kinds:", dict(kinds))
    roles = Counter(s.role for _, r in parsed for s in r.slots)
    print("roles:", dict(roles))
    subj = Counter(s.subject for _, r in parsed for s in r.slots)
    print("subjects:", dict(subj.most_common()))
    no_date = sum(1 for _, r in parsed for s in r.slots if s.date is None)
    no_dur = sum(1 for _, r in parsed for s in r.slots if s.duration_min is None)
    no_end = sum(1 for _, r in parsed for s in r.slots if s.end is None)
    print(f"slots without date: {no_date}, without duration: {no_dur}, without end: {no_end}")

    # заявки без слотов: есть ключевые слова/признаки слота, но пусто
    print("\n===== OFFER-LIKE STAFF MSGS WITH NO SLOTS =====")
    n = 0
    for m, r in parsed:
        if r.slots:
            continue
        txt = m["text"]
        score = bool(OFFER_KW.search(txt)) + bool(HINT.search(txt))
        if score == 2 or (len(txt) > 60 and OFFER_KW.search(txt) and re.search(r"(?i)(групп|направлен|предмет|слот|время|дата|минут|класс)", txt)):
            n += 1
            if n <= 70:
                print("---", m["id"], m["sender"], m["date"][:16], "| flex:", len(r.flexible), "inc:", len(r.incomplete))
                print("   ", txt[:260].replace("\n", " / "))
    print("no-slot offer-like:", n)


if __name__ == "__main__":
    main()

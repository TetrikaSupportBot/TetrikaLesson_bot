from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class ConnectStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()
    waiting_tetrika_phone = State()
    waiting_tetrika_code = State()
    waiting_tetrika_cookie = State()
    waiting_availability = State()
    waiting_slot_title = State()
    waiting_slot_custom = State()

from __future__ import annotations

import html
from typing import Any, Optional

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)

from availability import (
    MODE_CUSTOM,
    MODE_SCHEDULE,
    format_custom_availability,
    parse_custom_availability,
)
from offer_kinds import (
    FILTER_KINDS,
    KIND_LABELS,
    KIND_ONE_TIME,
    KIND_PERMANENT,
    format_kind_filter,
)

from .db import Database, User
from .subjects import ALLOWED_SUBJECTS
from .texts import STEP2_OK

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def e(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def ensure_user(from_user: Any, db: Database) -> User:
    return db.upsert_user(
        from_user.id,
        getattr(from_user, "username", None),
        getattr(from_user, "first_name", None),
    )


def empty_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[])


def cancel_kb() -> InlineKeyboardMarkup:
    return kb([btn("❌ Отменить", "cancel_flow")])


def back_menu_kb() -> InlineKeyboardMarkup:
    return kb([btn("⬅️ В меню", "menu")])


def main_menu_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    has_tg = bool(user and user.has_telegram)
    has_tet = bool(user and user.has_tetrika)

    if not has_tg:
        rows.append([btn("🚀 Начать регистрацию", "flow_next")])
    elif not has_tet:
        rows.append([btn("▶️ Продолжить: подключить Тетрику", "flow_next")])
    else:
        rows.append([btn("📊 Мой статус", "status")])
        rows.append([btn("📚 Отслеживаемые предметы", "subjects_menu")])
        rows.append([btn("🕓 Когда искать замены", "avail_menu")])
        rows.append([btn("🎯 Типы замен", "kinds_menu")])
        rows.append([btn("🔔 Что присылать", "notif_menu")])
        if user is not None and not user.bot_enabled_value:
            rows.append([btn("▶️ Включить бота", "bot_toggle")])
        else:
            rows.append([btn("⏸ Выключить бота", "bot_toggle")])

    if has_tg:
        rows.append([btn("🔐 Переподключить Telegram", "connect_tg")])
    if has_tet:
        rows.append([btn("🔑 Обновить доступ к Тетрике", "connect_tetrika")])
    if (has_tg or has_tet) and not (has_tg and has_tet):
        rows.append([btn("📚 Отслеживаемые предметы", "subjects_menu")])
        rows.append([btn("🕓 Когда искать замены", "avail_menu")])

    if has_tg and has_tet:
        rows.append([btn("❓ Помощь", "how_it_works")])
    else:
        rows.append(
            [
                btn("❓ Как это работает", "how_it_works"),
                btn("📊 Мой статус", "status"),
            ]
        )

    if has_tg or has_tet:
        rows.append([btn("🚫 Отключить / удалить данные", "disconnect_menu")])
    return kb(*rows)


def methods_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("📱 Я за компьютером — QR-код", "tg_qr")],
        [btn("📞 Я с телефона — номер и код", "tg_phone")],
        [btn("❓ Какой способ выбрать", "tg_choose_help")],
        [btn("⬅️ В меню", "menu")],
    )


def qr_retry_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🔄 Попробовать снова", "tg_qr")],
        [btn("📞 Войти по телефону", "tg_phone")],
        [btn("⬅️ В меню", "menu")],
    )


def phone_retry_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🔄 Попробовать снова", "tg_phone")],
        [btn("📱 Войти по QR-коду", "tg_qr")],
        [btn("⬅️ В меню", "menu")],
    )


def tetrika_methods_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("📱 По номеру телефона и коду из SMS", "tet_phone")],
        [btn("🍪 По cookie из браузера", "tet_cookie")],
        [btn("❓ Какой способ выбрать", "tet_help")],
        [btn("❌ Отменить", "cancel_flow")],
    )


def tetrika_phone_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🍪 Войти по cookie из браузера", "tet_cookie")],
        [btn("❌ Отменить", "cancel_flow")],
    )


def tetrika_code_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🔄 Отправить код ещё раз", "tet_resend")],
        [btn("🍪 Войти по cookie из браузера", "tet_cookie")],
        [btn("❌ Отменить", "cancel_flow")],
    )


def tetrika_problem_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🔄 Попробовать по SMS ещё раз", "tet_phone")],
        [btn("🍪 Войти по cookie из браузера", "tet_cookie")],
        [btn("❌ Отменить", "cancel_flow")],
    )


def tetrika_cookie_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("📱 Войти по номеру телефона и коду", "tet_phone")],
        [btn("❌ Отменить", "cancel_flow")],
    )


def status_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if user and user.has_telegram:
        rows.append([btn("✅ Проверить Telegram", "check_tg")])
    if user and user.has_tetrika:
        rows.append([btn("✅ Проверить Тетрику", "check_tetrika")])
    if user and (user.has_telegram or user.has_tetrika):
        rows.append([btn("📚 Отслеживаемые предметы", "subjects_menu")])
        rows.append([btn("🔔 Что присылать", "notif_menu")])
    if user and user.has_telegram and user.has_tetrika:
        if user.bot_enabled_value:
            rows.append([btn("⏸ Выключить бота", "bot_toggle")])
        else:
            rows.append([btn("▶️ Включить бота", "bot_toggle")])
    if user and not user.has_telegram:
        rows.append([btn("🚀 Начать регистрацию", "flow_next")])
    elif user and not user.has_tetrika:
        rows.append([btn("▶️ Подключить Тетрику", "flow_next")])
    rows.append([btn("⬅️ В меню", "menu")])
    return kb(*rows)


def subjects_menu_text(user: Optional[User]) -> str:
    selected = user.tracked_subjects_list if user else []
    chosen = set(selected)
    lines = [
        "📚 <b>Отслеживаемые предметы</b>",
        "",
        "Выбери предметы, по которым присылать уведомления о заявках из чата замен. "
        "Нажми на предмет, чтобы включить или выключить его — изменения сохраняются сразу.",
        "",
    ]
    if chosen:
        lines.append("✅ Включено: " + e(", ".join(s for s in ALLOWED_SUBJECTS if s in chosen)))
    else:
        lines.append("🔕 Сейчас не выбран ни один предмет — уведомления о заявках выключены.")
    lines.append("")
    lines.append(
        "🔔 Уведомления приходят в этот чат от бота. По умолчанию включены все предметы. "
        "Изменения применяются к новым заявкам."
    )
    lines.append(
        "🕓 Когда искать замены (по свободным часам из расписания Тетрики или по своим "
        "промежуткам) настраивается кнопкой «🕓 Когда искать замены»."
    )
    return "\n".join(lines)


def subjects_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    chosen = set(user.tracked_subjects_list) if user else set()
    rows: list[list[InlineKeyboardButton]] = []
    for idx, subject in enumerate(ALLOWED_SUBJECTS):
        mark = "✅" if subject in chosen else "⬜"
        rows.append([btn(f"{mark} {subject}", f"subj_toggle:{idx}")])
    rows.append(
        [
            btn("✅ Включить все", "subjects_all"),
            btn("⬜ Снять все", "subjects_none"),
        ]
    )
    rows.append([btn("🕓 Когда искать замены", "avail_menu")])
    rows.append([btn("🔔 Проверить уведомления", "subj_test")])
    rows.append([btn("⬅️ В меню", "menu")])
    return kb(*rows)


# ---------------------------------------------------------------------------
# Что присылать: только успешные замены или все сообщения + ежечасные отчёты
# ---------------------------------------------------------------------------


def notify_menu_text(user: Optional[User]) -> str:
    scope = user.notify_scope_value if user else "success"
    heartbeat = user.notify_heartbeat_enabled if user else True
    lines = [
        "🔔 <b>Что присылать</b>",
        "",
        "Выбери, какие сообщения о заявках присылать в этот чат:",
        "• ✅ <b>Только успешные замены</b> — сообщение придёт, только если заявка "
        "подходит по предметам и доступности и бот может её взять.",
        "• 📢 <b>Все сообщения</b> — присылать все заявки по выбранным предметам, "
        "включая те, что не подошли по времени (удобно, чтобы видеть весь поток).",
        "",
        f"Сейчас: {'📢 все сообщения' if scope == 'all' else '✅ только успешные замены'}",
        "",
        "🕘 <b>Ежечасный отчёт</b> — короткий статус работы бота от твоего имени "
        "(связь с Telegram, свежесть расписания, сколько заявок обработано и сколько "
        "ответов отправлено).",
        f"Сейчас: {'🕘 включён' if heartbeat else '🔕 выключен'}",
        "",
        "Администратору отдельно приходит общий отчёт по всем активным пользователям.",
    ]
    return "\n".join(lines)


def notify_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    scope = user.notify_scope_value if user else "success"
    heartbeat = user.notify_heartbeat_enabled if user else True
    rows: list[list[InlineKeyboardButton]] = []
    if scope == "success":
        rows.append([btn("✅ Только успешные замены — выбрано", "notif_scope:success")])
        rows.append([btn("📢 Присылать все сообщения", "notif_scope:all")])
    else:
        rows.append([btn("✅ Только успешные замены", "notif_scope:success")])
        rows.append([btn("📢 Все сообщения — выбрано", "notif_scope:all")])
    if heartbeat:
        rows.append([btn("🕘 Ежечасный отчёт: включён", "notif_heartbeat:off")])
    else:
        rows.append([btn("🔕 Ежечасный отчёт: выключен", "notif_heartbeat:on")])
    rows.append([btn("🎯 Типы замен", "kinds_menu")])
    rows.append([btn("⬅️ В меню", "menu")])
    return kb(*rows)


# ---------------------------------------------------------------------------
# Типы замен: разовые/постоянные и только с повышенной выплатой
# ---------------------------------------------------------------------------


def kinds_menu_text(user: Optional[User]) -> str:
    kinds = set(user.offer_kinds_list) if user else set(FILTER_KINDS)
    increased_only = user.offer_increased_only_value if user else False
    lines = [
        "🎯 <b>Типы замен</b>",
        "",
        "Выбери, какие заявки присылать в этот чат и на какие бот может отвечать в группе:",
        "• <b>Разовые</b> — разовая и срочная замена, доп. урок, установочный и вводный уроки.",
        "• <b>Постоянные</b> — постоянная замена и новая группа.",
        "• <b>💰 Только с повышенной выплатой</b> — дополнительный фильтр: оставить "
        "только заявки с пометкой «повышенная выплата» или «повышенная ставка».",
        "",
        "Сейчас: "
        + (
            "✅ " + e("разовые, постоянные") if kinds == set(FILTER_KINDS)
            else ("✅ разовые" if KIND_ONE_TIME in kinds and KIND_PERMANENT not in kinds
                  else ("✅ постоянные" if KIND_PERMANENT in kinds and KIND_ONE_TIME not in kinds
                        else "⬜ типы выключены"))
        )
        + "; выплата: "
        + ("💰 только повышенная" if increased_only else "любая"),
        "",
        "Если оба типа выключены, уведомления о заявках не приходят и автоответ в группу "
        "не срабатывает. Настройка применяется к новым заявкам.",
    ]
    return "\n".join(lines)


def kinds_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    chosen = set(user.offer_kinds_list) if user else set(FILTER_KINDS)
    increased_only = user.offer_increased_only_value if user else False
    rows: list[list[InlineKeyboardButton]] = []
    type_buttons: list[InlineKeyboardButton] = []
    for kind in FILTER_KINDS:
        mark = "✅" if kind in chosen else "⬜"
        type_buttons.append(btn(f"{mark} {KIND_LABELS[kind]}", f"kinds_toggle:{kind}"))
    rows.append(type_buttons)
    rate_mark = "✅" if increased_only else "⬜"
    rows.append(
        [
            btn(
                f"{rate_mark} 💰 Только с повышенной выплатой",
                "kinds_rate:off" if increased_only else "kinds_rate:on",
            )
        ]
    )
    rows.append([btn("⬅️ В меню", "menu")])
    return kb(*rows)


# ---------------------------------------------------------------------------
# Режим доступности: расписание Тетрики или свои промежутки
# ---------------------------------------------------------------------------


def availability_menu_text(user: Optional[User]) -> str:
    mode = user.availability_mode_value if user else MODE_SCHEDULE
    windows = user.custom_windows if user else {}
    lines = [
        "🕓 <b>Когда искать замены</b>",
        "",
        "Выбери, в какое время присылать заявки из чата замен:",
        "• 📅 <b>По свободным часам из расписания Тетрики</b> — только заявки, которые "
        "целиком помещаются в твои свободные окна по календарю Тетрики (урок целиком в "
        "окне, без наложений, запас до начала ≥ 60 минут).",
        "• 🕓 <b>Свои промежутки по дням и часам</b> — только заявки, которые целиком "
        "попадают в промежутки, заданные тобой вручную (например, "
        "<code>пн 16:00-20:00; сб 10:00-15:00</code>).",
        "",
    ]
    if mode == MODE_CUSTOM:
        lines.append(
            "Сейчас: 🕓 свои промежутки — "
            + e(format_custom_availability(windows))
        )
    else:
        lines.append("Сейчас: 📅 по свободным часам из расписания Тетрики")
    lines.append("")
    lines.append("Режим применяется к новым уведомлениям о заявках.")
    return "\n".join(lines)


def availability_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    mode = user.availability_mode_value if user else MODE_SCHEDULE
    windows = user.custom_windows if user else {}
    rows: list[list[InlineKeyboardButton]] = []
    if mode == MODE_SCHEDULE:
        rows.append([btn("📅 По расписанию Тетрики ✅", "avail_mode:schedule")])
    else:
        rows.append([btn("📅 По расписанию Тетрики", "avail_mode:schedule")])
    if windows:
        if mode == MODE_CUSTOM:
            rows.append([btn("🕓 Свои промежутки ✅", "avail_mode:custom")])
        else:
            rows.append([btn("🕓 Свои промежутки", "avail_mode:custom")])
        rows.append(
            [
                btn("✏️ Изменить промежутки", "avail_edit"),
                btn("🗑 Очистить", "avail_clear"),
            ]
        )
    else:
        rows.append([btn("🕓 Задать свои промежутки", "avail_edit")])
    rows.append([btn("⬅️ Назад", "subjects_menu")])
    return kb(*rows)


def avail_cancel_kb() -> InlineKeyboardMarkup:
    return kb([btn("❌ Отменить ввод", "avail_cancel")])


def disconnect_menu_kb(user: Optional[User]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if user and user.has_telegram:
        rows.append([btn("🔓 Отключить Telegram", "disconnect_tg")])
    if user and user.has_tetrika:
        rows.append([btn("🔌 Удалить доступ к Тетрике", "disconnect_tetrika")])
    rows.append([btn("🗑 Удалить все данные", "delete_all")])
    rows.append([btn("⬅️ В меню", "menu")])
    return kb(*rows)


def delete_confirm_kb() -> InlineKeyboardMarkup:
    return kb(
        [btn("🗑 Да, удалить всё", "confirm_delete_all")],
        [btn("⬅️ Нет, вернуться в меню", "menu")],
    )


def status_text(user: Optional[User]) -> str:
    lines = ["📊 <b>Твой статус</b>", ""]
    if user is None:
        lines.append("Профиль пока не создан. Нажми /start.")
        return "\n".join(lines)

    if user.has_telegram:
        name = e(user.tg_account_name or "подключён")
        uname = f" (@{e(user.tg_account_username)})" if user.tg_account_username else ""
        lines.append(f"Шаг 1 — Telegram: ✅ подключён — {name}{uname}")
        lines.append("   " + chat_status_line(user.tg_chat_ok, user.tg_chat_status))
    else:
        lines.append("Шаг 1 — Telegram: ⬜ не подключён")

    if user.has_tetrika:
        lines.append("Шаг 2 — Тетрика: ✅ подключена")
        if user.tetrika_status:
            lines.append(f"   Проверка: {e(user.tetrika_status)}")
    else:
        lines.append("Шаг 2 — Тетрика: ⬜ не подключена")

    lines.append("")
    if user.has_telegram and user.has_tetrika:
        lines.append("🎉 Регистрация завершена.")
        if user.bot_enabled_value:
            lines.append("🤖 Бот: ✅ включён — мониторинг и автоответ работают.")
        else:
            lines.append(
                "🤖 Бот: ⏸ выключен — мониторинг и автоответ остановлены, "
                "уведомления не приходят."
            )
    else:
        lines.append("Регистрация ещё не завершена — нажми кнопку ниже, чтобы продолжить.")
    tracked = user.tracked_subjects_list
    if tracked:
        lines.append("📚 Отслеживаемые предметы: " + e(", ".join(tracked)))
        lines.append("🔔 Уведомления о заявках по этим предметам приходят в этот чат.")
    else:
        lines.append("📚 Отслеживаемые предметы: не выбраны")
        lines.append("🔕 Уведомления выключены — включи предметы в «📚 Отслеживаемые предметы».")
    if user.availability_mode_value == MODE_CUSTOM:
        lines.append(
            "🕓 Доступность: свои промежутки — "
            + e(format_custom_availability(user.custom_windows))
        )
    else:
        lines.append("🕓 Доступность: 📅 по свободным часам из расписания Тетрики")
    lines.append(
        "🔔 Уведомления: "
        + ("📢 все сообщения" if user.notify_scope_value == "all" else "✅ только успешные замены")
    )
    lines.append(
        "🎯 Типы замен: "
        + e(format_kind_filter(user.offer_kinds_list, user.offer_increased_only_value))
    )
    lines.append(
        "🕘 Ежечасный отчёт: "
        + ("включён" if user.notify_heartbeat_enabled else "выключен")
    )
    return "\n".join(lines)


def chat_status_line(chat_ok: Optional[int], chat_status: Optional[str]) -> str:
    if chat_ok == 1:
        title = f" — «{e(chat_status)}»" if chat_status else ""
        return f"Чат замен: ✅ есть в твоих чатах{title}"
    if chat_ok == 0:
        if chat_status:
            return f"⚠️ Чат замен: ❌ не найден ({e(chat_status)})"
        return "Чат замен: ❌ не найден в твоих чатах"
    return "Чат замен: ⬜ ещё не проверялся — нажми «Проверить Telegram»"


def chat_result_text(found: bool, info: str, target_chat_title: str) -> str:
    """HTML-строка с результатом проверки чата замен после входа/проверки."""
    if found:
        title = e(info or target_chat_title)
        return f"✅ Чат замен: есть в твоих чатах — «{title}»."
    if info:
        return (
            "⚠️ Чат замен: не удалось проверить "
            f"({e(info)}). Нажми «✅ Проверить Telegram» в меню ещё раз."
        )
    return (
        f"⚠️ Чат замен: <b>не найден</b> в твоих чатах. "
        f"Войди в чат «{e(target_chat_title)}» (или попроси приглашение), "
        "потом нажми «✅ Проверить Telegram» в меню."
    )


def completion_text(user: User) -> str:
    status = e(user.tetrika_status or "доступ рабочий")
    return STEP2_OK.format(status=status)

"""Штатне меню команд Telegram (кнопка «Меню» біля поля вводу та список по «/»).

Telegram показує цей список із `setMyCommands`; кнопку біля чату вмикає
`setChatMenuButton(MenuButtonCommands)`. Налаштовуємо один раз на старті
бота — після редеплою меню відновлюється автоматично.

Публічні команди бачать усі. Адмінські додаються окремим скоупом лише
для приватного чату `STATE_CHAT_ID` (це особистий чат власника).
"""
from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import (
    BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeChat,
    BotCommandScopeDefault, MenuButtonCommands,
)

log = logging.getLogger("BashmakBot.commands")

PUBLIC_COMMANDS: list[BotCommand] = [
    BotCommand(command="start", description="Запустити бота"),
    BotCommand(command="help", description="Список команд"),
    BotCommand(command="tarot", description="Розклад таро: 78 карт, карта дня"),
    BotCommand(command="rozklad", description="Розклад уроків з VULCAN"),
    BotCommand(command="rozklad_jutro", description="Розклад на завтра"),
    BotCommand(command="rozklad_tydzien", description="Розклад на тиждень"),
    BotCommand(command="sprawdziany", description="Контрольні та ДЗ на 30 днів"),
    BotCommand(command="oceny", description="Оцінки за семестр і середній бал"),
    BotCommand(command="vulcan_silence", description="Увімкнути/вимкнути сповіщення VULCAN"),
    BotCommand(command="rozklad_status", description="Стан сесії VULCAN"),
    BotCommand(command="remind", description="Нагадати: /remind 15m текст"),
    BotCommand(command="reminders", description="Активні нагадування"),
    BotCommand(command="remind_del", description="Скасувати нагадування"),
    BotCommand(command="swap", description="Змінити персону бота"),
    BotCommand(command="my_memory", description="Що бот пам'ятає про тебе"),
    BotCommand(command="forget_me", description="Стерти пам'ять про тебе"),
    BotCommand(command="kozak", description="Козацька цитата"),
    BotCommand(command="joke", description="Випадковий жарт"),
    BotCommand(command="hello", description="Привіт від бота"),
    BotCommand(command="fill", description="Швидке нагадування (як /remind)"),
]

# Лише для приватного чату власника (STATE_CHAT_ID).
ADMIN_COMMANDS: list[BotCommand] = [
    BotCommand(command="admin", description="Список адмін-команд"),
    BotCommand(command="reset", description="Очистити пам'ять чату"),
    BotCommand(command="profile", description="Профілі користувачів"),
    BotCommand(command="snapshot", description="Стан снапшоту пам'яті"),
    BotCommand(command="status", description="Статус бота"),
    BotCommand(command="model", description="Модель і квоти"),
    BotCommand(command="features", description="Фіча-флаги"),
]


async def _safe(label: str, func, *args, **kwargs) -> None:
    """Меню команд не має валити старт бота: логуємо й живемо далі."""
    try:
        await func(*args, **kwargs)
    except Exception:
        log.exception("Не вдалось оновити меню команд (%s)", label)


async def setup_bot_commands(bot: Bot, state_chat_id: int = 0) -> None:
    """Вішає всі команди на штатне меню Telegram.

    - default + all_group_chats → публічні команди для всіх;
    - приватний чат STATE_CHAT_ID → публічні + адмінські;
    - кнопка біля поля вводу → саме список команд.
    """
    await _safe(
        "default",
        bot.set_my_commands,
        PUBLIC_COMMANDS,
        scope=BotCommandScopeDefault(),
    )
    await _safe(
        "groups",
        bot.set_my_commands,
        PUBLIC_COMMANDS,
        scope=BotCommandScopeAllGroupChats(),
    )
    await _safe(
        "menu button",
        bot.set_chat_menu_button,
        menu_button=MenuButtonCommands(),
    )

    if state_chat_id:
        await _safe(
            "admin chat",
            bot.set_my_commands,
            PUBLIC_COMMANDS + ADMIN_COMMANDS,
            scope=BotCommandScopeChat(chat_id=state_chat_id),
        )

    log.info(
        "Меню команд оновлено: %d публічних + %d адмінських",
        len(PUBLIC_COMMANDS),
        len(ADMIN_COMMANDS),
    )

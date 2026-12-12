"""Одноразові запити додаткового тексту через ForceReply.

Telegram надсилає команду, обрану з меню, одразу — дописати аргумент
«на льоту» не вийде. Тому для команд, яким потрібен текст (таро, нагадування),
бот показує ForceReply-підказку, а відповідь ловить окремий хендлер.

Стан тримаємо в пам'яті: (chat_id, user_id, kind) -> (id підказки, час).
Через TTL запис вважається простроченим. Ключ із user_id важливий для груп:
відповісти на підказку може лише той, хто її відкрив.
"""
from __future__ import annotations

import time

TTL_S = 600
MAX_PENDING = 1000

_pending: dict[tuple[int, int, str], tuple[int, float]] = {}


def remember(chat_id: int, user_id: int, kind: str, message_id: int) -> None:
    """Запам'ятати, що чекаємо текст від user_id у цьому чаті."""
    if len(_pending) >= MAX_PENDING:
        _pending.pop(next(iter(_pending)), None)
    _pending[(chat_id, user_id, kind)] = (message_id, time.time())


def match(chat_id: int, user_id: int, kind: str, reply_to_id: int) -> bool:
    """Чи це відповідь саме на нашу ForceReply-підказку (і не прострочена).

    Збіг споживає запис: одна підказка — одна відповідь.
    """
    key = (chat_id, user_id, kind)
    item = _pending.get(key)
    if not item:
        return False
    message_id, created = item
    if message_id != reply_to_id:
        return False
    _pending.pop(key, None)
    return time.time() - created <= TTL_S


def forget(chat_id: int, user_id: int, kind: str) -> None:
    """Прибрати очікування (напр., якщо користувач передумав)."""
    _pending.pop((chat_id, user_id, kind), None)


def answers_prompt(message) -> bool:
    """Чи це відповідь на будь-яку нашу ForceReply-підказку.

    Не споживає запис — його забере профільний хендлер. Потрібен текстовим
    тригерам (kozak, vulcan), щоб вони не перехопили відповідь на кшталт
    «15m подивитися розклад» раніше за /remind.
    """
    replied = getattr(message, "reply_to_message", None)
    user = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    if not replied or not user or not chat:
        return False
    now = time.time()
    for (chat_id, user_id, _kind), (message_id, created) in _pending.items():
        if (chat_id == chat.id and user_id == user.id
                and message_id == replied.message_id):
            return now - created <= TTL_S
    return False

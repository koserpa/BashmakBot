"""Action plugin: команда /fill ставить нагадування (синонім /remind).

Раніше тут був ще "природний" тригер за словами «бот»/«в »/«через» —
він містив латинські літери в слові «наповни» і перехоплював майже будь-яке
повідомлення з цими словами, тому його прибрано.

Команда без аргументів не лається інструкцією, а питає текст через
ForceReply: Telegram надсилає команду з меню одразу, тож дописати
«15m текст» після /fill не вийде.
"""
from aiogram.filters import BaseFilter, Command
from aiogram.types import ForceReply, Message

import input_prompt
from reminder_utils import add_reminder

KIND = "fill_text"


def _mention(user) -> str:
    if not user:
        return "Хтось"
    return f"@{user.username}" if user.username else user.full_name


async def cmd_fill(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        sent = await message.reply(
            "⏰ Напиши нагадування у форматі <code>15m текст</code>.\n"
            "Наприклад: <code>15m виключи газ</code>",
            reply_markup=ForceReply(
                selective=True,
                input_field_placeholder="15m текст",
            ),
        )
        if message.from_user:
            input_prompt.remember(
                message.chat.id, message.from_user.id,
                KIND, sent.message_id)
        return

    user = message.from_user
    user_id = user.id if user else 0
    res = add_reminder(message.chat.id, user_id, _mention(user), text)
    await message.reply(res)


class FillInput(BaseFilter):
    """Відповідь на ForceReply-підказку /fill без аргументів."""

    async def __call__(self, message: Message) -> bool:
        replied = message.reply_to_message
        user = message.from_user
        if not replied or not user or not (message.text or "").strip():
            return False
        if (message.text or "").lstrip().startswith("/"):
            return False
        return input_prompt.match(
            message.chat.id, user.id, KIND, replied.message_id)


async def on_fill_input(message: Message):
    user = message.from_user
    if not user or not message.text:
        return
    res = add_reminder(
        message.chat.id, user.id, _mention(user), message.text.strip())
    await message.reply(res)


def register_handlers(dp):
    dp.message.register(cmd_fill, Command("fill"))
    dp.message.register(on_fill_input, FillInput())


def register_watchers(bot, tasks):
    pass

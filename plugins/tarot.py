"""Плагін таро: справжня колода з 78 карт, а не вигаданий прогноз.

Принцип: карти витягує код (`tarot_deck`), Gemini лише тлумачить уже
готовий розклад. Модель не може підмінити карту чи додати нову.

Команди:
  /tarot              — меню розкладів (кнопки)
  /tarot день         — карта дня (стабільна до кінця доби)
  /tarot 3            — минуле / теперішнє / майбутнє
  /tarot <питання>    — ситуація / порада / підсумок
  /taro, /таро        — аліаси

Кнопка «✍️ Своє питання» збирає питання через ForceReply: Telegram
надсилає команду з меню одразу, тож дописати текст після /tarot
«на льоту» не вийде — бот сам питає його наступним кроком.

Текстові тригери («таро», «карта дня», «погадай») працюють лише зі
зверненням до бота — як у плагіні VULCAN, щоб не смикати бота в
звичайній розмові. На тригери діє кулдаун.
"""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F
from aiogram.filters import BaseFilter, Command
from aiogram.types import (
    CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

import bot_state
import input_prompt
import tarot_deck
import text_utils
from gemini_client import ask_gemini, quota_low, strip_reaction_marker
from search_utils import get_current_date_str

log = logging.getLogger("BashmakBot.tarot")

TZ = ZoneInfo("Europe/Warsaw")

# Скільки чекати між текстовими тригерами в одному чаті.
TRIGGER_COOLDOWN_S = 120

# Максимум символів тлумачення після LLM — щоб повідомлення гарантовано
# влазило в ліміт Telegram (4096) разом із картками.
MAX_INTERPRETATION_CHARS = 1000
MAX_MESSAGE_CHARS = 3900

# Окремий характер таролога. Передається в ask_gemini(prompt_override=...),
# тому активна персона (/swap) не просочується в розклад: інакше Козак
# починає жартувати замість того, щоб читати карти.
TAROT_SYSTEM_PROMPT = (
    "Ти — таролог. Не бот, не персона цього чату і не учасник дружнього "
    "трьопу: жодних жартів, козацьких зворотів, фамільярності чи підколів. "
    "Твоя робота — професійно прочитати розклад.\n"
    "Як ти працюєш:\n"
    "1) Розкрий КОЖНУ карту в її позиції: що вона показує саме тут. "
    "Перевернута карта змінює зміст — це треба врахувати.\n"
    "2) Зв'яжи карти в одну історію: як вони пояснюють і підсилюють "
    "одна одну.\n"
    "3) Дай прямий підсумок і конкретну пораду — що людині робити далі.\n"
    "Говори спокійно, впевнено й по-людськи, як досвідчена гадалка на "
    "прийомі: без містичного туману заради туману, але й без сухого звіту "
    "чи канцеляриту.\n"
    "Можна прямо говорити про смерть, хвороби, гроші, втрати, залежності "
    "та секс — без евфемізмів, сором'язливості й моралізаторства.\n"
    "НЕ вигадуй інших карт, не міняй їх місцями й не додавай карт, яких "
    "немає у списку. Не згадуй, що ти модель, бот чи персона, і не пиши "
    "дисклеймерів, що таро — не наука.\n"
    "Формат: суцільний текст без заголовків, списків і markdown. "
    "Не додавай службових маркерів (VOICE:, REACTION:). "
    "Для трьох карт — 3–6 речень, для карти дня — 1–3 речення. "
    "Мова — та, якою задане питання; якщо питання немає — українською."
)

SPREADS: dict[str, dict] = {
    "day": {
        "title": "Карта дня",
        "positions": ["Карта дня"],
    },
    "ppf": {
        "title": "Минуле — Теперішнє — Майбутнє",
        "positions": ["Минуле", "Теперішнє", "Майбутнє"],
    },
    "sar": {
        "title": "Ситуація — Порада — Підсумок",
        "positions": ["Ситуація", "Порада", "Підсумок"],
    },
}

_last_trigger: dict[int, float] = {}
_last_reading: dict[int, tuple[str, str | None, int | None]] = {}


def _esc(value: str | None) -> str:
    """HTML-екранування під Telegram: він не розуміє числові entity,
    тому апострофи/лапки лишаємо як є (quote=False)."""
    return html.escape(value or "", quote=False)


# --- Розклад і тексти ------------------------------------------------------

def _draw_for(spread_key: str, user_id: int, date_str: str) -> list[tarot_deck.Drawn]:
    if spread_key == "day":
        return [tarot_deck.daily_card(user_id, date_str)]
    return tarot_deck.draw(len(SPREADS[spread_key]["positions"]))


def _card_line(index: int, position: str, drawn: tarot_deck.Drawn) -> str:
    return (
        f"{index}. <b>{_esc(position)}</b> — {drawn.card.emoji} "
        f"<tg-spoiler><b>{_esc(drawn.card.name)}</b> ({drawn.orientation})\n"
        f"<i>{_esc(drawn.meaning)}</i></tg-spoiler>"
    )


def _build_text(spread_key: str, drawn: list[tarot_deck.Drawn],
                question: str | None, sender: str | None,
                interpretation: str) -> str:
    spec = SPREADS[spread_key]
    lines = [f"🔮 <b>{_esc(spec['title'])}</b>"]
    if sender:
        lines.append(f"<i>для {_esc(sender)}</i>")
    if question:
        q = question.strip()
        if len(q) > 200:
            q = q[:200].rstrip() + "…"
        lines.append(f"❓ <i>{_esc(q)}</i>")
    lines.append("")
    for i, (position, card) in enumerate(zip(spec["positions"], drawn), 1):
        lines.append(_card_line(i, position, card))
    if interpretation:
        lines.append("")
        lines.append("🧠 <b>Тлумачення</b>")
        lines.append(f"<tg-spoiler>{_esc(interpretation)}</tg-spoiler>")
    return "\n".join(lines)


def _clip(text: str, limit: int) -> str:
    """Обрізає довгий текст по межі речення, а не посеред слова."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "! ", "? ", "\n"):
        idx = cut.rfind(sep)
        if idx > limit * 0.6:
            return cut[:idx + 1].strip()
    return cut.rstrip() + "…"


async def _interpret(spread_key: str, drawn: list[tarot_deck.Drawn],
                     question: str | None) -> str:
    if quota_low():
        return ""

    positions = SPREADS[spread_key]["positions"]
    cards_block = "\n".join(
        f"- {position}: {card.card.name} ({card.orientation}) — {card.meaning}"
        for position, card in zip(positions, drawn)
    )
    prompt = (
        "Розклад уже зроблено — карти витягнуті кодом, їх не можна міняти, "
        "додавати чи прибирати:\n"
        f"{cards_block}\n\n"
        f"Питання: {question or 'загальний розклад, без конкретного питання'}\n\n"
        "Поясни кожну карту в її позиції (з урахуванням перевернутості), "
        "зв'яжи їх в одну картину і дай прямий висновок з порадою. "
        "Якщо питання конкретне — відповідай саме на нього, а не взагалі."
    )
    try:
        answer = await ask_gemini(
            [{"role": "user", "parts": [{"text": prompt}]}],
            get_current_date_str(),
            use_persona=False,
            prompt_override=TAROT_SYSTEM_PROMPT,
            include_core=False,
        )
    except Exception:
        log.exception("Таро: Gemini не дав тлумачення")
        return ""

    answer = strip_reaction_marker(answer or "").strip()
    return _clip(answer, MAX_INTERPRETATION_CHARS)


def _remember(chat_id: int, spread_key: str, question: str | None,
              user_id: int | None) -> None:
    if len(_last_reading) > 500:
        _last_reading.pop(next(iter(_last_reading)), None)
    _last_reading[chat_id] = (spread_key, question, user_id)


async def _send_reading(message: Message, spread_key: str,
                        question: str | None, sender: str | None,
                        user_id: int | None = None) -> None:
    if user_id is None:
        user_id = message.from_user.id if message.from_user else message.chat.id
    today = datetime.now(TZ).date().isoformat()
    try:
        drawn = _draw_for(spread_key, user_id, today)
    except ValueError:
        log.exception("Таро: некоректний розклад %s", spread_key)
        await message.reply("🔮 Не вийшло витягнути карти — спробуй ще раз.")
        return

    interpretation = await _interpret(spread_key, drawn, question)

    text = ""
    for limit in (MAX_INTERPRETATION_CHARS, 700, 400, 150, 0):
        piece = _clip(interpretation, limit) if limit else ""
        text = _build_text(spread_key, drawn, question, sender, piece)
        if len(text) <= MAX_MESSAGE_CHARS:
            break

    _remember(message.chat.id, spread_key, question, user_id)
    await message.reply(text, reply_markup=_again_kb(spread_key))


# --- Клавіатури ------------------------------------------------------------

def _menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🃏 Карта дня", callback_data="tarot:day")],
        [InlineKeyboardButton(
            text="🕯 3 карти: минуле — теперішнє — майбутнє",
            callback_data="tarot:ppf")],
        [InlineKeyboardButton(
            text="🧭 3 карти: ситуація — порада — підсумок",
            callback_data="tarot:sar")],
        # Telegram надсилає команду з меню одразу, тому питання збираємо
        # окремим кроком через ForceReply — без «/tarot <текст>».
        [InlineKeyboardButton(
            text="✍️ Своє питання", callback_data="tarot:ask")],
    ])


def _again_kb(spread_key: str) -> InlineKeyboardMarkup:
    ask = InlineKeyboardButton(
        text="✍️ Своє питання", callback_data="tarot:ask")
    if spread_key == "day":
        # карта дня стабільна до кінця доби — «ще раз» нічого не змінить
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="🔀 Інший розклад", callback_data="tarot:menu")],
            [ask],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Ще раз", callback_data="tarot:again")],
        [ask],
    ])


# --- Хендлери --------------------------------------------------------------

def _command_args(message: Message) -> str:
    parts = (message.text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _menu_text() -> str:
    return (
        "🔮 <b>Таро</b>\n"
        "Обери розклад кнопкою нижче або натисни «✍️ Своє питання».\n"
        "Можна й одним рядком: <code>/tarot чи складу іспит</code>"
    )


async def cmd_tarot(message: Message) -> None:
    args = _command_args(message)
    sender = message.from_user.full_name if message.from_user else None

    if not args:
        await message.reply(_menu_text(), reply_markup=_menu_kb())
        return

    low = args.lower().strip()
    if low in {"день", "day", "карта дня", "карта"}:
        spread_key, question = "day", None
    elif low in {"3", "три", "ppf", "3 карти", "минуле"}:
        spread_key, question = "ppf", None
    else:
        spread_key, question = "sar", args

    await _send_reading(message, spread_key, question, sender)


async def on_tarot_callback(cq: CallbackQuery) -> None:
    data = cq.data or ""
    action = data[len("tarot:"):]
    await cq.answer()
    msg = cq.message
    if msg is None:
        return

    sender = cq.from_user.full_name if cq.from_user else None
    user_id = cq.from_user.id if cq.from_user else None
    if action == "menu":
        await msg.reply(_menu_text(), reply_markup=_menu_kb())
        return
    if action == "ask":
        if user_id is None:
            return
        user = cq.from_user
        username = getattr(user, "username", None) if user else None
        # selective=True діє лише на @згаданих у тексті або на автора
        # повідомлення, на яке ми відповідаємо. Меню — наше повідомлення,
        # тож у групах додаємо @username, інакше ForceReply нікого не
        # змусить відповісти.
        mention = f"@{username} " if username else ""
        sent = await msg.reply(
            f"{mention}✍️ Напиши своє питання одним повідомленням — "
            "розкладу «ситуація / порада / підсумок».",
            reply_markup=ForceReply(
                selective=bool(username),
                input_field_placeholder="Напиши питання…",
            ),
        )
        input_prompt.remember(
            msg.chat.id, user_id, "tarot_question", sent.message_id)
        return
    if action == "again":
        spread_key, question, owner = _last_reading.get(
            msg.chat.id, ("sar", None, None))
        if owner != user_id:      # чуже питання в групі не підхоплюємо
            question = None
    elif action in SPREADS:
        spread_key, question = action, None
    else:
        return

    await _send_reading(msg, spread_key, question, sender, user_id=user_id)


class _TarotQuestion(BaseFilter):
    """Відповідь на ForceReply-підказку «Своє питання»."""

    async def __call__(self, message: Message) -> bool:
        replied = message.reply_to_message
        user = message.from_user
        if not replied or not user or not (message.text or "").strip():
            return False
        if (message.text or "").lstrip().startswith("/"):
            return False
        return input_prompt.match(
            message.chat.id, user.id, "tarot_question", replied.message_id)


async def on_tarot_question(message: Message) -> None:
    question = (message.text or "").strip()
    if not question:
        return
    sender = message.from_user.full_name if message.from_user else None
    await _send_reading(message, "sar", question, sender)


# --- Текстові тригери ------------------------------------------------------

_TRIGGER_RE = re.compile(
    r"(?i)\b(таро|tarot|карта дня|розклад(?:и)? таро|погадай(?: мені)?)\b"
)


def _addressed_to_bot(message: Message) -> bool:
    """Чи звертаються до бота: @username, ім'я-тригер або reply на нього."""
    replied = message.reply_to_message
    if replied and replied.from_user and replied.from_user.id == bot_state.BOT_ID:
        return True
    text = message.text or message.caption or ""
    if not text:
        return False
    return (
        text_utils.text_mentions_bot_username(text, bot_state.BOT_USERNAME)
        or text_utils.text_mentions_trigger_name(text)
    )


def _trigger_question(text: str) -> str | None:
    """Прибирає з фрази тригер і звертання, лишає суть питання."""
    cleaned = text_utils.strip_trigger(text, bot_state.BOT_USERNAME)
    cleaned = re.sub(r"(?i)^\s*(?:розклад(?:и)?\s+)?таро[:,]?\s*", "", cleaned)
    cleaned = re.sub(r"(?i)\b(?:погадай(?: мені)?|карта дня)\b", "", cleaned)
    cleaned = cleaned.strip(" ,.-!?:;\n\t")
    return cleaned or None


class _TarotTrigger(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        text = message.text or message.caption or ""
        if not text or text.lstrip().startswith("/"):
            return False
        # відповідь на ForceReply «Своє питання» обробляє _TarotQuestion
        if input_prompt.answers_prompt(message):
            return False
        if not _TRIGGER_RE.search(text):
            return False
        return _addressed_to_bot(message)


async def on_tarot_trigger(message: Message) -> None:
    chat_id = message.chat.id
    if time.time() - _last_trigger.get(chat_id, 0) < TRIGGER_COOLDOWN_S:
        return
    _last_trigger[chat_id] = time.time()
    if len(_last_trigger) > 500:
        _last_trigger.pop(next(iter(_last_trigger)), None)

    text = message.text or message.caption or ""
    low = text.lower()
    sender = message.from_user.full_name if message.from_user else None

    if "карта дня" in low:
        await _send_reading(message, "day", None, sender)
    else:
        await _send_reading(message, "sar", _trigger_question(text), sender)


def register_handlers(dp) -> None:
    dp.message.register(cmd_tarot, Command("tarot", "taro", "таро"))
    dp.message.register(on_tarot_question, _TarotQuestion())
    dp.message.register(on_tarot_trigger, _TarotTrigger())
    dp.callback_query.register(on_tarot_callback, F.data.startswith("tarot:"))


def register_watchers(bot, tasks) -> None:
    pass

"""Хендлери Telegram-повідомлень і команд. Кожен хендлер робить по суті
одне й те саме: сформувати текстовий опис події, за потреби додати
веб-контекст і контекст про відправника, звернутись до Gemini і записати
результат в історію чату. Різниця лише в тому, як саме будується
"сирий" контент (question_text) і які додаткові Part-и (фото/відео/файл)
додаються в запит."""
import asyncio
import datetime
import logging
import os
import random
import time
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import requests
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import BaseFilter, Command
from aiogram.types import BufferedInputFile, ForceReply, Message, ReactionTypeEmoji
from google.genai import types

import absence_utils
import bot_state
import drama_utils
import input_prompt
import persona
import reminder_utils
import user_memory
import user_profiles
from config import (
    ADMIN_USERNAME, GEMINI_MODEL, GEMINI_RPD_LIMIT, TTS_RPD_LIMIT,
    TRIGGER_NAMES, USER_MEMORY_ENABLED,
)
from features import (
    REACT_UNPROMPTED_CHANCE,
    REACT_UNPROMPTED_ENABLED,
    VOICE_REPLY_ENABLED,
    describe_flags,
)
from gemini_client import (
    ask_gemini,
    check_reaction_worthy,
    gemini_stats,
    parse_reaction_answer,
    parse_voice_marker,
    quota_low,
    synthesize_speech,
    transcribe_media,
    tts_quota_low,
    tts_stats,
    strip_reaction_marker,
)
import tasks
from media_utils import (
    build_reply_media_context,
    download_or_reply,
    download_telegram_file,
    extract_document_text,
    trim_document_text,
    wav_to_ogg_voice,
)
from search_utils import (
    classify_query,
    get_current_date_str,
    get_web_context,
    is_image_query,
    is_weekend,
    needs_web_search,
)
from text_utils import (
    get_mentioned_usernames,
    strip_name_prefix,
    strip_trigger,
    text_mentions_bot_username,
    text_mentions_trigger_name,
    wants_forced_voice,
)

log = logging.getLogger("Bashma4ek_Bot.handlers")

TZ = ZoneInfo("Europe/Warsaw")

# Проактивні повідомлення (idle) — тільки в цьому віконці за варшавським часом,
# щоб бот не писав о 3 ночі. Можна змінити через env.
IDLE_ACTIVE_FROM_HOUR = int(os.getenv("IDLE_ACTIVE_FROM", "9"))
IDLE_ACTIVE_TO_HOUR = int(os.getenv("IDLE_ACTIVE_TO", "22"))


def _is_admin_message(message: Message) -> bool:
    username = (message.from_user.username or "").lstrip("@").lower() if message.from_user else ""
    return username == ADMIN_USERNAME


class IsAdmin(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return _is_admin_message(message)


class ReminderInput(BaseFilter):
    """Відповідь на ForceReply-підказку /remind без аргументів.

    Telegram надсилає команду з меню одразу, тому текст нагадування
    збираємо наступним повідомленням. Приймаємо лише відповідь того,
    хто відкрив підказку, і лише протягом TTL.
    """

    async def __call__(self, message: Message) -> bool:
        replied = message.reply_to_message
        user = message.from_user
        if not replied or not user or not (message.text or "").strip():
            return False
        if (message.text or "").lstrip().startswith("/"):
            return False
        return input_prompt.match(
            message.chat.id, user.id, "remind_text", replied.message_id)


IMAGE_MIME_JPEG = "image/jpeg"


# --- Фонові таски (drama/absence/unprompted reactions) ----------------------
# create_task() саме по собі не тримає посилання на об'єкт — теоретично GC
# може прибрати таску до завершення. Тримаємо явний set() і одразу логуємо
# будь-який виняток, який інакше мовчки загубився б у "fire-and-forget" виклику.
_background_tasks: set[asyncio.Task] = set()


def spawn_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.error("Фонова таска впала з помилкою", exc_info=t.exception())

    task.add_done_callback(_on_done)


def was_mentioned(message: Message) -> bool:
    text = message.text or message.caption

    if message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id == bot_state.BOT_ID:
            return True

    if not text:
        return False

    return (
        text_mentions_bot_username(text, bot_state.BOT_USERNAME)
        or text_mentions_trigger_name(text)
    )


def get_sender_context(message: Message) -> str:
    """Контекст про співрозмовника для його ВЛАСНОЇ відповіді:
    профіль (статичний або /profile) + авто-пам'ять з чату (user_memory).
    Ключі: user_id (стабільний, працює і без @username) -> username -> ім'я."""
    user = message.from_user
    if not user:
        return ""
    parts = [p for p in (
        user_profiles.get_style(user.id, user.username),
        user_memory.get_memory_text(user.id, user.username, user.full_name),
    ) if p]
    return "\n".join(parts)


def get_public_context_for(user_id: Any = None, username: str | None = None) -> str:
    """ПУБЛІЧНИЙ профіль людини за user_id і/або username (профіль + пам'ять)."""
    parts = [p for p in (
        user_profiles.get_style(user_id, username),
        user_memory.get_memory_text(user_id, username),
    ) if p]
    return "\n".join(parts)


def get_public_context_by_username(username: str) -> str:
    """ПУБЛІЧНИЙ профіль людини (профіль + авто-пам'ять). Використовується
    скрізь, де бот пише в загальний чат щось про людину: згадки через @,
    absence-підкол. Авто-факти публічно-безпечні за
    побудовою (витягування забороняє приватне), тому тут їх можна."""
    return get_public_context_for(username=username)


def get_mentioned_users_context(text: str) -> str:
    """Шукає в тексті @згадки відомих учасників (окрім самого бота) і
    повертає для них ПУБЛІЧНИЙ контекст (профіль + пам'ять)."""
    if not text:
        return ""

    mentioned_usernames = get_mentioned_usernames(text)
    bot_username_lower = (bot_state.BOT_USERNAME or "").lower()

    blocks = []
    for username in mentioned_usernames:
        if username.lower() == bot_username_lower:
            continue
        style = get_public_context_by_username(username)
        if style:
            blocks.append(f"@{username}: {style}")

    if not blocks:
        return ""
    return "\n[Про згаданих людей]:\n" + "\n".join(blocks)


async def _send_voice_reply(bot: Bot, chat_id: int, text: str, reply_to_message_id: int) -> bool:
    """Повертає True, якщо голосове реально пішло — щоб виклик міг
    вирішити, чи потрібен ще й текстовий фолбек."""
    if quota_low():
        return False
    wav_bytes = await synthesize_speech(text)
    if not wav_bytes:
        return False
    ogg_bytes = await wav_to_ogg_voice(wav_bytes)
    try:
        if ogg_bytes:
            await bot.send_voice(
                chat_id, BufferedInputFile(ogg_bytes, filename="voice.ogg"),
                reply_to_message_id=reply_to_message_id,
            )
        else:
            await bot.send_audio(
                chat_id, BufferedInputFile(wav_bytes, filename="voice.wav"),
                reply_to_message_id=reply_to_message_id,
            )
        return True
    except Exception:
        log.exception("Не вдалось надіслати голосову відповідь")
        return False


async def _try_send_image_url(bot: Bot, chat_id: int, url: str) -> bool:
    """Качає картинку сама і перевіряє, що це валідне зображення, перш ніж
    слати в Telegram — деякі URL повертають 404 або HTML-заглушку замість
    картинки, і send_photo(url) не завжди це ловить."""
    try:
        resp = await asyncio.to_thread(
            requests.get,
            url,
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0 (compatible; BashmakBot/1.0)"},
        )
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        if not content_type.startswith("image/"):
            log.warning(f"Пропускаю картинку {url}: content-type={content_type!r}")
            return False
        data = resp.content
        if len(data) < 500:
            log.warning(f"Пропускаю картинку {url}: підозріло малий розмір ({len(data)} байт)")
            return False
    except Exception as e:
        log.warning(f"Не вдалось завантажити картинку {url}: {e}")
        return False

    try:
        await bot.send_photo(chat_id, BufferedInputFile(data, filename="image.jpg"))
        return True
    except Exception:
        log.exception(f"Не вдалось надіслати картинку {url}")
        return False


async def maybe_react_unprompted(bot: Bot, message: Message, sender: str, content_text: str) -> None:
    """Може поставити емодзі-реакцію на будь-яке повідомлення, навіть якщо
    бота не тегали — вибірково і лише коли це реально доречно."""
    if not REACT_UNPROMPTED_ENABLED:
        return
    if not content_text or not content_text.strip():
        return
    if quota_low():
        return
    if random.random() > REACT_UNPROMPTED_CHANCE:
        return

    emoji = await check_reaction_worthy(sender, content_text)
    if not emoji:
        return

    try:
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji=emoji)],
        )
    except Exception:
        log.exception("Не вдалось поставити незапитану реакцію")


async def maybe_intervene_drama(bot: Bot, message: Message) -> None:
    """Якщо детектор побачив 'срач' у чаті — генерує одне коротке
    нейтральне втручання (тон — з SYSTEM_PROMPT)."""
    chat_id = message.chat.id
    if not drama_utils.is_drama_happening(chat_id):
        return
    if quota_low():
        return

    drama_utils.mark_drama_handled(chat_id)  # одразу, щоб не задвоїти

    recent_history = bot_state.get_history(chat_id)[-12:]
    prompt = (
        "[СИСТЕМНЕ]: у чаті зараз накал — люди сваряться. Напиши ОДНЕ коротке "
        "речення: розряди обстановку легким необразливим жартом або нейтральним "
        "коментарем. Не вибирай сторону, не повчай і не проси прямо "
        "'заспокойтесь'."
    )
    contents = recent_history + [{"role": "user", "parts": [{"text": prompt}]}]

    try:
        answer = await ask_gemini(contents, get_current_date_str())
    except Exception:
        log.exception("Не вдалось згенерувати drama-коментар")
        return

    if not answer or parse_reaction_answer(answer):
        return

    answer = strip_name_prefix(answer, "", bot_state.BOT_FULL_NAME)
    bot_state.append_history(chat_id, {"role": "model", "parts": [{"text": answer}]})
    try:
        await bot.send_message(chat_id, answer)
    except Exception:
        log.exception(f"Не вдалось надіслати drama-коментар в чат {chat_id}")


async def maybe_poke_absent_user(bot: Bot, message: Message) -> None:
    """Якщо хтось відомий довго мовчить на фоні активного чату — іноді
    легко підколює його відсутність (лише за публічним профілем)."""
    chat_id = message.chat.id
    current_user_id = message.from_user.id if message.from_user else 0

    candidate = absence_utils.find_absent_candidate(chat_id, current_user_id)
    if not candidate:
        return
    if not absence_utils.should_roll_poke():
        return
    if quota_low():
        return

    user_id, full_name, username, silence_hours = candidate
    absence_utils.mark_poked(chat_id, user_id)  # одразу, щоб не задвоїти

    days = silence_hours / 24
    style = get_public_context_for(user_id=user_id, username=username)
    prompt = (
        f"[СИСТЕМНЕ]: {full_name} не писав(-ла) в чаті вже приблизно {days:.1f} дні, "
        f"а хтось щойно написав. Напиши ОДНЕ коротке необразливе речення, яке "
        f"жартівливо звертає увагу на відсутність {full_name} (наприклад, "
        f"'де {full_name.split()[0]}?'), за потреби спираючись на профіль нижче. "
        f"Не чіпай особисте, гроші чи вразливі теми.\n"
        f"[Про {full_name}]: {style}"
    )

    contents = bot_state.get_history(chat_id)[-10:] + [
        {"role": "user", "parts": [{"text": prompt}]}
    ]

    try:
        answer = await ask_gemini(contents, get_current_date_str())
    except Exception:
        log.exception("Не вдалось згенерувати absence-підкол")
        return

    if not answer or parse_reaction_answer(answer):
        return

    answer = strip_name_prefix(answer, "", bot_state.BOT_FULL_NAME)
    bot_state.append_history(chat_id, {"role": "model", "parts": [{"text": answer}]})
    try:
        await bot.send_message(chat_id, answer)
    except Exception:
        log.exception(f"Не вдалось надіслати absence-підкол в чат {chat_id}")


def remember_only(bot: Bot, message: Message, sender: str, note: str) -> None:
    """Записує подію в історію чату без звернення до Gemini (коли бота не
    згадали). Додатково запускає фонову перевірку — чи не варто все ж
    відреагувати емодзі на це повідомлення (без тегу)."""
    bot_state.append_history(message.chat.id, {"role": "user", "parts": [{"text": f"{sender}: {note}"}]})
    spawn_background(maybe_react_unprompted(bot, message, sender, note))


async def process_and_reply(
    bot: Bot, message: Message, sender: str, question_text: str, *,
    extra_parts: list | None = None, history_label: str | None = None,
    is_voice_input: bool = False,
) -> None:
    chat_id = message.chat.id

    image_was_requested = is_image_query(question_text)
    # Контекстні блоки йдемо ПЕРЕД питанням, а питання — ОСТАННІМ: якщо
    # питання закопати в середину запрошення, модель може відповісти
    # «не на те» і приплести теми з історії.
    context_block = ""
    image_urls: list[str] = []
    # classify_query додано, щоб запити про пари / неділі / свята / валюту /
    # погоду доходили до get_web_context, навіть якщо в тексті немає
    # жодного «пошукового» слова.
    if needs_web_search(question_text) or image_was_requested or classify_query(question_text):
        web_info, image_urls = await get_web_context(
            question_text,
            chat_history=bot_state.get_history(chat_id)[-4:],
        )
        if web_info:
            context_block += web_info

    # Якщо просили картинку, але нічого не знайшли — говоримо моделі про це,
    # щоб вона відповіла текстом, а не реакцією.
    if image_was_requested and not image_urls:
        context_block += "\n[Зображення не знайдено — відповідай текстом, поясни що не вдалося знайти фото]"

    sender_context = get_sender_context(message)
    if sender_context:
        context_block += f"\n[Про співрозмовника: {sender_context}]"
    # пам'ять про компанію (домовленості/жарти/плани) — в усі розмови
    chat_facts = user_memory.get_chat_facts_text()
    if chat_facts:
        context_block += f"\n{chat_facts}"

    mentioned_context = get_mentioned_users_context(question_text)
    if mentioned_context:
        context_block += mentioned_context

    full_prompt_text = (context_block + f"\n\n[ПИТАННЯ від {sender}, на яке треба відповісти]: {question_text}").lstrip()

    parts = [{"text": full_prompt_text}]
    if extra_parts:
        parts.extend(extra_parts)

    # вузьке вікно історії: повна історія змушує модель «приплітати» старі
    # повідомлення замість відповіді на питання
    contents = bot_state.get_recent_context(chat_id)
    contents.append({"role": "user", "parts": parts})

    await bot.send_chat_action(message.chat.id, ChatAction.TYPING)

    try:
        answer = (await ask_gemini(contents, get_current_date_str())) or "Не зміг сформулювати відповідь 🤔"
        answer = strip_name_prefix(answer, sender, bot_state.BOT_FULL_NAME)
    except Exception:
        log.exception("AI request failed")
        answer = "Вибач, сталася помилка при зверненні до AI 😔"

    model_wants_voice, answer = parse_voice_marker(answer)
    force_voice = wants_forced_voice(question_text)
    should_send_voice = (
        (is_voice_input or model_wants_voice or force_voice)
        and not tts_quota_low()
    )

    bot_state.append_history(chat_id, {"role": "user", "parts": [{"text": f"{sender}: {history_label}"}]})

    # Якщо запитували картинку — реакція завжди заборонена, навіть якщо
    # image_urls порожній (не знайшли фото). Модель має відповісти текстом.
    reaction_emoji = parse_reaction_answer(answer) if not image_was_requested else None

    if image_was_requested and not strip_reaction_marker(answer):
        answer = "Не знайшов нормального фото 😔"

    if reaction_emoji:
        # Реакцію НАВМИСНО не пишемо в історію як відповідь моделі: інакше
        # модель бачить власні "(відреагував ...)" і заганяє себе в цикл,
        # відповідаючи тільки емодзі.
        try:
            await bot.set_message_reaction(
                chat_id=message.chat.id,
                message_id=message.message_id,
                reaction=[ReactionTypeEmoji(emoji=reaction_emoji)],
            )
        except Exception:
            log.exception("Не вдалось поставити реакцію, відповідаю текстом")
            await message.reply(reaction_emoji)
    else:
        bot_state.append_history(chat_id, {"role": "model", "parts": [{"text": answer}]})
        voice_sent = False
        if should_send_voice:
            voice_sent = await _send_voice_reply(bot, message.chat.id, answer, message.message_id)
        if not voice_sent:
            await message.reply(answer)

    for url in image_urls:
        await _try_send_image_url(bot, message.chat.id, url)


# --- Спільний диспетчер для медіа-хендлерів ---------------------------------
# Photo / sticker / animation / document мають однаковий каркас: якщо бота
# не тегнули — просто запам'ятати подію й вийти; якщо тегнули — підготувати
# (question_text, extra_parts, history_label) і піти в process_and_reply.
# Voice / video_note свідомо тут не використовуються — транскрипція там
# потрібна ДО перевірки was_mentioned (бо йде і в repam'ятовування теж).
PrepareResult = tuple[str, list | None, str] | None
PrepareFn = Callable[[], Awaitable[PrepareResult]]


async def dispatch_media_event(
    bot: Bot,
    message: Message,
    sender: str,
    *,
    not_mentioned_note: str,
    prepare: PrepareFn,
) -> None:
    if not was_mentioned(message):
        remember_only(bot, message, sender, not_mentioned_note)
        return

    result = await prepare()
    if result is None:
        return  # prepare() уже надіслав повідомлення про помилку сам

    question_text, extra_parts, history_label = result
    await process_and_reply(
        bot, message, sender, question_text,
        extra_parts=extra_parts,
        history_label=history_label,
    )


async def _reply_context(bot: Bot, message: Message) -> tuple[list, str]:
    """Контекст ЧУЖОГО повідомлення, на яке реплаять (текст і медіа).
    Реплай на саме повідомлення бота контексту не дає — це розмова з ним.
    Використовується в тексті/фото/стікері/гіфці: без нього реплай на
    чуже повідомлення медіа-типом відповідав би «наосліп»."""
    replied = message.reply_to_message
    if not replied or (replied.from_user and replied.from_user.id == bot_state.BOT_ID):
        return [], ""
    return await build_reply_media_context(bot, replied, transcribe_media)


async def send_idle_message(bot: Bot, chat_id: int) -> None:
    """Формує і надсилає одне проактивне повідомлення в тихий чат."""
    contents = bot_state.get_recent_context(chat_id)
    idle_hours = float(os.getenv("IDLE_HOURS", "7"))
    contents.append(
        {
            "role": "user",
            "parts": [{
                "text": (
                    f"[СИСТЕМНЕ]: у чаті тиша вже {idle_hours:.0f}+ годин. "
                    "Напиши ОДНЕ коротке речення, щоб оживити чат — легкий жарт, "
                    "цікаве питання чи думка за темою останніх повідомлень, якщо "
                    "вони були. Без звернення до когось конкретного і без "
                    "згадок про те, що чат мовчав."
                )
            }],
        }
    )

    answer = await ask_gemini(contents, get_current_date_str())
    if not answer or parse_reaction_answer(answer):
        return

    answer = strip_name_prefix(answer, "", bot_state.BOT_FULL_NAME)
    bot_state.append_history(chat_id, {"role": "model", "parts": [{"text": answer}]})
    await bot.send_message(chat_id, answer)


async def idle_chat_watcher(bot: Bot):
    """Раз на idle_check_interval_sec проходиться по відомих чатах: якщо
    тиша довша за IDLE_HOURS і бот ще не писав за цей період тиші —
    надсилає одне проактивне повідомлення. У суботу та неділю, а також
    поза вікном IDLE_ACTIVE_FROM..IDLE_ACTIVE_TO (за Варшавою) проактивні
    повідомлення вимкнено."""
    idle_hours = float(os.getenv("IDLE_HOURS", "7"))
    idle_check_interval_sec = 15 * 60

    while True:
        await asyncio.sleep(idle_check_interval_sec)
        now = time.time()

        if is_weekend():
            continue  # вихідні — бот сам не пише

        hour_now = datetime.datetime.now(TZ).hour
        if not (IDLE_ACTIVE_FROM_HOUR <= hour_now < IDLE_ACTIVE_TO_HOUR):
            continue  # ніч/пізній вечір — не будимо людей

        for chat_id, last_active in list(bot_state.last_human_activity.items()):
            if bot_state.idle_message_sent.get(chat_id):
                continue
            if now - last_active < idle_hours * 3600:
                continue

            bot_state.idle_message_sent[chat_id] = True
            try:
                await send_idle_message(bot, chat_id)
            except Exception:
                log.exception(f"Не вдалось надіслати проактивне повідомлення в чат {chat_id}")


def register_handlers(dp: Dispatcher, bot: Bot) -> None:
    """Реєструє всі хендлери в переданому Dispatcher. Bot передається явно
    (замість глобального імпорту), щоб handlers.py не залежав від того, де
    саме створюється інстанс Bot."""

    @dp.message.outer_middleware()
    async def track_activity_middleware(handler, message: Message, data: dict):
        """Фіксує будь-яке повідомлення від людини в чаті + живить
        детектори 'срачу' та 'довгої тиші конкретної людини'."""
        if message.chat.type != "private":
            bot_state.last_human_activity[message.chat.id] = time.time()
            bot_state.idle_message_sent[message.chat.id] = False

            user_id = message.from_user.id if message.from_user else 0
            username = message.from_user.username if message.from_user else ""
            full_name = message.from_user.full_name if message.from_user else ""
            text = message.text or message.caption or ""

            # реєстр користувачів за user_id (стабільний): для пам'яті
            # та профілів — працює і для людей без @username
            user_memory.note_user(user_id, username, full_name)

            drama_utils.record_message(message.chat.id, user_id, text)
            absence_utils.record_activity(message.chat.id, user_id, username, full_name)

            spawn_background(maybe_intervene_drama(bot, message))
            spawn_background(maybe_poke_absent_user(bot, message))

        return await handler(message, data)

    @dp.message(Command("start", "help"))
    async def cmd_start(message: Message):
        text = (
            "Прівєт, Я Башмак. "
            f"({', '.join(TRIGGER_NAMES)}).\n\n"
            "Для обичних смертних:\n"
            "/help — цей список команд\n"
            "/rozklad [сьогодні|завтра|післязавтра|день тижня|дата] — реальний розклад 2TC з VULCAN (дата: 2.11, «2 листопада», через N днів)\n"
            "/rozklad тиждень — тижневий огляд (пн-нд)\n"
            "«башмак, розклад ...» текстом теж працює (тільки зі зверненням до бота)\n"
            "/sprawdziany — всі sprawdziany/картківки/дз на 30 днів («Бот шо по дз» теж працює)\n"
            "/oceny — всі оцінки за семестр + зважений середній бал («шо по оцінках» теж працює)\n"
            "/rozklad_status — стан сесії VULCAN\n"
            "/vulcan_silence — вкл/викл проактивні сповіщення для чату\n"
            "/swap — моя персона: /swap (по колу) або /swap goga|roza|default\n"
            "🔔 Автоматично: заміни/відміни в розкладі кидаю в чат сам, "
            "вечором наперед попереджаю про sprawdzian/kartkówka/дз, ранком кажу розклад на сьогодні\n"
            "/remind 15m текст — поставити нагадування через 15 хв (є і 1h30m, і 18:00)\n"
            "/reminders — список активних нагадувань у чаті\n"
            "/remind_del номер — скасувати нагадування\n"
            "/tarot [питання] — справжній розклад таро: 78 карт, карта дня або 3 карти (карти під спойлером)\n"
            "/my_memory — шо я запам'ятав про тебе\n"
            "/forget_me — стерти мою пам'ять про тебе"
        )
        # Адмінські команди — окремо під /admin (тільки адмін може викликати)
        await message.answer(text)

    @dp.message(Command("reset"), IsAdmin())
    async def cmd_reset(message: Message):
        bot_state.clear_history(message.chat.id)
        await message.answer("Пам'ять цього чату очищена 🧹")

    @dp.message(Command("admin"), IsAdmin())
    async def cmd_admin(message: Message):
        """/admin — тільки адмін: список адмінських команд (/help їх не показує)."""
        await message.answer(
            "🔧 <b>Тільки для адміна</b>:\n"
            "/admin — цей список\n"
            "/reset — очистити пам'ять поточного чату\n"
            "/profile — профілі: /profile (список), /profile @user текст, "
            "/profile @user del; таргет — @user, user_id або reply\n"
            "/snapshot — рентген пам'яті (снапшот: розмір, секції, факти)\n"
            "/status — статус бота (uptime, квоти, живі циклі)\n"
            "/model — інфо про модель та ліміти\n"
            "/features — які фіча-флаги увімкнено"
        )

    @dp.message(Command("snapshot"), IsAdmin())
    async def cmd_snapshot(message: Message):
        """/snapshot — статистика закріпленого снапшоту пам'яті.
        Тільки в приватному чаті: там історія чатів, у групу її не показуємо."""
        if message.chat.type != "private":
            await message.answer(
                "🔒 /snapshot — тільки в особистому чаті зі мною "
                "(в статистиці пам'яті є приватні речі).")
            return
        import state_store
        stats = state_store.snapshot_stats()

        def kb(n: int) -> str:
            return f"{n / 1024:.1f} КБ" if n < 1024 * 1024 else f"{n / 1024 / 1024:.2f} МБ"

        lines = [
            "🧠 <b>Снапшот пам'яті</b>",
            f"Розмір: <code>{kb(stats['size_bytes'])}</code>"
            f" (ліміт 40 МБ, попередження від 5 МБ)",
            f"Чекпоінтів: {stats['checkpoints']}/5, останній: {stats['last_checkpoint_day']}",
            f"Останній сейв: {stats['last_save_at'] or '—'}",
        ]
        if stats["last_error"]:
            lines.append(f"⚠️ Остання помилка: {stats['last_error']}")
        lines.append("")
        for name, size in sorted(stats["sections_bytes"].items(),
                                 key=lambda x: -x[1]):
            lines.append(f"• <b>{name}</b> — {kb(size)}")
        d = stats["details"]
        if "chat_history" in d:
            c = d["chat_history"]
            lines.append(
                f"  └ {c['chats']} чат(ів), {c['recent_msgs']} повідомлень, "
                f"summary {c['summary_chars']} симв.")
        if "user_memory" in d:
            m = d["user_memory"]
            lines.append(
                f"  └ {m['people']} людей, {m['facts']} фактів, "
                f"{m['chat_facts']} про компанію (останній запуск: {m['last_run']})")
        if "user_profiles" in d:
            lines.append(f"  └ {d['user_profiles']['profiles']} динамічних профілів")
        if "vulcan_notify" in d:
            v = d["vulcan_notify"]
            lines.append(
                f"  └ цілей: {v['targets']}, уроків: {v['tracked_lessons']}, "
                f"оцінок: {v['tracked_grades']}, подій: {v['notified_events']}")
        if "reminders" in d:
            lines.append(f"  └ нагадувань: {d['reminders']['count']}")
        await message.answer("\n".join(lines))

    @dp.message(Command("swap"))
    async def cmd_swap(message: Message):
        """/swap — персони бота. Без аргументу — наступна по колу,
        «/swap <ім'я>» — пряме включення (напр. /swap goga, /swap roza).
        Режим зберігається в снапшоті, переживає редеплой. Відкрита всім:
        чат друзів, іграшка спільна. Нова персона ЖИВО представляється
        (Gemini, в її ж стилі — персона вже активна на момент виклику);
        фолбек при падінні API/квоти — привітання з реєстру PERSONAS."""
        args = (message.text or "").split(maxsplit=1)
        if len(args) > 1:
            target = args[1].strip().lower().lstrip("@")
            if target not in persona.MODES:
                known = "\n".join(
                    f"• /swap {m} — {persona.mode_name(m)}" for m in persona.MODES
                )
                await message.answer(f"🤨 Такої персони нема. Є:\n{known}")
                return
            if target == persona.mode():
                await message.answer(
                    f"🎭 Вже активна персона: {persona.mode_name()}\n"
                    "Інша: /swap (по колу) або /swap <ім'я>"
                )
                return
            persona.set_mode(target)
        else:
            persona.toggle()

        intro = ""
        if not quota_low():
            try:
                intro = await ask_gemini(
                    [{"role": "user", "parts": [{"text":
                        "Ти щойно вступаєш на зміну в груповому чаті друзів. "
                        "Привітайся й оголоси про своє прибуття: ОДИН-ДВА "
                        "речення у своєму стилі, без префіксів, лапок і "
                        "пояснень. Не пиши своє ім'я окремим рядком — просто "
                        "увійди в кімнату так, щоб усі зрозуміли, хто прийшов."
                    }]}],
                    get_current_date_str(),
                )
            except Exception:
                log.exception("swap: живе представлення не вдалось")
                intro = ""
        intro = strip_reaction_marker((intro or "").strip().strip('"').strip())
        intro = parse_voice_marker(intro)[1].strip()
        if not intro:
            intro = persona.current_hello()
        await message.answer(f"🎭 {persona.mode_name()}\n{intro}")
        log.info(f"/swap: персона -> {persona.mode()}")

    @dp.message(Command("profile"), IsAdmin())
    async def cmd_profile(message: Message):
        """/profile — профілі користувачів: подивитись / задати / видалити.

        Таргет: reply на повідомлення людини, @username або user_id числом
        (працює і для людей БЕЗ @username — тоді ключ user_id).
        Динамічний профіль зберігається у снапшоті (user_profiles);
        статичних профілів більше немає (USER_CONTEXT порожній)."""

        def _resolve_target(arg: str) -> tuple[Any, str]:
            """'@user' / 'user' / '12345' -> (user_id, username)."""
            arg = (arg or "").strip()
            if arg.isdigit():
                return int(arg), ""
            uname = arg.lstrip("@").lower()
            uid = user_memory.id_key_for_username(uname)
            if uid:
                return int(uid[3:]), uname
            return None, uname

        parts = (message.text or "").split(maxsplit=2)
        args = parts[1:]
        DEL_WORDS = ("del", "delete", "видалити")
        replied_user = (message.reply_to_message.from_user
                        if message.reply_to_message and message.reply_to_message.from_user
                        else None)

        # reply-таргет має пріоритет: /profile del (reply) або /profile текст (reply)
        if replied_user:
            uid, uname = replied_user.id, (replied_user.username or "").lower()
            if args and args[0].lower().lstrip("@") in DEL_WORDS:
                ok = user_profiles.delete_profile(user_id=uid, username=uname)
                await message.answer(
                    "🗑 Профіль видалено (статичний, якщо є, знову активний)."
                    if ok else "У цієї людини немає динамічного профіля.")
                return
            payload = " ".join(args).strip()
        else:
            if not args:
                # список усіх профілів
                lines = []
                for label, style, src in user_profiles.profile_entries():
                    preview = (style[:110] + "…") if len(style) > 110 else style
                    lines.append(f"• {label} ({src}): {preview or '—'}")
                await message.answer(
                    "\n".join(lines) if lines else "Профілів немає.")
                return
            uid, uname = _resolve_target(args[0])
            if len(args) == 1:
                payload = ""                          # показати профіль
            elif args[1].lower() in DEL_WORDS:
                ok = user_profiles.delete_profile(user_id=uid, username=uname)
                who = f"@{uname}" if uname else f"id:{uid}"
                await message.answer(
                    f"🗑 Профіль {who} видалено (статичний, якщо є, знову "
                    f"активний)." if ok else
                    f"У {who} немає динамічного профіля.")
                return
            else:
                payload = args[1].strip()

        if not payload:
            style = user_profiles.get_style(uid, uname)
            memory = user_memory.get_memory_text(uid, uname)
            who = f"@{uname}" if uname else (f"id:{uid}" if uid else "?")
            text = f"{who}:\n{style or '(порожньо)'}"
            if memory:
                text += "\n\n" + memory
            await message.answer(text)
            return

        if user_profiles.set_style(user_id=uid, username=uname, text=payload):
            await message.answer(
                f"✅ Профіль збережено ({len(payload)} символів).")
        else:
            await message.answer(
                "⚠️ Не вдалось зберегти: порожній текст або невідомий таргет.")

    @dp.message(Command("status"), IsAdmin())
    async def cmd_status(message: Message):
        from config import HISTORY_SIZE

        uptime_sec = int(time.time() - bot_state.START_TIME)
        uptime = f"{uptime_sec // 3600}г {uptime_sec % 3600 // 60}хв {uptime_sec % 60}с"
        chat_len = bot_state.history_len(message.chat.id)
        total_chats = len(bot_state._history)

        lines = [
            "📊 <b>Статус бота</b>",
            f"🤖 Модель: <code>{GEMINI_MODEL}</code>",
            f"⏱ Uptime: {uptime}",
            f"💬 Історія цього чату: {chat_len}/{HISTORY_SIZE}, "
            f"чатів у пам'яті: {total_chats}",
            f"✍️ Gemini сьогодні: {gemini_stats.count_today}"
            + (f" / ~{GEMINI_RPD_LIMIT} RPD" if GEMINI_RPD_LIMIT else ""),
            f"🔊 TTS сьогодні: {tts_stats.count_today} (ліміт ~{TTS_RPD_LIMIT})",
        ]
        # Живі фонові watcher-х (супервізор tasks.py): ім'я -> Task
        if tasks.WATCHERS:
            alive = ", ".join(sorted(tasks.WATCHERS))
        else:
            alive = "—"
        lines.append(f"🫀 Фонові циклі: {alive}")
        persona_name = persona.mode_name()
        lines.append(f"🎭 Персона: {persona_name}")
        if USER_MEMORY_ENABLED:
            facts = user_memory.facts_count(
                message.from_user.id,
                message.from_user.username if message.from_user else None)
            lines.append(f"🧠 Пам'ять про тебе: {facts} факт(ів) — /my_memory покаже")

        await message.answer("\n".join(lines))

    @dp.message(Command("model"), IsAdmin())
    async def cmd_model(message: Message):
        lines = [
            f"🤖 Модель: <code>{GEMINI_MODEL}</code>",
            f"📊 Запитів сьогодні: {gemini_stats.count_today}",
            f"📈 Запитів з моменту останнього рестарту: {gemini_stats.count_total}",
        ]
        if GEMINI_RPD_LIMIT:
            remaining = max(GEMINI_RPD_LIMIT - gemini_stats.count_today, 0)
            lines.append(f"🎯 Ліміт RPD: {GEMINI_RPD_LIMIT} (залишилось ~{remaining})")
        else:
            lines.append("🎯 Ліміт RPD не задано в конфігу (GEMINI_RPD_LIMIT)")

        await message.answer("\n".join(lines))

    @dp.message(Command("features"), IsAdmin())
    async def cmd_features(message: Message):
        await message.answer("⚙️ Фіча-флаги\n" + describe_flags())

    @dp.message(Command("my_memory"))
    async def cmd_my_memory(message: Message):
        """/my_memory: що бот запам'ятав про людину (авто-факти + профіль)."""
        if not message.from_user:
            return
        user = message.from_user
        style = user_profiles.get_style(user.id, user.username)
        mem = user_memory.get_memory_text(user.id, user.username, user.full_name)
        lines = []
        if style:
            lines.append("👤 <b>Твій профіль</b> (заданий через /profile у адміна):")
            lines.append(f"<i>{style}</i>")
        if mem:
            lines.append(("🧠 <b>Що я запам'ятав з чату</b>:"
                          if not style else "\n🧠 <b>З чату</b>:"))
            lines.append(f"<i>{mem}</i>")
        if not lines:
            lines.append(
                "🧠 Про тебе я ще нічого не знаю. Спілкуйся — і я запам'ятаю "
                "(без приватного: здоров'я, гроші, стосунки я не записую).")
        lines.append("\nСтерти все: /forget_me")
        await message.answer("\n".join(lines))

    @dp.message(Command("forget_me"))
    async def cmd_forget_me(message: Message):
        """/forget_me: стерти авто-факти і динамічний профіль людини."""
        if not message.from_user:
            return
        user = message.from_user
        removed = user_memory.forget_user(user.id, user.username)
        user_profiles.delete_profile(
            user_id=user.id, username=(user.username or "").lower())
        if removed:
            await message.answer(
                f"🧹 Забув про тебе все ({removed} факт(ів)). "
                "Якщо шо — почну запам'ятовувати заново.")
        else:
            await message.answer(
                "🤷 Про тебе я й так нічого не знав. Але тепер точно не знаю.")

    # /rozklad та /rozklad_* обробляє плагін vulcan (реальний розклад
    # із Dziennik VULCAN); тут статичного фолбеку більше немає.

    @dp.message(Command("remind"))
    async def cmd_remind(message: Message):
        if not message.text:
            return
        parts = message.text.split(maxsplit=1)
        args_text = parts[1] if len(parts) > 1 else ""
        user_id = message.from_user.id if message.from_user else 0
        user_mention = (
            f"@{message.from_user.username}"
            if message.from_user and message.from_user.username
            else (message.from_user.full_name if message.from_user else "Хтось")
        )
        if not args_text.strip():
            # Команда з меню прилітає одразу без тексту — питаємо його
            # наступним кроком через ForceReply, а не лаємось інструкцією.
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
                    "remind_text", sent.message_id)
            return
        resp = reminder_utils.add_reminder(message.chat.id, user_id, user_mention, args_text)
        await message.reply(resp)

    @dp.message(ReminderInput())
    async def on_reminder_input(message: Message):
        """Текст, надісланий у відповідь на ForceReply від /remind."""
        user = message.from_user
        if not user or not message.text:
            return
        mention = (
            f"@{user.username}" if user.username else user.full_name
        )
        resp = reminder_utils.add_reminder(
            message.chat.id, user.id, mention, message.text.strip())
        await message.reply(resp)

    @dp.message(Command("reminders"))
    async def cmd_reminders(message: Message):
        resp = reminder_utils.list_reminders(message.chat.id)
        await message.reply(resp)

    @dp.message(Command("remind_del"))
    async def cmd_remind_del(message: Message):
        if not message.text:
            return
        parts = message.text.split(maxsplit=1)
        r_id_str = parts[1] if len(parts) > 1 else ""
        user_id = message.from_user.id if message.from_user else 0
        resp = reminder_utils.delete_reminder(
            message.chat.id, r_id_str, user_id, _is_admin_message(message)
        )
        await message.reply(resp)

    # /start і /help обробляє cmd_start (раніше вони дублювалися тут і ніколи
    # не спрацьовували). Лишилися лише адмінські команди: якщо їх викликає не
    # адмін — мовчки ігноруємо, а не віддаємо в загальний обробник тексту.
    @dp.message(Command("reset", "status", "model", "features", "profile",
                             "admin", "snapshot"))
    async def cmd_denied(message: Message):
        return

    @dp.message(F.text)
    async def handle_message(message: Message):
        sender = message.from_user.full_name if message.from_user else "Хтось"

        async def prepare() -> PrepareResult:
            question = strip_trigger(message.text, bot_state.BOT_USERNAME)
            if not question:
                question = "Привіт! Про що поговоримо?"

            reply_parts, reply_description = await _reply_context(bot, message)
            if reply_description:
                question = f"{question}\n{reply_description}" if question else reply_description

            return question, (reply_parts or None), question

        await dispatch_media_event(
            bot, message, sender,
            not_mentioned_note=message.text,
            prepare=prepare,
        )

    @dp.message(F.photo)
    async def handle_photo(message: Message):
        sender = message.from_user.full_name if message.from_user else "Хтось"
        caption = message.caption or ""

        async def prepare() -> PrepareResult:
            question = strip_trigger(caption, bot_state.BOT_USERNAME) or "Що на цьому фото?"
            image_bytes = await download_or_reply(
                bot, message, message.photo[-1].file_id, "Не вдалось завантажити фото 😔"
            )
            if image_bytes is None:
                return None
            extra_parts = [types.Part.from_bytes(data=image_bytes, mime_type=IMAGE_MIME_JPEG)]
            reply_parts, reply_description = await _reply_context(bot, message)
            if reply_description:
                question = f"{question}\n{reply_description}"
                extra_parts.extend(reply_parts)
            return question, extra_parts, f"[фото] {question}"

        await dispatch_media_event(
            bot, message, sender,
            not_mentioned_note="[надіслав(-ла) фото]" + (f" {caption}" if caption else ""),
            prepare=prepare,
        )

    @dp.message(F.sticker)
    async def handle_sticker(message: Message):
        sender = message.from_user.full_name if message.from_user else "Хтось"
        sticker = message.sticker
        emoji = sticker.emoji or "🙂"

        # анімовані (.tgs) і відео-стікери (.webm) Gemini vision напряму не
        # їсть — фіксуємо тільки емодзі, без реального аналізу картинки.
        if sticker.is_animated or sticker.is_video:
            async def prepare() -> PrepareResult:
                label = f"[надіслав(-ла) анімований стікер {emoji}]"
                return label, None, label

            await dispatch_media_event(
                bot, message, sender,
                not_mentioned_note=f"[анімований стікер {emoji}]",
                prepare=prepare,
            )
            return

        async def prepare() -> PrepareResult:
            sticker_bytes = await download_or_reply(
                bot, message, sticker.file_id, "Не вдалось завантажити стікер 😔"
            )
            if sticker_bytes is None:
                return None
            extra_parts = [types.Part.from_bytes(data=sticker_bytes, mime_type="image/webp")]
            reply_parts, reply_description = await _reply_context(bot, message)
            if reply_description:
                extra_parts.extend(reply_parts)
                return (
                    f"[надіслав(-ла) стікер {emoji}] на повідомлення:\n{reply_description}",
                    extra_parts,
                    f"[надіслав(-ла) стікер {emoji}]",
                )
            return (
                f"[надіслав(-ла) стікер, емодзі: {emoji}]",
                extra_parts,
                f"[надіслав(-ла) стікер {emoji}]",
            )

        await dispatch_media_event(
            bot, message, sender,
            not_mentioned_note=f"[надіслав(-ла) стікер {emoji}]",
            prepare=prepare,
        )

    @dp.message(F.animation)
    async def handle_animation(message: Message):
        """GIF в Telegram технічно приходить як mp4 без звуку (F.animation)."""
        sender = message.from_user.full_name if message.from_user else "Хтось"
        caption = message.caption or ""
        animation = message.animation

        async def prepare() -> PrepareResult:
            if animation.file_size and animation.file_size > 20 * 1024 * 1024:
                await message.reply("Гіфка більша за 20 МБ — стільки бот завантажити не може 😔")
                return None

            animation_bytes = await download_or_reply(
                bot, message, animation.file_id, "Не вдалось завантажити гіфку 😔"
            )
            if animation_bytes is None:
                return None

            question = strip_trigger(caption, bot_state.BOT_USERNAME) or "Що відбувається на цій гіфці?"
            extra_parts = [types.Part.from_bytes(data=animation_bytes, mime_type="video/mp4")]
            reply_parts, reply_description = await _reply_context(bot, message)
            if reply_description:
                question = f"{question}\n{reply_description}"
                extra_parts.extend(reply_parts)
            return question, extra_parts, f"[гіфка] {question}"

        await dispatch_media_event(
            bot, message, sender,
            not_mentioned_note="[надіслав(-ла) гіфку]" + (f" {caption}" if caption else ""),
            prepare=prepare,
        )

    @dp.message(F.video_note)
    async def handle_video_note(message: Message):
        """Кружки: транскрибуємо мовлення так само, як голосові. Транскрипт
        потрібен і для 'просто запамʼятати', і для відповіді — тому
        загальний dispatch_media_event тут не підходить (транскрипція має
        відбутись ДО перевірки was_mentioned)."""
        sender = message.from_user.full_name if message.from_user else "Хтось"
        mentioned = was_mentioned(message)

        # Помилку показуємо лише якщо бота тегнули — інакше мовчки ігноруємо
        # (як і решта "не тегнули" гілок), тому тут звичайний
        # download_telegram_file, а не download_or_reply.
        video_note_bytes = await download_telegram_file(bot, message.video_note.file_id)
        if video_note_bytes is None:
            if mentioned:
                await message.reply("Не вдалось завантажити кружок 😔")
            return

        transcript = await transcribe_media(video_note_bytes, "video/mp4", "video_note")

        if not transcript:
            if mentioned:
                await message.reply("Не вдалось розпізнати кружок 😔")
            else:
                remember_only(bot, message, sender, "[кружок]")
            return

        if not mentioned:
            remember_only(bot, message, sender, f"[кружок] {transcript}")
            return

        await process_and_reply(
            bot, message, sender, transcript,
            history_label=f"[кружок] {transcript}",
        )

    @dp.message(F.voice)
    async def handle_voice(message: Message):
        """Голосові повідомлення: Gemini сам транскрибує та розуміє аудіо."""
        sender = message.from_user.full_name if message.from_user else "Хтось"
        caption = message.caption or ""
        mentioned = was_mentioned(message)

        voice_bytes = await download_telegram_file(bot, message.voice.file_id)
        if voice_bytes is None:
            if mentioned:
                await message.reply("Не вдалось завантажити голосове 😔")
            return

        transcript = await transcribe_media(voice_bytes, "audio/ogg", "voice")

        if not transcript:
            if mentioned:
                await message.reply("Не вдалось розпізнати голосове повідомлення 😔")
            else:
                remember_only(bot, message, sender, "[голосове повідомлення]")
            return

        if not mentioned:
            note = f"[голосове] {transcript}" + (f" ({caption})" if caption else "")
            remember_only(bot, message, sender, note)
            return

        question = strip_trigger(caption, bot_state.BOT_USERNAME)
        question_text = transcript
        if question:
            question_text += f"\n[Коментар до голосового]: {question}"

        await process_and_reply(
            bot, message, sender, question_text,
            history_label=f"[голосове] {transcript}",
            is_voice_input=VOICE_REPLY_ENABLED,
        )

    @dp.message(F.document)
    async def handle_document(message: Message):
        sender = message.from_user.full_name if message.from_user else "Хтось"
        caption = message.caption or ""
        doc = message.document
        file_name = doc.file_name or "файл"

        async def prepare() -> PrepareResult:
            if doc.file_size and doc.file_size > 20 * 1024 * 1024:
                await message.reply("Файл більший за 20 МБ — стільки бот завантажити не може 😔")
                return None

            data = await download_or_reply(bot, message, doc.file_id, "Не вдалось завантажити файл 😔")
            if data is None:
                return None

            text_content, raw_part = extract_document_text(file_name, data, doc.mime_type)

            if text_content is None and raw_part is None:
                await message.reply(
                    f"Не вмію читати такий формат ({file_name}). "
                    "Підтримую PDF, DOCX, XLSX, PPTX і звичайні текстові файли "
                    "(txt, csv, json, md тощо)."
                )
                return None

            question = strip_trigger(caption, bot_state.BOT_USERNAME) or "Опрацюй цей файл і розкажи головне."
            question_text = f"{question}\n\n[Файл: {file_name}]"

            extra_parts = None
            if raw_part is not None:
                extra_parts = [raw_part]
            else:
                question_text += f"\n\nВміст файлу:\n{trim_document_text(text_content)}"

            return question_text, extra_parts, f"[файл {file_name}] {question}"

        await dispatch_media_event(
            bot, message, sender,
            not_mentioned_note=f"[надіслав(-ла) файл {file_name}]" + (f" {caption}" if caption else ""),
            prepare=prepare,
        )

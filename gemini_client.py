"""Все, що стосується звернень до Gemini API: генерація тексту,
транскрибування медіа, лічильник запитів, парсинг маркера REACTION."""
import asyncio
import io
import logging
import os
import re
import time
import wave

from google import genai
from google.genai import errors, types

from config import (
    GEMINI_API_KEY,
    GEMINI_MODEL,
    GEMINI_RPD_LIMIT,
    GEMINI_TTS_MODEL,
    TTS_RPD_LIMIT,
    TTS_VOICE_NAME,
)
import config
import persona

GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "")

# Ліміт ВІДПОВІДІ (output), а не запиту. ВАЖЛИВО: у thinking-моделей роздуми
# теж їдять цей ліміт — при 1024 бот інколи обрізав відповідь посеред речення
# або повертав пустку (finish_reason=MAX_TOKENS). Дефолт 2048: роздуми + нормальна
# відповідь вміщуються; міняється тут же, без заміни коду:
# GEMINI_MAX_OUTPUT=4096 (чи вище) у .env.
GEMINI_MAX_OUTPUT_TOKENS = int(os.getenv("GEMINI_MAX_OUTPUT", "2048") or "2048")

log = logging.getLogger("Bashma4ek_Bot.gemini")

ai_client = genai.Client(api_key=GEMINI_API_KEY)

# Скільки разів повторити запит до Gemini при тимчасових помилках
# (мережа/сервер), перш ніж здатися. (Раніше ці константи були оголошені
# двічі з різними значеннями — діяло друге, тепер воно єдине.)
GEMINI_MAX_RETRIES = 2
GEMINI_RETRY_DELAY = 2.0

# Маркер REACTION: основна відповідь більше НЕ просить модель про реакції
# (це викликало «залипання» на емодзі) — незапитані реакції робить окремий
# check_reaction_worthy. Парсер лишився як страховка на випадок, якщо модель
# все ж видасть маркер.
REACTION_PREFIX = "REACTION:"
VOICE_PREFIX = "VOICE:"

# Емодзі-реакції, дозволені Telegram Bot API для звичайних (не преміум)
# ботів. Список неповний, але покриває базові емоції.
ALLOWED_REACTIONS = {
    "👍", "👎", "❤", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱",
    "🤬", "😢", "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡",
    "🥱", "🥴", "😍", "🐳", "❤‍🔥", "🌚", "🌭", "💯", "🤣", "⚡",
    "🍌", "🏆", "💔", "🤨", "😐", "🍓", "🍾", "💋", "🖕", "😈",
    "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇", "😨",
    "🤝", "✍", "🤗", "🫡", "🎅", "🎄", "☃", "💅", "🤪", "🗿",
    "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂",
    "🤷", "🤷‍♀", "😡", "🤙",
}

_gemini_sem = asyncio.Semaphore(5)


def _log_usage(response, label: str) -> None:
    """Логувати витрату токенів одного запиту Gemini.

    Без цього не видно, що жере квоту: чат, сумаризація історії, транскрипція
    чи дешеві перевірки (реакції/класифікатор). usage_metadata віддає
    prompt/candidates/thoughts/total — thought-токени в free-квоті теж
    рахуються, тому важливо їх бачити. Помилки логування не ламають запит.
    """
    try:
        u = getattr(response, "usage_metadata", None)
        if not u:
            return
        parts = []
        for name in ("prompt_token_count", "cached_content_token_count",
                     "candidates_token_count", "thoughts_token_count",
                     "total_token_count"):
            val = getattr(u, name, None)
            if val:
                parts.append(f"{name.removesuffix('_token_count')}={val}")
        log.info(f"Gemini usage [{label}]: {', '.join(parts)}")
    except Exception:
        log.debug("usage_metadata недоступний", exc_info=True)


async def ask_gemini(contents, current_date_str, *, use_persona: bool = True,
                     prompt_override: str | None = None,
                     include_core: bool = True):
    """use_persona=False — службові виклики (сумаризація, витягування
    пам'яті): нейтральний дефолтний промпт замість активної персони.
    prompt_override — власний промпт плагіна замість персони.
    include_core=False — не додавати навіть спільне ядро чату (таро:
    розклад не має звучати як переписка друзів-студентів)."""
    async with _gemini_sem:
        return await _ask_gemini_inner(contents, current_date_str,
                                       use_persona=use_persona,
                                       prompt_override=prompt_override,
                                       include_core=include_core)


# --- Лічильник запитів до Gemini (для /model, без походу в логи) -----------
class RequestStats:
    def __init__(self):
        self.day = time.strftime("%Y-%m-%d")
        self.count_today = 0
        self.count_total = 0

    def record(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day = today
            self.count_today = 0
        self.count_today += 1
        self.count_total += 1


gemini_stats = RequestStats()
tts_stats = RequestStats()


def tts_quota_low() -> bool:
    """TTS має набагато жорсткіший ліміт, ніж текст (одиниці запитів на
    добу) — перевіряємо окремо, щоб не спамити 429 в логи."""
    return tts_stats.count_today >= TTS_RPD_LIMIT


def quota_low() -> bool:
    """Чи близько до денного ліміту Gemini — якщо так, фонові
    (не обов'язкові) запити варто пропускати, щоб не з'їсти квоту
    на реальні відповіді користувачам."""
    if not GEMINI_RPD_LIMIT:
        return False
    return gemini_stats.count_today >= GEMINI_RPD_LIMIT * 0.95  # залишок < 5%


_VS16 = "\ufe0f"

# нормалізований (без FE0F) -> канонічний варіант зі списку Telegram
_ALLOWED_NORM = {e.replace(_VS16, ""): e for e in ALLOWED_REACTIONS}

# найближчі дозволені заміни для емодзі, яких Telegram не дає ботам
REACTION_ALIASES = {
    "✌": "👌", "👋": "🤝", "😂": "🤣", "😆": "😁", "😄": "😁", "😅": "😁",
    "🙂": "👍", "😊": "🥰", "✅": "👍", "💪": "🔥", "👊": "🤝", "🤞": "🙏",
    "🥳": "🎉", "😏": "😈", "😔": "😢", "🥲": "😢", "😤": "😡", "🤌": "👌",
}
REACTION_FALLBACK = "👍"


def resolve_reaction(raw: str) -> str:
    """Завжди повертає валідне емодзі-реакцію: точний збіг -> перший символ
    -> аліас -> запасний варіант. Сирий маркер більше ніколи не витече в чат."""
    raw = (raw or "").strip().replace(_VS16, "")
    candidates = [raw, raw[:1]] if raw else []
    for c in candidates:
        if c in _ALLOWED_NORM:
            return _ALLOWED_NORM[c]
        if c in REACTION_ALIASES:
            return REACTION_ALIASES[c]
    log.warning(f"Модель попросила недозволену реакцію: {raw!r}, підміняю на {REACTION_FALLBACK}")
    return REACTION_FALLBACK


def parse_reaction_answer(answer: str) -> str | None:
    stripped = (answer or "").strip()
    if not stripped.startswith(REACTION_PREFIX):
        return None
    return resolve_reaction(stripped[len(REACTION_PREFIX):])


def strip_reaction_marker(answer: str) -> str:
    """Для випадків, коли реакція заборонена (напр. просили картинку), а модель
    все одно видала маркер — прибираємо його, щоб не світився в чаті."""
    stripped = (answer or "").strip()
    if stripped.startswith(REACTION_PREFIX):
        return ""
    return answer


def parse_voice_marker(answer: str) -> tuple[bool, str]:
    """Перевіряє, чи модель попросила озвучити відповідь через маркер
    VOICE: на початку. Повертає (чи_треба_голос, текст_без_маркера)."""
    stripped = answer.strip()
    if stripped.startswith(VOICE_PREFIX):
        return True, stripped[len(VOICE_PREFIX):].strip()
    return False, answer


def _build_system_instruction(current_date_str: str, use_persona: bool = True,
                              prompt_override: str | None = None,
                              include_core: bool = True) -> str:
    # Промпт активної персони (persona.py): Башмак або Гога/Роза/Козак
    # (/swap). Кожна персона з config.PERSONAS вже містить спільне ядро
    # (config.CORE_PROMPT) + свій характер; читається на кожен запит,
    # тому перемикання діє миттєво.
    # prompt_override — власний характер плагіна (напр. цитати козака):
    # ядро додаємо самі, персона не чіпається.
    # Службові виклики (сумаризація, витягування пам'яті) передають
    # use_persona=False — тільки ядро, без характеру: результати потрапляють
    # у контекст назавжди і мають бути нейтральними.
    # Тут лише технічні доповнення: дата, формат історії, голос.
    if prompt_override:
        # include_core=False — таро: ядро «групового чату друзів» там зайве
        # (жарти, [ПИТАННЯ ...], ліміт 1-2 речення) і псує голос таролога.
        base = (config.CORE_PROMPT + "\n\n" + prompt_override
                if include_core else prompt_override)
    elif use_persona:
        base = persona.current_prompt()
    else:
        base = config.CORE_PROMPT
    return (
        base
        + f"\n\n[Сьогоднішня дата: {current_date_str}] — врахуй це, якщо "
          "питання стосується часу, віку, дедлайнів, свят чи актуальних подій."
        + " У переписці повідомлення користувачів позначені як "
          "'Ім'я: текст' — звертай увагу, хто саме що написав, "
          "але у своїй відповіді імена дублювати не треба. "
          "Якщо через @ тегнуто кількох людей (і для них є "
          "[Про згаданих людей] в промпті) — врахуй усіх, а не тільки автора. "
          "На фото, стікери, гіфки, голосові та файли реагуй по суті, "
          "без сухого звіту про вміст: опис — лише якщо він потрібен для відповіді."
        + "\n\nОКРЕМО про голос: якщо тобі написали голосовим "
          "повідомленням — відповідь ЗАЗВИЧАЙ і так прийде голосом "
          "автоматично (це вирішує код, не ти). Маркер VOICE: "
          "використовуй ЛИШЕ для інших типів повідомлень (текст, фото "
          "тощо), і лише коли голос реально додає цінності. Це ДУЖЕ "
          "обмежений ресурс (кілька разів на добу на весь чат) — став "
          "маркер рідко, як виключення. "
          f"Якщо вирішив озвучити — виведи '{VOICE_PREFIX}' РІВНО на "
          "початку відповіді, а після нього — звичайний текст."
    )


def _extract_retry_after(e: errors.ClientError) -> int | None:
    """Витягує, скільки секунд чекати після 429, з будь-якого місця,
    куди це може покласти SDK. У ClientError немає атрибута .headers
    (саме на цьому падав обробник), тому:

    1. HTTP-заголовок retry-after — якщо SDK його таки додав;
    2. RetryInfo.retryDelay ('41s') зі details у тілі відповіді
       (SDK кладе response_json десь у args — шукаємо dict з 'error');
    3. 'Please retry in 41.88s' з тексту помилки (str(e) містить весь
       JSON-рядок навіть тоді, коли dict дістати не вдалось).

    Жодне з джерел не гарантоване — повертаємо None, якщо нічого немає.
    Округлюємо вгору з запасом у 1с, щоб не вдаритись об межу знову.
    """
    headers = getattr(e, "headers", None)
    if headers is not None:
        try:
            raw = headers.get("retry-after")
            if raw:
                return int(float(raw)) + 1
        except (TypeError, ValueError, AttributeError):
            pass

    body: object = getattr(e, "response_json", None)
    if not isinstance(body, dict):
        body = next(
            (a for a in e.args if isinstance(a, dict) and "error" in a), None
        )
    error = body.get("error") or {} if isinstance(body, dict) else {}
    for detail in error.get("details") or []:
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo"):
            raw = str(detail.get("retryDelay") or "").removesuffix("s")
            try:
                return int(float(raw)) + 1
            except ValueError:
                pass

    m = re.search(
        r"""retry(?:\s+in\s+          # 'Please retry in 41.88s'
                   |[ _]?[Dd]elay["':\s]*  # retryDelay: '41s'
                 )([\d.]+)s""",
        str(e),
        re.VERBOSE,
    )
    if m:
        try:
            return int(float(m.group(1))) + 1
        except ValueError:
            pass
    return None


async def _ask_gemini_inner(contents: list, current_date_str: str,
                            *, use_persona: bool = True,
                            prompt_override: str | None = None,
                            include_core: bool = True) -> str:
    last_error: Exception | None = None
    system_instruction = _build_system_instruction(
        current_date_str, use_persona=use_persona,
        prompt_override=prompt_override, include_core=include_core)

    for attempt in range(GEMINI_MAX_RETRIES + 1):
        # на останній спробі пробуємо запасну модель, якщо вона задана
        model = GEMINI_MODEL
        if attempt == GEMINI_MAX_RETRIES and GEMINI_FALLBACK_MODEL:
            model = GEMINI_FALLBACK_MODEL

        gemini_stats.record()
        try:
            response = await ai_client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS,
                    temperature=0.7,
                ),
            )
            text = (response.text or "").strip()
            _log_usage(response, "ask")
            if text:
                return text

            finish = None
            if response.candidates:
                finish = response.candidates[0].finish_reason
            log.warning(f"Порожня відповідь Gemini (finish_reason={finish}), спроба {attempt + 1}")
            last_error = RuntimeError(f"empty response, finish_reason={finish}")

        except errors.ClientError as e:
            if e.code == 429:
                # SDK у ClientError не кладе HTTP-заголовки, тому retry-after
                # витягуємо з тіла відповіді (RetryInfo / текст повідомлення).
                # Кап 90с: юзер стоїть і чекає відповідь.
                retry_after = _extract_retry_after(e) or 120
                retry_after = max(1, min(retry_after, 90))
                log.warning(f"Gemini 429 – waiting {retry_after}s")
                await asyncio.sleep(retry_after)
                # retry the request (will consume another attempt from the loop)
                continue
            log.error(f"Помилка Gemini API (ClientError, без повтору): {e}")
            return "Виникла помилка при зверненні до AI 😔"

        except errors.ServerError as e:
            last_error = e
            log.warning(f"Тимчасова помилка Gemini API (спроба {attempt + 1}/{GEMINI_MAX_RETRIES + 1}): {e}")
        except Exception as e:
            last_error = e
            log.warning(f"Несподівана помилка в ask_gemini (спроба {attempt + 1}/{GEMINI_MAX_RETRIES + 1}): {e}")

        if attempt < GEMINI_MAX_RETRIES:
            await asyncio.sleep(GEMINI_RETRY_DELAY * (attempt + 1))

    log.error(f"ask_gemini: усі спроби вичерпано, остання помилка: {last_error}")
    return "Не вдалося сформулювати відповідь 😔"


async def synthesize_speech(text: str) -> bytes | None:
    if tts_quota_low():
        log.info("TTS-квота на сьогодні вичерпана — пропускаю озвучку")
        return None
    tts_stats.record()

    try:
        response = await ai_client.aio.models.generate_content(
            model=GEMINI_TTS_MODEL,
            contents=text,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(
                            voice_name=TTS_VOICE_NAME
                        )
                    )
                ),
            ),
        )
        pcm = response.candidates[0].content.parts[0].inline_data.data
        _log_usage(response, "tts")
    except Exception:
        log.exception("Не вдалось згенерувати озвучку відповіді")
        return None

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(pcm)
    return buffer.getvalue()


async def transcribe_media(data: bytes, mime_type: str, kind_label: str) -> str:
    """Спільна логіка транскрибування аудіо/відео (voice / video_note)."""
    if quota_low():
        return ""
    contents = [
        {
            "role": "user",
            "parts": [
                {
                    "text": "Транскрибуй мовлення з цього медіа дослівно, "
                    "тією мовою, якою його промовлено. У відповідь дай ТІЛЬКИ "
                    "текст транскрипції, без жодних коментарів чи лапок."
                },
                types.Part.from_bytes(data=data, mime_type=mime_type),
            ],
        }
    ]
    gemini_stats.record()
    try:
        response = await ai_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(max_output_tokens=400, temperature=0.2),
        )
        _log_usage(response, f"transcribe:{kind_label}")
        return (response.text or "").strip()
    except Exception:
        log.exception(f"Транскрибування ({kind_label}) не вдалося")
        return ""


async def check_reaction_worthy(sender: str, content_text: str) -> str | None:
    """Дешевий окремий запит: чи варто поставити емодзі-реакцію на
    повідомлення, яке не було адресоване боту напряму. Повертає емодзі
    або None."""
    prompt = (
        f"Повідомлення в чаті від {sender}: \"{content_text}\"\n\n"
        "Чи варто відреагувати на нього емодзі-реакцією (без тексту)? "
        "Це доречно ЛИШЕ для дійсно яскравих випадків: дуже смішне, "
        "шокуюче, влучне, драма, класна новина, бʼючий факап тощо. "
        "Для нейтральних, буденних чи незрозумілих повідомлень — реакція "
        "НЕ потрібна, це має бути рідкісна дія, а не звичка. "
        "Якщо доречно — виведи РІВНО ОДНЕ емодзі з цього списку: "
        + " ".join(sorted(ALLOWED_REACTIONS))
        + ". Якщо ні — виведи рівно слово NONE. Без пояснень і зайвих символів."
    )

    gemini_stats.record()
    try:
        response = await ai_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=[{"role": "user", "parts": [{"text": prompt}]}],
            config=types.GenerateContentConfig(max_output_tokens=10, temperature=0.4),
        )
        answer = (response.text or "").strip()
        _log_usage(response, "react-check")
    except Exception:
        log.exception("Не вдалось перевірити доречність незапитаної реакції")
        return None

    if answer.upper() == "NONE" or not answer:
        return None
    return resolve_reaction(answer)


async def classify_search_query(text: str, history_snippet: list[dict]) -> str | None:
    """Дешевий LLM-запит: чи потрібен пошук в інтернеті для цього повідомлення?

    Якщо так — повертає нормалізований пошуковий запит (3-8 слів) з
    правильною мовою (англ. для міжнародних тем типу ігор/tech/аніме,
    польська для польських тем — Битом, ціни, технікум; укр/рос для решти).
    Якщо пошук не потрібен — повертає None.

    Приймає history_snippet — останні 3-4 повідомлення чату, щоб
    правильно розв'язати неповні запити типу «а скільки він коштує?».
    """
    if quota_low():
        return None
    # Будуємо компактний контекст з останніх повідомлень
    history_lines: list[str] = []
    for msg in history_snippet:
        role = "Бот" if msg.get("role") == "model" else "Юзер"
        parts = msg.get("parts", [])
        for part in parts:
            if isinstance(part, dict) and part.get("text"):
                history_lines.append(f"{role}: {part['text'][:200]}")
            elif hasattr(part, "text") and part.text:
                history_lines.append(f"{role}: {part.text[:200]}")

    history_block = "\n".join(history_lines[-6:]) if history_lines else "(немає)"

    prompt = (
        f"Контекст останніх повідомлень чату:\n{history_block}\n\n"
        f"Нове повідомлення: \"{text}\"\n\n"
        "Завдання: чи потрібен пошук в інтернеті для відповіді на це повідомлення?\n"
        "Пошук потрібен для: актуальних фактів, новин, цін, погоди, розкладів, "
        "конкретних даних що можуть змінюватись (але НЕ для жартів, особистих питань, "
        "буденних фраз типу 'коли підемо гуляти', 'зараз прийду', 'курс лекцій').\n"
        "Якщо пошук ПОТРІБЕН: виведи ТІЛЬКИ короткий пошуковий запит (3-8 слів).\n"
        "  - Для міжнародних тем (ігри, tech, аніме, спорт) — запит англійською.\n"
        "  - Для польських тем (Битом, ціни в Польщі, польські новини) — польською.\n"
        "  - Для решти — мовою оригіналу.\n"
        "  - Якщо запит неповний ('а скільки він коштує?') — використай контекст вище.\n"
        "Якщо пошук НЕ ПОТРІБЕН: виведи рівно слово NONE.\n"
        "Без пояснень, без лапок, без крапки в кінці."
    )

    gemini_stats.record()
    try:
        response = await ai_client.aio.models.generate_content(
            model=GEMINI_MODEL,
            contents=[{"role": "user", "parts": [{"text": prompt}]}],
            config=types.GenerateContentConfig(max_output_tokens=20, temperature=0.1),
        )
        answer = (response.text or "").strip().strip('"').strip("'").rstrip(".")
        _log_usage(response, "classify")
    except Exception:
        log.exception("Не вдалось класифікувати пошуковий запит")
        return None

    if answer.upper() == "NONE" or not answer:
        return None
    return answer

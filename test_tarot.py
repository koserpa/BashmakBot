"""Офлайн-тести таро: колода, витяг, карта дня, форматування.

Жодної мережі й жодного Gemini. Запуск: python test_tarot.py
"""
from __future__ import annotations

import asyncio
import os
import random
from types import SimpleNamespace

# Детермінованість: config/text_utils читають ці змінні при імпорті.
# На CI немає .env, а gemini_client створює клієнт на імпорті — даємо
# фейковий ключ, щоб плагін можна було імпортувати офлайн.
os.environ["TRIGGER_NAMES"] = "Башмак,Башмачок"
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GEMINI_MODEL", "test-model")

import tarot_deck as td
import bot_state
import input_prompt
from plugins import tarot


def test_deck() -> None:
    assert len(td.DECK) == 78
    assert len({card.id for card in td.DECK}) == 78
    assert len({card.name for card in td.DECK}) == 78

    majors = [c for c in td.DECK if c.arcana == "major"]
    assert len(majors) == 22

    for suit in ("Жезли", "Кубки", "Мечі", "Пентаклі"):
        cards = [c for c in td.DECK if c.suit == suit]
        assert len(cards) == 14, (suit, len(cards))
        assert all(c.arcana == "minor" for c in cards)

    for card in td.DECK:
        assert card.upright and card.reversed and card.name and card.emoji

    # «Смерть» має бути прямою, без цензури
    death = td.BY_ID["major_13"]
    assert death.name == "Смерть"
    assert "смерть" in death.upright.lower()
    print("  колода 78 карт ✓")


def test_draw() -> None:
    rng = random.Random(42)
    cards = td.draw(3, rng=rng)
    assert len(cards) == 3
    assert len({c.card.id for c in cards}) == 3
    assert all(isinstance(c.reversed, bool) for c in cards)

    # вся колода без повторів
    full = td.draw(78, rng=random.Random(1))
    assert len({c.card.id for c in full}) == 78

    for bad in (0, 79):
        try:
            td.draw(bad, rng=rng)
        except ValueError:
            pass
        else:
            raise AssertionError(f"draw({bad}) мав упасти")

    # керовані перевернуті карти
    all_rev = td.draw(10, reversed_ratio=1.0, rng=random.Random(2))
    assert all(c.reversed for c in all_rev)
    no_rev = td.draw(10, reversed_ratio=0.0, rng=random.Random(3))
    assert not any(c.reversed for c in no_rev)
    print("  витяг без повторів + перевернуті ✓")


def test_daily_card() -> None:
    a = td.daily_card(12345, "2026-12-12")
    b = td.daily_card(12345, "2026-12-12")
    assert a.card.id == b.card.id
    assert a.reversed == b.reversed

    # протягом року карта має змінюватися, а не стояти одна
    ids = {
        td.daily_card(12345, f"2026-{month:02d}-{day:02d}").card.id
        for month in range(1, 13)
        for day in (1, 15)
    }
    assert len(ids) > 3

    # різні люди в один день — різні карти (переважно)
    other = td.daily_card(99999, "2026-12-12")
    assert other.card.id != a.card.id or other.reversed != a.reversed
    print("  карта дня стабільна в межах дати ✓")


def test_trigger_question() -> None:
    bot_state.BOT_USERNAME = "bashmak_bot"
    assert tarot._trigger_question("Башмак, погадай на іспит") == "на іспит"
    assert tarot._trigger_question("таро на завтра") == "на завтра"
    assert tarot._trigger_question("розклад таро: чи буде мир") == "чи буде мир"
    assert tarot._trigger_question("карта дня") is None

    class FakeMessage:
        def __init__(self, text: str):
            self.text = text
            self.caption = None
            self.reply_to_message = None
            self.from_user = SimpleNamespace(id=1, full_name="Тест")

    async def check(text: str) -> bool:
        return await tarot._TarotTrigger()(FakeMessage(text))

    assert asyncio.run(check("Башмак, погадай на іспит"))
    assert asyncio.run(check("@bashmak_bot таро"))
    assert not asyncio.run(check("таро — це цікаво"))
    assert not asyncio.run(check("/tarot"))
    print("  тригери зі зверненням + питання ✓")


def test_question_reply() -> None:
    """Кнопка «Своє питання»: ловимо відповідь саме на ForceReply-підказку."""
    input_prompt._pending.clear()

    class FakeMessage:
        def __init__(self, text: str, reply_to: int | None = 100,
                     user_id: int = 1, chat_id: int = 5):
            self.text = text
            self.caption = None
            self.reply_to_message = (
                SimpleNamespace(message_id=reply_to) if reply_to else None
            )
            self.from_user = SimpleNamespace(id=user_id, full_name="Тест")
            self.chat = SimpleNamespace(id=chat_id)

    input_prompt.remember(5, 1, "tarot_question", 100)

    async def check(msg: FakeMessage) -> bool:
        return await tarot._TarotQuestion()(msg)

    assert not asyncio.run(check(FakeMessage("питання", user_id=2)))
    assert not asyncio.run(check(FakeMessage("/tarot")))
    assert asyncio.run(check(FakeMessage("чи буде мир?")))
    assert not asyncio.run(check(FakeMessage("ще раз")))
    print("  ForceReply-питання ловиться ✓")


def test_menu_has_ask_button() -> None:
    kb = tarot._menu_kb()
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert "tarot:ask" in data
    assert "tarot:sar" in data
    print("  меню має кнопку «Своє питання» ✓")


def test_interpret_ignores_persona() -> None:
    """Таро не говорить голосом активної персони (/swap): тлумачення
    йде з окремим характером таролога, без персони чату."""
    captured: dict = {}

    async def fake_ask(contents, date_str, **kwargs):
        captured.update(kwargs)
        return "Смерть тут — не жарт, а кінець старого етапу."

    old_ask, old_quota = tarot.ask_gemini, tarot.quota_low
    tarot.ask_gemini = fake_ask
    tarot.quota_low = lambda: False
    try:
        drawn = td.draw(3, rng=random.Random(7))
        out = asyncio.run(tarot._interpret("ppf", drawn, "чи буде мир?"))
    finally:
        tarot.ask_gemini, tarot.quota_low = old_ask, old_quota

    assert out.startswith("Смерть тут")
    assert captured["use_persona"] is False
    assert captured["include_core"] is False
    assert captured["prompt_override"] == tarot.TAROT_SYSTEM_PROMPT
    low = tarot.TAROT_SYSTEM_PROMPT.lower()
    assert "таролог" in low
    assert "козак" not in low and "башмак" not in low
    print("  таро не використовує активну персону ✓")


def test_formatting() -> None:
    drawn = [
        td.Drawn(td.BY_ID["major_13"], False),   # Смерть
        td.Drawn(td.BY_ID["cups_02"], True),     # Двійка Кубків, перевернута
        td.Drawn(td.BY_ID["wands_10"], False),
    ]
    text = tarot._build_text(
        "ppf", drawn,
        question="чи <буде> & добре?",
        sender="Тест <b>",
        interpretation="Тлумачення <b>не тег</b> & <script>",
    )

    assert "Смерть" in text
    assert "перевернута" in text
    # весь користувацький/LLM-текст екранований
    assert "&lt;буде&gt;" in text
    assert "&amp;" in text
    assert "<b>не тег" not in text
    assert "<script>" not in text
    # 3 карти + тлумачення = 4 спойлери
    assert text.count("<tg-spoiler>") == 4
    assert len(text) < 4096

    long_text = tarot._build_text(
        "ppf", drawn, None, "Тест", "х" * tarot.MAX_INTERPRETATION_CHARS)
    assert len(long_text) < 4096

    # без тлумачення (квота/збій) лишаються самі карти зі значеннями
    bare = tarot._build_text("ppf", drawn, None, "Тест", "")
    assert "Тлумачення" not in bare
    assert "Смерть" in bare
    print("  HTML-екранування + ліміт + робота без Gemini ✓")


def main() -> None:
    test_deck()
    test_draw()
    test_daily_card()
    test_trigger_question()
    test_question_reply()
    test_menu_has_ask_button()
    test_interpret_ignores_persona()
    test_formatting()
    print("ALL TESTS OK")


if __name__ == "__main__":
    main()

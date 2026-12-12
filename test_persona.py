"""Офлайн-тести persona (/swap): N персон, перемикання промптів, снапшот,
зв'язок з gemini_client. Запуск: python test_persona.py
"""
from __future__ import annotations

import sys

import config
import persona


def test_personas_registry() -> None:
    """Реєстр config.PERSONAS: у кожної є prompt/name/hello; mode-ключі
    збігаються з persona.MODES."""
    assert set(persona.MODES) == set(config.PERSONAS)
    assert len(persona.MODES) >= 3, "має бути мінімум default/goga/roza"
    for m in persona.MODES:
        entry = config.PERSONAS[m]
        assert entry.get("prompt"), f"{m}: немає промпта"
        assert entry.get("name"), f"{m}: немає назви"
        assert entry.get("hello"), f"{m}: немає привітання"
    # унікальні промпти (не скопійовані)
    prompts = {config.PERSONAS[m]["prompt"] for m in persona.MODES}
    assert len(prompts) == len(persona.MODES)
    print("  реєстр персон ✓")


def test_toggle_cycle() -> None:
    """/swap без аргументу: по колу, довжина = кількість персон."""
    persona.set_mode("default")
    for _ in range(len(persona.MODES)):
        persona.toggle()
    assert persona.mode() == "default"  # після повного колу — назад
    # прямий вибір
    assert persona.set_mode("roza")
    assert persona.mode() == "roza"
    persona.set_mode("default")
    print("  цикл toggle + прямий вибір ✓")


def test_prompts_distinct() -> None:
    """Кожна персона дає свій промпт з характерними маркерами."""
    persona.set_mode("default")
    default_prompt = persona.current_prompt()
    assert "Башмак" in default_prompt and "Гога" not in default_prompt

    persona.set_mode("goga")
    goga_prompt = persona.current_prompt()
    assert "Гога" in goga_prompt and "мегобар" in goga_prompt

    persona.set_mode("roza")
    roza_prompt = persona.current_prompt()
    assert "Роза" in roza_prompt and "квіткарка" in roza_prompt
    # у промпті Рози лишилась тема просяних сцен (текст власника)
    assert "описуєш оголеність" in roza_prompt
    print("  промпти персон ✓")


def test_names_and_hello() -> None:
    """Назви і привітання беруться з реєстру, а не захардкоджені."""
    persona.set_mode("goga")
    assert persona.mode_name() == config.PERSONAS["goga"]["name"]
    assert "Гога" in persona.current_hello()
    persona.set_mode("roza")
    assert "Роза" in persona.mode_name() and "Роза" in persona.current_hello()
    persona.set_mode("default")
    assert persona.mode_name() == "Башмак"
    print("  назви/привітання ✓")


def test_set_mode_guards() -> None:
    """Невідомий/той самий режим не змінює стан."""
    persona.set_mode("default")
    assert not persona.set_mode("drunk_polish_dude"), "невідомий режим"
    assert persona.mode() == "default"
    assert not persona.set_mode("default"), "той самий режим — без зміни"
    assert persona.set_mode("goga")
    persona.set_mode("default")
    print("  set_mode: гардси ✓")


def test_snapshot_roundtrip_and_garbage() -> None:
    """Режим переживає снапшот; битий снапшот не ламає стан. Старий
    снапшот прод-формату ({"mode": ...}) сумісний."""
    persona.set_mode("roza")
    snap = persona._get_snapshot()
    assert snap == {"mode": "roza"}
    persona._apply_snapshot(snap)
    assert persona.mode() == "roza"

    persona._apply_snapshot(None)
    persona._apply_snapshot("garbage")
    persona._apply_snapshot({"mode": "khytryi_rezhym"})
    assert persona.mode() == "roza", "битий/невідомий снапшот не змінює режим"

    persona._apply_snapshot({"mode": "default"})   # формат як у проді
    assert persona.mode() == "default"
    print("  снапшот + сміття + сумісність ✓")


def test_gemini_client_uses_persona() -> None:
    """_build_system_instruction читає АКТИВНУ персону на кожен виклик
    (інакше /swap не діяв би без рестарту)."""
    import gemini_client

    persona.set_mode("default")
    sys_default = gemini_client._build_system_instruction("2026-11-03")
    assert "Башмак" in sys_default
    assert "2026-11-03" in sys_default          # технічні додатки на місці
    assert "VOICE:" in sys_default

    persona.set_mode("goga")
    sys_goga = gemini_client._build_system_instruction("2026-11-03")
    assert "Гога" in sys_goga and "Башмак" not in sys_goga

    persona.set_mode("roza")
    sys_roza = gemini_client._build_system_instruction("2026-11-03")
    assert "Роза" in sys_roza and "Башмак" not in sys_roza
    assert "VOICE:" in sys_roza

    persona.set_mode("default")
    print("  gemini_client читає активну персону ✓")


def test_utility_calls_ignore_persona() -> None:
    """use_persona=False (сумаризація, витягування пам'яті) — тільки
    спільне ядро, без жодного характеру; а в режимах персон ядро
    склеєне з характером автоматично (config.PERSONAS)."""
    import inspect

    import gemini_client

    persona.set_mode("roza")
    neutral = gemini_client._build_system_instruction(
        "2026-11-03", use_persona=False)
    assert "Роза" not in neutral and "Башмак" not in neutral
    assert "ФАКТИ" in neutral, "ядро (правила якості) відсутнє"

    # персон-режим: ядро склеєне з характером в config.PERSONAS
    goga_sys = gemini_client._build_system_instruction(
        "2026-11-03", use_persona=True)
    assert "МАНЕРА МОВИ" in goga_sys, "спільний блок точності відсутній"
    assert "фото" in goga_sys

    # у дефолтної персони ядро теж склеєне один раз (в config.PERSONAS)
    persona.set_mode("default")
    default_sys = gemini_client._build_system_instruction(
        "2026-11-03", use_persona=True)
    assert "МАНЕРА МОВИ" in default_sys

    # include_core=False — повністю власний системний промпт плагіна (таро):
    # без ядра «групового чату» і без персони
    only_plugin = gemini_client._build_system_instruction(
        "2026-11-03", use_persona=False,
        prompt_override="Ти — таролог.", include_core=False)
    assert only_plugin.startswith("Ти — таролог.")
    assert "ФАКТИ" not in only_plugin
    assert "Башмак" not in only_plugin and "Роза" not in only_plugin

    # ask_gemini приймає use_persona (сумісна сигнатура для службових дзвінків)
    sig = inspect.signature(gemini_client.ask_gemini)
    assert "use_persona" in sig.parameters
    persona.set_mode("default")
    print("  службові виклики поза персоною + ядро/характер ✓")


def test_identity_only_in_characters() -> None:
    """«Хто я» (бот / не бот) живе ТІЛЬКИ в character-блоках персон:
    CORE_PROMPT не містить заяв про особу, тож зібраний промпт
    (ядро + характер) ніколи не суперечить сам собі. Регресія: якщо
    хтось допише «Ти бот»/«НЕ бот» у ядро — впаде тест, а не чат."""
    core = config.CORE_PROMPT.lower()
    assert "ти бот" not in core and "не бот" not in core, \
        "заява про особу має жити в character-блоці, не в ядрі"

    blocks = (
        config.BASHMAK_CHARACTER_PROMPT,
        config.GOGA_CHARACTER_PROMPT,
        config.ROZA_CHARACTER_PROMPT,
        config.KOZAK_CHARACTER_PROMPT,
    )
    for blk in blocks:
        low = blk.lower()
        assert ("ти бот" in low) or ("не бот" in low), \
            "кожен характер має рівно свою заявку про особу"
    print("  особа заявлена лише в характерах, ядро нейтральне ✓")


def test_kozak_trigger_skips_commands() -> None:
    """Регресія /swap kozak: цитатник не має з'їдати команди зі слешем."""
    import asyncio

    from plugins.kozak import KozakTriggerFilter

    class Msg:
        caption = None

        def __init__(self, text: str):
            self.text = text

    async def check(text: str) -> bool:
        return await KozakTriggerFilter()(Msg(text))

    assert asyncio.run(check("козак, шо там"))
    assert asyncio.run(check("kozak"))
    assert not asyncio.run(check("/swap kozak"))
    assert not asyncio.run(check("/swap козак"))
    assert not asyncio.run(check("привіт, як ти"))

    # відповідь на ForceReply (/remind, /fill, таро) не перехоплюємо
    import input_prompt
    from types import SimpleNamespace

    input_prompt._pending.clear()
    input_prompt.remember(5, 1, "remind_text", 100)
    reply = SimpleNamespace(
        text="15m випити з козаком",
        caption=None,
        chat=SimpleNamespace(id=5),
        from_user=SimpleNamespace(id=1),
        reply_to_message=SimpleNamespace(message_id=100),
    )
    assert not asyncio.run(KozakTriggerFilter()(reply))
    print("  kozak не з'їдає ForceReply-відповідь ✓")
    print("  kozak-тригер не з'їдає /swap ✓")


if __name__ == "__main__":
    test_personas_registry()
    test_toggle_cycle()
    test_prompts_distinct()
    test_names_and_hello()
    test_set_mode_guards()
    test_snapshot_roundtrip_and_garbage()
    test_gemini_client_uses_persona()
    test_utility_calls_ignore_persona()
    test_identity_only_in_characters()
    test_kozak_trigger_skips_commands()
    print("ALL TESTS OK")
    sys.exit(0)

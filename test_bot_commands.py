"""Офлайн-тести меню команд Telegram: валідність і скоупи.

Запуск: python test_bot_commands.py
"""
from __future__ import annotations

import asyncio
import re

import bot_commands as bc

NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def set_my_commands(self, commands, **kwargs):
        self.calls.append(("commands", list(commands), kwargs.get("scope")))

    async def set_chat_menu_button(self, **kwargs):
        self.calls.append(("menu", kwargs.get("menu_button")))


def test_command_lists() -> None:
    all_commands = bc.PUBLIC_COMMANDS + bc.ADMIN_COMMANDS
    names = [c.command for c in all_commands]

    assert len(names) == len(set(names)), "дублікати команд у меню"
    for command in all_commands:
        assert NAME_RE.match(command.command), command.command
        assert 3 <= len(command.description) <= 256, command.command

    public_names = {c.command for c in bc.PUBLIC_COMMANDS}
    for expected in (
        "start", "help", "tarot", "rozklad", "rozklad_jutro",
        "rozklad_tydzien", "sprawdziany", "oceny", "vulcan_silence",
        "rozklad_status", "remind", "reminders", "remind_del", "swap",
        "my_memory", "forget_me", "kozak", "joke", "hello", "fill",
    ):
        assert expected in public_names, f"немає /{expected}"

    # адмінські команди не показуємо звичайним користувачам
    for admin_only in ("admin", "reset", "profile", "snapshot", "status", "model", "features"):
        assert admin_only not in public_names, admin_only
        assert admin_only in {c.command for c in bc.ADMIN_COMMANDS}, admin_only

    print(f"  {len(public_names)} публічних + {len(bc.ADMIN_COMMANDS)} адмінських ✓")


def test_setup_scopes() -> None:
    bot = FakeBot()
    asyncio.run(bc.setup_bot_commands(bot, state_chat_id=5828060936))

    kinds = [call[0] for call in bot.calls]
    assert kinds == ["commands", "commands", "menu", "commands"], kinds

    scopes = [call[2] for call in bot.calls if call[0] == "commands"]
    assert [scope.type for scope in scopes] == ["default", "all_group_chats", "chat"]

    # публічний список однаковий для default і груп
    assert bot.calls[0][1] == bot.calls[1][1] == bc.PUBLIC_COMMANDS

    # адмінський скоуп — приватний чат власника, команди = публічні + адмінські
    assert scopes[-1].chat_id == 5828060936
    assert bot.calls[-1][1] == bc.PUBLIC_COMMANDS + bc.ADMIN_COMMANDS

    # кнопка біля чату — саме список команд
    assert bot.calls[2][1].type == "commands"
    print("  default + групи + кнопка меню + адмін-чат ✓")


def test_without_admin_chat() -> None:
    bot = FakeBot()
    asyncio.run(bc.setup_bot_commands(bot, state_chat_id=0))
    assert [call[0] for call in bot.calls] == ["commands", "commands", "menu"]
    print("  без STATE_CHAT_ID — без адмін-скоупу ✓")


def main() -> None:
    test_command_lists()
    test_setup_scopes()
    test_without_admin_chat()
    print("ALL TESTS OK")


if __name__ == "__main__":
    main()

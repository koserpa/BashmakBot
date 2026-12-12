"""Офлайн-тести input_prompt: одноразові ForceReply-очікування.

Запуск: python test_input_prompt.py
"""
from __future__ import annotations

import time

import input_prompt as ip


def test_remember_match() -> None:
    ip._pending.clear()
    ip.remember(1, 10, "k", 100)
    assert ip.match(1, 10, "k", 100) is True
    # одна підказка — одна відповідь
    assert ip.match(1, 10, "k", 100) is False
    print("  remember/match одноразово ✓")


def test_foreign_replies_do_not_consume() -> None:
    ip._pending.clear()
    ip.remember(1, 10, "k", 100)
    assert ip.match(1, 11, "k", 100) is False   # інший user
    assert ip.match(2, 10, "k", 100) is False   # інший чат
    assert ip.match(1, 10, "k", 101) is False   # інша підказка
    # після чужих спроб запис живий — власник ще може відповісти
    assert ip.match(1, 10, "k", 100) is True
    print("  чужий user/чат/reply не споживає ✓")


def test_expiry() -> None:
    ip._pending.clear()
    ip.remember(1, 10, "k", 100)
    ip._pending[(1, 10, "k")] = (100, time.time() - ip.TTL_S - 1)
    assert ip.match(1, 10, "k", 100) is False
    assert (1, 10, "k") not in ip._pending
    print("  TTL прострочує підказку ✓")


def test_forget() -> None:
    ip._pending.clear()
    ip.remember(1, 10, "k", 100)
    ip.forget(1, 10, "k")
    assert ip.match(1, 10, "k", 100) is False
    print("  forget ✓")


def test_answers_prompt() -> None:
    from types import SimpleNamespace

    ip._pending.clear()

    def msg(chat_id=1, user_id=10, reply_id=100):
        return SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=SimpleNamespace(id=user_id),
            reply_to_message=SimpleNamespace(message_id=reply_id),
        )

    ip.remember(1, 10, "k", 100)
    assert ip.answers_prompt(msg()) is True          # не споживає
    assert ip.answers_prompt(msg()) is True
    assert ip.answers_prompt(msg(user_id=11)) is False
    assert ip.answers_prompt(msg(chat_id=2)) is False
    assert ip.answers_prompt(msg(reply_id=101)) is False
    assert ip.match(1, 10, "k", 100) is True         # запис ще живий
    print("  answers_prompt не споживає запис ✓")


def main() -> None:
    test_remember_match()
    test_foreign_replies_do_not_consume()
    test_expiry()
    test_forget()
    test_answers_prompt()
    print("ALL TESTS OK")


if __name__ == "__main__":
    main()

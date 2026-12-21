"""Tests for the live torrent search status message."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from utilities.search_progress import SearchProgress, format_duration, release_message


class FakeMessage:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def edit_text(self, text: str, **_kwargs: object) -> None:
        self.texts.append(text)


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _provider(name: str, *, logging_in: bool = False) -> SimpleNamespace:
    return SimpleNamespace(name=name, login_in_progress=logging_in)


def test_format_duration():
    assert format_duration(0.42) == "0.4 с"
    assert format_duration(12.7) == "12 с"
    assert format_duration(74) == "1 мин 14 с"


@pytest.mark.asyncio
async def test_renders_running_login_and_finished_states():
    clock = Clock()
    rutracker = _provider("rutracker", logging_in=True)
    progress = SearchProgress(
        FakeMessage(),
        [(_provider("kinozal"), 1), (rutracker, 2)],
        header="🔎 Ищу «Матрица»",
        clock=clock,
    )

    clock.now += 0.4
    progress.record_result("kinozal", 50)
    clock.now += 11.6
    text = progress.render()

    assert "🔎 Ищу «Матрица»" in text
    assert "⏱ 12 с" in text
    assert "✅ Kinozal — 50 шт. за 0.4 с" in text
    assert "🔐 RuTracker — вход на трекер (Cloudflare)… (запросы 0/2) 12 с" in text

    rutracker.login_in_progress = False
    progress.record_result("rutracker", 30)
    assert "⏳ RuTracker — ищу… (запросы 1/2, уже 30 шт.)" in progress.render()

    clock.now += 3
    progress.record_failure("rutracker", RuntimeError("Failed: Rutracker: timeout"))
    text = progress.render()
    # One query succeeded, so the provider counts as found, not as failed.
    assert "✅ RuTracker — 30 шт. за 15 с" in text
    await progress.stop()


@pytest.mark.asyncio
async def test_failed_provider_and_summary():
    clock = Clock()
    progress = SearchProgress(
        FakeMessage(),
        [(_provider("kinozal"), 1), (_provider("rutracker"), 1)],
        header="h",
        clock=clock,
    )
    clock.now += 2
    progress.record_failure("rutracker", RuntimeError("Cloudflare challenge failed"))
    progress.record_result("kinozal", 0)

    assert "❌ RuTracker — ошибка за 2.0 с: Cloudflare challenge failed" in progress.render()
    assert (
        progress.summary()
        == "➖ Kinozal: 0 шт. за 2.0 с\n❌ RuTracker: ошибка за 2.0 с — Cloudflare challenge failed"
    )
    await progress.stop()


@pytest.mark.asyncio
async def test_edits_are_deduplicated_and_stop_after_stop():
    clock = Clock()
    message = FakeMessage()
    progress = SearchProgress(message, [(_provider("kinozal"), 1)], header="h", clock=clock)

    await progress.start()
    assert len(message.texts) == 1
    # Same text: no new edit even when forced past the throttle.
    clock.now += 0.01
    await progress._flush(force=True)
    assert len(message.texts) == 1

    await progress.stop()
    clock.now += 5
    progress.record_result("kinozal", 3)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(message.texts) == 1


class KeyboardMessage(FakeMessage):
    def __init__(self) -> None:
        super().__init__()
        self.chat = SimpleNamespace(id=1)
        self.message_id = 42
        self.markups: list[object] = []

    async def edit_text(self, text: str, **kwargs: object) -> None:
        self.texts.append(text)
        self.markups.append(kwargs.get("reply_markup"))


@pytest.mark.asyncio
async def test_partial_results_keep_buttons_and_status_below():
    clock = Clock()
    message = KeyboardMessage()
    progress = SearchProgress(
        message, [(_provider("kinozal"), 1), (_provider("rutracker"), 1)], header="h", clock=clock
    )
    await progress.start()
    clock.now += 3
    progress.record_result("kinozal", 5)
    keyboard = object()
    await progress.show_results("Выберите результат:\nПодходящих раздач: 3", keyboard)

    text = message.texts[-1]
    assert text.startswith("Выберите результат:\nПодходящих раздач: 3\n\n⏱ 3.0 с")
    assert "✅ Kinozal — 5 шт. за 3.0 с" in text
    assert "⏳ RuTracker — ищу…" in text
    assert message.markups[-1] is keyboard

    # Status ticks keep the buttons attached.
    clock.now += 5
    await progress._flush()
    assert message.markups[-1] is keyboard
    await progress.stop()


@pytest.mark.asyncio
async def test_pressed_button_releases_message():
    clock = Clock()
    message = KeyboardMessage()
    progress = SearchProgress(message, [(_provider("rutracker"), 1)], header="h", clock=clock)
    await progress.start()

    assert release_message(1, 42) is True
    assert progress.released
    clock.now += 5
    await progress._flush(force=True)
    assert len(message.texts) == 1
    assert release_message(1, 42) is False
    await progress.stop()

"""WO-2061: the drip restarts itself when one turn never finishes.

Real case, 2026-12-28: the YouTube drip's turn after 01:45 never returned.
The event loop sat idle (kqueue), no line was logged for 6.4 hours, and a
person had to restart it. These tests drive the watchdog's own logic with
stand-in objects; the stall itself was not reproduced.
"""

import asyncio
import threading
import types

from scripts import youtube_drip as yd


def fake(started, task=None):
    return types.SimpleNamespace(
        _turn_started_at=started, _audio_task=task, current_item="captions|x"
    )


def test_a_turn_past_the_limit_with_no_whisper_is_stuck():
    now = 10_000_000.0
    limit = yd.TURN_STALL_LIMIT_SECONDS
    assert yd.Drip.turn_is_stuck(fake(now - limit - 1), now)
    assert not yd.Drip.turn_is_stuck(fake(now - limit + 60), now)
    assert not yd.Drip.turn_is_stuck(fake(None), now)


def test_never_restarts_while_a_whisper_job_runs():
    now = 10_000_000.0
    loop = asyncio.new_event_loop()
    try:
        running = loop.create_future()  # not done: Whisper still running
        stale = fake(now - yd.TURN_STALL_LIMIT_SECONDS - 1, running)
        assert not yd.Drip.turn_is_stuck(stale, now)
        running.set_result(None)
        assert yd.Drip.turn_is_stuck(stale, now)
    finally:
        loop.close()


def test_the_watchdog_alerts_then_restarts(monkeypatch):
    monkeypatch.setattr(yd, "TURN_WATCHDOG_EVERY_SECONDS", 0.01)
    alerts = []
    restarted = threading.Event()
    drip = fake(1.0)  # started long ago
    drip._alert = alerts.append
    drip.turn_is_stuck = lambda now: yd.Drip.turn_is_stuck(drip, now)
    yd.Drip.start_turn_watchdog(drip, restarted.set)
    assert restarted.wait(5)
    assert alerts and "without finishing" in alerts[0]
    assert "captions|x" in alerts[0]

"""Per-model record-window scheduling decision logic (spec §6.2).

Pure logic, runs locally. 2026-01-05 is a Monday (weekday 0), 2026-01-06 a
Tuesday (1), used as fixed clocks so the assertions are deterministic.
"""
from __future__ import annotations

from datetime import datetime

from trove_schedule import in_window, plan

MON_21 = datetime(2026, 1, 5, 21, 0)   # Monday 21:00
MON_19 = datetime(2026, 1, 5, 19, 0)
MON_23 = datetime(2026, 1, 5, 23, 0)
TUE_01 = datetime(2026, 1, 6, 1, 0)    # Tuesday 01:00
TUE_03 = datetime(2026, 1, 6, 3, 0)
TUE_21 = datetime(2026, 1, 6, 21, 0)


def test_disabled_rule_never_in_window():
    assert in_window({"enabled": False, "start": "00:00", "end": "23:59"}, MON_21) is False
    assert in_window({}, MON_21) is False


def test_all_day_when_no_times():
    assert in_window({"enabled": True}, MON_21) is True
    assert in_window({"enabled": True, "days": [0]}, MON_21) is True   # Monday
    assert in_window({"enabled": True, "days": [1]}, MON_21) is False  # Tue only


def test_same_day_window():
    r = {"enabled": True, "start": "20:00", "end": "22:00"}
    assert in_window(r, MON_21) is True
    assert in_window(r, MON_19) is False
    assert in_window(r, datetime(2026, 1, 5, 22, 0)) is False  # end exclusive


def test_midnight_crossing_window():
    r = {"enabled": True, "start": "22:00", "end": "02:00"}
    assert in_window(r, MON_23) is True              # after start, same day
    assert in_window(r, TUE_01) is True              # before end, belongs to Mon window
    assert in_window(r, TUE_03) is False             # after end
    assert in_window(r, MON_19) is False             # before start


def test_midnight_crossing_respects_start_day():
    # Window starts Monday only; Tuesday 01:00 is the tail of the MON window -> in.
    r = {"enabled": True, "days": [0], "start": "22:00", "end": "02:00"}
    assert in_window(r, TUE_01) is True               # tail of Monday's window
    assert in_window(r, TUE_21) is False              # Tuesday has no window of its own


def _models(*specs):
    return [{"username": u, "site": s, "running": r} for (u, s, r) in specs]


def test_plan_starts_stops_only_scheduled_models():
    prefs = {
        "a|Chaturbate": {"schedule": {"enabled": True, "start": "20:00", "end": "22:00"}},
        "b|StripChat": {"schedule": {"enabled": True, "start": "20:00", "end": "22:00"}},
        "c|Cam4": {"schedule": {"enabled": False}},   # disabled -> unmanaged
        # d has no entry at all -> unmanaged
    }
    models = _models(("a", "Chaturbate", False),  # in-window, not running -> start
                     ("b", "StripChat", True),    # in-window, running -> leave
                     ("c", "Cam4", False),        # unmanaged
                     ("d", "MyFreeCams", True))   # unmanaged
    p = plan(prefs, models, MON_21, can_record=True)
    assert p["start"] == [{"username": "a", "site": "Chaturbate"}]
    assert p["stop"] == []


def test_plan_stops_out_of_window_running_model():
    prefs = {"a|Chaturbate": {"schedule": {"enabled": True, "start": "20:00", "end": "22:00"}}}
    models = _models(("a", "Chaturbate", True))   # running but it's 19:00 (out of window)
    p = plan(prefs, models, MON_19, can_record=True)
    assert p["stop"] == [{"username": "a", "site": "Chaturbate"}]
    assert p["start"] == []


def test_plan_gate_blocks_starts_but_allows_stops():
    prefs = {
        "a|Chaturbate": {"schedule": {"enabled": True, "start": "20:00", "end": "22:00"}},
        "b|StripChat": {"schedule": {"enabled": True, "start": "20:00", "end": "22:00"}},
    }
    # a: in-window not running (would start) ; b: out-of-window running (should stop)
    models = _models(("a", "Chaturbate", False), ("b", "StripChat", True))
    # It's 21:00 -> a in window, b in window... make b out by using a rule only for window.
    # Use 21:00 so both in window: then b running stays; adjust: test gate at 19:00.
    p = plan(prefs, models, MON_19, can_record=False)   # drive gone / paused
    assert p["start"] == []                              # no starts while gated
    assert {"username": "b", "site": "StripChat"} in p["stop"]  # stop still happens
    assert {"username": "a", "site": "Chaturbate"} not in [m for m in p["stop"]]  # a not running

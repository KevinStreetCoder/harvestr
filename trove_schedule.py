"""Per-model record-window scheduling: pure decision logic (spec §6.2).

Separated from the recorder so it is trivially testable and has no side effects.
A model's rule says WHEN it may record; the recorder's own start/stop API does
the acting (driven by webui's opt-in scheduler). Only models with an *enabled*
rule are ever touched, so this is non-destructive to every other model.

Rule shape (all optional except ``enabled``)::

    {
      "enabled": true,
      "days": [0,1,2,3,4],      # weekdays, Mon=0 .. Sun=6; empty/absent = every day
      "start": "20:00",          # local HH:MM, inclusive
      "end":   "02:00"           # local HH:MM, exclusive; < start means it crosses midnight
    }

``start == end`` (or missing times) means "all day" while enabled.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional


def _parse_hhmm(v: Any) -> Optional[int]:
    try:
        h, m = str(v).split(":")
        h, m = int(h), int(m)
    except Exception:  # noqa: BLE001
        return None
    if 0 <= h < 24 and 0 <= m < 60:
        return h * 60 + m
    return None


def in_window(rule: Dict[str, Any], now: datetime) -> bool:
    """Is ``now`` (local) inside the model's allowed recording window?"""
    if not rule or not rule.get("enabled"):
        return False
    days = rule.get("days")
    days = list(range(7)) if not days else [int(d) for d in days]
    start = _parse_hhmm(rule.get("start"))
    end = _parse_hhmm(rule.get("end"))
    cur = now.hour * 60 + now.minute
    dow = now.weekday()
    # No usable times, or an empty-length window -> "all day" on the chosen days.
    if start is None or end is None or start == end:
        return dow in days
    if start < end:  # same-day window
        return dow in days and start <= cur < end
    # Crosses midnight: the window belongs to the day it STARTS on.
    if cur >= start and dow in days:
        return True
    if cur < end and ((dow - 1) % 7) in days:
        return True
    return False


def plan(
    prefs: Dict[str, Dict[str, Any]],
    models: List[Dict[str, Any]],
    now: datetime,
    *,
    can_record: bool,
) -> Dict[str, List[Dict[str, str]]]:
    """Decide which scheduled models to start/stop right now.

    * Only models that have an **enabled** schedule rule are considered; all
      others are left exactly as they are (non-destructive).
    * ``can_record`` gates STARTS (false while globally paused or the drive is
      unavailable, so the scheduler never starts recording then); stops are
      always allowed (stopping writes nothing).
    """
    to_start: List[Dict[str, str]] = []
    to_stop: List[Dict[str, str]] = []
    for m in models:
        username = str(m.get("username", ""))
        site = str(m.get("site", ""))
        key = f"{username}|{site}"
        rule = (prefs.get(key) or {}).get("schedule")
        if not rule or not rule.get("enabled"):
            continue  # unmanaged: leave alone
        should = in_window(rule, now)
        running = bool(m.get("running"))
        if should and not running and can_record:
            to_start.append({"username": username, "site": site})
        elif (not should) and running:
            to_stop.append({"username": username, "site": site})
    return {"start": to_start, "stop": to_stop}

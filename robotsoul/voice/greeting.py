"""One spoken greeting after the robot finishes starting."""

from __future__ import annotations

from datetime import datetime


def greeting_for_local_time(moment: datetime) -> str:
    """Map a local clock time to the startup greeting.

    05:00–10:59 早上好, 11:00–12:59 中午好, 13:00–17:59 下午好, otherwise 晚上好.
    """
    hour = moment.hour
    if 5 <= hour < 11:
        return "早上好"
    if 11 <= hour < 13:
        return "中午好"
    if 13 <= hour < 18:
        return "下午好"
    return "晚上好"

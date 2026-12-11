"""每日行动预算：按驭鬼数量决定上限，跨日自动重置。"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import date, timedelta
from typing import Any

from .recovery import DEFAULT_CONFIG, RecoveryConfig, action_cap


def today(payload: Mapping[str, Any] | None = None) -> str:
    source = payload or {}
    passed_days = max(0, int(source.get("passed_days", 0) or 0))
    date_override = source.get("game_date_override")
    if isinstance(date_override, str):
        try:
            base_date = date.fromisoformat(date_override)
        except ValueError:
            base_date = date.today()
    else:
        base_date = date.today()
    return (base_date + timedelta(days=passed_days)).isoformat()


def pass_day(payload: MutableMapping[str, Any]) -> str:
    payload["passed_days"] = max(0, int(payload.get("passed_days", 0) or 0)) + 1
    game_date = today(payload)
    payload["daily"] = {"date": game_date, "used": 0}
    return game_date


def budget(payload: Mapping[str, Any]) -> dict[str, Any]:
    raw = payload.get("daily")
    if not isinstance(raw, dict):
        return {"date": today(payload), "used": 0}
    return {"date": str(raw.get("date", "")), "used": int(raw.get("used", 0) or 0)}


def initialize(payload: MutableMapping[str, Any]) -> dict[str, Any]:
    """Persist the current day and preserve its action count when available."""
    game_date = today(payload)
    state = budget(payload)
    if state["date"] != game_date:
        state = {"date": game_date, "used": 0}
    payload["daily"] = state
    return state


def remaining(
    payload: Mapping[str, Any],
    ghost_count: int,
    all_deadlocked: bool = False,
    config: RecoveryConfig = DEFAULT_CONFIG,
) -> int:
    state = budget(payload)
    cap = action_cap(ghost_count, all_deadlocked, config)
    used = state["used"] if state["date"] == today(payload) else 0
    return max(0, cap - used)


def consume(
    payload: MutableMapping[str, Any],
    ghost_count: int,
    all_deadlocked: bool = False,
    amount: int = 1,
    config: RecoveryConfig = DEFAULT_CONFIG,
) -> tuple[bool, str]:
    """扣行动次数；跨日先重置。返回 (是否成功, 提示)。"""
    state = budget(payload)
    if state["date"] != today(payload):
        state = {"date": today(payload), "used": 0}
    cap = action_cap(ghost_count, all_deadlocked, config)
    need = max(1, int(amount))
    if state["used"] + need > cap:
        left = max(0, cap - state["used"])
        limit = str(cap)
        return False, f"今日行动已用尽（{state['used']}/{limit}，剩余 {left}）。发送 `/鬼域 休息` 可推进一天，未死机驭鬼复苏 +1，寿命减少 1 天。"
    state["used"] += need
    payload["daily"] = state
    return True, ""


def used_today(payload: Mapping[str, Any]) -> int:
    state = budget(payload)
    return state["used"] if state["date"] == today(payload) else 0


def summary(payload: Mapping[str, Any], ghost_count: int, all_deadlocked: bool = False) -> str:
    cap = action_cap(ghost_count, all_deadlocked)
    used = used_today(payload)
    limit = str(cap)
    return f"行动 {used}/{limit}"


def status_line(payload: Mapping[str, Any], ghost_count: int, all_deadlocked: bool = False) -> str:
    cap = action_cap(ghost_count, all_deadlocked)
    used = used_today(payload)
    left = remaining(payload, ghost_count, all_deadlocked)
    return (
        f"游戏日 {today(payload)} · 今日行动 {used}/{cap}（剩余 {left}）\n"
        "休息过日会让未死机驭鬼复苏 +1、剩余寿命减少 1 天，不恢复 HP 或 SAN。"
    )

from __future__ import annotations

import hashlib
from datetime import date
from collections.abc import Mapping
from typing import Any

from .campaign_memory import CAMPAIGN_EVENT_LOG_LIMIT
from .daily import initialize as initialize_daily
from .daily import today
from .randomness import new_rng_state, weighted_choice

_RESOURCE_LABELS = {"soul_shards": "魂晶"}


def _append_campaign_event_record(
    profile_payload: dict[str, Any],
    event: Any,
    choice_id: str,
    choice_label: str,
    outcome: str,
    receipt: str,
) -> None:
    event_log = profile_payload.setdefault("campaign_event_log", [])
    if not isinstance(event_log, list):
        raise ValueError("campaign_event_log must be a list")
    event_id = str(event.data.get("id", ""))
    event_log.append(
        {
            "date": str(profile_payload.get("daily_event_state", {}).get("date", "")),
            "event_id": event_id,
            "event_name": str(event.data.get("name", event_id)),
            "pack_id": str(getattr(event, "pack_id", "")),
            "pack_version": str(getattr(event, "version", "")),
            "choice_id": choice_id,
            "choice_label": choice_label,
            "outcome": outcome,
            "receipt": receipt,
        }
    )
    del event_log[:-CAMPAIGN_EVENT_LOG_LIMIT]


def update_campaign_event_receipt(
    profile_payload: dict[str, Any],
    event: Any,
    choice_id: str,
    receipt: str,
    outcome: str = "resolved",
) -> None:
    """Replace the latest matching event log entry with its final player receipt."""
    event_log = profile_payload.get("campaign_event_log", [])
    if not isinstance(event_log, list):
        return
    initialize_daily(profile_payload)
    event_state = profile_payload.get("daily_event_state", {})
    event_id = str(event.data.get("id", ""))
    event_date = str(event_state.get("date", ""))
    for record in reversed(event_log):
        if (
            isinstance(record, dict)
            and record.get("event_id") == event_id
            and record.get("date") == event_date
            and record.get("choice_id") == choice_id
            and record.get("outcome") == outcome
        ):
            record["receipt"] = receipt
            return


def _event_conditions_met(
    conditions: list[dict[str, Any]], profile_payload: dict[str, Any]
) -> bool:
    resources = profile_payload.get("campaign_resources", {})
    relations = profile_payload.get("npc_relations", {})
    memories = profile_payload.get("campaign_memories", [])
    completed = profile_payload.get("completed_domains", [])
    for condition in conditions:
        kind = condition.get("type")
        if (
            kind == "campaign_memory_seen"
            and condition.get("memory_id") not in memories
        ):
            return False
        if kind == "campaign_relation_at_least" and int(
            relations.get(str(condition.get("relation_id")), 50)
        ) < int(condition.get("value", 50)):
            return False
        if kind == "campaign_resource_at_least" and int(
            resources.get(str(condition.get("resource")), 0)
        ) < int(condition.get("amount", 0)):
            return False
        if (
            kind == "campaign_domain_completed"
            and condition.get("domain_id") not in completed
        ):
            return False
        if kind not in {
            "campaign_memory_seen",
            "campaign_relation_at_least",
            "campaign_resource_at_least",
            "campaign_domain_completed",
        }:
            return False
    return True


def _event_entries(registry: Any) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    for entry in registry.entries.values():
        if entry.content_type != "events":
            continue
        event_id = str(entry.data.get("id", ""))
        version_key = tuple(
            int(part) for part in entry.version.split(".") if part.isdigit()
        )
        current = latest.get(event_id)
        current_key = (
            tuple(int(part) for part in current.version.split(".") if part.isdigit())
            if current
            else ()
        )
        if current is None or version_key > current_key:
            latest[event_id] = entry
    return latest


def _legacy_event_entry(registry: Any, event_state: Mapping[str, Any]) -> Any | None:
    event_id = str(event_state.get("event_id", ""))
    pinned_pack_id = str(event_state.get("pack_id", ""))
    pinned_version = str(event_state.get("pack_version", ""))
    candidates = [
        entry
        for entry in registry.entries.values()
        if entry.content_type == "events"
        and str(entry.data.get("id", "")) == event_id
        and (not pinned_pack_id or str(entry.pack_id) == pinned_pack_id)
        and (not pinned_version or str(entry.version) == pinned_version)
    ]
    if not candidates:
        return None

    def version_key(entry: Any) -> tuple[int, ...]:
        return tuple(int(part) for part in str(entry.version).split(".") if part.isdigit())

    return max(candidates, key=version_key)


def ensure_daily_event(
    profile_payload: dict[str, Any], registry: Any, profile_id: str
) -> dict[str, Any] | None:
    game_date = today(profile_payload)
    event_state = profile_payload.get("daily_event_state")
    if isinstance(event_state, dict) and event_state.get("date") == game_date:
        if event_state.get("no_event"):
            return None
        event_id = str(event_state.get("event_id", ""))
        pack_id = str(event_state.get("pack_id", ""))
        pack_version = str(event_state.get("pack_version", ""))
        if pack_id and pack_version:
            return registry.get("events", event_id, pack_id, pack_version)
        legacy_entry = _legacy_event_entry(registry, event_state)
        if legacy_entry is None:
            return None
        event_state["pack_id"] = str(legacy_entry.pack_id)
        event_state["pack_version"] = str(legacy_entry.version)
        return legacy_entry

    memories = profile_payload.get("campaign_memories", [])
    event_history = profile_payload.get("daily_event_history", {})
    available_events = {}
    for event_id, entry in _event_entries(registry).items():
        if not _event_conditions_met(entry.data.get("conditions", []), profile_payload):
            continue
        if (
            entry.data.get("once_per_campaign")
            and f"daily_event:{event_id}" in memories
        ):
            continue
        cooldown = max(0, int(entry.data.get("cooldown_days", 0)))
        last_seen = (
            event_history.get(event_id) if isinstance(event_history, dict) else None
        )
        if cooldown and isinstance(last_seen, str):
            try:
                if (
                    date.fromisoformat(game_date) - date.fromisoformat(last_seen)
                ).days < cooldown:
                    continue
            except ValueError:
                pass
        available_events[event_id] = entry
    events = available_events
    if not events:
        profile_payload["daily_event_state"] = {
            "date": game_date,
            "event_id": "",
            "resolved": True,
            "no_event": True,
        }
        return None
    seed_source = str(profile_payload.get("daily_event_seed") or profile_id)
    seed = hashlib.sha256(f"{seed_source}:{game_date}:daily-event".encode()).hexdigest()
    rng = new_rng_state(seed)
    selected_id = weighted_choice(
        rng,
        (
            (event_id, float(entry.data.get("weight", 1)))
            for event_id, entry in sorted(events.items())
        ),
    )
    selected = events[selected_id]
    profile_payload["daily_event_state"] = {
        "date": game_date,
        "event_id": selected_id,
        "pack_id": selected.pack_id,
        "pack_version": selected.version,
        "resolved": False,
    }
    return selected


def event_choice_view(
    profile_payload: Mapping[str, Any], event: Any
) -> tuple[str, list[dict[str, Any]]]:
    event_state = profile_payload.get("daily_event_state", {})
    if event_state.get("resolved"):
        return (
            f"【{event.data.get('name', event.data['id'])}】\n今日的总部简报已经处理。",
            [],
        )
    lines = [
        f"📨 总部简报｜{event.data.get('name', event.data['id'])}",
        str(event.data.get("text", "")),
        "- 跳过简报（不消耗行动）",
    ]
    choices = []
    resources = profile_payload.get("campaign_resources", {})
    for choice in event.data.get("choices", []):
        if not _event_conditions_met(
            choice.get("conditions", []), dict(profile_payload)
        ):
            continue
        cost = int(choice.get("cost", 1))
        resource_shortfall = _event_choice_resource_shortfall(resources, choice)
        if resource_shortfall:
            resource_id, amount = resource_shortfall
            lines.append(
                f"- {choice['label']}（资源不足，需要 {amount} 点 {resource_id}）"
            )
            continue
        lines.append(f"- {choice['label']}（消耗 {cost} 次行动）")
        choices.append(dict(choice))
    return "\n".join(lines), choices


def _event_choice_resource_shortfall(
    resources: Mapping[str, Any], choice: Mapping[str, Any]
) -> tuple[str, int] | None:
    running_changes: dict[str, int] = {}
    required_balances: dict[str, int] = {}
    for effect in choice.get("effects", []):
        if not isinstance(effect, dict) or effect.get("type") != "campaign_resource_change":
            continue
        resource = str(effect.get("resource", ""))
        amount = int(effect.get("amount", 0))
        running_changes[resource] = running_changes.get(resource, 0) + amount
        required_balances[resource] = max(
            required_balances.get(resource, 0), -running_changes[resource]
        )
    for resource, required in required_balances.items():
        if int(resources.get(resource, 0)) < required:
            return resource, required
    return None


def _event_matches_pinned_state(
    event_state: Mapping[str, Any], event: Any
) -> bool:
    if str(event_state.get("event_id", "")) != str(event.data.get("id", "")):
        return False
    for state_key, event_attribute in (
        ("pack_id", "pack_id"),
        ("pack_version", "version"),
    ):
        pinned_value = event_state.get(state_key)
        if pinned_value and str(pinned_value) != str(getattr(event, event_attribute, "")):
            return False
    return True


def apply_event_choice(
    profile_payload: dict[str, Any],
    event: Any,
    choice_id: str,
) -> tuple[bool, str, int]:
    event_state = profile_payload.get("daily_event_state", {})
    if event_state.get("resolved"):
        return False, "今日的总部简报已经处理。", 0
    if not _event_matches_pinned_state(event_state, event):
        return False, "这张简报不属于当前游戏日，请重新查看 `/鬼域 今日`。", 0
    choice = next(
        (
            item
            for item in event.data.get("choices", [])
            if item.get("id") == choice_id
            and _event_conditions_met(item.get("conditions", []), profile_payload)
        ),
        None,
    )
    if choice is None:
        return False, "该事件选项不存在，请重新查看 `/鬼域 今日`。", 0
    cost = int(choice.get("cost", 1))
    resources = profile_payload.setdefault("campaign_resources", {})
    relations = profile_payload.setdefault("npc_relations", {})
    memories = profile_payload.setdefault("campaign_memories", [])

    resource_shortfall = _event_choice_resource_shortfall(resources, choice)
    if resource_shortfall:
        resource, amount = resource_shortfall
        return (
            False,
            f"{choice['label']}需要 {amount} 点{resource}，当前资源不足。",
            cost,
        )

    changes: list[str] = []
    for effect in choice.get("effects", []):
        kind = effect.get("type")
        amount = int(effect.get("amount", 0))
        if kind == "campaign_resource_change":
            resource = str(effect["resource"])
            previous = int(resources.get(resource, 0))
            current = max(0, previous + amount)
            resources[resource] = current
            change = current - previous
            if change:
                label = _RESOURCE_LABELS.get(resource, resource)
                changes.append(f"{label} {change:+d}（当前 {current}）")
        elif kind == "campaign_relation_change":
            relation_id = str(effect["relation_id"])
            memory_id = str(effect["memory_id"])
            if memory_id not in memories:
                previous = int(relations.get(relation_id, 50))
                current = max(0, min(100, previous + amount))
                relations[relation_id] = current
                memories.append(memory_id)
                changes.append(
                    f"人物关系 {current - previous:+d}（当前 {current}），已记录后续记忆"
                )
            else:
                changes.append("该人物关系变化已记录，本次未重复增加。")
        elif kind == "campaign_memory_add":
            memory_id = str(effect["memory_id"])
            if memory_id not in memories:
                memories.append(memory_id)
                changes.append("已记录一条后续剧情记忆。")
            else:
                changes.append("这条剧情记忆已经记录。")

    event_state["resolved"] = True
    event_state["choice_id"] = choice_id
    profile_payload.setdefault("daily_event_history", {})[str(event.data["id"])] = str(
        event_state.get("date", "")
    )
    if event.data.get("once_per_campaign"):
        memory_id = f"daily_event:{event.data['id']}"
        if memory_id not in memories:
            memories.append(memory_id)
    message = str(choice.get("result_text", "总部简报处理完毕。"))
    if changes:
        message += "\n状态变化：" + "；".join(changes)
    _append_campaign_event_record(
        profile_payload,
        event,
        choice_id,
        str(choice.get("label", choice_id)),
        "resolved",
        message,
    )
    return True, message, cost


def skip_daily_event(
    profile_payload: dict[str, Any], event: Any
) -> tuple[bool, str]:
    """Mark the current HQ event as skipped without spending an action.

    Args:
        profile_payload: Player profile containing the current event state.
        event: Pinned daily event selected for the profile and game day.

    Returns:
        Whether the event was skipped and a player-facing result message.
    """
    initialize_daily(profile_payload)
    event_state = profile_payload.get("daily_event_state", {})
    event_id = str(event.data.get("id", ""))
    if event_state.get("resolved"):
        return False, "今日的总部简报已经处理。"
    if not _event_matches_pinned_state(event_state, event):
        return False, "这张简报不属于当前游戏日，请重新查看 `/鬼域 今日`。"

    game_date = str(event_state.get("date", ""))
    event_state["resolved"] = True
    event_state["choice_id"] = "skip"
    profile_payload.setdefault("daily_event_history", {})[event_id] = game_date
    if event.data.get("once_per_campaign"):
        memories = profile_payload.setdefault("campaign_memories", [])
        memory_id = f"daily_event:{event_id}"
        if memory_id not in memories:
            memories.append(memory_id)
    message = f"已跳过总部简报【{event.data.get('name', event_id)}】，没有消耗行动。"
    _append_campaign_event_record(
        profile_payload,
        event,
        "skip",
        "跳过简报",
        "skipped",
        message,
    )
    return True, message

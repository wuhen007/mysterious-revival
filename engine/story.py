from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .content_contracts import (
    SUPPORTED_STORY_CONDITION_TYPES,
    SUPPORTED_STORY_EFFECT_TYPES,
)

_DIFFICULTY_ORDER = {"normal": 0, "hard": 1, "nightmare": 2}
_NPC_RELATION_SCHEMA_VERSION = 1


def _npc_relation_key(state: Mapping[str, Any], character_id: str) -> str:
    """Return the stable profile key for one content-pack character relation.

    Args:
        state: Current run state, including its pinned content pack.
        character_id: Character reference from the pinned pack.

    Returns:
        A pack-scoped, versioned relation key. Legacy runs without a pack ID
        continue to use the original character ID.
    """
    pack_id = str(state.get("pack_id", "")).strip()
    if not pack_id:
        return character_id
    return f"{pack_id}:{character_id}:v{_NPC_RELATION_SCHEMA_VERSION}"


def conditions_met(
    conditions: Sequence[Mapping[str, Any]],
    state: Mapping[str, Any],
    profile_id: str,
    location_id: str = "",
) -> bool:
    player = state.get("players", {}).get(profile_id, {})
    shared = state.get("shared", {})
    location_id = location_id or _current_location_id(state)
    for condition in conditions:
        kind = condition.get("type")
        if not isinstance(kind, str) or kind not in SUPPORTED_STORY_CONDITION_TYPES:
            return False
        if kind == "owns_item":
            if int(player.get("inventory", {}).get(condition.get("item_ref"), 0)) < int(condition.get("quantity", 1)):
                return False
        elif kind == "hp_below":
            hp = int(player.get("hp", 0))
            maximum = max(1, int(player.get("max_hp", 1)))
            if hp / maximum >= float(condition.get("ratio", 0.5)):
                return False
        elif kind == "rule_discovered":
            rule_id = condition.get("rule_ref")
            if rule_id not in player.get("discovered_rules", []) and rule_id not in shared.get("discovered_rules", []):
                return False
        elif kind == "rule_countered":
            if not shared.get("rule_counteractions", {}).get(condition.get("rule_ref"), False):
                return False
        elif kind == "story_flag_matches":
            if shared.get("story_flags", {}).get(condition.get("flag")) != condition.get("value"):
                return False
        elif kind == "difficulty_at_least":
            current = _DIFFICULTY_ORDER.get(str(state.get("difficulty", "normal")), -1)
            required = _DIFFICULTY_ORDER.get(str(condition.get("difficulty", "normal")), 0)
            if current < required:
                return False
        elif kind == "npc_relation_at_least":
            relations = player.get("npc_relations", {})
            character_id = str(condition.get("character_ref", ""))
            relation_key = _npc_relation_key(state, character_id)
            relation = relations.get(relation_key, relations.get(character_id, 50))
            if int(relation) < int(condition.get("value", 50)):
                return False
        elif kind == "campaign_memory_seen":
            if str(condition.get("memory_id", "")) not in player.get("campaign_memories", []):
                return False
        elif kind == "campaign_memory_not_seen":
            if str(condition.get("memory_id", "")) in player.get("campaign_memories", []):
                return False
        elif kind == "counter_at_least":
            if int(shared.get("counters", {}).get(condition.get("counter"), 0)) < int(condition.get("value", 1)):
                return False
        elif kind == "location_is":
            current_location = location_id or _current_location_id(state)
            if current_location != condition.get("location_ref"):
                return False
        else:
            return False
    return True


def apply_run_effects(
    effects: Sequence[Mapping[str, Any]], state: dict[str, Any], profile_id: str
) -> None:
    player = state.setdefault("players", {}).setdefault(profile_id, {})
    shared = state.setdefault("shared", {})
    flags = shared.setdefault("story_flags", {})
    inventory = player.setdefault("inventory", {})
    for effect in effects:
        kind = effect.get("type")
        if not isinstance(kind, str) or kind not in SUPPORTED_STORY_EFFECT_TYPES:
            raise ValueError(f"unsupported story effect {kind!r}")
        amount = int(effect.get("amount", 0))
        if kind == "set_story_flag":
            flags[str(effect["flag"])] = effect.get("value", True)
        elif kind == "counter_rule":
            shared.setdefault("rule_counteractions", {})[str(effect["rule_ref"])] = True
        elif kind == "reveal_rule":
            rule_id = str(effect["rule_ref"])
            shared_rules = shared.setdefault("discovered_rules", [])
            personal_rules = player.setdefault("discovered_rules", [])
            if rule_id not in shared_rules and rule_id not in personal_rules:
                cost = int(effect.get("san_cost", 5))
                player["san"] = max(0, int(player.get("san", 0)) - cost)
            if rule_id not in shared_rules:
                shared_rules.append(rule_id)
            if rule_id not in personal_rules:
                personal_rules.append(rule_id)
        elif kind == "item_add":
            item_id = str(effect["item_ref"])
            inventory[item_id] = int(inventory.get(item_id, 0)) + int(effect.get("quantity", 1))
        elif kind == "item_remove":
            item_id = str(effect["item_ref"])
            quantity = int(effect.get("quantity", 1))
            if int(inventory.get(item_id, 0)) < quantity:
                raise ValueError(f"not enough {item_id} to apply story effect")
            inventory[item_id] -= quantity
        elif kind == "resource_reward":
            shared.setdefault("pending_rewards", []).append(
                {"type": "resource_reward", "resource": str(effect["resource"]), "amount": amount}
            )
        elif kind in {"unlock_domain", "unlock_difficulty", "add_ghost_slot", "unlock_ability"}:
            shared.setdefault("pending_profile_effects", []).append(dict(effect))
        elif kind == "heal":
            player["hp"] = min(int(player.get("max_hp", 0)), int(player.get("hp", 0)) + amount)
        elif kind == "san_change":
            player["san"] = max(0, min(int(player.get("max_san", 100)), int(player.get("san", 0)) + amount))
        elif kind == "damage":
            player["hp"] = max(0, int(player.get("hp", 0)) - amount)
            if player["hp"] <= 0:
                player["alive"] = False
        elif kind == "increment_counter":
            counter = str(effect["counter"])
            counters = shared.setdefault("counters", {})
            counters[counter] = int(counters.get(counter, 0)) + int(effect.get("amount", 1))
        elif kind == "move_location":
            node_id = str(effect["location_ref"])
            nodes = state.get("route", {}).get("node_ids", [])
            if node_id not in nodes:
                raise ValueError(f"location {node_id!r} is not in the pinned route")
            state["route"]["node_index"] = nodes.index(node_id)
        elif kind == "loyalty_change":
            ghost_ids = player.get("ghost_unit_ids", [])
            units = state.get("ghost_units", [])
            target = next((unit for unit in units if unit.get("unit_id") in ghost_ids and unit.get("owner_profile_id") == profile_id), None)
            if target:
                target["loyalty"] = max(0, min(100, float(target.get("loyalty", 0)) + amount))
        elif kind == "npc_relation_change":
            character_id = str(effect["character_ref"])
            relation_key = _npc_relation_key(state, character_id)
            memory_id = str(effect["memory_id"])
            memories = player.setdefault("campaign_memories", [])
            if memory_id in memories:
                continue
            relations = player.setdefault("npc_relations", {})
            current = int(relations.get(relation_key, relations.get(character_id, 50)))
            relations[relation_key] = max(0, min(100, current + amount))
            memories.append(memory_id)
            pending = shared.setdefault("pending_profile_changes", {}).setdefault(profile_id, [])
            pending.append({
                "type": "npc_relation_change",
                "character_ref": character_id,
                "relation_id": relation_key,
                "memory_id": memory_id,
                "amount": amount,
            })
        elif kind in {"start_battle", "capture_bonus", "unlock_ability"}:
            if kind == "unlock_ability":
                shared.setdefault("pending_profile_effects", []).append(dict(effect))
            else:
                raise ValueError(f"effect {kind!r} is not valid for a dialogue/location event")
        else:
            raise ValueError(f"unsupported story effect {kind!r}")


def dialogue_view(
    character: Mapping[str, Any], state: Mapping[str, Any], profile_id: str, location_id: str
) -> tuple[str, list[dict[str, Any]]]:
    if character.get("location_ref") != location_id:
        return "这个人物当前不在此地点。", []
    shared = state.get("shared", {})
    chosen = shared.get("dialogue_choices", {})
    chosen_by_profile = shared.get("dialogue_choices_by_profile", {})
    personal_choices = chosen_by_profile.get(profile_id, {})
    if not isinstance(personal_choices, Mapping):
        personal_choices = {}
    for record in shared.get("dialogue_choice_records", []):
        if (
            isinstance(record, Mapping)
            and str(record.get("profile_id", "")) == profile_id
        ):
            key = f"{record.get('character_id', '')}:{record.get('node_id', '')}"
            personal_choices = {**personal_choices, key: record.get("choice_id", "")}
    for node in character.get("dialogue_nodes", []):
        if not any(
            condition.get("type") == "campaign_memory_seen"
            for condition in node.get("conditions", [])
        ):
            continue
        if not conditions_met(node.get("conditions", []), state, profile_id, location_id):
            continue
        node_key = f"{character['id']}:{node['id']}"
        if node_key in personal_choices:
            continue
        choices = [
            choice for choice in node.get("choices", [])
            if conditions_met(choice.get("conditions", []), state, profile_id, location_id)
        ]
        return str(node.get("text", "")), choices
    previous_followup = ""
    for node in character.get("dialogue_nodes", []):
        if not conditions_met(node.get("conditions", []), state, profile_id, location_id):
            continue
        node_key = f"{character['id']}:{node['id']}"
        if node_key in chosen and node_key in personal_choices:
            previous_followup = str(node.get("followup", "你们已经谈过这件事。"))
            continue
        choices = [
            choice for choice in node.get("choices", [])
            if conditions_met(choice.get("conditions", []), state, profile_id, location_id)
        ]
        return str(node.get("text", "")), choices
    return previous_followup or "目前没有可继续的对话。", []


def apply_dialogue_choice(
    character: Mapping[str, Any], state: dict[str, Any], profile_id: str, choice_id: str
) -> tuple[bool, str]:
    shared = state.setdefault("shared", {})
    chosen = shared.setdefault("dialogue_choices", {})
    chosen_by_profile = shared.setdefault("dialogue_choices_by_profile", {})
    personal_choices = chosen_by_profile.setdefault(profile_id, {})
    for record in shared.get("dialogue_choice_records", []):
        if (
            isinstance(record, Mapping)
            and str(record.get("profile_id", "")) == profile_id
        ):
            previous_key = f"{record.get('character_id', '')}:{record.get('node_id', '')}"
            personal_choices.setdefault(previous_key, record.get("choice_id", ""))
    for node in character.get("dialogue_nodes", []):
        node_key = f"{character['id']}:{node['id']}"
        if node_key in personal_choices:
            continue
        if not conditions_met(node.get("conditions", []), state, profile_id):
            continue
        for choice in node.get("choices", []):
            if str(choice.get("id", "")) != choice_id and str(
                choice.get("label", "")
            ) != choice_id:
                continue
            selected_choice_id = str(choice.get("id", choice_id))
            if not conditions_met(choice.get("conditions", []), state, profile_id):
                return False, "当前条件不满足，无法选择该对话选项。"
            first_shared_choice = node_key not in chosen
            choice_effects = choice.get("effects", [])
            player = state.get("players", {}).get(profile_id, {})
            relations_before = dict(player.get("npc_relations", {}))
            pending_by_profile = shared.setdefault("pending_profile_changes", {})
            pending_before = len(pending_by_profile.get(profile_id, []))
            if first_shared_choice:
                apply_run_effects(choice_effects, state, profile_id)
                chosen[node_key] = selected_choice_id
                result_text = str(choice.get("text", choice.get("label", "对话已记录。")))
            else:
                personal_effects = [
                    effect
                    for effect in choice_effects
                    if effect.get("type") == "npc_relation_change"
                ]
                apply_run_effects(personal_effects, state, profile_id)
                result_text = (
                    f"你个人选择了【{choice.get('label', choice_id)}】。"
                    f"队伍共同经历仍按【{chosen[node_key]}】记录。"
                )
            pending_changes = (
                state.get("shared", {})
                .get("pending_profile_changes", {})
                .get(profile_id, [])[pending_before:]
            )
            changed_relations: set[str] = set()
            for change in pending_changes:
                if not isinstance(change, Mapping) or change.get("type") != "npc_relation_change":
                    continue
                relation_id = str(change.get("relation_id", ""))
                character_ref = str(change.get("character_ref", ""))
                if not relation_id or relation_id in changed_relations:
                    continue
                changed_relations.add(relation_id)
                current_relations = player.get("npc_relations", {})
                previous_value = int(
                    relations_before.get(
                        relation_id,
                        relations_before.get(character_ref, 50),
                    )
                )
                current_value = int(
                    current_relations.get(relation_id, previous_value)
                )
                relation_name = str(
                    character.get("name", character_ref or "人物")
                    if character_ref == str(character.get("id", ""))
                    else character_ref or "人物"
                )
                result_text += (
                    f"\n本局关系变化：{relation_name} "
                    f"{current_value - previous_value:+d}（当前 {current_value}/100）。"
                    "符合个人结算资格并成功撤离后写入长期档案。"
                )
            personal_choices[node_key] = selected_choice_id
            shared.setdefault("dialogue_choice_records", []).append(
                {
                    "character_id": str(character.get("id", "")),
                    "character_name": str(character.get("name", character.get("id", "人物"))),
                    "node_id": str(node.get("id", "")),
                    "choice_id": selected_choice_id,
                    "choice_label": str(choice.get("label", choice_id)),
                    "profile_id": profile_id,
                }
            )
            return True, result_text
    return False, "对话选项不存在、条件不满足或已经选择过。"


def trigger_location_events(
    stories: Sequence[Mapping[str, Any]],
    state: dict[str, Any],
    profile_id: str,
    location_id: str,
) -> list[str]:
    shared = state.setdefault("shared", {})
    triggered = shared.setdefault("triggered_events", [])
    messages: list[str] = []
    for story in stories:
        if not conditions_met(story.get("trigger", {}).get("conditions", []), state, profile_id, location_id):
            continue
        for node in story.get("nodes", []):
            event_key = f"{story['id']}:{node['id']}"
            node_location = node.get("location_ref")
            if event_key in triggered or (node_location and node_location != location_id):
                continue
            conditions = [*story.get("trigger", {}).get("conditions", []), *node.get("conditions", [])]
            if not conditions_met(conditions, state, profile_id, location_id):
                continue
            apply_run_effects(node.get("effects", []), state, profile_id)
            if node.get("once", True):
                triggered.append(event_key)
            messages.append(str(node.get("text", "")))
    return messages


def investigation_approach(
    stories: Sequence[Mapping[str, Any]],
    state: Mapping[str, Any],
    profile_id: str,
    scene_id: str,
    approach_id: str,
    location_id: str,
) -> Mapping[str, Any] | None:
    shared = state.get("shared", {})
    resolved = shared.get("investigation_choices", {})
    for story in stories:
        for scene in story.get("investigation_scenes", []):
            if scene.get("id") != scene_id or scene.get("location_ref") != location_id:
                continue
            if not conditions_met(scene.get("conditions", []), state, profile_id, location_id):
                continue
            for approach in scene.get("approaches", []):
                if approach.get("id") != approach_id:
                    continue
                if not conditions_met(approach.get("conditions", []), state, profile_id, location_id):
                    continue
                choice_key = f"{scene_id}:{approach_id}"
                if approach.get("once", True) and choice_key in resolved:
                    return None
                return {**approach, "scene_title": str(scene.get("title", scene_id))}
    return None


def investigation_view(
    stories: Sequence[Mapping[str, Any]],
    state: Mapping[str, Any],
    profile_id: str,
    location_id: str,
) -> tuple[str, list[dict[str, Any]]]:
    lines: list[str] = []
    choices: list[dict[str, Any]] = []
    resolved = state.get("shared", {}).get("investigation_choices", {})
    for story in stories:
        for scene in story.get("investigation_scenes", []):
            if scene.get("location_ref") != location_id:
                continue
            if not conditions_met(scene.get("conditions", []), state, profile_id, location_id):
                continue
            available = []
            for approach in scene.get("approaches", []):
                choice_key = f"{scene['id']}:{approach.get('id', '')}"
                if approach.get("once", True) and choice_key in resolved:
                    continue
                if not conditions_met(approach.get("conditions", []), state, profile_id, location_id):
                    continue
                available.append(approach)
                choices.append({"scene_id": scene["id"], "scene_title": scene.get("title", scene["id"]), **approach})
            if available:
                lines.extend((f"【{scene.get('title', scene['id'])}】{scene.get('text', '')}",))
                for approach in available:
                    cost = int(approach.get("cost", 1))
                    cost_text = "不消耗行动" if cost == 0 else f"消耗 {cost} 次行动"
                    lines.append(f"- {approach['label']}（{cost_text}）")
    if not lines:
        return "当前地点没有新的调查方式。", []
    return "\n".join(lines), choices


def apply_investigation_choice(
    stories: Sequence[Mapping[str, Any]],
    state: dict[str, Any],
    profile_id: str,
    scene_id: str,
    approach_id: str,
    location_id: str,
) -> tuple[bool, str]:
    approach = investigation_approach(
        stories, state, profile_id, scene_id, approach_id, location_id
    )
    if approach is None:
        return False, "调查方式不存在、条件不满足或已经完成。请发送 `/鬼域 调查 查看` 查看当前选项。"
    shared = state.setdefault("shared", {})
    effects = approach.get("effects", [])
    result_text = str(approach.get("result_text", "调查结果已记录。"))
    records_clue = any(
        effect.get("type") == "increment_counter"
        and effect.get("counter") == "clues_found"
        for effect in effects
        if isinstance(effect, Mapping)
    )
    apply_run_effects(effects, state, profile_id)
    if records_clue:
        shared.setdefault("clues_found", []).append(
            {
                "node_id": location_id,
                "text": result_text,
                "scene_id": scene_id,
                "approach_id": approach_id,
            }
        )
    shared.setdefault("investigation_choices", {})[
        f"{scene_id}:{approach_id}"
    ] = profile_id
    shared.setdefault("investigation_choice_records", []).append(
        {
            "scene_id": scene_id,
            "scene_title": str(approach.get("scene_title", scene_id)),
            "approach_id": approach_id,
            "approach_label": str(approach.get("label", approach_id)),
            "profile_id": profile_id,
            "result_text": result_text,
        }
    )
    return True, result_text


def missing_objectives(
    domain: Mapping[str, Any], state: Mapping[str, Any], profile_id: str
) -> list[str]:
    missing: list[str] = []
    current = _current_location_id(state)
    for goal in domain.get("goals", []):
        if goal.get("required", True) and not conditions_met(goal.get("conditions", []), state, profile_id, current):
            missing.append(str(goal.get("id", "unknown")))
    return missing


def _current_location_id(state: Mapping[str, Any]) -> str:
    route = state.get("route", {})
    nodes = route.get("node_ids", [])
    index = int(route.get("node_index", -1))
    return str(nodes[index]) if 0 <= index < len(nodes) else ""

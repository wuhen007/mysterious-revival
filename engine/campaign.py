from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .progression import apply_completion, completion_record
from .daily import today
from .story import missing_objectives
from .content_contracts import (
    SUPPORTED_CAMPAIGN_REWARD_TYPES,
    SUPPORTED_PROFILE_EFFECT_TYPES,
)


def difficulty_is_unlocked(
    profile_payload: Mapping[str, Any], domain: Mapping[str, Any], difficulty: str
) -> bool:
    levels = domain.get("difficulty_levels") or {}
    level = levels.get(difficulty)
    if not isinstance(level, dict):
        return difficulty == "normal" and not levels
    if level.get("unlocked_by_default", False):
        return True
    unlocked = profile_payload.get("unlocked_difficulties", {}).get(domain.get("id"), ["normal"])
    return difficulty in unlocked



def difficulty_config(domain: Mapping[str, Any], difficulty: str) -> dict[str, Any]:
    config = domain.get("difficulty_variants", {}).get(difficulty, {})
    return config if isinstance(config, dict) else {}


def mission_kit_for_difficulty(domain: Mapping[str, Any], difficulty: str) -> list[dict[str, Any]]:
    variant = difficulty_config(domain, difficulty)
    removed = set(variant.get("mission_kit_remove", []))
    kit = [dict(item) for item in domain.get("mission_kit", []) if item.get("item_ref") not in removed]
    for item in variant.get("mission_kit_add", []):
        kit.append(dict(item))
    return kit


def encounter_refs_for_difficulty(
    domain: Mapping[str, Any], encounter: Mapping[str, Any], difficulty: str, mode: str
) -> list[dict[str, Any]]:
    variant = difficulty_config(domain, difficulty)
    encounter_override = variant.get("encounters", {}).get(encounter.get("id"), {})
    mode_variant = encounter_override.get("mode_variants", {}).get(mode, {})
    if not mode_variant:
        mode_variant = encounter.get("mode_variants", {}).get(mode, {})
    refs = mode_variant.get("enemy_refs", encounter_override.get("enemy_refs", encounter.get("enemy_refs", [])))
    overrides = variant.get("enemy_behavior_overrides", {})
    resolved: list[dict[str, Any]] = []
    for reference in refs:
        item = dict(reference)
        behavior = dict(item.get("behavior_overrides", {}))
        behavior.update(overrides.get(item.get("ghost_ref"), {}))
        if behavior:
            item["behavior_overrides"] = behavior
        resolved.append(item)
    return resolved


def extra_encounters_for_difficulty(domain: Mapping[str, Any], difficulty: str) -> list[dict[str, Any]]:
    return [dict(item) for item in difficulty_config(domain, difficulty).get("extra_encounters", [])]


def _content_display_name(
    registry: Any, content_type: str, object_id: Any, pack_id: str, pack_version: str
) -> str:
    identifier = str(object_id)
    entry = (
        registry.get(content_type, identifier, pack_id, pack_version)
        if registry is not None and identifier
        else None
    )
    return str(entry.data.get("name", identifier)) if entry else identifier


def _format_behavior_override(
    ghost_name: str, field: str, value: Any
) -> str:
    if field == "knocks_before_attack":
        return f"{ghost_name}会在第 {value} 次敲门时发动强攻"
    if field == "attack_multiplier":
        return f"{ghost_name}的普通攻击伤害为基础值的 {value} 倍"
    if field == "strong_attack_multiplier":
        return f"{ghost_name}的强攻伤害为基础值的 {value} 倍"
    if field == "attack_multiplier_in_dark":
        return f"未被照明时，{ghost_name}的攻击伤害为基础值的 {value} 倍"
    if field == "light_damage_multiplier":
        return f"{ghost_name}被照亮时受到的伤害为基础值的 {value} 倍"
    if field == "infection_damage":
        return f"{ghost_name}造成的感染每轮损失 {value} 点 HP"
    if field == "infection_san_damage":
        return f"{ghost_name}的感染命中玩家时额外损失 {value} 点 SAN"
    if field == "infection_rounds":
        return f"{ghost_name}造成的感染持续 {value} 轮"
    if field == "light_skip_actions":
        return f"照明可令{ghost_name}停顿 {value} 次行动"
    return f"{ghost_name}有一项特殊战斗规则调整，具体效果会在战斗提示中说明"


def difficulty_summary(
    domain: Mapping[str, Any],
    difficulty: str,
    registry: Any = None,
    pack_id: str = "",
    pack_version: str = "",
    mode: str | None = None,
) -> str:
    level = (domain.get("difficulty_levels") or {}).get(difficulty, {})
    variant = difficulty_config(domain, difficulty)
    difficulty_label = {"normal": "普通", "hard": "困难", "nightmare": "噩梦"}.get(difficulty, difficulty)
    parts = [f"{difficulty_label}难度"]
    if "party" in domain.get("supported_modes", []) and mode != "solo":
        minimum_party_actions = max(
            0, int(level.get("minimum_party_actions", 2))
        )
        parts.append(
            f"团队个人结算资格：每名队员至少完成 {minimum_party_actions} 次行动"
        )
    removed = list(variant.get("mission_kit_remove", []))
    if removed:
        names = [
            _content_display_name(registry, "items", item_id, pack_id, pack_version)
            for item_id in removed
        ]
        parts.append("减少补给：" + "、".join(names))
    added = list(variant.get("mission_kit_add", []))
    if added:
        parts.append(
            "增加补给："
            + "、".join(
                f"{_content_display_name(registry, 'items', item.get('item_ref', '物资'), pack_id, pack_version)} ×{int(item.get('quantity', 1))}"
                for item in added
            )
        )
    encounters = extra_encounters_for_difficulty(domain, difficulty)
    if encounters:
        node_names = {
            str(node.get("id", "")): str(node.get("name", node.get("id", "未知地点")))
            for node in domain.get("nodes", [])
            if isinstance(node, Mapping)
        }
        encounter_text = []
        for encounter in encounters:
            enemies = [
                f"{_content_display_name(registry, 'ghosts', enemy.get('ghost_ref', '敌鬼'), pack_id, pack_version)} ×{int(enemy.get('quantity', 1))}"
                for enemy in encounter.get("enemy_refs", [])
            ]
            location_id = str(encounter.get("location_ref", ""))
            location = node_names.get(location_id, location_id or "未知地点")
            encounter_text.append(
                f"{location}出现{'、'.join(enemies) if enemies else '额外敌人'}"
            )
        parts.append("额外遭遇：" + "；".join(encounter_text))
    overrides = variant.get("enemy_behavior_overrides", {})
    if overrides:
        override_text = []
        for ghost_id, values in overrides.items():
            ghost_name = _content_display_name(
                registry, "ghosts", ghost_id, pack_id, pack_version
            )
            descriptions = [
                _format_behavior_override(ghost_name, str(key), value)
                for key, value in values.items()
            ]
            override_text.extend(descriptions)
        parts.append("敌鬼行为变化：" + "；".join(override_text))
    rewards = level.get("rewards", [])
    if rewards:
        resource_names = {"soul_shards": "魂晶"}
        parts.append(
            "首通奖励："
            + "、".join(
                f"{resource_names.get(str(reward.get('resource', '奖励')), str(reward.get('resource', '奖励')))} +{reward.get('amount', 0)}"
                for reward in rewards
            )
        )
    unlocks = list(level.get("unlocks", []))
    if unlocks:
        unlock_names = {
            "normal": "普通难度",
            "hard": "困难难度",
            "nightmare": "噩梦难度",
        }
        parts.append(
            "通关解锁："
            + "、".join(unlock_names.get(str(item), str(item)) for item in unlocks)
        )
    has_difficulty_changes = bool(removed or added or encounters or overrides)
    if not has_difficulty_changes:
        parts.append("敌人、补给与行动规则使用本副本基础配置。")
    return "；".join(parts)


def prior_case_clue_summary(
    profile_payload: Mapping[str, Any],
    domain: Mapping[str, Any],
    registry: Any,
    max_cases: int = 2,
) -> str:
    """Summarize only prior case clues tied to rules required by this domain."""
    required_rules: dict[str, set[str]] = {}
    pending: list[Any] = list(domain.get("goals", []))
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            if value.get("type") in {"rule_discovered", "rule_countered"}:
                rule_id = str(value.get("rule_ref", ""))
                if rule_id:
                    required_rules.setdefault(rule_id, set()).add(str(value["type"]))
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    if not required_rules:
        return ""

    rule_descriptions: dict[str, str] = {}
    for entry in getattr(registry, "entries", {}).values():
        if entry.content_type != "ghosts":
            continue
        for rule in entry.data.get("rules", []):
            rule_id = str(rule.get("id", ""))
            if rule_id in required_rules:
                rule_descriptions.setdefault(
                    rule_id,
                    f"{entry.data.get('name', entry.data.get('id', rule_id))}："
                    f"{rule.get('description', rule_id)}",
                )

    cases = profile_payload.get("case_history", [])
    if not isinstance(cases, list):
        return ""

    def matching_rules(case: Mapping[str, Any]) -> list[tuple[str, set[str]]]:
        discovered = {str(rule_id) for rule_id in case.get("discovered_rules", [])}
        countered = {str(rule_id) for rule_id in case.get("countered_rules", [])}
        matches = []
        for rule_id, goal_types in required_rules.items():
            evidence_types = set()
            if "rule_discovered" in goal_types and rule_id in discovered:
                evidence_types.add("rule_discovered")
            if "rule_countered" in goal_types and rule_id in countered:
                evidence_types.add("rule_countered")
            if evidence_types:
                matches.append((rule_id, evidence_types))
        return matches

    matching_cases = [
        case
        for case in reversed(cases[-50:])
        if isinstance(case, Mapping)
        and matching_rules(case)
    ][:max(1, int(max_cases))]
    if not matching_cases:
        return ""

    lines = [
        "总部调出与本章目标相关的旧案线索（仅供参考，不会自动完成本局目标，仍需在本局重新完成）："
    ]
    for case in matching_cases:
        matched_rules = sorted(matching_rules(case))
        case_name = str(case.get("domain_name", case.get("domain_id", "旧案")))
        rule_lines = []
        for rule_id, evidence_types in matched_rules:
            evidence_label = (
                "发现并成功反制"
                if evidence_types == {"rule_discovered", "rule_countered"}
                else "发现"
                if "rule_discovered" in evidence_types
                else "成功反制"
            )
            rule_lines.append(
                f"{evidence_label} {rule_descriptions.get(rule_id, rule_id)}"
            )
        lines.append(f"- {case_name}曾{ '、'.join(rule_lines) }。")
        clues = [
            str(clue).strip()
            for clue in case.get("key_clues", [])
            if isinstance(clue, str) and clue.strip()
        ]
        lines.extend(f"  - {clue}" for clue in clues[:3])
    return "\n".join(lines)

def settle_profile(
    profile_payload: dict[str, Any],
    state: Mapping[str, Any],
    profile_id: str,
    domain: Mapping[str, Any],
    outcome: str,
    settlement_id: str,
    eligible: bool,
) -> dict[str, Any]:
    settled = profile_payload.setdefault("settled_runs", [])
    if settlement_id in settled:
        return {"duplicate": True, "completed": outcome == "completed", "first_clear": False, "rewards": []}

    domain_id = str(domain.get("id", ""))
    difficulty = str(state.get("difficulty") or "normal")
    completed_difficulties = profile_payload.get("completed_difficulties")
    if not isinstance(completed_difficulties, dict):
        completed_difficulties = {}
        profile_payload["completed_difficulties"] = completed_difficulties
    for completed_domain in profile_payload.get("completed_domains", []):
        completed_difficulties.setdefault(str(completed_domain), ["normal"])

    difficulty_clears = completed_difficulties.get(domain_id)
    if not isinstance(difficulty_clears, list):
        difficulty_clears = []
        completed_difficulties[domain_id] = difficulty_clears
    first_clear = outcome == "completed" and eligible and difficulty not in difficulty_clears
    if first_clear:
        difficulty_clears.append(difficulty)

    player = state.get("players", {}).get(profile_id, {})
    alive = int(player.get("hp", 0)) > 0 and player.get("alive", True)
    applied_relation_changes: dict[tuple[str, str], dict[str, int]] = {}
    if eligible:
        journal = profile_payload.setdefault("discovered_rules", [])
        for rule_id in player.get("discovered_rules", []):
            if rule_id not in journal:
                journal.append(rule_id)
        for rule_id in state.get("shared", {}).get("discovered_rules", []):
            if rule_id not in journal:
                journal.append(rule_id)
        clues = profile_payload.setdefault("legacy_clues", [])
        for flag, value in state.get("shared", {}).get("story_flags", {}).items():
            if value and str(flag).startswith("clue_") and flag not in clues:
                clues.append(str(flag))

        memories = profile_payload.setdefault("campaign_memories", [])
        relations = profile_payload.setdefault("npc_relations", {})
        pending_changes = state.get("shared", {}).get("pending_profile_changes", {}).get(profile_id, [])
        if outcome == "completed":
            for change in pending_changes:
                if change.get("type") != "npc_relation_change":
                    continue
                memory_id = str(change.get("memory_id", ""))
                if memory_id and memory_id in memories:
                    continue
                character_id = str(change.get("character_ref", ""))
                if not character_id:
                    continue
                relation_id = str(change.get("relation_id") or character_id)
                current_relation = int(
                    relations.get(relation_id, relations.get(character_id, 50))
                )
                next_relation = max(
                    0, min(100, current_relation + int(change.get("amount", 0)))
                )
                relations[relation_id] = next_relation
                applied_relation_changes[(relation_id, memory_id)] = {
                    "amount": next_relation - current_relation,
                    "value_before": current_relation,
                    "value_after": next_relation,
                }
                if memory_id:
                    memories.append(memory_id)
            clear_memory = f"case_completed:{domain_id}"
            if clear_memory not in memories:
                memories.append(clear_memory)

    new_captures: list[str] = []
    if outcome in {"completed", "retreated"} and alive and eligible:
        new_captures = list(state.get("captured_by_profile", {}).get(profile_id, []))
        if not new_captures and not state.get("party"):
            new_captures = list(state.get("captured_ghost_ids", []))
        owned = profile_payload.setdefault("owned_ghost_ids", [])
        refs = profile_payload.get("owned_ghost_refs")
        if not isinstance(refs, dict):
            refs = {}
            profile_payload["owned_ghost_refs"] = refs
        source_ref = {
            "pack_id": str(state.get("pack_id", "")),
            "pack_version": str(state.get("pack_version", "")),
        }
        for ghost_id in new_captures:
            if ghost_id not in owned:
                owned.append(ghost_id)
            if source_ref["pack_id"] and source_ref["pack_version"]:
                refs.setdefault(str(ghost_id), source_ref)

    rewards: list[dict[str, Any]] = []
    levels = domain.get("difficulty_levels") or {}
    level = levels.get(difficulty, {})
    if not levels and difficulty == "normal":
        level = {"rewards": [{"type": "resource_reward", "resource": "soul_shards", "amount": 1}], "unlocks": ["hard"]}
    if first_clear:
        rewards.extend(level.get("rewards", []))
        rewards.extend(
            {**reward, "type": "resource_reward"} if "type" not in reward else reward
            for reward in state.get("shared", {}).get("pending_rewards", [])
        )
        resources = profile_payload.setdefault("campaign_resources", {})
        unlocked = profile_payload.setdefault("unlocked_difficulties", {}).setdefault(domain["id"], ["normal"])
        for reward in rewards:
            reward_type = reward.get("type")
            if not isinstance(reward_type, str) or reward_type not in SUPPORTED_CAMPAIGN_REWARD_TYPES:
                raise ValueError(f"unsupported campaign reward {reward_type!r}")
            if reward_type == "resource_reward":
                resource = str(reward.get("resource", "soul_shards"))
                resources[resource] = int(resources.get(resource, 0)) + int(reward.get("amount", 0))
            elif reward_type == "unlock_difficulty":
                next_difficulty = str(reward.get("difficulty", ""))
                if next_difficulty and next_difficulty not in unlocked:
                    unlocked.append(next_difficulty)
        for next_difficulty in level.get("unlocks", []):
            if next_difficulty not in unlocked:
                unlocked.append(next_difficulty)

    for effect in state.get("shared", {}).get("pending_profile_effects", []):
        kind = effect.get("type")
        if not isinstance(kind, str) or kind not in SUPPORTED_PROFILE_EFFECT_TYPES:
            raise ValueError(f"unsupported profile effect {kind!r}")
        if not first_clear:
            continue
        if kind == "unlock_difficulty":
            unlocked = profile_payload.setdefault("unlocked_difficulties", {}).setdefault(domain["id"], ["normal"])
            value = str(effect.get("difficulty", ""))
            if value and value not in unlocked:
                unlocked.append(value)
        elif kind == "unlock_domain":
            values = profile_payload.setdefault("unlocked_domains", [])
            value = str(effect.get("domain_ref", ""))
            if value and value not in values:
                values.append(value)
        elif kind == "add_ghost_slot":
            profile_payload["max_ghost_slots"] = min(6, max(1, int(profile_payload.get("max_ghost_slots", 2)) + int(effect.get("amount", 1))))
        elif kind == "unlock_ability":
            values = profile_payload.setdefault("unlocked_abilities", [])
            value = str(effect.get("ability_ref", ""))
            if value and value not in values:
                values.append(value)

    if state.get("party"):
        run_deadlock_pairs = int(
            state.get("deadlock_pairs_by_profile", {}).get(profile_id, 0)
        )
    else:
        run_deadlock_pairs = int(state.get("deadlock_pairs", 0))
    profile_payload["deadlock_pairs"] = max(
        int(profile_payload.get("deadlock_pairs", 0)), run_deadlock_pairs
    )
    stored_deadlocked = profile_payload.setdefault("deadlocked_ghost_ids", [])
    if not isinstance(stored_deadlocked, list):
        raise ValueError("deadlocked_ghost_ids must be a list")
    for unit in state.get("ghost_units", []):
        ghost_id = str(unit.get("ghost_id", ""))
        if (
            unit.get("side") == "friendly"
            and str(unit.get("owner_profile_id", "")) == profile_id
            and unit.get("deadlocked")
            and ghost_id
            and ghost_id not in stored_deadlocked
        ):
            stored_deadlocked.append(ghost_id)
    owned = profile_payload.setdefault("owned_ghost_ids", [])
    if owned:
        from .recovery import lifespan_days

        profile_payload["lifespan_days"] = lifespan_days(
            len(owned), balance=0.5, deadlocked_pairs=int(profile_payload.get("deadlock_pairs", 0))
        )
    settled.append(settlement_id)
    history = profile_payload.setdefault("case_history", [])
    shared_state = state.get("shared", {})
    player_state = state.get("players", {}).get(profile_id, {})
    missing_goal_ids = set(missing_objectives(domain, state, profile_id))
    route = state.get("route", {})
    route_nodes = route.get("node_ids", [])
    route_index = min(max(0, int(route.get("node_index", 0))), max(0, len(route_nodes) - 1))
    skipped_node_ids = {str(item) for item in route.get("skipped_node_ids", [])}
    visited_ids = {
        str(node_id)
        for node_id in route_nodes[: route_index + 1]
        if str(node_id) not in skipped_node_ids
    }
    visited_nodes = [
        str(node.get("name", node.get("id", "")))
        for node in domain.get("nodes", [])
        if str(node.get("id", "")) in visited_ids
    ]
    completed_objectives = [
        {"id": str(goal.get("id", "")), "description": str(goal.get("description", ""))}
        for goal in domain.get("goals", [])
        if goal.get("required", True) and str(goal.get("id", "")) not in missing_goal_ids
    ]
    relation_changes = []
    for change in shared_state.get("pending_profile_changes", {}).get(profile_id, []):
        if change.get("type") != "npc_relation_change":
            continue
        character_id = str(change.get("character_ref", ""))
        relation_id = str(change.get("relation_id", character_id))
        memory_id = str(change.get("memory_id", ""))
        applied_change = applied_relation_changes.get((relation_id, memory_id))
        relation_record = {
            "character_id": character_id,
            "relation_id": relation_id,
            "amount": (
                applied_change["amount"]
                if applied_change is not None
                else int(change.get("amount", 0))
            ),
            "requested_amount": int(change.get("amount", 0)),
            "memory_id": memory_id,
            "applied": applied_change is not None,
        }
        if applied_change is not None:
            relation_record["value_before"] = applied_change["value_before"]
            relation_record["value_after"] = applied_change["value_after"]
        relation_changes.append(relation_record)
    investigation_records = list(shared_state.get("investigation_choice_records", []))
    dialogue_records = list(shared_state.get("dialogue_choice_records", []))
    if state.get("party"):
        countered_rules = list(
            shared_state.get("rule_counteractions_by_profile", {}).get(profile_id, [])
        )
    else:
        countered_rules = list(shared_state.get("rule_counteractions", {}).keys())
    memories = profile_payload.setdefault("campaign_memories", [])
    for record in dialogue_records:
        if not isinstance(record, Mapping):
            continue
        choice_owner = str(record.get("profile_id", ""))
        if not choice_owner and not state.get("party"):
            choice_owner = profile_id
        if choice_owner != profile_id:
            continue
        character_id = str(record.get("character_id", ""))
        node_id = str(record.get("node_id", ""))
        choice_id = str(record.get("choice_id", ""))
        if not character_id or not node_id or not choice_id:
            continue
        memory_prefix = (
            f"dialogue_choice:{state.get('pack_id', '')}:"
            f"{character_id}:{node_id}"
        )
        for memory_id in (memory_prefix, f"{memory_prefix}:{choice_id}"):
            if memory_id not in memories:
                memories.append(memory_id)
    case_story = completion_record(domain) if outcome == "completed" else None
    case_ending = None
    case_epilogue = None
    if case_story:
        if domain.get("unlock", {}).get("optional", False):
            case_epilogue = case_story
        else:
            case_ending = case_story
    history.append(
        {
            "settlement_id": settlement_id,
            "mode": "party" if state.get("party") else "solo",
            "game_date": today(profile_payload),
            "domain_id": domain_id,
            "domain_name": str(domain.get("name", domain_id)),
            "pack_id": str(state.get("pack_id", "")),
            "pack_version": str(state.get("pack_version", "")),
            "difficulty": difficulty,
            "outcome": outcome,
            "party_members": [str(item.get("user_id", member_id)) for member_id, item in state.get("players", {}).items()],
            "visited_nodes": visited_nodes,
            "completed_objectives": completed_objectives,
            "actions_taken": int(player_state.get("actions_taken", 0)),
            "days_rested": int(state.get("days_rested", 0)),
            "discovered_rules": list(player_state.get("discovered_rules", [])),
            "countered_rules": countered_rules,
            "investigation_choices": list(shared_state.get("investigation_choices", {}).keys()),
            "dialogue_choices": dict(shared_state.get("dialogue_choices", {})),
            "investigation_choice_records": investigation_records,
            "dialogue_choice_records": dialogue_records,
            "ending": case_ending,
            "epilogue": case_epilogue,
            "key_clues": [
                str(item.get("text", ""))
                for item in shared_state.get("clues_found", [])[-20:]
                if isinstance(item, Mapping) and item.get("text")
            ],
            "npc_relation_changes": relation_changes,
            "story_flags": {
                str(flag): value
                for flag, value in shared_state.get("story_flags", {}).items()
                if value and str(flag).startswith("clue_")
            },
        }
    )
    del history[:-50]
    progress = apply_completion(profile_payload, domain, outcome if eligible else "ineligible")
    profile_payload["last_run_result"] = {
        "settlement_id": settlement_id,
        "outcome": outcome,
        "difficulty": difficulty,
        "eligible": eligible,
        "first_clear": first_clear,
        "captured_ghost_ids": new_captures,
        "rewards": list(rewards) if first_clear else [],
        "unlocked_domains": progress["unlocked_domains"],
        "ending": progress.get("ending"),
        "epilogue": progress.get("epilogue"),
    }
    return {
        "duplicate": False,
        "completed": outcome == "completed",
        "eligible": eligible,
        "first_clear": first_clear,
        "rewards": rewards,
        "captures": new_captures,
        "relation_changes": relation_changes,
        "unlocked_domains": progress["unlocked_domains"],
        "ending": progress["ending"],
        "epilogue": progress.get("epilogue"),
    }

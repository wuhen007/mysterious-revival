from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from ..content_registry import ContentRegistry
from ..engine.campaign import difficulty_summary
from ..engine.progression import domain_available
from .build_info import plugin_version


def _potential_clue_flags(
    registry: ContentRegistry, domain_entry: Any
) -> set[str]:
    """Collect clue flags a completed domain could persist to a profile."""
    clue_flags: set[str] = set()
    for entry in registry.entries.values():
        if (
            entry.content_type != "stories"
            or entry.pack_id != domain_entry.pack_id
            or entry.version != domain_entry.version
            or str(entry.data.get("domain_ref", ""))
            != str(domain_entry.data.get("id", ""))
        ):
            continue
        pending = [entry.data]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if (
                    value.get("type") == "set_story_flag"
                    and str(value.get("flag", "")).startswith("clue_")
                    and value.get("value", True) is True
                ):
                    clue_flags.add(str(value["flag"]))
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    return clue_flags


def _mainline_unlock_path(
    registry: ContentRegistry, latest_domains: dict[str, Any]
) -> dict[str, Any]:
    """Simulate fresh-profile unlocks using the same progression predicate."""
    pending = {
        domain_id: entry
        for domain_id, entry in latest_domains.items()
        if not entry.data.get("unlock", {}).get("optional", False)
    }
    profile: dict[str, Any] = {
        "completed_domains": [],
        "unlocked_domains": [],
        "legacy_clues": [],
    }
    reachable: list[str] = []

    while pending:
        available = [
            entry
            for entry in pending.values()
            if domain_available(profile, entry.data)
        ]
        if not available:
            break
        available.sort(
            key=lambda entry: (
                int(entry.data.get("chapter", 999)),
                str(entry.data.get("id", "")),
            )
        )
        entry = available[0]
        domain_id = str(entry.data["id"])
        reachable.append(domain_id)
        profile["completed_domains"].append(domain_id)
        profile["unlocked_domains"].extend(
            domain
            for domain in entry.data.get("unlock", {}).get("unlocks", [])
            if domain not in profile["unlocked_domains"]
        )
        profile["legacy_clues"].extend(
            clue
            for clue in sorted(_potential_clue_flags(registry, entry))
            if clue not in profile["legacy_clues"]
        )
        pending.pop(domain_id)

    return {
        "reachable_mainline_count": len(reachable),
        "reachable_mainline_domains": reachable,
        "unreachable_mainline_domains": sorted(pending),
    }


def _three_point_coverage(registry: ContentRegistry) -> dict[str, Any]:
    """Summarize and gate the planned 3.0 content minimums.

    Args:
        registry: Loaded registry containing validated versioned content.

    Returns:
        Machine-readable counts and any missing 3.0 coverage requirements.
    """
    latest_domains: dict[str, Any] = {}
    latest_events: dict[tuple[str, str], Any] = {}
    latest_characters: dict[tuple[str, str], Any] = {}
    for entry in registry.entries.values():
        object_id = str(entry.data.get("id", ""))
        if entry.content_type == "domains":
            current = latest_domains.get(object_id)
            if current is None or registry._version_key(
                entry.version
            ) > registry._version_key(current.version):
                latest_domains[object_id] = entry
        elif entry.content_type == "events":
            event_key = (entry.pack_id, object_id)
            current = latest_events.get(event_key)
            if current is None or registry._version_key(
                entry.version
            ) > registry._version_key(current.version):
                latest_events[event_key] = entry
        elif entry.content_type == "characters":
            character_key = (entry.pack_id, object_id)
            current = latest_characters.get(character_key)
            if current is None or registry._version_key(
                entry.version
            ) > registry._version_key(current.version):
                latest_characters[character_key] = entry

    domain_types = {
        domain_id: bool(entry.data.get("unlock", {}).get("optional", False))
        for domain_id, entry in latest_domains.items()
    }
    difficulty_summary_count = 0
    missing_difficulty_summaries: list[str] = []
    difficulty_summary_domains: dict[str, list[str]] = {}
    missing_difficulty_settlement_thresholds: list[str] = []
    for domain_id, entry in latest_domains.items():
        levels = entry.data.get("difficulty_levels", {})
        if not isinstance(levels, dict):
            missing_difficulty_summaries.append(
                f"{domain_id}:invalid_difficulty_levels"
            )
            continue
        difficulty_ids = sorted(str(level_id) for level_id in levels) or ["normal"]
        covered_levels = []
        for difficulty_id in difficulty_ids:
            level = levels.get(difficulty_id, {})
            try:
                summary = difficulty_summary(
                    entry.data,
                    difficulty_id,
                    registry,
                    entry.pack_id,
                    entry.version,
                )
            except (AttributeError, KeyError, TypeError, ValueError):
                summary = ""
            if isinstance(summary, str) and summary.strip():
                covered_levels.append(difficulty_id)
                difficulty_summary_count += 1
                if "party" in entry.data.get("supported_modes", []):
                    minimum_party_actions = (
                        int(level.get("minimum_party_actions", 2))
                        if isinstance(level, dict)
                        else 2
                    )
                    required_threshold = (
                        "团队个人结算资格：每名队员至少完成 "
                        f"{minimum_party_actions} 次行动"
                    )
                    if required_threshold not in summary:
                        missing_difficulty_settlement_thresholds.append(
                            f"{domain_id}:{difficulty_id}"
                        )
            else:
                missing_difficulty_summaries.append(
                    f"{domain_id}:{difficulty_id}"
                )
        difficulty_summary_domains[domain_id] = covered_levels
    covered_domains: list[str] = []
    missing_investigation_domains: list[str] = []
    investigation_scene_count = 0
    dual_approach_scene_count = 0
    for domain_id, domain_entry in latest_domains.items():
        scenes = []
        for story in registry.entries.values():
            if (
                story.content_type == "stories"
                and story.pack_id == domain_entry.pack_id
                and story.version == domain_entry.version
                and str(story.data.get("domain_ref", "")) == domain_id
            ):
                scenes.extend(story.data.get("investigation_scenes", []))
        investigation_scene_count += len(scenes)
        dual_scenes = [
            scene
            for scene in scenes
            if isinstance(scene, dict)
            and isinstance(scene.get("approaches"), list)
            and len(scene["approaches"]) >= 2
        ]
        dual_approach_scene_count += len(dual_scenes)
        if dual_scenes:
            covered_domains.append(domain_id)
        else:
            missing_investigation_domains.append(domain_id)

    relation_characters = []
    for (pack_id, character_id), entry in latest_characters.items():
        changes_relation = any(
            effect.get("type") == "npc_relation_change"
            for dialogue in entry.data.get("dialogue_nodes", [])
            if isinstance(dialogue, dict)
            for choice in dialogue.get("choices", [])
            if isinstance(choice, dict)
            for effect in choice.get("effects", [])
            if isinstance(effect, dict)
        )
        if changes_relation:
            relation_characters.append(f"{pack_id}:{character_id}")

    event_count = len(latest_events)
    mainline_count = sum(not optional for optional in domain_types.values())
    optional_count = sum(domain_types.values())
    campaign_path = _mainline_unlock_path(registry, latest_domains)
    requirements = {
        "mainline_domains": mainline_count >= 15,
        "optional_domains": optional_count >= 11,
        "mainline_unlock_path": not campaign_path["unreachable_mainline_domains"],
        "latest_domains_with_dual_investigation": (
            len(covered_domains) == len(latest_domains) and len(latest_domains) >= 26
        ),
        "event_cards": event_count >= 14,
        "relationship_characters": len(relation_characters) >= 11,
        "difficulty_summaries": not missing_difficulty_summaries
        and difficulty_summary_count > 0,
        "difficulty_settlement_thresholds": not missing_difficulty_settlement_thresholds,
    }
    return {
        "ready": all(requirements.values()),
        "requirements": requirements,
        "latest_domain_count": len(latest_domains),
        "mainline_domain_count": mainline_count,
        "optional_domain_count": optional_count,
        **campaign_path,
        "domains_with_dual_investigation": len(covered_domains),
        "missing_investigation_domains": sorted(missing_investigation_domains),
        "investigation_scene_count": investigation_scene_count,
        "dual_approach_scene_count": dual_approach_scene_count,
        "event_card_count": event_count,
        "latest_event_ids": sorted(
            str(entry.data.get("id", "")) for entry in latest_events.values()
        ),
        "latest_event_choices": {
            str(entry.data.get("id", "")): sorted(
                str(choice.get("id", ""))
                for choice in entry.data.get("choices", [])
                if isinstance(choice, dict) and choice.get("id")
            )
            for entry in latest_events.values()
        },
        "relationship_character_count": len(relation_characters),
        "relationship_characters": sorted(relation_characters),
        "difficulty_summary_count": difficulty_summary_count,
        "difficulty_summary_domains": difficulty_summary_domains,
        "missing_difficulty_summaries": sorted(missing_difficulty_summaries),
        "missing_difficulty_settlement_thresholds": sorted(
            missing_difficulty_settlement_thresholds
        ),
    }


def main() -> int:
    plugin_root = Path(__file__).resolve().parents[1]
    packs_root = plugin_root / "content" / "packs"
    registry = ContentRegistry(packs_root)
    issues = registry.load()
    if issues:
        for issue in issues:
            print(issue, file=sys.stderr)
        return 1
    coverage = _three_point_coverage(registry)
    print(
        json.dumps(
            {
                "plugin_version": plugin_version(plugin_root),
                "3_0_coverage": coverage,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    if not coverage["ready"]:
        return 1
    print(f"Content packs valid: {len(registry.manifests)} pack version(s), {len(registry.entries)} object(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .engine.models import ContentEntry, ValidationIssue
from .engine.content_contracts import (
    SUPPORTED_CAMPAIGN_REWARD_TYPES,
    SUPPORTED_EVENT_EFFECT_TYPES,
    SUPPORTED_EVENT_CONDITION_TYPES,
    SUPPORTED_GHOST_BEHAVIOR_KINDS,
    SUPPORTED_GHOST_BEHAVIOR_FIELDS,
    SUPPORTED_GHOST_SKILL_TYPES,
    SUPPORTED_ITEM_EFFECT_TYPES,
    SUPPORTED_BEHAVIOR_DISTANCE_VALUES,
    SUPPORTED_BEHAVIOR_LIGHT_STATUS_VALUES,
    SUPPORTED_BEHAVIOR_TARGET_STRATEGIES,
    SUPPORTED_STORY_CONDITION_TYPES,
    SUPPORTED_STORY_EFFECT_TYPES,
)

_CONTENT_TYPES: dict[str, dict[str, type | tuple[type, ...]]] = {
    "domains": {
        "chapter": int,
        "supported_modes": list,
        "party_size": dict,
        "mission_kit": list,
        "nodes": list,
        "goals": list,
        "encounters": list,
    },
    "ghosts": {
        "stats": dict,
        "capture_threshold": (int, float),
        "capture_difficulty": (int, float),
        "base_loyalty": (int, float),
        "starter_weight": (int, float),
        "skills": list,
        "rules": list,
        "behavior": dict,
    },
    "items": {"target_types": list, "uses": int, "effects": list},
    "characters": {
        "domain_ref": str,
        "location_ref": str,
        "dialogue_nodes": list,
    },
    "stories": {"domain_ref": str, "trigger": dict, "nodes": list},
    "events": {"text": str, "weight": (int, float), "conditions": list, "choices": list},
}

_COMMON_FIELDS = ("id", "schema_version", "name", "description")
_REFERENCE_FIELDS = {
    "domain_ref": "domains",
    "ghost_ref": "ghosts",
    "item_ref": "items",
    "character_ref": "characters",
    "story_ref": "stories",
}
# 不指向内容包对象、仅作为字符串标识保存的引用（如传承能力 id）。
_OPAQUE_REF_FIELDS = {"ability_ref"}

class ContentRegistry:
    """Loads immutable versioned JSON packs and exposes only fully valid packs."""

    def __init__(self, packs_root: Path):
        self.packs_root = Path(packs_root)
        self.entries: dict[tuple[str, str, str, str], ContentEntry] = {}
        self.manifests: dict[tuple[str, str], dict[str, Any]] = {}
        self._entry_paths: dict[tuple[str, str, str, str], Path] = {}
        self.issues: list[ValidationIssue] = []

    def load(self) -> list[ValidationIssue]:
        self.entries.clear()
        self.manifests.clear()
        self._entry_paths.clear()
        self.issues.clear()
        if not self.packs_root.is_dir():
            self._issue(self.packs_root, "$", "content pack directory does not exist")
            return self.issues

        seen_pack_versions: set[tuple[str, str]] = set()
        for pack_dir in sorted(path for path in self.packs_root.iterdir() if path.is_dir()):
            for version_dir in sorted(path for path in pack_dir.iterdir() if path.is_dir()):
                self._load_pack(pack_dir, version_dir, seen_pack_versions)
        domains = [
            (self._entry_paths[key], entry.data)
            for key, entry in self.entries.items()
            if entry.content_type == "domains"
        ]
        self._validate_global_ids()
        self._validate_memory_references()
        self._validate_story_flag_references()
        self._validate_campaign_links(domains)
        return list(self.issues)

    def find_domain(self, name_or_id: str) -> ContentEntry | None:
        needle = name_or_id.strip().casefold()
        matches: list[ContentEntry] = []
        for (content_type, _pack_id, _version, _object_id), entry in self.entries.items():
            if content_type != "domains":
                continue
            aliases = entry.data.get("aliases", [])
            candidates = [entry.data.get("id", ""), entry.data.get("name", ""), *aliases]
            if any(str(candidate).casefold() == needle for candidate in candidates):
                matches.append(entry)
        return max(matches, key=lambda entry: self._version_key(entry.version), default=None)

    @staticmethod
    def _version_key(version: str) -> tuple[int, ...]:
        try:
            return tuple(int(part) for part in version.lstrip("v").split("."))
        except ValueError:
            return (0,)

    def get(
        self, content_type: str, object_id: str, pack_id: str, version: str
    ) -> ContentEntry | None:
        return self.entries.get((content_type, pack_id, version, object_id))

    def get_manifest(self, pack_id: str, version: str) -> dict[str, Any] | None:
        return self.manifests.get((pack_id, version))

    def list_entries(self, content_type: str, pack_id: str, version: str) -> list[ContentEntry]:
        return [
            entry
            for (kind, entry_pack, entry_version, _object_id), entry in self.entries.items()
            if kind == content_type and entry_pack == pack_id and entry_version == version
        ]

    def find_entry(self, content_type: str, name_or_id: str, pack_id: str, version: str) -> ContentEntry | None:
        needle = name_or_id.strip().casefold()
        for (kind, entry_pack, entry_version, _object_id), entry in self.entries.items():
            if (
                kind == content_type
                and entry_pack == pack_id
                and entry_version == version
                and (entry.data.get("id", "").casefold() == needle or entry.data.get("name", "").casefold() == needle)
            ):
                return entry
        return None

    def _load_pack(
        self,
        pack_dir: Path,
        version_dir: Path,
        seen_pack_versions: set[tuple[str, str]],
    ) -> None:
        first_issue = len(self.issues)
        manifest_path = version_dir / "manifest.json"
        manifest = self._read_json(manifest_path)
        if manifest is None:
            return
        if not isinstance(manifest, dict):
            self._issue(manifest_path, "$", "manifest must be a JSON object")
            return
        self._validate_finite_numbers(manifest, manifest_path, "$")
        for field in ("pack_id", "version", "requires_engine_version"):
            if not isinstance(manifest.get(field), str) or not manifest[field].strip():
                self._issue(manifest_path, f"$.{field}", "required non-empty string")
        if manifest.get("pack_id") != pack_dir.name:
            self._issue(manifest_path, "$.pack_id", "must match the pack directory name")
        if manifest.get("version") != version_dir.name:
            self._issue(manifest_path, "$.version", "must match the version directory name")
        pack_id = manifest.get("pack_id")
        version = manifest.get("version")
        if not isinstance(pack_id, str) or not isinstance(version, str):
            return
        pack_key = (pack_id, version)
        if pack_key in seen_pack_versions:
            self._issue(manifest_path, "$", f"duplicate pack version {pack_id}@{version}")
        seen_pack_versions.add(pack_key)

        starter_pool = manifest.get("starter_ghost_pool", [])
        if not isinstance(starter_pool, list):
            self._issue(manifest_path, "$.starter_ghost_pool", "expected array")
            starter_pool = []
        for index, starter in enumerate(starter_pool):
            starter_path = f"$.starter_ghost_pool[{index}]"
            if not isinstance(starter, dict):
                self._issue(manifest_path, starter_path, "expected object")
                continue
            if not isinstance(starter.get("ghost_ref"), str) or not starter["ghost_ref"]:
                self._issue(manifest_path, f"{starter_path}.ghost_ref", "required non-empty string")
            weight = starter.get("weight", 1)
            if not isinstance(weight, (int, float)) or isinstance(weight, bool) or weight <= 0:
                self._issue(manifest_path, f"{starter_path}.weight", "expected positive number")

        objects: dict[str, list[tuple[Path, dict[str, Any]]]] = {
            content_type: [] for content_type in _CONTENT_TYPES
        }
        ids: dict[str, set[str]] = {content_type: set() for content_type in _CONTENT_TYPES}
        for content_type in _CONTENT_TYPES:
            type_dir = version_dir / content_type
            if not type_dir.exists():
                continue
            if not type_dir.is_dir():
                self._issue(type_dir, "$", "content type path must be a directory")
                continue
            for file_path in sorted(type_dir.glob("*.json")):
                data = self._read_json(file_path)
                if not isinstance(data, dict):
                    if data is not None:
                        self._issue(file_path, "$", "content object must be a JSON object")
                    continue
                self._validate_finite_numbers(data, file_path, "$")
                self._validate_object(content_type, data, file_path)
                object_id = data.get("id")
                if isinstance(object_id, str) and object_id:
                    if object_id in ids[content_type]:
                        self._issue(file_path, "$.id", f"duplicate {content_type} id {object_id!r}")
                    ids[content_type].add(object_id)
                objects[content_type].append((file_path, data))

        for index, starter in enumerate(starter_pool):
            if isinstance(starter, dict) and isinstance(starter.get("ghost_ref"), str) and starter["ghost_ref"] not in ids["ghosts"]:
                    self._issue(
                        manifest_path,
                        f"$.starter_ghost_pool[{index}].ghost_ref",
                        f"reference {starter['ghost_ref']!r} does not exist in this pack version",
                    )

        nested_ids = self._collect_nested_ids(objects)
        self._validate_references(objects, ids, nested_ids)
        if len(self.issues) != first_issue:
            return

        self.manifests[pack_key] = manifest
        for content_type, entries in objects.items():
            for _file_path, data in entries:
                entry = ContentEntry(content_type, pack_id, version, data)
                entry_key = (content_type, pack_id, version, data["id"])
                self.entries[entry_key] = entry
                self._entry_paths[entry_key] = _file_path

    def _validate_object(self, content_type: str, data: dict[str, Any], path: Path) -> None:
        required = {field: str for field in _COMMON_FIELDS}
        required["schema_version"] = int
        required.update(_CONTENT_TYPES[content_type])
        for field, expected in required.items():
            value = data.get(field)
            if field not in data:
                self._issue(path, f"$.{field}", "required field is missing")
            elif not self._matches(value, expected):
                expected_name = (
                    "number" if expected == (int, float) else self._type_name(expected)
                )
                self._issue(path, f"$.{field}", f"expected {expected_name}")
        schema_version = data.get("schema_version")
        if isinstance(schema_version, int) and not isinstance(schema_version, bool) and schema_version < 1:
            self._issue(path, "$.schema_version", "must be a positive integer")
        if content_type == "ghosts":
            skills = data.get("skills", [])
            if isinstance(skills, list):
                for index, skill in enumerate(skills):
                    if not isinstance(skill, dict):
                        continue
                    skill_type = skill.get("type", "attack")
                    if not isinstance(skill_type, str) or skill_type not in SUPPORTED_GHOST_SKILL_TYPES:
                        self._issue(
                            path,
                            f"$.skills[{index}].type",
                            f"unsupported ghost skill type {skill_type!r}",
                        )
            self._validate_behavior_fields(
                data.get("behavior", {}), "$.behavior", path, require_kind=True
            )
            stats = data.get("stats", {})
            if isinstance(stats, dict):
                stat_minimums = {"hp": 1, "attack": 1, "defense": 0, "speed": 0}
                for stat, minimum in stat_minimums.items():
                    value = stats.get(stat)
                    stat_path = f"$.stats.{stat}"
                    if stat not in stats:
                        self._issue(path, stat_path, "required field is missing")
                    elif isinstance(value, bool) or not isinstance(value, int):
                        self._issue(path, stat_path, "expected integer")
                    elif value < minimum:
                        self._issue(path, stat_path, f"must be at least {minimum}")

            rules = data.get("rules", [])
            if isinstance(rules, list):
                for index, rule in enumerate(rules):
                    if not isinstance(rule, dict):
                        continue
                    rule_path = f"$.rules[{index}]"
                    clues = rule.get("clues")
                    if not isinstance(clues, list) or not clues or any(
                        not isinstance(clue, str) or not clue.strip() for clue in clues
                    ):
                        self._issue(path, f"{rule_path}.clues", "expected non-empty array of strings")
                    elif "reveal_after" in rule:
                        reveal_after = rule["reveal_after"]
                        if isinstance(reveal_after, bool) or not isinstance(reveal_after, int):
                            self._issue(path, f"{rule_path}.reveal_after", "expected integer")
                        elif reveal_after < 1 or reveal_after > len(clues):
                            self._issue(path, f"{rule_path}.reveal_after", "must be within the clue count")
                    if not isinstance(rule.get("counter_method"), str) or not rule["counter_method"].strip():
                        self._issue(path, f"{rule_path}.counter_method", "required non-empty string")
                    counteractions = rule.get("counteractions", [])
                    if not isinstance(counteractions, list):
                        self._issue(path, f"{rule_path}.counteractions", "expected array")
                    else:
                        for counter_index, counteraction in enumerate(counteractions):
                            if not isinstance(counteraction, str) or not counteraction.strip():
                                self._issue(
                                    path,
                                    f"{rule_path}.counteractions[{counter_index}]",
                                    "expected non-empty string",
                                )
                    if "discovery_san_cost" in rule:
                        cost = rule["discovery_san_cost"]
                        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
                            self._issue(path, f"{rule_path}.discovery_san_cost", "expected non-negative integer")
                    if "story_flag_on_counteraction" in rule and (
                        not isinstance(rule["story_flag_on_counteraction"], str)
                        or not rule["story_flag_on_counteraction"].strip()
                    ):
                        self._issue(path, f"{rule_path}.story_flag_on_counteraction", "expected non-empty string")

            if isinstance(skills, list):
                for index, skill in enumerate(skills):
                    if not isinstance(skill, dict):
                        continue
                    skill_path = f"$.skills[{index}]"
                    if not isinstance(skill.get("name"), str) or not skill["name"].strip():
                        self._issue(path, f"{skill_path}.name", "required non-empty string")
                    power = skill.get("power")
                    if power is None:
                        self._issue(path, f"{skill_path}.power", "required number")
                    elif isinstance(power, bool) or not isinstance(power, (int, float)):
                        self._issue(path, f"{skill_path}.power", "expected number")
                    elif power <= 0:
                        self._issue(path, f"{skill_path}.power", "must be positive")
                    for numeric in ("cooldown_turns", "recovery_cost"):
                        if numeric not in skill:
                            continue
                        value = skill[numeric]
                        if isinstance(value, bool) or not isinstance(value, int):
                            self._issue(path, f"{skill_path}.{numeric}", "expected integer")
                        elif value < 0:
                            self._issue(path, f"{skill_path}.{numeric}", "must be non-negative")
        if content_type == "characters":
            for index, dialogue in enumerate(data.get("dialogue_nodes", [])):
                if not isinstance(dialogue, dict):
                    continue
                dialogue_path = f"$.dialogue_nodes[{index}]"
                if not isinstance(dialogue.get("text"), str) or not dialogue.get("text"):
                    self._issue(path, f"{dialogue_path}.text", "required non-empty string")
                choices = dialogue.get("choices", [])
                if not isinstance(choices, list):
                    self._issue(path, f"{dialogue_path}.choices", "expected array")
                    continue
                seen_choices: set[str] = set()
                for choice_index, choice in enumerate(choices):
                    choice_path = f"{dialogue_path}.choices[{choice_index}]"
                    if not isinstance(choice, dict):
                        self._issue(path, choice_path, "expected object")
                        continue
                    choice_id = choice.get("id")
                    if not isinstance(choice_id, str) or not choice_id:
                        self._issue(path, f"{choice_path}.id", "required non-empty string")
                    elif choice_id in seen_choices:
                        self._issue(path, f"{choice_path}.id", f"duplicate choice id {choice_id!r}")
                    else:
                        seen_choices.add(choice_id)
                    if not isinstance(choice.get("label"), str) or not choice.get("label"):
                        self._issue(path, f"{choice_path}.label", "required non-empty string")
        if content_type == "stories":
            trigger = data.get("trigger", {})
            if not isinstance(trigger, dict) or not isinstance(trigger.get("conditions", []), list):
                self._issue(path, "$.trigger.conditions", "expected array")
            for index, node in enumerate(data.get("nodes", [])):
                if not isinstance(node, dict):
                    continue
                node_path = f"$.nodes[{index}]"
                if "location_ref" in node and (not isinstance(node.get("location_ref"), str) or not node.get("location_ref")):
                    self._issue(path, f"{node_path}.location_ref", "expected non-empty location reference")
                if not isinstance(node.get("text"), str) or not node.get("text"):
                    self._issue(path, f"{node_path}.text", "required non-empty string")
            scenes = data.get("investigation_scenes", [])
            if not isinstance(scenes, list):
                self._issue(path, "$.investigation_scenes", "expected array")
            else:
                for scene_index, scene in enumerate(scenes):
                    scene_path = f"$.investigation_scenes[{scene_index}]"
                    if not isinstance(scene, dict):
                        self._issue(path, scene_path, "expected object")
                        continue
                    for field in ("id", "location_ref", "title", "text"):
                        if not isinstance(scene.get(field), str) or not scene[field].strip():
                            self._issue(path, f"{scene_path}.{field}", "required non-empty string")
                    approaches = scene.get("approaches", [])
                    if not isinstance(approaches, list) or not approaches:
                        self._issue(path, f"{scene_path}.approaches", "expected non-empty array")
                        continue
                    seen_approaches: set[str] = set()
                    for approach_index, approach in enumerate(approaches):
                        approach_path = f"{scene_path}.approaches[{approach_index}]"
                        if not isinstance(approach, dict):
                            self._issue(path, approach_path, "expected object")
                            continue
                        approach_id = approach.get("id")
                        if not isinstance(approach_id, str) or not approach_id.strip():
                            self._issue(path, f"{approach_path}.id", "required non-empty string")
                        elif approach_id in seen_approaches:
                            self._issue(path, f"{approach_path}.id", f"duplicate approach id {approach_id!r}")
                        else:
                            seen_approaches.add(approach_id)
                        if not isinstance(approach.get("label"), str) or not approach["label"].strip():
                            self._issue(path, f"{approach_path}.label", "required non-empty string")
                        if not isinstance(approach.get("result_text"), str) or not approach["result_text"].strip():
                            self._issue(path, f"{approach_path}.result_text", "required non-empty string")
                        cost = approach.get("cost", 1)
                        if isinstance(cost, bool) or not isinstance(cost, int) or not 1 <= cost <= 10:
                            self._issue(path, f"{approach_path}.cost", "expected integer from 1 to 10")
        if content_type == "events":
            weight = data.get("weight")
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight <= 0:
                self._issue(path, "$.weight", "expected positive number")
            if "once_per_campaign" in data and not isinstance(data["once_per_campaign"], bool):
                self._issue(path, "$.once_per_campaign", "expected boolean")
            if "cooldown_days" in data:
                cooldown = data["cooldown_days"]
                if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0:
                    self._issue(path, "$.cooldown_days", "expected non-negative integer")
            choices = data.get("choices", [])
            if not isinstance(choices, list) or len(choices) < 2:
                self._issue(path, "$.choices", "expected at least two choices")
            else:
                seen_choices: set[str] = set()
                for choice_index, choice in enumerate(choices):
                    choice_path = f"$.choices[{choice_index}]"
                    if not isinstance(choice, dict):
                        self._issue(path, choice_path, "expected object")
                        continue
                    choice_id = choice.get("id")
                    if not isinstance(choice_id, str) or not choice_id.strip():
                        self._issue(path, f"{choice_path}.id", "required non-empty string")
                    elif choice_id in seen_choices:
                        self._issue(path, f"{choice_path}.id", f"duplicate choice id {choice_id!r}")
                    else:
                        seen_choices.add(choice_id)
                    for field in ("label", "result_text"):
                        if not isinstance(choice.get(field), str) or not choice[field].strip():
                            self._issue(path, f"{choice_path}.{field}", "required non-empty string")
                    effects = choice.get("effects", [])
                    if not isinstance(effects, list):
                        self._issue(path, f"{choice_path}.effects", "expected array")
                    elif not effects:
                        self._issue(
                            path,
                            f"{choice_path}.effects",
                            "expected at least one effect",
                        )
                    cost = choice.get("cost", 1)
                    if isinstance(cost, bool) or not isinstance(cost, int) or not 1 <= cost <= 10:
                        self._issue(path, f"{choice_path}.cost", "expected integer from 1 to 10")
        if content_type == "domains":
            modes = data.get("supported_modes")
            if isinstance(modes, list):
                for index, mode in enumerate(modes):
                    if mode not in {"solo", "party"}:
                        self._issue(path, f"$.supported_modes[{index}]", "expected 'solo' or 'party'")
            levels = data.get("difficulty_levels", {})
            if not isinstance(levels, dict):
                self._issue(path, "$.difficulty_levels", "expected object")
            else:
                for difficulty, config in levels.items():
                    if not isinstance(config, dict):
                        self._issue(path, f"$.difficulty_levels.{difficulty}", "expected object")
                        continue
                    if "unlocked_by_default" in config and not isinstance(config["unlocked_by_default"], bool):
                        self._issue(path, f"$.difficulty_levels.{difficulty}.unlocked_by_default", "expected boolean")
                    if "minimum_party_actions" in config and (not isinstance(config["minimum_party_actions"], int) or config["minimum_party_actions"] < 0):
                        self._issue(path, f"$.difficulty_levels.{difficulty}.minimum_party_actions", "expected non-negative integer")
                    if "rewards" in config and not isinstance(config["rewards"], list):
                        self._issue(path, f"$.difficulty_levels.{difficulty}.rewards", "expected array")
            unlock = data.get("unlock", {})
            if not isinstance(unlock, dict):
                self._issue(path, "$.unlock", "expected object")
            else:
                if "optional" in unlock and not isinstance(unlock["optional"], bool):
                    self._issue(path, "$.unlock.optional", "expected boolean")
                clues_required = unlock.get("requires_clues")
                if clues_required is not None and (
                    isinstance(clues_required, bool)
                    or not isinstance(clues_required, int)
                    or clues_required < 0
                ):
                    self._issue(path, "$.unlock.requires_clues", "expected non-negative integer")
                for field in ("requires_completed", "unlocks"):
                    values = unlock.get(field, [])
                    if not isinstance(values, list):
                        self._issue(path, f"$.unlock.{field}", "expected array")
                        continue
                    seen_refs: set[str] = set()
                    for index, value in enumerate(values):
                        ref_path = f"$.unlock.{field}[{index}]"
                        if not isinstance(value, str) or not value.strip():
                            self._issue(path, ref_path, "expected non-empty domain id")
                        elif value in seen_refs:
                            self._issue(path, ref_path, f"duplicate domain id {value!r}")
                        else:
                            seen_refs.add(value)

            nodes = data.get("nodes", [])
            if isinstance(nodes, list) and not nodes:
                self._issue(path, "$.nodes", "must contain at least one route node")

            extraction = data.get("extraction")
            if extraction is not None:
                if not isinstance(extraction, dict):
                    self._issue(path, "$.extraction", "expected object")
                elif not isinstance(extraction.get("location_ref"), str) or not extraction["location_ref"].strip():
                    self._issue(path, "$.extraction.location_ref", "required non-empty node reference")

            goals = data.get("goals", [])
            if isinstance(goals, list):
                if not goals:
                    self._issue(path, "$.goals", "must contain at least one objective")
                for index, goal in enumerate(goals):
                    goal_path = f"$.goals[{index}]"
                    if not isinstance(goal, dict):
                        self._issue(path, goal_path, "expected object")
                        continue
                    if not isinstance(goal.get("id"), str) or not goal["id"].strip():
                        self._issue(path, f"{goal_path}.id", "required non-empty string")
                    if not isinstance(goal.get("description"), str) or not goal["description"].strip():
                        self._issue(path, f"{goal_path}.description", "required non-empty string")
                    if "required" in goal and not isinstance(goal["required"], bool):
                        self._issue(path, f"{goal_path}.required", "expected boolean")
                    if "conditions" in goal and not isinstance(goal["conditions"], list):
                        self._issue(path, f"{goal_path}.conditions", "expected array")

            variants = data.get("difficulty_variants", {})
            if not isinstance(variants, dict):
                self._issue(path, "$.difficulty_variants", "expected object")
        for nested_field in ("nodes", "encounters", "skills", "rules", "dialogue_nodes", "investigation_scenes", "approaches", "choices"):
            nested = data.get(nested_field)
            if not isinstance(nested, list):
                continue
            nested_seen: set[str] = set()
            for index, item in enumerate(nested):
                item_path = f"$.{nested_field}[{index}]"
                if not isinstance(item, dict):
                    self._issue(path, item_path, "expected object")
                    continue
                nested_id = item.get("id")
                if not isinstance(nested_id, str) or not nested_id:
                    self._issue(path, f"{item_path}.id", "required non-empty string")
                elif nested_id in nested_seen:
                    self._issue(path, f"{item_path}.id", f"duplicate id {nested_id!r}")
                else:
                    nested_seen.add(nested_id)

    def _validate_campaign_links(
        self, domains: list[tuple[Path, dict[str, Any]]]
    ) -> None:
        domain_ids = {
            str(data["id"])
            for _path, data in domains
            if isinstance(data.get("id"), str) and data["id"]
        }
        latest: dict[str, tuple[tuple[int, ...], Path, dict[str, Any]]] = {}
        for path, data in domains:
            domain_id = data.get("id")
            if not isinstance(domain_id, str) or not domain_id:
                continue
            for field in ("requires_completed", "unlocks"):
                refs = data.get("unlock", {}).get(field, [])
                if not isinstance(refs, list):
                    continue
                for index, reference in enumerate(refs):
                    if not isinstance(reference, str) or not reference:
                        continue
                    ref_path = f"$.unlock.{field}[{index}]"
                    if reference not in domain_ids:
                        self._issue(
                            path,
                            ref_path,
                            f"domain reference {reference!r} does not exist in any loaded content pack",
                        )
                    elif reference == domain_id:
                        self._issue(path, ref_path, "a domain cannot reference itself in campaign progression")

            version = self._version_key(path.parent.name)
            previous = latest.get(domain_id)
            if previous is None or version > previous[0]:
                latest[domain_id] = (version, path, data)

        graph_specs = (
            ("requires_completed", "cyclic campaign prerequisites"),
            ("unlocks", "cyclic campaign unlocks"),
        )
        for field, label in graph_specs:
            graph: dict[str, set[str]] = {}
            graph_paths: dict[str, Path] = {}
            for domain_id, (_version, path, data) in latest.items():
                refs = data.get("unlock", {}).get(field, [])
                graph_paths[domain_id] = path
                graph[domain_id] = {
                    reference
                    for reference in refs
                    if isinstance(reference, str) and reference in latest
                } if isinstance(refs, list) else set()

            visited: set[str] = set()
            active: list[str] = []
            reported_cycles: set[frozenset[str]] = set()

            def visit(domain_id: str) -> None:
                if domain_id in visited:
                    return
                if domain_id in active:
                    start = active.index(domain_id)
                    cycle = frozenset(active[start:])
                    if cycle not in reported_cycles:
                        reported_cycles.add(cycle)
                        self._issue(
                            graph_paths[domain_id],
                            f"$.unlock.{field}",
                            f"{label}: {' -> '.join(active[start:] + [domain_id])}",
                        )
                    return
                active.append(domain_id)
                for linked_id in sorted(graph.get(domain_id, set())):
                    visit(linked_id)
                active.pop()
                visited.add(domain_id)

            for domain_id in sorted(graph):
                visit(domain_id)

    def _validate_global_ids(self) -> None:
        """Reject pack collisions for IDs used as global campaign keys.

        Domain IDs drive campaign progression and event IDs key daily-event
        history, so both namespaces must remain unique across content packs.
        Versions of an ID within the same pack remain valid.
        """
        by_global_id: dict[tuple[str, str], dict[str, list[ContentEntry]]] = {}
        for entry in self.entries.values():
            if entry.content_type not in {"domains", "events"}:
                continue
            object_id = str(entry.data.get("id", ""))
            if not object_id:
                continue
            pack_entries = by_global_id.setdefault(
                (entry.content_type, object_id), {}
            )
            pack_entries.setdefault(entry.pack_id, []).append(entry)

        for (content_type, object_id), pack_entries in by_global_id.items():
            pack_ids = sorted(pack_entries)
            if len(pack_ids) < 2:
                continue
            for pack_id in pack_ids:
                other_packs = [other for other in pack_ids if other != pack_id]
                for entry in pack_entries[pack_id]:
                    entry_key = (
                        entry.content_type,
                        entry.pack_id,
                        entry.version,
                        object_id,
                    )
                    self._issue(
                        self._entry_paths[entry_key],
                        "$.id",
                        f"{content_type} ID {object_id!r} is also declared by pack(s) "
                        f"{', '.join(other_packs)}; this ID must be globally unique",
                    )

    def _validate_memory_references(self) -> None:
        """Ensure historical and current content memory conditions have producers."""
        latest_entry_versions: dict[
            tuple[str, str, str],
            tuple[tuple[int, ...], tuple[str, str, str, str]],
        ] = {}
        for entry_key, entry in self.entries.items():
            object_id = str(entry.data.get("id", ""))
            if not object_id:
                continue
            scope = (entry.content_type, entry.pack_id, object_id)
            version_key = self._version_key(entry.version)
            current = latest_entry_versions.get(scope)
            if current is None or version_key > current[0]:
                latest_entry_versions[scope] = (version_key, entry_key)
        latest_entry_keys = {
            entry_key for _version_key, entry_key in latest_entry_versions.values()
        }

        produced_memories: set[str] = set()
        latest_produced_memories: set[str] = set()
        references: list[tuple[Path, str, str]] = []
        latest_references: list[tuple[Path, str, str]] = []
        for entry_key, entry in self.entries.items():
            file_path = self._entry_paths[entry_key]
            is_latest_entry = entry_key in latest_entry_keys
            if entry.content_type == "domains":
                domain_id = str(entry.data.get("id", ""))
                if domain_id:
                    produced_memories.add(f"case_completed:{domain_id}")
                    if is_latest_entry:
                        latest_produced_memories.add(f"case_completed:{domain_id}")
            elif entry.content_type == "events" and entry.data.get(
                "once_per_campaign"
            ):
                event_id = str(entry.data.get("id", ""))
                if event_id:
                    produced_memories.add(f"daily_event:{event_id}")
                    if is_latest_entry:
                        latest_produced_memories.add(f"daily_event:{event_id}")
            elif entry.content_type == "characters":
                character_id = str(entry.data.get("id", ""))
                for node in entry.data.get("dialogue_nodes", []):
                    if not isinstance(node, dict):
                        continue
                    node_id = str(node.get("id", ""))
                    if not character_id or not node_id:
                        continue
                    memory_prefix = (
                        f"dialogue_choice:{entry.pack_id}:"
                        f"{character_id}:{node_id}"
                    )
                    produced_memories.add(memory_prefix)
                    if is_latest_entry:
                        latest_produced_memories.add(memory_prefix)
                    for choice in node.get("choices", []):
                        if isinstance(choice, dict) and choice.get("id"):
                            memory_id = f"{memory_prefix}:{choice['id']}"
                            produced_memories.add(memory_id)
                            if is_latest_entry:
                                latest_produced_memories.add(memory_id)

            pending = [(entry.data, "$")]
            while pending:
                value, json_path = pending.pop()
                if isinstance(value, dict):
                    kind = value.get("type")
                    memory_id = value.get("memory_id")
                    if kind in {
                        "campaign_memory_add",
                        "campaign_relation_change",
                        "npc_relation_change",
                    } and isinstance(memory_id, str) and memory_id.strip():
                        produced_memories.add(memory_id)
                        if is_latest_entry:
                            latest_produced_memories.add(memory_id)
                    if kind in {"campaign_memory_seen", "campaign_memory_not_seen"}:
                        if isinstance(memory_id, str) and memory_id.strip():
                            references.append(
                                (file_path, f"{json_path}.memory_id", memory_id)
                            )
                            if is_latest_entry:
                                latest_references.append(
                                    (file_path, f"{json_path}.memory_id", memory_id)
                                )
                    pending.extend(
                        (child, f"{json_path}.{key}")
                        for key, child in value.items()
                    )
                elif isinstance(value, list):
                    pending.extend(
                        (child, f"{json_path}[{index}]")
                        for index, child in enumerate(value)
                    )

        for file_path, json_path, memory_id in references:
            if memory_id not in produced_memories:
                self._issue(
                    file_path,
                    json_path,
                    f"campaign memory {memory_id!r} has no content or campaign producer",
                )

        for file_path, json_path, memory_id in latest_references:
            if (
                memory_id in produced_memories
                and memory_id not in latest_produced_memories
            ):
                self._issue(
                    file_path,
                    json_path,
                    f"campaign memory {memory_id!r} has no producer in the latest content catalog",
                )

    @staticmethod
    def _counter_effect_totals(effects: Any) -> dict[str, int]:
        """Return the positive counter increments from one selectable action."""
        totals: dict[str, int] = {}
        if not isinstance(effects, list):
            return totals
        for effect in effects:
            if not isinstance(effect, dict) or effect.get("type") != "increment_counter":
                continue
            counter = effect.get("counter")
            if not isinstance(counter, str) or not counter.strip():
                continue
            try:
                amount = int(effect.get("amount", 1))
            except (TypeError, ValueError):
                continue
            totals[counter] = totals.get(counter, 0) + max(0, amount)
        return totals

    def _validate_story_flag_references(self) -> None:
        """Ensure pinned story conditions have compatible local producers."""
        produced_flags: dict[tuple[str, str], dict[str, list[Any]]] = {}
        counter_capacity: dict[tuple[str, str], dict[str, int]] = {}
        unbounded_counters: dict[tuple[str, str], set[str]] = {}
        flag_references: list[tuple[Path, tuple[str, str], str, str, Any]] = []
        counter_references: list[tuple[Path, tuple[str, str], str, str, Any]] = []

        def add_counter_group(
            scope: tuple[str, str], totals: dict[str, int], repeatable: bool = False
        ) -> None:
            for counter, amount in totals.items():
                if amount <= 0:
                    continue
                if repeatable:
                    unbounded_counters.setdefault(scope, set()).add(counter)
                else:
                    scoped_totals = counter_capacity.setdefault(scope, {})
                    scoped_totals[counter] = scoped_totals.get(counter, 0) + amount

        for entry_key, entry in self.entries.items():
            scope = (entry.pack_id, entry.version)
            file_path = self._entry_paths[entry_key]
            if entry.content_type == "domains":
                clue_count = sum(
                    len(node.get("clues", []))
                    for node in entry.data.get("nodes", [])
                    if isinstance(node, dict)
                    and isinstance(node.get("clues", []), list)
                )
                add_counter_group(scope, {"clues_found": clue_count})
            elif entry.content_type == "stories":
                for node in entry.data.get("nodes", []):
                    if not isinstance(node, dict):
                        continue
                    add_counter_group(
                        scope,
                        self._counter_effect_totals(node.get("effects", [])),
                        repeatable=node.get("once", True) is False,
                    )
                for scene in entry.data.get("investigation_scenes", []):
                    if not isinstance(scene, dict):
                        continue
                    for approach in scene.get("approaches", []):
                        if isinstance(approach, dict):
                            add_counter_group(
                                scope,
                                self._counter_effect_totals(approach.get("effects", [])),
                            )
            elif entry.content_type == "characters":
                for node in entry.data.get("dialogue_nodes", []):
                    if not isinstance(node, dict):
                        continue
                    alternative_totals: dict[str, int] = {}
                    for choice in node.get("choices", []):
                        if not isinstance(choice, dict):
                            continue
                        for counter, amount in self._counter_effect_totals(
                            choice.get("effects", [])
                        ).items():
                            alternative_totals[counter] = max(
                                alternative_totals.get(counter, 0), amount
                            )
                    add_counter_group(scope, alternative_totals)

            pending = [(entry.data, "$")]
            while pending:
                value, json_path = pending.pop()
                if isinstance(value, dict):
                    kind = value.get("type")
                    if kind == "set_story_flag":
                        flag = value.get("flag")
                        if isinstance(flag, str) and flag.strip():
                            values = produced_flags.setdefault(scope, {}).setdefault(flag, [])
                            written_value = value.get("value", True)
                            if not any(existing == written_value for existing in values):
                                values.append(written_value)
                    if kind == "story_flag_matches":
                        flag = value.get("flag")
                        if isinstance(flag, str) and flag.strip():
                            flag_references.append(
                                (
                                    file_path,
                                    scope,
                                    f"{json_path}.flag",
                                    flag,
                                    value.get("value"),
                                )
                            )
                    if kind == "counter_at_least":
                        counter = value.get("counter")
                        if isinstance(counter, str) and counter.strip():
                            counter_references.append(
                                (
                                    file_path,
                                    scope,
                                    f"{json_path}.counter",
                                    counter,
                                    value.get("value", 1),
                                )
                            )
                    counteraction_flag = value.get("story_flag_on_counteraction")
                    if isinstance(counteraction_flag, str) and counteraction_flag.strip():
                        values = produced_flags.setdefault(scope, {}).setdefault(
                            counteraction_flag, []
                        )
                        if not any(existing is True for existing in values):
                            values.append(True)
                    pending.extend(
                        (child, f"{json_path}.{key}")
                        for key, child in value.items()
                    )
                elif isinstance(value, list):
                    pending.extend(
                        (child, f"{json_path}[{index}]")
                        for index, child in enumerate(value)
                    )

        for file_path, scope, json_path, flag, expected in flag_references:
            values = produced_flags.get(scope, {}).get(flag, [])
            if not any(value == expected for value in values):
                expected_text = json.dumps(expected, ensure_ascii=False, sort_keys=True)
                self._issue(
                    file_path,
                    json_path,
                    f"story flag {flag!r} has no writer setting value {expected_text} "
                    f"in {scope[0]}@{scope[1]}",
                )

        for file_path, scope, json_path, counter, threshold in counter_references:
            try:
                required_value = int(threshold)
            except (TypeError, ValueError):
                continue
            if required_value <= 0 or counter in unbounded_counters.get(scope, set()):
                continue
            available_value = counter_capacity.get(scope, {}).get(counter, 0)
            if required_value > available_value:
                self._issue(
                    file_path,
                    json_path,
                    f"counter {counter!r} threshold {required_value} exceeds the maximum "
                    f"declared increment {available_value} in {scope[0]}@{scope[1]}",
                )

    def _validate_behavior_fields(
        self, behavior: Any, json_path: str, file_path: Path, require_kind: bool
    ) -> None:
        if not isinstance(behavior, dict):
            self._issue(file_path, json_path, "expected object")
            return

        for field in behavior:
            if field not in SUPPORTED_GHOST_BEHAVIOR_FIELDS:
                self._issue(
                    file_path,
                    f"{json_path}.{field}",
                    f"unsupported behavior field {field!r}",
                )

        if require_kind or "kind" in behavior:
            kind = behavior.get("kind", "brute")
            if not isinstance(kind, str) or kind not in SUPPORTED_GHOST_BEHAVIOR_KINDS:
                self._issue(file_path, f"{json_path}.kind", f"unsupported behavior kind {kind!r}")

        if "target_strategy" in behavior:
            strategy = behavior["target_strategy"]
            if not isinstance(strategy, str) or strategy not in SUPPORTED_BEHAVIOR_TARGET_STRATEGIES:
                self._issue(file_path, f"{json_path}.target_strategy", f"unsupported target strategy {strategy!r}")
        if "required_distance" in behavior:
            distance = behavior["required_distance"]
            if not isinstance(distance, str) or distance not in SUPPORTED_BEHAVIOR_DISTANCE_VALUES:
                self._issue(file_path, f"{json_path}.required_distance", f"unsupported distance {distance!r}")

        for field in ("counter_name", "damage_resets_counter", "light_status"):
            if field in behavior and (not isinstance(behavior[field], str) or not behavior[field].strip()):
                self._issue(file_path, f"{json_path}.{field}", "expected non-empty string")
        if "light_status" in behavior and behavior["light_status"] not in SUPPORTED_BEHAVIOR_LIGHT_STATUS_VALUES:
            self._issue(
                file_path,
                f"{json_path}.light_status",
                f"unsupported light status {behavior['light_status']!r}",
            )
        if "supernatural" in behavior and not isinstance(behavior["supernatural"], bool):
            self._issue(file_path, f"{json_path}.supernatural", "expected boolean")

        positive_numbers = (
            "attack_multiplier",
            "strong_attack_multiplier",
            "attack_multiplier_in_dark",
            "light_damage_multiplier",
        )
        for field in positive_numbers:
            if field not in behavior:
                continue
            value = behavior[field]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                self._issue(file_path, f"{json_path}.{field}", "expected number")
            elif value <= 0:
                self._issue(file_path, f"{json_path}.{field}", "must be positive")

        integer_minimums = {
            "knocks_before_attack": 1,
            "infection_damage": 0,
            "infection_san_damage": 0,
            "infection_rounds": 0,
            "light_skip_actions": 0,
        }
        for field, minimum in integer_minimums.items():
            if field not in behavior:
                continue
            value = behavior[field]
            if isinstance(value, bool) or not isinstance(value, int):
                self._issue(file_path, f"{json_path}.{field}", "expected integer")
            elif value < minimum:
                self._issue(file_path, f"{json_path}.{field}", f"must be at least {minimum}")

    def _collect_nested_ids(
        self, objects: dict[str, list[tuple[Path, dict[str, Any]]]]
    ) -> dict[str, dict[str, set[str]]]:
        indexes: dict[str, dict[str, set[str]]] = {
            name: {} for name in ("nodes", "skills", "rules", "dialogue_nodes")
        }
        for entries in objects.values():
            for _path, data in entries:
                owner_id = str(data.get("id", ""))
                for field, owner_index in indexes.items():
                    values = data.get(field)
                    if isinstance(values, list):
                        owner_index.setdefault(owner_id, set()).update(
                            item["id"] for item in values if isinstance(item, dict) and isinstance(item.get("id"), str)
                        )
        return indexes

    def _validate_references(
        self,
        objects: dict[str, list[tuple[Path, dict[str, Any]]]],
        ids: dict[str, set[str]],
        nested_ids: dict[str, dict[str, set[str]]],
    ) -> None:
        for content_type, entries in objects.items():
            for path, data in entries:
                owner_domain = data.get("id") if content_type == "domains" else data.get("domain_ref")
                self._walk_references(data, "$", path, owner_domain, ids, nested_ids, content_type)

    def _walk_references(
        self,
        value: Any,
        json_path: str,
        file_path: Path,
        owner_domain: Any,
        ids: dict[str, set[str]],
        nested_ids: dict[str, dict[str, set[str]]],
        content_type: str,
    ) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{json_path}.{key}"
                if key in _REFERENCE_FIELDS:
                    self._check_reference(child, child_path, file_path, ids[_REFERENCE_FIELDS[key]])
                elif key in {"node_ref", "next_node_ref", "location_ref"}:
                    known = nested_ids["nodes"].get(str(owner_domain), set())
                    self._check_reference(child, child_path, file_path, known)
                elif key == "skill_ref":
                    known = set().union(*nested_ids["skills"].values()) if nested_ids["skills"] else set()
                    self._check_reference(child, child_path, file_path, known)
                elif key in {"rule_ref", "boss_rule"}:
                    known = set().union(*nested_ids["rules"].values()) if nested_ids["rules"] else set()
                    self._check_reference(child, child_path, file_path, known)
                elif key in _OPAQUE_REF_FIELDS:
                    if not isinstance(child, str) or not child:
                        self._issue(file_path, child_path, "reference must be a non-empty string")
                elif key.endswith("_ref"):
                    self._issue(file_path, child_path, f"unknown reference field {key!r}")
                if key == "enemy_behavior_overrides":
                    if content_type != "domains":
                        self._issue(file_path, child_path, "behavior overrides are only supported on domains")
                    elif not isinstance(child, dict):
                        self._issue(file_path, child_path, "expected object")
                    else:
                        for ghost_id, override in child.items():
                            override_path = f"{child_path}.{ghost_id}"
                            self._check_reference(ghost_id, override_path, file_path, ids["ghosts"])
                            self._validate_behavior_fields(
                                override, override_path, file_path, require_kind=False
                            )
                elif key == "behavior_overrides":
                    if content_type != "domains":
                        self._issue(file_path, child_path, "behavior overrides are only supported on domains")
                    else:
                        self._validate_behavior_fields(
                            child, child_path, file_path, require_kind=False
                        )
                if key in {"effects", "conditions", "rewards"}:
                    self._validate_effects_or_conditions(
                        child, key, child_path, file_path, content_type
                    )
                self._walk_references(
                    child, child_path, file_path, owner_domain, ids, nested_ids, content_type
                )
        elif isinstance(value, list):
            for index, child in enumerate(value):
                self._walk_references(child, f"{json_path}[{index}]", file_path, owner_domain, ids, nested_ids, content_type)

    def _validate_effects_or_conditions(
        self, value: Any, field: str, json_path: str, file_path: Path, content_type: str
    ) -> None:
        if field == "conditions":
            allowed = SUPPORTED_EVENT_CONDITION_TYPES if content_type == "events" else SUPPORTED_STORY_CONDITION_TYPES
            label = "condition"
        elif field == "rewards":
            allowed = SUPPORTED_CAMPAIGN_REWARD_TYPES if content_type == "domains" else frozenset()
            label = "campaign reward"
        elif content_type == "items":
            allowed = SUPPORTED_ITEM_EFFECT_TYPES
            label = "item effect"
        elif content_type == "events":
            allowed = SUPPORTED_EVENT_EFFECT_TYPES
            label = "daily event effect"
        elif content_type in {"characters", "stories"}:
            allowed = SUPPORTED_STORY_EFFECT_TYPES
            label = "story effect"
        else:
            allowed = frozenset()
            label = "effect"
        required_fields = {
            "owns_item": ("item_ref",),
            "hp_below": ("ratio",),
            "rule_discovered": ("rule_ref",),
            "rule_countered": ("rule_ref",),
            "story_flag_matches": ("flag", "value"),
            "difficulty_at_least": ("difficulty",),
            "npc_relation_at_least": ("character_ref", "value"),
            "campaign_memory_seen": ("memory_id",),
            "campaign_memory_not_seen": ("memory_id",),
            "campaign_relation_at_least": ("relation_id", "value"),
            "campaign_resource_at_least": ("resource", "amount"),
            "campaign_domain_completed": ("domain_id",),
            "counter_at_least": ("counter", "value"),
            "location_is": ("location_ref",),
            "damage": ("amount",),
            "heal": ("amount",),
            "san_change": ("amount",),
            "item_add": ("item_ref",),
            "item_remove": ("item_ref",),
            "reveal_rule": ("rule_ref",),
            "counter_rule": ("rule_ref",),
            "loyalty_change": ("amount",),
            "set_story_flag": ("flag",),
            "increment_counter": ("counter",),
            "move_location": ("location_ref",),
            "capture_bonus": ("amount",),
            "resource_reward": ("resource", "amount"),
            "unlock_domain": ("domain_ref",),
            "unlock_difficulty": ("difficulty",),
            "add_ghost_slot": ("amount",),
            "unlock_ability": ("ability_ref",),
            "npc_relation_change": ("character_ref", "amount", "memory_id"),
            "campaign_relation_change": ("relation_id", "amount", "memory_id"),
            "campaign_resource_change": ("resource", "amount"),
            "campaign_memory_add": ("memory_id",),
        }
        if not isinstance(value, list):
            self._issue(file_path, json_path, "expected array")
            return
        items = value
        for index, item in enumerate(items):
            item_path = f"{json_path}[{index}]" if isinstance(value, list) else json_path
            if not isinstance(item, dict):
                self._issue(file_path, item_path, "expected object")
                continue
            effect_type = item.get("type")
            if not isinstance(effect_type, str) or effect_type not in allowed:
                self._issue(file_path, f"{item_path}.type", f"unsupported {label} type {effect_type!r}")
                continue
            for required in required_fields.get(str(effect_type), ()):
                if required not in item:
                    self._issue(file_path, f"{item_path}.{required}", "required field is missing")
            if effect_type in {"campaign_memory_seen", "campaign_memory_not_seen"} and (
                not isinstance(item.get("memory_id"), str)
                or not item["memory_id"].strip()
            ):
                self._issue(
                    file_path,
                    f"{item_path}.memory_id",
                    "required non-empty string",
                )
            if effect_type in {"set_story_flag", "story_flag_matches"} and (
                not isinstance(item.get("flag"), str) or not item["flag"].strip()
            ):
                self._issue(file_path, f"{item_path}.flag", "required non-empty string")
            for numeric in ("amount", "quantity", "ratio"):
                if numeric in item and (isinstance(item[numeric], bool) or not isinstance(item[numeric], (int, float))):
                    self._issue(file_path, f"{item_path}.{numeric}", "expected number")
            if effect_type in {"npc_relation_change", "campaign_relation_change"}:
                relation_field = "character_ref" if effect_type == "npc_relation_change" else "relation_id"
                for required in (relation_field, "memory_id"):
                    if not isinstance(item.get(required), str) or not item[required].strip():
                        self._issue(file_path, f"{item_path}.{required}", "required non-empty string")
                amount = item.get("amount")
                if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not -100 <= amount <= 100:
                    self._issue(file_path, f"{item_path}.amount", "expected number from -100 to 100")
            if effect_type == "campaign_resource_change":
                amount = item.get("amount")
                if isinstance(amount, bool) or not isinstance(amount, (int, float)) or abs(amount) > 100:
                    self._issue(file_path, f"{item_path}.amount", "expected number with absolute value at most 100")
            if effect_type == "counter_at_least" and (isinstance(item.get("value"), bool) or not isinstance(item.get("value"), (int, float))):
                self._issue(file_path, f"{item_path}.value", "expected number")
            if effect_type == "campaign_relation_at_least":
                if isinstance(item.get("value"), bool) or not isinstance(item.get("value"), (int, float)):
                    self._issue(file_path, f"{item_path}.value", "expected number")

    def _check_reference(
        self, value: Any, json_path: str, file_path: Path, known_ids: set[str]
    ) -> None:
        if not isinstance(value, str) or not value:
            self._issue(file_path, json_path, "reference must be a non-empty string")
        elif value not in known_ids:
            self._issue(file_path, json_path, f"reference {value!r} does not exist in this pack version")

    def _read_json(self, path: Path) -> Any | None:
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                return json.load(stream)
        except FileNotFoundError:
            self._issue(path, "$", "file does not exist")
        except json.JSONDecodeError as error:
            self._issue(path, f"line {error.lineno}, column {error.colno}", error.msg)
        except OSError as error:
            self._issue(path, "$", str(error))
        return None

    def _validate_finite_numbers(
        self, value: Any, file_path: Path, json_path: str
    ) -> None:
        if isinstance(value, float):
            if not math.isfinite(value):
                self._issue(file_path, json_path, "number must be finite")
            return
        if isinstance(value, dict):
            for key, child in value.items():
                self._validate_finite_numbers(
                    child, file_path, f"{json_path}.{key}"
                )
            return
        if isinstance(value, list):
            for index, child in enumerate(value):
                self._validate_finite_numbers(
                    child, file_path, f"{json_path}[{index}]"
                )

    def _issue(self, path: Path, json_path: str, message: str) -> None:
        try:
            shown_path = path.relative_to(self.packs_root.parent).as_posix()
        except ValueError:
            shown_path = path.as_posix()
        self.issues.append(ValidationIssue(shown_path, json_path, message))

    @staticmethod
    def _matches(value: Any, expected: type | tuple[type, ...]) -> bool:
        if expected == (int, float):
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected is int:
            return isinstance(value, int) and not isinstance(value, bool)
        return isinstance(value, expected)

    @staticmethod
    def _type_name(expected: type | tuple[type, ...]) -> str:
        if isinstance(expected, tuple):
            return " or ".join(item.__name__ for item in expected)
        return expected.__name__

"""Run deterministic scripted full-chapter simulations through the game services.

Usage:
    python -m astrbot_plugin_ghost_domain.tools.chapter_sim --domain seven_school --samples 50 --mode both

Unlike balance_sim, results include exploration, battles, objectives and extraction.
The built-in policy is a scripted reference player, not a model of human behavior.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..content_registry import ContentRegistry
from ..engine.daily import remaining as remaining_daily_actions
from ..engine.daily import today as game_today
from ..engine.events import ensure_daily_event, event_choice_view
from ..engine.ghost_control import capture_probability
from ..engine.models import Identity
from ..engine.party import current_explorer, living_profile_ids
from ..engine.recovery import (
    DEFAULT_CONFIG,
    conflict_strength,
    deadlock_blockers,
    deadlock_chance,
    essence_of,
)
from ..engine.randomness import new_rng_state
from ..engine.story import dialogue_view, investigation_view, missing_objectives
from ..handlers.commands import CommandHandler
from ..modes.party_run import PartyRunService
from ..modes.solo_run import SoloRunService
from ..storage.repository import GameRepository
from .build_info import plugin_version
from .balance_sim import wilson_interval

_OUTCOMES = (
    "completed",
    "dead",
    "retreated",
    "action_limit",
    "objective_blocked",
    "blocked",
    "timeout",
)
_MAX_STEPS = 160
_MAX_DAY_ROLLOVERS = 30


def _choice_for_sample(choices: Sequence[Any], sample: int) -> Any:
    """Select an option index that rotates predictably across samples.

    Args:
        choices: Options currently available to the simulated player.
        sample: Zero-based sample index used to vary the branch choice.

    Returns:
        The option at the sample's repeating index.

    Raises:
        ValueError: No selectable options are available.
    """
    if not choices:
        raise ValueError("cannot select a branch from an empty option list")
    return choices[sample % len(choices)]


def _daily_event_button_for_sample(buttons: Sequence[Any], sample: int) -> Any:
    """Rotate actual card options across samples, keeping skip as a fallback."""
    event_buttons = []
    skip_buttons = []
    for button in buttons:
        command = str(getattr(button, "data", {}).get("cmd", "")).split()
        if len(command) >= 3 and command[:2] == ["/鬼域", "事件"]:
            event_buttons.append(button)
        elif command[1:3] == ["今日", "跳过"]:
            skip_buttons.append(button)
    return _choice_for_sample(event_buttons or skip_buttons, sample)


def _daily_event_choice_variant(seed: str, event_id: str, sample: int) -> int:
    """Derive a reproducible per-card option offset that avoids correlated samples."""
    material = f"{seed}:{event_id}:{sample}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    return int.from_bytes(digest[:4], "big")


def _party_roles(size: int) -> tuple[str, ...]:
    return ("leader", *(f"member_{index}" for index in range(2, size + 1)))


def _party_size_supported(domain_data: Mapping[str, Any], party_size: int) -> bool:
    """Check a requested party size against a domain's configured bounds."""
    party_config = domain_data.get("party_size", {})
    minimum = int(party_config.get("min", 2))
    maximum = int(party_config.get("max", 4))
    return minimum <= party_size <= maximum


def _daily_event_preview_key(
    profile_id: str, profile_payload: Mapping[str, Any]
) -> tuple[str, str]:
    """Identify one member's HQ brief by profile and current game date."""
    return profile_id, game_today(profile_payload)


def _capture_action(
    registry: ContentRegistry,
    state: Mapping[str, Any],
    profile_id: str,
    enemies: Sequence[Mapping[str, Any]],
    slot: int,
) -> dict[str, Any] | None:
    """Choose a high-confidence capture during persistent campaign play."""
    player = state.get("players", {}).get(profile_id, {})
    controlled_count = sum(
        1
        for unit_id in player.get("ghost_unit_ids", [])
        for unit in state.get("ghost_units", [])
        if unit.get("unit_id") == unit_id
        and unit.get("side") == "friendly"
        and not unit.get("rebelled")
    )
    max_slots = max(
        1,
        int(player.get("max_ghost_slots", state.get("max_ghost_slots", 2))),
    )
    if controlled_count >= max_slots:
        return None

    capture_items: list[tuple[float, str]] = []
    for item_id, quantity in player.get("inventory", {}).items():
        if int(quantity) <= 0:
            continue
        item = registry.get(
            "items", str(item_id), str(state["pack_id"]), str(state["pack_version"])
        )
        if not item:
            continue
        bonus = next(
            (
                float(effect.get("amount", 0))
                for effect in item.data.get("effects", [])
                if effect.get("type") == "capture_bonus"
            ),
            0.0,
        )
        if bonus > 0:
            capture_items.append((bonus, str(item_id)))
    best_capture_item = max(capture_items, default=(0.0, ""))

    for enemy in sorted(
        enemies,
        key=lambda unit: (
            int(unit.get("hp", 0)) / max(1, int(unit.get("max_hp", 1))),
            str(unit.get("unit_id", "")),
        ),
    ):
        ghost = registry.get(
            "ghosts",
            str(enemy.get("ghost_id", "")),
            str(enemy.get("ghost_pack_id") or state["pack_id"]),
            str(enemy.get("ghost_pack_version") or state["pack_version"]),
        )
        if not ghost:
            continue
        base_chance = capture_probability(
            ghost.data,
            int(enemy.get("hp", 0)),
            int(enemy.get("max_hp", 0)),
            0,
            controlled_count,
            max_slots,
        )
        if base_chance is None:
            continue
        if base_chance >= 0.5:
            return {
                "type": "capture",
                "slot": slot,
                "target_id": str(enemy.get("unit_id", "")),
            }
        item_bonus, item_id = best_capture_item
        boosted_chance = capture_probability(
            ghost.data,
            int(enemy.get("hp", 0)),
            int(enemy.get("max_hp", 0)),
            item_bonus,
            controlled_count,
            max_slots,
        )
        if item_id and boosted_chance is not None and boosted_chance >= 0.5:
            return {
                "type": "capture",
                "slot": slot,
                "target_id": str(enemy.get("unit_id", "")),
                "item_id": item_id,
            }
    return None


def _deadlock_action(
    registry: ContentRegistry,
    state: Mapping[str, Any],
    profile_id: str,
    profile_payload: Mapping[str, Any],
    minimum_success_chance: float = 0.8,
) -> dict[str, Any] | None:
    """Choose a high-confidence deadlock attempt that cannot immediately collapse."""
    player = state.get("players", {}).get(profile_id, {})
    san_after_cost = int(player.get("san", 0)) - DEFAULT_CONFIG.deadlock_san_cost
    if san_after_cost < 30:
        return None

    owned_units = [
        unit
        for unit in state.get("ghost_units", [])
        if unit.get("side") == "friendly"
        and unit.get("owner_profile_id") == profile_id
        and not unit.get("rebelled")
        and int(unit.get("hp", 0)) > 0
    ]
    if len(owned_units) < 2:
        return None
    if remaining_daily_actions(
        profile_payload,
        len(owned_units),
        all(unit.get("deadlocked") for unit in owned_units),
    ) <= 0:
        return None

    def behavior_kind(unit: Mapping[str, Any]) -> str:
        entry = registry.get(
            "ghosts",
            str(unit.get("ghost_id", "")),
            str(unit.get("ghost_pack_id") or state.get("pack_id", "")),
            str(unit.get("ghost_pack_version") or state.get("pack_version", "")),
        )
        behavior = entry.data.get("behavior", {}) if entry else {}
        return str(behavior.get("kind", "brute"))

    opportunities: list[tuple[float, int, str]] = []
    for target in owned_units:
        recovery = int(target.get("recovery", 0))
        if (
            target.get("deadlocked")
            or recovery < DEFAULT_CONFIG.deadlock_threshold
            or recovery + DEFAULT_CONFIG.deadlock_fail_recovery
            >= DEFAULT_CONFIG.collapse_threshold
        ):
            continue
        target_essence = essence_of(
            str(target.get("ghost_id", "")), behavior_kind(target)
        )
        scored_partners = [
            (
                conflict_strength(
                    target_essence,
                    essence_of(
                        str(partner.get("ghost_id", "")), behavior_kind(partner)
                    ),
                ),
                partner,
            )
            for partner in owned_units
            if partner is not target
        ]
        conflict, partner = max(
            scored_partners, key=lambda pair: pair[0], default=(0.0, None)
        )
        if deadlock_blockers(target, partner, conflict):
            continue
        chance = deadlock_chance(recovery, conflict, san_after_cost)
        if chance >= minimum_success_chance:
            opportunities.append(
                (chance, recovery, str(target.get("ghost_id", "")))
            )
    if not opportunities:
        return None
    _chance, _recovery, target_ghost_id = sorted(
        opportunities, key=lambda item: (-item[0], -item[1], item[2])
    )[0]
    return {"type": "deadlock", "target": target_ghost_id}


def _support_item_action(
    registry: ContentRegistry,
    state: Mapping[str, Any],
    profile_id: str,
    actor_id: str,
) -> dict[str, Any] | None:
    """Use a player's available support item when a controlled unit is at risk."""
    player = state.get("players", {}).get(profile_id, {})
    inventory = player.get("inventory", {})
    if not isinstance(inventory, Mapping):
        return None

    item_entries = []
    for item_id, quantity in inventory.items():
        if int(quantity) <= 0:
            continue
        entry = registry.get(
            "items", str(item_id), str(state.get("pack_id", "")),
            str(state.get("pack_version", "")),
        )
        if entry:
            item_entries.append((str(item_id), entry.data))
    item_entries.sort(key=lambda item: item[0])

    healing_targets: list[tuple[float, str, str]] = []
    player_hp = int(player.get("hp", 0))
    player_max_hp = max(1, int(player.get("max_hp", player_hp or 1)))
    player_hp_ratio = player_hp / player_max_hp
    if 0 < player_hp_ratio <= 0.5:
        for item_id, item in item_entries:
            if "player" not in item.get("target_types", []):
                continue
            if any(
                effect.get("type") == "heal"
                and float(effect.get("amount", 0)) > 0
                for effect in item.get("effects", [])
            ):
                return {"type": "item", "item_id": item_id, "target_id": "player"}

    for unit in state.get("ghost_units", []):
        if (
            unit.get("side") != "friendly"
            or str(unit.get("owner_profile_id", "")) != profile_id
            or unit.get("rebelled")
            or unit.get("deadlocked")
        ):
            continue
        unit_hp = int(unit.get("hp", 0))
        unit_max_hp = max(1, int(unit.get("max_hp", unit_hp or 1)))
        unit_hp_ratio = unit_hp / unit_max_hp
        if 0 < unit_hp_ratio <= 0.35:
            healing_targets.append(
                (unit_hp_ratio, "controlled_ghost", str(unit.get("unit_id", "")))
            )

    healing_targets.sort(key=lambda target: (target[0], target[1], target[2]))
    for _health_ratio, target_type, target_id in healing_targets:
        for item_id, item in item_entries:
            if target_type not in item.get("target_types", []):
                continue
            if any(
                effect.get("type") == "heal"
                and float(effect.get("amount", 0)) > 0
                for effect in item.get("effects", [])
            ):
                return {"type": "item", "item_id": item_id, "target_id": target_id}

    actor = next(
        (
            unit
            for unit in state.get("ghost_units", [])
            if not actor_id.startswith("player:")
            and str(unit.get("unit_id", "")) == actor_id
            and unit.get("side") == "friendly"
            and str(unit.get("owner_profile_id", "")) == profile_id
            and not unit.get("rebelled")
            and not unit.get("deadlocked")
        ),
        None,
    )
    if actor:
        for item_id, item in item_entries:
            if "controlled_ghost" not in item.get("target_types", []):
                continue
            if int(actor.get("loyalty", 0)) <= 25 and any(
                effect.get("type") == "loyalty_change"
                and float(effect.get("amount", 0)) > 0
                for effect in item.get("effects", [])
            ):
                return {
                    "type": "item",
                    "item_id": item_id,
                    "target_id": actor_id,
                }

    san = int(player.get("san", 0))
    max_san = max(1, int(player.get("max_san", san or 1)))
    if san / max_san <= 0.25:
        for item_id, item in item_entries:
            if "player" not in item.get("target_types", []):
                continue
            if any(
                effect.get("type") == "san_change"
                and float(effect.get("amount", 0)) > 0
                for effect in item.get("effects", [])
            ):
                return {"type": "item", "item_id": item_id, "target_id": "player"}
    return None


def _guard_action(
    registry: ContentRegistry,
    state: Mapping[str, Any],
    profile_id: str,
    slot: int,
) -> dict[str, Any] | None:
    """Guard a critically wounded player when a live enemy may target them."""
    player = state.get("players", {}).get(profile_id, {})
    player_hp = int(player.get("hp", 0))
    player_max_hp = max(1, int(player.get("max_hp", player_hp or 1)))
    player_hp_ratio = player_hp / player_max_hp
    if not 0 < player_hp_ratio <= 0.35 or float(
        player.get("guard_multiplier", 1.0)
    ) < 1.0:
        return None
    if int(player.get("status", {}).get("sealed", 0)) > 0 or int(
        player.get("status", {}).get("sheltered", 0)
    ) > 0:
        return None

    allies = [
        unit
        for unit in state.get("ghost_units", [])
        if unit.get("side") == "friendly"
        and int(unit.get("hp", 0)) > 0
        and not unit.get("rebelled")
        and int(unit.get("status", {}).get("sealed", 0)) <= 0
        and int(unit.get("status", {}).get("sheltered", 0)) <= 0
        and int(
            state.get("players", {})
            .get(str(unit.get("owner_profile_id", "")), {})
            .get("hp", 0)
        ) > 0
    ]
    distance = state.get("shared", {}).get("environment", {}).get("distance", "close")
    for enemy in state.get("ghost_units", []):
        if (
            enemy.get("side") != "enemy"
            or int(enemy.get("hp", 0)) <= 0
            or int(enemy.get("status", {}).get("stunned_actions", 0)) > 0
        ):
            continue
        ghost = registry.get(
            "ghosts",
            str(enemy.get("ghost_id", "")),
            str(enemy.get("ghost_pack_id") or state.get("pack_id", "")),
            str(enemy.get("ghost_pack_version") or state.get("pack_version", "")),
        )
        behavior = ghost.data.get("behavior", {}) if ghost else {}
        if behavior.get("required_distance") and behavior.get("required_distance") != distance:
            continue
        strategy = behavior.get("target_strategy", "weakest")
        if strategy == "player_first":
            return {"type": "guard", "slot": slot}
        if strategy == "weakest" and all(
            player_hp_ratio
            < int(ally.get("hp", 0)) / max(1, int(ally.get("max_hp", 1)))
            for ally in allies
        ):
            return {"type": "guard", "slot": slot}
        if strategy == "random" and player_hp_ratio <= 0.2:
            return {"type": "guard", "slot": slot}
    return None


def _stable_profile_id(identity: Identity) -> str:
    seed = f"{identity.adapter_id}:{identity.group_id}:{identity.user_id}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _starter_id(registry: ContentRegistry, domain: Any) -> str:
    manifest = registry.get_manifest(domain.pack_id, domain.version) or {}
    pool = manifest.get("starter_ghost_pool", [])
    if pool and isinstance(pool[0], dict):
        ghost_id = pool[0].get("ghost_ref")
        if isinstance(ghost_id, str) and registry.get(
            "ghosts", ghost_id, domain.pack_id, domain.version
        ):
            return ghost_id
    ghosts = sorted(
        registry.list_entries("ghosts", domain.pack_id, domain.version),
        key=lambda item: item.data["id"],
    )
    if not ghosts:
        raise ValueError(f"{domain.pack_id}@{domain.version} has no starter ghost")
    return str(ghosts[0].data["id"])


class _ChapterTrial:
    def __init__(
        self,
        registry: ContentRegistry,
        domain: Any,
        mode: str,
        difficulty: str,
        seed: str,
        sample: int,
        database_path: Path,
        party_size: int | None = None,
        repository: GameRepository | None = None,
        persistent_profiles: bool = False,
        account_namespace: str = "",
        action_namespace: str = "",
        player_journal: list[dict[str, Any]] | None = None,
    ) -> None:
        self.registry = registry
        self.domain = domain
        self.mode = mode
        self.difficulty = difficulty
        self.party_size = int(
            party_size
            or domain.data.get("party_size", {}).get("min", 2)
            if mode == "party"
            else 1
        )
        self.repository = repository or GameRepository(database_path)
        self.solo = SoloRunService(self.repository, registry)
        self.party = PartyRunService(self.repository, registry)
        self.handler = CommandHandler(self.repository, registry, self.solo, self.party)
        self.sequence = 0
        self.persistent_profiles = persistent_profiles
        self.account_namespace = account_namespace
        self.action_namespace = action_namespace
        self.player_journal = player_journal
        self.identities: dict[str, Identity] = {}
        self.profile_ids: dict[str, str] = {}
        self.investigated_nodes: set[str] = set()
        self.investigated_scenes: set[str] = set()
        self.choice_variant = sample
        self.daily_event_variant = sample
        self.branch_choices: list[dict[str, str]] = []
        self.action_responses: list[dict[str, Any]] = []
        self.rest_previews: list[dict[str, Any]] = []
        self.daily_event_previews: set[tuple[str, str]] = set()
        self.include_events = False
        self.simulated_day_rollovers = 0
        self.domain_data = domain.data
        self.ghost_id = _starter_id(registry, domain)
        self.seed = (
            f"{seed}:{domain.data['id']}:{domain.version}:{mode}:{difficulty}:{sample}"
        )
        self.run_id = ""
        self._start()

    def _identity(self, role: str) -> Identity:
        base = self.identities[role]
        self.sequence += 1
        return Identity(
            base.adapter_id,
            base.adapter_name,
            base.user_id,
            base.group_id,
            f"{self.action_namespace}-{self.sequence}" if self.action_namespace else f"chapter-sim-{self.sequence}",
        )

    def _prepare_profile(self, role: str) -> None:
        self.solo.recruit(self._identity(role), f"{self.seed}:{role}:starter")
        base = self.identities[role]
        profile = self.repository.get_profile(base)
        if not profile:
            raise RuntimeError("simulator could not create a profile")
        if self.persistent_profiles:
            self.profile_ids[role] = str(profile["profile_id"])
            return
        stable_id = _stable_profile_id(base)
        if profile["profile_id"] != stable_id:
            with self.repository.transaction() as connection:
                connection.execute(
                    "UPDATE profiles SET profile_id = ? WHERE profile_id = ?",
                    (stable_id, profile["profile_id"]),
                )
            profile["profile_id"] = stable_id
        payload = dict(profile["payload"])
        payload.update(
            {
                "owned_ghost_ids": [self.ghost_id],
                "starter_ghost_id": self.ghost_id,
                "starter_pack_id": self.domain.pack_id,
                "starter_pack_version": self.domain.version,
                "owned_ghost_refs": {
                    self.ghost_id: {
                        "pack_id": self.domain.pack_id,
                        "pack_version": self.domain.version,
                    }
                },
                "active_ghost_ids": [self.ghost_id],
                "max_ghost_slots": 1,
                "unlocked_domains": list(
                    set(payload.get("unlocked_domains", []))
                    | {str(self.domain_data["id"])}
                ),
                "unlocked_difficulties": {
                    **payload.get("unlocked_difficulties", {}),
                    str(self.domain_data["id"]): list(
                        (self.domain_data.get("difficulty_levels") or {"normal": {}}).keys()
                    ),
                },
            }
        )
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )
        self.profile_ids[role] = str(profile["profile_id"])

    def _start(self) -> None:
        group_id = f"chapter-sim-{self.mode}-{self.difficulty}-{self.sequence}-{self.seed[-8:]}"
        roles = _party_roles(self.party_size) if self.mode == "party" else ("leader",)
        for role in roles:
            self.identities[role] = Identity(
                "aiocqhttp",
                "aiocqhttp",
                f"{self.account_namespace}-{role}"
                if self.account_namespace
                else f"{self.seed[-8:]}-{role}",
                group_id if self.mode == "party" else "",
            )
            self._prepare_profile(role)

        difficulty_name = {"normal": "普通", "hard": "困难"}.get(
            self.difficulty, self.difficulty
        )
        mode_name = "团队" if self.mode == "party" else "单人"
        request = f"{self.domain_data.get('name', self.domain_data['id'])} {mode_name} {difficulty_name}"
        before_summary = self._player_state_summary("leader")
        response = self.handler.open_run(self._identity("leader"), request)
        self._record_player_command(
            "leader",
            f"/鬼域 开局 {request}",
            response.text,
            before_state=before_summary,
            after_state=self._player_state_summary("leader"),
        )
        run = self.repository.get_active_run(self.identities["leader"])
        if not run:
            raise RuntimeError(f"simulator could not start chapter: {response.text}")
        self.run_id = str(run["run_id"])

        if self.mode == "party":
            invite_code = str(run["invite_code"])
            for role in roles[1:]:
                before_summary = self._player_state_summary(role)
                joined = self.handler.join(self._identity(role), invite_code)
                self._record_player_command(
                    role,
                    f"/鬼域 加入 {invite_code}",
                    joined.text,
                    before_state=before_summary,
                    after_state=self._player_state_summary(role),
                )
                if "已加入" not in joined.text:
                    lobby_matches = self.repository.find_group_lobbies(
                        self.identities[role].group_id,
                        self.identities[role].adapter_id,
                        invite_code,
                    )
                    group_lobbies = self.repository.find_group_lobbies(
                        self.identities[role].group_id,
                        self.identities[role].adapter_id,
                    )
                    connection = self.repository._connect()
                    try:
                        failed_run_row = connection.execute(
                            "SELECT run_id, kind, adapter_id, group_id, status, invite_code "
                            "FROM runs WHERE invite_code = ?",
                            (invite_code,),
                        ).fetchone()
                        failed_members = (
                            connection.execute(
                                "SELECT user_id, role, is_active FROM run_members "
                                "WHERE run_id = ? ORDER BY joined_at",
                                (failed_run_row["run_id"],),
                            ).fetchall()
                            if failed_run_row
                            else []
                        )
                    finally:
                        connection.close()
                    raise RuntimeError(
                        "simulator member could not join "
                        f"{role} to {self.domain_data.get('id', 'unknown')} "
                        f"in {group_id} (identity group="
                        f"{self.identities[role].group_id}, adapter="
                        f"{self.identities[role].adapter_id}, invite={invite_code}, "
                        f"matching_lobbies={len(lobby_matches)}, group_lobbies="
                        f"{[(item['invite_code'], item['status'], item['member_count']) for item in group_lobbies]}, "
                        f"run={dict(failed_run_row) if failed_run_row else None}, "
                        f"members={[dict(member) for member in failed_members]}): "
                        f"{joined.text}"
                    )
            for role in roles:
                before_summary = self._player_state_summary(role)
                ready = self.handler.ready(self._identity(role))
                self._record_player_command(
                    role,
                    "/鬼域 准备",
                    ready.text,
                    before_state=before_summary,
                    after_state=self._player_state_summary(role),
                )
                if "准备" not in ready.text and "已准备" not in ready.text:
                    raise RuntimeError(
                        f"simulator member could not ready: {ready.text}"
                    )
            before_summary = self._player_state_summary("leader")
            started = self.handler.start_party(self._identity("leader"))
            self._record_player_command(
                "leader",
                "/鬼域 开始任务",
                started.text,
                before_state=before_summary,
                after_state=self._player_state_summary("leader"),
            )
            run = self.repository.get_active_run(self.identities["leader"])
            if not run or run["status"] != "active":
                raise RuntimeError(f"simulator party could not start: {started.text}")

        run = self.repository.get_active_run(self.identities["leader"])
        if not run:
            raise RuntimeError("simulator run disappeared during setup")
        state = run["state"]
        state["rng"] = new_rng_state(self.seed)
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, self.run_id, run["version"], state
            )

    def _advance_simulated_day(self, allow_after_limit: bool = False) -> bool:
        if (
            self.simulated_day_rollovers >= _MAX_DAY_ROLLOVERS
            and not allow_after_limit
        ):
            return False
        snapshot = self._active_run()
        if not snapshot:
            return False
        profile_id = next(
            (
                pid
                for pid, player in snapshot["state"].get("players", {}).items()
                if pid in self.profile_ids.values()
                and player.get("alive", int(player.get("hp", 0)) > 0)
                and int(player.get("hp", 0)) > 0
            ),
            "",
        )
        if not profile_id:
            return False
        role = self._role_for_profile(profile_id)
        preview_identity = self._identity(role)
        before_summary = self._player_state_summary(role)
        preview = self.handler.rest(preview_identity)
        preview_record = {
            "actor_role": role,
            "preview_command": "/鬼域 休息",
            "preview_text": preview.text,
            "confirmation_command": "/鬼域 休息 确认",
            "confirmed": False,
        }
        self.rest_previews.append(preview_record)
        self._record_player_command(
            role,
            "/鬼域 休息",
            preview.text,
            event_type="rest_preview",
            available_commands=(
                ["/鬼域 休息 确认"] if "若确认" in preview.text else ()
            ),
            before_state=before_summary,
            after_state=self._player_state_summary(role),
        )
        if "若确认" not in preview.text:
            return False
        before = self._active_run()
        if not before:
            return False
        confirmation_identity = self._identity(role)
        before_confirmation_summary = self._player_state_summary(role)
        confirmation = self.handler.rest(confirmation_identity, "确认")
        preview_record["confirmation_text"] = confirmation.text
        after = self._active_run()
        if not after or after["version"] <= before["version"]:
            return False
        preview_record["confirmed"] = True
        action_sequence = int(
            after.get("state", {}).get("action_log_sequence", 0) or 0
        )
        if action_sequence:
            self._record_player_command(
                role,
                "/鬼域 休息 确认",
                confirmation.text,
                event_type="rest_confirmation",
                before_state=before_confirmation_summary,
                after_state=self._player_state_summary(role),
            )
            self.action_responses.append(
                {
                    "sequence": action_sequence,
                    "result_text": confirmation.text,
                }
            )
            preview_record["action_sequence"] = action_sequence
        self.simulated_day_rollovers += 1
        return True

    def _handle_daily_event(self, profile_id: str) -> str:
        role = self._role_for_profile(profile_id)
        identity = self._identity(role)
        profile = self.repository.get_profile(identity)
        if not profile:
            return "blocked"
        preview_key = _daily_event_preview_key(profile_id, profile["payload"])
        if preview_key in self.daily_event_previews:
            return "already_previewed"
        self.daily_event_previews.add(preview_key)

        before_summary = self._player_state_summary(role)
        event_response = self.handler.daily_event(identity)
        self._record_player_command(
            role,
            "/鬼域 今日",
            event_response.text,
            event_type="daily_event_preview",
            available_commands=[button.data["cmd"] for button in event_response.buttons],
            before_state=before_summary,
            after_state=self._player_state_summary(role),
        )
        if not event_response.buttons:
            return "no_event"

        profile = self.repository.get_profile(identity)
        if not profile:
            return "blocked"

        event_button = _daily_event_button_for_sample(
            event_response.buttons,
            _daily_event_choice_variant(
                self.seed,
                str(profile.get("payload", {})
                    .get("daily_event_state", {})
                    .get("event_id", "")),
                int(getattr(self, "daily_event_variant", self.choice_variant)),
            ),
        )
        command = event_button.data["cmd"].split(maxsplit=2)
        if len(command) < 3:
            return "blocked"
        event_state = profile.get("payload", {}).get("daily_event_state", {})
        is_skip = command[1:3] == ["今日", "跳过"]
        if is_skip:
            choice_id = "skip"
        else:
            event_payload = dict(profile.get("payload", {}))
            event_entry = ensure_daily_event(
                event_payload, self.registry, profile_id
            )
            if not event_entry:
                return "blocked"
            _event_text, available_choices = event_choice_view(
                event_payload, event_entry
            )
            matching_choices = [
                choice
                for choice in available_choices
                if str(choice.get("label", "")) == command[2]
            ]
            if len(matching_choices) != 1:
                return "blocked"
            choice_id = str(matching_choices[0]["id"])
        branch_choice = {
            "type": "daily_event",
            "parent_id": str(event_state.get("event_id", "")),
            "choice_id": choice_id,
        }
        accepted, message = self._submit(
            profile_id,
            {
                "type": "daily_event_skip" if is_skip else "daily_event_choice",
                "choice_id": choice_id,
            },
        )
        if accepted:
            self.branch_choices.append(branch_choice)
            memory_before = self._player_state_summary(role)
            memory_response = self.handler.dispatch(identity, "记忆")
            self._record_player_command(
                role,
                "/鬼域 记忆",
                memory_response.text,
                "campaign_memory_review",
                before_state=memory_before,
                after_state=self._player_state_summary(role),
            )
            return "handled"
        if "行动已用尽" in message or (
            "今日行动" in message and "用尽" in message
        ):
            return "rested" if self._advance_simulated_day() else "action_limit"
        return "blocked"

    def _active_run(self) -> dict[str, Any] | None:
        return self.repository.run_snapshot(self.run_id)

    def _player_state_summary(self, role: str) -> dict[str, Any] | None:
        identity = self.identities.get(role)
        if identity is None:
            return None
        profile = self.repository.get_profile(identity)
        if not profile:
            return None
        payload = profile.get("payload", {})
        daily = payload.get("daily", {})
        resources = payload.get("campaign_resources", {})
        case_history = payload.get("case_history", [])
        campaign_event_log = payload.get("campaign_event_log", [])
        last_case = case_history[-1] if isinstance(case_history, list) and case_history else None
        last_campaign_event = (
            campaign_event_log[-1]
            if isinstance(campaign_event_log, list) and campaign_event_log
            else None
        )
        case_fields = (
            "game_date",
            "domain_id",
            "domain_name",
            "difficulty",
            "outcome",
            "visited_nodes",
            "completed_objectives",
            "actions_taken",
            "days_rested",
            "discovered_rules",
            "investigation_choices",
            "dialogue_choices",
            "key_clues",
            "npc_relation_changes",
            "story_flags",
        )
        last_case_summary = (
            {key: last_case[key] for key in case_fields if key in last_case}
            if isinstance(last_case, dict)
            else None
        )
        summary: dict[str, Any] = {
            "completed_domain_count": len(payload.get("completed_domains", [])),
            "completed_domain_ids": list(payload.get("completed_domains", [])),
            "ascended": bool(payload.get("ascended", False)),
            "ending": payload.get("ending"),
            "case_history_count": len(case_history) if isinstance(case_history, list) else 0,
            "last_case": last_case_summary,
            "completed_epilogue_count": len(payload.get("completed_epilogues", [])),
            "owned_ghost_count": len(payload.get("owned_ghost_ids", [])),
            "active_ghost_ids": list(payload.get("active_ghost_ids", [])),
            "max_ghost_slots": int(payload.get("max_ghost_slots", 2)),
            "soul_shards": int(resources.get("soul_shards", 0)),
            "passed_days": int(payload.get("passed_days", 0)),
            "lifespan_days": int(payload.get("lifespan_days", 0)),
            "ghost_recovery": dict(payload.get("ghost_recovery", {})),
            "discovered_rule_count": len(payload.get("discovered_rules", [])),
            "npc_relations": dict(payload.get("npc_relations", {})),
            "relationship_stages": self.handler._profile_relation_lines(payload),
            "campaign_memory_count": len(payload.get("campaign_memories", [])),
            "campaign_event_log_count": len(campaign_event_log)
            if isinstance(campaign_event_log, list)
            else 0,
            "last_campaign_event": {
                key: last_campaign_event[key]
                for key in (
                    "date",
                    "event_id",
                    "event_name",
                    "choice_id",
                    "choice_label",
                    "outcome",
                    "receipt",
                )
                if key in last_campaign_event
            }
            if isinstance(last_campaign_event, Mapping)
            else None,
            "daily_actions_used": int(daily.get("used", 0))
            if isinstance(daily, dict)
            else 0,
        }
        run = self.repository.get_active_run(identity)
        if not run:
            return summary
        state = run.get("state", {})
        player = state.get("players", {}).get(str(profile.get("profile_id", "")), {})
        if player:
            run_payload = {
                **payload,
                "npc_relations": dict(
                    player.get("npc_relations", payload.get("npc_relations", {}))
                ),
            }
            run_relationship_stages = self.handler._profile_relation_lines(
                run_payload
            )
            route = state.get("route", {})
            node_ids = route.get("node_ids", [])
            node_index = int(route.get("node_index", 0) or 0)
            location_id = (
                str(node_ids[node_index])
                if isinstance(node_ids, list) and 0 <= node_index < len(node_ids)
                else ""
            )
            unit_ids = set(player.get("ghost_unit_ids", []))
            summary["run"] = {
                "domain_id": state.get("domain_id"),
                "difficulty": state.get("difficulty"),
                "phase": state.get("phase"),
                "location_id": location_id,
                "alive": bool(player.get("alive", int(player.get("hp", 0)) > 0)),
                "hp": int(player.get("hp", 0)),
                "san": int(player.get("san", 0)),
                "actions_taken": int(player.get("actions_taken", 0)),
                "inventory": dict(player.get("inventory", {})),
                "npc_relations": dict(player.get("npc_relations", {})),
                "relationship_stages": run_relationship_stages,
                "rest_days": int(state.get("days_rested", 0)),
                "ghosts": [
                    {
                        "ghost_id": str(unit.get("ghost_id", "")),
                        "name": str(unit.get("name", "")),
                        "hp": int(unit.get("hp", 0)),
                        "recovery": int(unit.get("recovery", 0)),
                        "loyalty": float(unit.get("loyalty", 0)),
                        "deadlocked": bool(unit.get("deadlocked", False)),
                        "rebelled": bool(unit.get("rebelled", False)),
                    }
                    for unit in state.get("ghost_units", [])
                    if unit.get("unit_id") in unit_ids
                    and unit.get("owner_profile_id")
                    == str(profile.get("profile_id", ""))
                ],
            }
        return summary

    def _record_player_command(
        self,
        role: str,
        command: str,
        result_text: str,
        event_type: str = "command",
        available_commands: Sequence[str] = (),
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
    ) -> None:
        if self.player_journal is None:
            return
        entry: dict[str, Any] = {
            "sequence": len(self.player_journal) + 1,
            "actor_role": role,
            "type": event_type,
            "command": command,
            "result_text": result_text,
        }
        if available_commands:
            entry["available_commands"] = list(available_commands)
        if before_state is not None:
            entry["before"] = before_state
        if after_state is not None:
            entry["after"] = after_state
        self.player_journal.append(entry)

    def _identity_for_profile(self, profile_id: str) -> Identity:
        for role, found in self.profile_ids.items():
            if found == profile_id:
                return self.identities[role]
        raise RuntimeError(f"no simulator identity for profile {profile_id!r}")

    def _submit(self, profile_id: str, action: dict[str, Any]) -> tuple[bool, str]:
        before = self._active_run()
        if not before:
            return False, "run disappeared"
        role = self._role_for_profile(profile_id)
        identity = self._identity(role)
        before_summary = self._player_state_summary(role)
        service = self.party if self.mode == "party" else self.solo
        response = service.perform_text_action(identity, action)
        after = self._active_run()
        accepted = bool(after and after["version"] > before["version"])
        self._record_player_command(
            role,
            service._command_for_action(before, action),
            response.text,
            "action" if accepted else "rejected_action",
            before_state=before_summary,
            after_state=self._player_state_summary(role),
        )
        if accepted:
            action_sequence = int(
                after.get("state", {}).get("action_log_sequence", 0) or 0
            )
            if action_sequence:
                self.action_responses.append(
                    {
                        "sequence": action_sequence,
                        "result_text": response.text,
                    }
                )
            return True, response.text
        return False, response.text

    def _role_for_profile(self, profile_id: str) -> str:
        for role, found in self.profile_ids.items():
            if found == profile_id:
                return role
        raise RuntimeError(f"unknown simulator profile {profile_id!r}")

    def _record_accepted_branch(
        self, state: Mapping[str, Any], action: Mapping[str, Any], accepted: bool
    ) -> None:
        if not accepted:
            return
        action_type = str(action.get("type", ""))
        if action_type == "story_choice":
            self.branch_choices.append(
                {
                    "type": "dialogue",
                    "parent_id": str(action.get("character_id", "")),
                    "choice_id": str(action.get("choice_id", "")),
                }
            )
        elif action_type == "investigate_approach":
            scene_id = str(action.get("scene_id", ""))
            self.branch_choices.append(
                {
                    "type": "investigation",
                    "parent_id": scene_id,
                    "choice_id": str(action.get("approach_id", "")),
                }
            )
            self.investigated_scenes.add(scene_id)
        elif action_type == "investigate":
            route = state.get("route", {})
            node_ids = route.get("node_ids", [])
            node_index = int(route.get("node_index", -1))
            if 0 <= node_index < len(node_ids):
                self.investigated_nodes.add(str(node_ids[node_index]))

    def _exploration_action(self, state: dict[str, Any]) -> dict[str, Any]:
        if self.mode == "party":
            explorer_id = current_explorer(state)
            if not explorer_id:
                raise RuntimeError("party has no current explorer")
        else:
            explorer_id = self.profile_ids["leader"]
        route = state.get("route", {})
        node_ids = route.get("node_ids", [])
        index = int(route.get("node_index", -1))
        if not 0 <= index < len(node_ids):
            return {"type": "forward"}
        location = str(node_ids[index])

        for character in self.registry.list_entries(
            "characters", self.domain.pack_id, self.domain.version
        ):
            text, choices = dialogue_view(character.data, state, explorer_id, location)
            del text
            if choices:
                choice = _choice_for_sample(choices, self.choice_variant)
                return {
                    "type": "story_choice",
                    "character_id": str(character.data["id"]),
                    "choice_id": str(choice["id"]),
                }

        stories = [
            entry.data
            for entry in self.registry.list_entries(
                "stories", self.domain.pack_id, self.domain.version
            )
        ]
        _text, investigation_choices = investigation_view(
            stories, state, explorer_id, location
        )
        available_scenes = {
            str(choice.get("scene_id", ""))
            for choice in investigation_choices
            if str(choice.get("scene_id", "")) not in self.investigated_scenes
        }
        if available_scenes:
            scene_id = sorted(available_scenes)[0]
            scene_choices = [
                choice
                for choice in investigation_choices
                if str(choice.get("scene_id", "")) == scene_id
            ]
            choice = _choice_for_sample(scene_choices, self.choice_variant)
            return {
                "type": "investigate_approach",
                "scene_id": scene_id,
                "approach_id": str(choice["id"]),
            }

        node = next(
            (
                item
                for item in self.domain_data.get("nodes", [])
                if str(item.get("id")) == location
            ),
            {},
        )
        clues = node.get("clues", [])
        if clues and location not in self.investigated_nodes:
            return {"type": "investigate"}
        if self.persistent_profiles:
            role = self._role_for_profile(explorer_id)
            profile = self.repository.get_profile(self.identities[role])
            if profile:
                deadlock_action = _deadlock_action(
                    self.registry,
                    state,
                    explorer_id,
                    profile.get("payload", {}),
                )
                if deadlock_action:
                    return deadlock_action
        return {"type": "forward"}

    def _battle_action(self, state: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        battle = state.get("battle", {})
        actor_id = str(battle.get("current_actor_id") or "")
        if actor_id.startswith("player:"):
            profile_id = actor_id.split(":", 1)[1]
            player = state.get("players", {}).get(profile_id, {})
            support_action = _support_item_action(
                self.registry, state, profile_id, actor_id
            )
            if support_action:
                return profile_id, support_action
            if int(player.get("hp", 0)) < int(player.get("max_hp", 0)):
                for item_id, quantity in player.get("inventory", {}).items():
                    if quantity <= 0:
                        continue
                    item = self.registry.get(
                        "items", str(item_id), state["pack_id"], state["pack_version"]
                    )
                    if item and any(
                        effect.get("type") == "heal"
                        for effect in item.data.get("effects", [])
                    ):
                        return profile_id, {
                            "type": "item",
                            "item_id": str(item_id),
                            "target_id": "player",
                        }
            return profile_id, {"type": "retreat"}
        actor = next(
            (
                unit
                for unit in state.get("ghost_units", [])
                if unit.get("unit_id") == actor_id
            ),
            None,
        )
        if not actor or actor.get("side") != "friendly":
            raise RuntimeError(
                f"simulator expected a friendly battle actor, got {actor_id!r}"
            )
        profile_id = str(actor.get("owner_profile_id", ""))
        player = state.get("players", {}).get(profile_id, {})
        slot = next(
            (
                index
                for index, unit_id in enumerate(
                    player.get("ghost_unit_ids", []), start=1
                )
                if unit_id == actor_id
            ),
            1,
        )
        enemies = [
            unit
            for unit in state.get("ghost_units", [])
            if unit.get("side") == "enemy" and int(unit.get("hp", 0)) > 0
        ]
        if not enemies:
            raise RuntimeError(
                "simulator requested an action after all enemies were defeated"
            )

        required_rules = {
            str(condition.get("rule_ref"))
            for goal in self.domain_data.get("goals", [])
            for condition in goal.get("conditions", [])
            if condition.get("type") in {"rule_discovered", "rule_countered"}
        }
        shared = state.get("shared", {})
        discovered = set(shared.get("discovered_rules", []))
        countered = shared.get("rule_counteractions", {})
        for enemy in enemies:
            ghost = self.registry.get(
                "ghosts",
                str(enemy.get("ghost_id", "")),
                str(enemy.get("ghost_pack_id") or state["pack_id"]),
                str(enemy.get("ghost_pack_version") or state["pack_version"]),
            )
            if not ghost:
                continue
            behavior = ghost.data.get("behavior", {})
            for rule in ghost.data.get("rules", []):
                rule_id = str(rule.get("id", ""))
                rule_is_required = rule_id in required_rules
                counteractions = set(rule.get("counteractions", []))
                if not rule_is_required and not counteractions.intersection(
                    {"damage_resets_counter", "set_distance_far", "illuminate", "golden_seal"}
                ):
                    continue
                goal_conditions = [
                    condition
                    for goal in self.domain_data.get("goals", [])
                    for condition in goal.get("conditions", [])
                ]
                counter_by_story_flag = any(
                    condition.get("type") == "story_flag_matches"
                    and condition.get("flag") == rule.get("story_flag_on_counteraction")
                    and condition.get("value") is True
                    for condition in goal_conditions
                )
                counter_by_rule = any(
                    condition.get("type") == "rule_countered"
                    and str(condition.get("rule_ref", "")) == rule_id
                    for condition in goal_conditions
                )
                if not countered.get(rule_id):
                    counter_name = str(behavior.get("counter_name", "knocks"))
                    count = int(enemy.get("counters", {}).get(counter_name, 0))
                    threshold = max(1, int(behavior.get("knocks_before_attack", 3)))
                    counter_is_due = (
                        counter_by_rule or counter_by_story_flag
                        or count >= max(1, threshold - 2)
                    )
                    if (
                        "damage_resets_counter" in counteractions
                        and count > 0
                        and counter_is_due
                    ):
                        counter_target = str(enemy.get("unit_id", ""))
                        ghost_data = self.registry.get(
                            "ghosts",
                            str(actor.get("ghost_id", "")),
                            str(actor.get("ghost_pack_id") or state["pack_id"]),
                            str(
                                actor.get("ghost_pack_version") or state["pack_version"]
                            ),
                        )
                        ready_skills = [
                            skill
                            for skill in (
                                ghost_data.data.get("skills", []) if ghost_data else []
                            )
                            if skill.get("type", "attack") == "attack"
                            and int(
                                actor.get("cooldowns", {}).get(skill.get("id", ""), 0)
                            )
                            == 0
                        ]
                        if ready_skills:
                            skill = max(
                                ready_skills,
                                key=lambda item: (
                                    float(item.get("power", 1)),
                                    str(item.get("id", "")),
                                ),
                            )
                            return profile_id, {
                                "type": "skill",
                                "slot": slot,
                                "skill_id": str(skill["id"]),
                                "target_id": counter_target,
                            }
                        return profile_id, {
                            "type": "attack",
                            "slot": slot,
                            "target_id": counter_target,
                        }
                    if (
                        "set_distance_far" in counteractions
                        and state.get("shared", {})
                        .get("environment", {})
                        .get("distance")
                        != "far"
                    ):
                        return profile_id, {"type": "escort_retreat", "slot": slot}
                    if (
                        "illuminate" in counteractions
                        and state.get("shared", {}).get("environment", {}).get("light")
                        == "dark"
                    ):
                        candle = next(
                            (
                                item_id
                                for item_id, quantity in player.get(
                                    "inventory", {}
                                ).items()
                                if quantity > 0
                                and any(
                                    effect.get("type") == "illuminate"
                                    for effect in (
                                        self.registry.get(
                                            "items",
                                            item_id,
                                            self.domain.pack_id,
                                            self.domain.version,
                                        )
                                        or type("Entry", (), {"data": {}})()
                                    ).data.get("effects", [])
                                )
                            ),
                            None,
                        )
                        if candle:
                            return profile_id, {
                                "type": "item",
                                "item_id": candle,
                                "target_id": str(enemy.get("unit_id", "")),
                            }
                    if (
                        "golden_seal" in counteractions
                        and int(enemy.get("status", {}).get("sealed", 0)) <= 0
                    ):
                        seal_item = next(
                            (
                                item_id
                                for item_id, quantity in player.get("inventory", {}).items()
                                if quantity > 0
                                and any(
                                    effect.get("type") == "apply_status"
                                    and effect.get("status") == "sealed"
                                    for effect in (
                                        self.registry.get(
                                            "items",
                                            str(item_id),
                                            state["pack_id"],
                                            state["pack_version"],
                                        )
                                        or type("Entry", (), {"data": {}})()
                                    ).data.get("effects", [])
                                )
                            ),
                            None,
                        )
                        if seal_item:
                            return profile_id, {
                                "type": "item",
                                "item_id": str(seal_item),
                                "target_id": str(enemy.get("unit_id", "")),
                            }
                if rule_is_required and rule_id not in discovered:
                    evidence = shared.get("rule_evidence", {}).get(
                        f"{enemy['unit_id']}:{rule_id}", {}
                    )
                    if not evidence.get("discovered"):
                        return profile_id, {
                            "type": "observe",
                            "slot": slot,
                            "target_id": str(enemy.get("unit_id", "")),
                            "rule_id": rule_id,
                        }

        support_action = _support_item_action(
            self.registry, state, profile_id, actor_id
        )
        if support_action:
            return profile_id, support_action

        guard_action = _guard_action(self.registry, state, profile_id, slot)
        if guard_action:
            return profile_id, guard_action

        if self.persistent_profiles:
            capture_action = _capture_action(
                self.registry, state, profile_id, enemies, slot
            )
            if capture_action:
                return profile_id, capture_action

        target = min(
            enemies,
            key=lambda unit: (int(unit.get("hp", 0)), str(unit.get("unit_id", ""))),
        )
        unit_ghost = self.registry.get(
            "ghosts",
            str(actor.get("ghost_id", "")),
            str(actor.get("ghost_pack_id") or state["pack_id"]),
            str(actor.get("ghost_pack_version") or state["pack_version"]),
        )
        skills = unit_ghost.data.get("skills", []) if unit_ghost else []
        ready = [
            skill
            for skill in skills
            if skill.get("type", "attack") == "attack"
            and int(actor.get("cooldowns", {}).get(skill.get("id", ""), 0)) == 0
        ]
        if ready:
            skill = max(
                ready,
                key=lambda item: (float(item.get("power", 1)), str(item.get("id", ""))),
            )
            return profile_id, {
                "type": "skill",
                "slot": slot,
                "skill_id": str(skill["id"]),
                "target_id": str(target.get("unit_id", "")),
            }
        return profile_id, {
            "type": "attack",
            "slot": slot,
            "target_id": str(target.get("unit_id", "")),
        }

    def run(self) -> str:
        for _step in range(_MAX_STEPS):
            snapshot = self._active_run()
            if not snapshot:
                return "blocked"
            state = snapshot["state"]
            if snapshot["status"] not in {"active", "lobby"}:
                phase = state.get("phase")
                return {
                    "extracted": "completed",
                    "dead": "dead",
                    "retreated": "retreated",
                }.get(str(phase), "blocked")

            phase = str(state.get("phase", ""))
            if phase == "explore" and self.include_events:
                profile_id = (
                    current_explorer(state)
                    if self.mode == "party"
                    else self.profile_ids["leader"]
                )
                if not profile_id:
                    if not living_profile_ids(state):
                        return "dead"
                    if self._advance_simulated_day():
                        continue
                    return "action_limit"
                event_result = self._handle_daily_event(str(profile_id))
                if event_result in {"handled", "rested"}:
                    continue
                if event_result == "action_limit":
                    return "action_limit"
                if event_result == "blocked":
                    return "blocked"
            if phase == "battle":
                profile_id, action = self._battle_action(state)
            elif phase == "extraction":
                living_ids = living_profile_ids(state)
                if not living_ids:
                    return "dead"
                leader_id = str(
                    state.get("party", {}).get("leader_profile_id")
                    or self.profile_ids["leader"]
                )
                profile_id = leader_id if leader_id in living_ids else living_ids[0]
                missing = missing_objectives(
                    self.domain_data,
                    state,
                    profile_id,
                )
                if missing:
                    if self.mode == "party":
                        explorer_id = current_explorer(state)
                        if explorer_id:
                            profile_id = explorer_id
                            action = self._exploration_action(state)
                        else:
                            profile_id = self.party._captain_id_for_run(snapshot, state)
                            action = {"type": "backtrack"}
                        if action.get("type") == "forward":
                            profile_id = self.party._captain_id_for_run(snapshot, state)
                            action = {"type": "backtrack"}
                    else:
                        profile_id = self.profile_ids["leader"]
                        action = self._exploration_action(state)
                        if action.get("type") == "forward":
                            action = {"type": "backtrack"}
                else:
                    action = {"type": "extract"}
            elif phase == "explore":
                profile_id = (
                    current_explorer(state)
                    if self.mode == "party"
                    else self.profile_ids["leader"]
                )
                if not profile_id:
                    if not living_profile_ids(state):
                        return "dead"
                    if self._advance_simulated_day():
                        continue
                    return "action_limit"
                action = self._exploration_action(state)
            elif phase == "dead":
                return "dead"
            elif phase == "retreated":
                return "retreated"
            else:
                return "blocked"

            ok, message = self._submit(str(profile_id), action)
            self._record_accepted_branch(state, action, accepted=ok)
            if not ok:
                if (
                    "行动已用尽" in message
                    or "今日行动" in message
                    and "用尽" in message
                ):
                    if self._advance_simulated_day():
                        continue
                    return "action_limit"
                if phase == "extraction" and "撤离条件" in message:
                    return "objective_blocked"
                return "blocked"
        return "timeout"


def _prepare_profile(
    handler: CommandHandler,
    repository: GameRepository,
    identity: Identity,
    domain: Any,
    ghost_id: str,
) -> str:
    handler.recruit(identity)
    profile = repository.get_profile(identity)
    if not profile:
        raise RuntimeError("chapter simulator could not create a profile")
    stable_id = _stable_profile_id(identity)
    if profile["profile_id"] != stable_id:
        with repository.transaction() as connection:
            connection.execute(
                "UPDATE profiles SET profile_id = ? WHERE profile_id = ?",
                (stable_id, profile["profile_id"]),
            )
        profile["profile_id"] = stable_id
    payload = dict(profile["payload"])
    required_clues = int(domain.data.get("unlock", {}).get("requires_clues", 0) or 0)
    legacy_clues = list(payload.get("legacy_clues", []))
    legacy_clues.extend(
        "chapter-sim-entry-prerequisite"
        for _ in range(max(0, required_clues - len(legacy_clues)))
    )
    payload.update(
        {
            "legacy_clues": legacy_clues,
            "owned_ghost_ids": [ghost_id],
            "starter_ghost_id": ghost_id,
            "starter_pack_id": domain.pack_id,
            "starter_pack_version": domain.version,
            "owned_ghost_refs": {
                ghost_id: {"pack_id": domain.pack_id, "pack_version": domain.version}
            },
            "active_ghost_ids": [ghost_id],
            "max_ghost_slots": 1,
            "unlocked_domains": list(
                set(payload.get("unlocked_domains", [])) | {str(domain.data["id"])}
            ),
            "unlocked_difficulties": {
                **payload.get("unlocked_difficulties", {}),
                str(domain.data["id"]): list(
                    (domain.data.get("difficulty_levels") or {"normal": {}}).keys()
                ),
            },
        }
    )
    with repository.transaction() as connection:
        repository.save_profile_payload_in(connection, profile["profile_id"], payload)
    return str(profile["profile_id"])


def simulate_chapter(
    registry: ContentRegistry,
    domain: Any,
    mode: str,
    difficulty: str,
    samples: int,
    seed: str,
    include_events: bool = False,
    party_size: int | None = None,
) -> dict[str, Any]:
    if samples < 1:
        raise ValueError("samples must be at least 1")
    if mode not in {"solo", "party"}:
        raise ValueError(f"unsupported chapter mode {mode!r}")
    if mode not in domain.data.get("supported_modes", []):
        raise ValueError(f"{domain.data['id']} does not support {mode}")
    party_config = domain.data.get("party_size", {})
    minimum_party_size = int(party_config.get("min", 2))
    if mode == "party":
        party_size = minimum_party_size if party_size is None else int(party_size)
        if not _party_size_supported(domain.data, party_size):
            raise ValueError(
                f"{domain.data['id']} party size must be between "
                f"{minimum_party_size} and {maximum_party_size}"
            )
    elif party_size is not None:
        raise ValueError("party_size can only be set for party mode")

    outcomes = Counter(
        {
            "completed": 0,
            "dead": 0,
            "retreated": 0,
            "action_limit": 0,
            "objective_blocked": 0,
            "blocked": 0,
            "timeout": 0,
        }
    )
    total_actions = 0
    total_participants = 0
    total_days_rested = 0
    total_soul_shards_delta = 0
    observed_branch_choices: set[tuple[str, str, str]] = set()
    ghost_id = _starter_id(registry, domain)
    with tempfile.TemporaryDirectory(prefix="ghost-chapter-sim-") as temp:
        repository = GameRepository(Path(temp) / "campaign.sqlite3")
        solo = SoloRunService(repository, registry)
        party = PartyRunService(repository, registry)
        handler = CommandHandler(repository, registry, solo, party)
        for sample in range(samples):
            group_id = f"sim-{domain.data['id']}-{mode}-{difficulty}-{sample}"
            trial_party_size = int(party_size or 1)
            roles = _party_roles(trial_party_size) if mode == "party" else ("leader",)
            identities = {
                role: Identity(
                    "aiocqhttp",
                    "aiocqhttp",
                    f"{seed[-8:]}-{sample}-{role}",
                    group_id if mode == "party" else "",
                    f"recruit-{sample}-{role}",
                )
                for role in roles
            }
            profile_ids = {
                role: _prepare_profile(
                    handler, repository, identities[role], domain, ghost_id
                )
                for role in roles
            }
            total_participants += len(roles)
            initial_soul_shards = {
                profile_id: int(
                    repository.get_profile(identities[role])["payload"]
                    .get("campaign_resources", {})
                    .get("soul_shards", 0)
                )
                for role, profile_id in profile_ids.items()
            }
            trial_seed = (
                f"{seed}:{domain.data['id']}:{domain.version}:{mode}:{difficulty}:"
                f"{party_size or 1}:{sample}"
            )
            with repository.transaction() as connection:
                for role in roles:
                    profile = repository.profile_in(connection, identities[role])
                    if not profile:
                        raise RuntimeError(
                            "chapter simulator profile disappeared before the trial"
                        )
                    payload = dict(profile["payload"])
                    payload["daily_event_seed"] = f"{trial_seed}:{role}"
                    payload["game_date_override"] = "2026-01-01"
                    repository.save_profile_payload_in(
                        connection, profile["profile_id"], payload
                    )
            difficulty_name = {"normal": "普通", "hard": "困难"}.get(
                difficulty, difficulty
            )
            mode_name = "团队" if mode == "party" else "单人"
            request = f"{domain.data.get('name', domain.data['id'])} {mode_name} {difficulty_name}"
            handler.open_run(identities["leader"], request)
            run = repository.get_active_run(identities["leader"])
            if not run:
                outcomes["blocked"] += 1
                continue
            if mode == "party":
                for role in roles[1:]:
                    joined = handler.join(identities[role], str(run["invite_code"]))
                    if "已加入" not in joined.text:
                        raise RuntimeError(
                            f"chapter simulator member could not join: {joined.text}"
                        )
                for role in roles:
                    ready = handler.ready(identities[role])
                    if "准备" not in ready.text and "已准备" not in ready.text:
                        raise RuntimeError(
                            f"chapter simulator member could not ready: {ready.text}"
                        )
                handler.start_party(identities["leader"])
                run = repository.get_active_run(identities["leader"])
                if not run or run["status"] != "active":
                    outcomes["blocked"] += 1
                    continue
            state = run["state"]
            state["rng"] = new_rng_state(trial_seed)
            with repository.transaction() as connection:
                repository.save_run_state_in(
                    connection, str(run["run_id"]), int(run["version"]), state
                )
            trial = _ChapterTrial.__new__(_ChapterTrial)
            trial.registry = registry
            trial.domain = domain
            trial.mode = mode
            trial.difficulty = difficulty
            trial.party_size = trial_party_size
            trial.repository = repository
            trial.solo = solo
            trial.party = party
            trial.handler = handler
            trial.sequence = 0
            trial.persistent_profiles = False
            trial.account_namespace = ""
            trial.action_namespace = f"chapter-sim-{sample}"
            trial.player_journal = None
            trial.identities = identities
            trial.profile_ids = profile_ids
            trial.investigated_nodes = set()
            trial.investigated_scenes = set()
            trial.choice_variant = sample
            trial.daily_event_variant = sample
            trial.branch_choices = []
            trial.action_responses = []
            trial.rest_previews = []
            trial.daily_event_previews = set()
            trial.include_events = include_events
            trial.simulated_day_rollovers = 0
            trial.domain_data = domain.data
            trial.ghost_id = ghost_id
            trial.seed = trial_seed
            trial.run_id = str(run["run_id"])
            outcomes[trial.run()] += 1
            observed_branch_choices.update(
                (
                    choice["type"],
                    choice["parent_id"],
                    choice["choice_id"],
                )
                for choice in trial.branch_choices
            )
            completed_run = repository.run_snapshot(trial.run_id)
            if completed_run:
                final_state = completed_run["state"]
                total_actions += sum(
                    int(player.get("actions_taken", 0))
                    for player in final_state.get("players", {}).values()
                )
                total_days_rested += int(final_state.get("days_rested", 0))
            for role, profile_id in profile_ids.items():
                final_profile = repository.get_profile(identities[role])
                if final_profile:
                    final_resources = final_profile["payload"].get(
                        "campaign_resources", {}
                    )
                    total_soul_shards_delta += int(
                        final_resources.get("soul_shards", 0)
                    ) - initial_soul_shards[profile_id]
    return {
        **dict(outcomes),
        "participants": total_participants,
        "actions_per_player": (
            total_actions / total_participants if total_participants else 0.0
        ),
        "days_rested_per_trial": total_days_rested / samples,
        "soul_shards_delta_per_player": (
            total_soul_shards_delta / total_participants
            if total_participants
            else 0.0
        ),
        "observed_branch_choices": len(observed_branch_choices),
        "branch_choices_json": json.dumps(
            [
                {"type": kind, "parent_id": parent_id, "choice_id": choice_id}
                for kind, parent_id, choice_id in sorted(observed_branch_choices)
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }


def _latest_domains(registry: ContentRegistry) -> list[Any]:
    latest: dict[str, Any] = {}
    for entry in registry.entries.values():
        if entry.content_type != "domains":
            continue
        domain_id = str(entry.data.get("id", ""))
        current = latest.get(domain_id)
        if current is None or ContentRegistry._version_key(
            entry.version
        ) > ContentRegistry._version_key(current.version):
            latest[domain_id] = entry
    return [latest[key] for key in sorted(latest)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--domain",
        default="seven_school",
        help="domain ID, or 'all' (default: seven_school)",
    )
    parser.add_argument("--mode", choices=("solo", "party", "both"), default="both")
    parser.add_argument(
        "--party-size",
        type=int,
        choices=(2, 3, 4),
        help="party size for party trials; defaults to each domain's configured minimum",
    )
    parser.add_argument(
        "--samples", type=int, default=50, help="trials per domain/mode/difficulty"
    )
    parser.add_argument(
        "--seed", default="ghost-domain-chapter-v1", help="base deterministic seed"
    )
    parser.add_argument(
        "--include-events",
        action="store_true",
        help="handle one affordable HQ event per player/game day",
    )
    args = parser.parse_args(argv)
    if args.samples < 1:
        parser.error("--samples must be at least 1")
    if not args.seed.strip():
        parser.error("--seed must not be empty")
    if args.party_size and args.mode == "solo":
        parser.error("--party-size requires --mode party or both")

    registry = ContentRegistry(
        Path(__file__).resolve().parents[1] / "content" / "packs"
    )
    issues = registry.load()
    if issues:
        for issue in issues:
            print(issue, file=sys.stderr)
        return 1
    domains = _latest_domains(registry)
    if args.domain != "all":
        domains = [entry for entry in domains if entry.data.get("id") == args.domain]
        if not domains:
            parser.error(f"unknown domain {args.domain!r}")
    excluded_party_size_domains = [
        str(domain.data.get("id", "unknown"))
        for domain in domains
        if args.mode in {"party", "both"}
        and "party" in domain.data.get("supported_modes", [])
        and args.party_size is not None
        and not _party_size_supported(domain.data, args.party_size)
    ]
    if args.domain != "all" and args.mode == "party" and excluded_party_size_domains:
        parser.error(
            f"{excluded_party_size_domains[0]} does not support party size {args.party_size}"
        )

    current_plugin_version = plugin_version(Path(__file__).resolve().parents[1])
    print(f"# plugin_version={current_plugin_version}")
    print(f"# python_version={platform.python_version()}")
    print(f"# platform={platform.platform()}")
    print(
        "# skipped_party_size_domains="
        + (
            ",".join(sorted(excluded_party_size_domains))
            if excluded_party_size_domains
            else "none"
        )
    )
    print(
        "# Full-chapter outcomes use the scripted reference policy; they are not a human win-rate prediction."
    )
    print(
        f"# samples_per_row={args.samples}; base_seed={args.seed}; include_events={args.include_events}; party_size={args.party_size or 'domain minimum'}; max_actions={_MAX_STEPS}; max_day_rollovers={_MAX_DAY_ROLLOVERS}"
    )
    print(
        "# Policy: one manifest starter ghost per player; sample index rotates among currently available event, dialogue, and investigation choices; choose one investigation approach per scene and collect each route's ordinary clue once; observe required goal rules and use recognizable configured counteractions; focus lowest-HP enemy with strongest ready attack skill. Full HP/SAN and mission kit per trial; rest uses the live revival and lifespan rules. Branch choices are reported as observed coverage, not proof that every conditional branch is reachable."
    )
    writer = csv.writer(sys.stdout)
    writer.writerow(
        [
            "domain_id",
            "pack_version",
            "mode",
            "party_size",
            "difficulty",
            "samples",
            *_OUTCOMES,
            "completion_rate",
            "completion_95ci_low",
            "completion_95ci_high",
            "mean_actions_per_player",
            "mean_rest_days",
            "mean_soul_shards_delta_per_player",
            "observed_branch_choices",
            "branch_choices_json",
        ]
    )
    for domain in domains:
        modes = [
            mode
            for mode in ("solo", "party")
            if mode in domain.data.get("supported_modes", [])
        ]
        if args.mode != "both":
            modes = [mode for mode in modes if mode == args.mode]
        difficulties = sorted(domain.data.get("difficulty_levels") or {"normal": {}})
        for mode in modes:
            if (
                mode == "party"
                and args.party_size is not None
                and not _party_size_supported(domain.data, args.party_size)
            ):
                continue
            for difficulty in difficulties:
                outcomes = simulate_chapter(
                    registry,
                    domain,
                    mode,
                    difficulty,
                    args.samples,
                    args.seed,
                    args.include_events,
                    args.party_size,
                )
                low, high = wilson_interval(outcomes["completed"], args.samples)
                row_party_size = (
                    (
                        args.party_size
                        or int(domain.data.get("party_size", {}).get("min", 2))
                    )
                    if mode == "party"
                    else 1
                )
                writer.writerow(
                    [
                        domain.data["id"],
                        domain.version,
                        mode,
                        row_party_size,
                        difficulty,
                        args.samples,
                        *(outcomes[name] for name in _OUTCOMES),
                        f"{outcomes['completed'] / args.samples:.4f}",
                        f"{low:.4f}",
                        f"{high:.4f}",
                        f"{outcomes['actions_per_player']:.2f}",
                        f"{outcomes['days_rested_per_trial']:.2f}",
                        f"{outcomes['soul_shards_delta_per_player']:.2f}",
                        outcomes["observed_branch_choices"],
                        outcomes["branch_choices_json"],
                    ]
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

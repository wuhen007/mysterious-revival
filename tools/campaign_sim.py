"""Simulate fresh profiles retaining progression across the main campaign.

Usage:
    python -m astrbot_plugin_ghost_domain.tools.campaign_sim --samples 20 --mode both

The scripted policy is a reproducible reference player, not a human win-rate
prediction. Each sample keeps its profile data, roster, recovery, and unlocks
between chapters and retries.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import platform
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..content_registry import ContentRegistry
from ..engine.models import Identity
from ..engine.ghost_control import stored_deadlocked_ghost_ids, stored_ghost_recovery
from ..engine.party import current_explorer
from ..engine.progression import domain_available, next_main_domain
from ..engine.recovery import DEFAULT_CONFIG
from ..modes.solo_run import SoloRunService
from ..modes.party_run import PartyRunService
from ..handlers.commands import CommandHandler
from ..storage.repository import GameRepository
from .build_info import plugin_version as read_plugin_version
from .chapter_sim import _ChapterTrial, _party_roles


def _record_player_command(
    journal: list[dict[str, Any]] | None,
    actor_role: str,
    command: str,
    result_text: str,
    event_type: str = "command",
    available_commands: list[str] | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> None:
    """Append a player-visible command and response without account identifiers."""
    if journal is None:
        return
    entry: dict[str, Any] = {
        "sequence": len(journal) + 1,
        "actor_role": actor_role,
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
    journal.append(entry)


def _player_state_summary(
    profile: Mapping[str, Any] | None,
    run: Mapping[str, Any] | None = None,
    relationship_lines: list[str] | None = None,
) -> dict[str, Any] | None:
    """Summarize player-visible campaign and active-run state for the journal."""
    if not profile:
        return None
    payload = profile.get("payload", {})
    resources = payload.get("campaign_resources", {})
    daily = payload.get("daily", {})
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
        "countered_rules",
        "investigation_choices",
        "dialogue_choices",
        "ending",
        "epilogue",
        "key_clues",
        "npc_relation_changes",
        "story_flags",
    )
    last_case_summary = (
        {key: last_case[key] for key in case_fields if key in last_case}
        if isinstance(last_case, Mapping)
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
        "deadlocked_ghost_ids": sorted(
            set(str(item) for item in payload.get("deadlocked_ghost_ids", []))
        ),
        "active_ghost_ids": list(payload.get("active_ghost_ids", [])),
        "max_ghost_slots": int(payload.get("max_ghost_slots", 2)),
        "soul_shards": int(resources.get("soul_shards", 0)),
        "passed_days": int(payload.get("passed_days", 0)),
        "lifespan_days": int(payload.get("lifespan_days", 0)),
        "ghost_recovery": dict(payload.get("ghost_recovery", {})),
        "discovered_rule_count": len(payload.get("discovered_rules", [])),
        "npc_relations": dict(payload.get("npc_relations", {})),
        "relationship_stages": list(relationship_lines or []),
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
        if isinstance(daily, Mapping)
        else 0,
    }
    if not run:
        return summary
    state = run.get("state", {})
    player = state.get("players", {}).get(str(profile.get("profile_id", "")), {})
    if player:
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
                and unit.get("owner_profile_id") == str(profile.get("profile_id", ""))
            ],
        }
    return summary


def _latest_domains(registry: ContentRegistry) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    for entry in registry.entries.values():
        if entry.content_type != "domains":
            continue
        domain_id = str(entry.data.get("id", ""))
        current = latest.get(domain_id)
        if current is None or registry._version_key(entry.version) > registry._version_key(
            current.version
        ):
            latest[domain_id] = entry
    return latest


def _completed_by_member(
    profiles: Mapping[str, Mapping[str, Any] | None], domain_id: str
) -> dict[str, bool]:
    """Report persisted chapter completion independently for each profile."""
    return {
        role: domain_id
        in (profile or {}).get("payload", {}).get("completed_domains", [])
        for role, profile in profiles.items()
    }


def _manage_campaign_formation(
    handler: CommandHandler,
    repository: GameRepository,
    identity: Identity,
    operation_id: str,
    actor_role: str,
    player_journal: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Use normal HQ commands to field captures and buy affordable slots."""
    changes: dict[str, Any] = {
        "formation_added": [],
        "recovery_recruited": [],
        "slots_purchased": 0,
    }
    while not repository.get_active_run(identity):
        profile = repository.get_profile(identity)
        if not profile:
            break
        before_summary = _player_state_summary(
            profile,
            relationship_lines=handler._profile_relation_lines(profile["payload"]),
        )
        payload = profile["payload"]
        owned_ids = [str(item) for item in payload.get("owned_ghost_ids", [])]
        active_value = payload.get("active_ghost_ids")
        fallback_ghost = str(
            payload.get("starter_ghost_id")
            or (owned_ids[0] if owned_ids else "")
        )
        active_ids = (
            [str(item) for item in active_value]
            if isinstance(active_value, list) and active_value
            else ([fallback_ghost] if fallback_ghost else [])
        )
        deadlocked_ids = stored_deadlocked_ghost_ids(payload)
        collapsed_ids = [
            ghost_id
            for ghost_id in active_ids
            if ghost_id not in deadlocked_ids
            and stored_ghost_recovery(payload, ghost_id)
            >= DEFAULT_CONFIG.collapse_threshold
        ]
        if collapsed_ids:
            before_owned = set(owned_ids)
            response = handler.recruit(identity, "恢复")
            updated_profile = repository.get_profile(identity)
            updated_owned = set(
                (updated_profile or {}).get("payload", {}).get("owned_ghost_ids", [])
            )
            _record_player_command(
                player_journal,
                actor_role,
                "/鬼域 开始 恢复",
                response.text,
                before_state=before_summary,
                after_state=_player_state_summary(
                    updated_profile,
                    relationship_lines=(
                        handler._profile_relation_lines(updated_profile["payload"])
                        if updated_profile
                        else []
                    ),
                ),
            )
            replacement_ids = sorted(updated_owned - before_owned)
            if response.text.startswith("✅ 恢复招募成功") and replacement_ids:
                changes["recovery_recruited"].extend(replacement_ids)
                continue
            break
        slots = max(1, min(6, int(payload.get("max_ghost_slots", 2))))
        if len(active_ids) >= slots and slots < 6:
            shards = int(
                payload.get("campaign_resources", {}).get("soul_shards", 0)
            )
            if shards >= 6:
                purchase_identity = Identity(
                    identity.adapter_id,
                    identity.adapter_name,
                    identity.user_id,
                    identity.group_id,
                    f"{operation_id}:slot:{slots}",
                )
                response = handler.purchase(purchase_identity, "槽位")
                purchased_profile = repository.get_profile(identity)
                _record_player_command(
                    player_journal,
                    actor_role,
                    "/鬼域 购买 槽位",
                    response.text,
                    before_state=before_summary,
                    after_state=_player_state_summary(
                        purchased_profile,
                        relationship_lines=(
                            handler._profile_relation_lines(
                                purchased_profile["payload"]
                            )
                            if purchased_profile
                            else []
                        ),
                    ),
                )
                if response.text.startswith("购买成功："):
                    changes["slots_purchased"] += 1
                    continue

        candidate = next(
            (
                ghost_id
                for ghost_id in owned_ids
                if ghost_id not in active_ids
                and (
                    ghost_id in deadlocked_ids
                    or stored_ghost_recovery(payload, ghost_id)
                    < DEFAULT_CONFIG.collapse_threshold
                )
            ),
            None,
        )
        if len(active_ids) >= slots or candidate is None:
            break
        response = handler.formation(identity, f"加入 {candidate}")
        updated_profile = repository.get_profile(identity)
        _record_player_command(
            player_journal,
            actor_role,
            f"/鬼域 编队 加入 {candidate}",
            response.text,
            before_state=before_summary,
            after_state=_player_state_summary(
                updated_profile,
                relationship_lines=(
                    handler._profile_relation_lines(updated_profile["payload"])
                    if updated_profile
                    else []
                ),
            ),
        )
        if not response.text.startswith("编队已更新："):
            break
        changes["formation_added"].append(candidate)
    return changes


def _close_unfinished_campaign_run(
    trial: _ChapterTrial,
    handler: CommandHandler,
    repository: GameRepository,
    identities: Mapping[str, Identity],
    player_journal: list[dict[str, Any]] | None,
    outcome: str,
) -> dict[str, Any] | None:
    """Finish a capped trial through ordinary rest and retreat commands.

    The campaign simulator may stop at its action/day cap while its game Run is
    still active. Retrying with the same persistent profiles would otherwise
    reopen that active Run under a later simulated group. Close it through the
    player's normal rest/retreat commands so profile settlement and membership
    release follow production code.
    """
    run = repository.run_snapshot(trial.run_id)
    if not run or run.get("status") not in {"active", "lobby"}:
        return None

    profile_roles = {profile_id: role for role, profile_id in trial.profile_ids.items()}
    cleanup: dict[str, Any] = {"triggering_outcome": outcome, "actions": []}
    previous_version = int(run.get("version", 0))

    for _step in range(100):
        run = repository.run_snapshot(trial.run_id)
        if not run or run.get("status") not in {"active", "lobby"}:
            cleanup["closed"] = True
            return cleanup

        state = run.get("state", {})
        state_players = state.get("players", {})
        actor_id = str((state.get("battle") or {}).get("current_actor_id", ""))
        actor_profile_id = (
            actor_id.split(":", 1)[1]
            if state.get("phase") == "battle" and actor_id.startswith("player:")
            else ""
        )
        player = state_players.get(actor_profile_id) if actor_profile_id else None
        if player and (
            not player.get("alive", int(player.get("hp", 0)) > 0)
            or int(player.get("hp", 0)) <= 0
        ):
            actor_profile_id = ""
        if actor_profile_id:
            role = profile_roles.get(actor_profile_id, "leader")
        elif run.get("kind") == "party":
            captain_profile_id = trial.party._captain_id_for_run(run, state)
            role = profile_roles.get(captain_profile_id, "leader")
            cleanup["captain_selection"] = {
                "selected_profile_id": captain_profile_id,
                "selected_role": role,
                "members": [
                    {
                        "profile_id": str(member.get("profile_id", "")),
                        "role": profile_roles.get(
                            str(member.get("profile_id", "")), "unknown"
                        ),
                        "user_id": str(member.get("user_id", "")),
                        "active": bool(member.get("is_active")),
                        "remaining": trial.party._member_remaining_actions(
                            run, state, member
                        ),
                    }
                    for member in run.get("members", [])
                ],
            }
        else:
            role = "leader"

        base_identity = identities[role]
        identity = Identity(
            base_identity.adapter_id,
            base_identity.adapter_name,
            base_identity.user_id,
            str(run.get("group_id", base_identity.group_id)),
            f"{trial.action_namespace}:cleanup:{len(cleanup['actions']) + 1}",
        )
        before_profile = repository.get_profile(identity)
        before_state = _player_state_summary(
            before_profile,
            run,
            handler._profile_relation_lines(before_profile["payload"])
            if before_profile
            else [],
        )
        response = handler.retreat(identity)
        after_run = repository.run_snapshot(trial.run_id)
        after_profile = repository.get_profile(identity)
        _record_player_command(
            player_journal,
            role,
            "/鬼域 撤退",
            response.text,
            event_type="retry_cleanup",
            before_state=before_state,
            after_state=_player_state_summary(
                after_profile,
                after_run,
                handler._profile_relation_lines(after_profile["payload"])
                if after_profile
                else [],
            ),
        )
        cleanup["actions"].append(
            {"command": "/鬼域 撤退", "actor_role": role, "result": response.text}
        )
        if not after_run or after_run.get("status") not in {"active", "lobby"}:
            cleanup["closed"] = True
            return cleanup

        current_version = int(after_run.get("version", 0))
        if current_version == previous_version:
            preview_identity = Identity(
                base_identity.adapter_id,
                base_identity.adapter_name,
                base_identity.user_id,
                str(after_run.get("group_id", base_identity.group_id)),
                f"{trial.action_namespace}:cleanup-rest-preview:{len(cleanup['actions'])}",
            )
            preview = handler.rest(preview_identity)
            cleanup["actions"].append(
                {"command": "/鬼域 休息", "actor_role": role, "result": preview.text}
            )
            if "若确认" not in preview.text:
                unfinished_roles = [
                    (member, trial.party._member_remaining_actions(run, state, member))
                    for member in run.get("members", [])
                    if run.get("kind") == "party"
                    and member.get("is_active")
                    and trial.party._member_remaining_actions(run, state, member) > 0
                ]
                if unfinished_roles:
                    if state.get("phase") == "extraction":
                        next_member = next(
                            member
                            for member, _remaining in unfinished_roles
                            if str(member.get("profile_id", ""))
                            == trial.party._captain_id_for_run(run, state)
                        )
                        action = {"type": "retreat"}
                        next_role = profile_roles.get(
                            str(next_member.get("profile_id", "")), role
                        )
                    elif state.get("phase") == "battle":
                        next_profile_id, action = trial._battle_action(state)
                        next_role = profile_roles.get(next_profile_id, role)
                    else:
                        action = trial._exploration_action(state)
                        next_role = trial._role_for_profile(
                            str(current_explorer(state) or "")
                        )
                    next_identity = identities[next_role]
                    cleanup_response = handler._adventure_action(
                        Identity(
                            next_identity.adapter_id,
                            next_identity.adapter_name,
                            next_identity.user_id,
                            str(run.get("group_id", next_identity.group_id)),
                            f"{trial.action_namespace}:cleanup-progress:{len(cleanup['actions'])}",
                        ),
                        action,
                    )
                    cleanup["actions"].append(
                        {
                            "command": "/鬼域 前进" if action["type"] == "forward" else "/鬼域 撤退",
                            "actor_role": next_role,
                            "result": cleanup_response.text,
                        }
                    )
                    previous_version = int(run.get("version", 0))
                    continue
                cleanup["blocked_reason"] = preview.text
                break
            confirmation_identity = Identity(
                base_identity.adapter_id,
                base_identity.adapter_name,
                base_identity.user_id,
                str(after_run.get("group_id", base_identity.group_id)),
                f"{trial.action_namespace}:cleanup-rest-confirm:{len(cleanup['actions'])}",
            )
            before_rest = repository.run_snapshot(trial.run_id)
            rest_response = handler.rest(confirmation_identity, "确认")
            after_rest = repository.run_snapshot(trial.run_id)
            cleanup["actions"].append(
                {
                    "command": "/鬼域 休息 确认",
                    "actor_role": role,
                    "result": rest_response.text,
                }
            )
            if not after_rest or (
                before_rest and int(after_rest.get("version", 0)) <= int(before_rest.get("version", 0))
            ):
                cleanup["blocked_reason"] = rest_response.text
                break
            trial.simulated_day_rollovers += 1
            previous_version = int(after_rest.get("version", 0))
        else:
            previous_version = current_version

    raise RuntimeError(
        "campaign simulator could not close an active capped run through player commands: "
        + json.dumps(cleanup, ensure_ascii=False)
    )


def _captured_in_run(
    state: Mapping[str, Any], profile_id: str, role: str, mode: str
) -> list[str]:
    captured_by_profile = state.get("captured_by_profile", {})
    if isinstance(captured_by_profile, Mapping) and profile_id in captured_by_profile:
        return [str(item) for item in captured_by_profile[profile_id]]
    if mode == "solo" and role == "leader":
        return [str(item) for item in state.get("captured_ghost_ids", [])]
    return []


def _deadlock_run_metrics(
    state: Mapping[str, Any],
    identities: Mapping[str, Identity],
    profile_ids: Mapping[str, str],
    mode: str,
) -> dict[str, dict[str, int]]:
    """Count accepted deadlock actions and successful pairs for one run."""
    roles_by_user_id = {
        identity.user_id: role for role, identity in identities.items()
    }
    attempts_by_role: Counter[str] = Counter()
    action_log = state.get("action_log", [])
    if isinstance(action_log, list):
        for entry in action_log:
            if not isinstance(entry, Mapping):
                continue
            action = entry.get("action", {})
            if not isinstance(action, Mapping) or action.get("type") != "deadlock":
                continue
            role = roles_by_user_id.get(str(entry.get("actor_user_id", "")))
            if role:
                attempts_by_role[role] += 1

    pairs_by_profile = state.get("deadlock_pairs_by_profile", {})
    metrics: dict[str, dict[str, int]] = {}
    for role in identities:
        if mode == "solo" and role == "leader":
            successful_pairs = int(state.get("deadlock_pairs", 0) or 0)
        elif isinstance(pairs_by_profile, Mapping):
            successful_pairs = int(
                pairs_by_profile.get(profile_ids.get(role, ""), 0) or 0
            )
        else:
            successful_pairs = 0
        metrics[role] = {
            "attempts": attempts_by_role[role],
            "successful_pairs": successful_pairs,
        }
    return metrics


def _campaign_play_metrics(
    mainline_attempts: list[dict[str, Any]],
    optional_results: list[dict[str, Any]],
    roles: tuple[str, ...],
) -> dict[str, Any]:
    """Summarize retries, outcomes, member eligibility, capture growth, and deadlock use."""
    optional_attempts = [
        attempt
        for result in optional_results
        if isinstance(result, dict)
        for attempt in result.get("attempts", [])
        if isinstance(attempt, dict)
    ]
    all_attempts = [*mainline_attempts, *optional_attempts]
    outcome_counts = Counter(str(item.get("outcome", "unknown")) for item in all_attempts)
    member_metrics = {
        role: {
            "settlement_eligible_attempts": 0,
            "mainline_chapter_clears": set(),
            "optional_chapter_clears": set(),
            "captured_ghost_ids": [],
            "deadlock_attempts": 0,
            "deadlock_successful_pairs": 0,
        }
        for role in roles
    }

    attempt_groups = [(False, mainline_attempts)]
    attempt_groups.extend(
        (
            True,
            [
                (str(result.get("domain_id", "unknown")), attempt)
                for attempt in result.get("attempts", [])
                if isinstance(attempt, dict)
            ],
        )
        for result in optional_results
        if isinstance(result, dict)
    )
    for is_optional, attempts in attempt_groups:
        for attempt in attempts:
            if is_optional:
                domain_id, attempt = attempt
            else:
                domain_id = str(attempt.get("domain_id", "unknown"))
            for role, member in attempt.get("members", {}).items():
                if role not in member_metrics or not isinstance(member, dict):
                    continue
                metrics = member_metrics[role]
                metrics["deadlock_attempts"] += int(
                    member.get("deadlock_attempts", 0) or 0
                )
                metrics["deadlock_successful_pairs"] += int(
                    member.get("deadlock_successful_pairs", 0) or 0
                )
                if member.get("eligible_for_settlement"):
                    metrics["settlement_eligible_attempts"] += 1
                if member.get("chapter_completed"):
                    key = "optional_chapter_clears" if is_optional else "mainline_chapter_clears"
                    metrics[key].add(domain_id)
                for ghost_id in member.get("captured_this_run", []):
                    if ghost_id not in metrics["captured_ghost_ids"]:
                        metrics["captured_ghost_ids"].append(ghost_id)

    for metrics in member_metrics.values():
        metrics["mainline_chapter_clears"] = len(metrics["mainline_chapter_clears"])
        metrics["optional_chapter_clears"] = len(metrics["optional_chapter_clears"])

    optional_retry_count = sum(
        max(0, int(attempt.get("attempt", 1)) - 1)
        for attempt in optional_attempts
    )
    mainline_retries_by_domain: Counter[str] = Counter()
    for attempt in mainline_attempts:
        domain_id = str(attempt.get("domain_id", "unknown"))
        if int(attempt.get("attempt", 1)) > 1:
            mainline_retries_by_domain[domain_id] += 1

    return {
        "attempt_outcomes": dict(sorted(outcome_counts.items())),
        "deadlock_attempts": sum(
            metrics["deadlock_attempts"] for metrics in member_metrics.values()
        ),
        "deadlock_successful_pairs": sum(
            metrics["deadlock_successful_pairs"]
            for metrics in member_metrics.values()
        ),
        "mainline_retry_count": sum(mainline_retries_by_domain.values()),
        "optional_retry_count": optional_retry_count,
        "optional_domains_completed": sum(
            result.get("status") == "completed"
            for result in optional_results
            if isinstance(result, dict)
        ),
        "optional_domains_incomplete": sum(
            result.get("status") != "completed"
            for result in optional_results
            if isinstance(result, dict)
        ),
        "member_metrics": member_metrics,
    }


def _run_action_trace(
    final_run: Mapping[str, Any] | None,
    identities: Mapping[str, Identity],
    command_builder: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
    action_responses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Export a privacy-minimized, ordered trace of accepted run actions."""
    if not final_run:
        return {"complete": False, "reason": "run snapshot unavailable", "actions": []}
    state = final_run.get("state", {})
    raw_actions = state.get("action_log", [])
    if not isinstance(raw_actions, list):
        raw_actions = []
    checkpoint_sequence = int(state.get("replay_checkpoint_sequence", 0) or 0)
    last_sequence = int(state.get("action_log_sequence", 0) or 0)
    sequences = [int(entry.get("sequence", 0)) for entry in raw_actions]
    complete = sequences == list(
        range(checkpoint_sequence + 1, last_sequence + 1)
    )
    role_by_user_id = {
        identity.user_id: role for role, identity in identities.items()
    }
    response_by_sequence = {
        int(item.get("sequence", 0)): str(item.get("result_text", ""))
        for item in (action_responses or [])
    }
    actions = []
    for entry in raw_actions:
        sequence = int(entry.get("sequence", 0))
        normalized_action = dict(entry.get("action", {}))
        trace_entry = {
            "sequence": sequence,
            "actor_role": role_by_user_id.get(
                str(entry.get("actor_user_id", "")), "unknown"
            ),
            "game_date": entry.get("game_date"),
            "passed_days": int(entry.get("passed_days", 0) or 0),
            "action": normalized_action,
        }
        if sequence in response_by_sequence:
            trace_entry["result_text"] = response_by_sequence[sequence]
        if command_builder:
            trace_entry["command"] = command_builder(
                dict(final_run), normalized_action
            )
        actions.append(trace_entry)
    return {
        "complete": complete,
        "checkpoint_sequence": checkpoint_sequence,
        "last_sequence": last_sequence,
        "actions": actions,
    }


def _campaign_sample(
    registry: ContentRegistry,
    domains: dict[str, Any],
    mode: str,
    difficulty: str,
    sample: int,
    seed: str,
    include_events: bool,
    party_size: int,
    max_attempts_per_domain: int,
    include_optional: bool,
    include_action_trace: bool = False,
    player_journal: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one new-profile campaign using ordinary command and service flows."""
    roles = _party_roles(party_size) if mode == "party" else ("leader",)
    account_namespace = f"{seed[-10:]}-{sample}"
    group_id = f"campaign-sim-{account_namespace}" if mode == "party" else ""
    identities = {
        role: Identity(
            "aiocqhttp",
            "aiocqhttp",
            f"{account_namespace}-{role}",
            group_id,
        )
        for role in roles
    }
    main_domains = [
        entry.data
        for entry in domains.values()
        if not entry.data.get("unlock", {}).get("optional", False)
    ]
    main_domains.sort(key=lambda domain: int(domain.get("chapter", 999)))
    optional_domains = sorted(
        (
            entry
            for entry in domains.values()
            if entry.data.get("unlock", {}).get("optional", False)
        ),
        key=lambda entry: (
            int(entry.data.get("chapter", 999)),
            str(entry.data.get("id", "")),
        ),
    )

    with tempfile.TemporaryDirectory(prefix="ghost-campaign-sim-") as directory:
        database_path = Path(directory) / "campaign.sqlite3"
        repository = GameRepository(database_path)
        solo = SoloRunService(repository, registry)
        party = PartyRunService(repository, registry)
        handler = CommandHandler(repository, registry, solo, party)
        command_builder = (
            party._command_for_action if mode == "party" else solo._command_for_action
        )
        simulation_setup: list[dict[str, Any]] = []
        for role, identity in identities.items():
            before_profile = repository.get_profile(identity)
            recruited = solo.recruit(
                identity, f"{seed}:campaign:{sample}:{role}:starter"
            )
            after_profile = repository.get_profile(identity)
            _record_player_command(
                player_journal,
                role,
                "/鬼域 开始",
                recruited.message,
                before_state=_player_state_summary(
                    before_profile,
                    relationship_lines=(
                        handler._profile_relation_lines(before_profile["payload"])
                        if before_profile
                        else []
                    ),
                ),
                after_state=_player_state_summary(
                    after_profile,
                    relationship_lines=(
                        handler._profile_relation_lines(after_profile["payload"])
                        if after_profile
                        else []
                    ),
                ),
            )
            if not recruited.ok:
                return {
                    "sample": sample,
                    "mode": mode,
                    "party_size": party_size,
                    "outcome": "recruitment_blocked",
                    "reason": recruited.message,
                    "chapters_completed": [],
                    "attempts": [],
                    **(
                        {"player_journal": list(player_journal or [])}
                        if include_action_trace
                        else {}
                    ),
                }
            profile = after_profile
            if not profile:
                raise RuntimeError("campaign simulator could not create a profile")
            payload = dict(profile["payload"])
            event_seed = f"{seed}:campaign:{sample}:{role}:events"
            game_date_override = "2026-01-01"
            payload["daily_event_seed"] = event_seed
            payload["game_date_override"] = game_date_override
            if include_action_trace:
                simulation_setup.append(
                    {
                        "actor_role": role,
                        "kind": "simulation_harness_profile_setup",
                        "player_command": False,
                        "purpose": "固定每日事件抽取和游戏日期，便于重复模拟",
                        "fields": {
                            "daily_event_seed": event_seed,
                            "game_date_override": game_date_override,
                        },
                    }
                )
            with repository.transaction() as connection:
                repository.save_profile_payload_in(
                    connection, str(profile["profile_id"]), payload
                )

        leader_identity = identities["leader"]
        leader_profile = repository.get_profile(leader_identity)
        if not leader_profile:
            raise RuntimeError("campaign leader profile is missing")
        attempts: list[dict[str, Any]] = []
        global_attempt = 0
        progression_blocked = False
        stop_reason = ""

        while True:
            leader_payload = repository.get_profile(leader_identity)["payload"]
            completed_before = set(leader_payload.get("completed_domains", []))
            next_domain = next_main_domain(leader_payload, main_domains)
            if next_domain is None:
                expected_ids = {str(domain["id"]) for domain in main_domains}
                progression_blocked = not expected_ids.issubset(completed_before)
                stop_reason = "unlock_chain_blocked" if progression_blocked else "ascended"
                break
            entry = domains[str(next_domain["id"])]
            chapter_cleared = False
            for retry in range(1, max_attempts_per_domain + 1):
                global_attempt += 1
                trial_seed = (
                    f"{seed}:campaign:{sample}:{entry.data['id']}:{retry}"
                )
                trial = _ChapterTrial(
                    registry,
                    entry,
                    mode,
                    difficulty,
                    trial_seed,
                    sample * max_attempts_per_domain + retry - 1,
                    database_path,
                    party_size=party_size if mode == "party" else None,
                    repository=repository,
                    persistent_profiles=True,
                    account_namespace=account_namespace,
                    action_namespace=f"campaign-{global_attempt}",
                    player_journal=player_journal,
                )
                trial.include_events = include_events
                trial.daily_event_variant = sample + global_attempt
                outcome = trial.run()
                retry_cleanup = _close_unfinished_campaign_run(
                    trial,
                    handler,
                    repository,
                    identities,
                    player_journal,
                    outcome,
                )
                final_run = repository.run_snapshot(trial.run_id)
                state = (final_run or {}).get("state", {})
                profile_growth = {}
                if final_run and final_run.get("status") not in {"active", "lobby"}:
                    profile_growth = {
                        role: _manage_campaign_formation(
                            handler,
                            repository,
                            identity,
                            f"{account_namespace}:{entry.data['id']}:{retry}:{role}",
                            role,
                            player_journal,
                        )
                        for role, identity in identities.items()
                    }
                leader_payload = repository.get_profile(leader_identity)["payload"]
                chapter_cleared = str(entry.data["id"]) in leader_payload.get(
                    "completed_domains", []
                )
                minimum_actions = int(
                    (entry.data.get("difficulty_levels") or {})
                    .get(difficulty, {})
                    .get("minimum_party_actions", 2)
                )
                member_profiles = {
                    role: repository.get_profile(identity)
                    for role, identity in identities.items()
                }
                deadlock_metrics_by_member = _deadlock_run_metrics(
                    state,
                    identities,
                    {
                        role: str(member_profile["profile_id"])
                        for role, member_profile in member_profiles.items()
                    },
                    mode,
                )
                completed_by_member = _completed_by_member(
                    member_profiles, str(entry.data["id"])
                )
                member_attempts = {}
                for role, identity in identities.items():
                    member_profile = member_profiles[role]
                    member_id = str(member_profile["profile_id"])
                    member_state = state.get("players", {}).get(member_id, {})
                    member_attempts[role] = {
                        "actions": int(member_state.get("actions_taken", 0)),
                        "eligible_for_settlement": int(member_state.get("actions_taken", 0))
                        >= minimum_actions,
                        "chapter_completed": completed_by_member[role],
                        "captured_this_run": _captured_in_run(
                            state, member_id, role, mode
                        ),
                        "deadlock_attempts": deadlock_metrics_by_member[role][
                            "attempts"
                        ],
                        "deadlock_successful_pairs": deadlock_metrics_by_member[
                            role
                        ]["successful_pairs"],
                        "owned_ghost_ids": list(
                            member_profile["payload"].get("owned_ghost_ids", [])
                        ),
                        "active_ghost_ids": list(
                            member_profile["payload"].get("active_ghost_ids", [])
                        ),
                        "max_ghost_slots": int(
                            member_profile["payload"].get("max_ghost_slots", 2)
                        ),
                    }
                attempt_record = {
                        "domain_id": str(entry.data["id"]),
                        "domain_name": str(entry.data.get("name", entry.data["id"])),
                        "pack_version": entry.version,
                        "difficulty": difficulty,
                        "attempt": retry,
                        "outcome": outcome,
                        "retry_cleanup": retry_cleanup,
                        "leader_completed": chapter_cleared,
                        "branch_choices": trial.branch_choices,
                        "actions": sum(
                            int(player.get("actions_taken", 0))
                            for player in state.get("players", {}).values()
                        ),
                        "rest_days": int(state.get("days_rested", 0)),
                        "members": member_attempts,
                        "profile_growth": profile_growth,
                    }
                if include_action_trace:
                    action_trace = _run_action_trace(
                        final_run,
                        identities,
                        command_builder,
                        trial.action_responses,
                    )
                    action_trace["rest_previews"] = list(trial.rest_previews)
                    attempt_record["action_trace"] = action_trace
                attempts.append(attempt_record)
                if chapter_cleared:
                    break
            if not chapter_cleared:
                progression_blocked = True
                stop_reason = "attempt_limit_reached"
                break
            leader_payload_after = repository.get_profile(leader_identity)["payload"]
            if set(leader_payload_after.get("completed_domains", [])) == completed_before:
                raise RuntimeError(
                    "campaign clear did not update persistent chapter progression"
                )

        leader_payload = repository.get_profile(leader_identity)["payload"]
        completed_domains = [
            str(domain["id"])
            for domain in main_domains
            if str(domain["id"]) in leader_payload.get("completed_domains", [])
        ]
        ascended = bool(leader_payload.get("ascended"))
        optional_results: list[dict[str, Any]] = []
        if include_optional and ascended:
            for entry in optional_domains:
                leader_payload = repository.get_profile(leader_identity)["payload"]
                if not domain_available(leader_payload, entry.data):
                    optional_results.append(
                        {
                            "domain_id": str(entry.data["id"]),
                            "domain_name": str(entry.data.get("name", entry.data["id"])),
                            "pack_version": entry.version,
                            "status": "locked",
                            "attempts": [],
                        }
                    )
                    continue
                optional_attempts = []
                all_members_completed = False
                for retry in range(1, max_attempts_per_domain + 1):
                    global_attempt += 1
                    trial = _ChapterTrial(
                        registry,
                        entry,
                        mode,
                        difficulty,
                        f"{seed}:campaign:{sample}:{entry.data['id']}:optional:{retry}",
                        sample * max_attempts_per_domain + retry - 1,
                        database_path,
                        party_size=party_size if mode == "party" else None,
                        repository=repository,
                        persistent_profiles=True,
                        account_namespace=account_namespace,
                        action_namespace=f"campaign-{global_attempt}",
                        player_journal=player_journal,
                    )
                    trial.include_events = include_events
                    trial.daily_event_variant = sample + global_attempt
                    outcome = trial.run()
                    retry_cleanup = _close_unfinished_campaign_run(
                        trial,
                        handler,
                        repository,
                        identities,
                        player_journal,
                        outcome,
                    )
                    final_run = repository.run_snapshot(trial.run_id)
                    optional_state = (final_run or {}).get("state", {})
                    profile_growth = {}
                    if final_run and final_run.get("status") not in {"active", "lobby"}:
                        profile_growth = {
                            role: _manage_campaign_formation(
                                handler,
                                repository,
                                identity,
                                f"{account_namespace}:{entry.data['id']}:optional:{retry}:{role}",
                                role,
                                player_journal,
                            )
                            for role, identity in identities.items()
                        }
                    minimum_actions = int(
                        (entry.data.get("difficulty_levels") or {})
                        .get(difficulty, {})
                        .get("minimum_party_actions", 2)
                    )
                    member_profiles = {
                        role: repository.get_profile(identity)
                        for role, identity in identities.items()
                    }
                    deadlock_metrics_by_member = _deadlock_run_metrics(
                        optional_state,
                        identities,
                        {
                            role: str(member_profile["profile_id"])
                            for role, member_profile in member_profiles.items()
                        },
                        mode,
                    )
                    completed_by_member = _completed_by_member(
                        member_profiles, str(entry.data["id"])
                    )
                    optional_members = {}
                    for role, identity in identities.items():
                        member_profile = member_profiles[role]
                        member_id = str(member_profile["profile_id"])
                        member_state = optional_state.get("players", {}).get(member_id, {})
                        member_payload = (member_profile or {}).get("payload", {})
                        optional_members[role] = {
                            "actions": int(member_state.get("actions_taken", 0)),
                            "eligible_for_settlement": int(
                                member_state.get("actions_taken", 0)
                            ) >= minimum_actions,
                            "chapter_completed": completed_by_member[role],
                            "epilogue_recorded": any(
                                isinstance(epilogue, dict)
                                and str(epilogue.get("domain_id", ""))
                                == str(entry.data["id"])
                                for epilogue in member_payload.get(
                                    "completed_epilogues", []
                                )
                            ),
                            "captured_this_run": _captured_in_run(
                                optional_state, member_id, role, mode
                            ),
                            "deadlock_attempts": deadlock_metrics_by_member[role][
                                "attempts"
                            ],
                            "deadlock_successful_pairs": deadlock_metrics_by_member[
                                role
                            ]["successful_pairs"],
                            "owned_ghost_ids": list(
                                member_payload.get("owned_ghost_ids", [])
                            ),
                            "active_ghost_ids": list(
                                member_payload.get("active_ghost_ids", [])
                            ),
                            "max_ghost_slots": int(
                                member_payload.get("max_ghost_slots", 2)
                            ),
                        }
                    all_members_completed = all(
                        member["chapter_completed"]
                        for member in optional_members.values()
                    )
                    optional_attempt_record = {
                            "domain_id": str(entry.data["id"]),
                            "domain_name": str(entry.data.get("name", entry.data["id"])),
                            "attempt": retry,
                            "outcome": outcome,
                            "retry_cleanup": retry_cleanup,
                            "all_members_completed": all_members_completed,
                            "members": optional_members,
                            "branch_choices": trial.branch_choices,
                            "actions": sum(
                                int(player.get("actions_taken", 0))
                                for player in optional_state.get("players", {}).values()
                            ),
                            "rest_days": int(
                                optional_state.get("days_rested", 0)
                            ),
                            "profile_growth": profile_growth,
                        }
                    if include_action_trace:
                        action_trace = _run_action_trace(
                            final_run,
                            identities,
                            command_builder,
                            trial.action_responses,
                        )
                        action_trace["rest_previews"] = list(trial.rest_previews)
                        optional_attempt_record["action_trace"] = action_trace
                    optional_attempts.append(optional_attempt_record)
                    if all_members_completed:
                        break
                optional_results.append(
                    {
                        "domain_id": str(entry.data["id"]),
                    "domain_name": str(entry.data.get("name", entry.data["id"])),
                        "pack_version": entry.version,
                        "status": "completed" if all_members_completed else "attempt_limit_reached",
                        "completed_members": [
                            role
                            for role, completed in _completed_by_member(
                                {
                                    role: repository.get_profile(identity)
                                    for role, identity in identities.items()
                                },
                                str(entry.data["id"]),
                            ).items()
                            if completed
                        ],
                        "incomplete_members": [
                            role
                            for role, completed in _completed_by_member(
                                {
                                    role: repository.get_profile(identity)
                                    for role, identity in identities.items()
                                },
                                str(entry.data["id"]),
                            ).items()
                            if not completed
                        ],
                        "attempts": optional_attempts,
                    }
                )

        profiles = {
            role: repository.get_profile(identity) for role, identity in identities.items()
        }
        member_progress = {
            role: {
                "mainline_completed": sum(
                    str(domain["id"])
                    in (profile or {}).get("payload", {}).get("completed_domains", [])
                    for domain in main_domains
                ),
                "mainline_completed_domains": [
                    str(domain["id"])
                    for domain in main_domains
                    if str(domain["id"])
                    in (profile or {}).get("payload", {}).get("completed_domains", [])
                ],
                "optional_completed_domains": [
                    str(entry.data["id"])
                    for entry in optional_domains
                    if str(entry.data["id"])
                    in (profile or {}).get("payload", {}).get("completed_domains", [])
                ],
                "ascended": bool(
                    (profile or {}).get("payload", {}).get("ascended", False)
                ),
                "owned_ghosts": list(
                    (profile or {}).get("payload", {}).get("owned_ghost_ids", [])
                ),
                "active_ghost_ids": list(
                    (profile or {}).get("payload", {}).get("active_ghost_ids", [])
                ),
                "max_ghost_slots": int(
                    (profile or {}).get("payload", {}).get("max_ghost_slots", 2)
                ),
                "ghost_recovery": dict(
                    (profile or {}).get("payload", {}).get("ghost_recovery", {})
                ),
                "soul_shards": int(
                    (profile or {}).get("payload", {})
                    .get("campaign_resources", {})
                    .get("soul_shards", 0)
                ),
                "passed_days": int(
                    (profile or {}).get("payload", {}).get("passed_days", 0)
                ),
                "lifespan_days": int(
                    (profile or {}).get("payload", {}).get("lifespan_days", 0)
                ),
            }
            for role, profile in profiles.items()
        }
        optional_attempt_count = sum(
            len(result["attempts"]) for result in optional_results
        )
        action_count = sum(int(item["actions"]) for item in attempts) + sum(
            int(attempt["actions"])
            for result in optional_results
            for attempt in result["attempts"]
        )
        rest_days = sum(int(item["rest_days"]) for item in attempts) + sum(
            int(attempt["rest_days"])
            for result in optional_results
            for attempt in result["attempts"]
        )
        play_metrics = _campaign_play_metrics(attempts, optional_results, roles)
        return {
            "sample": sample,
            "mode": mode,
            "party_size": party_size,
            "difficulty": difficulty,
            "mainline_expected": len(main_domains),
            "mainline_completed": len(completed_domains),
            "ascended": ascended,
            "outcome": stop_reason or ("ascended" if ascended else "campaign_incomplete"),
            "stop_reason": stop_reason,
            "campaign_progress": completed_domains,
            "attempt_count": len(attempts) + optional_attempt_count,
            "mainline_attempt_count": len(attempts),
            "optional_attempt_count": optional_attempt_count,
            "total_actions": action_count,
            "total_rest_days": rest_days,
            "play_metrics": play_metrics,
            "member_progress": member_progress,
            "owned_ghosts": {
                role: list((profile or {}).get("payload", {}).get("owned_ghost_ids", []))
                for role, profile in profiles.items()
            },
            "ghost_recovery": dict(leader_payload.get("ghost_recovery", {})),
            "passed_days": {
                role: int((profile or {}).get("payload", {}).get("passed_days", 0))
                for role, profile in profiles.items()
            },
            "attempts": attempts,
            "optional_results": optional_results,
            "progression_blocked": progression_blocked,
            **(
                {"player_journal": list(player_journal or [])}
                if include_action_trace
                else {}
            ),
            **(
                {"simulation_setup": simulation_setup}
                if include_action_trace
                else {}
            ),
        }


def simulate_campaigns(
    registry: ContentRegistry,
    mode: str,
    samples: int,
    seed: str,
    difficulty: str = "normal",
    include_events: bool = True,
    party_size: int = 2,
    max_attempts_per_domain: int = 3,
    include_optional: bool = True,
    trace_sample: int | None = None,
) -> list[dict[str, Any]]:
    """Simulate fresh profiles retaining progression across chapters.

    Args:
        registry: Loaded versioned game content.
        mode: Solo, party, or both is handled by the CLI.
        samples: Number of fresh campaign profiles or parties.
        seed: Deterministic base seed.
        difficulty: Difficulty used for every chapter attempt.
        include_events: Whether scripted players resolve affordable daily events.
        party_size: Party size for team campaigns.
        max_attempts_per_domain: Maximum attempts before recording a blocked campaign.
        include_optional: Whether to attempt available optional chapters after ascent.
        trace_sample: Zero-based sample index whose accepted actions should be exported.

    Returns:
        One persistent progression result per campaign sample.
    """
    if mode not in {"solo", "party"}:
        raise ValueError(f"unsupported campaign mode {mode!r}")
    if difficulty != "normal":
        raise ValueError("fresh-profile campaign simulations currently use normal difficulty")
    if samples < 1 or max_attempts_per_domain < 1:
        raise ValueError("samples and max_attempts_per_domain must be positive")
    if trace_sample is not None and not 0 <= trace_sample < samples:
        raise ValueError("trace_sample must identify a sample in the requested range")
    if mode == "party" and not 2 <= party_size <= 4:
        raise ValueError("party_size must be between 2 and 4")
    domains = _latest_domains(registry)
    return [
        _campaign_sample(
            registry,
            domains,
            mode,
            difficulty,
            sample,
            seed,
            include_events,
            party_size if mode == "party" else 1,
            max_attempts_per_domain,
            include_optional,
            sample == trace_sample,
            [] if sample == trace_sample else None,
        )
        for sample in range(samples)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--seed", default="ghost-domain-campaign-v1")
    parser.add_argument("--mode", choices=("solo", "party", "both"), default="both")
    parser.add_argument("--party-size", choices=(2, 3, 4), type=int, default=2)
    parser.add_argument("--max-attempts-per-domain", type=int, default=3)
    parser.add_argument("--no-events", action="store_true")
    parser.add_argument("--mainline-only", action="store_true")
    parser.add_argument(
        "--trace-sample",
        type=int,
        help="export accepted action traces for this 1-based sample number",
    )
    arguments = parser.parse_args(argv)
    if arguments.samples < 1 or arguments.max_attempts_per_domain < 1:
        parser.error("samples and max-attempts-per-domain must be positive")
    if arguments.trace_sample is not None and not (
        1 <= arguments.trace_sample <= arguments.samples
    ):
        parser.error("trace-sample must be between 1 and samples")

    registry = ContentRegistry(
        Path(__file__).resolve().parents[1] / "content" / "packs"
    )
    issues = registry.load()
    if issues:
        for issue in issues:
            print(issue, file=sys.stderr)
        return 1

    modes = ("solo", "party") if arguments.mode == "both" else (arguments.mode,)
    current_plugin_version = read_plugin_version(Path(__file__).resolve().parents[1])
    print(
        json.dumps(
            {
                "record_type": "metadata",
                "samples": arguments.samples,
                "seed": arguments.seed,
                "plugin_version": current_plugin_version,
                "python_version": platform.python_version(),
                "platform": platform.platform(),
                "modes": modes,
                "difficulty": "normal",
                "party_size": arguments.party_size,
                "include_events": not arguments.no_events,
                "include_optional": not arguments.mainline_only,
                "max_attempts_per_domain": arguments.max_attempts_per_domain,
                "trace_sample": arguments.trace_sample,
                "policy": "persistent fresh profiles follow the actual unlock chain; retries preserve recovery, resources, captures, permanent deadlock state, and formation; collapsed active ghosts are replaced through the recovery recruitment command after a run ends; rest uses the live preview and confirmation command flow; high-confidence captures are attempted and fielded through formation commands; affordable slots are purchased through the shop command; during friendly ghost turns, available support items are used for player HP at or below 50 percent, owned ghost HP at or below 35 percent, actor loyalty at or below 25, or player SAN at or below 25 percent; during a player desperation turn, use an available SAN item when SAN is at or below 25 percent before trying retreat; deadlock is attempted only when the success chance is at least 80 percent, SAN remains at least 30, and failure cannot immediately cause recovery collapse",
            },
            ensure_ascii=False,
        )
    )
    for mode in modes:
        for result in simulate_campaigns(
            registry,
            mode,
            arguments.samples,
            arguments.seed,
            "normal",
            not arguments.no_events,
            arguments.party_size,
            arguments.max_attempts_per_domain,
            not arguments.mainline_only,
            arguments.trace_sample - 1
            if arguments.trace_sample is not None
            else None,
        ):
            print(
                json.dumps(
                    {
                        "record_type": "campaign",
                        "plugin_version": current_plugin_version,
                        **result,
                    },
                    ensure_ascii=False,
                )
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Versioned, pure migrations for saved solo and party run states."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

CURRENT_RUN_SCHEMA_VERSION = 1


class RunMigrationError(ValueError):
    """Raised when a run state cannot be migrated without losing data."""


def _migrate_v0_to_v1(state: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(state)
    shared = migrated.get("shared", {})
    if not isinstance(shared, dict):
        raise RunMigrationError("shared must be an object")
    shared = dict(shared)
    defaults: dict[str, type] = {
        "discovered_rules": list,
        "rule_evidence": dict,
        "rule_counteractions": dict,
        "story_flags": dict,
        "environment": dict,
        "counters": dict,
        "triggered_events": list,
        "exploration_evidence": dict,
        "clues_found": list,
        "investigation_choices": dict,
        "investigation_choice_records": list,
        "dialogue_choices": dict,
        "dialogue_choice_records": list,
        "pending_profile_changes": dict,
        "pending_rewards": list,
        "pending_profile_effects": list,
        "resolved_encounters": list,
    }
    for field, expected_type in defaults.items():
        value = shared.get(field)
        if value is None:
            shared[field] = expected_type()
        elif not isinstance(value, expected_type):
            raise RunMigrationError(f"shared.{field} must be a {expected_type.__name__}")
    migrated["shared"] = shared

    for field, expected_type in (
        ("captured_ghost_ids", list),
        ("captured_by_profile", dict),
        ("action_log", list),
        ("pending_encounters", list),
    ):
        value = migrated.get(field)
        if value is None:
            migrated[field] = expected_type()
        elif not isinstance(value, expected_type):
            raise RunMigrationError(f"{field} must be a {expected_type.__name__}")

    action_log = migrated["action_log"]
    raw_sequence = migrated.get("action_log_sequence")
    if raw_sequence is None:
        sequences = []
        for entry in action_log:
            if not isinstance(entry, Mapping):
                raise RunMigrationError("action_log entries must be objects")
            sequence = entry.get("sequence", 0)
            if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
                raise RunMigrationError("action_log sequence must be a non-negative integer")
            sequences.append(sequence)
        raw_sequence = max(sequences, default=0)
    if isinstance(raw_sequence, bool) or not isinstance(raw_sequence, int) or raw_sequence < 0:
        raise RunMigrationError("action_log_sequence must be a non-negative integer")
    migrated["action_log_sequence"] = raw_sequence

    days_rested = migrated.get("days_rested", 0)
    if isinstance(days_rested, bool) or not isinstance(days_rested, int) or days_rested < 0:
        raise RunMigrationError("days_rested must be a non-negative integer")
    migrated["days_rested"] = days_rested

    deadlock_pairs = migrated.get("deadlock_pairs", 0)
    if isinstance(deadlock_pairs, bool) or not isinstance(deadlock_pairs, int) or deadlock_pairs < 0:
        raise RunMigrationError("deadlock_pairs must be a non-negative integer")
    migrated["deadlock_pairs"] = deadlock_pairs
    return migrated


_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: _migrate_v0_to_v1,
}


def migrate_run_state(state: Any) -> dict[str, Any]:
    """Return a migrated run state while preserving unknown fields.

    Args:
        state: Decoded JSON object from a persisted run.

    Returns:
        A migrated copy of the run state.

    Raises:
        RunMigrationError: If the state is malformed or uses a newer schema.
    """
    if not isinstance(state, Mapping):
        raise RunMigrationError("run state must be an object")

    migrated = dict(state)
    raw_version = migrated.get("run_schema_version", 0)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise RunMigrationError("run_schema_version must be an integer")
    if raw_version < 0:
        raise RunMigrationError("run_schema_version cannot be negative")
    if raw_version > CURRENT_RUN_SCHEMA_VERSION:
        raise RunMigrationError(
            f"run schema {raw_version} is newer than supported {CURRENT_RUN_SCHEMA_VERSION}"
        )

    version = raw_version
    while version < CURRENT_RUN_SCHEMA_VERSION:
        next_version = version + 1
        migration = _MIGRATIONS.get(next_version)
        if migration is None:
            raise RunMigrationError(f"missing run migration to version {next_version}")
        migrated = migration(migrated)
        migrated["run_schema_version"] = next_version
        version = next_version
    return migrated

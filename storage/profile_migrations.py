"""Versioned, pure migrations for player profile JSON payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from ..engine.campaign_memory import CAMPAIGN_EVENT_LOG_LIMIT

CURRENT_PROFILE_SCHEMA_VERSION = 7


class ProfileMigrationError(ValueError):
    """Raised when a profile cannot be safely migrated without data loss."""


def _migrate_v0_to_v1(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    completed_domains = migrated.get("completed_domains", [])
    if not isinstance(completed_domains, list):
        raise ProfileMigrationError("completed_domains must be a list")

    raw_clears = migrated.get("completed_difficulties", {})
    if not isinstance(raw_clears, dict):
        raise ProfileMigrationError("completed_difficulties must be an object")
    completed_difficulties = dict(raw_clears)
    for domain_id, difficulties in completed_difficulties.items():
        if not isinstance(difficulties, list):
            raise ProfileMigrationError(
                f"completed_difficulties[{domain_id!r}] must be a list"
            )
    for domain_id in completed_domains:
        completed_difficulties.setdefault(str(domain_id), ["normal"])

    migrated["completed_difficulties"] = completed_difficulties
    return migrated


def _migrate_v1_to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    expected_types = {
        "case_history": list,
        "npc_relations": dict,
        "daily_event_state": dict,
        "campaign_memories": list,
    }
    for field, expected_type in expected_types.items():
        value = migrated.get(field)
        if value is None:
            migrated[field] = expected_type()
        elif not isinstance(value, expected_type):
            raise ProfileMigrationError(f"{field} must be a {expected_type.__name__}")
    return migrated


def _migrate_v2_to_v3(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    history = migrated.get("daily_event_history")
    if history is None:
        migrated["daily_event_history"] = {}
    elif not isinstance(history, dict):
        raise ProfileMigrationError("daily_event_history must be a dict")
    return migrated


def _migrate_v3_to_v4(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    recovery_by_ghost = migrated.get("ghost_recovery")
    if recovery_by_ghost is None:
        migrated["ghost_recovery"] = {}
        return migrated
    if not isinstance(recovery_by_ghost, dict):
        raise ProfileMigrationError("ghost_recovery must be a dict")
    for ghost_id, recovery in recovery_by_ghost.items():
        if not isinstance(ghost_id, str) or not ghost_id:
            raise ProfileMigrationError("ghost_recovery keys must be non-empty strings")
        if isinstance(recovery, bool) or not isinstance(recovery, int):
            raise ProfileMigrationError(f"ghost_recovery[{ghost_id!r}] must be an integer")
        if not 0 <= recovery <= 100:
            raise ProfileMigrationError(f"ghost_recovery[{ghost_id!r}] must be between 0 and 100")
    return migrated


def _migrate_v4_to_v5(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    raw_deadlocked = migrated.get("deadlocked_ghost_ids")
    if raw_deadlocked is None:
        migrated["deadlocked_ghost_ids"] = []
        return migrated
    if not isinstance(raw_deadlocked, list):
        raise ProfileMigrationError("deadlocked_ghost_ids must be a list")
    deadlocked_ids: list[str] = []
    for ghost_id in raw_deadlocked:
        if not isinstance(ghost_id, str) or not ghost_id:
            raise ProfileMigrationError(
                "deadlocked_ghost_ids entries must be non-empty strings"
            )
        if ghost_id not in deadlocked_ids:
            deadlocked_ids.append(ghost_id)
    migrated["deadlocked_ghost_ids"] = deadlocked_ids
    return migrated


def _migrate_v5_to_v6(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    event_log = migrated.get("campaign_event_log")
    if event_log is None:
        migrated["campaign_event_log"] = []
    elif not isinstance(event_log, list):
        raise ProfileMigrationError("campaign_event_log must be a list")
    return migrated


def _migrate_v6_to_v7(payload: dict[str, Any]) -> dict[str, Any]:
    migrated = dict(payload)
    event_log = migrated.get("campaign_event_log")
    if event_log is None:
        migrated["campaign_event_log"] = []
    elif not isinstance(event_log, list):
        raise ProfileMigrationError("campaign_event_log must be a list")
    else:
        if any(not isinstance(record, Mapping) for record in event_log):
            raise ProfileMigrationError(
                "campaign_event_log entries must be objects"
            )
        migrated["campaign_event_log"] = [
            dict(record) for record in event_log[-CAMPAIGN_EVENT_LOG_LIMIT:]
        ]
    return migrated


_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: _migrate_v0_to_v1,
    2: _migrate_v1_to_v2,
    3: _migrate_v2_to_v3,
    4: _migrate_v3_to_v4,
    5: _migrate_v4_to_v5,
    6: _migrate_v5_to_v6,
    7: _migrate_v6_to_v7,
}


def migrate_profile_payload(payload: Any) -> dict[str, Any]:
    """Return a migrated copy; preserve unknown keys and never mutate input."""
    if not isinstance(payload, Mapping):
        raise ProfileMigrationError("profile payload must be an object")

    migrated = dict(payload)
    raw_version = migrated.get("profile_schema_version", 0)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise ProfileMigrationError("profile_schema_version must be an integer")
    if raw_version < 0:
        raise ProfileMigrationError("profile_schema_version cannot be negative")
    if raw_version > CURRENT_PROFILE_SCHEMA_VERSION:
        raise ProfileMigrationError(
            f"profile schema {raw_version} is newer than supported "
            f"{CURRENT_PROFILE_SCHEMA_VERSION}"
        )

    version = raw_version
    while version < CURRENT_PROFILE_SCHEMA_VERSION:
        next_version = version + 1
        migration = _MIGRATIONS.get(next_version)
        if migration is None:
            raise ProfileMigrationError(f"missing profile migration to version {next_version}")
        migrated = migration(migrated)
        migrated["profile_schema_version"] = next_version
        version = next_version
    return migrated

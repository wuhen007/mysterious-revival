from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
import time
from datetime import date as RealDate
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..content_registry import ContentRegistry
from ..engine.models import Identity
from ..modes.party_run import PartyRunService
from ..modes.solo_run import SoloRunService
from ..storage.repository import (
    REPLAY_ENGINE_VERSION,
    GameRepository,
    _run_state_fingerprint,
)
from .build_info import plugin_version


def replay_run(database_path: Path, run_id: str, packs_root: Path) -> dict[str, Any]:
    """Replay a saved run's normalized actions and compare state/result hashes.

    Args:
        database_path: SQLite campaign database containing the recorded run.
        run_id: Identifier of the run to replay.
        packs_root: Directory containing the pinned versioned content packs.

    Returns:
        A summary with the replay status and number of verified actions.
    """
    database_path = Path(database_path)
    source = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        row = source.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    finally:
        source.close()
    if row is None:
        return {
            "ok": False,
            "reason": f"run {run_id!r} was not found",
            "replayed_actions": 0,
        }

    final_state = json.loads(row["state_json"])
    initial_state = final_state.get("replay_initial_state")
    initial_profiles = final_state.get("replay_initial_profiles")
    action_log = final_state.get("action_log", [])
    checkpoint_sequence = int(final_state.get("replay_checkpoint_sequence", 0) or 0)
    if (
        not isinstance(initial_state, dict)
        or not isinstance(initial_profiles, list)
        or not action_log
        or checkpoint_sequence < 0
        or int(initial_state.get("action_log_sequence", 0)) != checkpoint_sequence
    ):
        return {
            "ok": False,
            "reason": "run has no complete replay snapshot",
            "replayed_actions": 0,
        }
    incompatible_actions = [
        int(entry.get("sequence", 0))
        for entry in action_log
        if entry.get("engine_version") != REPLAY_ENGINE_VERSION
    ]
    if incompatible_actions:
        return {
            "ok": False,
            "reason": (
                f"recorded engine version is incompatible with {REPLAY_ENGINE_VERSION} "
                f"at action {incompatible_actions[0]}"
            ),
            "replayed_actions": 0,
        }
    if [entry.get("sequence") for entry in action_log] != list(
        range(checkpoint_sequence + 1, checkpoint_sequence + len(action_log) + 1)
    ):
        return {
            "ok": False,
            "reason": "action log is incomplete or out of order",
            "replayed_actions": 0,
        }

    registry = ContentRegistry(Path(packs_root))
    issues = registry.load()
    if issues:
        return {
            "ok": False,
            "reason": f"content pack validation failed: {issues[0]}",
            "replayed_actions": 0,
        }
    if (
        registry.get(
            "domains",
            str(row["domain_id"]),
            str(row["pack_id"]),
            str(row["pack_version"]),
        )
        is None
    ):
        return {
            "ok": False,
            "reason": "the run's pinned content version is unavailable",
            "replayed_actions": 0,
        }

    first_date = next((entry for entry in action_log if entry.get("game_date")), None)
    fixed_base_date = None
    if first_date:
        fixed_base_date = RealDate.fromisoformat(
            str(first_date["game_date"])
        ) - timedelta(days=max(0, int(first_date.get("passed_days", 0))))

    with tempfile.TemporaryDirectory() as directory:
        replay_database = Path(directory) / "replay.sqlite3"
        repository = GameRepository(replay_database)
        now = time.time()
        original_date_overrides: dict[str, tuple[bool, Any]] = {}
        replay_state = json.loads(json.dumps(initial_state, ensure_ascii=False))
        replay_state.pop("action_log", None)
        replay_state.pop("replay_initial_state", None)
        replay_state.pop("replay_initial_profiles", None)
        replay_state.pop("replay_checkpoint_sequence", None)
        replay_state["action_log_sequence"] = checkpoint_sequence
        with repository.transaction() as connection:
            for profile in initial_profiles:
                profile_id = str(profile["profile_id"])
                replay_payload = dict(profile["payload"])
                had_date_override = "game_date_override" in replay_payload
                original_date_overrides[profile_id] = (
                    had_date_override,
                    replay_payload.get("game_date_override"),
                )
                if fixed_base_date:
                    replay_payload["game_date_override"] = fixed_base_date.isoformat()
                connection.execute(
                    "INSERT INTO profiles(profile_id, adapter_id, adapter_name, user_id, payload_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        profile_id,
                        str(profile["adapter_id"]),
                        str(profile["adapter_name"]),
                        str(profile["user_id"]),
                        repository._dump(replay_payload),
                        now,
                        now,
                    ),
                )
            connection.execute(
                "INSERT INTO runs(run_id, invite_code, kind, domain_id, pack_id, pack_version, adapter_id, group_id, "
                "leader_profile_id, status, version, state_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                (
                    str(row["run_id"]),
                    str(row["invite_code"]),
                    str(row["kind"]),
                    str(row["domain_id"]),
                    str(row["pack_id"]),
                    str(row["pack_version"]),
                    str(row["adapter_id"]),
                    str(row["group_id"]),
                    str(row["leader_profile_id"]),
                    repository._dump(replay_state),
                    now,
                    now,
                ),
            )
            for profile in initial_profiles:
                connection.execute(
                    "INSERT INTO run_members(run_id, profile_id, adapter_id, user_id, role, is_ready, is_active, joined_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(row["run_id"]),
                        str(profile["profile_id"]),
                        str(profile["adapter_id"]),
                        str(profile["user_id"]),
                        str(profile["role"]),
                        int(profile["is_ready"]),
                        int(profile["is_active"]),
                        now,
                    ),
                )

        profiles_by_user = {
            str(profile["user_id"]): profile for profile in initial_profiles
        }
        solo = SoloRunService(repository, registry)
        party = PartyRunService(repository, registry)
        for expected in action_log:
            sequence = int(expected["sequence"])
            current = repository.run_snapshot(str(row["run_id"]))
            if current is None:
                return {
                    "ok": False,
                    "reason": f"run disappeared before action {sequence}",
                    "replayed_actions": sequence - 1,
                }
            if _run_state_fingerprint(current["state"]) != expected.get(
                "state_before_sha256"
            ):
                return {
                    "ok": False,
                    "reason": f"state before action {sequence} did not match",
                    "replayed_actions": sequence - 1,
                }
            rng_counter = current["state"].get("rng", {}).get("counter")
            if rng_counter != expected.get("rng_counter_before"):
                return {
                    "ok": False,
                    "reason": f"random counter before action {sequence} did not match",
                    "replayed_actions": sequence - 1,
                }
            profile = profiles_by_user.get(str(expected.get("actor_user_id", "")))
            if profile is None:
                return {
                    "ok": False,
                    "reason": f"actor for action {sequence} is missing",
                    "replayed_actions": sequence - 1,
                }
            identity = Identity(
                str(row["adapter_id"]),
                str(profile["adapter_name"]),
                str(profile["user_id"]),
                str(row["group_id"]),
                f"replay-{sequence}",
            )
            service = party if row["kind"] == "party" else solo
            service.perform_text_action(identity, dict(expected["action"]))
            current = repository.run_snapshot(str(row["run_id"]))
            if current is None:
                return {
                    "ok": False,
                    "reason": f"run disappeared after action {sequence}",
                    "replayed_actions": sequence - 1,
                }
            state = current["state"]
            if _run_state_fingerprint(state) != expected.get("state_after_sha256"):
                return {
                    "ok": False,
                    "reason": f"state after action {sequence} did not match",
                    "replayed_actions": sequence - 1,
                }
            if int(state.get("action_log_sequence", 0)) != sequence:
                return {
                    "ok": False,
                    "reason": f"action {sequence} was not accepted during replay",
                    "replayed_actions": sequence - 1,
                }
            action_id = hashlib.sha256(
                f"{identity.adapter_id}:{identity.user_id}:{identity.group_id}:{identity.message_id}".encode()
            ).hexdigest()
            connection = repository._connect()
            try:
                receipt = connection.execute(
                    "SELECT result_json FROM action_receipts WHERE action_id = ?",
                    (action_id,),
                ).fetchone()
            finally:
                connection.close()
            if receipt is None:
                return {
                    "ok": False,
                    "reason": f"action {sequence} did not produce a receipt",
                    "replayed_actions": sequence - 1,
                }
            result_message = str(json.loads(receipt["result_json"]).get("message", ""))
            result_hash = hashlib.sha256(result_message.encode("utf-8")).hexdigest()
            if result_hash != expected.get("result_sha256"):
                return {
                    "ok": False,
                    "reason": f"result for action {sequence} did not match",
                    "replayed_actions": sequence - 1,
                }
            expected_profile_hashes = expected.get("profile_payload_hashes", {})
            connection = repository._connect()
            try:
                profile_rows = connection.execute(
                    "SELECT profile_id, payload_json FROM profiles WHERE profile_id IN "
                    "(SELECT profile_id FROM run_members WHERE run_id = ?)",
                    (str(row["run_id"]),),
                ).fetchall()
            finally:
                connection.close()
            for profile_row in profile_rows:
                profile_payload = json.loads(profile_row["payload_json"])
                had_date_override, original_date_override = original_date_overrides.get(
                    str(profile_row["profile_id"]), (False, None)
                )
                if had_date_override:
                    profile_payload["game_date_override"] = original_date_override
                else:
                    profile_payload.pop("game_date_override", None)
                profile_json = json.dumps(
                    profile_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                profile_hash = hashlib.sha256(profile_json.encode("utf-8")).hexdigest()
                if profile_hash != expected_profile_hashes.get(
                    str(profile_row["profile_id"])
                ):
                    return {
                        "ok": False,
                        "reason": f"profile state after action {sequence} did not match",
                        "replayed_actions": sequence - 1,
                    }

        replayed_run = repository.run_snapshot(str(row["run_id"]))
        if replayed_run is None:
            return {
                "ok": False,
                "reason": "run disappeared after replay",
                "replayed_actions": len(action_log),
            }
        if replayed_run["status"] != row["status"]:
            return {
                "ok": False,
                "reason": (
                    "final run status did not match "
                    f"(recorded {row['status']}, replayed {replayed_run['status']})"
                ),
                "replayed_actions": len(action_log),
            }

    return {
        "ok": True,
        "reason": "all recorded actions reproduced",
        "replayed_actions": len(action_log),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Replay and verify a recorded solo or team run."
    )
    parser.add_argument("database", type=Path, help="Campaign SQLite database path")
    parser.add_argument("run_id", help="Run ID recorded in the campaigns table")
    arguments = parser.parse_args()
    packs_root = Path(__file__).resolve().parents[1] / "content" / "packs"
    result = replay_run(arguments.database, arguments.run_id, packs_root)
    result["plugin_version"] = plugin_version(Path(__file__).resolve().parents[1])
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

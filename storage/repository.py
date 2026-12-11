from __future__ import annotations
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from ..engine.models import ActionResult, Identity
from ..engine.daily import initialize as initialize_daily
from .profile_migrations import (
    CURRENT_PROFILE_SCHEMA_VERSION,
    ProfileMigrationError,
    migrate_profile_payload,
)
from .run_migrations import (
    CURRENT_RUN_SCHEMA_VERSION,
    RunMigrationError,
    migrate_run_state,
)

_SCHEMA_VERSION = 1
_RUN_HISTORY_DAYS = 90
_RUN_HISTORY_PER_PROFILE = 100
_ACTION_RECEIPT_RETENTION_DAYS = 30
_SCHEMA = "\nCREATE TABLE IF NOT EXISTS profiles (\n    profile_id TEXT PRIMARY KEY,\n    adapter_id TEXT NOT NULL,\n    adapter_name TEXT NOT NULL,\n    user_id TEXT NOT NULL,\n    payload_json TEXT NOT NULL,\n    created_at REAL NOT NULL,\n    updated_at REAL NOT NULL,\n    UNIQUE (adapter_id, user_id)\n);\nCREATE TABLE IF NOT EXISTS runs (\n    run_id TEXT PRIMARY KEY,\n    invite_code TEXT NOT NULL UNIQUE,\n    kind TEXT NOT NULL CHECK (kind IN ('solo', 'party')),\n    domain_id TEXT NOT NULL,\n    pack_id TEXT NOT NULL,\n    pack_version TEXT NOT NULL,\n    adapter_id TEXT NOT NULL,\n    group_id TEXT NOT NULL,\n    leader_profile_id TEXT NOT NULL REFERENCES profiles(profile_id),\n    status TEXT NOT NULL CHECK (status IN ('lobby', 'active', 'abandoned', 'ended')),\n    version INTEGER NOT NULL DEFAULT 1,\n    state_json TEXT NOT NULL,\n    created_at REAL NOT NULL,\n    updated_at REAL NOT NULL\n);\nCREATE TABLE IF NOT EXISTS run_members (\n    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,\n    profile_id TEXT NOT NULL REFERENCES profiles(profile_id),\n    adapter_id TEXT NOT NULL,\n    user_id TEXT NOT NULL,\n    role TEXT NOT NULL CHECK (role IN ('leader', 'member')),\n    is_ready INTEGER NOT NULL DEFAULT 0 CHECK (is_ready IN (0, 1)),\n    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),\n    joined_at REAL NOT NULL,\n    PRIMARY KEY (run_id, profile_id)\n);\nCREATE UNIQUE INDEX IF NOT EXISTS one_active_run_per_user\n    ON run_members(adapter_id, user_id) WHERE is_active = 1;\nCREATE INDEX IF NOT EXISTS run_members_by_user\n    ON run_members(adapter_id, user_id, is_active);\nCREATE INDEX IF NOT EXISTS runs_by_group_status\n    ON runs(group_id, status, created_at);\nCREATE TABLE IF NOT EXISTS pending_actions (\n    action_id TEXT PRIMARY KEY,\n    adapter_id TEXT NOT NULL,\n    user_id TEXT NOT NULL,\n    group_id TEXT NOT NULL,\n    action TEXT NOT NULL,\n    payload_json TEXT NOT NULL,\n    expires_at REAL NOT NULL,\n    created_at REAL NOT NULL\n);\nCREATE TABLE IF NOT EXISTS action_receipts (\n    action_id TEXT PRIMARY KEY,\n    adapter_id TEXT NOT NULL,\n    user_id TEXT NOT NULL,\n    group_id TEXT NOT NULL,\n    result_json TEXT NOT NULL,\n    created_at REAL NOT NULL\n);\n"
ActionHandler = Callable[[sqlite3.Connection, dict[str, Any]], ActionResult]
REPLAY_ENGINE_VERSION = "3.0-replay-4"


def _run_state_fingerprint(state: dict[str, Any]) -> str:
    ignored = {
        "action_log",
        "action_log_sequence",
        "replay_initial_state",
        "replay_initial_profiles",
        "replay_checkpoint_sequence",
    }
    canonical_state = {key: value for key, value in state.items() if key not in ignored}
    serialized = json.dumps(
        canonical_state, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class RepositoryError(RuntimeError):
    pass


class GameRepository:
    """Small transactional SQLite repository for profile and run routing."""

    def __init__(self, database_path: Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=5, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _SCHEMA_VERSION:
                raise RepositoryError(
                    f"database schema {version} is newer than supported {_SCHEMA_VERSION}"
                )
            connection.executescript(_SCHEMA)
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        finally:
            connection.close()
        self.migrate_profiles()
        self.migrate_runs()
        self.cleanup_history()

    def migrate_runs(self) -> dict[str, Any]:
        """Back up and transactionally migrate saved run-state payloads."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT run_id, state_json FROM runs ORDER BY run_id"
            ).fetchall()
            migrations: list[tuple[str, str]] = []
            for row in rows:
                run_id = str(row["run_id"])
                try:
                    state = json.loads(row["state_json"])
                    migrated = migrate_run_state(state)
                except (json.JSONDecodeError, RunMigrationError) as exc:
                    raise RepositoryError(
                        f"副本 {run_id} 无法安全迁移；未修改任何副本。"
                    ) from exc
                if migrated != state:
                    migrations.append((run_id, self._dump(migrated)))

            if not migrations:
                connection.commit()
                return {"migrated_runs": 0, "backup_path": None}

            backup_path = self._backup_database_in(
                f"run-v{CURRENT_RUN_SCHEMA_VERSION}"
            )
            for run_id, state_json in migrations:
                cursor = connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (state_json, run_id),
                )
                if cursor.rowcount != 1:
                    raise RepositoryError(
                        f"副本 {run_id} 在迁移期间消失；事务已回滚。"
                    )
            connection.commit()
            return {
                "migrated_runs": len(migrations),
                "backup_path": str(backup_path),
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def cleanup_history(self, now: float | None = None) -> dict[str, int]:
        """Prune expired receipts and terminal runs while retaining active work.

        Args:
            now: Optional epoch timestamp used to determine retention cutoffs.

        Returns:
            Counts of deleted pending actions, receipts, and runs.
        """
        current_time = time.time() if now is None else float(now)
        run_cutoff = current_time - _RUN_HISTORY_DAYS * 86400
        receipt_cutoff = current_time - _ACTION_RECEIPT_RETENTION_DAYS * 86400
        with self.transaction() as connection:
            pending_cursor = connection.execute(
                "DELETE FROM pending_actions WHERE expires_at < ?", (current_time,)
            )
            receipt_cursor = connection.execute(
                "DELETE FROM action_receipts WHERE created_at < ?", (receipt_cutoff,)
            )
            rows = connection.execute(
                "SELECT r.run_id, r.updated_at, m.profile_id FROM runs r "
                "JOIN run_members m ON m.run_id = r.run_id "
                "WHERE r.status NOT IN ('lobby', 'active') AND r.updated_at >= ? "
                "ORDER BY r.updated_at DESC, r.run_id",
                (run_cutoff,),
            ).fetchall()
            retained_run_ids: set[str] = set()
            retained_by_profile: dict[str, int] = {}
            for row in rows:
                profile_id = str(row["profile_id"])
                retained_count = retained_by_profile.get(profile_id, 0)
                if retained_count >= _RUN_HISTORY_PER_PROFILE:
                    continue
                retained_by_profile[profile_id] = retained_count + 1
                retained_run_ids.add(str(row["run_id"]))

            connection.execute(
                "CREATE TEMP TABLE retained_run_history (run_id TEXT PRIMARY KEY)"
            )
            connection.executemany(
                "INSERT INTO retained_run_history(run_id) VALUES (?)",
                ((run_id,) for run_id in retained_run_ids),
            )
            run_cursor = connection.execute(
                "DELETE FROM runs WHERE status NOT IN ('lobby', 'active') "
                "AND run_id NOT IN (SELECT run_id FROM retained_run_history)"
            )
            connection.execute("DROP TABLE retained_run_history")
            return {
                "pending_actions": max(0, pending_cursor.rowcount),
                "action_receipts": max(0, receipt_cursor.rowcount),
                "runs": max(0, run_cursor.rowcount),
            }

    def ensure_profile(self, identity: Identity) -> tuple[dict[str, Any], bool]:
        with self.transaction() as connection:
            return self.ensure_profile_in(connection, identity)

    def ensure_profile_in(
        self, connection: sqlite3.Connection, identity: Identity
    ) -> tuple[dict[str, Any], bool]:
        row = connection.execute(
            "SELECT * FROM profiles WHERE adapter_id = ? AND user_id = ?",
            (identity.adapter_id, identity.user_id),
        ).fetchone()
        if row:
            return self._profile_dict(row), False
        now = time.time()
        profile_id = uuid.uuid4().hex
        payload = {
            "profile_schema_version": CURRENT_PROFILE_SCHEMA_VERSION,
            "passed_days": 0,
            "recruitment_status": "pending",
            "owned_ghost_ids": [],
            "ghost_recovery": {},
            "discovered_rules": [],
            "case_history": [],
            "npc_relations": {},
            "daily_event_state": {},
            "daily_event_history": {},
            "campaign_memories": [],
            "campaign_event_log": [],
        }
        initialize_daily(payload)
        connection.execute(
            "INSERT INTO profiles(profile_id, adapter_id, adapter_name, user_id, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                profile_id,
                identity.adapter_id,
                identity.adapter_name,
                identity.user_id,
                self._dump(payload),
                now,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM profiles WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        return self._profile_dict(row), True

    def migrate_profiles(self) -> dict[str, Any]:
        """Back up and migrate all stored profile payloads transactionally."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT profile_id, payload_json FROM profiles ORDER BY profile_id"
            ).fetchall()
            migrations: list[tuple[str, str]] = []
            recovery_backfill_profiles: list[str] = []
            for row in rows:
                profile_id = str(row["profile_id"])
                try:
                    payload = json.loads(row["payload_json"])
                    migrated = migrate_profile_payload(payload)
                except (json.JSONDecodeError, ProfileMigrationError) as exc:
                    raise RepositoryError(
                        f"档案 {profile_id} 无法安全迁移；未修改任何档案。"
                    ) from exc
                profile_version = int(payload.get("profile_schema_version", 0))
                if (
                    profile_version < 5
                    or not isinstance(payload.get("ghost_recovery"), dict)
                    or not isinstance(payload.get("deadlocked_ghost_ids"), list)
                ):
                    recovery_backfill_profiles.append(profile_id)
                if migrated != payload:
                    migrations.append((profile_id, self._dump(migrated)))

            if not migrations and not recovery_backfill_profiles:
                connection.commit()
                return {"migrated_profiles": 0, "backup_path": None}

            backup_path = self._backup_database_in(
                f"profile-v{CURRENT_PROFILE_SCHEMA_VERSION}"
            )
            now = time.time()
            for profile_id, payload_json in migrations:
                cursor = connection.execute(
                    "UPDATE profiles SET payload_json = ?, updated_at = ? WHERE profile_id = ?",
                    (payload_json, now, profile_id),
                )
                if cursor.rowcount != 1:
                    raise RepositoryError(
                        f"档案 {profile_id} 在迁移期间消失；事务已回滚。"
                    )
            for profile_id in recovery_backfill_profiles:
                profile_row = connection.execute(
                    "SELECT payload_json FROM profiles WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()
                if not profile_row:
                    raise RepositoryError(
                        f"档案 {profile_id} 在复苏回填期间消失；事务已回滚。"
                    )
                profile_payload = json.loads(profile_row["payload_json"])
                self.restore_ghost_recovery_from_history_in(
                    connection, profile_id, profile_payload, preserve_existing=True
                )
            connection.commit()
            return {
                "migrated_profiles": len(migrations),
                "recovery_backfilled_profiles": len(recovery_backfill_profiles),
                "backup_path": str(backup_path),
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _backup_database_in(self, migration_name: str) -> Path:
        backup_path = self.database_path.with_name(
            f"{self.database_path.stem}.pre-{migration_name}-{uuid.uuid4().hex}.sqlite3"
        )
        if backup_path.exists():
            raise RepositoryError("无法创建唯一的档案迁移备份路径。")
        source = sqlite3.connect(self.database_path, timeout=5, isolation_level=None)
        backup = sqlite3.connect(backup_path, timeout=5, isolation_level=None)
        try:
            source.backup(backup)
            integrity = backup.execute("PRAGMA integrity_check").fetchone()
            table_names = (
                "profiles",
                "runs",
                "run_members",
                "pending_actions",
                "action_receipts",
            )
            source_counts = {
                table: int(source.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in table_names
            }
            backup_counts = {
                table: int(backup.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                for table in table_names
            }
            if not integrity or integrity[0] != "ok" or source_counts != backup_counts:
                raise RepositoryError(f"数据迁移备份校验失败：{backup_path}")
            backup.commit()
        except Exception as exc:
            raise RepositoryError(
                f"无法创建有效的迁移备份：{backup_path}；尚未修改数据。"
            ) from exc
        finally:
            backup.close()
            source.close()
        return backup_path

    def get_profile(self, identity: Identity) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM profiles WHERE adapter_id = ? AND user_id = ?",
                (identity.adapter_id, identity.user_id),
            ).fetchone()
        finally:
            connection.close()
        return self._profile_dict(row) if row else None

    def get_active_run(self, identity: Identity) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            return self.active_run_in(connection, identity)
        finally:
            connection.close()

    def active_run_in(
        self, connection: sqlite3.Connection, identity: Identity
    ) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT r.run_id FROM runs r JOIN run_members m ON m.run_id = r.run_id WHERE m.adapter_id = ? AND m.user_id = ? AND m.is_active = 1 AND r.status IN ('lobby', 'active') LIMIT 1",
            (identity.adapter_id, identity.user_id),
        ).fetchone()
        if row:
            return self.run_snapshot_in(connection, row["run_id"])

    def run_snapshot(self, run_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            return self.run_snapshot_in(connection, run_id)
        finally:
            connection.close()

    def run_snapshot_in(
        self, connection: sqlite3.Connection, run_id: str
    ) -> dict[str, Any] | None:
        run = connection.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if not run:
            return
        members = connection.execute(
            "SELECT profile_id, user_id, role, is_ready, is_active FROM run_members WHERE run_id = ? ORDER BY joined_at, user_id",
            (run_id,),
        ).fetchall()
        active_members = [dict(member) for member in members if member["is_active"]]
        return {
            "run_id": run["run_id"],
            "invite_code": run["invite_code"],
            "kind": run["kind"],
            "domain_id": run["domain_id"],
            "pack_id": run["pack_id"],
            "pack_version": run["pack_version"],
            "adapter_id": run["adapter_id"],
            "group_id": run["group_id"],
            "leader_profile_id": run["leader_profile_id"],
            "status": run["status"],
            "version": run["version"],
            "member_count": len(active_members),
            "ready_count": sum((member["is_ready"] for member in active_members)),
            "members": active_members,
            "state": json.loads(run["state_json"]),
        }

    def find_group_lobbies(
        self, group_id: str, adapter_id: str, invite_code: str = ""
    ) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            query = "SELECT run_id FROM runs WHERE group_id = ? AND adapter_id = ? AND kind = 'party' AND status = 'lobby'"
            parameters = group_id, adapter_id
            if invite_code:
                query += " AND invite_code = ?"
                parameters += (invite_code.strip().upper(),)
            query += " ORDER BY created_at"
            rows = connection.execute(query, parameters).fetchall()
            return [
                snapshot
                for row in rows
                if (snapshot := self.run_snapshot_in(connection, row["run_id"]))
                is not None
            ]
        finally:
            connection.close()

    def issue_action(
        self,
        identity: Identity,
        action: str,
        payload: dict[str, Any],
        ttl_seconds: int = 86400,
        action_id: str | None = None,
    ) -> str:
        private_solo_actions = {
            "select_solo",
            "solo_action",
            "confirm_abandon_solo",
            "shop_purchase",
        }
        if not identity.group_id:
            if action not in private_solo_actions:
                raise RepositoryError("this game action requires a group context")
        action_id = action_id or uuid.uuid4().hex
        now = time.time()
        stored_payload = dict(payload)
        stored_payload["_expected_identity"] = {
            "adapter_id": identity.adapter_id,
            "user_id": identity.user_id,
            "group_id": identity.group_id,
        }
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO pending_actions(action_id, adapter_id, user_id, group_id, action, payload_json, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(action_id) DO NOTHING",
                (
                    action_id,
                    identity.adapter_id,
                    identity.user_id,
                    identity.group_id,
                    action,
                    self._dump(stored_payload),
                    now + max(1, ttl_seconds),
                    now,
                ),
            )
        return action_id

    def lookup_action(
        self, identity: Identity, action_id: str
    ) -> dict[str, Any] | ActionResult:
        connection = self._connect()
        try:
            receipt = connection.execute(
                "SELECT adapter_id, user_id, group_id, result_json FROM action_receipts WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if receipt:
                if (receipt["adapter_id"], receipt["user_id"], receipt["group_id"]) != (
                    identity.adapter_id,
                    identity.user_id,
                    identity.group_id,
                ):
                    return ActionResult(False, "这个按钮不属于你或当前群聊。")
                result = json.loads(receipt["result_json"])
                return ActionResult(
                    bool(result["ok"]),
                    result["message"],
                    result.get("payload", {}),
                    True,
                )

            pending = connection.execute(
                "SELECT * FROM pending_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if not pending:
                return ActionResult(False, "按钮已失效，请使用文字指令重新操作。")
            if (pending["adapter_id"], pending["user_id"], pending["group_id"]) != (
                identity.adapter_id,
                identity.user_id,
                identity.group_id,
            ):
                return ActionResult(False, "这个按钮不属于你或当前群聊。")
            if pending["expires_at"] < time.time():
                return ActionResult(False, "按钮已过期，请使用文字指令重新操作。")
            payload = json.loads(pending["payload_json"])
            if payload.pop("_expected_identity", None) != {
                "adapter_id": identity.adapter_id,
                "user_id": identity.user_id,
                "group_id": identity.group_id,
            }:
                return ActionResult(False, "按钮上下文不匹配，请使用文字指令重新操作。")
            return {"action": pending["action"], "payload": payload}
        finally:
            connection.close()

    def perform_action(
        self,
        identity: Identity,
        action_id: str,
        expected_action: str,
        handler: ActionHandler,
    ) -> ActionResult:
        with self.transaction() as connection:
            receipt = connection.execute(
                "SELECT adapter_id, user_id, group_id, result_json FROM action_receipts WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if receipt:
                if (receipt["adapter_id"], receipt["user_id"], receipt["group_id"]) != (
                    identity.adapter_id,
                    identity.user_id,
                    identity.group_id,
                ):
                    return ActionResult(False, "这个按钮不属于你或当前群聊。")
                result = json.loads(receipt["result_json"])
                return ActionResult(
                    bool(result["ok"]),
                    result["message"],
                    result.get("payload", {}),
                    True,
                )
            pending = connection.execute(
                "SELECT * FROM pending_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if not pending:
                return ActionResult(False, "按钮已失效，请使用文字指令重新操作。")
            if (pending["adapter_id"], pending["user_id"], pending["group_id"]) != (
                identity.adapter_id,
                identity.user_id,
                identity.group_id,
            ):
                return ActionResult(False, "这个按钮不属于你或当前群聊。")
            if pending["expires_at"] < time.time():
                connection.execute(
                    "DELETE FROM pending_actions WHERE action_id = ?", (action_id,)
                )
                return ActionResult(False, "按钮已过期，请使用文字指令重新操作。")
            if pending["action"] != expected_action:
                return ActionResult(False, "按钮动作不匹配。")
            payload = json.loads(pending["payload_json"])
            if payload.pop("_expected_identity", None) != {
                "adapter_id": identity.adapter_id,
                "user_id": identity.user_id,
                "group_id": identity.group_id,
            }:
                return ActionResult(False, "按钮上下文不匹配，请使用文字指令重新操作。")
            run_id = str(payload.get("run_id", ""))
            run_before = (
                self.run_snapshot_in(connection, run_id)
                if run_id
                else self.active_run_in(connection, identity)
            )
            rng_before = (
                run_before.get("state", {}).get("rng", {}) if run_before else {}
            )
            replay_profiles_snapshot = []
            run_before_state = run_before.get("state", {}) if run_before else {}
            next_action_sequence = int(run_before_state.get("action_log_sequence", 0)) + 1
            checkpoint_due = (
                next_action_sequence > 1
                and (next_action_sequence - 1) % 2000 == 0
            )
            needs_profile_snapshot = (
                "replay_initial_state" not in run_before_state or checkpoint_due
            )
            if (
                expected_action
                in {"solo_action", "party_action", "confirm_abandon_solo"}
                and run_before
                and needs_profile_snapshot
            ):
                member_rows = connection.execute(
                    "SELECT p.profile_id, p.adapter_id, p.adapter_name, p.user_id, p.payload_json, "
                    "m.role, m.is_ready, m.is_active "
                    "FROM run_members m JOIN profiles p ON p.profile_id = m.profile_id "
                    "WHERE m.run_id = ? ORDER BY m.joined_at, m.user_id",
                    (run_before["run_id"],),
                ).fetchall()
                replay_profiles_snapshot = [
                    {
                        "profile_id": str(row["profile_id"]),
                        "adapter_id": str(row["adapter_id"]),
                        "adapter_name": str(row["adapter_name"]),
                        "user_id": str(row["user_id"]),
                        "payload": json.loads(row["payload_json"]),
                        "role": str(row["role"]),
                        "is_ready": bool(row["is_ready"]),
                        "is_active": bool(row["is_active"]),
                    }
                    for row in member_rows
                ]
            connection.execute("SAVEPOINT action_mutation")
            try:
                result = handler(connection, payload)
            except RepositoryError as error:
                connection.execute("ROLLBACK TO action_mutation")
                connection.execute("RELEASE action_mutation")
                return ActionResult(False, str(error))
            except sqlite3.IntegrityError:
                connection.execute("ROLLBACK TO action_mutation")
                connection.execute("RELEASE action_mutation")
                return ActionResult(False, "状态已变化，请重新查看副本状态后操作。")
            if not result.ok:
                connection.execute("ROLLBACK TO action_mutation")
                connection.execute("RELEASE action_mutation")
                return result
            connection.execute("RELEASE action_mutation")
            if not run_id and run_before:
                run_id = str(run_before.get("run_id", ""))
            if not run_id:
                current_run = self.active_run_in(connection, identity)
                run_id = str(current_run.get("run_id", "")) if current_run else ""
            if run_id:
                run_after = self.run_snapshot_in(connection, run_id)
                if run_after:
                    self._persist_ghost_recovery_in(
                        connection, run_id, run_after.get("state", {})
                    )
            if run_id and expected_action in {
                "solo_action",
                "party_action",
                "confirm_abandon_solo",
            }:
                run_row = connection.execute(
                    "SELECT state_json, pack_id, pack_version FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if run_row:
                    state = json.loads(run_row["state_json"])
                    before_state = run_before.get("state", {}) if run_before else {}
                    before_hash = (
                        _run_state_fingerprint(before_state) if before_state else ""
                    )
                    if "replay_initial_state" not in state and run_before:
                        state["replay_initial_state"] = json.loads(
                            self._dump(before_state)
                        )
                        state["replay_initial_profiles"] = replay_profiles_snapshot
                    sequence = int(state.get("action_log_sequence", 0)) + 1
                    action = payload.get("action")
                    normalized_action = (
                        dict(action)
                        if isinstance(action, dict)
                        else {"type": expected_action}
                    )
                    rng_after = state.get("rng", {})
                    profile_after = self.profile_in(connection, identity)
                    profile_payload_after = (
                        profile_after.get("payload", {}) if profile_after else {}
                    )
                    daily_after = profile_payload_after.get("daily", {})
                    profile_rows = connection.execute(
                        "SELECT p.profile_id, p.payload_json FROM run_members m "
                        "JOIN profiles p ON p.profile_id = m.profile_id WHERE m.run_id = ?",
                        (run_id,),
                    ).fetchall()
                    profile_hashes = {}
                    for profile_row in profile_rows:
                        member_payload = json.loads(profile_row["payload_json"])
                        profile_json = json.dumps(
                            member_payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        profile_hashes[str(profile_row["profile_id"])] = hashlib.sha256(
                            profile_json.encode("utf-8")
                        ).hexdigest()
                    log = state.setdefault("action_log", [])
                    log.append(
                        {
                            "sequence": sequence,
                            "action": normalized_action,
                            "actor_user_id": identity.user_id,
                            "engine_version": REPLAY_ENGINE_VERSION,
                            "pack_id": str(run_row["pack_id"]),
                            "pack_version": str(run_row["pack_version"]),
                            "rng_seed": str(
                                rng_after.get("seed", rng_before.get("seed", ""))
                            ),
                            "rng_counter_before": rng_before.get("counter"),
                            "rng_counter_after": rng_after.get("counter"),
                            "game_date": daily_after.get("date"),
                            "passed_days": int(
                                profile_payload_after.get("passed_days", 0) or 0
                            ),
                            "profile_payload_hashes": profile_hashes,
                            "state_before_sha256": before_hash,
                            "state_after_sha256": _run_state_fingerprint(state),
                            "result_sha256": hashlib.sha256(
                                result.message.encode("utf-8")
                            ).hexdigest(),
                        }
                    )
                    state["action_log_sequence"] = sequence
                    checkpoint_boundary = (
                        sequence > 1 and (sequence - 1) % 2000 == 0
                    )
                    if checkpoint_boundary and run_before:
                        checkpoint_state = json.loads(self._dump(before_state))
                        checkpoint_state.pop("action_log", None)
                        checkpoint_state.pop("replay_initial_state", None)
                        checkpoint_state.pop("replay_initial_profiles", None)
                        checkpoint_state.pop("replay_checkpoint_sequence", None)
                        state["replay_initial_state"] = checkpoint_state
                        state["replay_initial_profiles"] = replay_profiles_snapshot
                        state["replay_checkpoint_sequence"] = sequence - 1
                        log[:] = [log[-1]]
                    else:
                        del log[:-2000]
                    connection.execute(
                        "UPDATE runs SET state_json = ?, updated_at = ? WHERE run_id = ?",
                        (self._dump(state), time.time(), run_id),
                    )
            connection.execute(
                "DELETE FROM pending_actions WHERE action_id = ?", (action_id,)
            )
            connection.execute(
                "INSERT INTO action_receipts(action_id, adapter_id, user_id, group_id, result_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    action_id,
                    identity.adapter_id,
                    identity.user_id,
                    identity.group_id,
                    self._dump(
                        {
                            "ok": result.ok,
                            "message": result.message,
                            "payload": result.payload,
                        }
                    ),
                    time.time(),
                ),
            )
            return result

    def _persist_ghost_recovery_in(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        state: Mapping[str, Any],
    ) -> None:
        recovery_by_profile: dict[str, dict[str, int]] = {}
        deadlocked_by_profile: dict[str, set[str]] = {}
        for unit in state.get("ghost_units", []):
            if unit.get("side") != "friendly":
                continue
            profile_id = str(unit.get("owner_profile_id", ""))
            ghost_id = str(unit.get("ghost_id", ""))
            if not profile_id or not ghost_id:
                continue
            recovery = max(0, min(100, int(unit.get("recovery", 0))))
            recovery_by_profile.setdefault(profile_id, {})[ghost_id] = recovery
            if unit.get("deadlocked"):
                deadlocked_by_profile.setdefault(profile_id, set()).add(ghost_id)

        if not recovery_by_profile:
            return

        rows = connection.execute(
            "SELECT p.profile_id, p.payload_json FROM run_members m "
            "JOIN profiles p ON p.profile_id = m.profile_id WHERE m.run_id = ?",
            (run_id,),
        ).fetchall()
        for row in rows:
            profile_id = str(row["profile_id"])
            changes = recovery_by_profile.get(profile_id)
            if not changes:
                continue
            profile_payload = json.loads(row["payload_json"])
            stored_recovery = profile_payload.get("ghost_recovery", {})
            if not isinstance(stored_recovery, dict):
                raise RepositoryError(
                    f"档案 {profile_id} 的鬼复苏记录格式无效，无法保存副本状态。"
                )
            updated_recovery = dict(stored_recovery)
            updated_recovery.update(changes)
            stored_deadlocked = profile_payload.get("deadlocked_ghost_ids", [])
            if not isinstance(stored_deadlocked, list):
                raise RepositoryError(
                    f"档案 {profile_id} 的永久死机驭鬼记录格式无效，无法保存副本状态。"
                )
            updated_deadlocked = list(dict.fromkeys(stored_deadlocked))
            for ghost_id in sorted(deadlocked_by_profile.get(profile_id, set())):
                if ghost_id not in updated_deadlocked:
                    updated_deadlocked.append(ghost_id)
            if (
                updated_recovery != stored_recovery
                or updated_deadlocked != stored_deadlocked
            ):
                profile_payload["ghost_recovery"] = updated_recovery
                profile_payload["deadlocked_ghost_ids"] = updated_deadlocked
                self.save_profile_payload_in(connection, profile_id, profile_payload)

    def restore_ghost_recovery_from_history_in(
        self,
        connection: sqlite3.Connection,
        profile_id: str,
        profile_payload: dict[str, Any],
        preserve_existing: bool = False,
    ) -> bool:
        """Backfill recovery and permanent deadlock state from ended runs."""
        rows = connection.execute(
            "SELECT r.state_json FROM runs r "
            "JOIN run_members m ON m.run_id = r.run_id "
            "WHERE m.profile_id = ? AND r.status IN ('ended', 'abandoned') "
            "ORDER BY r.updated_at DESC, r.created_at DESC",
            (profile_id,),
        ).fetchall()
        history_recovery: dict[str, int] = {}
        history_deadlocked: set[str] = set()
        for row in rows:
            state = json.loads(row["state_json"])
            for unit in state.get("ghost_units", []):
                if (
                    unit.get("side") != "friendly"
                    or str(unit.get("owner_profile_id", "")) != profile_id
                ):
                    continue
                ghost_id = str(unit.get("ghost_id", ""))
                if not ghost_id or ghost_id in history_recovery:
                    if ghost_id and unit.get("deadlocked"):
                        history_deadlocked.add(ghost_id)
                    continue
                history_recovery[ghost_id] = max(
                    0, min(100, int(unit.get("recovery", 0)))
                )
                if unit.get("deadlocked"):
                    history_deadlocked.add(ghost_id)

        stored_recovery = profile_payload.get("ghost_recovery", {})
        if not isinstance(stored_recovery, dict):
            stored_recovery = {}
        restored_recovery = (
            {**history_recovery, **stored_recovery}
            if preserve_existing
            else {**stored_recovery, **history_recovery}
        )
        stored_deadlocked = profile_payload.get("deadlocked_ghost_ids", [])
        if not isinstance(stored_deadlocked, list):
            stored_deadlocked = []
        restored_deadlocked = list(dict.fromkeys(stored_deadlocked))
        for ghost_id in sorted(history_deadlocked):
            if ghost_id not in restored_deadlocked:
                restored_deadlocked.append(ghost_id)
        if (
            restored_recovery == stored_recovery
            and restored_deadlocked == stored_deadlocked
        ):
            return False
        profile_payload["ghost_recovery"] = restored_recovery
        profile_payload["deadlocked_ghost_ids"] = restored_deadlocked
        self.save_profile_payload_in(connection, profile_id, profile_payload)
        return True

    def create_run_in(
        self,
        connection: sqlite3.Connection,
        identity: Identity,
        profile_id: str,
        kind: str,
        domain_id: str,
        pack_id: str,
        pack_version: str,
        status: str,
        initial_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        run_id = uuid.uuid4().hex
        invite_code = uuid.uuid4().hex[:8].upper()
        try:
            migrated_state = migrate_run_state(initial_state or {})
        except RunMigrationError as exc:
            raise RepositoryError(f"无法创建副本：{exc}") from exc
        connection.execute(
            "INSERT INTO runs(run_id, invite_code, kind, domain_id, pack_id, pack_version, adapter_id, group_id, leader_profile_id, status, version, state_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                run_id,
                invite_code,
                kind,
                domain_id,
                pack_id,
                pack_version,
                identity.adapter_id,
                identity.group_id,
                profile_id,
                status,
                self._dump(migrated_state),
                now,
                now,
            ),
        )
        connection.execute(
            "INSERT INTO run_members(run_id, profile_id, adapter_id, user_id, role, is_ready, is_active, joined_at) VALUES (?, ?, ?, ?, 'leader', 0, 1, ?)",
            (run_id, profile_id, identity.adapter_id, identity.user_id, now),
        )
        return self.run_snapshot_in(connection, run_id) or {}

    def save_run_state_in(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        expected_version: int,
        state: dict[str, Any],
        status: str | None = None,
    ) -> int:
        if status is not None and status not in {
            "ended",
            "lobby",
            "active",
            "abandoned",
        }:
            raise RepositoryError(f"invalid run status {status!r}")
        try:
            migrated_state = migrate_run_state(state)
        except RunMigrationError as exc:
            raise RepositoryError(f"副本状态无法安全保存：{exc}") from exc
        assignments = "state_json = ?, version = version + 1, updated_at = ?"
        parameters = [self._dump(migrated_state), time.time()]
        if status is not None:
            assignments += ", status = ?"
            parameters.append(status)
        parameters.extend((run_id, expected_version))
        cursor = connection.execute(
            f"UPDATE runs SET {assignments} WHERE run_id = ? AND version = ?",
            parameters,
        )
        if cursor.rowcount != 1:
            raise RepositoryError("副本状态已变化，请重新查看后再操作。")
        return expected_version + 1

    @staticmethod
    def save_profile_payload_in(
        connection: sqlite3.Connection, profile_id: str, payload: dict[str, Any]
    ) -> None:
        cursor = connection.execute(
            "UPDATE profiles SET payload_json = ?, updated_at = ? WHERE profile_id = ?",
            (GameRepository._dump(payload), time.time(), profile_id),
        )
        if cursor.rowcount != 1:
            raise RepositoryError("个人档案不存在，无法保存进度。")

    @staticmethod
    def profile_in(
        connection: sqlite3.Connection, identity: Identity
    ) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT * FROM profiles WHERE adapter_id = ? AND user_id = ?",
            (identity.adapter_id, identity.user_id),
        ).fetchone()
        if not row:
            return
        return {
            "profile_id": row["profile_id"],
            "adapter_id": row["adapter_id"],
            "adapter_name": row["adapter_name"],
            "user_id": row["user_id"],
            "payload": json.loads(row["payload_json"]),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _profile_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "profile_id": row["profile_id"],
            "adapter_id": row["adapter_id"],
            "adapter_name": row["adapter_name"],
            "user_id": row["user_id"],
            "payload": json.loads(row["payload_json"]),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

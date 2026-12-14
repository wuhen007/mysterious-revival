from __future__ import annotations

import ast
import json
import re
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_ghost_domain.content_registry import ContentRegistry
from astrbot_plugin_ghost_domain.engine.battle import BattleEngine
from astrbot_plugin_ghost_domain.engine.campaign import (
    difficulty_summary,
    prior_case_clue_summary,
    settle_profile,
)
from astrbot_plugin_ghost_domain.engine import daily as daily_module
from astrbot_plugin_ghost_domain.engine.daily import today
from astrbot_plugin_ghost_domain.engine.events import (
    apply_event_choice,
    ensure_daily_event,
    event_choice_view,
    skip_daily_event,
)
from astrbot_plugin_ghost_domain.engine.ghost_control import (
    build_solo_run_state,
    resolve_owned_ghost_entry,
)
from astrbot_plugin_ghost_domain.engine.models import ContentEntry, Identity
from astrbot_plugin_ghost_domain.engine.party import (
    build_party_run_state,
    complete_exploration_action,
    current_explorer,
    party_defeated,
)
from astrbot_plugin_ghost_domain.engine.progression import domain_available
from astrbot_plugin_ghost_domain.engine.recovery import (
    DEFAULT_CONFIG,
    RecoveryConfig,
    action_cap,
    apply_rest_recovery,
    attempt_deadlock,
)
from astrbot_plugin_ghost_domain.engine.story import (
    apply_run_effects,
    apply_dialogue_choice,
    apply_investigation_choice,
    conditions_met,
    dialogue_view,
    investigation_view,
    missing_objectives,
)
from astrbot_plugin_ghost_domain.handlers.commands import CommandHandler
from astrbot_plugin_ghost_domain.modes.party_run import PartyRunService
from astrbot_plugin_ghost_domain.modes.solo_run import SoloRunService
from astrbot_plugin_ghost_domain.storage.profile_migrations import (
    CURRENT_PROFILE_SCHEMA_VERSION,
    ProfileMigrationError,
    migrate_profile_payload,
)
from astrbot_plugin_ghost_domain.storage.run_migrations import (
    CURRENT_RUN_SCHEMA_VERSION,
    RunMigrationError,
    migrate_run_state,
)
from astrbot_plugin_ghost_domain.storage.repository import (
    REPLAY_ENGINE_VERSION,
    GameRepository,
    RepositoryError,
)
from astrbot_plugin_ghost_domain.tools.replay_run import replay_run
from astrbot_plugin_ghost_domain.tools.chapter_sim import (
    _ChapterTrial,
    _capture_action,
    _deadlock_action,
    _guard_action,
    _support_item_action,
    _choice_for_sample,
    _daily_event_button_for_sample,
    _daily_event_choice_variant,
    _daily_event_preview_key,
    _party_size_supported,
    simulate_chapter,
)
from astrbot_plugin_ghost_domain.tools.campaign_sim import (
    _deadlock_run_metrics,
    _campaign_play_metrics,
    _completed_by_member,
    _manage_campaign_formation,
    _player_state_summary,
    _record_player_command,
    _run_action_trace,
)
from astrbot_plugin_ghost_domain.tools.campaign_report import (
    _acceptance_gate_rows,
    _campaign_batch_summary,
    _format_acceptance_manifest,
    _format_content_validation,
    _format_branch_coverage_gate,
    _format_play_metrics,
    _format_player_journal,
    _state_delta,
    _format_issue_ledger,
    _format_regression_results,
    _simulation_command,
    render_campaign_report,
)
from astrbot_plugin_ghost_domain.tools.validate_content import _three_point_coverage
from astrbot_plugin_ghost_domain.tools.run_3_0_acceptance import (
    _campaign_sim_arguments,
    _campaign_deadlock_gate_results,
    _event_card_coverage_result,
    _manual_gate_results,
    _overall_status,
    _read_event_coverage_campaigns,
)
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class CampaignSimulationProgressTests(unittest.TestCase):
    def test_event_coverage_jsonl_requires_current_campaign_versions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "event-coverage.jsonl"
            records = [
                {
                    "record_type": "metadata",
                    "plugin_version": "3.0.0.dev186",
                },
                {
                    "record_type": "campaign",
                    "plugin_version": "3.0.0.dev186",
                    "mode": "solo",
                },
            ]
            path.write_text(
                "\n".join(json.dumps(record) for record in records) + "\n",
                encoding="utf-8",
            )

            current, current_metadata = _read_event_coverage_campaigns(
                path, "3.0.0.dev186"
            )
            stale, stale_metadata = _read_event_coverage_campaigns(
                path, "3.0.0.dev187"
            )

        self.assertEqual(len(current), 1)
        self.assertEqual(current_metadata["status"], "loaded")
        self.assertEqual(current_metadata["campaign_record_count"], 1)
        self.assertEqual(stale_metadata["status"], "version_mismatch")
        self.assertEqual(len(stale), 1)

    def test_report_state_delta_sorts_changed_fields_stably(self) -> None:
        before = {"soul_shards": 2, "ascended": False, "passed_days": 1}
        after = {"passed_days": 2, "ascended": True, "soul_shards": 1}

        delta = _state_delta(before, after)

        self.assertEqual(
            delta,
            "ascended：False → True；passed_days：1 → 2；soul_shards：2 → 1",
        )

    def test_battle_policy_guards_critical_player_against_player_first_enemy(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, ghost_id, _pack_id, _version):
                if content_type == "ghosts" and ghost_id == "player_hunter":
                    return SimpleNamespace(
                        data={"behavior": {"target_strategy": "player_first"}}
                    )
                return None

        state = {
            "pack_id": "test_pack",
            "pack_version": "1.0.0",
            "players": {
                "p1": {
                    "hp": 30,
                    "max_hp": 100,
                    "alive": True,
                    "guard_multiplier": 1,
                }
            },
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:1",
                    "owner_profile_id": "p1",
                    "side": "friendly",
                    "hp": 75,
                    "max_hp": 100,
                },
                {
                    "unit_id": "enemy:1",
                    "ghost_id": "player_hunter",
                    "side": "enemy",
                    "hp": 100,
                    "max_hp": 100,
                },
            ],
        }

        action = _guard_action(Registry(), state, "p1", 1)

        self.assertEqual(action, {"type": "guard", "slot": 1})

    def test_battle_policy_does_not_guard_against_ghost_first_enemy(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, ghost_id, _pack_id, _version):
                if content_type == "ghosts" and ghost_id == "ghost_hunter":
                    return SimpleNamespace(
                        data={"behavior": {"target_strategy": "ghost_first"}}
                    )
                return None

        state = {
            "pack_id": "test_pack",
            "pack_version": "1.0.0",
            "players": {
                "p1": {
                    "hp": 30,
                    "max_hp": 100,
                    "alive": True,
                    "guard_multiplier": 1,
                }
            },
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:1",
                    "owner_profile_id": "p1",
                    "side": "friendly",
                    "hp": 75,
                    "max_hp": 100,
                },
                {
                    "unit_id": "enemy:1",
                    "ghost_id": "ghost_hunter",
                    "side": "enemy",
                    "hp": 100,
                    "max_hp": 100,
                },
            ],
        }

        action = _guard_action(Registry(), state, "p1", 1)

        self.assertIsNone(action)

    def test_only_accepted_story_and_investigation_actions_count_as_branches(self) -> None:
        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.branch_choices = []
        trial.investigated_scenes = set()
        trial.investigated_nodes = set()
        state = {"route": {"node_ids": ["hall"], "node_index": 0}}
        investigation = {
            "type": "investigate_approach",
            "scene_id": "wet_footprints",
            "approach_id": "follow_traces",
        }

        trial._record_accepted_branch(state, investigation, accepted=False)

        self.assertEqual(trial.branch_choices, [])
        self.assertEqual(trial.investigated_scenes, set())

        trial._record_accepted_branch(state, investigation, accepted=True)
        trial._record_accepted_branch(
            state,
            {
                "type": "story_choice",
                "character_id": "survivor",
                "choice_id": "help",
            },
            accepted=False,
        )

        self.assertEqual(
            trial.branch_choices,
            [
                {
                    "type": "investigation",
                    "parent_id": "wet_footprints",
                    "choice_id": "follow_traces",
                }
            ],
        )
        self.assertEqual(trial.investigated_scenes, {"wet_footprints"})

    def test_rejected_daily_event_action_does_not_count_as_branch_coverage(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        identity = Identity("adapter", "adapter", "user-a", "")
        profile = {
            "profile_id": "profile-a",
            "payload": {
                "game_date_override": "2026-12-03",
                "daily_event_state": {
                    "date": "2026-12-03",
                    "event_id": "event_a",
                    "pack_id": "campaign",
                    "pack_version": "1.0.0",
                }
            },
        }
        trial.mode = "solo"
        trial.sequence = 0
        trial.seed = "event-review-seed"
        trial.action_namespace = "event-review"
        trial.profile_ids = {"leader": "profile-a"}
        trial.identities = {"leader": identity}
        trial.repository = SimpleNamespace(get_profile=lambda _identity: profile)
        trial.registry = SimpleNamespace(
            get=lambda _content_type, event_id, *_args: SimpleNamespace(
                data={"id": event_id, "choices": [{"id": "choice_a", "label": "choice_a"}]}
            )
        )
        trial.daily_event_previews = set()
        trial.player_journal = None
        trial.handler = SimpleNamespace(
            daily_event=lambda _identity: SimpleNamespace(
                text="总部简报",
                buttons=(
                    SimpleNamespace(data={"cmd": "/鬼域 事件 choice_a"}),
                ),
            )
        )
        trial.choice_variant = 0
        trial.branch_choices = []

        with patch.object(trial, "_player_state_summary", return_value=None):
            with patch.object(
                trial, "_submit", return_value=(False, "该选项已拒绝。")
            ):
                outcome = trial._handle_daily_event("profile-a")

        self.assertEqual(outcome, "blocked")
        self.assertEqual(trial.branch_choices, [])

    def test_accepted_daily_event_is_followed_by_player_memory_book_review(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.sequence = 0
        trial.seed = "event-review-seed"
        trial.action_namespace = "event-review"
        identity = Identity("adapter", "adapter", "user-a", "")
        profile = {
            "profile_id": "profile-a",
            "payload": {
                "game_date_override": "2026-12-03",
                "daily_event_state": {
                    "date": "2026-12-03",
                    "event_id": "event_a",
                    "pack_id": "campaign",
                    "pack_version": "1.0.0",
                }
            },
        }
        trial.mode = "solo"
        trial.profile_ids = {"leader": "profile-a"}
        trial.identities = {"leader": identity}
        trial.repository = SimpleNamespace(get_profile=lambda _identity: profile)
        trial.registry = SimpleNamespace(
            get=lambda _content_type, event_id, *_args: SimpleNamespace(
                data={"id": event_id, "choices": [{"id": "choice_a", "label": "choice_a"}]}
            )
        )
        trial.daily_event_previews = set()
        trial.player_journal = []
        trial.handler = SimpleNamespace(
            daily_event=lambda _identity: SimpleNamespace(
                text="总部简报内容",
                buttons=(
                    SimpleNamespace(data={"cmd": "/鬼域 事件 choice_a"}),
                ),
            ),
            dispatch=lambda _identity, command: SimpleNamespace(
                text=f"个人记忆簿显示 choice_a。{command}"
            ),
        )
        trial.choice_variant = 0
        trial.branch_choices = []

        with patch.object(
            trial, "_player_state_summary", side_effect=[{}, {}, {}, {}]
        ):
            with patch.object(trial, "_submit", return_value=(True, "选择已结算。")):
                outcome = trial._handle_daily_event("profile-a")

        self.assertEqual(outcome, "handled")
        self.assertEqual(
            [entry["command"] for entry in trial.player_journal],
            ["/鬼域 今日", "/鬼域 记忆"],
        )
        self.assertEqual(
            trial.player_journal[-1]["type"], "campaign_memory_review"
        )
        self.assertIn("个人记忆簿显示 choice_a", trial.player_journal[-1]["result_text"])
        self.assertEqual(
            trial.branch_choices,
            [
                {
                    "type": "daily_event",
                    "parent_id": "event_a",
                    "choice_id": "choice_a",
                }
            ],
        )

    def test_daily_event_branch_uses_card_selected_after_game_day_preview(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.sequence = 0
        trial.action_namespace = "event-day-refresh"
        trial.seed = "event-day-refresh"
        trial.mode = "solo"
        trial.profile_ids = {"leader": "profile-a"}
        identity = Identity("adapter", "adapter", "user-a", "")
        trial.identities = {"leader": identity}
        old_profile = {
            "profile_id": "profile-a",
            "payload": {
                "game_date_override": "2026-12-02",
                "daily_event_state": {
                    "date": "2026-12-02",
                    "event_id": "yesterday_event",
                    "pack_id": "campaign",
                    "pack_version": "1.0.0",
                }
            },
        }
        current_profile = {
            "profile_id": "profile-a",
            "payload": {
                "game_date_override": "2026-12-03",
                "daily_event_state": {
                    "date": "2026-12-03",
                    "event_id": "today_event",
                    "pack_id": "campaign",
                    "pack_version": "1.0.0",
                }
            },
        }
        profile_reads = iter((old_profile, current_profile))
        trial.repository = SimpleNamespace(
            get_profile=lambda _identity: next(profile_reads)
        )
        trial.registry = SimpleNamespace(
            get=lambda _content_type, event_id, *_args: SimpleNamespace(
                data={"id": event_id, "choices": [{"id": "today_choice", "label": "today_choice"}]}
            )
        )
        trial.daily_event_previews = set()
        trial.player_journal = []
        trial.handler = SimpleNamespace(
            daily_event=lambda _identity: SimpleNamespace(
                text="今日简报",
                buttons=(
                    SimpleNamespace(data={"cmd": "/鬼域 事件 today_choice"}),
                ),
            ),
            dispatch=lambda _identity, _command: SimpleNamespace(text="记忆已保存"),
        )
        trial.choice_variant = 0
        trial.branch_choices = []
        trial.action_responses = []

        with patch.object(trial, "_player_state_summary", return_value={}):
            with patch.object(trial, "_submit", return_value=(True, "选择已处理")):
                outcome = trial._handle_daily_event("profile-a")

        self.assertEqual(outcome, "handled")
        self.assertEqual(
            trial.branch_choices[0],
            {
                "type": "daily_event",
                "parent_id": "today_event",
                "choice_id": "today_choice",
            },
        )

    def test_battle_policy_uses_healing_supply_for_critically_wounded_player(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, content_id, _pack_id, _version):
                if content_type == "items" and content_id == "holy_water":
                    return SimpleNamespace(
                        data={
                            "target_types": ["player"],
                            "effects": [{"type": "heal", "amount": 10}],
                        }
                    )
                return None

        action = _support_item_action(
            Registry(),
            {
                "pack_id": "test_pack",
                "pack_version": "1.0.0",
                "players": {
                    "p1": {
                        "hp": 40,
                        "max_hp": 100,
                        "san": 80,
                        "max_san": 100,
                        "inventory": {"holy_water": 1},
                    }
                },
                "ghost_units": [],
            },
            "p1",
            "friendly:p1:1",
        )

        self.assertEqual(
            action,
            {"type": "item", "item_id": "holy_water", "target_id": "player"},
        )

    def test_battle_policy_restores_low_loyalty_from_available_ghost_rope(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, content_id, _pack_id, _version):
                if content_type == "items" and content_id == "ghost_rope":
                    return SimpleNamespace(
                        data={
                            "target_types": ["controlled_ghost"],
                            "effects": [{"type": "loyalty_change", "amount": 20}],
                        }
                    )
                return None

        action = _support_item_action(
            Registry(),
            {
                "pack_id": "test_pack",
                "pack_version": "1.0.0",
                "players": {
                    "p1": {
                        "hp": 100,
                        "max_hp": 100,
                        "san": 80,
                        "max_san": 100,
                        "inventory": {"ghost_rope": 1},
                        "ghost_unit_ids": ["friendly:p1:1"],
                    }
                },
                "ghost_units": [
                    {
                        "unit_id": "friendly:p1:1",
                        "owner_profile_id": "p1",
                        "side": "friendly",
                        "hp": 80,
                        "max_hp": 100,
                        "loyalty": 20,
                    }
                ],
            },
            "p1",
            "friendly:p1:1",
        )

        self.assertEqual(
            action,
            {
                "type": "item",
                "item_id": "ghost_rope",
                "target_id": "friendly:p1:1",
            },
        )

    def test_desperation_policy_uses_san_item_before_attempting_retreat(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, content_id, _pack_id, _version):
                if content_type == "items" and content_id == "ghost_rope":
                    return SimpleNamespace(
                        data={
                            "target_types": ["controlled_ghost"],
                            "effects": [{"type": "loyalty_change", "amount": 20}],
                        }
                    )
                if content_type == "items" and content_id == "soul_incense":
                    return SimpleNamespace(
                        data={
                            "target_types": ["player"],
                            "effects": [{"type": "san_change", "amount": 15}],
                        }
                    )
                return None

        action = _support_item_action(
            Registry(),
            {
                "pack_id": "test_pack",
                "pack_version": "1.0.0",
                "players": {
                    "p1": {
                        "hp": 100,
                        "max_hp": 100,
                        "san": 20,
                        "max_san": 100,
                        "inventory": {"ghost_rope": 1, "soul_incense": 1},
                        "ghost_unit_ids": ["friendly:p1:1"],
                    }
                },
                "ghost_units": [
                    {
                        "unit_id": "friendly:p1:1",
                        "owner_profile_id": "p1",
                        "side": "friendly",
                        "hp": 80,
                        "max_hp": 100,
                        "loyalty": 20,
                    }
                ],
            },
            "p1",
            "player:p1",
        )

        self.assertEqual(
            action,
            {
                "type": "item",
                "item_id": "soul_incense",
                "target_id": "player",
            },
        )

    def test_persistent_policy_uses_high_confidence_nonlethal_deadlock(self) -> None:
        from types import SimpleNamespace

        ghosts = {
            "door_knocker": {"behavior": {"kind": "brute"}},
            "ghost_official": {"behavior": {"kind": "brute"}},
        }

        class Registry:
            def get(self, content_type, ghost_id, _pack_id, _version):
                if content_type != "ghosts" or ghost_id not in ghosts:
                    return None
                return SimpleNamespace(data=ghosts[ghost_id])

        profile_payload = {"daily": {"date": "2026-12-03", "used": 0}}
        state = {
            "pack_id": "test_pack",
            "pack_version": "1.0.0",
            "players": {"p1": {"san": 80, "alive": True, "hp": 100}},
            "ghost_units": [
                {
                    "unit_id": "p1:grow",
                    "owner_profile_id": "p1",
                    "ghost_id": "door_knocker",
                    "name": "成长鬼",
                    "side": "friendly",
                    "hp": 100,
                    "recovery": 80,
                    "deadlocked": False,
                    "rebelled": False,
                },
                {
                    "unit_id": "p1:bury",
                    "owner_profile_id": "p1",
                    "ghost_id": "ghost_official",
                    "name": "埋葬鬼",
                    "side": "friendly",
                    "hp": 100,
                    "recovery": 0,
                    "deadlocked": False,
                    "rebelled": False,
                },
            ],
        }

        action = _deadlock_action(Registry(), state, "p1", profile_payload)

        self.assertEqual(action, {"type": "deadlock", "target": "door_knocker"})

    def test_persistent_policy_skips_deadlock_when_failure_could_collapse(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, _content_type, _ghost_id, _pack_id, _version):
                return SimpleNamespace(data={"behavior": {"kind": "brute"}})

        profile_payload = {"daily": {"date": "2026-12-03", "used": 0}}
        state = {
            "pack_id": "test_pack",
            "pack_version": "1.0.0",
            "players": {"p1": {"san": 80, "alive": True, "hp": 100}},
            "ghost_units": [
                {
                    "unit_id": "p1:target",
                    "owner_profile_id": "p1",
                    "ghost_id": "door_knocker",
                    "name": "临界鬼",
                    "side": "friendly",
                    "hp": 100,
                    "recovery": 90,
                    "deadlocked": False,
                    "rebelled": False,
                },
                {
                    "unit_id": "p1:partner",
                    "owner_profile_id": "p1",
                    "ghost_id": "ghost_official",
                    "name": "冲突鬼",
                    "side": "friendly",
                    "hp": 100,
                    "recovery": 0,
                    "deadlocked": False,
                    "rebelled": False,
                },
            ],
        }

        action = _deadlock_action(Registry(), state, "p1", profile_payload)

        self.assertIsNone(action)

    def test_prior_case_clues_are_limited_to_rules_required_by_current_domain(self) -> None:
        from types import SimpleNamespace

        domain = {
            "id": "current_case",
            "goals": [
                {
                    "conditions": [
                        {"type": "rule_discovered", "rule_ref": "three_knocks"}
                    ]
                }
            ],
        }
        registry = SimpleNamespace(
            entries={
                ("ghosts", "seven_school", "1.3.1", "door_knocker"): SimpleNamespace(
                    content_type="ghosts",
                    data={
                        "name": "敲门鬼",
                        "rules": [
                            {
                                "id": "three_knocks",
                                "description": "第三次敲门前有短暂停顿。",
                            }
                        ],
                    },
                )
            }
        )
        profile = {
            "case_history": [
                {
                    "domain_name": "七中学校",
                    "discovered_rules": ["three_knocks"],
                    "key_clues": ["走廊门后留下三道划痕。"],
                },
                {
                    "domain_name": "无关副本",
                    "discovered_rules": ["different_rule"],
                    "key_clues": ["这条线索与当前目标无关。"],
                },
            ]
        }

        summary = prior_case_clue_summary(profile, domain, registry)

        self.assertIn("走廊门后留下三道划痕。", summary)
        self.assertIn("第三次敲门前有短暂停顿。", summary)
        self.assertNotIn("与当前目标无关", summary)
        self.assertIn("不会自动完成", summary)

    def test_prior_case_clue_summary_is_empty_without_matching_history(self) -> None:
        from types import SimpleNamespace

        domain = {
            "id": "current_case",
            "goals": [
                {
                    "conditions": [
                        {"type": "rule_discovered", "rule_ref": "three_knocks"}
                    ]
                }
            ],
        }

        summary = prior_case_clue_summary(
            {"case_history": []}, domain, SimpleNamespace(entries={})
        )

        self.assertEqual(summary, "")

    def test_prior_case_clue_summary_matches_previously_countered_goal(self) -> None:
        from types import SimpleNamespace

        domain = {
            "goals": [
                {
                    "conditions": [
                        {"type": "rule_countered", "rule_ref": "rain_domain"}
                    ]
                }
            ]
        }
        registry = SimpleNamespace(
            entries={
                ("ghosts", "baishui_town", "1.2.1", "rain_ghost"): SimpleNamespace(
                    content_type="ghosts",
                    data={
                        "name": "雨鬼",
                        "rules": [
                            {
                                "id": "rain_domain",
                                "description": "脚步停下时雨声会变近。",
                            }
                        ],
                    },
                )
            }
        )
        profile = {
            "case_history": [
                {
                    "domain_name": "白水镇",
                    "discovered_rules": [],
                    "countered_rules": ["rain_domain"],
                    "key_clues": ["旧案中曾借助屋檐躲开雨声追踪。"],
                }
            ]
        }

        summary = prior_case_clue_summary(profile, domain, registry)

        self.assertIn("曾成功反制", summary)
        self.assertIn("雨鬼：脚步停下时雨声会变近。", summary)
        self.assertIn("屋檐躲开雨声追踪", summary)

    def test_settlement_records_countered_rules_per_team_member(self) -> None:
        domain = {
            "id": "team_case",
            "difficulty_levels": {"normal": {}},
            "goals": [],
            "nodes": [],
        }
        state = {
            "difficulty": "normal",
            "pack_id": "team_pack",
            "pack_version": "1.0.0",
            "party": {"leader_profile_id": "p1"},
            "players": {
                "p1": {"hp": 100, "alive": True, "actions_taken": 1},
                "p2": {"hp": 100, "alive": True, "actions_taken": 1},
            },
            "shared": {
                "rule_counteractions_by_profile": {"p1": ["rain_domain"]}
            },
            "route": {"node_ids": [], "node_index": 0},
        }
        p1 = {"owned_ghost_ids": []}
        p2 = {"owned_ghost_ids": []}

        settle_profile(p1, state, "p1", domain, "retreated", "team-run", False)
        settle_profile(p2, state, "p2", domain, "retreated", "team-run", False)

        self.assertEqual(p1["case_history"][0]["countered_rules"], ["rain_domain"])
        self.assertEqual(p2["case_history"][0]["countered_rules"], [])

    def test_manual_gate_evidence_requires_current_version_and_nonempty_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence_root = Path(directory)
            (evidence_root / "qq.md").write_text("QQ record", encoding="utf-8")
            (evidence_root / "replay.json").write_text("{}", encoding="utf-8")
            (evidence_root / "profile-v7.md").write_text(
                "v6 to v7 migration record", encoding="utf-8"
            )
            (evidence_root / "relationships.md").write_text(
                "relationship thresholds and member isolation", encoding="utf-8"
            )
            evidence = {
                "plugin_version": "3.0.0.dev81",
                "single_player_qq": {
                    "status": "passed",
                    "note": "QQ 群聊记录 2026-12-03",
                    "evidence_files": ["qq.md"],
                },
                "team_qq": {"status": "passed", "note": "", "evidence_files": []},
                "legacy_migration_and_rollback": {
                    "status": "pending",
                    "note": "",
                    "evidence_files": [],
                },
                "profile_v6_to_v7_event_log_retention": {
                    "status": "passed",
                    "note": "最近 30 条简报回执及顺序已核对",
                    "evidence_files": ["profile-v7.md"],
                },
                "relationship_progression": {
                    "status": "passed",
                    "note": "阶段边界与团队个人归属已核对",
                    "evidence_files": ["relationships.md"],
                },
                "live_replay": {
                    "status": "failed",
                    "note": "replay mismatch",
                    "evidence_files": ["replay.json"],
                },
            }

            current = _manual_gate_results(
                evidence, "3.0.0.dev81", evidence_root
            )
            stale = _manual_gate_results(
                evidence, "3.0.0.dev82", evidence_root
            )

        self.assertEqual(current["single_player_qq"]["status"], "passed")
        self.assertEqual(current["team_qq"]["status"], "pending")
        self.assertEqual(
            current["profile_v6_to_v7_event_log_retention"]["status"], "passed"
        )
        self.assertEqual(current["relationship_progression"]["status"], "passed")
        self.assertEqual(stale["single_player_qq"]["status"], "pending")
        self.assertEqual(
            stale["profile_v6_to_v7_event_log_retention"]["status"], "pending"
        )
        self.assertEqual(stale["relationship_progression"]["status"], "pending")
        self.assertEqual(current["live_replay"]["status"], "failed")

    def test_acceptance_status_requires_automatic_manual_and_issue_gates(self) -> None:
        gates = {
            gate: {
                "status": "passed",
                "evidence_files": [f"{gate}.md"],
            }
            for gate in (
                "single_player_qq",
                "team_qq",
                "legacy_migration_and_rollback",
                "profile_v6_to_v7_event_log_retention",
                "relationship_progression",
                "live_replay",
            )
        }
        gates["open_priority_issue_ids"] = []

        self.assertEqual(_overall_status(True, gates), "passed")
        missing_migration_gate = dict(gates)
        missing_migration_gate.pop("profile_v6_to_v7_event_log_retention")
        self.assertEqual(
            _overall_status(True, missing_migration_gate),
            "automated_checks_passed_manual_gates_pending",
        )
        missing_relationship_gate = dict(gates)
        missing_relationship_gate.pop("relationship_progression")
        self.assertEqual(
            _overall_status(True, missing_relationship_gate),
            "automated_checks_passed_manual_gates_pending",
        )
        gates["open_priority_issue_ids"] = ["BAL-3.0-001"]
        self.assertEqual(
            _overall_status(True, gates),
            "automated_checks_passed_manual_gates_pending",
        )
        gates["team_qq"] = {"status": "failed", "evidence": "team.log"}
        self.assertEqual(_overall_status(True, gates), "manual_gates_failed")
        self.assertEqual(_overall_status(False, gates), "failed_or_incomplete")

    def test_campaign_deadlock_gate_requires_current_complete_consistent_samples(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "campaign_solo.jsonl"
            metadata = {
                "record_type": "metadata",
                "samples": 1,
                "plugin_version": "3.0.0.dev103",
            }
            campaign = {
                "record_type": "campaign",
                "mode": "solo",
                "sample": 0,
                "plugin_version": "3.0.0.dev103",
                "attempts": [],
                "optional_results": [],
                "play_metrics": {
                    "deadlock_attempts": 0,
                    "deadlock_successful_pairs": 0,
                    "member_metrics": {
                        "leader": {
                            "deadlock_attempts": 0,
                            "deadlock_successful_pairs": 0,
                        }
                    },
                },
            }
            path.write_text(
                "\n".join(
                    json.dumps(item, ensure_ascii=False)
                    for item in (metadata, campaign)
                )
                + "\n",
                encoding="utf-8",
            )

            passed, results = _campaign_deadlock_gate_results(
                [("solo", "solo", path)], "3.0.0.dev103", 1
            )
            self.assertTrue(passed)
            self.assertEqual(results[0]["status"], "passed")

            campaign["play_metrics"]["deadlock_successful_pairs"] = 1
            path.write_text(
                "\n".join(
                    json.dumps(item, ensure_ascii=False)
                    for item in (metadata, campaign)
                )
                + "\n",
                encoding="utf-8",
            )
            passed, results = _campaign_deadlock_gate_results(
                [("solo", "solo", path)], "3.0.0.dev103", 1
            )
            self.assertFalse(passed)
            self.assertEqual(results[0]["status"], "failed_or_incomplete")
            self.assertEqual(
                results[0]["failed_samples"][0]["status"], "结果不一致"
            )

            passed, results = _campaign_deadlock_gate_results(
                [("solo", "solo", Path(directory) / "missing.jsonl")],
                "3.0.0.dev103",
                1,
            )
            self.assertFalse(passed)
            self.assertEqual(results[0]["status"], "failed_or_incomplete")

    def test_acceptance_manifest_requires_every_event_card_in_branch_samples(self) -> None:
        content_validation = {
            "plugin_version": "3.0.0.dev114",
            "3_0_coverage": {
                "latest_event_ids": ["card_a", "card_b"],
                "latest_event_choices": {
                    "card_a": ["choice_a"],
                    "card_b": ["choice_b", "choice_followup"],
                },
            },
        }
        branch_results = {
            "metadata": {
                "plugin_version": "3.0.0.dev114",
                "include_events": "True",
                "samples_per_row": "3",
            },
            "rows": [
                {
                    "samples": "3",
                    "branch_choices_json": json.dumps(
                        [
                            {
                                "type": "daily_event",
                                "parent_id": "card_a",
                                "choice_id": "choice_a",
                            },
                            {
                                "type": "daily_event",
                                "parent_id": "card_b",
                                "choice_id": "choice_b",
                            },
                            {
                                "type": "daily_event",
                                "parent_id": "card_b",
                                "choice_id": "choice_followup",
                            },
                        ]
                    )
                }
            ],
        }

        passed, result = _event_card_coverage_result(
            content_validation, branch_results, "3.0.0.dev114", 3
        )

        self.assertTrue(passed)
        self.assertEqual(result["status"], "passed")

        branch_results["rows"][0]["branch_choices_json"] = json.dumps(
            [
                {
                    "type": "daily_event",
                    "parent_id": "card_a",
                    "choice_id": "choice_a",
                },
                {
                    "type": "daily_event",
                    "parent_id": "card_b",
                    "choice_id": "choice_b",
                },
            ]
        )
        persistent_attempts = [
            {
                "branch_choices": [
                    {
                        "type": "daily_event",
                        "parent_id": "card_b",
                        "choice_id": "choice_followup",
                    }
                ]
            }
        ]
        persistent_optional_results = [
            {
                "attempts": [
                    {
                        "branch_choices": [
                            {
                                "type": "daily_event",
                                "parent_id": "card_a",
                                "choice_id": "choice_a",
                            }
                        ]
                    }
                ]
            }
        ]
        campaign_record = {
            "record_type": "campaign",
            "plugin_version": "3.0.0.dev114",
            "mode": "solo",
            "attempts": persistent_attempts,
            "optional_results": persistent_optional_results,
        }

        passed, result = _event_card_coverage_result(
            content_validation,
            branch_results,
            "3.0.0.dev114",
            3,
            campaign_records=[campaign_record],
        )

        self.assertTrue(passed)
        self.assertEqual(len(persistent_attempts), 1)
        self.assertEqual(len(persistent_optional_results[0]["attempts"]), 1)

        incomplete_catalog = {
            "plugin_version": "3.0.0.dev114",
            "3_0_coverage": {
                "latest_event_ids": ["event_a", "event_b"],
                "latest_event_choices": {"event_a": ["choice_1"]},
            },
        }
        passed, result = _event_card_coverage_result(
            incomplete_catalog, branch_results, "3.0.0.dev114", 3
        )
        self.assertFalse(passed)
        self.assertIn("缺少事件卡选项列表", result["evidence"])

        empty_option_catalog = {
            "plugin_version": "3.0.0.dev114",
            "3_0_coverage": {
                "latest_event_ids": ["card_a", "card_b"],
                "latest_event_choices": {
                    "card_a": ["choice_a"],
                    "card_b": [],
                },
            },
        }
        passed, result = _event_card_coverage_result(
            empty_option_catalog, branch_results, "3.0.0.dev114", 3
        )
        self.assertFalse(passed)
        self.assertIn("没有有效选项", result["evidence"])

        branch_results["rows"][0]["branch_choices_json"] = json.dumps(
            [
                {
                    "type": "daily_event",
                    "parent_id": "card_a",
                    "choice_id": "choice_a",
                }
            ]
        )
        passed, result = _event_card_coverage_result(
            content_validation, branch_results, "3.0.0.dev114", 3
        )
        self.assertFalse(passed)
        self.assertEqual(result["status"], "failed_or_incomplete")
        self.assertIn("card_b", result["evidence"])

        branch_results["metadata"]["include_events"] = "False"
        passed, result = _event_card_coverage_result(
            content_validation, branch_results, "3.0.0.dev114", 3
        )
        self.assertFalse(passed)
        self.assertEqual(result["status"], "failed_or_incomplete")

        branch_results["metadata"]["include_events"] = "True"
        branch_results["metadata"]["samples_per_row"] = "2"
        branch_results["rows"][0]["samples"] = "2"
        branch_results["rows"][0]["branch_choices_json"] = json.dumps(
            [
                {
                    "type": "daily_event",
                    "parent_id": "card_a",
                    "choice_id": "choice_a",
                },
                {
                    "type": "daily_event",
                    "parent_id": "card_b",
                    "choice_id": "choice_b",
                },
            ]
        )
        passed, result = _event_card_coverage_result(
            content_validation, branch_results, "3.0.0.dev114", 3
        )
        self.assertFalse(passed)
        self.assertIn("样本数", result["evidence"])

    def test_campaign_report_embeds_acceptance_manifest_when_supplied(self) -> None:
        records = [
            {
                "record_type": "metadata",
                "samples": 1,
                "modes": ["solo"],
                "seed": "manifest-seed",
            },
            {
                "record_type": "campaign",
                "sample": 0,
                "mode": "solo",
                "plugin_version": "3.0.0.dev70",
                "difficulty": "normal",
                "outcome": "campaign_incomplete",
                "ascended": False,
                "mainline_completed": 0,
                "mainline_expected": 15,
                "member_progress": {},
                "attempts": [],
                "optional_results": [],
                "player_journal": [],
            },
        ]
        manifest = {
            "plugin_version": "3.0.0.dev70",
            "overall_status": "failed_or_incomplete",
            "automated_checks_status": "failed_or_incomplete",
            "stages": [
                {
                    "name": "chapter_simulation",
                    "status": "failed",
                    "exit_code": 1,
                    "duration_seconds": 1.25,
                    "artifact_states": {"chapter.csv": False},
                }
            ],
            "campaign_deadlock_metrics": [
                {
                    "mode": "solo",
                    "label": "solo",
                    "status": "failed_or_incomplete",
                    "expected_samples": 1,
                    "recorded_samples": [],
                    "failed_samples": [
                        {
                            "sample": "coverage",
                            "status": "结果不完整",
                            "evidence": "missing sample",
                        }
                    ],
                    "evidence": "发现 1 项指标或覆盖问题",
                }
            ],
            "event_card_coverage": {
                "status": "failed_or_incomplete",
                "gate_status": "结果不完整",
                "evidence": "实跑观察到 1/2 张最新事件卡；未观察：event_b",
            },
            "manual_gates": {
                "single_player_qq": {
                    "status": "passed",
                    "note": "QQ test2 单人七中学校记录",
                    "evidence_files": [],
                },
                "team_qq": {
                    "status": "pending",
                    "note": "",
                    "evidence_files": [],
                },
                "legacy_migration_and_rollback": {
                    "status": "pending",
                    "note": "",
                    "evidence_files": [],
                },
                "profile_v6_to_v7_event_log_retention": {
                    "status": "pending",
                    "note": "等待 v6 简报日志有界迁移证据",
                    "evidence_files": [],
                },
                "relationship_progression": {
                    "status": "pending",
                    "note": "等待关系阶段与团队个人归属证据",
                    "evidence_files": [],
                },
                "live_replay": {
                    "status": "pending",
                    "note": "",
                    "evidence_files": [],
                },
                "open_priority_issue_ids": ["BAL-3.0-001"],
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            evidence_file = Path(directory) / "single-player-qq.md"
            evidence_file.write_text("test evidence", encoding="utf-8")
            manifest["manual_gates"]["single_player_qq"]["evidence_files"] = [
                str(evidence_file)
            ]

            report = render_campaign_report(
                records, "solo", 1, "3.0.0.dev70", acceptance_manifest=manifest
            )

            self.assertIn("本地验收编排结果", report)
            self.assertIn("chapter_simulation", report)
            self.assertIn("chapter.csv", report)
            self.assertIn("team_qq", report)
            self.assertIn("战役死机指标批次验收", report)
            self.assertIn("结果不完整", report)
            self.assertIn("事件卡实跑覆盖：结果不完整", report)
            self.assertIn("event_b", report)
            self.assertIn("单人 QQ 实机 | 通过", report)
            self.assertIn("profile v6→v7 简报记忆迁移 | 待验", report)
            self.assertIn("人物关系阶段与个人归属 | 待验", report)
            self.assertIn("QQ test2 单人七中学校记录", report)

            stale_manifest = {**manifest, "plugin_version": "3.0.0.dev69"}
            stale_report = render_campaign_report(
                records, "solo", 1, "3.0.0.dev70", acceptance_manifest=stale_manifest
            )
            self.assertIn("清单版本与当前报告版本不符", stale_report)
            self.assertIn("整体状态：版本待验证", stale_report)
            self.assertIn("单人 QQ 实机 | 待验", stale_report)

    def test_acceptance_manifest_report_lists_failed_stage_and_pending_manual_gates(self) -> None:
        rendered = "\n".join(
            _format_acceptance_manifest(
                {
                    "plugin_version": "3.0.0.dev70",
                    "automated_checks_status": "failed_or_incomplete",
                    "stages": [
                        {
                            "name": "chapter_simulation",
                            "status": "failed",
                            "exit_code": 1,
                            "duration_seconds": 0.5,
                            "stderr_path": "/tmp/chapter.stderr.log",
                            "artifacts": ["chapter.csv"],
                            "artifact_states": {"chapter.csv": False},
                        }
                    ],
                    "event_card_coverage": {
                        "status": "failed_or_incomplete",
                        "gate_status": "结果不完整",
                        "evidence": "实跑观察到 1/2 张最新事件卡；未观察：event_b",
                    },
                    "manual_gates": {
                        "single_player_qq": "pending",
                        "team_qq": "pending",
                        "legacy_migration_and_rollback": "pending",
                        "profile_v6_to_v7_event_log_retention": "pending",
                        "relationship_progression": "pending",
                        "open_priority_issue_ids": ["BAL-3.0-001"],
                    },
                }
            )
        )

        self.assertIn("chapter_simulation", rendered)
        self.assertIn("exit 1", rendered)
        self.assertIn("BAL-3.0-001", rendered)
        self.assertIn("single_player_qq", rendered)
        self.assertIn("profile_v6_to_v7_event_log_retention", rendered)
        self.assertIn("事件卡实跑覆盖：结果不完整", rendered)
        self.assertIn("event_b", rendered)

    def test_four_person_simulation_filter_respects_each_domain_party_limit(self) -> None:
        three_person_domain = {"party_size": {"min": 2, "max": 3}}
        four_person_domain = {"party_size": {"min": 2, "max": 4}}
        default_party_domain = {}

        self.assertFalse(_party_size_supported(three_person_domain, 4))
        self.assertTrue(_party_size_supported(three_person_domain, 3))
        self.assertTrue(_party_size_supported(four_person_domain, 4))
        self.assertTrue(_party_size_supported(default_party_domain, 4))

    def test_report_includes_content_and_regression_failure_details(self) -> None:
        content_lines = _format_content_validation(
            {
                "plugin_version": "3.0.0.dev69",
                "3_0_coverage": {"ready": False, "requirements": {}},
                "validation_errors": ["stories/example.json: bad domain_ref"],
            }
        )
        regression_lines = _format_regression_results(
            {
                "was_successful": False,
                "test_count": 1,
                "recorded_test_case_count": 1,
                "failed": 1,
                "errors": 0,
                "skipped": 0,
                "environment": {},
                "tests": [
                    {
                        "id": "tests.test_content.BadReference",
                        "status": "failed",
                        "details": "AssertionError: bad content reference",
                    }
                ],
            }
        )

        self.assertTrue(any("bad domain_ref" in line for line in content_lines))
        self.assertTrue(
            any(
                "AssertionError: bad content reference" in line
                for line in regression_lines
            )
        )

    def test_acceptance_orchestrator_source_has_valid_python_syntax(self) -> None:
        runner_path = ROOT / "tools" / "run_3_0_acceptance.py"
        source = runner_path.read_text(encoding="utf-8")

        syntax_tree = ast.parse(source, filename=str(runner_path))

        self.assertIsInstance(syntax_tree, ast.Module)

    def test_acceptance_orchestrator_only_sets_party_size_for_party_mode(self) -> None:
        solo_arguments = _campaign_sim_arguments(
            "solo", 1, 20, "solo-seed", 3
        )
        party_arguments = _campaign_sim_arguments(
            "party", 4, 20, "party-seed", 3
        )

        self.assertNotIn("--party-size", solo_arguments)
        self.assertEqual(party_arguments[party_arguments.index("--party-size") + 1], "4")

    def test_daily_event_preview_key_is_once_per_profile_and_game_date(self) -> None:
        payload = {"game_date_override": "2026-01-01", "passed_days": 0}

        first_preview = _daily_event_preview_key("profile-a", payload)
        same_day_preview = _daily_event_preview_key("profile-a", payload)
        next_day_preview = _daily_event_preview_key(
            "profile-a", {**payload, "passed_days": 1}
        )
        other_member_preview = _daily_event_preview_key("profile-b", payload)

        self.assertEqual(first_preview, same_day_preview)
        self.assertNotEqual(first_preview, next_day_preview)
        self.assertNotEqual(first_preview, other_member_preview)

    def test_campaign_batch_summary_counts_ascension_retries_and_stale_versions(self) -> None:
        records = [
            {
                "record_type": "metadata",
                "samples": 1,
                "modes": ["solo"],
            },
            {
                "record_type": "campaign",
                "mode": "solo",
                "party_size": 1,
                "sample": 0,
                "plugin_version": "3.0.0.dev57",
                "outcome": "ascended",
                "ascended": True,
                "attempt_count": 16,
                "total_actions": 80,
                "total_rest_days": 8,
                "stop_reason": "ascended",
                "mainline_expected": 15,
                "member_progress": {
                    "leader": {"mainline_completed": 15},
                    "member_2": {"mainline_completed": 12},
                },
                "play_metrics": {
                    "optional_domains_completed": 2,
                    "optional_domains_incomplete": 0,
                    "attempt_outcomes": {"completed": 15, "dead": 1},
                },
                "attempts": [
                    {
                        "domain_id": "mall_headswap",
                        "outcome": "dead",
                        "leader_completed": False,
                    }
                ],
            },
            {
                "record_type": "campaign",
                "mode": "solo",
                "party_size": 1,
                "sample": 0,
                "plugin_version": "3.0.0.dev56",
                "outcome": "attempt_limit_reached",
                "ascended": False,
                "attempt_count": 20,
                "total_actions": 100,
                "total_rest_days": 10,
                "stop_reason": "attempt_limit_reached",
                "play_metrics": {
                    "optional_domains_completed": 1,
                    "optional_domains_incomplete": 1,
                    "attempt_outcomes": {"retreated": 1},
                },
                "attempts": [
                    {
                        "domain_id": "ghost_lake",
                        "outcome": "attempt_limit_reached",
                        "leader_completed": False,
                    }
                ],
            },
        ]

        summary = "\n".join(_campaign_batch_summary(records, "solo", "3.0.0.dev57"))

        self.assertIn("3.0.0.dev57 | 1 | 1 | 1/1", summary)
        self.assertIn("全体成员主线完成", summary)
        self.assertIn("1/2", summary)
        self.assertIn("1/2", summary)
        self.assertIn("3.0.0.dev56 | 1 | 1 | 0/1", summary)
        self.assertIn("不同插件版本与队伍规模分别统计，不混算置信区间", summary)
        self.assertIn("只有匹配版本组可作为当前版本证据", summary)
        self.assertIn("attempt_limit_reached", summary)
        self.assertIn("失败尝试分布", summary)
        self.assertIn("mall_headswap", summary)
        self.assertIn("ghost_lake", summary)

    def test_campaign_batch_summary_normalizes_party_actions_per_player(self) -> None:
        records = [
            {
                "record_type": "metadata",
                "samples": 1,
                "modes": ["party"],
                "party_size": 4,
            },
            {
                "record_type": "campaign",
                "mode": "party",
                "sample": 0,
                "party_size": 4,
                "plugin_version": "3.0.0.dev57",
                "outcome": "campaign_incomplete",
                "ascended": False,
                "attempt_count": 5,
                "total_actions": 40,
                "total_rest_days": 2,
                "play_metrics": {},
            }
        ]

        summary = "\n".join(
            _campaign_batch_summary(records, "party", "3.0.0.dev57")
        )

        self.assertIn("平均行动/人", summary)
        self.assertIn("10.00", summary)

    def test_campaign_batch_summary_separates_party_sizes_and_checks_each_sample_set(self) -> None:
        records = [
            {
                "record_type": "metadata",
                "samples": 2,
                "modes": ["party"],
                "party_size": 4,
            },
            {
                "record_type": "campaign",
                "mode": "party",
                "party_size": 2,
                "plugin_version": "3.0.0.dev60",
                "sample": 0,
                "outcome": "ascended",
                "ascended": True,
                "attempt_count": 15,
                "total_actions": 60,
                "total_rest_days": 5,
                "member_progress": {},
                "play_metrics": {},
            },
            {
                "record_type": "campaign",
                "mode": "party",
                "party_size": 4,
                "plugin_version": "3.0.0.dev60",
                "sample": 0,
                "outcome": "campaign_incomplete",
                "ascended": False,
                "attempt_count": 20,
                "total_actions": 100,
                "total_rest_days": 8,
                "member_progress": {},
                "play_metrics": {},
            },
        ]

        summary = "\n".join(
            _campaign_batch_summary(records, "party", "3.0.0.dev60")
        )

        self.assertIn("队伍人数", summary)
        self.assertIn("版本/队伍组 2，完整组 0", summary)
        self.assertIn("样本索引：不完整", summary)
        self.assertIn("3.0.0.dev60 | 2 | 1 | 1/1", summary)
        self.assertIn("3.0.0.dev60 | 4 | 1 | 0/1", summary)

    def test_campaign_metrics_summarize_outcomes_retries_and_member_settlements(self) -> None:
        mainline_attempts = [
            {
                "domain_id": "chapter_one",
                "attempt": 1,
                "outcome": "dead",
                "members": {
                    "leader": {
                        "eligible_for_settlement": True,
                        "chapter_completed": False,
                        "captured_this_run": ["knock_ghost"],
                        "deadlock_attempts": 2,
                        "deadlock_successful_pairs": 1,
                    },
                    "member_2": {
                        "eligible_for_settlement": True,
                        "chapter_completed": True,
                        "captured_this_run": [],
                        "deadlock_attempts": 1,
                        "deadlock_successful_pairs": 0,
                    },
                },
            },
            {
                "domain_id": "chapter_one",
                "attempt": 2,
                "outcome": "completed",
                "members": {
                    "leader": {
                        "eligible_for_settlement": True,
                        "chapter_completed": True,
                        "captured_this_run": [],
                        "deadlock_attempts": 1,
                        "deadlock_successful_pairs": 0,
                    },
                    "member_2": {
                        "eligible_for_settlement": True,
                        "chapter_completed": True,
                        "captured_this_run": [],
                        "deadlock_attempts": 0,
                        "deadlock_successful_pairs": 0,
                    },
                },
            },
        ]
        optional_results = [
            {
                "domain_id": "optional_case",
                "status": "completed",
                "attempts": [
                    {
                        "attempt": 1,
                        "outcome": "completed",
                        "members": {
                            "leader": {
                                "eligible_for_settlement": True,
                                "chapter_completed": True,
                                "captured_this_run": ["lake_ghost"],
                                "deadlock_attempts": 1,
                                "deadlock_successful_pairs": 1,
                            }
                        },
                    }
                ],
            }
        ]

        metrics = _campaign_play_metrics(
            mainline_attempts, optional_results, ("leader", "member_2")
        )
        report_lines = _format_play_metrics(metrics)
        report_text = "\n".join(report_lines)

        self.assertEqual(metrics["attempt_outcomes"], {"completed": 2, "dead": 1})
        self.assertEqual(metrics["mainline_retry_count"], 1)
        self.assertEqual(metrics["optional_retry_count"], 0)
        self.assertEqual(metrics["optional_domains_completed"], 1)
        self.assertEqual(
            metrics["member_metrics"]["member_2"]["mainline_chapter_clears"], 1
        )
        self.assertEqual(
            metrics["member_metrics"]["leader"]["captured_ghost_ids"],
            ["knock_ghost", "lake_ghost"],
        )
        self.assertEqual(metrics["deadlock_attempts"], 5)
        self.assertEqual(metrics["deadlock_successful_pairs"], 2)
        self.assertEqual(
            metrics["member_metrics"]["leader"]["deadlock_attempts"], 4
        )
        self.assertEqual(
            metrics["member_metrics"]["leader"]["deadlock_successful_pairs"], 2
        )
        self.assertEqual(
            metrics["member_metrics"]["member_2"]["deadlock_attempts"], 1
        )
        self.assertIn("dead 1 次", report_text)
        self.assertIn("主线重试：1 次", report_text)
        self.assertIn("死机策略共 5 次尝试，成功 2 对", report_text)

    def test_deadlock_run_metrics_attribute_attempts_and_successes_to_members(self) -> None:
        identities = {
            "leader": Identity("adapter", "adapter", "user-a", ""),
            "member_2": Identity("adapter", "adapter", "user-b", ""),
        }
        metrics = _deadlock_run_metrics(
            {
                "party": True,
                "action_log": [
                    {"actor_user_id": "user-a", "action": {"type": "deadlock"}},
                    {
                        "actor_user_id": "user-a",
                        "action": {"type": "deadlock", "target": "ghost-a"},
                    },
                    {"actor_user_id": "user-b", "action": {"type": "attack"}},
                    {"actor_user_id": "unknown", "action": {"type": "deadlock"}},
                ],
                "deadlock_pairs_by_profile": {"profile-a": 1},
            },
            identities,
            {"leader": "profile-a", "member_2": "profile-b"},
            "party",
        )

        self.assertEqual(
            metrics,
            {
                "leader": {"attempts": 2, "successful_pairs": 1},
                "member_2": {"attempts": 0, "successful_pairs": 0},
            },
        )

        solo_metrics = _deadlock_run_metrics(
            {
                "action_log": [
                    {"actor_user_id": "user-a", "action": {"type": "deadlock"}}
                ],
                "deadlock_pairs": 1,
            },
            {"leader": identities["leader"]},
            {"leader": "profile-a"},
            "solo",
        )

        self.assertEqual(
            solo_metrics,
            {"leader": {"attempts": 1, "successful_pairs": 1}},
        )

    def test_campaign_batch_summary_reports_deadlock_success_rate(self) -> None:
        summary = "\n".join(
            _campaign_batch_summary(
                [
                    {
                        "record_type": "metadata",
                        "samples": 1,
                    },
                    {
                        "record_type": "campaign",
                        "mode": "solo",
                        "sample": 0,
                        "party_size": 1,
                        "plugin_version": "3.0.0.dev102",
                        "outcome": "ascended",
                        "ascended": True,
                        "attempt_count": 15,
                        "total_actions": 12,
                        "total_rest_days": 2,
                        "mainline_expected": 15,
                        "member_progress": {},
                        "play_metrics": {
                            "deadlock_attempts": 4,
                            "deadlock_successful_pairs": 2,
                        },
                    },
                ],
                "solo",
                "3.0.0.dev102",
            )
        )

        self.assertIn("死机成功率", summary)
        self.assertIn("50.0%", summary)

    def test_rejected_campaign_action_remains_in_player_journal(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.mode = "solo"
        trial.run_id = "run"
        trial.sequence = 0
        trial.action_namespace = "journal-test"
        trial.profile_ids = {"leader": "profile"}
        trial.identities = {
            "leader": Identity("adapter", "adapter", "user-a", "")
        }
        trial.player_journal = []
        trial.action_responses = []
        trial.repository = None
        state = {
            "action_log_sequence": 3,
            "domain_id": "seven_school",
            "phase": "explore",
            "players": {
                "profile": {
                    "alive": True,
                    "hp": 100,
                    "san": 100,
                    "actions_taken": 2,
                    "inventory": {},
                    "ghost_unit_ids": [],
                }
            },
            "ghost_units": [],
        }
        run = {"version": 4, "state": state}

        class Repository:
            def run_snapshot(self, _run_id):
                return run

            def get_profile(self, _identity):
                return {
                    "profile_id": "profile",
                    "payload": {
                        "completed_domains": [],
                        "owned_ghost_ids": [],
                        "active_ghost_ids": [],
                        "campaign_resources": {},
                        "daily": {"used": 2},
                    },
                }

            def get_active_run(self, _identity):
                return run

        class Service:
            @staticmethod
            def perform_text_action(_identity, _action):
                return SimpleNamespace(text="行动次数不足，当前操作未结算。")

            @staticmethod
            def _command_for_action(_run, _action):
                return "/鬼域 调查 线索"

        trial.repository = Repository()
        trial.solo = Service()
        trial.handler = SimpleNamespace(_profile_relation_lines=lambda _payload: [])

        accepted, response = trial._submit("profile", {"type": "investigate"})

        self.assertFalse(accepted)
        self.assertIn("未结算", response)
        self.assertEqual(len(trial.player_journal), 1)
        self.assertEqual(trial.player_journal[0]["type"], "rejected_action")
        self.assertEqual(trial.player_journal[0]["command"], "/鬼域 调查 线索")
        self.assertEqual(trial.action_responses, [])

    def test_campaign_report_labels_simulation_and_includes_player_path(self) -> None:
        records = [
            {
                "record_type": "metadata",
                "samples": 1,
                "seed": "report-seed",
                "modes": ["solo"],
                "party_size": 2,
                "trace_sample": 1,
                "policy": "scripted reference player",
                "python_version": "3.12.14",
                "platform": "simulation-platform",
            },
            {
                "record_type": "campaign",
                "plugin_version": "3.0.0.dev37",
                "sample": 0,
                "mode": "solo",
                "difficulty": "normal",
                "outcome": "ascended",
                "ascended": True,
                "mainline_completed": 15,
                "mainline_expected": 15,
                "attempt_count": 15,
                "total_actions": 40,
                "total_rest_days": 4,
                "play_metrics": {
                    "attempt_outcomes": {"completed": 15, "dead": 2},
                    "mainline_retry_count": 2,
                    "optional_retry_count": 1,
                    "optional_domains_completed": 10,
                    "optional_domains_incomplete": 1,
                    "member_metrics": {
                        "leader": {
                            "settlement_eligible_attempts": 16,
                            "mainline_chapter_clears": 15,
                            "optional_chapter_clears": 10,
                            "captured_ghost_ids": ["door_ghost"],
                        }
                    },
                },
                "member_progress": {
                    "leader": {
                        "mainline_completed": 15,
                        "ascended": True,
                        "owned_ghosts": ["sick_ghost", "door_ghost"],
                        "max_ghost_slots": 2,
                        "soul_shards": 3,
                        "passed_days": 4,
                        "lifespan_days": 86,
                    }
                },
                "attempts": [
                    {
                        "domain_id": "seven_school",
                        "domain_name": "七中学校",
                        "attempt": 1,
                        "outcome": "completed",
                        "leader_completed": True,
                        "actions": 4,
                        "rest_days": 1,
                        "branch_choices": [
                            {"parent_id": "survivor", "choice_id": "help"}
                        ],
                    }
                ],
                "simulation_setup": [
                    {
                        "actor_role": "leader",
                        "kind": "simulation_harness_profile_setup",
                        "player_command": False,
                        "purpose": "fixed seed/date",
                        "fields": {
                            "daily_event_seed": "report-seed:events",
                            "game_date_override": "2026-01-01",
                        },
                    }
                ],
                "optional_results": [],
                "player_journal": [
                    {
                        "sequence": 1,
                        "actor_role": "leader",
                        "type": "command",
                        "command": "/鬼域 开始",
                        "result_text": "总部档案已建立。",
                        "before": {"owned_ghost_count": 0},
                        "after": {"owned_ghost_count": 1},
                    },
                    {
                        "sequence": 2,
                        "actor_role": "leader",
                        "type": "rejected_action",
                        "command": "/鬼域 调查 线索",
                        "result_text": "今日行动已用尽。",
                        "before": {"daily_actions_used": 8},
                        "after": {"daily_actions_used": 8},
                    },
                ],
            },
        ]

        report = render_campaign_report(
            records,
            "solo",
            1,
            "3.0.0.dev37",
            content_validation={
                "plugin_version": "3.0.0.dev37",
                "3_0_coverage": {
                    "ready": True,
                    "mainline_domain_count": 15,
                    "optional_domain_count": 11,
                    "domains_with_dual_investigation": 26,
                    "event_card_count": 14,
                    "latest_event_ids": ["report_event"],
                    "latest_event_choices": {"report_event": ["report_choice"]},
                    "relationship_character_count": 11,
                    "requirements": {"mainline_unlock_path": True},
                }
            },
            regression_results={
                "was_successful": True,
                "environment": {
                    "python_version": "3.12.14",
                    "platform": "test-platform",
                    "plugin_version": "3.0.0.dev37",
                },
                "test_count": 1,
                "recorded_test_case_count": 1,
                "recorded_result_count": 1,
                "passed": 1,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "duration_seconds": 1.2,
                "tests": [{"id": "test_sample", "status": "passed"}],
            },
            chapter_results=[
                {
                    "domain_id": "seven_school",
                    "pack_version": "1.3.0",
                    "mode": "solo",
                    "party_size": "1",
                    "difficulty": "normal",
                    "samples": "1",
                    "completion_rate": "1.0",
                    "completion_95ci_low": "0.2065",
                    "completion_95ci_high": "1.0",
                    "mean_actions_per_player": "8.0",
                    "mean_rest_days": "1.0",
                    "mean_soul_shards_delta_per_player": "1.0",
                }
            ],
            balance_results=[
                {
                    "domain_id": "seven_school",
                    "pack_version": "1.3.0",
                    "mode": "solo",
                    "difficulty": "normal",
                    "encounter_id": "knock_ghost",
                    "samples": "10",
                    "battle_win_rate": "0.8",
                    "win_95ci_low": "0.4902",
                    "win_95ci_high": "0.9433",
                    "victory": "8",
                    "defeat": "2",
                    "retreated": "0",
                    "timeout": "0",
                }
            ],
            branch_results={
                "metadata": {
                    "plugin_version": "3.0.0.dev37",
                    "samples_per_row": "50",
                    "python_version": "3.12.14",
                    "platform": "simulation-platform",
                    "include_events": "True",
                },
                "rows": [
                    {
                        "domain_id": "seven_school",
                        "pack_version": "1.3.0",
                        "mode": "solo",
                        "difficulty": "normal",
                        "samples": "50",
                        "observed_branch_choices": "8",
                        "branch_choices_json": json.dumps(
                            [
                                {
                                    "type": "daily_event",
                                    "parent_id": "report_event",
                                    "choice_id": "report_choice",
                                }
                            ]
                        ),
                        "completion_rate": "0.8",
                    }
                ],
            },
            replay_result={
                "ok": True,
                "reason": "all recorded actions reproduced",
                "replayed_actions": 4,
            },
            issue_ledger={
                "updated_for_plugin_version": "3.0.0.dev37",
                "issues": [
                    {
                        "id": "BAL-3.0-001",
                        "title": "Balance review remains open",
                        "severity": "P1",
                        "status": "open",
                        "reproduction": "Run baseline seeds.",
                        "impact": "Could be too difficult.",
                        "fix": "Persistent campaign capture strategy added.",
                        "verification": "Fix has not been re-simulated.",
                        "remaining_evidence": "Rerun campaign simulation.",
                        "source": "test ledger",
                    }
                ]
            },
        )

        self.assertIn("不是 AstrBot/QQ 实机验收记录", report)
        self.assertIn("/鬼域 开始", report)
        self.assertIn("七中学校", report)
        self.assertIn("状态变化", report)
        self.assertIn("发现问题与修复记录", report)
        self.assertIn("玩家操作卡点 #2", report)
        self.assertIn("不自动归类为代码缺陷", report)
        self.assertIn("BAL-3.0-001", report)
        self.assertIn("Fix has not been re-simulated.", report)
        self.assertIn("P0/P1 缺陷关闭", report)
        self.assertIn("未通过/待关闭或待证", report)
        self.assertIn("整体验收状态 | 未就绪", report)
        self.assertIn("台账版本：`3.0.0.dev37`", report)
        self.assertIn("模拟器固定输入", report)
        self.assertIn("不属于玩家实际输入", report)
        self.assertIn("自动化回归", report)
        self.assertIn("3.12.14", report)
        self.assertIn("test-platform", report)
        self.assertIn("simulation-platform", report)
        self.assertIn("发布门槛证据状态", report)
        self.assertIn("单人 QQ 实机", report)
        self.assertIn("本模拟报告不包含 QQ 客户端证据", report)
        self.assertIn("内容校验", report)
        self.assertIn("实际分支覆盖", report)
        self.assertIn("事件卡实跑覆盖 | 通过", report)
        self.assertIn("1/1", report)
        self.assertIn("branch_choices_json", report)
        self.assertIn("动作回放", report)
        self.assertIn("战役尝试与成员结算统计", report)
        self.assertIn("dead 2 次", report)
        self.assertIn("completion_95ci_low", report)
        self.assertIn("win_95ci_high", report)
        self.assertIn("M5/M6 验收指令清单", report)
        self.assertIn("smoke_canon", report)
        self.assertIn("未覆盖范围", report)

    def test_report_reconstructs_both_mode_campaign_command(self) -> None:
        command = _simulation_command(
            {
                "samples": 3,
                "modes": ["solo", "party"],
                "seed": "report seed",
                "party_size": 4,
                "trace_sample": 2,
            }
        )

        self.assertIn("--mode both", command)
        self.assertIn("--seed 'report seed'", command)
        self.assertIn("--trace-sample 2", command)

    def test_issue_ledger_report_keeps_open_and_fixed_pending_statuses(self) -> None:
        lines = _format_issue_ledger(
            {
                "issues": [
                    {
                        "id": "REC-3.0-001",
                        "title": "Recovery persists across runs",
                        "severity": "P1",
                        "status": "closed",
                        "fix": "Persist recovery in profile schema.",
                        "verification": "QQ retest passed.",
                        "reproduction": "Increase recovery then start another run.",
                        "impact": "Pressure could be bypassed.",
                        "remaining_evidence": "Current replay protocol pending.",
                        "source": "local report",
                    },
                    {
                        "id": "BAL-3.0-001",
                        "title": "Zero-win combinations need review",
                        "severity": "P1",
                        "status": "open",
                        "fix": "Campaign capture policy added, rerun pending.",
                        "verification": "Not rerun.",
                        "reproduction": "Run recorded seeds.",
                        "impact": "Some combinations may be too hard.",
                        "remaining_evidence": "Run persistent campaign simulations.",
                        "source": "local report",
                    },
                ]
            }
        )
        rendered = "\n".join(lines)

        self.assertIn("REC-3.0-001", rendered)
        self.assertIn("BAL-3.0-001", rendered)
        self.assertIn("closed", rendered)
        self.assertIn("open", rendered)
        self.assertIn("Run persistent campaign simulations", rendered)

    def test_balance_ledger_does_not_call_simulation_policy_a_gameplay_fix(self) -> None:
        lines = _format_issue_ledger(
            {
                "issues": [
                    {
                        "id": "BAL-3.0-001",
                        "title": "Balance requires persistent campaign review",
                        "severity": "P1",
                        "status": "open",
                        "reproduction": "Run the recorded baseline simulations.",
                        "impact": "Some domain/difficulty combinations have zero wins.",
                        "fix": "No game balance values have changed. dev27 only expands the scripted simulator policy.",
                        "verification": "Open. The persistent campaign simulation has not run.",
                        "remaining_evidence": "Run and review the updated campaign and encounter simulations.",
                        "source": "local ledger",
                    }
                ]
            }
        )
        rendered = "\n".join(lines)

        self.assertIn("状态", rendered)
        self.assertIn("open", rendered)
        self.assertIn("No game balance values have changed", rendered)
        self.assertIn("has not run", rendered)

    def test_stale_issue_ledger_cannot_pass_high_priority_release_gate(self) -> None:
        rows = _acceptance_gate_rows(
            {"ascended": True, "mainline_completed": 15, "mainline_expected": 15},
            None,
            None,
            None,
            None,
            None,
            {
                "updated_for_plugin_version": "3.0.0.dev37",
                "issues": [],
            },
            "3.0.0.dev38",
        )

        gate_row = next(row for row in rows if "P0/P1 缺陷关闭" in row)
        self.assertIn("台账待更新", gate_row)
        self.assertIn("dev37", gate_row)

    def test_closed_high_priority_issue_requires_verification_evidence(self) -> None:
        rows = _acceptance_gate_rows(
            {"plugin_version": "3.0.0.dev38"},
            None,
            None,
            None,
            None,
            None,
            {
                "updated_for_plugin_version": "3.0.0.dev38",
                "issues": [
                    {
                        "id": "P1-WITHOUT-VERIFY",
                        "severity": "P1",
                        "status": "closed",
                        "verification": "",
                    }
                ],
            },
            "3.0.0.dev38",
        )

        gate_row = next(row for row in rows if "P0/P1 缺陷关闭" in row)
        self.assertIn("未通过/待关闭或待证", gate_row)
        self.assertIn("P1-WITHOUT-VERIFY", gate_row)

    def test_stale_simulation_attachments_are_not_current_version_passes(self) -> None:
        rows = _acceptance_gate_rows(
            {
                "plugin_version": "3.0.0.dev37",
                "ascended": True,
                "mainline_completed": 15,
                "mainline_expected": 15,
                "optional_results": [
                    {"domain_id": "optional_case", "status": "completed"}
                ],
            },
            {"plugin_version": "3.0.0.dev37", "3_0_coverage": {"ready": True}},
            {
                "was_successful": True,
                "environment": {"plugin_version": "3.0.0.dev37"},
            },
            {"metadata": {"plugin_version": "3.0.0.dev37"}, "rows": [{"domain_id": "case"}]},
            {"metadata": {"plugin_version": "3.0.0.dev37"}, "rows": [{"domain_id": "case"}]},
            {"ok": True, "plugin_version": "3.0.0.dev37"},
            {"updated_for_plugin_version": "3.0.0.dev38", "issues": []},
            "3.0.0.dev38",
            batch_records=[
                {
                    "record_type": "campaign",
                    "mode": "solo",
                    "plugin_version": "3.0.0.dev37",
                    "outcome": "ascended",
                    "ascended": True,
                }
            ],
        )

        rendered = "\n".join(rows)

        self.assertIn("战役模拟数据版本 | 版本待验证", rendered)
        self.assertIn("内容校验 | 版本待验证", rendered)
        self.assertIn("自动化回归 | 版本待验证", rendered)
        self.assertIn("章节流程模拟 | 版本待验证", rendered)
        self.assertIn("遭遇平衡模拟 | 版本待验证", rendered)
        self.assertIn("动作重放 | 版本待验证", rendered)
        self.assertIn("持久战役批次覆盖 | 待验", rendered)

    def test_incomplete_regression_result_cannot_pass_gate(self) -> None:
        rows = _acceptance_gate_rows(
            {"plugin_version": "3.0.0.dev38"},
            None,
            {
                "was_successful": True,
                "test_count": 3,
                "recorded_test_case_count": 1,
                "tests": [{"id": "test_one", "status": "passed"}],
                "environment": {"plugin_version": "3.0.0.dev38"},
            },
            None,
            None,
            None,
            {"updated_for_plugin_version": "3.0.0.dev38", "issues": []},
            "3.0.0.dev38",
        )

        regression_row = next(row for row in rows if "自动化回归" in row)
        self.assertIn("结果不完整", regression_row)

    def test_contradictory_regression_summary_cannot_pass_gate(self) -> None:
        result = {
            "was_successful": True,
            "test_count": 1,
            "recorded_test_case_count": 1,
            "passed": 1,
            "failed": 1,
            "errors": 0,
            "unexpected_successes": 0,
            "tests": [{"id": "test_case", "status": "failed"}],
            "environment": {"plugin_version": "3.0.0.dev38"},
        }
        rows = _acceptance_gate_rows(
            {"plugin_version": "3.0.0.dev38"},
            None,
            result,
            None,
            None,
            None,
            {"updated_for_plugin_version": "3.0.0.dev38", "issues": []},
            "3.0.0.dev38",
        )

        regression_row = next(row for row in rows if "自动化回归" in row)
        self.assertIn("结果不一致", regression_row)

    def test_event_card_branch_gate_compares_observed_cards_with_latest_catalog(self) -> None:
        campaign = {"plugin_version": "3.0.0.dev125", "mode": "solo"}
        validation = {
            "plugin_version": "3.0.0.dev125",
            "3_0_coverage": {
                "plugin_version": "3.0.0.dev37",
                "ready": True,
                "latest_event_ids": ["event_a", "event_b"],
                "latest_event_choices": {
                    "event_a": ["choice_1"],
                    "event_b": ["choice_2", "choice_3"],
                },
            },
        }
        issue_ledger = {
            "updated_for_plugin_version": "3.0.0.dev125",
            "issues": [],
        }
        branch_results = {
            "metadata": {
                "plugin_version": "3.0.0.dev125",
                "include_events": "True",
            },
            "rows": [
                {
                    "samples": "3",
                    "branch_choices_json": json.dumps(
                        [
                            {
                                "type": "daily_event",
                                "parent_id": "event_a",
                                "choice_id": "choice_1",
                            },
                            {
                                "type": "daily_event",
                                "parent_id": "event_b",
                                "choice_id": "choice_2",
                            },
                            {
                                "type": "daily_event",
                                "parent_id": "event_b",
                                "choice_id": "choice_3",
                            },
                        ]
                    ),
                }
            ],
        }

        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("通过", event_gate)
        self.assertIn("2/2", event_gate)

        branch_results["rows"][0]["branch_choices_json"] = json.dumps(
            [
                {
                    "type": "daily_event",
                    "parent_id": "event_a",
                    "choice_id": "choice_1",
                },
                {
                    "type": "daily_event",
                    "parent_id": "event_b",
                    "choice_id": "choice_2",
                },
            ]
        )
        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("结果不完整", event_gate)
        self.assertIn("event_b:choice_3", event_gate)
        branch_report = "\n".join(
            _format_branch_coverage_gate(
                validation,
                branch_results,
                "3.0.0.dev124",
            )
        )
        self.assertIn("| event_b | choice_2、choice_3 | choice_2 | choice_3 |", branch_report)

        persistent_campaign = {
            "record_type": "campaign",
            "plugin_version": "3.0.0.dev125",
            "mode": "solo",
            "attempts": [
                {
                    "branch_choices": [
                        {
                            "type": "daily_event",
                            "parent_id": "event_b",
                            "choice_id": "choice_3",
                        }
                    ]
                }
            ],
            "optional_results": [
                {
                    "attempts": [
                        {
                            "branch_choices": [
                                {
                                    "type": "daily_event",
                                    "parent_id": "event_a",
                                    "choice_id": "choice_1",
                                }
                            ]
                        }
                    ]
                }
            ],
        }
        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            batch_records=[persistent_campaign],
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("通过", event_gate)
        self.assertEqual(len(persistent_campaign["attempts"]), 1)
        self.assertEqual(len(persistent_campaign["optional_results"][0]["attempts"]), 1)

        malformed_campaign = {
            **persistent_campaign,
            "optional_results": None,
        }
        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            batch_records=[malformed_campaign],
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("通过", event_gate)

        branch_results["rows"][0]["branch_choices_json"] = json.dumps(
            [
                {
                    "type": "daily_event",
                    "parent_id": "event_a",
                    "choice_id": "choice_1",
                }
            ]
        )
        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("event_b", event_gate)

        branch_results["metadata"]["include_events"] = "False"
        rows = _acceptance_gate_rows(
            campaign,
            validation,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev125",
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)
        self.assertIn("未完成/待验", event_gate)
        self.assertIn("未启用每日事件", event_gate)

    def test_deadlock_metrics_gate_rejects_inconsistent_member_totals(self) -> None:
        campaign = {
            "record_type": "campaign",
            "plugin_version": "3.0.0.dev102",
            "mode": "solo",
            "attempts": [
                {
                    "members": {
                        "leader": {
                            "deadlock_attempts": 2,
                            "deadlock_successful_pairs": 1,
                        }
                    }
                }
            ],
            "optional_results": [],
            "play_metrics": {
                "deadlock_attempts": 2,
                "deadlock_successful_pairs": 1,
                "member_metrics": {
                    "leader": {
                        "deadlock_attempts": 2,
                        "deadlock_successful_pairs": 1,
                    }
                },
            },
        }
        issue_ledger = {
            "updated_for_plugin_version": "3.0.0.dev102",
            "issues": [],
        }

        rows = _acceptance_gate_rows(
            campaign,
            None,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev102",
            batch_records=[campaign],
        )
        deadlock_row = next(row for row in rows if "死机尝试指标" in row)
        self.assertIn("通过", deadlock_row)
        batch_deadlock_row = next(
            row for row in rows if "死机批次指标" in row
        )
        self.assertIn("通过", batch_deadlock_row)

        campaign["play_metrics"]["deadlock_successful_pairs"] = 0
        rows = _acceptance_gate_rows(
            campaign,
            None,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev102",
            batch_records=[campaign],
        )
        deadlock_row = next(row for row in rows if "死机尝试指标" in row)
        self.assertIn("结果不一致", deadlock_row)
        batch_deadlock_row = next(
            row for row in rows if "死机批次指标" in row
        )
        self.assertIn("结果不一致", batch_deadlock_row)

    def test_deadlock_metrics_gate_rejects_more_successes_than_attempts(self) -> None:
        campaign = {
            "record_type": "campaign",
            "plugin_version": "3.0.0.dev108",
            "mode": "solo",
            "attempts": [
                {
                    "members": {
                        "leader": {
                            "deadlock_attempts": 1,
                            "deadlock_successful_pairs": 2,
                        }
                    }
                }
            ],
            "optional_results": [],
            "play_metrics": {
                "deadlock_attempts": 1,
                "deadlock_successful_pairs": 2,
                "member_metrics": {
                    "leader": {
                        "deadlock_attempts": 1,
                        "deadlock_successful_pairs": 2,
                    }
                },
            },
        }
        issue_ledger = {
            "updated_for_plugin_version": "3.0.0.dev108",
            "issues": [],
        }

        rows = _acceptance_gate_rows(
            campaign,
            None,
            None,
            None,
            None,
            None,
            issue_ledger,
            "3.0.0.dev108",
            batch_records=[campaign],
        )

        deadlock_row = next(row for row in rows if "死机尝试指标" in row)
        self.assertIn("结果不一致", deadlock_row)
        self.assertIn("成功对数多于尝试次数", deadlock_row)

    def test_mainline_only_report_marks_optional_dungeons_out_of_scope(self) -> None:
        rows = _acceptance_gate_rows(
            {"plugin_version": "3.0.0.dev58", "ascended": True, "optional_results": []},
            None,
            None,
            None,
            None,
            None,
            None,
            "3.0.0.dev58",
            include_optional=False,
        )

        optional_row = next(row for row in rows if "可选副本" in row)
        self.assertIn("未纳入范围", optional_row)
        self.assertIn("--mainline-only", optional_row)

    def test_player_journal_state_summary_tracks_campaign_and_run_changes(self) -> None:
        before = {
            "profile_id": "private-profile-id",
            "payload": {
                "completed_domains": [],
                "ending": None,
                "case_history": [],
                "completed_epilogues": [],
                "owned_ghost_ids": ["sick_ghost"],
                "deadlocked_ghost_ids": ["sick_ghost"],
                "active_ghost_ids": ["sick_ghost"],
                "max_ghost_slots": 1,
                "campaign_resources": {"soul_shards": 0},
                "passed_days": 0,
                "lifespan_days": 90,
                "ghost_recovery": {"sick_ghost": 0},
                "daily": {"used": 0},
                "discovered_rules": [],
                "npc_relations": {},
                "campaign_memories": [],
                "campaign_event_log": [],
            },
        }
        after = {
            "profile_id": "private-profile-id",
            "payload": {
                **before["payload"],
                "completed_domains": ["seven_school"],
                "ending": None,
                "case_history": [
                    {
                        "settlement_id": "private-settlement-id",
                        "domain_id": "seven_school",
                        "outcome": "completed",
                        "party_members": ["private-qq-user-id"],
                        "ending": {"title": "最后的约定", "text": "守住出口。"},
                        "epilogue": None,
                        "discovered_rules": ["knock_rule"],
                        "countered_rules": ["knock_rule"],
                        "key_clues": ["门后传来敲击声。"],
                        "dialogue_choice_records": [
                            {"profile_id": "private-profile-id", "choice_id": "help"}
                        ],
                    }
                ],
                "completed_epilogues": [],
                "campaign_resources": {"soul_shards": 1},
                "passed_days": 1,
                "lifespan_days": 89,
                "ghost_recovery": {"sick_ghost": 1},
                "daily": {"used": 0},
                "discovered_rules": ["knock_rule"],
                "npc_relations": {"seven_school:survivor:v1": 60},
                "campaign_memories": ["survivor_helped"],
                "campaign_event_log": [
                    {
                        "date": "2026-12-03",
                        "event_id": "dispatcher_briefing",
                        "event_name": "联络员的临时委托",
                        "choice_id": "interview_witness",
                        "choice_label": "选择目击者复述",
                        "outcome": "resolved",
                        "receipt": "魂晶 -1（当前 1），关系 +5（当前 55）。",
                    }
                ],
            },
        }
        run = {
            "state": {
                "domain_id": "seven_school",
                "phase": "explore",
                "days_rested": 1,
                "players": {
                    "private-profile-id": {
                        "alive": True,
                        "hp": 80,
                        "san": 75,
                        "actions_taken": 0,
                        "inventory": {"holy_water": 1},
                        "ghost_unit_ids": ["friendly:private-profile-id:1"],
                    }
                },
                "ghost_units": [
                    {
                        "unit_id": "friendly:private-profile-id:1",
                        "owner_profile_id": "private-profile-id",
                        "ghost_id": "sick_ghost",
                        "name": "病鬼",
                        "hp": 34,
                        "recovery": 1,
                        "loyalty": 50,
                    }
                ],
            }
        }

        before_summary = _player_state_summary(before, relationship_lines=[])
        after_summary = _player_state_summary(
            after,
            run,
            relationship_lines=[
                "- 留在教室的人：信任（60/100；信任门槛 60）"
            ],
        )

        self.assertEqual(before_summary["completed_domain_count"], 0)
        self.assertEqual(after_summary["completed_domain_count"], 1)
        self.assertEqual(after_summary["soul_shards"], 1)
        self.assertEqual(after_summary["ghost_recovery"], {"sick_ghost": 1})
        self.assertEqual(after_summary["deadlocked_ghost_ids"], ["sick_ghost"])
        self.assertEqual(after_summary["last_case"]["domain_id"], "seven_school")
        self.assertEqual(after_summary["last_case"]["key_clues"], ["门后传来敲击声。"])
        self.assertEqual(
            after_summary["last_case"]["countered_rules"], ["knock_rule"]
        )
        self.assertEqual(
            after_summary["last_case"]["ending"],
            {"title": "最后的约定", "text": "守住出口。"},
        )
        self.assertNotIn("settlement_id", after_summary["last_case"])
        self.assertNotIn("party_members", after_summary["last_case"])
        self.assertNotIn("dialogue_choice_records", after_summary["last_case"])
        self.assertEqual(after_summary["npc_relations"]["seven_school:survivor:v1"], 60)
        self.assertEqual(
            after_summary["relationship_stages"],
            ["- 留在教室的人：信任（60/100；信任门槛 60）"],
        )
        self.assertEqual(after_summary["campaign_event_log_count"], 1)
        self.assertEqual(
            after_summary["last_campaign_event"]["choice_label"], "选择目击者复述"
        )
        self.assertEqual(after_summary["run"]["inventory"], {"holy_water": 1})
        self.assertEqual(after_summary["run"]["ghosts"][0]["recovery"], 1)
        self.assertNotIn("profile_id", after_summary)

    def test_chapter_player_state_summary_includes_readable_relationship_stages(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        profile = {
            "profile_id": "private-profile-id",
            "payload": {
                "npc_relations": {"seven_school:seven_school_survivor:v1": 60}
            },
        }
        trial.identities = {"leader": Identity("adapter", "adapter", "user-a", "")}
        trial.repository = SimpleNamespace(
            get_profile=lambda _identity: profile,
            get_active_run=lambda _identity: None,
        )
        trial.handler = SimpleNamespace(
            _profile_relation_lines=lambda _payload: [
                "- 留在教室的人：信任（60/100；信任门槛 60）"
            ]
        )

        summary = trial._player_state_summary("leader")

        self.assertEqual(
            summary["relationship_stages"],
            ["- 留在教室的人：信任（60/100；信任门槛 60）"],
        )

    def test_chapter_journal_separates_saved_and_current_run_relationship_stages(self) -> None:
        from types import SimpleNamespace

        profile = {
            "profile_id": "profile-a",
            "payload": {
                "npc_relations": {
                    "seven_school:seven_school_survivor:v1": 50
                },
                "daily": {"used": 0},
            },
        }
        run = {
            "state": {
                "domain_id": "seven_school",
                "difficulty": "normal",
                "route": {"node_ids": ["school_gate"], "node_index": 0},
                "players": {
                    "profile-a": {
                        "npc_relations": {
                            "seven_school:seven_school_survivor:v1": 60
                        },
                        "ghost_unit_ids": [],
                        "alive": True,
                        "hp": 100,
                        "san": 100,
                        "actions_taken": 1,
                        "inventory": {},
                    }
                },
                "ghost_units": [],
            }
        }
        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.identities = {"leader": Identity("adapter", "adapter", "user-a", "")}
        trial.repository = SimpleNamespace(
            get_profile=lambda _identity: profile,
            get_active_run=lambda _identity: run,
        )

        def relation_lines(payload):
            value = payload["npc_relations"][
                "seven_school:seven_school_survivor:v1"
            ]
            stage = "信任" if value >= 60 else "观望"
            return [f"留在教室的人：{stage}（{value}/100）"]

        trial.handler = SimpleNamespace(_profile_relation_lines=relation_lines)

        summary = trial._player_state_summary("leader")

        self.assertEqual(
            summary["relationship_stages"], ["留在教室的人：观望（50/100）"]
        )
        self.assertEqual(
            summary["run"]["relationship_stages"],
            ["留在教室的人：信任（60/100）"],
        )

    def test_player_journal_keeps_ordered_commands_and_replies_without_ids(self) -> None:
        journal = []

        _record_player_command(
            journal,
            "leader",
            "/鬼域 开始",
            "总部档案已建立。",
            before_state={"owned_ghost_count": 0},
            after_state={"owned_ghost_count": 1},
        )
        _record_player_command(
            journal,
            "leader",
            "/鬼域 今日",
            "今日简报：待处理。",
            "daily_event_preview",
            ["/鬼域 事件 accept", "/鬼域 今日 跳过"],
        )

        self.assertEqual([entry["sequence"] for entry in journal], [1, 2])
        self.assertEqual(journal[1]["available_commands"], [
            "/鬼域 事件 accept",
            "/鬼域 今日 跳过",
        ])
        self.assertEqual(journal[0]["before"], {"owned_ghost_count": 0})
        self.assertEqual(journal[0]["after"], {"owned_ghost_count": 1})
        self.assertTrue(all("user_id" not in entry for entry in journal))

    def test_campaign_report_renders_headquarters_memory_review(self) -> None:
        rendered = _format_player_journal(
            [
                {
                    "sequence": 3,
                    "actor_role": "leader",
                    "type": "campaign_memory_review",
                    "command": "/鬼域 记忆",
                    "result_text": "总部简报记忆簿显示：联络员的临时委托，选择用魂晶请目击者复述细节。",
                    "before": {
                        "campaign_event_log_count": 1,
                        "last_campaign_event": {
                            "choice_label": "用魂晶请目击者复述细节"
                        },
                    },
                    "after": {
                        "campaign_event_log_count": 1,
                        "last_campaign_event": {
                            "choice_label": "用魂晶请目击者复述细节"
                        },
                    },
                }
            ]
        )

        self.assertTrue(any("/鬼域 记忆" in line for line in rendered))
        self.assertTrue(any("联络员的临时委托" in line for line in rendered))
        self.assertTrue(any("用魂晶请目击者复述细节" in line for line in rendered))

    def test_campaign_report_renders_readable_relationship_stage_delta(self) -> None:
        rendered = _format_player_journal(
            [
                {
                    "sequence": 4,
                    "actor_role": "leader",
                    "type": "command",
                    "command": "/鬼域 存档",
                    "result_text": "个人档案",
                    "before": {"relationship_stages": []},
                    "after": {
                        "relationship_stages": [
                            "- 留在教室的人：信任（60/100；信任门槛 60）"
                        ]
                    },
                }
            ]
        )

        self.assertTrue(
            any("留在教室的人：信任（60/100；信任门槛 60）" in line for line in rendered)
        )

    def test_campaign_sim_rest_uses_preview_before_confirmation(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        trial.simulated_day_rollovers = 0
        trial.mode = "solo"
        trial.profile_ids = {"leader": "profile"}
        trial.identities = {
            "leader": Identity("adapter", "adapter", "user-a", "")
        }
        trial.sequence = 0
        trial.action_namespace = "rest-trace"
        trial.player_journal = []
        trial.run_id = "run"
        trial.rest_previews = []
        trial.action_responses = []
        profile = {
            "profile_id": "profile",
            "payload": {
                "passed_days": 2,
                "daily": {"used": 6},
            },
        }
        state = {
            "version": 1,
            "state": {
                "players": {
                    "profile": {"alive": True, "hp": 100},
                }
            },
        }

        class Repository:
            def run_snapshot(self, _run_id):
                return dict(state)

            def get_profile(self, _identity):
                return profile

            def get_active_run(self, _identity):
                return state

        class Handler:
            def __init__(self):
                self.arguments = []

            def _profile_relation_lines(self, _payload):
                return []

            def rest(self, _identity, argument=""):
                self.arguments.append(argument)
                if argument:
                    state["version"] += 1
                    state["state"]["action_log_sequence"] = 1
                    profile["payload"]["passed_days"] += 1
                    profile["payload"]["daily"]["used"] = 0
                    return SimpleNamespace(text="你休息了一天。")
                return SimpleNamespace(text="休息将推进游戏日一天。若确认，请继续。")

        trial.repository = Repository()
        trial.handler = Handler()

        advanced = trial._advance_simulated_day()

        self.assertTrue(advanced)
        self.assertEqual(trial.handler.arguments, ["", "确认"])
        self.assertTrue(trial.rest_previews[0]["confirmed"])
        self.assertEqual(
            trial.rest_previews[0]["confirmation_text"], "你休息了一天。"
        )
        self.assertEqual(
            trial.action_responses,
            [{"sequence": 1, "result_text": "你休息了一天。"}],
        )
        preview_entry, confirmation_entry = trial.player_journal
        self.assertEqual(preview_entry["type"], "rest_preview")
        self.assertEqual(
            preview_entry["available_commands"], ["/鬼域 休息 确认"]
        )
        self.assertEqual(preview_entry["before"]["passed_days"], 2)
        self.assertEqual(preview_entry["after"]["passed_days"], 2)
        self.assertEqual(confirmation_entry["type"], "rest_confirmation")
        self.assertEqual(confirmation_entry["command"], "/鬼域 休息 确认")
        self.assertNotIn("available_commands", confirmation_entry)
        self.assertEqual(confirmation_entry["before"]["passed_days"], 2)
        self.assertEqual(confirmation_entry["after"]["passed_days"], 3)
        self.assertEqual(confirmation_entry["before"]["daily_actions_used"], 6)
        self.assertEqual(confirmation_entry["after"]["daily_actions_used"], 0)

    def test_player_command_mapping_preserves_capture_item_and_rest_confirmation(self) -> None:
        run = {
            "leader_profile_id": "profile",
            "state": {
                "players": {"profile": {"ghost_unit_ids": ["friendly:profile:1"]}},
                "ghost_units": [
                    {"unit_id": "friendly:profile:1", "name": "病鬼"},
                    {"unit_id": "enemy:1", "name": "敲门鬼"},
                ],
            },
        }
        solo = SoloRunService.__new__(SoloRunService)
        party = PartyRunService.__new__(PartyRunService)

        capture_command = solo._command_for_action(
            run,
            {
                "type": "capture",
                "unit_id": "friendly:profile:1",
                "target_id": "enemy:1",
                "item_id": "burial_soil",
            },
        )
        rest_command = party._command_for_action(run, {"type": "rest"})
        backtrack_command = party._command_for_action(run, {"type": "backtrack"})

        self.assertEqual(capture_command, "/鬼域 捕获 敲门鬼 burial_soil")
        self.assertEqual(rest_command, "/鬼域 休息 确认")
        self.assertEqual(backtrack_command, "/鬼域 返回")

    def test_action_trace_maps_profiles_to_roles_and_marks_missing_sequences(self) -> None:
        identities = {
            "leader": Identity("adapter", "adapter", "user-a", "group"),
            "member_2": Identity("adapter", "adapter", "user-b", "group"),
        }
        run = {
            "state": {
                "action_log_sequence": 2,
                "action_log": [
                    {
                        "sequence": 1,
                        "actor_user_id": "user-a",
                        "game_date": "2026-01-01",
                        "passed_days": 0,
                        "action": {"type": "forward"},
                    },
                    {
                        "sequence": 2,
                        "actor_user_id": "user-b",
                        "game_date": "2026-01-01",
                        "passed_days": 0,
                        "action": {"type": "investigate"},
                    },
                ],
            }
        }

        trace = _run_action_trace(
            run,
            identities,
            lambda _run, action: f"/鬼域 {action['type']}",
            [
                {"sequence": 1, "result_text": "你向前进入走廊。"},
                {"sequence": 2, "result_text": "你检查了现场。"},
            ],
        )
        incomplete_trace = _run_action_trace(
            {"state": {"action_log_sequence": 2, "action_log": [run["state"]["action_log"][1]]}},
            identities,
        )

        self.assertTrue(trace["complete"])
        self.assertEqual(
            [action["actor_role"] for action in trace["actions"]],
            ["leader", "member_2"],
        )
        self.assertEqual(trace["actions"][0]["command"], "/鬼域 forward")
        self.assertEqual(trace["actions"][0]["result_text"], "你向前进入走廊。")
        self.assertFalse(incomplete_trace["complete"])

    def test_campaign_policy_captures_only_with_free_slot_and_viable_chance(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, object_id, _pack_id, _version):
                if content_type == "ghosts" and object_id == "capture_target":
                    return SimpleNamespace(
                        data={"capture_threshold": 0.75, "capture_difficulty": 0.2}
                    )
                return None

        state = {
            "pack_id": "case_pack",
            "pack_version": "1.0.0",
            "players": {
                "profile": {
                    "ghost_unit_ids": ["friendly"],
                    "max_ghost_slots": 2,
                    "inventory": {},
                }
            },
            "ghost_units": [
                {
                    "unit_id": "friendly",
                    "side": "friendly",
                    "owner_profile_id": "profile",
                }
            ],
        }
        enemy = {
            "unit_id": "enemy:1",
            "ghost_id": "capture_target",
            "side": "enemy",
            "hp": 40,
            "max_hp": 100,
        }

        action = _capture_action(Registry(), state, "profile", [enemy], 1)
        full_roster = {
            **state,
            "players": {
                "profile": {
                    **state["players"]["profile"],
                    "max_ghost_slots": 1,
                }
            },
        }

        self.assertEqual(
            action,
            {"type": "capture", "slot": 1, "target_id": "enemy:1"},
        )
        self.assertIsNone(
            _capture_action(Registry(), full_roster, "profile", [enemy], 1)
        )

    def test_optional_completion_requires_each_profile_to_be_saved(self) -> None:
        profiles = {
            "leader": {"payload": {"completed_domains": ["optional_case"]}},
            "member": {"payload": {"completed_domains": []}},
            "missing_profile": None,
        }

        completion = _completed_by_member(profiles, "optional_case")

        self.assertEqual(
            completion,
            {"leader": True, "member": False, "missing_profile": False},
        )
        self.assertFalse(all(completion.values()))


class BranchSelectionTests(unittest.TestCase):
    def test_sample_index_rotates_available_branch_choices(self) -> None:
        choices = ["first", "second", "third"]

        selected = [_choice_for_sample(choices, sample) for sample in range(6)]

        self.assertEqual(
            selected,
            ["first", "second", "third", "first", "second", "third"],
        )

    def test_daily_event_rotation_prioritizes_real_card_choices_over_skip(self) -> None:
        from types import SimpleNamespace

        buttons = [
            SimpleNamespace(data={"cmd": "/鬼域 事件 keep_sealed_copies_separate"}),
            SimpleNamespace(data={"cmd": "/鬼域 事件 link_sealed_letters"}),
            SimpleNamespace(data={"cmd": "/鬼域 今日 跳过"}),
        ]

        selected = [
            _daily_event_button_for_sample(buttons, sample).data["cmd"]
            for sample in range(4)
        ]

        self.assertEqual(
            selected,
            [
                "/鬼域 事件 keep_sealed_copies_separate",
                "/鬼域 事件 link_sealed_letters",
                "/鬼域 事件 keep_sealed_copies_separate",
                "/鬼域 事件 link_sealed_letters",
            ],
        )

    def test_daily_event_branch_maps_full_spaced_label_to_choice_id(self) -> None:
        from types import SimpleNamespace

        trial = _ChapterTrial.__new__(_ChapterTrial)
        identity = Identity("adapter", "aiocqhttp", "user-a", "")
        profile = {
            "profile_id": "profile-a",
            "payload": {
                "game_date_override": "2026-12-03",
                "daily_event_state": {
                    "date": "2026-12-03",
                    "event_id": "dispatch_budget",
                    "pack_id": "campaign",
                    "pack_version": "1.0.0",
                },
            },
        }
        trial.mode = "solo"
        trial.sequence = 0
        trial.seed = "event-label-seed"
        trial.action_namespace = "event-label"
        trial.profile_ids = {"leader": "profile-a"}
        trial.identities = {"leader": identity}
        trial.repository = SimpleNamespace(get_profile=lambda _identity: profile)
        trial.daily_event_previews = set()
        trial.player_journal = []
        trial.registry = SimpleNamespace(
            get=lambda *_args: SimpleNamespace(
                data={
                    "id": "dispatch_budget",
                    "choices": [
                        {
                            "id": "return_dispatch_funds",
                            "label": "退回经费，领取 1 枚魂晶结算",
                        }
                    ],
                }
            )
        )
        trial.handler = SimpleNamespace(
            daily_event=lambda _identity: SimpleNamespace(
                text="总部简报",
                buttons=(
                    SimpleNamespace(
                        data={"cmd": "/鬼域 事件 退回经费，领取 1 枚魂晶结算"}
                    ),
                ),
            ),
            dispatch=lambda _identity, command: SimpleNamespace(
                text=f"已回看：{command}"
            ),
        )
        trial.choice_variant = 0
        trial.daily_event_variant = 0
        trial.branch_choices = []
        submitted = []

        with patch.object(trial, "_player_state_summary", return_value={}):
            with patch.object(
                trial,
                "_submit",
                side_effect=lambda profile_id, action: (
                    submitted.append((profile_id, action)) or (True, "已处理")
                ),
            ):
                result = trial._handle_daily_event("profile-a")

        self.assertEqual(result, "handled")
        self.assertEqual(
            submitted,
            [
                (
                    "profile-a",
                    {
                        "type": "daily_event_choice",
                        "choice_id": "return_dispatch_funds",
                    },
                )
            ],
        )
        self.assertEqual(
            trial.branch_choices[0]["choice_id"], "return_dispatch_funds"
        )

    def test_daily_event_option_variant_is_stable_and_card_sample_specific(self) -> None:
        first = _daily_event_choice_variant("seed", "shelter_followup", 7)
        repeated = _daily_event_choice_variant("seed", "shelter_followup", 7)
        other_card = _daily_event_choice_variant("seed", "dispatcher_followup", 7)
        sample_indexes = {
            _daily_event_choice_variant("seed", "shelter_followup", sample) % 2
            for sample in range(32)
        }

        self.assertEqual(first, repeated)
        self.assertNotEqual(first, other_card)
        self.assertEqual(sample_indexes, {0, 1})


class ContentCoverageTests(unittest.TestCase):
    def test_event_branch_coverage_report_lists_missing_latest_choices(self) -> None:
        content_validation = {
            "plugin_version": "3.0.0.dev126",
            "3_0_coverage": {
                "latest_event_ids": ["card_a", "card_b"],
                "latest_event_choices": {
                    "card_a": ["accept", "skip"],
                    "card_b": ["followup"],
                },
            },
        }
        branch_results = {
            "metadata": {
                "plugin_version": "3.0.0.dev126",
                "include_events": "True",
            },
            "rows": [
                {
                    "samples": "20",
                    "branch_choices_json": json.dumps(
                        [
                            {
                                "type": "daily_event",
                                "parent_id": "card_a",
                                "choice_id": "accept",
                            },
                            {
                                "type": "daily_event",
                                "parent_id": "card_b",
                                "choice_id": "followup",
                            },
                        ]
                    ),
                }
            ],
        }

        rows = _acceptance_gate_rows(
            {"plugin_version": "3.0.0.dev126", "mode": "solo"},
            content_validation,
            None,
            None,
            None,
            None,
            {"updated_for_plugin_version": "3.0.0.dev126", "issues": []},
            "3.0.0.dev126",
            branch_results=branch_results,
        )
        event_gate = next(row for row in rows if "事件卡实跑覆盖" in row)

        self.assertIn("结果不完整", event_gate)
        self.assertIn("card_a:skip", event_gate)

        formatted = "\n".join(
            _format_branch_coverage_gate(
                content_validation,
                branch_results,
                "3.0.0.dev126",
            )
        )
        self.assertIn("card_a:skip", formatted)

    def test_event_branch_coverage_report_rejects_missing_option_catalog(self) -> None:
        content_validation = {
            "plugin_version": "3.0.0.dev126",
            "3_0_coverage": {
                "latest_event_ids": ["card_a"],
                "latest_event_choices": {},
            },
        }
        branch_results = {
            "metadata": {
                "plugin_version": "3.0.0.dev126",
                "include_events": "True",
            },
            "rows": [],
        }

        rendered = "\n".join(
            _format_branch_coverage_gate(
                content_validation,
                branch_results,
                "3.0.0.dev126",
            )
        )

        self.assertIn("缺少事件卡选项目录", rendered)

    def test_content_gate_reports_mainline_domains_outside_fresh_unlock_path(self) -> None:
        from types import SimpleNamespace

        start = ContentEntry(
            "domains",
            "case_pack",
            "1.0.0",
            {
                "id": "start",
                "chapter": 1,
                "unlock": {
                    "optional": False,
                    "requires_completed": [],
                    "unlocks": [],
                    "requires_clues": 0,
                },
            },
        )
        blocked = ContentEntry(
            "domains",
            "case_pack",
            "1.0.0",
            {
                "id": "blocked",
                "chapter": 2,
                "unlock": {
                    "optional": False,
                    "requires_completed": ["missing_domain"],
                    "unlocks": [],
                    "requires_clues": 0,
                },
            },
        )
        registry = SimpleNamespace(
            entries={
                ("domains", "case_pack", "1.0.0", "start"): start,
                ("domains", "case_pack", "1.0.0", "blocked"): blocked,
            },
            _version_key=ContentRegistry._version_key,
        )

        coverage = _three_point_coverage(registry)

        self.assertEqual(coverage["reachable_mainline_domains"], ["start"])
        self.assertEqual(coverage["unreachable_mainline_domains"], ["blocked"])
        self.assertFalse(coverage["requirements"]["mainline_unlock_path"])

    def test_three_point_content_gate_reports_missing_dual_investigation(self) -> None:
        from types import SimpleNamespace

        entries = {}
        for index in range(26):
            domain_id = f"domain_{index}"
            entries[("domains", domain_id)] = SimpleNamespace(
                content_type="domains",
                pack_id=domain_id,
                version="1.0.0",
                data={
                    "id": domain_id,
                    "unlock": {"optional": index >= 15},
                    "difficulty_levels": {"normal": {}, "hard": {}},
                },
            )
            entries[("stories", domain_id)] = SimpleNamespace(
                content_type="stories",
                pack_id=domain_id,
                version="1.0.0",
                data={
                    "domain_ref": domain_id,
                    "investigation_scenes": [
                        {"approaches": [{"id": "a"}, {"id": "b"}]}
                    ],
                },
            )
        for index in range(14):
            event_id = f"event_{index}"
            entries[("events", event_id)] = SimpleNamespace(
                content_type="events",
                pack_id="campaign",
                version="1.0.0",
                data={"id": event_id},
            )
        for index in range(11):
            character_id = f"character_{index}"
            entries[("characters", character_id)] = SimpleNamespace(
                content_type="characters",
                pack_id="characters",
                version="1.0.0",
                data={
                    "id": character_id,
                    "dialogue_nodes": [
                        {
                            "choices": [
                                {
                                    "effects": [
                                        {"type": "npc_relation_change"}
                                    ]
                                }
                            ]
                        }
                    ],
                },
            )
        registry = SimpleNamespace(
            entries=entries,
            _version_key=ContentRegistry._version_key,
        )

        complete_coverage = _three_point_coverage(registry)

        self.assertTrue(complete_coverage["ready"])
        self.assertEqual(complete_coverage["domains_with_dual_investigation"], 26)
        self.assertEqual(
            set(complete_coverage["latest_event_ids"]),
            {f"event_{index}" for index in range(14)},
        )
        self.assertEqual(
            set(complete_coverage["latest_event_choices"]),
            {f"event_{index}" for index in range(14)},
        )
        self.assertTrue(complete_coverage["requirements"]["difficulty_summaries"])
        self.assertEqual(complete_coverage["difficulty_summary_count"], 52)

        self.assertEqual(
            set(complete_coverage["difficulty_summary_domains"]["domain_0"]),
            {"normal", "hard"},
        )
        entries[("stories", "domain_0")].data["investigation_scenes"] = []
        incomplete_coverage = _three_point_coverage(registry)
        self.assertFalse(incomplete_coverage["ready"])
        self.assertEqual(incomplete_coverage["missing_investigation_domains"], ["domain_0"])

    def test_three_point_content_gate_reports_missing_difficulty_summary(self) -> None:
        from types import SimpleNamespace

        domain = SimpleNamespace(
            content_type="domains",
            pack_id="difficulty_pack",
            version="1.0.0",
            data={
                "id": "chapter",
                "unlock": {"optional": False},
                "difficulty_levels": ["normal", "hard"],
            },
        )
        registry = SimpleNamespace(
            entries={("domains", "difficulty_pack", "1.0.0", "chapter"): domain},
            _version_key=ContentRegistry._version_key,
        )

        coverage = _three_point_coverage(registry)

        self.assertFalse(coverage["requirements"]["difficulty_summaries"])
        self.assertEqual(
            coverage["missing_difficulty_summaries"],
            ["chapter:invalid_difficulty_levels"],
        )
        report = "\n".join(
            _format_content_validation({"3_0_coverage": coverage})
        )
        self.assertIn("difficulty_summaries：未通过", report)
        self.assertIn("chapter:invalid_difficulty_levels", report)

    def test_difficulty_coverage_gate_requires_party_settlement_threshold_text(self) -> None:
        from types import SimpleNamespace

        domain = SimpleNamespace(
            content_type="domains",
            pack_id="party_pack",
            version="1.0.0",
            data={
                "id": "party_chapter",
                "supported_modes": ["party"],
                "unlock": {"optional": False},
                "difficulty_levels": {"normal": {"minimum_party_actions": 3}},
            },
        )
        registry = SimpleNamespace(
            entries={("domains", "party_pack", "1.0.0", "party_chapter"): domain},
            _version_key=ContentRegistry._version_key,
        )

        with patch(
            "astrbot_plugin_ghost_domain.tools.validate_content.difficulty_summary",
            return_value="普通难度，敌人配置不变。",
        ):
            coverage = _three_point_coverage(registry)

        self.assertFalse(coverage["requirements"]["difficulty_settlement_thresholds"])
        self.assertEqual(
            coverage["missing_difficulty_settlement_thresholds"],
            ["party_chapter:normal"],
        )
        rendered = "\n".join(
            _format_content_validation({"3_0_coverage": coverage})
        )
        self.assertIn("difficulty_settlement_thresholds：未通过", rendered)
        self.assertIn("party_chapter:normal", rendered)

    def test_content_coverage_report_lists_latest_event_choice_catalog(self) -> None:
        rendered = "\n".join(
            _format_content_validation(
                {
                    "plugin_version": "3.0.0.dev126",
                    "3_0_coverage": {
                        "ready": True,
                        "requirements": {},
                        "latest_event_choices": {
                            "dispatcher_followup": ["archive_summary", "review_again"],
                        },
                    },
                }
            )
        )

        self.assertIn("最新总部事件卡与选项目录", rendered)
        self.assertIn("dispatcher_followup", rendered)
        self.assertIn("archive_summary、review_again", rendered)


class GlobalContentIdTests(unittest.TestCase):
    def test_event_contract_rejects_choices_without_effects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            registry._validate_object(
                "events",
                {
                    "id": "event_without_effect",
                    "schema_version": 1,
                    "name": "无结算选项",
                    "description": "用于合同回归。",
                    "text": "一条总部简报。",
                    "weight": 1,
                    "conditions": [],
                    "choices": [
                        {
                            "id": "no_op",
                            "label": "不做处理",
                            "cost": 1,
                            "result_text": "没有发生变化。",
                            "effects": [],
                        },
                        {
                            "id": "record_memory",
                            "label": "记录决定",
                            "cost": 1,
                            "result_text": "已记录你的决定。",
                            "effects": [
                                {
                                    "type": "campaign_memory_add",
                                    "memory_id": "event_without_effect:recorded",
                                }
                            ],
                        },
                    ],
                },
                Path(directory) / "empty_choice.json",
            )

        self.assertTrue(
            any(
                "choices[0].effects" in issue.path
                and "at least one effect" in issue.message
                for issue in registry.issues
            )
        )

    def test_behavior_contract_rejects_unhandled_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))

            registry._validate_behavior_fields(
                {"kind": "brute", "attack_multplier": 2},
                "$.behavior",
                Path(directory) / "ghost.json",
                require_kind=True,
            )

        self.assertEqual(len(registry.issues), 1)
        self.assertIn("unsupported behavior field 'attack_multplier'", registry.issues[0].message)

    def test_behavior_contract_rejects_unhandled_light_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))

            registry._validate_behavior_fields(
                {"kind": "dark_stalker", "light_status": "glowing"},
                "$.behavior",
                Path(directory) / "ghost.json",
                require_kind=True,
            )

        self.assertEqual(len(registry.issues), 1)
        self.assertIn("unsupported light status", registry.issues[0].message)

    def test_domain_and_event_ids_must_be_unique_across_packs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry("domains", "main_pack", "1.0.0", {"id": "shared_domain"}),
                ContentEntry("domains", "main_pack", "1.1.0", {"id": "shared_domain"}),
                ContentEntry("domains", "other_pack", "1.0.0", {"id": "shared_domain"}),
                ContentEntry("events", "campaign_a", "1.0.0", {"id": "shared_event"}),
                ContentEntry("events", "campaign_b", "1.0.0", {"id": "shared_event"}),
            ]
            for entry in entries:
                key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[key] = entry
                registry._entry_paths[key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / entry.content_type
                    / f"{entry.data['id']}.json"
                )

            registry._validate_global_ids()

        self.assertEqual(len(registry.issues), 5)
        self.assertTrue(
            all("must be globally unique" in issue.message for issue in registry.issues)
        )

    def test_memory_conditions_must_reference_a_runtime_producer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry(
                    "domains",
                    "case_pack",
                    "1.0.0",
                    {"id": "case_a"},
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.0.0",
                    {
                        "id": "once_event",
                        "once_per_campaign": True,
                        "choices": [
                            {
                                "effects": [
                                    {
                                        "type": "campaign_memory_add",
                                        "memory_id": "event_choice:accepted",
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "characters",
                    "case_pack",
                    "1.0.0",
                    {
                        "id": "witness",
                        "dialogue_nodes": [
                            {
                                "id": "first_contact",
                                "conditions": [
                                    {
                                        "type": "campaign_memory_seen",
                                        "memory_id": "case_completed:case_a",
                                    },
                                    {
                                        "type": "campaign_memory_seen",
                                        "memory_id": "event_choice:accepted",
                                    },
                                    {
                                        "type": "campaign_memory_not_seen",
                                        "memory_id": "daily_event:once_event",
                                    },
                                    {
                                        "type": "campaign_memory_seen",
                                        "memory_id": "missing:memory",
                                    },
                                ],
                                "choices": [{"id": "help"}],
                            },
                            {
                                "id": "choice_followup",
                                "conditions": [
                                    {
                                        "type": "campaign_memory_seen",
                                        "memory_id": "dialogue_choice:case_pack:witness:first_contact",
                                    },
                                    {
                                        "type": "campaign_memory_seen",
                                        "memory_id": "dialogue_choice:case_pack:witness:first_contact:help",
                                    },
                                ],
                            }
                        ],
                    },
                ),
            ]
            for entry in entries:
                entry_key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[entry_key] = entry
                registry._entry_paths[entry_key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / f"{entry.data['id']}.json"
                )

            registry._validate_memory_references()

        self.assertEqual(len(registry.issues), 1)
        self.assertIn("missing:memory", registry.issues[0].message)

    def test_latest_event_memory_condition_requires_a_latest_version_producer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry(
                    "events",
                    "campaign",
                    "1.0.0",
                    {
                        "id": "source_card",
                        "choices": [
                            {
                                "effects": [
                                    {
                                        "type": "campaign_memory_add",
                                        "memory_id": "source_card:old_choice",
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.1.0",
                    {
                        "id": "source_card",
                        "choices": [{"effects": []}],
                    },
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.1.0",
                    {
                        "id": "current_source_card",
                        "choices": [
                            {
                                "effects": [
                                    {
                                        "type": "campaign_memory_add",
                                        "memory_id": "current_source_card:accepted",
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.1.0",
                    {
                        "id": "followup_card",
                        "conditions": [
                            {
                                "type": "campaign_memory_seen",
                                "memory_id": "source_card:old_choice",
                            },
                            {
                                "type": "campaign_memory_seen",
                                "memory_id": "current_source_card:accepted",
                            },
                        ],
                        "choices": [{"effects": []}],
                    },
                ),
            ]
            for entry in entries:
                entry_key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[entry_key] = entry
                registry._entry_paths[entry_key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / f"{entry.data['id']}.json"
                )

            registry._validate_memory_references()

        self.assertTrue(
            any(
                "latest content catalog" in issue.message
                and "source_card:old_choice" in issue.message
                for issue in registry.issues
            )
        )
        self.assertFalse(
            any(
                "current_source_card:accepted" in issue.message
                for issue in registry.issues
            )
        )

    def test_historical_event_memory_condition_can_use_its_pinned_producer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry(
                    "events",
                    "campaign",
                    "1.0.0",
                    {
                        "id": "source_card",
                        "choices": [
                            {
                                "effects": [
                                    {
                                        "type": "campaign_memory_add",
                                        "memory_id": "source_card:archived_choice",
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.1.0",
                    {"id": "source_card", "choices": [{"effects": []}]},
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.0.0",
                    {
                        "id": "historical_followup",
                        "conditions": [
                            {
                                "type": "campaign_memory_seen",
                                "memory_id": "source_card:archived_choice",
                            }
                        ],
                        "choices": [{"effects": []}],
                    },
                ),
                ContentEntry(
                    "events",
                    "campaign",
                    "1.1.0",
                    {
                        "id": "historical_followup",
                        "choices": [{"effects": []}],
                    },
                ),
            ]
            for entry in entries:
                entry_key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[entry_key] = entry
                registry._entry_paths[entry_key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / f"{entry.data['id']}.json"
                )

            registry._validate_memory_references()

        self.assertEqual(registry.issues, [])

    def test_story_flag_condition_requires_writer_in_same_pinned_pack_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry(
                    "stories",
                    "case_pack",
                    "1.0.0",
                    {
                        "id": "writer",
                        "nodes": [
                            {
                                "effects": [
                                    {
                                        "type": "set_story_flag",
                                        "flag": "written_here",
                                        "value": True,
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "stories",
                    "case_pack",
                    "1.1.0",
                    {
                        "id": "other_version_writer",
                        "nodes": [
                            {
                                "effects": [
                                    {
                                        "type": "set_story_flag",
                                        "flag": "written_elsewhere",
                                        "value": True,
                                    }
                                ]
                            }
                        ],
                    },
                ),
                ContentEntry(
                    "characters",
                    "case_pack",
                    "1.0.0",
                    {
                        "id": "reader",
                        "dialogue_nodes": [
                            {
                                "conditions": [
                                    {
                                        "type": "story_flag_matches",
                                        "flag": "written_here",
                                        "value": True,
                                    },
                                    {
                                        "type": "story_flag_matches",
                                        "flag": "never_written",
                                        "value": True,
                                    },
                                    {
                                        "type": "story_flag_matches",
                                        "flag": "written_elsewhere",
                                        "value": True,
                                    },
                                ]
                            }
                        ],
                    },
                ),
            ]
            for entry in entries:
                entry_key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[entry_key] = entry
                registry._entry_paths[entry_key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / f"{entry.data['id']}.json"
                )

            registry._validate_story_flag_references()

        self.assertEqual(len(registry.issues), 2)
        issue_messages = [issue.message for issue in registry.issues]
        self.assertTrue(
            all(
                any(flag in message for message in issue_messages)
                for flag in ("never_written", "written_elsewhere")
            )
        )

    def test_story_conditions_require_matching_flag_values_and_reachable_counters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entries = [
                ContentEntry(
                    "stories",
                    "case_pack",
                    "1.0.0",
                    {
                        "id": "writer",
                        "nodes": [
                            {
                                "once": True,
                                "effects": [
                                    {
                                        "type": "set_story_flag",
                                        "flag": "survivor_response",
                                        "value": "helped",
                                    },
                                    {
                                        "type": "increment_counter",
                                        "counter": "clues_found",
                                        "amount": 1,
                                    },
                                ],
                            },
                            {
                                "once": False,
                                "effects": [
                                    {
                                        "type": "increment_counter",
                                        "counter": "repeatable_clues",
                                        "amount": 1,
                                    }
                                ],
                            },
                        ],
                    },
                ),
                ContentEntry(
                    "characters",
                    "case_pack",
                    "1.0.0",
                    {
                        "id": "reader",
                        "dialogue_nodes": [
                            {
                                "conditions": [
                                    {
                                        "type": "story_flag_matches",
                                        "flag": "survivor_response",
                                        "value": "refused",
                                    },
                                    {
                                        "type": "counter_at_least",
                                        "counter": "clues_found",
                                        "value": 2,
                                    },
                                    {
                                        "type": "counter_at_least",
                                        "counter": "missing_counter",
                                        "value": 1,
                                    },
                                    {
                                        "type": "counter_at_least",
                                        "counter": "repeatable_clues",
                                        "value": 10,
                                    },
                                    {
                                        "type": "counter_at_least",
                                        "counter": "one_choice_only",
                                        "value": 2,
                                    },
                                ],
                                "choices": [
                                    {
                                        "id": "inspect_left",
                                        "effects": [
                                            {
                                                "type": "increment_counter",
                                                "counter": "one_choice_only",
                                                "amount": 1,
                                            }
                                        ],
                                    },
                                    {
                                        "id": "inspect_right",
                                        "effects": [
                                            {
                                                "type": "increment_counter",
                                                "counter": "one_choice_only",
                                                "amount": 1,
                                            }
                                        ],
                                    },
                                ],
                            }
                        ],
                    },
                ),
            ]
            for entry in entries:
                entry_key = (
                    entry.content_type,
                    entry.pack_id,
                    entry.version,
                    str(entry.data["id"]),
                )
                registry.entries[entry_key] = entry
                registry._entry_paths[entry_key] = (
                    Path(directory)
                    / entry.pack_id
                    / entry.version
                    / f"{entry.data['id']}.json"
                )

            registry._validate_story_flag_references()

        issue_messages = [issue.message for issue in registry.issues]
        self.assertEqual(len(issue_messages), 4)
        self.assertTrue(any("survivor_response" in message for message in issue_messages))
        self.assertTrue(any("clues_found" in message for message in issue_messages))
        self.assertTrue(any("missing_counter" in message for message in issue_messages))
        self.assertTrue(any("one_choice_only" in message for message in issue_messages))

    def test_counter_threshold_accounts_for_route_clues_collected_by_investigate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            entry = ContentEntry(
                "domains",
                "case_pack",
                "1.0.0",
                {
                    "id": "case_domain",
                    "nodes": [
                        {"id": "entry", "clues": ["A clue"]},
                        {"id": "exit", "clues": ["Another clue"]},
                    ],
                    "goals": [
                        {
                            "conditions": [
                                {
                                    "type": "counter_at_least",
                                    "counter": "clues_found",
                                    "value": 2,
                                }
                            ]
                        }
                    ],
                },
            )
            entry_key = (
                entry.content_type,
                entry.pack_id,
                entry.version,
                str(entry.data["id"]),
            )
            registry.entries[entry_key] = entry
            registry._entry_paths[entry_key] = (
                Path(directory)
                / entry.pack_id
                / entry.version
                / f"{entry.data['id']}.json"
            )

            registry._validate_story_flag_references()

        self.assertEqual(registry.issues, [])

    def test_content_registry_rejects_non_finite_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = ContentRegistry(Path(directory))
            registry._validate_finite_numbers(
                {"weight": float("inf"), "nested": [{"amount": float("nan")}]},
                Path(directory) / "event.json",
                "$",
            )

        self.assertEqual(len(registry.issues), 2)
        self.assertTrue(
            all("number must be finite" in issue.message for issue in registry.issues)
        )


class NamespacedRelationTests(unittest.TestCase):
    def test_character_relation_keys_are_pack_scoped_with_legacy_fallback(self) -> None:
        state = {
            "pack_id": "seven_school",
            "players": {
                "p1": {
                    "npc_relations": {
                        "seven_school:survivor:v1": 70,
                        "survivor": 55,
                    }
                }
            },
        }
        condition = [
            {
                "type": "npc_relation_at_least",
                "character_ref": "survivor",
                "value": 65,
            }
        ]

        self.assertTrue(conditions_met(condition, state, "p1"))
        state["pack_id"] = "another_pack"
        self.assertFalse(conditions_met(condition, state, "p1"))
        state["players"]["p1"]["npc_relations"] = {"survivor": 65}
        self.assertTrue(conditions_met(condition, state, "p1"))

    def test_relation_effect_records_qualified_profile_key(self) -> None:
        state = {
            "pack_id": "seven_school",
            "players": {
                "p1": {
                    "npc_relations": {},
                    "campaign_memories": [],
                }
            },
            "shared": {},
        }

        apply_run_effects(
            [
                {
                    "type": "npc_relation_change",
                    "character_ref": "survivor",
                    "memory_id": "survivor:helped",
                    "amount": 10,
                }
            ],
            state,
            "p1",
        )

        self.assertEqual(
            state["players"]["p1"]["npc_relations"]["seven_school:survivor:v1"],
            60,
        )
        self.assertEqual(
            state["shared"]["pending_profile_changes"]["p1"][0]["relation_id"],
            "seven_school:survivor:v1",
        )

    def test_party_members_can_record_individual_dialogue_relations(self) -> None:
        character = ContentRegistry(ROOT / "content" / "packs")
        self.assertEqual(character.load(), [])
        survivor = character.get(
            "characters", "seven_school_survivor", "seven_school", "1.3.0"
        ).data
        state = {
            "pack_id": "seven_school",
            "party": {"exploration_order": ["p1", "p2"]},
            "players": {
                profile_id: {
                    "npc_relations": {},
                    "campaign_memories": [],
                    "inventory": {},
                    "hp": 100,
                    "max_hp": 100,
                    "san": 100,
                    "max_san": 100,
                }
                for profile_id in ("p1", "p2")
            },
            "shared": {},
        }

        leader_view = dialogue_view(
            survivor, state, "p1", "school_classroom"
        )
        self.assertEqual(len(leader_view[1]), 2)
        leader_ok, _leader_text = apply_dialogue_choice(
            survivor, state, "p1", "help_survivor"
        )
        self.assertTrue(leader_ok)
        self.assertTrue(state["shared"]["story_flags"]["survivor_helped"])

        member_view = dialogue_view(
            survivor, state, "p2", "school_classroom"
        )
        self.assertEqual(len(member_view[1]), 2)
        member_ok, member_text = apply_dialogue_choice(
            survivor, state, "p2", "ask_knocks"
        )
        self.assertTrue(member_ok)
        self.assertIn("队伍共同经历仍按", member_text)
        self.assertIn("本局关系变化：留在教室的人 +3（当前 53/100）", member_text)
        self.assertIn("符合个人结算资格并成功撤离后写入长期档案", member_text)
        self.assertTrue(state["shared"]["story_flags"]["survivor_helped"])
        self.assertNotIn("survivor_warned", state["shared"]["story_flags"])
        self.assertEqual(
            state["players"]["p1"]["npc_relations"][
                "seven_school:seven_school_survivor:v1"
            ],
            60,
        )
        self.assertEqual(
            state["players"]["p2"]["npc_relations"][
                "seven_school:seven_school_survivor:v1"
            ],
            53,
        )
        self.assertFalse(
            dialogue_view(survivor, state, "p1", "school_classroom")[1]
        )
        self.assertFalse(
            dialogue_view(survivor, state, "p2", "school_classroom")[1]
        )

    def test_dialogue_relation_receipt_reports_capped_current_run_delta(self) -> None:
        character = {
            "id": "witness",
            "name": "证人",
            "location_ref": "hall",
            "dialogue_nodes": [
                {
                    "id": "first_contact",
                    "choices": [
                        {
                            "id": "assist",
                            "label": "协助证人",
                            "text": "你帮证人整理了记录。",
                            "effects": [
                                {
                                    "type": "npc_relation_change",
                                    "character_ref": "witness",
                                    "memory_id": "witness:assisted",
                                    "amount": 10,
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        state = {
            "pack_id": "case_pack",
            "players": {
                "p1": {
                    "npc_relations": {"case_pack:witness:v1": 98},
                    "campaign_memories": [],
                }
            },
            "shared": {},
        }

        ok, message = apply_dialogue_choice(character, state, "p1", "assist")

        self.assertTrue(ok)
        self.assertIn("本局关系变化：证人 +2（当前 100/100）", message)
        self.assertIn("符合个人结算资格并成功撤离后写入长期档案", message)
        self.assertEqual(
            state["players"]["p1"]["npc_relations"]["case_pack:witness:v1"],
            100,
        )


class ProfileMigrationTests(unittest.TestCase):
    def test_profile_v5_migration_initializes_campaign_event_log(self) -> None:
        migrated = migrate_profile_payload(
            {
                "profile_schema_version": 5,
                "campaign_memories": ["hq_dispatcher:message_unverified"],
            }
        )

        self.assertEqual(
            migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
        )
        self.assertEqual(migrated["campaign_event_log"], [])
        self.assertEqual(
            migrated["campaign_memories"], ["hq_dispatcher:message_unverified"]
        )

    def test_invalid_campaign_event_log_fails_migration(self) -> None:
        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload(
                {"profile_schema_version": 5, "campaign_event_log": {}}
            )

    def test_profile_v6_migration_limits_campaign_event_log_and_preserves_order(self) -> None:
        event_log = [
            {"event_id": f"event_{index}", "choice_id": "recorded"}
            for index in range(35)
        ]

        migrated = migrate_profile_payload(
            {
                "profile_schema_version": 6,
                "campaign_event_log": event_log,
                "campaign_memories": ["radio_signal:heard_location_fragment"],
            }
        )

        self.assertEqual(
            migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
        )
        self.assertEqual(len(migrated["campaign_event_log"]), 30)
        self.assertEqual(migrated["campaign_event_log"], event_log[-30:])
        self.assertEqual(len(event_log), 35)
        self.assertEqual(event_log[0]["event_id"], "event_0")
        self.assertEqual(migrated["campaign_event_log"][0]["event_id"], "event_5")
        self.assertEqual(migrated["campaign_event_log"][-1]["event_id"], "event_34")
        self.assertEqual(
            migrated["campaign_memories"],
            ["radio_signal:heard_location_fragment"],
        )

    def test_profile_v6_migration_rejects_non_object_event_records_without_mutation(self) -> None:
        original = {
            "profile_schema_version": 6,
            "campaign_event_log": [{"event_id": "valid"}, "corrupt-record"],
            "campaign_memories": ["keep-existing-memory"],
        }

        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload(original)

        self.assertEqual(
            original["campaign_event_log"],
            [{"event_id": "valid"}, "corrupt-record"],
        )
        self.assertEqual(original["campaign_memories"], ["keep-existing-memory"])

    def test_legacy_profile_migrates_and_preserves_unknown_fields(self) -> None:
        original = {
            "completed_domains": ["seven_school"],
            "owned_ghost_ids": ["ghost_baby"],
            "custom_field": {"keep": True},
        }

        migrated = migrate_profile_payload(original)

        self.assertEqual(
            migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
        )
        self.assertEqual(migrated["completed_difficulties"]["seven_school"], ["normal"])
        self.assertEqual(migrated["npc_relations"], {})
        self.assertEqual(migrated["case_history"], [])
        self.assertEqual(migrated["ghost_recovery"], {})
        self.assertEqual(migrated["deadlocked_ghost_ids"], [])
        self.assertEqual(migrated["custom_field"], {"keep": True})
        self.assertNotIn("profile_schema_version", original)

    def test_invalid_new_field_fails_migration(self) -> None:
        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload({"profile_schema_version": 1, "case_history": {}})

    def test_future_profile_schema_is_rejected_without_data_loss(self) -> None:
        original = {
            "profile_schema_version": CURRENT_PROFILE_SCHEMA_VERSION + 1,
            "owned_ghost_ids": ["ghost_baby"],
            "future_field": {"keep": True},
        }

        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload(original)

        self.assertEqual(original["owned_ghost_ids"], ["ghost_baby"])
        self.assertEqual(original["future_field"], {"keep": True})

    def test_invalid_ghost_recovery_fails_migration(self) -> None:
        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload(
                {"profile_schema_version": 3, "ghost_recovery": {"sick_ghost": 101}}
            )

    def test_invalid_deadlocked_ghost_ids_fails_migration(self) -> None:
        with self.assertRaises(ProfileMigrationError):
            migrate_profile_payload(
                {"profile_schema_version": 4, "deadlocked_ghost_ids": "sick_ghost"}
            )

    def test_repository_migrates_existing_rows_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            legacy = {"profile_schema_version": 1, "owned_ghost_ids": ["ghost_baby"]}
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(legacy), profile["profile_id"]),
                )

            migrated_repository = GameRepository(database_path)

            migrated = migrated_repository.get_profile(identity)["payload"]
            self.assertEqual(
                migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
            )
            self.assertEqual(migrated["owned_ghost_ids"], ["ghost_baby"])
            self.assertTrue(
                list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))
            )
            with sqlite3.connect(database_path) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )

            backup_count = len(
                list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))
            )
            GameRepository(database_path)
            self.assertEqual(
                len(list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))),
                backup_count,
            )

    def test_repository_migrates_v5_event_memories_and_creates_v7_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            legacy = {
                "profile_schema_version": 5,
                "campaign_memories": ["hq_dispatcher:message_unverified"],
                "npc_relations": {"seven_school_survivor": 58},
            }
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(legacy), profile["profile_id"]),
                )

            migrated_repository = GameRepository(database_path)
            migrated = migrated_repository.get_profile(identity)["payload"]

            self.assertEqual(
                migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
            )
            self.assertEqual(migrated["campaign_event_log"], [])
            self.assertEqual(
                migrated["campaign_memories"], legacy["campaign_memories"]
            )
            self.assertEqual(migrated["npc_relations"], legacy["npc_relations"])
            self.assertEqual(
                len(list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))),
                1,
            )

    def test_repository_migrates_v6_event_log_to_recent_thirty_and_backs_up(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            legacy = {
                "profile_schema_version": 6,
                "campaign_event_log": [
                    {"event_id": f"event_{index}"} for index in range(32)
                ],
                "campaign_memories": ["dispatcher_followup:message_still_pending"],
            }
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(legacy), profile["profile_id"]),
                )

            migrated_repository = GameRepository(database_path)
            migrated = migrated_repository.get_profile(identity)["payload"]

            self.assertEqual(
                migrated["profile_schema_version"], CURRENT_PROFILE_SCHEMA_VERSION
            )
            self.assertEqual(len(migrated["campaign_event_log"]), 30)
            self.assertEqual(
                migrated["campaign_event_log"][0]["event_id"], "event_2"
            )
            self.assertEqual(
                migrated["campaign_event_log"][-1]["event_id"], "event_31"
            )
            self.assertEqual(
                migrated["campaign_memories"], legacy["campaign_memories"]
            )
            self.assertEqual(
                len(list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))),
                1,
            )

    def test_repository_rolls_back_all_profiles_when_v6_event_log_contains_invalid_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            valid_identity = Identity("test", "aiocqhttp", "valid-player", "")
            invalid_identity = Identity("test", "aiocqhttp", "invalid-player", "")
            valid_profile, _created = repository.ensure_profile(valid_identity)
            invalid_profile, _created = repository.ensure_profile(invalid_identity)
            valid_legacy = {
                "profile_schema_version": 6,
                "campaign_event_log": [
                    {"event_id": f"event_{index}"} for index in range(35)
                ],
                "campaign_memories": ["keep-valid-profile-memory"],
            }
            invalid_legacy = {
                "profile_schema_version": 6,
                "campaign_event_log": [
                    {"event_id": "valid-row"},
                    "invalid-row",
                ],
                "campaign_memories": ["keep-invalid-profile-memory"],
            }
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(valid_legacy), valid_profile["profile_id"]),
                )
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(invalid_legacy), invalid_profile["profile_id"]),
                )

            with self.assertRaises(RepositoryError):
                GameRepository(database_path)

            with sqlite3.connect(database_path) as connection:
                stored_valid = connection.execute(
                    "SELECT payload_json FROM profiles WHERE profile_id = ?",
                    (valid_profile["profile_id"],),
                ).fetchone()[0]
                stored_invalid = connection.execute(
                    "SELECT payload_json FROM profiles WHERE profile_id = ?",
                    (invalid_profile["profile_id"],),
                ).fetchone()[0]
                self.assertEqual(json.loads(stored_valid), valid_legacy)
                self.assertEqual(json.loads(stored_invalid), invalid_legacy)
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok",
                )
            self.assertEqual(
                list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3")),
                [],
            )

    def test_corrupt_profile_rolls_back_migration_for_every_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            first_identity = Identity("test", "aiocqhttp", "first", "")
            second_identity = Identity("test", "aiocqhttp", "second", "")
            first_profile, _created = repository.ensure_profile(first_identity)
            second_profile, _created = repository.ensure_profile(second_identity)
            first_legacy = {
                "profile_schema_version": 1,
                "owned_ghost_ids": ["ghost_baby"],
            }
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    (json.dumps(first_legacy), first_profile["profile_id"]),
                )
                connection.execute(
                    "UPDATE profiles SET payload_json = ? WHERE profile_id = ?",
                    ("{invalid-json", second_profile["profile_id"]),
                )

            with self.assertRaises(RepositoryError):
                GameRepository(database_path)

            with sqlite3.connect(database_path) as connection:
                stored_first = connection.execute(
                    "SELECT payload_json FROM profiles WHERE profile_id = ?",
                    (first_profile["profile_id"],),
                ).fetchone()[0]
                self.assertEqual(json.loads(stored_first), first_legacy)
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            self.assertEqual(
                list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3")), []
            )


class RunMigrationTests(unittest.TestCase):
    def test_legacy_run_migrates_and_preserves_unknown_fields(self) -> None:
        original = {
            "schema_version": 2,
            "phase": "explore",
            "shared": {"story_flags": {"keep": True}},
            "custom_state": {"keep": True},
        }

        migrated = migrate_run_state(original)

        self.assertEqual(migrated["run_schema_version"], CURRENT_RUN_SCHEMA_VERSION)
        self.assertEqual(migrated["shared"]["story_flags"], {"keep": True})
        self.assertEqual(migrated["shared"]["investigation_choices"], {})
        self.assertEqual(migrated["action_log_sequence"], 0)
        self.assertEqual(migrated["custom_state"], {"keep": True})
        self.assertNotIn("run_schema_version", original)

    def test_future_run_schema_is_rejected_without_data_loss(self) -> None:
        original = {
            "run_schema_version": CURRENT_RUN_SCHEMA_VERSION + 1,
            "custom_state": {"keep": True},
        }

        with self.assertRaises(RunMigrationError):
            migrate_run_state(original)

        self.assertEqual(original["custom_state"], {"keep": True})

    def test_repository_migrates_legacy_run_and_creates_database_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            with repository.transaction() as connection:
                run = repository.create_run_in(
                    connection,
                    identity,
                    profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "active",
                    {"schema_version": 2, "phase": "explore", "custom_state": {"keep": True}},
                )
            legacy = {"schema_version": 2, "phase": "explore", "custom_state": {"keep": True}}
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(legacy), run["run_id"]),
                )

            migrated_repository = GameRepository(database_path)

            state = migrated_repository.run_snapshot(run["run_id"])["state"]
            self.assertEqual(state["run_schema_version"], CURRENT_RUN_SCHEMA_VERSION)
            self.assertEqual(state["custom_state"], {"keep": True})
            self.assertTrue(list(Path(directory).glob("campaign.pre-run-v1-*.sqlite3")))

    def test_corrupt_future_run_schema_rolls_back_batch_migration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            with repository.transaction() as connection:
                run = repository.create_run_in(
                    connection,
                    identity,
                    profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "active",
                    {"schema_version": 2, "phase": "explore"},
                )
            legacy = {"schema_version": 2, "phase": "explore"}
            future = {"run_schema_version": CURRENT_RUN_SCHEMA_VERSION + 1}
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(legacy), run["run_id"]),
                )
                future_run_id = "future-run"
                connection.execute(
                    "INSERT INTO runs(run_id, invite_code, kind, domain_id, pack_id, pack_version, adapter_id, group_id, leader_profile_id, status, version, state_json, created_at, updated_at) "
                    "VALUES (?, ?, 'solo', ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                    (future_run_id, "FUTURE01", "seven_school", "seven_school", "1.3.0", "test", "", profile["profile_id"], json.dumps(future), time.time(), time.time()),
                )

            with self.assertRaises(RepositoryError):
                GameRepository(database_path)

            with sqlite3.connect(database_path) as connection:
                stored = connection.execute(
                    "SELECT state_json FROM runs WHERE run_id = ?", (run["run_id"],)
                ).fetchone()[0]
                self.assertEqual(json.loads(stored), legacy)
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            self.assertEqual(
                list(Path(directory).glob("campaign.pre-run-v1-*.sqlite3")), []
            )


class RepositoryRetentionTests(unittest.TestCase):
    def test_profile_migration_backfills_ghost_state_before_expired_runs_are_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "legacy-player", "")
            profile, _created = repository.ensure_profile(identity)
            legacy_payload = {
                "profile_schema_version": 3,
                "owned_ghost_ids": ["sick_ghost"],
                "starter_ghost_id": "sick_ghost",
                "starter_pack_id": "seven_school",
                "starter_pack_version": "1.3.0",
            }
            old_state = {
                "phase": "extracted",
                "ghost_units": [
                    {
                        "side": "friendly",
                        "owner_profile_id": profile["profile_id"],
                        "ghost_id": "sick_ghost",
                        "recovery": 73,
                        "deadlocked": True,
                    }
                ],
            }
            with repository.transaction() as connection:
                repository.save_profile_payload_in(
                    connection, profile["profile_id"], legacy_payload
                )
                old_run = repository.create_run_in(
                    connection,
                    identity,
                    profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "ended",
                    old_state,
                )
                connection.execute(
                    "UPDATE runs SET updated_at = ?, created_at = ? WHERE run_id = ?",
                    (time.time() - 120 * 86400, time.time() - 120 * 86400, old_run["run_id"]),
                )

            migrated_repository = GameRepository(database_path)

            migrated_profile = migrated_repository.get_profile(identity)["payload"]
            self.assertEqual(migrated_profile["ghost_recovery"]["sick_ghost"], 73)
            self.assertIn("sick_ghost", migrated_profile["deadlocked_ghost_ids"])
            self.assertIsNone(migrated_repository.run_snapshot(old_run["run_id"]))
            self.assertEqual(
                len(list(Path(directory).glob("campaign.pre-profile-v7-*.sqlite3"))),
                1,
            )

    def test_cleanup_prunes_expired_data_and_preserves_active_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            old_identity = Identity("test", "aiocqhttp", "old-player", "")
            active_identity = Identity("test", "aiocqhttp", "active-player", "")
            old_profile, _created = repository.ensure_profile(old_identity)
            active_profile, _created = repository.ensure_profile(active_identity)
            now = time.time()
            old_run_id = "old-run"
            active_run_id = "active-run"
            with repository.transaction() as connection:
                old_run = repository.create_run_in(
                    connection,
                    old_identity,
                    old_profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "ended",
                    {},
                )
                active_run = repository.create_run_in(
                    connection,
                    active_identity,
                    active_profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "active",
                    {},
                )
                old_run_id = str(old_run["run_id"])
                active_run_id = str(active_run["run_id"])
                connection.execute(
                    "UPDATE runs SET updated_at = ? WHERE run_id = ?",
                    (now - 100 * 86400, old_run_id),
                )
                connection.execute(
                    "INSERT INTO pending_actions(action_id, adapter_id, user_id, group_id, action, payload_json, expires_at, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("expired-action", "test", "old-player", "", "solo_action", "{}", now - 1, now - 86400),
                )
                connection.execute(
                    "INSERT INTO action_receipts(action_id, adapter_id, user_id, group_id, result_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("old-receipt", "test", "old-player", "", "{}", now - 31 * 86400),
                )

            cleaned = repository.cleanup_history(now)

            self.assertEqual(cleaned["pending_actions"], 1)
            self.assertEqual(cleaned["action_receipts"], 1)
            self.assertEqual(cleaned["runs"], 1)
            self.assertIsNone(repository.run_snapshot(old_run_id))
            self.assertIsNotNone(repository.run_snapshot(active_run_id))


class RunMigrationTests(unittest.TestCase):
    def test_legacy_run_migrates_and_preserves_unknown_fields(self) -> None:
        original = {
            "schema_version": 2,
            "phase": "explore",
            "shared": {"story_flags": {"keep": True}},
            "custom_state": {"keep": True},
        }

        migrated = migrate_run_state(original)

        self.assertEqual(migrated["run_schema_version"], CURRENT_RUN_SCHEMA_VERSION)
        self.assertEqual(migrated["shared"]["story_flags"], {"keep": True})
        self.assertEqual(migrated["shared"]["investigation_choices"], {})
        self.assertEqual(migrated["action_log_sequence"], 0)
        self.assertEqual(migrated["custom_state"], {"keep": True})
        self.assertNotIn("run_schema_version", original)

    def test_future_run_schema_is_rejected_without_data_loss(self) -> None:
        original = {
            "run_schema_version": CURRENT_RUN_SCHEMA_VERSION + 1,
            "custom_state": {"keep": True},
        }

        with self.assertRaises(RunMigrationError):
            migrate_run_state(original)

        self.assertEqual(original["custom_state"], {"keep": True})

    def test_repository_migrates_legacy_run_and_creates_database_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identity = Identity("test", "aiocqhttp", "player", "")
            profile, _created = repository.ensure_profile(identity)
            with repository.transaction() as connection:
                run = repository.create_run_in(
                    connection,
                    identity,
                    profile["profile_id"],
                    "solo",
                    "seven_school",
                    "seven_school",
                    "1.3.0",
                    "active",
                    {"schema_version": 2, "phase": "explore", "custom_state": {"keep": True}},
                )
            legacy = {"schema_version": 2, "phase": "explore", "custom_state": {"keep": True}}
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(legacy), run["run_id"]),
                )

            migrated_repository = GameRepository(database_path)

            state = migrated_repository.run_snapshot(run["run_id"])["state"]
            self.assertEqual(state["run_schema_version"], CURRENT_RUN_SCHEMA_VERSION)
            self.assertEqual(state["custom_state"], {"keep": True})
            backups = list(Path(directory).glob("campaign.pre-run-v1-*.sqlite3"))
            self.assertEqual(len(backups), 1)
            with sqlite3.connect(backups[0]) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )

            GameRepository(database_path)
            self.assertEqual(
                len(list(Path(directory).glob("campaign.pre-run-v1-*.sqlite3"))), 1
            )

    def test_future_run_schema_rolls_back_batch_migration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "campaign.sqlite3"
            repository = GameRepository(database_path)
            identities = [
                Identity("test", "aiocqhttp", "first", ""),
                Identity("test", "aiocqhttp", "second", ""),
            ]
            run_ids = []
            for identity in identities:
                profile, _created = repository.ensure_profile(identity)
                with repository.transaction() as connection:
                    run = repository.create_run_in(
                        connection,
                        identity,
                        profile["profile_id"],
                        "solo",
                        "seven_school",
                        "seven_school",
                        "1.3.0",
                        "active",
                        {"schema_version": 2, "phase": "explore"},
                    )
                run_ids.append(str(run["run_id"]))
            legacy = {"schema_version": 2, "phase": "explore"}
            future = {
                "run_schema_version": CURRENT_RUN_SCHEMA_VERSION + 1,
                "custom_state": {"keep": True},
            }
            with sqlite3.connect(database_path) as connection:
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(legacy), run_ids[0]),
                )
                connection.execute(
                    "UPDATE runs SET state_json = ? WHERE run_id = ?",
                    (json.dumps(future), run_ids[1]),
                )

            with self.assertRaises(RepositoryError):
                GameRepository(database_path)

            with sqlite3.connect(database_path) as connection:
                states = {
                    row[0]: json.loads(row[1])
                    for row in connection.execute(
                        "SELECT run_id, state_json FROM runs"
                    )
                }
                self.assertEqual(states[run_ids[0]], legacy)
                self.assertEqual(states[run_ids[1]], future)
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            self.assertEqual(
                list(Path(directory).glob("campaign.pre-run-v1-*.sqlite3")), []
            )


class ThreePointZeroContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = ContentRegistry(ROOT / "content" / "packs")
        cls.issues = cls.registry.load()

    def test_all_content_packs_validate(self) -> None:
        self.assertEqual(self.issues, [])
        self.assertEqual(
            self.registry.get(
                "domains", "seven_school", "seven_school", "1.3.0"
            ).version,
            "1.3.0",
        )
        latest_domains = {}
        for entry in self.registry.entries.values():
            if entry.content_type != "domains":
                continue
            key = tuple(
                int(part) for part in entry.version.split(".") if part.isdigit()
            )
            current = latest_domains.get(entry.data["id"])
            if current is None or key > current[0]:
                latest_domains[entry.data["id"]] = (key, entry)
        self.assertEqual(len(latest_domains), 26)
        for _key, domain in latest_domains.values():
            stories = self.registry.list_entries(
                "stories", domain.pack_id, domain.version
            )
            scenes = [
                scene
                for story in stories
                if story.data.get("domain_ref") == domain.data["id"]
                for scene in story.data.get("investigation_scenes", [])
            ]
            self.assertTrue(scenes, domain.data["id"])
            self.assertGreaterEqual(len(scenes[0].get("approaches", [])), 2)

    def test_hungry_ghost_city_safe_route_skips_square_and_reaches_extraction(self) -> None:
        domain = self.registry.get(
            "domains", "hungry_ghost_city", "hungry_ghost_city", "1.0.3"
        ).data
        state = {
            "domain_id": "hungry_ghost_city",
            "pack_id": "hungry_ghost_city",
            "pack_version": "1.0.3",
            "difficulty": "normal",
            "phase": "explore",
            "route": {
                "node_ids": [str(node["id"]) for node in domain["nodes"]],
                "node_index": 2,
            },
            "players": {"p1": {"story_flags": {}}},
            "shared": {
                "story_flags": {"safe_route": True},
                "environment": {},
            },
            "battle": None,
        }
        service = SoloRunService.__new__(SoloRunService)
        service.registry = self.registry
        run = {
            "domain_id": "hungry_ghost_city",
            "pack_id": "hungry_ghost_city",
            "pack_version": "1.0.3",
            "leader_profile_id": "p1",
        }

        ok, message = service._forward(state, run)

        self.assertTrue(ok)
        self.assertEqual(state["route"]["node_index"], 4)
        self.assertEqual(state["route"]["skipped_node_ids"], ["city_square"])
        self.assertEqual(state["phase"], "extraction")
        self.assertIn("绕过了中心广场", message)

    def test_every_latest_domain_investigation_branch_runs(self) -> None:
        latest_domains = {}
        for entry in self.registry.entries.values():
            if entry.content_type != "domains":
                continue
            key = tuple(
                int(part) for part in entry.version.split(".") if part.isdigit()
            )
            current = latest_domains.get(entry.data["id"])
            if current is None or key > current[0]:
                latest_domains[entry.data["id"]] = (key, entry)
        for _key, domain in latest_domains.values():
            stories = [
                entry.data
                for entry in self.registry.list_entries(
                    "stories", domain.pack_id, domain.version
                )
                if entry.data.get("domain_ref") == domain.data["id"]
            ]
            scene = next(
                scene
                for story in stories
                for scene in story.get("investigation_scenes", [])
            )
            state = {
                "route": {"node_ids": [scene["location_ref"]], "node_index": 0},
                "players": {
                    "p1": {
                        "inventory": {},
                        "npc_relations": {},
                        "campaign_memories": [],
                    }
                },
                "shared": {"story_flags": {}, "counters": {}},
            }
            for approach in scene["approaches"]:
                result = apply_investigation_choice(
                    stories,
                    state,
                    "p1",
                    scene["id"],
                    approach["id"],
                    scene["location_ref"],
                )
                self.assertTrue(
                    result[0], f"{domain.data['id']}:{approach['id']} {result[1]}"
                )
                self.assertTrue(result[1])

    def test_hotel_exit_can_recover_missed_chopper_rule_from_kitchen_evidence(self) -> None:
        stories = [
            entry.data
            for entry in self.registry.list_entries(
                "stories", "kaisa_hotel", "1.0.2"
            )
            if entry.data.get("domain_ref") == "kaisa_hotel"
        ]
        state = {
            "pack_id": "kaisa_hotel",
            "pack_version": "1.0.2",
            "domain_id": "kaisa_hotel",
            "difficulty": "normal",
            "phase": "extraction",
            "route": {"node_ids": ["hotel_backdoor"], "node_index": 0},
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "san": 95,
                    "discovered_rules": [],
                    "inventory": {},
                    "npc_relations": {},
                    "campaign_memories": [],
                }
            },
            "shared": {
                "story_flags": {"clue_li_qingzhi": True},
                "discovered_rules": [],
                "investigation_choices": {},
                "counters": {"clues_found": 2},
            },
        }

        text, approaches = investigation_view(
            stories, state, "p1", "hotel_backdoor"
        )

        self.assertIn("脚印", text)
        self.assertTrue(approaches)
        approach = approaches[0]
        ok, result = apply_investigation_choice(
            stories,
            state,
            "p1",
            str(approach["scene_id"]),
            str(approach["id"]),
            "hotel_backdoor",
        )
        self.assertTrue(ok, result)
        self.assertIn("footprint", state["players"]["p1"]["discovered_rules"])

    def test_ghost_light_susceptibility_controls_illumination_stun_duration(self) -> None:
        engine = BattleEngine(self.registry)
        target = {
            "unit_id": "enemy:ghost_baby",
            "ghost_id": "ghost_baby",
            "side": "enemy",
            "hp": 80,
            "max_hp": 80,
            "status": {},
        }
        player = {"inventory": {"ghost_candle": 1}, "san": 100}
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.1",
            "players": {"p1": player},
            "ghost_units": [target],
            "shared": {},
        }
        with patch.object(
            engine,
            "_ghost_data",
            return_value={"behavior": {"light_skip_actions": 3}, "rules": []},
        ):
            ok, message = engine._use_item(
                state,
                "p1",
                player,
                {"item_id": "ghost_candle", "target_id": target["unit_id"]},
                None,
            )

        self.assertTrue(ok)
        self.assertEqual(target["status"]["stunned_actions"], 3)
        self.assertIn("目标停顿 3 次", message)
        self.assertIn("受击伤害为原来的 1.5 倍", message)

    def test_mall_headswap_exit_investigation_recovers_missed_rule_and_allows_extraction(self) -> None:
        domain = self.registry.get(
            "domains", "mall_headswap", "mall_headswap", "1.1.2"
        ).data
        stories = [
            entry.data
            for entry in self.registry.list_entries(
                "stories", "mall_headswap", "1.1.2"
            )
            if entry.data.get("domain_ref") == "mall_headswap"
        ]
        state = {
            "pack_id": "mall_headswap",
            "pack_version": "1.1.2",
            "domain_id": "mall_headswap",
            "difficulty": "normal",
            "phase": "extraction",
            "route": {
                "node_ids": [str(node["id"]) for node in domain["nodes"]],
                "node_index": next(
                    index
                    for index, node in enumerate(domain["nodes"])
                    if node["id"] == "mall_fire_exit"
                ),
            },
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "san": 100,
                    "discovered_rules": [],
                    "inventory": {},
                    "npc_relations": {},
                    "campaign_memories": [],
                }
            },
            "shared": {
                "story_flags": {},
                "counters": {"clues_found": 0},
            },
        }

        service = SoloRunService.__new__(SoloRunService)
        service.registry = self.registry
        clue_found, _message = service._investigate(state)

        first = apply_investigation_choice(
            stories,
            state,
            "p1",
            "investigation_mall_headswap_exit",
            "search_exit_debris",
            "mall_fire_exit",
        )
        second = apply_investigation_choice(
            stories,
            state,
            "p1",
            "investigation_mall_headswap_exit",
            "reconstruct_headswap_rule",
            "mall_fire_exit",
        )

        self.assertTrue(clue_found)
        self.assertTrue(first[0], first[1])
        self.assertTrue(second[0], second[1])
        self.assertIn("alone_target", state["players"]["p1"]["discovered_rules"])
        self.assertEqual(missing_objectives(domain, state, "p1"), [])

    def test_daily_event_is_stable_and_resolves_once(self) -> None:
        first_profile = {"passed_days": 0, "campaign_resources": {"soul_shards": 2}}
        second_profile = {"passed_days": 0, "campaign_resources": {"soul_shards": 2}}
        first = ensure_daily_event(first_profile, self.registry, "profile-a")
        second = ensure_daily_event(second_profile, self.registry, "profile-a")

        self.assertEqual(first.data["id"], second.data["id"])
        choice = first.data["choices"][0]
        result = apply_event_choice(first_profile, first, choice["id"])

        self.assertTrue(result[0])
        self.assertTrue(first_profile["daily_event_state"]["resolved"])
        repeated = apply_event_choice(first_profile, first, choice["id"])
        self.assertFalse(repeated[0])
        self.assertEqual(
            len(self.registry.list_entries("events", "campaign", "1.0.0")), 14
        )

    def test_legacy_daily_event_state_backfills_missing_pack_version(self) -> None:
        profile = {
            "game_date_override": "2026-12-03",
            "campaign_resources": {"soul_shards": 2},
            "daily_event_seed": "legacy-profile-seed",
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "dispatch_board",
                "resolved": False,
            },
        }

        event = ensure_daily_event(profile, self.registry, "legacy-profile")

        self.assertIsNotNone(event)
        self.assertEqual(event.data["id"], "dispatch_board")
        self.assertEqual(profile["daily_event_state"]["pack_id"], event.pack_id)
        self.assertEqual(profile["daily_event_state"]["pack_version"], event.version)

        profile["daily_event_seed"] = "changed-seed"
        repeated = ensure_daily_event(profile, self.registry, "legacy-profile")
        self.assertEqual(repeated.data["id"], event.data["id"])
        self.assertEqual(repeated.version, event.version)

    def test_daily_event_keeps_existing_pack_version_after_campaign_content_update(self) -> None:
        profile = {
            "game_date_override": "2026-12-03",
            "campaign_resources": {"soul_shards": 2},
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "incident_archive",
                "pack_id": "campaign",
                "pack_version": "1.0.2",
                "resolved": False,
            },
        }

        pinned_event = ensure_daily_event(profile, self.registry, "pinned-profile")

        self.assertIsNotNone(pinned_event)
        self.assertEqual(pinned_event.version, "1.0.2")
        self.assertNotIn(
            "总部简报记忆簿", pinned_event.data["choices"][1]["result_text"]
        )

    def test_daily_event_keeps_previous_campaign_copy_while_new_copy_is_available(self) -> None:
        profile = {
            "game_date_override": "2026-12-03",
            "campaign_resources": {"soul_shards": 2},
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "empty_frequency",
                "pack_id": "campaign",
                "pack_version": "1.0.3",
                "resolved": False,
            },
        }

        pinned_event = ensure_daily_event(profile, self.registry, "pinned-profile")

        self.assertIsNotNone(pinned_event)
        self.assertEqual(pinned_event.version, "1.0.3")
        self.assertIn("案件簿", pinned_event.data["choices"][0]["result_text"])

    def test_daily_event_choice_rejects_event_not_pinned_for_current_day(self) -> None:
        event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {
                "id": "stale_event",
                "choices": [
                    {
                        "id": "spend",
                        "label": "消耗补给",
                        "cost": 1,
                        "effects": [
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -1,
                            }
                        ],
                    }
                ],
            },
        )
        profile = {
            "campaign_resources": {"soul_shards": 2},
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "pinned_event",
                "resolved": False,
            },
        }

        ok, message, cost = apply_event_choice(profile, event, "spend")

        self.assertFalse(ok)
        self.assertEqual(cost, 0)
        self.assertIn("不属于当前游戏日", message)
        self.assertEqual(profile["campaign_resources"]["soul_shards"], 2)
        self.assertFalse(profile["daily_event_state"]["resolved"])

    def test_daily_event_choice_and_skip_reject_stale_content_version(self) -> None:
        current_event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {
                "id": "versioned_event",
                "choices": [
                    {
                        "id": "spend",
                        "label": "处理简报",
                        "cost": 1,
                        "effects": [
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -1,
                            }
                        ],
                    }
                ],
            },
        )
        stale_event = ContentEntry(
            "events",
            "campaign",
            "0.9.0",
            {
                "id": "versioned_event",
                "once_per_campaign": True,
                "choices": [
                    {
                        "id": "spend",
                        "label": "旧版处理",
                        "cost": 1,
                        "effects": [
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -2,
                            }
                        ],
                    }
                ],
            },
        )
        profile = {
            "campaign_resources": {"soul_shards": 3},
            "campaign_memories": [],
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "versioned_event",
                "pack_id": "campaign",
                "pack_version": "1.0.0",
                "resolved": False,
            },
        }

        choice_result = apply_event_choice(profile, stale_event, "spend")
        skip_result = skip_daily_event(profile, stale_event)

        self.assertFalse(choice_result[0])
        self.assertFalse(skip_result[0])
        self.assertIn("不属于当前游戏日", choice_result[1])
        self.assertIn("不属于当前游戏日", skip_result[1])
        self.assertEqual(profile["campaign_resources"]["soul_shards"], 3)
        self.assertEqual(profile["campaign_memories"], [])
        self.assertFalse(profile["daily_event_state"]["resolved"])

    def test_dispatcher_briefing_latest_copy_uses_simplified_chinese_text(self) -> None:
        event = self.registry.get(
            "events", "dispatcher_briefing", "campaign", "1.0.4"
        )

        self.assertIn("联络员记下", event.data["choices"][0]["result_text"])
        self.assertNotIn("記", event.data["choices"][0]["result_text"])

    def test_latest_campaign_pack_preserves_all_cards_with_player_visible_followups(self) -> None:
        latest_events = self.registry.list_entries("events", "campaign", "1.0.4")
        self.assertEqual(len(latest_events), 18)

        dispatch_board = self.registry.get(
            "events", "dispatch_board", "campaign", "1.0.4"
        )
        incident_archive = self.registry.get(
            "events", "incident_archive", "campaign", "1.0.4"
        )
        incident_review = self.registry.get(
            "events", "incident_review", "campaign", "1.0.4"
        )
        field_team_debrief = self.registry.get(
            "events", "field_team_debrief", "campaign", "1.0.4"
        )
        medical_supply = self.registry.get(
            "events", "medical_supply", "campaign", "1.0.4"
        )
        old_badge = self.registry.get(
            "events", "old_badge", "campaign", "1.0.4"
        )

        self.assertIn(
            "总部简报记忆簿",
            dispatch_board.data["choices"][0]["result_text"],
        )
        self.assertIn(
            "总部简报记忆簿",
            incident_archive.data["text"],
        )
        self.assertIn(
            "复盘仍未形成结论",
            incident_review.data["choices"][1]["result_text"],
        )
        self.assertIn(
            "总部简报回执",
            field_team_debrief.data["choices"][0]["result_text"],
        )
        self.assertIn(
            "物资尚未实际调拨",
            medical_supply.data["choices"][1]["result_text"],
        )
        self.assertNotIn("案件簿", old_badge.data["choices"][0]["result_text"])
        empty_frequency = self.registry.get(
            "events", "empty_frequency", "campaign", "1.0.4"
        )
        shelter_search = self.registry.get(
            "events", "shelter_search_followup", "campaign", "1.0.4"
        )
        strange_radio = self.registry.get(
            "events", "strange_radio", "campaign", "1.0.4"
        )
        self.assertIn("总部简报记忆簿", empty_frequency.data["choices"][0]["result_text"])
        self.assertIn("总部简报回执", medical_supply.data["choices"][0]["result_text"])
        self.assertIn("总部简报回执", shelter_search.data["choices"][1]["result_text"])
        self.assertIn("总部简报记忆簿", strange_radio.data["choices"][0]["result_text"])

    def test_event_choice_receipt_reports_resource_and_relation_changes(self) -> None:
        event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {
                "id": "effect_receipt",
                "choices": [
                    {
                        "id": "verify",
                        "label": "核实目击者",
                        "cost": 1,
                        "result_text": "目击者提供了可靠线索。",
                        "effects": [
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -1,
                            },
                            {
                                "type": "campaign_relation_change",
                                "relation_id": "hq_dispatcher",
                                "amount": 5,
                                "memory_id": "hq_dispatcher:verified",
                            },
                        ],
                    }
                ],
            },
        )
        profile = {
            "campaign_resources": {"soul_shards": 2},
            "npc_relations": {"hq_dispatcher": 50},
            "campaign_memories": [],
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "effect_receipt",
                "resolved": False,
            },
        }

        ok, message, cost = apply_event_choice(profile, event, "verify")

        self.assertTrue(ok)
        self.assertEqual(cost, 1)
        self.assertIn("魂晶 -1（当前 1）", message)
        self.assertIn("人物关系 +5（当前 55）", message)

    def test_event_choice_records_player_facing_memory_with_a_bounded_history(self) -> None:
        event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {
                "id": "memory_log_event",
                "name": "记忆测试简报",
                "choices": [
                    {
                        "id": "verify",
                        "label": "核实目击者",
                        "cost": 1,
                        "result_text": "目击者补全了时间线。",
                        "effects": [
                            {
                                "type": "campaign_memory_add",
                                "memory_id": "memory_log:timeline_verified",
                            }
                        ],
                    }
                ],
            },
        )
        profile = {
            "campaign_memories": [],
            "campaign_event_log": [
                {"event_name": f"旧记录 {index}"} for index in range(30)
            ],
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "memory_log_event",
                "pack_id": "campaign",
                "pack_version": "1.0.0",
                "resolved": False,
            },
        }

        ok, message, _cost = apply_event_choice(profile, event, "verify")

        self.assertTrue(ok)
        self.assertEqual(len(profile["campaign_event_log"]), 30)
        self.assertEqual(profile["campaign_event_log"][0]["event_name"], "旧记录 1")
        self.assertEqual(
            profile["campaign_event_log"][-1],
            {
                "date": "2026-12-03",
                "event_id": "memory_log_event",
                "event_name": "记忆测试简报",
                "pack_id": "campaign",
                "pack_version": "1.0.0",
                "choice_id": "verify",
                "choice_label": "核实目击者",
                "outcome": "resolved",
                "receipt": message,
            },
        )

    def test_skipped_event_records_personal_memory_without_spending_action(self) -> None:
        event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {"id": "skip_memory_event", "name": "待处理简报", "choices": []},
        )
        profile = {
            "campaign_event_log": [],
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "skip_memory_event",
                "pack_id": "campaign",
                "pack_version": "1.0.0",
                "resolved": False,
            },
        }

        ok, message = skip_daily_event(profile, event)

        self.assertTrue(ok)
        self.assertIn("没有消耗行动", message)
        self.assertEqual(profile["campaign_event_log"][0]["choice_id"], "skip")
        self.assertEqual(profile["campaign_event_log"][0]["choice_label"], "跳过简报")
        self.assertEqual(profile["campaign_event_log"][0]["outcome"], "skipped")

    def test_daily_event_choice_checks_cumulative_resource_costs_before_settlement(self) -> None:
        event = ContentEntry(
            "events",
            "campaign",
            "1.0.0",
            {
                "id": "cumulative_cost_event",
                "choices": [
                    {
                        "id": "pay_twice",
                        "label": "支付两项费用",
                        "cost": 1,
                        "result_text": "费用结算完成。",
                        "effects": [
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -1,
                            },
                            {
                                "type": "campaign_resource_change",
                                "resource": "soul_shards",
                                "amount": -1,
                            },
                        ],
                    },
                    {
                        "id": "leave",
                        "label": "暂不处理",
                        "cost": 1,
                        "result_text": "你保留了补给。",
                        "effects": [
                            {
                                "type": "campaign_memory_add",
                                "memory_id": "cumulative_cost_event:left",
                            }
                        ],
                    },
                ],
            },
        )
        profile = {
            "campaign_resources": {"soul_shards": 1},
            "campaign_memories": [],
            "daily_event_state": {
                "date": "2026-12-03",
                "event_id": "cumulative_cost_event",
                "pack_id": "campaign",
                "pack_version": "1.0.0",
                "resolved": False,
            },
        }

        preview_text, choices = event_choice_view(profile, event)
        result = apply_event_choice(profile, event, "pay_twice")

        self.assertNotIn("pay_twice", [choice["id"] for choice in choices])
        self.assertIn("需要 2 点 soul_shards", preview_text)
        self.assertFalse(result[0])
        self.assertEqual(result[1], "支付两项费用需要 2 点soul_shards，当前资源不足。")
        self.assertEqual(result[2], 1)
        self.assertEqual(profile["campaign_resources"]["soul_shards"], 1)
        self.assertFalse(profile["daily_event_state"]["resolved"])

    def test_event_memories_unlock_their_followup_cards(self) -> None:
        from types import SimpleNamespace

        followups = (
            (
                "dispatcher_witness_followup",
                "hq_dispatcher:funded_witness_interview",
                "hq_dispatcher",
            ),
            (
                "dispatcher_unverified_followup",
                "hq_dispatcher:message_unverified",
                None,
            ),
            (
                "shelter_search_followup",
                "shelter_letter:search_funded",
                None,
            ),
            (
                "shelter_archive_followup",
                "shelter_letter:archived",
                None,
            ),
            (
                "survivor_night_report",
                "quiet_chapel:contact_left",
                "shelter_keeper",
            ),
        )

        for event_id, memory_id, relation_id in followups:
            with self.subTest(event_id=event_id):
                entry = self.registry.get(
                    "events", event_id, "campaign", "1.0.1"
                )
                registry = SimpleNamespace(
                    entries={("events", event_id): entry}
                )
                profile = {
                    "game_date_override": "2026-12-03",
                    "campaign_memories": [memory_id],
                    "npc_relations": {relation_id: 55} if relation_id else {},
                }
                selected = ensure_daily_event(profile, registry, "memory-profile")
                self.assertEqual(selected.data["id"], event_id)

                without_memory = {
                    "game_date_override": "2026-12-03",
                    "campaign_memories": [],
                    "npc_relations": {relation_id: 55} if relation_id else {},
                }
                self.assertIsNone(
                    ensure_daily_event(
                        without_memory, registry, "memory-profile-no-memory"
                    )
                )

    def test_skipping_daily_event_does_not_spend_action_and_resolves_once(self) -> None:
        profile = {
            "passed_days": 0,
            "daily": {"date": "2026-01-01", "used": 3},
            "game_date_override": "2026-01-01",
            "campaign_memories": [],
        }
        event_entry = next(
            entry
            for entry in self.registry.list_entries("events", "campaign", "1.0.0")
            if entry.data.get("once_per_campaign")
        )
        event = event_entry.data
        profile["daily_event_state"] = {
            "date": "2026-01-01",
            "event_id": event["id"],
            "resolved": False,
        }

        skipped, message = skip_daily_event(profile, event_entry)

        self.assertTrue(skipped)
        self.assertIn("没有消耗行动", message)
        self.assertEqual(profile["daily"]["used"], 3)
        self.assertEqual(profile["daily_event_state"]["choice_id"], "skip")
        self.assertEqual(profile["daily_event_history"][event["id"]], "2026-01-01")
        self.assertIn(f"daily_event:{event['id']}", profile["campaign_memories"])
        repeated, _message = skip_daily_event(profile, event_entry)
        self.assertFalse(repeated)

    def test_event_filters_unaffordable_choices_and_respects_cooldowns(self) -> None:
        event = self.registry.get("events", "medical_supply", "campaign", "1.0.0")
        text, choices = event_choice_view({"campaign_resources": {}}, event)
        self.assertIn("资源不足", text)
        self.assertEqual([choice["id"] for choice in choices], ["keep_personal_supply"])

        profile = {
            "game_date_override": "2026-01-01",
            "campaign_memories": [],
            "daily_event_history": {},
        }
        for entry in self.registry.list_entries("events", "campaign", "1.0.0"):
            if entry.data.get("once_per_campaign"):
                profile["campaign_memories"].append(f"daily_event:{entry.data['id']}")
            else:
                profile["daily_event_history"][entry.data["id"]] = "2026-01-01"
        self.assertIsNone(
            ensure_daily_event(profile, self.registry, "cooldown-profile")
        )
        profile["passed_days"] = 3
        self.assertIsNotNone(
            ensure_daily_event(profile, self.registry, "cooldown-profile")
        )

    def test_persistent_relationship_content_covers_eleven_people(self) -> None:
        relation_characters = set()
        for entry in self.registry.entries.values():
            if entry.content_type != "characters":
                continue
            if any(
                effect.get("type") == "npc_relation_change"
                for node in entry.data.get("dialogue_nodes", [])
                for choice in node.get("choices", [])
                for effect in choice.get("effects", [])
            ):
                relation_characters.add(entry.data["id"])
        self.assertEqual(len(relation_characters), 11)

    def test_investigation_choice_is_once_per_shared_scene(self) -> None:
        story = self.registry.get(
            "stories", "seven_school_story", "seven_school", "1.3.0"
        ).data
        state = {
            "route": {"node_ids": ["school_corridor"], "node_index": 0},
            "players": {
                "p1": {"inventory": {}, "npc_relations": {}, "campaign_memories": []}
            },
            "shared": {"story_flags": {}, "counters": {}},
        }
        text, choices = investigation_view([story], state, "p1", "school_corridor")
        self.assertIn("湿脚印", text)
        self.assertEqual(len(choices), 2)

        choice = choices[0]
        result = apply_investigation_choice(
            [story], state, "p1", choice["scene_id"], choice["id"], "school_corridor"
        )
        self.assertTrue(result[0])
        self.assertEqual(state["shared"]["counters"]["school_route_evidence"], 1)
        self.assertEqual(
            state["shared"]["investigation_choice_records"][0]["approach_label"],
            choice["label"],
        )
        duplicate = apply_investigation_choice(
            [story], state, "p1", choice["scene_id"], choice["id"], "school_corridor"
        )
        self.assertFalse(duplicate[0])

    def test_settlement_records_case_and_personal_relation_once(self) -> None:
        domain = self.registry.get(
            "domains", "seven_school", "seven_school", "1.3.0"
        ).data
        payload = {
            "owned_ghost_ids": ["ghost_baby"],
            "npc_relations": {},
            "campaign_memories": [],
        }
        state = {
            "difficulty": "normal",
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "actions_taken": 3,
                    "discovered_rules": ["three_knocks"],
                    "npc_relations": {
                        "seven_school:seven_school_survivor:v1": 60
                    },
                    "campaign_memories": ["seven_school_survivor:helped"],
                }
            },
            "shared": {
                "pending_profile_changes": {
                    "p1": [
                        {
                            "type": "npc_relation_change",
                            "character_ref": "seven_school_survivor",
                            "relation_id": "seven_school:seven_school_survivor:v1",
                            "memory_id": "seven_school_survivor:helped",
                            "amount": 10,
                        }
                    ]
                },
                "investigation_choices": {
                    "corridor_wet_footprints:follow_footprints": "p1"
                },
                "investigation_choice_records": [
                    {
                        "scene_title": "走廊里的湿脚印",
                        "approach_label": "沿脚印追查",
                        "scene_id": "corridor_wet_footprints",
                        "approach_id": "follow_footprints",
                        "profile_id": "p1",
                    }
                ],
                "dialogue_choices": {
                    "seven_school_survivor:survivor_first_contact": "help_survivor"
                },
                "dialogue_choice_records": [
                    {
                        "character_name": "留在教室的人",
                        "choice_label": "带他去操场出口",
                        "character_id": "seven_school_survivor",
                        "node_id": "survivor_first_contact",
                        "choice_id": "help_survivor",
                        "profile_id": "p1",
                    }
                ],
                "story_flags": {"clue_exit_record": True},
            },
            "route": {"node_ids": ["school_gate"], "node_index": 0},
            "days_rested": 1,
        }

        result = settle_profile(
            payload, state, "p1", domain, "completed", "run-a", True
        )

        self.assertEqual(
            payload["npc_relations"]["seven_school:seven_school_survivor:v1"],
            60,
        )
        self.assertEqual(len(payload["case_history"]), 1)
        self.assertIn("case_completed:seven_school", payload["campaign_memories"])
        self.assertIn(
            "corridor_wet_footprints:follow_footprints",
            payload["case_history"][0]["investigation_choices"],
        )
        self.assertEqual(
            payload["case_history"][0]["investigation_choice_records"][0][
                "approach_label"
            ],
            "沿脚印追查",
        )
        self.assertEqual(
            payload["case_history"][0]["dialogue_choice_records"][0]["choice_label"],
            "带他去操场出口",
        )
        self.assertIn(
            "dialogue_choice:seven_school:seven_school_survivor:survivor_first_contact:help_survivor",
            payload["campaign_memories"],
        )
        self.assertTrue(result["completed"])
        duplicate = settle_profile(
            payload, state, "p1", domain, "completed", "run-a", True
        )
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(payload["case_history"]), 1)

    def test_settlement_records_capped_relation_delta_actual_and_requested_values(self) -> None:
        domain = {
            "id": "relation_cap_case",
            "name": "关系上限测试副本",
            "difficulty_levels": {"normal": {}},
            "goals": [],
            "nodes": [],
        }
        relation_id = "seven_school:seven_school_survivor:v1"
        payload = {
            "owned_ghost_ids": [],
            "npc_relations": {relation_id: 98},
            "campaign_memories": [],
        }
        state = {
            "difficulty": "normal",
            "pack_id": "seven_school",
            "pack_version": "1.3.1",
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "actions_taken": 3,
                    "discovered_rules": [],
                }
            },
            "shared": {
                "pending_profile_changes": {
                    "p1": [
                        {
                            "type": "npc_relation_change",
                            "character_ref": "seven_school_survivor",
                            "relation_id": relation_id,
                            "memory_id": "seven_school_survivor:capped_help",
                            "amount": 10,
                        }
                    ]
                }
            },
            "route": {"node_ids": [], "node_index": 0},
        }

        settlement = settle_profile(
            payload, state, "p1", domain, "completed", "relation-cap-run", True
        )

        change = payload["case_history"][0]["npc_relation_changes"][0]
        self.assertEqual(settlement["relation_changes"], [change])
        self.assertEqual(payload["npc_relations"][relation_id], 100)
        self.assertTrue(change["applied"])
        self.assertEqual(change["amount"], 2)
        self.assertEqual(change["requested_amount"], 10)
        self.assertEqual(change["value_before"], 98)
        self.assertEqual(change["value_after"], 100)

    def test_solo_settlement_recap_reports_actual_capped_relation_delta(self) -> None:
        from types import SimpleNamespace

        class Registry:
            def get(self, content_type, object_id, _pack_id, _version):
                if content_type == "characters" and object_id == "witness":
                    return SimpleNamespace(data={"name": "证人"})
                return None

        service = SoloRunService.__new__(SoloRunService)
        service.registry = Registry()
        settlement = {
            "completed": True,
            "captures": [],
            "rewards": [],
            "unlocked_domains": [],
            "relation_changes": [
                {
                    "character_id": "witness",
                    "relation_id": "test_pack:witness:v1",
                    "amount": 2,
                    "requested_amount": 10,
                    "value_before": 98,
                    "value_after": 100,
                    "applied": True,
                }
            ],
        }

        recap = service._progress_text(
            settlement,
            {
                "pack_id": "test_pack",
                "pack_version": "1.0.0",
                "phase": "extracted",
                "route": {"node_ids": ["exit"], "node_index": 0},
                "players": {
                    "p1": {
                        "actions_taken": 4,
                        "hp": 70,
                        "max_hp": 100,
                        "san": 80,
                        "max_san": 100,
                        "discovered_rules": [],
                    }
                },
                "ghost_units": [],
            },
            "p1",
            {"nodes": [{"id": "exit", "name": "出口"}]},
        )

        self.assertIn("实际关系变化：证人 +2（98→100）", recap)
        self.assertNotIn("证人 +10", recap)

    def test_shared_deadlock_action_uses_personal_units_and_records_owner(self) -> None:
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "rng": {"seed": "deadlock-test", "counter": 0},
            "players": {"p1": {"san": 100, "hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:target",
                    "ghost_id": "sick_ghost",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "幼鬼",
                    "hp": 10,
                    "recovery": 70,
                    "loyalty": 50,
                },
                {
                    "unit_id": "friendly:p1:partner",
                    "ghost_id": "holy_water",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "坟场鬼",
                    "hp": 10,
                    "recovery": 0,
                    "loyalty": 50,
                },
            ],
            "party": {"leader_profile_id": "p1"},
        }

        with patch(
            "astrbot_plugin_ghost_domain.engine.recovery.draw_float",
            return_value=0.0,
        ):
            ok, message = attempt_deadlock(
                state, "p1", "幼鬼", self.registry
            )

        self.assertTrue(ok)
        self.assertIn("死机成功", message)
        self.assertTrue(state["ghost_units"][0]["deadlocked"])
        self.assertTrue(state["ghost_units"][1]["deadlocked"])
        self.assertEqual(state["deadlock_pairs_by_profile"], {"p1": 1})

    def test_case_history_keeps_mainline_ending_and_optional_epilogue_separate(self) -> None:
        state = {
            "difficulty": "normal",
            "pack_id": "campaign",
            "pack_version": "1.0.0",
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "actions_taken": 3,
                    "discovered_rules": [],
                }
            },
            "shared": {},
            "route": {"node_ids": [], "node_index": 0},
        }
        ending = {"title": "最后的约定", "text": "队伍守住了出口。"}
        mainline_domain = {
            "id": "mainline_case",
            "name": "主线副本",
            "unlock": {"optional": False},
            "ending": ending,
        }
        mainline_payload = {"owned_ghost_ids": [], "campaign_memories": []}

        mainline_result = settle_profile(
            mainline_payload,
            state,
            "p1",
            mainline_domain,
            "completed",
            "mainline-run",
            True,
        )

        mainline_case = mainline_payload["case_history"][0]
        self.assertEqual(mainline_case["ending"], mainline_result["ending"])
        self.assertIsNone(mainline_case["epilogue"])
        self.assertEqual(mainline_payload["last_run_result"]["ending"], mainline_result["ending"])

        optional_domain = {
            "id": "optional_case",
            "name": "支线副本",
            "unlock": {"optional": True},
            "ending": ending,
        }
        optional_payload = {"owned_ghost_ids": [], "campaign_memories": []}

        optional_result = settle_profile(
            optional_payload,
            state,
            "p1",
            optional_domain,
            "completed",
            "optional-run",
            True,
        )

        optional_case = optional_payload["case_history"][0]
        self.assertIsNone(optional_case["ending"])
        self.assertEqual(optional_case["epilogue"], optional_result["epilogue"])
        self.assertEqual(optional_payload["last_run_result"]["epilogue"], optional_result["epilogue"])

    def test_team_deadlock_pair_count_is_settled_to_its_owner_only(self) -> None:
        domain = {
            "id": "team_case",
            "difficulty_levels": {"normal": {}},
            "goals": [],
            "nodes": [],
        }
        state = {
            "difficulty": "normal",
            "pack_id": "team_pack",
            "pack_version": "1.0.0",
            "party": {"leader_profile_id": "p1"},
            "players": {
                "p1": {"hp": 100, "alive": True, "actions_taken": 1},
                "p2": {"hp": 100, "alive": True, "actions_taken": 1},
            },
            "shared": {},
            "deadlock_pairs": 1,
            "deadlock_pairs_by_profile": {"p1": 1},
            "route": {"node_ids": [], "node_index": 0},
        }
        first_profile = {"owned_ghost_ids": ["one", "two", "three"]}
        second_profile = {"owned_ghost_ids": ["one", "two", "three"]}

        settle_profile(first_profile, state, "p1", domain, "retreated", "team-run", False)
        settle_profile(second_profile, state, "p2", domain, "retreated", "team-run", False)

        self.assertEqual(first_profile["deadlock_pairs"], 1)
        self.assertEqual(second_profile["deadlock_pairs"], 0)

    def test_abandoned_case_does_not_commit_relationship_growth(self) -> None:
        domain = self.registry.get(
            "domains", "kaisa_hotel", "kaisa_hotel", "1.0.2"
        ).data
        payload = {
            "owned_ghost_ids": ["sick_ghost"],
            "npc_relations": {},
            "campaign_memories": [],
        }
        state = {
            "difficulty": "normal",
            "pack_id": "kaisa_hotel",
            "pack_version": "1.0.2",
            "players": {
                "p1": {
                    "hp": 100,
                    "alive": True,
                    "actions_taken": 1,
                    "discovered_rules": [],
                    "npc_relations": {"tong_qian": 60},
                    "campaign_memories": ["tong_qian:relationship_tq_warn"],
                }
            },
            "shared": {
                "pending_profile_changes": {
                    "p1": [
                        {
                            "type": "npc_relation_change",
                            "character_ref": "tong_qian",
                            "memory_id": "tong_qian:relationship_tq_warn",
                            "amount": 10,
                        }
                    ]
                },
                "dialogue_choice_records": [
                    {
                        "profile_id": "p1",
                        "character_id": "tong_qian",
                        "node_id": "tq_first_contact",
                        "choice_id": "tq_warn",
                    }
                ],
            },
            "route": {"node_ids": ["hotel_lobby"], "node_index": 0},
            "days_rested": 0,
        }

        settle_profile(payload, state, "p1", domain, "abandoned", "run-abandoned", True)

        self.assertNotIn("tong_qian", payload["npc_relations"])
        self.assertNotIn("tong_qian:relationship_tq_warn", payload["campaign_memories"])
        self.assertIn(
            "dialogue_choice:kaisa_hotel:tong_qian:tq_first_contact",
            payload["campaign_memories"],
        )
        self.assertIn(
            "dialogue_choice:kaisa_hotel:tong_qian:tq_first_contact:tq_warn",
            payload["campaign_memories"],
        )

    def test_difficulty_summary_uses_variant_values(self) -> None:
        domain = self.registry.get(
            "domains", "seven_school", "seven_school", "1.3.0"
        ).data
        summary = difficulty_summary(
            domain, "hard", self.registry, "seven_school", "1.3.0"
        )
        self.assertIn("符水", summary)
        self.assertIn("走廊", summary)
        self.assertIn("走廊出现鬼婴 ×1", summary)
        self.assertIn("第 2 次敲门时发动强攻", summary)
        self.assertIn("魂晶 +2", summary)
        self.assertNotIn("knocks_before_attack", summary)
        self.assertNotIn("school_corridor", summary)
        self.assertNotIn("ghost_baby", summary)
        self.assertNotIn("使用本副本基础配置", summary)

    def test_difficulty_summary_discloses_party_settlement_action_threshold(self) -> None:
        domain = self.registry.get(
            "domains", "faction_seven_elders", "faction_seven_elders", "1.0.1"
        ).data

        normal_summary = difficulty_summary(
            domain, "normal", self.registry, "faction_seven_elders", "1.0.1"
        )
        hard_summary = difficulty_summary(
            domain, "hard", self.registry, "faction_seven_elders", "1.0.1"
        )

        self.assertIn("团队个人结算资格：每名队员至少完成 3 次行动", normal_summary)
        self.assertIn("团队个人结算资格：每名队员至少完成 2 次行动", hard_summary)

    def test_empty_difficulty_variant_says_enemy_configuration_is_unchanged(self) -> None:
        domain = {
            "id": "empty_variant",
            "difficulty_levels": {"hard": {"unlocked_by_default": True}},
            "difficulty_variants": {
                "hard": {
                    "mission_kit_remove": [],
                    "mission_kit_add": [],
                    "extra_encounters": [],
                    "enemy_behavior_overrides": {},
                }
            },
        }

        summary = difficulty_summary(domain, "hard")

        self.assertIn("敌人、补给与行动规则使用本副本基础配置", summary)

    def test_trusted_dialogue_node_opens_after_completed_case(self) -> None:
        from astrbot_plugin_ghost_domain.engine.story import (
            apply_dialogue_choice,
            dialogue_view,
        )

        character = self.registry.get(
            "characters", "tong_qian", "kaisa_hotel", "1.0.1"
        ).data
        state = {
            "players": {"p1": {"npc_relations": {}, "campaign_memories": []}},
            "shared": {"dialogue_choices": {}},
        }
        text, choices = dialogue_view(character, state, "p1", "hotel_lobby")
        self.assertTrue(text)
        self.assertTrue(choices)
        self.assertTrue(apply_dialogue_choice(character, state, "p1", "tq_warn")[0])
        state["players"]["p1"]["campaign_memories"].append("case_completed:kaisa_hotel")

        followup, next_choices = dialogue_view(character, state, "p1", "hotel_lobby")

        self.assertIn("服务通道", followup)
        self.assertEqual(next_choices[0]["id"], "tong_qian_followup_record")

    def test_failed_case_choice_memory_opens_survivor_followup(self) -> None:
        character = self.registry.get(
            "characters", "seven_school_survivor", "seven_school", "1.3.1"
        ).data
        state = {
            "players": {
                "p1": {
                    "npc_relations": {},
                    "campaign_memories": [
                        "dialogue_choice:seven_school:seven_school_survivor:survivor_first_contact:ask_knocks"
                    ],
                }
            },
            "shared": {"dialogue_choices": {}},
        }

        followup, choices = dialogue_view(
            character, state, "p1", "school_classroom"
        )

        self.assertIn("上次追问过敲门规律", followup)
        self.assertEqual(choices, [])

    def test_party_exploration_skips_member_with_no_daily_actions(self) -> None:
        state = {
            "players": {
                "p1": {
                    "alive": True,
                    "hp": 100,
                    "actions_taken": 2,
                    "actions_remaining_today": 0,
                },
                "p2": {
                    "alive": True,
                    "hp": 100,
                    "actions_taken": 1,
                    "actions_remaining_today": 2,
                },
            },
            "party": {"exploration_order": ["p1", "p2"], "exploration_cursor": 0},
        }
        self.assertEqual(current_explorer(state), "p2")
        self.assertTrue(complete_exploration_action(state, "p2"))
        self.assertEqual(current_explorer(state), "p2")
        state["players"]["p2"]["actions_remaining_today"] = 0
        self.assertIsNone(current_explorer(state))

    def test_team_captain_hands_off_when_daily_actions_run_out(self) -> None:
        state = {
            "players": {
                "leader": {"alive": True, "hp": 100, "actions_remaining_today": 0},
                "member": {"alive": True, "hp": 100, "actions_remaining_today": 2},
            }
        }
        run = {"leader_profile_id": "leader"}
        self.assertEqual(PartyRunService._captain_id(state, run), "member")

    def test_team_captain_uses_profile_action_budget_when_run_snapshot_is_stale(self) -> None:
        profiles = {
            "leader": {
                "payload": {"daily": {"date": today(), "used": 12}},
            },
            "member": {
                "payload": {"daily": {"date": today(), "used": 0}},
            },
        }

        class Repository:
            def get_profile(self, identity):
                payload = profiles[identity.user_id]["payload"]
                return {"payload": payload}

        service = PartyRunService.__new__(PartyRunService)
        service.repository = Repository()
        run = {
            "leader_profile_id": "leader",
            "adapter_id": "test",
            "group_id": "group",
            "members": [
                {"profile_id": "leader", "user_id": "leader", "is_active": True},
                {"profile_id": "member", "user_id": "member", "is_active": True},
            ],
        }
        state = {
            "players": {
                "leader": {"alive": True, "hp": 100, "actions_remaining_today": 12},
                "member": {"alive": True, "hp": 100, "actions_remaining_today": 0},
            },
            "ghost_units": [
                {"side": "friendly", "owner_profile_id": "leader", "deadlocked": False},
                {"side": "friendly", "owner_profile_id": "leader", "deadlocked": False},
                {"side": "friendly", "owner_profile_id": "member", "deadlocked": False},
            ],
        }

        self.assertEqual(service._captain_id_for_run(run, state), "member")

    def test_chapter_simulation_with_events_is_repeatable(self) -> None:
        domain = self.registry.find_domain("faction_headquarters")
        first = simulate_chapter(
            self.registry, domain, "party", "normal", 1, "test-seed", True
        )
        second = simulate_chapter(
            self.registry, domain, "party", "normal", 1, "test-seed", True
        )
        self.assertEqual(first, second)
        self.assertEqual(first["participants"], 2)
        self.assertGreaterEqual(first["actions_per_player"], 0)
        self.assertGreaterEqual(first["days_rested_per_trial"], 0)
        self.assertIsInstance(first["soul_shards_delta_per_player"], float)
        four_member = simulate_chapter(
            self.registry,
            domain,
            "party",
            "normal",
            1,
            "test-seed-four-member",
            True,
            party_size=4,
        )
        self.assertEqual(four_member["participants"], 4)
        self.assertEqual(
            sum(
                int(four_member[outcome])
                for outcome in (
                    "completed",
                    "dead",
                    "retreated",
                    "action_limit",
                    "objective_blocked",
                    "blocked",
                    "timeout",
                )
            ),
            1,
        )


class CommandFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.registry = ContentRegistry(ROOT / "content" / "packs")
        self.assertEqual(self.registry.load(), [])
        self.repository = GameRepository(Path(self.temp.name) / "campaign.sqlite3")
        self.solo = SoloRunService(self.repository, self.registry)
        self.party = PartyRunService(self.repository, self.registry)
        self.commands = CommandHandler(
            self.repository, self.registry, self.solo, self.party
        )
        self.message_number = 0

    def tearDown(self) -> None:
        self.temp.cleanup()

    def identity(self, user_id: str = "p1", group_id: str = "") -> Identity:
        self.message_number += 1
        return Identity(
            "test", "aiocqhttp", user_id, group_id, f"m{self.message_number}"
        )

    def test_solo_encounter_grants_one_player_action_before_enemy_turns(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        domain = self.registry.find_domain("船")
        run_profile = {
            **profile,
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
        }
        state = build_solo_run_state(
            run_profile, domain.data, self.registry, "normal"
        )
        encounter = next(
            item for item in domain.data["encounters"]
            if item["id"] == "ship_captain"
        )
        friendly_ids = [
            unit["unit_id"] for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
        ]
        initial_friendly_hp = {
            unit["unit_id"]: unit["hp"] for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
        }
        initial_player_hp = state["players"][profile["profile_id"]]["hp"]

        opening_text = self.solo.engine.start_encounter(
            state,
            encounter["id"],
            encounter["enemy_refs"],
            defer_enemy_opening=True,
        )

        self.assertTrue(state["battle"]["current_actor_id"] in friendly_ids)
        self.assertTrue(state["battle"]["opening_player_turn_pending"])
        self.assertEqual(
            {
                unit["unit_id"]: unit["hp"] for unit in state["ghost_units"]
                if unit.get("side") == "friendly"
            },
            initial_friendly_hp,
        )
        self.assertEqual(
            state["players"][profile["profile_id"]]["hp"], initial_player_hp
        )
        self.assertTrue(
            all(
                unit["hp"] == unit["max_hp"]
                for unit in state["ghost_units"]
                if unit.get("side") == "enemy"
            )
        )

        actor_id = state["battle"]["current_actor_id"]
        ok, next_text, _terminal = self.solo.engine.act(
            state,
            profile["profile_id"],
            {"type": "skip", "unit_id": actor_id},
        )

        self.assertTrue(ok)
        self.assertIn("攻击", next_text)
        self.assertFalse(state["battle"]["opening_player_turn_pending"])

    def test_collapsed_only_roster_can_recruit_a_replacement_without_losing_profile(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        collapsed_id = str(payload["starter_ghost_id"])
        payload["ghost_recovery"] = {collapsed_id: DEFAULT_CONFIG.collapse_threshold}
        payload["campaign_resources"] = {"soul_shards": 1}
        payload["completed_domains"] = ["seven_school"]
        payload["active_ghost_ids"] = [collapsed_id]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "开始", "恢复")

        recovered = self.repository.get_profile(identity)["payload"]
        self.assertIn("恢复招募成功", response.text)
        self.assertEqual(recovered["completed_domains"], ["seven_school"])
        self.assertEqual(recovered["campaign_resources"]["soul_shards"], 1)
        self.assertEqual(recovered["ghost_recovery"][collapsed_id], DEFAULT_CONFIG.collapse_threshold)
        self.assertEqual(len(recovered["owned_ghost_ids"]), 2)
        self.assertEqual(len(recovered["active_ghost_ids"]), 1)
        self.assertNotEqual(recovered["active_ghost_ids"][0], collapsed_id)
        blocked_rejoin = self.commands.formation(identity, f"加入 {collapsed_id}")
        self.assertIn("复苏失控无法重新出战", blocked_rejoin.text)

    def test_recovery_recruit_is_refused_when_active_ghosts_can_still_recover(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)

        response = self.commands.dispatch(identity, "开始", "恢复")

        self.assertIn("当前编队尚无达到复苏失控阈值", response.text)
        self.assertEqual(len(self.repository.get_profile(identity)["payload"]["owned_ghost_ids"]), 1)

    def test_recovery_recruit_handles_collapsed_bench_ghosts_with_one_viable_ghost(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        collapsed_id = str(payload["starter_ghost_id"])
        viable_id = "ghost_eye"
        payload["owned_ghost_ids"] = [collapsed_id, viable_id]
        payload["active_ghost_ids"] = [viable_id]
        payload["ghost_recovery"] = {
            collapsed_id: DEFAULT_CONFIG.collapse_threshold,
            viable_id: 45,
        }
        payload["owned_ghost_refs"] = {
            collapsed_id: payload["owned_ghost_refs"][collapsed_id],
            viable_id: {"pack_id": "faction_archive", "pack_version": "1.0.1"},
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "开始", "恢复")

        recovered = self.repository.get_profile(identity)["payload"]
        self.assertIn("恢复招募成功", response.text)
        self.assertIn(viable_id, recovered["active_ghost_ids"])
        self.assertEqual(len(recovered["active_ghost_ids"]), 2)
        self.assertNotIn(collapsed_id, recovered["active_ghost_ids"])
        self.assertEqual(recovered["ghost_recovery"][collapsed_id], DEFAULT_CONFIG.collapse_threshold)

    def test_recovery_recruit_replaces_only_collapsed_ghosts_in_a_mixed_roster(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        collapsed_id = str(payload["starter_ghost_id"])
        viable_id = "door_knocker"
        payload["owned_ghost_ids"] = [collapsed_id, viable_id]
        payload["active_ghost_ids"] = [collapsed_id, viable_id]
        payload["ghost_recovery"] = {collapsed_id: DEFAULT_CONFIG.collapse_threshold, viable_id: 45}
        payload["owned_ghost_refs"] = {
            collapsed_id: payload["owned_ghost_refs"][collapsed_id],
            viable_id: {"pack_id": "seven_school", "pack_version": "1.3.1"},
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "开始", "恢复")

        recovered = self.repository.get_profile(identity)["payload"]
        self.assertIn("恢复招募成功", response.text)
        self.assertIn(viable_id, recovered["active_ghost_ids"])
        self.assertEqual(len(recovered["active_ghost_ids"]), 2)
        self.assertNotIn(collapsed_id, recovered["active_ghost_ids"])

    def test_recovery_recruit_falls_back_to_registered_unowned_ghosts(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        domain = self.registry.find_domain("七中学校")
        manifest = self.registry.get_manifest(domain.pack_id, domain.version)
        starter_ids = [
            str(item["ghost_ref"]) for item in manifest["starter_ghost_pool"]
        ]
        collapsed_id = str(payload["starter_ghost_id"])
        payload["owned_ghost_ids"] = starter_ids
        payload["active_ghost_ids"] = [collapsed_id]
        payload["ghost_recovery"] = {collapsed_id: DEFAULT_CONFIG.collapse_threshold}
        payload["owned_ghost_refs"] = {
            ghost_id: {"pack_id": domain.pack_id, "pack_version": domain.version}
            for ghost_id in starter_ids
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "开始", "恢复")

        recovered = self.repository.get_profile(identity)["payload"]
        replacement_id = recovered["active_ghost_ids"][0]
        self.assertIn("恢复招募成功", response.text)
        self.assertNotIn(replacement_id, starter_ids)
        replacement_ref = recovered["owned_ghost_refs"][replacement_id]
        self.assertIsNotNone(
            self.registry.get(
                "ghosts",
                replacement_id,
                replacement_ref["pack_id"],
                replacement_ref["pack_version"],
            )
        )

    def test_recovery_recruit_can_use_registered_ghost_from_another_pack(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        domain = self.registry.find_domain("七中学校")
        manifest = self.registry.get_manifest(domain.pack_id, domain.version)
        starter_ids = {
            str(item["ghost_ref"]) for item in manifest["starter_ghost_pool"]
        }
        collapsed_id = str(payload["starter_ghost_id"])
        external_entries = [
            entry
            for entry in self.registry.entries.values()
            if entry.content_type == "ghosts"
            and entry.pack_id != domain.pack_id
            and str(entry.data["id"]) != collapsed_id
            and str(entry.data["id"]) not in starter_ids
            and self.registry.get(
                "ghosts", str(entry.data["id"]), domain.pack_id, domain.version
            )
            is None
        ]
        external_entry = external_entries[0]
        replacement_id = str(external_entry.data["id"])
        all_ghost_ids = {
            str(entry.data["id"])
            for entry in self.registry.entries.values()
            if entry.content_type == "ghosts"
        }
        payload["owned_ghost_ids"] = sorted(all_ghost_ids - {replacement_id})
        payload["active_ghost_ids"] = [collapsed_id]
        payload["ghost_recovery"] = {collapsed_id: DEFAULT_CONFIG.collapse_threshold}
        payload["owned_ghost_refs"] = {
            ghost_id: {"pack_id": domain.pack_id, "pack_version": domain.version}
            for ghost_id in payload["owned_ghost_ids"]
            if self.registry.get("ghosts", ghost_id, domain.pack_id, domain.version)
            is not None
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "开始", "恢复")

        recovered = self.repository.get_profile(identity)["payload"]
        self.assertIn("恢复招募成功", response.text)
        self.assertEqual(recovered["active_ghost_ids"], [replacement_id])
        replacement_ref = recovered["owned_ghost_refs"][replacement_id]
        self.assertNotEqual(replacement_ref["pack_id"], domain.pack_id)
        self.assertIsNotNone(
            self.registry.get(
                "ghosts", replacement_id,
                replacement_ref["pack_id"], replacement_ref["pack_version"]
            )
        )

    def test_campaign_policy_uses_recovery_recruitment_for_collapsed_ghosts(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        collapsed_id = str(payload["starter_ghost_id"])
        payload["ghost_recovery"] = {collapsed_id: DEFAULT_CONFIG.collapse_threshold}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        changes = _manage_campaign_formation(
            self.commands, self.repository, identity, "recovery-policy", "leader"
        )

        recovered = self.repository.get_profile(identity)["payload"]
        self.assertEqual(len(changes["recovery_recruited"]), 1)
        self.assertEqual(recovered["active_ghost_ids"], changes["recovery_recruited"])
        self.assertNotIn(collapsed_id, recovered["active_ghost_ids"])

    def test_party_settlement_recap_reports_actual_capped_relation_delta(self) -> None:
        relation_change = {
            "character_id": "seven_school_survivor",
            "relation_id": "seven_school:seven_school_survivor:v1",
            "amount": 2,
            "requested_amount": 10,
            "value_before": 98,
            "value_after": 100,
            "applied": True,
        }
        recap = self.party._party_recap(
            {
                "domain_id": "seven_school",
                "pack_id": "seven_school",
                "pack_version": "1.3.1",
            },
            {
                "difficulty": "normal",
                "days_rested": 1,
                "party": {},
                "route": {"node_ids": ["school_gate"], "node_index": 0},
                "players": {
                    "profile-a": {
                        "user_id": "队员A",
                        "actions_taken": 3,
                        "hp": 80,
                        "max_hp": 100,
                        "san": 70,
                        "max_san": 100,
                    }
                },
            },
            "completed",
            {"profile-a": {"relation_changes": [relation_change]}},
        )

        self.assertIn("关系变化 留在教室的人 +2（98→100）", recap)
        self.assertNotIn("留在教室的人 +10", recap)

    def test_contracts_default_to_next_mainline_domain_as_profile_progresses(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)

        first_contract = self.commands.contracts(identity)

        self.assertIn("总部委托｜七中学校", first_contract.text)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["completed_domains"] = ["seven_school"]
        payload["completed_difficulties"] = {"seven_school": ["normal"]}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        next_contract = self.commands.contracts(identity)

        self.assertIn("总部委托｜大昌市·新世界商场", next_contract.text)
        self.assertNotIn("总部委托｜七中学校", next_contract.text)

    def test_contracts_default_to_available_optional_domain_after_mainline_completion(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["completed_domains"] = [
            str(domain.get("id", ""))
            for domain in self.commands._latest_domains()
            if not domain.get("unlock", {}).get("optional")
        ]
        payload["completed_difficulties"] = {
            domain_id: ["normal"] for domain_id in payload["completed_domains"]
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        optional_contract = self.commands.contracts(identity)

        optional_names = {
            str(domain.get("name", domain.get("id", "")))
            for domain in self.commands._latest_domains()
            if domain.get("unlock", {}).get("optional")
        }
        self.assertTrue(
            any(name and name in optional_contract.text for name in optional_names),
            optional_contract.text,
        )
        self.assertIn("总部委托｜", optional_contract.text)

    def test_contracts_can_open_named_unlocked_optional_domain(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        optional_domain = self.registry.find_domain("faction_archive")

        response = self.commands.contracts(identity, "faction_archive")

        self.assertIsNotNone(optional_domain)
        self.assertIn(
            f"总部委托｜{optional_domain.data['name']}", response.text
        )
        self.assertIn("普通难度", response.text)

    def test_contracts_default_to_an_unlocked_optional_domain_after_mainline_completion(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        latest_domains = self.commands._latest_domains()
        mainline_domains = [
            domain
            for domain in latest_domains
            if not domain.get("unlock", {}).get("optional")
        ]
        optional_domains = [
            domain
            for domain in latest_domains
            if domain.get("unlock", {}).get("optional")
        ]
        payload["completed_domains"] = [
            str(domain.get("id", "")) for domain in mainline_domains
        ]
        payload["completed_difficulties"] = {
            str(domain.get("id", "")): ["normal"]
            for domain in mainline_domains
        }
        payload["legacy_clues"] = []
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.contracts(identity)

        self.assertTrue(
            any(
                domain_available(payload, domain)
                and str(domain.get("name", "")) in response.text
                for domain in optional_domains
            ),
            response.text,
        )
        self.assertFalse(
            any(
                str(domain.get("name", "")) in response.text
                for domain in mainline_domains
            ),
            response.text,
        )

    def test_contracts_named_locked_mainline_domain_shows_prerequisite(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        locked_domain = self.registry.find_domain("hungry_ghost_city")

        response = self.commands.contracts(identity, "hungry_ghost_city")

        self.assertIsNotNone(locked_domain)
        self.assertIn("尚未解锁", response.text)
        self.assertIn("请先通关", response.text)

    def test_text_contract_commands_match_only_the_domain_unlocked_difficulties(self) -> None:
        from types import SimpleNamespace

        identity = self.identity("difficulty-player", "test2")
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["unlocked_difficulties"] = {"difficulty_fixture": ["hard"]}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )
        fixture_domain = SimpleNamespace(
            data={
                "id": "difficulty_fixture",
                "name": "难度测试委托",
                "chapter": 1,
                "unlock": {"optional": False},
                "supported_modes": ["solo", "party"],
                "difficulty_levels": {
                    "normal": {"unlocked_by_default": False},
                    "hard": {"unlocked_by_default": False},
                },
            },
            pack_id="difficulty_fixture",
            version="1.0.0",
        )

        with patch.object(self.registry, "find_domain", return_value=fixture_domain):
            response = self.commands.contracts(identity, "difficulty_fixture")

        self.assertIn("难度测试委托 团队 困难", response.text)
        self.assertNotIn("难度测试委托 团队 普通", response.text)
        self.assertNotIn("难度测试委托 单人 普通", response.text)

    def test_open_run_requires_difficulty_selection_before_creating_explicit_mode_run(self) -> None:
        solo_identity = self.identity("solo-player")
        self.commands.recruit(solo_identity)

        solo_prompt = self.commands.open_run(
            solo_identity, "七中学校 单人"
        )

        self.assertIn("选择七中学校单人委托难度", solo_prompt.text)
        self.assertIn("普通难度", solo_prompt.text)
        self.assertNotIn("团队个人结算资格", solo_prompt.text)
        self.assertIn("/鬼域 开局 七中学校 单人 普通", solo_prompt.text)
        self.assertIsNone(self.repository.get_active_run(solo_identity))

        party_leader = self.identity("party-leader", "group")
        self.commands.recruit(party_leader)

        party_prompt = self.commands.open_run(
            party_leader, "七中学校 团队"
        )

        self.assertIn("选择七中学校团队委托难度", party_prompt.text)
        self.assertIn("团队个人结算资格", party_prompt.text)
        self.assertIn("/鬼域 开局 七中学校 团队 普通", party_prompt.text)
        self.assertIsNone(self.repository.get_active_run(party_leader))

    def test_qq_recruit_button_is_accompanied_by_solo_difficulty_details(self) -> None:
        identity = Identity("test", "qq_official", "qq-player", "", "recruit-msg")

        response = self.commands.recruit(identity)

        self.assertIn("普通难度", response.text)
        self.assertNotIn("团队个人结算资格", response.text)
        self.assertEqual(len(response.buttons), 1)
        self.assertEqual(
            response.buttons[0].input_command,
            "/鬼域 开局 七中学校 单人 普通",
        )

    def test_text_only_difficulty_prompt_keeps_requested_level_in_mode_commands(self) -> None:
        identity = self.identity("party-player", "test2")
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["unlocked_difficulties"] = {"seven_school": ["normal", "hard"]}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        prompt = self.commands.open_run(identity, "七中学校 困难")

        self.assertIn("困难难度", prompt.text)
        self.assertIn("/鬼域 开局 七中学校 单人 困难", prompt.text)
        self.assertIn("/鬼域 开局 七中学校 团队 困难", prompt.text)
        self.assertNotIn("七中学校 单人 普通", prompt.text)
        self.assertIsNone(self.repository.get_active_run(identity))

    def test_memory_command_lists_personal_headquarters_event_choices(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["campaign_event_log"] = [
            {
                "date": "2026-12-03",
                "event_name": "聯絡員的臨時委託",
                "choice_label": "用魂晶请目击者复述细节",
                "outcome": "resolved",
                "receipt": "目击者补充了可信的现场描述。状态变化：魂晶 -1（当前 1）。",
            }
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.dispatch(identity, "记忆")

        self.assertIn("总部简报记忆簿", response.text)
        self.assertIn("用魂晶请目击者复述细节", response.text)
        self.assertIn("魂晶 -1（当前 1）", response.text)

    def test_astrbot_command_entry_forwards_memory_number_and_daily_skip(self) -> None:
        source = (ROOT / "main.py").read_text(encoding="utf-8")

        self.assertIn("async def daily_event(self, event: AstrMessageEvent, argument: str='')", source)
        self.assertIn("self._respond(event, '今日', argument)", source)
        self.assertIn("@ghost_domain.command('记忆')", source)
        self.assertIn("async def memory_book(self, event: AstrMessageEvent, record_number: str='')", source)
        self.assertIn("self._respond(event, '记忆', record_number)", source)

    def test_astrbot_recruit_command_forwards_recovery_argument(self) -> None:
        source = (ROOT / "main.py").read_text(encoding="utf-8")

        self.assertIn("@ghost_domain.command('开始')", source)
        self.assertIn(
            "async def recruit(self, event: AstrMessageEvent, argument: str='')",
            source,
        )
        self.assertIn("self._respond(event, '开始', argument)", source)

    def test_astrbot_rest_command_forwards_confirmation_argument(self) -> None:
        source = (ROOT / "main.py").read_text(encoding="utf-8")

        self.assertIn("@ghost_domain.command('休息')", source)
        self.assertIn(
            "async def rest(self, event: AstrMessageEvent, confirmation: str='')",
            source,
        )
        self.assertIn("self._respond(event, '休息', confirmation)", source)

    def test_party_members_only_see_their_own_headquarters_event_memories(self) -> None:
        leader = self.identity("leader", "test2")
        member = self.identity("member", "test2")
        self.commands.recruit(leader)
        self.commands.recruit(member)

        for identity, event_name in (
            (leader, "队长的简报"),
            (member, "队员的简报"),
        ):
            profile = self.repository.get_profile(identity)
            payload = dict(profile["payload"])
            payload["campaign_event_log"] = [
                {
                    "date": "2026-12-03",
                    "event_name": event_name,
                    "choice_label": f"处理{event_name}",
                    "outcome": "resolved",
                    "receipt": f"{event_name}的个人结算。",
                }
            ]
            with self.repository.transaction() as connection:
                self.repository.save_profile_payload_in(
                    connection, profile["profile_id"], payload
                )

        leader_memory = self.commands.dispatch(leader, "记忆")
        member_memory = self.commands.dispatch(member, "记忆")
        older_detail = self.commands.dispatch(leader, "记忆", "1")

        self.assertIn("队长的简报", leader_memory.text)
        self.assertNotIn("队员的简报", leader_memory.text)
        self.assertIn("队员的简报", member_memory.text)
        self.assertNotIn("队长的简报", member_memory.text)
        self.assertIn("队长的简报", older_detail.text)

    def test_save_shows_readable_long_term_relationship_values(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["npc_relations"] = {
            "seven_school:seven_school_survivor:v1": 57,
            "seven_school_survivor": 53,
            "hq_dispatcher": 55,
            "shelter_keeper": 54,
            "captain_ship:cao_yanhua:v1": 49,
            "captain_ship:qin_lao:v1": 50,
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.save(identity)

        self.assertIn("人物关系（戒备、观望、信任）", response.text)
        self.assertIn("曹延华：戒备（49/100；信任门槛 60）", response.text)
        self.assertIn("秦老：观望（50/100；信任门槛 60）", response.text)
        self.assertIn("留在教室的人：观望（57/100；信任门槛 60）", response.text)
        self.assertIn("总部联络员：信任（55/100；信任门槛 55）", response.text)
        self.assertIn("安置点值守者：观望（54/100；信任门槛 55）", response.text)
        self.assertNotIn("53/100", response.text)

    def test_save_does_not_expose_local_database_path(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)

        response = self.commands.save(identity)

        self.assertIn("存档保存在本地 SQLite", response.text)
        self.assertNotIn(str(self.repository.database_path), response.text)

    def test_case_detail_reports_actual_capped_relationship_delta(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["case_history"] = [
            {
                "domain_id": "seven_school",
                "domain_name": "七中学校",
                "outcome": "completed",
                "difficulty": "normal",
                "npc_relation_changes": [
                    {
                        "character_id": "seven_school_survivor",
                        "relation_id": "seven_school:seven_school_survivor:v1",
                        "amount": 2,
                        "requested_amount": 10,
                        "value_before": 98,
                        "value_after": 100,
                        "applied": True,
                    }
                ],
            }
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.cases(identity, "1")

        self.assertIn(
            "实际关系变化：留在教室的人 +2（98→100）",
            response.text,
        )
        self.assertNotIn("留在教室的人 +10", response.text)

    def test_mall_exit_recovery_restores_missed_clues_through_player_commands(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        domain = self.registry.get(
            "domains", "mall_headswap", "mall_headswap", "1.1.2"
        )
        run_profile = {
            **profile,
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
        }
        state = build_solo_run_state(run_profile, domain.data, self.registry, "normal")
        exit_index = next(
            index
            for index, node in enumerate(domain.data["nodes"])
            if node["id"] == "mall_fire_exit"
        )
        state["route"]["node_index"] = exit_index
        state["phase"] = "extraction"
        state["shared"].setdefault("counters", {})["clues_found"] = 0
        state["shared"]["clues_found"] = []
        state["players"][profile["profile_id"]]["discovered_rules"] = []
        with self.repository.transaction() as connection:
            run = self.repository.create_run_in(
                connection,
                identity,
                profile["profile_id"],
                "solo",
                "mall_headswap",
                "mall_headswap",
                "1.1.2",
                "active",
                state,
            )

        ordinary_clue = self.commands.investigate(self.identity(), "线索")
        missing_clue = self.commands.investigate(
            self.identity(), "investigation_mall_headswap_exit search_exit_debris"
        )
        recovered_rule = self.commands.investigate(
            self.identity(),
            "investigation_mall_headswap_exit reconstruct_headswap_rule",
        )
        active_run = self.repository.get_active_run(identity)
        missing_goals = missing_objectives(
            domain.data, active_run["state"], profile["profile_id"]
        )
        extraction = self.commands.extract(self.identity())
        settled_run = self.repository.run_snapshot(str(run["run_id"]))
        case = self.repository.get_profile(identity)["payload"]["case_history"][-1]

        self.assertIn("调查【消防通道】", ordinary_clue.text)
        self.assertIn("假发的衣料", missing_clue.text)
        self.assertIn("发现规律", recovered_rule.text)
        self.assertEqual(missing_goals, [])
        self.assertIn("撤离", extraction.text)
        self.assertEqual(settled_run["status"], "ended")
        self.assertEqual(case["outcome"], "completed")
        self.assertIn("alone_target", case["discovered_rules"])
        self.assertEqual(len(case["key_clues"]), 2)
        self.assertEqual(case["actions_taken"], 4)

    def test_hard_extra_encounter_starts_after_base_encounter_victory(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        profile = self.repository.get_profile(player)
        domain = self.registry.find_domain("hungry_ghost_city")
        run_profile = {
            **profile,
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
        }
        state = build_solo_run_state(
            run_profile, domain.data, self.registry, "hard"
        )
        street_index = next(
            index
            for index, node in enumerate(domain.data["nodes"])
            if node["id"] == "city_street"
        )
        state["route"]["node_index"] = street_index - 1
        run = {
            "domain_id": str(domain.data["id"]),
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
            "leader_profile_id": profile["profile_id"],
        }

        ok, _message = self.solo._forward(state, run)

        self.assertTrue(ok)
        self.assertEqual(state["battle"]["encounter_id"], "city_baby")
        self.assertEqual(
            [item["encounter_id"] for item in state["pending_encounters"]],
            ["city_baby_hard"],
        )
        for enemy in state["ghost_units"]:
            if enemy.get("side") == "enemy":
                enemy["hp"] = 0
        state["battle"]["status"] = "active"

        self.solo.engine._advance(state)

        self.assertEqual(state["phase"], "battle")
        self.assertEqual(state["battle"]["encounter_id"], "city_baby_hard")
        self.assertEqual(state["pending_encounters"], [])

    def test_mall_exit_recovery_uses_command_flow_from_no_prior_clues(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        domain = self.registry.get(
            "domains", "mall_headswap", "mall_headswap", "1.1.2"
        )
        run_profile = {
            **profile,
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
        }
        state = build_solo_run_state(run_profile, domain.data, self.registry, "normal")
        exit_index = next(
            index
            for index, node in enumerate(domain.data["nodes"])
            if node["id"] == "mall_fire_exit"
        )
        state["route"]["node_index"] = exit_index
        state["phase"] = "extraction"
        state["shared"].setdefault("counters", {})["clues_found"] = 0
        state["shared"]["clues_found"] = []
        state["players"][profile["profile_id"]]["discovered_rules"] = []
        with self.repository.transaction() as connection:
            self.repository.create_run_in(
                connection,
                identity,
                profile["profile_id"],
                "solo",
                "mall_headswap",
                "mall_headswap",
                "1.1.2",
                "active",
                state,
            )

        first = self.commands.investigate(self.identity(), "线索")
        second = self.commands.investigate(
            self.identity(), "investigation_mall_headswap_exit search_exit_debris"
        )
        third = self.commands.investigate(
            self.identity(),
            "investigation_mall_headswap_exit reconstruct_headswap_rule",
        )
        settled = self.commands.extract(self.identity())

        self.assertIn("调查【消防通道】", first.text)
        self.assertIn("假发的衣料", second.text)
        self.assertIn("发现规律", third.text)
        self.assertIn("撤离", settled.text)
        case = self.repository.get_profile(identity)["payload"]["case_history"][-1]
        self.assertEqual(case["outcome"], "completed")
        self.assertIn("alone_target", case["discovered_rules"])
        self.assertEqual(len(case["key_clues"]), 2)

    def test_party_hard_extra_encounter_starts_after_base_encounter_victory(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        domain = self.registry.find_domain("hungry_ghost_city")
        profiles = []
        for identity in (leader, member):
            profile = self.repository.get_profile(identity)
            profile["pack_id"] = domain.pack_id
            profile["pack_version"] = domain.version
            profiles.append(profile)
        state = build_party_run_state(
            profiles,
            domain.data,
            self.registry,
            profiles[0]["profile_id"],
            difficulty="hard",
        )
        street_index = next(
            index
            for index, node in enumerate(domain.data["nodes"])
            if node["id"] == "city_street"
        )
        state["route"]["node_index"] = street_index - 1
        run = {
            "domain_id": str(domain.data["id"]),
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
            "leader_profile_id": profiles[0]["profile_id"],
        }

        ok, _message = self.party._forward(
            state, run, str(profiles[0]["profile_id"])
        )

        self.assertTrue(ok)
        self.assertEqual(state["battle"]["encounter_id"], "city_baby")
        self.assertEqual(
            [item["encounter_id"] for item in state["pending_encounters"]],
            ["city_baby_hard"],
        )
        for enemy in state["ghost_units"]:
            if enemy.get("side") == "enemy":
                enemy["hp"] = 0
        state["battle"]["status"] = "active"

        self.party.engine._advance(state)

        self.assertEqual(state["phase"], "battle")
        self.assertEqual(state["battle"]["encounter_id"], "city_baby_hard")
        self.assertEqual(state["pending_encounters"], [])

    def test_solo_hard_extra_encounters_chain_for_every_other_domain(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        profile = self.repository.get_profile(player)

        for domain_id in ("huanggang_village", "kaisa_hotel", "wang_mansion"):
            with self.subTest(domain_id=domain_id):
                domain = self.registry.find_domain(domain_id)
                extra_encounters = domain.data["difficulty_variants"]["hard"][
                    "extra_encounters"
                ]
                self.assertTrue(extra_encounters)
                for extra in extra_encounters:
                    location_id = str(extra["location_ref"])
                    location_index = next(
                        index
                        for index, node in enumerate(domain.data["nodes"])
                        if node["id"] == location_id
                    )
                    state = build_solo_run_state(
                        {
                            **profile,
                            "pack_id": domain.pack_id,
                            "pack_version": domain.version,
                        },
                        domain.data,
                        self.registry,
                        "hard",
                    )
                    state["route"]["node_index"] = location_index - 1
                    run = {
                        "domain_id": domain_id,
                        "pack_id": domain.pack_id,
                        "pack_version": domain.version,
                        "leader_profile_id": profile["profile_id"],
                    }

                    ok, message = self.solo._forward(state, run)

                    self.assertTrue(ok, message)
                    self.assertIn(
                        extra["id"],
                        [item["encounter_id"] for item in state["pending_encounters"]],
                    )
                    for enemy in state["ghost_units"]:
                        if enemy.get("side") == "enemy":
                            enemy["hp"] = 0
                    self.solo.engine._advance(state)
                    self.assertEqual(state["battle"]["encounter_id"], extra["id"])

    def test_huanggang_normal_coffin_encounter_reserves_headless_shadow_for_hard(self) -> None:
        domain = self.registry.find_domain("huanggang_village")
        normal_encounter = next(
            item for item in domain.data["encounters"]
            if item["id"] == "village_coffin"
        )
        hard_extra = next(
            item for item in domain.data["difficulty_variants"]["hard"]["extra_encounters"]
            if item["id"] == "village_coffin_hard"
        )

        self.assertEqual(
            [item["ghost_ref"] for item in normal_encounter["enemy_refs"]],
            ["ghost_coffin"],
        )
        self.assertEqual(
            {item["ghost_ref"] for item in hard_extra["enemy_refs"]},
            {"ghost_coffin", "headless_shadow"},
        )

    def test_party_hard_extra_encounters_chain_for_every_other_domain(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        identities = (leader, member)

        for domain_id in ("huanggang_village", "kaisa_hotel", "wang_mansion"):
            with self.subTest(domain_id=domain_id):
                domain = self.registry.find_domain(domain_id)
                extra_encounters = domain.data["difficulty_variants"]["hard"][
                    "extra_encounters"
                ]
                self.assertTrue(extra_encounters)
                profiles = []
                for identity in identities:
                    profiles.append(
                        {
                            **self.repository.get_profile(identity),
                            "pack_id": domain.pack_id,
                            "pack_version": domain.version,
                        }
                    )
                for extra in extra_encounters:
                    location_id = str(extra["location_ref"])
                    location_index = next(
                        index
                        for index, node in enumerate(domain.data["nodes"])
                        if node["id"] == location_id
                    )
                    state = build_party_run_state(
                        profiles,
                        domain.data,
                        self.registry,
                        str(profiles[0]["profile_id"]),
                        difficulty="hard",
                    )
                    state["route"]["node_index"] = location_index - 1
                    run = {
                        "domain_id": domain_id,
                        "pack_id": domain.pack_id,
                        "pack_version": domain.version,
                        "leader_profile_id": profiles[0]["profile_id"],
                    }

                    ok, message = self.party._forward(
                        state, run, str(profiles[0]["profile_id"])
                    )

                    self.assertTrue(ok, message)
                    self.assertIn(
                        extra["id"],
                        [item["encounter_id"] for item in state["pending_encounters"]],
                    )
                    for enemy in state["ghost_units"]:
                        if enemy.get("side") == "enemy":
                            enemy["hp"] = 0
                    self.party.engine._advance(state)
                    self.assertEqual(state["battle"]["encounter_id"], extra["id"])

    def test_deadlocked_ghost_state_survives_history_restore_into_solo_run(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        profile = self.repository.get_profile(player)
        profile_id = profile["profile_id"]
        ghost_id = profile["payload"]["starter_ghost_id"]
        domain = self.registry.find_domain("seven_school")
        state = {
            "schema_version": 2,
            "phase": "dead",
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
            "domain_id": "seven_school",
            "difficulty": "normal",
            "players": {profile_id: {"hp": 0, "alive": False}},
            "ghost_units": [
                {
                    "side": "friendly",
                    "owner_profile_id": profile_id,
                    "ghost_id": ghost_id,
                    "recovery": 0,
                    "deadlocked": True,
                    "recovery_frozen": True,
                }
            ],
        }
        with self.repository.transaction() as connection:
            historical_run = self.repository.create_run_in(
                connection,
                player,
                profile_id,
                "solo",
                "seven_school",
                domain.pack_id,
                domain.version,
                "ended",
                state,
            )
            connection.execute(
                "UPDATE run_members SET is_active = 0 WHERE run_id = ?",
                (historical_run["run_id"],),
            )

        self.commands.open_run(self.identity(), "七中学校 单人 普通")

        new_run = self.repository.get_active_run(player)
        new_ghost = next(
            unit
            for unit in new_run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
        )
        self.assertTrue(new_ghost["deadlocked"])
        self.assertTrue(new_ghost["recovery_frozen"])
        self.assertEqual(new_ghost["recovery"], 0)
        self.assertIn(ghost_id, self.repository.get_profile(player)["payload"]["deadlocked_ghost_ids"])

    def test_repository_persists_deadlocked_ghost_on_accepted_action(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        run = self.repository.get_active_run(player)
        ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
        )
        ghost["deadlocked"] = True
        ghost["recovery_frozen"] = True
        ghost["recovery"] = 0
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], run["state"]
            )

        self.commands.daily_event(self.identity(), "跳过")

        profile = self.repository.get_profile(player)
        self.assertIn(ghost["ghost_id"], profile["payload"]["deadlocked_ghost_ids"])

    def test_team_run_restores_deadlocked_ghosts_per_profile(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        leader_profile = self.repository.get_profile(leader)
        deadlocked_id = str(leader_profile["payload"]["starter_ghost_id"])
        leader_payload = dict(leader_profile["payload"])
        leader_payload["deadlocked_ghost_ids"] = [deadlocked_id]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, leader_profile["profile_id"], leader_payload
            )
        lobby = self.commands.open_run(
            leader, "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)

        run = self.repository.get_active_run(leader)
        leader_id = leader_profile["profile_id"]
        member_id = self.repository.get_profile(member)["profile_id"]
        leader_ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("owner_profile_id") == leader_id
        )
        member_ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("owner_profile_id") == member_id
        )

        self.assertTrue(leader_ghost["deadlocked"])
        self.assertFalse(member_ghost["deadlocked"])

    def test_save_lists_permanently_deadlocked_ghosts(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        profile = self.repository.get_profile(player)
        payload = dict(profile["payload"])
        ghost_id = str(payload["starter_ghost_id"])
        payload["deadlocked_ghost_ids"] = [ghost_id]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.save(player)

        self.assertIn("永久死机驭鬼", response.text)
        self.assertIn(self.commands._ghost_name(ghost_id), response.text)

    def test_solo_ghost_recovery_persists_across_run_creation(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        opened = self.commands.open_run(
            self.identity(), "七中学校 单人 普通"
        )
        self.assertIn("七中学校单人副本已建立", opened.text)

        run = self.repository.get_active_run(player)
        state = run["state"]
        ghost = next(unit for unit in state["ghost_units"] if unit["side"] == "friendly")
        ghost_id = ghost["ghost_id"]
        ghost["recovery"] = 34
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        self.commands.forward(self.identity())

        migrated_profile = self.repository.get_profile(player)
        self.assertEqual(migrated_profile["payload"]["ghost_recovery"][ghost_id], 34)
        domain = self.registry.get("domains", "seven_school", "seven_school", "1.3.0")
        run_profile = {
            **migrated_profile,
            "pack_id": domain.pack_id,
            "pack_version": domain.version,
        }
        next_run_state = build_solo_run_state(
            run_profile, domain.data, self.registry, "normal"
        )
        next_run_ghost = next(
            unit
            for unit in next_run_state["ghost_units"]
            if unit["side"] == "friendly"
        )
        self.assertEqual(next_run_ghost["recovery"], 34)

    def test_solo_backtrack_recovers_from_incomplete_extraction_without_repeating_battle(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        run = self.repository.get_active_run(player)
        state = run["state"]
        state["phase"] = "extraction"
        state["route"]["node_index"] = 3
        state["battle"] = {
            "encounter_id": "classroom_knocker",
            "status": "victory",
        }
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        self.commands.backtrack(self.identity())
        self.commands.backtrack(self.identity())
        self.commands.forward(self.identity())

        recovered = self.repository.get_active_run(player)["state"]
        self.assertEqual(recovered["phase"], "explore")
        self.assertEqual(recovered["route"]["node_index"], 2)
        self.assertEqual(recovered["shared"]["resolved_encounters"], ["classroom_knocker"])
        self.assertFalse(any(unit.get("side") == "enemy" for unit in recovered["ghost_units"]))

    def test_party_captain_can_backtrack_from_extraction(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(self.identity("leader", "group"), "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        state["phase"] = "extraction"
        state["route"]["node_index"] = 3
        leader_profile_id = str(run["leader_profile_id"])
        leader_actions_before = int(
            state["players"][leader_profile_id].get("actions_taken", 0)
        )
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        response = self.commands.backtrack(self.identity("leader", "group"))

        recovered = self.repository.get_active_run(self.identity("leader", "group"))["state"]
        self.assertIn("返回到", response.text)
        self.assertEqual(recovered["phase"], "explore")
        self.assertEqual(recovered["route"]["node_index"], 2)
        self.assertEqual(
            recovered["players"][leader_profile_id]["actions_taken"],
            leader_actions_before + 1,
        )
        next_explorer = current_explorer(recovered)
        self.assertNotEqual(next_explorer, leader_profile_id)

    def test_new_solo_run_restores_recovery_from_legacy_run_history(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        profile = self.repository.get_profile(player)
        profile_payload = dict(profile["payload"])
        ghost_id = str(profile_payload["starter_ghost_id"])
        profile_payload["ghost_recovery"] = {ghost_id: 0}
        state = {
            "ghost_units": [
                {
                    "side": "friendly",
                    "owner_profile_id": profile["profile_id"],
                    "ghost_id": ghost_id,
                    "recovery": 34,
                }
            ],
            "players": {},
        }
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], profile_payload
            )
            historical_run = self.repository.create_run_in(
                connection,
                player,
                profile["profile_id"],
                "solo",
                "seven_school",
                "seven_school",
                "1.3.0",
                "ended",
                state,
            )
            connection.execute(
                "UPDATE run_members SET is_active = 0 WHERE run_id = ?",
                (historical_run["run_id"],),
            )

        opened = self.commands.open_run(
            self.identity(), "七中学校 单人 普通"
        )

        self.assertIn("七中学校单人副本已建立", opened.text)
        new_run = self.repository.get_active_run(player)
        ghost = next(
            unit for unit in new_run["state"]["ghost_units"] if unit["side"] == "friendly"
        )
        self.assertEqual(ghost["recovery"], 34)
        self.assertEqual(
            self.repository.get_profile(player)["payload"]["ghost_recovery"][
                ghost_id
            ],
            34,
        )

    def test_confirmed_solo_abandon_is_logged_and_replayed(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        run = self.repository.get_active_run(self.identity(user_id="p1"))

        response = self.commands.abandon(
            self.identity(), f"确认 {run['invite_code']}"
        )

        self.assertIn("已放弃本局", response.text)
        abandoned_run = self.repository.run_snapshot(run["run_id"])
        self.assertEqual(abandoned_run["status"], "abandoned")
        self.assertEqual(
            [entry["action"]["type"] for entry in abandoned_run["state"]["action_log"]],
            ["confirm_abandon_solo"],
        )
        replay = replay_run(
            self.repository.database_path,
            run["run_id"],
            ROOT / "content" / "packs",
        )
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["replayed_actions"], 1)

    def test_replay_rejects_solo_abandon_missing_from_action_log(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        event_view = self.commands.daily_event(self.identity())
        choice_id = event_view.buttons[0].data["cmd"].split()[2]
        self.commands.daily_event(self.identity(), choice_id)
        run = self.repository.get_active_run(self.identity(user_id="p1"))
        self.commands.abandon(self.identity(), f"确认 {run['invite_code']}")
        abandoned_run = self.repository.run_snapshot(run["run_id"])
        state_without_abandon = dict(abandoned_run["state"])
        state_without_abandon["action_log"] = state_without_abandon["action_log"][:-1]
        state_without_abandon["action_log_sequence"] -= 1
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection,
                run["run_id"],
                abandoned_run["version"],
                state_without_abandon,
            )

        replay = replay_run(
            self.repository.database_path,
            run["run_id"],
            ROOT / "content" / "packs",
        )

        self.assertFalse(replay["ok"])
        self.assertIn("final run status did not match", replay["reason"])

    def test_solo_commands_cover_event_investigation_and_case_path(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        opened = self.commands.open_run(self.identity(), "七中学校 单人 普通")
        self.assertIn("普通难度", opened.text)
        self.assertIn("/鬼域 今日", [button.data["cmd"] for button in opened.buttons])

        event_view = self.commands.daily_event(self.identity())
        self.assertTrue(event_view.buttons)
        choice_command = event_view.buttons[0].data["cmd"].split()
        self.assertEqual(choice_command[:2], ["/鬼域", "事件"])
        event_sender = self.identity()
        applied = self.commands.daily_event(event_sender, choice_command[2])
        self.assertIn("今日行动已使用 1 次", applied.text)
        event_receipt = self.repository.get_profile(event_sender)["payload"][
            "campaign_event_log"
        ][-1]["receipt"]
        self.assertIn("今日行动已使用 1 次", event_receipt)
        self.assertIn("今日行动", event_receipt)
        duplicate_event = self.commands.daily_event(event_sender, choice_command[2])
        self.assertIn("已处理，未重复结算", duplicate_event.text)
        before_forward = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]["daily"]["used"]
        self.commands.forward(self.identity())
        at_corridor = self.commands.investigate(self.identity())
        self.assertGreaterEqual(len(at_corridor.buttons), 2)
        investigation_command = next(
            button.data["cmd"]
            for button in at_corridor.buttons
            if "湿脚印" not in button.label
            and button.data["cmd"].startswith("/鬼域 调查 ")
            and button.data["cmd"].split()[2] != "线索"
        )
        parts = investigation_command.split()
        completed = self.commands.investigate(self.identity(), " ".join(parts[2:]))
        self.assertIn("脚印", completed.text)
        used_after = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]["daily"]["used"]
        self.assertEqual(used_after, before_forward + 2)
        duplicate = self.commands.investigate(self.identity(), " ".join(parts[2:]))
        self.assertIn("已经完成", duplicate.text)
        self.assertEqual(
            self.repository.get_profile(self.identity(user_id="p1"))["payload"][
                "daily"
            ]["used"],
            used_after,
        )
        run = self.repository.get_active_run(self.identity(user_id="p1"))
        actions = [entry["action"]["type"] for entry in run["state"]["action_log"]]
        profile_id = self.repository.get_profile(self.identity(user_id="p1"))[
            "profile_id"
        ]
        self.assertEqual(
            run["state"]["players"][profile_id]["actions_taken"], used_after
        )
        self.assertIn("daily_event_choice", actions)
        self.assertIn("forward", actions)
        self.assertIn("investigate_approach", actions)
        self.assertEqual(
            run["state"]["action_log"][0]["engine_version"],
            REPLAY_ENGINE_VERSION,
        )
        self.assertEqual(
            [entry["sequence"] for entry in run["state"]["action_log"]],
            list(range(1, len(actions) + 1)),
        )
        original_daily_date = daily_module.date
        replay = replay_run(
            self.repository.database_path, run["run_id"], ROOT / "content" / "packs"
        )
        self.assertTrue(replay["ok"], replay)
        self.assertIs(daily_module.date, original_daily_date)
        run["state"]["action_log"][0]["engine_version"] = "old-dev-build"
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], run["state"]
            )
        incompatible = replay_run(
            self.repository.database_path, run["run_id"], ROOT / "content" / "packs"
        )
        self.assertFalse(incompatible["ok"])
        self.assertIn("engine version is incompatible", incompatible["reason"])

    def test_solo_open_run_shows_prior_case_clue_for_current_goal(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["case_history"] = [
            {
                "domain_id": "seven_school",
                "domain_name": "七中学校",
                "discovered_rules": ["three_knocks"],
                "key_clues": ["旧案记下了第三次敲门前的短暂停顿。"],
            }
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.open_run(
            self.identity(), "七中学校 单人 普通"
        )

        self.assertIn("旧案记下了第三次敲门前的短暂停顿。", response.text)
        self.assertIn("不会自动完成本局目标", response.text)

    def test_party_start_shows_shared_case_clues_without_disclosing_solo_history(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        leader_profile = self.repository.get_profile(leader)
        leader_payload = dict(leader_profile["payload"])
        leader_payload["case_history"] = [
            {
                "domain_id": "seven_school",
                "domain_name": "七中学校",
                "discovered_rules": ["three_knocks"],
                "key_clues": ["队长旧案线索。"],
                "party_members": ["leader", "member"],
            }
        ]
        member_profile = self.repository.get_profile(member)
        member_payload = dict(member_profile["payload"])
        member_payload["case_history"] = [
            {
                "domain_id": "seven_school",
                "domain_name": "七中学校",
                "discovered_rules": ["three_knocks"],
                "key_clues": ["队员私人单人旧案。"],
                "party_members": ["member"],
            }
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, leader_profile["profile_id"], leader_payload
            )
            self.repository.save_profile_payload_in(
                connection, member_profile["profile_id"], member_payload
            )
        lobby = self.commands.open_run(
            leader, "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)

        started = self.party.start(leader)

        self.assertTrue(started.ok)
        self.assertIn("队长旧案线索。", started.message)
        self.assertNotIn("队员私人单人旧案。", started.message)
        self.assertIn("不会自动完成本局目标", started.message)

    def test_daily_event_skip_command_does_not_consume_action(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        preview = self.commands.daily_event(self.identity())
        skip_button = next(
            button for button in preview.buttons if "跳过简报" in button.label
        )
        profile_before = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]
        used_before = int(profile_before["daily"]["used"])

        response = self.commands.daily_event(self.identity(), "跳过")

        self.assertIn("没有消耗行动", response.text)
        profile_after = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]
        self.assertEqual(profile_after["daily"]["used"], used_before)
        self.assertTrue(profile_after["daily_event_state"]["resolved"])
        self.assertEqual(
            profile_after["campaign_event_log"][-1]["choice_id"], "skip"
        )
        self.assertIn(
            "没有消耗行动",
            profile_after["campaign_event_log"][-1]["receipt"],
        )
        self.assertIn("今日行动", profile_after["campaign_event_log"][-1]["receipt"])
        memory_view = self.commands.dispatch(
            self.identity(user_id="p1"), "记忆"
        )
        self.assertIn("已跳过", memory_view.text)
        active_run = self.repository.get_active_run(self.identity(user_id="p1"))
        self.assertIn(
            "daily_event_skip",
            [entry["action"]["type"] for entry in active_run["state"]["action_log"]],
        )
        self.assertEqual(skip_button.data["cmd"], "/鬼域 今日 跳过")

    def test_long_run_replay_uses_a_recent_checkpoint(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        event_view = self.commands.daily_event(self.identity())
        choice_label = event_view.buttons[0].data["cmd"].split(maxsplit=2)[2]
        self.commands.daily_event(self.identity(), choice_label)
        profile_after_event = self.repository.get_profile(player)["payload"]
        event_record = profile_after_event["campaign_event_log"][-1]
        self.assertEqual(event_record["choice_label"], choice_label)
        event = self.registry.get(
            "events",
            event_record["event_id"],
            event_record["pack_id"],
            event_record["pack_version"],
        )
        self.assertIsNotNone(event)
        self.assertIn(
            event_record["choice_id"],
            {str(choice["id"]) for choice in event.data.get("choices", [])},
        )

        run = self.repository.get_active_run(player)
        state = run["state"]
        state["action_log_sequence"] = 2000
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        self.commands.forward(self.identity())

        checkpointed_run = self.repository.get_active_run(player)
        checkpointed_state = checkpointed_run["state"]
        self.assertEqual(checkpointed_state["replay_checkpoint_sequence"], 2000)
        self.assertEqual(
            [entry["sequence"] for entry in checkpointed_state["action_log"]],
            [2001],
        )
        replay = replay_run(
            self.repository.database_path,
            checkpointed_run["run_id"],
            ROOT / "content" / "packs",
        )
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["replayed_actions"], 1)

    def test_concurrent_duplicate_event_only_settles_once(self) -> None:
        player = self.identity()
        self.commands.recruit(player)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        event_view = self.commands.daily_event(self.identity())
        choice_id = event_view.buttons[0].data["cmd"].split()[2]
        concurrent_identity = Identity(
            "test", "aiocqhttp", "p1", "", "same-concurrent-message"
        )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(
                    lambda _index: self.commands.daily_event(
                        concurrent_identity, choice_id
                    ),
                    range(2),
                )
            )

        self.assertEqual(
            self.repository.get_profile(player)["payload"]["daily"]["used"], 1
        )
        self.assertEqual(
            len(
                self.repository.get_profile(player)["payload"][
                    "campaign_event_log"
                ]
            ),
            1,
        )
        self.assertTrue(
            any("未重复结算" in response.text for response in responses)
        )

    def test_daily_event_can_be_skipped_without_spending_action(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        event_view = self.commands.daily_event(self.identity())
        self.assertIn(
            "/鬼域 今日 跳过",
            [button.data["cmd"] for button in event_view.buttons],
        )
        profile_before = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]
        actions_before = int(profile_before["daily"]["used"])

        response = self.commands.daily_event(self.identity(), "跳过")

        self.assertIn("没有消耗行动", response.text)
        profile_after = self.repository.get_profile(self.identity(user_id="p1"))[
            "payload"
        ]
        self.assertEqual(profile_after["daily"]["used"], actions_before)
        self.assertTrue(profile_after["daily_event_state"]["resolved"])
        self.assertEqual(profile_after["daily_event_state"]["choice_id"], "skip")
        repeated = self.commands.daily_event(self.identity(), "跳过")
        self.assertIn("已经处理", repeated.text)

    def test_solo_extraction_offers_rest_when_actions_are_spent(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")
        profile = self.repository.get_profile(self.identity(user_id="p1"))
        payload = dict(profile["payload"])
        payload["daily"] = {"date": today(payload), "used": action_cap(1)}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )
        run = self.repository.get_active_run(self.identity(user_id="p1"))
        state = run["state"]
        state["phase"] = "extraction"
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        response = self.solo.response_after_action(
            self.identity(user_id="p1"), "到达撤离点"
        )

        self.assertIn("今日行动已用尽", response.text)
        self.assertIn("/鬼域 休息", [button.data["cmd"] for button in response.buttons])

    def test_team_event_is_personal_and_investigation_is_shared(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))

        campaign_version = max(
            (
                version
                for pack_id, version in self.registry.manifests
                if pack_id == "campaign"
            ),
            key=self.registry._version_key,
        )
        for user_id, event_id in (
            ("leader", "quiet_chapel"),
            ("member", "medical_supply"),
        ):
            identity = self.identity(user_id, "group")
            profile = self.repository.get_profile(identity)
            payload = dict(profile["payload"])
            payload["game_date_override"] = "2026-12-11"
            payload["daily_event_state"] = {
                "date": today(payload),
                "event_id": event_id,
                "pack_id": "campaign",
                "pack_version": campaign_version,
                "resolved": False,
            }
            with self.repository.transaction() as connection:
                self.repository.save_profile_payload_in(
                    connection, profile["profile_id"], payload
                )

        leader_event = self.commands.daily_event(self.identity("leader", "group"))
        member_event = self.commands.daily_event(self.identity("member", "group"))
        self.assertTrue(leader_event.buttons)
        self.assertTrue(member_event.buttons)
        leader_choice = next(
            button.data["cmd"].split(maxsplit=2)[2]
            for button in leader_event.buttons
            if button.data["cmd"].startswith("/鬼域 事件 ")
        )
        member_choices = [
            button.data["cmd"].split(maxsplit=2)[2]
            for button in member_event.buttons
            if button.data["cmd"].startswith("/鬼域 事件 ")
        ]
        member_choice = next(
            (choice for choice in member_choices if choice != leader_choice),
            member_choices[0],
        )
        self.commands.daily_event(self.identity("leader", "group"), leader_choice)
        self.commands.daily_event(self.identity("member", "group"), member_choice)

        leader_profile = self.repository.get_profile(self.identity("leader", "group"))[
            "payload"
        ]
        member_profile = self.repository.get_profile(self.identity("member", "group"))[
            "payload"
        ]
        self.assertEqual(leader_profile["daily"]["used"], 1)
        self.assertEqual(member_profile["daily"]["used"], 1)
        self.assertNotEqual(leader_profile["daily_event_state"]["event_id"], "")
        self.assertNotEqual(member_profile["daily_event_state"]["event_id"], "")
        for event_profile, selected_label in (
            (leader_profile, leader_choice),
            (member_profile, member_choice),
        ):
            record = event_profile["campaign_event_log"][-1]
            event = self.registry.get(
                "events",
                record["event_id"],
                record["pack_id"],
                record["pack_version"],
            )
            self.assertIsNotNone(event)
            self.assertIn(
                record["choice_id"],
                {str(choice["id"]) for choice in event.data.get("choices", [])},
            )
            self.assertEqual(record["choice_label"], selected_label)
        self.assertIn(
            "今日行动已使用 1 次",
            leader_profile["campaign_event_log"][-1]["receipt"],
        )
        self.assertIn(
            "今日行动已使用 1 次",
            member_profile["campaign_event_log"][-1]["receipt"],
        )
        leader_memories = self.commands.dispatch(
            self.identity("leader", "group"), "记忆"
        )
        member_memories = self.commands.dispatch(
            self.identity("member", "group"), "记忆"
        )
        self.assertNotIn(
            leader_profile["campaign_event_log"][-1]["choice_label"],
            member_memories.text,
        )
        self.assertIn(
            member_profile["campaign_event_log"][-1]["choice_label"],
            member_memories.text,
        )

        run_state = self.repository.get_active_run(self.identity("leader", "group"))[
            "state"
        ]
        first_explorer = current_explorer(run_state)
        first_user = run_state["players"][first_explorer]["user_id"]
        self.commands.forward(self.identity(first_user, "group"))
        run_state = self.repository.get_active_run(self.identity("leader", "group"))[
            "state"
        ]
        second_explorer = current_explorer(run_state)
        second_user = run_state["players"][second_explorer]["user_id"]
        investigation = self.commands.investigate(self.identity(second_user, "group"))
        choice_command = next(
            button.data["cmd"]
            for button in investigation.buttons
            if button.data["cmd"].startswith("/鬼域 调查 ")
            and button.data["cmd"].split()[2] != "线索"
        )
        result = self.commands.investigate(
            self.identity(second_user, "group"), " ".join(choice_command.split()[2:])
        )
        self.assertIn("脚印", result.text)
        team_run = self.repository.get_active_run(self.identity("leader", "group"))
        self.assertEqual(len(team_run["state"]["shared"]["investigation_choices"]), 1)
        replay = replay_run(
            self.repository.database_path,
            team_run["run_id"],
            ROOT / "content" / "packs",
        )
        self.assertTrue(replay["ok"], replay)

    def test_team_event_skip_receipt_is_personal_and_preserves_action_status(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            leader, "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)

        preview = self.commands.daily_event(member)
        self.assertIn(
            "/鬼域 今日 跳过",
            [button.data["cmd"] for button in preview.buttons],
        )
        member_before = self.repository.get_profile(member)["payload"]
        used_before = int(member_before["daily"]["used"])
        leader_before = self.repository.get_profile(leader)["payload"]
        leader_log_before = list(leader_before.get("campaign_event_log", []))

        response = self.commands.daily_event(member, "跳过")

        member_after = self.repository.get_profile(member)["payload"]
        self.assertIn("没有消耗行动", response.text)
        self.assertEqual(member_after["daily"]["used"], used_before)
        self.assertEqual(member_after["campaign_event_log"][-1]["outcome"], "skipped")
        self.assertIn(
            "没有消耗行动",
            member_after["campaign_event_log"][-1]["receipt"],
        )
        self.assertIn(
            "今日行动",
            member_after["campaign_event_log"][-1]["receipt"],
        )
        self.assertEqual(
            self.repository.get_profile(leader)["payload"]["campaign_event_log"],
            leader_log_before,
        )

    def test_dead_team_member_cannot_preview_personal_event(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        run = self.repository.get_active_run(self.identity("leader", "group"))
        leader_profile = self.repository.get_profile(leader)
        leader_profile_id = str(leader_profile["profile_id"])
        state = run["state"]
        state["players"][leader_profile_id]["hp"] = 0
        state["players"][leader_profile_id]["alive"] = False
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        response = self.commands.daily_event(self.identity("leader", "group"))

        self.assertIn("你已倒下", response.text)
        action_response = self.party.response_after_action(
            self.identity("leader", "group"), "操作完成"
        )
        self.assertNotIn(
            "/鬼域 今日",
            [button.data.get("cmd") for button in action_response.buttons],
        )
        self.assertFalse(response.buttons)
        stored = self.repository.get_profile(leader)["payload"]
        self.assertEqual(stored["daily_event_state"], {})

    def test_case_list_includes_current_mainline_progress(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["completed_domains"] = ["seven_school"]
        payload["case_history"] = [
            {"domain_name": "七中学校", "outcome": "completed"}
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )
        mainline_count = sum(
            not domain.get("unlock", {}).get("optional")
            for domain in self.commands._latest_domains()
        )

        response = self.commands.cases(identity)

        self.assertIn(f"主线进度：1/{mainline_count}", response.text)
        self.assertIn("下一章：", response.text)

    def test_case_detail_displays_ending_and_epilogue(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["case_history"] = [
            {
                "domain_name": "支线副本",
                "outcome": "completed",
                "difficulty": "normal",
                "epilogue": {"title": "归来的信", "text": "信终于送达。"},
            },
            {
                "domain_name": "主线副本",
                "outcome": "completed",
                "difficulty": "normal",
                "ending": {"title": "最后的约定", "text": "队伍守住了出口。"},
            },
        ]
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        mainline = self.commands.cases(identity, "1")
        optional = self.commands.cases(identity, "2")

        self.assertIn("主线结局：最后的约定", mainline.text)
        self.assertIn("队伍守住了出口。", mainline.text)
        self.assertIn("可选尾声：归来的信", optional.text)
        self.assertIn("信终于送达。", optional.text)

    def test_clue_book_groups_rules_and_clues_by_case(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["case_history"] = [
            {
                "domain_id": "seven_school",
                "domain_name": "七中学校",
                "game_date": "2026-12-03",
                "discovered_rules": ["three_knocks"],
                "countered_rules": ["three_knocks"],
                "key_clues": ["门后传来三次敲击声。"],
                "story_flags": {},
            }
        ]
        payload["discovered_rules"] = []
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.clue_book(identity)

        self.assertIn("七中学校", response.text)
        self.assertIn("规律：", response.text)
        self.assertIn("已成功反制：", response.text)
        self.assertIn("门后传来三次敲击声。", response.text)

    def test_no_available_event_state_is_saved_for_the_day(self) -> None:
        identity = self.identity()
        self.commands.recruit(identity)
        self.commands.open_run(self.identity(), "七中学校 单人 普通")

        def resolve_no_event(payload, _registry, _profile_id):
            payload["daily_event_state"] = {
                "date": today(payload),
                "event_id": "",
                "resolved": True,
                "no_event": True,
            }
            return None

        with patch(
            "astrbot_plugin_ghost_domain.handlers.commands.ensure_daily_event",
            side_effect=resolve_no_event,
        ):
            response = self.commands.daily_event(identity)

        self.assertIn("没有可用简报", response.text)
        stored = self.repository.get_profile(identity)["payload"]
        self.assertTrue(stored["daily_event_state"]["no_event"])

    def test_lobby_member_who_leaves_is_not_added_to_case_history(self) -> None:
        leader = self.identity("leader", "group")
        departing = self.identity("departing", "group")
        remaining = self.identity("remaining", "group")
        self.commands.recruit(leader)
        self.commands.recruit(departing)
        self.commands.recruit(remaining)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(departing, invite)
        self.party.join(remaining, invite)
        departing_run = self.repository.get_active_run(departing)
        leave_button = self.party.confirmation_button(departing, departing_run)
        self.party.confirm_leave(departing, leave_button.action_id)
        self.party.ready(leader)
        self.party.ready(remaining)
        self.party.start(leader)
        active_run = self.repository.get_active_run(leader)
        departing_profile_id = self.repository.get_profile(departing)["profile_id"]

        with self.repository.transaction() as connection:
            current_run = self.repository.run_snapshot_in(
                connection, active_run["run_id"]
            )
            settlements = self.party._settle_party(
                connection, current_run, current_run["state"], "retreated"
            )

        departing_profile = self.repository.get_profile(departing)
        self.assertNotIn(departing_profile_id, settlements)
        self.assertEqual(departing_profile["payload"]["case_history"], [])

    def test_all_deadlocked_party_roster_gets_unlimited_actions_at_run_start(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        for identity in (leader, member):
            self.commands.recruit(identity)
            profile = self.repository.get_profile(identity)
            payload = dict(profile["payload"])
            payload["deadlocked_ghost_ids"] = list(payload["owned_ghost_ids"])
            payload["daily"] = {"date": today(payload), "used": 100}
            with self.repository.transaction() as connection:
                self.repository.save_profile_payload_in(
                    connection, profile["profile_id"], payload
                )
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)

        started = self.party.start(leader)

        self.assertTrue(started.ok, started.message)
        run = self.repository.get_active_run(leader)
        for player in run["state"]["players"].values():
            self.assertEqual(player["actions_remaining_today"], action_cap(1, True) - 100)
        self.assertIsNotNone(current_explorer(run["state"]))

    def test_deadlock_uses_configured_san_cost(self) -> None:
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "rng": {"seed": "configured-san-cost", "counter": 0},
            "players": {"p1": {"san": 100, "hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:target",
                    "ghost_id": "sick_ghost",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "病鬼",
                    "hp": 10,
                    "recovery": 70,
                    "loyalty": 50,
                },
                {
                    "unit_id": "friendly:p1:partner",
                    "ghost_id": "holy_water",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "坟场鬼",
                    "hp": 10,
                    "recovery": 0,
                    "loyalty": 50,
                },
            ],
        }
        config = RecoveryConfig(deadlock_action_cost=4, deadlock_san_cost=35)

        with patch(
            "astrbot_plugin_ghost_domain.engine.recovery.draw_float",
            return_value=0.0,
        ):
            ok, message = attempt_deadlock(
                state, "p1", "病鬼", self.registry, config
            )

        self.assertTrue(ok)
        self.assertIn("死机成功", message)
        self.assertEqual(state["players"]["p1"]["san"], 65)

    def test_deadlock_rejects_insufficient_configured_san_without_consuming_actions(self) -> None:
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "rng": {"seed": "insufficient-configured-san", "counter": 0},
            "players": {"p1": {"san": 34, "hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:target",
                    "ghost_id": "sick_ghost",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "病鬼",
                    "hp": 10,
                    "recovery": 70,
                    "loyalty": 50,
                },
                {
                    "unit_id": "friendly:p1:partner",
                    "ghost_id": "holy_water",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "坟场鬼",
                    "hp": 10,
                    "recovery": 0,
                    "loyalty": 50,
                },
            ],
        }
        config = RecoveryConfig(deadlock_san_cost=35)

        ok, message = attempt_deadlock(
            state, "p1", "病鬼", self.registry, config
        )

        self.assertFalse(ok)
        self.assertIn("SAN 不足 35", message)
        self.assertEqual(state["players"]["p1"]["san"], 34)

    def test_deadlock_failure_uses_configured_recovery_and_loyalty_costs(self) -> None:
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "rng": {"seed": "configured-deadlock-failure", "counter": 0},
            "players": {"p1": {"san": 100, "hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:target",
                    "ghost_id": "sick_ghost",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "病鬼",
                    "hp": 10,
                    "recovery": 70,
                    "loyalty": 50,
                },
                {
                    "unit_id": "friendly:p1:partner",
                    "ghost_id": "holy_water",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "坟场鬼",
                    "hp": 10,
                    "recovery": 0,
                    "loyalty": 50,
                },
            ],
        }
        config = RecoveryConfig(
            collapse_threshold=99,
            deadlock_fail_recovery=12,
            deadlock_fail_loyalty=17,
        )

        with patch(
            "astrbot_plugin_ghost_domain.engine.recovery.draw_float",
            return_value=0.99,
        ):
            ok, message = attempt_deadlock(
                state, "p1", "病鬼", self.registry, config
            )

        self.assertTrue(ok)
        self.assertIn("死机失败", message)
        self.assertEqual(state["ghost_units"][0]["recovery"], 82)
        self.assertEqual(state["ghost_units"][0]["loyalty"], 33)
        self.assertTrue(state["players"]["p1"]["alive"])

    def test_deadlock_failure_uses_configured_collapse_threshold(self) -> None:
        state = {
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "rng": {"seed": "configured-collapse-threshold", "counter": 0},
            "players": {"p1": {"san": 100, "hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "unit_id": "friendly:p1:target",
                    "ghost_id": "sick_ghost",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "病鬼",
                    "hp": 10,
                    "recovery": 70,
                    "loyalty": 50,
                },
                {
                    "unit_id": "friendly:p1:partner",
                    "ghost_id": "holy_water",
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "坟场鬼",
                    "hp": 10,
                    "recovery": 0,
                    "loyalty": 50,
                },
            ],
        }
        config = RecoveryConfig(
            collapse_threshold=82, deadlock_fail_recovery=12
        )

        with patch(
            "astrbot_plugin_ghost_domain.engine.recovery.draw_float",
            return_value=0.99,
        ):
            ok, message = attempt_deadlock(
                state, "p1", "病鬼", self.registry, config
            )

        self.assertTrue(ok)
        self.assertIn("彻底复苏并接管", message)
        self.assertFalse(state["players"]["p1"]["alive"])
        self.assertEqual(state["ghost_units"][0]["recovery"], 82)

    def test_team_deadlock_uses_member_ghost_recovery_requirement(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)
        run = self.repository.get_active_run(leader)
        state = run["state"]
        explorer_id = current_explorer(state)
        ghost = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == explorer_id
        )
        ghost["recovery"] = 69
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )
        explorer_identity = self.identity(
            state["players"][explorer_id]["user_id"], "group"
        )
        profile_before = self.repository.get_profile(explorer_identity)["payload"]
        actions_before = int(profile_before["daily"]["used"])

        response = self.commands.deadlock(explorer_identity, ghost["name"])

        self.assertIn("复苏值只有 69/70", response.text)
        self.assertIn("未消耗 3 次行动或 20 SAN", response.text)
        profile_after = self.repository.get_profile(explorer_identity)["payload"]
        self.assertEqual(profile_after["daily"]["used"], actions_before)

    def test_solo_deadlock_uses_configured_action_cost_and_reports_san_cost(self) -> None:
        identity = self.identity("solo-deadlock")
        self.commands.recruit(identity)
        self.commands.open_run(identity, "七中学校 单人 普通")
        run = self.repository.get_active_run(identity)
        profile_id = run["leader_profile_id"]
        ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == profile_id
        )
        with patch(
            "astrbot_plugin_ghost_domain.modes.solo_run.attempt_deadlock",
            return_value=(True, "死机成功。"),
        ):
            response = self.commands.deadlock(identity, ghost["name"])

        profile = self.repository.get_profile(identity)
        self.assertEqual(
            profile["payload"]["daily"]["used"],
            DEFAULT_CONFIG.deadlock_action_cost,
        )
        updated_run = self.repository.get_active_run(identity)
        self.assertEqual(
            updated_run["state"]["players"][profile_id]["actions_taken"],
            DEFAULT_CONFIG.deadlock_action_cost,
        )
        self.assertIn(
            f"死机尝试消耗 {DEFAULT_CONFIG.deadlock_action_cost} 次当日行动与 "
            f"{DEFAULT_CONFIG.deadlock_san_cost} SAN",
            response.text,
        )

    def test_solo_deadlock_during_battle_requires_current_friendly_actor(self) -> None:
        identity = self.identity("solo-deadlock-turn")
        self.commands.recruit(identity)
        self.commands.open_run(identity, "七中学校 单人 普通")
        run = self.repository.get_active_run(identity)
        profile_id = run["leader_profile_id"]
        own_ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == profile_id
        )
        state = run["state"]
        state["phase"] = "battle"
        state["battle"] = {"current_actor_id": "enemy:turn-check"}
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )
        actions_before = self.repository.get_profile(identity)["payload"]["daily"]["used"]

        response = self.commands.deadlock(identity, own_ghost["name"])

        self.assertIn("只有轮到你当前行动的驭鬼", response.text)
        self.assertIn(
            f"本次未消耗 {DEFAULT_CONFIG.deadlock_action_cost} 次行动或 "
            f"{DEFAULT_CONFIG.deadlock_san_cost} SAN",
            response.text,
        )
        self.assertEqual(
            self.repository.get_profile(identity)["payload"]["daily"]["used"],
            actions_before,
        )

    def test_solo_deadlock_is_unavailable_at_extraction(self) -> None:
        identity = self.identity("solo-deadlock-extraction")
        self.commands.recruit(identity)
        self.commands.open_run(identity, "七中学校 单人 普通")
        run = self.repository.get_active_run(identity)
        state = run["state"]
        state["phase"] = "extraction"
        ghost = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
        )
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )
        actions_before = self.repository.get_profile(identity)["payload"]["daily"]["used"]

        response = self.commands.deadlock(identity, ghost["name"])

        self.assertIn("当前阶段不能尝试死机", response.text)
        self.assertIn(
            f"本次未消耗 {DEFAULT_CONFIG.deadlock_action_cost} 次行动或 "
            f"{DEFAULT_CONFIG.deadlock_san_cost} SAN",
            response.text,
        )
        self.assertNotIn("死机尝试消耗", response.text)
        self.assertEqual(
            self.repository.get_profile(identity)["payload"]["daily"]["used"],
            actions_before,
        )

    def test_solo_deadlock_cost_shortfall_reports_remaining_actions_without_charge(self) -> None:
        identity = self.identity("solo-deadlock-cost")
        self.commands.recruit(identity)
        self.commands.open_run(identity, "七中学校 单人 普通")
        run = self.repository.get_active_run(identity)
        profile_id = run["leader_profile_id"]
        ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == profile_id
        )
        used = action_cap(1) - DEFAULT_CONFIG.deadlock_action_cost + 1
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["daily"]["used"] = used
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )

        response = self.commands.deadlock(identity, ghost["name"])

        self.assertIn("死机需要 3 次行动；今日还剩 2 次", response.text)
        self.assertIn("未消耗行动或 SAN", response.text)
        self.assertEqual(
            self.repository.get_profile(identity)["payload"]["daily"]["used"],
            used,
        )

    def test_solo_deadlock_during_battle_advances_to_enemy_turn(self) -> None:
        identity = self.identity("solo-deadlock-battle")
        self.commands.recruit(identity)
        self.commands.open_run(identity, "七中学校 单人 普通")
        run = self.repository.get_active_run(identity)
        state = run["state"]
        domain = self.registry.get(
            "domains", run["domain_id"], run["pack_id"], run["pack_version"]
        ).data
        encounter = domain["encounters"][0]
        route_index = next(
            index
            for index, node in enumerate(domain["nodes"])
            if node["id"] == encounter["location_ref"]
        )
        state["route"]["node_index"] = route_index
        self.solo.engine.start_encounter(
            state, encounter["id"], encounter["mode_variants"]["party"]["enemy_refs"]
        )
        profile_id = run["leader_profile_id"]
        actor = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == profile_id
        )
        actor_id = str(actor["unit_id"])
        actor["recovery"] = 70
        actor["ghost_id"] = "ghost_baby"
        actor["ghost_pack_id"] = "seven_school"
        actor["ghost_pack_version"] = "1.3.1"
        partner = dict(actor)
        partner.update(
            {
                "unit_id": f"{actor_id}-partner",
                "ghost_id": "sick_ghost",
                "name": "病鬼同伴",
                "recovery": 0,
                "deadlocked": False,
                "recovery_frozen": False,
                "status": {},
            }
        )
        state["ghost_units"].append(partner)
        state["players"][run["leader_profile_id"]]["ghost_unit_ids"].append(
            partner["unit_id"]
        )
        state["battle"]["turn_order"].append(partner["unit_id"])
        actor_index = state["battle"]["turn_order"].index(actor_id)
        state["battle"]["cursor"] = actor_index
        state["battle"]["current_actor_id"] = actor_id
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )
        with patch(
            "astrbot_plugin_ghost_domain.modes.solo_run.attempt_deadlock",
            return_value=(True, "死机成功。"),
        ):
            response = self.commands.deadlock(identity, actor["name"])

        updated_run = self.repository.get_active_run(identity)
        self.assertIn("死机成功", response.text)
        self.assertEqual(updated_run["state"]["phase"], "battle")
        self.assertNotEqual(
            updated_run["state"]["battle"]["current_actor_id"], actor_id
        )

    def test_party_deadlock_uses_configured_action_cost_and_reports_san_cost(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)

        run = self.repository.get_active_run(leader)
        explorer_id = current_explorer(run["state"])
        explorer_identity = self.identity(
            run["state"]["players"][explorer_id]["user_id"], "group"
        )
        ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == explorer_id
        )
        with patch(
            "astrbot_plugin_ghost_domain.modes.party_run.attempt_deadlock",
            return_value=(True, "死机成功。"),
        ):
            response = self.commands.deadlock(explorer_identity, ghost["name"])

        profile = self.repository.get_profile(explorer_identity)
        self.assertEqual(
            profile["payload"]["daily"]["used"],
            DEFAULT_CONFIG.deadlock_action_cost,
        )
        updated_run = self.repository.get_active_run(explorer_identity)
        self.assertEqual(
            updated_run["state"]["players"][explorer_id]["actions_taken"],
            DEFAULT_CONFIG.deadlock_action_cost,
        )
        self.assertIn(
            f"死机尝试消耗 {DEFAULT_CONFIG.deadlock_action_cost} 次当日行动与 "
            f"{DEFAULT_CONFIG.deadlock_san_cost} SAN",
            response.text,
        )

    def test_insufficient_deadlock_actions_do_not_pass_team_exploration_turn(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)

        run = self.repository.get_active_run(leader)
        explorer_id = current_explorer(run["state"])
        explorer_identity = self.identity(
            run["state"]["players"][explorer_id]["user_id"], "group"
        )
        self._set_daily_used(
            explorer_identity.user_id,
            action_cap(1) - DEFAULT_CONFIG.deadlock_action_cost + 1,
        )
        ghost = next(
            unit
            for unit in run["state"]["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == explorer_id
        )

        response = self.commands.deadlock(explorer_identity, ghost["name"])

        updated_run = self.repository.get_active_run(explorer_identity)
        profile = self.repository.get_profile(explorer_identity)
        self.assertIn("死机需要 3 次行动；今日还剩 2 次", response.text)
        self.assertIn("未消耗行动或 SAN", response.text)
        self.assertEqual(current_explorer(updated_run["state"]), explorer_id)
        self.assertEqual(
            action_cap(1) - profile["payload"]["daily"]["used"], 2
        )

    def test_rest_preview_lists_members_with_unused_team_actions(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        self._set_daily_used("leader", action_cap(1))
        self._set_daily_used("member", action_cap(1) - 1)

        preview = self.commands.rest(self.identity("leader", "group"))

        self.assertIn("member（还剩 1 次行动）", preview.text)
        self.assertFalse(preview.buttons)

    def test_party_wipe_during_forward_ends_run_and_records_explorer_action(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)
        run = self.repository.get_active_run(leader)
        domain = self.registry.get(
            "domains", run["domain_id"], run["pack_id"], run["pack_version"]
        ).data
        node_indexes = {
            str(node["id"]): index for index, node in enumerate(domain["nodes"])
        }
        encounter = next(
            item
            for item in domain["encounters"]
            if node_indexes[str(item["location_ref"])] > 0
        )
        state = run["state"]
        state["route"]["node_index"] = node_indexes[str(encounter["location_ref"])] - 1
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )
        active_run = self.repository.get_active_run(leader)
        active_state = active_run["state"]
        explorer_id = current_explorer(active_state)
        explorer_user_id = active_state["players"][explorer_id]["user_id"]
        explorer = self.identity(explorer_user_id, "group")

        def wipe_team(state, encounter_id, _enemy_refs):
            for player_state in state["players"].values():
                player_state["hp"] = 0
                player_state["alive"] = False
            state["phase"] = "dead"
            state["battle"] = {
                "encounter_id": encounter_id,
                "status": "defeat",
                "round": 1,
                "turn_order": [],
                "cursor": 0,
                "current_actor_id": None,
                "desperation_used": False,
                "enemy_unit_ids": [],
                "log": [],
            }
            return "所有队员均已失去战斗能力，团队副本团灭。"

        with patch.object(self.party.engine, "start_encounter", side_effect=wipe_team):
            self.commands.forward(explorer)

        ended_run = self.repository.run_snapshot(run["run_id"])
        self.assertEqual(ended_run["status"], "ended")
        self.assertEqual(ended_run["state"]["phase"], "dead")
        explorer_profile = self.repository.get_profile(explorer)
        last_case = explorer_profile["payload"]["case_history"][-1]
        self.assertEqual(last_case["outcome"], "defeat")
        self.assertEqual(last_case["actions_taken"], 1)

    def test_team_battle_skips_exhausted_actor_and_rest_resets_the_day(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))

        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        domain = self.registry.get(
            "domains", run["domain_id"], run["pack_id"], run["pack_version"]
        ).data
        encounter = domain["encounters"][0]
        route_index = next(
            index
            for index, node in enumerate(domain["nodes"])
            if node["id"] == encounter["location_ref"]
        )
        state["route"]["node_index"] = route_index
        self.party.engine.start_encounter(
            state, encounter["id"], encounter["mode_variants"]["party"]["enemy_refs"]
        )
        owner_id = self.repository.get_profile(self.identity("leader", "group"))[
            "profile_id"
        ]
        owner_unit = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == owner_id
        )
        state["battle"]["current_actor_id"] = owner_unit["unit_id"]
        state["battle"]["cursor"] = state["battle"]["turn_order"].index(
            owner_unit["unit_id"]
        )
        daily_cap = action_cap(1)
        self._set_daily_used("leader", daily_cap)
        self._set_daily_used("member", daily_cap - 1)
        state["players"][owner_id]["actions_remaining_today"] = 0
        other_id = self.repository.get_profile(self.identity("member", "group"))[
            "profile_id"
        ]
        state["players"][other_id]["actions_remaining_today"] = 1
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        skipped = self.party.perform_text_action(
            self.identity("leader", "group"),
            {"type": "skip", "unit_id": owner_unit["unit_id"]},
        )
        self.assertIn("无法受命", skipped.text)
        self.assertEqual(
            self.repository.get_profile(self.identity("leader", "group"))["payload"][
                "daily"
            ]["used"],
            daily_cap,
        )

        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        state["battle"]["current_actor_id"] = owner_unit["unit_id"]
        self._set_daily_used("member", daily_cap)
        state["players"][owner_id]["actions_remaining_today"] = 0
        state["players"][other_id]["actions_remaining_today"] = 0
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        blocked = self.party.perform_text_action(
            self.identity("leader", "group"),
            {"type": "skip", "unit_id": owner_unit["unit_id"]},
        )
        self.assertIn("全队今日行动已用尽", blocked.text)
        rest_preview = self.commands.rest(self.identity("leader", "group"))
        self.assertIn("寿命 -1 天", rest_preview.text)
        self.assertIn("复苏 0→1/100", rest_preview.text)
        self.assertIn(
            "/鬼域 休息 确认",
            [button.data["cmd"] for button in rest_preview.buttons],
        )
        rested = self.commands.rest(self.identity("leader", "group"), "确认")
        self.assertIn("全队休息了一天", rested.text)
        for user_id in ("leader", "member"):
            payload = self.repository.get_profile(self.identity(user_id, "group"))[
                "payload"
            ]
            self.assertEqual(payload["daily"]["used"], 0)
            self.assertEqual(payload["passed_days"], 1)
        rested_state = self.repository.get_active_run(self.identity("leader", "group"))[
            "state"
        ]
        for profile_id, player in rested_state["players"].items():
            ghost = next(
                unit
                for unit in rested_state["ghost_units"]
                if unit.get("owner_profile_id") == profile_id
            )
            self.assertEqual(ghost["recovery"], 1)
            self.assertEqual(player["hp"], player["max_hp"])
            self.assertEqual(player["san"], player["max_san"])
            self.assertGreater(player["actions_remaining_today"], 0)
        for user_id in ("leader", "member"):
            payload = self.repository.get_profile(
                self.identity(user_id, "group")
            )["payload"]
            ghost_id = payload["starter_ghost_id"]
            self.assertEqual(payload["ghost_recovery"][ghost_id], 1)

    def test_team_battle_allows_rest_when_remaining_member_ghost_is_down(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(leader, "七中学校 团队 普通")
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(leader)
        self.party.ready(member)
        self.party.start(leader)

        run = self.repository.get_active_run(leader)
        state = run["state"]
        domain = self.registry.get(
            "domains", run["domain_id"], run["pack_id"], run["pack_version"]
        ).data
        encounter = domain["encounters"][0]
        route_index = next(
            index
            for index, node in enumerate(domain["nodes"])
            if node["id"] == encounter["location_ref"]
        )
        state["route"]["node_index"] = route_index
        self.party.engine.start_encounter(
            state, encounter["id"], encounter["mode_variants"]["party"]["enemy_refs"]
        )
        leader_profile_id = self.repository.get_profile(leader)["profile_id"]
        member_profile_id = self.repository.get_profile(member)["profile_id"]
        leader_ghost = next(
            unit for unit in state["ghost_units"]
            if unit.get("owner_profile_id") == leader_profile_id
        )
        member_ghosts = [
            unit for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == member_profile_id
        ]
        self.assertEqual(len(member_ghosts), 1)
        member_ghosts[0]["hp"] = 0
        state["players"][leader_profile_id]["actions_remaining_today"] = 0
        state["players"][member_profile_id]["actions_remaining_today"] = 1
        state["battle"]["current_actor_id"] = leader_ghost["unit_id"]
        state["battle"]["cursor"] = state["battle"]["turn_order"].index(
            leader_ghost["unit_id"]
        )
        self._set_daily_used("leader", action_cap(1))
        self._set_daily_used("member", action_cap(1) - 1)
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        result = self.party.perform_text_action(
            leader,
            {"type": "skip", "unit_id": leader_ghost["unit_id"]},
        )

        updated_run = self.repository.get_active_run(member)
        self.assertIn("战斗中已无行动未尽的可指挥驭鬼", result.text)
        self.assertEqual(updated_run["state"]["phase"], "battle")
        self.assertEqual(
            updated_run["state"]["battle"]["current_actor_id"],
            leader_ghost["unit_id"],
        )
        rest_preview = self.commands.rest(member)
        self.assertIn("休息将推进游戏日一天", rest_preview.text)

        rest_result = self.commands.rest(member, "确认")

        self.assertIn("全队休息了一天", rest_result.text)
        rested_run = self.repository.get_active_run(member)
        self.assertEqual(rested_run["state"]["days_rested"], 1)
        self.assertGreater(
            rested_run["state"]["players"][member_profile_id][
                "actions_remaining_today"
            ],
            0,
        )

    def test_one_teammate_recovery_collapse_does_not_end_the_party(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        leader_profile_id = self.repository.get_profile(leader)["profile_id"]
        member_profile_id = self.repository.get_profile(member)["profile_id"]
        leader_ghost = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == leader_profile_id
        )
        member_ghost = next(
            unit
            for unit in state["ghost_units"]
            if unit.get("side") == "friendly"
            and unit.get("owner_profile_id") == member_profile_id
        )
        leader_ghost["recovery"] = 99
        for user_id in ("leader", "member"):
            self._set_daily_used(user_id, action_cap(1))
        for player in state["players"].values():
            player["actions_remaining_today"] = 0
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        preview = self.commands.rest(self.identity("leader", "group"))
        self.assertIn("将触发复苏失控", preview.text)
        result = self.commands.rest(self.identity("leader", "group"), "确认")

        self.assertIn("其他存活队员仍可继续", result.text)
        self.assertNotIn("队伍已无力继续", result.text)
        active_run = self.repository.get_active_run(self.identity("member", "group"))
        self.assertIsNotNone(active_run)
        self.assertEqual(active_run["state"]["phase"], "explore")
        self.assertFalse(active_run["state"]["players"][leader_profile_id]["alive"])
        self.assertTrue(active_run["state"]["players"][member_profile_id]["alive"])
        rested_ghosts = active_run["state"]["ghost_units"]
        self.assertTrue(
            next(
                unit
                for unit in rested_ghosts
                if unit["unit_id"] == leader_ghost["unit_id"]
            )["rebelled"]
        )
        self.assertEqual(
            next(
                unit
                for unit in rested_ghosts
                if unit["unit_id"] == member_ghost["unit_id"]
            )["recovery"],
            1,
        )

    def test_rest_recovery_keeps_personal_collapse_separate_from_run_end(self) -> None:
        state = {
            "phase": "explore",
            "players": {
                "p1": {"hp": 10, "alive": True},
                "p2": {"hp": 10, "alive": True},
            },
            "ghost_units": [
                {
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "将失控的鬼",
                    "recovery": 99,
                },
                {
                    "side": "friendly",
                    "owner_profile_id": "p2",
                    "name": "同伴的鬼",
                    "recovery": 0,
                },
            ],
            "party": {"desperation_used": False, "exploration_order": ["p1", "p2"]},
        }

        _messages, collapsed = apply_rest_recovery(
            state, "p1", end_run_on_collapse=False
        )

        self.assertTrue(collapsed)
        self.assertEqual(state["phase"], "explore")
        self.assertFalse(party_defeated(state))

    def test_rest_recovery_uses_configured_collapse_threshold(self) -> None:
        state = {
            "phase": "explore",
            "players": {"p1": {"hp": 100, "alive": True}},
            "ghost_units": [
                {
                    "side": "friendly",
                    "owner_profile_id": "p1",
                    "name": "临界驭鬼",
                    "recovery": 81,
                }
            ],
        }

        messages, collapsed = apply_rest_recovery(
            state, "p1", config=RecoveryConfig(collapse_threshold=82)
        )

        self.assertTrue(collapsed)
        self.assertEqual(state["ghost_units"][0]["recovery"], 82)
        self.assertIn("82/82", messages[0])
        self.assertEqual(state["phase"], "dead")

    def test_battle_skill_uses_configured_recovery_threshold(self) -> None:
        engine = BattleEngine(
            self.registry,
            RecoveryConfig(collapse_threshold=82, deadlock_threshold=60),
        )
        actor = {
            "unit_id": "ghost:p1:sick",
            "ghost_id": "sick_ghost",
            "ghost_pack_id": "seven_school",
            "ghost_pack_version": "1.3.0",
            "side": "friendly",
            "owner_profile_id": "p1",
            "name": "病鬼",
            "attack": 14,
            "defense": 6,
            "hp": 100,
            "max_hp": 100,
            "loyalty": 100,
            "recovery": 81,
        }
        target = {
            "unit_id": "enemy:door_knocker",
            "ghost_id": "door_knocker",
            "side": "enemy",
            "name": "敲门鬼",
            "attack": 10,
            "defense": 0,
            "hp": 100,
            "max_hp": 100,
            "loyalty": 100,
        }
        state = {
            "phase": "battle",
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "players": {
                "p1": {
                    "hp": 100,
                    "max_hp": 100,
                    "alive": True,
                    "san": 100,
                    "max_san": 100,
                    "ghost_unit_ids": [actor["unit_id"]],
                }
            },
            "ghost_units": [actor, target],
            "shared": {"rule_evidence": {}, "discovered_rules": []},
        }

        ok, message = engine._skill(
            state,
            actor,
            {"skill_id": "sick_grasp", "target_id": target["unit_id"]},
        )

        self.assertTrue(ok)
        self.assertEqual(actor["recovery"], 82)
        self.assertFalse(state["players"]["p1"]["alive"])
        self.assertIn("82/82", message)
        self.assertIn("复苏 ≥60", engine._player_prompt(state, actor, state["players"]["p1"]))

    def test_battle_recovery_collapse_only_ends_the_affected_team_member(self) -> None:
        actor = {
            "unit_id": "ghost:p1:sick",
            "ghost_id": "sick_ghost",
            "side": "friendly",
            "owner_profile_id": "p1",
            "name": "病鬼",
            "attack": 14,
            "defense": 6,
            "hp": 100,
            "max_hp": 100,
            "loyalty": 100,
            "recovery": 99,
        }
        enemy = {
            "unit_id": "enemy:door_knocker",
            "ghost_id": "door_knocker",
            "side": "enemy",
            "name": "敲门鬼",
            "attack": 10,
            "defense": 0,
            "hp": 100,
            "max_hp": 100,
            "loyalty": 100,
        }
        teammate_ghost = {
            **actor,
            "unit_id": "ghost:p2:helper",
            "ghost_id": "ghost_baby",
            "owner_profile_id": "p2",
            "recovery": 0,
        }
        state = {
            "phase": "battle",
            "pack_id": "seven_school",
            "pack_version": "1.3.0",
            "players": {
                "p1": {"hp": 100, "alive": True, "ghost_unit_ids": [actor["unit_id"]]},
                "p2": {"hp": 100, "alive": True, "ghost_unit_ids": [teammate_ghost["unit_id"]]},
            },
            "ghost_units": [actor, teammate_ghost, enemy],
            "shared": {},
            "party": {"leader_profile_id": "p1", "desperation_used": False},
        }

        ok, _message = self.party.engine._skill(
            state,
            actor,
            {"skill_id": "sick_grasp", "target_id": enemy["unit_id"]},
        )

        self.assertTrue(ok)
        self.assertEqual(state["phase"], "battle")
        self.assertFalse(state["players"]["p1"]["alive"])
        self.assertTrue(state["players"]["p2"]["alive"])
        self.assertTrue(actor["rebelled"])

    def test_party_rest_preview_lists_members_with_actions_remaining(self) -> None:
        leader = self.identity("leader", "group")
        member = self.identity("member", "group")
        self.commands.recruit(leader)
        self.commands.recruit(member)
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(member, invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        self._set_daily_used("leader", action_cap(1))
        self._set_daily_used("member", action_cap(1) - 1)

        preview = self.commands.rest(self.identity("leader", "group"))

        self.assertIn("member（还剩 1 次行动）", preview.text)
        self.assertFalse(preview.buttons)

    def test_four_member_team_starts_with_individual_action_budgets(self) -> None:
        users = ["leader", "member_b", "member_c", "member_d"]
        for user_id in users:
            self.commands.recruit(self.identity(user_id, "group"))
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        for user_id in users[1:]:
            self.party.join(self.identity(user_id, "group"), invite)
        for user_id in users:
            self.party.ready(self.identity(user_id, "group"))
        self.party.start(self.identity("leader", "group"))

        run = self.repository.get_active_run(self.identity("leader", "group"))
        self.assertEqual(run["member_count"], 4)
        self.assertEqual(len(run["state"]["players"]), 4)
        self.assertTrue(
            all(
                player["actions_remaining_today"] > 0
                for player in run["state"]["players"].values()
            )
        )

    def test_team_extraction_offers_rest_when_all_members_spent_actions(self) -> None:
        users = ["leader", "member"]
        for user_id in users:
            self.commands.recruit(self.identity(user_id, "group"))
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(self.identity("member", "group"), invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        state["phase"] = "extraction"
        for user_id, profile_id in (
            (
                user_id,
                self.repository.get_profile(self.identity(user_id, "group"))[
                    "profile_id"
                ],
            )
            for user_id in users
        ):
            self._set_daily_used(user_id, action_cap(1))
            state["players"][profile_id]["actions_remaining_today"] = 0
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        response = self.party.response_after_action(
            self.identity("leader", "group"), "到达撤离点"
        )

        self.assertIn("全队今日行动已用尽", response.text)
        self.assertIn("/鬼域 休息", [button.data["cmd"] for button in response.buttons])

    def test_team_extraction_accepts_captain_with_last_action_before_spending_it(self) -> None:
        users = ["leader", "member"]
        for user_id in users:
            self.commands.recruit(self.identity(user_id, "group"))
        lobby = self.commands.open_run(
            self.identity("leader", "group"), "七中学校 团队 普通"
        )
        invite = re.search(r"邀请码 ([A-F0-9]+)", lobby.text).group(1)
        self.party.join(self.identity("member", "group"), invite)
        self.party.ready(self.identity("leader", "group"))
        self.party.ready(self.identity("member", "group"))
        self.party.start(self.identity("leader", "group"))
        run = self.repository.get_active_run(self.identity("leader", "group"))
        state = run["state"]
        state["phase"] = "extraction"
        leader_profile = self.repository.get_profile(
            self.identity("leader", "group")
        )
        member_profile = self.repository.get_profile(
            self.identity("member", "group")
        )
        self._set_daily_used("leader", action_cap(1) - 1)
        self._set_daily_used("member", 0)
        for profile in (leader_profile, member_profile):
            state["players"][profile["profile_id"]]["actions_remaining_today"] = 0
        with self.repository.transaction() as connection:
            self.repository.save_run_state_in(
                connection, run["run_id"], run["version"], state
            )

        response = self.commands.retreat(self.identity("leader", "group"))
        ended = self.repository.run_snapshot(run["run_id"])

        self.assertIn("队长已带领队伍撤退", response.text)
        self.assertEqual(ended["status"], "ended")

    def _set_daily_used(self, user_id: str, amount: int) -> None:
        identity = self.identity(user_id, "group")
        profile = self.repository.get_profile(identity)
        payload = dict(profile["payload"])
        payload["daily"] = {"date": today(payload), "used": amount}
        with self.repository.transaction() as connection:
            self.repository.save_profile_payload_in(
                connection, profile["profile_id"], payload
            )


if __name__ == "__main__":
    unittest.main()

"""Content declarations that currently have runtime handlers."""

SUPPORTED_GHOST_SKILL_TYPES = frozenset({"attack"})
SUPPORTED_GHOST_BEHAVIOR_KINDS = frozenset(
    {"brute", "knock_counter", "dark_stalker", "infection_hunter"}
)

SUPPORTED_STORY_CONDITION_TYPES = frozenset(
    {
        "owns_item",
        "hp_below",
        "rule_discovered",
        "rule_countered",
        "story_flag_matches",
        "difficulty_at_least",
        "npc_relation_at_least",
        "campaign_memory_seen",
        "campaign_memory_not_seen",
        "counter_at_least",
        "location_is",
    }
)
SUPPORTED_PROFILE_EFFECT_TYPES = frozenset(
    {"unlock_difficulty", "unlock_domain", "add_ghost_slot", "unlock_ability"}
)
SUPPORTED_CAMPAIGN_REWARD_TYPES = frozenset({"resource_reward", "unlock_difficulty"})
SUPPORTED_EVENT_EFFECT_TYPES = frozenset(
    {"campaign_resource_change", "campaign_relation_change", "campaign_memory_add"}
)
SUPPORTED_EVENT_CONDITION_TYPES = frozenset(
    {
        "campaign_memory_seen",
        "campaign_relation_at_least",
        "campaign_resource_at_least",
        "campaign_domain_completed",
    }
)
SUPPORTED_STORY_EFFECT_TYPES = frozenset(
    {
        "set_story_flag",
        "counter_rule",
        "reveal_rule",
        "item_add",
        "item_remove",
        "resource_reward",
        "unlock_domain",
        "unlock_difficulty",
        "add_ghost_slot",
        "unlock_ability",
        "heal",
        "san_change",
        "damage",
        "increment_counter",
        "move_location",
        "loyalty_change",
        "npc_relation_change",
    }
)
SUPPORTED_ITEM_EFFECT_TYPES = frozenset(
    {
        "capture_bonus",
        "heal",
        "san_change",
        "loyalty_change",
        "illuminate",
        "apply_status",
        "damage",
    }
)
SUPPORTED_BEHAVIOR_TARGET_STRATEGIES = frozenset(
    {"weakest", "player_first", "ghost_first", "random"}
)
SUPPORTED_BEHAVIOR_DISTANCE_VALUES = frozenset({"close", "far"})
SUPPORTED_BEHAVIOR_LIGHT_STATUS_VALUES = frozenset({"illuminated"})
SUPPORTED_GHOST_BEHAVIOR_FIELDS = frozenset(
    {
        "kind",
        "target_strategy",
        "required_distance",
        "counter_name",
        "damage_resets_counter",
        "light_status",
        "supernatural",
        "attack_multiplier",
        "strong_attack_multiplier",
        "attack_multiplier_in_dark",
        "light_damage_multiplier",
        "knocks_before_attack",
        "infection_damage",
        "infection_san_damage",
        "infection_rounds",
        "light_skip_actions",
    }
)

